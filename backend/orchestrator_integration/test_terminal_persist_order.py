"""完成顺序：计划推进不得先写任务终态，步骤和验收必须能落库。"""

from __future__ import annotations

import json

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase


class QueryTitleIsNotExecution(SimpleTestCase):
    def test_readonly_query_title_does_not_count_as_executed(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_executed_case_ids,
            assess_module_case_coverage,
            backfill_executed_case_ids_from_ledger,
        )

        facts = {
            "discovery_evidence": {
                "list_case_ids": [21],
                "list_case_count_parsed": 1,
                "list_query_ok": True,
            },
            "tool_call_ledger": [
                {
                    "status": "succeeded",
                    "command": "python loca_stude_tools.py --action get_testcases --module_id 2",
                    "summary": "case-21 商品预览检查",
                }
            ],
        }
        facts = absorb_executed_case_ids(
            facts,
            command="python loca_stude_tools.py --action get_testcases --module_id 2",
            output="case-21 商品预览检查",
            tool_succeeded=True,
        )
        facts = backfill_executed_case_ids_from_ledger(facts)
        cov = assess_module_case_coverage(facts)
        self.assertEqual(cov["executed"], 0)
        self.assertEqual(
            list((facts.get("discovery_evidence") or {}).get("executed_case_ids") or []),
            [],
        )

    def test_execute_receipt_still_counts(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_executed_case_ids,
            assess_module_case_coverage,
        )

        facts = {
            "discovery_evidence": {
                "list_case_ids": [21],
                "list_case_count_parsed": 1,
                "list_query_ok": True,
            },
            "tool_call_ledger": [
                {
                    "status": "succeeded",
                    "command": "python ui_automation_tools.py --action execute_testcase --testcase_id 21",
                    "summary": "ok",
                }
            ],
        }
        facts = absorb_executed_case_ids(
            facts,
            command="python ui_automation_tools.py --action execute_testcase --testcase_id 21",
            output="ok",
            tool_succeeded=True,
        )
        cov = assess_module_case_coverage(facts)
        self.assertEqual(cov["executed"], 1)


