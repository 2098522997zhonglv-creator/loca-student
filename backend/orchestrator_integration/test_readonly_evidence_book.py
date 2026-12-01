"""工具已返回但检查点未入账：中间件路径必须登记 op_id；可从 AgentStep 回填。"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase


class FinishCallAbsorbsDiscoveryTests(SimpleTestCase):
    def test_finish_call_shaped_payload_books_list_operation_id(self):
        """模拟 finish_call 拼装的 summary+data+command+op_id 入账。"""
        import json

        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        result = {
            "status": "succeeded",
            "operation_id": "d450fd6eaedc49a5",
            "summary": "共 45 条用例 first case_id=80",
            "data": {
                "raw_text": '{"total":45,"cases":[{"case_id":80},{"case_id":81}]}'
            },
        }
        absorb_text = (
            str(result.get("summary") or "")
            + "\n"
            + json.dumps(result.get("data") or {}, ensure_ascii=False)
        )
        facts = absorb_discovery_into_facts(
            {"readonly_verify": True},
            absorb_text,
            skill_name="loca-stude",
            command="--action get_testcases --project_id 1 --module_id 2",
            stage_id="query_cases",
            tool_succeeded=True,
            operation_id="d450fd6eaedc49a5",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertTrue(disc.get("list_query_ok"))
        self.assertEqual(disc.get("list_operation_id"), "d450fd6eaedc49a5")
        self.assertEqual(disc.get("first_case_id"), 80)


class BackfillFromStepsTests(SimpleTestCase):
    def test_backfill_registers_detail_op_from_agent_step(self):
        from orchestrator_integration.execute_flow_guard import (
            backfill_discovery_from_agent_steps,
        )

        task = MagicMock()
        task.pk = 22
        task.current_stage = "query_cases"
        task.facts = {
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [80],
                "list_operation_id": "list-op",
                "first_case_id": 80,
            }
        }

        step = MagicMock()
        step.status = "succeeded"
        step.operation_id = "ded4b3fcd2794134"
        step.tool_name = "loca-stude"
        step.tool_output_summary = (
            '{"case_id":80,"name":"x","steps":[{"n":1}],'
            '"expected_result":"ok"}'
        )
        step.structured_result = {
            "status": "succeeded",
            "operation_id": "ded4b3fcd2794134",
            "data": {
                "raw_text": (
                    '{"case_id":80,"steps":[{"n":1,"action":"打开"}],'
                    '"expected_result":"按权限过滤"}'
                )
            },
        }
        step.tool_input = {
            "command": "--action get_testcase_detail --project_id 1 --case_id 80"
        }

        with patch(
            "orchestrator_integration.models.AgentStep.objects.filter"
        ) as filt:
            filt.return_value.order_by.return_value.__getitem__ = (
                lambda self, idx: [step]
            )
            # simpler: make filter().order_by() return list-like
            class _QS(list):
                def order_by(self, *a, **k):
                    return self

            filt.return_value = _QS([step])
            out = backfill_discovery_from_agent_steps(task)

        disc = out.get("discovery_evidence") or {}
        self.assertIn("ded4b3fcd2794134", disc.get("detail_operation_ids") or [])
        self.assertIn(80, disc.get("detail_reads") or [])
        fields = disc.get("detail_fields") or {}
        self.assertTrue(fields.get("complete"))


class ReadonlyNodesInferTests(SimpleTestCase):
    def test_readonly_nodes_skip_execute_requirement(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        facts = {
            "task_plan": {
                "nodes": [
                    {"node_id": "kb_rules"},
                    {"node_id": "query_modules"},
                    {"node_id": "query_cases"},
                ]
            },
            "discovery_evidence": {
                # 计划含 query_modules + query_cases：模块/列表/详情须分别入账
                "modules_operation_id": "op-mod",
                "module_list_total": 2,
                "module_list_ids": [1, 2],
                "list_query_ok": True,
                "list_case_ids": [80],
                "detail_reads": [80],
                "detail_fields": {
                    "has_steps": True,
                    "has_expected": True,
                    "complete": True,
                },
                "list_operation_id": "op-list",
                "detail_operation_ids": ["op-detail"],
            },
            "checkpoint_evidence": {
                "query_modules": {
                    "status": "passed",
                    "reason": "modules_list_ok",
                    "evidence": {
                        "modules_operation_id": "op-mod",
                        "operation_id": "op-mod",
                    },
                },
                "query_cases": {
                    "status": "passed",
                    "reason": "list_detail_ok",
                    "evidence": {
                        "list_operation_id": "op-list",
                        "operation_id": "op-list",
                        "detail_operation_ids": ["op-detail"],
                        "ids": [80],
                    },
                },
            },
        }
        verdict = evaluate_post_condition(
            post_condition="x",
            tool_results=["get_modules", "get_testcases", "get_testcase_detail"],
            playbook_id="testcase_execute",
            auth_scope={},  # 故意不带 readonly 标记，靠节点推断
            facts=facts,
        )
        self.assertTrue(verdict.get("ok"), verdict)
        self.assertFalse(
            any("execute_testcase" in str(r) for r in verdict.get("reasons") or [])
        )
