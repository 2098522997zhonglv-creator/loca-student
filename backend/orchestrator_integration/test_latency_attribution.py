"""第三批：耗时归因。用可重复注入证明各段耗时和累计会被记上。"""

from __future__ import annotations

import ast
import inspect
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from langchain_core.messages import AIMessage

from langgraph_integration.models import ChatSession
from orchestrator_integration.agent_loop_view import AgentLoopStreamAPIView
from orchestrator_integration.agent_runtime import (
    create_or_resume_task,
    record_step_result,
    task_snapshot,
)
from orchestrator_integration.latency_attribution import (
    close_approval_wait,
    finish_model_timing,
    latency_snapshot,
    mark_approval_wait_started,
    mark_model_started,
    note_model_first_token,
    record_latency,
)
from orchestrator_integration.mcp_load_policy import (
    demand_needs_mcp_tools,
    load_mcp_tools_for_demand,
)
from orchestrator_integration.models import AgentStep, ApprovalRequest
from orchestrator_integration.runtime.lease_service import (
    park_for_approval,
    try_claim_execution,
)
from orchestrator_integration.runtime_progress import (
    account_model_call,
    finish_call,
    start_call,
)
from orchestrator_integration.task_commission import TaskCommission


QA_MESSAGE = "素材库的文件排序方式是什么"
EXEC_MESSAGE = "执行模块 27 的全部用例"


def _commission(task_id: str) -> TaskCommission:
    return TaskCommission(
        task_id=task_id,
        zone_id="general",
        playbook_id="",
        primary_skills=frozenset(),
        auxiliary_skills=frozenset(),
        short_circuit=False,
        draft_writes=False,
        channel="light",
    )


class LatencyAttributionTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="latency-user", password="x")
        self.chat = ChatSession.objects.create(
            user=self.user, session_id="sess-latency", title="t"
        )
        self.task = create_or_resume_task(
            session=self.chat,
            user=self.user,
            project_id=None,
            goal=QA_MESSAGE,
            commission=_commission("lat-1"),
            lease_owner="lat-worker",
        )

    def test_injected_step_duration_updates_task_total(self):
        step = record_step_result(
            self.task,
            tool_name="execute_skill_script",
            tool_input={"command": "get_modules"},
            structured={"status": "succeeded", "duration_ms": 1500, "summary": "ok"},
            summary="ok",
        )
        self.task.refresh_from_db()
        self.assertEqual(step.duration_ms, 1500)
        self.assertEqual(self.task.budget.get("used_duration_ms"), 1500)
        snap = latency_snapshot(self.task)
        self.assertEqual(snap["tool_exec_ms"], 1500)
        self.assertGreaterEqual(snap["used_duration_ms"], 1500)

    def test_finish_call_records_queue_and_exec_without_losing_total(self):
        start_call(self.task.pk, "call-lat-1", "execute_skill_script", {"command": "x"})
        finish_call(
            self.task.pk,
            "call-lat-1",
            "execute_skill_script",
            {"command": "x"},
            {"status": "succeeded", "summary": "ok"},
            1500,
            queue_ms=200,
            exec_ms=1300,
        )
        self.task.refresh_from_db()
        step = AgentStep.objects.get(task=self.task, step_id="call-lat-1")
        self.assertEqual(step.duration_ms, 1500)
        snap = latency_snapshot(self.task)
        self.assertEqual(snap["tool_queue_ms"], 200)
        self.assertEqual(snap["tool_exec_ms"], 1300)
        self.assertGreaterEqual(self.task.budget.get("used_duration_ms"), 1500)

    def test_model_tokens_also_increment_call_count(self):
        msg = AIMessage(
            content="ok",
            id="model-7",
            usage_metadata={"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
        )
        account_model_call(self.task.pk, [msg])
        self.task.refresh_from_db()
        self.assertEqual(self.task.budget.get("used_tokens"), 7)
        self.assertEqual(self.task.budget.get("used_model_calls"), 1)
        account_model_call(self.task.pk, [msg])
        self.task.refresh_from_db()
        self.assertEqual(self.task.budget.get("used_tokens"), 7)
        self.assertEqual(self.task.budget.get("used_model_calls"), 1)

    def test_each_latency_bucket_is_recorded_separately(self):
        record_latency(
            self.task,
            retrieval_ms=11,
            model_first_token_ms=22,
            model_total_ms=40,
            tool_queue_ms=5,
            tool_exec_ms=70,
            db_wait_ms=8,
            summary_ms=9,
            approval_wait_ms=100,
        )
        self.task.refresh_from_db()
        snap = task_snapshot(self.task)
        latency = snap["latency"]
        self.assertEqual(latency["retrieval_ms"], 11)
        self.assertEqual(latency["model_first_token_ms"], 22)
        self.assertEqual(latency["model_total_ms"], 40)
        self.assertEqual(latency["tool_queue_ms"], 5)
        self.assertEqual(latency["tool_exec_ms"], 70)
        self.assertEqual(latency["db_wait_ms"], 8)
        self.assertEqual(latency["summary_ms"], 9)
        self.assertEqual(latency["approval_wait_ms"], 100)
        # 首字不重复计入；等待审批单独保留，不混进任务实耗。
        self.assertEqual(
            self.task.budget.get("used_duration_ms"),
            11 + 40 + 5 + 70 + 8 + 9,
        )

    def test_model_first_token_and_total_are_recorded(self):
        mark_model_started(self.task.pk)
        note_model_first_token(self.task.pk)
        finish_model_timing(self.task, total_ms=80)
        self.task.refresh_from_db()
        snap = latency_snapshot(self.task)
        self.assertGreaterEqual(snap["model_first_token_ms"], 0)
        self.assertEqual(snap["model_total_ms"], 80)
        self.assertGreaterEqual(self.task.budget.get("used_duration_ms"), 80)

    def test_approval_wait_is_separate_from_active_duration(self):
        mark_approval_wait_started(self.task)
        self.task.refresh_from_db()
        facts = dict(self.task.facts or {})
        facts["approval_wait_started_at"] = (
            timezone.now() - timedelta(milliseconds=250)
        ).isoformat()
        self.task.facts = facts
        self.task.save(update_fields=["facts", "updated_at"])
        close_approval_wait(self.task)
        self.task.refresh_from_db()
        snap = latency_snapshot(self.task)
        self.assertGreaterEqual(snap["approval_wait_ms"], 200)
        self.assertEqual(int(self.task.budget.get("used_duration_ms") or 0), 0)

    def test_legitimate_step_progress_is_still_recorded(self):
        step = record_step_result(
            self.task,
            tool_name="knowledge_search",
            tool_input={"query": "排序"},
            structured={"status": "succeeded", "duration_ms": 30, "summary": "命中"},
            summary="命中",
        )
        self.task.refresh_from_db()
        self.assertEqual(step.status, "succeeded")
        self.assertNotEqual(self.task.status, "blocked")
        self.assertEqual(latency_snapshot(self.task)["retrieval_ms"], 30)

    def test_approval_resume_can_continue_after_wait_is_recorded(self):
        ApprovalRequest.objects.create(
            task=self.task,
            user=self.user,
            interrupt_id="intr-lat-1",
            action_name="execute_skill_script",
            status="pending",
            summary="确认写入",
        )
        park_for_approval(self.task, interrupt_id="intr-lat-1")
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, "awaiting_approval")
        claimed = try_claim_execution(self.task, "resume-worker")
        self.assertTrue(claimed.get("acquired"), claimed)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, "running")
        self.assertIn("approval_wait_ms", latency_snapshot(self.task))


