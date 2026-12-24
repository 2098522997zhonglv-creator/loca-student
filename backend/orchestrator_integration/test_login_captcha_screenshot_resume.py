"""登录验证码截图请求不得被阻塞执行任务 keep_blocked 吞掉。"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from orchestrator_integration.turn_context import (
    TURN_CONTINUE,
    TURN_NEW,
    TURN_SUPPLEMENT,
    PriorTaskContext,
    classify_turn_relation,
    looks_like_login_captcha_screenshot_ask,
    should_preserve_execution,
)


def _exec_prior(**kwargs):
    base = dict(
        task_pk=309,
        public_task_id="dec19ef086d8",
        goal="执行用例",
        current_stage="assert_and_deliver",
        status="blocked",
        stage_plan=[{"stage_id": "assert_and_deliver"}],
        has_incomplete_execute_ledger=True,
    )
    base.update(kwargs)
    return PriorTaskContext(**base)


class LoginCaptchaScreenshotClassifyTests(SimpleTestCase):
    def test_live_ask_continues_blocked_execute(self):
        prior = _exec_prior()
        for msg in (
            "登录callie时验证码截图给我",
            "把验证码截图给我",
            "若登录需输入验证码即截图给我",
        ):
            with self.subTest(msg=msg):
                self.assertTrue(looks_like_login_captcha_screenshot_ask(msg), msg)
                rel = classify_turn_relation(msg, prior, open_count=1)
                self.assertEqual(rel, TURN_CONTINUE, msg)
                self.assertTrue(should_preserve_execution(prior, rel), msg)

    def test_site_qa_and_supplement_unchanged(self):
        prior = _exec_prior()
        self.assertFalse(looks_like_login_captcha_screenshot_ask("166站点地址是什么"))
        self.assertEqual(
            classify_turn_relation("166站点地址是什么", prior, open_count=1),
            TURN_NEW,
        )
        self.assertFalse(looks_like_login_captcha_screenshot_ask("美站"))
        self.assertEqual(
            classify_turn_relation("美站", prior, open_count=1),
            TURN_SUPPLEMENT,
        )
        self.assertFalse(looks_like_login_captcha_screenshot_ask("ab12"))


class LoginCaptchaScreenshotResumeTests(TestCase):
    def _blocked_task(self, code: str = "business_steps_incomplete"):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"capshot_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"capshot-sess-{n}", title="capshot"
        )
        return AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id=f"capshot{n:06d}",
            goal="执行用例",
            status="blocked",
            current_stage="assert_and_deliver",
            stage_plan=[
                {"stage_id": "query_cases"},
                {"stage_id": "run_or_browser"},
                {"stage_id": "assert_and_deliver"},
            ],
            facts={
                "playbook_id": "testcase_execute",
                "unique_blocker": {
                    "blocker_code": code,
                    "wait_kind": code,
                    "reasons": ["业务步骤未完成"],
                },
                "halt_agent_loop": True,
                "halt_agent_loop_reason": code,
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [301, 302],
                    "list_module_id": 14,
                },
                "query_context": {"frozen_module_id": 14, "module_id": 14},
            },
            budget={
                "max_tool_actions": 96,
                "used_tool_actions": 40,
                "expected_business_steps": 2,
                "completed_business_steps": 0,
            },
        )

    def test_captcha_screenshot_clears_business_steps_incomplete(self):
        from orchestrator_integration.runtime.task_store import TaskStore

        task = self._blocked_task()
        out = TaskStore().apply_resume_scope(
            task,
            goal="登录callie时验证码截图给我",
            relation="continue",
            continue_like=True,
            auth_scope=None,
            commission=None,
        )
        out.refresh_from_db()
        facts = dict(out.facts or {})
        recovery = dict(facts.get("last_blocker_recovery") or {})
        self.assertEqual(out.status, "running")
        self.assertFalse(facts.get("unique_blocker"))
        self.assertFalse(facts.get("halt_agent_loop"))
        self.assertNotEqual(recovery.get("action"), "keep_blocked")
        self.assertIn(recovery.get("action"), {"cleared_stall", "advanced"})

    def test_bare_continue_still_keep_blocked_on_incomplete_steps(self):
        from orchestrator_integration.runtime.task_store import TaskStore

        task = self._blocked_task()
        out = TaskStore().apply_resume_scope(
            task,
            goal="继续",
            relation="continue",
            continue_like=True,
            auth_scope=None,
            commission=None,
        )
        out.refresh_from_db()
        recovery = dict((out.facts or {}).get("last_blocker_recovery") or {})
        self.assertEqual(out.status, "blocked")
        self.assertEqual(recovery.get("action"), "keep_blocked")
        self.assertEqual(
            ((out.facts or {}).get("unique_blocker") or {}).get("blocker_code"),
            "business_steps_incomplete",
        )
