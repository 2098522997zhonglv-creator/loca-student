"""续跑窗口基线：浏览器宽限探测之后，get_modules 不得被历史 used 立刻再拦。"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase


_PROBE_BLOB = """
PROBE_OK https://ps-local-dev-preview-langs-0713.a.callie.cc/public/admin/index.html#/goods-list | status= 502 | final= https://ps-local-dev-preview-langs-0713.a.callie.cc/public/admin/index.html#/goods-list | title= 502 Bad Gateway
PROBE_OK https://callie-us-test-preview-langs-0713-web.a.callie.cc/ | status= 200 | final= https://callie-us-test-preview-langs-0713-web.a.callie.cc/ | title= Callie
"""


class CheckExecutableProbeGateTests(SimpleTestCase):
    def test_gateway_homepage_probe_does_not_finish_check_executable(self):
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        verdict = orch_node_acceptance(
            "check_executable",
            [_PROBE_BLOB],
            facts={
                "goal": "从商品中心推送常规品打牌callie-us之后再下单",
                "product_url": "https://callie-us-test-preview-langs-0713-web.a.callie.cc/",
            },
        )
        self.assertFalse(verdict.get("ok"), verdict)
        self.assertIn(
            verdict.get("reason"),
            {
                "check_executable_entry_unavailable",
                "check_executable_probe_only",
                "check_executable_product_unlocated",
            },
        )

    def test_specific_product_page_still_accepts(self):
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        verdict = orch_node_acceptance(
            "check_executable",
            [
                "FINAL_URL: https://shop.example/summer-ring-01.html\n"
                "TITLE: Summer Ring\npage_ok=true\nstatus=200"
            ],
        )
        self.assertTrue(verdict.get("ok"), verdict)

    def test_goods_list_probe_does_not_absorb_homepage_as_product(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        facts = absorb_discovery_into_facts(
            {},
            _PROBE_BLOB,
            skill_name="playwright-skill",
            command=(
                "await page.goto('https://ps-local-dev.example/public/admin/"
                "index.html#/goods-list')"
            ),
            tool_succeeded=True,
        )
        self.assertFalse(facts.get("product_url"))


class ResumeProgressWindowTests(TestCase):
    def _task(self, **kwargs):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"pgm_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"pgm-sess-{n}", title="pgm"
        )
        defaults = dict(
            session=chat,
            user=user,
            public_task_id=f"pgm{n:08d}",
            goal="从商品中心推送常规品后再下单",
            status="blocked",
            current_stage="check_executable",
            stage_plan=[
                {"stage_id": "fetch_conditions"},
                {"stage_id": "check_executable"},
                {"stage_id": "add_to_cart"},
            ],
            facts={
                "tools_since_business_progress": 14,
                "prep_tool_calls": 0,
                "unique_blocker": {
                    "blocker_code": "no_business_progress_threshold",
                    "wait_kind": "no_business_progress_threshold",
                },
                "halt_agent_loop": True,
                "progress_threshold_browser_grace_used": True,
            },
            budget={
                "max_tool_actions": 96,
                "used_tool_actions": 14,
                "expected_business_steps": 2,
                "completed_business_steps": 0,
            },
        )
        defaults.update(kwargs)
        return AgentTask.objects.create(**defaults)

    def test_resume_baseline_lets_get_modules_run_after_grace_probe(self):
        from orchestrator_integration.execution_loop_control import (
            NO_PROGRESS_TOOL_THRESHOLD,
            _clear_no_progress_stall_on_resume,
            effective_tools_without_business_progress,
            note_tool_outcome,
        )

        task = self._task()
        self.assertGreaterEqual(
            effective_tools_without_business_progress(task),
            NO_PROGRESS_TOOL_THRESHOLD,
        )
        cleared = _clear_no_progress_stall_on_resume(task)
        task.refresh_from_db()
        self.assertTrue(cleared.get("ok"), cleared)
        self.assertEqual(
            int((task.facts or {}).get("tools_since_business_progress", -1)),
            0,
        )
        self.assertEqual(
            int((task.facts or {}).get("progress_nonprep_baseline", -1)),
            14,
        )
        self.assertFalse(
            (task.facts or {}).get("progress_threshold_browser_grace_used")
        )
        self.assertLess(
            effective_tools_without_business_progress(task),
            NO_PROGRESS_TOOL_THRESHOLD,
        )

        # 宽限探测跑完：总 used 仍高于阈值，但本窗口只有这一次
        task.budget = dict(task.budget or {})
        task.budget["used_tool_actions"] = 15
        task.save(update_fields=["budget", "updated_at"])
        probe = note_tool_outcome(
            task,
            skill_name="playwright-skill",
            command="await page.goto('https://shop.example/')",
            status="succeeded",
            summary=_PROBE_BLOB,
        )
        task.refresh_from_db()
        self.assertFalse(probe.get("block"), probe)
        self.assertLess(
            effective_tools_without_business_progress(task),
            NO_PROGRESS_TOOL_THRESHOLD,
        )

        task.budget = dict(task.budget or {})
        task.budget["used_tool_actions"] = 16
        task.save(update_fields=["budget", "updated_at"])
        # 预检口径：历史 used=16 不得把 get_modules 挡在执行前
        self.assertLess(
            effective_tools_without_business_progress(task),
            NO_PROGRESS_TOOL_THRESHOLD,
        )
        modules = note_tool_outcome(
            task,
            skill_name="loca-stude",
            command="python loca_stude_tools.py --action get_modules --project_id 1",
            status="succeeded",
            summary="modules ok",
        )
        task.refresh_from_db()
        self.assertFalse(modules.get("block"), modules)
        self.assertLess(
            effective_tools_without_business_progress(task),
            NO_PROGRESS_TOOL_THRESHOLD,
        )

    def test_new_window_still_blocks_after_threshold(self):
        from orchestrator_integration.execution_loop_control import (
            NO_PROGRESS_TOOL_THRESHOLD,
            _clear_no_progress_stall_on_resume,
            effective_tools_without_business_progress,
            note_tool_outcome,
        )

        task = self._task()
        _clear_no_progress_stall_on_resume(task)
        task.refresh_from_db()
        last = {}
        for i in range(NO_PROGRESS_TOOL_THRESHOLD):
            task.budget = dict(task.budget or {})
            task.budget["used_tool_actions"] = 14 + i + 1
            task.save(update_fields=["budget", "updated_at"])
            last = note_tool_outcome(
                task,
                skill_name="knowledge_search",
                command=f"q{i}",
                status="succeeded",
                summary="kb hit",
            )
            task.refresh_from_db()
        self.assertGreaterEqual(
            effective_tools_without_business_progress(task),
            NO_PROGRESS_TOOL_THRESHOLD,
        )
        self.assertEqual(
            last.get("blocker_code"),
            "no_business_progress_threshold",
            last,
        )
