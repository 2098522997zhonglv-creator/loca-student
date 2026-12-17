"""预览断言收口：中途 404/不存在不得否决终验；标签丢失降级；Callie-Us 站点名不误拒。"""
from django.test import SimpleTestCase


class PreviewAssertCloseTests(SimpleTestCase):
    def test_midrun_not_found_does_not_fail_after_assertions_passed(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        tool_results = [
            "业务拒绝，不得记为成功；error=GET https://x/dpi/system/sites/20001 "
            'http=404 Not Found；retryable=no\n'
            '{"browser_observation":{"responses":[{"body":"站点不存在"}]}}',
            "SCRIPT_AUDIT skill=playwright-skill tool_call_success=True "
            "business_check_passed=True business_check_reason=assertions_passed "
            "business_check_status=passed\n"
            'ASSERTIONS [{"name":"preview_product_id","expected":"264302",'
            '"actual":"264302","passed":true}]',
        ]
        verdict = evaluate_post_condition(
            post_condition="preview multilang",
            tool_results=tool_results,
            playbook_id="task_orchestrator",
            facts={"business_check_status": "passed"},
        )
        self.assertTrue(
            verdict.get("ok"),
            msg=f"reasons={verdict.get('reasons')}",
        )
        self.assertFalse(
            any("业务拒绝" in str(r) for r in (verdict.get("reasons") or []))
        )

    def test_real_balance_reject_still_fails_without_passed_assertions(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        verdict = evaluate_post_condition(
            post_condition="cart",
            tool_results=["余额不足，无法加购"],
            playbook_id="browser_act",
            facts={"business_check_status": "pending"},
        )
        self.assertFalse(verdict.get("ok"))
        self.assertTrue(
            any("业务拒绝" in str(r) for r in (verdict.get("reasons") or []))
        )

    def test_callie_us_site_name_not_refused_under_assert_preview(self):
        from orchestrator_integration.preview_entry import (
            absorb_navigation_facts,
            navigation_refusal,
        )

        facts = absorb_navigation_facts(
            {},
            "await page.click('预览')",
            "https://ps.example/public/custom/aggre/index.html"
            "#/goods-preview?id=264302&pageType=std_goods",
            stage="run_or_browser",
        )
        self.assertEqual(facts["forced_next_action"]["action"], "assert_on_preview")
        site_probe = """
        // 只读：站点列表首条完整字段，并列出 Callie-Us / callie_us 那条
        const ks = context.pages().find(p => /local\\.bomiv\\.com/.test(p.url())) || page;
        await ks.bringToFront();
        const out = await ks.evaluate(async () => {
          const us = items.find(s => s.key === 'callie_us' || /Callie-Us/i.test(s.name || ''));
          return us;
        });
        """
        self.assertEqual(navigation_refusal(facts, site_probe), "")
        still_block = navigation_refusal(
            facts,
            "await page.goto('https://callie-us-test.example/wangXIang2020.php/panelboard')",
        )
        self.assertIn("goods-preview", still_block)

    def test_page_session_lost_downgrades_assert_to_row_click(self):
        from orchestrator_integration.preview_entry import (
            absorb_navigation_facts,
            navigation_refusal,
        )

        facts = absorb_navigation_facts(
            {},
            "await page.click('预览')",
            "https://ps.example/#/goods-preview?id=264302&pageType=std_goods",
            stage="run_or_browser",
        )
        self.assertEqual(facts["forced_next_action"]["action"], "assert_on_preview")
        lost = absorb_navigation_facts(
            facts,
            "await pv.bringToFront(); await pv.evaluate(() => 1)",
            "page_session_lost: 持久会话仅剩 about:blank，业务页已关闭。"
            "open_tabs=about:blank\nPAGE_COUNT: 1\nabout:blank\n"
            "page_not_found: 预览页已打开（https://ps.example/#/goods-preview?id=264302）"
            "。下一脚本必须在该 goods-preview 标签断言",
            stage="run_or_browser",
        )
        self.assertEqual(lost["forced_next_action"]["action"], "click_row_preview")
        self.assertEqual(
            (lost.get("navigation_guess_blocked") or {}).get("reason"),
            "preview_tab_lost",
        )
        # 允许补登与点行预览
        self.assertEqual(
            navigation_refusal(
                lost,
                "await helpers.loginAdminViaUC(page, 'https://admin.example/#/site', 'u', 'p')",
            ),
            "",
        )
        self.assertEqual(
            navigation_refusal(
                lost,
                'await helpers.openGoodsRow(page, {tab: "常规品", keyword: "264302", button: "预览"})',
            ),
            "",
        )

    def test_bringtofront_null_without_live_preview_downgrades(self):
        from orchestrator_integration.preview_entry import absorb_navigation_facts

        facts = {
            "preview_entry": {
                "product_id": "264302",
                "url": "https://ps.example/#/goods-preview?id=264302",
            },
            "forced_next_action": {
                "action": "assert_on_preview",
                "product_id": "264302",
                "message": "预览页已打开",
            },
        }
        out = absorb_navigation_facts(
            facts,
            "await pv.bringToFront()",
            "page_not_found: bringToFront 目标页为 null/undefined。"
            "open_tabs=https://admin.example/#/login | https://ks.example/\n"
            "下一脚本用 bringPageByUrl(/goods-preview/)",
            stage="run_or_browser",
        )
        self.assertEqual(out["forced_next_action"]["action"], "click_row_preview")
        self.assertEqual(out["forced_next_action"].get("product_id"), "264302")
