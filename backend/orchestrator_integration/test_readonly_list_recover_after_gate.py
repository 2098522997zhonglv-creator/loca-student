"""只读列表：账本跳过不得把检查点钉死；随后成功列表（含 0 条）必须通过。"""

from __future__ import annotations

import json

from django.test import SimpleTestCase

from orchestrator_integration.execute_flow_guard import absorb_discovery_into_facts
from orchestrator_integration.readonly_list_continue import readonly_list_unfinished
from orchestrator_integration.task_goal import parse_task_goal, persist_task_goal_into_facts
from orchestrator_integration.task_orchestrator.node_runtime import orch_node_acceptance


MSG = "只读查询当前项目「SKU预览文件适配」模块的用例列表和总数，不执行用例。"


def _facts():
    facts = {
        "goal": MSG,
        "readonly_verify": True,
        "forbid_case_execution": True,
        "task_plan": {
            "nodes": [{"node_id": "query_case_list"}],
            "current_node": "query_case_list",
        },
        "query_context": {
            "project_id": 2,
            "module_id": 43,
            "frozen_module_id": 43,
        },
        "auth_scope": {
            "readonly_verify": True,
            "forbid_case_execution": True,
        },
    }
    return persist_task_goal_into_facts(facts, parse_task_goal(MSG))


class _Task:
    def __init__(self, facts):
        self.facts = facts
        self.current_stage = "query_case_list"
        self.auth_scope = facts.get("auth_scope")


class ReadonlyListRecoverAfterGateTests(SimpleTestCase):
    def test_gate_skip_then_empty_list_passes_checkpoint(self):
        reject = json.dumps(
            {
                "status": "skipped",
                "reason": "execute_step_no_rediscovery",
                "blocker_code": "execute_step_gate",
                "message": "禁止再 get_modules",
            },
            ensure_ascii=False,
        )
        batch_cmd = (
            "python loca_stude_tools.py --action get_modules --project_id 2\n"
            "python loca_stude_tools.py --action get_testcases "
            "--project_id 2 --module_id 43"
        )
        facts = absorb_discovery_into_facts(
            _facts(),
            reject,
            skill_name="loca-stude",
            command=batch_cmd,
            stage_id="query_case_list",
            tool_succeeded=False,
            operation_id="op-gate",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertFalse(disc.get("list_query_failed"))

        empty = json.dumps(
            {
                "module_id": 43,
                "total": 0,
                "cases": [],
                "truncated": False,
            },
            ensure_ascii=False,
            indent=2,
        )
        facts = absorb_discovery_into_facts(
            facts,
            empty,
            skill_name="loca-stude",
            command=(
                "python loca_stude_tools.py --action get_testcases "
                "--project_id 2 --module_id 43"
            ),
            stage_id="query_case_list",
            tool_succeeded=True,
            operation_id="op-loca",
        )
        disc = facts.get("discovery_evidence") or {}
        ckpt = (facts.get("checkpoint_evidence") or {}).get("query_case_list") or {}
        struct = facts.get("structured_results") or {}
        self.assertTrue(disc.get("list_query_ok"))
        self.assertTrue(disc.get("list_empty_confirmed"))
        self.assertFalse(disc.get("list_query_failed"))
        self.assertEqual(ckpt.get("status"), "passed")
        self.assertTrue(struct.get("checkpoint_all_passed"))
        self.assertFalse(readonly_list_unfinished(_Task(facts)))
        verdict = orch_node_acceptance("query_case_list", [empty], facts=facts)
        self.assertTrue(verdict.get("ok"), msg=verdict)

    def test_prior_list_failure_recovers_after_successful_list(self):
        facts = absorb_discovery_into_facts(
            _facts(),
            "business_rejected：无权查询用例列表\nstatus=failed",
            skill_name="loca-stude",
            command=(
                "python loca_stude_tools.py --action get_testcases "
                "--project_id 2 --module_id 43"
            ),
            stage_id="query_case_list",
            tool_succeeded=False,
            operation_id="op-fail",
        )
        ckpt = (facts.get("checkpoint_evidence") or {}).get("query_case_list") or {}
        self.assertEqual(ckpt.get("status"), "failed")
        self.assertTrue(readonly_list_unfinished(_Task(facts)))

        listed = json.dumps(
            {
                "module_id": 43,
                "total": 1,
                "cases": [{"case_id": 901, "title": "预览", "module_id": 43}],
                "truncated": False,
            },
            ensure_ascii=False,
        )
        facts = absorb_discovery_into_facts(
            facts,
            listed,
            skill_name="loca-stude",
            command=(
                "python loca_stude_tools.py --action get_testcases "
                "--project_id 2 --module_id 43"
            ),
            stage_id="query_case_list",
            tool_succeeded=True,
            operation_id="op-ok",
        )
        disc = facts.get("discovery_evidence") or {}
        ckpt = (facts.get("checkpoint_evidence") or {}).get("query_case_list") or {}
        self.assertEqual(disc.get("list_case_ids"), [901])
        self.assertFalse(disc.get("list_query_failed"))
        self.assertEqual(ckpt.get("status"), "passed")
        self.assertFalse(readonly_list_unfinished(_Task(facts)))

    def test_empty_success_not_overwritten_by_later_ui_failure(self):
        empty = json.dumps(
            {"module_id": 43, "total": 0, "cases": [], "truncated": False},
            ensure_ascii=False,
        )
        facts = absorb_discovery_into_facts(
            _facts(),
            empty,
            skill_name="loca-stude",
            command=(
                "python loca_stude_tools.py --action get_testcases "
                "--project_id 2 --module_id 43"
            ),
            stage_id="query_case_list",
            tool_succeeded=True,
            operation_id="op-loca",
        )
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {"status": "error", "message": "请求参数有误或处理失败"},
                ensure_ascii=False,
            ),
            skill_name="ui-automation",
            command=(
                "python ui_automation_tools.py --action get_testcases "
                "--project_id 2 --module_id 43"
            ),
            stage_id="query_case_list",
            tool_succeeded=False,
            operation_id="op-ui-fail",
        )
        disc = facts.get("discovery_evidence") or {}
        ckpt = (facts.get("checkpoint_evidence") or {}).get("query_case_list") or {}
        self.assertTrue(disc.get("list_query_ok"))
        self.assertTrue(disc.get("list_empty_confirmed"))
        self.assertFalse(disc.get("list_query_failed"))
        self.assertEqual(ckpt.get("status"), "passed")
