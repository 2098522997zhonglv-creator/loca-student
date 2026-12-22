"""续跑：清除无进展粘滞 + 强制补登；裸「继续」≠ 写入授权。"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase, SimpleTestCase


class BareContinueNotWriteApprovalTests(SimpleTestCase):
    def test_bare_continue_is_not_write_approval(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            detect_user_write_approval,
        )

        for text in ("继续", "继续执行", "请继续", "接着", "继续吧", "继续跑"):
            self.assertFalse(detect_user_write_approval(text), text)

    def test_continue_with_write_verb_still_approves(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            detect_user_write_approval,
        )

        self.assertTrue(detect_user_write_approval("继续更新"))
        self.assertTrue(detect_user_write_approval("接着改"))


class SessionLoginRequiredLedgerTests(SimpleTestCase):
    def test_require_session_relogin_blocks_login_ready(self):
        from orchestrator_integration.execute_step_ledger import (
            STEP_LOGIN_READY,
            absorb_command_into_ledger,
            require_session_relogin,
            seed_execute_ledger,
            sync_execute_ledger_from_discovery,
        )

        facts = seed_execute_ledger(
            {
                "query_context": {"frozen_module_id": 42},
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [671, 672],
                },
            },
            playbook_id="testcase_execute",
        )
        facts = sync_execute_ledger_from_discovery(facts)
        facts = require_session_relogin(facts, reason="resume_idle")
        self.assertTrue(facts.get("session_login_required"))
        self.assertFalse(facts["execute_ledger"]["login_ready"])
        self.assertEqual(facts["execute_ledger"]["current_step"], STEP_LOGIN_READY)

        # about:blank（idle 重建会话）→ 强制补登
        facts = absorb_command_into_ledger(
            facts,
            command="console.log(page.url())",
            skill_name="playwright-skill",
            tool_succeeded=True,
            page_url="about:blank",
            summary="URL=about:blank",
        )
        self.assertTrue(facts.get("session_login_required"))
        self.assertFalse(facts["execute_ledger"]["login_ready"])

        # 观测到 /login → 仍强制补登
        facts = absorb_command_into_ledger(
            facts,
            command="await page.goto('https://x/#/home')",
            skill_name="playwright-skill",
            tool_succeeded=True,
            page_url="https://x/#/login?x=1",
            summary="CUR_URL=https://x/#/login",
        )
        self.assertTrue(facts.get("session_login_required"))
        self.assertFalse(facts["execute_ledger"]["login_ready"])

        # 断言成功且离开 login → ready
        facts = absorb_command_into_ledger(
            facts,
            command="console.log('JUDGE_D03 ok')",
            skill_name="playwright-skill",
            tool_succeeded=True,
            page_url="https://x/#/home?viewId=1",
            summary="JUDGE_D03 清空=true\nENTRY_VISIBILITY:{}",
        )
        self.assertFalse(facts.get("session_login_required"))
        self.assertTrue(facts["execute_ledger"]["login_ready"])


class ClearNoProgressStallOnResumeTests(TestCase):
    def _task(self, **kwargs):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"rlp_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"rlp-sess-{n}", title="rlp"
        )
        defaults = dict(
            session=chat,
            user=user,
            public_task_id=f"rlp{n:08d}",
            goal="执行 SKU 素材库虚拟视图模块用例",
            status="blocked",
            current_stage="query_cases",
            stage_plan=[
                {"stage_id": "query_cases"},
                {"stage_id": "run_or_browser"},
            ],
            facts={
                "playbook_id": "testcase_execute",
                "tools_since_business_progress": 19,
                "tools_since_stage_progress": 8,
                "unique_blocker": {
                    "blocker_code": "no_business_progress_threshold",
                    "wait_kind": "same_stage_no_progress",
                },
                "halt_agent_loop": True,
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [676, 675, 674],
                    "list_module_id": 42,
                    "first_case_id": 676,
                },
                "query_context": {"frozen_module_id": 42, "module_id": 42},
                "task_plan": {
                    "nodes": [
                        {"node_id": "query_cases", "status": "active"},
                        {"node_id": "run_or_browser", "status": "pending"},
                    ]
                },
            },
            budget={
                "max_tool_actions": 200,
                "used_tool_actions": 26,
                "expected_business_steps": 3,
                "completed_business_steps": 0,
            },
        )
        defaults.update(kwargs)
        return AgentTask.objects.create(**defaults)

    def test_resume_clears_stall_when_status_still_running(self):
        """线上常见：halt+unique_blocker 已落，但 status 仍为 running/awaiting_approval。"""
        from orchestrator_integration.runtime.task_store import TaskStore

        task = self._task(status="awaiting_approval")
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
        self.assertEqual(out.status, "running")
        self.assertFalse(facts.get("unique_blocker"))
        self.assertEqual(int(facts.get("tools_since_business_progress", -1)), 0)
        self.assertTrue(facts.get("session_login_required"))
        self.assertTrue((facts.get("resume_plan") or {}).get("stall_cleared"))

    def test_resume_clears_stall_and_requires_login(self):
        from orchestrator_integration.execution_loop_control import (
            attempt_blocker_recovery,
        )

        task = self._task()
        out = attempt_blocker_recovery(task)
        task.refresh_from_db()
        facts = dict(task.facts or {})
        self.assertTrue(out.get("ok"), out)
        self.assertIn(out.get("action"), {"cleared_stall", "advanced"})
        self.assertEqual(task.status, "running")
        self.assertFalse(facts.get("unique_blocker"))
        self.assertEqual(int(facts.get("tools_since_business_progress", -1)), 0)
        self.assertEqual(int(facts.get("tools_since_stage_progress", -1)), 0)
        self.assertTrue(facts.get("session_login_required"))
        self.assertTrue(facts.get("resume_cleared_no_progress"))

    def test_resume_clears_degraded_draft_when_preview_exists(self):
        from orchestrator_integration.execution_loop_control import (
            attempt_blocker_recovery,
        )

        task = self._task(
            status="running",
            current_stage="run_or_browser",
            facts={
                "playbook_id": "testcase_execute",
                "unique_blocker": {
                    "blocker_code": "degraded_draft",
                    "wait_kind": "degraded_draft",
                },
                "halt_agent_loop": True,
                "halt_agent_loop_reason": "degraded_draft",
                "preview_entry": {
                    "url": "https://admin.example/#/goods-preview?id=264370",
                    "product_id": 264370,
                },
                "forced_next_action": {"action": "assert_on_preview"},
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [671],
                },
            },
        )
        out = attempt_blocker_recovery(task)
        task.refresh_from_db()
        facts = dict(task.facts or {})
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out.get("action"), "cleared_stall")
        self.assertFalse(facts.get("unique_blocker"))
        self.assertFalse(facts.get("halt_agent_loop"))
        self.assertFalse(facts.get("session_login_required"))
        self.assertTrue(facts.get("resume_skipped_forced_relogin"))
        self.assertFalse(out.get("session_login_required"))

    def test_playwright_judge_resets_progress_counters(self):
        from orchestrator_integration.execution_loop_control import note_tool_outcome

        task = self._task(status="running")
        facts = dict(task.facts or {})
        facts.pop("unique_blocker", None)
        facts["halt_agent_loop"] = False
        facts["tools_since_business_progress"] = 7
        facts["tools_since_stage_progress"] = 7
        task.facts = facts
        task.save(update_fields=["facts", "status", "updated_at"])

        note_tool_outcome(
            task,
            skill_name="playwright-skill",
            command="console.log('JUDGE_D03')",
            status="succeeded",
            summary="JUDGE_D03 清空=true\nURL=https://x/#/home?viewId=1",
        )
        task.refresh_from_db()
        facts = dict(task.facts or {})
        self.assertEqual(int(facts.get("tools_since_business_progress", -1)), 0)
        self.assertEqual(int(facts.get("tools_since_stage_progress", -1)), 0)

    def _deferred_mount_task(self, code: str):
        return self._task(
            status="blocked",
            current_stage="run_or_browser",
            facts={
                "playbook_id": "testcase_execute",
                "executor_mounted": True,
                "tools_since_business_progress": 12,
                "tools_since_stage_progress": 12,
                "unique_blocker": {
                    "blocker_code": code,
                    "wait_kind": code,
                    "reasons": [
                        "执行能力未就绪，本轮未完成业务执行；任务保持未完成，由服务端恢复执行。"
                    ],
                },
                "halt_agent_loop": True,
                "halt_agent_loop_reason": code,
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [686, 685, 684],
                    "list_module_id": 42,
                },
                "query_context": {"frozen_module_id": 42, "module_id": 42},
            },
            budget={
                "max_tool_actions": 144,
                "used_tool_actions": 73,
                "expected_business_steps": 2,
                "completed_business_steps": 1,
            },
        )

    def test_continue_clears_assistant_deferred_executor_mount(self):
        """d3d1c7f：上轮甩给用户「继续」后，再说继续不得 keep_blocked 短路。"""
        from orchestrator_integration.execution_loop_control import (
            attempt_blocker_recovery,
        )

        task = self._deferred_mount_task("assistant_deferred_executor_mount")
        out = attempt_blocker_recovery(task)
        task.refresh_from_db()
        facts = dict(task.facts or {})
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out.get("action"), "cleared_stall")
        self.assertEqual(task.status, "running")
        self.assertFalse(facts.get("unique_blocker"))
        self.assertFalse(facts.get("halt_agent_loop"))
        self.assertEqual(int(facts.get("tools_since_business_progress", -1)), 0)

    def test_continue_clears_budget_exhausted_after_deferral(self):
        from orchestrator_integration.execution_loop_control import (
            attempt_blocker_recovery,
        )

        task = self._deferred_mount_task(
            "execution_budget_exhausted_no_progress"
        )
        out = attempt_blocker_recovery(task)
        task.refresh_from_db()
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out.get("action"), "cleared_stall")
        self.assertEqual(task.status, "running")
        self.assertFalse((task.facts or {}).get("unique_blocker"))

    def test_apply_resume_scope_continue_after_deferred_mount(self):
        from orchestrator_integration.runtime.task_store import TaskStore

        task = self._deferred_mount_task("assistant_deferred_executor_mount")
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
        recovery = dict(facts.get("last_blocker_recovery") or {})
        self.assertEqual(out.status, "running")
        self.assertFalse(facts.get("unique_blocker"))
        self.assertNotEqual(recovery.get("action"), "keep_blocked")
        self.assertIn(recovery.get("action"), {"cleared_stall", "advanced"})
