"""sticky assertion_failed 续跑不得一步 KB 后硬停（2026-12-16 日志）。"""
from __future__ import annotations

from types import SimpleNamespace

from django.test import SimpleTestCase
from django.utils import timezone


class StickyAssertionResumeTests(SimpleTestCase):
    def test_should_skip_stale_assertion_halt(self):
        from orchestrator_integration.preview_entry import should_skip_astream_halt

        self.assertTrue(
            should_skip_astream_halt(
                halt_flag=True,
                halt_reason="assertion_failed",
                blocker_code="assertion_failed",
                facts={
                    "unique_blocker": {"blocker_code": "assertion_failed"},
                    "platform_executor_unavailable": {"reason": "actuator_missing"},
                },
            )
        )
        self.assertTrue(
            should_skip_astream_halt(
                halt_flag=True,
                halt_reason="assertion_failed",
                blocker_code="assertion_failed",
                facts={"unique_blocker": {"blocker_code": "assertion_failed"}},
            )
        )
        self.assertFalse(
            should_skip_astream_halt(
                halt_flag=True,
                halt_reason="assertion_failed",
                blocker_code="assertion_failed",
                facts={
                    "unique_blocker": {
                        "blocker_code": "assertion_failed",
                        "assertions": [
                            {
                                "name": "title",
                                "passed": False,
                                "expected": "A",
                                "actual": "B",
                            }
                        ],
                    }
                },
            )
        )

    def test_attempt_recovery_clears_assertion_failed(self):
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
            pk=268,
            public_task_id="47099799f97c",
            current_stage="run_or_browser",
            status="running",
            error_message="",
            facts={
                "playbook_id": "testcase_execute",
                "business_check_status": "passed",
                "halt_agent_loop": True,
                "halt_agent_loop_reason": "assertion_failed",
                "unique_blocker": {
                    "blocker_code": "assertion_failed",
                    "wait_kind": "assertion_failed",
                },
                "platform_executor_unavailable": {
                    "reason": "actuator_missing_runtime",
                },
            },
            acceptance={},
            budget={},
            updated_at=timezone.now(),
        )
        out = attempt_blocker_recovery(task)
        self.assertTrue(out.get("ok"))
        self.assertEqual(out.get("action"), "cleared_stall")
        fx = saved.get("facts") or task.facts
        self.assertFalse(fx.get("halt_agent_loop"))
        self.assertNotIn("unique_blocker", fx)
