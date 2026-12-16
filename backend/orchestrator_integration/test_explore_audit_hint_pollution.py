"""探索 dump 不得被运行时提示里的示例 assertions JSON 标成 assertions_passed。"""
from __future__ import annotations

from django.test import SimpleTestCase


class ExploreAuditHintPollutionTests(SimpleTestCase):
    def test_forced_assert_hint_json_does_not_pass_audit(self):
        from orchestrator_integration.failure_logging import build_browser_execution_audit
        from orchestrator_integration.preview_entry import build_forced_assert_preview

        forced = build_forced_assert_preview(
            {"product_id": "264252", "url": "https://x/goods-preview?id=264252"}
        )
        note = str(forced.get("message") or "")
        raw = (
            "[PERSISTENT_SESSION] session_id=ml\n"
            'R={"PV3":true,"url":"https://x/custom/stdGoods/index.html#/?id=264252"}\n'
            + note
        )
        audit = build_browser_execution_audit(
            "// dump only",
            raw,
            tool_call_success=True,
        )
        self.assertIsNone(audit["business_check_passed"])
        self.assertEqual(audit["business_check_reason"], "exploring_no_assertion")
        self.assertEqual(audit["business_check_status"], "pending")

    def test_batch_hint_example_group_count_stripped(self):
        from orchestrator_integration.failure_logging import build_browser_execution_audit

        raw = (
            'R={"LANG":true}\n'
            "把读取当前值、修改、保存、刷新、复验写进同一段脚本。"
            '每条断言输出 JSON：{"assertions":[{"name":"group_count","expected":5,'
            '"actual":5,"passed":true}]}，并带上截图路径。'
        )
        audit = build_browser_execution_audit("click", raw, tool_call_success=True)
        self.assertIsNone(audit["business_check_passed"])
        self.assertEqual(audit["business_check_reason"], "exploring_no_assertion")

    def test_real_assertions_still_pass(self):
        from orchestrator_integration.failure_logging import build_browser_execution_audit

        raw = (
            'R={"ok":true}\n'
            '{"assertions":[{"name":"group_count","expected":5,'
            '"actual":5,"passed":true}]}\n'
            "[提示] 同一轮内继续"
        )
        audit = build_browser_execution_audit("assert", raw, tool_call_success=True)
        self.assertTrue(audit["business_check_passed"])
        self.assertEqual(audit["business_check_reason"], "assertions_passed")

    def test_remember_check_clears_sticky_passed_on_explore(self):
        from orchestrator_integration.preview_entry import remember_check_status

        facts = remember_check_status(
            {"business_check_status": "passed"},
            tool_status="succeeded",
            business_passed=False,
            assertions=[],
            stage="run_or_browser",
        )
        self.assertEqual(facts.get("business_check_status"), "pending")
