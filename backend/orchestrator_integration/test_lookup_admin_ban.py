"""查前台地址：禁止后台空转；允许含 url_key 的前台单次核验。"""

from __future__ import annotations

from django.test import SimpleTestCase


class LookupAdminBanTests(SimpleTestCase):
    def _goal(self) -> str:
        return (
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple 这是mc站点的urlkey 给我对应 "
            "mc-test-svg-cut-1110.local.bomiv.com 这个分支的这个商品的前站地址"
        )

    def test_propose_candidate_from_branch(self):
        from orchestrator_integration.goal_artifacts import (
            propose_storefront_candidate,
        )

        url = propose_storefront_candidate(self._goal(), {"goal": self._goal()})
        self.assertIn("-web.local.bomiv.com/", url)
        self.assertIn("Personalized-Oil-Painting", url)
        self.assertNotIn("_site_admin", url)

    def test_preflight_blocks_admin_goto(self):
        from orchestrator_integration.execution_loop_control import (
            preflight_stage_capabilities,
        )

        class T:
            pk = 1
            goal = self._goal()
            current_stage = "check_executable"
            auth_scope = {"readonly_verify": True, "deny_actions": ["login", "add_to_cart"]}
            facts = {"goal": self._goal(), "readonly_verify": True}

        out = preflight_stage_capabilities(
            T(),
            stage_id="check_executable",
            skill_name="playwright-skill",
            command=(
                "await page.goto('https://mc-test-svg-cut-1110.local.bomiv.com/"
                "_site_admin666abcd/goods/goods.php')"
            ),
        )
        self.assertFalse(out.get("ok"), out)
        self.assertEqual(out.get("blocker_code"), "lookup_admin_explore_forbidden")
        self.assertIn("-web.local.bomiv.com/", str(out.get("recovery") or ""))

    def test_preflight_allows_justified_storefront(self):
        from orchestrator_integration.execution_loop_control import (
            preflight_stage_capabilities,
        )

        key = (
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple"
        )
        class T:
            pk = 2
            goal = self._goal()
            current_stage = "check_executable"
            auth_scope = {"readonly_verify": True, "allow_actions": ["navigate"]}
            facts = {"goal": self._goal(), "readonly_verify": True}

        out = preflight_stage_capabilities(
            T(),
            stage_id="check_executable",
            skill_name="playwright-skill",
            command=(
                f"await page.goto('https://getnamenecklace-test-svg-cut-1110-web"
                f".local.bomiv.com/{key}'); console.log('FINAL_URL:', page.url());"
            ),
        )
        self.assertTrue(out.get("ok"), out)

    def test_preflight_blocks_multi_host_enumeration(self):
        from orchestrator_integration.execution_loop_control import (
            preflight_stage_capabilities,
        )

        class T:
            pk = 3
            goal = self._goal()
            current_stage = "check_executable"
            auth_scope = {"readonly_verify": True, "allow_actions": ["navigate"]}
            facts = {"goal": self._goal(), "readonly_verify": True}

        cmd = (
            "for (const s of ['a','b','c']) {"
            " await page.goto('https://'+s+'-test-svg-cut-1110-web.local.bomiv.com/x');"
            "}"
        )
        out = preflight_stage_capabilities(
            T(),
            stage_id="check_executable",
            skill_name="playwright-skill",
            command=cmd,
        )
        self.assertFalse(out.get("ok"), out)
        self.assertEqual(out.get("blocker_code"), "lookup_mapping_required")
