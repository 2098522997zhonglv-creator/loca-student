"""第三批：稳定性指标。用注入样本证明计数口径，不测生产分布。"""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from langgraph_integration.models import ChatSession
from orchestrator_integration.agent_runtime import record_step_result
from orchestrator_integration.latency_attribution import (
    close_approval_wait,
    mark_approval_wait_started,
    record_latency,
)
from orchestrator_integration.models import AgentStep, AgentTask, ApprovalRequest, TaskEvent
from orchestrator_integration.production_observability import (
    compute_ops_metrics,
    detect_anomalies,
)
from orchestrator_integration.runtime.lease_service import (
    park_for_approval,
    try_claim_execution,
)
from orchestrator_integration.stability_metrics import classify_event


QA_GOAL = "素材库的文件排序方式是什么"
READONLY_GOAL = "查看需求 V2.13 内容"
EXECUTE_GOAL = "执行模块 27 的全部用例"


class StabilityMetricsTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="stab-user", password="x")
        self.chat = ChatSession.objects.create(
            user=self.user, session_id="sess-stab", title="stab"
        )

    def _task(self, public_id: str, goal: str, **kwargs) -> AgentTask:
        defaults = dict(
            session=self.chat,
            user=self.user,
            public_task_id=public_id,
            goal=goal,
            status="running",
            facts={},
            budget={},
        )
        defaults.update(kwargs)
        return AgentTask.objects.create(**defaults)

    def _event(self, task, event_id: str, event_type: str, payload: dict, **kwargs):
        seq = TaskEvent.objects.filter(task=task).count() + 1
        return TaskEvent.objects.create(
            task=task,
            event_id=event_id,
            sequence=seq,
            event_type=event_type,
            status=kwargs.get("status") or "",
            step_id=kwargs.get("step_id") or "",
            payload=payload,
        )

    def test_one_intercept_event_is_not_counted_twice(self):
        task = self._task("stab-int-1", EXECUTE_GOAL)
        AgentStep.objects.create(
            task=task,
            step_number=1,
            step_id="op-ok",
            status="succeeded",
            tool_name="execute_skill_script",
            evidence={"idempotency_key": "k-ok"},
        )
        self._event(
            task,
            "e-intercept-1",
            "idempotent_replay_blocked",
            {
                "reason": "idempotent_replay_blocked",
                "idempotency_key": "k-ok",
            },
            status="skipped",
            step_id="skip-1",
        )
        metrics = compute_ops_metrics(user_id=self.user.id, limit=20)
        self.assertEqual(metrics["successful_intercept_count"], 1)
        self.assertEqual(metrics["duplicate_op_events"], 1)
        self.assertEqual(metrics["duplicate_request_count"], 0)
        self.assertEqual(metrics["remote_confirmed_duplicate_write_count"], 0)
        self.assertLessEqual(metrics["successful_intercept_rate"], 1.0)
        self.assertNotEqual(metrics["successful_intercept_rate"], 2.0)
        self.assertFalse(metrics.get("production_distribution"))

    def test_classify_event_uses_one_bucket_when_type_and_reason_match(self):
        kind = classify_event(
            {
                "event_type": "idempotent_replay_blocked",
                "payload": {"reason": "idempotent_replay_blocked"},
            }
        )
        self.assertEqual(kind, "successful_intercept")

    def test_three_signal_classes_stay_separate(self):
        task = self._task("stab-split-1", EXECUTE_GOAL)
        self._event(
            task,
            "e-dup-req",
            "lease_held",
            {"reason": "lease_held"},
            status="running",
        )
        self._event(
            task,
            "e-intercept",
            "idempotent_replay_blocked",
            {"reason": "idempotent_replay_blocked"},
            status="skipped",
            step_id="skip-2",
        )
        self._event(
            task,
            "e-remote-dup",
            "remote_duplicate_write_confirmed",
            {
                "reason": "remote_confirmed_duplicate_write",
                "remote_confirmed": True,
                "duplicate_write": True,
                "remote_object_ids": ["rid-a", "rid-b"],
            },
            status="succeeded",
        )
        AgentStep.objects.create(
            task=task,
            step_number=1,
            step_id="w1",
            status="succeeded",
            evidence={
                "idempotency_key": "same-write",
                "remote_object_id": "rid-a",
                "remote_confirmed": True,
            },
            structured_result={"remote_object_id": "rid-a", "remote_confirmed": True},
        )
        AgentStep.objects.create(
            task=task,
            step_number=2,
            step_id="w2",
            status="succeeded",
            evidence={
                "idempotency_key": "same-write",
                "remote_object_id": "rid-b",
                "remote_confirmed": True,
            },
            structured_result={"remote_object_id": "rid-b", "remote_confirmed": True},
        )
        metrics = compute_ops_metrics(user_id=self.user.id, limit=20)
        self.assertEqual(metrics["duplicate_request_count"], 1)
        self.assertEqual(metrics["successful_intercept_count"], 1)
        self.assertGreaterEqual(metrics["remote_confirmed_duplicate_write_count"], 1)
        self.assertEqual(metrics["duplicate_op_rate"], metrics["remote_confirmed_duplicate_write_rate"])

    def test_successful_intercept_is_not_a_duplicate_write(self):
        task = self._task("stab-skip-1", EXECUTE_GOAL)
        record_step_result(
            task,
            tool_name="execute_skill_script",
            tool_input={"command": "python x.py --action add_testcase --name row1"},
            structured={
                "status": "succeeded",
                "operation_id": "op-first",
                "summary": "created",
                "remote_object_id": "rid-1",
                "evidence": {
                    "idempotency_key": "k-write-1",
                    "remote_object_id": "rid-1",
                    "remote_confirmed": True,
                },
            },
            summary="created",
        )
        record_step_result(
            task,
            tool_name="execute_skill_script",
            tool_input={"command": "python x.py --action add_testcase --name row1"},
            structured={
                "status": "skipped",
                "reason": "idempotent_replay_blocked",
                "operation_id": "op-skip",
                "summary": "成功动作不重做",
                "idempotency_key": "k-write-1",
                "evidence": {"idempotency_key": "k-write-1"},
            },
            summary="成功动作不重做",
        )
        metrics = compute_ops_metrics(user_id=self.user.id, limit=20)
        self.assertEqual(metrics["successful_intercept_count"], 1)
        self.assertEqual(metrics["remote_confirmed_duplicate_write_count"], 0)
        self.assertEqual(metrics["duplicate_op_rate"], 0)
        anomalies = detect_anomalies(user_id=self.user.id)
        codes = {a.get("code") for a in (anomalies.get("alerts") or [])}
        self.assertNotIn("high_duplicate_op_rate", codes)

    def test_wait_user_is_excluded_from_active_execution(self):
        task = self._task(
            "stab-wait-1",
            EXECUTE_GOAL,
            status="running",
            facts={"task_goal": {"path": "execute"}},
            budget={"used_duration_ms": 0},
            lease_owner="stab-worker",
        )
        record_latency(task, tool_exec_ms=200)
        task.refresh_from_db()
        ApprovalRequest.objects.create(
            task=task,
            user=self.user,
            interrupt_id="intr-stab-1",
            action_name="execute_skill_script",
            status="pending",
            summary="确认写入",
        )
        park_for_approval(task, interrupt_id="intr-stab-1")
        mark_approval_wait_started(task)
        AgentTask.objects.filter(pk=task.pk).update(
            facts={
                **(AgentTask.objects.get(pk=task.pk).facts or {}),
                "approval_wait_started_at": (
                    timezone.now() - timedelta(seconds=5)
                ).isoformat(),
            }
        )
        task.refresh_from_db()
        close_approval_wait(task)
        task.refresh_from_db()
        task.status = "completed"
        task.completed_at = timezone.now()
        task.save(update_fields=["status", "completed_at", "updated_at"])

        metrics = compute_ops_metrics(user_id=self.user.id, limit=20)
        by_type = metrics.get("by_task_type") or {}
        execute = by_type.get("execute") or {}
        self.assertGreaterEqual(metrics.get("avg_wait_user_ms") or 0, 4000)
        self.assertEqual(metrics.get("avg_active_execution_ms"), 200)
        self.assertEqual(execute.get("avg_active_execution_ms"), 200)
        self.assertGreaterEqual(execute.get("avg_wait_user_ms") or 0, 4000)
        self.assertEqual(execute.get("completion_p50_ms"), 200)
        self.assertNotEqual(execute.get("completion_p50_ms"), metrics.get("avg_wait_user_ms"))
        self.assertFalse(metrics.get("production_distribution"))

    def test_metrics_are_split_by_task_type(self):
        qa = self._task(
            "stab-qa-1",
            QA_GOAL,
            status="completed",
            completed_at=timezone.now(),
            facts={"task_goal": {"path": "qa"}},
            budget={"used_duration_ms": 80},
        )
        readonly = self._task(
            "stab-ro-1",
            READONLY_GOAL,
            status="completed",
            completed_at=timezone.now(),
            facts={"task_goal": {"path": "readonly"}},
            budget={"used_duration_ms": 120, "resume_count": 1},
        )
        execute = self._task(
            "stab-ex-1",
            EXECUTE_GOAL,
            status="completed",
            completed_at=timezone.now(),
            facts={"task_goal": {"path": "execute"}},
            budget={"used_duration_ms": 400},
        )
        AgentStep.objects.create(
            task=qa,
            step_number=1,
            step_id="qa-1",
            status="succeeded",
            duration_ms=80,
        )
        AgentStep.objects.create(
            task=readonly,
            step_number=1,
            step_id="ro-1",
            status="succeeded",
            duration_ms=120,
        )
        AgentStep.objects.create(
            task=execute,
            step_number=1,
            step_id="ex-1",
            status="succeeded",
            duration_ms=400,
        )
        self._event(
            readonly,
            "e-resume-ro",
            "task_resumed",
            {"reason": "续跑"},
            status="running",
        )
        ApprovalRequest.objects.create(
            task=execute,
            user=self.user,
            interrupt_id="intr-stab-type",
            action_name="execute_skill_script",
            status="consumed",
            summary="确认写入",
        )
        metrics = compute_ops_metrics(user_id=self.user.id, limit=20)
        by_type = metrics.get("by_task_type") or {}
        self.assertIn("qa", by_type)
        self.assertIn("readonly", by_type)
        self.assertIn("execute", by_type)
        self.assertEqual(by_type["qa"]["completion_p50_ms"], 80)
        self.assertEqual(by_type["readonly"]["completion_p50_ms"], 120)
        self.assertEqual(by_type["execute"]["completion_p50_ms"], 400)
        self.assertIsNotNone(by_type["qa"]["first_effective_result_ms_p50"])
        self.assertIsNotNone(by_type["execute"]["completion_p95_ms"])
        self.assertIsNotNone(by_type["qa"]["avg_no_progress_ms"])
        self.assertEqual(by_type["readonly"]["recovery_progress_rate"], 1.0)
        self.assertEqual(by_type["execute"]["human_intervention_rate"], 1.0)
        self.assertEqual(by_type["qa"]["human_intervention_rate"], 0.0)

    def test_legitimate_progress_and_autonomous_resume_still_work(self):
        task = self._task(
            "stab-resume-1",
            EXECUTE_GOAL,
            lease_owner="stab-owner",
            facts={"task_goal": {"path": "execute"}},
        )
        step = record_step_result(
            task,
            tool_name="knowledge_search",
            tool_input={"query": "模块 27"},
            structured={"status": "succeeded", "duration_ms": 30, "summary": "命中"},
            summary="命中",
        )
        task.refresh_from_db()
        self.assertEqual(step.status, "succeeded")
        self.assertNotEqual(task.status, "blocked")
        ApprovalRequest.objects.create(
            task=task,
            user=self.user,
            interrupt_id="intr-stab-resume",
            action_name="execute_skill_script",
            status="pending",
            summary="确认写入",
        )
        park_for_approval(task, interrupt_id="intr-stab-resume")
        task.refresh_from_db()
        self.assertEqual(task.status, "awaiting_approval")
        claimed = try_claim_execution(task, "resume-worker")
        self.assertTrue(claimed.get("acquired"), claimed)
        task.refresh_from_db()
        self.assertEqual(task.status, "running")
        follow = record_step_result(
            task,
            tool_name="execute_skill_script",
            tool_input={"command": "get_modules"},
            structured={"status": "succeeded", "duration_ms": 40, "summary": "ok"},
            summary="ok",
        )
        task.refresh_from_db()
        self.assertEqual(follow.status, "succeeded")
        self.assertEqual(task.status, "running")
        metrics = compute_ops_metrics(user_id=self.user.id, limit=20)
        execute = (metrics.get("by_task_type") or {}).get("execute") or {}
        self.assertGreaterEqual(execute.get("human_intervention_count") or 0, 1)

    def test_stage_metrics_count_progress_duration_and_failure_reasons(self):
        task = self._task("stab-stage-1", READONLY_GOAL, current_stage="query_case_list")
        AgentStep.objects.create(
            task=task,
            step_number=1,
            step_id="list-ok",
            stage_id="query_case_list",
            status="succeeded",
            tool_name="execute_skill_script",
            duration_ms=80,
        )
        AgentStep.objects.create(
            task=task,
            step_number=2,
            step_id="detail-fail",
            stage_id="query_case_detail",
            status="failed",
            tool_name="execute_skill_script",
            duration_ms=40,
            structured_result={"error_code": "detail_read_failed"},
        )
        self._event(
            task,
            "e-stage-block",
            "task_blocked",
            {
                "blocker_code": "missing_evidence",
                "current_stage": "query_case_detail",
            },
            status="blocked",
        )
        metrics = compute_ops_metrics(user_id=self.user.id, limit=20)
        by_stage = metrics.get("by_stage") or {}
        listed = by_stage.get("query_case_list") or {}
        detail = by_stage.get("query_case_detail") or {}
        self.assertEqual(listed.get("progress_steps"), 1)
        self.assertEqual(listed.get("progress_ms"), 80)
        self.assertEqual(listed.get("avg_progress_ms"), 80)
        self.assertEqual(detail.get("failed_steps"), 1)
        self.assertEqual(detail.get("failed_ms"), 40)
        self.assertEqual((detail.get("failure_reasons") or {}).get("detail_read_failed"), 1)
        self.assertEqual((detail.get("failure_reasons") or {}).get("missing_evidence"), 1)
        quality = __import__(
            "orchestrator_integration.agent_runtime", fromlist=["quality_metrics"]
        ).quality_metrics(user_id=self.user.id)
        self.assertEqual(
            ((quality.get("by_stage") or {}).get("query_case_list") or {}).get(
                "progress_ms"
            ),
            80,
        )
