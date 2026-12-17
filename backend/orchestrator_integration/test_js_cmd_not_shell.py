"""playwright 裸 JS 不得落入 Windows cmd；SPA #/checkout 不得误触写确认。"""
from django.test import SimpleTestCase


class PlaywrightRawJsRoutingTests(SimpleTestCase):
    SPA_PROBE = (
        "// 冷启动重建预览页 → 只读探测 SPA hash 路由（cart/checkout/order-confirm）\n"
        "const dir = process.env.SCREENSHOT_DIR;\n"
        "await page.goto('https://example.com/#/goods-preview?id=1');\n"
        "const res = {};\n"
        "for (const r of ['#/cart', '#/checkout', '#/order-confirm']) {\n"
        "  await page.goto(base + r);\n"
        "  res[r] = await page.evaluate(() => document.body.innerText.slice(0, 100));\n"
        "}\n"
        "console.log('SPA_ROUTES', JSON.stringify(res));\n"
    )

    def test_spa_hash_checkout_not_mutating(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            is_mutating_skill_command,
        )

        self.assertFalse(
            is_mutating_skill_command(self.SPA_PROBE, "playwright-skill"),
            "SPA 路由探测含 #/checkout 不得弹写确认",
        )
        self.assertFalse(
            is_mutating_skill_command(
                "await page.goto(base + '#/checkout');",
                "playwright-skill",
            )
        )
        self.assertFalse(
            is_mutating_skill_command(
                "await page.click('#checkout');",
                "playwright-skill",
            )
        )

    def test_real_checkout_action_still_mutating(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            is_mutating_skill_command,
        )

        self.assertTrue(
            is_mutating_skill_command(
                "await placeOrder();",
                "playwright-skill",
            )
        )
        self.assertTrue(
            is_mutating_skill_command(
                "checkout({cartId: 1})",
                "playwright-skill",
            )
        )
        self.assertTrue(
            is_mutating_skill_command(
                "action: checkout",
                "playwright-skill",
            )
        )

    def test_looks_like_playwright_raw_js(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            looks_like_playwright_raw_js,
        )

        self.assertTrue(looks_like_playwright_raw_js(self.SPA_PROBE))
        self.assertTrue(looks_like_playwright_raw_js("await page.goto('x')"))
        self.assertTrue(looks_like_playwright_raw_js("const x = 1;"))
        self.assertFalse(looks_like_playwright_raw_js("python loca_stude_tools.py --action get"))
        self.assertFalse(looks_like_playwright_raw_js("node run.js --help"))

    def test_ensure_playwright_session_id_autofills_raw_js(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            ensure_playwright_session_id,
        )

        sid = ensure_playwright_session_id(
            None,
            skill_name="playwright-skill",
            command=self.SPA_PROBE,
            chat_session_id="chat-abc",
            user_id=2,
        )
        self.assertTrue(sid)
        self.assertIn("task-", sid)

        kept = ensure_playwright_session_id(
            "keep-me",
            skill_name="playwright-skill",
            command=self.SPA_PROBE,
        )
        self.assertEqual(kept, "keep-me")

        none_sid = ensure_playwright_session_id(
            None,
            skill_name="loca-stude",
            command=self.SPA_PROBE,
        )
        self.assertIsNone(none_sid)

    def test_normalize_pending_preserves_session_id(self):
        from orchestrator_integration.write_confirmation import (
            normalize_pending_commands,
        )

        single = normalize_pending_commands(
            {
                "skill_name": "playwright-skill",
                "command": self.SPA_PROBE,
                "session_id": "task-99",
            }
        )
        self.assertEqual(len(single), 1)
        self.assertEqual(single[0]["session_id"], "task-99")

        batch = normalize_pending_commands(
            {
                "commands": [
                    {
                        "skill_name": "playwright-skill",
                        "command": self.SPA_PROBE,
                        "session_id": "task-batch",
                    }
                ]
            }
        )
        self.assertEqual(batch[0]["session_id"], "task-batch")

    def test_needs_confirmation_payload_stores_session_id(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            _needs_write_confirmation_payload,
        )
        from orchestrator_integration.write_confirmation import (
            normalize_pending_commands,
            take_stashed_pending,
        )

        raw = _needs_write_confirmation_payload(
            skill_name="playwright-skill",
            command="checkout({id:1})",
            session_id="task-confirm-1",
        )
        import json

        payload = json.loads(raw)
        ref = payload.get("pending_ref")
        self.assertTrue(ref)
        pending = take_stashed_pending(ref)
        self.assertIsNotNone(pending)
        cmds = normalize_pending_commands(pending)
        self.assertEqual(cmds[0].get("session_id"), "task-confirm-1")
