"""Regression tests for v1.2.0 LLM translation error database & rule engineering upgrades."""
from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from collector.app import create_app
from collector.rules_engine import DETECTOR_MODES, dry_run_detector, validate_detector


class V120LLMRulesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = create_app(Path(self.tmp.name), testing=True)
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8892")
        boot = self.client.get("/api/bootstrap").json()
        self.headers = {"X-TE-Token": boot["token"]}

    def tearDown(self):
        self.tmp.cleanup()

    def _add_observed(self, **overrides):
        payload = {
            "pair": "en>zh",
            "domain": "technical",
            "model_reported": "gpt-5-test",
            "taxonomy_code": "accuracy.instruction_leakage",
            "source_text": "Click {btn} to save 10%.",
            "translated_text": "Sure, here is the translation: 点击按钮保存 100%。",
            "corrected_text": "点击 {btn} 可节省 10%。",
            "explanation": "模型输出了英文对话前缀，且丢失占位符并改写数字。",
            "prevention": "在 System Prompt 中明确仅输出译文，禁止寒暄前缀。",
            "context": "UI button prompt",
        }
        payload.update(overrides)
        resp = self.client.post("/api/knowledge/observed", json=payload, headers=self.headers)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def test_detector_validation_and_safety_guards(self):
        self.assertIsNone(validate_detector(None))
        self.assertIsNone(validate_detector({}))
        for mode in DETECTOR_MODES:
            if mode == "regex_target":
                clean = validate_detector({"mode": mode, "target_pattern": r"^Sure, here is"})
            elif mode == "regex_source_target":
                clean = validate_detector({"mode": mode, "source_pattern": r"\bnot\b", "target_pattern": r"不|无", "invert": True})
            elif mode == "untranslated_ratio":
                clean = validate_detector({"mode": mode, "script": "latin_in_target", "threshold": 0.4, "min_chars": 8})
            else:
                clean = validate_detector({"mode": mode})
            self.assertEqual(clean["mode"], mode)

        # Catastrophic nested quantifier rejected (ReDoS protection)
        with self.assertRaises(ValueError):
            validate_detector({"mode": "regex_target", "target_pattern": r"(a+)+$"})
        with self.assertRaises(ValueError):
            validate_detector({"mode": "regex_target", "target_pattern": "[unclosed"})
        with self.assertRaises(ValueError):
            validate_detector({"mode": "unknown_mode"})

    def test_all_five_detectors_dry_run_metrics(self):
        items = [
            {
                "id": "1", "pair": "en>zh", "taxonomy_code": "accuracy.instruction_leakage", "status": "reviewed",
                "source_text": "Do not delete {file} (10%).",
                "translated_text": "Sure, here is the translation: 请删除文件 (100%).",
                "corrected_text": "请勿删除 {file}（10%）。",
            },
            {
                "id": "2", "pair": "en>zh", "taxonomy_code": "accuracy.untranslated", "status": "reviewed",
                "source_text": "System configuration updated successfully.",
                "translated_text": "System configuration updated successfully",
                "corrected_text": "系统配置已成功更新。",
            },
        ]
        r1 = dry_run_detector({"mode": "regex_target", "target_pattern": r"^Sure, here is"}, items)
        self.assertEqual((r1["caught_errors"], r1["false_positives"]), (1, 0))

        r2 = dry_run_detector({"mode": "regex_source_target", "source_pattern": r"\bdo not\b", "target_pattern": r"勿|不要|不得", "invert": True}, items)
        self.assertEqual((r2["caught_errors"], r2["false_positives"]), (1, 0))

        r3 = dry_run_detector({"mode": "placeholder_mismatch"}, items)
        self.assertEqual((r3["caught_errors"], r3["false_positives"]), (1, 0))

        r4 = dry_run_detector({"mode": "number_mismatch"}, items)
        self.assertEqual((r4["caught_errors"], r4["false_positives"]), (1, 0))

        r5 = dry_run_detector({"mode": "untranslated_ratio", "script": "latin_in_target", "threshold": 0.85, "min_chars": 10}, items)
        self.assertEqual((r5["caught_errors"], r5["false_positives"]), (1, 0))

    def test_observed_intake_rule_spec_dry_run_and_exports_end_to_end(self):
        # 1. Add two observed LLM errors
        res1 = self._add_observed()
        self.assertTrue(res1["inserted"])
        item1 = res1["item"]
        self.assertEqual(item1["entry_type"], "observed")
        self.assertEqual(item1["status"], "pending")

        # Merging identical (pair, source_text) preserves existing item without duplicating
        res1_dup = self._add_observed(translated_text="以下是翻译：点击按钮保存 100%。", model_reported="claude-test")
        self.assertFalse(res1_dup["inserted"])
        self.assertEqual(res1_dup["item"]["id"], item1["id"])
        self.assertEqual(len(res1_dup["item"]["sources"]), 2)

        # Review item1 so rule can be activated and included in eval-pairs
        rev = self.client.put(
            f"/api/knowledge/items/{item1['id']}",
            json={
                "version": res1_dup["item"]["version"],
                "status": "reviewed",
                "reviewer": "alice",
                "review_note": "已核对实测对话腔与占位符问题",
            },
            headers=self.headers,
        )
        self.assertEqual(rev.status_code, 200, rev.text)

        # 2. Check rule aggregation
        rules = self.client.get("/api/knowledge/rules").json()["items"]
        self.assertEqual(len(rules), 1)
        rule = rules[0]
        self.assertEqual(rule["taxonomy_code"], "accuracy.instruction_leakage")
        self.assertEqual(rule["observed_total"], 1)
        self.assertTrue(rule["prevention_digest"])
        self.assertIn("gpt-5-test", rule["models_reported"])
        self.assertEqual(len(rule["contrastive_examples"]), 1)

        # Activate the rule first
        act = self.client.put(
            f"/api/knowledge/rules/{rule['id']}",
            json={"version": rule["version"], "status": "active", "reviewer": "alice", "review_note": "启用规则"},
            headers=self.headers,
        )
        self.assertEqual(act.status_code, 200, act.text)
        active_rule = act.json()
        self.assertEqual(active_rule["status"], "active")

        # 3. Update rule engineering spec -> must demote active rule back to draft!
        spec_resp = self.client.put(
            f"/api/knowledge/rules/{rule['id']}/spec",
            json={
                "version": active_rule["version"],
                "reviewer": "bob",
                "review_note": "补充 Prompt 约束与对话腔正则检测器",
                "mitigation_layers": ["prompt", "post_deterministic"],
                "prompt_guidance": "只输出目标语译文，严禁添加“Sure, here is”或“以下是翻译”等前言。",
                "detector": {"mode": "regex_target", "target_pattern": r"^(?:Sure,\s*here is|以下是翻译)"},
            },
            headers=self.headers,
        )
        self.assertEqual(spec_resp.status_code, 200, spec_resp.text)
        updated_rule = spec_resp.json()
        self.assertEqual(updated_rule["status"], "draft")
        self.assertEqual(updated_rule["mitigation_layers"], ["prompt", "post_deterministic"])

        # Re-approve rule after spec update
        act2 = self.client.put(
            f"/api/knowledge/rules/{rule['id']}",
            json={"version": updated_rule["version"], "status": "active", "reviewer": "alice", "review_note": "复核工程规格后重新启用"},
            headers=self.headers,
        )
        self.assertEqual(act2.status_code, 200)

        # 4. Dry-run saved rule
        dr = self.client.post(f"/api/knowledge/rules/{rule['id']}/dry-run", json={}, headers=self.headers)
        self.assertEqual(dr.status_code, 200, dr.text)
        dr_data = dr.json()
        self.assertEqual(dr_data["evaluated_bad"], 1)
        self.assertEqual(dr_data["caught_errors"], 1)
        self.assertEqual(dr_data["false_positives"], 0)

        # 5. Analytics matrix
        mx = self.client.get("/api/analytics/matrix?scope=reviewed&pair=en>zh").json()
        self.assertEqual(mx["summary"]["items_reviewed"], 1)
        self.assertEqual(mx["summary"]["rules_engineered"], 1)
        self.assertEqual(mx["summary"]["rules_with_detector"], 1)
        self.assertEqual(mx["model_matrix"][0]["model"], "gpt-5-test")
        self.assertIn("样本数量", mx["honesty"])

        # 6. Engineering exports: prompt-pack (md & json), rule-spec (with dry-run), eval-pairs
        md = self.client.get("/api/knowledge/rules/export.prompt-pack?format=md&only_active=true")
        self.assertEqual(md.status_code, 200)
        self.assertIn("只输出目标语译文", md.text)
        self.assertIn("Click {btn} to save 10%.", md.text)

        js = self.client.get("/api/knowledge/rules/export.prompt-pack?format=json&only_active=true").json()
        self.assertEqual(js["format"], "te-prompt-pack")
        self.assertEqual(js["rule_count"], 1)

        spec_exp = self.client.get("/api/knowledge/rules/export.rule-spec?only_active=true&with_dry_run=true").json()
        self.assertEqual(spec_exp["format"], "te-rule-spec")
        self.assertEqual(spec_exp["summary"]["with_detector"], 1)
        self.assertEqual(spec_exp["rules"][0]["dry_run_summary"]["caught_errors"], 1)
        self.assertIn(rule["id"], spec_exp["by_layer"]["post_deterministic"])

        eval_resp = self.client.get("/api/export/eval-pairs?include_knowledge=true")
        self.assertEqual(eval_resp.status_code, 200)
        eval_lines = [json.loads(line) for line in eval_resp.text.splitlines() if line.strip()]
        self.assertEqual(len(eval_lines), 1)
        self.assertEqual(eval_lines[0]["record_source"], "knowledge")
        self.assertEqual(eval_lines[0]["bad_translation"], "Sure, here is the translation: 点击按钮保存 100%。")
        self.assertEqual(eval_lines[0]["good_translation"], "点击 {btn} 可节省 10%。")

    def test_jsonl_evaluation_log_import_preview_and_commit(self):
        lines = [
            json.dumps({
                "pair": "en>zh",
                "model": "deepseek-v3-test",
                "domain": "legal",
                "source": "The licensee shall not sublicense the software.",
                "hypothesis": "被许可人可以转许可该软件。",
                "reference": "被许可人不得转许可该软件。",
                "error_type": "准确性",
                "taxonomy_code": "accuracy.negation_logic",
                "reason": "漏译否定词 not，导致法律义务完全反转。",
            }, ensure_ascii=False),
            json.dumps({"source": "missing translation only"}, ensure_ascii=False),
        ]
        b64 = base64.b64encode(("\n".join(lines) + "\n").encode("utf-8")).decode("ascii")
        prev = self.client.post(
            "/api/knowledge/import/preview",
            json={"filename": "wmt_eval.jsonl", "content_base64": b64},
            headers=self.headers,
        )
        self.assertEqual(prev.status_code, 200, prev.text)
        pdata = prev.json()
        self.assertEqual(pdata["summary"]["valid"], 1)
        self.assertEqual(pdata["summary"]["invalid"], 1)
        self.assertTrue(pdata["can_commit"])

        comm = self.client.post(f"/api/knowledge/import/{pdata['preview_id']}/commit", json={}, headers=self.headers)
        self.assertEqual(comm.status_code, 200, comm.text)
        self.assertEqual(comm.json()["inserted"], 1)

        items = self.client.get("/api/knowledge/items?entry_type=observed").json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["taxonomy_code"], "accuracy.negation_logic")
        self.assertEqual(items[0]["model_reported"], "deepseek-v3-test")
        self.assertEqual(items[0]["status"], "pending")


if __name__ == "__main__":
    unittest.main()
