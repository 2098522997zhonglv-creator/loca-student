"""超时核对自锁：空白页只读核对与执行记录查询必须能解除门控。"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase

from langgraph_integration.models import ChatSession
from orchestrator_integration.execution_loop_control import (
    note_tool_outcome,
    preflight_side_effect_after_timeout,
    reconcile_matches_pending,
)
from orchestrator_integration.models import AgentTask


class TimeoutReconcileDeadlockTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="trd", password="x")
        self.chat = ChatSession.objects.create(
            user=self.user, session_id="sess-trd", title="trd"
        )
        self.task = AgentTask.objects.create(
            session=self.chat,
            user=self.user,
            public_task_id="trd0000001",
            goal="登录 callie 并截验证码",
            status="running",
            facts={},
        )

    def _pending_login_timeout(self):
        note_tool_outcome(
            self.task,
            skill_name="playwright-skill",
            command=(
                "await page.goto('https://nf-custom-test-product-produce-1112-"
                "ks-web.local.bomiv.com/dpi/login'); "
                "await page.fill('#user', 'u'); await page.click('button')"
            ),
            status="unknown",
            error_code="timeout_unknown",
            summary="Timeout 15000ms exceeded",
            operation_id="loginop0001",
        )
        self.task.refresh_from_db()
        pending = (self.task.facts or {}).get("pending_timeout_reconcile") or {}
        self.assertTrue(pending)
        return pending

    def test_goto_stays_blocked_until_reconcile_clears(self):
        self._pending_login_timeout()
        blocked = preflight_side_effect_after_timeout(
            self.task,
            skill_name="playwright-skill",
            command=(
                "await page.goto('https://nf-custom-test-product-produce-1112-"
                "ks-web.local.bomiv.com/dpi/login')"
            ),
        )
        self.assertTrue(blocked.get("block_execute"))
        self.assertEqual(blocked.get("blocker_code"), "timeout_must_reconcile_first")

    def test_execution_record_lookup_is_allowed_during_timeout(self):
        self._pending_login_timeout()
        allowed = preflight_side_effect_after_timeout(
            self.task,
            skill_name="ui-automation",
            command=(
                "python ui_automation_tools.py --action get_execution_record "
                "--record_id 100"
            ),
        )
        self.assertTrue(allowed.get("ok"))
        self.assertFalse(allowed.get("block_execute"))

    def test_blank_session_inspect_clears_browser_timeout(self):
        pending = self._pending_login_timeout()
        self.assertTrue(
            reconcile_matches_pending(
                pending,
                command="await page.screenshot({path: 'ro6_state.png'})",
                summary='TABS=["about:blank"] cookies=0 writes_started=0',
            )
        )
        note_tool_outcome(
            self.task,
            skill_name="playwright-skill",
            command="await page.screenshot({path: 'ro6_state.png'})",
            status="succeeded",
            summary='TABS=["about:blank"] cookies=0 writes_started=0',
        )
        self.task.refresh_from_db()
        self.assertIsNone((self.task.facts or {}).get("pending_timeout_reconcile"))
        nxt = preflight_side_effect_after_timeout(
            self.task,
            skill_name="playwright-skill",
            command=(
                "await page.goto('https://nf-custom-test-product-produce-1112-"
                "ks-web.local.bomiv.com/dpi/login')"
            ),
        )
        self.assertTrue(nxt.get("ok"))
        self.assertFalse(nxt.get("block_execute"))

    def test_wrong_live_page_still_does_not_clear(self):
        pending = self._pending_login_timeout()
        self.assertFalse(
            reconcile_matches_pending(
                pending,
                command="node run.js page_info",
                summary="url=https://other.example/#/goods-preview/608",
            )
        )

    def test_case_timeout_is_not_cleared_by_blank_page(self):
        note_tool_outcome(
            self.task,
            skill_name="ui-automation",
            command=(
                "python ui_automation_tools.py --action execute_testcase "
                "--testcase_id 678 --wait_result"
            ),
            status="unknown",
            error_code="timeout_unknown",
            summary="Timeout waiting execute_testcase 678",
            operation_id="c95e774712bb4906",
        )
        self.task.refresh_from_db()
        pending = (self.task.facts or {}).get("pending_timeout_reconcile") or {}
        self.assertEqual(str(pending.get("object_id") or ""), "678")
        self.assertFalse(
            reconcile_matches_pending(
                pending,
                command="await page.screenshot({path: 'ro7_state.png'})",
                summary='TABS=["about:blank"] cookies=0',
            )
        )
        self.assertTrue(
            reconcile_matches_pending(
                pending,
                command=(
                    "python ui_automation_tools.py --action get_execution_record "
                    "--operation_id c95e774712bb4906"
                ),
                summary="operation_id=c95e774712bb4906 status=succeeded case_id=678",
            )
        )
        blocked = preflight_side_effect_after_timeout(
            self.task,
            skill_name="ui-automation",
            command=(
                "python ui_automation_tools.py --action execute_testcase "
                "--testcase_id 678 --wait_result"
            ),
        )
        self.assertTrue(blocked.get("block_execute"))
