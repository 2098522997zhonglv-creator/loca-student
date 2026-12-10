"""只读后置条件、列表误判、详情字段与检查点规范 stage。"""

from __future__ import annotations

from django.test import SimpleTestCase


class ReadonlyPostconditionTests(SimpleTestCase):
    def test_readonly_does_not_require_execute_testcase(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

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
                "modules_operation_id": "mod-ro-1",
                "module_list_ids": [2],
                "module_list_total": 1,
                "list_query_ok": True,
                "list_case_ids": [80, 81],
                "list_operation_id": "a787c623fa7c43c3",
                "detail_reads": [80],
                "detail_operation_ids": ["ded4b3fcd2794134"],
                "detail_fields": {
                    "has_steps": True,
                    "has_expected": True,
                    "complete": True,
                },
            },
            "checkpoint_evidence": {
                "query_modules": {
                    "status": "passed",
                    "evidence": {"modules_operation_id": "mod-ro-1"},
                },
                "query_case_list": {
                    "status": "passed",
                    "evidence": {"list_operation_id": "a787c623fa7c43c3"},
                },
                "query_case_detail": {
                    "status": "passed",
                    "evidence": {
                        "operation_id": "ded4b3fcd2794134",
                        "detail_operation_ids": ["ded4b3fcd2794134"],
                    },
                },
            },
            "structured_results": {
                "list_query_ok": True,
                "case_ids": [80],
                "detail_reads": [80],
                "modules_operation_id": "mod-ro-1",
                "list_operation_id": "a787c623fa7c43c3",
                "detail_operation_ids": ["ded4b3fcd2794134"],
                "checkpoint_all_passed": True,
                "checkpoint_expected": [
                    "query_modules",
                    "query_case_list",
                    "query_case_detail",
                ],
                "checkpoint_missing_evidence": [],
                "checkpoint_passed": 3,
                "checkpoint_total": 3,
            },
        }
        # 工具结果里只有查询，没有 execute
        verdict = evaluate_post_condition(
            post_condition="readonly",
            tool_results=[
                "get_modules ok",
                "get_testcases case_id=80",
                "get_testcase_detail case_id=80",
            ],
            playbook_id="task_orchestrator",
            auth_scope={"readonly_verify": True, "forbid_case_execution": True},
            facts=facts,
        )
        self.assertTrue(verdict.get("ok"), verdict)
        self.assertFalse(
            any("execute_testcase" in str(r) for r in (verdict.get("reasons") or []))
        )

    def test_readonly_fails_without_detail_fields(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        facts = {
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [80],
                "detail_reads": [80],
                "detail_fields": {
                    "has_steps": False,
                    "has_expected": False,
                    "complete": False,
                    "missing": ["steps", "expected_result"],
                },
            }
        }
        verdict = evaluate_post_condition(
            post_condition="readonly",
            tool_results=["get_testcases", "get_testcase_detail"],
            playbook_id="task_orchestrator",
            auth_scope={"readonly_verify": True},
            facts=facts,
        )
        self.assertFalse(verdict.get("ok"))
        self.assertTrue(
            any("缺" in str(r) or "步骤" in str(r) for r in verdict.get("reasons") or [])
        )

    def test_readonly_with_succeeded_does_not_trip_weak_assertion(self):
        """列表+详情已入账时，外层 succeeded 不得触发弱断言否决。"""
        from orchestrator_integration.execution_policy import evaluate_post_condition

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
                "modules_operation_id": "mod-ro-weak",
                "module_list_ids": [35],
                "module_list_total": 1,
                "list_query_ok": True,
                "list_case_ids": [603, 602],
                "list_operation_id": "5efedf04a0a84b41",
                "detail_reads": [603],
                "detail_operation_ids": ["cd8e74700bbc48f0"],
                "detail_fields": {
                    "has_steps": True,
                    "has_expected": True,
                    "complete": True,
                },
            },
            "checkpoint_evidence": {
                "query_modules": {
                    "status": "passed",
                    "evidence": {"modules_operation_id": "mod-ro-weak"},
                },
                "query_case_list": {
                    "status": "passed",
                    "evidence": {"list_operation_id": "5efedf04a0a84b41"},
                },
                "query_case_detail": {
                    "status": "passed",
                    "evidence": {
                        "operation_id": "cd8e74700bbc48f0",
                        "detail_operation_ids": ["cd8e74700bbc48f0"],
                    },
                },
            },
            "structured_results": {
                "list_query_ok": True,
                "case_ids": [603],
                "detail_reads": [603],
                "modules_operation_id": "mod-ro-weak",
                "list_operation_id": "5efedf04a0a84b41",
                "detail_operation_ids": ["cd8e74700bbc48f0"],
                "checkpoint_all_passed": True,
                "checkpoint_expected": [
                    "query_modules",
                    "query_case_list",
                    "query_case_detail",
                ],
                "checkpoint_missing_evidence": [],
                "checkpoint_passed": 3,
                "checkpoint_total": 3,
            },
        }
        verdict = evaluate_post_condition(
            post_condition="readonly",
            tool_results=[
                '{"status":"succeeded","message":"用例查询通过"}',
                "execution succeeded; test passed claim",
            ],
            playbook_id="task_orchestrator",
            auth_scope={"readonly_verify": True, "forbid_case_execution": True},
            facts=facts,
        )
        self.assertTrue(verdict.get("ok"), verdict)
        self.assertFalse(
            any("弱断言" in str(r) for r in (verdict.get("reasons") or []))
        )


