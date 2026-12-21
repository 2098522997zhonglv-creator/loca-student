"""验证码等待/续跑时，当前页保持登录页，即使 goods-preview 仍开着。"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from django.test import SimpleTestCase

_SERVER_JS = (
    Path(__file__).resolve().parent
    / "builtin_tools"
    / "playwright_persistent_server.js"
)

LOGIN_URL = (
    "https://callie-us-test.example/wangXIang2020.php/index/login"
    "?url=/wangXIang2020.php/order/manage"
)
PREVIEW_URL = "https://ps-local-test.example/#/goods-preview?id=264370"
LIST_URL = "https://ps-local-test.example/#/goods-list?url_key=61830"
STD_URL = "https://ps-local-test.example/#/stdGoods?id=264370"
OPEN_TABS = [LIST_URL, STD_URL, PREVIEW_URL, LOGIN_URL]


def _choose(fn: str, pages, current: str, env: dict) -> str:
    script = (
        "const m = require(%s);\n"
        "const out = m.%s(%s, %s, %s);\n"
        "process.stdout.write(JSON.stringify(out));\n"
        % (
            json.dumps(str(_SERVER_JS)),
            fn,
            json.dumps(pages),
            json.dumps(current),
            json.dumps(env),
        )
    )
    proc = subprocess.run(
        ["node", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


class CaptchaKeepLoginPageTests(SimpleTestCase):
    def test_after_captcha_script_adopt_keeps_login_while_preview_open(self):
        chosen = _choose(
            "chooseAdoptedPageUrl",
            OPEN_TABS,
            LOGIN_URL,
            {},
        )
        self.assertEqual(chosen, LOGIN_URL)
        self.assertNotEqual(chosen, PREVIEW_URL)

    def test_captcha_resume_prefer_returns_login_even_if_current_is_preview(self):
        env = {
            "PW_KEEP_CAPTCHA_PAGE": "1",
            "PW_CAPTCHA_PAGE_URL": LOGIN_URL,
        }
        chosen = _choose(
            "choosePreferWorkingPageUrl",
            OPEN_TABS,
            PREVIEW_URL,
            env,
        )
        self.assertEqual(chosen, LOGIN_URL)

    def test_captcha_resume_adopt_keeps_login_while_preview_open(self):
        env = {
            "PW_KEEP_CAPTCHA_PAGE": "1",
            "PW_CAPTCHA_PAGE_URL": LOGIN_URL,
        }
        chosen = _choose(
            "chooseAdoptedPageUrl",
            OPEN_TABS,
            LOGIN_URL,
            env,
        )
        self.assertEqual(chosen, LOGIN_URL)
        stolen = _choose(
            "chooseAdoptedPageUrl",
            OPEN_TABS,
            PREVIEW_URL,
            env,
        )
        self.assertEqual(stolen, LOGIN_URL)

    def test_without_captcha_adopt_still_keeps_preview_work_page(self):
        chosen = _choose(
            "chooseAdoptedPageUrl",
            [LIST_URL, STD_URL, PREVIEW_URL],
            LIST_URL,
            {},
        )
        self.assertEqual(chosen, PREVIEW_URL)

    def test_keep_env_follows_captcha_wait_and_clears_after(self):
        from orchestrator_integration.builtin_tools.persistent_playwright import (
            captcha_keep_page_env,
        )

        waiting = captcha_keep_page_env(
            {"captcha_wait": {"page_url": LOGIN_URL, "resume_in_place": True}}
        )
        self.assertEqual(waiting["PW_KEEP_CAPTCHA_PAGE"], "1")
        self.assertEqual(waiting["PW_CAPTCHA_PAGE_URL"], LOGIN_URL)
        cleared = captcha_keep_page_env({})
        self.assertEqual(cleared["PW_KEEP_CAPTCHA_PAGE"], "")
        self.assertEqual(cleared["PW_CAPTCHA_PAGE_URL"], "")

    def test_skill_tools_injects_keep_env_before_persistent_exec(self):
        src = (
            Path(__file__).resolve().parent / "builtin_tools" / "skill_tools.py"
        ).read_text(encoding="utf-8")
        self.assertIn("captcha_keep_page_env", src)
        keep_at = src.index("captcha_keep_page_env")
        exec_at = src.index("manager.execute_run_js(")
        self.assertLess(keep_at, exec_at)
