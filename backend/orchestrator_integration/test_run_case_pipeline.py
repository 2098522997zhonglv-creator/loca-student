"""run_cases 固化 helper 流水线。"""
from __future__ import annotations

from django.test import SimpleTestCase

from orchestrator_integration.execute_step_ledger import (
    STEP_RUN_CASES,
    format_execute_ledger_hint,
    format_playwright_batch_template,
    pending_drive_command_hint,
    seed_execute_ledger,
    sync_execute_ledger_from_discovery,
)
from orchestrator_integration.run_case_pipeline import (
    PIPE_ABSORB,
    PIPE_ASSERT_SHOT,
    PIPE_DETAIL,
    PIPE_ENSURE_LOGIN,
    PIPE_PLATFORM_EXECUTE,
    PIPE_ROW_ACTION,
    advance_run_case_pipeline,
    ensure_run_case_pipeline,
    format_run_case_helper_script,
    get_run_case_pipeline,
)


def _facts(*, channel: str = "platform"):
    facts = {
        "playbook_id": "testcase_execute",
        "executor_channel": channel,
        "query_context": {"frozen_module_id": 14},
        "discovery_evidence": {
            "list_query_ok": True,
            "list_case_ids": [501, 502],
            "list_module_id": 14,
        },
    }
    facts = seed_execute_ledger(facts, playbook_id="testcase_execute")
    facts = sync_execute_ledger_from_discovery(facts)
    facts["execute_ledger"]["current_step"] = STEP_RUN_CASES
    facts["execute_ledger"]["login_ready"] = True
    facts["captcha_wait"] = {}
    return sync_execute_ledger_from_discovery(facts)


class RunCasePipelineTests(SimpleTestCase):
    def test_platform_seeds_platform_execute(self):
        facts = ensure_run_case_pipeline(_facts(), reason="t")
        pipe = get_run_case_pipeline(facts)
        self.assertEqual(pipe.get("case_id"), "501")
        self.assertEqual(pipe.get("channel"), "platform")
        self.assertEqual(pipe.get("step"), PIPE_PLATFORM_EXECUTE)

    def test_playwright_seeds_detail(self):
        facts = ensure_run_case_pipeline(
            _facts(channel="playwright"), reason="t"
        )
        pipe = get_run_case_pipeline(facts)
        self.assertEqual(pipe.get("step"), PIPE_DETAIL)
        self.assertIn(PIPE_ROW_ACTION, pipe.get("pipeline") or [])

    def test_helper_script_binds_case_and_helpers(self):
        script = format_run_case_helper_script(
            _facts(channel="playwright"), case_id="501"
        )
        self.assertIn("CASE_501", script)
        self.assertIn("loginAdminViaUC", script)
        self.assertIn("openGoodsRow", script)
        self.assertIn("screenshot", script)
        self.assertIn("CASE_' + caseId + '_DONE", script)

    def test_batch_template_uses_helper_script(self):
        tpl = format_playwright_batch_template(_facts(channel="playwright"))
        self.assertIn("loginAdminViaUC", tpl)
        self.assertIn("CASE_501", tpl)

    def test_advance_detail_to_login(self):
        facts = ensure_run_case_pipeline(
            _facts(channel="playwright"), reason="t"
        )
        facts = advance_run_case_pipeline(
            facts,
            command="python ui_automation_tools.py --action get_testcase_detail --testcase_id 501",
            summary="ok",
            tool_succeeded=True,
        )
        self.assertEqual(
            get_run_case_pipeline(facts).get("step"), PIPE_ENSURE_LOGIN
        )

    def test_advance_platform_execute_absorbs(self):
        facts = ensure_run_case_pipeline(_facts(), reason="t")
        facts = advance_run_case_pipeline(
            facts,
            command=(
                "python ui_automation_tools.py --action execute_testcase "
                "--testcase_id 501 --wait_result"
            ),
            summary="STEP_PASS",
            tool_succeeded=True,
        )
        pending = list(
            (facts.get("execute_ledger") or {}).get("pending_case_ids") or []
        )
        self.assertEqual([str(x) for x in pending[:1]], ["502"])
        # 下一队首流水线已种子
        pipe = get_run_case_pipeline(facts)
        self.assertEqual(str(pipe.get("case_id")), "502")

    def test_platform_fail_switches_to_playwright(self):
        facts = ensure_run_case_pipeline(_facts(), reason="t")
        facts = advance_run_case_pipeline(
            facts,
            command="--action execute_testcase --testcase_id 501",
            summary="websocket missing platform_executor",
            tool_succeeded=False,
        )
        pipe = get_run_case_pipeline(facts)
        self.assertEqual(pipe.get("channel"), "playwright")
        self.assertEqual(pipe.get("step"), PIPE_DETAIL)

    def test_hint_includes_pipeline(self):
        facts = _facts(channel="playwright")
        hint = format_execute_ledger_hint(facts)
        self.assertIn("固化", hint)
        drive = pending_drive_command_hint(facts)
        self.assertIn("helper", drive.lower())

    def test_row_to_assert(self):
        facts = ensure_run_case_pipeline(
            _facts(channel="playwright"), reason="t"
        )
        facts["run_case_pipeline"]["step"] = PIPE_ROW_ACTION
        facts = advance_run_case_pipeline(
            facts,
            command="await helpers.openGoodsRow(page, {button: '预览'})",
            summary="CASE_501_START",
            tool_succeeded=True,
        )
        self.assertEqual(
            get_run_case_pipeline(facts).get("step"), PIPE_ASSERT_SHOT
        )
