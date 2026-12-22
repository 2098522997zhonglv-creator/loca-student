"""模块用例覆盖：列表 N 条不得用抽样交付冒充全量。"""
from django.test import SimpleTestCase


class ModuleCaseCoverageTests(SimpleTestCase):
    def test_extract_and_absorb_executed_ids(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_executed_case_ids,
            assess_module_case_coverage,
            extract_executed_case_ids,
        )

        ids = extract_executed_case_ids(
            "python ui_automation_tools.py --action execute_testcase --testcase_id 615",
            "shot case_616_step1.png",
        )
        self.assertIn(615, ids)
        self.assertIn(616, ids)
        ids2 = extract_executed_case_ids(
            "跑用例 case_id=617 并截图",
            "用例ID：618 PASS",
            allow_ids=[617, 618, 619],
        )
        self.assertEqual(ids2, [617, 618])
        # 不在列表内的商品 id 不得计入
        self.assertEqual(
            extract_executed_case_ids(
                "goto goods?id=264370 case_id=264370",
                "",
                allow_ids=[615, 616],
            ),
            [],
        )

        facts = {
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": list(range(601, 633)),  # 32 ids
                "list_case_count_parsed": 32,
            }
        }
        facts = absorb_executed_case_ids(
            facts,
            command="await page.screenshot({path: dir + '/case_615_step8.png'})",
            tool_succeeded=True,
        )
        cov = assess_module_case_coverage(facts)
        self.assertEqual(cov["listed"], 32)
        self.assertEqual(cov["executed"], 1)
        self.assertFalse(cov["complete"])
        self.assertEqual(cov["remaining"], 31)

    def test_readonly_list_does_not_require_execution(self):
        from orchestrator_integration.execute_flow_guard import (
            assess_module_case_coverage,
        )

        facts = {
            "task_goal": {"path": "readonly", "do_not_execute": True},
            "readonly_verify": True,
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [1, 2],
                "list_case_count_parsed": 2,
                "executed_case_ids": [],
            },
        }
        cov = assess_module_case_coverage(facts)
        self.assertEqual(cov["listed"], 2)
        self.assertEqual(cov["executed"], 0)
        self.assertTrue(cov["complete"])
        self.assertEqual(cov["remaining"], 0)

    def test_coverage_complete_when_executed_ge_listed(self):
        from orchestrator_integration.execute_flow_guard import (
            assess_module_case_coverage,
        )

        facts = {
            "discovery_evidence": {
                "list_case_ids": [1, 2, 3],
                "list_case_count_parsed": 3,
                "executed_case_ids": [1, 2, 3],
            }
        }
        cov = assess_module_case_coverage(facts)
        self.assertTrue(cov["complete"])
        self.assertEqual(cov["remaining"], 0)

    def test_assess_merges_ledger_and_tool_calls(self):
        from orchestrator_integration.execute_flow_guard import (
            assess_module_case_coverage,
        )

        facts = {
            "discovery_evidence": {
                "list_case_ids": [615, 614, 613],
                "list_case_count_parsed": 3,
                "executed_case_ids": [615],
            },
            "execute_ledger": {"completed_case_ids": [614]},
            "tool_call_ledger": [
                {
                    "status": "succeeded",
                    "command": "execute_testcase --testcase_id 613",
                    "summary": "ok",
                }
            ],
        }
        cov = assess_module_case_coverage(facts)
        self.assertEqual(cov["executed"], 3)
        self.assertTrue(cov["complete"])

    def test_nudge_and_postcondition_reject_partial(self):
        from orchestrator_integration.execute_flow_guard import (
            append_module_case_coverage_nudge,
        )
        from orchestrator_integration.execution_policy import evaluate_post_condition

        facts = {
            "discovery_evidence": {
                "list_case_ids": list(range(1, 33)),
                "list_case_count_parsed": 32,
                "executed_case_ids": list(range(1, 11)),
                "list_query_ok": True,
            },
            "structured_results": {"case_count": 32, "list_query_ok": True},
        }
        nudged = append_module_case_coverage_nudge("ok", facts=facts)
        self.assertIn("模块用例覆盖未完成", nudged)
        self.assertIn("32", nudged)

        tool_results = [
            "playwright-skill page.goto('https://x/#/goods') click fill screenshot\n"
            "execution_id=abc 终态=passed\n"
        ]
        verdict = evaluate_post_condition(
            post_condition="module cases executed",
            playbook_id="testcase_execute",
            tool_results=tool_results,
            facts=facts,
        )
        reasons = " ".join(str(x) for x in (verdict.get("reasons") or []))
        self.assertIn("覆盖未完成", reasons)
        self.assertFalse(verdict.get("ok"))

    def test_final_reply_conflicts_on_sample_stats(self):
        from orchestrator_integration.final_response_policy import (
            detect_final_reply_ledger_conflicts,
        )

        facts = {
            "discovery_evidence": {
                "list_case_ids": list(range(1, 33)),
                "list_case_count_parsed": 32,
                "executed_case_ids": list(range(1, 11)),
                "list_query_ok": True,
            },
            "structured_results": {
                "case_count": 32,
                "list_query_ok": True,
                "executed_case_count": 10,
            },
            "budget": {},
            "tool_call_ledger": [],
        }
        conflicts = detect_final_reply_ledger_conflicts(
            "用例统计维持 10 条：通过 7 / 失败 3。模块回归已完成。",
            facts=facts,
        )
        self.assertTrue(any("32" in c for c in conflicts))
