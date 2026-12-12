"""A separate, reviewable knowledge layer; never promotes workbook rows to cases."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from .analytics import declared_model
from .rules_engine import DetectorEvaluation, dry_run_detector, validate_detector
from .schema import Plan, normalized, now
from .store import Conflict, Missing, encode
from .taxonomy import MITIGATION_LAYERS, TAXONOMY, classify, classify_case, recommended_layers

ENTRY_TYPES = {
    "reported": "来源报告的实例", "observed": "实测 LLM 实例", "reconstructed": "教学重构",
    "statistical": "研究统计结论", "pattern": "语言错误模式", "source_note": "正文研究线索",
}
KNOWLEDGE_STATUSES = {"pending": "待复核", "reviewed": "知识已复核", "deprecated": "已停用"}
RULE_STATUSES = {"draft": "草案", "active": "已启用", "retired": "已停用"}
DEFAULTS = {"enabled": False, "interval_minutes": 60, "pair_target": 100, "next_run": None}

_KNOWLEDGE_SEARCH_FIELDS = (
    "source_text", "translated_text", "corrected_text", "explanation", "prevention",
    "context", "source_title", "source_url", "model_reported", "error_l1", "error_l2",
    "taxonomy_code", "dimension", "label", "domain", "pair", "review_note", "reviewer",
)
_KNOWLEDGE_SOURCE_FIELDS = (
    "source_text", "translated_text", "corrected_text", "explanation", "source_title",
    "source_url", "external_id", "file", "sheet", "error_l1", "error_l2", "domain", "model_reported",
    "context", "prevention", "severity_original", "taxonomy_code",
)
_ITEM_LIST_FIELDS = (
    "id", "status", "entry_type", "pair", "source_lang", "target_lang", "domain", "source_text",
    "source_title", "translated_text", "taxonomy_code", "explanation", "unmapped", "require_second_review", "conflicting_sources",
)
_RULE_LIST_FIELDS = (
    "id", "status", "stale", "scope", "taxonomy_code", "label", "check", "limitations", "prompt_guidance",
    "mitigation_layers", "detector", "support_total", "support_reviewed", "reported_total", "observed_total", "reconstructed_total",
)
_ORGANIZE_FIELDS = (
    "id", "status", "version", "entry_type", "pair", "domain", "model_reported",
    "source_case_id", "source_case_version", "source_content_hash", "classification_manual",
    "error_l1", "error_l2", "error_type", "taxonomy_code", "dimension", "label", "classification_basis", "unmapped",
)
# SQLite's built-in lower() folds ASCII only. Imported nonstandard pair labels
# are preserved verbatim, so batch routing must use that same comparison.
_SQLITE_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def family(text):
    """A diversity hint: number substitutions do not constitute new phenomena."""
    return re.sub(r"\d+(?:[.,]\d+)*", "#", normalized(text).casefold())


def _reviewers_this_round(reviews):
    approved = set()
    for review in reversed(reviews):
        if review.get("requested_status") in ("pending", "deprecated"):
            break
        name = normalized(review.get("reviewer") or "").casefold()
        if name and review.get("requested_status") == "reviewed":
            approved.add(name)
    return approved


class Knowledge:
    def __init__(self, store):
        self.store = store

    def settings(self, conn=None):
        if conn is None:
            with self.store.connect() as connection:
                return self.settings(connection)
        row = conn.execute("SELECT body FROM settings WHERE key='knowledge'").fetchone()
        return {**DEFAULTS, **(json.loads(row[0]) if row else {})}

    def _settings(self, conn, value):
        conn.execute("INSERT INTO settings VALUES ('knowledge',?) ON CONFLICT(key) DO UPDATE SET body=excluded.body", [encode(value)])

    def save_settings(self, enabled, interval_minutes, pair_target):
        with self.store.connect(True) as conn:
            prior = self.settings(conn)
            value = {**prior, "enabled": enabled, "interval_minutes": interval_minutes, "pair_target": pair_target}
            value["next_run"] = now() if enabled and (not prior["enabled"] or interval_minutes != prior["interval_minutes"]) else prior["next_run"] if enabled else None
            self._settings(conn, value)
            return value

    def preview(self, content, filename):
        from .knowledge_import import parse_csv, parse_jsonl, parse_workbook
        filename = filename.replace("\\", "/").split("/")[-1][:200]
        if filename.lower().endswith(".xlsx"):
            parsed = parse_workbook(content, filename)
        elif filename.lower().endswith(".csv"):
            parsed = parse_csv(content, filename)
        elif filename.lower().endswith(".jsonl"):
            parsed = parse_jsonl(content, filename)
        else:
            raise ValueError("仅接受 .xlsx、UTF-8 .csv 或 UTF-8 .jsonl 文件。")
        items = []
        for raw in parsed["items"]:
            item = {**raw, **classify(raw.get("error_l1", ""), raw.get("error_l2", "")), "status": "pending", "version": 1, "reviews": []}
            item["pair"] = raw.get("pair") or raw.get("source_lang", "unknown") + ">" + raw.get("target_lang", "unknown")
            item["require_second_review"] = self.high_risk(item)
            items.append(item)
        keys = {self.import_key(item) for item in items}
        summary = {**parsed.get("summary", {}), "valid": len(items), "invalid": len(parsed.get("errors", [])),
                   "entry_types": dict(Counter(item["entry_type"] for item in items)),
                   "unmapped": sum(item["unmapped"] for item in items)}
        with self.store.connect(True) as conn:
            # Drop abandoned previews and look up only keys present in this upload.
            conn.execute("DELETE FROM records WHERE kind='knowledge_preview' AND json_extract(body,'$.committed')=0 AND json_extract(body,'$.expires')<?", [now()])
            existing = conn.execute("""SELECT count(*) FROM records WHERE kind='knowledge_item'
                AND fingerprint IN (SELECT value FROM json_each(?))""", [encode(list(keys))]).fetchone()[0]
            summary["duplicates"] = len(items) - len(keys) + existing
            saved = self.store._put(conn, "knowledge_preview", {"file": filename, "items": items, "summary": summary,
                "errors": parsed.get("errors", []), "committed": False, "expires": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(timespec="seconds")})
        return {"preview_id": saved["id"], "summary": summary, "errors": saved["errors"][:100], "samples": items[:8], "can_commit": bool(items)}

    @staticmethod
    def import_key(item):
        # A source pair and original phrase identify a knowledge item. Preserve
        # differing outputs and citation kinds as separate provenance records.
        return digest([item["pair"].casefold(), normalized(item.get("source_text", ""))])

    @staticmethod
    def high_risk(item):
        domain = item.get("domain") or ""
        severity = (item.get("severity_original") or "").strip().casefold()
        return severity in ("致命", "严重", "fatal", "critical", "severe") and bool(re.search(
            r"医疗|医药|健康|法律|合同|金融|财会|安全|专利|\b(?:medical|healthcare|legal|financial|finance|safety|patents?|contracts?)\b",
            domain, re.I))

    def _append_sources(self, conn, body, key, additions):
        """Keep the reviewed primary, while applying the same risk gates to every intake path."""
        sources = body.setdefault("sources", [])
        sources.extend(additions)
        body["version"] += len(additions)
        body["require_second_review"] = bool(body.get("require_second_review") or any(self.high_risk(s) for s in additions))
        if (body["require_second_review"] and body.get("status") == "reviewed"
                and len(_reviewers_this_round(body.get("reviews") or [])) < 2):
            body["status"] = "pending"
        fields = ("entry_type", "translated_text", "corrected_text", "error_l2")
        body["conflicting_sources"] = len({tuple(s.get(k) for k in fields) for s in sources}) > 1
        return self.store._put(conn, "knowledge_item", body, key)

    @staticmethod
    def _has_observation(body, candidate):
        for index, source in enumerate(body.get("sources", [])):
            if "recorded_at" not in source:
                continue
            # Earlier manual entries kept context and severity only on the primary.
            # Do not borrow that metadata for a secondary source or a revised primary.
            if (index == 0 and "severity_original" not in source and body.get("intake_version") == "observed-v1"
                    and not body.get("reviews") and not body.get("classification_history")):
                source = {**body, **source}
            if all(source.get(key) == value for key, value in candidate.items()):
                return True
        return False

    def add_observed(self, data: dict):
        """Record a self-observed LLM translation error into the knowledge layer (never a web-grounded case)."""
        raw_pair = re.sub(r"(?:->|→)", ">", str(data.get("pair") or "").strip())
        pair = Plan.pairs([raw_pair])[0]
        src_lang, tgt_lang = pair.split(">", 1)
        source_text = str(data.get("source_text") or "").strip()
        translated_text = str(data.get("translated_text") or "").strip()
        if len(source_text) < 2 or len(translated_text) < 2:
            raise ValueError("原文和错误译文均须至少 2 个字符。")
        corrected_text = str(data.get("corrected_text") or "").strip()
        model_reported = str(data.get("model_reported") or "").strip()
        domain = str(data.get("domain") or "").strip() or "general"
        explanation = str(data.get("explanation") or "").strip()
        prevention = str(data.get("prevention") or "").strip()
        context = str(data.get("context") or "").strip()
        severity = str(data.get("severity_original") or "").strip() or "未知"
        code = str(data.get("taxonomy_code") or "").strip()
        if code:
            definition = next((t for t in TAXONOMY if t["code"] == code), None)
            if not definition:
                raise ValueError("请选择有效的本地分类。")
            classification = {
                "taxonomy_code": code,
                "dimension": definition["dimension"],
                "label": definition["label"],
                "classification_basis": "实测录入时指定的本地分类；待复核确认。",
                "unmapped": False,
                "classification_manual": True,
            }
        else:
            classification = classify(data.get("error_l1", ""), data.get("error_l2", ""))
        item = {
            **classification,
            "entry_type": "observed",
            "status": "pending",
            "version": 1,
            "pair": pair,
            "source_lang": src_lang,
            "target_lang": tgt_lang,
            "domain": domain,
            "source_text": source_text,
            "translated_text": translated_text,
            "corrected_text": corrected_text,
            "explanation": explanation,
            "prevention": prevention,
            "context": context,
            "model_reported": model_reported,
            "error_l1": data.get("error_l1") or (classification["dimension"] if code else ""),
            "error_l2": data.get("error_l2") or (classification["label"] if code else ""),
            "source_title": str(data.get("source_title") or "").strip() or "本地实测 LLM 错译记录",
            "source_url": "",
            "citation_kind": "实测 LLM 观察记录",
            "severity_original": severity,
            "frequency": "未知",
            "intake_version": "observed-v1",
            "evidence_verified": False,
            "reviewer": "",
            "review_note": "",
            "reviews": [],
        }
        item["require_second_review"] = self.high_risk(item)
        key = self.import_key(item)
        source_entry = {k: item[k] for k in (
            "entry_type", "source_text", "translated_text", "corrected_text", "explanation",
            "model_reported", "domain", "error_l1", "error_l2", "citation_kind", "source_title",
            "taxonomy_code", "context", "prevention", "severity_original",
        )}
        with self.store.connect(True) as conn:
            row = conn.execute("SELECT body FROM records WHERE kind='knowledge_item' AND fingerprint=?", [key]).fetchone()
            if row:
                body = json.loads(row[0])
                if self._has_observation(body, source_entry):
                    return {"item": body, "inserted": False}
                saved = self._append_sources(conn, body, key, [{**source_entry, "recorded_at": now()}])
            else:
                body = {**item, "sources": [{**source_entry, "recorded_at": now()}], "conflicting_sources": False}
                saved = self.store._put(conn, "knowledge_item", body, key)
            self._organize(conn)
            return {"item": self.store.get("knowledge_item", saved["id"], conn), "inserted": row is None}

    @staticmethod
    def _import_source(item, identifier):
        internal = {"id", "created", "updated", "status", "version", "reviews", "sources"}
        source = {k: v for k, v in item.items() if k not in internal}
        source.update(item.get("provenance", {}), import_id=identifier)
        for field in ("source_text", "translated_text", "corrected_text", "explanation", "error_l1", "error_l2", "domain"):
            source.setdefault(field, "")
        return source

    def _merge_import(self, conn, identifier, items):
        # Retain the file's first occurrence as primary and keep its variant order.
        # Rewriting a growing JSON body once per evaluation row costs O(n²).
        groups = defaultdict(list)
        for item in items:
            groups[self.import_key(item)].append(item)
        inserted = 0
        for key, group in groups.items():
            row = conn.execute("SELECT body FROM records WHERE kind='knowledge_item' AND fingerprint=?", [key]).fetchone()
            if row:
                body = json.loads(row[0])
            else:
                body = {**group[0], "sources": [], "version": 0, "import_id": identifier, "evidence_verified": False,
                        "reviewer": "", "review_note": ""}
                inserted += 1
            seen = {(s.get("file_sha256"), s.get("sheet"), s.get("row")) for s in body.get("sources", [])}
            additions = []
            for item in group:
                provenance = item.get("provenance", {})
                identity = (provenance.get("file_sha256"), provenance.get("sheet"), provenance.get("row"))
                if identity not in seen:
                    seen.add(identity)
                    additions.append(self._import_source(item, identifier))
            if additions:
                self._append_sources(conn, body, key, additions)
        return inserted, len(items) - inserted

    def commit(self, identifier):
        with self.store.connect(True) as conn:
            preview = self.store.get("knowledge_preview", identifier, conn)
            if preview["committed"]:
                return preview["result"]
            if preview["expires"] < now():
                raise ValueError("导入预览已过期，请重新选择文件。")
            if not preview["items"]:
                raise ValueError("没有通过校验的条目，未写入知识库。")
            inserted, merged = self._merge_import(conn, identifier, preview["items"])
            result = {"import_id": identifier, "file": preview["file"], "inserted": inserted, "merged": merged, "invalid": preview["summary"]["invalid"]}
            preview.update(committed=True, result=result, items=[])
            self.store._put(conn, "knowledge_preview", preview)
            self.store._put(conn, "knowledge_import", {**result, "summary": preview["summary"], "errors": preview["errors"]})
            self._organize(conn)
        return result

    def query(self, filters=None, page=1, page_size=30, all_rows=False, *, conn=None, compact=False):
        filters = filters or {}
        clauses, values = ["kind='knowledge_item'"], []
        for field in ("entry_type", "status", "taxonomy_code"):
            if filters.get(field):
                clauses.append(f"json_extract(body,'$.{field}')=?")
                values.append(filters[field])
        if filters.get("pair"):
            clauses.append("lower(IFNULL(json_extract(body,'$.pair'),''))=lower(?)")
            values.append(filters["pair"])
        if filters.get("domain"):
            clauses.append("instr(lower(IFNULL(json_extract(body,'$.domain'),'')),lower(?))>0")
            values.append(filters["domain"])
        if filters.get("q"):
            # Field-scoped literal search across primary fields and preserved source variants
            # prevents false positives against JSON property names like "status" or "false".
            matches = [f"instr(lower(IFNULL(json_extract(body,'$.{field}'),'')),lower(?))>0" for field in _KNOWLEDGE_SEARCH_FIELDS]
            matches.append(
                "EXISTS(SELECT 1 FROM json_each(CASE WHEN json_type(records.body,'$.sources')='array' "
                "THEN json_extract(records.body,'$.sources') ELSE '[]' END) AS src WHERE "
                + " OR ".join(f"instr(lower(IFNULL(json_extract(src.value,'$.{field}'),'')),lower(?))>0" for field in _KNOWLEDGE_SOURCE_FIELDS)
                + ")"
            )
            clauses.append("(" + " OR ".join(matches) + ")")
            values.extend([filters["q"]] * (len(_KNOWLEDGE_SEARCH_FIELDS) + len(_KNOWLEDGE_SOURCE_FIELDS)))
        return self.store.record_page(" AND ".join(clauses), values, "created DESC,rowid DESC", page, page_size,
                                      all_rows=all_rows, fields=_ITEM_LIST_FIELDS if compact else (), conn=conn)

    def rule_summaries(self):
        return self.store.record_page("kind='knowledge_rule'", [], "created DESC,rowid DESC", 1, 50,
                                      all_rows=True, fields=_RULE_LIST_FIELDS)["items"]

    def query_rules(self, filters=None, conn=None):
        filters = filters or {}
        needle = str(filters.get("q") or "").casefold()
        pair = str(filters.get("pair") or "").casefold()
        status = str(filters.get("status") or "")
        code = str(filters.get("taxonomy_code") or "")
        output = []
        for rule in self.store.all("knowledge_rule", conn):
            if status and rule.get("status") != status:
                continue
            if pair and str(rule.get("scope", {}).get("pair") or "").casefold() != pair:
                continue
            if code and rule.get("taxonomy_code") != code:
                continue
            if needle:
                haystack = (
                    rule.get("label"), rule.get("check"), rule.get("limitations"), rule.get("prompt_guidance"),
                    rule.get("taxonomy_code"), rule.get("scope", {}).get("pair"),
                    rule.get("scope", {}).get("domain"),
                )
                if not any(needle in str(value or "").casefold() for value in haystack):
                    continue
            output.append(rule)
        return output

    @staticmethod
    def rules_checklist_package(rules):
        """Export knowledge rules as an inert human QA checklist (never auto-judging)."""
        entries = []
        for index, rule in enumerate(rules or [], start=1):
            if rule.get("status") == "retired" or rule.get("stale"):
                continue
            scope = rule.get("scope") or {}
            prefix = " · ".join(part for part in (scope.get("pair"), scope.get("domain"), rule.get("label") or rule.get("taxonomy_code")) if part)
            text = f"【{prefix}】{rule.get('check', '')}" if prefix else str(rule.get("check") or "")
            if rule.get("limitations"):
                text += f"（边界：{rule['limitations']}）"
            entry = {
                "id": "knowledge-rule-" + str(rule.get("id") or index),
                "taxonomyCode": rule.get("taxonomy_code", ""),
                "text": text[:2000],
                "status": "approved" if rule.get("status") == "active" else "candidate",
                "enabled": False,
                "useInQA": False,
                "useInTranslate": False,
                "category": "qa-checklist",
                "purpose": "人工清单",
                "supportTotal": int(rule.get("support_total", 0)),
                "supportReviewed": int(rule.get("support_reviewed", 0)),
            }
            if scope.get("pair"):
                entry["languagePair"] = scope["pair"]
            if scope.get("domain"):
                entry["domain"] = scope["domain"]
            entries.append(entry)
        return {
            "format": "lm-linguistic-rules",
            "version": 1,
            "purpose": "人工清单",
            "sets": [{
                "id": "translation-knowledge-checklist",
                "name": "翻译错误分类核查人工清单",
                "enabled": False,
                "rules": entries,
            }],
            "honesty": "不能据此自动判定。规则命中仅作人工审校核查提示，不自动判错或改写译文。",
        }

    def review(self, kind, identifier, version, status, reviewer, review_note, taxonomy_code="", prevention=None):
        mapping = KNOWLEDGE_STATUSES if kind == "knowledge_item" else RULE_STATUSES
        if status not in mapping or not normalized(reviewer) or not normalized(review_note):
            raise ValueError("请选择有效状态，并填写复核人和本次复核说明。")
        with self.store.connect(True) as conn:
            item = self.store.get(kind, identifier, conn)
            if item["version"] != version:
                raise Conflict("记录已更新，请重新打开后复核。")
            if item.get("source_case_id"):
                raise ValueError("该条目来自案例库，请在案例库复核原案例后重新整理。")
            if kind == "knowledge_item" and taxonomy_code:
                definition = next((t for t in TAXONOMY if t["code"] == taxonomy_code), None)
                if not definition:
                    raise ValueError("请选择有效的本地分类。")
                item.update(taxonomy_code=taxonomy_code, dimension=definition["dimension"], label=definition["label"],
                            classification_basis="人工复核指定的本地分类；原始标签保留在来源中。", unmapped=False, classification_manual=True)
            if kind == "knowledge_item" and prevention is not None:
                item["prevention"] = prevention
            if kind == "knowledge_rule" and status == "active":
                # Recheck live support inside the transaction, not cached counts.
                reviewed = conn.execute("""SELECT 1 FROM records WHERE kind='knowledge_item'
                    AND id IN (SELECT value FROM json_each(?)) AND json_extract(body,'$.status')='reviewed' LIMIT 1""",
                    [encode(item.get("support_ids", []))]).fetchone()
                if not reviewed:
                    raise ValueError("启用规则前，至少复核一条依据；规则仍是人工核查清单，不自动判错。")
                if item.get("stale"):
                    raise ValueError("规则依据已变化，请先重新整理并复核当前草案。")
            reviews = item.setdefault("reviews", [])
            reviews.append({"time": now(), "reviewer": reviewer, "note": review_note, "requested_status": status, "version": version})
            if kind == "knowledge_item" and status == "reviewed" and item.get("require_second_review"):
                if len(_reviewers_this_round(reviews)) < 2:
                    status = "pending"
            item.update(status=status, reviewer=reviewer, review_note=review_note, version=version + 1)
            self.store._put(conn, kind, item)
            self._organize(conn)
            return self.store.get(kind, identifier, conn)

    def update_rule_spec(self, identifier, version, reviewer, review_note, mitigation_layers=None, prompt_guidance="", detector=None):
        """Author or update engineering mitigation specs on a rule; active rules return to draft."""
        if not normalized(reviewer) or not normalized(review_note):
            raise ValueError("请填写修订人与本次修订说明。")
        layers = list(dict.fromkeys(str(x).strip() for x in (mitigation_layers or []) if str(x).strip()))
        if any(layer not in MITIGATION_LAYERS for layer in layers):
            raise ValueError("干预层级包含无效选项。")
        guidance = str(prompt_guidance or "").strip()[:4000]
        clean_detector = validate_detector(detector)
        with self.store.connect(True) as conn:
            rule = self.store.get("knowledge_rule", identifier, conn)
            if rule["version"] != version:
                raise Conflict("规则已更新，请重新打开后再保存工程规格。")
            layers = layers or recommended_layers(rule.get("taxonomy_code", ""))
            if (layers == (rule.get("mitigation_layers") or recommended_layers(rule.get("taxonomy_code", "")))
                    and guidance == (rule.get("prompt_guidance") or "") and clean_detector == rule.get("detector")):
                return rule
            new_status = "draft" if rule.get("status") == "active" else rule.get("status", "draft")
            reviews = rule.setdefault("reviews", [])
            reviews.append({
                "time": now(), "reviewer": reviewer, "note": review_note,
                "requested_status": new_status, "version": version, "action": "spec_update",
            })
            rule.update(
                mitigation_layers=layers,
                prompt_guidance=guidance,
                detector=clean_detector,
                status=new_status,
                reviewer=reviewer,
                review_note=review_note,
                version=version + 1,
            )
            return self.store._put(conn, "knowledge_rule", rule)

    def dry_run_rule(self, identifier="", detector=None, pair="", taxonomy_code="", only_reviewed=False):
        """Run an offline regression check of a deterministic detector against library items."""
        with self.store.connect() as conn:
            conn.execute("BEGIN")
            rule = self.store.get("knowledge_rule", identifier, conn) if identifier else {}
            detector = detector if detector is not None else rule.get("detector")
            if not detector:
                raise ValueError("请先配置确定性检测器，再执行离线回测。")
            scope = rule.get("scope") or {}
            pair = str(pair or scope.get("pair") or "").strip()
            code = str(taxonomy_code or rule.get("taxonomy_code") or "").strip()
            domain = scope.get("domain")
            items = self._evaluation_items(conn, pair, domain, code, only_reviewed, ordered=True)
            report = dry_run_detector(detector, items)
        report_scope = {"pair": pair, "taxonomy_code": code, "only_reviewed": bool(only_reviewed)}
        if domain is not None:
            report_scope["domain"] = domain
        return {**report, "rule_id": identifier or "", "scope": report_scope}

    @staticmethod
    def _evaluation_items(conn, pair="", domain=None, code="", only_reviewed=False, *, ordered=False):
        fields = ("id", "pair", "domain", "taxonomy_code", "status", "model_reported",
                  "source_text", "translated_text", "corrected_text")
        clauses = [
            "kind='knowledge_item'",
            "IFNULL(json_extract(body,'$.status'),'') != 'deprecated'",
            "IFNULL(json_extract(body,'$.entry_type'),'') NOT IN ('source_note','statistical')",
            "IFNULL(json_extract(body,'$.instance_kind'),'') != 'production'",
        ]
        values = []
        if only_reviewed:
            clauses.append("json_extract(body,'$.status')='reviewed'")
        if pair:
            clauses.append("lower(IFNULL(json_extract(body,'$.pair'),''))=lower(?)")
            values.append(pair)
        if domain is not None:
            # The organizer creates separate groups for exact domain labels, including "".
            clauses.append("IFNULL(json_extract(body,'$.domain'),'')=?")
            values.append(domain)
        if code:
            clauses.append("json_extract(body,'$.taxonomy_code')=?")
            values.append(code)
        projection = ",".join("'$." + field + "'" for field in fields)
        order = " ORDER BY created DESC,rowid DESC" if ordered else ""
        for row in conn.execute(f"SELECT json_extract(body,{projection}) FROM records WHERE " + " AND ".join(clauses) + order, values):
            yield dict(zip(fields, json.loads(row[0])))

    def rule_dry_run_summaries(self, rules, conn=None):
        if conn is None:
            with self.store.connect() as connection:
                return self.rule_dry_run_summaries(rules, connection)
        evaluations = {}
        by_scope = defaultdict(list)
        for rule in rules:
            if not rule.get("detector"):
                continue
            try:
                evaluation = DetectorEvaluation(rule["detector"], max_samples=0)
            except ValueError:
                continue  # Invalid saved detectors retain a null export summary.
            evaluations[rule["id"]] = evaluation
            scope = rule.get("scope") or {}
            pair = (scope.get("pair") or "").strip().translate(_SQLITE_LOWER) or None
            code = (rule.get("taxonomy_code") or "").strip() or None
            by_scope[(pair, scope.get("domain"), code)].append(evaluation)
        if not by_scope:
            return {}
        # Filter shared dimensions in SQL. Old rules with a missing dimension
        # use a wildcard; even those groups share the same pass through the corpus.
        filters = [values[0] if len(set(values)) == 1 else None for values in zip(*by_scope)]
        masks = {tuple(value is not None for value in scope) for scope in by_scope}
        for item in self._evaluation_items(conn, *filters):
            scope = ((item["pair"] or "").translate(_SQLITE_LOWER), item["domain"] or "", item["taxonomy_code"] or "")
            for mask in masks:
                key = tuple(value if use else None for value, use in zip(scope, mask))
                for evaluation in by_scope.get(key, ()):
                    evaluation.add(item)
        return {identifier: evaluation.summary() for identifier, evaluation in evaluations.items()}

    def _records_by_ids(self, conn, kind, identifiers):
        found = {}
        for start in range(0, len(identifiers), 400):
            chunk = identifiers[start:start + 400]
            marks = ",".join("?" * len(chunk))
            for row in conn.execute(f"SELECT id, body FROM records WHERE kind=? AND id IN ({marks})", [kind, *chunk]):
                found[row[0]] = json.loads(row[1])
        return [found[identifier] for identifier in identifiers if identifier in found]

    @staticmethod
    def _organize_index(conn):
        """Keep only sync, grouping and classification fields, including for unkeyed items."""
        paths = ",".join("'$." + field + "'" for field in _ORGANIZE_FIELDS)
        rows = conn.execute(f"""SELECT COALESCE(fingerprint,rowid), json_extract(body,{paths})
            FROM records WHERE kind='knowledge_item'""")
        return {key: dict(zip(_ORGANIZE_FIELDS, json.loads(data))) for key, data in rows}

    @staticmethod
    def _ordered_knowledge_items(conn, prior):
        # Sync can add records within the same second. Include them in SQLite's
        # creation/rowid order so the examples and tie-breaking remain stable.
        return [prior[row[0]] for row in conn.execute("""SELECT COALESCE(fingerprint,rowid)
            FROM records WHERE kind='knowledge_item' ORDER BY created DESC,rowid DESC""")]

    def _sync_cases(self, conn, prior):
        # A matching case version cannot change the synced knowledge item.
        rows = conn.execute("""SELECT id, json_extract(body,'$.version') FROM records
            WHERE kind='case' ORDER BY created DESC, rowid DESC""").fetchall()
        needed = [case_id for case_id, version in rows
                  if version is None or prior.get("case:" + case_id, {}).get("source_case_version") != version]
        for case in self._records_by_ids(conn, "case", needed):
            key = "case:" + case["id"]
            old = self.store.get("knowledge_item", prior[key]["id"], conn) if key in prior else {}
            classification = classify_case(case["error_type"])
            basis = case.get("analysis_basis", "suggestion")
            # The instance is a source-grounded pair; its analysis and prevention
            # advice keep their own provenance so suggestions are never shown as the source's view.
            analysis_label = {"source": "来源分析", "manual": "人工分析"}.get(basis, "自动建议")
            prior[key] = self.store._put(conn, "knowledge_item", {**old, **classification, "entry_type": "reported",
                "pair": case["source_lang"].lower() + ">" + case["target_lang"].lower(),
                **{k: case.get(k, "") for k in ("source_lang", "target_lang", "source_text", "translated_text", "corrected_text", "prevention", "source_title", "source_url")},
                "explanation": case.get("error_analysis", ""), "analysis_basis": basis, "analysis_label": analysis_label,
                "domain": case["content_type"], "model_reported": case.get("model_name", ""),
                "error_l1": case["error_type"], "error_l2": "",
                "citation_kind": "正文证据案例" if basis in ("source", "manual") else "正文证据案例（分析为" + analysis_label + "）",
                "severity_original": "未知", "frequency": "未知",
                "intake_version": "case-library", "source_case_id": case["id"], "source_case_version": case["version"],
                "status": {"verified": "reviewed", "rejected": "deprecated"}.get(case["status"], "pending"),
                "evidence_verified": case["status"] == "verified", "version": old.get("version", 0) + 1,
                "reviews": [], "sources": [{"source_title": e["title"], "source_url": e["url"], "article_id": e["article_id"], "entry_type": "reported", "citation_kind": "正文证据案例"} for e in case["evidence"]]}, key)

    def _lead_articles(self, conn):
        """Stream short excerpts instead of retaining every full page and candidate."""
        # Cast to BLOB when probing for NUL bytes: SQLite <= 3.40 text `instr(x, char(0))`
        # stops at C-string terminators and returns 0, which previously truncated text at NUL.
        rows = conn.execute("""SELECT CASE
                WHEN instr(lower(body),'\\u0000')>0 OR instr(CAST(json_extract(body,'$.text') AS BLOB),X'00')>0
                THEN json_remove(body,'$.structured')
                ELSE json_remove(json_set(body,'$.text',substr(json_extract(body,'$.text'),1,1500)),'$.structured')
            END
            FROM records WHERE kind='article'
            AND (
                json_extract(body,'$.status') IN ('lead','extract_error')
                OR (
                    json_extract(body,'$.status')='collected'
                    AND EXISTS (
                        SELECT 1 FROM records k
                        WHERE k.kind='knowledge_item'
                        AND k.fingerprint=('article:' || records.id)
                        AND COALESCE(json_extract(k.body,'$.status'),'') != 'deprecated'
                    )
                )
            )
            AND (IFNULL(json_extract(body,'$.text'),'') != '' OR instr(lower(body),'\\u0000')>0)
            ORDER BY created DESC,rowid DESC""")
        for row in rows:
            # SQLite substr stops at NUL; preserve Python slicing for that rare
            # input rather than silently shortening a cached source excerpt.
            yield json.loads(row[0])

    def _sync_leads(self, conn, prior):
        # Index only successful cached bodies. No interpretation, invented
        # sentence pairs, inferred models or percentages are produced here.
        for article in self._lead_articles(conn):
            if not article.get("text") or article.get("status") not in ("lead", "extract_error", "collected"):
                continue
            key = "article:" + article["id"]
            old = prior.get(key, {})
            if article["status"] == "collected":
                if old and old["status"] != "deprecated":
                    old = self.store.get("knowledge_item", old["id"], conn)
                    old.update(status="deprecated", version=old["version"] + 1, review_note="来源已提取证据案例；保留原研究线索。")
                    prior[key] = self.store._put(conn, "knowledge_item", old, key)
                continue
            if old.get("source_content_hash") == article.get("content_hash"):
                continue
            if old:
                old = self.store.get("knowledge_item", old["id"], conn)
            body = {**old, "entry_type": "source_note", "status": "pending", "version": old.get("version", 0) + 1,
                "pair": "unknown>unknown", "source_lang": "unknown", "target_lang": "unknown", "domain": "待判断",
                "source_text": "", "translated_text": "", "corrected_text": "", "prevention": "", "explanation": article["text"][:1500],
                "source_title": article["title"], "source_url": article["url"], "source_article_id": article["id"],
                "source_content_hash": article.get("content_hash"), "evidence_verified": False, "model_reported": "",
                "error_l1": "", "error_l2": "", "taxonomy_code": "", "dimension": "", "unmapped": True,
                "classification_basis": "已读取正文的研究线索；尚无完整句对，不能算作错误实例。", "citation_kind": "缓存正文线索",
                "reviews": [], "sources": [{"source_title": article["title"], "source_url": article["url"], "article_id": article["id"],
                    "entry_type": "source_note", "citation_kind": "缓存正文线索", "record_date": article.get("published_date", "")}]}
            prior[key] = self.store._put(conn, "knowledge_item", body, key)

    def _refresh_classifications(self, conn, items):
        keys = ("taxonomy_code", "dimension", "label", "classification_basis", "unmapped")
        proposals = {}
        for item in items:
            if item.get("classification_manual") or item["entry_type"] == "source_note" or not (item.get("error_l1") or item.get("error_l2")):
                continue
            from_case = bool(item.get("source_case_id"))
            l1 = (item.get("error_type") if from_case else "") or item.get("error_l1") or ""
            l2 = item.get("error_l2") or ""
            key = (from_case, l1, l2)
            if key not in proposals:
                proposals[key] = classify_case(l1) if from_case else classify(l1, l2)
            proposed = proposals[key]
            if all(item.get(key) == proposed.get(key) for key in keys):
                continue
            body = self.store.get("knowledge_item", item["id"], conn)
            history = body.setdefault("classification_history", [])
            history.append({"time": now(), "version": body["version"], **{key: body.get(key) for key in keys}})
            del history[:-50]
            body.update(proposed, version=body["version"] + 1)
            self.store._put(conn, "knowledge_item", body)
            item.update(proposed, version=body["version"])

    def organize(self, automatic=False, *, conn=None):
        if conn is not None:
            return self._organize(conn, automatic)
        if automatic:
            config = self.settings()
            if not config["enabled"] or not config.get("next_run") or config["next_run"] > now():
                return None
        with self.store.connect(True) as conn:
            return self._organize(conn, automatic)

    def _organize(self, conn, automatic=False):
        if automatic:
            config = self.settings(conn)
            if not config["enabled"] or not config.get("next_run") or config["next_run"] > now():
                return None
            config["next_run"] = (datetime.now(timezone.utc) + timedelta(minutes=config["interval_minutes"])).isoformat(timespec="seconds")
            self._settings(conn, config)
        prior = self._organize_index(conn)
        self._sync_cases(conn, prior)
        self._sync_leads(conn, prior)
        items = self._ordered_knowledge_items(conn, prior)
        self._refresh_classifications(conn, items)
        signature = digest([[i["id"], i["version"], i["status"], i.get("taxonomy_code")] for i in sorted(items, key=lambda i: i["id"])])
        # Recheck old model summaries once without changing the evidence
        # signature (and therefore the approval) of otherwise identical rules.
        signature = digest([signature, TAXONOMY, "declared-models-v1"])
        previous = conn.execute("SELECT body FROM records WHERE kind='knowledge_cycle' ORDER BY created DESC,rowid DESC LIMIT 1").fetchone()
        previous = json.loads(previous[0]) if previous else {}
        if previous.get("signature") == signature:
            return {**previous, "unchanged": True}
        summary = self._build_rules(conn, items)
        return self.store._put(conn, "knowledge_cycle", {"signature": signature, "automatic": automatic, "total": len(items), **summary,
            "unmapped": sum(bool(i.get("unmapped")) for i in items), "status": "completed", "llm_calls": 0})

    def _build_rules(self, conn, items):
        """Regenerate draft QA checklists for each (pair, domain, taxonomy) group; mark vanished groups stale."""
        groups = defaultdict(list)
        for item in items:
            if item["status"] != "deprecated" and item["entry_type"] not in ("source_note", "statistical") and not item.get("unmapped") and item.get("taxonomy_code"):
                groups[(item["pair"], item.get("domain") or "", item["taxonomy_code"])].append(item)
        definitions = {t["code"]: t for t in TAXONOMY}
        fields = ("id", "group_key", "status", "stale", "support_signature", "models_reported")
        overview = self.store.record_page("kind='knowledge_rule'", [], "rowid", 1, 50,
                                          all_rows=True, fields=fields, conn=conn)
        existing = {r["group_key"]: r for r in overview["items"]}
        draft_count = changed = 0
        for scope, support in sorted(groups.items()):
            key = digest(scope)
            prior = existing.pop(key, {})
            definition = definitions[scope[2]]
            signature = digest([definition, sorted([i["id"], i["version"], i["status"]] for i in support)])
            models = Counter(model for i in support if (model := declared_model(i["entry_type"], i.get("model_reported"))))
            reported = dict(models.most_common(10))
            if prior.get("support_signature") != signature or prior.get("stale"):
                # Only changed groups need examples, citations, preventive advice
                # and the full authored rule (including its approval history).
                body = self.store.get("knowledge_rule", prior["id"], conn) if prior else {}
                support = self._records_by_ids(conn, "knowledge_item", [i["id"] for i in support])
                prior = self._write_rule(conn, key, body, definition, scope, support, signature, reported)
                changed += 1
            elif (prior.get("models_reported") or {}) != reported:
                body = self.store.get("knowledge_rule", prior["id"], conn)
                body.update(models_reported=reported, version=body["version"] + 1)
                self.store._put(conn, "knowledge_rule", body)
                changed += 1
            draft_count += prior["status"] == "draft"
        for prior in existing.values():
            if not prior.get("stale"):
                body = self.store.get("knowledge_rule", prior["id"], conn)
                body.update(stale=True, status="draft" if body["status"] == "active" else body["status"],
                            support_total=0, support_reviewed=0, support_ids=[], version=body["version"] + 1)
                self.store._put(conn, "knowledge_rule", body)
                changed += 1
        return {"rules": len(groups), "draft_rules": draft_count, "changed_rules": changed}

    def _write_rule(self, conn, group_key, prior, definition, scope, support, support_signature, models_reported):
        pair, domain, code = scope
        # Any changed evidence sends enabled rules back to draft. This
        # prevents an old approval being carried into new generalizations.
        status = "draft" if prior.get("status") == "active" else prior.get("status", "draft")
        prioritized = sorted(support, key=lambda i: (i["status"] != "reviewed", i.get("entry_type") != "reported"))
        preventions = list(dict.fromkeys(
            normalized(i.get("prevention", "")) for i in prioritized if normalized(i.get("prevention", ""))
        ))[:5]
        contrastive = [
            {k: i.get(k, "") for k in ("id", "source_text", "translated_text", "corrected_text", "explanation", "model_reported", "entry_type", "status")}
            for i in prioritized
            if str(i.get("source_text") or "").strip()
            and str(i.get("translated_text") or "").strip()
            and str(i.get("corrected_text") or "").strip()
            and normalized(i.get("corrected_text", "")) != normalized(i.get("translated_text", ""))
        ][:5]
        rule = {**prior, "group_key": group_key, "support_signature": support_signature,
            "scope": {"pair": pair, "domain": domain}, "taxonomy_code": code,
            "dimension": definition["dimension"], "label": definition["label"], "check": definition["check"], "limitations": definition["limitations"],
            "support_ids": sorted(i["id"] for i in support), "support_total": len(support), "support_reviewed": sum(i["status"] == "reviewed" for i in support),
            "reported_total": sum(i["entry_type"] == "reported" for i in support), "reconstructed_total": sum(i["entry_type"] in ("reconstructed", "pattern") for i in support),
            "observed_total": sum(i["entry_type"] == "observed" for i in support),
            "sources": sorted({s.get("source_url", "") for i in support for s in i.get("sources", []) if s.get("source_url")}),
            "examples": [{k: i.get(k, "") for k in ("id", "source_text", "translated_text", "corrected_text", "entry_type", "status")} for i in support[:3]],
            "prevention_digest": preventions,
            "models_reported": models_reported,
            "contrastive_examples": contrastive,
            "mitigation_layers": prior.get("mitigation_layers") or recommended_layers(code),
            "prompt_guidance": prior.get("prompt_guidance", ""),
            "detector": prior.get("detector", None),
            "status": status, "stale": False, "version": prior.get("version", 0) + 1, "reviews": prior.get("reviews", []),
            "basis": "本地分类配置生成的人工 QA 核查清单；支持数不是错误频率。"}
        return self.store._put(conn, "knowledge_rule", rule, group_key)

    def dashboard(self, compact=False):
        with self.store.connect() as conn:
            conn.execute("BEGIN")
            # Accumulate the counts and distinct families without retaining every row.
            fields = ("status", "entry_type", "pair", "taxonomy_code", "source_text", "unmapped")
            projection = ",".join("'$." + field + "'" for field in fields)
            rows = conn.execute("SELECT json_extract(body," + projection + "),"
                "json_type(body,'$.source_text') "
                "FROM records WHERE kind='knowledge_item' ORDER BY created DESC,rowid DESC")
            statuses, entry_types, totals, reviewed = Counter(), Counter(), Counter(), Counter()
            families = defaultdict(set)
            unmapped = 0
            for data, source_type in rows:
                status, entry_type, pair, code, source, needs_mapping = json.loads(data)
                statuses[status] += 1
                entry_types[entry_type] += 1
                unmapped += bool(needs_mapping)
                if status != "deprecated" and entry_type != "source_note":
                    totals[pair] += 1
                    reviewed[pair] += status == "reviewed"
                    families[pair].add((code, family(source if source_type is not None else "")))
            rule_counts = conn.execute("SELECT count(*),"
                "COALESCE(sum(json_extract(body,'$.status')='active'),0) "
                "FROM records WHERE kind='knowledge_rule'").fetchone()
            rules = [] if compact else [json.loads(row[0]) for row in conn.execute(
                "SELECT body FROM records WHERE kind='knowledge_rule' "
                "ORDER BY json_extract(body,'$.support_total') DESC,json_extract(body,'$.label'),"
                "created DESC,rowid DESC LIMIT 50")]
            config = self.settings(conn)
            cycles = [json.loads(r[0]) for r in conn.execute("SELECT body FROM records WHERE kind='knowledge_cycle' ORDER BY created DESC,rowid DESC LIMIT 10")]
            imports = [] if compact else [json.loads(r[0]) for r in conn.execute("SELECT body FROM records WHERE kind='knowledge_import' ORDER BY created DESC,rowid DESC LIMIT 10")]
            health = [json.loads(row[0]) for row in conn.execute(
                "SELECT body FROM records WHERE kind='knowledge_source_health' ORDER BY created DESC,rowid DESC LIMIT 50")]
        target = config["pair_target"]
        coverage = [{"pair": pair, "total": totals[pair], "reviewed": reviewed[pair], "target": target,
                     "deficit": max(0, target - reviewed[pair]), "pattern_families": len(families[pair])}
                    for pair in sorted(totals)]
        return {"counts": {"total": statuses.total(), **{key: statuses[key] for key in KNOWLEDGE_STATUSES}, "rules": rule_counts[0], "active_rules": rule_counts[1]},
                "entry_types": dict(entry_types), "coverage": coverage, "settings": config, "taxonomy": TAXONOMY,
                "rules": rules, "cycles": cycles, "last_cycle": cycles[0] if cycles else None,
                "imports": imports, "unmapped": unmapped, "source_health": health,
                "entry_type_labels": ENTRY_TYPES, "status_labels": KNOWLEDGE_STATUSES, "rule_status_labels": RULE_STATUSES}

    def coverage_plan(self, pair, use_llm=False):
        # Validate without guessing what a multilingual reference row means.
        Plan.pairs([pair])
        name = "覆盖缺口 · " + pair
        existing = next((p for p in self.store.all("plan") if p["name"] == name and p["use_llm"] == use_llm and not p["enabled"]), None)
        if existing:
            return existing
        return self.store.save_plan(Plan(name=name, enabled=False, language_pairs=[pair],
            keywords=[f'"{pair}" translation error mistranslation', f'"{pair}" hallucination translation'],
            search="gdelt", use_llm=use_llm, max_pages=10, max_cases=30, max_llm_calls=3 if use_llm else 0))

    def source_plan(self, use_llm=False):
        """Curated reference links form a bounded source plan, initially manual."""
        from urllib.parse import urlsplit
        urls = Counter()
        # Project only status and sources; source bodies can be large.
        with self.store.connect() as conn:
            rows = conn.execute("SELECT json_extract(body,'$.status'), json_extract(body,'$.sources') "
                                "FROM records WHERE kind='knowledge_item'").fetchall()
        for status, sources in rows:
            if status == "deprecated":
                continue
            for source in json.loads(sources or "[]"):
                url = source.get("source_url", "")
                if not url or url.lower().endswith(".pdf"):
                    continue
                host = urlsplit(url).hostname or ""
                if host in ("themqm.org", "www.themqm.org", "themqm.info") or host.endswith("wikipedia.org"):
                    continue
                if source.get("entry_type") in ("reported", "statistical"):
                    urls[url] += 1
        # Leave most of each round's page budget available for newly discovered
        # RSS articles rather than exhausting it on fixed reference pages.
        selected = [url for url, _ in urls.most_common(3)]
        name = "参考来源监测 · " + ("API 辅助提取" if use_llm else "免模型采集")
        existing = next((p for p in self.store.all("plan") if p["name"] == name and not p["enabled"]), None)
        if existing:
            return existing
        return self.store.save_plan(Plan(name=name, search="none", keywords=[], enabled=False, page_urls=selected,
            feed_urls=["https://legendsoflocalization.com/feed/"],
            use_llm=use_llm, max_pages=10, max_cases=30, max_llm_calls=3 if use_llm else 0, revisit=use_llm, interval_minutes=1440))

    def record_source(self, url, error="", seconds=0):
        from urllib.parse import urlsplit
        host = urlsplit(url).hostname or ""
        with self.store.connect(True) as conn:
            row = conn.execute("SELECT body FROM records WHERE kind='knowledge_source_health' AND fingerprint=?", [host]).fetchone()
            prior = json.loads(row[0]) if row else {"host": host, "successes": 0, "failures": 0, "consecutive_failures": 0}
            if error:
                prior["failures"] += 1
                prior["consecutive_failures"] += 1
                backoff = max(seconds, min(86400, 60 * 2 ** min(prior["consecutive_failures"], 10)))
                prior.update(last_error=error[:500], next_attempt=(datetime.now(timezone.utc) + timedelta(seconds=backoff)).isoformat(timespec="seconds"))
            else:
                prior["successes"] += 1
                prior.update(consecutive_failures=0, last_error="", next_attempt=None, last_success=now())
            return self.store._put(conn, "knowledge_source_health", prior, host)

    def source_cooldown(self, url):
        from urllib.parse import urlsplit
        host = urlsplit(url).hostname or ""
        with self.store.connect() as conn:
            row = conn.execute("SELECT body FROM records WHERE kind='knowledge_source_health' AND fingerprint=?", [host]).fetchone()
        value = json.loads(row[0]) if row else {}
        return value.get("next_attempt") if value.get("next_attempt") and value["next_attempt"] > now() else None
