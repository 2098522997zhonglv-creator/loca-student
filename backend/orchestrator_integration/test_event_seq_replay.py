"""验收 P1：事件序号原子分配，回放先排空剩余页再结束。"""

from __future__ import annotations

import threading

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TestCase, TransactionTestCase

from langgraph_integration.models import ChatSession
from orchestrator_integration.agent_runtime import append_event, task_snapshot
from orchestrator_integration.long_task_runtime import (
    accept_long_task,
    chat_sse_after,
    drain_chat_sse,
    persist_chat_sse,
)
from orchestrator_integration.models import AgentTask, TaskEvent
from projects.models import Project

GOAL = "全面真实只读验收：查模块、查模块2用例列表、读取前三条用例详情；不要跑用例"


class EventSequenceReplayTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="event-seq", password="x")
        self.project = Project.objects.create(name="event-seq", creator=self.user)
        self.session = ChatSession.objects.create(
            user=self.user,
            project=self.project,
            session_id="sess-event-seq",
            title="event-seq",
        )
        self.task = accept_long_task(
            user=self.user,
            project=self.project,
            session_id=self.session.session_id,
            message=GOAL,
        )

    def test_drain_reads_past_first_page_before_terminal(self):
        for i in range(205):
            persist_chat_sse(self.task, {"type": "stream", "content": f"chunk-{i}"})
        AgentTask.objects.filter(pk=self.task.pk).update(status="completed")
        first = chat_sse_after(self.task, 0, limit=200)
        self.assertEqual(len(first), 200)
        drained = drain_chat_sse(self.task, 0, limit=200)
        contents = [
            item.get("content")
            for item in drained
            if str(item.get("content") or "").startswith("chunk-")
        ]
        self.assertEqual(len(contents), 205)
        self.assertEqual(contents[0], "chunk-0")
        self.assertEqual(contents[-1], "chunk-204")
        seqs = [int(item.get("sequence") or 0) for item in drained]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(seqs), len(set(seqs)))

    def test_snapshot_pages_do_not_skip_after_unique_sequences(self):
        for i in range(30):
            append_event(self.task, "step_result", status="running", payload={"i": i})
        page1 = task_snapshot(self.task, limit=10)
        cursor = page1["next_cursor"]
        page2 = task_snapshot(self.task, after_event_id=cursor, limit=10)
        seqs1 = [e["sequence"] for e in page1["events"]]
        seqs2 = [e["sequence"] for e in page2["events"]]
        self.assertTrue(min(seqs2) > max(seqs1))
        self.assertFalse(set(seqs1) & set(seqs2))

    def test_reconnect_after_event_id_skips_seen_events(self):
        from orchestrator_integration.agent_runtime import sequence_after_event_id

        first = append_event(self.task, "step_result", status="running", payload={"i": 1})
        append_event(self.task, "step_result", status="running", payload={"i": 2})
        cursor = sequence_after_event_id(self.task, first["event_id"])
        self.assertEqual(cursor, first["sequence"])
        snap = task_snapshot(self.task, after_event_id=first["event_id"])
        ids = [item["event_id"] for item in snap["events"]]
        self.assertNotIn(first["event_id"], ids)
        self.assertTrue(ids)


class ConcurrentEventSequenceTests(TransactionTestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="event-seq-c", password="x")
        self.project = Project.objects.create(name="event-seq-c", creator=self.user)
        self.session = ChatSession.objects.create(
            user=self.user,
            project=self.project,
            session_id="sess-event-seq-c",
            title="event-seq-c",
        )
        self.task = accept_long_task(
            user=self.user,
            project=self.project,
            session_id=self.session.session_id,
            message=GOAL,
        )

    def test_concurrent_inserts_get_distinct_sequences(self):
        errors = []
        barrier = threading.Barrier(8)

        def _write(n: int) -> None:
            try:
                barrier.wait(timeout=10)
                for i in range(15):
                    append_event(
                        self.task,
                        "step_result",
                        status="running",
                        payload={"worker": n, "i": i},
                    )
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=_write, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertFalse(errors, errors)
        rows = list(
            TaskEvent.objects.filter(task=self.task, event_type="step_result").order_by(
                "sequence", "id"
            )
        )
        self.assertEqual(len(rows), 120)
        seqs = [row.sequence for row in rows]
        self.assertEqual(len(seqs), len(set(seqs)))
        all_seqs = list(
            TaskEvent.objects.filter(task=self.task)
            .order_by("sequence")
            .values_list("sequence", flat=True)
        )
        self.assertEqual(all_seqs, list(range(1, len(all_seqs) + 1)))


class EventReplayDrainTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="event-seq-d", password="x")
        self.project = Project.objects.create(name="event-seq-d", creator=self.user)
        self.session = ChatSession.objects.create(
            user=self.user,
            project=self.project,
            session_id="sess-event-seq-d",
            title="event-seq-d",
        )
        self.task = accept_long_task(
            user=self.user,
            project=self.project,
            session_id=self.session.session_id,
            message=GOAL,
        )

    def test_events_after_drain_reads_past_one_page(self):
        from orchestrator_integration.runtime.execution_ownership import (
            drain_events_after,
            events_after,
        )

        for i in range(130):
            append_event(self.task, "step_result", status="running", payload={"i": i})
        AgentTask.objects.filter(pk=self.task.pk).update(status="completed")
        first = list(events_after(self.task, 0, limit=100))
        self.assertEqual(len(first), 100)
        drained = drain_events_after(self.task, 0, limit=100)
        self.assertGreater(len(drained), 100)
        seqs = [int(item.get("sequence") or 0) for item in drained]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
        stored = TaskEvent.objects.filter(task=self.task).count()
        self.assertEqual(len(drained), stored)
