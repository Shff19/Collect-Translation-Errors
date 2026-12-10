"""Deterministic offline rule detectors and dry-run regression evaluation.

All detectors are pure local checks with bounded input length and safe regex
validation. Dry-run metrics are library-internal regression hints only; they
never auto-judge production translations or rewrite target text.
"""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable

from .schema import normalized

DETECTOR_MODES = {
    "regex_target": "目标译文正则匹配",
    "regex_source_target": "源文触发 + 目标译文正则检查",
    "placeholder_mismatch": "占位符 / 标签一致性检查",
    "number_mismatch": "数字 / 百分比一致性检查",
    "untranslated_ratio": "源语字符残留比例检查",
}

MAX_PATTERN_LEN = 300
MAX_EVAL_CHARS = 8000

# Reject common catastrophic-backtracking shapes (nested quantifiers).
_NESTED_QUANTIFIER = re.compile(r"\((?:[^()\\]|\\.)*[+*](?:[^()\\]|\\.)*\)\s*[+*{]")
_PLACEHOLDER_RE = re.compile(
    r"\{\{[^{}\s]{1,40}\}\}|\{[^{}\s]{1,40}\}|%[0-9$]*[sdifux]|</?[A-Za-z][A-Za-z0-9_-]{0,24}(?:\s+[^<>]{0,80})?/?>"
)
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*%?")
_ASCII_ALPHA_RE = re.compile(r"[A-Za-z]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def _compile_safe_regex(pattern: str, ignore_case: bool = True) -> re.Pattern:
    text = str(pattern or "").strip()
    if not text:
        raise ValueError("正则表达式不能为空。")
    if len(text) > MAX_PATTERN_LEN:
        raise ValueError(f"正则表达式不能超过 {MAX_PATTERN_LEN} 个字符。")
    if _NESTED_QUANTIFIER.search(text):
        raise ValueError("正则表达式包含嵌套量词，存在回溯风险，请简化表达式。")
    flags = re.IGNORECASE if ignore_case else 0
    try:
        return re.compile(text, flags)
    except (re.error, OverflowError, RecursionError) as exc:
        raise ValueError(f"正则表达式语法无效：{exc}") from exc


def validate_detector(detector: dict | None) -> dict | None:
    """Validate and normalize an optional deterministic detector specification."""
    if not detector:
        return None
    if not isinstance(detector, dict):
        raise ValueError("检测器配置必须为对象。")
    mode = str(detector.get("mode") or "").strip()
    if not mode:
        return None
    if mode not in DETECTOR_MODES:
        raise ValueError("不支持的确定性检测模式。")
    clean: dict = {"mode": mode}
    ignore_case = bool(detector.get("ignore_case", True))
    if mode == "regex_target":
        pattern = str(detector.get("target_pattern") or "").strip()
        _compile_safe_regex(pattern, ignore_case)
        clean["target_pattern"] = pattern
        clean["ignore_case"] = ignore_case
        clean["invert"] = bool(detector.get("invert", False))
    elif mode == "regex_source_target":
        src_pat = str(detector.get("source_pattern") or "").strip()
        tgt_pat = str(detector.get("target_pattern") or "").strip()
        _compile_safe_regex(src_pat, ignore_case)
        _compile_safe_regex(tgt_pat, ignore_case)
        clean["source_pattern"] = src_pat
        clean["target_pattern"] = tgt_pat
        clean["ignore_case"] = ignore_case
        clean["invert"] = bool(detector.get("invert", False))
    elif mode == "untranslated_ratio":
        script = str(detector.get("script") or "latin_in_target").strip()
        if script not in ("latin_in_target", "cjk_in_target"):
            raise ValueError("源语残留检测脚本类型无效。")
        try:
            threshold = float(detector.get("threshold", 0.45 if script == "latin_in_target" else 0.15))
            min_chars = int(detector.get("min_chars", 12))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("阈值或最小字符数格式无效。") from exc
        if not 0.05 <= threshold <= 0.98:
            raise ValueError("源语残留比例阈值须在 0.05 到 0.98 之间。")
        if not 4 <= min_chars <= 500:
            raise ValueError("最小字符数须在 4 到 500 之间。")
        clean["script"] = script
        clean["threshold"] = round(threshold, 3)
        clean["min_chars"] = min_chars
    return clean


def _normalize_number_token(token: str) -> str:
    # Strip thousands-like commas when followed by 3 digits; keep decimal/percent intact.
    return re.sub(r",(?=\d{3}\b)", "", token)


def _check_single(clean: dict, source_text: str, target_text: str, compiled: dict) -> bool:
    src = str(source_text or "")[:MAX_EVAL_CHARS]
    tgt = str(target_text or "")[:MAX_EVAL_CHARS]
    mode = clean["mode"]
    if mode == "regex_target":
        matched = bool(compiled["target"].search(tgt))
        return (not matched) if clean.get("invert") else matched
    if mode == "regex_source_target":
        if not compiled["source"].search(src):
            return False
        matched = bool(compiled["target"].search(tgt))
        return (not matched) if clean.get("invert") else matched
    if mode == "placeholder_mismatch":
        src_tokens = Counter(_PLACEHOLDER_RE.findall(src))
        if not src_tokens:
            return False
        tgt_tokens = Counter(_PLACEHOLDER_RE.findall(tgt))
        return src_tokens != tgt_tokens
    if mode == "number_mismatch":
        src_nums = Counter(_normalize_number_token(t) for t in _NUMBER_RE.findall(src))
        if not src_nums:
            return False
        tgt_nums = Counter(_normalize_number_token(t) for t in _NUMBER_RE.findall(tgt))
        return src_nums != tgt_nums
    if mode == "untranslated_ratio":
        compact = "".join(tgt.split())
        if len(compact) < clean["min_chars"]:
            return False
        if clean["script"] == "latin_in_target":
            hits = len(_ASCII_ALPHA_RE.findall(compact))
        else:
            hits = len(_CJK_RE.findall(compact))
        return (hits / len(compact)) >= clean["threshold"]
    return False


class DetectorEvaluation:
    """Accumulate one detector's counts while reading the corpus once."""

    def __init__(self, detector, max_samples=8):
        self.detector = validate_detector(detector)
        if not self.detector:
            raise ValueError("请先提供有效的确定性检测器配置。")
        self.compiled = {}
        for side in ("source", "target"):
            pattern = self.detector.get(side + "_pattern")
            if pattern:
                self.compiled[side] = _compile_safe_regex(pattern, self.detector["ignore_case"])
        self.max_samples = max_samples
        self.evaluated_bad = self.caught_errors = self.evaluated_good = self.false_positives = 0
        self.caught_samples, self.missed_samples, self.false_positive_samples = [], [], []

    def add(self, item):
        src = str(item.get("source_text") or "").strip()
        bad = str(item.get("translated_text") or "").strip()
        if not src or not bad:
            return
        self.evaluated_bad += 1
        hit = _check_single(self.detector, src, bad, self.compiled)
        self.caught_errors += hit
        good = str(item.get("corrected_text") or "").strip()
        false_positive = False
        if good and normalized(good) != normalized(bad):
            self.evaluated_good += 1
            false_positive = _check_single(self.detector, src, good, self.compiled)
            self.false_positives += false_positive

        samples = self.caught_samples if hit else self.missed_samples
        keep_bad = len(samples) < self.max_samples
        keep_good = false_positive and len(self.false_positive_samples) < self.max_samples
        if keep_bad or keep_good:
            sample = {k: item.get(k, "") for k in ("id", "pair", "taxonomy_code", "status", "model_reported")}
            sample.update(source_text=src[:240], translated_text=bad[:240], corrected_text=good[:240])
            if keep_bad:
                samples.append(sample)
            if keep_good:
                self.false_positive_samples.append(sample)

    def summary(self):
        hits = self.caught_errors + self.false_positives
        return {
            "evaluated_bad": self.evaluated_bad, "caught_errors": self.caught_errors,
            "evaluated_good": self.evaluated_good, "false_positives": self.false_positives,
            "recall_hint": round(self.caught_errors / self.evaluated_bad, 4) if self.evaluated_bad else None,
            "precision_hint": round(self.caught_errors / hits, 4) if hits else None,
        }


def dry_run_detector(detector: dict, items: Iterable[dict], max_samples: int = 8) -> dict:
    """Evaluate a validated detector against library (source, bad, good) pairs."""
    evaluation = DetectorEvaluation(detector, max_samples)
    for item in items or ():
        evaluation.add(item)
    return {
        **evaluation.summary(), "detector": evaluation.detector,
        "missed_errors": evaluation.evaluated_bad - evaluation.caught_errors,
        "caught_samples": evaluation.caught_samples, "missed_samples": evaluation.missed_samples,
        "false_positive_samples": evaluation.false_positive_samples,
        "honesty": "离线回测仅反映当前库内样本的命中与误报线索，不等于线上真实准确率，也不自动判错或改写译文。",
    }
