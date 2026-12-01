"""单步查询：按实际目标生成检查点；结果入账后才能完成；禁止已完成却缺证据。"""

from __future__ import annotations

import json

from django.test import SimpleTestCase


class SimpleQueryPlanScopeTests(SimpleTestCase):
    def test_module_only_plan_is_single_checkpoint(self):
        from orchestrator_integration.intent_router import IntentDecision
        from orchestrator_integration.task_orchestrator.plan import (
            build_task_plan,
            classify_readonly_query_scope,
            infer_auth_scope,
        )

        self.assertEqual(classify_readonly_query_scope("查询模块"), "modules")
        plan = build_task_plan(
            "查询模块",
            IntentDecision(intents=set(), primary="qa", reason="t"),
            auth_scope=infer_auth_scope("查询模块"),
        )
        self.assertEqual([n.node_id for n in plan.nodes], ["query_modules"])

    def test_list_with_module_filter_is_list_only(self):
        from orchestrator_integration.intent_router import IntentDecision
        from orchestrator_integration.task_orchestrator.plan import (
            build_task_plan,
            infer_auth_scope,
        )

        msg = "查询模块2的用例列表"
        plan = build_task_plan(
            msg,
            IntentDecision(intents=set(), primary="qa", reason="t"),
            auth_scope=infer_auth_scope(msg),
        )
        self.assertEqual([n.node_id for n in plan.nodes], ["query_case_list"])

    def test_three_step_acceptance_keeps_three_nodes(self):
        from orchestrator_integration.intent_router import IntentDecision
        from orchestrator_integration.task_orchestrator.plan import (
            build_task_plan,
            infer_auth_scope,
        )

        msg = "全面真实只读验收：查模块、查模块2用例列表、读取首条用例详情；不要跑用例"
        plan = build_task_plan(
            msg,
            IntentDecision(intents=set(), primary="qa", reason="t"),
            auth_scope=infer_auth_scope(msg),
        )
        self.assertEqual(
            [n.node_id for n in plan.nodes],
            ["query_modules", "query_case_list", "query_case_detail"],
        )


