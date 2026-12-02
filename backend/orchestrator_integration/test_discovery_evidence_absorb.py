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
        self.assertIn("用例", summary.get("text") or "")
        self.assertIn("901", summary.get("text") or "")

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
                "list_case_ids": [901],
                "list_query_ok": True,
                "first_case_id": 901,
                "urls": ["https://ps-local-test.example/"],
                "has_discovery": True,
            },
            "structured_results": {
                "case_ids": [901],
                "case_count": 1,
                "first_case_id": 901,
                "list_query_ok": True,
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
        self.assertIn("用例", (view["evidence_summary"] or {}).get("text") or "")
        self.assertIn("901", (view["evidence_summary"] or {}).get("text") or "")
        self.assertEqual(view.get("retry_state"), "timeout_reconcile_pending")
        self.assertIn("loop_guard", view)
        self.assertEqual(view.get("no_progress_threshold"), 12)


class QueryCasesBrowserFallback(SimpleTestCase):
    def test_empty_ui_cases_after_query_accepts_browser_fallback(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        text = (
            'get_testcases result: {"status":"success","cases":[],"total":0}\n'
            "无 UI 用例，转为临时浏览器脚本实测"
        )
        facts = absorb_discovery_into_facts(
            {},
            text,
            skill_name="ui-automation",
            command="python ui_automation_tools.py --action get_testcases",
            stage_id="query_cases",
        )
        self.assertEqual(facts.get("query_outcome"), "browser_fallback")
        v = orch_node_acceptance("query_cases", [text], facts=facts)
        self.assertTrue(v.get("ok"), msg=v)
        self.assertEqual(v.get("reason"), "browser_fallback")

    def test_prep_calls_do_not_count_toward_no_progress(self):
        from orchestrator_integration.execution_loop_control import (
            PREP_STALL_TOOL_THRESHOLD,
            classify_tool_call,
            note_tool_outcome,
        )

        self.assertEqual(
            classify_tool_call(skill_name="read_skill_content", command="SKILL.md"),
            "tool_prep",
        )
        self.assertEqual(
            classify_tool_call(
                skill_name="loca-stude",
                command="python x.py --action get_testcases",
            ),
            "discovery",
        )

        task = MagicMock()
        task.pk = 9
        task.current_stage = "query_cases"
        task.status = "running"
        task.budget = {
            "completed_business_steps": 0,
            "expected_business_steps": 3,
            "used_tool_actions": 0,
            "max_tool_actions": 80,
        }
        task.facts = {}
        task.acceptance = {}

        # 准备类调用计入 prep，不推高 tools_since_business_progress
        for i in range(PREP_STALL_TOOL_THRESHOLD - 1):
            out = note_tool_outcome(
                task,
                skill_name="read_skill_content",
                command=f"SKILL.md #{i}",
                status="succeeded",
                summary="说明文档",
            )
            self.assertFalse(out.get("block"), msg=out)
        self.assertEqual(
            int((task.facts or {}).get("prep_tool_calls") or 0),
            PREP_STALL_TOOL_THRESHOLD - 1,
        )
        self.assertEqual(
            int((task.facts or {}).get("tools_since_business_progress") or 0), 0
        )
        # 达到准备空转阈值才阻塞，且 wait_kind=prep_stall
        stalled = note_tool_outcome(
            task,
            skill_name="read_skill_content",
            command="SKILL.md again",
            status="succeeded",
            summary="说明文档",
        )
        self.assertTrue(stalled.get("block"), msg=stalled)
        self.assertEqual(stalled.get("wait_kind"), "prep_stall")
        self.assertEqual(
            int((task.facts or {}).get("tools_since_business_progress") or 0), 0
        )

    def test_post_cases_discovery_does_not_burn_progress_threshold(self):
        """用例列表入账后，继续 get_modules/get_testcases 不得烧尽无进展阈值。"""
        from orchestrator_integration.execution_loop_control import (
            NO_PROGRESS_TOOL_THRESHOLD,
            effective_tools_without_business_progress,
            note_tool_outcome,
        )

        task = MagicMock()
        task.pk = 11
        task.current_stage = "query_cases"
        task.status = "running"
        task.budget = {
            "completed_business_steps": 0,
            "expected_business_steps": 3,
            "used_tool_actions": 20,
            "max_tool_actions": 76,
        }
        task.facts = {
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [603, 602, 601],
                "list_operation_id": "op-list-1",
            }
        }
        task.acceptance = {}

        # 首次发现有用例 → 清零
        first = note_tool_outcome(
            task,
            skill_name="loca-stude",
            command="python x.py --action get_testcases --module_id 35",
            status="succeeded",
            summary="cases=20",
        )
        self.assertFalse(first.get("block"), msg=first)
        self.assertTrue((task.facts or {}).get("discovery_cases_progress_cleared"))
        self.assertEqual(
            int((task.facts or {}).get("tools_since_business_progress") or 0), 0
        )

        # 继续枚举其它模块：不推高计数、不阻塞
        for mid in (15, 2, 27, 29, 16, 17, 20, 24):
            out = note_tool_outcome(
                task,
                skill_name="loca-stude",
                command=f"python x.py --action get_testcases --module_id {mid}",
                status="succeeded",
                summary="cases",
            )
            self.assertFalse(out.get("block"), msg=out)
        self.assertEqual(
            int((task.facts or {}).get("tools_since_business_progress") or 0), 0
        )
        self.assertGreaterEqual(
            int((task.facts or {}).get("discovery_post_cases_frozen") or 0), 8
        )
        self.assertLess(
            effective_tools_without_business_progress(task),
            NO_PROGRESS_TOOL_THRESHOLD,
        )


class ReadonlyAuthAndOneshot(SimpleTestCase):
    def test_infer_auth_scope_readonly_denies_login_and_writes(self):
        from orchestrator_integration.stage_plan import infer_auth_scope

        scope = infer_auth_scope(
            "针对 test-product-produce-1112 抽样验收一个真实常规品，"
            "只读核验；禁止保存、编辑提交、发布、删除、加购、下单和支付。"
        )
        self.assertIn("navigate", scope.get("allow_actions") or [])
        deny = set(scope.get("deny_actions") or [])
        for a in ("login", "add_to_cart", "submit_order", "pay", "save", "edit"):
            self.assertIn(a, deny, msg=f"missing deny {a}: {deny}")

    def test_browser_oneshot_blocks_login_when_denied(self):
        from orchestrator_integration.execution_loop_control import (
            ensure_browser_oneshot_plan,
            note_browser_oneshot_attempt,
        )

        task = MagicMock()
        task.pk = 42
        task.current_stage = "run_or_browser"
        task.auth_scope = {
            "allow_actions": ["navigate"],
            "deny_actions": ["login", "add_to_cart", "submit_order", "pay"],
        }
        task.facts = {
            "query_outcome": "browser_fallback",
            "entry_url": "https://ps-local-test.example/shop",
        }
        ensure_browser_oneshot_plan(task)
        out = note_browser_oneshot_attempt(
            task,
            skill_name="playwright-skill",
            command="page.fill('#user'); page.click('登录')",
            status="failed",
            summary="action_not_allowed login",
        )
        self.assertTrue(out.get("block"), msg=out)
        self.assertEqual(out.get("blocker_code"), "action_not_allowed")


if __name__ == "__main__":
    unittest.main()
