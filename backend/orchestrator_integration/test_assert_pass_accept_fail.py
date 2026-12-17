"""断言/检查点已通过时，不得因 not_last_stage_defer 假 acceptance_failed。"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone


class AssertPassAcceptFailTests(TestCase):
    def _stage_plan(self):
        return [
            {
                "stage_id": "query_cases",
                "goal": "查询用例",
                "tool_capabilities": ["loca-stude"],
                "depends_on": [],
                "acceptance": "列表",
                "auth_actions": [],
            },
            {
                "stage_id": "run_or_browser",
                "goal": "浏览器实测",
                "tool_capabilities": ["playwright-skill"],
                "depends_on": ["query_cases"],
                "acceptance": "断言",
                "auth_actions": [],
            },
            {
                "stage_id": "assert_and_deliver",
                "goal": "交付",
                "tool_capabilities": [],
                "depends_on": ["run_or_browser"],
                "acceptance": "交付",
                "auth_actions": [],
            },
        ]

    def _start_on_run_or_browser(self, *, facts=None, budget=None):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.agent_runtime import AgentRuntime
        from orchestrator_integration.models import AgentTask
        from orchestrator_integration.task_commission import TaskCommission

        User = get_user_model()
        user = User.objects.create_user(
            username=f"apaf_{timezone.now().timestamp()}", password="x"
        )
        chat = ChatSession.objects.create(
            user=user, session_id=f"sess-apaf-{user.id}", title="t"
        )
        commission = TaskCommission(
            task_id=f"tid-apaf-{user.id}",
            zone_id="execute",
            playbook_id="",
            primary_skills=frozenset({"playwright-skill"}),
            auxiliary_skills=frozenset(),
            short_circuit=False,
            draft_writes=False,
            channel="heavy",
            max_tool_steps=50,
        )
        rt = AgentRuntime(lease_owner="w-apaf")
        task = rt.start(
            session=chat,
            user=user,
            project_id=None,
            goal="浏览器预览断言后交付",
            commission=commission,
            stage_plan=self._stage_plan(),
        )
        AgentTask.objects.filter(pk=task.pk).update(
            current_stage="run_or_browser",
            status="running",
            facts=facts
            or {
                "business_check_status": "passed",
                "tool_execution_status": "succeeded",
                "business_check_reason": "assertions_passed",
                "structured_results": {
                    "checkpoint_total": 1,
                    "checkpoint_passed": 1,
                    "checkpoint_blocked": 0,
                    "checkpoint_all_passed": True,
                },
            },
            budget=budget
            or {
                "expected_business_steps": 1,
                "completed_business_steps": 1,
                "used_tool_actions": 10,
                "max_tool_actions": 500,
            },
        )
        task.refresh_from_db()
        rt.task = task
        return rt, task

    def test_acceptance_evidence_ready_helpers(self):
        from orchestrator_integration.agent_runtime import acceptance_evidence_ready

        self.assertTrue(
            acceptance_evidence_ready({"business_check_status": "passed"})
        )
        self.assertTrue(
            acceptance_evidence_ready(
                {
                    "structured_results": {
                        "checkpoint_all_passed": True,
                        "checkpoint_total": 1,
                        "checkpoint_passed": 1,
                    }
                }
            )
        )
        self.assertFalse(
            acceptance_evidence_ready({"business_check_status": "pending"})
        )
        self.assertFalse(acceptance_evidence_ready({}))

    def test_accept_jumps_to_last_when_checkpoint_passed(self):
        """run_or_browser + 检查点已过 → 跳末阶段 completed，勿 deferred。"""
        rt, task = self._start_on_run_or_browser()
        self.assertEqual(task.current_stage, "run_or_browser")
        out = rt.accept({"ok": True, "reasons": [], "tool_results": []})
        task.refresh_from_db()
        self.assertFalse(out.get("deferred_completion"))
        self.assertEqual(task.current_stage, "assert_and_deliver")
        # 检查点已过应 completed；不得因 claim_insufficient 假 blocked
        self.assertEqual(task.status, "completed", msg=f"out={out} facts={task.facts}")
        self.assertEqual(out.get("status"), "completed")
        ub = (task.facts or {}).get("unique_blocker") or {}
        self.assertNotEqual(ub.get("blocker_code"), "missing_evidence")
        self.assertNotEqual(ub.get("blocker_code"), "acceptance_failed")

    def test_accept_still_defers_without_evidence(self):
        """无完成证据时 FLOW02 仍 defer，不得跳阶段 completed。"""
        rt, task = self._start_on_run_or_browser(
            facts={"business_check_status": "pending"},
            budget={
                "expected_business_steps": 1,
                "completed_business_steps": 0,
                "used_tool_actions": 3,
                "max_tool_actions": 500,
            },
        )
        out = rt.accept({"ok": True, "reasons": []})
        task.refresh_from_db()
        self.assertTrue(out.get("deferred_completion"))
        self.assertEqual(task.current_stage, "run_or_browser")
        self.assertEqual(task.status, "running")
        self.assertEqual(
            (out.get("payload") or {}).get("reason"),
            "not_last_stage_defer_completion",
        )

    def test_close_task_deferred_evidence_ready_not_acceptance_failed(self):
        """finalize 假 deferred + 证据已过 → close 不得 acceptance_failed。"""
        from orchestrator_integration.task_state_closure import close_task_after_stream

        rt, task = self._start_on_run_or_browser(
            facts={
                "business_check_status": "passed",
                "tool_execution_status": "succeeded",
                "structured_results": {
                    "checkpoint_total": 1,
                    "checkpoint_passed": 1,
                    "checkpoint_all_passed": True,
                },
                "unique_blocker": {
                    "blocker_code": "missing_evidence",
                    "step": "evidence_gate",
                },
                "halt_agent_loop": True,
                "halt_agent_loop_reason": "acceptance_failed",
            }
        )
        # 模拟 finalize：deferred 且误把 ok 打 False
        acceptance = {
            "ok": False,
            "deferred_completion": True,
            "reasons": ["not_last_stage_defer_completion"],
        }
        result = close_task_after_stream(task, acceptance=acceptance)
        task.refresh_from_db()
        self.assertNotEqual(result.get("status"), "blocked")
        self.assertNotIn(
            "acceptance_failed",
            str((task.facts or {}).get("unique_blocker") or {}),
        )
        # completed 或 keep running 均可；禁止假 blocked
        self.assertIn(result.get("status"), {"completed", "running"})
        self.assertIn(task.status, {"completed", "running"})
