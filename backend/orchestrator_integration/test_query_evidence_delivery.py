"""只读查询结果 → 检查点证据入账 + 验收后最终交付。

覆盖用户确认清单：
- operation_id + 结构化查询结果可作为可追溯证据（无需截图/文件）
- observed ≠ verified
- 验收未完成时终答标阶段性；完成后与任务卡同源
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase


class TraceableRefAndClaimTests(SimpleTestCase):
    def test_operation_id_is_traceable_ref(self):
        from orchestrator_integration.result_evidence_delivery import (
            CLAIM_OBSERVED,
            CLAIM_VERIFIED,
            _has_query_result_payload,
            _has_traceable_evidence_ref,
            classify_claim_level,
        )

        structured = {
            "status": "succeeded",
            "operation_id": "op-query-45",
            "data": {"total": 45, "cases": [{"case_id": 80}]},
        }
        evidence = {"operation_id": "op-query-45", "tool_call_id": "call-1"}
        self.assertTrue(
            _has_traceable_evidence_ref(
                structured, evidence, operation_id="op-query-45"
            )
        )
        self.assertTrue(_has_query_result_payload(structured, evidence))
        level = classify_claim_level(
            tool_name="loca-stude",
            step_status="succeeded",
            structured=structured,
            evidence=evidence,
        )
        # 只读查询成功 → observed，不得直接 verified
        self.assertEqual(level, CLAIM_OBSERVED)
        self.assertNotEqual(level, CLAIM_VERIFIED)

    def test_empty_ref_without_op_or_payload_is_not_traceable(self):
        from orchestrator_integration.result_evidence_delivery import (
            _has_traceable_evidence_ref,
        )

        self.assertFalse(_has_traceable_evidence_ref({}, {}))


class InterimDeliveryPolicyTests(SimpleTestCase):
    def test_mark_interim_and_ready_gate(self):
        from orchestrator_integration.final_response_policy import (
            acceptance_delivery_ready,
            mark_interim_result_reply,
        )

        self.assertFalse(
            acceptance_delivery_ready(
                acceptance={"ok": False, "reasons": ["missing_evidence"]},
                task_status="running",
            )
        )
        self.assertTrue(
            acceptance_delivery_ready(
                acceptance={"ok": True, "evidence_gate": {"ok": True}},
                task_status="completed",
            )
        )
        text = mark_interim_result_reply("查询完成，共 45 条", reason="acceptance_pending")
        self.assertIn("【阶段性结果】", text)
        self.assertIn("验收尚未结束", text)


class FinishCallEvidenceLedgerTests(TestCase):
    def _task(self):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"qed_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"qed-sess-{n}", title="qed"
        )
        return AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id=f"qed{n:08d}",
            goal="查询模块2下有多少用例",
            status="running",
            current_stage="query_case_list",
            stage_plan=[
                {
                    "stage_id": "query_case_list",
                    "completion_checks": [
                        {
                            "criterion_id": "list:0",
                            "description": "列出目标模块用例",
                            "required_claim": "observed",
                            "evidence_kind": "tool_return",
                        }
                    ],
                }
            ],
            budget={
                "expected_business_steps": 1,
                "completed_business_steps": 0,
                "used_tool_actions": 0,
                "max_tool_actions": 40,
            },
            facts={
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_case_list"}]},
                "goal": "查询模块2下有多少用例",
            },
        )

    def test_finish_call_persists_op_id_and_binds_checkpoint(self):
        from orchestrator_integration.models import AgentStep
        from orchestrator_integration.result_evidence_delivery import (
            CLAIM_OBSERVED,
            bind_criteria_to_evidence,
            gate_completion_on_evidence,
        )
        from orchestrator_integration.runtime_progress import finish_call, start_call

        task = self._task()
        call_id = "toolu_query_cases_001"
        start_call(
            task.pk,
            call_id,
            "loca-stude",
            {
                "command": "--action get_testcases --project_id 1 --module_id 2",
            },
        )
        result = finish_call(
            task.pk,
            call_id,
            "loca-stude",
            {
                "command": "--action get_testcases --project_id 1 --module_id 2",
            },
            {
                "status": "succeeded",
                "operation_id": "op-list-45",
                "summary": "查询完成，共 45 条",
                "data": {
                    "total": 45,
                    "cases": [{"case_id": 80}, {"case_id": 81}],
                    "raw_text": '{"total":45,"cases":[{"case_id":80}]}',
                },
            },
            duration_ms=120,
        )
        self.assertEqual(result.get("operation_id"), "op-list-45")
        self.assertTrue(
            result.get("output_ref")
            or (result.get("evidence") or {}).get("output_ref")
        )

        step = AgentStep.objects.get(task=task, step_id=call_id)
        self.assertEqual(step.operation_id, "op-list-45")
        self.assertTrue(
            (step.evidence or {}).get("output_ref")
            or (step.evidence or {}).get("operation_id")
        )
        self.assertEqual(
            (step.evidence or {}).get("claim_level"), CLAIM_OBSERVED
        )
        # 不要求截图/文件类字段
        self.assertFalse((step.evidence or {}).get("screenshot"))
        self.assertFalse((step.structured_result or {}).get("file_path"))

        bindings = bind_criteria_to_evidence(task)
        self.assertTrue(bindings, "应有检查点绑定")
        self.assertTrue(bindings[0].get("bound"), bindings[0])
        self.assertTrue(bindings[0].get("claim_ok"), bindings[0])
        self.assertEqual(bindings[0].get("claim_level"), CLAIM_OBSERVED)
        self.assertIn("op-list-45", str(bindings[0].get("output_ref") or "") + str(
            bindings[0].get("operation_id") or ""
        ))

        gated = gate_completion_on_evidence(
            task, {"ok": True, "reasons": [], "blockers": []}
        )
        self.assertTrue(gated.get("ok"), gated)

        task.refresh_from_db()
        # 验收台账已把 operation_id 与检查点绑定（delivery_report / bindings）
        report = (task.facts or {}).get("delivery_report") or {}
        bound_ops = [
            str(b.get("operation_id") or "")
            for b in (report.get("evidence_bindings") or [])
            if isinstance(b, dict)
        ]
        self.assertIn("op-list-45", bound_ops, report)
        self.assertTrue(report.get("ok"), report)

    def test_step_rows_synthesize_op_ref_when_output_ref_empty(self):
        """历史路径：仅有 operation_id、无 output_ref 时仍可绑定。"""
        from orchestrator_integration.models import AgentStep
        from orchestrator_integration.result_evidence_delivery import (
            bind_criteria_to_evidence,
            _step_rows,
        )

        task = self._task()
        AgentStep.objects.create(
            task=task,
            step_number=1,
            step_id="legacy-call",
            stage_id="query_case_list",
            status="succeeded",
            tool_name="loca-stude",
            tool_input={"command": "--action get_testcases --module_id 2"},
            tool_output_summary="共 45 条",
            operation_id="legacy-op-45",
            structured_result={
                "status": "succeeded",
                "operation_id": "legacy-op-45",
                "data": {"total": 45, "cases": [{"case_id": 80}]},
            },
            evidence={"tool_call_id": "legacy-call", "output_ref": ""},
        )
        rows = _step_rows(task)
        self.assertEqual(rows[0].get("output_ref"), "op://legacy-op-45")
        bindings = bind_criteria_to_evidence(task)
        self.assertTrue(bindings[0].get("bound"))
        self.assertTrue(bindings[0].get("claim_ok"))
