"""隔夜「继续」墙钟重置 + helpers.screenshot 别名 + platform_read 探针帽放行。"""
from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone


class ResetEvidenceProgressClockTests(TestCase):
    def _task(self, **kwargs):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"bch_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"bch-sess-{n}", title="bch"
        )
        defaults = dict(
            session=chat,
            user=user,
            public_task_id=f"bch{n:08d}",
            goal="继续",
            status="blocked",
            current_stage="run_or_browser",
            stage_plan=[
                {"stage_id": "query_cases"},
                {"stage_id": "run_or_browser"},
            ],
            facts={
                "playbook_id": "testcase_execute",
                "tools_since_business_progress": 4,
                "tools_since_evidence_progress": 4,
                "last_evidence_signature": "sig-old",
                "last_evidence_progress_at": (
                    timezone.now() - timedelta(seconds=83338)
                ).isoformat(),
                "same_call_no_evidence": {
                    "fingerprint": "fp",
                    "streak": 3,
                },
                "unique_blocker": {
                    "blocker_code": "no_evidence_progress",
                    "wait_kind": "no_progress_wall_clock",
                },
                "halt_agent_loop": True,
                "halt_agent_loop_reason": "no_evidence_progress",
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [671],
                },
            },
            budget={
                "max_tool_actions": 200,
                "used_tool_actions": 40,
                "expected_business_steps": 3,
                "completed_business_steps": 0,
            },
        )
        defaults.update(kwargs)
        return AgentTask.objects.create(**defaults)

    def test_attempt_recovery_clears_no_evidence_and_resets_wall(self):
        from orchestrator_integration.execution_loop_control import (
            attempt_blocker_recovery,
            note_tool_outcome,
        )

        task = self._task()
        out = attempt_blocker_recovery(task)
        task.refresh_from_db()
        facts = dict(task.facts or {})
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out.get("action"), "cleared_stall")
        self.assertFalse(facts.get("unique_blocker"))
        self.assertFalse(facts.get("halt_agent_loop"))
        self.assertEqual(int(facts.get("tools_since_evidence_progress", -1)), 0)
        self.assertEqual(
            int((facts.get("same_call_no_evidence") or {}).get("streak") or 0), 0
        )
        # 签名保留；墙钟时间已刷新到近时
        self.assertEqual(facts.get("last_evidence_signature"), "sig-old")
        last_at = facts.get("last_evidence_progress_at") or ""
        self.assertTrue(last_at)
        # 续跑后 blank recon 不应立刻被 8 万秒墙钟拦死
        out2 = note_tool_outcome(
            task,
            skill_name="playwright-skill",
            command="// recon blank\nconsole.log(page.url())",
            status="failed",
            summary="page_session_lost: about:blank",
            error_code="browser_script_error",
            operation_id="recon1",
        )
        self.assertFalse(out2.get("block"), out2)

    def test_apply_resume_scope_resets_wall_without_blocker(self):
        from orchestrator_integration.runtime.task_store import TaskStore

        task = self._task(
            status="running",
            facts={
                "playbook_id": "testcase_execute",
                "tools_since_evidence_progress": 4,
                "last_evidence_signature": "sig-keep",
                "last_evidence_progress_at": (
                    timezone.now() - timedelta(seconds=90000)
                ).isoformat(),
                "same_call_no_evidence": {"streak": 2},
            },
        )
        store = TaskStore()
        out = store.apply_resume_scope(
            task,
            goal="继续",
            relation="continue",
            continue_like=True,
            auth_scope=None,
            commission=None,
        )
        out.refresh_from_db()
        facts = dict(out.facts or {})
        self.assertEqual(int(facts.get("tools_since_evidence_progress", -1)), 0)
        self.assertEqual(facts.get("last_evidence_signature"), "sig-keep")
        self.assertEqual(
            int((facts.get("same_call_no_evidence") or {}).get("streak") or 0), 0
        )


class PlatformReadProbeCapTests(TestCase):
    def _task(self, **kwargs):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask
        from orchestrator_integration.execute_step_ledger import (
            STEP_RUN_CASES,
            seed_execute_ledger,
            sync_execute_ledger_from_discovery,
        )

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"prp_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"prp-sess-{n}", title="prp"
        )
        facts = seed_execute_ledger(
            {
                "playbook_id": "platform_read",
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [615, 616],
                },
                "query_context": {"frozen_module_id": 35},
                "probe_without_case_completion": 6,
                "tools_on_current_case": 6,
            },
            playbook_id="platform_read",
        )
        facts = sync_execute_ledger_from_discovery(facts)
        led = dict(facts.get("execute_ledger") or {})
        led["enabled"] = True
        led["current_step"] = STEP_RUN_CASES
        led["login_ready"] = True
        led["pending_case_ids"] = [615, 616]
        facts["execute_ledger"] = led
        defaults = dict(
            session=chat,
            user=user,
            public_task_id=f"prp{n:08d}",
            goal="查看常规品多语言回归已有用例并逛页补场景",
            status="running",
            current_stage="verify_deliver",
            facts=facts,
            budget={
                "max_tool_actions": 200,
                "used_tool_actions": 20,
                "expected_business_steps": 2,
                "completed_business_steps": 0,
            },
        )
        defaults.update(kwargs)
        return AgentTask.objects.create(**defaults)

    def test_platform_read_does_not_block_on_probe_cap(self):
        from orchestrator_integration.execution_loop_control import (
            note_tool_outcome,
            reject_tools_over_case_cap,
        )

        task = self._task()
        reject = reject_tools_over_case_cap(
            dict(task.facts or {}),
            skill_name="playwright-skill",
            command="await page.$$eval('button', els => els.map(e => e.innerText))",
        )
        self.assertIsNone(reject)
        out = note_tool_outcome(
            task,
            skill_name="playwright-skill",
            command="await page.$$eval('button', els => els.map(e => e.innerText))",
            status="succeeded",
            summary="menus listed",
            operation_id="probe-ui",
        )
        self.assertFalse(out.get("block"), out)
        self.assertNotEqual(
            out.get("blocker_code"), "probe_without_case_completion"
        )


class HelpersScreenshotAliasTests(SimpleTestCase):
    def test_helpers_exports_screenshot(self):
        from pathlib import Path

        helpers_path = (
            Path(__file__).resolve().parents[2]
            / "bundled_skills"
            / "playwright-skill"
            / "lib"
            / "helpers.js"
        )
        # 仓库根在 backend 的上一级
        if not helpers_path.exists():
            helpers_path = (
                Path(__file__).resolve().parents[3]
                / "bundled_skills"
                / "playwright-skill"
                / "lib"
                / "helpers.js"
            )
        text = helpers_path.read_text(encoding="utf-8")
        self.assertIn("async function screenshot(", text)
        self.assertIn("screenshot,", text)
        server = (
            Path(__file__).resolve().parent
            / "builtin_tools"
            / "playwright_persistent_server.js"
        )
        srv = server.read_text(encoding="utf-8")
        self.assertIn("helpers.screenshot", srv)
