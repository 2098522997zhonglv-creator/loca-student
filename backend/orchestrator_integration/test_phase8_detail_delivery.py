"""第八阶段：指定详情验收、纠偏终答同源、历史终态修复。"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from langgraph_integration.models import ChatSession
from orchestrator_integration.agent_runtime import (
    apply_acceptance,
    commit_user_delivery,
    create_task_event,
    task_snapshot,
)
from orchestrator_integration.execution_policy import evaluate_post_condition
from orchestrator_integration.final_response_policy import factual_blocked_reply_from_task
from orchestrator_integration.models import AgentTask, TaskEvent
from orchestrator_integration.task_state_closure import public_progress_view
from orchestrator_integration.terminal_reconcile import (
    check_terminal_consistency,
    reconcile_terminal_tasks,
    repair_terminal_task,
)
from projects.models import Project

DETAIL_GOAL = (
    "只读查询用例 620 的详情，列出步骤和预期结果；"
    "不要查询模块或用例列表，不要执行用例，不要写入"
)
DETAIL_REPORT = "用例 620 详情已读取：步骤与预期结果齐全。"
BLOCK_CORRECTION = "任务卡为 missing_evidence，进度 1/1，详情证据已齐但终验未通过。"


class DetailScopePostconditionTests(SimpleTestCase):
    def test_specified_detail_accepts_detail_evidence_only(self):
        facts = {
            "readonly_verify": True,
            "scope_contract": {
                "required_checkpoints": ["query_case_detail"],
                "excluded_actions": ["query_modules", "query_case_list"],
                "target_case_ids": [620],
            },
            "discovery_evidence": {
                "detail_reads": [620],
                "detail_operation_ids": ["ed17b7f1c9f34193"],
                "detail_fields": {
                    "has_steps": True,
                    "has_expected": True,
                    "complete": True,
                },
            },
            "structured_results": {
                "detail_reads": [620],
                "detail_operation_ids": ["ed17b7f1c9f34193"],
                "checkpoint_passed": 1,
                "checkpoint_total": 1,
                "checkpoint_all_passed": True,
            },
            "checkpoint_evidence": {
                "query_case_detail": {
                    "status": "passed",
                    "evidence": {"operation_id": "ed17b7f1c9f34193"},
                }
            },
        }
        verdict = evaluate_post_condition(
            post_condition="只读查询有真实工具结果",
            tool_results=[
                '{"status":"succeeded","summary":"get_testcase_detail case_id=620"}'
            ],
            playbook_id="platform_read",
            facts=facts,
        )
        self.assertTrue(verdict.get("ok"), verdict)
        reasons = " ".join(str(r) for r in (verdict.get("reasons") or []))
        self.assertNotIn("get_modules", reasons)
        self.assertNotIn("get_testcases", reasons)

    def test_specified_detail_still_fails_without_detail(self):
        facts = {
            "scope_contract": {"required_checkpoints": ["query_case_detail"]},
            "discovery_evidence": {
                "list_query_ok": True,
                "list_operation_id": "list-only",
            },
        }
        verdict = evaluate_post_condition(
            post_condition="只读查询有真实工具结果",
            tool_results=['{"status":"succeeded","summary":"get_testcases ok"}'],
            playbook_id="platform_read",
            facts=facts,
        )
        self.assertFalse(verdict.get("ok"))
        self.assertTrue(
            any("get_testcase_detail" in str(r) for r in (verdict.get("reasons") or []))
        )


class DetailDeliveryClosureTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="phase8", password="x")
        self.project = Project.objects.create(name="phase8", creator=self.user)
        self.session = ChatSession.objects.create(
            user=self.user,
            project=self.project,
            session_id="sess-phase8",
            title="phase8",
        )
        self.task = AgentTask.objects.create(
            session=self.session,
            user=self.user,
            project=self.project,
            public_task_id="05227a786d12",
            goal=DETAIL_GOAL,
            status="running",
            current_stage="query_case_detail",
            facts={
                "readonly_verify": True,
                "scope_contract": {
                    "required_checkpoints": ["query_case_detail"],
                    "target_case_ids": [620],
                },
                "discovery_evidence": {
                    "detail_reads": [620],
                    "detail_operation_ids": ["ed17b7f1c9f34193"],
                    "detail_fields": {
                        "has_steps": True,
                        "has_expected": True,
                        "complete": True,
                    },
                },
                "checkpoint_evidence": {
                    "query_case_detail": {
                        "status": "passed",
                        "evidence": {
                            "operation_id": "ed17b7f1c9f34193",
                            "detail_operation_ids": ["ed17b7f1c9f34193"],
                        },
                    }
                },
                "structured_results": {
                    "checkpoint_passed": 1,
                    "checkpoint_total": 1,
                    "checkpoint_all_passed": True,
                    "detail_reads": [620],
                    "detail_operation_ids": ["ed17b7f1c9f34193"],
                },
            },
            budget={
                "expected_business_steps": 1,
                "completed_business_steps": 1,
                "used_tool_actions": 1,
                "max_tool_actions": 20,
            },
            acceptance={
                "ok": False,
                "root_cause": "missing_evidence",
                "unique_blocker_code": "missing_evidence",
                "reasons": ["平台只读查询缺少真实查询结果"],
            },
        )

    def test_blocked_full_checkpoint_progress_stays_one_of_one(self):
        apply_acceptance(
            self.task,
            {
                "ok": False,
                "final_report": DETAIL_REPORT,
                "reasons": ["缺证据"],
                "root_cause": "missing_evidence",
            },
        )
        self.task.refresh_from_db()
        view = public_progress_view(self.task)
        self.assertEqual(view["business_progress"]["text"], "1/1")
        reply = factual_blocked_reply_from_task(self.task)
        self.assertIn("1/1", reply)
        self.assertNotIn("0/1", reply)

    def test_correction_commit_aligns_snapshot_and_event(self):
        apply_acceptance(
            self.task,
            {
                "ok": False,
                "final_report": DETAIL_REPORT,
                "reasons": ["缺证据"],
            },
        )
        self.task.refresh_from_db()
        self.assertEqual(self.task.final_response, DETAIL_REPORT)
        commit_user_delivery(
            self.task,
            BLOCK_CORRECTION,
            model_final_raw=DETAIL_REPORT,
        )
        self.task.refresh_from_db()
        snap = task_snapshot(self.task)
        event = (
            TaskEvent.objects.filter(task=self.task, event_type="task_blocked")
            .order_by("-sequence")
            .first()
        )
        self.assertEqual(self.task.final_response, BLOCK_CORRECTION)
        self.assertEqual(snap.get("final_response"), BLOCK_CORRECTION)
        self.assertEqual((self.task.facts or {}).get("last_final_report"), BLOCK_CORRECTION)
        self.assertEqual(
            ((self.task.facts or {}).get("terminal_delivery") or {}).get("final_response"),
            BLOCK_CORRECTION,
        )
        self.assertEqual((event.payload or {}).get("final_response"), BLOCK_CORRECTION)
        self.assertEqual((self.task.facts or {}).get("model_final_raw"), DETAIL_REPORT)

    def test_blocked_task_rejects_late_completed_event(self):
        apply_acceptance(
            self.task,
            {"ok": False, "final_report": DETAIL_REPORT, "reasons": ["缺证据"]},
        )
        self.task.refresh_from_db()
        late = apply_acceptance(
            self.task,
            {"ok": True, "final_report": "迟到完成", "reasons": []},
        )
        self.task.refresh_from_db()
        self.assertTrue(late.get("ignored"))
        self.assertEqual(self.task.status, "blocked")
        self.assertEqual(self.task.final_response, DETAIL_REPORT)
        created = create_task_event(
            self.task,
            "task_completed",
            status="completed",
            payload={"final_response": "迟到完成"},
        )
        live = [
            ev
            for ev in TaskEvent.objects.filter(
                task=self.task,
                event_type__in=("task_completed", "task_blocked"),
            )
            if not (isinstance(ev.payload, dict) and ev.payload.get("superseded"))
        ]
        self.assertEqual(created.event_type, "task_blocked")
        self.assertEqual(len(live), 1)
        self.assertEqual(live[0].event_type, "task_blocked")

    def test_historical_empty_final_and_duplicate_event_are_repaired(self):
        apply_acceptance(
            self.task,
            {"ok": False, "final_report": "历史阻塞说明", "reasons": ["缺证据"]},
        )
        self.task.refresh_from_db()
        last_seq = (
            TaskEvent.objects.filter(task=self.task)
            .order_by("-sequence")
            .values_list("sequence", flat=True)
            .first()
            or 0
        )
        TaskEvent.objects.create(
            task=self.task,
            event_id="phase8-dup-completed",
            sequence=int(last_seq) + 1,
            event_type="task_completed",
            status="completed",
            payload={"final_response": "迟到完成"},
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
            acceptance={
                "ok": False,
                "final_report": "历史阻塞说明",
                "reasons": ["缺证据"],
            },
        )
        self.task.refresh_from_db()
        repaired = repair_terminal_task(self.task)
        self.task.refresh_from_db()
        self.assertTrue(repaired.get("repaired"))
        self.assertEqual(self.task.final_response, "历史阻塞说明")
        result = check_terminal_consistency(self.task)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result.get("terminal_event_count"), 1)
        metrics = reconcile_terminal_tasks([self.task])
        self.assertEqual(metrics.get("duplicate_terminal_event"), 0)
        self.assertEqual(metrics.get("final_consistency_rate"), 1.0)
        snap = task_snapshot(self.task)
        self.assertEqual(snap.get("final_response"), "历史阻塞说明")
