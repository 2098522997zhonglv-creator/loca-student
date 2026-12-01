"""工具结果入账 + 终答台账门禁：禁止 20→5、详情空归属、计数反写、假 3/3。"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from django.test import SimpleTestCase


class ModuleIdAndTotalAbsorbTests(SimpleTestCase):
    def test_mixed_id_and_module_id_keeps_total_20(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
        )

        mods = {
            "modules": [
                {
                    "id": i,
                    **({"module_id": i} if i <= 5 else {}),
                    "name": f"m{i}",
                }
                for i in range(1, 21)
            ]
        }
        facts = absorb_discovery_into_facts(
            {"readonly_verify": True},
            json.dumps(mods),
            command="--action get_modules --project_id 1",
            tool_succeeded=True,
            operation_id="1b8ce92aee2a4f0f",
        )
        disc = facts.get("discovery_evidence") or {}
        struct = facts.get("structured_results") or {}
        self.assertEqual(disc.get("module_list_total"), 20)
        self.assertEqual(len(disc.get("module_list_ids") or []), 20)
        self.assertEqual(struct.get("module_count"), 20)
        summary = summarize_discovery_evidence(facts)
        self.assertIn("模块共 20 个", summary["text"])
        self.assertNotIn("模块共 5 个", summary["text"])


class DetailAffiliationFilledTests(SimpleTestCase):
    def test_detail_affiliation_not_none_when_payload_has_ids(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
        )

        facts = absorb_discovery_into_facts(
            {
                "readonly_verify": True,
                "query_context": {"project_id": 1, "module_id": 2},
            },
            json.dumps(
                {
                    "cases": [{"case_id": 80, "module_id": 2}],
                    "total": 33,
                }
            ),
            command="--action get_testcases --project_id 1 --module_id 2",
            tool_succeeded=True,
            operation_id="82895fd9590c4860",
        )
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "case_id": 80,
                    "module_id": 2,
                    "project_id": 1,
                    "name": "MC站点专员",
                    "steps": [{"n": 1, "action": "打开"}],
                    "expected_result": "可见",
                }
            ),
            command="--action get_testcase_detail --case_id 80",
            tool_succeeded=True,
            operation_id="e6cd071289824f39",
        )
        aff = (facts.get("discovery_evidence") or {}).get("detail_affiliation") or {}
        self.assertEqual(aff.get("module_id"), 2)
        self.assertEqual(aff.get("project_id"), 1)
        summary = summarize_discovery_evidence(facts)
        self.assertIn("module=2", summary["text"])
        self.assertIn("project=1", summary["text"])
        self.assertNotIn("module=None", summary["text"])


class ListRecountDoesNotOverwriteSuccessTests(SimpleTestCase):
    def test_count_exit_255_keeps_list_ok(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
        )

        facts = absorb_discovery_into_facts(
            {"readonly_verify": True},
            json.dumps(
                {
                    "cases": [
                        {"case_id": i, "module_id": 2} for i in range(80, 113)
                    ],
                    "total": 33,
                }
            ),
            command="--action get_testcases --project_id 1 --module_id 2",
            tool_succeeded=True,
            operation_id="82895fd9590c4860",
        )
        self.assertTrue((facts.get("discovery_evidence") or {}).get("list_query_ok"))
        facts = absorb_discovery_into_facts(
            facts,
            "Traceback...\nexit_code=255\n独立计数失败",
            command="python3 -c \"print(len(open('x').read()))\"",
            tool_succeeded=False,
            operation_id="count-fail-op",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertTrue(disc.get("list_query_ok"))
        self.assertFalse(disc.get("list_query_failed"))
        self.assertTrue(disc.get("list_recount_failed"))
        self.assertEqual(disc.get("list_operation_id"), "82895fd9590c4860")
        summary = summarize_discovery_evidence(facts)
        self.assertNotIn("用例列表查询失败", summary["text"])
        self.assertIn("独立计数/复核失败", summary["text"])


class FinalReplyCannotClaimCompleteWhenMissingTests(SimpleTestCase):
    def test_3_of_3_claim_conflicts_with_missing_evidence(self):
        from orchestrator_integration.final_response_policy import (
            detect_final_reply_ledger_conflicts,
            should_correct_ledger_conflict,
        )

        facts = {
            "structured_results": {
                "checkpoint_all_passed": False,
                "checkpoint_passed": 2,
                "checkpoint_total": 3,
                "checkpoint_expected": [
                    "query_modules",
                    "query_case_list",
                    "query_case_detail",
                ],
                "checkpoint_missing_evidence": ["query_case_detail"],
            },
            "discovery_evidence": {},
        }
        text = "只读验收完成：业务检查点 3/3、100%，有效业务证据 4 项。"
        conflicts = detect_final_reply_ledger_conflicts(
            text,
            facts=facts,
            budget={
                "completed_business_steps": 2,
                "expected_business_steps": 3,
            },
        )
        self.assertTrue(conflicts)
        self.assertTrue(
            any("未全通过" in c or "完成" in c for c in conflicts)
        )
        self.assertTrue(
            should_correct_ledger_conflict(
                text,
                facts=facts,
                budget={
                    "completed_business_steps": 2,
                    "expected_business_steps": 3,
                },
            )
        )


class ReadonlyHidesUnconfirmedScreenshotsTests(SimpleTestCase):
    def test_readonly_summary_omits_unref_shots(self):
        from orchestrator_integration.execute_flow_guard import (
            summarize_discovery_evidence,
        )

        facts = {
            "readonly_verify": True,
            "authorization_scope": {"readonly_verify": True},
            "discovery_evidence": {
                "screenshot_paths": [
                    {"path": "/a.png", "exists": False},
                    {"path": "/b.png", "exists": False},
                    {"path": "/c.png", "exists": False},
                    {"path": "/d.png", "exists": False},
                ]
            },
            "structured_results": {
                "screenshot_confirmed": 0,
                "screenshot_unconfirmed_refs": 4,
                "screenshot_ref_count": 4,
            },
        }
        summary = summarize_discovery_evidence(facts)
        self.assertNotIn("截图", summary["text"])
        self.assertEqual(summary.get("screenshot_unconfirmed_refs"), 0)


class ReadonlyPostcondRequiresLedgerTests(SimpleTestCase):
    def test_assert_fails_when_checkpoint_not_all_passed(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        facts = {
            "readonly_verify": True,
            "discovery_evidence": {
                "modules_operation_id": "m1",
                "list_query_ok": True,
                "list_case_ids": [80],
                "list_operation_id": "l1",
                "detail_reads": [80],
                "detail_operation_ids": ["d1"],
                "detail_fields": {
                    "complete": True,
                    "has_steps": True,
                    "has_expected": True,
                },
            },
            "structured_results": {
                "checkpoint_all_passed": False,
                "checkpoint_missing_evidence": ["query_case_detail"],
                "list_query_ok": True,
                "case_ids": [80],
                "list_operation_id": "l1",
                "detail_operation_ids": ["d1"],
                "modules_operation_id": "m1",
            },
        }
        verdict = evaluate_post_condition(
            post_condition="只读验收完成",
            tool_results=["ok"],
            had_unconfirmed_write=False,
            playbook_id="testcase_execute",
            auth_scope={"readonly_verify": True},
            facts=facts,
        )
        self.assertFalse(verdict.get("ok"), msg=verdict)
        self.assertTrue(
            any("台账未全通过" in r for r in (verdict.get("reasons") or []))
        )
