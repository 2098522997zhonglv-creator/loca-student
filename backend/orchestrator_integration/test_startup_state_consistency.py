"""启动条件与任务态一致性：缺证据不得全通过；流结束不得悬挂。"""

from __future__ import annotations

from unittest.mock import MagicMock

from django.test import SimpleTestCase


class CheckpointEvidenceRequiredTests(SimpleTestCase):
    def test_missing_evidence_marks_incomplete_and_not_all_passed(self):
        from orchestrator_integration.execute_flow_guard import (
            summarize_discovery_evidence,
            sync_structured_results,
        )
        from orchestrator_integration.task_state_closure import (
            incomplete_checkpoints,
            public_progress_view,
        )

        facts = {
            "task_plan": {
                "nodes": [
                    {"node_id": "kb_rules"},
                    {"node_id": "query_modules"},
                    {"node_id": "query_cases"},
                ]
            },
            "checkpoint_evidence": {
                "kb_rules": {"status": "passed", "evidence": {}},
                "query_modules": {
                    "status": "passed",
                    "evidence": {"summary": "modules", "modules_operation_id": "m1"},
                },
                "query_cases": {"status": "passed", "evidence": {"summary": "claimed"}},
            },
            "discovery_evidence": {
                "list_query_ok": False,
                "list_query_failed": True,
            },
            "kb_rules_assessment": {
                "grade": "partial",
                "satisfies_checkpoint": False,
            },
        }
        facts = sync_structured_results(facts)
        struct = facts["structured_results"]
        self.assertFalse(struct.get("checkpoint_all_passed"))
        # kb_rules 不计业务验收；业务缺证据落在 query_cases
        self.assertNotIn("kb_rules", struct.get("checkpoint_expected") or [])
        self.assertIn("query_cases", struct.get("checkpoint_missing_evidence") or [])
        self.assertIn("query_modules", struct.get("checkpoint_expected") or [])

        task = MagicMock()
        task.status = "running"
        task.stage_plan = [
            {"stage_id": "kb_rules"},
            {"stage_id": "query_modules"},
            {"stage_id": "query_cases"},
        ]
        task.budget = {
            "completed_business_steps": 2,
            "expected_business_steps": 3,
            "used_tool_actions": 6,
            "max_tool_actions": 100,
        }
        task.acceptance = {}
        task.facts = facts
        chk = incomplete_checkpoints(task)
        self.assertTrue(chk["incomplete"])
        self.assertTrue(
            any("缺少检查点证据" in r or "业务检查点未完成" in r for r in chk["reasons"])
        )
        view = public_progress_view(task)
        self.assertFalse(view.get("success_visible"))
        self.assertFalse(view.get("evidence_checkpoint_all_passed"))
        summary = summarize_discovery_evidence(facts)
        self.assertIn("未全通过", summary["text"])
        self.assertNotRegex(summary["text"], r"通过3/.*/共3(?!（未全通过）)")


class CloseStreamBlocksWhenIncompleteTests(SimpleTestCase):
    def test_close_blocks_running_without_evidence(self):
        from orchestrator_integration.task_state_closure import close_task_after_stream

        task = MagicMock()
        task.pk = 501
        task.status = "running"
        task.stage_plan = [
            {"stage_id": "kb_rules"},
            {"stage_id": "query_modules"},
            {"stage_id": "query_cases"},
        ]
        task.budget = {
            "completed_business_steps": 0,
            "expected_business_steps": 3,
            "used_tool_actions": 0,
            "max_tool_actions": 200,
        }
        task.acceptance = {}
        task.facts = {
            "task_plan": {
                "nodes": [
                    {"node_id": "kb_rules"},
                    {"node_id": "query_modules"},
                    {"node_id": "query_cases"},
                ]
            },
            "checkpoint_evidence": {},
        }
        task.refresh_from_db = MagicMock()

        with MagicMock() as _patched:
            # close_task_after_stream 内部会调用 _block_task / apply_acceptance
            pass

        from unittest.mock import patch

        with patch(
            "orchestrator_integration.task_state_closure._block_task",
            return_value={
                "action": "blocked",
                "status": "blocked",
                "blocker_code": "incomplete_checkpoints",
            },
        ) as blocked:
            result = close_task_after_stream(
                task,
                acceptance={"ok": False, "reasons": ["startup failed"]},
                tool_error=True,
            )
        self.assertEqual(result.get("status"), "blocked")
        self.assertTrue(blocked.called)


class ProjectListIncludesCreatorTests(SimpleTestCase):
    def test_queryset_filter_includes_creator_clause(self):
        import inspect

        from projects.views import ProjectViewSet

        src = inspect.getsource(ProjectViewSet.get_queryset)
        self.assertIn("creator", src)
        self.assertIn("members__user", src)
