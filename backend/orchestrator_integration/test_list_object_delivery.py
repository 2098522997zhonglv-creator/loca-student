"""统一列表交付：对象识别、查询合同、入账和完成判定。"""

from __future__ import annotations

import json
from types import SimpleNamespace

from django.test import SimpleTestCase

from orchestrator_integration.execute_flow_guard import (
    absorb_discovery_into_facts,
    sync_structured_results,
)
from orchestrator_integration.list_objects import detect_list_object
from orchestrator_integration.query_contract import apply_goal_query_contract
from orchestrator_integration.readonly_list_continue import (
    format_readonly_history_reply,
    format_readonly_list_reply,
    readonly_history_unfinished,
    readonly_list_unfinished,
)
from orchestrator_integration.task_goal import (
    goal_record_identity,
    parse_task_goal,
    persist_task_goal_into_facts,
)
from orchestrator_integration.task_orchestrator.node_runtime import orch_node_acceptance
from orchestrator_integration.task_orchestrator.plan import build_task_plan
from orchestrator_integration.intent_router import classify_user_intent


def _facts(goal_text, *, project_id=1):
    goal = parse_task_goal(goal_text)
    return persist_task_goal_into_facts(
        {
            "readonly_verify": True,
            "task_plan": {"nodes": [{"node_id": "query_case_list"}]},
            "query_context": {"project_id": project_id, "module_id": 2},
        },
        goal,
    )


def _rows(ids, key="id"):
    return [{key: i, "name": f"n{i}"} for i in ids]


class ListObjectIdentityTests(SimpleTestCase):
    def test_list_queries_keep_their_own_object(self):
        cases = {
            "列出UI页面": "ui_page",
            "列出项目文件": "file",
            "查询文件列表": "file",
            "列出环境配置": "env_config",
            "列出接口": "interface",
            "列出项目": "project",
            "列出知识库": "knowledge_base",
            "列出需求文档": "requirement_doc",
            "列出需求文档列表": "requirement_doc",
            "查看需求列表": "requirement_doc",
            "列出元素": "element",
            "列出页面步骤": "page_step",
            "列出公共数据": "public_data",
            "列出模块2用例列表": "testcase",
            "列出当前项目的模块": "",
            "只读查询当前项目「SKU预览文件适配」模块的用例列表和总数，不执行用例。": "testcase",
            "按ID升序列前三条项目文件": "file",
            "升序列出UI页面": "ui_page",
            "按从小到大列出接口": "interface",
        }
        for message, expected in cases.items():
            with self.subTest(message=message):
                self.assertEqual(detect_list_object(message), expected, message)

    def test_readonly_list_action_uses_detected_object(self):
        for message, obj in (
            ("列出UI页面", "ui_page"),
            ("查询文件列表", "file"),
            ("列出接口", "interface"),
            ("列出需求文档", "requirement_doc"),
            ("列出知识库", "knowledge_base"),
            ("列出模块2用例列表", "testcase"),
        ):
            with self.subTest(message=message):
                goal = parse_task_goal(message)
                self.assertEqual(goal.path, "readonly", goal)
                self.assertEqual(goal.readonly_scope, "list", goal)
                listed = [a for a in goal.actions if a.action == "list"]
                self.assertEqual(len(listed), 1, goal.actions)
                self.assertEqual(listed[0].object, obj, goal.actions)
                self.assertTrue(goal.filters.get("deliver_all"), goal)
                if obj != "testcase":
                    self.assertNotIn("testcase", goal.objects)
                    plan = build_task_plan(
                        message,
                        classify_user_intent(message, task_goal=goal),
                        task_goal=goal,
                    )
                    self.assertEqual(
                        [n.node_id for n in plan.nodes], ["query_case_list"], message
                    )

    def test_requirement_content_stays_document_qa(self):
        for message in (
            "查看需求 V2.3.2 内容",
            "查看需求 V2.3.2 内容，有哪些主要改动，请列出两项",
        ):
            goal = parse_task_goal(message)
            self.assertEqual(goal.path, "qa", goal)
            self.assertEqual(goal.readonly_scope, "none", goal)

    def test_list_object_is_part_of_goal_identity(self):
        files = parse_task_goal("列出项目文件")
        cases = parse_task_goal("列出模块2用例列表")
        self.assertNotEqual(goal_record_identity(files), goal_record_identity(cases))

    def test_unspecified_history_requires_full_delivery(self):
        for message in ("查询执行记录", "查询批量执行记录"):
            goal = parse_task_goal(message)
            self.assertEqual(goal.readonly_scope, "history", message)
            self.assertTrue(goal.filters.get("deliver_all"), goal)
            cmd = apply_goal_query_contract(
                "python ui_automation_tools.py --action get_execution_records --limit 20",
                {"task_goal": goal.to_dict()},
            )
            self.assertIn("--all", cmd, cmd)
            self.assertNotIn("--limit 20", cmd)


