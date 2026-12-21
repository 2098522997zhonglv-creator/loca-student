"""blank 丢页、验证码误暂停、继续后续跑：停住后应恢复现场并继续原任务。"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase


_PROBE_COMMAND = (
    "// 只读查找验证码图，不 goto、不 reload\n"
    "const img = await page.$('img[src*=\"captcha\"], canvas');\n"
    "console.log('captcha probe', !!img);\n"
)
_BLANK_FAIL = (
    "page_session_lost: 持久会话仅剩 about:blank，业务页已关闭。\n"
    "PAGE_COUNT: 1\n"
    "about:blank\n"
    + json.dumps(
        {"runtime_execution": {"status": "failed", "error": "page_session_lost"}},
        ensure_ascii=False,
    )
)


class CaptchaBlankDispositionTests(SimpleTestCase):
    def test_comment_captcha_image_on_blank_does_not_pause(self):
        from orchestrator_integration.execution_evidence import (
            apply_record_to_facts,
            captcha_disposition,
            collect_execution_records,
        )

        self.assertEqual(
            captcha_disposition(_PROBE_COMMAND, _BLANK_FAIL, [], []),
            "",
        )
        payload = json.dumps(
            {
                "status": "failed",
                "data": {
                    "raw_text": _BLANK_FAIL,
                    "runtime_execution": {
                        "status": "failed",
                        "error": "page_session_lost",
                    },
                },
            },
            ensure_ascii=False,
        )
        rows = collect_execution_records([payload], command=_PROBE_COMMAND)
        self.assertTrue(rows)
        record = rows[-1]
        self.assertNotEqual(record.get("status"), "waiting_captcha")
        self.assertNotEqual(record.get("captcha_mode"), "pause")
        facts = apply_record_to_facts(
            {}, record, stage_id="run_or_browser", step_id="probe"
        )
        self.assertFalse(facts.get("halt_agent_loop"))
        self.assertNotEqual(
            (facts.get("unique_blocker") or {}).get("blocker_code"),
            "waiting_user_captcha",
        )

    def test_real_captcha_screenshot_still_pauses(self):
        from orchestrator_integration.execution_evidence import captcha_disposition

        with tempfile.NamedTemporaryFile(suffix="_login_captcha.png") as handle:
            handle.write(b"\x89PNG\r\n\x1a\n" + b"x" * 32)
            handle.flush()
            self.assertEqual(
                captcha_disposition(
                    "await page.screenshot({path: 'login_captcha.png'})",
                    "URL: https://callie-us.example/index/login\n请输入验证码",
                    [{"path": handle.name, "exists": True}],
                    [],
                ),
                "pause",
            )

    def test_blank_exec_no_longer_rejects_non_bootstrap(self):
        server = (
            Path(__file__).resolve().parent
            / "builtin_tools"
            / "playwright_persistent_server.js"
        ).read_text(encoding="utf-8")
        self.assertNotIn("PAGE_COUNT lost blank-only (no bootstrap)", server)
        self.assertIn("script continues so login/goto can restore", server)
        self.assertIn("await runUserCode(code)", server)


class ContinueAfterCaptchaTests(TestCase):
    def _paused_task(self):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"cbc_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"cbc-sess-{n}", title="cbc"
        )
        return AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id=f"cbc{n:08d}",
            goal="执行模块订单相关用例",
            status="paused",
            current_stage="run_or_browser",
            error_message="waiting_user_captcha",
            facts={
                "playbook_id": "testcase_execute",
                "captcha_wait": {
                    "page_url": "https://callie-us.example/index/login",
                    "screenshot": "",
                    "resume_submitted": False,
                    "browser_session_id": "ml_order_1112",
                },
                "unique_blocker": {"blocker_code": "waiting_user_captcha"},
                "halt_agent_loop": True,
                "halt_agent_loop_reason": "waiting_user_captcha",
            },
            budget={
                "max_tool_actions": 80,
                "used_tool_actions": 8,
                "expected_business_steps": 1,
                "completed_business_steps": 0,
            },
        )

    def test_continue_does_not_reblock_first_probe(self):
        from orchestrator_integration.execution_loop_control import (
            captcha_resume_navigation_block,
            is_human_wait_blocker,
            reject_tools_while_human_wait,
        )
        from orchestrator_integration.runtime.task_store import TaskStore
        from orchestrator_integration.task_state_closure import close_task_after_stream

        task = self._paused_task()
        TaskStore().apply_resume_scope(
            task,
            goal="继续",
            relation="continue",
            continue_like=True,
            auth_scope=None,
            commission=None,
        )
        task.refresh_from_db()
        facts = dict(task.facts or {})
        self.assertEqual(task.status, "running")
        self.assertFalse(facts.get("halt_agent_loop"))
        self.assertFalse(facts.get("unique_blocker"))
        self.assertFalse(is_human_wait_blocker(facts))
        probe = reject_tools_while_human_wait(
            facts,
            skill_name="playwright-skill",
            command=_PROBE_COMMAND,
        )
        self.assertIsNone(probe)
        goto = reject_tools_while_human_wait(
            facts,
            skill_name="playwright-skill",
            command="await page.goto('https://callie-us.example/admin/index.html')",
        )
        self.assertIsNone(goto)
        wait = dict(facts.get("captcha_wait") or {})
        if wait.get("page_lost"):
            nav = captcha_resume_navigation_block(
                task,
                command="await page.goto('https://callie-us.example/index/login')",
            )
            self.assertTrue(nav.get("ok"))
            self.assertTrue(facts.get("session_login_required"))
        result = close_task_after_stream(task, interrupt_detected=True)
        task.refresh_from_db()
        self.assertNotEqual(result.get("action"), "waiting_user_captcha")
        self.assertNotEqual(task.status, "paused")

    def test_waiting_captcha_still_blocks_until_user_returns(self):
        from orchestrator_integration.execution_loop_control import (
            is_human_wait_blocker,
            reject_tools_while_human_wait,
        )
        from orchestrator_integration.task_state_closure import close_task_after_stream

        facts = {
            "captcha_wait": {
                "page_url": "https://callie-us.example/index/login",
                "resume_submitted": False,
            },
            "unique_blocker": {"blocker_code": "waiting_user_captcha"},
            "halt_agent_loop": True,
            "halt_agent_loop_reason": "waiting_user_captcha",
        }
        self.assertTrue(is_human_wait_blocker(facts))
        rejected = reject_tools_while_human_wait(
            facts,
            skill_name="playwright-skill",
            command="await page.goto('https://admin/list')",
        )
        self.assertIsNotNone(rejected)
        self.assertEqual(rejected["reason"], "human_wait_no_tools")

        task = self._paused_task()
        task.status = "running"
        task.save(update_fields=["status", "updated_at"])
        result = close_task_after_stream(task, interrupt_detected=True)
        task.refresh_from_db()
        self.assertEqual(result["action"], "waiting_user_captcha")
        self.assertEqual(task.status, "paused")

    def test_keep_page_still_blocks_goto_when_login_tab_remains(self):
        from orchestrator_integration.execution_loop_control import (
            captcha_resume_navigation_block,
        )

        class _Task:
            def __init__(self):
                self.facts = {
                    "captcha_wait": {
                        "resume_in_place": True,
                        "page_lost": False,
                        "page_url": "https://callie-us.example/index/login",
                    }
                }

            def save(self, update_fields=None):
                return None

        blocked = captcha_resume_navigation_block(
            _Task(),
            command="await page.goto('https://callie-us.example/index/login')",
        )
        self.assertFalse(blocked.get("ok"))
        self.assertEqual(blocked.get("blocker_code"), "captcha_keep_page")
