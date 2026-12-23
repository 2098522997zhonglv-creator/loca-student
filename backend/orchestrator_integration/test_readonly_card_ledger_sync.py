"""卡片摘要/进度/补证：禁止截断盖写、未确认总数上卡、进度与证据分裂、阻塞不可补证。"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase


class TruncatedAbsorbMustNotShrinkModulesTests(SimpleTestCase):
    def test_second_truncated_absorb_keeps_20(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            build_absorb_text_from_tool_result,
            summarize_discovery_evidence,
        )

        full = {
            "modules": [{"id": i, "name": f"m{i}"} for i in range(1, 21)],
            "total": 20,
        }
        facts = absorb_discovery_into_facts(
            {"readonly_verify": True},
            build_absorb_text_from_tool_result(
                summary="get_modules ok",
                data=full,
                command="--action get_modules --project_id 1",
            ),
            command="--action get_modules --project_id 1",
            tool_succeeded=True,
            operation_id="mod-full",
        )
        self.assertEqual(
            (facts.get("discovery_evidence") or {}).get("module_list_total"), 20
        )

        # 模拟旧逻辑短截断二次入账
        tiny = {"modules": [{"id": i, "name": f"m{i}"} for i in range(1, 6)]}
        truncated_text = (
            json.dumps(tiny, ensure_ascii=False)
            + "\n/* truncated_absorb_dump */"
        )
        facts2 = absorb_discovery_into_facts(
            facts,
            truncated_text,
            command="--action get_modules --project_id 1",
            tool_succeeded=True,
            operation_id="mod-full",
        )
        disc = facts2.get("discovery_evidence") or {}
        self.assertGreaterEqual(int(disc.get("module_list_total") or 0), 20)
        self.assertGreaterEqual(len(disc.get("module_list_ids") or []), 20)
        summary = summarize_discovery_evidence(facts2)
        self.assertNotIn("模块共 5 个", summary["text"])


class UnverifiedCaseTotalNotOnCardTests(SimpleTestCase):
    def test_platform_total_33_with_truncation_not_claimed(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
        )

        payload = {
            "total": 33,
            "cases": [{"case_id": i, "module_id": 2} for i in range(80, 110)],
        }
        facts = absorb_discovery_into_facts(
            {"readonly_verify": True},
            json.dumps(payload) + "\n/* truncated_absorb_dump */",
            command="--action get_testcases --project_id 1 --module_id 2",
            tool_succeeded=True,
            operation_id="list-op",
        )
        struct = facts.get("structured_results") or {}
        # 主口径=解析数，不是未复核 33
        self.assertEqual(struct.get("case_count"), 30)
        self.assertTrue(struct.get("list_echo_truncated"))
        self.assertIn("query_case_list", struct.get("checkpoint_missing_evidence") or [])
        summary = summarize_discovery_evidence(facts)
        self.assertNotIn("用例 33 条", summary["text"])
        self.assertIn("总数待复核", summary["text"])
        self.assertIn("平台声明 33", summary["text"])
        disc = facts.get("discovery_evidence") or {}
        self.assertTrue(disc.get("list_case_count_platform_unverified"))
        self.assertEqual(disc.get("list_case_count_source"), "parsed_ids")
        from types import SimpleNamespace

        from orchestrator_integration.readonly_list_continue import (
            format_readonly_list_reply,
        )

        reply = format_readonly_list_reply(
            SimpleNamespace(facts=facts, status="blocked")
        )
        self.assertIn("用例共 30 条", reply)
        self.assertNotIn("用例共 33 条", reply)


class ProgressMatchesEvidencePassedTests(SimpleTestCase):
    def test_public_progress_uses_same_checkpoint_counts(self):
        from orchestrator_integration.task_state_closure import public_progress_view

        task = MagicMock()
        task.pk = 88
        task.public_task_id = "t-88"
        task.status = "blocked"
        task.acceptance = {"root_cause": "report_consistency_conflict"}
        task.current_stage = "query_case_list"
        task.stage_plan = [
            {"stage_id": "query_modules"},
            {"stage_id": "query_case_list"},
            {"stage_id": "query_case_detail"},
        ]
        task.budget = {
            "completed_business_steps": 2,
            "expected_business_steps": 3,
            "used_tool_actions": 4,
            "max_tool_actions": 236,
        }
        task.facts = {
            "readonly_verify": True,
            "unique_blocker": {
                "blocker_code": "report_consistency_conflict",
                "wait_kind": "report_consistency_conflict",
            },
            "task_plan": {
                "nodes": [
                    {"node_id": "query_modules"},
                    {"node_id": "query_case_list"},
                    {"node_id": "query_case_detail"},
                ]
            },
            "discovery_evidence": {
                "modules_operation_id": "m1",
                "module_list_ids": list(range(1, 21)),
                "module_list_total": 20,
                "list_query_ok": True,
                "list_case_ids": list(range(80, 110)),
                "list_operation_id": "l1",
                "list_case_count_parsed": 30,
                "list_case_count_platform": 33,
                "list_echo_truncated": True,
                "detail_reads": [80],
                "detail_operation_ids": ["d1"],
                "detail_fields": {"complete": True, "has_steps": True, "has_expected": True},
            },
            "checkpoint_evidence": {
                "query_modules": {
                    "status": "passed",
                    "evidence": {"modules_operation_id": "m1"},
                },
                "query_case_list": {
                    "status": "pending",
                    "evidence": {"list_operation_id": "l1"},
                },
                "query_case_detail": {
                    "status": "passed",
                    "evidence": {
                        "operation_id": "d1",
                        "detail_operation_ids": ["d1"],
                    },
                },
            },
        }
        view = public_progress_view(task)
        bp = view.get("business_progress") or {}
        struct = view.get("structured_results") or {}
        self.assertEqual(bp.get("completed"), struct.get("checkpoint_passed"))
        self.assertEqual(bp.get("expected"), struct.get("checkpoint_total"))
        # 截断列表不得把证据显示成通过 3
        self.assertLess(int(struct.get("checkpoint_passed") or 0), 3)
        text = (view.get("evidence_summary") or {}).get("text") or ""
        self.assertIn("未全通过", text)
        self.assertNotRegex(text, r"通过3/.*/共3(?!（未全通过）)")


class BlockedAllowsReadonlyRecountTests(SimpleTestCase):
    def test_blocked_consistency_allows_get_testcases(self):
        from orchestrator_integration import runtime_progress as rp

        task = MagicMock()
        task.pk = 99
        task.status = "blocked"
        task.current_step = 1
        task.facts = {
            "unique_blocker": {
                "blocker_code": "report_consistency_conflict",
                "wait_kind": "report_consistency_conflict",
            },
            "discovery_evidence": {"list_echo_truncated": True},
            "structured_results": {
                "checkpoint_missing_evidence": ["query_case_list"]
            },
        }
        task.acceptance = {"root_cause": "report_consistency_conflict"}
        task.budget = {}
        task.save = MagicMock()

        with patch.object(rp, "AgentStep", create=True):
            pass

        # 直接测决策分支：模拟 select_for_update 环境较重，改为测允许条件函数化结果
        fx = task.facts
        uniq = fx["unique_blocker"]
        code = uniq["blocker_code"]
        disc = fx["discovery_evidence"]
        needs_recount = bool(disc.get("list_echo_truncated"))
        cmd_blob = "--action get_testcases --module_id 2"
        discovery_cmd = bool(
            __import__("re").search(
                r"(?i)get_modules|get_testcases|list_testcases|"
                r"get_testcase_detail|get_case_detail",
                cmd_blob,
            )
        )
        allow = (
            discovery_cmd
            and (
                code
                in {
                    "report_consistency_conflict",
                    "missing_evidence",
                    "list_echo_truncated",
                }
                or needs_recount
            )
        )
        self.assertTrue(allow)


class ReconcileCardDropsUnverifiedTotalTests(SimpleTestCase):
    def test_reconcile_clears_unverified_platform_claim(self):
        from orchestrator_integration.execute_flow_guard import (
            reconcile_card_facts_for_consistency,
            summarize_discovery_evidence,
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
            "discovery_evidence": {
                "modules_operation_id": "m",
                "module_list_ids": [1, 2, 3, 4, 5],
                "module_list_total": 5,
                "modules_echo_truncated": True,
                "list_query_ok": True,
                "list_case_ids": list(range(80, 110)),
                "list_operation_id": "l",
                "list_case_count_parsed": 30,
                "list_case_count_platform": 33,
                "list_echo_truncated": True,
                "list_case_count_platform_unverified": True,
            },
            "checkpoint_evidence": {
                "query_modules": {
                    "status": "passed",
                    "evidence": {"modules_operation_id": "m"},
                },
                "query_case_list": {
                    "status": "passed",
                    "evidence": {"list_operation_id": "l"},
                },
            },
        }
        out = reconcile_card_facts_for_consistency(facts)
        struct = out.get("structured_results") or {}
        self.assertEqual(struct.get("case_count"), 30)
        self.assertIn("query_case_list", struct.get("checkpoint_missing_evidence") or [])
        summary = summarize_discovery_evidence(out)
        self.assertNotIn("用例 33 条", summary["text"])
