"""剩余缺口收口：env 唯一门 / KB 可打开入口 / rediscovery / 直调 / 异常 forced_next / 写确认。"""
from __future__ import annotations

from django.test import SimpleTestCase

from orchestrator_integration.execute_flow_guard import assess_kb_rules_satisfaction
from orchestrator_integration.execute_step_ledger import (
    FORCED_ACTION_EXECUTE_HEAD,
    STEP_RUN_CASES,
    seed_execute_ledger,
    sync_execute_ledger_from_discovery,
)
from orchestrator_integration.server_direct_execute import (
    build_platform_head_command,
    try_server_execute_pending_head,
)
from orchestrator_integration.task_orchestrator.env_readiness import (
    apply_env_readiness_unique_gate,
)
from orchestrator_integration.turn_context import (
    TURN_CONTINUE,
    PriorTaskContext,
    classify_turn_relation,
)


def _pending_facts():
    facts = {
        "playbook_id": "testcase_execute",
        "query_context": {"frozen_module_id": 14},
        "discovery_evidence": {
            "list_query_ok": True,
            "list_case_ids": [501, 502],
            "list_module_id": 14,
            "executed_case_ids": [],
        },
        "executor_channel": "platform",
    }
    facts = seed_execute_ledger(facts, playbook_id="testcase_execute")
    facts = sync_execute_ledger_from_discovery(facts)
    facts["execute_ledger"]["current_step"] = STEP_RUN_CASES
    facts["execute_ledger"]["login_ready"] = True
    facts["captcha_wait"] = {}
    return sync_execute_ledger_from_discovery(facts)


class EnvReadinessUniqueGateTests(SimpleTestCase):
    def test_ok_clears_env_blocker(self):
        facts = {
            "unique_blocker": {
                "blocker_code": "missing_capability",
                "source": "old",
            },
            "halt_agent_loop": True,
            "halt_agent_loop_reason": "missing_capability",
        }
        out = apply_env_readiness_unique_gate(
            facts, {"ok": True, "optional_missing": []}
        )
        self.assertTrue((out.get("env_readiness") or {}).get("unique_gate"))
        self.assertTrue((out.get("env_readiness") or {}).get("ok"))
        self.assertNotIn("unique_blocker", out)
        self.assertFalse(out.get("halt_agent_loop"))

    def test_fail_owns_unique_blocker(self):
        out = apply_env_readiness_unique_gate(
            {"unique_blocker": {"blocker_code": "probe_stall"}},
            {
                "ok": False,
                "blocker_code": "missing_capability",
                "missing": [{"capability": "playwright"}],
                "recovery": ["安装浏览器"],
                "message": "缺能力",
            },
        )
        ub = out.get("unique_blocker") or {}
        self.assertEqual(ub.get("blocker_code"), "missing_capability")
        self.assertEqual(ub.get("source"), "env_readiness")
        self.assertTrue(out.get("halt_agent_loop"))

    def test_fail_preserves_human_wait(self):
        out = apply_env_readiness_unique_gate(
            {"unique_blocker": {"blocker_code": "waiting_user_captcha"}},
            {
                "ok": False,
                "blocker_code": "missing_capability",
                "missing": [],
                "message": "缺能力",
            },
        )
        self.assertEqual(
            (out.get("unique_blocker") or {}).get("blocker_code"),
            "waiting_user_captcha",
        )
        self.assertFalse(out.get("halt_agent_loop"))


class KbOpenableEntryTests(SimpleTestCase):
    def test_platform_text_without_url_is_miss(self):
        assess = assess_kb_rules_satisfaction(
            "测试管理平台入口 操作要点 知识库手册；未给具体 URL"
        )
        self.assertEqual(assess.get("grade"), "miss")
        self.assertFalse(assess.get("has_openable_entry"))

    def test_platform_with_url_is_partial(self):
        assess = assess_kb_rules_satisfaction(
            "测试管理平台入口 https://tm.example.com/manual 操作要点"
        )
        self.assertEqual(assess.get("grade"), "partial")
        self.assertTrue(assess.get("has_openable_entry"))


class RediscoveryPendingTests(SimpleTestCase):
    def test_rediscovery_cue_binds_continue(self):
        prior = PriorTaskContext(
            task_pk=1,
            public_task_id="t1",
            goal="跑用例",
            status="running",
            current_stage="run_or_browser",
            has_incomplete_execute_ledger=True,
        )
        rel = classify_turn_relation(
            "重新拉模块再 get_modules",
            prior=prior,
            open_count=1,
        )
        self.assertEqual(rel, TURN_CONTINUE)


class _FakeTask:
    def __init__(self, *, facts, pk=1, status="running"):
        self.facts = facts
        self.pk = pk
        self.status = status

    class objects:  # noqa: N801 — mimic Django manager
        @staticmethod
        def filter(**_kwargs):
            class _QS:
                @staticmethod
                def update(**_u):
                    return 1

            return _QS()


class ServerDirectExecuteTests(SimpleTestCase):
    def test_build_command_for_platform_head(self):
        cmd = build_platform_head_command(_pending_facts())
        self.assertIn("execute_testcase", cmd)
        self.assertIn("501", cmd)

    def test_skip_playwright_channel(self):
        facts = _pending_facts()
        facts["executor_channel"] = "playwright"
        task = _FakeTask(facts=facts, pk=1)
        out = try_server_execute_pending_head(task, invoke_tool=lambda *_a: "ok")
        self.assertTrue(out.get("skipped"))
        self.assertEqual(out.get("reason"), "playwright_channel")

    def test_invoke_and_absorb(self):
        facts = _pending_facts()
        task = _FakeTask(facts=facts, pk=99)

        def _invoke(sk, cmd):
            self.assertEqual(sk, "ui-automation")
            self.assertIn("501", cmd)
            return "CASE_501 STEP_PASS JUDGE_OK succeeded"

        out = try_server_execute_pending_head(task, invoke_tool=_invoke)
        self.assertTrue(out.get("ok"))
        self.assertEqual(str(out.get("case_id")), "501")
        self.assertIn("server_direct_execute", task.facts)


class AnomalyForcedNextTests(SimpleTestCase):
    def test_pending_schedules_consume(self):
        from orchestrator_integration.production_observability import (
            apply_anomaly_forced_next,
        )

        task = _FakeTask(facts=_pending_facts(), pk=7, status="running")
        out = apply_anomaly_forced_next(
            task,
            alerts=[{"code": "hanging_tasks", "message": "悬挂"}],
        )
        self.assertTrue(out.get("ok"))
        forced = (task.facts or {}).get("forced_next_action") or {}
        self.assertEqual(forced.get("action"), FORCED_ACTION_EXECUTE_HEAD)


class BrowserWriteConfirmTests(SimpleTestCase):
    def test_browser_page_ops_not_mutating(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            is_mutating_skill_command,
        )

        self.assertFalse(
            is_mutating_skill_command(
                "npx playwright test --grep login",
                "playwright-skill",
            )
        )
        self.assertFalse(
            is_mutating_skill_command(
                "page.click('#buy'); page.fill('#q','x')",
                "playwright-skill",
            )
        )

    def test_browser_platform_write_needs_confirm(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            is_mutating_skill_command,
        )

        self.assertTrue(
            is_mutating_skill_command(
                "python loca_stude_tools.py --action add_testcase --name x",
                "playwright-skill",
            )
        )
        self.assertTrue(
            is_mutating_skill_command(
                "await page.click('#checkout'); placeOrder()",
                "playwright-skill",
            )
        )
