"""复杂任务闭环护栏：数据冲突 / 批量子结果 / 终答与任务卡一致 / 空查询语义。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from django.test import SimpleTestCase


class DataConflictAffiliationTests(SimpleTestCase):
    def test_list_then_detail_module_mismatch_is_data_conflict(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            detect_affiliation_conflict,
            summarize_discovery_evidence,
        )

        list_blob = json.dumps(
            {
                "status": "success",
                "cases": [
                    {"case_id": 601, "name": "a"},
                    {"case_id": 602, "name": "b"},
                    {"case_id": 603, "name": "c"},
                ],
            },
            ensure_ascii=False,
        )
        facts = absorb_discovery_into_facts(
            {},
            list_blob,
            skill_name="loca-stude",
            command=(
                "python ui_automation_tools.py --action get_testcases "
                "--project_id 1 --module_id 35"
            ),
            stage_id="query_cases",
        )
        self.assertEqual((facts.get("query_context") or {}).get("module_id"), 35)
        self.assertIn("603", (facts.get("query_context") or {}).get("case_module_map") or {})

        detail_blob = json.dumps(
            {
                "status": "success",
                "case_id": 603,
                "module_id": 41,
                "project_id": 1,
                "name": "c",
            },
            ensure_ascii=False,
        )
        conflict = detect_affiliation_conflict(
            facts,
            detail_blob,
            command=(
                "python ui_automation_tools.py --action get_testcase_detail "
                "--case_id 603"
            ),
        )
        self.assertIsNotNone(conflict)
        self.assertEqual(conflict.get("blocker_code"), "data_conflict")

        facts2 = absorb_discovery_into_facts(
            facts,
            detail_blob,
            skill_name="loca-stude",
            command=(
                "python ui_automation_tools.py --action get_testcase_detail "
                "--case_id 603"
            ),
            stage_id="query_cases",
        )
        self.assertTrue(facts2.get("data_conflict"))
        ckpt = (facts2.get("checkpoint_evidence") or {}).get("query_cases") or {}
        self.assertEqual(ckpt.get("status"), "blocked")
        # 冲突详情不得绑定为合格 case_ref（保留列表证据）
        summary = summarize_discovery_evidence(facts2)
        self.assertIn("数据冲突", summary.get("text") or "")

    def test_matching_module_is_not_conflict(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            detect_affiliation_conflict,
        )

        facts = absorb_discovery_into_facts(
            {},
            '{"cases":[{"case_id":10}]}',
            command="--action get_testcases --module_id 35",
        )
        detail = '{"case_id":10,"module_id":35}'
        self.assertIsNone(
            detect_affiliation_conflict(
                facts,
                detail,
                command="--action get_testcase_detail --case_id 10",
            )
        )


class BatchPartialAbsorbTests(SimpleTestCase):
    def test_partial_batch_advances_evidence_without_rollback(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_batch_sub_results_into_facts,
        )

        payload = {
            "summary": {"total": 6, "success": 5, "error": 1, "message": "5/6"},
            "results": [
                {
                    "index": 0,
                    "status": "succeeded",
                    "skill_name": "loca-stude",
                    "command": (
                        "python ui_automation_tools.py --action get_testcases "
                        "--module_id 35 --project_id 1"
                    ),
                    "result": json.dumps(
                        {
                            "status": "success",
                            "cases": [
                                {"case_id": 584},
                                {"case_id": 585},
                                {"case_id": 603},
                            ],
                        }
                    ),
                },
                {
                    "index": 1,
                    "status": "succeeded",
                    "skill_name": "loca-stude",
                    "command": "--action get_testcase_detail --case_id 603",
                    "result": json.dumps(
                        {"case_id": 603, "module_id": 41, "project_id": 1}
                    ),
                },
                {
                    "index": 2,
                    "status": "failed",
                    "skill_name": "loca-stude",
                    "command": "--action get_ui_pages --module_id 35",
                    "error": "timeout",
                },
                {
                    "index": 3,
                    "status": "succeeded",
                    "skill_name": "loca-stude",
                    "command": "--action get_modules --project_id 1",
                    "result": '{"modules":[{"module_id":35,"name":"商品中心"}]}',
                },
                {
                    "index": 4,
                    "status": "succeeded",
                    "skill_name": "loca-stude",
                    "command": "--action get_env",
                    "result": "https://ps-local-test.example/",
                },
                {
                    "index": 5,
                    "status": "succeeded",
                    "skill_name": "loca-stude",
                    "command": "--action get_testcase_detail --case_id 602",
                    "result": json.dumps({"case_id": 602, "module_id": 41}),
                },
            ],
        }
        facts = absorb_batch_sub_results_into_facts(
            {}, payload, stage_id="query_cases"
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertIn(584, disc.get("case_ids") or [])
        self.assertTrue(facts.get("data_conflict"))
        batch = facts.get("last_batch_summary") or {}
        self.assertTrue(batch.get("partial") or batch.get("error"))
        # 列表成功证据保留
        self.assertEqual((facts.get("query_context") or {}).get("module_id"), 35)
        sub = facts.get("batch_sub_results") or []
        self.assertTrue(
            any(x.get("status") == "data_conflict" for x in sub if isinstance(x, dict))
        )
        self.assertTrue(
            any(x.get("status") == "failed" for x in sub if isinstance(x, dict))
        )

    def test_query_cases_still_accepts_list_evidence_with_conflict_flag(self):
        """列表已入账时 query_cases 可推进；冲突留给交付阻塞。"""
        from orchestrator_integration.execute_flow_guard import (
            absorb_batch_sub_results_into_facts,
        )
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        payload = {
            "summary": {"total": 2, "success": 2, "error": 0},
            "results": [
                {
                    "index": 0,
                    "status": "succeeded",
                    "command": "--action get_testcases --module_id 35",
                    "result": '{"cases":[{"case_id":584}]}',
                },
                {
                    "index": 1,
                    "status": "succeeded",
                    "command": "--action get_testcase_detail --case_id 584",
                    "result": '{"case_id":584,"module_id":99}',
                },
            ],
        }
        facts = absorb_batch_sub_results_into_facts({}, payload, stage_id="query_cases")
        self.assertTrue(facts.get("data_conflict"))
        v = orch_node_acceptance(
            "query_cases",
            [payload["results"][0]["result"]],
            facts=facts,
        )
        self.assertTrue(v.get("ok"), msg=v)
        # 后续非 query 节点被冲突否决
        v2 = orch_node_acceptance(
            "run_or_browser",
            ['{"status":"success"}'],
            facts=facts,
        )
        self.assertFalse(v2.get("ok"))
        self.assertEqual(v2.get("reason"), "data_conflict")


class FinalReplyVsCardTests(SimpleTestCase):
    def test_early_readonly_complete_claim_must_correct_when_progress_zero(self):
        from orchestrator_integration.final_response_policy import (
            looks_like_early_final_answer,
            should_correct_unverified_delivery,
            correction_for_unverified_delivery,
        )

        text = "只读验收已完成。模块与用例核验通过，到此结束。"
        self.assertTrue(looks_like_early_final_answer(text))
        self.assertTrue(
            should_correct_unverified_delivery(
                response_text=text,
                acceptance={"ok": False, "reasons": ["业务检查点未完成 0/4"]},
                completed_business_steps=0,
                expected_business_steps=4,
            )
        )
        corr = correction_for_unverified_delivery(
            acceptance={
                "ok": False,
                "reasons": ["业务检查点未完成 0/4"],
                "unique_blocker_code": "data_conflict",
            },
            completed_business_steps=0,
            expected_business_steps=4,
            executor_mounted=True,
            budget_remaining=True,
        )
        self.assertIn("0/4", corr)
        self.assertIn("任务卡", corr)
        self.assertIn("data_conflict", corr)

    def test_checkpoint_continue_on_early_final_with_incomplete(self):
        from orchestrator_integration.final_response_policy import (
            should_attempt_checkpoint_continue,
        )

        self.assertTrue(
            should_attempt_checkpoint_continue(
                response_text="只读验收已完成",
                executor_mounted=True,
                user_stopped=False,
                interrupt_detected=False,
                used_tool_actions=20,
                reserved_tool_actions=0,
                max_tool_actions=96,
                completed_business_steps=0,
                expected_business_steps=4,
            )
        )


class EmptyQueryCoverageSemanticsTests(SimpleTestCase):
    def test_unrelated_module_is_not_verified_zero(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            classify_empty_query_result,
        )

        facts = {
            "query_context": {"module_id": 35},
        }
        text = (
            '{"modules":[{"module_id":99,"name":"其它"}],'
            '"pages":[],"cases":[],"total":0}'
        )
        kind = classify_empty_query_result(
            text,
            command="--action get_ui_pages --module_id 35",
            facts=facts,
        )
        self.assertEqual(kind.get("kind"), "unrelated_scope")
        self.assertNotIn("零覆盖", kind.get("label") or "")

        absorbed = absorb_discovery_into_facts(
            facts,
            text,
            command="--action get_ui_pages --module_id 35",
            stage_id="query_cases",
        )
        disc = absorbed.get("discovery_evidence") or {}
        self.assertEqual(disc.get("coverage_claim"), "unverified")
        empty = disc.get("empty_query") or {}
        self.assertEqual(empty.get("kind"), "unrelated_scope")

    def test_empty_same_scope_is_query_no_records(self):
        from orchestrator_integration.execute_flow_guard import (
            classify_empty_query_result,
        )

        kind = classify_empty_query_result(
            '{"pages":[],"cases":[],"total":0}',
            command="--action get_ui_pages --module_id 35",
            facts={"query_context": {"module_id": 35}},
        )
        self.assertEqual(kind.get("kind"), "query_no_records")
        self.assertIn("未发现记录", kind.get("label") or "")


class CheckpointEvidenceCardTests(SimpleTestCase):
    def test_progress_view_exposes_checkpoint_and_conflict(self):
        from orchestrator_integration.task_state_closure import public_progress_view

        task = MagicMock()
        task.public_task_id = "t-closure-1"
        task.pk = 9
        task.status = "blocked"
        task.current_stage = "query_cases"
        task.stage_plan = [
            {"stage_id": "query_cases"},
            {"stage_id": "fetch_conditions"},
            {"stage_id": "run_or_browser"},
            {"stage_id": "assert_and_deliver"},
        ]
        task.budget = {
            "completed_business_steps": 0,
            "expected_business_steps": 4,
            "used_tool_actions": 19,
            "max_tool_actions": 96,
        }
        task.acceptance = {"root_cause": "data_conflict"}
        task.facts = {
            "discovery_evidence": {
                "case_ids": [584, 603],
                "has_discovery": True,
            },
            "checkpoint_evidence": {
                "query_cases": {
                    "status": "blocked",
                    "reason": "data_conflict",
                    "evidence": {"conflict": {"expected_module_id": 35}},
                }
            },
            "data_conflict": {
                "blocker_code": "data_conflict",
                "conflicts": ["module_id 冲突：查询上下文 module_id=35，详情返回 [41]"],
            },
            "unique_blocker": {
                "blocker_code": "data_conflict",
                "wait_kind": "data_conflict",
            },
            "last_batch_summary": {
                "total": 6,
                "success": 5,
                "error": 1,
                "partial": True,
            },
        }
        view = public_progress_view(task)
        self.assertEqual(view.get("wait_kind"), "data_conflict")
        self.assertIn("数据冲突", view.get("wait_label") or "")
        self.assertTrue(view.get("checkpoint_evidence"))
        self.assertTrue(view.get("data_conflict"))
        text = (view.get("evidence_summary") or {}).get("text") or ""
        self.assertIn("数据冲突", text)
        self.assertIn("批量子结果", text)
