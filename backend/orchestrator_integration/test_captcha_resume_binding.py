"""指定 task_id 必须命中当前会话里可恢复的任务；验证码等待要落成 paused。"""

from __future__ import annotations

import ast
import inspect
import textwrap

from django.contrib.auth import get_user_model
from django.test import TestCase


class ResumeTargetBindingTests(TestCase):
    def _task(self, *, session_id, public_id, status="paused"):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        user = User.objects.create_user(
            username=f"cap_{AgentTask.objects.count()}", password="x"
        )
        chat = ChatSession.objects.create(
            user=user, session_id=session_id, title="cap"
        )
        task = AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id=public_id,
            goal="执行模块用例",
            status=status,
            current_stage="run_or_browser",
            facts={
                "captcha_wait": {
                    "task_id": public_id,
                    "browser_session_id": "ml35_case584",
                    "page_url": "http://uc.netflying.net/login",
                },
                "unique_blocker": {"blocker_code": "waiting_user_captcha"},
                "halt_agent_loop": True,
            },
        )
        return user, chat, task

    def test_named_id_resolves_only_inside_the_session(self):
        from orchestrator_integration.runtime.task_store import TaskStore
        from orchestrator_integration.turn_context import (
            TURN_CONTINUE,
            TURN_SUPPLEMENT,
            classify_turn_relation,
        )

        user, chat, task = self._task(
            session_id="sess-cap-a", public_id="677be2a2c783"
        )
        other_user, other_chat, _other = self._task(
            session_id="sess-cap-b", public_id="959ddc5d7c5d"
        )
        store = TaskStore()
        hit = store.lookup_resume_target(
            "677be2a2c783",
            session_id=chat.session_id,
            user_id=user.id,
        )
        self.assertTrue(hit["ok"])
        self.assertEqual(hit["requested_task_id"], "677be2a2c783")
        self.assertEqual(hit["resolved_task_id"], "677be2a2c783")
        missed = store.lookup_resume_target(
            "677be2a2c783",
            session_id=other_chat.session_id,
            user_id=other_user.id,
        )
        self.assertFalse(missed["ok"])
        self.assertEqual(missed["error"], "task_not_in_session")
        self.assertEqual(missed["resolved_task_id"], "")
        absent = store.lookup_resume_target(
            "deadbeef0000",
            session_id=chat.session_id,
            user_id=user.id,
        )
        self.assertEqual(absent["error"], "task_not_found")
        prior_stage = task.current_stage
        relation = classify_turn_relation(
            "677be2a2c783",
            type("P", (), {
                "is_executable_stage": True,
                "waiting_captcha": True,
                "status": "paused",
                "goal": task.goal,
            })(),
            open_count=8,
            resume_task_id="677be2a2c783",
        )
        self.assertEqual(relation, TURN_CONTINUE)
        self.assertNotEqual(relation, TURN_SUPPLEMENT)
        self.assertEqual(prior_stage, "run_or_browser")
        from orchestrator_integration.runtime.resume_policy import (
            ResumeAction,
            ResumePolicy,
        )
        from orchestrator_integration.turn_context import looks_like_captcha_reply

        self.assertTrue(looks_like_captcha_reply("a8k29"))
        captcha_relation = classify_turn_relation(
            "a8k29",
            type("P", (), {
                "is_executable_stage": True,
                "waiting_captcha": True,
                "status": "paused",
                "goal": task.goal,
            })(),
            open_count=8,
            resume_task_id="677be2a2c783",
        )
        self.assertEqual(captcha_relation, TURN_CONTINUE)
        decision = ResumePolicy.decide(
            goal="a8k29",
            turn_relation=captcha_relation,
            open_count=8,
            has_existing=True,
            resume_task_id="677be2a2c783",
        )
        self.assertEqual(decision.action, ResumeAction.RESUME)
        from orchestrator_integration.models import AgentTask
        from orchestrator_integration.turn_context import latest_paused_captcha_task

        self.assertTrue(looks_like_captcha_reply("5821"))
        self.assertTrue(looks_like_captcha_reply("验证码 5821"))
        other = AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id="otheropen000001",
            goal="另一个未完成任务",
            status="running",
            current_stage="query_cases",
            facts={},
        )
        self.assertNotEqual(other.public_task_id, task.public_task_id)
        found = latest_paused_captcha_task(
            session_id=chat.session_id, user_id=user.id
        )
        self.assertIsNotNone(found)
        self.assertEqual(found.public_task_id, task.public_task_id)
        self.assertEqual(found.session_id, chat.session_id)

    def test_stream_close_keeps_captcha_wait_paused(self):
        from orchestrator_integration.task_state_closure import close_task_after_stream

        _user, _chat, task = self._task(
            session_id="sess-cap-close",
            public_id="677be2a2c783",
            status="running",
        )
        task.lease_owner = "worker"
        from django.utils import timezone
        from datetime import timedelta

        task.lease_expires_at = timezone.now() + timedelta(minutes=10)
        task.save(update_fields=["lease_owner", "lease_expires_at"])
        result = close_task_after_stream(task, interrupt_detected=True)
        task.refresh_from_db()
        self.assertEqual(result["action"], "waiting_user_captcha")
        self.assertEqual(result["status"], "paused")
        self.assertEqual(task.status, "paused")
        self.assertEqual(task.error_message, "waiting_user_captcha")
        self.assertEqual(task.lease_owner, "")
        self.assertIsNone(task.lease_expires_at)
        self.assertEqual(
            (task.facts.get("captcha_wait") or {}).get("browser_session_id"),
            "ml35_case584",
        )

    def test_stream_generator_does_not_rebind_chat_session(self):
        from orchestrator_integration.agent_loop_view import AgentLoopStreamAPIView

        source = textwrap.dedent(
            inspect.getsource(AgentLoopStreamAPIView._create_stream_generator)
        )
        tree = ast.parse(source)
        rebound = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == "ChatSession" or alias.asname == "ChatSession":
                        rebound.append(alias.name)
        self.assertEqual(rebound, [])
