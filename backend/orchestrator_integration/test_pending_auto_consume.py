"""服务端同轮自动消费 pending 队首。"""
from __future__ import annotations

from django.test import SimpleTestCase

from orchestrator_integration.execute_flow_guard import absorb_executed_case_ids
from orchestrator_integration.execute_step_ledger import (
    FORCED_ACTION_EXECUTE_HEAD,
    STEP_RUN_CASES,
    bump_pending_auto_consume_attempt,
    mark_case_completed,
    mark_login_ready,
    schedule_pending_auto_consume,
    seed_execute_ledger,
    sync_execute_ledger_from_discovery,
)
from orchestrator_integration.final_response_policy import (
    should_attempt_pending_consume,
)


def _pending_facts():
    facts = {
        "playbook_id": "testcase_execute",
        "query_context": {"frozen_module_id": 14},
        "discovery_evidence": {
            "list_query_ok": True,
            "list_case_ids": [401, 402, 403],
            "list_module_id": 14,
            "executed_case_ids": [],
        },
    }
    facts = seed_execute_ledger(facts, playbook_id="testcase_execute")
    facts = sync_execute_ledger_from_discovery(facts)
    facts["execute_ledger"]["current_step"] = STEP_RUN_CASES
    facts["execute_ledger"]["login_ready"] = True
    facts["captcha_wait"] = {}
    return sync_execute_ledger_from_discovery(facts)


class SchedulePendingConsumeTests(SimpleTestCase):
    def test_schedule_sets_forced_execute_head(self):
        facts = schedule_pending_auto_consume(
            _pending_facts(), reason="unit"
        )
        forced = facts.get("forced_next_action") or {}
        self.assertEqual(forced.get("action"), FORCED_ACTION_EXECUTE_HEAD)
        self.assertEqual(str(forced.get("next_case_id")), "401")
        meta = facts.get("pending_auto_consume") or {}
        self.assertTrue(meta.get("scheduled"))
        self.assertEqual(meta.get("reason"), "unit")

    def test_mark_case_completed_schedules_next(self):
        facts = mark_case_completed(_pending_facts(), 401, login_ready=True)
        pending = list(
            (facts.get("execute_ledger") or {}).get("pending_case_ids") or []
        )
        self.assertEqual([str(x) for x in pending[:1]], ["402"])
        forced = facts.get("forced_next_action") or {}
        self.assertEqual(forced.get("action"), FORCED_ACTION_EXECUTE_HEAD)
        self.assertEqual(str(forced.get("next_case_id")), "402")

    def test_absorb_schedules_next_head(self):
        facts = absorb_executed_case_ids(
            _pending_facts(),
            command=(
                "python ui_automation_tools.py --action execute_testcase "
                "--testcase_id 401 --wait_result"
            ),
            output="CASE_401 STEP_PASS JUDGE_OK",
            tool_succeeded=True,
        )
        executed = list(
            (facts.get("discovery_evidence") or {}).get("executed_case_ids") or []
        )
        self.assertIn("401", [str(x) for x in executed])
        forced = facts.get("forced_next_action") or {}
        self.assertEqual(forced.get("action"), FORCED_ACTION_EXECUTE_HEAD)
        self.assertEqual(str(forced.get("next_case_id")), "402")

    def test_login_ready_schedules(self):
        facts = _pending_facts()
        facts["execute_ledger"]["login_ready"] = False
        facts = mark_login_ready(facts, ready=True)
        forced = facts.get("forced_next_action") or {}
        self.assertEqual(forced.get("action"), FORCED_ACTION_EXECUTE_HEAD)

    def test_human_wait_skips_schedule(self):
        facts = _pending_facts()
        facts["captcha_wait"] = {"resume_submitted": False}
        facts["unique_blocker"] = {"blocker_code": "waiting_user_captcha"}
        out = schedule_pending_auto_consume(facts, reason="should_skip")
        self.assertFalse(
            (out.get("pending_auto_consume") or {}).get("scheduled")
        )


class ShouldAttemptPendingConsumeTests(SimpleTestCase):
    def test_true_when_pending_and_budget(self):
        self.assertTrue(
            should_attempt_pending_consume(
                facts=_pending_facts(),
                executor_mounted=True,
                user_stopped=False,
                interrupt_detected=False,
                used_tool_actions=10,
                reserved_tool_actions=0,
                max_tool_actions=96,
                already_attempted=0,
            )
        )

    def test_false_when_attempts_exhausted(self):
        self.assertFalse(
            should_attempt_pending_consume(
                facts=_pending_facts(),
                executor_mounted=True,
                user_stopped=False,
                interrupt_detected=False,
                used_tool_actions=10,
                reserved_tool_actions=0,
                max_tool_actions=96,
                already_attempted=3,
            )
        )

    def test_false_on_human_wait(self):
        facts = _pending_facts()
        facts["captcha_wait"] = {"resume_submitted": False}
        facts["unique_blocker"] = {"blocker_code": "waiting_user_captcha"}
        self.assertFalse(
            should_attempt_pending_consume(
                facts=facts,
                executor_mounted=True,
                user_stopped=False,
                interrupt_detected=False,
                used_tool_actions=10,
                reserved_tool_actions=0,
                max_tool_actions=96,
            )
        )

    def test_bump_attempts(self):
        facts = bump_pending_auto_consume_attempt(_pending_facts())
        self.assertEqual(
            (facts.get("pending_auto_consume") or {}).get("turn_attempts"), 1
        )
        facts = bump_pending_auto_consume_attempt(facts)
        self.assertEqual(
            (facts.get("pending_auto_consume") or {}).get("turn_attempts"), 2
        )
