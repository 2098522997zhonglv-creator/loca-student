"""双通道 / 进度口径 / CTA / pending_ref 缓存。"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from orchestrator_integration.blocker_cta import resolve_blocker_cta
from orchestrator_integration.execute_flow_guard import (
    reject_platform_execute_if_unavailable,
    switch_executor_channel_to_playwright,
)
from orchestrator_integration.execute_step_ledger import (
    STEP_RUN_CASES,
    assert_execute_step_allowed,
    executor_channel,
    format_playwright_batch_template,
    seed_execute_ledger,
    sync_execute_ledger_from_discovery,
)


class DualChannelSimpleTests(SimpleTestCase):
    def _facts(self):
        facts = {
            "playbook_id": "testcase_execute",
            "query_context": {"frozen_module_id": 14},
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [201, 202, 203, 204],
                "list_module_id": 14,
            },
        }
        facts = seed_execute_ledger(facts, playbook_id="testcase_execute")
        facts = sync_execute_ledger_from_discovery(facts)
        facts["execute_ledger"]["current_step"] = STEP_RUN_CASES
        facts["execute_ledger"]["login_ready"] = True
        facts["captcha_wait"] = {}
        return sync_execute_ledger_from_discovery(facts)

    def test_switch_sets_playwright_channel_and_template(self):
        facts = switch_executor_channel_to_playwright(self._facts())
        self.assertEqual(executor_channel(facts), "playwright")
        self.assertEqual(facts.get("executor_channel"), "playwright")
        self.assertTrue(facts.get("platform_executor_unavailable"))
        self.assertIn("CASE_201", format_playwright_batch_template(facts))
        forced = facts.get("forced_next_action") or {}
        self.assertEqual(forced.get("executor_channel"), "playwright")
        rej = assert_execute_step_allowed(
            facts,
            "python ui_automation_tools.py --action execute_testcase --testcase_id 201",
            skill_name="ui-automation",
        )
        self.assertIsNotNone(rej)
        self.assertEqual(rej["reason"], "execute_step_channel_playwright")
        # 显式绑定批跑放行
        ok = assert_execute_step_allowed(
            facts,
            "// CASE_201 CASE_202\nawait page.goto('https://admin.example/')",
            skill_name="playwright-skill",
        )
        self.assertIsNone(ok)

    def test_reject_still_blocks_platform_execute(self):
        facts = switch_executor_channel_to_playwright(self._facts())
        body = reject_platform_execute_if_unavailable(
            facts,
            command="--action execute_testcase --testcase_id 201",
        )
        self.assertIsNotNone(body)
        self.assertIn("platform_executor_unavailable", body)

    def test_cta_mapping(self):
        cta = resolve_blocker_cta(
            blocker_code="identical_failure_cap",
            facts=self._facts(),
        )
        self.assertEqual(cta.get("cta"), "execute_head")
        self.assertEqual(cta.get("next_case_id"), "201")
        pw = resolve_blocker_cta(
            blocker_code="platform_executor_unavailable",
            facts=switch_executor_channel_to_playwright(self._facts()),
        )
        self.assertEqual(pw.get("cta"), "playwright_batch")


class ProgressCoverageDbTests(TestCase):
    def test_public_progress_prefers_case_coverage(self):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask
        from orchestrator_integration.task_state_closure import public_progress_view

        User = get_user_model()
        user = User.objects.create_user(username="dcp_0", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id="dcp-sess", title="dcp"
        )
        facts = {
            "playbook_id": "testcase_execute",
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [11, 12, 13, 14, 15],
                "executed_case_ids": [11, 12],
                "list_case_count_parsed": 5,
            },
            "structured_results": {
                "checkpoint_passed": 1,
                "checkpoint_total": 1,
                "checkpoint_all_passed": False,
            },
        }
        task = AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id="dcp000001",
            goal="模块回归",
            status="running",
            current_stage="run_or_browser",
            stage_plan=[{"stage_id": "run_or_browser"}],
            auth_scope={},
            facts=facts,
            budget={
                "max_tool_actions": 96,
                "used_tool_actions": 40,
                "expected_business_steps": 1,
                "completed_business_steps": 1,
            },
        )
        view = public_progress_view(task)
        self.assertEqual(view["business_progress"]["source"], "module_case_coverage")
        self.assertEqual(view["business_progress"]["completed"], 2)
        self.assertEqual(view["business_progress"]["expected"], 5)
        self.assertEqual(view["business_progress"]["text"], "2/5")
        self.assertEqual(
            (view.get("primary_cta") or {}).get("cta"),
            "execute_head",
        )


class WritePendingCacheTests(SimpleTestCase):
    def test_stash_survives_memory_clear_via_cache(self):
        from orchestrator_integration import write_confirmation as wc

        ref = wc.stash_pending_commands(
            {"skill_name": "loca-stude", "command": "add_testcase --title x"}
        )
        # 清空进程内
        with wc._pending_ref_lock:
            wc._pending_ref_store.pop(ref, None)
        got = wc.take_stashed_pending(ref)
        self.assertIsNotNone(got)
        self.assertEqual(got.get("command"), "add_testcase --title x")
