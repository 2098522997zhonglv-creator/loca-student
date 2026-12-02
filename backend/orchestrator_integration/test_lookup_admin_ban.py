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

    def test_propose_candidate_rejects_mc_web_invention(self):
        from orchestrator_integration.goal_artifacts import (
            propose_storefront_candidate,
        )

        # 仅有 mc 主机时不得臆造 mc-*-web
        url = propose_storefront_candidate(self._goal(), {"goal": self._goal()})
        self.assertEqual(url, "")

        # 知识库已给出真实销售站 -web 时才拼候选
        facts = {
            "goal": self._goal(),
            "kb_context": (
                "销售站: getnamenecklace-test-svg-cut-1110-web.local.bomiv.com"
            ),
        }
        url2 = propose_storefront_candidate(self._goal(), facts)
        self.assertIn("getnamenecklace-test-svg-cut-1110-web.local.bomiv.com/", url2)
        self.assertIn("Personalized-Oil-Painting", url2)
        self.assertNotIn("_site_admin", url2)
        self.assertNotIn("mc-test-svg-cut-1110-web", url2)

    def test_propose_candidate_rejects_short_test1_web(self):
        from orchestrator_integration.goal_artifacts import (
            merge_kb_storefront_into_facts,
            propose_storefront_candidate,
        )

        self.assertEqual(
            propose_storefront_candidate(
                self._goal(),
                {
                    "goal": self._goal(),
                    "kb_context": "只有 test1-web.local.bomiv.com",
                },
            ),
            "",
        )
        facts = {
            "goal": self._goal(),
            "kb_context": (
                "杂项 test1-web.local.bomiv.com 以及 "
                "foreverygift-test-svg-cut-1110-web.local.bomiv.com"
            ),
        }
        url = propose_storefront_candidate(self._goal(), facts)
        self.assertIn("foreverygift-test-svg-cut-1110-web.local.bomiv.com/", url)
        self.assertNotIn("test1-web.local.bomiv.com", url)

        merged = merge_kb_storefront_into_facts(
            {"goal": self._goal()},
            "销售站 foreverygift-test-svg-cut-1110-web.local.bomiv.com 可用",
        )
        hosts = (merged.get("discovery_evidence") or {}).get(
            "storefront_web_hosts"
        ) or []
        self.assertIn(
            "foreverygift-test-svg-cut-1110-web.local.bomiv.com", hosts
        )
        proposed = str(merged.get("proposed_storefront_url") or "")
        self.assertIn("foreverygift-test-svg-cut-1110-web", proposed)
        self.assertIn("Personalized-Oil-Painting", proposed)

        from orchestrator_integration.execution_loop_control import (
            evidence_progress_signature,
        )

        sig1 = evidence_progress_signature({"goal": self._goal()})
        sig2 = evidence_progress_signature(merged)
        self.assertNotEqual(sig1, sig2)

    def test_reject_https_as_site_and_underscore_host_enum(self):
        from orchestrator_integration.execution_loop_control import (
            preflight_stage_capabilities,
        )
        from orchestrator_integration.goal_artifacts import (
            command_enumerates_storefronts,
            is_plausible_sales_web_host,
            propose_storefront_candidate,
        )

        self.assertFalse(
            is_plausible_sales_web_host(
                "https-test-svg-cut-1110-web.local.bomiv.com",
                "test-svg-cut-1110",
            )
        )
        bad_facts = {
            "goal": self._goal(),
            "discovery_evidence": {
                "storefront_web_hosts": [
                    "https-test-svg-cut-1110-web.local.bomiv.com",
                    "foreverygift-test-svg-cut-1110-web.local.bomiv.com",
                ]
            },
            "kb_context": "销售站: https WEB_SIGN=https",
        }
        cand = propose_storefront_candidate(self._goal(), bad_facts)
        self.assertIn("foreverygift-test-svg-cut-1110-web", cand)
        self.assertNotIn("https-test-svg-cut", cand)

        cmd_us = (
            "const hosts = [\n"
            "  'foreverygift-test_svg_cut_1110-web.local.bomiv.com',\n"
            "  'doldols-test_svg_cut_1110-web.local.bomiv.com'\n"
            "];\n"
            "for (const h of hosts) {\n"
            "  await page.goto('https://' + h + '/' + key);\n"
            "}\n"
        )
        info = command_enumerates_storefronts(cmd_us, goal=self._goal())
        self.assertTrue(info.get("enumerating"), info)
        self.assertGreaterEqual(int(info.get("host_count") or 0), 2)

        class T:
            pk = 9
            goal = self._goal()
            current_stage = "verify_deliver"
            auth_scope = {"readonly_verify": True, "allow_actions": ["navigate"]}
            facts = {"goal": self._goal(), "readonly_verify": True}

        out = preflight_stage_capabilities(
            T(),
            stage_id="verify_deliver",
            skill_name="playwright-skill",
            command=cmd_us,
        )
        self.assertFalse(out.get("ok"), out)
        self.assertEqual(out.get("blocker_code"), "lookup_mapping_required")

    def test_block_hop_to_other_storefront_after_candidate(self):
        from orchestrator_integration.execution_loop_control import (
            preflight_stage_capabilities,
        )

        key = (
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple"
        )
        cand = (
            f"https://foreverygift-test-svg-cut-1110-web.local.bomiv.com/{key}"
        )
        cmd = (
            f"const KEY = '{key}';\n"
            "const URL = 'https://doldols-test-svg-cut-1110-web.local.bomiv.com/' + KEY;\n"
            "await page.goto(URL);\n"
        )

        class T:
            pk = 10
            goal = self._goal()
            current_stage = "verify_deliver"
            auth_scope = {"readonly_verify": True, "allow_actions": ["navigate"]}
            facts = {
                "goal": self._goal(),
                "readonly_verify": True,
                "discovery_evidence": {
                    "storefront_web_hosts": [
                        "foreverygift-test-svg-cut-1110-web.local.bomiv.com"
                    ],
                    "proposed_storefront_url": cand,
                },
                "proposed_storefront_url": cand,
            }

        out = preflight_stage_capabilities(
            T(),
            stage_id="verify_deliver",
            skill_name="playwright-skill",
            command=cmd,
        )
        self.assertFalse(out.get("ok"), out)
        self.assertEqual(out.get("blocker_code"), "lookup_mapping_required")
        self.assertIn("foreverygift-test-svg-cut-1110-web", str(out.get("recovery")))

    def test_concat_key_goto_is_justified(self):
        from orchestrator_integration.goal_artifacts import (
            command_has_justified_storefront_goto,
        )

        key = (
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple"
        )
        cmd = (
            f"const key='{key}';\n"
            "const url='https://foreverygift-test-svg-cut-1110-web.local.bomiv.com/'+key;\n"
            "await page.goto(url,{waitUntil:'domcontentloaded'});\n"
            "console.log('FINAL_URL:', page.url());"
        )
        self.assertTrue(
            command_has_justified_storefront_goto(
                cmd, goal=self._goal(), facts={"goal": self._goal()}
            )
        )

    def test_preflight_allows_concat_storefront_goto(self):
        from orchestrator_integration.execution_loop_control import (
            preflight_stage_capabilities,
        )

        key = (
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple"
        )

        class T:
            pk = 4
            goal = self._goal()
            current_stage = "check_executable"
            auth_scope = {"readonly_verify": True, "allow_actions": ["navigate"]}
            facts = {"goal": self._goal(), "readonly_verify": True}

        cmd = (
            f"const key='{key}';\n"
            "const url='https://foreverygift-test-svg-cut-1110-web.local.bomiv.com/'+key;\n"
            "let resp; try{ resp=await page.goto(url,{waitUntil:'domcontentloaded'}); }"
            "catch(e){ console.log(e); }\n"
            "console.log('FINAL_URL:', page.url());"
        )
        out = preflight_stage_capabilities(
            T(),
            stage_id="check_executable",
            skill_name="playwright-skill",
            command=cmd,
        )
        self.assertTrue(out.get("ok"), out)

    def test_count_enumerated_hosts_from_array_literal(self):
        from orchestrator_integration.goal_artifacts import count_enumerated_hosts

        cmd = (
            "const keys=['foreverygift-test-svg-cut-1110-web.local.bomiv.com',"
            "'doldols-test-svg-cut-1110-web.local.bomiv.com',"
            "'bycute-test-svg-cut-1110-web.local.bomiv.com'];"
            "for (const h of keys) { await page.goto('https://'+h+'/'); }"
        )
        self.assertGreaterEqual(count_enumerated_hosts(cmd), 3)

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

        # 现场真实写法：主机在数组里，goto 用字符串拼接（无完整 https URL）
        cmd = (
            "const keys=['foreverygift-test-svg-cut-1110-web.local.bomiv.com',"
            "'doldols-test-svg-cut-1110-web.local.bomiv.com',"
            "'bycute-test-svg-cut-1110-web.local.bomiv.com'];"
            "for (const h of keys) {"
            " await page.goto('https://'+h+'/',{waitUntil:'domcontentloaded'});"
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

    def test_preflight_blocks_sites_for_loop_and_recovers_first_site(self):
        from orchestrator_integration.execution_loop_control import (
            preflight_stage_capabilities,
        )
        from orchestrator_integration.goal_artifacts import (
            propose_storefront_candidate,
        )

        key = (
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple"
        )
        cmd = (
            f"const key = '{key}';\n"
            "const branch = 'test-svg-cut-1110';\n"
            "const sites = ['foreverygift', 'doldols', 'insgifts', "
            "'getnamenecklace', 'bycute'];\n"
            "for (const s of sites) {\n"
            "  const url = `https://${s}-${branch}-web.local.bomiv.com/${key}`;\n"
            "  await page.goto(url, { waitUntil: 'domcontentloaded' });\n"
            "}\n"
        )

        class T:
            pk = 5
            goal = self._goal()
            current_stage = "check_executable"
            auth_scope = {"readonly_verify": True, "allow_actions": ["navigate"]}
            facts = {"goal": self._goal(), "readonly_verify": True}

        out = preflight_stage_capabilities(
            T(),
            stage_id="check_executable",
            skill_name="playwright-skill",
            command=cmd,
        )
        self.assertFalse(out.get("ok"), out)
        self.assertEqual(out.get("blocker_code"), "lookup_mapping_required")
        recovery = str(out.get("recovery") or "")
        self.assertIn("foreverygift-test-svg-cut-1110-web.local.bomiv.com", recovery)
        self.assertNotIn("test1-web", recovery)
        cand = propose_storefront_candidate(
            self._goal(), {"goal": self._goal()}, command=cmd
        )
        self.assertIn("foreverygift-test-svg-cut-1110-web.local.bomiv.com/", cand)

    def test_preflight_allows_single_site_template_goto(self):
        from orchestrator_integration.execution_loop_control import (
            preflight_stage_capabilities,
        )

        key = (
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple"
        )
        cmd = (
            f"const key = '{key}';\n"
            "const branch = 'test-svg-cut-1110';\n"
            "const sites = ['foreverygift'];\n"
            "const s = sites[0];\n"
            "const url = `https://${s}-${branch}-web.local.bomiv.com/${key}`;\n"
            "await page.goto(url, { waitUntil: 'domcontentloaded' });\n"
            "console.log('FINAL_URL:', page.url());\n"
        )

        class T:
            pk = 6
            goal = self._goal()
            current_stage = "check_executable"
            auth_scope = {"readonly_verify": True, "allow_actions": ["navigate"]}
            facts = {"goal": self._goal(), "readonly_verify": True}

        out = preflight_stage_capabilities(
            T(),
            stage_id="check_executable",
            skill_name="playwright-skill",
            command=cmd,
        )
        self.assertTrue(out.get("ok"), out)

    def test_preflight_blocks_multi_url_even_with_url_key(self):
        from orchestrator_integration.execution_loop_control import (
            preflight_stage_capabilities,
        )

        key = (
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple"
        )
        cmd = (
            "const cands = [\n"
            f"  'https://doldols-test-svg-cut-1110-web.local.bomiv.com/{key}',\n"
            f"  'https://foreverygift-test-svg-cut-1110-web.local.bomiv.com/{key}'\n"
            "];\n"
            "for (const u of cands) { await page.goto(u); }\n"
        )

        class T:
            pk = 7
            goal = self._goal()
            current_stage = "verify_deliver"
            auth_scope = {"readonly_verify": True, "allow_actions": ["navigate"]}
            # matched_url_key 已入账时旧逻辑会放行多站枚举，必须仍拦截
            facts = {
                "goal": self._goal(),
                "readonly_verify": True,
                "matched_url_key": key,
            }

        out = preflight_stage_capabilities(
            T(),
            stage_id="verify_deliver",
            skill_name="playwright-skill",
            command=cmd,
        )
        self.assertFalse(out.get("ok"), out)
        # 已有 matched 证据：soft 拒枚举，逼交付，不 unique-block
        self.assertTrue(out.get("soft_reject"), out)
        self.assertFalse(out.get("block"), out)
        self.assertEqual(out.get("blocker_code"), "lookup_deliver_required")
        recovery = str(out.get("recovery") or "")
        self.assertIn("assert_task_postcondition", recovery)
        self.assertIn("-web.local.bomiv.com", recovery)
        self.assertRegex(
            recovery,
            r"(foreverygift|doldols)-test-svg-cut-1110-web",
        )

    def test_preflight_blocks_request_get_site_probe(self):
        from orchestrator_integration.execution_loop_control import (
            preflight_stage_capabilities,
        )

        key = (
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple"
        )
        cmd = (
            f"const key = '{key}';\n"
            "const branch = 'test-svg-cut-1110';\n"
            "const sites = ['foreverygift','doldols','insgifts'];\n"
            "for (const s of sites) {\n"
            "  const host = `https://${s}-${branch}-web.local.bomiv.com`;\n"
            "  await page.request.get(host + '/' + key, { timeout: 15000 });\n"
            "}\n"
        )

        class T:
            pk = 8
            goal = self._goal()
            current_stage = "verify_deliver"
            auth_scope = {"readonly_verify": True, "allow_actions": ["navigate"]}
            facts = {"goal": self._goal(), "readonly_verify": True}

        out = preflight_stage_capabilities(
            T(),
            stage_id="verify_deliver",
            skill_name="playwright-skill",
            command=cmd,
        )
        self.assertFalse(out.get("ok"), out)
        self.assertEqual(out.get("blocker_code"), "lookup_mapping_required")

    def test_preflight_blocks_context_request_get_after_complete(self):
        """产物已 complete 时仍拦截 context.request.get 多主机探测。"""
        from orchestrator_integration.execution_loop_control import (
            preflight_stage_capabilities,
        )
        from orchestrator_integration.goal_artifacts import (
            command_enumerates_storefronts,
        )

        key = (
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple"
        )
        cmd = (
            f"const key = '{key}';\n"
            "const hosts = [\n"
            "  'custom-test-svg-cut-1110-web.local.bomiv.com',\n"
            "  'foreverygift-test-svg-cut-1110-web.local.bomiv.com',\n"
            "  'doldols-test-svg-cut-1110-web.local.bomiv.com',\n"
            "  'getnamenecklace-test-svg-cut-1110-web.local.bomiv.com'\n"
            "];\n"
            "for (const h of hosts) {\n"
            "  await context.request.get('https://' + h + '/', { timeout: 20000 });\n"
            "  await context.request.get('https://' + h + '/' + key, { timeout: 20000 });\n"
            "}\n"
        )
        info = command_enumerates_storefronts(cmd, goal=self._goal())
        self.assertTrue(info.get("enumerating"), info)

        class T:
            pk = 11
            goal = self._goal()
            current_stage = "verify_deliver"
            auth_scope = {"readonly_verify": True, "allow_actions": ["navigate"]}
            facts = {
                "goal": self._goal(),
                "readonly_verify": True,
                # 真实品牌站已入账 → soft 拒枚举并引导交付
                "frontend_url": (
                    f"https://foreverygift-test-svg-cut-1110-web.local.bomiv.com/{key}"
                ),
                "matched_url_key": key,
                "discovery_evidence": {
                    "storefront_web_hosts": [
                        "foreverygift-test-svg-cut-1110-web.local.bomiv.com",
                    ]
                },
            }

        out = preflight_stage_capabilities(
            T(),
            stage_id="verify_deliver",
            skill_name="playwright-skill",
            command=cmd,
        )
        self.assertFalse(out.get("ok"), out)
        self.assertTrue(out.get("soft_reject"), out)
        self.assertFalse(out.get("block"), out)
        self.assertEqual(out.get("blocker_code"), "lookup_deliver_required")
        self.assertIn("assert_task_postcondition", str(out.get("recovery") or ""))
        self.assertIn("foreverygift-test-svg-cut-1110-web", str(out.get("recovery")))

    def test_propose_candidate_prefers_brand_over_custom(self):
        from orchestrator_integration.goal_artifacts import (
            is_plausible_sales_web_host,
            propose_storefront_candidate,
        )

        self.assertFalse(
            is_plausible_sales_web_host(
                "custom-test-svg-cut-1110-web.local.bomiv.com",
                "test-svg-cut-1110",
            )
        )
        facts = {
            "goal": self._goal(),
            "discovery_evidence": {
                "storefront_web_hosts": [
                    "custom-test-svg-cut-1110-web.local.bomiv.com",
                    "foreverygift-test-svg-cut-1110-web.local.bomiv.com",
                    "doldols-test-svg-cut-1110-web.local.bomiv.com",
                ]
            },
            "kb_context": (
                "销售站 custom-test-svg-cut-1110-web.local.bomiv.com "
                "foreverygift-test-svg-cut-1110-web.local.bomiv.com"
            ),
        }
        cand = propose_storefront_candidate(self._goal(), facts)
        self.assertIn("foreverygift-test-svg-cut-1110-web.local.bomiv.com/", cand)
        self.assertNotIn("custom-test-svg-cut", cand)

    def test_preflight_soft_rejects_root_drift_after_frontend(self):
        from orchestrator_integration.execution_loop_control import (
            preflight_stage_capabilities,
        )

        key = (
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple"
        )
        front = (
            f"https://foreverygift-test-svg-cut-1110-web.local.bomiv.com/{key}"
        )

        class T:
            pk = 13
            goal = self._goal()
            current_stage = "verify_deliver"
            auth_scope = {"readonly_verify": True, "allow_actions": ["navigate"]}
            facts = {
                "goal": self._goal(),
                "readonly_verify": True,
                "frontend_url": front,
                "matched_url_key": key,
            }

        out = preflight_stage_capabilities(
            T(),
            stage_id="verify_deliver",
            skill_name="playwright-skill",
            command=(
                "await page.goto('https://foreverygift-test-svg-cut-1110-web"
                ".local.bomiv.com/', { waitUntil: 'domcontentloaded' });"
            ),
        )
        self.assertFalse(out.get("ok"), out)
        self.assertTrue(out.get("soft_reject"), out)
        self.assertFalse(out.get("block"), out)
        self.assertEqual(out.get("blocker_code"), "lookup_deliver_required")
        self.assertIn("assert_task_postcondition", str(out.get("recovery") or ""))
        self.assertIn(
            "foreverygift-test-svg-cut-1110-web",
            str(out.get("candidate_frontend_url") or out.get("recovery") or ""),
        )

    def test_preflight_blocks_custom_web_goto_even_with_url_key(self):
        from orchestrator_integration.execution_loop_control import (
            preflight_stage_capabilities,
        )
        from orchestrator_integration.goal_artifacts import (
            command_has_justified_storefront_goto,
        )

        key = (
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple"
        )
        cmd = (
            f"const KEY = '{key}';\n"
            "const url = 'https://custom-test-svg-cut-1110-web.local.bomiv.com/' + KEY;\n"
            "await page.goto(url, { waitUntil: 'domcontentloaded' });\n"
        )
        self.assertFalse(
            command_has_justified_storefront_goto(
                cmd, goal=self._goal(), facts={"goal": self._goal()}
            )
        )

        class T:
            pk = 12
            goal = self._goal()
            current_stage = "check_executable"
            auth_scope = {"readonly_verify": True, "allow_actions": ["navigate"]}
            facts = {
                "goal": self._goal(),
                "readonly_verify": True,
                "discovery_evidence": {
                    "storefront_web_hosts": [
                        "custom-test-svg-cut-1110-web.local.bomiv.com",
                        "foreverygift-test-svg-cut-1110-web.local.bomiv.com",
                    ]
                },
            }

        out = preflight_stage_capabilities(
            T(),
            stage_id="check_executable",
            skill_name="playwright-skill",
            command=cmd,
        )
        self.assertFalse(out.get("ok"), out)
        self.assertEqual(out.get("blocker_code"), "lookup_mapping_required")
        recovery = str(out.get("recovery") or "")
        self.assertIn("foreverygift-test-svg-cut-1110-web", recovery)
        self.assertNotIn("custom-test-svg-cut-1110-web", recovery)

    def test_shortest_path_bans_admin(self):
        from orchestrator_integration.goal_artifacts import shortest_path_hint_for_goal

        hint = shortest_path_hint_for_goal(self._goal(), {"goal": self._goal()})
        self.assertIn("禁止", hint)
        self.assertIn("_site_admin", hint)
        self.assertNotIn("才在后台用该 url_key", hint)
