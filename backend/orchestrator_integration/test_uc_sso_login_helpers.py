"""UC SSO 跳板文案 + 队首详情门禁（回归 regml1112 日志根因）。"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

from django.test import SimpleTestCase

from orchestrator_integration.execute_flow_guard import FORCE_RUN_NUDGE
from orchestrator_integration.execute_step_ledger import (
    STEP_RUN_CASES,
    assert_execute_step_allowed,
    seed_execute_ledger,
    sync_execute_ledger_from_discovery,
)

_HELPERS = (
    Path(__file__).resolve().parents[2]
    / "bundled_skills"
    / "playwright-skill"
    / "lib"
    / "helpers.js"
)

# 与 helpers.isUcAuthorizeButtonText 同源
_UC_AUTH_RE = re.compile(r"前往.{0,24}授权|用户中心.{0,12}授权|授权登录")


def _is_uc_authorize_button_text(text: str) -> bool:
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if not t:
        return False
    return bool(_UC_AUTH_RE.search(t))


class UcAuthorizeTextTests(unittest.TestCase):
    def test_jump_button_text_matches(self):
        samples = [
            "前往 [ 用户中心 ] 授权登录",
            "前往用户中心授权登录",
            "授权登录",
        ]
        bad = ["钉钉扫码登录", "获取验证码", ""]
        for s in samples:
            self.assertTrue(_is_uc_authorize_button_text(s), msg=s)
        for s in bad:
            self.assertFalse(_is_uc_authorize_button_text(s), msg=s)
        # 「前往授权」连续串不覆盖中间夹字的真实按钮；helper 必须用 .{0,24}
        self.assertFalse("前往授权" in "前往 [ 用户中心 ] 授权登录")

    def test_helpers_js_exports_sso_and_menu(self):
        src = _HELPERS.read_text(encoding="utf-8")
        self.assertIn("function isUcAuthorizeButtonText", src)
        self.assertIn("function clickAdminMenuItem", src)
        self.assertIn("uc_sso_no_username", src)
        self.assertIn("前往.{0,24}授权", src)
        self.assertIn("clickAdminMenuItem,", src)
        self.assertIn("isUcAuthorizeButtonText,", src)
        self.assertIn(".sidebar-menu a", src)
        self.assertIn("dt a, dd a", src)

    def test_click_admin_menu_item_finds_fastadmin_sidebar(self):
        """站点后台菜单不在 .el-menu-item 上；已列出的文案必须能点到。"""
        import json
        import subprocess

        helpers = str(_HELPERS)
        script = r"""
const Module = require('module');
const orig = Module.prototype.require;
Module.prototype.require = function(id) {
  if (id === 'playwright') return { chromium: {}, firefox: {}, webkit: {} };
  return orig.apply(this, arguments);
};
const helpers = require(process.argv[1]);
const clicked = [];
function node(text) {
  return {
    innerText: text,
    textContent: text,
    closest() { return this; },
    click() { clicked.push(text); },
  };
}
const nodes = [
  node('产品管理 商品属性翻译管理 商品管理'),
  node('商品属性翻译管理'),
  node('订单'),
];
global.document = {
  querySelectorAll() { return nodes; },
};
const page = {
  evaluate: async (fn, arg) => fn(arg),
  waitForTimeout: async () => {},
};
helpers.clickAdminMenuItem(page, '商品属性翻译管理').then((out) => {
  process.stdout.write(JSON.stringify({ out, clicked }));
}).catch((err) => {
  console.error(err && err.stack || err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            ["node", "-e", script, helpers],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["out"]["clicked"])
        self.assertEqual(payload["clicked"], ["商品属性翻译管理"])


class HeadDetailGateTests(SimpleTestCase):
    def test_force_run_nudge_mentions_head_only(self):
        self.assertIn("队首", FORCE_RUN_NUDGE)
        self.assertIn("loginAdminViaUC", FORCE_RUN_NUDGE)
        self.assertIn("clickAdminMenuItem", FORCE_RUN_NUDGE)

    def test_batch_pending_detail_only_head(self):
        facts = seed_execute_ledger(
            {
                "query_context": {"frozen_module_id": 35},
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [604, 605, 606],
                    "list_module_id": 35,
                },
            },
            playbook_id="testcase_execute",
        )
        facts = sync_execute_ledger_from_discovery(facts)
        facts["execute_ledger"]["current_step"] = STEP_RUN_CASES
        facts["execute_ledger"]["login_ready"] = True
        facts["execute_ledger"]["pending_case_ids"] = ["604", "605", "606"]
        facts["captcha_wait"] = {}
        self.assertIsNone(
            assert_execute_step_allowed(
                facts,
                "python loca_stude_tools.py --action get_testcase_detail "
                "--project_id 1 --case_id 604",
                skill_name="loca-stude",
            )
        )
        rej = assert_execute_step_allowed(
            facts,
            "python loca_stude_tools.py --action get_testcase_detail "
            "--project_id 1 --case_id 605",
            skill_name="loca-stude",
        )
        self.assertIsNotNone(rej)
        self.assertEqual(rej["reason"], "execute_step_detail_head_only")
