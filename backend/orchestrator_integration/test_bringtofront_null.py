"""bringToFront 对 null 页的自愈提示。"""
from django.test import SimpleTestCase


class NullBringToFrontHealHintTests(SimpleTestCase):
    def test_null_bringtofront_gets_page_not_found_hint(self):
        from orchestrator_integration.builtin_tools.persistent_playwright import (
            null_bringtofront_heal_hint,
        )

        err = (
            "TypeError: Cannot read properties of null (reading 'bringToFront')\n"
            "PAGE_COUNT: 2\n"
            "https://ps.example/#/goods-preview?id=1\n"
        )
        hint = null_bringtofront_heal_hint(err)
        self.assertIn("page_not_found", hint)
        self.assertIn("bringPageByUrl", hint)

    def test_unrelated_error_no_hint(self):
        from orchestrator_integration.builtin_tools.persistent_playwright import (
            null_bringtofront_heal_hint,
        )

        self.assertEqual(null_bringtofront_heal_hint("locator.click: Timeout"), "")
