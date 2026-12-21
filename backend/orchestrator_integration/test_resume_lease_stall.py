"""approve 后续跑仍持租时，continue 不得把 running 收成 waiting_approval。"""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from langgraph_integration.models import ChatSession
from orchestrator_integration.models import AgentTask
from orchestrator_integration.runtime.create_or_resume import create_or_resume_task
from orchestrator_integration.runtime.lease_service import (
    foreign_lease_held,
    should_skip_hang_close,
    try_claim_execution,
)
from orchestrator_integration.task_commission import TaskCommission
from orchestrator_integration.task_state_closure import close_task_after_stream


CONTINUE_MSG = "继续流程，授权订单相关操作，若登录需输入验证码即截图给我"


def _commission() -> TaskCommission:
    return TaskCommission(
        task_id="tid-resume-lease",
        zone_id="execute",
        playbook_id="testcase_execute",
        primary_skills=frozenset({"ui-automation"}),
        auxiliary_skills=frozenset(),
        short_circuit=True,
        draft_writes=False,
        channel="light",
        max_tool_steps=8,
    )


class ResumeLeaseStallTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="resume-lease", password="x")
        self.chat = ChatSession.objects.create(
            user=self.user, session_id="sess-resume-lease", title="t"
        )
        self.task = AgentTask.objects.create(
            session=self.chat,
            user=self.user,
            public_task_id="c0a34b8a17fd",
            goal="执行订单相关用例",
            status="running",
            current_stage="run_or_browser",
            lease_owner="resume-a2efb833",
            lease_expires_at=timezone.now() + timedelta(minutes=15),
        )

    def test_continue_cannot_steal_resume_lease(self):
        claim = try_claim_execution(self.task, "worker-f464c9e1")
        self.assertFalse(claim["acquired"])
        self.assertEqual(claim["error_code"], "lease_held")
        self.task.refresh_from_db()
        self.assertEqual(self.task.lease_owner, "resume-a2efb833")
        self.assertEqual(self.task.status, "running")
        self.assertTrue(foreign_lease_held(self.task, "worker-f464c9e1"))

        resumed = create_or_resume_task(
            session=self.chat,
            user=self.user,
            project_id=None,
            goal=CONTINUE_MSG,
            commission=_commission(),
            lease_owner="worker-f464c9e1",
            turn_relation="continue",
        )
        self.assertEqual(resumed.pk, self.task.pk)
        self.task.refresh_from_db()
        self.assertEqual(self.task.lease_owner, "resume-a2efb833")
        self.assertEqual(self.task.status, "running")

    def test_hang_close_without_approval_does_not_park(self):
        """断流或误把 interrupt 当真时，没有可处理审批不得写成 waiting_approval。"""
        result = close_task_after_stream(
            self.task,
            interrupt_detected=True,
            lease_owner="resume-a2efb833",
        )
        self.task.refresh_from_db()
        self.assertNotEqual(result.get("action"), "waiting_approval")
        self.assertNotEqual(self.task.status, "awaiting_approval")
        from orchestrator_integration.models import ApprovalRequest

        self.assertFalse(
            ApprovalRequest.objects.filter(task=self.task, status="pending").exists()
        )

    def test_stream_end_skips_hang_close_while_resume_holds_lease(self):
        self.assertTrue(should_skip_hang_close(self.task, "worker-f464c9e1"))
        self.assertFalse(should_skip_hang_close(self.task, "resume-a2efb833"))
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, "running")
        self.assertEqual(self.task.lease_owner, "resume-a2efb833")

    def test_continue_authorize_order_ops_is_write_approval(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            detect_user_write_approval,
        )

        # 「授权订单相关操作」是明确写入/业务写动作授权，不能因无「保存/提交」动词漏判。
        self.assertTrue(detect_user_write_approval(CONTINUE_MSG))
        self.assertTrue(detect_user_write_approval("授权订单相关操作并提交"))
        self.assertFalse(detect_user_write_approval("继续"))
