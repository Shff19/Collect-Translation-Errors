"""A separate, reviewable knowledge layer; never promotes workbook rows to cases."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from .rules_engine import DETECTOR_MODES, dry_run_detector, validate_detector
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
)


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def family(text):
    """A diversity hint: number substitutions do not constitute new phenomena."""
    return re.sub(r"\d+(?:[.,]\d+)*", "#", normalized(text).casefold())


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
        with self.store.connect(True) as conn:
            # Drop abandoned previews so uploaded workbook contents do not persist indefinitely.
            conn.execute("DELETE FROM records WHERE kind='knowledge_preview' AND json_extract(body,'$.committed')=0 AND json_extract(body,'$.expires')<?", [now()])
            existing = {row[0] for row in conn.execute("SELECT fingerprint FROM records WHERE kind='knowledge_item'")}
        keys = [self.import_key(item) for item in items]
        summary = {**parsed.get("summary", {}), "valid": len(items), "invalid": len(parsed.get("errors", [])),
                   "entry_types": dict(Counter(item["entry_type"] for item in items)),
                   "duplicates": len(keys) - len(set(keys) - existing), "unmapped": sum(item["unmapped"] for item in items),
                   "file": filename, "file_sha256": hashlib.sha256(content).hexdigest()}
        saved = self.store.put("knowledge_preview", {"file": filename, "items": items, "summary": summary,
            "errors": parsed.get("errors", []), "committed": False, "expires": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(timespec="seconds")})
        return {"preview_id": saved["id"], "summary": summary, "errors": saved["errors"][:100], "samples": items[:8], "can_commit": bool(items)}

    @staticmethod
    def import_key(item):
        # A source pair and original phrase identify a knowledge item. Preserve
        # differing outputs and citation kinds as separate provenance records.
        return digest([item["pair"].casefold(), normalized(item.get("source_text", ""))])

    @staticmethod
    def high_risk(item):
        return bool(re.search("医疗|医药|健康|法律|合同|金融|财会|安全|专利", item.get("domain", ""))
                    and item.get("severity_original", "") in ("致命", "严重"))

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
            "error_l1": classification.get("dimension", ""),
            "error_l2": classification.get("label", ""),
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
        source_entry = {
            "entry_type": "observed",
            "source_text": source_text,
            "translated_text": translated_text,
            "corrected_text": corrected_text,
            "explanation": explanation,
            "model_reported": model_reported,
            "domain": domain,
            "error_l1": item["error_l1"],
            "error_l2": item["error_l2"],
            "citation_kind": "实测 LLM 观察记录",
            "recorded_at": now(),
        }
        with self.store.connect(True) as conn:
            row = conn.execute("SELECT body FROM records WHERE kind='knowledge_item' AND fingerprint=?", [key]).fetchone()
            if row:
                body = json.loads(row[0])
                sources = body.setdefault("sources", [])
                sources.append(source_entry)
                body["version"] += 1
                body["require_second_review"] = body.get("require_second_review", False) or item["require_second_review"]
                body["conflicting_sources"] = len({digest([s.get("entry_type"), s.get("translated_text"), s.get("corrected_text"), s.get("error_l2")]) for s in sources}) > 1
                saved = self.store._put(conn, "knowledge_item", body, key)
                inserted = False
            else:
                body = {**item, "sources": [source_entry], "conflicting_sources": False}
                saved = self.store._put(conn, "knowledge_item", body, key)
                inserted = True
        self.organize()
        return {"item": saved, "inserted": inserted}

    def commit(self, identifier):
        with self.store.connect(True) as conn:
            preview = self.store.get("knowledge_preview", identifier, conn)
            if preview["committed"]:
                return preview["result"]
            if preview["expires"] < now():
                raise ValueError("导入预览已过期，请重新选择文件。")
            if not preview["items"]:
                raise ValueError("没有通过校验的条目，未写入知识库。")
            inserted = merged = 0
            for item in preview["items"]:
                key = self.import_key(item)
                source = {**{k: v for k, v in item.items() if k not in ("id", "created", "updated", "status", "version", "reviews", "sources")}, **item.get("provenance", {}),
                    "import_id": identifier, "source_text": item.get("source_text", ""), "translated_text": item.get("translated_text", ""),
                    "corrected_text": item.get("corrected_text", ""), "explanation": item.get("explanation", ""),
                    "error_l1": item.get("error_l1", ""), "error_l2": item.get("error_l2", ""), "domain": item.get("domain", "")}
                row = conn.execute("SELECT body FROM records WHERE kind='knowledge_item' AND fingerprint=?", [key]).fetchone()
                if row:
                    body = json.loads(row[0])
                    sources = body.setdefault("sources", [])
                    identity = (source.get("file_sha256"), source.get("sheet"), source.get("row"))
                    if not any((s.get("file_sha256"), s.get("sheet"), s.get("row")) == identity for s in sources):
                        sources.append(source)
                        body["version"] += 1
                        body["require_second_review"] = body.get("require_second_review", False) or self.high_risk(item)
                        if body.get("require_second_review") and body.get("status") == "reviewed":
                            reviews = body.get("reviews") or []
                            reset = max((idx + 1 for idx, r in enumerate(reviews) if r.get("requested_status") in ("pending", "deprecated")), default=0)
                            approved = {
                                str(r.get("reviewer") or "").casefold()
                                for r in reviews[reset:]
                                if r.get("requested_status") == "reviewed" and str(r.get("reviewer") or "").strip()
                            }
                            if len(approved) < 2:
                                body["status"] = "pending"
                        body["conflicting_sources"] = len({digest([s.get("entry_type"), s.get("translated_text"), s.get("corrected_text"), s.get("error_l2")]) for s in sources}) > 1
                        # Never overwrite human decisions when a new file agrees or conflicts.
                        self.store._put(conn, "knowledge_item", body, key)
                    merged += 1
                else:
                    body = {**item, "sources": [source], "import_id": identifier, "evidence_verified": False,
                            "reviewer": "", "review_note": "", "conflicting_sources": False}
                    self.store._put(conn, "knowledge_item", body, key)
                    inserted += 1
            result = {"import_id": identifier, "file": preview["file"], "inserted": inserted, "merged": merged, "invalid": preview["summary"]["invalid"]}
            preview.update(committed=True, result=result, items=[])
            self.store._put(conn, "knowledge_preview", preview)
            self.store._put(conn, "knowledge_import", {**result, "summary": preview["summary"], "errors": preview["errors"]})
        self.organize()
        return result

    def query(self, filters=None, page=1, page_size=30, all_rows=False):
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
        with self.store.connect() as conn:
            where = " AND ".join(clauses)
            total = conn.execute("SELECT count(*) FROM records WHERE " + where, values).fetchone()[0]
            sql = "SELECT body FROM records WHERE " + where + " ORDER BY created DESC,rowid DESC"
            args = list(values)
            if not all_rows:
                sql += " LIMIT ? OFFSET ?"
                args += [page_size, (page - 1) * page_size]
            items = [json.loads(row[0]) for row in conn.execute(sql, args)]
        return {"items": items, "total": total, "page": page, "page_size": page_size}

    def query_rules(self, filters=None):
        filters = filters or {}
        needle = str(filters.get("q") or "").casefold()
        pair = str(filters.get("pair") or "").casefold()
        status = str(filters.get("status") or "")
        code = str(filters.get("taxonomy_code") or "")
        output = []
        for rule in self.store.all("knowledge_rule"):
            if status and rule.get("status") != status:
                continue
            if pair and str(rule.get("scope", {}).get("pair") or "").casefold() != pair:
                continue
            if code and rule.get("taxonomy_code") != code:
                continue
            if needle:
                haystack = (
                    rule.get("label"), rule.get("check"), rule.get("limitations"),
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
            if rule.get("status") == "retired":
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
                supporters = [self.store.get("knowledge_item", i, conn) for i in item.get("support_ids", [])]
                if not any(s["status"] == "reviewed" for s in supporters):
                    raise ValueError("启用规则前，至少复核一条依据；规则仍是人工核查清单，不自动判错。")
                if item.get("stale"):
                    raise ValueError("规则依据已变化，请先重新整理并复核当前草案。")
            reviews = item.setdefault("reviews", [])
            reviews.append({"time": now(), "reviewer": reviewer, "note": review_note, "requested_status": status, "version": version})
            if kind == "knowledge_item" and status == "reviewed" and item.get("require_second_review"):
                reset = max((index + 1 for index, r in enumerate(reviews) if r["requested_status"] in ("pending", "deprecated")), default=0)
                approved = {r["reviewer"].casefold() for r in reviews[reset:] if r["requested_status"] == "reviewed"}
                if len(approved) < 2:
                    status = "pending"
            item.update(status=status, reviewer=reviewer, review_note=review_note, version=version + 1)
            saved = self.store._put(conn, kind, item)
        self.organize()
        return saved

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
            new_status = "draft" if rule.get("status") == "active" else rule.get("status", "draft")
            reviews = rule.setdefault("reviews", [])
            reviews.append({
                "time": now(), "reviewer": reviewer, "note": review_note,
                "requested_status": new_status, "version": version, "action": "spec_update",
            })
            rule.update(
                mitigation_layers=layers or recommended_layers(rule.get("taxonomy_code", "")),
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
        rule = self.store.get("knowledge_rule", identifier) if identifier else None
        eff_detector = detector if detector is not None else (rule.get("detector") if rule else None)
        if not eff_detector:
            raise ValueError("请先配置确定性检测器，再执行离线回测。")
        eff_pair = str(pair or (rule.get("scope", {}).get("pair") if rule else "") or "").strip()
        eff_code = str(taxonomy_code or (rule.get("taxonomy_code") if rule else "") or "").strip()
        clauses = [
            "kind='knowledge_item'",
            "IFNULL(json_extract(body,'$.status'),'') != 'deprecated'",
            "IFNULL(json_extract(body,'$.entry_type'),'') NOT IN ('source_note','statistical')",
        ]
        values = []
        if only_reviewed:
            clauses.append("json_extract(body,'$.status')='reviewed'")
        if eff_pair:
            clauses.append("lower(IFNULL(json_extract(body,'$.pair'),''))=lower(?)")
            values.append(eff_pair)
        if eff_code:
            clauses.append("json_extract(body,'$.taxonomy_code')=?")
            values.append(eff_code)
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT body FROM records WHERE " + " AND ".join(clauses) + " ORDER BY created DESC, rowid DESC",
                values,
            ).fetchall()
        items = [json.loads(row[0]) for row in rows]
        report = dry_run_detector(eff_detector, items)
        return {
            **report,
            "rule_id": identifier or "",
            "scope": {"pair": eff_pair, "taxonomy_code": eff_code, "only_reviewed": bool(only_reviewed)},
        }

    def _records_by_ids(self, conn, kind, identifiers):
        found = {}
        for start in range(0, len(identifiers), 400):
            chunk = identifiers[start:start + 400]
            marks = ",".join("?" * len(chunk))
            for row in conn.execute(f"SELECT id, body FROM records WHERE kind=? AND id IN ({marks})", [kind, *chunk]):
                found[row[0]] = json.loads(row[1])
        return [found[identifier] for identifier in identifiers if identifier in found]

    def _ordered_knowledge_items(self, conn, prior):
        """Reuse bodies decoded for the fingerprint map; keep created/rowid order."""
        rows = conn.execute(
            "SELECT fingerprint, rowid FROM records WHERE kind='knowledge_item' ORDER BY created DESC, rowid DESC").fetchall()
        missing = [rowid for fingerprint, rowid in rows if fingerprint is None or fingerprint not in prior]
        bodies = {}
        for start in range(0, len(missing), 400):
            chunk = missing[start:start + 400]
            marks = ",".join("?" * len(chunk))
            bodies.update({row[0]: json.loads(row[1]) for row in conn.execute(
                f"SELECT rowid, body FROM records WHERE rowid IN ({marks})", chunk)})
        return [prior[fingerprint] if fingerprint is not None and fingerprint in prior else bodies[rowid]
                for fingerprint, rowid in rows]

    def _sync_cases(self, conn, prior):
        # `prior` maps fingerprint -> knowledge item body, loaded once per cycle.
        # A matching case version cannot change the synced knowledge item.
        rows = conn.execute("""SELECT id, json_extract(body,'$.version') FROM records
            WHERE kind='case' ORDER BY created DESC, rowid DESC""").fetchall()
        needed = [case_id for case_id, version in rows
                  if version is None or prior.get("case:" + case_id, {}).get("source_case_version") != version]
        for case in self._records_by_ids(conn, "case", needed):
            key = "case:" + case["id"]
            old = prior.get(key, {})
            if old.get("source_case_version") == case["version"]:
                continue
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
                    old.update(status="deprecated", version=old["version"] + 1, review_note="来源已提取证据案例；保留原研究线索。")
                    prior[key] = self.store._put(conn, "knowledge_item", old, key)
                continue
            if old.get("source_content_hash") == article.get("content_hash"):
                continue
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

    def _refresh_classifications(self, conn, items=None):
        keys = ("taxonomy_code", "dimension", "label", "classification_basis", "unmapped")
        for item in self.store.all("knowledge_item", conn) if items is None else items:
            if item.get("classification_manual") or item["entry_type"] == "source_note" or not (item.get("error_l1") or item.get("error_l2")):
                continue
            proposed = classify_case(item["error_type"] if "error_type" in item else item["error_l1"]) if item.get("source_case_id") else classify(item.get("error_l1", ""), item.get("error_l2", ""))
            if all(item.get(key) == proposed.get(key) for key in keys):
                continue
            history = item.setdefault("classification_history", [])
            history.append({"time": now(), "version": item["version"], **{key: item.get(key) for key in keys}})
            del history[:-50]
            item.update(proposed, version=item["version"] + 1)
            item.update(self.store._put(conn, "knowledge_item", item))

    def organize(self, automatic=False):
        if automatic:
            config = self.settings()
            if not config["enabled"] or not config.get("next_run") or config["next_run"] > now():
                return None
        with self.store.connect(True) as conn:
            config = self.settings(conn)
            if automatic and (not config["enabled"] or not config.get("next_run") or config["next_run"] > now()):
                return None
            if automatic:
                # Only a scheduled cycle advances the timer; manual calls after a
                # collection or review must not push the next scheduled run back.
                config["next_run"] = (datetime.now(timezone.utc) + timedelta(minutes=config["interval_minutes"])).isoformat(timespec="seconds") if config["enabled"] else None
                self._settings(conn, config)
            # One fingerprint map replaces a query per case and per article.
            prior = {row[0]: json.loads(row[1]) for row in conn.execute(
                "SELECT fingerprint, body FROM records WHERE kind='knowledge_item' AND fingerprint IS NOT NULL")}
            self._sync_cases(conn, prior)
            self._sync_leads(conn, prior)
            items = self._ordered_knowledge_items(conn, prior)
            self._refresh_classifications(conn, items)
            signature = digest([[i["id"], i["version"], i["status"], i.get("taxonomy_code")] for i in sorted(items, key=lambda i: i["id"])])
            signature = digest([signature, TAXONOMY])
            previous = conn.execute("SELECT body FROM records WHERE kind='knowledge_cycle' ORDER BY created DESC,rowid DESC LIMIT 1").fetchone()
            previous = json.loads(previous[0]) if previous else {}
            if previous.get("signature") == signature:
                return {**previous, "unchanged": True}
            summary = self._build_rules(conn, items)
            return self.store._put(conn, "knowledge_cycle", {"signature": signature, "automatic": automatic, "total": len(items), **summary,
                "unmapped": sum(i.get("unmapped", False) for i in items), "status": "completed", "llm_calls": 0})

    def _build_rules(self, conn, items):
        """Regenerate draft QA checklists for each (pair, domain, taxonomy) group; mark vanished groups stale."""
        groups = defaultdict(list)
        for item in items:
            if item["status"] != "deprecated" and item["entry_type"] not in ("source_note", "statistical") and not item.get("unmapped") and item.get("taxonomy_code"):
                groups[(item["pair"], item.get("domain", ""), item["taxonomy_code"])].append(item)
        definitions = {t["code"]: t for t in TAXONOMY}
        existing = {r["group_key"]: r for r in self.store.all("knowledge_rule", conn)}
        draft_count = changed = 0
        for (pair, domain, code), support in sorted(groups.items()):
            draft_count, changed = self._write_rule(conn, existing, definitions, pair, domain, code, support, draft_count, changed)
        active_groups = {digest(list(g)) for g in groups}
        for key, prior in existing.items():
            if key not in active_groups and not prior.get("stale"):
                prior.update(stale=True, status="draft" if prior["status"] == "active" else prior["status"], support_total=0, support_reviewed=0, support_ids=[], version=prior["version"] + 1)
                self.store._put(conn, "knowledge_rule", prior)
        return {"rules": len(groups), "draft_rules": draft_count, "changed_rules": changed}

    def _write_rule(self, conn, existing, definitions, pair, domain, code, support, draft_count, changed):
        """Write one group's draft rule if its evidence changed; return the running (draft_count, changed) totals."""
        definition = definitions[code]
        group_key = digest([pair, domain, code])
        prior = existing.get(group_key, {})
        support_signature = digest([definition, [[i["id"], i["version"], i["status"]] for i in sorted(support, key=lambda i: i["id"])]])
        changed_support = prior.get("support_signature") != support_signature
        if prior and not changed_support and not prior.get("stale"):
            return draft_count + (prior["status"] == "draft"), changed
        # Any changed evidence sends enabled rules back to draft. This
        # prevents an old approval being carried into new generalizations.
        status = "draft" if prior.get("status") == "active" and changed_support else prior.get("status", "draft")
        prioritized = sorted(support, key=lambda i: (i["status"] != "reviewed", i.get("entry_type") != "reported"))
        preventions = list(dict.fromkeys(
            normalized(i.get("prevention", "")) for i in prioritized if normalized(i.get("prevention", ""))
        ))[:5]
        models_counter = Counter(
            normalized(i.get("model_reported", "")) for i in support if normalized(i.get("model_reported", ""))
        )
        models_reported = dict(models_counter.most_common(10))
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
            "status": status, "stale": False, "version": prior.get("version", 0) + int(changed_support or not prior), "reviews": prior.get("reviews", []),
            "basis": "本地分类配置生成的人工 QA 核查清单；支持数不是错误频率。"}
        self.store._put(conn, "knowledge_rule", rule, group_key)
        return draft_count + (status == "draft"), changed + changed_support

    def dashboard(self):
        with self.store.connect() as conn:
            conn.execute("BEGIN")
            # Only the summary fields are needed from potentially large source
            # bodies. A multi-path JSON array preserves JSON booleans and nulls;
            # json_type distinguishes an absent optional field from explicit null.
            fields = ("status", "entry_type", "pair", "taxonomy_code", "source_text", "unmapped")
            projection = ",".join("'$." + field + "'" for field in fields)
            rows = conn.execute("SELECT json_extract(body," + projection + "),"
                "json_type(body,'$.source_text'),json_type(body,'$.unmapped') "
                "FROM records WHERE kind='knowledge_item' ORDER BY created DESC,rowid DESC")
            items = []
            for row in rows:
                item = dict(zip(fields, json.loads(row[0])))
                if row[1] is None:
                    item["source_text"] = ""
                if row[2] is None:
                    item["unmapped"] = False
                items.append(item)
            rule_counts = conn.execute("SELECT count(*),"
                "COALESCE(sum(json_extract(body,'$.status')='active'),0) "
                "FROM records WHERE kind='knowledge_rule'").fetchone()
            rules = [json.loads(row[0]) for row in conn.execute(
                "SELECT body FROM records WHERE kind='knowledge_rule' "
                "ORDER BY json_extract(body,'$.support_total') DESC,json_extract(body,'$.label'),"
                "created DESC,rowid DESC LIMIT 50")]
            config = self.settings(conn)
            cycles = [json.loads(r[0]) for r in conn.execute("SELECT body FROM records WHERE kind='knowledge_cycle' ORDER BY created DESC,rowid DESC LIMIT 10")]
            imports = [json.loads(r[0]) for r in conn.execute("SELECT body FROM records WHERE kind='knowledge_import' ORDER BY created DESC,rowid DESC LIMIT 10")]
            health = [json.loads(row[0]) for row in conn.execute(
                "SELECT body FROM records WHERE kind='knowledge_source_health' ORDER BY created DESC,rowid DESC LIMIT 50")]
        statuses = Counter(i["status"] for i in items)
        pairs = defaultdict(list)
        for item in items:
            if item["status"] != "deprecated" and item["entry_type"] != "source_note":
                pairs[item["pair"]].append(item)
        coverage = [{"pair": pair, "total": len(values), "reviewed": sum(i["status"] == "reviewed" for i in values), "target": config["pair_target"],
                     "deficit": max(0, config["pair_target"] - sum(i["status"] == "reviewed" for i in values)),
                     "pattern_families": len({(i.get("taxonomy_code"), family(i.get("source_text", ""))) for i in values})} for pair, values in sorted(pairs.items())]
        return {"counts": {"total": len(items), **{key: statuses[key] for key in KNOWLEDGE_STATUSES}, "rules": rule_counts[0], "active_rules": rule_counts[1]},
                "entry_types": dict(Counter(i["entry_type"] for i in items)), "coverage": coverage, "settings": config, "taxonomy": TAXONOMY,
                "rules": rules, "cycles": cycles, "last_cycle": cycles[0] if cycles else None,
                "imports": imports, "unmapped": sum(i.get("unmapped", False) for i in items), "source_health": health,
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
