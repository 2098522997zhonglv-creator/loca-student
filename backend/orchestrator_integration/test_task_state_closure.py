"""第 1 阶段：任务状态闭环单测。"""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone


class TaskStateClosureTests(TestCase):
    def _task(self, *, stages=3, completed=0, used=2, max_actions=50, status="running"):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        user = User.objects.create_user(
            username=f"closure_{AgentTask.objects.count()}", password="x"
        )
        chat = ChatSession.objects.create(
            user=user, session_id=f"sess-c-{AgentTask.objects.count()}", title="t"
        )
        stage_plan = [
            {"stage_id": "query_cases", "node_id": "query_cases"},
            {"stage_id": "run_or_browser", "node_id": "run_or_browser"},
            {"stage_id": "assert_and_deliver", "node_id": "assert_and_deliver"},
        ][:stages]
        done_ids = [s["stage_id"] for s in stage_plan[:completed]]
        checkpoint_evidence = {}
        discovery = {}
        if "query_cases" in done_ids:
            checkpoint_evidence["query_cases"] = {
                "status": "passed",
                "evidence": {
                    "operation_id": "op-query-cases",
                    "list_operation_id": "op-query-cases",
                    "ids": [80],
                    "summary": "已绑定用例",
                },
            }
            discovery.update(
                {
                    "list_query_ok": True,
                    "list_operation_id": "op-query-cases",
                    "list_case_ids": [80],
                }
            )
        if "run_or_browser" in done_ids:
            checkpoint_evidence["run_or_browser"] = {
                "status": "passed",
                "evidence": [
                    {
                        "path": "/tmp/closure-run.png",
                        "exists": True,
                    }
                ],
            }
            discovery["screenshot_paths"] = [
                {"path": "/tmp/closure-run.png", "exists": True}
            ]
        if "assert_and_deliver" in done_ids:
            checkpoint_evidence["assert_and_deliver"] = {
                "status": "passed",
                "evidence": {"summary": "已交付", "operation_id": "op-assert"},
            }
        task = AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id=f"t{AgentTask.objects.count():08d}",
            goal="三步验收任务",
            status=status,
            current_stage=stage_plan[min(completed, len(stage_plan) - 1)]["stage_id"]
            if stage_plan
            else "",
            stage_plan=stage_plan,
            budget={
                "expected_business_steps": stages,
                "completed_business_steps": completed,
                "used_tool_actions": used,
                "max_tool_actions": max_actions,
            },
            facts={
                "completed_stage_ids": done_ids,
                "task_plan": {"nodes": list(stage_plan)},
                "checkpoint_evidence": checkpoint_evidence,
                "discovery_evidence": discovery,
            },
        )
        return task

    def test_early_final_answer_cannot_stay_running(self):
        from orchestrator_integration.task_state_closure import close_task_after_stream

        task = self._task(completed=1, stages=3)
        result = close_task_after_stream(
            task,
            acceptance={"ok": True, "reasons": ["model claimed done"]},
            auto_continue_attempted=False,
            auto_continue_succeeded=False,
        )
        task.refresh_from_db()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(task.status, "blocked")
        self.assertNotEqual(task.status, "running")
        self.assertTrue(task.error_message)
        acc = task.acceptance or {}
        self.assertFalse(acc.get("ok"))
        codes = [b.get("blocker_code") for b in (acc.get("blockers") or [])]
        self.assertTrue(
            any(
                c
                in {
                    "acceptance_without_checkpoints",
                    "incomplete_checkpoints",
                    "incomplete_after_continue",
                }
                for c in codes
            ),
            codes,
        )

    def test_user_stop_cancels(self):
        from orchestrator_integration.task_state_closure import close_task_after_stream

        task = self._task()
        result = close_task_after_stream(task, user_stopped=True)
        task.refresh_from_db()
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(task.status, "cancelled")

    def test_interrupt_keeps_waiting_approval(self):
        from orchestrator_integration.models import ApprovalRequest
        from orchestrator_integration.task_state_closure import close_task_after_stream

        task = self._task()
        ApprovalRequest.objects.create(
            interrupt_id="write_confirm_closure1",
            task=task,
            user=task.user,
            session_id=task.session.session_id,
            action_name="execute_skill_script",
            action_args={"pending": {"command": "save"}},
            status="pending",
        )
        result = close_task_after_stream(task, interrupt_detected=True)
        task.refresh_from_db()
        self.assertEqual(result["status"], "waiting_approval")
        self.assertEqual(task.status, "awaiting_approval")

    def test_interrupt_without_approval_is_not_waiting(self):
        from orchestrator_integration.task_state_closure import close_task_after_stream

        task = self._task()
        result = close_task_after_stream(task, interrupt_detected=True)
        task.refresh_from_db()
        self.assertNotEqual(result.get("status"), "waiting_approval")
        self.assertNotEqual(task.status, "awaiting_approval")

    def test_budget_exhausted_blocks(self):
        from orchestrator_integration.task_state_closure import close_task_after_stream

        task = self._task(completed=1, used=50, max_actions=50)
        result = close_task_after_stream(task, acceptance=None)
        task.refresh_from_db()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result.get("blocker_code"), "budget_exhausted")
        self.assertEqual(task.status, "blocked")

    def test_tool_error_incomplete_blocks(self):
        from orchestrator_integration.task_state_closure import close_task_after_stream

        task = self._task(completed=0)
        result = close_task_after_stream(task, tool_error=True)
        task.refresh_from_db()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result.get("blocker_code"), "tool_error_incomplete")

    def test_auto_continue_failed_blocks_with_recovery(self):
        from orchestrator_integration.task_state_closure import close_task_after_stream

        task = self._task(completed=1)
        result = close_task_after_stream(
            task,
            auto_continue_attempted=True,
            auto_continue_succeeded=False,
        )
        task.refresh_from_db()
        self.assertEqual(task.status, "blocked")
        self.assertEqual(result.get("blocker_code"), "auto_continue_failed")
        self.assertIn("继续", result.get("recovery") or "")

    def test_completed_only_with_all_checkpoints(self):
        from orchestrator_integration.task_state_closure import close_task_after_stream

        task = self._task(completed=3, stages=3)
        result = close_task_after_stream(
            task,
            acceptance={"ok": True, "reasons": [], "evidence": True},
        )
        task.refresh_from_db()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(task.status, "completed")

    def test_refresh_sees_persisted_blocked_and_event(self):
        from orchestrator_integration.models import TaskEvent
        from orchestrator_integration.task_state_closure import close_task_after_stream

        task = self._task(completed=0)
        close_task_after_stream(task)
        task.refresh_from_db()
        self.assertEqual(task.status, "blocked")
        evts = list(
            TaskEvent.objects.filter(task=task).values_list("event_type", flat=True)
        )
        self.assertTrue(
            "task_blocked" in evts or "stream_closure" in evts,
            evts,
        )

    def test_stale_running_reconcile(self):
        from orchestrator_integration.task_state_closure import (
            reconcile_stale_running_tasks,
        )

        task = self._task()
        # 租约已过期 + 更新时间过旧
        AgentTask = task.__class__
        AgentTask.objects.filter(pk=task.pk).update(
            updated_at=timezone.now() - timedelta(seconds=1200),
            lease_expires_at=timezone.now() - timedelta(seconds=60),
        )
        out = reconcile_stale_running_tasks(older_than_seconds=900, limit=10)
        task.refresh_from_db()
        self.assertGreaterEqual(out["count"], 1)
        self.assertEqual(task.status, "blocked")

    def test_blocked_without_code_gets_a_blocker_code(self):
        from orchestrator_integration.task_state_closure import close_task_after_stream

        task = self._task(status="blocked", completed=0)
        task.facts = {
            **(task.facts or {}),
            "business_check_status": "passed",
        }
        task.save(update_fields=["facts", "updated_at"])
        result = close_task_after_stream(task)
        task.refresh_from_db()
        self.assertEqual(result["status"], "blocked")
        code = str(
            ((task.facts or {}).get("unique_blocker") or {}).get("blocker_code")
            or (task.acceptance or {}).get("unique_blocker_code")
            or ""
        )
        self.assertTrue(code)
        self.assertNotEqual(code, "None")

    def test_normalize_aliases(self):
        from orchestrator_integration.task_state_closure import normalize_status

        self.assertEqual(normalize_status("pending"), "queued")
        self.assertEqual(normalize_status("awaiting_approval"), "waiting_approval")


