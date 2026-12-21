"""第 2 项：一份任务只有一个执行者，断流和审批分别处理。"""
from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from langgraph_integration.models import ChatSession
from orchestrator_integration.action_receipt import apply_action_receipts
from orchestrator_integration.agent_runtime import fingerprint_payload
from orchestrator_integration.builtin_tools.skill_tools import (
    SkillExecutionCancelled,
    _should_stop_execution,
)
from orchestrator_integration.models import AgentStep, AgentTask, ApprovalRequest
from orchestrator_integration.runtime.create_or_resume import create_or_resume_task
from orchestrator_integration.runtime.execution_ownership import (
    cas_update_task,
    events_after,
    holds_execution,
    may_enter_waiting,
    resolve_open_task_for_session,
    stale_executor,
    task_for_approval,
)
from orchestrator_integration.runtime.lease_service import (
    park_for_approval,
    try_claim_execution,
)
from orchestrator_integration.stop_signal import clear_stop_signal, set_stop_signal
from orchestrator_integration.task_commission import TaskCommission
from orchestrator_integration.task_state_closure import close_task_after_stream
from orchestrator_integration.write_confirmation import (
    _persist_approval_request,
    consume_approval,
)


def _commission(task_id: str) -> TaskCommission:
    return TaskCommission(
        task_id=task_id,
        zone_id="execute",
        playbook_id="testcase_execute",
        primary_skills=frozenset({"ui-automation"}),
        auxiliary_skills=frozenset(),
        short_circuit=True,
        draft_writes=False,
        channel="light",
        max_tool_steps=8,
    )


class SingleExecutorApprovalBindTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="exec2", password="x")
        self.chat = ChatSession.objects.create(
            user=self.user, session_id="sess-exec2", title="t"
        )

    def _running_task(self, public_id: str, owner: str, goal: str = "执行用例"):
        return AgentTask.objects.create(
            session=self.chat,
            user=self.user,
            public_task_id=public_id,
            goal=goal,
            status="running",
            current_stage="run_or_browser",
            lease_owner=owner,
            lease_expires_at=timezone.now() + timedelta(minutes=15),
            version=1,
            facts={"task_plan": {"current_node": "run_or_browser"}},
        )

    def test_second_continue_does_not_take_lease_or_write_plan(self):
        task = self._running_task("task-a", "worker-a")
        original_plan = dict((task.facts or {}).get("task_plan") or {})
        claim = try_claim_execution(task, "worker-b")
        self.assertFalse(claim["acquired"])
        self.assertEqual(claim["error_code"], "lease_held")
        resumed = create_or_resume_task(
            session=self.chat,
            user=self.user,
            project_id=None,
            goal="继续",
            commission=_commission("task-a"),
            lease_owner="worker-b",
            turn_relation="continue",
            resume_task_id="task-a",
        )
        self.assertEqual(resumed.pk, task.pk)
        task.refresh_from_db()
        self.assertEqual(task.lease_owner, "worker-a")
        self.assertEqual(task.status, "running")
        self.assertTrue(holds_execution(task, "worker-a"))
        self.assertFalse(holds_execution(task, "worker-b"))
        wrote = cas_update_task(
            task,
            holder="worker-b",
            require_holder=True,
            facts={"task_plan": {"current_node": "hijacked"}},
        )
        self.assertFalse(wrote)
        task.refresh_from_db()
        self.assertEqual((task.facts or {}).get("task_plan"), original_plan)
        self.assertFalse(ApprovalRequest.objects.filter(task=task).exists())
        self.assertFalse(may_enter_waiting(task))

    def test_close_subscriber_keeps_one_executor_and_no_fake_approval(self):
        task = self._running_task("task-live", "worker-a")
        # 第二个窗口未取得执行权，关闭时不得收尾
        close_task_after_stream(
            task,
            interrupt_detected=True,
            lease_owner="worker-b",
        )
        task.refresh_from_db()
        self.assertEqual(task.status, "running")
        self.assertEqual(task.lease_owner, "worker-a")
        self.assertFalse(ApprovalRequest.objects.filter(session_id=self.chat.session_id).exists())
        self.assertNotEqual(task.status, "awaiting_approval")

    def test_chat_disconnect_is_not_approval(self):
        task = self._running_task("task-disc", "worker-a")
        result = close_task_after_stream(
            task,
            stream_disconnected=True,
            lease_owner="worker-a",
        )
        task.refresh_from_db()
        self.assertNotEqual(result.get("action"), "waiting_approval")
        self.assertNotEqual(task.status, "awaiting_approval")
        self.assertFalse(may_enter_waiting(task))

    def test_executor_crash_is_not_approval(self):
        task = self._running_task("task-crash", "worker-a")
        result = close_task_after_stream(
            task,
            executor_crashed=True,
            lease_owner="worker-a",
        )
        task.refresh_from_db()
        self.assertEqual(result.get("status"), "blocked")
        self.assertEqual(task.status, "blocked")
        self.assertNotEqual(task.status, "awaiting_approval")

    def test_old_executor_cannot_finalize(self):
        task = self._running_task("task-old", "worker-new")
        self.assertTrue(stale_executor(task, "worker-old"))
        result = close_task_after_stream(
            task,
            user_stopped=False,
            interrupt_detected=True,
            lease_owner="worker-old",
        )
        self.assertEqual(result.get("action"), "stale_executor")
        task.refresh_from_db()
        self.assertEqual(task.status, "running")
        self.assertEqual(task.lease_owner, "worker-new")
        receipt = apply_action_receipts(
            task,
            [{"status": "success", "operation_id": "op-1", "idempotency_key": "k1"}],
            source="approval_resume",
            finalize=True,
            persist_steps=False,
            lease_owner="worker-old",
        )
        self.assertFalse(receipt.get("ok"))
        self.assertEqual(receipt.get("error_code"), "stale_executor")
        task.refresh_from_db()
        self.assertEqual(task.status, "running")

    def test_cas_requires_task_lease_and_version(self):
        task = self._running_task("task-cas", "worker-a")
        ok = cas_update_task(
            task,
            holder="worker-a",
            expected_version=1,
            require_holder=True,
            status="running",
        )
        self.assertTrue(ok)
        task.refresh_from_db()
        self.assertEqual(task.version, 2)
        stale = cas_update_task(
            task,
            holder="worker-a",
            expected_version=1,
            require_holder=True,
            status="blocked",
        )
        self.assertFalse(stale)
        task.refresh_from_db()
        self.assertEqual(task.status, "running")

    def test_approval_binds_original_task_not_latest(self):
        task_a = self._running_task("task-bind-a", "worker-a", goal="任务A")
        task_b = self._running_task("task-bind-b", "worker-b", goal="任务B")
        AgentTask.objects.filter(pk=task_b.pk).update(
            updated_at=timezone.now() + timedelta(seconds=5)
        )
        step_a = AgentStep.objects.create(
            task=task_a,
            step_id="step-a1",
            step_number=1,
            tool_name="execute_skill_script",
            status="awaiting_approval",
        )
        pending = {
            "skill_name": "loca-stude",
            "command": "python x.py --action add_testcase --title A",
            "step_id": "step-a1",
        }
        _persist_approval_request(
            interrupt_id="write_confirm_bind_a",
            session_id=self.chat.session_id,
            tool_name="execute_skill_script",
            pending=pending,
            summary="写A",
            mode="confirm",
            task=task_a,
            step=step_a,
        )
        row = ApprovalRequest.objects.get(interrupt_id="write_confirm_bind_a")
        self.assertEqual(row.task_id, task_a.pk)
        self.assertEqual(row.step_id, step_a.pk)
        self.assertEqual(row.param_fingerprint, fingerprint_payload(pending))
        self.assertEqual(task_for_approval("write_confirm_bind_a").pk, task_a.pk)
        self.assertIsNone(resolve_open_task_for_session(self.chat))

        park_for_approval(task_a, interrupt_id="write_confirm_bind_a")
        consumed = consume_approval(
            "write_confirm_bind_a",
            user_id=self.user.id,
            decision="approve",
            session_id=self.chat.session_id,
            expected_task_id=task_a.pk,
            expected_step_id=step_a.pk,
        )
        self.assertTrue(consumed.get("ok"))
        task_a.refresh_from_db()
        task_b.refresh_from_db()
        self.assertEqual(task_b.status, "running")
        self.assertEqual(task_b.lease_owner, "worker-b")
        self.assertEqual(task_b.goal, "任务B")
        mismatch = consume_approval(
            "write_confirm_bind_a",
            user_id=self.user.id,
            decision="approve",
            expected_task_id=task_b.pk,
        )
        self.assertFalse(mismatch.get("ok"))

    def test_persist_without_task_does_not_guess_latest_when_two_open(self):
        self._running_task("task-g1", "worker-a", goal="A")
        later = self._running_task("task-g2", "worker-b", goal="B")
        AgentTask.objects.filter(pk=later.pk).update(
            updated_at=timezone.now() + timedelta(seconds=9)
        )
        _persist_approval_request(
            interrupt_id="write_confirm_guess",
            session_id=self.chat.session_id,
            tool_name="execute_skill_script",
            pending={"command": "save"},
            summary="写",
            mode="confirm",
        )
        row = ApprovalRequest.objects.get(interrupt_id="write_confirm_guess")
        self.assertIsNone(row.task_id)

    def test_user_stop_blocks_new_business_actions(self):
        task = self._running_task("task-stop", "worker-a")
        set_stop_signal(self.chat.session_id)
        try:
            self.assertTrue(_should_stop_execution(self.chat.session_id))
            from orchestrator_integration.agent_runtime import request_cancel

            request_cancel(task)
            task.refresh_from_db()
            self.assertIn(task.status, {"cancelling", "cancelled"})
            claim = try_claim_execution(task, "worker-b")
            self.assertFalse(claim["acquired"])
            task.refresh_from_db()
            if task.status not in {"cancelled", "cancelling"}:
                result = close_task_after_stream(
                    task, user_stopped=True, lease_owner="worker-a"
                )
                self.assertEqual(result.get("status"), "cancelled")
            else:
                self.assertIn(task.status, {"cancelling", "cancelled"})
        finally:
            clear_stop_signal(self.chat.session_id)

        set_stop_signal(self.chat.session_id)
        try:
            blocked = False
            try:
                if _should_stop_execution(self.chat.session_id):
                    raise SkillExecutionCancelled("任务已停止，拒绝启动新的工具动作")
            except SkillExecutionCancelled:
                blocked = True
            self.assertTrue(blocked)
        finally:
            clear_stop_signal(self.chat.session_id)

    def test_subscribe_helper_reads_events_without_mutating(self):
        from orchestrator_integration.agent_runtime import append_event

        task = self._running_task("task-sub", "worker-a")
        append_event(task, "task_started", status="running", payload={"n": 1})
        before = AgentTask.objects.get(pk=task.pk)
        evs = list(events_after(task, 0))
        self.assertTrue(evs)
        after = AgentTask.objects.get(pk=task.pk)
        self.assertEqual(after.status, before.status)
        self.assertEqual(after.lease_owner, before.lease_owner)
        self.assertEqual(after.version, before.version)
        self.assertEqual(after.facts, before.facts)
