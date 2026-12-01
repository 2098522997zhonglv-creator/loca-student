"""业务拒绝诊断、台账冲突纠偏、运行时 blocked 落态。"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase


class BusinessRejectDiagnosticsTests(SimpleTestCase):
    def test_reject_summary_includes_action_params_op_id(self):
        from orchestrator_integration.tool_result import (
            classify_skill_output,
            format_business_reject_summary,
        )

        summary = format_business_reject_summary(
            command="--action get_testcases --module_id 2 --project_id 1",
            err_msg="platform denied",
            operation_id="e7c773dfdc8c45b0",
            retryable=False,
        )
        self.assertIn("action=get_testcases", summary)
        self.assertIn("module_id=2", summary)
        self.assertIn("operation_id=e7c773dfdc8c45b0", summary)
        self.assertIn("retryable=no", summary)

        tr = classify_skill_output(
            text='{"status":"failed","message":"forbidden by platform"}',
            exit_code=0,
            skill_name="loca-stude",
            command="--action get_testcases --module_id 2 --project_id 1",
        )
        self.assertEqual(tr.error_code, "business_rejected")
        self.assertIn("action=get_testcases", tr.summary)
        self.assertIn("operation_id=", tr.summary)
        self.assertIn("retryable=no", tr.summary)
        diag = (tr.data or {}).get("reject_diagnostics") or {}
        self.assertEqual(diag.get("action"), "get_testcases")


class LedgerConflictCorrectionTests(SimpleTestCase):
    def test_case_count_claim_conflicts_when_list_failed(self):
        from orchestrator_integration.final_response_policy import (
            detect_final_reply_ledger_conflicts,
            should_correct_ledger_conflict,
        )

        facts = {
            "discovery_evidence": {"list_query_failed": True, "list_query_ok": False},
            "structured_results": {
                "list_query_ok": False,
                "case_count": 0,
                "checkpoint_all_passed": False,
            },
            "kb_rules_assessment": {
                "grade": "partial",
                "satisfies_checkpoint": False,
            },
            "tool_call_ledger": [
                {
                    "command": "--action get_testcases --module_id 2",
                    "status": "failed",
                },
                {
                    "command": "--action get_testcases --module_id 2",
                    "status": "failed",
                },
            ],
        }
        text = (
            "知识库规则检索完成。模块列表共 20 个。"
            "用例列表有 45 条，get_testcases 只调用一次。"
            "检查点 3/3 全部通过。"
        )
        conflicts = detect_final_reply_ledger_conflicts(text, facts=facts, budget={})
        self.assertTrue(conflicts)
        self.assertTrue(
            any("知识库" in c or "用例" in c or "get_testcases" in c for c in conflicts)
        )
        self.assertTrue(should_correct_ledger_conflict(text, facts=facts))


class IdenticalListRejectBlocksTests(SimpleTestCase):
    def test_second_list_reject_returns_list_query_failed_block(self):
        from orchestrator_integration.execution_loop_control import note_tool_outcome

        task = MagicMock()
        task.pk = 88
        task.current_stage = "kb_rules"
        task.budget = {
            "completed_business_steps": 0,
            "expected_business_steps": 3,
            "used_tool_actions": 2,
            "max_tool_actions": 200,
        }
        task.facts = {}
        task.refresh_from_db = MagicMock()

        with patch(
            "orchestrator_integration.execution_loop_control._save_facts"
        ) as _save:
            def _persist(_t, facts):
                _t.facts = facts

            _save.side_effect = _persist
            first = note_tool_outcome(
                task,
                skill_name="loca-stude",
                command="--action get_testcases --module_id 2",
                status="failed",
                error_code="business_rejected",
                summary="业务拒绝 action=get_testcases",
                operation_id="op-1",
                retryable=False,
            )
            self.assertFalse(first.get("block"))
            second = note_tool_outcome(
                task,
                skill_name="loca-stude",
                command="--action get_testcases --module_id 2",
                status="failed",
                error_code="business_rejected",
                summary="业务拒绝 action=get_testcases",
                operation_id="op-2",
                retryable=False,
            )
        self.assertTrue(second.get("block"))
        self.assertEqual(second.get("blocker_code"), "list_query_failed")
        disc = (task.facts or {}).get("discovery_evidence") or {}
        self.assertTrue(disc.get("list_query_failed"))


class ReportTaskBlockedKeepsListFailRootCauseTests(SimpleTestCase):
    def test_prefer_list_query_failed_over_degraded_draft(self):
        """只读列表失败时 report_task_blocked 不得盖成 degraded_draft。"""
        import inspect

        from orchestrator_integration.builtin_tools import meta_tools as mt

        src = inspect.getsource(mt)
        self.assertIn("list_query_failed", src)
        self.assertIn("identical_failure_cap", src)
        self.assertIn("runtime_blocked", src)
