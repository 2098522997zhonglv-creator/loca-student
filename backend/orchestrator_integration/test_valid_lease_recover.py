"""验收 P1：有效租约回收、领取校验，以及新模块目标的记录隔离。"""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from langgraph_integration.models import ChatSession
from orchestrator_integration.long_task_runtime import (
    accept_long_task,
    reclaim_independent_long_tasks,
    waiting_for_authorization,
)
from orchestrator_integration.models import AgentTask
from orchestrator_integration.runtime.lease_service import try_claim_execution
from orchestrator_integration.task_goal import (
    parse_task_goal,
    persist_task_goal_into_facts,
)
from projects.models import Project

GOAL_M2 = "全面真实只读验收：查模块、查模块2用例列表、读取前三条用例详情；不要跑用例"
GOAL_M35 = "全面真实只读验收：查模块、查模块35用例列表、读取前三条用例详情；不要跑用例"


class ValidLeaseRecoverTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="lease-p1", password="x")
        self.project = Project.objects.create(name="lease-p1", creator=self.user)
        self.session = ChatSession.objects.create(
            user=self.user,
            project=self.project,
            session_id="sess-lease-p1",
            title="lease",
        )

    def _accept(self, message=GOAL_M2):
        return accept_long_task(
            user=self.user,
            project=self.project,
            session_id=self.session.session_id,
            message=message,
        )

    def test_queued_task_with_live_holder_keeps_lease(self):
        task = self._accept()
        AgentTask.objects.filter(pk=task.pk).update(
            status="queued",
            lease_owner="live-worker",
            lease_expires_at=timezone.now() + timedelta(minutes=10),
            version=3,
        )
        out = reclaim_independent_long_tasks()
        task.refresh_from_db()
        self.assertNotIn(task.public_task_id, out.get("requeued") or [])
        self.assertEqual(task.status, "queued")
        self.assertEqual(task.lease_owner, "live-worker")
        self.assertEqual(task.version, 3)

    def test_blocked_waiting_authorization_is_not_requeued(self):
        task = self._accept()
        facts = dict(task.facts or {})
        facts["unique_blocker"] = {
            "blocker_code": "waiting_skill_authorization",
            "wait_kind": "waiting_skill_authorization",
        }
        AgentTask.objects.filter(pk=task.pk).update(
            status="blocked",
            lease_owner="",
            lease_expires_at=None,
            facts=facts,
            acceptance={
                "ok": False,
                "root_cause": "waiting_skill_authorization",
                "unique_blocker_code": "waiting_skill_authorization",
            },
        )
        task.refresh_from_db()
        self.assertTrue(waiting_for_authorization(task))
        out = reclaim_independent_long_tasks()
        task.refresh_from_db()
        self.assertNotIn(task.public_task_id, out.get("requeued") or [])
        self.assertEqual(task.status, "blocked")
        resumed = accept_long_task(
            user=self.user,
            project=self.project,
            session_id=self.session.session_id,
            message="继续",
            resume_task_id=task.public_task_id,
        )
        resumed.refresh_from_db()
        self.assertEqual(resumed.pk, task.pk)
        self.assertEqual(resumed.status, "blocked")

    def test_claim_rejects_stale_holder_and_version(self):
        task = self._accept()
        first = try_claim_execution(task, "worker-a")
        self.assertTrue(first.get("acquired"))
        task.refresh_from_db()
        stale_version = int(task.version) - 1
        denied_version = try_claim_execution(
            task,
            "worker-b",
            expected_version=stale_version,
            expected_holder="worker-a",
        )
        self.assertFalse(denied_version.get("acquired"))
        self.assertEqual(denied_version.get("error_code"), "version_conflict")
        denied_holder = try_claim_execution(
            task,
            "worker-b",
            expected_version=int(task.version),
            expected_holder="",
        )
        self.assertFalse(denied_holder.get("acquired"))
        self.assertEqual(denied_holder.get("error_code"), "holder_mismatch")
        task.refresh_from_db()
        self.assertEqual(task.lease_owner, "worker-a")
        self.assertEqual(task.status, "running")

    def test_expired_lease_still_requeues(self):
        task = self._accept()
        AgentTask.objects.filter(pk=task.pk).update(
            status="running",
            lease_owner="dead-worker",
            lease_expires_at=timezone.now() - timedelta(seconds=5),
        )
        out = reclaim_independent_long_tasks()
        task.refresh_from_db()
        self.assertIn(task.public_task_id, out.get("requeued") or [])
        self.assertEqual(task.status, "queued")
        self.assertEqual(task.lease_owner, "")

    def test_new_module_goal_does_not_reuse_prior_records(self):
        task = self._accept(GOAL_M2)
        facts = persist_task_goal_into_facts(dict(task.facts or {}), parse_task_goal(GOAL_M2))
        facts["checkpoint_evidence"] = {
            "query_case_list": {"status": "passed", "evidence": {"module_id": 2}}
        }
        facts["discovery_evidence"] = {
            "module_id": 2,
            "list_scope_records": {"module:2": {"count": 8}},
        }
        AgentTask.objects.filter(pk=task.pk).update(facts=facts, goal=GOAL_M2)
        other = self._accept(GOAL_M35)
        task.refresh_from_db()
        other.refresh_from_db()
        self.assertNotEqual(other.pk, task.pk)
        self.assertEqual((task.facts or {}).get("task_goal", {}).get("module_id"), 2)
        self.assertIn("query_case_list", (task.facts or {}).get("checkpoint_evidence") or {})
        self.assertEqual((other.facts or {}).get("task_goal", {}).get("module_id"), 35)
        self.assertFalse((other.facts or {}).get("checkpoint_evidence"))
        self.assertFalse((other.facts or {}).get("discovery_evidence"))

    def test_persist_new_module_goal_drops_conflicting_records(self):
        facts = persist_task_goal_into_facts({}, parse_task_goal(GOAL_M2))
        facts["checkpoint_evidence"] = {"query_modules": {"status": "passed"}}
        facts["discovery_evidence"] = {"module_id": 2}
        updated = persist_task_goal_into_facts(facts, parse_task_goal(GOAL_M35))
        self.assertEqual(updated["task_goal"]["module_id"], 35)
        self.assertNotIn("checkpoint_evidence", updated)
        self.assertNotIn("discovery_evidence", updated)
        same = persist_task_goal_into_facts(facts, parse_task_goal(GOAL_M2))
        self.assertIn("checkpoint_evidence", same)

    def test_same_module_scope_expand_keeps_list_evidence(self):
        facts = persist_task_goal_into_facts(
            {}, parse_task_goal("查询模块2的用例列表")
        )
        facts["checkpoint_evidence"] = {
            "query_modules": {"status": "passed"},
            "query_case_list": {
                "status": "passed",
                "evidence": {"operation_id": "list-2"},
            },
        }
        facts["discovery_evidence"] = {
            "module_id": 2,
            "list_query_ok": True,
            "list_operation_id": "list-2",
            "list_case_ids": [11, 12, 13, 14],
            "list_case_count_platform": 4,
        }
        facts["structured_results"] = {"case_count": 4}
        updated = persist_task_goal_into_facts(
            facts, parse_task_goal("查询模块2的用例列表并读取前3条详情")
        )
        self.assertEqual(updated["task_goal"]["readonly_scope"], "list_detail")
        self.assertEqual(updated["task_goal"]["detail_count"], 3)
        self.assertEqual(
            (updated.get("checkpoint_evidence") or {}).get("query_case_list", {}).get(
                "status"
            ),
            "passed",
        )
        self.assertEqual(
            (updated.get("discovery_evidence") or {}).get("list_case_ids"),
            [11, 12, 13, 14],
        )
        self.assertNotIn("query_case_detail", updated.get("checkpoint_evidence") or {})
        self.assertNotIn("structured_results", updated)
        self.assertEqual((updated.get("plan_scope_change") or {}).get("operator"), "")

    def test_larger_list_request_drops_short_list_evidence(self):
        facts = persist_task_goal_into_facts(
            {}, parse_task_goal("列前 20 条，读前 3 条详情")
        )
        facts["checkpoint_evidence"] = {
            "query_case_list": {"status": "passed"},
            "query_case_detail": {"status": "passed"},
        }
        facts["discovery_evidence"] = {
            "list_query_ok": True,
            "list_case_ids": list(range(1, 21)),
            "list_case_count_platform": 32,
            "detail_reads": [
                {"case_id": 1, "operation_id": "d1"},
                {"case_id": 2, "operation_id": "d2"},
                {"case_id": 3, "operation_id": "d3"},
            ],
        }
        updated = persist_task_goal_into_facts(
            facts, parse_task_goal("列前 25 条，读前 3 条详情")
        )
        self.assertNotIn(
            "query_case_list", updated.get("checkpoint_evidence") or {}
        )
        self.assertFalse((updated.get("discovery_evidence") or {}).get("list_query_ok"))
        self.assertNotIn(
            "query_case_detail", updated.get("checkpoint_evidence") or {}
        )
