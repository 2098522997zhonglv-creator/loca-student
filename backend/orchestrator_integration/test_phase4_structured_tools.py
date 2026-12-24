"""第四阶段：平台 Skill 结构化 action/params 调用。"""

from __future__ import annotations

import json

from django.test import SimpleTestCase, TestCase

from orchestrator_integration.skill_command_guard import (
    compile_structured_skill_command,
    resolve_skill_invocation,
)


class StructuredSkillInvokeTests(SimpleTestCase):
    def test_compile_desc_ordering_uses_equals_form(self):
        out = compile_structured_skill_command(
            "loca-stude",
            "get_testcases",
            {"module_id": 2, "ordering": "-id", "limit": 3},
        )
        self.assertTrue(out.get("ok"), out)
        cmd = out.get("command") or ""
        self.assertIn("python loca_stude_tools.py --action get_testcases", cmd)
        self.assertIn("--module_id 2", cmd)
        self.assertIn("--ordering=-id", cmd)
        self.assertNotIn("--ordering -id", cmd)
        self.assertIn("--limit 3", cmd)

    def test_store_true_all_flag(self):
        out = compile_structured_skill_command(
            "loca-stude",
            "get_modules",
            {"project_id": 1, "all": True},
        )
        self.assertTrue(out.get("ok"), out)
        self.assertIn("--all", out.get("command") or "")
        self.assertNotIn("--all true", out.get("command") or "")

    def test_reject_shell_metachar_in_params(self):
        out = compile_structured_skill_command(
            "loca-stude",
            "get_testcases",
            {"search": "foo & rem x"},
        )
        self.assertFalse(out.get("ok"))
        self.assertEqual(out.get("error_kind"), "structured_params_invalid")

    def test_reject_invalid_action(self):
        out = compile_structured_skill_command(
            "loca-stude",
            "get_testcases; rm",
            {},
        )
        self.assertFalse(out.get("ok"))
        self.assertEqual(out.get("error_kind"), "structured_action_invalid")

    def test_playwright_structured_action_rejected(self):
        out = compile_structured_skill_command(
            "playwright-skill",
            "goto",
            {"url": "https://example.com"},
        )
        self.assertFalse(out.get("ok"))
        self.assertEqual(out.get("error_kind"), "structured_skill_unsupported")

    def test_command_path_still_rewrites_ordering(self):
        out = resolve_skill_invocation(
            "loca-stude",
            command="python loca_stude_tools.py --action get_testcases --ordering -id",
        )
        self.assertTrue(out.get("ok"), out)
        self.assertIn("--ordering=-id", out.get("command") or "")

    def test_params_json_string(self):
        out = compile_structured_skill_command(
            "ui-automation",
            "get_execution_records",
            '{"testcase_id": 18, "limit": 2}',
        )
        self.assertTrue(out.get("ok"), out)
        cmd = out.get("command") or ""
        self.assertIn("python ui_automation_tools.py --action get_execution_records", cmd)
        self.assertIn("--testcase_id 18", cmd)
        self.assertIn("--limit 2", cmd)

    def test_spaces_in_value_are_quoted(self):
        out = compile_structured_skill_command(
            "loca-stude",
            "get_testcases",
            {"search": "login flow"},
        )
        self.assertTrue(out.get("ok"), out)
        self.assertIn("--search 'login flow'", out.get("command") or "")

    def test_wait_result_store_true(self):
        out = compile_structured_skill_command(
            "ui-automation",
            "execute_testcase",
            {"testcase_id": 18, "wait_result": True},
        )
        self.assertTrue(out.get("ok"), out)
        cmd = out.get("command") or ""
        self.assertIn("--wait_result", cmd)
        self.assertNotIn("--wait_result true", cmd)

    def test_steps_list_compiles_to_json_flag(self):
        out = compile_structured_skill_command(
            "loca-stude",
            "add_testcase",
            {
                "project_id": 1,
                "module_id": 5,
                "name": "login",
                "steps": [
                    {
                        "step_number": 1,
                        "description": "input user",
                        "expected_result": "ok",
                    }
                ],
            },
        )
        self.assertTrue(out.get("ok"), out)
        cmd = out.get("command") or ""
        self.assertIn("--action add_testcase", cmd)
        self.assertIn("--steps", cmd)
        self.assertIn("step_number", cmd)

    def test_action_overrides_handwritten_command(self):
        out = resolve_skill_invocation(
            "loca-stude",
            command="python loca_stude_tools.py --action get_testcases --ordering -id",
            action="get_testcases",
            params={"ordering": "-id", "limit": 3},
        )
        self.assertTrue(out.get("ok"), out)
        cmd = out.get("command") or ""
        self.assertIn("--ordering=-id", cmd)
        self.assertIn("--limit 3", cmd)
        self.assertNotIn("--ordering -id", cmd)


class StructuredSkillToolInvokeTests(TestCase):
    def _execute_tool(self):
        from orchestrator_integration.builtin_tools.skill_tools import get_skill_tools

        tools = {
            t.name: t
            for t in get_skill_tools(
                user_id=1,
                project_id=1,
                allowed_skill_names={"loca-stude", "playwright-skill", "ui-automation"},
                allow_execute=True,
            )
        }
        return tools["execute_skill_script"]

    def test_tool_schema_exposes_action_and_params(self):
        tool = self._execute_tool()
        schema = getattr(tool, "args", None) or {}
        self.assertIn("action", schema)
        self.assertIn("params", schema)
        self.assertIn("command", schema)

    def test_single_mode_accepts_action_without_command(self):
        tool = self._execute_tool()
        raw = tool.invoke(
            {
                "skill_name": "loca-stude",
                "action": "get_testcases",
                "params": {"module_id": 2, "ordering": "-id", "limit": 3},
            }
        )
        text = str(raw or "")
        self.assertNotIn("需要提供 skill_name 和 command", text)
        self.assertNotIn("需要提供 skill_name，以及 command", text)
        if text.strip().startswith("{"):
            payload = json.loads(text)
            self.assertNotEqual(payload.get("error_kind"), "structured_action_invalid")
            self.assertNotEqual(payload.get("error_kind"), "structured_params_invalid")

    def test_playwright_structured_action_rejected_by_tool(self):
        tool = self._execute_tool()
        raw = tool.invoke(
            {
                "skill_name": "playwright-skill",
                "action": "goto",
                "params": {"url": "https://example.com"},
            }
        )
        payload = json.loads(str(raw))
        self.assertEqual(payload.get("error_kind"), "structured_skill_unsupported")
