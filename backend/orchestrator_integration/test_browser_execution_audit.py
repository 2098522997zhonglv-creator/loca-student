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
            self.assertIsNone(audit["business_check_passed"])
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
            # ASSERTIONS 裸数组（agent 常写），且误标 source=observed 仍算显式脚本断言
            array_form = build_browser_execution_audit(
                command,
                output
                + 'ASSERTIONS [{"name":"lang_switch_fr_applied","expected":"语言下拉显示法语",'
                + '"actual":"临时版本|法语","passed":true,"source":"observed"}]\n'
                + "SHOT preview_264302_fr.png",
                tool_call_success=True,
            )
            self.assertTrue(array_form["business_check_passed"])
            self.assertEqual(array_form["business_check_reason"], "assertions_passed")
            self.assertEqual(
                array_form["assertions"][0]["source"], "script"
            )
            unresolved = build_browser_execution_audit(
                command,
                output + "execution_deadline 结果未知",
                tool_call_success=True,
            )
            self.assertFalse(unresolved["tool_call_success"])
            self.assertFalse(unresolved["business_check_passed"])
            self.assertEqual(audit["business_check_reason"], "exploring_no_assertion")
            self.assertEqual(audit["business_check_status"], "pending")
            self.assertEqual(passed["business_check_reason"], "assertions_passed")
            probe = build_browser_execution_audit(
                "await page.goto(url)",
                "URL>>> https://admin.example/#/goods-preview?id=264370\ncanvases 2",
                tool_call_success=True,
            )
            self.assertIsNone(probe["business_check_passed"])
            self.assertEqual(probe["business_check_reason"], "exploring_no_assertion")
            self.assertEqual(probe["business_check_status"], "pending")
            quoted = build_browser_execution_audit(
                "",
                "console.log('SHOT: case_604_step0_login.png')",
                tool_call_success=True,
            )
            self.assertEqual(
                os.path.basename(quoted["screenshots"][0]["path"]),
                "case_604_step0_login.png",
            )

    def test_audit_finds_shot_in_extra_artifact_dir(self):
        from orchestrator_integration.failure_logging import (
            build_browser_execution_audit,
        )

        with tempfile.TemporaryDirectory() as shot_dir:
            with tempfile.TemporaryDirectory() as art_dir:
                png = os.path.join(art_dir, "site_login_result.png")
                with open(png, "wb") as handle:
                    handle.write(b"png")
                audit = build_browser_execution_audit(
                    "await site.screenshot(); fs.writeFileSync('site_login_result.png', buf)",
                    "saved site_login_result.png",
                    screenshot_dir=shot_dir,
                    extra_dirs=[art_dir],
                    tool_call_success=True,
                )
                row = audit["screenshots"][0]
                self.assertTrue(row["exists"])
                self.assertEqual(os.path.basename(row["path"]), "site_login_result.png")
                self.assertGreater(row["bytes"], 0)

    def test_remote_image_url_is_not_a_local_screenshot(self):
        from orchestrator_integration.failure_logging import (
            build_browser_execution_audit,
        )
        from orchestrator_integration.tool_result import classify_skill_output

        output = (
            "shot 'https://cdn.example.cloudfront.net/preview.png'\n"
            "页面不存在\n"
        )
        audit = build_browser_execution_audit(
            "await page.goto('https://shop.example/missing')",
            output,
            tool_call_success=True,
        )
        self.assertEqual(len(audit["screenshots"]), 1)
        self.assertTrue(audit["screenshots"][0]["remote"])
        self.assertEqual(audit["screenshots"][0]["skipped"], "remote_url")
        self.assertIsNone(audit["screenshots"][0]["exists"])
        self.assertEqual(audit["business_check_reason"], "exploring_no_assertion")
        probed = classify_skill_output(
            text=output,
            exit_code=0,
            skill_name="playwright-skill",
            command="await page.goto('https://shop.example/missing')",
        )
        self.assertNotEqual(probed.error_code, "business_rejected")
        self.assertEqual(probed.status, "succeeded")

    def test_builtin_tool_name_is_not_a_skill_block(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            explain_builtin_not_skill,
        )

        note = explain_builtin_not_skill(
            "knowledge_search", ["playwright-skill", "loca-stude"]
        )
        self.assertIn("内置工具名", note)
        self.assertIn("playwright-skill", note)
        self.assertIn("不要", note)
        self.assertEqual(explain_builtin_not_skill("playwright-skill"), "")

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
