"""预览强制步未完成时禁止改用 api-automation / playwright-cli 并误弹写入确认。"""
from __future__ import annotations

from django.test import SimpleTestCase


class PreviewForceSkillLockTests(SimpleTestCase):
    def _forced_facts(self):
        from orchestrator_integration.preview_entry import (
            absorb_navigation_facts,
        )

        return absorb_navigation_facts(
            {},
            "await page.click('预览')",
            "https://ps.example/public/custom/aggre/index.html"
            "#/goods-preview?id=264404&pageType=std_goods",
            stage="run_or_browser",
        )

    def test_refuses_api_automation_and_playwright_cli(self):
        from orchestrator_integration.preview_entry import (
            preview_force_skill_refusal,
        )

        facts = self._forced_facts()
        self.assertEqual(
            facts["forced_next_action"]["action"], "assert_on_preview"
        )
        api = preview_force_skill_refusal(
            facts,
            "api-automation",
            'python api_automation_tools.py --action quick_debug_interface --project_id 1',
        )
        self.assertTrue(api)
        self.assertIn("goods-preview", api)
        self.assertIn("api-automation", api)
        self.assertIn("禁止改用", api)

        cli = preview_force_skill_refusal(
            facts,
            "playwright-cli",
            'playwright-cli -s=fe1112 open "https://callie-us-test.example/"',
        )
        self.assertTrue(cli)
        self.assertIn("playwright-cli", cli)

    def test_playwright_skill_still_allows_assert(self):
        from orchestrator_integration.preview_entry import (
            preview_force_skill_refusal,
        )

        facts = self._forced_facts()
        ok = preview_force_skill_refusal(
            facts,
            "playwright-skill",
            "const p = context.pages().find(x => x.url().includes('goods-preview?id=264404'));"
            " await p.bringToFront(); console.log(JSON.stringify({assertions:[]}));",
        )
        self.assertEqual(ok, "")
        bad = preview_force_skill_refusal(
            facts,
            "playwright-skill",
            "await page.goto('https://callie-us-test-product-produce-1112-web.a.callie.cc/')",
        )
        self.assertTrue(bad)
        self.assertIn("预览", bad)

    def test_login_page_allows_case_read_skills(self):
        from orchestrator_integration.preview_entry import (
            preview_force_skill_refusal,
        )

        facts = self._forced_facts()
        facts["preview_entry"] = {}
        facts["active_page"] = {
            "url": "https://callie-us.example/index/login",
        }
        facts["discovery_evidence"] = {
            "last_page_url": "https://callie-us.example/index/login",
        }
        self.assertEqual(
            preview_force_skill_refusal(
                facts,
                "loca-stude",
                "python loca_stude_tools.py --action get_testcases",
            ),
            "",
        )

    def test_quick_debug_is_not_mutating_write(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            is_mutating_skill_command,
        )

        cmd = (
            "python api_automation_tools.py --action quick_debug_interface "
            '--project_id 1 --payload "{\"name\":\"前台首页探测\"}"'
        )
        self.assertFalse(is_mutating_skill_command(cmd, "api-automation"))

    def test_write_confirm_description_names_skill(self):
        from orchestrator_integration.write_confirmation import (
            build_write_confirm_interrupt,
        )

        payload = build_write_confirm_interrupt(
            session_id="s1",
            thread_id="t1",
            tool_name="execute_skill_script",
            confirmation={
                "status": "needs_confirmation",
                "mode": "confirm",
                "pending": {
                    "skill_name": "api-automation",
                    "command": "python api_automation_tools.py --action add_interface",
                },
            },
        )
        desc = payload["action_requests"][0]["description"]
        self.assertIn("api-automation", desc)
        self.assertIn("不是保存聊天", desc)
