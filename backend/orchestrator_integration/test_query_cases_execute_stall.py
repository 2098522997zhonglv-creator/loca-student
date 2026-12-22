"""执行计划停在 query_cases：不得套只读详情闸门，成功列表不得被旁路失败反写。"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from django.test import SimpleTestCase, TestCase


EXECUTE_PLAN = {
    "nodes": [
        {"node_id": "query_cases"},
        {"node_id": "run_or_browser"},
        {"node_id": "assert_and_deliver"},
    ]
}

READONLY_PLAN = {
    "nodes": [
        {"node_id": "query_modules"},
        {"node_id": "query_case_list"},
        {"node_id": "query_case_detail"},
        {"node_id": "query_cases"},
    ]
}


def _absorb_list_and_incomplete_detail(facts):
    from orchestrator_integration.execute_flow_guard import absorb_discovery_into_facts

    facts = absorb_discovery_into_facts(
        facts,
        json.dumps(
            {
                "module_id": 35,
                "total": 1,
                "cases": [{"id": 686, "case_id": 686, "module_id": 35}],
            }
        ),
        skill_name="loca-stude",
        command=(
            "python loca_stude_tools.py --action get_testcases "
            "--project_id 1 --module_id 35"
        ),
        stage_id="query_cases",
        tool_succeeded=True,
        operation_id="a35a5081aca0483f",
    )
    return absorb_discovery_into_facts(
        facts,
        json.dumps(
            {
                "id": 686,
                "project": 1,
                "module_id": 35,
                "steps": [{"step_number": 1, "description": "打开页面"}],
            }
        ),
        skill_name="loca-stude",
        command=(
            "python loca_stude_tools.py --action get_testcase_detail "
            "--project_id 1 --case_id 686"
        ),
        stage_id="query_cases",
        tool_succeeded=True,
        operation_id="724ed56c65574c99",
    )


class ExecutePlanQueryCasesAcceptance(SimpleTestCase):
    def test_execute_plan_incomplete_detail_still_binds_case(self):
        from orchestrator_integration.execute_flow_guard import (
            execute_query_cases_ready,
            sync_structured_results,
        )
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        facts = _absorb_list_and_incomplete_detail(
            {
                "task_plan": EXECUTE_PLAN,
                "query_context": {"project_id": 1, "module_id": 35},
            }
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertTrue(disc.get("list_query_ok"))
        self.assertEqual(disc.get("list_case_ids"), [686])
        self.assertEqual(
            (disc.get("detail_fields") or {}).get("complete"),
            False,
        )
        self.assertTrue(execute_query_cases_ready(facts))
        facts = sync_structured_results(facts)
        missing = (facts.get("structured_results") or {}).get(
            "checkpoint_missing_evidence"
        ) or []
        self.assertNotIn("query_cases", missing)
        self.assertEqual(
            ((facts.get("checkpoint_evidence") or {}).get("query_cases") or {}).get(
                "status"
            ),
            "passed",
        )
        verdict = orch_node_acceptance(
            "query_cases",
            ['[PERSISTENT_SESSION] session_id=case_686 clicked'],
            facts=facts,
        )
        self.assertTrue(verdict.get("ok"), msg=verdict)
        self.assertEqual(verdict.get("reason"), "case_ref_found")

    def test_execute_plan_empty_ui_accepts_browser_fallback(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        text = (
            'get_testcases result: {"status":"success","cases":[],"total":0}\n'
            "无 UI 用例，转为临时浏览器脚本实测"
        )
        facts = absorb_discovery_into_facts(
            {
                "task_plan": EXECUTE_PLAN,
                "query_context": {"project_id": 1, "module_id": 35},
            },
            text,
            skill_name="ui-automation",
            command="python ui_automation_tools.py --action get_testcases --module_id 35",
            stage_id="query_cases",
            tool_succeeded=True,
            operation_id="ui-empty-op",
        )
        self.assertEqual(facts.get("query_outcome"), "browser_fallback")
        verdict = orch_node_acceptance("query_cases", [text], facts=facts)
        self.assertTrue(verdict.get("ok"), msg=verdict)
        self.assertEqual(verdict.get("reason"), "browser_fallback")

    def test_readonly_plan_still_requires_complete_detail(self):
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        facts = _absorb_list_and_incomplete_detail(
            {
                "task_plan": READONLY_PLAN,
                "authorization_scope": {"readonly_verify": True},
                "query_context": {"project_id": 1, "module_id": 35},
            }
        )
        verdict = orch_node_acceptance(
            "query_cases",
            ['{"status":"success","case_id":686}'],
            facts=facts,
        )
        self.assertFalse(verdict.get("ok"), msg=verdict)
        self.assertEqual(verdict.get("reason"), "readonly_detail_fields_incomplete")

    def test_empty_ui_query_does_not_wipe_functional_list(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        facts = _absorb_list_and_incomplete_detail(
            {
                "task_plan": EXECUTE_PLAN,
                "query_context": {"project_id": 1, "module_id": 35},
            }
        )
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps({"status": "success", "items": [], "total": 0}),
            skill_name="ui-automation",
            command=(
                "python ui_automation_tools.py --action get_testcases --module_id 35"
            ),
            stage_id="query_cases",
            tool_succeeded=True,
            operation_id="ui-empty-later",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertEqual(disc.get("list_case_ids"), [686])
        self.assertEqual(disc.get("list_operation_id"), "a35a5081aca0483f")
        self.assertTrue(disc.get("list_query_ok"))
        self.assertTrue(disc.get("ui_cases_empty"))

    def test_cleared_list_flag_still_accepts_execute_case(self):
        from orchestrator_integration.execution_loop_control import (
            discovery_cases_ready,
        )
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        facts = _absorb_list_and_incomplete_detail(
            {
                "task_plan": EXECUTE_PLAN,
                "query_context": {"project_id": 1, "module_id": 35},
            }
        )
        disc = dict(facts.get("discovery_evidence") or {})
        disc["list_query_ok"] = False
        facts["discovery_evidence"] = disc
        self.assertTrue(discovery_cases_ready(facts))
        verdict = orch_node_acceptance(
            "query_cases",
            ["page.screenshot"],
            facts=facts,
        )
        self.assertTrue(verdict.get("ok"), msg=verdict)
        self.assertEqual(verdict.get("reason"), "case_ref_found")

    def test_later_business_rejected_does_not_clear_successful_list(self):
        from orchestrator_integration.execution_loop_control import (
            discovery_cases_ready,
            note_tool_outcome,
        )

        facts = _absorb_list_and_incomplete_detail(
            {
                "task_plan": EXECUTE_PLAN,
                "query_context": {"project_id": 1, "module_id": 35},
            }
        )
        task = MagicMock()
        task.pk = 686
        task.current_stage = "query_cases"
        task.status = "running"
        task.budget = {
            "completed_business_steps": 0,
            "expected_business_steps": 2,
            "used_tool_actions": 4,
            "max_tool_actions": 76,
        }
        task.facts = facts
        task.acceptance = {}
        note_tool_outcome(
            task,
            skill_name="ui-automation",
            command="python ui_automation_tools.py --action get_testcases --module_id 35",
            status="failed",
            error_code="business_rejected",
            summary="business_rejected：功能模块无 UI 用例",
            operation_id="reject-later",
        )
        disc = (task.facts or {}).get("discovery_evidence") or {}
        self.assertTrue(disc.get("list_query_ok"), msg=disc)
        self.assertFalse(disc.get("list_query_failed"))
        self.assertEqual(disc.get("list_case_ids"), [686])
        self.assertEqual(disc.get("list_operation_id"), "a35a5081aca0483f")
        self.assertTrue(discovery_cases_ready(task.facts))


class ExecutePlanQueryCasesStageBudget(TestCase):
    def _task(self, facts):
        from django.contrib.auth import get_user_model
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"qcs_fix_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"qcs-fix-{n}", title="qcs"
        )
        return AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id=f"qcsf{n:08d}",
            goal="执行用例 686",
            status="running",
            current_stage="query_cases",
            stage_plan=[
                {"stage_id": "query_cases"},
                {"stage_id": "run_or_browser"},
            ],
            auth_scope={},
            facts=facts,
            budget={
                "max_tool_actions": 76,
                "used_tool_actions": 0,
                "expected_business_steps": 2,
                "completed_business_steps": 0,
            },
        )

    def test_listed_case_does_not_halt_query_cases_at_eight(self):
        from orchestrator_integration.execution_loop_control import (
            SAME_STAGE_NO_PROGRESS_THRESHOLD,
            note_tool_outcome,
        )

        facts = _absorb_list_and_incomplete_detail(
            {
                "task_plan": EXECUTE_PLAN,
                "query_context": {"project_id": 1, "module_id": 35},
            }
        )
        disc = dict(facts.get("discovery_evidence") or {})
        disc["list_query_ok"] = False
        facts["discovery_evidence"] = disc
        task = self._task(facts)
        last = {}
        for i in range(SAME_STAGE_NO_PROGRESS_THRESHOLD):
            last = note_tool_outcome(
                task,
                skill_name="playwright-skill",
                command=f"page.click('#btn-{i}')",
                status="succeeded",
                summary=f"clicked {i}",
            )
            task.refresh_from_db()
        self.assertFalse(last.get("block"), msg=last)
        self.assertNotEqual(last.get("wait_kind"), "same_stage_no_progress")
