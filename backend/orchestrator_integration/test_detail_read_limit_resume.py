"""detail_read_limit 续跑：按当前事实恢复读取，或停在明确 blocked。"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase

from langgraph_integration.models import ChatSession
from orchestrator_integration.models import AgentTask
from orchestrator_integration.runtime.create_or_resume import create_or_resume_task
from orchestrator_integration.task_commission import TaskCommission


def _commission() -> TaskCommission:
    return TaskCommission(
        task_id="tid-detail-limit-resume",
        zone_id="execute",
        playbook_id="testcase_execute",
        primary_skills=frozenset({"ui-automation"}),
        auxiliary_skills=frozenset(),
        short_circuit=True,
        draft_writes=False,
        channel="light",
        max_tool_steps=8,
    )


def _halt_would_stop_after_first_step(task) -> bool:
    facts = dict(task.facts or {})
    halt = bool(facts.get("halt_agent_loop"))
    status_blocked = str(task.status or "") == "blocked"
    return halt or status_blocked


class DetailReadLimitResumeTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username="detail-limit-resume", password="x"
        )
        self.chat = ChatSession.objects.create(
            user=self.user, session_id="sess-detail-limit-resume", title="t"
        )

    def _blocked_task(self, *, facts, auth_scope=None, public_id="d8aca924baa9"):
        return AgentTask.objects.create(
            session=self.chat,
            user=self.user,
            public_task_id=public_id,
            goal="执行模块用例",
            status="blocked",
            current_stage="run_or_browser",
            auth_scope=auth_scope or {},
            facts=facts,
            acceptance={
                "ok": False,
                "root_cause": "detail_read_limit",
                "unique_blocker_code": "detail_read_limit",
            },
            budget={
                "max_tool_actions": 200,
                "used_tool_actions": 27,
                "expected_business_steps": 3,
                "completed_business_steps": 1,
            },
        )

    def _resume(self, task, message="继续"):
        return create_or_resume_task(
            session=self.chat,
            user=self.user,
            project_id=None,
            goal=message,
            commission=_commission(),
            lease_owner="worker-detail-limit",
            turn_relation="continue" if message == "继续" else "supplement",
        )

    def test_continue_restores_listed_reads_without_clearing_records(self):
        reads = [686, 685, 684]
        listed = [681, 682, 683, 684, 685, 686]
        task = self._blocked_task(
            facts={
                "halt_agent_loop": True,
                "halt_agent_loop_reason": "detail_read_limit",
                "unique_blocker": {
                    "blocker_code": "detail_read_limit",
                    "wait_kind": "detail_read_limit",
                    "reasons": ["最多 3 条；已读 [686, 685, 684]"],
                },
                "detail_read_limit": {
                    "blocker_code": "detail_read_limit",
                    "limit": 3,
                    "already": reads,
                    "attempted_case_id": 683,
                },
                "preview_entry": {
                    "url": "https://admin.example/#/goods-preview?id=264370",
                    "product_id": 264370,
                },
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": listed,
                    "list_operation_id": "op-list",
                    "detail_reads": list(reads),
                    "detail_limit_hit": True,
                },
            }
        )
        resumed = self._resume(task)
        resumed.refresh_from_db()
        facts = dict(resumed.facts or {})
        disc = dict(facts.get("discovery_evidence") or {})
        recovery = dict(facts.get("last_blocker_recovery") or {})

        self.assertEqual(resumed.status, "running")
        self.assertFalse(facts.get("halt_agent_loop"))
        self.assertFalse(facts.get("unique_blocker"))
        self.assertFalse(facts.get("detail_read_limit"))
        self.assertEqual(list(disc.get("detail_reads") or []), reads)
        self.assertEqual(recovery.get("action"), "cleared_stall")
        self.assertFalse(
            resumed.status == "running" and facts.get("halt_agent_loop")
        )
        self.assertFalse(_halt_would_stop_after_first_step(resumed))

        from orchestrator_integration.execute_flow_guard import detail_read_cap

        self.assertGreater(detail_read_cap(facts, 683), len(reads))

    def test_continue_keeps_blocked_when_cap_still_exhausted(self):
        reads = [686, 685, 684]
        task = self._blocked_task(
            public_id="detailimitkeep1",
            facts={
                "halt_agent_loop": True,
                "halt_agent_loop_reason": "detail_read_limit",
                "unique_blocker": {
                    "blocker_code": "detail_read_limit",
                    "wait_kind": "detail_read_limit",
                    "reasons": ["最多 3 条；已读 [686, 685, 684]"],
                },
                "detail_read_limit": {
                    "blocker_code": "detail_read_limit",
                    "limit": 3,
                    "already": reads,
                },
                "discovery_evidence": {
                    "detail_reads": list(reads),
                    "detail_limit_hit": True,
                },
            },
        )
        resumed = self._resume(task)
        resumed.refresh_from_db()
        facts = dict(resumed.facts or {})
        disc = dict(facts.get("discovery_evidence") or {})
        recovery = dict(facts.get("last_blocker_recovery") or {})

        self.assertEqual(resumed.status, "blocked")
        self.assertEqual(
            (facts.get("unique_blocker") or {}).get("blocker_code"),
            "detail_read_limit",
        )
        self.assertEqual(list(disc.get("detail_reads") or []), reads)
        self.assertEqual(recovery.get("action"), "keep_blocked")
        self.assertFalse(
            resumed.status == "running" and facts.get("halt_agent_loop")
        )
        # 明确停在 blocked：短路条件成立，不会进模型后再被残留 halt 停住
        self.assertEqual(resumed.status, "blocked")
        self.assertTrue(facts.get("halt_agent_loop"))

    def test_supplement_resume_does_not_leave_running_with_halt(self):
        reads = [686, 685, 684]
        task = self._blocked_task(
            public_id="detailimitsupp1",
            facts={
                "halt_agent_loop": True,
                "halt_agent_loop_reason": "detail_read_limit",
                "unique_blocker": {
                    "blocker_code": "detail_read_limit",
                    "wait_kind": "detail_read_limit",
                },
                "discovery_evidence": {"detail_reads": list(reads)},
            },
        )
        resumed = self._resume(task, message="授权步数")
        resumed.refresh_from_db()
        facts = dict(resumed.facts or {})
        self.assertNotEqual(resumed.status, "running")
        self.assertEqual(resumed.status, "blocked")
        self.assertFalse(
            resumed.status == "running" and facts.get("halt_agent_loop")
        )
        self.assertEqual(
            list((facts.get("discovery_evidence") or {}).get("detail_reads") or []),
            reads,
        )
