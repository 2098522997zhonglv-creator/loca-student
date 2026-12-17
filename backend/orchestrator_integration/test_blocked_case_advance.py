"""CASE_*_BLOCKED / DONE 入账推进队首；观察 {ok:false} 不得整脚本 business_rejected。"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from orchestrator_integration.execute_flow_guard import (
    absorb_case_terminal_outcomes,
    absorb_executed_case_ids,
    extract_case_terminal_outcomes,
)
from orchestrator_integration.execute_step_ledger import (
    STEP_RUN_CASES,
    seed_execute_ledger,
    sync_execute_ledger_from_discovery,
)
from orchestrator_integration.tool_result import classify_skill_output


SAMPLE_STDOUT = """
[PERSISTENT_SESSION] session_id=ml_reg_1112
CASE_BIND [613,612,611]
CASE_613_START
CASE_613_MENU {"hits":[],"items":[]}
CASE_613_ASSERT step1 后台下载生产图入口可访问(只读核对) FAIL | act= []
CASE_613_BLOCKED reason=precondition_unmet: 需小语种站点本次订单号；本轮未授权下单/支付，无 order_sn
CASE_613_DONE status=blocked
CASE_612_START
CASE_612_BTN_VISIBLE true
CASE_612_DLG {"ok":false}
CASE_612_NO_DIALOG
"""


class CaseTerminalParseTests(SimpleTestCase):
    def test_extract_blocked_and_done(self):
        rows = extract_case_terminal_outcomes(SAMPLE_STDOUT, allow_ids=[613, 612, 611])
        ids = [r["case_id"] for r in rows]
        self.assertIn(613, ids)
        blocked = next(r for r in rows if r["case_id"] == 613)
        self.assertIn(blocked["status"], {"blocked", "done"})
        self.assertIn("precondition_unmet", blocked.get("reason") or "")

    def test_ok_false_observe_not_business_rejected(self):
        tr = classify_skill_output(
            text=SAMPLE_STDOUT,
            exit_code=0,
            skill_name="playwright-skill",
            command=(
                "const CASES=[613,612]; console.log('CASE_613_DONE status=blocked');\n"
                "await admin.locator('button').click();"
            ),
        )
        self.assertNotEqual(tr.error_code, "business_rejected")
        self.assertEqual(tr.status, "succeeded")


class BlockedCaseAdvanceDbTests(TestCase):
    def _task_facts(self):
        facts = {
            "playbook_id": "testcase_execute",
            "query_context": {"frozen_module_id": 35},
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [613, 612, 611, 610],
                "list_module_id": 35,
                "executed_case_ids": [686, 685],
            },
            "tools_on_current_case": 16,
            "probe_without_case_completion": 2,
            "discovery_cases_progress_cleared": True,
        }
        facts = seed_execute_ledger(facts, playbook_id="testcase_execute")
        facts = sync_execute_ledger_from_discovery(facts)
        facts["execute_ledger"]["current_step"] = STEP_RUN_CASES
        facts["execute_ledger"]["login_ready"] = True
        facts["execute_ledger"]["pending_case_ids"] = [613, 612, 611, 610]
        facts["tools_on_current_case"] = 16
        facts["probe_without_case_completion"] = 2
        return facts

    def test_absorb_blocked_advances_head_and_resets_cap(self):
        facts = self._task_facts()
        out = absorb_executed_case_ids(
            facts,
            command="// CASE_BIND [613,612]",
            output=SAMPLE_STDOUT,
            tool_succeeded=False,
        )
        ledger = out.get("execute_ledger") or {}
        pending = [str(x) for x in (ledger.get("pending_case_ids") or [])]
        done = [str(x) for x in (ledger.get("completed_case_ids") or [])]
        self.assertIn("613", done)
        self.assertNotIn("613", pending)
        self.assertEqual(pending[0], "612")
        self.assertEqual(int(out.get("tools_on_current_case", -1)), 0)
        self.assertEqual(int(out.get("probe_without_case_completion", -1)), 0)
        exec_ids = [
            str(x)
            for x in ((out.get("discovery_evidence") or {}).get("executed_case_ids") or [])
        ]
        self.assertIn("613", exec_ids)

    def test_absorb_terminal_helper(self):
        facts = self._task_facts()
        out = absorb_case_terminal_outcomes(facts, output=SAMPLE_STDOUT)
        self.assertIn(
            "613",
            [str(x) for x in ((out.get("execute_ledger") or {}).get("completed_case_ids") or [])],
        )
