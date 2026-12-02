"""禁止动作进计划、父子模块子树软判定、终态文案一致性。"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from django.test import SimpleTestCase


class ForbidCartInPlanTests(SimpleTestCase):
    def test_do_not_add_to_cart_not_in_plan_nodes(self):
        from orchestrator_integration.intent_router import (
            INTENT_BROWSER,
            IntentDecision,
        )
        from orchestrator_integration.stage_plan import infer_auth_scope
        from orchestrator_integration.task_orchestrator.plan import build_task_plan

        goal = "浏览商品页核对前台地址，不要加购，不要下单"
        scope = infer_auth_scope(goal)
        self.assertIn("add_to_cart", scope.get("deny_actions") or [])
        self.assertNotIn("add_to_cart", scope.get("allow_actions") or [])

        decision = IntentDecision(
            intents={INTENT_BROWSER},
            primary=INTENT_BROWSER,
            reason="browser_verify",
        )
        plan = build_task_plan(goal, decision, auth_scope=scope)
        node_ids = [n.node_id for n in plan.nodes]
        self.assertNotIn("add_to_cart", node_ids)
        self.assertNotIn("submit_order", node_ids)
        self.assertTrue(
            set(node_ids).isdisjoint(set(plan.forbidden_actions or [])),
            f"forbidden∩nodes={set(node_ids) & set(plan.forbidden_actions or [])}",
        )


class ParentChildSubtreeTests(SimpleTestCase):
    def test_inferred_list_module_not_hard_conflict(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            detect_affiliation_conflict,
        )

        facts = absorb_discovery_into_facts(
            {"readonly_verify": True},
            json.dumps(
                {
                    # 列表未声明 per-case module_id
                    "cases": [{"case_id": 603}, {"case_id": 602}],
                    "total": 20,
                }
            ),
            command="--action get_testcases --project_id 1 --module_id 35",
            tool_succeeded=True,
            operation_id="list-35",
        )
        inferred = (facts.get("query_context") or {}).get("case_module_inferred") or {}
        self.assertIn("603", {str(k) for k in inferred.keys()})

        detail_blob = json.dumps(
            {"case_id": 603, "module_id": 41, "steps": ["a"]}
        )
        conflict = detect_affiliation_conflict(
            facts,
            detail_blob,
            command="--action get_testcase_detail --case_id 603",
        )
        self.assertIsNotNone(conflict)
        self.assertTrue(conflict.get("soft"), conflict)
        self.assertFalse(bool(conflict.get("conflicts")))

        from orchestrator_integration.task_orchestrator.gates import (
            assert_case_module_affiliation,
        )

        # 门禁不得把父子软口径当成硬冲突
        self.assertIsNone(
            assert_case_module_affiliation(
                facts,
                detail_blob,
                command="--action get_testcase_detail --case_id 603",
            )
        )


class InterimReplyNoCompletedLiteralTests(SimpleTestCase):
    def test_mark_interim_strips_status_literal(self):
        from orchestrator_integration.final_response_policy import (
            mark_interim_result_reply,
        )

        out = mark_interim_result_reply("已查到两条详情", reason="completed")
        self.assertIn("验收尚未结束", out)
        self.assertNotIn("（completed）", out)
        self.assertNotIn("（原因：completed）", out)

    def test_progress_view_clamps_full_score_when_incomplete(self):
        from orchestrator_integration.task_state_closure import public_progress_view

        task = MagicMock()
        task.pk = 1
        task.public_task_id = "t1"
        task.status = "blocked"
        task.acceptance = {"root_cause": "data_conflict", "ok": False}
        task.current_stage = "query_case_detail"
        task.stage_plan = [
            {"stage_id": "query_modules"},
            {"stage_id": "query_case_list"},
            {"stage_id": "query_case_detail"},
        ]
        task.budget = {
            "expected_business_steps": 2,
            "completed_business_steps": 2,
            "used_tool_actions": 5,
            "max_tool_actions": 80,
        }
        task.facts = {
            "readonly_verify": True,
            "data_conflict": {"blocker_code": "data_conflict"},
            "structured_results": {
                "checkpoint_total": 2,
                "checkpoint_passed": 2,
                "checkpoint_all_passed": False,
            },
            "checkpoint_evidence": {
                "query_case_list": {"status": "passed"},
                "query_case_detail": {"status": "blocked"},
            },
            "unique_blocker": {
                "blocker_code": "data_conflict",
                "wait_kind": "data_conflict",
            },
        }
        view = public_progress_view(task)
        self.assertFalse(view.get("success_visible"))
        prog = view.get("business_progress") or {}
        self.assertLess(int(prog.get("completed") or 0), int(prog.get("expected") or 0))
