"""浏览器执行审计与终答分流：脚本成功不等于业务验收，已执行的浏览器任务不改写成知识库问答。"""

from __future__ import annotations

import os
import tempfile

from django.test import SimpleTestCase


class _Task:
    def __init__(self, stage="", facts=None):
        self.current_stage = stage
        self.facts = facts or {}


class BrowserExecutionAuditTests(SimpleTestCase):
    def test_redacts_login_literals(self):
        from orchestrator_integration.failure_logging import redact_secrets

        raw = (
            "await lp.fill('input[name=username]', 'zhonglv'); "
            "await lp.fill('input[name=password]', '123456'); "
            "password=tester"
        )
        out = redact_secrets(raw)
        self.assertNotIn("zhonglv", out)
        self.assertNotIn("123456", out)
        self.assertNotIn("tester", out)
        self.assertIn("[FILLED]", out)

    def test_audit_splits_tool_success_from_business_check(self):
        from orchestrator_integration.failure_logging import (
            build_browser_execution_audit,
        )

        with tempfile.TemporaryDirectory() as folder:
            shot = os.path.join(folder, "after.png")
            with open(shot, "wb") as handle:
                handle.write(b"png")
            missing = os.path.join(folder, "missing.png")
            command = (
                f"await page.screenshot({{path: '{shot}'}}); "
                f"await page.screenshot({{path: '{missing}'}});"
            )
            output = "SAVE_CLICKED\nMSG=已保存\nAFTER_RELOAD rows=1\n"
            audit = build_browser_execution_audit(
                command,
                output,
                screenshot_dir=folder,
                tool_call_success=True,
            )
            self.assertTrue(audit["tool_call_success"])
            self.assertFalse(audit["business_check_passed"])
            self.assertIn("SAVE_CLICKED", audit["stdout_excerpt"])
            by_name = {
                os.path.basename(row["path"]): row for row in audit["screenshots"]
            }
            self.assertTrue(by_name["after.png"]["exists"])
            self.assertGreater(by_name["after.png"]["bytes"], 0)
            self.assertFalse(by_name["missing.png"]["exists"])

            vague = build_browser_execution_audit(
                command, output + "ASSERT_OK", tool_call_success=True
            )
            self.assertFalse(vague["business_check_passed"])
            passed = build_browser_execution_audit(
                command,
                output
                + '{"assertions":[{"name":"group_count","expected":1,'
                + '"actual":1,"passed":true}]}',
                tool_call_success=True,
            )
            self.assertTrue(passed["business_check_passed"])
            unresolved = build_browser_execution_audit(
                command,
                output + "execution_deadline 结果未知",
                tool_call_success=True,
            )
            self.assertFalse(unresolved["tool_call_success"])
            self.assertFalse(unresolved["business_check_passed"])

    def test_browser_stage_is_not_kb_qa(self):
        from orchestrator_integration.execution_loop_control import (
            should_complete_kb_qa_from_knowledge,
            task_has_live_browser_execution,
        )

        running = _Task("run_or_browser", {"zone_id": "kb_qa"})
        self.assertTrue(task_has_live_browser_execution(running))
        self.assertFalse(
            should_complete_kb_qa_from_knowledge(
                running, response_text="这是一段很长的知识库风格终答，不应覆盖浏览器执行。"
            )
        )
        observed = _Task(
            "query_cases",
            {"discovery_evidence": {"last_page_url": "https://example.test/goods"}},
        )
        self.assertTrue(task_has_live_browser_execution(observed))
        plain = _Task("kb_rules", {})
        self.assertFalse(task_has_live_browser_execution(plain))

    def test_micro_script_asks_for_one_assertion_transaction(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            _playwright_needs_batch_hint,
        )

        self.assertTrue(
            _playwright_needs_batch_hint(
                "await page.click('text=保存'); await page.waitForTimeout(4000);"
            )
        )
        self.assertFalse(
            _playwright_needs_batch_hint(
                "await page.fill('#n','a'); await page.click('text=保存'); "
                "await page.reload(); console.log('ASSERT_OK');"
            )
        )
