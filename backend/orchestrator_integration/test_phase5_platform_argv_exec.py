"""第五阶段：平台 Skill 命令拆成 argv，无 shell 执行。"""

from __future__ import annotations

import os
import sys
import tempfile

from django.test import SimpleTestCase, TestCase

from orchestrator_integration.builtin_tools.skill_tools import _run_shell_cancellable
from orchestrator_integration.skill_command_guard import (
    parse_platform_argv,
    prepare_skill_command,
)


class PlatformArgvParseTests(SimpleTestCase):
    def test_desc_ordering_becomes_argv(self):
        out = parse_platform_argv(
            "loca-stude",
            "python loca_stude_tools.py --action get_testcases --module_id 2 --ordering -id --limit 3",
        )
        self.assertTrue(out.get("ok"), out)
        self.assertFalse(out.get("shell"))
        argv = out.get("argv") or []
        self.assertEqual(argv[0], sys.executable)
        self.assertEqual(argv[1], "loca_stude_tools.py")
        self.assertIn("--ordering=-id", argv)
        self.assertNotIn("-id", argv)

    def test_action_only_command_gets_script(self):
        out = parse_platform_argv(
            "loca-stude",
            "--action get_testcases --module_id 2 --limit 21",
        )
        self.assertTrue(out.get("ok"), out)
        argv = out.get("argv") or []
        self.assertEqual(argv[1], "loca_stude_tools.py")
        self.assertEqual(argv[2:4], ["--action", "get_testcases"])

    def test_quoted_search_stays_one_argument(self):
        out = parse_platform_argv(
            "loca-stude",
            "python loca_stude_tools.py --action get_testcases --search 'login flow'",
        )
        self.assertTrue(out.get("ok"), out)
        self.assertIn("login flow", out.get("argv") or [])

    def test_ui_shell_metachar_rejected(self):
        out = prepare_skill_command(
            "ui-automation",
            "python ui_automation_tools.py --action get_execution_records --limit 2 & rem x",
        )
        self.assertFalse(out.get("ok"))
        self.assertEqual(out.get("error_kind"), "shell_metachar_forbidden")

    def test_reject_foreign_executable(self):
        out = parse_platform_argv(
            "loca-stude",
            "python other_tools.py --action get_testcases",
        )
        self.assertFalse(out.get("ok"))
        self.assertEqual(out.get("error_kind"), "platform_command_invalid")

    def test_playwright_command_keeps_shell(self):
        out = parse_platform_argv(
            "playwright-skill",
            "node run.js goto https://example.com",
        )
        self.assertTrue(out.get("ok"), out)
        self.assertIsNone(out.get("argv"))
        self.assertTrue(out.get("shell"))


class PlatformArgvExecTests(SimpleTestCase):
    def test_argv_run_does_not_interpret_shell(self):
        marker = os.path.join(tempfile.gettempdir(), "loca-argv-shell-probe.txt")
        if os.path.exists(marker):
            os.remove(marker)
        script = (
            "import pathlib,sys;"
            "pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')"
        )
        result = _run_shell_cancellable(
            [sys.executable, "-c", script, marker, "a & echo pwned"],
            cwd=tempfile.gettempdir(),
            env=dict(os.environ),
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(marker, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "a & echo pwned")
        os.remove(marker)


class PlatformArgvToolInvokeTests(TestCase):
    def test_execute_skill_script_runs_platform_command(self):
        from orchestrator_integration.builtin_tools.skill_tools import get_skill_tools

        tools = {
            t.name: t
            for t in get_skill_tools(
                user_id=1,
                project_id=1,
                allowed_skill_names={"loca-stude"},
                allow_execute=True,
            )
        }
        raw = tools["execute_skill_script"].invoke(
            {
                "skill_name": "loca-stude",
                "command": (
                    "python loca_stude_tools.py --action get_testcases "
                    "--module_id 2 --ordering -id --limit 3"
                ),
            }
        )
        text = str(raw or "")
        self.assertNotIn("platform_command_invalid", text)
        self.assertNotIn("shell_metachar_forbidden", text)
        self.assertIn("ordering=-id", text)
