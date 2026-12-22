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
    _store: dict = {}

    def __init__(self, *, facts, pk=1, status="running", budget=None):
        self.facts = facts
        self.pk = pk
        self.status = status
        self.budget = dict(
            budget
            or {"used_tool_actions": 0, "max_tool_actions": 96, "reserved_tool_actions": 0}
        )
        self.public_task_id = f"pub-{pk}"
        type(self)._store[pk] = self

    class objects:  # noqa: N801 — mimic Django manager
        @staticmethod
        def filter(**kwargs):
            task = None
            if "pk" in kwargs:
                task = _FakeTask._store.get(kwargs["pk"])
            class _QS:
                def only(self, *_a):
                    return self

                def first(self):
                    return task

                @staticmethod
                def update(**u):
                    if task is not None:
                        if "facts" in u:
                            task.facts = u["facts"]
                        if "budget" in u:
                            task.budget = u["budget"]
                    return 1

            return _QS()


class ServerDirectExecuteTests(SimpleTestCase):
    def setUp(self):
        _FakeTask._store.clear()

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
            # 模拟工具路径已扣预算
            task.budget["used_tool_actions"] = 1
            return "CASE_501 STEP_PASS JUDGE_OK succeeded"

        out = try_server_execute_pending_head(task, invoke_tool=_invoke)
        self.assertTrue(out.get("ok"))
        self.assertEqual(str(out.get("case_id")), "501")
        self.assertIn("server_direct_execute", task.facts)
        budget = out.get("budget") or {}
        self.assertTrue(budget.get("charged"))
        self.assertEqual(int(budget.get("used") or 0), 1)
        self.assertFalse(budget.get("charged_now"))

    def test_missing_actuator_is_not_direct_success(self):
        """849cfcf：无执行器的失败输出不能记成 server_direct_execute ok。"""
        facts = _pending_facts()
        task = _FakeTask(facts=facts, pk=77)
        failure = (
            "命令失败 exit_code=1: 没有可用的执行器，请先启动执行器服务\n\n"
            "命令执行失败 (退出码: 1)\n"
            "获取当前用户信息成功，原始数据: {'status': 'success'}\n"
            "成功获取当前用户信息: ID=2, 用户名=admin\n"
            "{\n  \"status\": \"error\",\n"
            "  \"message\": \"没有可用的执行器，请先启动执行器服务\"\n}"
        )

        out = try_server_execute_pending_head(
            task, invoke_tool=lambda *_a: failure
        )
        self.assertFalse(out.get("ok"))
        self.assertEqual(str(out.get("case_id")), "501")
        executed = (
            (task.facts.get("discovery_evidence") or {}).get("executed_case_ids") or []
        )
        self.assertNotIn(501, executed)
        self.assertFalse((task.facts.get("server_direct_execute") or {}).get("ok"))

    def test_align_charges_when_invoke_did_not(self):
        from orchestrator_integration.server_direct_execute import (
            align_budget_after_server_direct,
        )

        task = _FakeTask(
            facts=_pending_facts(),
            pk=3,
            budget={
                "used_tool_actions": 4,
                "max_tool_actions": 96,
                "reserved_tool_actions": 0,
            },
        )

        def _fake_consume(t, tool_steps=1, **_k):
            t.budget["used_tool_actions"] = int(t.budget["used_tool_actions"]) + tool_steps
            return True, "ok"

        import orchestrator_integration.agent_runtime as ar

        prev = ar.consume_budget
        ar.consume_budget = _fake_consume
        try:
            out = align_budget_after_server_direct(
                task, soft_ok=True, used_before=4
            )
        finally:
            ar.consume_budget = prev
        self.assertTrue(out.get("charged_now"))
        self.assertEqual(int(out.get("used") or 0), 5)
        self.assertTrue(out.get("has_budget"))


class AnomalyForcedNextTests(SimpleTestCase):
    def setUp(self):
        _FakeTask._store.clear()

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

    def test_batch_applies_multiple_samples(self):
        from unittest import mock

        from orchestrator_integration.production_observability import (
            apply_anomaly_forced_next_batch,
        )

        t1 = _FakeTask(facts=_pending_facts(), pk=11)
        t2 = _FakeTask(facts=_pending_facts(), pk=12)
        t3 = _FakeTask(facts=_pending_facts(), pk=13)

        def _resolve(public_task_id=None, pk=None):
            class _Chain:
                def first(self_inner):
                    if public_task_id:
                        for t in (t1, t2, t3):
                            if t.public_task_id == str(public_task_id):
                                return t
                    if pk is not None:
                        return _FakeTask._store.get(pk)
                    return None

            return _Chain()

        class _Mgr:
            def filter(self, **kwargs):
                return _resolve(
                    public_task_id=kwargs.get("public_task_id"),
                    pk=kwargs.get("pk"),
                )

        with mock.patch(
            "orchestrator_integration.models.AgentTask.objects", _Mgr()
        ), mock.patch(
            "orchestrator_integration.production_observability._append_audit",
            lambda *a, **k: None,
        ):
            out = apply_anomaly_forced_next_batch(
                ["pub-11", "pub-11", "pub-12", "pub-13", "missing"],
                alerts=[{"code": "hanging_tasks", "message": "悬挂"}],
                limit=10,
                audit=True,
            )
        self.assertEqual(out.get("applied_count"), 3)
        self.assertEqual(out.get("skipped_count"), 1)
        ids = {a["task_id"] for a in out.get("applied") or []}
        self.assertEqual(ids, {"pub-11", "pub-12", "pub-13"})
        for t in (t1, t2, t3):
            self.assertEqual(
                (t.facts.get("forced_next_action") or {}).get("action"),
                FORCED_ACTION_EXECUTE_HEAD,
            )

    def test_batch_respects_limit(self):
        from unittest import mock

        from orchestrator_integration.production_observability import (
            apply_anomaly_forced_next_batch,
        )

        tasks = [_FakeTask(facts=_pending_facts(), pk=i) for i in range(20, 25)]

        class _Mgr:
            def filter(self, **kwargs):
                class _Chain:
                    def first(self_inner):
                        pid = kwargs.get("public_task_id")
                        for t in tasks:
                            if t.public_task_id == str(pid):
                                return t
                        return None

                return _Chain()

        with mock.patch(
            "orchestrator_integration.models.AgentTask.objects", _Mgr()
        ), mock.patch(
            "orchestrator_integration.production_observability._append_audit",
            lambda *a, **k: None,
        ):
            out = apply_anomaly_forced_next_batch(
                [t.public_task_id for t in tasks],
                alerts=[{"code": "hanging_tasks"}],
                limit=2,
                audit=False,
            )
        self.assertEqual(out.get("applied_count"), 2)
        self.assertEqual(out.get("limit"), 2)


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
