"""其余 Skill：url-reader 与 playwright run.js 改为 argv 执行。"""

from __future__ import annotations

import sys

from django.test import SimpleTestCase

from orchestrator_integration.skill_command_guard import (
    compile_url_reader_command,
    parse_platform_argv,
    parse_skill_argv,
    prepare_skill_command,
    resolve_skill_invocation,
)


class UrlReaderArgvTests(SimpleTestCase):
    def test_quoted_url_with_query_ampersand_stays_one_argument(self):
        out = parse_skill_argv(
            "url-reader",
            'python scripts/read_url.py "https://example.com/page?a=1&b=2"',
        )
        self.assertTrue(out.get("ok"), out)
        self.assertFalse(out.get("shell"))
        argv = out.get("argv") or []
        self.assertEqual(argv[0], sys.executable)
        self.assertEqual(argv[1], "scripts/read_url.py")
        self.assertEqual(argv[2], "https://example.com/page?a=1&b=2")

    def test_bare_url_gets_script(self):
        out = parse_skill_argv("url-reader", "https://example.com/docs")
        self.assertTrue(out.get("ok"), out)
        self.assertEqual((out.get("argv") or [None, None, None])[2], "https://example.com/docs")

    def test_header_stays_one_argument(self):
        out = parse_skill_argv(
            "url-reader",
            'python scripts/read_url.py "https://example.com/private" --header "Cookie: session=abc"',
        )
        self.assertTrue(out.get("ok"), out)
        argv = out.get("argv") or []
        self.assertIn("--header", argv)
        self.assertIn("Cookie: session=abc", argv)

    def test_semicolon_rejected(self):
        out = prepare_skill_command(
            "url-reader",
            "python scripts/read_url.py https://example.com ; echo pwned",
        )
        self.assertFalse(out.get("ok"))
        self.assertEqual(out.get("error_kind"), "shell_metachar_forbidden")

    def test_foreign_executable_rejected(self):
        out = parse_skill_argv("url-reader", "curl https://example.com")
        self.assertFalse(out.get("ok"))
        self.assertEqual(out.get("error_kind"), "platform_command_invalid")

    def test_structured_read_compiles(self):
        out = resolve_skill_invocation(
            "url-reader",
            action="read",
            params={
                "url": "https://example.com/swagger",
                "api_discovery": "always",
                "header": "Authorization: Bearer abc",
            },
        )
        self.assertTrue(out.get("ok"), out)
        argv = out.get("argv") or []
        self.assertEqual(argv[1], "scripts/read_url.py")
        self.assertIn("https://example.com/swagger", argv)
        self.assertIn("--api-discovery", argv)
        self.assertIn("always", argv)
        self.assertIn("Authorization: Bearer abc", argv)
        self.assertFalse(out.get("shell"))

    def test_compile_rejects_missing_url(self):
        out = compile_url_reader_command({"timeout": 5})
        self.assertFalse(out.get("ok"))
        self.assertEqual(out.get("error_kind"), "structured_params_invalid")


class PlaywrightArgvTests(SimpleTestCase):
    def test_runjs_becomes_argv_and_keeps_ampersand(self):
        out = parse_skill_argv(
            "playwright-skill",
            'node run.js "await page.goto(\'https://example.com/?a=1&b=2\')"',
        )
        self.assertTrue(out.get("ok"), out)
        self.assertFalse(out.get("shell"))
        argv = out.get("argv") or []
        self.assertEqual(argv[0], "node")
        self.assertEqual(argv[1], "run.js")
        self.assertIn("https://example.com/?a=1&b=2", argv[2])

    def test_page_info_becomes_argv(self):
        out = parse_skill_argv("playwright-skill", "node run.js page_info")
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out.get("argv"), ["node", "run.js", "page_info"])

    def test_platform_parser_still_leaves_playwright_on_shell(self):
        out = parse_platform_argv(
            "playwright-skill",
            "node run.js goto https://example.com",
        )
        self.assertTrue(out.get("ok"), out)
        self.assertIsNone(out.get("argv"))
        self.assertTrue(out.get("shell"))