class ListObjectContractAndAbsorbTests(SimpleTestCase):
    OBJECTS = (
        (
            "列出项目文件",
            "python loca_stude_tools.py --action list_files --project_id 1 --limit 20",
            {"total": 32, "results": _rows(range(1, 33)), "returned_count": 32, "truncated": False},
            {"total": 32, "results": _rows(range(1, 21)), "returned_count": 20, "truncated": True},
        ),
        (
            "列出UI页面",
            "python ui_automation_tools.py --action get_ui_pages --project_id 1 --limit 20",
            {"total": 32, "results": _rows(range(1, 33)), "returned_count": 32, "truncated": False},
            {"total": 32, "results": _rows(range(1, 21)), "returned_count": 20, "truncated": True},
        ),
        (
            "列出接口",
            "python api_automation_tools.py --action list_interfaces --project_id 1 --limit 20",
            {
                "status": "success",
                "data": {
                    "total": 32,
                    "results": _rows(range(1, 33)),
                    "returned_count": 32,
                    "truncated": False,
                },
            },
            {
                "status": "success",
                "data": {
                    "total": 32,
                    "results": _rows(range(1, 21)),
                    "returned_count": 20,
                    "truncated": True,
                },
            },
        ),
        (
            "列出项目",
            "python loca_stude_tools.py --action get_projects --limit 20",
            {
                "total": 32,
                "projects": _rows(range(1, 33), key="project_id"),
                "returned_count": 32,
                "truncated": False,
            },
            {
                "total": 32,
                "projects": _rows(range(1, 21), key="project_id"),
                "returned_count": 20,
                "truncated": True,
            },
        ),
        (
            "列出环境配置",
            "python ui_automation_tools.py --action get_env_configs --project_id 1 --limit 20",
            {"total": 32, "results": _rows(range(1, 33), key="config_id"), "returned_count": 32, "truncated": False},
            {"total": 32, "results": _rows(range(1, 21), key="config_id"), "returned_count": 20, "truncated": True},
        ),
        (
            "列出需求文档",
            "python requirement_tools.py --action list_documents --project_id 1 --limit 20",
            {"total": 32, "results": _rows(range(1, 33)), "returned_count": 32, "truncated": False},
            {"total": 32, "results": _rows(range(1, 21)), "returned_count": 20, "truncated": True},
        ),
        (
            "列出知识库",
            "python workorder_knowledge_tools.py --action list_knowledge_bases --project_id 1 --limit 20",
            {"total": 32, "results": _rows(range(1, 33)), "returned_count": 32, "truncated": False},
            {"total": 32, "results": _rows(range(1, 21)), "returned_count": 20, "truncated": True},
        ),
    )

    def test_contract_drops_default_page_limit_for_full_delivery(self):
        for message, command, _full, _short in self.OBJECTS:
            with self.subTest(message=message):
                goal = parse_task_goal(message)
                rewritten = apply_goal_query_contract(
                    command, {"task_goal": goal.to_dict()}
                )
                if "list_knowledge_bases" in command:
                    self.assertNotIn("--limit", rewritten)
                else:
                    self.assertIn("--all", rewritten, rewritten)
                    self.assertNotIn("--limit 20", rewritten)

    def test_requested_count_keeps_limit(self):
        goal = parse_task_goal("列出前 25 条项目文件")
        self.assertEqual(goal.list_count, 25)
        cmd = apply_goal_query_contract(
            "python loca_stude_tools.py --action list_files --project_id 1 --limit 20",
            {"task_goal": goal.to_dict()},
        )
        self.assertIn("--limit 25", cmd)
        self.assertNotIn("--all", cmd)

    def test_sorted_object_list_keeps_object_and_full_fetch(self):
        goal = parse_task_goal("按ID升序列前三条项目文件")
        self.assertEqual(detect_list_object("按ID升序列前三条项目文件"), "file")
        self.assertEqual(goal.readonly_scope, "list")
        self.assertEqual(
            [a.object for a in goal.actions if a.action == "list"], ["file"]
        )
        self.assertEqual(goal.list_count, 3)
        self.assertEqual((goal.filters or {}).get("ordering"), "id")
        self.assertNotIn("testcase", goal.objects)
        cmd = apply_goal_query_contract(
            "python loca_stude_tools.py --action list_files --project_id 1 --limit 20",
            {"task_goal": goal.to_dict()},
        )
        self.assertIn("--all", cmd)
        self.assertNotIn("--limit 20", cmd)
        self.assertNotIn("--limit 3", cmd)

        pages = parse_task_goal("升序列出UI页面")
        self.assertEqual(
            [a.object for a in pages.actions if a.action == "list"], ["ui_page"]
        )
        self.assertIsNone(pages.list_count)
        self.assertTrue((pages.filters or {}).get("deliver_all"))
        page_cmd = apply_goal_query_contract(
            "python ui_automation_tools.py --action get_ui_pages --project_id 1 --limit 20",
            {"task_goal": pages.to_dict()},
        )
        self.assertIn("--all", page_cmd)

        facts = _facts("按ID升序列前三条项目文件")
        absorbed = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "total": 8,
                    "results": _rows(range(8, 0, -1)),
                    "returned_count": 8,
                    "truncated": False,
                }
            ),
            command="python loca_stude_tools.py --action list_files --project_id 1 --all",
            tool_succeeded=True,
            operation_id="op-sort",
            stage_id="query_case_list",
        )
        absorbed = sync_structured_results(absorbed)
        ids = ((absorbed.get("discovery_evidence") or {}).get("object_list") or {}).get(
            "ids"
        )
        self.assertEqual([str(x) for x in ids[:3]], ["1", "2", "3"])
        self.assertTrue(orch_node_acceptance("query_case_list", facts=absorbed).get("ok"))
        task = SimpleNamespace(
            facts=absorbed,
            status="running",
            current_stage="query_case_list",
            auth_scope={"readonly_verify": True},
            refresh_from_db=lambda fields=None: None,
            project_id=1,
        )
        reply = format_readonly_list_reply(task)
        self.assertIn("已交付 3 条", reply)
        self.assertIn("1、2、3", reply)
        self.assertNotIn("8、7、6", reply)

        short = absorb_discovery_into_facts(
            _facts("按ID升序列前三条项目文件"),
            json.dumps(
                {
                    "total": 8,
                    "results": _rows(range(8, 4, -1)),
                    "returned_count": 4,
                    "truncated": True,
                }
            ),
            command="python loca_stude_tools.py --action list_files --project_id 1 --limit 4",
            tool_succeeded=True,
            operation_id="op-sort-short",
            stage_id="query_case_list",
        )
        short = sync_structured_results(short)
        self.assertFalse(orch_node_acceptance("query_case_list", facts=short).get("ok"))

    def test_full_payload_passes_and_short_page_stays_pending(self):
        for message, command, full, short in self.OBJECTS:
            with self.subTest(message=message):
                facts = _facts(message)
                short_cmd = command
                short_facts = absorb_discovery_into_facts(
                    facts,
                    json.dumps(short),
                    command=short_cmd,
                    tool_succeeded=True,
                    operation_id="op-short",
                    stage_id="query_case_list",
                )
                short_facts = sync_structured_results(short_facts)
                self.assertEqual(
                    ((short_facts.get("discovery_evidence") or {}).get("object_list") or {}).get(
                        "returned"
                    ),
                    20,
                    message,
                )
                self.assertFalse(
                    (short_facts.get("discovery_evidence") or {}).get("list_case_ids"),
                    message,
                )
                ckpt = (short_facts.get("checkpoint_evidence") or {}).get("query_case_list") or {}
                self.assertEqual(ckpt.get("status"), "pending", message)
                accepted = orch_node_acceptance(
                    "query_case_list", facts=short_facts
                )
                self.assertFalse(accepted.get("ok"), accepted)
                task = SimpleNamespace(
                    facts=short_facts,
                    status="running",
                    current_stage="query_case_list",
                    auth_scope={"readonly_verify": True},
                    refresh_from_db=lambda fields=None: None,
                    project_id=1,
                )
                self.assertTrue(readonly_list_unfinished(task), message)
                self.assertIn("还缺 12 条", format_readonly_list_reply(task))

                full_facts = absorb_discovery_into_facts(
                    facts,
                    json.dumps(full),
                    command=command.replace(" --limit 20", " --all"),
                    tool_succeeded=True,
                    operation_id="op-full",
                    stage_id="query_case_list",
                )
                full_facts = sync_structured_results(full_facts)
                ckpt = (full_facts.get("checkpoint_evidence") or {}).get("query_case_list") or {}
                self.assertEqual(ckpt.get("status"), "passed", (message, ckpt, full_facts.get("structured_results")))
                accepted = orch_node_acceptance("query_case_list", facts=full_facts)
                self.assertTrue(accepted.get("ok"), accepted)
                task = SimpleNamespace(
                    facts=full_facts,
                    status="running",
                    current_stage="query_case_list",
                    auth_scope={"readonly_verify": True},
                    refresh_from_db=lambda fields=None: None,
                    project_id=1,
                )
                self.assertFalse(readonly_list_unfinished(task), message)
                reply = format_readonly_list_reply(task)
                self.assertIn("已交付 32 条", reply)
                self.assertNotIn("…", reply)
                self.assertNotIn("用例共", reply)

    def test_case_payload_does_not_complete_file_list(self):
        facts = _facts("列出项目文件")
        absorbed = absorb_discovery_into_facts(
            facts,
            json.dumps({"total": 32, "cases": _rows(range(1, 33), key="case_id")}),
            command="python loca_stude_tools.py --action get_testcases --module_id 2 --all",
            tool_succeeded=True,
            operation_id="op-cases",
            stage_id="query_case_list",
        )
        absorbed = sync_structured_results(absorbed)
        accepted = orch_node_acceptance("query_case_list", facts=absorbed)
        self.assertFalse(accepted.get("ok"), accepted)

    def test_unspecified_history_short_page_stays_open(self):
        from orchestrator_integration.execute_flow_guard import absorb_execution_history

        goal = parse_task_goal("查询执行记录")
        facts = absorb_execution_history(
            {"task_goal": goal.to_dict(), "readonly_verify": True},
            json.dumps(
                {
                    "results": [{"id": i} for i in range(1, 21)],
                    "returned_count": 20,
                    "total": 32,
                }
            ),
            command="python ui_automation_tools.py --action get_execution_records --all",
            operation_id="op-h",
            tool_succeeded=True,
        )
        task = SimpleNamespace(facts=facts, status="running")
        self.assertTrue(readonly_history_unfinished(task))
        facts = absorb_execution_history(
            {"task_goal": goal.to_dict(), "readonly_verify": True},
            json.dumps(
                {
                    "results": [{"id": i} for i in range(1, 33)],
                    "returned_count": 32,
                    "total": 32,
                }
            ),
            command="python ui_automation_tools.py --action get_execution_records --all",
            operation_id="op-h-full",
            tool_succeeded=True,
        )
        task = SimpleNamespace(facts=facts, status="running")
        self.assertFalse(readonly_history_unfinished(task))
        reply = format_readonly_history_reply(task)
        self.assertIn("已交付 32 条", reply)
        self.assertNotIn("…", reply)
