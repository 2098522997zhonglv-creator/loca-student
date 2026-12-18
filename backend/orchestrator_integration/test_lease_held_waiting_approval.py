"""lease_held 早退不得把他人在途任务收口成 waiting_approval；授权操作须识别。"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase

from langgraph_integration.models import ChatSession
from orchestrator_integration.builtin_tools.skill_tools import detect_user_write_approval
from orchestrator_integration.models import AgentTask
from orchestrator_integration.runtime.lease_service import (
    acquire_lease,
    stream_owns_task_lease,
    try_claim_execution,
)
from orchestrator_integration.task_state_closure import close_task_after_stream


class LeaseHeldWaitingApprovalTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="lease-wait", password="x")
        self.chat = ChatSession.objects.create(
            user=self.user, session_id="sess-lease-wait", title="t"
        )

    def test_write_auth_order_operations(self):
        msg = "继续流程，授权订单相关操作，若登录需输入验证码即截图给我"
        self.assertTrue(detect_user_write_approval(msg), msg)
        self.assertFalse(detect_user_write_approval("继续"))
        self.assertFalse(detect_user_write_approval("先不要授权订单操作"))

    def test_other_owner_lease_is_not_ours(self):
        task = AgentTask.objects.create(
            session=self.chat,
            user=self.user,
            public_task_id="lease-held-1",
            goal="order",
            status="running",
        )
        self.assertTrue(acquire_lease(task, "resume-a2efb833"))
        task.refresh_from_db()
        self.assertFalse(stream_owns_task_lease(task, "worker-f464c9e1"))
        denied = try_claim_execution(task, "worker-f464c9e1")
        self.assertFalse(denied.get("acquired"))
        self.assertEqual(denied.get("error_code"), "lease_held")

    def test_hang_close_must_not_run_when_lease_held_by_other(self):
        """模拟 STREAM finally：未持租约时不得 close_task_after_stream(interrupt)。"""
        task = AgentTask.objects.create(
            session=self.chat,
            user=self.user,
            public_task_id="lease-held-2",
            goal="order",
            status="running",
            current_stage="run_or_browser",
        )
        self.assertTrue(acquire_lease(task, "resume-live"))
        task.refresh_from_db()
        self.assertFalse(stream_owns_task_lease(task, "worker-continue"))
        # 若误调用 hang-close，会把 running 停成 awaiting_approval（日志回归）
        if stream_owns_task_lease(task, "worker-continue"):
            close_task_after_stream(task, interrupt_detected=True)
        task.refresh_from_db()
        self.assertEqual(task.status, "running")
        self.assertEqual(task.lease_owner, "resume-live")

    def test_hang_close_still_parks_when_we_own_lease(self):
        task = AgentTask.objects.create(
            session=self.chat,
            user=self.user,
            public_task_id="lease-held-3",
            goal="order",
            status="running",
        )
        self.assertTrue(acquire_lease(task, "worker-self"))
        task.refresh_from_db()
        self.assertTrue(stream_owns_task_lease(task, "worker-self"))
        out = close_task_after_stream(task, interrupt_detected=True)
        self.assertEqual(out.get("action"), "waiting_approval")
        task.refresh_from_db()
        self.assertEqual(task.status, "awaiting_approval")