class TerminalPersistOrderTests(TestCase):
    def _task(self):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.long_task_runtime import accept_long_task
        from projects.models import Project

        User = get_user_model()
        user = User.objects.create_user(username="term_order", password="x")
        project = Project.objects.create(name="term-order", creator=user)
        session = ChatSession.objects.create(
            user=user,
            session_id="sess-term-order",
            title="term-order",
            project=project,
        )
        return accept_long_task(
            user=user,
            project=project,
            session_id=session.session_id,
            message="全面真实只读验收：查模块、查模块2用例列表、读取前三条用例详情；不要跑用例",
        )

    def _finish_readonly_plan(self, task):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            sync_structured_results,
        )
        from orchestrator_integration.long_task_runtime import remaining_checkpoints
        from orchestrator_integration.task_orchestrator.node_runtime import (
            advance_orchestrator_on_task,
        )

        facts = dict(task.facts or {})
        facts["strategy_version"] = facts.get("strategy_version") or "task_orchestrator_v1"
        while remaining_checkpoints(task):
            stage = remaining_checkpoints(task)[0]
            if stage == "query_modules":
                blob = json.dumps({"modules": [{"id": 2, "name": "m2"}], "total": 1})
                command = "--action get_modules --project_id 1"
                operation_id = "op-query_modules"
            elif stage == "query_case_list":
                blob = json.dumps(
                    {
                        "cases": [
                            {"case_id": cid, "module_id": 2} for cid in (11, 12, 13)
                        ],
                        "total": 3,
                    }
                )
                command = "--action get_testcases --project_id 1 --module_id 2"
                operation_id = "op-query_case_list"
            else:
                reads = list(
                    (facts.get("discovery_evidence") or {}).get("detail_reads") or []
                )
                cid = 11 + len(reads)
                blob = json.dumps(
                    {
                        "case_id": cid,
                        "module_id": 2,
                        "project_id": 1,
                        "steps": [{"n": 1, "action": "打开"}],
                        "expected_result": "可见",
                    }
                )
                command = f"--action get_testcase_detail --case_id {cid}"
                operation_id = f"op-query_case_detail-{cid}"
            facts = absorb_discovery_into_facts(
                facts,
                blob,
                command=command,
                tool_succeeded=True,
                operation_id=operation_id,
                stage_id=stage,
            )
            facts = sync_structured_results(facts)
            task.facts = facts
            task.current_stage = stage
            task.save(update_fields=["facts", "current_stage", "updated_at"])
            advance_orchestrator_on_task(task, tool_results=[blob])
            task.refresh_from_db()
            facts = dict(task.facts or {})
        return task

    def test_plan_done_does_not_complete_task_before_acceptance(self):
        from orchestrator_integration.agent_runtime import (
            apply_acceptance,
            record_step_result,
        )
        from orchestrator_integration.models import AgentStep, TaskEvent

        task = self._task()
        task.status = "running"
        task.save(update_fields=["status", "updated_at"])
        task = self._finish_readonly_plan(task)
        self.assertNotEqual(task.status, "completed")
        self.assertFalse(task.completed_at)
        self.assertFalse(
            TaskEvent.objects.filter(task=task, event_type="task_completed").exists()
        )
        struct = dict((task.facts or {}).get("structured_results") or {})
        self.assertEqual(struct.get("checkpoint_passed"), 3)
        self.assertTrue(struct.get("checkpoint_all_passed"))
        self.assertEqual(
            int((task.budget or {}).get("completed_business_steps") or 0),
            int((task.budget or {}).get("expected_business_steps") or 0),
        )

        step = record_step_result(
            task,
            tool_name="loca-stude",
            tool_input={"command": "get_testcase_detail"},
            structured={"status": "succeeded", "summary": "detail ok"},
            summary="detail ok",
            stage_id=task.current_stage or "",
        )
        self.assertIsNotNone(step)
        self.assertTrue(AgentStep.objects.filter(task=task).exists())
        self.assertFalse(
            TaskEvent.objects.filter(task=task, event_type="late_step_ignored").exists()
        )

        evt = apply_acceptance(
            task,
            {
                "ok": True,
                "final_report": "只读验收完成：3 条详情已核",
                "reasons": ["checkpoint_all_passed"],
            },
        )
        task.refresh_from_db()
        self.assertEqual(task.status, "completed")
        self.assertTrue(task.completed_at)
        self.assertTrue((task.acceptance or {}).get("ok"))
        self.assertIn("只读验收完成", task.final_response or "")
        self.assertEqual(evt.get("type"), "task_completed")
        self.assertTrue(
            TaskEvent.objects.filter(task=task, event_type="task_completed").exists()
        )

        late = record_step_result(
            task,
            tool_name="loca-stude",
            tool_input={"command": "late"},
            structured={"status": "succeeded", "summary": "late"},
            summary="late",
        )
        self.assertIsNone(late)
        ignored = apply_acceptance(task, {"ok": True, "reasons": ["late"]})
        self.assertTrue(ignored.get("ignored"))

    def test_premature_completed_can_be_closed_again(self):
        from orchestrator_integration.task_state_closure import close_task_after_stream

        task = self._task()
        task.status = "running"
        task.save(update_fields=["status", "updated_at"])
        task = self._finish_readonly_plan(task)
        task.status = "completed"
        task.acceptance = {}
        task.completed_at = None
        task.final_response = ""
        task.save(
            update_fields=[
                "status",
                "acceptance",
                "completed_at",
                "final_response",
                "updated_at",
            ]
        )
        result = close_task_after_stream(
            task,
            acceptance={
                "ok": True,
                "final_report": "补交验收",
                "reasons": ["recovered_terminal"],
            },
        )
        task.refresh_from_db()
        self.assertNotEqual(result.get("action"), "already_terminal")
        self.assertEqual(task.status, "completed")
        self.assertTrue(task.completed_at)
        self.assertTrue((task.acceptance or {}).get("ok"))
        self.assertIn("补交验收", task.final_response or "")
