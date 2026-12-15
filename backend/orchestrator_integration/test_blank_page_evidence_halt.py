"""续跑 about:blank / missing_evidence 误停 / 元素入库跳过。"""
from django.test import SimpleTestCase


class BlankPageSessionHealHintTests(SimpleTestCase):
    def test_login_and_goto_count_as_bootstrap(self):
        from orchestrator_integration.builtin_tools.persistent_playwright import (
            code_bootstraps_from_blank,
        )

        self.assertTrue(
            code_bootstraps_from_blank(
                "const r = await helpers.loginAdminViaUC(page, adminUrl, 't', 't');"
            )
        )
        self.assertTrue(
            code_bootstraps_from_blank(
                "await page.goto(adminUrl, { waitUntil: 'domcontentloaded' });"
            )
        )
        self.assertFalse(
            code_bootstraps_from_blank(
                "const q = await page.evaluate(() => document.querySelector('input'));"
            )
        )

    def test_page_session_lost_hint(self):
        from orchestrator_integration.builtin_tools.persistent_playwright import (
            blank_page_session_heal_hint,
        )

        out = (
            "page_session_lost: 持久会话仅剩 about:blank\n"
            "PAGE_COUNT: 1\n"
            "about:blank\n"
        )
        hint = blank_page_session_heal_hint(out)
        self.assertIn("page_session_lost", hint)
        self.assertIn("page.goto", hint)

    def test_illegal_invocation_on_evaluate(self):
        from orchestrator_integration.builtin_tools.persistent_playwright import (
            blank_page_session_heal_hint,
        )

        out = (
            "page.evaluate: TypeError: Illegal invocation\n"
            "    at eval (eval at evaluate (:290:30), <anonymous>:4:10)\n"
        )
        hint = blank_page_session_heal_hint(out)
        self.assertIn("Illegal invocation", hint)
        self.assertIn("about:blank", hint)

    def test_unrelated_no_hint(self):
        from orchestrator_integration.builtin_tools.persistent_playwright import (
            blank_page_session_heal_hint,
        )

        self.assertEqual(blank_page_session_heal_hint("locator.click: Timeout"), "")


class SkipAstreamHaltTests(SimpleTestCase):
    def test_missing_evidence_always_skips(self):
        from orchestrator_integration.preview_entry import should_skip_astream_halt

        self.assertTrue(
            should_skip_astream_halt(
                halt_flag=True,
                halt_reason="missing_evidence",
                blocker_code="missing_evidence",
                facts={},
            )
        )

    def test_evidence_gate_failed_skips(self):
        from orchestrator_integration.preview_entry import should_skip_astream_halt

        self.assertTrue(
            should_skip_astream_halt(
                halt_flag=True,
                halt_reason="evidence_gate_failed",
                blocker_code="",
                facts={},
            )
        )

    def test_degraded_draft_needs_preview(self):
        from orchestrator_integration.preview_entry import should_skip_astream_halt

        self.assertFalse(
            should_skip_astream_halt(
                halt_flag=True,
                halt_reason="degraded_draft",
                blocker_code="degraded_draft",
                facts={},
            )
        )
        self.assertTrue(
            should_skip_astream_halt(
                halt_flag=True,
                halt_reason="degraded_draft",
                blocker_code="degraded_draft",
                facts={
                    "preview_entry": {
                        "url": "https://ps.example/#/goods-preview?id=1",
                    }
                },
            )
        )

    def test_captcha_does_not_skip(self):
        from orchestrator_integration.preview_entry import should_skip_astream_halt

        self.assertFalse(
            should_skip_astream_halt(
                halt_flag=True,
                halt_reason="waiting_user_captcha",
                blocker_code="waiting_user_captcha",
                facts={},
            )
        )


class AbsorbSkipLoggingTests(SimpleTestCase):
    def test_failed_tool_returns_unchanged(self):
        from orchestrator_integration.ui_element_session import (
            EFFECTIVE_KEY,
            absorb_playwright_executed_elements,
        )

        facts = absorb_playwright_executed_elements(
            {"keep": 1},
            command="await page.locator('#x').click();",
            tool_succeeded=False,
            persist_db=False,
        )
        self.assertEqual(facts.get("keep"), 1)
        self.assertFalse(facts.get(EFFECTIVE_KEY))
        self.assertNotIn("exec_ui_element_absorb", facts)
