"""第二阶段：续跑策略、计划版本失效和终态对账。"""

from __future__ import annotations

from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from langgraph_integration.models import ChatSession
from orchestrator_integration.action_receipt import apply_action_receipts
from orchestrator_integration.agent_runtime import apply_acceptance
from orchestrator_integration.long_task_runtime import (
    accept_long_task,
    reclaim_independent_long_tasks,
    remaining_checkpoints,
)
from orchestrator_integration.models import AgentTask
from orchestrator_integration.production_observability import compute_ops_metrics
from orchestrator_integration.runtime.resume_policy import (
    classify_resume_blocker,
    evaluate_resume_execution,
)
from orchestrator_integration.task_goal import parse_task_goal, persist_task_goal_into_facts
from orchestrator_integration.terminal_reconcile import check_terminal_consistency
from projects.models import Project


class ResumePolicyEngineTests(SimpleTestCase):
    def _task(self, **kwargs):
        facts = kwargs.pop("facts", {})
        return SimpleNamespace(
            status=kwargs.get("status", "blocked"),
            facts=facts,
            budget=kwargs.get("budget", {}),
            acceptance=kwargs.get("acceptance", {}),
            plan_version=kwargs.get("plan_version", 1),
            lease_generation=kwargs.get("lease_generation", 2),
            final_response="",
        )

    def test_blocker_kinds_are_distinct(self):
        self.assertEqual(classify_resume_blocker("skill_not_authorized"), "missing_auth")
        self.assertEqual(classify_resume_blocker("missing_capability"), "missing_skill")
        self.assertEqual(
            classify_resume_blocker("missing_environment"), "environment_unreachable"
        )
        self.assertEqual(classify_resume_blocker("missing_evidence"), "missing_evidence")

    def test_readonly_evidence_gap_can_auto_resume(self):
        task = self._task(
            facts={
                "readonly_verify": True,
                "task_goal": {"path": "readonly"},
                "unique_blocker": {"blocker_code": "missing_evidence"},
                "plan_version": 1,
                "scope_contract": {"plan_version": 1, "required_checkpoints": []},
            }
        )
        decision = evaluate_resume_execution(task, user_continue=False)
        self.assertTrue(decision["allow"])
        self.assertTrue(decision["auto"])
        self.assertEqual(decision["blocker_kind"], "missing_evidence")

    def test_write_and_auth_need_human(self):
        write_task = self._task(
            facts={
                "task_goal": {"path": "write"},
                "unique_blocker": {"blocker_code": "missing_evidence"},
            }
        )
        write_decision = evaluate_resume_execution(write_task, user_continue=False)
        self.assertFalse(write_decision["allow"])
        self.assertTrue(write_decision["requires_human"])

        auth_task = self._task(
            facts={
                "task_goal": {"path": "readonly"},
                "unique_blocker": {"blocker_code": "waiting_skill_authorization"},
            }
        )
        auto = evaluate_resume_execution(auth_task, user_continue=False)
        self.assertFalse(auto["allow"])
        self.assertEqual(auto["reason"], "missing_auth")
        user = evaluate_resume_execution(auth_task, user_continue=True)
        self.assertTrue(user["allow"])
        self.assertTrue(user["requires_human"])

    def test_stale_generation_and_plan_mismatch_block_resume(self):
        task = self._task(
            lease_generation=4,
            facts={
                "plan_version": 2,
                "scope_contract": {"plan_version": 1},
                "task_goal": {"path": "readonly"},
            },
        )
        stale = evaluate_resume_execution(task, lease_generation=3, user_continue=True)
        self.assertFalse(stale["allow"])
        self.assertEqual(stale["reason"], "stale_generation")
        mismatch = evaluate_resume_execution(task, lease_generation=4, user_continue=True)
        self.assertFalse(mismatch["allow"])
        self.assertEqual(mismatch["reason"], "plan_version_mismatch")


