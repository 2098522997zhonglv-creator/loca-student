"""预览入口、断言和超时结果的口径。"""
from django.test import SimpleTestCase


class PreviewEntryTests(SimpleTestCase):
    def test_failed_goto_is_refused_until_row_preview(self):
        from orchestrator_integration.preview_entry import (
            absorb_navigation_facts,
            navigation_refusal,
        )

        facts = absorb_navigation_facts(
            {},
            "await page.goto('https://other.example/goods')",
            "404 Not Found retryable=no",
            stage="run_or_browser",
        )
        self.assertEqual(facts["navigation_guess_blocked"]["reason"], "entry_not_found")
        refusal = navigation_refusal(
            facts,
            "await page.goto('https://guess.example/product/1')",
        )
        self.assertIn("不要再猜测", refusal)
        self.assertIn("retryable=no", refusal)
        listed = navigation_refusal(
            facts,
            "await page.goto('https://admin.example/public/admin/index.html#/goods-list')",
        )
        self.assertEqual(listed, "")

    def test_known_preview_url_is_the_only_extra_goto(self):
        from orchestrator_integration.preview_entry import (
            absorb_navigation_facts,
            navigation_refusal,
        )

        facts = absorb_navigation_facts(
            {},
            "await row.click()",
            "URL>>> https://admin.example/public/admin/index.html#/goods-preview?id=264370&pageType=std_goods",
            stage="run_or_browser",
        )
        self.assertEqual(facts["preview_entry"]["product_id"], "264370")
        self.assertNotIn("navigation_guess_blocked", facts)
        same = navigation_refusal(
            facts,
            "await page.goto('https://admin.example/public/admin/index.html#/goods-preview?id=264370&pageType=std_goods')",
        )
        self.assertEqual(same, "")
        other = navigation_refusal(
            facts,
            "await page.goto('https://store.example/product/264370')",
        )
        self.assertIn("264370", other)

    def test_preview_assertions_do_not_follow_a_missing_image_url(self):
        from orchestrator_integration.failure_logging import (
            build_browser_execution_audit,
        )

        output = (
            "URL>>> https://admin.example/#/goods-preview?id=264370&pageType=std_goods\n"
            "STATE>>> {\"name\":\"常规品\",\"canvases\":3,\"language\":\"中文\"}\n"
            "image https://cdn.example/a.png 不存在\n"
        )
        audit = build_browser_execution_audit("", output, tool_call_success=True)
        names = {row["name"]: row for row in audit["assertions"]}
        self.assertTrue(names["preview_product_id"]["passed"])
        self.assertEqual(names["canvas_rendered"]["actual"], 3)
        self.assertTrue(names["canvas_rendered"]["passed"])
        self.assertTrue(audit["business_check_passed"])
        self.assertIn("不能单独判定预览失败", audit["image_probe_note"])
        shot_only = build_browser_execution_audit(
            "await page.screenshot({path: 'preview.png'})",
            "saved preview.png",
            tool_call_success=True,
        )
        self.assertTrue(shot_only["tool_call_success"])
        self.assertFalse(shot_only["business_check_passed"])
