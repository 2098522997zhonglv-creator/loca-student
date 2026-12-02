"""失败明细日志：脚本行号邻域 + postcond/预检可检索摘要。"""

from __future__ import annotations

import logging

from django.test import SimpleTestCase


class FailureLoggingTests(SimpleTestCase):
    def test_extract_locus_with_line_and_context(self):
        from orchestrator_integration.failure_logging import extract_script_error_locus

        cmd = "\n".join(
            [
                "const a = 1;",
                "await page.goto(u);",
                "const hrefs = await main.$$eval(\"a\", as => as.map(",
                "  a => a.href",
                "));",
            ]
        )
        out = (
            "SyntaxError: Unexpected token ')'\n"
            "    at evalmachine.<anonymous>:3:48\n"
            "  a => a.href\n"
            "              ^\n"
        )
        locus = extract_script_error_locus(out, cmd)
        self.assertEqual(locus.get("line_no"), 3)
        self.assertIn(">>", locus.get("code_context") or "")
        self.assertIn("$$eval", locus.get("code_context") or "")
        self.assertIn("SyntaxError", locus.get("error_head") or "")

    def test_log_failure_detail_emits_searchable_lines(self):
        from orchestrator_integration.failure_logging import log_failure_detail

        records: list[str] = []

        class H(logging.Handler):
            def emit(self, record):  # noqa: ANN001
                records.append(record.getMessage())

        log = logging.getLogger("orchestrator_integration.failure_detail")
        h = H()
        log.addHandler(h)
        old = log.level
        log.setLevel(logging.WARNING)
        try:
            payload = log_failure_detail(
                kind="browser_script_error",
                tool="execute_skill_script",
                skill="playwright-skill",
                task_id="abc123",
                stage="check_executable",
                reasons=["脚本语法错误"],
                command="const x = (\nawait page.goto('https://x');\n",
                output="SyntaxError: Unexpected end of input\n    at evalmachine.<anonymous>:1:12\n",
            )
            self.assertEqual(payload.get("kind"), "browser_script_error")
            joined = "\n".join(records)
            self.assertIn("FAILURE_DETAIL", joined)
            self.assertIn("browser_script_error", joined)
            self.assertIn("abc123", joined)
            self.assertTrue(
                "FAILURE_CODE_CONTEXT" in joined or "FAILURE_COMMAND" in joined
            )
        finally:
            log.removeHandler(h)
            log.setLevel(old)

    def test_excerpt_command_truncates(self):
        from orchestrator_integration.failure_logging import excerpt_command

        long = "a" * 2000
        out = excerpt_command(long, limit=100)
        self.assertLessEqual(len(out), 120)
        self.assertIn("截断", out)