class PlanVersionScopeTests(SimpleTestCase):
    def test_scope_change_archives_old_checkpoints(self):
        first = parse_task_goal("列出模块2全部用例")
        facts = persist_task_goal_into_facts(
            {
                "plan_version": 1,
                "checkpoint_evidence": {
                    "query_case_list": {"status": "passed", "plan_version": 1}
                },
            },
            first,
        )
        second = parse_task_goal(
            "只读查询用例 620 的详情，列出步骤和预期结果；不要查询模块或用例列表"
        )
        updated = persist_task_goal_into_facts(facts, second)
        self.assertEqual(updated.get("plan_version"), 2)
        self.assertTrue(updated.get("checkpoint_evidence_history"))
        self.assertNotIn("query_case_list", updated.get("checkpoint_evidence") or {})
        self.assertEqual(
            (updated.get("scope_contract") or {}).get("required_checkpoints"),
            ["query_case_detail"],
        )

    def test_stale_plan_version_checkpoint_stays_remaining(self):
        task = SimpleNamespace(
            facts={
                "plan_version": 2,
                "scope_contract": {"required_checkpoints": ["query_case_detail"]},
                "checkpoint_evidence": {
                    "query_case_detail": {"status": "passed", "plan_version": 1}
                },
                "task_plan": {"nodes": [{"node_id": "query_case_detail"}]},
            },
            plan_version=2,
            current_stage="query_case_detail",
        )
        self.assertEqual(remaining_checkpoints(task), ["query_case_detail"])


class TerminalReconcileTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="phase2", password="x")
        self.project = Project.objects.create(name="phase2", creator=self.user)
        self.session = ChatSession.objects.create(
            user=self.user,
            project=self.project,
            session_id="sess-phase2",
            title="phase2",
        )
        self.task = AgentTask.objects.create(
            session=self.session,
            user=self.user,
            project=self.project,
            public_task_id="phase2term",
            goal="只读查询",
            status="running",
            facts={},
        )

    def test_blocked_delivery_reconciles_and_late_receipt_stays_rejected(self):
        apply_acceptance(
            self.task,
            {"ok": False, "final_report": "阻塞终答", "reasons": ["缺证据"]},
        )
        self.task.refresh_from_db()
        apply_action_receipts(
            self.task,
            [{"status": "success", "idempotency_key": "late", "summary": "成功"}],
            finalize=False,
            source="auto_resume",
        )
        self.task.refresh_from_db()
        result = check_terminal_consistency(self.task)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["final_response"], "阻塞终答")
        self.assertGreaterEqual(result["late_receipt_count"], 1)
        metrics = compute_ops_metrics(user_id=self.user.id, limit=20)
        self.assertEqual(metrics.get("final_consistency_rate"), 1.0)
        self.assertEqual(metrics.get("duplicate_terminal_event"), 0)
        self.assertEqual(metrics.get("stale_receipt_rejection_rate"), 1.0)


class IndependentAutoResumeTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="phase2auto", password="x")
        self.project = Project.objects.create(name="phase2auto", creator=self.user)
        self.session = ChatSession.objects.create(
            user=self.user,
            project=self.project,
            session_id="sess-phase2-auto",
            title="phase2auto",
        )

    def _block(self, code: str, resume_count: int = 0):
        task = accept_long_task(
            user=self.user,
            project=self.project,
            session_id=self.session.session_id,
            message="全面真实只读验收：查模块、查模块2用例列表、读取前三条用例详情；不要跑用例",
        )
        facts = dict(task.facts or {})
        facts["unique_blocker"] = {"blocker_code": code}
        facts["readonly_verify"] = True
        budget = dict(task.budget or {})
        budget["resume_count"] = resume_count
        AgentTask.objects.filter(pk=task.pk).update(
            status="blocked",
            lease_owner="",
            lease_expires_at=None,
            facts=facts,
            budget=budget,
            acceptance={"ok": False, "unique_blocker_code": code, "root_cause": code},
        )
        task.refresh_from_db()
        return task

    def test_readonly_evidence_gap_requeues(self):
        task = self._block("missing_evidence")
        out = reclaim_independent_long_tasks()
        task.refresh_from_db()
        self.assertIn(task.public_task_id, out.get("requeued") or [])
        self.assertEqual(task.status, "queued")
        self.assertEqual(int((task.budget or {}).get("resume_count") or 0), 1)
        self.assertTrue((task.facts or {}).get("resume_policy", {}).get("auto"))

    def test_environment_block_stays_for_human(self):
        task = self._block("missing_environment")
        out = reclaim_independent_long_tasks()
        task.refresh_from_db()
        self.assertNotIn(task.public_task_id, out.get("requeued") or [])
        self.assertEqual(task.status, "blocked")
        self.assertEqual(
            ((task.facts or {}).get("resume_policy") or {}).get("reason"),
            "environment_unreachable",
        )

    def test_auto_resume_cap_stays_blocked(self):
        task = self._block("missing_evidence", resume_count=3)
        out = reclaim_independent_long_tasks()
        task.refresh_from_db()
        self.assertNotIn(task.public_task_id, out.get("requeued") or [])
        self.assertEqual(task.status, "blocked")
        self.assertEqual(
            ((task.facts or {}).get("resume_policy") or {}).get("reason"),
            "auto_resume_cap",
        )
