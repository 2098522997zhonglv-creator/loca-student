"""显式失败断言已构成产品缺口证据时，催交付而非继续批处理扩探。"""
from __future__ import annotations

from django.test import SimpleTestCase

from orchestrator_integration.builtin_tools.skill_tools import (
    _defect_assertion_deliver_notice,
    _playwright_needs_batch_hint,
)
from orchestrator_integration.failure_logging import build_browser_execution_audit


class DefectAssertionDeliverTests(SimpleTestCase):
    def test_assertions_in_command_skip_batch_hint(self):
        cmd = (
            "const pv = context.pages().find(p => /goods-preview/.test(p.url()));\n"
            "await pv.waitForTimeout(700);\n"
            "console.log('ASSERTIONS', JSON.stringify([{name:'api_pt',passed:false}]));\n"
        )
        self.assertFalse(_playwright_needs_batch_hint(cmd))

    def test_pages_find_without_assertions_still_needs_batch_hint(self):
        cmd = "const pv = context.pages().find(p => true); await pv.waitForTimeout(700);"
        self.assertTrue(_playwright_needs_batch_hint(cmd))

    def test_failed_assertions_get_deliver_notice(self):
        audit = build_browser_execution_audit(
            command="console.log('ASSERTIONS', ...)",
            output=(
                "ASSERTIONS "
                '[{"name":"api_product_std_葡萄牙语",'
                '"expected":"product_std?lang 返回该语言属性名",'
                '"actual":"Upload Photo,Dog Nose Color,Name",'
                '"passed":false,"source":"observed"}]'
            ),
            tool_call_success=True,
        )
        self.assertEqual(audit.get("business_check_status"), "failed")
        note = _defect_assertion_deliver_notice(audit)
        self.assertIn("api_product_std_葡萄牙语", note)
        self.assertIn("下一条用例", note)
        self.assertIn("不要 report_task_blocked", note)
        self.assertIn("禁止继续扩探", note)

    def test_no_failed_assertions_no_deliver_notice(self):
        audit = {
            "business_check_status": "pending",
            "assertions": [{"name": "x", "expected": "a", "actual": "a", "passed": True}],
        }
        self.assertEqual(_defect_assertion_deliver_notice(audit), "")
