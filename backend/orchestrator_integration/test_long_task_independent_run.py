"""第三批第一项：长任务独立运行。"""

from __future__ import annotations

import json
from datetime import timedelta
from io import StringIO

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from langgraph_integration.models import ChatSession
from orchestrator_integration.agent_runtime import append_event, task_snapshot
from orchestrator_integration.execute_flow_guard import (
    absorb_discovery_into_facts,
    sync_structured_results,
)
from orchestrator_integration.long_task_executor import (
    execute_claimed_task,
    run_long_task_tick,
    set_dispatch_sync,
    set_long_task_runner,
)
from orchestrator_integration.long_task_runtime import (
    accept_long_task,
    chat_sse_after,
    is_complex_readonly_message,
    persist_chat_sse,
    reclaim_independent_long_tasks,
    remaining_checkpoints,
    should_accept_independently,
)
from orchestrator_integration.models import AgentStep, AgentTask, TaskEvent
from orchestrator_integration.runtime.lease_service import try_claim_execution
from orchestrator_integration.task_state_closure import reconcile_stale_running_tasks
from projects.models import Project


GOAL = "全面真实只读验收：查模块、查模块2用例列表、读取前三条用例详情；不要跑用例"


def _absorb_modules(facts):
    return absorb_discovery_into_facts(
        facts,
        json.dumps({"modules": [{"id": 2, "name": "m2"}], "total": 1}),
        command="--action get_modules --project_id 1",
        tool_succeeded=True,
        operation_id="op-modules",
        stage_id="query_modules",
    )


def _absorb_list(facts):
    payload = {
        "cases": [{"case_id": cid, "module_id": 2} for cid in (11, 12, 13)],
        "total": 3,
    }
    return absorb_discovery_into_facts(
        facts,
        json.dumps(payload),
        command="--action get_testcases --project_id 1 --module_id 2",
        tool_succeeded=True,
        operation_id="op-list",
        stage_id="query_case_list",
    )


def _absorb_detail(facts, cid):
    payload = {
        "case_id": cid,
        "module_id": 2,
        "project_id": 1,
        "name": f"case-{cid}",
        "steps": [{"n": 1, "action": "打开"}],
        "expected_result": "可见",
    }
    return absorb_discovery_into_facts(
        facts,
        json.dumps(payload),
        command=f"--action get_testcase_detail --case_id {cid}",
        tool_succeeded=True,
        operation_id=f"op-detail-{cid}",
        stage_id="query_case_detail",
    )


def _advance_one(task):
    facts = dict(task.facts or {})
    remaining = remaining_checkpoints(task)
    if not remaining:
        return facts
    stage = remaining[0]
    if stage == "query_modules":
        facts = _absorb_modules(facts)
    elif stage == "query_case_list":
        facts = _absorb_list(facts)
    elif stage == "query_case_detail":
        reads = list((facts.get("discovery_evidence") or {}).get("detail_reads") or [])
        nxt = 11 + len(reads)
        facts = _absorb_detail(facts, nxt)
    facts = sync_structured_results(facts)
    task.facts = facts
    left = remaining_checkpoints(task)
    task.current_stage = left[0] if left else stage
    if not left:
        task.status = "completed"
        task.completed_at = timezone.now()
    task.save(update_fields=["facts", "current_stage", "status", "completed_at", "updated_at"])
    persist_chat_sse(
        task,
        {
            "type": "stage_changed",
            "status": task.status,
            "payload": {
                "stage": task.current_stage,
                "remaining_checkpoints": remaining_checkpoints(task),
            },
        },
    )
    return facts


class RouteAndScheduleTests(SimpleTestCase):
    def test_complex_readonly_is_independent_and_qa_is_not(self):
        self.assertTrue(is_complex_readonly_message(GOAL))
        self.assertTrue(should_accept_independently(GOAL))
        self.assertFalse(is_complex_readonly_message("素材库的文件排序方式是什么"))
        self.assertFalse(should_accept_independently("素材库的文件排序方式是什么"))

    def test_beat_schedule_includes_reclaim(self):
        self.assertIn("dingtalk-sync-tick", settings.CELERY_BEAT_SCHEDULE)
        entry = settings.CELERY_BEAT_SCHEDULE.get("reclaim-and-claim-long-tasks") or {}
        self.assertEqual(entry.get("task"), "orchestrator.reclaim_and_claim_long_tasks")

    def test_async_tool_shield_still_present(self):
        from pathlib import Path

        text = (
            Path(__file__).resolve().parent / "runtime_progress.py"
        ).read_text(encoding="utf-8")
        self.assertIn("asyncio.shield", text)


class LongTaskIndependentRunTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="longrun", password="x")
        self.project = Project.objects.create(name="long-run", creator=self.user)
        self.session = ChatSession.objects.create(
            user=self.user,
            session_id="sess-long-run",
            title="long-run",
            project=self.project,
        )
        set_dispatch_sync(True)

        def runner(task, turn, owner):
            task.refresh_from_db()
            while remaining_checkpoints(task):
                _advance_one(task)
                task.refresh_from_db()

        set_long_task_runner(runner)

    def tearDown(self):
        set_long_task_runner(None)
        set_dispatch_sync(False)

    def test_accept_does_not_take_lease(self):
        task = accept_long_task(
            user=self.user,
            project=self.project,
            session_id=self.session.session_id,
            message=GOAL,
        )
        self.assertEqual(task.status, "queued")
        self.assertEqual(task.lease_owner, "")
        self.assertTrue((task.facts or {}).get("independent_run"))
        self.assertEqual(
            [n.get("node_id") for n in ((task.facts or {}).get("task_plan") or {}).get("nodes") or []],
            ["query_modules", "query_case_list", "query_case_detail"],
        )

    def test_executor_claims_checkpoint_and_completes_readonly_chain(self):
        task = accept_long_task(
            user=self.user,
            project=self.project,
            session_id=self.session.session_id,
            message=GOAL,
        )
        result = execute_claimed_task(task.pk)
        task.refresh_from_db()
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result.get("checkpoint"), "query_modules")
        self.assertEqual(task.status, "completed")
        self.assertEqual(remaining_checkpoints(task), [])
        self.assertEqual(task.lease_owner, "")
        events = chat_sse_after(task, 0)
        self.assertTrue(events)
        seqs = [int(ev.get("sequence") or 0) for ev in events]
        self.assertEqual(seqs, sorted(seqs))

    def test_frontend_catchup_by_sequence(self):
        task = accept_long_task(
            user=self.user,
            project=self.project,
            session_id=self.session.session_id,
            message=GOAL,
        )
        persist_chat_sse(task, {"type": "stream", "content": "a"})
        persist_chat_sse(task, {"type": "stream", "content": "b"})
        persist_chat_sse(task, {"type": "stream", "content": "c"})
        snap = task_snapshot(task, after_sequence=2)
        seqs = [int(ev.get("sequence") or 0) for ev in snap.get("events") or []]
        self.assertTrue(seqs)
        self.assertTrue(all(seq > 2 for seq in seqs))
        later = chat_sse_after(task, 2)
        self.assertTrue(all(int(ev.get("sequence") or 0) > 2 for ev in later))

    def test_crash_requeues_and_resumes_remaining_checkpoints(self):
        task = accept_long_task(
            user=self.user,
            project=self.project,
            session_id=self.session.session_id,
            message=GOAL,
        )
        claim = try_claim_execution(task, "dead-worker")
        self.assertTrue(claim.get("acquired"))
        task.refresh_from_db()
        _advance_one(task)
        AgentStep.objects.create(
            task=task,
            step_number=1,
            step_id="read-crash",
            status="running",
            tool_name="execute_skill_script",
            tool_input={"command": "--action get_testcases --module_id 2"},
        )
        AgentTask.objects.filter(pk=task.pk).update(
            status="running",
            lease_owner="dead-worker",
            lease_expires_at=timezone.now() - timedelta(seconds=5),
            updated_at=timezone.now() - timedelta(seconds=30),
        )
        out = reclaim_independent_long_tasks()
        task.refresh_from_db()
        self.assertIn(task.public_task_id, out.get("requeued") or [])
        self.assertEqual(task.status, "queued")
        self.assertEqual(task.lease_owner, "")
        self.assertIn("query_modules", ((task.facts or {}).get("checkpoint_evidence") or {}))
        self.assertEqual(remaining_checkpoints(task)[0], "query_case_list")

        def resume_runner(live, turn, owner):
            live.refresh_from_db()
            while remaining_checkpoints(live):
                _advance_one(live)
                live.refresh_from_db()

        set_long_task_runner(resume_runner)
        tick = run_long_task_tick()
        task.refresh_from_db()
        self.assertIn(task.public_task_id, tick.get("claimed") or [])
        self.assertEqual(task.status, "completed")
        self.assertEqual(remaining_checkpoints(task), [])

    def test_unknown_write_stays_blocked(self):
        task = accept_long_task(
            user=self.user,
            project=self.project,
            session_id=self.session.session_id,
            message=GOAL,
        )
        AgentStep.objects.create(
            task=task,
            step_number=1,
            step_id="write-crash",
            status="unknown",
            tool_name="execute_skill_script",
            operation_id="op-write-1",
            tool_input={"command": "python x.py --action add_testcase --title a"},
        )
        facts = dict(task.facts or {})
        facts["write_verification_entry"] = {"cta": "reconcile_write", "operation_id": "op-write-1"}
        AgentTask.objects.filter(pk=task.pk).update(
            status="running",
            lease_owner="dead-worker",
            lease_expires_at=timezone.now() - timedelta(seconds=5),
            facts=facts,
        )
        out = reclaim_independent_long_tasks()
        task.refresh_from_db()
        self.assertIn(task.public_task_id, out.get("blocked") or [])
        self.assertEqual(task.status, "blocked")

    def test_generic_stale_reclaim_still_blocks_non_independent(self):
        task = AgentTask.objects.create(
            session=self.session,
            user=self.user,
            project=self.project,
            public_task_id="genericstale1",
            goal="执行用例",
            status="running",
            lease_owner="dead",
            lease_expires_at=timezone.now() - timedelta(seconds=10),
        )
        AgentTask.objects.filter(pk=task.pk).update(
            updated_at=timezone.now() - timedelta(seconds=1200)
        )
        out = reconcile_stale_running_tasks(older_than_seconds=900)
        task.refresh_from_db()
        self.assertGreaterEqual(out.get("count") or 0, 1)
        self.assertEqual(task.status, "blocked")

    def test_management_command_once_is_runnable(self):
        buf = StringIO()
        call_command("run_long_task_executor", once=True, stdout=buf)
        self.assertIn("claimed=", buf.getvalue())
        buf2 = StringIO()
        call_command("reconcile_stale_tasks", older_than=900, stdout=buf2)
        self.assertIn("independent_requeued=", buf2.getvalue())

    def test_second_claim_does_not_steal_live_lease(self):
        task = accept_long_task(
            user=self.user,
            project=self.project,
            session_id=self.session.session_id,
            message=GOAL,
        )
        first = try_claim_execution(task, "executor-a")
        self.assertTrue(first.get("acquired"))
        second = execute_claimed_task(task.pk, owner="executor-b")
        self.assertFalse(second.get("ok"))
        self.assertEqual(second.get("error"), "lease_held")
        task.refresh_from_db()
        self.assertEqual(task.lease_owner, "executor-a")
        append_event(task, "progress", status="running", payload={"n": 1})
        self.assertGreaterEqual(TaskEvent.objects.filter(task=task).count(), 1)


