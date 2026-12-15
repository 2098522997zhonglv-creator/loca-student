"""模块覆盖未完成 vs claim_insufficient / 进度 1/1 矛盾。"""
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase


class BrowserClaimObservedTests(SimpleTestCase):
    def test_ok_goto_and_screenshot_count_as_observed(self):
        from orchestrator_integration.result_evidence_delivery import (
            CLAIM_EXECUTED,
            CLAIM_OBSERVED,
            classify_claim_level,
        )

        level = classify_claim_level(
            tool_name="playwright-skill",
            step_status="succeeded",
            structured={"status": "succeeded", "summary": "OK_GOTO: https://x/#/login"},
            evidence={
                "screenshot_path": "/tmp/probe_state.png",
                "page_url": "https://callie-us-test.example/",
            },
        )
        self.assertEqual(level, CLAIM_OBSERVED)
        self.assertNotEqual(level, CLAIM_EXECUTED)


class ModuleCoverageGateTests(TestCase):
    def _task(self):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"cov_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"cov-sess-{n}", title="cov"
        )
        return AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id=f"cov{n:08d}",
            goal="常规品多语言回归",
            status="running",
            current_stage="run_or_browser",
            stage_plan=[
                {
                    "stage_id": "run_or_browser",
                    "completion_checks": ["浏览器执行模块用例"],
                }
            ],
            facts={
                "discovery_evidence": {
                    "list_case_ids": list(range(600, 620)),
                    "list_case_count_parsed": 20,
                    "executed_case_ids": [],
                }
            },
            budget={
                "max_tool_actions": 96,
                "used_tool_actions": 29,
                "expected_business_steps": 1,
                "completed_business_steps": 1,
            },
        )

    def test_coverage_incomplete_blocks_complete_and_aligns_budget(self):
        from orchestrator_integration.result_evidence_delivery import (
            gate_completion_on_evidence,
        )

        task = self._task()
        gated = gate_completion_on_evidence(task, {"ok": True, "reasons": []})
        task.refresh_from_db()
        acc = gated.get("acceptance") or {}
        self.assertFalse(gated.get("ok"))
        self.assertFalse(acc.get("ok"))
        reasons = "；".join(acc.get("reasons") or [])
        self.assertIn("模块用例覆盖未完成", reasons)
        self.assertNotIn("claim_insufficient", reasons)
        codes = {
            str((b or {}).get("blocker_code") or "")
            for b in (acc.get("blockers") or [])
            if isinstance(b, dict)
        }
        self.assertIn("module_case_coverage_incomplete", codes)
        self.assertNotIn("missing_evidence", codes)
        self.assertGreaterEqual(int((task.budget or {}).get("expected_business_steps") or 0), 20)
        self.assertEqual(
            int((task.budget or {}).get("completed_business_steps", -1)), 0
        )

    def test_missing_evidence_signal_when_coverage_incomplete(self):
        from orchestrator_integration.final_response_policy import (
            task_signals_missing_evidence,
        )

        task = self._task()
        self.assertTrue(task_signals_missing_evidence(task))
