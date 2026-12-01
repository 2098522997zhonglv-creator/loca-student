"""只读闭环一致性：终态原子化、只读计划、详情上限、阻塞根因不被覆盖。"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from django.test import SimpleTestCase


class ReadonlyPlanTests(SimpleTestCase):
    def test_readonly_builds_verify_plan_without_execute(self):
        from orchestrator_integration.intent_router import IntentDecision
        from orchestrator_integration.stage_plan import infer_auth_scope
        from orchestrator_integration.task_orchestrator.plan import build_task_plan

        text = (
            "只读验收：禁止运行用例、禁止打开浏览器登录。"
            "核对 project_id=1 模块 35 用例列表与详情归属，并查 UI 覆盖。"
        )
        scope = infer_auth_scope(text)
        self.assertTrue(scope.get("readonly_verify") or scope.get("forbid_case_execution"))
        self.assertIn("execute_testcase", scope.get("deny_actions") or [])
        plan = build_task_plan(
            text,
            IntentDecision(intents=set(), primary="qa", reason="test"),
            auth_scope=scope,
        )
        ids = [n.node_id for n in plan.nodes]
        self.assertEqual(
            ids[:3], ["query_modules", "query_case_list", "query_case_detail"]
        )
        self.assertNotIn("kb_rules", ids)
        self.assertNotIn("run_or_browser", ids)
        self.assertNotIn("assert_and_deliver", ids)
        self.assertNotIn("verify_readonly", ids)
        self.assertEqual(plan.estimated_nodes, 3)


class DetailReadLimitTests(SimpleTestCase):
    def test_fourth_detail_hits_hard_limit(self):
        from orchestrator_integration.execute_flow_guard import (
            MAX_CASE_DETAIL_READS,
            absorb_discovery_into_facts,
        )

        facts = {}
        for cid in (584, 597, 603):
            facts = absorb_discovery_into_facts(
                facts,
                json.dumps({"case_id": cid, "module_id": 35}),
                command=f"--action get_testcase_detail --case_id {cid} --module_id 35",
                stage_id="query_cases",
            )
        reads = (facts.get("discovery_evidence") or {}).get("detail_reads") or []
        self.assertEqual(len(reads), MAX_CASE_DETAIL_READS)
        facts2 = absorb_discovery_into_facts(
            facts,
            json.dumps({"case_id": 604, "module_id": 35}),
            command="--action get_testcase_detail --case_id 604",
            stage_id="query_cases",
        )
        self.assertTrue(facts2.get("detail_read_limit"))
        self.assertEqual(
            (facts2.get("detail_read_limit") or {}).get("attempted_case_id"),
            604,
        )


class KeepBlockedRootCauseTests(SimpleTestCase):
    def test_close_task_keeps_data_conflict_over_evidence_gate(self):
        from orchestrator_integration.task_state_closure import close_task_after_stream

        task = MagicMock()
        task.pk = 42
        task.status = "blocked"
        task.acceptance = {
            "ok": False,
            "root_cause": "data_conflict",
            "unique_blocker_code": "data_conflict",
        }
        task.facts = {
            "unique_blocker": {
                "blocker_code": "data_conflict",
                "wait_kind": "data_conflict",
                "recovery": "修复列表/详情归属后继续",
            },
            "data_conflict": {"blocker_code": "data_conflict"},
        }
        task.budget = {
            "completed_business_steps": 2,
            "expected_business_steps": 3,
            "used_tool_actions": 11,
            "max_tool_actions": 236,
        }
        task.stage_plan = [
            {"stage_id": "query_cases"},
            {"stage_id": "run_or_browser"},
            {"stage_id": "assert_and_deliver"},
        ]
        task.current_stage = "run_or_browser"
        task.refresh_from_db = MagicMock()
        type(task).objects = MagicMock()
        type(task).objects.filter.return_value.update = MagicMock()

        result = close_task_after_stream(
            task,
            acceptance={
                "ok": False,
                "reasons": ["证据门禁未通过"],
                "blockers": [{"blocker_code": "missing_evidence"}],
                "evidence_gate": {"ok": False},
            },
        )
        self.assertEqual(result.get("status"), "blocked")
        self.assertEqual(result.get("blocker_code"), "data_conflict")
        self.assertEqual(result.get("action"), "keep_blocked")


class VerifyReadonlyAcceptanceTests(SimpleTestCase):
    def test_query_modules_requires_modules_operation_id(self):
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        facts_missing = {
            "discovery_evidence": {"module_ids": [35], "module_names": ["常规品"]},
            "query_context": {"project_id": 1, "module_id": 35},
        }
        v_missing = orch_node_acceptance(
            "query_modules",
            ['{"status":"success","module_id":35}'],
            facts=facts_missing,
        )
        self.assertFalse(v_missing.get("ok"), msg=v_missing)
        self.assertEqual(v_missing.get("reason"), "modules_missing_operation_id")

        facts = {
            "discovery_evidence": {
                "module_ids": [35],
                "module_names": ["常规品"],
                "modules_operation_id": "mod-bind-op",
            },
            "query_context": {"project_id": 1, "module_id": 35},
        }
        v = orch_node_acceptance(
            "query_modules",
            ['{"status":"success","module_id":35}'],
            facts=facts,
        )
        self.assertTrue(v.get("ok"), msg=v)
        self.assertEqual(v.get("reason"), "modules_bound")