class SimpleQueryLedgerClosureTests(SimpleTestCase):
    def test_module_query_books_and_passes_single_checkpoint(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            business_checkpoint_ids_from_facts,
            sync_structured_results,
        )
        from orchestrator_integration.execution_policy import evaluate_post_condition
        from orchestrator_integration.final_response_policy import (
            detect_final_reply_ledger_conflicts,
        )

        plan_nodes = [{"node_id": "query_modules"}]
        facts = absorb_discovery_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": plan_nodes},
            },
            json.dumps(
                {
                    "modules": [{"id": i, "name": f"m{i}"} for i in range(1, 6)],
                    "total": 5,
                }
            ),
            command="--action get_modules --project_id 1",
            tool_succeeded=True,
            operation_id="mod-simple-1",
            stage_id="query_modules",
        )
        facts = sync_structured_results(facts)
        self.assertEqual(
            business_checkpoint_ids_from_facts(facts), ["query_modules"]
        )
        struct = facts["structured_results"]
        self.assertEqual(struct.get("checkpoint_expected"), ["query_modules"])
        self.assertTrue(struct.get("checkpoint_all_passed"))
        self.assertEqual(struct.get("checkpoint_missing_evidence"), [])

        verdict = evaluate_post_condition(
            post_condition="readonly",
            tool_results=["get_modules ok total=5"],
            playbook_id="task_orchestrator",
            auth_scope={"readonly_verify": True, "deny_actions": ["execute_testcase"]},
            facts=facts,
        )
        self.assertTrue(verdict.get("ok"), verdict)

        conflicts = detect_final_reply_ledger_conflicts(
            "查询成功，模块共 5 个。",
            facts=facts,
            budget={"completed_business_steps": 1, "expected_business_steps": 1},
        )
        self.assertEqual(conflicts, [])

    def test_success_claim_without_evidence_conflicts(self):
        from orchestrator_integration.execute_flow_guard import sync_structured_results
        from orchestrator_integration.execution_policy import evaluate_post_condition
        from orchestrator_integration.final_response_policy import (
            detect_final_reply_ledger_conflicts,
        )

        facts = sync_structured_results(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_modules"}]},
                "discovery_evidence": {},
                "checkpoint_evidence": {},
            }
        )
        verdict = evaluate_post_condition(
            post_condition="readonly",
            tool_results=["get_modules attempted"],
            playbook_id="task_orchestrator",
            auth_scope={"readonly_verify": True},
            facts=facts,
        )
        self.assertFalse(verdict.get("ok"), verdict)
        conflicts = detect_final_reply_ledger_conflicts(
            "查询成功，任务已完成。模块共 20 个。",
            facts=facts,
            budget={"completed_business_steps": 0, "expected_business_steps": 1},
        )
        self.assertTrue(conflicts)

    def test_business_ids_do_not_inflate_to_three_from_readonly_flag(self):
        from orchestrator_integration.execute_flow_guard import (
            business_checkpoint_ids_from_facts,
        )

        ids = business_checkpoint_ids_from_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_modules"}]},
            }
        )
        self.assertEqual(ids, ["query_modules"])
        ids2 = business_checkpoint_ids_from_facts(
            {
                "readonly_verify": True,
                "checkpoint_evidence": {
                    "query_modules": {"status": "passed", "evidence": {"operation_id": "x"}},
                },
            }
        )
        self.assertEqual(ids2, ["query_modules"])

    def test_module_total_query_aligns_card_and_drops_query_cases(self):
        """验收：查询模块总数 → 工具/答复/卡片都是 20；无无关 query_cases。"""
        from unittest.mock import MagicMock

        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            build_absorb_text_from_tool_result,
            summarize_discovery_evidence,
        )
        from orchestrator_integration.execution_policy import evaluate_post_condition
        from orchestrator_integration.task_state_closure import (
            incomplete_checkpoints,
            public_progress_view,
        )

        payload = {
            "modules": [{"id": i, "name": f"m{i}"} for i in range(1, 21)],
            "total": 20,
        }
        # 模拟错误计划曾带上无关 query_cases
        facts = absorb_discovery_into_facts(
            {
                "goal": "查询模块总数",
                "readonly_verify": True,
                "task_plan": {
                    "goal": "查询模块总数",
                    "nodes": [
                        {"node_id": "query_modules"},
                        {"node_id": "query_cases"},
                    ],
                },
                "checkpoint_evidence": {
                    "query_modules": {"status": "pending"},
                    "query_cases": {"status": "pending"},
                },
            },
            build_absorb_text_from_tool_result(
                summary="get_modules ok",
                data=payload,
                command="--action get_modules --project_id 1",
            ),
            command="--action get_modules --project_id 1",
            tool_succeeded=True,
            operation_id="mod-20",
            stage_id="query_cases",
        )
        struct = facts["structured_results"]
        self.assertEqual(struct.get("checkpoint_expected"), ["query_modules"])
        self.assertNotIn("query_cases", struct.get("checkpoint_expected") or [])
        self.assertEqual(struct.get("checkpoint_missing_evidence"), [])
        self.assertTrue(struct.get("checkpoint_all_passed"))
        self.assertEqual(
            (facts.get("discovery_evidence") or {}).get("module_list_total"), 20
        )
        self.assertEqual(struct.get("module_list_total"), 20)
        summary = summarize_discovery_evidence(facts)
        self.assertIn("模块共 20 个", summary["text"])
        self.assertNotIn("query_cases", summary["text"])

        plan_ids = [
            n.get("node_id")
            for n in ((facts.get("task_plan") or {}).get("nodes") or [])
            if isinstance(n, dict)
        ]
        self.assertIn("query_modules", plan_ids)
        self.assertNotIn("query_cases", plan_ids)

        verdict = evaluate_post_condition(
            post_condition="readonly",
            tool_results=["get_modules ok total=20"],
            playbook_id="task_orchestrator",
            auth_scope={"readonly_verify": True},
            facts=facts,
        )
        self.assertTrue(verdict.get("ok"), verdict)

        task = MagicMock()
        task.pk = 1
        task.public_task_id = "t-mod-20"
        task.status = "running"
        task.goal = "查询模块总数"
        task.current_stage = "query_modules"
        task.stage_plan = [
            {"stage_id": "query_modules"},
            {"stage_id": "query_cases"},
        ]
        task.budget = {
            "completed_business_steps": 0,
            "expected_business_steps": 2,
            "used_tool_actions": 1,
            "max_tool_actions": 28,
        }
        task.acceptance = {}
        task.facts = facts
        chk = incomplete_checkpoints(task)
        self.assertFalse(chk.get("incomplete"), chk)
        self.assertEqual(chk.get("business_checkpoint_ids"), ["query_modules"])
        self.assertEqual(chk.get("checkpoint_passed"), 1)
        self.assertEqual(chk.get("checkpoint_total"), 1)
        view = public_progress_view(task)
        self.assertIn("20", (view.get("evidence_summary") or {}).get("text") or "")
        self.assertNotIn(
            "query_cases",
            (view.get("evidence_summary") or {}).get("text") or "",
        )
