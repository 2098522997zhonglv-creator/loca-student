"""写入授权「授权修改」+ 无执行器切 playwright（2026-12-16 日志回归）。"""
from __future__ import annotations

from django.test import SimpleTestCase
from django.utils import timezone


class WriteAuthActuatorDetectTests(SimpleTestCase):
    def test_authorize_modify_counts_as_write_approval(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            detect_user_write_approval,
        )

        msg = (
            "疑似问题中是否有检查多语言翻译中是否有设置，"
            "且我授权修改 264252 属性项文案并保存」+「对 Callie-Us 站点提交覆盖"
        )
        self.assertTrue(detect_user_write_approval(msg))

    def test_no_available_actuator_detected(self):
        from orchestrator_integration.execute_flow_guard import (
            looks_like_platform_executor_unavailable,
        )

        self.assertTrue(
            looks_like_platform_executor_unavailable(
                "没有可用的执行器，请先启动执行器服务"
            )
        )
        self.assertTrue(
            looks_like_platform_executor_unavailable(
                "命令失败 exit_code=1\n没有可用的执行器，请先启动执行器服务"
            )
        )

    def test_classify_nonzero_exit_keeps_actuator_message(self):
        from orchestrator_integration.tool_result import classify_skill_output

        text = (
            "命令执行失败 (退出码: 1)\n"
            '{\n  "status": "error",\n'
            '  "message": "没有可用的执行器，请先启动执行器服务"\n}'
        )
        tr = classify_skill_output(
            text=text,
            exit_code=1,
            skill_name="ui-automation",
            command=(
                "python ui_automation_tools.py --action execute_testcase "
                "--testcase_id 676 --wait_result"
            ),
        )
        self.assertEqual(tr.error_code, "nonzero_exit")
        self.assertIn("没有可用的执行器", tr.summary or "")
        from orchestrator_integration.execute_flow_guard import (
            looks_like_platform_executor_unavailable,
        )

        self.assertTrue(looks_like_platform_executor_unavailable(tr.summary or ""))

    def test_note_tool_outcome_soft_switches_on_actuator_missing(self):
        from orchestrator_integration.execution_loop_control import note_tool_outcome
        from types import SimpleNamespace

        task = SimpleNamespace(
            pk=1,
            current_stage="run_or_browser",
            facts={
                "playbook_id": "testcase_execute",
                "business_check_status": "passed",
                "unique_blocker": {
                    "blocker_code": "assertion_failed",
                    "wait_kind": "assertion_failed",
                },
                "halt_agent_loop": True,
                "halt_agent_loop_reason": "assertion_failed",
            },
            budget={},
            acceptance={},
            updated_at=timezone.now(),
        )

        # _save_facts 会 touch ORM；用简易 stub
        import orchestrator_integration.execution_loop_control as elc

        saved = {}

        def _fake_save(t, facts):
            saved["facts"] = dict(facts)
            t.facts = dict(facts)

        elc._save_facts = _fake_save  # type: ignore[attr-defined]

        out = note_tool_outcome(
            task,
            skill_name="ui-automation",
            command=(
                "python ui_automation_tools.py --action execute_testcase "
                "--testcase_id 676 --wait_result"
            ),
            status="failed",
            summary="没有可用的执行器，请先启动执行器服务",
        )
        self.assertTrue(out.get("soft_channel_switch"))
        self.assertFalse(out.get("block"))
        fx = saved.get("facts") or task.facts
        self.assertEqual(fx.get("executor_channel"), "playwright")
        self.assertTrue(fx.get("platform_executor_unavailable"))
        self.assertFalse(fx.get("halt_agent_loop"))
        self.assertNotIn("unique_blocker", fx)
        self.assertEqual(fx.get("business_check_status"), "pending")
