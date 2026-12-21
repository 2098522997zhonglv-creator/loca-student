"""空白后台不报已登录、订单任务放行 order/manage、验证码恢复允许读取地址。"""
from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

from django.test import SimpleTestCase


_HELPERS = (
    Path(__file__).resolve().parents[2]
    / "bundled_skills"
    / "playwright-skill"
    / "lib"
    / "helpers.js"
)

_ORDER_GOAL = "执行“常规品多语言回归”模块订单相关用例"
_ADMIN_ORDER = (
    "await page.goto("
    "'https://callie-us-test-product-produce-1112-web.a.callie.cc/"
    "wangXIang2020.php/order/manage?ref=addtabs')"
)
_PRODUCT_ADMIN = (
    "https://ps-local-test-product-produce-1112.a.callie.cc/public/admin/index.html"
)
_WEB_ADMIN = (
    "https://callie-us-test-product-produce-1112-web.a.callie.cc/"
    "public/admin/index.html#/goods-list"
)


class _CaptchaTask:
    def __init__(self):
        self.facts = {"captcha_wait": {"resume_in_place": True}}

    def save(self, update_fields=None):
        return None


class BlankGoodsListLoginTests(SimpleTestCase):
    def test_blank_goods_list_and_login_jump_are_not_authenticated(self):
        script = r"""
const Module = require('module');
const origLoad = Module._load;
Module._load = function(request, parent, isMain) {
  if (request === 'playwright') return { chromium: {}, firefox: {}, webkit: {} };
  return origLoad.apply(this, arguments);
};
const { loginAdminViaUC } = require(%s);

function makePage(state) {
  const page = {
    url: () => state.url,
    goto: async (url) => {
      state.goto = String(url);
      if (state.afterGoto) state.afterGoto(state);
    },
    waitForFunction: async () => {
      if (state.afterWait) state.afterWait(state);
    },
    waitForURL: async () => {},
    waitForTimeout: async () => {},
    evaluate: async () => ({
      title: state.title,
      htmlLen: state.htmlLen,
      text: state.text,
    }),
    locator: (sel) => ({
      first: () => ({
        count: async () => 0,
        isVisible: async () => false,
        fill: async () => {},
        innerText: async () => state.text,
      }),
      innerText: async () => state.text,
    }),
    getByText: () => ({
      first: () => ({
        count: async () => 0,
        click: async () => {},
      }),
    }),
  };
  return page;
}

(async () => {
  const blank = {
    url: 'https://callie-us-test-product-produce-1112-web.a.callie.cc/public/admin/index.html#/goods-list',
    title: '',
    htmlLen: 39,
    text: '',
  };
  const blankResult = await loginAdminViaUC(makePage(blank), blank.url, 'u', 'p');

  const jump = {
    url: 'https://ps-local-test-product-produce-1112.a.callie.cc/public/admin/index.html',
    title: '',
    htmlLen: 0,
    text: '',
    afterWait(state) {
      state.url = 'https://ps-local-test-product-produce-1112.a.callie.cc/public/admin/index.html#/login';
      state.title = '商品中心';
      state.htmlLen = 16520;
      state.text = '商品中心 前往 [ 用户中心 ] 授权登录';
    },
  };
  const jumpResult = await loginAdminViaUC(
    makePage(jump),
    'https://ps-local-test-product-produce-1112.a.callie.cc/public/admin/index.html',
    'u',
    'p'
  );

  const listed = {
    url: 'https://ps-local-test-product-produce-1112.a.callie.cc/public/admin/index.html#/goods-list',
    title: '商品列表',
    htmlLen: 24000,
    text: '常规品 商品列表',
  };
  const listedResult = await loginAdminViaUC(makePage(listed), listed.url, 'u', 'p');

  process.stdout.write(JSON.stringify({ blankResult, jumpResult, listedResult }));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
""" % json.dumps(str(_HELPERS))
        proc = subprocess.run(
            ["node", "-e", script],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["blankResult"]["authenticated"])
        self.assertTrue(payload["blankResult"]["still_on_login"])
        self.assertFalse(payload["jumpResult"]["authenticated"])
        self.assertIn("#/login", payload["jumpResult"]["url"])
        self.assertTrue(payload["listedResult"]["authenticated"])
        self.assertFalse(payload["listedResult"]["still_on_login"])


class OrderTaskNavigationTests(SimpleTestCase):
    def test_order_task_can_open_admin_order_manage(self):
        from orchestrator_integration.preview_entry import navigation_refusal

        refusal = navigation_refusal({"goal": _ORDER_GOAL}, _ADMIN_ORDER)
        self.assertEqual(refusal, "")

    def test_order_manage_without_order_task_stays_refused(self):
        from orchestrator_integration.preview_entry import navigation_refusal

        refusal = navigation_refusal({}, _ADMIN_ORDER)
        self.assertTrue(refusal)
        self.assertIn("url_guess_forbidden", refusal)

    def test_case_detail_records_order_need_and_product_admin(self):
        from orchestrator_integration.case_run_facts import (
            remember_case_detail,
            use_recorded_product_admin,
        )

        facts = remember_case_detail(
            {"goal": _ORDER_GOAL},
            "python loca_stude_tools.py --action get_testcase_detail --case_id 677",
            "前置条件：打开 " + _PRODUCT_ADMIN + " 做定制组走查",
        )
        self.assertTrue(facts.get("case_needs_order_evidence"))
        self.assertEqual(facts.get("admin_url"), _PRODUCT_ADMIN)
        rewritten = use_recorded_product_admin(
            "const ADMIN_URL = '" + _WEB_ADMIN + "';\n"
            "await helpers.loginAdminViaUC(page, ADMIN_URL, user, pass);",
            facts,
        )
        self.assertIn(_PRODUCT_ADMIN + "#/goods-list", rewritten)
        self.assertNotIn("-web.", rewritten)


class CaptchaKeepPageReadTests(SimpleTestCase):
    def test_reading_location_href_is_allowed_during_captcha_resume(self):
        from orchestrator_integration.execution_loop_control import (
            captcha_resume_navigation_block,
        )

        command = (
            "// 当前 page 内直接填写并提交\n"
            "await page.fill('input[name=\"username\"]', user);\n"
            "await page.click('button[type=\"submit\"]');\n"
            "const after = await page.evaluate(() => ({ url: location.href }));\n"
            "console.log(page.url());\n"
        )
        out = captcha_resume_navigation_block(_CaptchaTask(), command=command)
        self.assertTrue(out.get("ok"))

    def test_goto_reload_location_assign_and_new_page_stay_blocked(self):
        from orchestrator_integration.execution_loop_control import (
            captcha_resume_navigation_block,
        )

        samples = [
            "await page.goto('https://example.test/login')",
            "await page.reload()",
            "location.href = 'https://example.test/login'",
            "window.location = 'https://example.test/login'",
            "await context.newPage()",
        ]
        for command in samples:
            out = captcha_resume_navigation_block(_CaptchaTask(), command=command)
            self.assertFalse(out.get("ok"), command)
            self.assertEqual(out.get("blocker_code"), "captcha_keep_page")


if __name__ == "__main__":
    unittest.main()