class StreamExceptionQaClosureTests(TestCase):
    def test_prefetch_and_stale_answer_cannot_complete_failed_qa_stream(self):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask, TaskEvent
        from orchestrator_integration.task_state_closure import close_task_after_stream

        user = get_user_model().objects.create_user(username="failed-qa-stream")
        chat = ChatSession.objects.create(user=user, session_id="failed-qa-stream", title="t")
        task = AgentTask.objects.create(
            session=chat, user=user, public_task_id="failed-qa-stream",
            goal="素材库的文件排序方式是什么", status="running", stage_plan=[],
            budget={"expected_business_steps": 0, "completed_business_steps": 0},
            facts={"zone_id": "kb_qa", "knowledge_search_cache": {
                "prefetch": {"text": "文件按修改时间倒序", "empty": False}},
                "last_final_report": "上一轮已交付回答，不是本轮的结果。"},
        )
        # Reproduce the provider failure through the real graph before closing
        # the persisted task; the malformed request must never execute a tool.
        from asgiref.sync import async_to_sync
        from langchain.agents import create_agent
        from langchain_core.messages import AIMessage, HumanMessage
        from langchain_core.tools import tool
        from orchestrator_integration.test_model_tool_protocol import ToolModel
        from orchestrator_integration.model_tool_protocol import (
            ModelToolProtocolError, ModelToolProtocolMiddleware,
        )
        calls = []

        @tool
        def knowledge_search(query: str) -> str:
            """Read the fixture document."""
            calls.append(query)
            return "文件按修改时间倒序"

        graph = create_agent(ToolModel(responses=[AIMessage(content="", tool_calls=[{
            "name": "", "id": None, "args": {},
        }])]), tools=[knowledge_search], middleware=[ModelToolProtocolMiddleware()])
        with self.assertRaises(ModelToolProtocolError) as failure:
            async_to_sync(graph.ainvoke)({"messages": [HumanMessage(content=task.goal)]})
        self.assertEqual(calls, [])
        result = close_task_after_stream(task, tool_error=True, acceptance={
            "ok": True, "final_report": "历史回答",  # stale success cannot override error
            "root_cause": failure.exception.code, "reasons": [str(failure.exception)],
        })
        task.refresh_from_db()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(task.status, "blocked")
        self.assertFalse(task.acceptance["ok"])
        self.assertEqual(result["blocker_code"], "model_tool_protocol_invalid")
        self.assertFalse(TaskEvent.objects.filter(task=task, event_type="task_completed").exists())
