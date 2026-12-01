"""P0：工具结果入账、详情升级绑定、「继续」续接原只读任务、禁止静默改 module。"""

from __future__ import annotations

import json

from django.test import SimpleTestCase


class TruncationFalsePositiveTests(SimpleTestCase):
    def test_prose_extra_brace_does_not_mark_truncated(self):
        from orchestrator_integration.execute_flow_guard import (
            _looks_like_truncated_json,
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
        )

        payload = {
            "modules": [{"id": i, "name": f"m{i}"} for i in range(1, 21)],
            "total": 20,
        }
        blob = (
            "get_modules ok\n"
            + json.dumps(payload, ensure_ascii=False)
            + "\nnote: sample { leftover"
        )
        self.assertFalse(_looks_like_truncated_json(blob))
        facts = absorb_discovery_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {
                    "nodes": [
                        {"node_id": "query_modules"},
                        {"node_id": "query_case_list"},
                        {"node_id": "query_case_detail"},
                    ]
                },
            },
            blob,
            command="--action get_modules --project_id 1",
            tool_succeeded=True,
            operation_id="mod-20",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertEqual(disc.get("module_list_total"), 20)
        self.assertFalse(disc.get("modules_echo_truncated"))
        ck = (facts.get("checkpoint_evidence") or {}).get("query_modules") or {}
        self.assertEqual(ck.get("status"), "passed")
        summary = summarize_discovery_evidence(facts)
        self.assertIn("模块共 20 个", summary["text"])
        self.assertNotIn("总数待补证", summary["text"])


class DetailUpgradeBindTests(SimpleTestCase):
    def test_incomplete_then_complete_detail_upgrades_checkpoint(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            assess_detail_required_fields,
        )

        # 仅字段键名：不得算完整
        keys_only = "case_id title steps expected_result module_id project_id"
        self.assertFalse(assess_detail_required_fields(keys_only).get("complete"))

        base = {
            "readonly_verify": True,
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [80],
                "first_case_id": 80,
                "list_operation_id": "list-1",
                "list_module_id": 2,
            },
            "query_context": {
                "module_id": 2,
                "frozen_module_id": 2,
                "project_id": 1,
                "frozen_project_id": 1,
                "first_case_id": 80,
                "case_module_map": {"80": 2},
            },
            "task_plan": {
                "nodes": [
                    {"node_id": "query_modules"},
                    {"node_id": "query_case_list"},
                    {"node_id": "query_case_detail"},
                ]
            },
        }
        facts = absorb_discovery_into_facts(
            base,
            keys_only,
            command="--action get_testcase_detail --case_id 80",
            tool_succeeded=True,
            operation_id="detail-empty",
            stage_id="query_case_detail",
        )
        ck1 = (facts.get("checkpoint_evidence") or {}).get("query_case_detail") or {}
        self.assertEqual(ck1.get("status"), "pending")
        self.assertIn(80, (facts.get("discovery_evidence") or {}).get("detail_reads") or [])

        body = json.dumps(
            {
                "case_id": 80,
                "module_id": 2,
                "project_id": 1,
                "steps": [{"action": "打开页面", "expect": "可见"}],
                "expected_result": "页面加载成功",
            },
            ensure_ascii=False,
        )
        facts2 = absorb_discovery_into_facts(
            facts,
            body,
            command="--action get_testcase_detail --case_id 80",
            tool_succeeded=True,
            operation_id="detail-full",
            stage_id="query_case_detail",
        )
        disc = facts2.get("discovery_evidence") or {}
        self.assertTrue((disc.get("detail_fields") or {}).get("complete"))
        self.assertEqual((disc.get("detail_fields") or {}).get("operation_id"), "detail-full")
        self.assertIn("detail-full", disc.get("detail_operation_ids") or [])
        self.assertNotIn("detail-empty", disc.get("detail_operation_ids") or [])
        ck2 = (facts2.get("checkpoint_evidence") or {}).get("query_case_detail") or {}
        self.assertEqual(ck2.get("status"), "passed")


class QueryTargetFreezeTests(SimpleTestCase):
    def test_silent_module_retarget_blocked(self):
        from orchestrator_integration.execute_flow_guard import absorb_discovery_into_facts

        facts = {
            "readonly_verify": True,
            "query_context": {
                "module_id": 2,
                "frozen_module_id": 2,
                "project_id": 1,
                "frozen_project_id": 1,
            },
            "discovery_evidence": {
                "list_module_id": 2,
                "list_operation_id": "list-2",
            },
        }
        out = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "total": 3,
                    "cases": [
                        {"case_id": 414, "module_id": 16},
                        {"case_id": 415, "module_id": 16},
                        {"case_id": 416, "module_id": 16},
                    ],
                }
            ),
            command="--action get_testcases --project_id 1 --module_id 16",
            tool_succeeded=True,
            operation_id="list-drift",
            stage_id="query_case_list",
        )
        conflict = out.get("data_conflict") or {}
        self.assertEqual(conflict.get("blocker_code"), "query_target_drift")
        self.assertEqual((out.get("query_context") or {}).get("module_id"), 2)
        self.assertNotEqual(
            (out.get("discovery_evidence") or {}).get("list_operation_id"),
            "list-drift",
        )


class ContinueResumesReadonlyTaskTests(SimpleTestCase):
    def test_bare_continue_on_blocked_readonly_is_continue(self):
        from orchestrator_integration.turn_context import (
            TURN_CONTINUE,
            PriorTaskContext,
            classify_turn_relation,
            executable_open_tasks,
        )

        prior = PriorTaskContext(
            task_pk=9,
            public_task_id="ro-9",
            goal="只读三检查点验收",
            current_stage="query_case_detail",
            stage_plan=[
                {"stage_id": "query_modules"},
                {"stage_id": "query_case_list"},
                {"stage_id": "query_case_detail"},
            ],
            auth_scope={
                "readonly_verify": True,
                "deny_actions": ["execute_testcase"],
                "allow_actions": [],
            },
            status="blocked",
        )
        self.assertTrue(prior.is_executable_stage)
        self.assertEqual(len(executable_open_tasks([prior])), 1)
        self.assertEqual(
            classify_turn_relation("继续", prior, open_count=1),
            TURN_CONTINUE,
        )

    def test_resume_hint_includes_frozen_targets(self):
        from types import SimpleNamespace

        from orchestrator_integration.resume_execution import (
            build_resume_plan,
            format_resume_plan_hint,
        )

        task = SimpleNamespace(
            pk=1,
            public_task_id="ro-freeze",
            current_stage="query_case_detail",
            stage_plan=[
                {"stage_id": "query_modules"},
                {"stage_id": "query_case_list"},
                {"stage_id": "query_case_detail"},
            ],
            facts={
                "query_context": {
                    "frozen_module_id": 2,
                    "frozen_project_id": 1,
                    "first_case_id": 80,
                },
                "discovery_evidence": {
                    "modules_operation_id": "mod-1",
                    "list_operation_id": "list-1",
                    "detail_operation_ids": ["detail-full"],
                    "list_module_id": 2,
                },
                "completed_stage_ids": ["query_modules", "query_case_list"],
            },
        )
        # build_resume_plan hits DB via load_task_steps; stub empty via patch
        from unittest.mock import patch

        with patch(
            "orchestrator_integration.resume_execution.load_task_steps",
            return_value=[],
        ):
            plan = build_resume_plan(task)
        hint = plan.get("hint") or format_resume_plan_hint(plan)
        self.assertIn("module_id=2", hint)
        self.assertIn("project_id=1", hint)
        self.assertIn("list_op=list-1", hint)
        self.assertIn("禁止静默改换", hint)
