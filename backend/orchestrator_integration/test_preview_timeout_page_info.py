"""CASE_609 预览执行：完成观察不得误判 timeout_unknown；page_info 可只读核对。"""

from __future__ import annotations

from django.test import SimpleTestCase


class PreviewTimeoutClassifyTests(SimpleTestCase):
    def test_caught_locator_timeout_with_case_result_is_observed(self):
        from orchestrator_integration.tool_result import classify_skill_output

        text = (
            "[PERSISTENT_SESSION] session_id=callieus1112\n"
            "CASE_609_RESULT {\"CASE_ID\":609,"
            "\"clickErr\":\"TimeoutError: locator.click: Timeout 8000ms exceeded.\","
            "\"fillErr\":\"TimeoutError: locator.fill: Timeout 8000ms exceeded.\"}\n"
        )
        tr = classify_skill_output(
            text=text,
            exit_code=0,
            skill_name="playwright-skill",
            command="await nameInput.fill('Hello World Foo Bar', { timeout: 8000 })",
        )
        self.assertEqual(tr.status, "succeeded")
        self.assertNotEqual(tr.error_code, "timeout_unknown")

    def test_inspect_form_wait_timeout_with_browser_plan_is_observed(self):
        from orchestrator_integration.tool_result import classify_skill_output

        text = (
            '{"browser_plan":{"action":"inspect_form","status":"needs_binding",'
            '"message":"page.waitForFunction: Timeout 20000ms exceeded.",'
            '"snapshot":{"text":"[data-loca-plan=\\"text\\"]","submit":null}}}'
        )
        tr = classify_skill_output(
            text=text,
            exit_code=0,
            skill_name="playwright-skill",
            command='browser_plan inspect_form',
        )
        self.assertEqual(tr.status, "succeeded")
        self.assertNotEqual(tr.error_code, "timeout_unknown")

    def test_process_timeout_stays_unknown(self):
        from orchestrator_integration.tool_result import classify_skill_output

        tr = classify_skill_output(
            text="错误: 命令执行超时（120秒）",
            skill_name="playwright-skill",
        )
        self.assertEqual(tr.status, "unknown")
        self.assertEqual(tr.error_code, "timeout_unknown")

    def test_page_info_needs_relocate_is_not_success(self):
        from orchestrator_integration.tool_result import classify_skill_output

        text = (
            '{"browser_plan":{"action":"page_info","status":"needs_relocate",'
            '"message":"指定页面不存在，需要重新定位"}}'
        )
        tr = classify_skill_output(
            text=text,
            exit_code=0,
            skill_name="playwright-skill",
            command="browser_plan page_info",
        )
        self.assertEqual(tr.status, "unknown")
        self.assertEqual(tr.error_code, "needs_relocate")

    def test_timeout_after_result_line_stays_unknown(self):
        from orchestrator_integration.tool_result import classify_skill_output

        text = (
            "CASE_609_RESULT {\"CASE_ID\":609,\"status\":\"success\"}\n"
            "TimeoutError: page.waitForEvent: Timeout 15000ms exceeded\n"
        )
        tr = classify_skill_output(
            text=text,
            exit_code=0,
            skill_name="playwright-skill",
            command="await page.waitForEvent('popup')",
        )
        self.assertEqual(tr.status, "unknown")
        self.assertEqual(tr.error_code, "timeout_unknown")

    def test_uncaught_timeout_without_observation_stays_unknown(self):
        from orchestrator_integration.tool_result import classify_skill_output

        tr = classify_skill_output(
            text="TimeoutError: page.waitForEvent: Timeout 15000ms exceeded",
            exit_code=0,
            skill_name="playwright-skill",
            command="await page.waitForEvent('popup')",
        )
        self.assertEqual(tr.status, "unknown")
        self.assertEqual(tr.error_code, "timeout_unknown")


class BrowserPlanPageInfoSourceTests(SimpleTestCase):
    def test_executor_implements_page_info_and_preview_inspect(self):
        from pathlib import Path

        src = (
            Path(__file__).resolve().parent
            / "builtin_tools"
            / "browser_plan_executor.js"
        ).read_text(encoding="utf-8")
        self.assertIn("plan.action === 'page_info'", src)
        self.assertIn("previewPage", src)
        page_info_idx = src.index("plan.action === 'page_info'")
        inspect_idx = src.index("plan.action === 'inspect_form'")
        unsupported_idx = src.index("不支持的执行计划动作")
        self.assertLess(page_info_idx, inspect_idx)
        self.assertLess(inspect_idx, unsupported_idx)
        self.assertIn("selectExactPage", src)
        self.assertIn("needs_relocate", src)

    def test_page_info_requires_exact_target_page(self):
        import subprocess
        from pathlib import Path

        script = (
            Path(__file__).resolve().parent
            / "builtin_tools"
            / "test_page_info_identity.js"
        )
        proc = subprocess.run(
            ["node", str(script)],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
