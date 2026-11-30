"""发现结果入账 + 验收合并历史/facts：工具成功 ≠ 检查点通过，但有效结果必须持久化。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from django.test import SimpleTestCase


class AbsorbDiscoveryEvidenceTests(SimpleTestCase):
    def test_absorb_modules_cases_urls_into_facts(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
        )

        blob = json.dumps(
            {
                "status": "success",
                "modules": [{"module_id": 12, "module_name": "常规品"}],
                "cases": [{"case_id": 901, "case_name": "加购"}],
                "env": {"base_url": "https://ps-local-test.example/shop"},
            },
            ensure_ascii=False,
        )
        # 再拼一条纯 URL 文本，模拟 get_env 输出
        blob += "\nhttps://ps-local-test.example/shop/login"
        facts = absorb_discovery_into_facts(
            {},
            blob,
            skill_name="loca-stude",
            command="python ui_automation_tools.py --action get_testcases",
            stage_id="query_cases",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertIn(901, disc.get("case_ids") or [])
        self.assertTrue(disc.get("urls"))
        self.assertEqual(facts.get("case_id"), 901)
        self.assertTrue(str(facts.get("entry_url") or "").startswith("https://"))
        summary = summarize_discovery_evidence(facts)
        self.assertTrue(summary.get("has_discovery"))
        self.assertIn("用例 ID", summary.get("text") or "")

    def test_screenshot_path_existence_recorded(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
        )

        with tempfile.TemporaryDirectory() as td:
            shot = Path(td) / "step1.png"
            shot.write_bytes(b"png")
            facts = absorb_discovery_into_facts(
                {},
                f"[SCREENSHOT_DIR] {td}\nsaved {shot}",
                skill_name="playwright-skill",
                command="page.screenshot",
                stage_id="run_or_browser",
            )
            shots = (facts.get("discovery_evidence") or {}).get(
                "screenshot_paths"
            ) or []
            self.assertTrue(shots)
            self.assertTrue(any(s.get("exists") for s in shots if isinstance(s, dict)))
            text = summarize_discovery_evidence(facts).get("text") or ""
            self.assertIn("截图", text)


class QueryCasesAcceptanceAccumulatesEvidence(SimpleTestCase):
    def test_later_nudge_without_case_id_does_not_erase_prior_case(self):
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        prior = json.dumps(
            {"status": "success", "case_id": 77, "case_name": "常规品加购"}
        )
        nudge = (
            "环境列表已返回\n\n【编排强制推进】已查到可执行用例线索，但尚未真正执行。"
        )
        v = orch_node_acceptance("query_cases", [prior, nudge])
        self.assertTrue(v.get("ok"), msg=v)
        self.assertEqual(v.get("reason"), "case_ref_found")
        self.assertEqual(str((v.get("ids") or {}).get("case_id")), "77")

    def test_facts_discovery_evidence_accepts_query_cases(self):
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        facts = {
            "discovery_evidence": {"case_ids": [55], "has_discovery": True},
            "case_ref": {"case_id": 55, "source_type": "ui_testcase"},
        }
        v = orch_node_acceptance(
            "query_cases",
            ['{"status":"success","env":"ok"}'],
            facts=facts,
        )
        self.assertTrue(v.get("ok"), msg=v)
        self.assertEqual(str((v.get("ids") or {}).get("case_id")), "55")

    def test_latest_failure_still_blocks(self):
        """X03：最近一次明确失败仍否决，即使历史上有 case。"""
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        v = orch_node_acceptance(
            "query_cases",
            [
                json.dumps({"status": "success", "case_id": 1}),
                json.dumps(
                    {"status": "failed", "error": "service unavailable"}
                ),
            ],
        )
        self.assertFalse(v.get("ok"), msg=v)
        self.assertEqual(v.get("reason"), "query_failed")


class FetchConditionsUsesPersistedUrl(SimpleTestCase):
    def test_facts_entry_url_accepts_even_if_latest_has_no_url(self):
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        facts = {
            "entry_url": "https://ps-local-test.example/p1",
            "discovery_evidence": {
                "urls": ["https://ps-local-test.example/p1"],
                "module_ids": [3],
            },
        }
        v = orch_node_acceptance(
            "fetch_conditions",
            ["已整理模块列表，完成数为 2"],
            facts=facts,
        )
        self.assertTrue(v.get("ok"), msg=v)
        self.assertEqual(v.get("reason"), "fetch_conditions_ok")


class PublicProgressEvidenceSummary(SimpleTestCase):
    def test_progress_view_exposes_evidence_and_retry_state(self):
        from orchestrator_integration.task_state_closure import public_progress_view

        task = MagicMock()
        task.public_task_id = "t-ev-1"
        task.pk = 1
        task.status = "blocked"
        task.current_stage = "query_cases"
        task.stage_plan = [
            {"stage_id": "query_cases"},
            {"stage_id": "run_or_browser"},
            {"stage_id": "assert_and_deliver"},
        ]
        task.budget = {
            "completed_business_steps": 0,
            "expected_business_steps": 3,
            "used_tool_actions": 12,
            "max_tool_actions": 80,
        }
        task.acceptance = {"reasons": ["无业务进展"]}
        task.facts = {
            "discovery_evidence": {
                "case_ids": [901],
                "urls": ["https://ps-local-test.example/"],
                "has_discovery": True,
            },
            "unique_blocker": {
                "blocker_code": "no_business_progress_threshold",
                "wait_kind": "no_business_progress_threshold",
            },
            "pending_timeout_reconcile": {
                "result_status": "unknown",
                "side_effect_unknown": True,
            },
        }
        view = public_progress_view(task)
        self.assertIn("evidence_summary", view)
        self.assertIn("用例 ID", (view["evidence_summary"] or {}).get("text") or "")
        self.assertEqual(view.get("retry_state"), "timeout_reconcile_pending")


if __name__ == "__main__":
    unittest.main()
