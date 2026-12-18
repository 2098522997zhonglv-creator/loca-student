"""末次点击超时且业务 pending 不得 completed；KB 烧阈值后仍允许首次浏览器取证。"""
from __future__ import annotations

import json

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase


def _prior_pass() -> str:
    return json.dumps(
        {
            "status": "succeeded",
            "data": {
                "execution_audit": {
                    "tool_call_success": True,
                    "business_check_passed": True,
                    "business_check_reason": "assertions_passed",
                    "screenshots": [
                        {"path": "prev.png", "exists": True, "bytes": 100}
                    ],
                    "stdout_excerpt": (
                        "FINAL_URL: https://ps.example/admin\n"
                        '{"assertions":[{"name":"ok","expected":1,'
                        '"actual":1,"passed":true}]}'
                    ),
                },
                "raw_text": "FINAL_URL: https://ps.example/admin",
            },
        },
        ensure_ascii=False,
    )


_CLICK_TIMEOUT = (
    "SCRIPT_AUDIT skill=playwright-skill tool_call_success=False "
    "business_check_passed=None business_check_reason=exploring_no_assertion "
    "business_check_status=pending\n"
    "CLICK_ERR=locator.click: Timeout 4000ms exceeded.\n"
    'DIALOG={"none":true}\n'
    '{"browser_observation":{"responses":[],"screenshots":[],'
    '"page_url":"https://ps.example/#/goods-preview?id=1"}}'
)


class TimeoutPendingPostconditionTests(SimpleTestCase):
    def test_prior_pass_then_click_timeout_cannot_pass(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        facts = {
            "business_check_status": "pending",
            "tool_execution_status": "unknown",
            "business_check_reason": "exploring_no_assertion",
            "structured_results": {
                "checkpoint_all_passed": True,
                "checkpoint_total": 2,
                "checkpoint_passed": 2,
            },
        }
        for playbook in ("testcase_execute", "task_orchestrator"):
            verdict = evaluate_post_condition(
                post_condition="完成全流程",
                tool_results=[_prior_pass(), _CLICK_TIMEOUT],
                playbook_id=playbook,
                facts=facts,
            )
            self.assertFalse(verdict.get("ok"), msg=f"{playbook} {verdict}")
            self.assertTrue(
                any(
                    "不得标完成" in str(r) or "超时" in str(r)
                    for r in (verdict.get("reasons") or [])
                ),
                msg=verdict.get("reasons"),
            )

    def test_assertions_passed_still_ok(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        verdict = evaluate_post_condition(
            post_condition="preview",
            tool_results=[
                _CLICK_TIMEOUT,
                "SCRIPT_AUDIT skill=playwright-skill tool_call_success=True "
                "business_check_passed=True business_check_reason=assertions_passed "
                "business_check_status=passed\n"
                'ASSERTIONS [{"name":"preview_product_id","expected":"1",'
                '"actual":"1","passed":true}]',
            ],
            playbook_id="task_orchestrator",
            facts={
                "business_check_status": "passed",
                "tool_execution_status": "succeeded",
            },
        )
        self.assertTrue(verdict.get("ok"), msg=verdict.get("reasons"))

    def test_evidence_ready_false_when_tool_unknown(self):
        from orchestrator_integration.agent_runtime import acceptance_evidence_ready

        self.assertFalse(
            acceptance_evidence_ready(
                {
                    "business_check_status": "pending",
                    "tool_execution_status": "unknown",
                    "structured_results": {
                        "checkpoint_all_passed": True,
                        "checkpoint_total": 1,
                        "checkpoint_passed": 1,
                    },
                }
            )
        )


class CloseTaskUnknownPendingTests(TestCase):
    def test_close_does_not_complete_unknown_pending(self):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask
        from orchestrator_integration.task_state_closure import close_task_after_stream

        User = get_user_model()
        user = User.objects.create_user(username="tpc_close", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id="tpc-close", title="tpc"
        )
        task = AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id="tpcclose01",
            goal="预览后断言",
            status="running",
            current_stage="assert_and_deliver",
            stage_plan=[
                {"stage_id": "run_or_browser"},
                {"stage_id": "assert_and_deliver"},
            ],
            facts={
                "business_check_status": "pending",
                "tool_execution_status": "unknown",
                "business_check_reason": "exploring_no_assertion",
                "completed_stage_ids": ["run_or_browser", "assert_and_deliver"],
                "structured_results": {
                    "checkpoint_all_passed": True,
                    "checkpoint_total": 1,
                    "checkpoint_passed": 1,
                },
                "checkpoint_evidence": {
                    "run_or_browser": {
                        "status": "passed",
                        "evidence": {"operation_id": "op-1"},
                    }
                },
            },
            budget={
                "expected_business_steps": 1,
                "completed_business_steps": 1,
                "used_tool_actions": 8,
                "max_tool_actions": 96,
            },
        )
        out = close_task_after_stream(
            task,
            acceptance={"ok": True, "reasons": [], "tool_results": [_CLICK_TIMEOUT]},
        )
        task.refresh_from_db()
        self.assertNotEqual(task.status, "completed", msg=out)
        self.assertNotEqual(out.get("status"), "completed", msg=out)


class ProgressThresholdBrowserGraceTests(TestCase):
    def _task(self, **kwargs):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"tpc_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"tpc-sess-{n}", title="tpc"
        )
        defaults = dict(
            session=chat,
            user=user,
            public_task_id=f"tpc{n:08d}",
            goal="从商品中心推送常规品后下单",
            status="running",
            current_stage="check_executable",
            stage_plan=[
                {"stage_id": "fetch_conditions"},
                {"stage_id": "check_executable"},
                {"stage_id": "run_or_browser"},
            ],
            facts={},
            budget={
                "max_tool_actions": 96,
                "used_tool_actions": 12,
                "expected_business_steps": 2,
                "completed_business_steps": 0,
            },
        )
        defaults.update(kwargs)
        return AgentTask.objects.create(**defaults)

    def test_first_browser_goto_allowed_after_kb_burned_threshold(self):
        from orchestrator_integration.execution_loop_control import (
            NO_PROGRESS_TOOL_THRESHOLD,
            allow_browser_evidence_after_progress_threshold,
            effective_tools_without_business_progress,
            mark_browser_evidence_grace_used,
        )

        task = self._task()
        self.assertGreaterEqual(
            effective_tools_without_business_progress(task),
            NO_PROGRESS_TOOL_THRESHOLD,
        )
        cmd = (
            "await page.goto('https://ps.example/public/admin/index.html"
            "#/goods-list')"
        )
        self.assertTrue(
            allow_browser_evidence_after_progress_threshold(
                task, skill_name="playwright-skill", command=cmd
            )
        )
        mark_browser_evidence_grace_used(task)
        task.refresh_from_db()
        self.assertFalse(
            allow_browser_evidence_after_progress_threshold(
                task, skill_name="playwright-skill", command=cmd
            )
        )

    def test_knowledge_search_not_granted_browser_grace(self):
        from orchestrator_integration.execution_loop_control import (
            allow_browser_evidence_after_progress_threshold,
        )

        task = self._task()
        self.assertFalse(
            allow_browser_evidence_after_progress_threshold(
                task,
                skill_name="knowledge_search",
                command="商品中心 登录",
            )
        )
