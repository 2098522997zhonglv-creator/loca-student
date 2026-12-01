"""只读业务三步：模块 / 列表 / 详情；KB 不计业务验收；台账单源。"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from django.test import SimpleTestCase


class ReadonlyThreeStepPlanTests(SimpleTestCase):
    def test_plan_nodes_are_modules_list_detail(self):
        from orchestrator_integration.intent_router import IntentDecision
        from orchestrator_integration.task_orchestrator.plan import build_task_plan

        plan = build_task_plan(
            "全面真实只读验收：查模块、查模块2用例列表、读取首条用例详情；不要跑用例",
            IntentDecision(intents=set(), primary="qa", reason="test"),
            auth_scope={
                "allow_actions": [
                    "loca-stude",
                    "execute_skill_script",
                    "knowledge_search",
                ],
                "deny_actions": ["execute_testcase", "run_testcase"],
                "readonly_verify": True,
            },
        )
        ids = [n.node_id for n in plan.nodes]
        self.assertEqual(
            ids, ["query_modules", "query_case_list", "query_case_detail"]
        )
        self.assertNotIn("kb_rules", ids)

    def test_business_checkpoint_ids_exclude_kb(self):
        from orchestrator_integration.execute_flow_guard import (
            business_checkpoint_ids_from_facts,
            sync_structured_results,
        )

        facts = {
            "readonly_verify": True,
            "task_plan": {
                "nodes": [
                    {"node_id": "query_modules"},
                    {"node_id": "query_case_list"},
                    {"node_id": "query_case_detail"},
                ]
            },
            "checkpoint_evidence": {
                "kb_rules": {"status": "passed", "evidence": {"summary": "kb"}},
            },
        }
        ids = business_checkpoint_ids_from_facts(facts)
        self.assertEqual(
            ids, ["query_modules", "query_case_list", "query_case_detail"]
        )
        facts = sync_structured_results(facts)
        struct = facts["structured_results"]
        self.assertEqual(
            struct.get("checkpoint_expected"),
            ["query_modules", "query_case_list", "query_case_detail"],
        )
        self.assertNotIn("kb_rules", struct.get("checkpoint_expected") or [])
        # 三步皆缺证据 → 通过数不得虚报 3
        self.assertFalse(struct.get("checkpoint_all_passed"))
        self.assertEqual(struct.get("checkpoint_passed"), 0)
        self.assertEqual(len(struct.get("checkpoint_missing_evidence") or []), 3)

    def test_module_count_without_op_id_not_reportable(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
            sync_structured_results,
        )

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
            json.dumps({"modules": [{"id": i} for i in range(1, 21)]}),
            command="--action get_modules --project_id 1",
            stage_id="query_modules",
            tool_succeeded=True,
            operation_id="",  # 无 op
        )
        struct = facts.get("structured_results") or {}
        self.assertEqual(struct.get("module_count"), 0)
        self.assertFalse(struct.get("modules_operation_id"))
        self.assertIn("query_modules", struct.get("checkpoint_missing_evidence") or [])
        summary = summarize_discovery_evidence(facts)
        self.assertNotIn("模块共 20 个", summary["text"])
        self.assertIn("缺 modules_operation_id", summary["text"])

        # 有 op 后可报
        facts2 = absorb_discovery_into_facts(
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
            json.dumps({"modules": [{"id": i} for i in range(1, 6)], "total": 20}),
            command="--action get_modules --project_id 1",
            stage_id="query_modules",
            tool_succeeded=True,
            operation_id="mod-op-1",
        )
        struct2 = facts2.get("structured_results") or {}
        self.assertEqual(struct2.get("module_count"), 20)
        self.assertEqual(struct2.get("modules_operation_id"), "mod-op-1")
        self.assertNotIn(
            "query_modules", struct2.get("checkpoint_missing_evidence") or []
        )
        summary2 = summarize_discovery_evidence(facts2)
        self.assertIn("模块共 20 个", summary2["text"])
        self.assertIn("mod-op-1", summary2["text"])

    def test_detail_requires_op_and_fields(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
        )
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        base = {
            "readonly_verify": True,
            "authorization_scope": {"readonly_verify": True},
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
            json.dumps({"modules": [{"id": 2}], "total": 1}),
            command="--action get_modules --project_id 1",
            stage_id="query_modules",
            tool_succeeded=True,
            operation_id="m-op",
        )
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps({"cases": [{"case_id": 80, "module_id": 2}]}),
            command="--action get_testcases --module_id 2",
            stage_id="query_case_list",
            tool_succeeded=True,
            operation_id="list-op",
        )
        # 详情无 op → 不得通过
        facts_no_op = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "case_id": 80,
                    "module_id": 2,
                    "steps": [{"n": 1}],
                    "expected_result": "ok",
                }
            ),
            command="--action get_testcase_detail --case_id 80",
            stage_id="query_case_detail",
            tool_succeeded=True,
            operation_id="",
        )
        v_no = orch_node_acceptance("query_case_detail", ["ok"], facts=facts_no_op)
        self.assertFalse(v_no.get("ok"), msg=v_no)
        summary_no = summarize_discovery_evidence(facts_no_op)
        self.assertNotRegex(summary_no["text"], r"已核详情\s*1\s*条（op=")

        facts_ok = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "case_id": 80,
                    "module_id": 2,
                    "project_id": 1,
                    "steps": [{"n": 1, "action": "打开"}],
                    "expected_result": "可见",
                }
            ),
            command="--action get_testcase_detail --case_id 80",
            stage_id="query_case_detail",
            tool_succeeded=True,
            operation_id="detail-op",
        )
        v = orch_node_acceptance("query_case_detail", ["ok"], facts=facts_ok)
        self.assertTrue(v.get("ok"), msg=v)
        struct = facts_ok.get("structured_results") or {}
        self.assertTrue(struct.get("checkpoint_all_passed"))
        self.assertEqual(struct.get("checkpoint_passed"), 3)
        self.assertEqual(struct.get("checkpoint_missing_evidence") or [], [])
        summary = summarize_discovery_evidence(facts_ok)
        self.assertIn("已核详情 1 条（op=detail-op）", summary["text"])

    def test_single_ledger_no_3_of_3_with_missing(self):
        from orchestrator_integration.execute_flow_guard import sync_structured_results
        from orchestrator_integration.task_state_closure import (
            incomplete_checkpoints,
            public_progress_view,
        )

        facts = {
            "readonly_verify": True,
            "task_plan": {
                "nodes": [
                    {"node_id": "query_modules"},
                    {"node_id": "query_case_list"},
                    {"node_id": "query_case_detail"},
                ]
            },
            "checkpoint_evidence": {
                "query_modules": {
                    "status": "passed",
                    "evidence": {"modules_operation_id": "m1", "summary": "m"},
                },
                "query_case_list": {
                    "status": "passed",
                    "evidence": {"list_operation_id": "l1", "summary": "l"},
                },
                "query_case_detail": {
                    "status": "passed",
                    "evidence": {"summary": "已核详情"},  # 无 op
                },
                "kb_rules": {"status": "passed", "evidence": {"summary": "kb"}},
            },
            "discovery_evidence": {
                "modules_operation_id": "m1",
                "module_list_total": 1,
                "module_list_ids": [2],
                "list_query_ok": True,
                "list_case_ids": [80],
                "list_operation_id": "l1",
                "detail_reads": [80],
                # 无 detail_operation_ids
            },
        }
        facts = sync_structured_results(facts)
        struct = facts["structured_results"]
        self.assertIn("query_case_detail", struct.get("checkpoint_missing_evidence") or [])
        self.assertFalse(struct.get("checkpoint_all_passed"))
        # 通过数与 missing 同源：不得 3/3
        self.assertLess(struct.get("checkpoint_passed"), 3)

        task = MagicMock()
        task.status = "running"
        task.stage_plan = [
            {"stage_id": "query_modules"},
            {"stage_id": "query_case_list"},
            {"stage_id": "query_case_detail"},
        ]
        task.budget = {
            "completed_business_steps": 2,
            "expected_business_steps": 3,
            "used_tool_actions": 3,
            "max_tool_actions": 236,
        }
        task.acceptance = {}
        task.facts = facts
        task.current_stage = "query_case_detail"
        chk = incomplete_checkpoints(task)
        self.assertTrue(chk["incomplete"])
        self.assertIn("query_case_detail", chk.get("missing_evidence_stages") or [])
        view = public_progress_view(task)
        self.assertFalse(view.get("success_visible"))
        self.assertFalse(view.get("evidence_checkpoint_all_passed"))
        tb = view.get("tool_budget") or {}
        self.assertEqual(tb.get("business_tool_call_count"), 3)
        self.assertIn("业务工具调用数", (tb.get("count_labels") or {}).values())
        summary = (view.get("evidence_summary") or {}).get("text") or ""
        self.assertIn("未全通过", summary)
        self.assertNotRegex(summary, r"通过3/.*/共3(?!（未全通过）)")

    def test_screenshot_refs_separated_from_confirmed(self):
        from orchestrator_integration.execute_flow_guard import (
            summarize_discovery_evidence,
            sync_structured_results,
        )

        facts = sync_structured_results(
            {
                "readonly_verify": True,
                "authorization_scope": {"readonly_verify": True},
                "discovery_evidence": {
                    "screenshot_paths": [
                        {"path": "/tmp/a.png", "exists": False},
                        {"path": "/tmp/b.png", "exists": False},
                    ]
                },
            }
        )
        struct = facts["structured_results"]
        self.assertEqual(struct.get("screenshot_confirmed"), 0)
        self.assertEqual(struct.get("screenshot_ref_count"), 2)
        summary = summarize_discovery_evidence(facts)
        # 只读：未落盘引用不进入交付摘要，也不计入返回字段
        self.assertNotIn("截图", summary["text"])
        self.assertEqual(summary.get("screenshot_confirmed"), 0)
        self.assertEqual(summary.get("screenshot_unconfirmed_refs"), 0)
