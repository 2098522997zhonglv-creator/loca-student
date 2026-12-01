"""列表/详情分账：批次详情不得改写列表证据；外层 blocked 不被记成 succeeded。"""

from __future__ import annotations

import json

from django.test import SimpleTestCase


class ListDetailLedgerAbsorbTests(SimpleTestCase):
    def test_detail_batch_does_not_rewrite_list_operation_id(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        facts = absorb_discovery_into_facts(
            {"readonly_verify": True},
            json.dumps(
                {
                    "cases": [
                        {"case_id": 80, "module_id": 2},
                        {"case_id": 79, "module_id": 2},
                        {"case_id": 78, "module_id": 2},
                    ],
                    "total": 45,
                }
            ),
            command="--action get_testcases --project_id 1 --module_id 2",
            tool_succeeded=True,
            operation_id="163214f737fa4ca4",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertEqual(disc.get("list_operation_id"), "163214f737fa4ca4")
        self.assertEqual(int(disc.get("first_case_id") or 0), 80)

        # 详情批次（混合命令 + 外层详情 op）不得改写列表
        facts2 = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "cases": [{"case_id": 40, "module_id": 2}],
                    "detail": {"case_id": 78, "module_id": 2},
                }
            ),
            command=(
                "--action get_testcases --project_id 1 --module_id 2\n"
                "--action get_testcase_detail --case_id 78"
            ),
            tool_succeeded=True,
            operation_id="2ea9926440d74af7",
        )
        disc2 = facts2.get("discovery_evidence") or {}
        self.assertEqual(disc2.get("list_operation_id"), "163214f737fa4ca4")
        self.assertEqual(int(disc2.get("first_case_id") or 0), 80)
        self.assertTrue(disc2.get("list_rewrite_rejected"))

    def test_cases_blob_without_list_cmd_does_not_overwrite_frozen_list(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        facts = absorb_discovery_into_facts(
            {"readonly_verify": True},
            json.dumps({"cases": [{"case_id": 80}, {"case_id": 79}]}),
            command="--action get_testcases --project_id 1 --module_id 2",
            tool_succeeded=True,
            operation_id="list-op-1",
        )
        facts2 = absorb_discovery_into_facts(
            facts,
            json.dumps({"cases": [{"case_id": 40, "title": "noise"}]}),
            command="",  # 空命令 + cases 形载荷
            tool_succeeded=True,
            operation_id="detail-op-noise",
        )
        disc = facts2.get("discovery_evidence") or {}
        self.assertEqual(disc.get("list_operation_id"), "list-op-1")
        self.assertEqual(int(disc.get("first_case_id") or 0), 80)

    def test_data_conflict_does_not_unpass_list_checkpoint(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            sync_structured_results,
            update_checkpoint_evidence,
        )

        facts = absorb_discovery_into_facts(
            {"readonly_verify": True},
            json.dumps({"cases": [{"case_id": 80, "module_id": 2}]}),
            command="--action get_testcases --project_id 1 --module_id 2",
            tool_succeeded=True,
            operation_id="list-ok",
        )
        facts = update_checkpoint_evidence(
            facts,
            stage_id="query_case_detail",
            status="passed",
            evidence={"operation_id": "detail-ok", "object_id": "80"},
            reason="detail_ok",
        )
        facts = sync_structured_results(facts)
        passed_before = int(
            (facts.get("structured_results") or {}).get("checkpoint_passed") or 0
        )
        self.assertGreaterEqual(passed_before, 1)

        # 冲突只挡详情，列表 passed 不得被 hard_override
        facts = update_checkpoint_evidence(
            facts,
            stage_id="query_case_list",
            status="blocked",
            evidence={"summary": "should not unpass list"},
            reason="data_conflict",
        )
        list_st = (
            (facts.get("checkpoint_evidence") or {})
            .get("query_case_list", {})
            .get("status")
        )
        self.assertEqual(list_st, "passed")

    def test_classify_blocked_json_outer_not_succeeded(self):
        from orchestrator_integration.tool_result import classify_skill_output

        raw = json.dumps(
            {
                "status": "blocked",
                "execution_status": "blocked",
                "error_code": "action_denied",
                "summary": "只读任务禁止 login",
            },
            ensure_ascii=False,
        )
        tr = classify_skill_output(
            text=raw,
            skill_name="playwright-skill",
            command="await page.fill('#user','x'); // login",
            exit_code=0,
        )
        self.assertEqual(tr.status, "blocked")
        self.assertNotEqual(tr.status, "succeeded")
        self.assertEqual(
            str((tr.data or {}).get("execution_status") or ""), "blocked"
        )
