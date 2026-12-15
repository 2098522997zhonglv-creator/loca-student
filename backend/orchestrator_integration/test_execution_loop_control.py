"""执行循环护栏验收：超时先核对、同类失败封顶、无进展阻塞、fetch 阶段退出。"""

from __future__ import annotations

import json

from django.contrib.auth import get_user_model
from django.test import TestCase


class ExecutionLoopControlAcceptance(TestCase):
    RESULTS = []

    @classmethod
    def tearDownClass(cls):
        print("\n===== 执行循环护栏验收 =====")
        for row in cls.RESULTS:
            print(json.dumps(row, ensure_ascii=False))
        print("===== END =====\n")
        super().tearDownClass()

    def _record(self, case_id: str, ok: bool, detail: str):
        self.RESULTS.append({"case": case_id, "ok": ok, "detail": detail})
        self.assertTrue(ok, msg=f"{case_id}: {detail}")

    def _task(self, **kwargs):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"elc_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"elc-sess-{n}", title="elc"
        )
        defaults = dict(
            session=chat,
            user=user,
            public_task_id=f"elc{n:08d}",
            goal="常规品功能回归",
            status="running",
            current_stage="fetch_conditions",
            stage_plan=[
                {"stage_id": "fetch_conditions"},
                {"stage_id": "check_executable"},
                {"stage_id": "verify_deliver"},
            ],
            auth_scope={},
            facts={},
            budget={
                "max_tool_actions": 76,
                "used_tool_actions": 0,
                "expected_business_steps": 3,
                "completed_business_steps": 0,
            },
        )
        defaults.update(kwargs)
        return AgentTask.objects.create(**defaults)

    def test_v1_timeout_reconcile_before_side_effect_retry(self):
        """超时后须先核对；未确认前禁止副作用重做。"""
        from orchestrator_integration.execution_loop_control import (
            note_tool_outcome,
            preflight_side_effect_after_timeout,
        )
        from orchestrator_integration.reconcile import build_reconcile_plan

        task = self._task()
        plan = build_reconcile_plan(
            skill_name="playwright-skill",
            text='page.waitForEvent: Timeout 15000ms exceeded',
            status="unknown",
            structured={"retryable": True, "error_code": "timeout_unknown"},
        )
        note_tool_outcome(
            task,
            skill_name="playwright-skill",
            command="node run.js click submit",
            status="unknown",
            error_code="timeout_unknown",
            summary="Timeout 15000ms exceeded",
        )
        task.refresh_from_db()
        blocked = preflight_side_effect_after_timeout(
            task,
            skill_name="playwright-skill",
            command="node run.js click submit",
        )
        blocked_goto = preflight_side_effect_after_timeout(
            task,
            skill_name="playwright-skill",
            command="await page.goto('https://foreverygift-x-web.local.bomiv.com/k')",
        )
        allowed_read = preflight_side_effect_after_timeout(
            task,
            skill_name="playwright-skill",
            command="node run.js page_info",
        )
        allowed_title = preflight_side_effect_after_timeout(
            task,
            skill_name="playwright-skill",
            command="console.log(await page.url()); console.log(await page.title());",
        )
        self._record(
            "ELC-V1-timeout-reconcile",
            plan.get("must_reconcile") is True
            and plan.get("allow_replay") is False
            and "持久会话" in (plan.get("hint") or "")
            and blocked.get("block_execute") is True
            and blocked_goto.get("block_execute") is True
            and allowed_read.get("ok") is True
            and allowed_title.get("ok") is True
            and bool((task.facts or {}).get("pending_timeout_reconcile")),
            f"plan_reconcile={plan.get('must_reconcile')} "
            f"block_side={blocked.get('block_execute')} "
            f"block_goto={blocked_goto.get('block_execute')} "
            f"read_ok={allowed_read.get('ok')}",
        )

    def test_readonly_click_timeout_does_not_force_reconcile(self):
        from orchestrator_integration.execution_loop_control import (
            note_tool_outcome,
            preflight_side_effect_after_timeout,
        )

        task = self._task()
        note_tool_outcome(
            task,
            skill_name="playwright-skill",
            command="await page.getByText('搜索').click()",
            status="unknown",
            error_code="timeout_unknown",
            summary="Timeout 30000ms exceeded",
        )
        task.refresh_from_db()
        self.assertIsNone((task.facts or {}).get("pending_timeout_reconcile"))
        nxt = preflight_side_effect_after_timeout(
            task,
            skill_name="playwright-skill",
            command="await page.getByText('常规品').click()",
        )
        self.assertTrue(nxt.get("ok"))
        self.assertFalse(nxt.get("block_execute"))

    def test_v2_identical_failure_cap(self):
        """同类失败连续达上限 → 停止循环并记录恢复条件。"""
        from orchestrator_integration.execution_loop_control import (
            MAX_IDENTICAL_FAILURES,
            apply_loop_block,
            note_tool_outcome,
        )

        task = self._task()
        last = {}
        for _ in range(MAX_IDENTICAL_FAILURES):
            last = note_tool_outcome(
                task,
                skill_name="playwright-skill",
                command="node run.js goto https://x/p1",
                status="failed",
                error_code="timeout_unknown",
                summary="Timeout waiting for selector .buy",
            )
        self.assertTrue(last.get("block"))
        apply_loop_block(task, last)
        task.refresh_from_db()
        self._record(
            "ELC-V2-identical-cap",
            last.get("blocker_code") == "identical_failure_cap"
            and task.status == "blocked"
            and "恢复" in (last.get("recovery") or "恢复"),
            f"code={last.get('blocker_code')} status={task.status} "
            f"streak={(task.facts or {}).get('identical_failure')}",
        )

    def test_v2b_success_clears_identical_failure_cap(self):
        """熔断后换策略成功 → 清 unique_blocker，不得再掐 astream。"""
        from orchestrator_integration.execution_loop_control import (
            MAX_IDENTICAL_FAILURES,
            apply_loop_block,
            note_tool_outcome,
        )

        task = self._task(current_stage="run_or_browser")
        last = {}
        for _ in range(MAX_IDENTICAL_FAILURES):
            last = note_tool_outcome(
                task,
                skill_name="playwright-skill",
                command="node run.js assert blank",
                status="failed",
                error_code="browser_script_error",
                summary="page_session_lost: about:blank",
            )
        apply_loop_block(task, last)
        task.refresh_from_db()
        self.assertEqual(task.status, "blocked")
        self.assertEqual(
            (task.facts or {}).get("unique_blocker", {}).get("blocker_code"),
            "identical_failure_cap",
        )
        ok = note_tool_outcome(
            task,
            skill_name="playwright-skill",
            command="await page.goto('https://ps.example/#/login')",
            status="succeeded",
            summary="OK_GOTO status=200",
        )
        task.refresh_from_db()
        facts = task.facts or {}
        self.assertFalse(ok.get("already_blocked"))
        self.assertFalse(facts.get("unique_blocker"))
        self.assertFalse(facts.get("halt_agent_loop"))
        self.assertEqual(task.status, "running")
        self.assertTrue(facts.get("identical_failure_cap_cleared_on_success"))

    def test_v2c_resume_clears_identical_failure_cap(self):
        """用户「继续」应清 identical_failure_cap 粘滞。"""
        from orchestrator_integration.execution_loop_control import (
            MAX_IDENTICAL_FAILURES,
            apply_loop_block,
            attempt_blocker_recovery,
            note_tool_outcome,
        )

        task = self._task(current_stage="run_or_browser")
        last = {}
        for _ in range(MAX_IDENTICAL_FAILURES):
            last = note_tool_outcome(
                task,
                skill_name="playwright-skill",
                command="node run.js assert blank",
                status="failed",
                error_code="browser_script_error",
                summary="page_session_lost",
            )
        apply_loop_block(task, last)
        task.refresh_from_db()
        recovery = attempt_blocker_recovery(task)
        task.refresh_from_db()
        self.assertTrue(recovery.get("ok"))
        self.assertEqual(recovery.get("action"), "cleared_stall")
        self.assertFalse((task.facts or {}).get("unique_blocker"))
        self.assertEqual(task.status, "running")
        self.assertFalse((task.facts or {}).get("session_login_required"))
        self.assertFalse(recovery.get("session_login_required"))

    def test_v3_tool_calls_not_business_progress(self):
        """工具调用很多但业务 0 → 超阈值 blocked，不得当正常执行。"""
        from orchestrator_integration.execution_loop_control import (
            NO_PROGRESS_TOOL_THRESHOLD,
            apply_loop_block,
            note_tool_outcome,
        )
        from orchestrator_integration.task_state_closure import public_progress_view

        task = self._task(
            budget={
                "max_tool_actions": 76,
                "used_tool_actions": NO_PROGRESS_TOOL_THRESHOLD,
                "expected_business_steps": 3,
                "completed_business_steps": 0,
            }
        )
        last = {}
        for i in range(NO_PROGRESS_TOOL_THRESHOLD):
            last = note_tool_outcome(
                task,
                skill_name="knowledge_search",
                command=f"q{i}",
                status="succeeded",
                summary="kb hit",
            )
        apply_loop_block(task, last)
        task.refresh_from_db()
        view = public_progress_view(task)
        self._record(
            "ELC-V3-no-progress",
            last.get("blocker_code") == "no_business_progress_threshold"
            and task.status == "blocked"
            and view.get("business_progress", {}).get("completed") == 0
            and view.get("phase") in {"tool_prep", "business_exec"},
            f"code={last.get('blocker_code')} status={task.status} "
            f"biz={view.get('business_progress')} phase={view.get('phase')}",
        )

    def test_v3b_timeout_reconcile_not_killed_by_progress_threshold(self):
        """登录超时后，只读核对不得被 no_business_progress 预检掐死。"""
        from orchestrator_integration.execution_loop_control import (
            NO_PROGRESS_TOOL_THRESHOLD,
            effective_tools_without_business_progress,
            note_tool_outcome,
            preflight_side_effect_after_timeout,
        )

        task = self._task(
            current_stage="query_cases",
            budget={
                "max_tool_actions": 76,
                "used_tool_actions": NO_PROGRESS_TOOL_THRESHOLD + 2,
                "expected_business_steps": 3,
                "completed_business_steps": 0,
            },
            facts={
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [603, 602],
                },
                "tools_since_business_progress": NO_PROGRESS_TOOL_THRESHOLD,
                "pending_timeout_reconcile": {
                    "skill_name": "playwright-skill",
                    "side_effect_unknown": True,
                    "hint": "先核对 page.url/title",
                },
            },
        )
        # 有 pending 时，effective 可能仍 ≥ 阈值；预检副作用应允许只读核对
        allowed = preflight_side_effect_after_timeout(
            task,
            skill_name="playwright-skill",
            command=(
                "console.log('FINAL_URL:', page.url()); "
                "console.log('TITLE:', await page.title()); "
                "await page.screenshot({path: 'x.png'});"
            ),
        )
        out = note_tool_outcome(
            task,
            skill_name="playwright-skill",
            command=(
                "console.log('FINAL_URL:', page.url()); "
                "console.log('TITLE:', await page.title());"
            ),
            status="succeeded",
            summary="reconcile ok",
        )
        task.refresh_from_db()
        self._record(
            "ELC-V3b-reconcile-survives-threshold",
            allowed.get("ok") is True
            and allowed.get("reconcile_read_allowed") is True
            and out.get("block") is not True
            and effective_tools_without_business_progress(task)
            <= NO_PROGRESS_TOOL_THRESHOLD,
            f"preflight={allowed} note_block={out.get('block')} "
            f"np={effective_tools_without_business_progress(task)} "
            f"since={(task.facts or {}).get('tools_since_business_progress')}",
        )

    def test_v5_same_stage_no_progress_and_inspect_reuse(self):
        """同阶段工具成功但不迁阶段 → 暂停；inspect_form 未变可复用。"""
        from orchestrator_integration.execution_loop_control import (
            SAME_STAGE_NO_PROGRESS_THRESHOLD,
            apply_loop_block,
            note_tool_outcome,
            remember_inspect_form_result,
            try_reuse_readonly_inspect,
        )

        task = self._task()
        last = {}
        for i in range(SAME_STAGE_NO_PROGRESS_THRESHOLD):
            last = note_tool_outcome(
                task,
                skill_name="playwright-skill",
                command=f"inspect_form list-{i}",
                status="succeeded",
                summary="inspect ok",
            )
        apply_loop_block(task, last)
        task.refresh_from_db()
        facts = dict(task.facts or {})
        plan = {
            "action": "inspect_form",
            "url": "https://ps-local-test.example/admin/products",
        }
        remember_inspect_form_result(
            task,
            plan,
            {
                "browser_plan": {
                    "action": "inspect_form",
                    "status": "ok",
                    "bindings": {"name": "#name", "sku": "#sku"},
                }
            },
        )
        task.refresh_from_db()
        reused = try_reuse_readonly_inspect(task, plan)
        # 同阶段空转可由 same_stage 阈值或同调用无证据看门狗终止（均禁止继续烧）
        stalled = last.get("blocker_code") in {
            "no_business_progress_threshold",
            "no_evidence_progress",
        } and last.get("wait_kind") in {
            "same_stage_no_progress",
            "same_call_no_evidence",
            "no_progress_wall_clock",
        }
        self._record(
            "ELC-V5-same-stage-inspect-reuse",
            stalled
            and task.status == "blocked"
            and bool(facts.get("halt_agent_loop"))
            and isinstance(reused, dict)
            and reused.get("reused") is True
            and int((task.budget or {}).get("completed_business_steps") or 0) == 0,
            f"code={last.get('blocker_code')} wait={last.get('wait_kind')} "
            f"halt={facts.get('halt_agent_loop')} reused={bool(reused)}",
        )

    def test_v4_fetch_conditions_must_exit(self):
        """条件检索完成后转入可执行性检查；滞留则阻塞。"""
        from orchestrator_integration.execution_loop_control import (
            FETCH_CONDITIONS_STALL_TOOLS,
            apply_loop_block,
            evaluate_stage_exit_fetch_conditions,
            note_tool_outcome,
        )
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        # 有入口 URL → 应建议 advance
        ok_verdict = orch_node_acceptance(
            "fetch_conditions",
            ["entry_url=https://ps-local-test.example/p1 规则已具备"],
        )
        task = self._task()
        exit_ok = evaluate_stage_exit_fetch_conditions(
            task,
            tool_results=["entry_url=https://ps-local-test.example/p1"],
        )

        # 无证据空转 → stall block
        for i in range(FETCH_CONDITIONS_STALL_TOOLS):
            note_tool_outcome(
                task,
                skill_name="knowledge_search",
                command=f"doc{i}",
                status="succeeded",
                summary="仅文档摘要无 URL",
            )
        exit_stall = evaluate_stage_exit_fetch_conditions(
            task, tool_results=["仅文档摘要"]
        )
        if exit_stall.get("block"):
            apply_loop_block(task, exit_stall)
        task.refresh_from_db()

        # 纯旁白不得判 fetch 完成
        bad = orch_node_acceptance("fetch_conditions", ["已整理输入，完成数为 0"])

        self._record(
            "ELC-V4-fetch-exit",
            ok_verdict.get("ok") is True
            and exit_ok.get("advance") is True
            and exit_ok.get("next_stage") == "check_executable"
            and bad.get("ok") is False
            and exit_stall.get("block") is True
            and task.status == "blocked",
            f"ok_verdict={ok_verdict.get('reason')} advance={exit_ok.get('advance')} "
            f"bad_ok={bad.get('ok')} stall={exit_stall.get('blocker_code')} "
            f"status={task.status}",
        )

    def test_v6_add_testcase_is_business_and_resets_stage_progress(self):
        """平台写入成功归类为 business，并清零同阶段空转计数，避免批量落库误杀。"""
        from orchestrator_integration.execution_loop_control import (
            SAME_STAGE_NO_PROGRESS_THRESHOLD,
            classify_tool_call,
            note_tool_outcome,
        )

        sample_cmd = (
            'python loca_stude_tools.py --action add_testcase '
            '--project_id 2 --module_id 42 --name "CHK-C03 无权限"'
        )
        cat = classify_tool_call(skill_name="loca-stude", command=sample_cmd)
        task = self._task(current_stage="single")
        last = {}
        for i in range(SAME_STAGE_NO_PROGRESS_THRESHOLD + 2):
            # 每条用例命令不同，避免同调用无证据看门狗（与线上批量落库一致）
            cmd = (
                "python loca_stude_tools.py --action add_testcase "
                f'--project_id 2 --module_id 42 --name "CHK-C{i:02d} 无权限场景{i}"'
            )
            last = note_tool_outcome(
                task,
                skill_name="loca-stude",
                command=cmd,
                status="succeeded",
                summary=(
                    f'{{"message":"保存成功","testcase":{{"id":{650 + i},'
                    f'"name":"CHK-C{i:02d} 无权限场景{i}"}}}}'
                ),
            )
        task.refresh_from_db()
        facts = dict(task.facts or {})
        ledger = list(facts.get("tool_call_ledger") or [])
        business_n = sum(
            1 for x in ledger if str(x.get("category") or "") == "business"
        )
        self._record(
            "ELC-V6-add-testcase-business-progress",
            cat == "business"
            and last.get("block") is not True
            and int(facts.get("tools_since_stage_progress") or 0) == 0
            and business_n >= SAME_STAGE_NO_PROGRESS_THRESHOLD
            and int((facts.get("tool_call_category_counts") or {}).get("other") or 0)
            == 0,
            f"cat={cat} block={last.get('block')} code={last.get('blocker_code')} "
            f"stage_tools={facts.get('tools_since_stage_progress')} "
            f"business_n={business_n} counts={facts.get('tool_call_category_counts')}",
        )
