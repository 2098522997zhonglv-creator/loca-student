"""P0-5：页面和执行结果必须属于目标对象。"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase

from langgraph_integration.models import ChatSession
from orchestrator_integration.execution_loop_control import (
    note_tool_outcome,
    reconcile_matches_pending,
)
from orchestrator_integration.models import AgentTask
from orchestrator_integration.server_direct_execute import platform_direct_result_ok


class PageTargetIdentityTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="p05", password="x")
        self.chat = ChatSession.objects.create(
            user=self.user, session_id="sess-p05", title="p05"
        )
        self.task = AgentTask.objects.create(
            session=self.chat,
            user=self.user,
            public_task_id="p050000001",
            goal="预览商品 609",
            status="running",
            facts={},
        )

    def test_direct_result_must_match_requested_case(self):
        self.assertTrue(
            platform_direct_result_ok(
                "CASE_609 STEP_PASS JUDGE_OK succeeded",
                expected_case_id="609",
            )
        )
        self.assertFalse(
            platform_direct_result_ok(
                '{"status":"success","case_id":608,"message":"执行成功"}',
                expected_case_id="609",
            )
        )
        self.assertFalse(
            platform_direct_result_ok(
                '{"status":"failed","case_id":609}',
                expected_case_id="609",
            )
        )

    def test_wrong_page_does_not_clear_timeout_reconcile(self):
        note_tool_outcome(
            self.task,
            skill_name="playwright-skill",
            command=(
                "await page.goto('https://shop.example/#/goods-preview/609'); "
                "await page.locator('button').click(); submit add_to_cart"
            ),
            status="unknown",
            error_code="timeout_unknown",
            summary="Timeout 15000ms exceeded",
        )
        self.task.refresh_from_db()
        pending = (self.task.facts or {}).get("pending_timeout_reconcile") or {}
        self.assertEqual(str(pending.get("object_id") or ""), "609")

        self.assertFalse(
            reconcile_matches_pending(
                pending,
                command="node run.js page_info",
                summary="url=https://shop.example/#/goods-preview/608",
            )
        )
        note_tool_outcome(
            self.task,
            skill_name="playwright-skill",
            command="node run.js page_info",
            status="succeeded",
            summary="url=https://shop.example/#/goods-preview/608 CASE_608",
        )
        self.task.refresh_from_db()
        self.assertTrue((self.task.facts or {}).get("pending_timeout_reconcile"))

        note_tool_outcome(
            self.task,
            skill_name="playwright-skill",
            command="node run.js page_info",
            status="succeeded",
            summary="url=https://shop.example/#/goods-preview/609 CASE_609",
        )
        self.task.refresh_from_db()
        self.assertIsNone((self.task.facts or {}).get("pending_timeout_reconcile"))
