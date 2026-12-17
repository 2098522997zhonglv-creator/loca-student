"""上轮 acceptance_failed 粘滞不得在「继续」一步断言通过后掐 astream。"""
from __future__ import annotations

from types import SimpleNamespace

from django.test import SimpleTestCase
from django.utils import timezone


class AcceptanceFailedStickyHaltTests(SimpleTestCase):
    def test_should_skip_acceptance_failed_when_business_passed(self):
        from orchestrator_integration.preview_entry import should_skip_astream_halt

        self.assertTrue(
            should_skip_astream_halt(
                halt_flag=True,
                halt_reason="acceptance_failed",
                blocker_code="acceptance_failed",
                facts={"business_check_status": "passed"},
            )
        )
        self.assertTrue(
            should_skip_astream_halt(
                halt_flag=True,
                halt_reason="acceptance_failed",
                blocker_code="acceptance_failed",
                facts={
                    "tool_execution_status": "succeeded",
                    "business_check_reason": "assertions_passed",
                    "business_assertions": [
                        {"name": "en_gb_switch_applied", "passed": True}
                    ],
                },
            )
        )
        self.assertFalse(
            should_skip_astream_halt(
                halt_flag=True,
                halt_reason="acceptance_failed",
                blocker_code="acceptance_failed",
                facts={"business_check_status": "pending"},
            )
        )

    def test_remember_check_clears_acceptance_failed_sticky(self):
        from orchestrator_integration.preview_entry import remember_check_status

        sticky = {
            "halt_agent_loop": True,
            "halt_agent_loop_reason": "acceptance_failed",
            "unique_blocker": {
                "blocker_code": "acceptance_failed",
                "reasons": ["业务拒绝不得记为成功"],
            },
            "business_check_status": "pending",
        }
        cleared = remember_check_status(
            sticky,
            tool_status="succeeded",
            business_passed=True,
            assertions=[
                {
                    "name": "en_gb_switch_applied",
                    "expected": "英式英语",
                    "actual": "英式英语",
                    "passed": True,
                }
            ],
            stage="run_or_browser",
        )
        self.assertEqual(cleared.get("business_check_status"), "passed")
        self.assertNotIn("unique_blocker", cleared)
        self.assertFalse(cleared.get("halt_agent_loop"))
        self.assertNotIn("halt_agent_loop_reason", cleared)

    def test_continue_clears_acceptance_failed_on_resume(self):
        from orchestrator_integration.execution_loop_control import (
            attempt_blocker_recovery,
        )
        import orchestrator_integration.execution_loop_control as elc

        saved = {}

        def _fake_save(t, facts):
            saved["facts"] = dict(facts)
            t.facts = dict(facts)

        elc._save_facts = _fake_save  # type: ignore[attr-defined]

        task = SimpleNamespace(
            pk=271,
            public_task_id="c0a34b8a17fd",
            current_stage="run_or_browser",
            status="running",
            error_message="",
            facts={
                "halt_agent_loop": True,
                "halt_agent_loop_reason": "acceptance_failed",
                "unique_blocker": {
                    "blocker_code": "acceptance_failed",
                    "reasons": ["业务拒绝不得记为成功"],
                },
                "business_check_status": "passed",
            },
            acceptance={"unique_blocker_code": "acceptance_failed"},
            budget={},
            updated_at=timezone.now(),
        )
        out = attempt_blocker_recovery(task)
        self.assertTrue(out.get("ok"))
        self.assertEqual(out.get("action"), "cleared_stall")
        fx = saved.get("facts") or task.facts
        self.assertFalse(fx.get("halt_agent_loop"))
        self.assertNotIn("unique_blocker", fx)