class DiscoveryFalseRejectTests(SimpleTestCase):
    def test_list_payload_with_bu_cunzai_not_rejected(self):
        from orchestrator_integration.tool_result import classify_skill_output

        # 用例名/描述里含「不存在」不应触发文本启发式业务拒绝
        text = (
            '{"status":"ok","total":45,"data":['
            '{"case_id":80,"name":"ID不存在时的提示"},'
            '{"case_id":81,"name":"正常列表"}]}'
        )
        tr = classify_skill_output(
            text=text,
            exit_code=0,
            skill_name="loca-stude",
            command="--action get_testcases --project_id 1 --module_id 2",
        )
        self.assertEqual(tr.status, "succeeded")
        self.assertNotEqual(tr.error_code, "business_rejected")


class PlatformReadPostconditionTests(SimpleTestCase):
    def test_platform_read_count_query_passes_without_test_result(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        facts = {
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [650, 651, 652],
                "list_operation_id": "list-op-1",
                "list_case_count_parsed": 3,
            },
            "structured_results": {
                "list_query_ok": True,
                "case_ids": [650, 651, 652],
                "list_operation_id": "list-op-1",
                "case_count": 3,
            },
        }
        # 工具结果含 succeeded，但只读查数量不得要求 test_result=passed
        verdict = evaluate_post_condition(
            post_condition="只读查询有真实工具结果",
            tool_results=[
                '{"status":"succeeded","summary":"get_testcases ok total=3"}',
                "任务完成：该模块共 3 条用例",
            ],
            playbook_id="platform_read",
            facts=facts,
        )
        self.assertTrue(verdict.get("ok"), verdict)
        self.assertFalse(
            any("弱断言" in str(r) for r in (verdict.get("reasons") or []))
        )
        self.assertFalse(
            any("test_result" in str(r) for r in (verdict.get("reasons") or []))
        )

    def test_platform_read_without_query_fails(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        verdict = evaluate_post_condition(
            post_condition="只读查询有真实工具结果",
            tool_results=['{"status":"succeeded","summary":"knowledge only"}'],
            playbook_id="platform_read",
            facts={},
        )
        self.assertFalse(verdict.get("ok"))
        self.assertTrue(
            any("只读" in str(r) or "查询" in str(r) for r in (verdict.get("reasons") or []))
        )


class PlatformWriteFalseRejectTests(SimpleTestCase):
    def test_add_testcase_save_success_with_wu_quan_xian_in_name(self):
        from orchestrator_integration.tool_result import classify_skill_output

        # 线上：保存成功 + testcase.id，但名称含「无权限」曾被文本启发式误杀
        text = (
            '{\n  "message": "保存成功",\n  "testcase": {\n'
            '    "id": 659,\n'
            '    "name": "CHK-C03 已选资源部分无权限时弹冲突弹窗且不执行"\n'
            "  }\n}"
        )
        tr = classify_skill_output(
            text=text,
            exit_code=0,
            skill_name="loca-stude",
            command=(
                'python loca_stude_tools.py --action add_testcase '
                '--project_id 2 --module_id 42 '
                '--name "CHK-C03 已选资源部分无权限时弹冲突弹窗且不执行"'
            ),
        )
        self.assertEqual(tr.status, "succeeded")
        self.assertNotEqual(tr.error_code, "business_rejected")
        self.assertNotIn("业务拒绝", tr.summary or "")

    def test_add_testcase_real_reject_still_fails(self):
        from orchestrator_integration.tool_result import classify_skill_output

        text = '{"message": "无权限创建用例", "error": "权限不足"}'
        tr = classify_skill_output(
            text=text,
            exit_code=0,
            skill_name="loca-stude",
            command="python loca_stude_tools.py --action add_testcase --project_id 2",
        )
        self.assertEqual(tr.status, "failed")
        self.assertEqual(tr.error_code, "business_rejected")


class CanonicalCheckpointStageTests(SimpleTestCase):
    def test_modules_evidence_binds_query_modules_not_current_stage(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        facts = absorb_discovery_into_facts(
            {},
            '{"modules":[{"module_id":2,"name":"ai模型加价提醒"},'
            '{"module_id":3,"name":"x"}]}',
            skill_name="loca-stude",
            command="--action get_modules --project_id 1",
            stage_id="kb_rules",  # 当前对话阶段
            tool_succeeded=True,
            operation_id="264adca03b4c46cc",
        )
        ckpt = facts.get("checkpoint_evidence") or {}
        self.assertIn("query_modules", ckpt)
        self.assertEqual(ckpt["query_modules"].get("status"), "passed")
        self.assertEqual(
            (ckpt["query_modules"].get("evidence") or {}).get("operation_id"),
            "264adca03b4c46cc",
        )
        # 不应把模块成功写到 kb_rules
        kb = ckpt.get("kb_rules") or {}
        self.assertNotEqual(kb.get("status"), "passed")


class DetailFieldsAbsorbTests(SimpleTestCase):
    def test_detail_without_steps_stays_pending(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        facts = {
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [80],
                "first_case_id": 80,
            }
        }
        facts = absorb_discovery_into_facts(
            facts,
            '{"case_id":80,"name":"MC站点专员-AI模型价格列表-数据隔离"}',
            skill_name="loca-stude",
            command="--action get_testcase_detail --project_id 1 --case_id 80",
            stage_id="query_cases",
            tool_succeeded=True,
            operation_id="ded4b3fcd2794134",
        )
        fields = (facts.get("discovery_evidence") or {}).get("detail_fields") or {}
        self.assertFalse(fields.get("complete"))
        ckpt = (facts.get("checkpoint_evidence") or {}).get("query_case_detail") or {}
        self.assertEqual(ckpt.get("status"), "pending")

    def test_detail_with_steps_and_expected_passes(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        facts = {
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [80],
                "list_operation_id": "list-op-detail-fields",
            }
        }
        facts = absorb_discovery_into_facts(
            facts,
            (
                '{"case_id":80,"name":"x","steps":[{"n":1,"action":"打开"}],'
                '"expected_result":"列表按权限过滤"}'
            ),
            skill_name="loca-stude",
            command="--action get_testcase_detail --case_id 80",
            tool_succeeded=True,
            operation_id="ded4b3fcd2794134",
        )
        fields = (facts.get("discovery_evidence") or {}).get("detail_fields") or {}
        self.assertTrue(fields.get("complete"))
        ckpt = (facts.get("checkpoint_evidence") or {}).get("query_case_detail") or {}
        self.assertEqual(ckpt.get("status"), "passed")
        # 旧合并节点兼容
        ckpt_legacy = (facts.get("checkpoint_evidence") or {}).get("query_cases") or {}
        self.assertEqual(ckpt_legacy.get("status"), "passed")
