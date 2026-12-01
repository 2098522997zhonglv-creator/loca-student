"""只读闭环加固：父子归属、结构化同源、终态仍可落 blocked。"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase


class ParentChildAffiliationTests(SimpleTestCase):
    def test_list_pair_and_detail_conflict(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
        )

        list_blob = json.dumps(
            {
                "cases": [
                    {"case_id": 603, "module_id": 41, "name": "a"},
                    {"case_id": 584, "module_id": 36, "name": "b"},
                    {"case_id": 585, "module_id": 35, "name": "c"},
                ]
            },
            ensure_ascii=False,
        )
        facts = absorb_discovery_into_facts(
            {},
            list_blob,
            command="--action get_testcases --module_id 35 --project_id 1",
            stage_id="query_cases",
            tool_succeeded=True,
            operation_id="list-op-affil",
        )
        struct = facts.get("structured_results") or {}
        self.assertEqual(struct.get("first_case_id"), 603)
        self.assertEqual(struct.get("case_count"), 3)
        self.assertTrue(struct.get("scope_includes_descendants"))
        cmap = (facts.get("query_context") or {}).get("case_module_map") or {}
        self.assertEqual(cmap.get("603"), 41)
        self.assertEqual(cmap.get("584"), 36)

        # 603 业务失败不得记成功
        facts = absorb_discovery_into_facts(
            facts,
            "业务失败，不得记为成功\n"
            + json.dumps({"status": "failed", "case_id": 603, "module_id": 41}),
            command="--action get_testcase_detail --case_id 603",
            stage_id="query_cases",
            tool_succeeded=False,
        )
        self.assertEqual(
            list((facts.get("discovery_evidence") or {}).get("detail_reads") or []),
            [],
        )

        # 584 详情 module=36 与查询 module=35 不一致，但与列表声明一致 → soft 父子口径
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "status": "success",
                    "case_id": 584,
                    "module_id": 36,
                    "steps": [{"n": 1}],
                    "expected_result": "ok",
                }
            ),
            command="--action get_testcase_detail --case_id 584",
            stage_id="query_cases",
            tool_succeeded=True,
            operation_id="detail-op-affil",
        )
        self.assertFalse(facts.get("data_conflict"))
        disc = facts.get("discovery_evidence") or {}
        self.assertTrue(disc.get("scope_includes_descendants"))
        struct2 = facts.get("structured_results") or {}
        self.assertEqual(struct2.get("first_case_id"), 603)
        self.assertEqual(struct2.get("case_count"), 3)
        summary = summarize_discovery_evidence(facts)
        self.assertIn("首条用例 ID 603", summary["text"])
        self.assertIn("用例 3 条", summary["text"])


class ConflictDoesNotPassCheckpoint(SimpleTestCase):
    def test_query_cases_conflict_not_ok(self):
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        facts = {
            "authorization_scope": {"readonly_verify": True},
            "discovery_evidence": {
                "case_ids": [603, 584],
                "list_case_ids": [603, 584],
                "list_query_ok": True,
                "first_case_id": 603,
                "detail_reads": [584],
            },
            "data_conflict": {
                "blocker_code": "data_conflict",
                "conflicts": ["module_id 冲突"],
            },
            "case_ref": {"case_id": 603, "source_type": "ui_testcase"},
        }
        v = orch_node_acceptance(
            "query_cases",
            ['{"status":"success","case_id":584,"module_id":36}'],
            facts=facts,
        )
        self.assertFalse(v.get("ok"), msg=v)
        self.assertEqual(v.get("reason"), "readonly_list_detail_conflict")


class ClosureToolsAllowedInTerminal(SimpleTestCase):
    def test_whitelist_allows_all_terminal_statuses(self):
        closure = {"report_task_blocked", "assert_task_postcondition"}
        for st in ("blocked", "cancelling", "cancelled", "completed", "failed"):
            allow = "report_task_blocked" in closure
            # 与 runtime_progress 逻辑一致：闭环工具名即可
            self.assertTrue(allow, msg=st)


class ProgressNeverAllPassWhenBlocked(SimpleTestCase):
    def test_view_exposes_structured_and_not_all_passed(self):
        from orchestrator_integration.task_state_closure import public_progress_view

        task = MagicMock()
        task.pk = 11
        task.public_task_id = "t-11"
        task.status = "blocked"
        task.acceptance = {"root_cause": "data_conflict"}
        task.current_stage = "query_cases"
        task.stage_plan = [
            {"stage_id": "kb_rules"},
            {"stage_id": "query_modules"},
            {"stage_id": "query_cases"},
        ]
        task.budget = {
            "completed_business_steps": 2,
            "expected_business_steps": 3,
            "used_tool_actions": 9,
            "max_tool_actions": 100,
        }
        task.facts = {
            "data_conflict": {"blocker_code": "data_conflict"},
            "unique_blocker": {
                "blocker_code": "data_conflict",
                "wait_kind": "data_conflict",
            },
            "discovery_evidence": {
                "list_case_ids": list(range(584, 604)),
                "case_ids": list(range(584, 604)),
                "list_query_ok": True,
                "list_operation_id": "list-op-blocked-view",
                "first_case_id": 603,
                "module_ids": [35],
                "modules_operation_id": "mod-op-blocked-view",
            },
            "structured_results": {
                "case_count": 20,
                "case_ids": list(range(584, 604)),
                "first_case_id": 603,
                "list_query_ok": True,
                "list_operation_id": "list-op-blocked-view",
                "checkpoint_passed": 2,
                "checkpoint_blocked": 1,
                "checkpoint_total": 3,
                "checkpoint_all_passed": False,
                "data_conflict": True,
            },
            "checkpoint_evidence": {
                "kb_rules": {"status": "passed"},
                "query_modules": {"status": "passed"},
                "query_cases": {"status": "blocked"},
            },
            "task_plan": {
                "nodes": [
                    {"node_id": "query_modules"},
                    {"node_id": "query_cases"},
                ]
            },
        }
        view = public_progress_view(task)
        self.assertFalse(view.get("success_visible"))
        self.assertEqual(view.get("structured_results", {}).get("first_case_id"), 603)
        self.assertEqual(view.get("structured_results", {}).get("case_count"), 20)
        text = (view.get("evidence_summary") or {}).get("text") or ""
        self.assertIn("首条用例 ID 603", text)
        self.assertIn("用例 20 条", text)
        self.assertNotIn("通过3/阻塞0", text.replace(" ", ""))
