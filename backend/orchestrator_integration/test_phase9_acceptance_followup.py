"""第九阶段：终答同源补齐、历史回填回退对话、只读结构化调用不误拦。"""

from __future__ import annotations

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from langgraph_integration.models import ChatSession
from orchestrator_integration.agent_runtime import (
    apply_acceptance,
    commit_user_delivery,
    record_step_result,
    task_snapshot,
)
from orchestrator_integration.idempotency import should_inject_idempotency
from orchestrator_integration.models import AgentTask, TaskEvent
from orchestrator_integration.production_observability import audit_final_delivery
from orchestrator_integration.resume_execution import (
    guard_side_effect_replay,
    is_side_effect_command,
)
from orchestrator_integration.terminal_reconcile import repair_terminal_task
from projects.models import Project

DETAIL_REPORT = "用例详情已读取：步骤与预期结果齐全。"
BLOCK_CORRECTION = "任务已阻塞，进度 1/1，验收未通过。"
GET_CASES = "python loca_stude_tools.py --action get_testcases --module_id 2 --limit 25"
ADD_CASE = "python loca_stude_tools.py --action add_testcase --module_id 2 --name alpha"


class DeliveryAlignTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="phase9", password="x")
        self.project = Project.objects.create(name="phase9", creator=self.user)
        self.session = ChatSession.objects.create(
            user=self.user,
            project=self.project,
            session_id="sess-phase9",
            title="phase9",
        )
        self.task = AgentTask.objects.create(
            session=self.session,
            user=self.user,
            project=self.project,
            public_task_id="phase9align01",
            goal="只读查询用例详情",
            status="running",
            current_stage="query_case_detail",
            facts={"readonly_verify": True},
        )

    def test_failed_and_final_delivery_share_committed_text(self):
        apply_acceptance(
            self.task,
            {"ok": False, "final_report": DETAIL_REPORT, "reasons": ["缺证据"]},
        )
        self.task.refresh_from_db()
        AgentTask.objects.filter(pk=self.task.pk).update(status="failed")
        self.task.refresh_from_db()
        event = TaskEvent.objects.create(
            task=self.task,
            event_id="phase9-failed-1",
            sequence=(
                (
                    TaskEvent.objects.filter(task=self.task)
                    .order_by("-sequence")
                    .values_list("sequence", flat=True)
                    .first()
                    or 0
                )
                + 1
            ),
            event_type="task_failed",
            status="failed",
            payload={"final_response": DETAIL_REPORT},
        )
        audit_final_delivery(self.task, acceptance=self.task.acceptance)
        commit_user_delivery(
            self.task,
            BLOCK_CORRECTION,
            model_final_raw=DETAIL_REPORT,
        )
        self.task.refresh_from_db()
        event.refresh_from_db()
        snap = task_snapshot(self.task)
        final_delivery = (
            TaskEvent.objects.filter(task=self.task, event_type="final_delivery")
            .order_by("-sequence")
            .first()
        )
        self.assertEqual(self.task.final_response, BLOCK_CORRECTION)
        self.assertEqual(snap.get("final_response"), BLOCK_CORRECTION)
        self.assertEqual((event.payload or {}).get("final_response"), BLOCK_CORRECTION)
        self.assertIsNotNone(final_delivery)
        self.assertEqual(
            (final_delivery.payload or {}).get("final_response"),
            BLOCK_CORRECTION,
        )
        self.assertEqual((self.task.facts or {}).get("model_final_raw"), DETAIL_REPORT)

    def test_legacy_empty_final_falls_back_to_chat(self):
        apply_acceptance(
            self.task,
            {"ok": False, "final_report": "", "reasons": ["缺证据"]},
        )
        self.task.refresh_from_db()
        AgentTask.objects.filter(pk=self.task.pk).update(
            final_response="",
            facts={
                **dict(self.task.facts or {}),
                "last_final_report": "",
                "terminal_delivery": {
                    "status": "blocked",
                    "final_response": "",
                    "delivery_version": 1,
                },
            },
            acceptance={"ok": False, "final_report": "", "reasons": ["缺证据"]},
        )
        TaskEvent.objects.filter(task=self.task, event_type="task_blocked").update(
            payload={"final_response": ""}
        )
        self.task.refresh_from_db()
        with patch(
            "orchestrator_integration.terminal_reconcile.last_chat_assistant_text",
            return_value="历史阻塞说明来自对话。",
        ):
            repaired = repair_terminal_task(self.task)
        self.task.refresh_from_db()
        self.assertTrue(repaired.get("repaired"))
        self.assertEqual(self.task.final_response, "历史阻塞说明来自对话。")
        snap = task_snapshot(self.task)
        self.assertEqual(snap.get("final_response"), "历史阻塞说明来自对话。")

    def test_repair_command_backfills_legacy_task(self):
        apply_acceptance(
            self.task,
            {"ok": False, "final_report": "命令回填终答", "reasons": ["缺证据"]},
        )
        AgentTask.objects.filter(pk=self.task.pk).update(
            final_response="",
            facts={
                **dict(self.task.facts or {}),
                "last_final_report": "",
                "terminal_delivery": {
                    "status": "blocked",
                    "final_response": "",
                    "delivery_version": 1,
                },
            },
        )
        call_command("repair_terminal_tasks", limit=20)
        self.task.refresh_from_db()
        self.assertEqual(self.task.final_response, "命令回填终答")


class ReadonlyStructuredIdempotencyTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="phase9id", password="x")
        self.project = Project.objects.create(name="phase9id", creator=self.user)
        self.session = ChatSession.objects.create(
            user=self.user,
            project=self.project,
            session_id="sess-phase9id",
            title="phase9id",
        )
        self.task = AgentTask.objects.create(
            session=self.session,
            user=self.user,
            project=self.project,
            public_task_id="phase9idem01",
            goal="只读列出用例",
            status="running",
        )

    def test_first_readonly_structured_call_is_not_side_effect(self):
        self.assertFalse(is_side_effect_command("loca-stude", GET_CASES))
        self.assertFalse(should_inject_idempotency("loca-stude", GET_CASES))
        self.assertFalse(is_side_effect_command("loca-stude", ""))
        guard = guard_side_effect_replay(
            self.task, skill_name="loca-stude", command=GET_CASES
        )
        self.assertFalse(guard.get("skip"), guard)

    def test_successful_readonly_query_can_run_again(self):
        record_step_result(
            self.task,
            tool_name="loca-stude",
            tool_input={"skill_name": "loca-stude", "command": GET_CASES},
            structured={
                "status": "succeeded",
                "operation_id": "op-list-1",
                "summary": "listed 25",
            },
        )
        guard = guard_side_effect_replay(
            self.task, skill_name="loca-stude", command=GET_CASES
        )
        self.assertFalse(guard.get("skip"), guard)

    def test_write_replay_still_blocked(self):
        self.assertTrue(is_side_effect_command("loca-stude", ADD_CASE))
        record_step_result(
            self.task,
            tool_name="loca-stude",
            tool_input={"skill_name": "loca-stude", "command": ADD_CASE},
            structured={
                "status": "succeeded",
                "operation_id": "op-write-1",
                "summary": "wrote",
            },
        )
        guard = guard_side_effect_replay(
            self.task, skill_name="loca-stude", command=ADD_CASE
        )
        self.assertTrue(guard.get("skip"), guard)
        self.assertEqual(guard.get("reason"), "idempotent_replay_blocked")
