"""批量子结果入账、已读详情复用交付、批量参数类型与校验失败记账。"""

from __future__ import annotations

import json
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from langgraph_integration.models import ChatSession
from orchestrator_integration.models import AgentTask
from orchestrator_integration.telemetry_context import (
    TelemetryContext,
    set_telemetry_context,
)
from projects.models import Project


LIST_GOAL = (
    "只读查询项目 1 模块 2 用例列表，并读取前三条用例详情；"
    "不要执行用例，不要写入"
)


def _tool_result(operation_id: str, data: dict) -> str:
    return json.dumps(
        {
            "status": "succeeded",
            "operation_id": operation_id,
            "data": data,
            "summary": "ok",
        },
        ensure_ascii=False,
    )


def _detail_payload(case_id: int, *, step: str, expected: str, precondition: str) -> dict:
    return {
        "case_id": case_id,
        "module_id": 2,
        "project_id": 1,
        "name": f"case-{case_id}",
        "precondition": precondition,
        "steps": [
            {
                "step_number": 1,
                "description": step,
                "expected_result": expected,
            }
        ],
        "expected_result": expected,
    }


class BatchSubResultLedgerTests(SimpleTestCase):
    def test_batch_binds_list_and_detail_credentials(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_batch_sub_results_into_facts,
        )

        payload = {
            "summary": {"total": 4, "success": 4, "error": 0},
            "results": [
                {
                    "index": 0,
                    "status": "succeeded",
                    "skill_name": "loca-stude",
                    "command": (
                        "python loca_stude_tools.py --action get_testcases "
                        "--project_id 1 --module_id 2 --limit 3"
                    ),
                    "result": _tool_result(
                        "op-list-aa11",
                        {
                            "raw_text": json.dumps(
                                {
                                    "cases": [
                                        {"case_id": 676},
                                        {"case_id": 675},
                                        {"case_id": 674},
                                    ],
                                    "total": 3,
                                }
                            ),
                            "cases": [
                                {"case_id": 676},
                                {"case_id": 675},
                                {"case_id": 674},
                            ],
                        },
                    ),
                },
                *[
                    {
                        "index": idx,
                        "status": "succeeded",
                        "skill_name": "loca-stude",
                        "command": (
                            "python loca_stude_tools.py --action get_testcase_detail "
                            f"--project_id 1 --case_id {cid}"
                        ),
                        "result": _tool_result(
                            f"op-detail-{cid}",
                            _detail_payload(
                                cid,
                                step=f"打开用例 {cid}",
                                expected=f"用例 {cid} 可见",
                                precondition=f"已登录项目 1，用例 {cid} 存在",
                            ),
                        ),
                    }
                    for idx, cid in enumerate((676, 675, 674), start=1)
                ],
            ],
        }
        facts = absorb_batch_sub_results_into_facts(
            {
                "readonly_verify": True,
                "task_goal": {
                    "list_count": 3,
                    "detail_count": 3,
                    "readonly_scope": "list_detail",
                    "module_id": 2,
                },
            },
            payload,
            stage_id="query_cases",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertEqual(disc.get("list_operation_id"), "op-list-aa11")
        self.assertEqual(list(disc.get("detail_reads") or []), [676, 675, 674])
        records = disc.get("detail_records") or {}
        for cid, op in ((676, "op-detail-676"), (675, "op-detail-675"), (674, "op-detail-674")):
            rec = records.get(str(cid)) or {}
            self.assertEqual(rec.get("operation_id"), op, rec)
            self.assertTrue(rec.get("complete"), rec)
            self.assertEqual((rec.get("affiliation") or {}).get("project_id"), 1)
            self.assertEqual((rec.get("affiliation") or {}).get("module_id"), 2)
            self.assertTrue(rec.get("precondition"))
            self.assertTrue(rec.get("first_step"))
            self.assertTrue(rec.get("expected_result"))
        ledger = facts.get("batch_sub_results") or []
        ops = {str(x.get("operation_id")) for x in ledger if isinstance(x, dict)}
        self.assertTrue({"op-list-aa11", "op-detail-676", "op-detail-675", "op-detail-674"} <= ops)
        list_ckpt = (facts.get("checkpoint_evidence") or {}).get("query_case_list") or {}
        self.assertEqual(list_ckpt.get("status"), "passed")
        self.assertEqual((list_ckpt.get("evidence") or {}).get("list_operation_id"), "op-list-aa11")
        detail_ckpt = (facts.get("checkpoint_evidence") or {}).get("query_case_detail") or {}
        self.assertEqual(detail_ckpt.get("status"), "passed")
        objects = (detail_ckpt.get("evidence") or {}).get("objects") or []
        bound = {
            str(item.get("case_id")): item.get("operation_id")
            for item in objects
            if isinstance(item, dict)
        }
        self.assertEqual(bound.get("676"), "op-detail-676")
        self.assertEqual(bound.get("675"), "op-detail-675")
        self.assertEqual(bound.get("674"), "op-detail-674")

    def test_delivery_reply_includes_precondition_step_and_expected(self):
        from orchestrator_integration.readonly_list_continue import (
            format_readonly_query_reply,
        )

        records = {}
        for cid in (676, 675, 674):
            records[str(cid)] = {
                "case_id": cid,
                "complete": True,
                "operation_id": f"op-detail-{cid}",
                "precondition": f"已登录，用例 {cid} 存在",
                "first_step": f"打开用例 {cid}",
                "expected_result": f"用例 {cid} 详情可见",
            }
        task = SimpleNamespace(
            facts={
                "task_goal": {
                    "list_count": 3,
                    "detail_count": 3,
                    "readonly_scope": "list_detail",
                },
                "discovery_evidence": {
                    "list_case_ids": [676, 675, 674],
                    "list_case_count_platform": 3,
                    "detail_reads": [676, 675, 674],
                    "detail_records": records,
                },
            }
        )
        text = format_readonly_query_reply(task)
        self.assertIn("已核详情 3 条", text)
        for cid in (676, 675, 674):
            self.assertIn(f"用例 {cid}", text)
            self.assertIn(f"已登录，用例 {cid} 存在", text)
            self.assertIn(f"打开用例 {cid}", text)
            self.assertIn(f"用例 {cid} 详情可见", text)
            self.assertIn("前置条件", text)
            self.assertIn("第一步操作", text)
            self.assertIn("预期结果", text)


class BatchParamSchemaTests(TestCase):
    def _execute_tool(self):
        from orchestrator_integration.builtin_tools.skill_tools import get_skill_tools

        tools = {
            t.name: t
            for t in get_skill_tools(
                user_id=1,
                project_id=1,
                allowed_skill_names={"loca-stude"},
                allow_execute=True,
            )
        }
        return tools["execute_skill_script"]

    def test_batch_schema_accepts_params_object(self):
        tool = self._execute_tool()
        schema = getattr(tool, "args", None) or {}
        commands = schema.get("commands") or {}
        raw = tool.invoke(
            {
                "commands": [
                    {
                        "skill_name": "loca-stude",
                        "action": "get_testcase_detail",
                        "params": {"project_id": 1, "case_id": 676},
                    }
                ]
            }
        )
        text = str(raw or "")
        self.assertNotIn("Input should be a valid string", text)
        self.assertNotIn("validation error", text.lower())
        if text.strip().startswith("{"):
            payload = json.loads(text)
            self.assertNotEqual(payload.get("error_code"), "param_validation_failed")
            self.assertNotEqual(payload.get("error_kind"), "structured_params_invalid")

    def test_validation_failure_is_recorded_as_failed(self):
        from orchestrator_integration.tool_result import (
            adapt_mcp_tool_result,
            classify_skill_output,
        )

        tool = self._execute_tool()
        raw = tool.invoke({"commands": 123})
        payload = json.loads(str(raw))
        self.assertEqual(payload.get("status"), "failed")
        self.assertEqual(payload.get("error_code"), "param_validation_failed")
        self.assertIn("校验失败", payload.get("message") or payload.get("error") or "")
        classified = classify_skill_output(
            text="1 validation error for execute_skill_script\ncommands\n  Input should be a valid list",
            skill_name="execute_skill_script",
        )
        self.assertEqual(classified.status, "failed")
        self.assertEqual(classified.error_code, "param_validation_failed")
        adapted = adapt_mcp_tool_result(
            "Error invoking tool execute_skill_script: 1 validation error",
            tool_name="execute_skill_script",
        )
        self.assertEqual(adapted.status, "failed")


class DetailReuseDeliveryTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="batch-ledger", password="x")
        self.project = Project.objects.create(name="batch-ledger", creator=self.user)
        self.session = ChatSession.objects.create(
            user=self.user,
            project=self.project,
            session_id="sess-batch-ledger",
            title="batch-ledger",
        )
        records = {}
        for cid in (676, 675, 674):
            records[str(cid)] = {
                "case_id": cid,
                "operation_id": f"op-detail-{cid}",
                "has_steps": True,
                "has_expected": True,
                "complete": True,
                "missing": [],
                "affiliation": {"case_id": cid, "module_id": 2, "project_id": 1},
                "precondition": f"已登录，用例 {cid} 存在",
                "first_step": f"打开用例 {cid}",
                "expected_result": f"用例 {cid} 详情可见",
                "content": json.dumps(
                    _detail_payload(
                        cid,
                        step=f"打开用例 {cid}",
                        expected=f"用例 {cid} 详情可见",
                        precondition=f"已登录，用例 {cid} 存在",
                    ),
                    ensure_ascii=False,
                ),
            }
        self.task = AgentTask.objects.create(
            session=self.session,
            user=self.user,
            project=self.project,
            public_task_id="batchledger01",
            goal=LIST_GOAL,
            status="running",
            current_stage="query_case_detail",
            auth_scope={"readonly_verify": True, "forbid_case_execution": True},
            facts={
                "readonly_verify": True,
                "task_goal": {
                    "raw": LIST_GOAL,
                    "list_count": 3,
                    "detail_count": 3,
                    "readonly_scope": "list_detail",
                    "module_id": 2,
                },
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_operation_id": "op-list-aa11",
                    "list_case_ids": [676, 675, 674],
                    "detail_reads": [676, 675, 674],
                    "detail_operation_ids": [
                        "op-detail-676",
                        "op-detail-675",
                        "op-detail-674",
                    ],
                    "detail_records": records,
                    "detail_fields": {
                        "has_steps": True,
                        "has_expected": True,
                        "complete": True,
                    },
                },
            },
        )

    def tearDown(self):
        set_telemetry_context(None)

    def test_completed_details_are_reused_instead_of_hitting_cap(self):
        from orchestrator_integration.builtin_tools.skill_tools import get_skill_tools
        from orchestrator_integration.readonly_list_continue import (
            format_readonly_query_reply,
        )

        set_telemetry_context(
            TelemetryContext(
                zone="execute",
                runtime_task_id=self.task.pk,
                granted_skills={"loca-stude"},
            )
        )
        tools = {
            t.name: t
            for t in get_skill_tools(
                user_id=self.user.id,
                project_id=self.project.id,
                allowed_skill_names={"loca-stude"},
                allow_execute=True,
            )
        }
        raw = tools["execute_skill_script"].invoke(
            {
                "skill_name": "loca-stude",
                "command": (
                    "python loca_stude_tools.py --action get_testcase_detail "
                    "--project_id 1 --case_id 676"
                ),
            }
        )
        payload = json.loads(str(raw))
        self.assertEqual(payload.get("status"), "succeeded")
        self.assertTrue(payload.get("reused"))
        self.assertEqual(payload.get("operation_id"), "op-detail-676")
        self.task.refresh_from_db()
        self.assertFalse(self.task.facts.get("detail_read_limit"))
        reply = format_readonly_query_reply(self.task)
        self.assertIn("前置条件", reply)
        self.assertIn("第一步操作", reply)
        self.assertIn("预期结果", reply)
        self.assertIn("打开用例 676", reply)
        self.assertIn("打开用例 675", reply)
        self.assertIn("打开用例 674", reply)

    def test_new_unread_detail_still_checks_cap(self):
        from orchestrator_integration.builtin_tools.skill_tools import get_skill_tools

        facts = dict(self.task.facts or {})
        disc = dict(facts.get("discovery_evidence") or {})
        for rec in (disc.get("detail_records") or {}).values():
            rec["complete"] = False
            rec["operation_id"] = ""
        facts["discovery_evidence"] = disc
        self.task.facts = facts
        self.task.save(update_fields=["facts", "updated_at"])
        set_telemetry_context(
            TelemetryContext(
                zone="execute",
                runtime_task_id=self.task.pk,
                granted_skills={"loca-stude"},
            )
        )
        tools = {
            t.name: t
            for t in get_skill_tools(
                user_id=self.user.id,
                project_id=self.project.id,
                allowed_skill_names={"loca-stude"},
                allow_execute=True,
            )
        }
        raw = tools["execute_skill_script"].invoke(
            {
                "skill_name": "loca-stude",
                "command": (
                    "python loca_stude_tools.py --action get_testcase_detail "
                    "--project_id 1 --case_id 670"
                ),
            }
        )
        payload = json.loads(str(raw))
        self.assertEqual(payload.get("blocker_code"), "detail_read_limit")
        self.task.refresh_from_db()
        self.assertTrue(self.task.facts.get("detail_read_limit"))
