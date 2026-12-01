"""只读证据门控：KB 命中≠满足、列表失败不得通过、模块数与 op 对齐。"""

from __future__ import annotations

import json

from django.test import SimpleTestCase


class KbHitIsNotSatisfactionTests(SimpleTestCase):
    def test_partial_entry_docs_not_passed(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            assess_kb_rules_satisfaction,
            summarize_discovery_evidence,
        )
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        blob = (
            "相似度 0.91 来源:支付流程说明\n"
            "测试管理平台入口 https://tm.example/manual\n"
            "加购下单支付结算；商城商品 SKU\n"
            "未包含模块列表、用例列表与用例详情的具体查询动作参数说明"
        )
        assess = assess_kb_rules_satisfaction(blob)
        self.assertEqual(assess.get("grade"), "partial")
        self.assertFalse(assess.get("satisfies_checkpoint"))

        facts = absorb_discovery_into_facts(
            {},
            blob,
            skill_name="knowledge_search",
            command="knowledge_search:测试管理查询规则",
            stage_id="kb_rules",
            tool_succeeded=True,
            operation_id="kb-op-partial",
        )
        ck = (facts.get("checkpoint_evidence") or {}).get("kb_rules") or {}
        self.assertEqual(ck.get("status"), "pending")
        self.assertFalse(
            (facts.get("kb_rules_assessment") or {}).get("satisfies_checkpoint")
        )
        self.assertFalse(
            (facts.get("structured_results") or {}).get("checkpoint_all_passed")
        )
        summary = summarize_discovery_evidence(facts)
        self.assertIn("未满足检查点", summary["text"])

        v = orch_node_acceptance(
            "kb_rules",
            [blob],
            facts=facts,
        )
        self.assertFalse(v.get("ok"), msg=v)
        self.assertEqual(v.get("reason"), "kb_rules_partial_or_miss")

    def test_full_query_rules_pass(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        blob = (
            "loca-stude 操作要点：查询模块用 get_modules --project_id；"
            "用例列表 get_testcases --module_id；"
            "用例详情 get_testcase_detail --case_id"
        )
        facts = absorb_discovery_into_facts(
            {},
            blob,
            skill_name="knowledge_search",
            command="knowledge_search:查询规则",
            stage_id="kb_rules",
            operation_id="kb-op-full",
        )
        self.assertTrue(
            (facts.get("kb_rules_assessment") or {}).get("satisfies_checkpoint")
        )
        self.assertEqual(
            ((facts.get("checkpoint_evidence") or {}).get("kb_rules") or {}).get(
                "status"
            ),
            "passed",
        )
        v = orch_node_acceptance("kb_rules", [blob], facts=facts)
        self.assertTrue(v.get("ok"), msg=v)


class ListBusinessRejectedCannotPassTests(SimpleTestCase):
    def test_rejected_list_blocks_query_cases(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
        )
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        facts = absorb_discovery_into_facts(
            {
                "authorization_scope": {"readonly_verify": True},
            },
            "business_rejected：无权查询用例列表\nstatus=failed",
            command="--action get_testcases --module_id 2 --project_id 1",
            stage_id="query_cases",
            tool_succeeded=False,
            operation_id="e7c773dfdc8c45b0",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertTrue(disc.get("list_query_failed"))
        self.assertFalse(disc.get("list_query_ok"))
        self.assertFalse(disc.get("list_case_ids"))
        self.assertEqual(disc.get("list_failed_operation_id"), "e7c773dfdc8c45b0")
        struct = facts.get("structured_results") or {}
        self.assertEqual(struct.get("case_count"), 0)
        self.assertFalse(struct.get("list_query_ok"))
        self.assertEqual(
            ((facts.get("checkpoint_evidence") or {}).get("query_cases") or {}).get(
                "status"
            ),
            "failed",
        )
        summary = summarize_discovery_evidence(facts)
        self.assertIn("用例列表查询失败", summary["text"])
        self.assertIn("e7c773dfdc8c45b0", summary["text"])
        self.assertNotIn("用例 45 条", summary["text"])

        v = orch_node_acceptance(
            "query_cases",
            ["business_rejected"],
            facts=facts,
        )
        self.assertFalse(v.get("ok"), msg=v)
        self.assertEqual(v.get("reason"), "list_query_failed")

    def test_success_list_and_detail_bind_operation_ids(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
        )
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        facts = absorb_discovery_into_facts(
            {"authorization_scope": {"readonly_verify": True}},
            json.dumps(
                {
                    "cases": [
                        {"case_id": 80, "module_id": 2},
                        {"case_id": 81, "module_id": 2},
                    ]
                }
            ),
            command="--action get_testcases --module_id 2",
            stage_id="query_cases",
            tool_succeeded=True,
            operation_id="list-op-ok",
        )
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "status": "success",
                    "case_id": 80,
                    "module_id": 2,
                    "steps": [{"n": 1, "action": "打开列表"}],
                    "expected_result": "按权限过滤可见数据",
                }
            ),
            command="--action get_testcase_detail --case_id 80",
            stage_id="query_cases",
            tool_succeeded=True,
            operation_id="detail-op-ok",
        )
        struct = facts.get("structured_results") or {}
        self.assertTrue(struct.get("list_query_ok"))
        self.assertEqual(struct.get("first_case_id"), 80)
        self.assertEqual(struct.get("list_operation_id"), "list-op-ok")
        self.assertIn("detail-op-ok", struct.get("detail_operation_ids") or [])
        summary = summarize_discovery_evidence(facts)
        self.assertIn("列表 op=list-op-ok", summary["text"])
        self.assertIn("detail-op-ok", summary["text"])
        v = orch_node_acceptance(
            "query_cases",
            ['{"status":"success","case_id":80}'],
            facts=facts,
        )
        self.assertTrue(v.get("ok"), msg=v)
        self.assertEqual(v.get("list_operation_id"), "list-op-ok")


class ModuleListCountNotPollutedTests(SimpleTestCase):
    def test_module_count_from_get_modules_only(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
        )

        mods = {
            "modules": [
                {"id": i, "name": f"m{i}", "module_id": i} for i in range(1, 21)
            ]
        }
        facts = absorb_discovery_into_facts(
            {},
            json.dumps(mods),
            command="--action get_modules --project_id 1",
            stage_id="query_modules",
            tool_succeeded=True,
            operation_id="417a5b1ad3844066",
        )
        struct = facts.get("structured_results") or {}
        self.assertEqual(struct.get("module_count"), 20)
        self.assertEqual(struct.get("modules_operation_id"), "417a5b1ad3844066")

        # 详情零星 module_id 不得把模块数改成 2
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps({"case_id": 80, "module_id": 2, "name": "x"}),
            command="--action get_testcase_detail --case_id 80",
            stage_id="query_cases",
            tool_succeeded=True,
            operation_id="detail-mod-noise",
        )
        struct2 = facts.get("structured_results") or {}
        self.assertEqual(struct2.get("module_count"), 20)
        summary = summarize_discovery_evidence(facts)
        self.assertIn("模块共 20 个", summary["text"])
        self.assertIn("417a5b1ad3844066", summary["text"])
        self.assertNotIn("模块 2 个", summary["text"])