class McpDemandLoadTests(SimpleTestCase):
    def test_qa_does_not_need_mcp_execute_does(self):
        self.assertFalse(
            demand_needs_mcp_tools(
                message=QA_MESSAGE, zone_id="kb_qa", allow_execute=True
            )
        )
        self.assertTrue(
            demand_needs_mcp_tools(
                message=EXEC_MESSAGE, zone_id="execute", allow_execute=True
            )
        )

    def test_stream_classifies_before_loading_mcp(self):
        source = inspect.getsource(AgentLoopStreamAPIView._create_stream_generator)
        classify_at = source.find("classify_user_intent(")
        load_at = source.find("load_mcp_tools_for_demand(")
        early_load = source.find("RemoteMCPConfig.objects.filter(is_active=True)")
        self.assertGreater(classify_at, 0)
        self.assertGreater(load_at, classify_at)
        self.assertEqual(early_load, -1)

    def test_resume_loads_mcp_after_task_demand(self):
        path = Path(__file__).resolve().parent / "agent_loop_view.py"
        text = path.read_text(encoding="utf-8")
        resume_src = text.split("class AgentLoopResumeAPIView", 1)[1]
        self.assertIn("demand_needs_mcp_tools(", resume_src)
        self.assertNotIn("RemoteMCPConfig.objects.filter(is_active=True)", resume_src)
        tree = ast.parse(text)
        self.assertTrue(tree.body)


class McpLoaderSkipTests(TestCase):
    async def test_unneeded_demand_does_not_connect_mcp(self):
        with patch(
            "mcp_tools.persistent_client.mcp_session_manager.get_tools_for_config",
            new_callable=AsyncMock,
        ) as mocked:
            tools = await load_mcp_tools_for_demand(
                needed=False,
                user_id=1,
                project_id=1,
                session_id="s",
            )
        self.assertEqual(tools, [])
        mocked.assert_not_called()
