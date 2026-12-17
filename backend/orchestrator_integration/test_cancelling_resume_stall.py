"""Stop 后 cancelling 粘滞：续跑应能重开并认领；advance 在 cancelling 时跳过。"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase

from langgraph_integration.models import ChatSession
from orchestrator_integration.agent_runtime import (
    reopen_cancelling_task_for_resume,
    request_cancel,
    try_claim_execution,
)
from orchestrator_integration.models import AgentStep, AgentTask
from orchestrator_integration.runtime.create_or_resume import create_or_resume_task
from orchestrator_integration.task_commission import TaskCommission
from orchestrator_integration.task_orchestrator.node_runtime import (
    advance_orchestrator_on_task,
)


def _commission(task_id: str = "tid-cancel-resume") -> TaskCommission:
    return TaskCommission(
        task_id=task_id,
        zone_id="browser",
        playbook_id="browser_act",
        primary_skills=frozenset({"playwright-skill"}),
        auxiliary_skills=frozenset(),
        short_circuit=True,
        draft_writes=False,
        channel="light",
        max_tool_steps=8,
    )


class CancellingResumeStallTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="cancel-resume", password="x")
        self.chat = ChatSession.objects.create(
            user=self.user, session_id="sess-cancel-resume", title="t"
        )

    def test_reopen_cancelling_allows_claim(self):
        task = create_or_resume_task(
            session=self.chat,
            user=self.user,
            project_id=None,
            goal="预览登录页",
            commission=_commission(),
            auth_scope={"allow_actions": ["inspect"]},
            stage_plan=[{"stage_id": "browser_interact", "goal": "x"}],
            lease_owner="worker-old",
        )
        self.assertEqual(task.status, "running")
        AgentStep.objects.create(
            task=task,
            step_number=1,
            step_id="in-flight-1",
            status="running",
            tool_name="execute_skill_script",
        )
        cancel = request_cancel(task)
        self.assertEqual(cancel["status"], "cancelling")
        task.refresh_from_db()
        self.assertEqual(task.status, "cancelling")

        # cancelling 时 claim 必须拒绝
        denied = try_claim_execution(task, "worker-new")
        self.assertFalse(denied.get("acquired"))
        self.assertEqual(denied.get("error_code"), "task_cancelling")

        out = reopen_cancelling_task_for_resume(task)
        self.assertTrue(out.get("reopened"))
        task.refresh_from_db()
        self.assertEqual(task.status, "running")
        self.assertEqual(task.lease_owner, "")
        self.assertFalse(
            AgentStep.objects.filter(
                task=task, status__in=("pending", "running", "unknown")
            ).exists()
        )

        claim = try_claim_execution(task, "worker-new")
        self.assertTrue(claim.get("acquired"), msg=claim)
        self.assertEqual(claim.get("lease_owner"), "worker-new")

    def test_create_or_resume_supplement_reopens_cancelling(self):
        task = create_or_resume_task(
            session=self.chat,
            user=self.user,
            project_id=None,
            goal="预览登录页",
            commission=_commission("tid-sup"),
            lease_owner="worker-a",
        )
        # 有在途步骤时 Stop 保持 cancelling（无在途会直接 cancelled）
        AgentStep.objects.create(
            task=task,
            step_number=1,
            step_id="sup-inflight",
            status="running",
            tool_name="knowledge_search",
        )
        cancel = request_cancel(task)
        self.assertEqual(cancel["status"], "cancelling")
        task.refresh_from_db()
        self.assertEqual(task.status, "cancelling")

        resumed = create_or_resume_task(
            session=self.chat,
            user=self.user,
            project_id=None,
            goal="开放提交订单动作",
            commission=_commission("tid-sup"),
            turn_relation="supplement",
            lease_owner="worker-b",
        )
        self.assertEqual(resumed.pk, task.pk)
        self.assertEqual(resumed.status, "running")
        self.assertEqual(resumed.lease_owner, "worker-b")

    def test_advance_skipped_when_cancelling(self):
        task = AgentTask.objects.create(
            session=self.chat,
            user=self.user,
            public_task_id="adv-cancel-1",
            goal="g",
            status="cancelling",
            current_stage="kb_research",
            facts={"goal": "g"},
        )
        out = advance_orchestrator_on_task(
            task, tool_results=["knowledge hit " * 200]
        )
        self.assertFalse(out.get("advanced"))
        self.assertEqual(out.get("reason"), "task_cancelling")
