"""预览入口、断言和超时结果的口径。"""
from django.test import SimpleTestCase


class PreviewEntryTests(SimpleTestCase):
    def test_failed_goto_is_refused_until_row_preview(self):
        from orchestrator_integration.preview_entry import (
            absorb_navigation_facts,
            forced_preview_next_notice,
            navigation_refusal,
        )

        facts = absorb_navigation_facts(
            {},
            "await page.goto('https://other.example/goods')",
            "404 Not Found",
            stage="run_or_browser",
        )
        self.assertEqual(facts["navigation_guess_blocked"]["reason"], "entry_not_found")
        self.assertTrue(facts["navigation_guess_blocked"]["url_guess_forbidden"])
        self.assertTrue(facts["navigation_guess_blocked"]["task_retryable"])
        self.assertEqual(facts["forced_next_action"]["action"], "click_row_preview")
        self.assertIn("必须点商品行", forced_preview_next_notice(facts))
        refusal = navigation_refusal(
            facts,
            "await page.goto('https://guess.example/product/1')",
        )
        self.assertIn("url_guess_forbidden=yes", refusal)
        self.assertIn("task_retryable=yes", refusal)
        self.assertIn("预览", refusal)
        listed = navigation_refusal(
            facts,
            "await page.goto('https://admin.example/public/admin/index.html#/goods-list')",
        )
        self.assertEqual(listed, "")
        row_ok = navigation_refusal(
            facts,
            'await helpers.openGoodsRow(page, {tab: "常规品", keyword: "1", button: "预览"})',
        )
        self.assertEqual(row_ok, "")

    def test_storefront_guess_goto_is_refused_proactively(self):
        from orchestrator_integration.preview_entry import navigation_refusal

        refusal = navigation_refusal(
            {},
            "await page.goto('https://nf-custom-test-product-produce-1112.example/goods')",
        )
        self.assertTrue(refusal)
        self.assertTrue(
            "url_guess_forbidden=yes" in refusal or "unverified_order_host" in refusal
        )
        callie = navigation_refusal(
            {},
            "await page.goto('https://callie-us-test-product-produce-1112-web.a.callie.cc/')",
        )
        self.assertIn("url_guess_forbidden=yes", callie)

    def test_page_request_get_is_refused_when_forced(self):
        from orchestrator_integration.preview_entry import (
            absorb_navigation_facts,
            navigation_refusal,
        )

        facts = absorb_navigation_facts(
            {},
            "await page.goto('https://nf-custom-test-product-produce-1112.example/')",
            "502 Bad Gateway",
            stage="run_or_browser",
        )
        req = navigation_refusal(
            facts,
            "await page.request.get('https://nf-custom-test-product-produce-1112-ks-web.example/dpi/system/user/auth/url')",
        )
        self.assertIn("page.request.get", req)
        self.assertIn("url_guess_forbidden=yes", req)
        explore = navigation_refusal(
            facts,
            "const PRODUCT_LINKS=[]; await page.goto('https://callie-us-test-product-produce-1112-web.a.callie.cc/')",
        )
        self.assertIn("url_guess_forbidden=yes", explore)
        login_ok = navigation_refusal(
            facts,
            "await helpers.loginWithPassword(page, {loginUrl: 'https://admin.example/login', username: 'u', password: 'p'})",
        )
        self.assertEqual(login_ok, "")

    def test_resume_keeps_forced_preview_in_hint(self):
        from orchestrator_integration.preview_entry import (
            absorb_navigation_facts,
            apply_forced_preview_on_resume,
        )

        facts = absorb_navigation_facts(
            {},
            "await page.goto('https://callie-us-test-product-produce-1112-web.a.callie.cc/')",
            "404 Not Found",
            stage="run_or_browser",
        )
        facts["resume_plan"] = {"hint": "已清除无进展粘滞；先补登。"}
        out = apply_forced_preview_on_resume(facts)
        self.assertEqual(out["forced_next_action"]["action"], "click_row_preview")
        self.assertIn("必须点商品行", out["resume_plan"]["hint"])
        self.assertTrue(out["resume_plan"]["url_guess_forbidden"])
        self.assertEqual(
            out["navigation_guess_blocked"]["reason"], "entry_not_found"
        )

    def test_403_and_502_mark_entry_failed(self):
        from orchestrator_integration.preview_entry import (
            absorb_navigation_facts,
            navigation_notice,
        )

        for status_text in ("HTTP 403 Forbidden", "502 Bad Gateway"):
            facts = absorb_navigation_facts(
                {},
                "await page.goto('https://store.example/product/1')",
                status_text,
                stage="run_or_browser",
            )
            self.assertEqual(
                facts["forced_next_action"]["action"],
                "click_row_preview",
                status_text,
            )
            note = navigation_notice(status_text, facts=facts)
            self.assertIn("url_guess_forbidden=yes", note)
            self.assertIn("task_retryable=yes", note)
            self.assertIn("下一调用必须", note)
            self.assertNotIn("入口失败且 retryable=no", note)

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
        self.assertEqual(facts["forced_next_action"]["action"], "assert_on_preview")
        same = navigation_refusal(
            facts,
            "await page.goto('https://admin.example/public/admin/index.html#/goods-preview?id=264370&pageType=std_goods')",
        )
        self.assertEqual(same, "")
        # 同域根路径 / public/admin 属于已知入口主机，不得当猜前台
        same_root = navigation_refusal(
            facts,
            "await page.goto('https://admin.example/', { waitUntil: 'domcontentloaded' })",
        )
        self.assertEqual(same_root, "")
        same_admin = navigation_refusal(
            facts,
            "await page.goto('https://admin.example/public/admin/index.html#/goods-list')",
        )
        self.assertEqual(same_admin, "")
        other = navigation_refusal(
            facts,
            "await page.goto('https://store.example/product/264370')",
        )
        self.assertIn("264370", other)
        self.assertIn("goods-preview", other)

    def test_same_host_root_allowed_on_ps_callie_preview(self):
        """日志复现：ps-local-test…callie.cc 已有预览入口时，同域根 goto 不得被拒。"""
        from orchestrator_integration.preview_entry import (
            absorb_navigation_facts,
            navigation_refusal,
        )

        facts = absorb_navigation_facts(
            {},
            "await helpers.openGoodsRow(page, {tab:'常规品', keyword:'264503', button:'预览'})",
            "https://ps-local-test-product-produce-1112.a.callie.cc/public/custom/aggre/index.html"
            "#/goods-preview?id=264503&pageType=goods",
            stage="run_or_browser",
        )
        self.assertEqual(facts["preview_entry"]["product_id"], "264503")
        cmd = (
            "// 只读：从已验证域名根路径核对后台入口（不臆造新域名）\n"
            "const resp = await page.goto("
            "'https://ps-local-test-product-produce-1112.a.callie.cc/', "
            "{ waitUntil:'domcontentloaded', timeout:25000 });"
        )
        self.assertEqual(navigation_refusal(facts, cmd), "")
        # 纯预览断言仍不能改去无关前台首页
        foreign = navigation_refusal(
            facts,
            "await page.goto('https://callie-us-test-product-produce-1112-web.a.callie.cc/')",
        )
        self.assertTrue(foreign)
        self.assertTrue("预览" in foreign or "goods-preview" in foreign)
        console = navigation_refusal(
            facts,
            "const site = context.pages().find(p => p.url().includes('callie-us-test')); await site.bringToFront();",
        )
        self.assertTrue(console)
        self.assertTrue("预览" in console or "goods-preview" in console)

    def test_assert_preview_allows_goods_list_and_admin_api_fetch(self):
        """预览已开时，goods-list 多语言 + evaluate(fetch nf-custom API) 不得被 page_not_found 误拒。"""
        from orchestrator_integration.preview_entry import (
            absorb_navigation_facts,
            navigation_refusal,
            remember_check_status,
        )

        facts = absorb_navigation_facts(
            {},
            "await page.click('预览')",
            "https://ps.example/public/custom/aggre/index.html#/goods-preview?id=264373&pageType=std_goods",
            stage="query_cases",
        )
        self.assertEqual(facts["forced_next_action"]["action"], "assert_on_preview")
        list_api = """
        for (const pg of ctx.pages()) { if (/goods-list/.test(pg.url())) list = pg; }
        await list.bringToFront();
        const api = await list.evaluate(async () => {
          const r = await fetch('https://nf-custom-test-product-produce-1112-ks-web.local.bomiv.com/dpi/product_std/translateList?id=264373&site_id=1', { credentials: 'include' });
          return r.status;
        });
        const dlg = list.locator('.el-overlay .el-dialog:visible').filter({ hasText: '多语言翻译' }).last();
        """
        self.assertEqual(navigation_refusal(facts, list_api), "")
        still_block_console = navigation_refusal(
            facts,
            "await page.goto('https://callie-us-test.example/wangXIang2020.php/panelboard')",
        )
        self.assertTrue(still_block_console)
        cleared = remember_check_status(
            facts,
            tool_status="succeeded",
            business_passed=True,
            assertions=[
                {
                    "name": "preview_product_id",
                    "expected": "264373",
                    "actual": "264373",
                    "passed": True,
                }
            ],
            stage="query_cases",
        )
        self.assertNotIn("forced_next_action", cleared)

    def test_later_assertions_passed_clears_sticky_assertion_failed(self):
        """同轮后续 SCRIPT_AUDIT assertions_passed 须清掉早先 assertion_failed 粘滞。"""
        from orchestrator_integration.preview_entry import remember_check_status

        sticky = {
            "business_check_status": "failed",
            "halt_agent_loop": True,
            "halt_agent_loop_reason": "assertion_failed",
            "unique_blocker": {
                "blocker_code": "assertion_failed",
                "wait_kind": "assertion_failed",
                "assertions": [
                    {
                        "name": "preview_attr_groups_rendered",
                        "expected": ">0",
                        "actual": 0,
                        "passed": False,
                    }
                ],
            },
        }
        cleared = remember_check_status(
            sticky,
            tool_status="succeeded",
            business_passed=True,
            assertions=[
                {
                    "name": "preview_row_product_id",
                    "expected": "264252",
                    "actual": "264252",
                    "passed": True,
                },
                {
                    "name": "attr_group_labels_rendered",
                    "expected": ">0",
                    "actual": 2,
                    "passed": True,
                },
            ],
            stage="run_or_browser",
        )
        self.assertEqual(cleared.get("business_check_status"), "passed")
        self.assertNotIn("unique_blocker", cleared)
        self.assertFalse(cleared.get("halt_agent_loop"))
        self.assertNotIn("halt_agent_loop_reason", cleared)

    def test_later_assertions_passed_clears_sticky_missing_evidence(self):
        from orchestrator_integration.preview_entry import remember_check_status

        sticky = {
            "business_check_status": "pending",
            "halt_agent_loop": True,
            "halt_agent_loop_reason": "missing_evidence",
            "unique_blocker": {
                "blocker_code": "missing_evidence",
                "wait_kind": "missing_evidence",
            },
        }
        cleared = remember_check_status(
            sticky,
            tool_status="succeeded",
            business_passed=True,
            assertions=[
                {
                    "name": "lang_switch_de_applied",
                    "expected": "德语",
                    "actual": "德语",
                    "passed": True,
                }
            ],
            stage="run_or_browser",
        )
        self.assertEqual(cleared.get("business_check_status"), "passed")
        self.assertNotIn("unique_blocker", cleared)
        self.assertFalse(cleared.get("halt_agent_loop"))

    def test_page_count_preview_clears_missing_evidence_halt(self):
        from orchestrator_integration.preview_entry import absorb_navigation_facts

        facts = absorb_navigation_facts(
            {
                "unique_blocker": {"blocker_code": "missing_evidence"},
                "halt_agent_loop": True,
                "halt_agent_loop_reason": "missing_evidence",
                "captcha_wait": {"page_url": "https://callie-us.example/login"},
            },
            "await page.click('预览')",
            "PAGE_COUNT: 3\n"
            "https://ps.example/public/admin/index.html#/goods-list\n"
            "https://ps.example/public/custom/aggre/index.html#/goods-preview?id=264370&pageType=std_goods\n"
            "https://callie-us-test.example/wangXIang2020.php/panelboard?ref=addtabs\n"
            'PRE: {"hasForm":false}',
            stage="run_or_browser",
        )
        self.assertEqual(facts["preview_entry"]["product_id"], "264370")
        self.assertEqual(facts["forced_next_action"]["action"], "assert_on_preview")
        self.assertFalse(facts.get("halt_agent_loop"))
        self.assertNotIn("unique_blocker", facts)
        self.assertNotIn("captcha_wait", facts)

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
        self.assertEqual(names["preview_product_id"]["source"], "observed")
        self.assertEqual(names["canvas_rendered"]["actual"], 3)
        self.assertTrue(names["canvas_rendered"]["passed"])
        self.assertIsNone(audit["business_check_passed"])
        self.assertEqual(audit["business_check_reason"], "exploring_no_assertion")
        self.assertEqual(audit["business_check_status"], "pending")
        self.assertIn("不能单独判定预览失败", audit["image_probe_note"])
        shot_only = build_browser_execution_audit(
            "await page.screenshot({path: 'preview.png'})",
            "saved preview.png",
            tool_call_success=True,
        )
        self.assertTrue(shot_only["tool_call_success"])
        self.assertFalse(shot_only["business_check_passed"])

    def test_opened_editor_tab_is_kept_as_the_work_page(self):
        from orchestrator_integration.preview_entry import (
            absorb_navigation_facts,
            active_page_notice,
            remember_check_status,
        )
        from orchestrator_integration.execution_evidence import apply_record_to_facts

        output = (
            "NEW_TAB: true\n"
            "FINAL_URL: https://ps.example/public/custom/stdGoods/index.html#/?id=264370\n"
            "TITLE: 常规品编辑\n"
        )
        facts = absorb_navigation_facts({}, "await page.click('定制设置')", output, stage="run_or_browser")
        self.assertEqual(facts["active_page"]["product_id"], "264370")
        self.assertIn("stdGoods", facts["active_page"]["url"])
        self.assertIn("沿用这个标签页", active_page_notice(output))
        pending = remember_check_status(
            {},
            tool_status="succeeded",
            business_passed=False,
            assertions=[],
            stage="run_or_browser",
        )
        self.assertEqual(pending["business_check_status"], "pending")
        self.assertNotEqual(
            (pending.get("recovery_position") or {}).get("reason"),
            "business_check_failed",
        )
        script_error = apply_record_to_facts(
            {},
            {"status": "failed", "assertions": [], "source": "browser"},
            stage_id="run_or_browser",
            step_id="click",
        )
        self.assertNotIn("unique_blocker", script_error)

    def test_execute_head_does_not_refuse_site_admin_goto(self):
        """849cfcf 日志：队首 forced_next 不是预览封锁，站点后台 page.goto 不得改写成点预览。"""
        from orchestrator_integration.preview_entry import navigation_refusal

        hint = (
            "python ui_automation_tools.py --action execute_testcase "
            "--testcase_id 680 --wait_result；同窗口可并行/串行跑 "
            "pending[:5]=[680,679,678,677,615]（须带 --testcase_id，禁止窗外跳号）；"
            "失败则切 playwright helper 流水线。"
        )
        facts = {
            "forced_next_action": {
                "action": "execute_head",
                "command_hint": hint,
            }
        }
        dynamic = (
            "const target = info.href.startsWith('http') ? info.href : "
            "(new URL(info.href, page.url()).href);\n"
            "await page.goto(target, { waitUntil: 'domcontentloaded', timeout: 30000 });"
        )
        self.assertEqual(navigation_refusal(facts, dynamic), "")
        order_facts = dict(facts)
        order_facts["goal"] = "执行常规品多语言回归模块订单相关用例"
        order = navigation_refusal(
            order_facts,
            "await page.goto("
            "'https://callie-us-test-product-produce-1112-web.a.callie.cc/"
            "wangXIang2020.php/order/manage')",
        )
        self.assertEqual(order, "")
        storefront = navigation_refusal(
            {},
            "await page.goto('https://callie-us-test-product-produce-1112-web.a.callie.cc/')",
        )
        self.assertIn("url_guess_forbidden=yes", storefront)
        locked = navigation_refusal(
            {
                "navigation_guess_blocked": {
                    "reason": "entry_not_found",
                    "url_guess_forbidden": True,
                }
            },
            dynamic,
        )
        self.assertIn("url_guess_forbidden=yes", locked)
        self.assertIn("预览", locked)