class LongTaskAsyncPersistTests(TransactionTestCase):
    """事件循环里的同步写库会撞上 TestCase 事务锁，这里用真实提交验证。"""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="longasync", password="x")
        self.project = Project.objects.create(name="long-async", creator=self.user)
        self.session = ChatSession.objects.create(
            user=self.user,
            session_id="sess-long-async",
            title="long-async",
            project=self.project,
        )

    def test_default_runner_persists_sse_inside_async_drain(self):
        """后台 drain 在事件循环里落库，不能在首个模型调用前因同步 ORM 中断。"""
        from unittest.mock import patch

        from orchestrator_integration.agent_loop_view import AgentLoopStreamAPIView
        from orchestrator_integration.long_task_executor import _default_runner

        task = accept_long_task(
            user=self.user,
            project=self.project,
            session_id=self.session.session_id,
            message=GOAL,
        )
        turn = dict((task.facts or {}).get("pending_turn") or {})

        async def fake_stream(*args, **kwargs):
            yield 'data: {"type":"stream","content":"drain-ok"}\n\n'

        with patch.object(
            AgentLoopStreamAPIView, "_create_stream_generator", fake_stream
        ):
            _default_runner(task, turn, "executor-drain")

        rows = list(
            TaskEvent.objects.filter(task=task, event_type="chat_sse").order_by(
                "sequence"
            )
        )
        self.assertTrue(rows)
        self.assertTrue(
            any(
                (row.payload or {}).get("content") == "drain-ok"
                or (row.payload or {}).get("type") == "stream"
                for row in rows
            )
        )

    def test_continue_route_orm_runs_in_sync_thread(self):
        import asyncio

        from asgiref.sync import sync_to_async

        task = accept_long_task(
            user=self.user,
            project=self.project,
            session_id=self.session.session_id,
            message=GOAL,
        )

        async def route():
            return await sync_to_async(should_accept_independently)(
                "继续", self.session, resume_task_id=task.public_task_id
            )

        self.assertTrue(asyncio.run(route()))
