"""查询范围：总数、前 N 条、筛选、指定 ID、父子模块分别记账。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase


def _load_tools():
    path = (
        Path(__file__).resolve().parents[2]
        / "bundled_skills"
        / "loca_stude_skills"
        / "loca_stude_tools.py"
    )
    spec = importlib.util.spec_from_file_location("loca_stude_tools_scope", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class GetTestcasesScopeTests(SimpleTestCase):
    def _payload(self, ids, total, level="P1"):
        return {
            "data": {
                "count": total,
                "results": [
                    {
                        "id": cid,
                        "name": f"case-{cid}",
                        "module_id": 2,
                        "level": level,
                        "review_status": "pending_review",
                    }
                    for cid in ids
                ],
            }
        }

    def test_keeps_platform_count_and_honors_limit(self):
        tools = _load_tools()

        resp = MagicMock()
        resp.json.return_value = self._payload(list(range(1, 3)), 8)
        resp.raise_for_status.return_value = None
        with patch.object(tools.requests, "get", return_value=resp) as mocked:
            out = tools.get_testcases(1, 2, limit=2)
        self.assertEqual(out["total"], 8)
        self.assertEqual(out["returned_ids"], [1, 2])
        self.assertEqual(len(out["cases"]), 2)
        url = mocked.call_args[0][0]
        self.assertIn("page_size=2", url)
        self.assertIn("module_id=2", url)

    def test_level_filter_is_sent_before_page(self):
        tools = _load_tools()

        resp = MagicMock()
        resp.json.return_value = self._payload([3], 1, level="P0")
        resp.raise_for_status.return_value = None
        with patch.object(tools.requests, "get", return_value=resp) as mocked:
            out = tools.get_testcases(1, 2, level="P0")
        self.assertEqual(out["total"], 1)
        self.assertEqual(out["returned_ids"], [3])
        self.assertIn("level=P0", mocked.call_args[0][0])

    def test_default_case_list_pages_past_twenty(self):
        tools = _load_tools()
        rows = list(range(1, 33))

        def _get(url, headers=None):
            page = 1
            size = 20
            match = __import__("re").search(r"page=(\d+)", url or "")
            if match:
                page = int(match.group(1))
            size_match = __import__("re").search(r"page_size=(\d+)", url or "")
            if size_match:
                size = int(size_match.group(1))
            start = (page - 1) * size
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = self._payload(rows[start : start + size], 32)
            return resp

        with patch.object(tools.requests, "get", side_effect=_get):
            out = tools.get_testcases(1, 2)
        self.assertEqual(out["total"], 32)
        self.assertEqual(out["returned_ids"], rows)
        self.assertFalse(out["truncated"])

    def test_default_page_does_not_use_page_length_as_total(self):
        tools = _load_tools()

        resp = MagicMock()
        resp.json.return_value = self._payload(list(range(1, 21)), 257)
        resp.raise_for_status.return_value = None
        with patch.object(tools.requests, "get", return_value=resp):
            out = tools.get_testcases(1, 2, fetch_all=False)
        self.assertEqual(out["total"], 257)
        self.assertEqual(len(out["cases"]), 20)
        self.assertTrue(out["truncated"])

    def test_fetch_all_pages_until_platform_total(self):
        tools = _load_tools()
        page1 = MagicMock()
        page1.json.return_value = self._payload(list(range(1, 201)), 257)
        page1.raise_for_status.return_value = None
        page2 = MagicMock()
        page2.json.return_value = self._payload(list(range(201, 258)), 257)
        page2.raise_for_status.return_value = None
        with patch.object(tools.requests, "get", side_effect=[page1, page2]) as mocked:
            out = tools.get_testcases(1, 2, fetch_all=True)
        self.assertEqual(out["total"], 257)
        self.assertEqual(len(out["returned_ids"]), 257)
        self.assertFalse(out["truncated"])
        self.assertEqual(mocked.call_count, 2)

    def test_limit_200_pages_past_default_page(self):
        tools = _load_tools()
        rows = list(range(1, 258))

        def _get(url, headers=None):
            page = 1
            match = __import__("re").search(r"page=(\d+)", url or "")
            if match:
                page = int(match.group(1))
            start = (page - 1) * 20
            return MagicMock(
                **{
                    "json.return_value": self._payload(rows[start : start + 20], 257),
                    "raise_for_status.return_value": None,
                }
            )

        with patch.object(tools.requests, "get", side_effect=_get) as mocked:
            out = tools.get_testcases(1, 2, page_size=20, ordering="id", limit=200)
        self.assertEqual(out["total"], 257)
        self.assertEqual(out["returned_ids"], list(range(1, 201)))
        self.assertFalse(out["truncated"])
        self.assertGreaterEqual(mocked.call_count, 10)


class GoalScopeTests(SimpleTestCase):
    def test_first_two_and_p0_and_explicit_id(self):
        from orchestrator_integration.task_goal import parse_task_goal

        first = parse_task_goal("列出模块2用例，只列前 2 条和总数")
        self.assertEqual(first.list_count, 2)
        p0 = parse_task_goal("列出模块2中仅 P0 的用例")
        self.assertEqual(p0.filters.get("level"), "P0")
        one = parse_task_goal("指定查 ID 18 的用例详情")
        self.assertEqual(one.filters.get("case_ids"), [18])
        project = parse_task_goal("查询项目 ID 1 模块 2 的用例列表")
        self.assertNotIn(1, project.filters.get("case_ids") or [])

    def test_execute_scope_is_not_implied_by_module_id(self):
        from orchestrator_integration.execute_step_ledger import _pending_from_facts
        from orchestrator_integration.task_goal import parse_task_goal

        only = parse_task_goal("只执行用例 18")
        self.assertEqual(only.path, "execute")
        self.assertFalse(only.actions[0].count_all)
        self.assertEqual(only.filters.get("case_ids"), [18])

        first = parse_task_goal("执行前 3 条用例")
        self.assertEqual(first.actions[0].count, 3)
        self.assertFalse(first.actions[0].count_all)

        all_cases = parse_task_goal("执行模块 27 的全部用例")
        self.assertTrue(all_cases.actions[0].count_all)

        facts = {
            "task_goal": only.to_dict(),
            "discovery_evidence": {"list_case_ids": list(range(1, 21))},
        }
        self.assertEqual(_pending_from_facts(facts), [18])

        facts_first = {
            "task_goal": first.to_dict(),
            "discovery_evidence": {"list_case_ids": list(range(1, 21))},
        }
        self.assertEqual(_pending_from_facts(facts_first), [1, 2, 3])

    def test_twenty_one_details_are_not_capped_at_twenty(self):
        from orchestrator_integration.execute_flow_guard import (
            required_detail_count_from_goal,
        )

        self.assertEqual(required_detail_count_from_goal("读取 21 条详情"), 21)

    def test_continue_command_keeps_scope_flags(self):
        from types import SimpleNamespace

        from orchestrator_integration.readonly_list_continue import (
            try_server_readonly_case_list,
        )

        seen = []

        def invoke(_skill, command):
            seen.append(command)
            return json.dumps(
                {
                    "total": 8,
                    "cases": [{"case_id": 1, "module_id": 2}, {"case_id": 2, "module_id": 2}],
                }
            )

        task = SimpleNamespace(
            facts={
                "readonly_verify": True,
                "task_goal": {
                    "path": "readonly",
                    "readonly_scope": "list",
                    "list_count": 2,
                    "filters": {"level": "P0"},
                    "module_id": 2,
                },
                "query_context": {"project_id": 1, "module_id": 2},
            },
            current_stage="query_case_list",
            project_id=1,
            auth_scope={"readonly_verify": True},
            budget={},
            refresh_from_db=lambda fields=None: None,
        )
        try_server_readonly_case_list(task, invoke_tool=invoke)
        self.assertTrue(seen)
        self.assertIn("--limit 2", seen[0])
        self.assertIn("--level P0", seen[0])


class AbsorbScopeTests(SimpleTestCase):
    def test_platform_total_survives_first_page(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            sync_structured_results,
        )
        from orchestrator_integration.task_goal import (
            parse_task_goal,
            persist_task_goal_into_facts,
        )

        msg = "查询模块2用例列表和总数"
        facts = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_case_list"}]},
            },
            parse_task_goal(msg),
        )
        blob = json.dumps(
            {
                "module_id": 2,
                "total": 257,
                "cases": [{"case_id": i, "module_id": 2} for i in range(1, 21)],
                "truncated": True,
            }
        )
        facts = absorb_discovery_into_facts(
            facts,
            blob,
            command="python loca_stude_tools.py --action get_testcases --project_id 1 --module_id 2",
            tool_succeeded=True,
            operation_id="op-list",
            stage_id="query_case_list",
        )
        facts = sync_structured_results(facts)
        disc = facts.get("discovery_evidence") or {}
        struct = facts.get("structured_results") or {}
        self.assertEqual(disc.get("list_case_count_platform"), 257)
        self.assertTrue(disc.get("list_echo_truncated"))
        self.assertEqual(struct.get("case_count"), 257)
        self.assertEqual(struct.get("case_count_parsed"), 20)
        ckpt = (facts.get("checkpoint_evidence") or {}).get("query_case_list") or {}
        self.assertEqual(ckpt.get("status"), "pending")
        self.assertIn(
            "query_case_list",
            (struct.get("checkpoint_missing_evidence") or []),
        )

    def test_child_success_does_not_clear_parent_failure(self):
        from orchestrator_integration.execute_flow_guard import absorb_discovery_into_facts
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        facts = {
            "readonly_verify": True,
            "task_plan": {"nodes": [{"node_id": "query_case_list"}]},
            "query_context": {"project_id": 1, "module_id": 2},
        }
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps({"success": False, "error": "parent failed", "status": "failed"}),
            command="python loca_stude_tools.py --action get_testcases --project_id 1 --module_id 2",
            tool_succeeded=False,
            operation_id="op-parent",
            stage_id="query_case_list",
        )
        self.assertTrue((facts.get("discovery_evidence") or {}).get("list_query_failed"))
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "module_id": 9,
                    "total": 2,
                    "cases": [
                        {"case_id": 91, "module_id": 9},
                        {"case_id": 92, "module_id": 9},
                    ],
                }
            ),
            command="python loca_stude_tools.py --action get_testcases --project_id 1 --module_id 9",
            tool_succeeded=True,
            operation_id="op-child",
            stage_id="query_case_list",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertTrue(disc.get("list_query_failed"))
        self.assertFalse(disc.get("list_query_ok"))
        self.assertTrue(disc.get("list_scope_records"))
        verdict = orch_node_acceptance("query_case_list", ["ok"], facts=facts)
        self.assertFalse(verdict.get("ok"), msg=verdict)

    def test_child_empty_success_does_not_clear_parent_failure(self):
        from orchestrator_integration.execute_flow_guard import absorb_discovery_into_facts

        facts = {
            "readonly_verify": True,
            "task_plan": {"nodes": [{"node_id": "query_case_list"}]},
            "query_context": {"project_id": 1, "module_id": 2},
        }
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps({"success": False, "error": "parent failed", "status": "failed"}),
            command="python loca_stude_tools.py --action get_testcases --project_id 1 --module_id 2",
            tool_succeeded=False,
            operation_id="op-parent",
            stage_id="query_case_list",
        )
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps({"module_id": 9, "total": 0, "cases": []}),
            command="python loca_stude_tools.py --action get_testcases --project_id 1 --module_id 9",
            tool_succeeded=True,
            operation_id="op-child-empty",
            stage_id="query_case_list",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertTrue(disc.get("list_query_failed"))
        self.assertFalse(disc.get("list_query_ok"))
        self.assertTrue(disc.get("list_scope_records"))

    def test_platform_totals_zero_two_twenty_one_one_twelve(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            sync_structured_results,
        )
        from orchestrator_integration.task_goal import (
            parse_task_goal,
            persist_task_goal_into_facts,
        )

        for total in (0, 2, 20, 21, 112):
            ids = list(range(1, min(total, 20) + 1)) if total else []
            facts = persist_task_goal_into_facts(
                {
                    "readonly_verify": True,
                    "task_plan": {"nodes": [{"node_id": "query_case_list"}]},
                },
                parse_task_goal("查询模块2用例列表和总数"),
            )
            facts = absorb_discovery_into_facts(
                facts,
                json.dumps(
                    {
                        "module_id": 2,
                        "total": total,
                        "cases": [{"case_id": i, "module_id": 2} for i in ids],
                    }
                ),
                command="python loca_stude_tools.py --action get_testcases --project_id 1 --module_id 2",
                tool_succeeded=True,
                operation_id=f"op-{total}",
                stage_id="query_case_list",
            )
            facts = sync_structured_results(facts)
            struct = facts.get("structured_results") or {}
            disc = facts.get("discovery_evidence") or {}
            self.assertEqual(struct.get("case_count"), total, msg=total)
            if total:
                self.assertEqual(disc.get("list_case_count_platform"), total)

    def test_twenty_details_do_not_satisfy_twenty_one(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            sync_structured_results,
        )
        from orchestrator_integration.task_goal import (
            parse_task_goal,
            persist_task_goal_into_facts,
        )

        facts = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {
                    "nodes": [
                        {"node_id": "query_case_list"},
                        {"node_id": "query_case_detail"},
                    ]
                },
            },
            parse_task_goal("读取 21 条详情"),
        )
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "total": 21,
                    "cases": [{"case_id": i, "module_id": 2} for i in range(1, 22)],
                }
            ),
            command="--action get_testcases --module_id 2 --limit 21",
            tool_succeeded=True,
            operation_id="op-list-21",
            stage_id="query_case_list",
        )
        for cid in range(1, 21):
            facts = absorb_discovery_into_facts(
                facts,
                json.dumps(
                    {
                        "case_id": cid,
                        "module_id": 2,
                        "project_id": 1,
                        "steps": [{"n": 1, "action": "打开"}],
                        "expected_result": "可见",
                    }
                ),
                command=f"--action get_testcase_detail --case_id {cid}",
                tool_succeeded=True,
                operation_id=f"op-detail-{cid}",
                stage_id="query_case_detail",
            )
        facts = sync_structured_results(facts)
        struct = facts.get("structured_results") or {}
        self.assertIn("query_case_detail", struct.get("checkpoint_missing_evidence") or [])

    def test_wrong_detail_id_does_not_pass(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            sync_structured_results,
        )
        from orchestrator_integration.task_goal import (
            parse_task_goal,
            persist_task_goal_into_facts,
        )

        msg = "指定查 ID 18 的用例详情"
        facts = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {
                    "nodes": [
                        {"node_id": "query_case_list"},
                        {"node_id": "query_case_detail"},
                    ]
                },
            },
            parse_task_goal(msg),
        )
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "total": 2,
                    "cases": [
                        {"case_id": 18, "module_id": 2},
                        {"case_id": 20, "module_id": 2},
                    ],
                }
            ),
            command="--action get_testcases --module_id 2",
            tool_succeeded=True,
            operation_id="op-list",
            stage_id="query_case_list",
        )
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "case_id": 20,
                    "module_id": 2,
                    "project_id": 1,
                    "steps": [{"n": 1, "action": "打开"}],
                    "expected_result": "可见",
                }
            ),
            command="--action get_testcase_detail --case_id 20",
            tool_succeeded=True,
            operation_id="op-detail-20",
            stage_id="query_case_detail",
        )
        facts = sync_structured_results(facts)
        struct = facts.get("structured_results") or {}
        self.assertIn("query_case_detail", struct.get("checkpoint_missing_evidence") or [])

    def test_short_all_listing_does_not_pass(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            sync_structured_results,
        )
        from orchestrator_integration.task_goal import (
            parse_task_goal,
            persist_task_goal_into_facts,
        )

        facts = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_case_list"}]},
            },
            parse_task_goal("把模块2的用例全部列出来"),
        )
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "module_id": 2,
                    "total": 32,
                    "cases": [{"case_id": i, "module_id": 2} for i in range(1, 21)],
                }
            ),
            command="python loca_stude_tools.py --action get_testcases --project_id 1 --module_id 2",
            tool_succeeded=True,
            operation_id="op-short-all",
            stage_id="query_case_list",
        )
        facts = sync_structured_results(facts)
        disc = facts.get("discovery_evidence") or {}
        self.assertTrue(disc.get("list_echo_truncated"))
        self.assertFalse(disc.get("list_case_count_platform_unverified"))
        self.assertEqual((facts.get("structured_results") or {}).get("case_count"), 32)
        self.assertIn(
            "query_case_list",
            (facts.get("structured_results") or {}).get("checkpoint_missing_evidence")
            or [],
        )

    def test_requested_list_sizes_match_card_and_reply(self):
        from types import SimpleNamespace

        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            sync_structured_results,
        )
        from orchestrator_integration.readonly_list_continue import (
            format_readonly_list_reply,
        )
        from orchestrator_integration.task_goal import (
            parse_task_goal,
            persist_task_goal_into_facts,
        )
        from orchestrator_integration.task_state_closure import public_progress_view

        cases = (
            ("前 20", 20, "-id", None, 32),
            ("前 21", 21, "id", None, 32),
            ("前 25", 25, "-id", None, 32),
            ("前二十五条", 25, "-id", None, 32),
            ("P0筛选前20", 20, "id", "P0", 24),
            ("前 2 条", 2, "id", None, 32),
            ("升序前三条", 3, "id", None, 32),
            ("从小到大", 3, "id", None, 32),
            ("前 200", 200, "id", None, 257),
            ("前 257", 257, "-id", None, 257),
        )
        for msg, need, ordering, level, total in cases:
            ids = (
                list(range(total, total - need, -1))
                if ordering == "-id"
                else list(range(1, need + 1))
            )
            facts = persist_task_goal_into_facts(
                {
                    "readonly_verify": True,
                    "task_plan": {"nodes": [{"node_id": "query_case_list"}]},
                    "query_context": {"module_id": 2, "project_id": 1},
                },
                parse_task_goal(msg),
            )
            self.assertEqual(facts["task_goal"]["list_count"], need, msg)
            if level:
                self.assertEqual((facts["task_goal"].get("filters") or {}).get("level"), level)
            if msg in {"升序前三条", "从小到大"}:
                self.assertEqual(
                    (facts["task_goal"].get("filters") or {}).get("ordering"),
                    "id",
                    msg,
                )
            facts = absorb_discovery_into_facts(
                facts,
                json.dumps(
                    {
                        "module_id": 2,
                        "total": total,
                        "cases": [{"case_id": i, "module_id": 2} for i in ids],
                    }
                ),
                command=(
                    "python loca_stude_tools.py --action get_testcases "
                    f"--module_id 2 --limit {need} --ordering {ordering}"
                    + (f" --level {level}" if level else "")
                ),
                tool_succeeded=True,
                operation_id=f"op-{need}-{ordering}",
                stage_id="query_case_list",
            )
            facts = sync_structured_results(facts)
            ckpt = (facts.get("checkpoint_evidence") or {}).get("query_case_list") or {}
            self.assertEqual(ckpt.get("status"), "passed", msg)
            self.assertEqual(len((ckpt.get("evidence") or {}).get("ids") or []), need, msg)
            self.assertEqual(
                (facts.get("structured_results") or {}).get("case_count"),
                total,
                msg,
            )
            task = SimpleNamespace(
                facts=facts,
                status="running",
                current_stage="query_case_list",
                budget={},
                auth_scope={"readonly_verify": True},
            )
            view = public_progress_view(task)
            self.assertFalse(view.get("incomplete"), msg)
            reply = format_readonly_list_reply(task)
            self.assertIn(f"用例共 {total} 条", reply, msg)
            self.assertIn(f"已交付 {need} 条", reply, msg)
            self.assertNotIn("还缺", reply, msg)
            self.assertNotIn("…", reply, msg)
            for cid in ids:
                self.assertIn(str(cid), reply, msg)
            if msg in {"升序前三条", "从小到大"}:
                self.assertIn("1、2、3", reply, msg)
                self.assertNotIn("32、31、30", reply, msg)

        short = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_case_list"}]},
            },
            parse_task_goal("前 21"),
        )
        short = absorb_discovery_into_facts(
            short,
            json.dumps(
                {
                    "module_id": 2,
                    "total": 32,
                    "cases": [{"case_id": i, "module_id": 2} for i in range(32, 12, -1)],
                }
            ),
            command="python loca_stude_tools.py --action get_testcases --module_id 2 --limit 21 --ordering -id",
            tool_succeeded=True,
            operation_id="op-short-21",
            stage_id="query_case_list",
        )
        short = sync_structured_results(short)
        self.assertIn(
            "query_case_list",
            (short.get("structured_results") or {}).get("checkpoint_missing_evidence")
            or [],
        )
        short_task = SimpleNamespace(
            facts=short,
            status="blocked",
            current_stage="query_case_list",
            budget={},
            auth_scope={"readonly_verify": True},
        )
        self.assertTrue(public_progress_view(short_task).get("incomplete"))
        self.assertIn("还缺 1 条", format_readonly_list_reply(short_task))

        empty = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_case_list"}]},
            },
            parse_task_goal("查询模块2用例列表和总数"),
        )
        empty = absorb_discovery_into_facts(
            empty,
            json.dumps({"module_id": 2, "total": 0, "cases": []}),
            command="python loca_stude_tools.py --action get_testcases --module_id 2",
            tool_succeeded=True,
            operation_id="op-empty",
            stage_id="query_case_list",
        )
        empty = sync_structured_results(empty)
        empty_task = SimpleNamespace(
            facts=empty,
            status="running",
            current_stage="query_case_list",
            budget={},
            auth_scope={"readonly_verify": True},
        )
        self.assertEqual((empty.get("structured_results") or {}).get("case_count"), 0)
        self.assertFalse(public_progress_view(empty_task).get("incomplete"))
        self.assertIn("用例共 0 条", format_readonly_list_reply(empty_task))

        all_ids = list(range(1, 258))
        full = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_case_list"}]},
            },
            parse_task_goal("逐条列出所有 ID"),
        )
        full = absorb_discovery_into_facts(
            full,
            json.dumps(
                {
                    "module_id": 2,
                    "total": 257,
                    "cases": [{"case_id": i, "module_id": 2} for i in all_ids],
                }
            ),
            command="python loca_stude_tools.py --action get_testcases --module_id 2 --all",
            tool_succeeded=True,
            operation_id="op-all-257",
            stage_id="query_case_list",
        )
        full = sync_structured_results(full)
        full_ckpt = (full.get("checkpoint_evidence") or {}).get("query_case_list") or {}
        self.assertEqual(full_ckpt.get("status"), "passed")
        self.assertEqual(len((full_ckpt.get("evidence") or {}).get("ids") or []), 257)
        self.assertEqual(
            len((full.get("structured_results") or {}).get("case_ids") or []),
            257,
        )
        full_task = SimpleNamespace(
            facts=full,
            status="running",
            current_stage="query_case_list",
            budget={},
            auth_scope={"readonly_verify": True},
        )
        full_view = public_progress_view(full_task)
        self.assertFalse(full_view.get("incomplete"))
        self.assertEqual(
            len((full_view.get("evidence_summary") or {}).get("case_ids") or []),
            257,
        )
        full_reply = format_readonly_list_reply(full_task)
        self.assertIn("已交付 257 条", full_reply)
        self.assertNotIn("…", full_reply)
        self.assertIn("257", full_reply)

        short_200 = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_case_list"}]},
            },
            parse_task_goal("前 200"),
        )
        short_200 = absorb_discovery_into_facts(
            short_200,
            json.dumps(
                {
                    "module_id": 2,
                    "total": 257,
                    "cases": [{"case_id": i, "module_id": 2} for i in range(1, 21)],
                }
            ),
            command="python loca_stude_tools.py --action get_testcases --module_id 2 --limit 200 --ordering id",
            tool_succeeded=True,
            operation_id="op-short-200",
            stage_id="query_case_list",
        )
        short_200 = sync_structured_results(short_200)
        self.assertIn(
            "query_case_list",
            (short_200.get("structured_results") or {}).get("checkpoint_missing_evidence")
            or [],
        )
        short_200_task = SimpleNamespace(
            facts=short_200,
            status="blocked",
            current_stage="query_case_list",
            budget={},
            auth_scope={"readonly_verify": True},
        )
        self.assertTrue(public_progress_view(short_200_task).get("incomplete"))
        self.assertIn("还缺 180 条", format_readonly_list_reply(short_200_task))

    def test_module_list_pages_and_keeps_requested_delivery(self):
        from types import SimpleNamespace

        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            sync_structured_results,
        )
        from orchestrator_integration.query_contract import apply_goal_query_contract
        from orchestrator_integration.readonly_list_continue import (
            format_readonly_modules_reply,
            readonly_modules_unfinished,
        )
        from orchestrator_integration.task_goal import (
            parse_task_goal,
            persist_task_goal_into_facts,
        )
        from orchestrator_integration.task_state_closure import public_progress_view

        tools = _load_tools()
        rows = [{"id": i, "name": f"m{i}"} for i in range(1, 46)]

        def _get(url, headers=None):
            page = 1
            size = 20
            match = __import__("re").search(r"page=(\d+)", url or "")
            if match:
                page = int(match.group(1))
            size_match = __import__("re").search(r"page_size=(\d+)", url or "")
            if size_match:
                size = int(size_match.group(1))
            start = (page - 1) * size
            resp = MagicMock()
            resp.json.return_value = {
                "data": {"count": 45, "results": rows[start : start + size]}
            }
            resp.raise_for_status.return_value = None
            return resp

        with patch.object(tools.requests, "get", side_effect=_get) as mocked:
            full = tools.get_modules(1, fetch_all=True)
        self.assertEqual(full["total"], 45)
        self.assertEqual(full["returned_ids"], list(range(1, 46)))
        self.assertFalse(full["truncated"])
        self.assertGreaterEqual(mocked.call_count, 1)

        with patch.object(tools.requests, "get", side_effect=_get):
            first = tools.get_modules(1, limit=20)
        self.assertEqual(first["total"], 45)
        self.assertEqual(first["returned_ids"], list(range(1, 21)))
        self.assertFalse(first["truncated"])

        with patch.object(tools.requests, "get", side_effect=_get):
            twenty_one = tools.get_modules(1, limit=21)
        self.assertEqual(twenty_one["returned_ids"], list(range(1, 22)))
        self.assertEqual(twenty_one["total"], 45)

        goal = parse_task_goal("列出前 20 个模块")
        self.assertEqual((goal.counts or {}).get("modules"), 20)
        cmd = apply_goal_query_contract(
            "python loca_stude_tools.py --action get_modules --project_id 1",
            {"task_goal": goal.to_dict()},
        )
        self.assertIn("--limit 20", cmd)
        all_goal = parse_task_goal("列出当前项目的模块")
        all_cmd = apply_goal_query_contract(
            "python loca_stude_tools.py --action get_modules --project_id 1",
            {"task_goal": all_goal.to_dict()},
        )
        self.assertIn("--all", all_cmd)

        facts = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_modules"}]},
            },
            parse_task_goal("列出当前项目的模块"),
        )
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "total": 45,
                    "modules": [{"module_id": i, "module_name": f"m{i}"} for i in range(1, 46)],
                }
            ),
            command="python loca_stude_tools.py --action get_modules --project_id 1 --all",
            tool_succeeded=True,
            operation_id="op-mods-45",
            stage_id="query_modules",
        )
        facts = sync_structured_results(facts)
        ckpt = (facts.get("checkpoint_evidence") or {}).get("query_modules") or {}
        self.assertEqual(ckpt.get("status"), "passed")
        self.assertEqual(len((ckpt.get("evidence") or {}).get("module_ids") or []), 45)
        self.assertEqual(
            len((facts.get("structured_results") or {}).get("module_list_ids") or []),
            45,
        )
        self.assertEqual(
            len((facts.get("discovery_evidence") or {}).get("module_names") or []),
            45,
        )
        task = SimpleNamespace(
            facts=facts,
            status="running",
            current_stage="query_modules",
            budget={},
            auth_scope={"readonly_verify": True},
        )
        view = public_progress_view(task)
        self.assertFalse(view.get("incomplete"))
        self.assertEqual(
            len((view.get("evidence_summary") or {}).get("module_ids") or []),
            45,
        )
        reply = format_readonly_modules_reply(task)
        self.assertIn("已交付 45 个", reply)
        self.assertNotIn("…", reply)
        self.assertIn("45", reply)
        self.assertFalse(readonly_modules_unfinished(task))

        short = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_modules"}]},
            },
            parse_task_goal("列出当前项目的模块"),
        )
        short = absorb_discovery_into_facts(
            short,
            json.dumps(
                {
                    "total": 45,
                    "modules": [{"module_id": i, "module_name": f"m{i}"} for i in range(1, 21)],
                }
            ),
            command="python loca_stude_tools.py --action get_modules --project_id 1",
            tool_succeeded=True,
            operation_id="op-mods-short",
            stage_id="query_modules",
        )
        short = sync_structured_results(short)
        self.assertIn(
            "query_modules",
            (short.get("structured_results") or {}).get("checkpoint_missing_evidence")
            or [],
        )
        short_task = SimpleNamespace(
            facts=short,
            status="blocked",
            current_stage="query_modules",
            budget={},
            auth_scope={"readonly_verify": True},
        )
        self.assertTrue(public_progress_view(short_task).get("incomplete"))
        self.assertIn("还缺 25 个", format_readonly_modules_reply(short_task))
        self.assertTrue(readonly_modules_unfinished(short_task))

    def test_history_records_page_and_keep_requested_delivery(self):
        import importlib.util
        from types import SimpleNamespace

        from orchestrator_integration.execute_flow_guard import (
            absorb_execution_history,
            sync_structured_results,
        )
        from orchestrator_integration.query_contract import apply_goal_query_contract
        from orchestrator_integration.readonly_list_continue import (
            format_readonly_history_reply,
            readonly_history_unfinished,
        )
        from orchestrator_integration.task_goal import (
            parse_task_goal,
            persist_task_goal_into_facts,
        )
        from orchestrator_integration.task_state_closure import public_progress_view

        path = (
            Path(__file__).resolve().parents[2]
            / "bundled_skills"
            / "ui-automation-skill"
            / "ui_automation_tools.py"
        )
        spec = importlib.util.spec_from_file_location("ui_automation_tools_history", path)
        tools = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tools)
        rows = [
            {
                "id": i,
                "created_at": f"2026-12-{(i % 28) + 1:02d}T00:00:{i % 60:02d}",
                "test_case": 18,
            }
            for i in range(1, 258)
        ]

        def _request(method, endpoint, data=None, params=None):
            params = params or {}
            page = int(params.get("page") or 1)
            size = min(int(params.get("page_size") or 20), 200)
            start = (page - 1) * size
            return {
                "status": "success",
                "data": {"count": 257, "results": rows[start : start + size]},
            }

        with patch.object(tools, "_request", side_effect=_request) as mocked:
            two = tools.get_execution_records(limit=2)
        self.assertEqual(two["total"], 257)
        self.assertEqual(two["returned_count"], 2)
        self.assertFalse(two["truncated"])
        self.assertGreaterEqual(mocked.call_count, 1)

        with patch.object(tools, "_request", side_effect=_request):
            twenty_one = tools.get_execution_records(limit=21)
            twenty_five = tools.get_execution_records(limit=25)
            two_hundred = tools.get_execution_records(limit=200)
        self.assertEqual(twenty_one["returned_count"], 21)
        self.assertEqual(twenty_five["returned_count"], 25)
        self.assertEqual(two_hundred["returned_count"], 200)

        with patch.object(tools, "_request", side_effect=_request) as mocked:
            full = tools.get_execution_records(limit=257)
            all_rows = tools.get_execution_records(fetch_all=True)
            default_rows = tools.get_execution_records()
        self.assertEqual(full["returned_count"], 257)
        self.assertEqual(full["total"], 257)
        self.assertFalse(full["truncated"])
        self.assertEqual(all_rows["returned_count"], 257)
        self.assertEqual(default_rows["returned_count"], 257)
        self.assertFalse(default_rows["truncated"])
        self.assertGreaterEqual(mocked.call_count, 2)

        goal = parse_task_goal("查询最近25条执行记录")
        self.assertEqual(goal.readonly_scope, "history")
        self.assertEqual(goal.list_count, 25)
        cmd = apply_goal_query_contract(
            "python ui_automation_tools.py --action get_execution_records",
            {"task_goal": goal.to_dict()},
        )
        self.assertIn("--limit 25", cmd)

        all_goal = parse_task_goal("列出全部执行记录")
        self.assertEqual(all_goal.readonly_scope, "history")
        self.assertEqual([a.action for a in all_goal.actions], ["query_history"])
        all_cmd = apply_goal_query_contract(
            "python ui_automation_tools.py --action get_execution_records --limit 20",
            {"task_goal": all_goal.to_dict()},
        )
        self.assertIn("--all", all_cmd)
        self.assertNotIn("--limit", all_cmd)

        facts = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_execution_history"}]},
            },
            parse_task_goal("列出全部执行记录"),
        )
        facts = absorb_execution_history(
            facts,
            json.dumps(
                {
                    "total": 257,
                    "returned_count": 257,
                    "results": [{"id": i} for i in range(257, 0, -1)],
                    "returned_ids": list(range(257, 0, -1)),
                }
            ),
            command="python ui_automation_tools.py --action get_execution_records --all",
            operation_id="op-hist-257",
            tool_succeeded=True,
        )
        facts = sync_structured_results(facts)
        ckpt = (facts.get("checkpoint_evidence") or {}).get(
            "query_execution_history"
        ) or {}
        self.assertEqual(ckpt.get("status"), "passed")
        self.assertEqual(
            len((ckpt.get("evidence") or {}).get("record_ids") or []),
            257,
        )
        self.assertEqual(
            len((facts.get("structured_results") or {}).get("history_record_ids") or []),
            257,
        )
        task = SimpleNamespace(
            facts=facts,
            status="running",
            current_stage="query_execution_history",
            budget={},
            auth_scope={"readonly_verify": True},
        )
        view = public_progress_view(task)
        self.assertFalse(view.get("incomplete"))
        self.assertEqual(
            len((view.get("evidence_summary") or {}).get("history_record_ids") or []),
            257,
        )
        reply = format_readonly_history_reply(task)
        self.assertIn("已交付 257 条", reply)
        self.assertNotIn("…", reply)
        self.assertFalse(readonly_history_unfinished(task))

        short = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_execution_history"}]},
            },
            parse_task_goal("查询最近257条执行记录"),
        )
        short = absorb_execution_history(
            short,
            json.dumps(
                {
                    "total": 257,
                    "returned_count": 200,
                    "results": [{"id": i} for i in range(257, 57, -1)],
                }
            ),
            command=(
                "python ui_automation_tools.py --action get_execution_records "
                "--limit 257"
            ),
            operation_id="op-hist-short",
            tool_succeeded=True,
        )
        short = sync_structured_results(short)
        self.assertIn(
            "query_execution_history",
            (short.get("structured_results") or {}).get("checkpoint_missing_evidence")
            or [],
        )
        short_task = SimpleNamespace(
            facts=short,
            status="blocked",
            current_stage="query_execution_history",
            budget={},
            auth_scope={"readonly_verify": True},
        )
        self.assertTrue(public_progress_view(short_task).get("incomplete"))
        self.assertIn("还缺 57 条", format_readonly_history_reply(short_task))
        self.assertTrue(readonly_history_unfinished(short_task))

    def _detail_facts(self, message, *, nodes=None):
        from orchestrator_integration.task_goal import (
            parse_task_goal,
            persist_task_goal_into_facts,
        )

        return persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "query_context": {"project_id": 1, "module_id": 2},
                "task_plan": {
                    "nodes": nodes
                    or [
                        {"node_id": "query_case_list"},
                        {"node_id": "query_case_detail"},
                    ]
                },
            },
            parse_task_goal(message),
        )

    def _absorb_list_ids(self, facts, ids, op_id="op-list-details"):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        return absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "total": len(ids),
                    "cases": [{"case_id": i, "module_id": 2} for i in ids],
                }
            ),
            command="--action get_testcases --module_id 2",
            tool_succeeded=True,
            operation_id=op_id,
            stage_id="query_case_list",
        )

    def _absorb_detail_ids(self, facts, ids):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            sync_structured_results,
        )

        for cid in ids:
            facts = absorb_discovery_into_facts(
                facts,
                json.dumps(
                    {
                        "case_id": cid,
                        "module_id": 2,
                        "project_id": 1,
                        "steps": [{"n": 1, "action": "打开"}],
                        "expected_result": "可见",
                    }
                ),
                command=f"--action get_testcase_detail --case_id {cid}",
                tool_succeeded=True,
                operation_id=f"op-detail-{cid}",
                stage_id="query_case_detail",
            )
            self.assertFalse(facts.get("detail_read_limit"), cid)
        return sync_structured_results(facts)

    def test_fifty_one_details_are_read_and_kept_on_the_card(self):
        from orchestrator_integration.execute_flow_guard import (
            detail_read_cap,
            required_detail_count_from_goal,
            sync_structured_results,
        )
        from orchestrator_integration.readonly_list_continue import (
            format_readonly_query_reply,
            readonly_detail_unfinished,
        )
        from orchestrator_integration.task_state_closure import public_progress_view

        for message in (
            "读取五十一条详情",
            "核对前51条详情",
            "读取 51 条详情",
            "列前51条并核对前51条详情",
        ):
            self.assertEqual(required_detail_count_from_goal(message), 51, message)

        ids = list(range(1, 52))
        facts = self._detail_facts("读取 51 条详情")
        facts = self._absorb_list_ids(facts, ids, "op-list-51")
        self.assertEqual(detail_read_cap(facts, 51), 51)

        short = self._absorb_detail_ids(facts, ids[:50])
        short_struct = short.get("structured_results") or {}
        self.assertIn(
            "query_case_detail",
            short_struct.get("checkpoint_missing_evidence") or [],
        )
        short_task = SimpleNamespace(
            facts=short,
            status="blocked",
            current_stage="query_case_detail",
            budget={},
            auth_scope={"readonly_verify": True},
            project_id=1,
        )
        self.assertTrue(public_progress_view(short_task).get("incomplete"))
        self.assertIn("详情尚缺", format_readonly_query_reply(short_task))
        self.assertTrue(readonly_detail_unfinished(short_task))

        facts = self._absorb_detail_ids(facts, ids)
        facts = sync_structured_results(facts)
        struct = facts.get("structured_results") or {}
        reads = list((facts.get("discovery_evidence") or {}).get("detail_reads") or [])
        self.assertEqual(reads, ids)
        self.assertEqual(struct.get("detail_read_count"), 51)
        self.assertEqual(struct.get("required_detail_count"), 51)
        self.assertEqual(len(struct.get("detail_reads") or []), 51)
        self.assertEqual(len(struct.get("detail_operation_ids") or []), 51)
        self.assertEqual(len(struct.get("detail_objects") or []), 51)
        ckpt = (facts.get("checkpoint_evidence") or {}).get("query_case_detail") or {}
        self.assertEqual(ckpt.get("status"), "passed")
        self.assertEqual(len((ckpt.get("evidence") or {}).get("detail_reads") or []), 51)
        self.assertNotIn(
            "query_case_detail",
            struct.get("checkpoint_missing_evidence") or [],
        )
        done_task = SimpleNamespace(
            facts=facts,
            status="completed",
            current_stage="query_case_detail",
            budget={},
            auth_scope={"readonly_verify": True},
            project_id=1,
        )
        reply = format_readonly_query_reply(done_task)
        self.assertIn("已核详情 51 条", reply)
        self.assertIn("51", reply)
        self.assertFalse(readonly_detail_unfinished(done_task))

    def test_all_listed_details_are_required_when_goal_asks_for_all(self):
        from orchestrator_integration.execute_flow_guard import (
            next_detail_batch,
            required_detail_count_from_facts,
            required_detail_count_from_goal,
        )

        message = "逐条列出所有用例并核对全部详情"
        self.assertEqual(required_detail_count_from_goal(message), 1)
        ids = [11, 12, 13, 14, 15]
        facts = self._detail_facts(message)
        facts = self._absorb_list_ids(facts, ids, "op-list-all-details")
        self.assertEqual(required_detail_count_from_facts(facts), 5)
        batch = next_detail_batch(facts)
        self.assertEqual(batch["required_detail_count"], 5)
        self.assertEqual(batch["unread_ids"], ids)

        short = self._absorb_detail_ids(facts, ids[:1])
        self.assertIn(
            "query_case_detail",
            (short.get("structured_results") or {}).get("checkpoint_missing_evidence")
            or [],
        )

        facts = self._absorb_detail_ids(facts, ids)
        struct = facts.get("structured_results") or {}
        self.assertEqual(struct.get("required_detail_count"), 5)
        self.assertEqual(struct.get("detail_read_count"), 5)
        self.assertNotIn(
            "query_case_detail",
            struct.get("checkpoint_missing_evidence") or [],
        )

    def test_server_detail_continue_reads_past_thirty_two(self):
        from orchestrator_integration.readonly_list_continue import (
            try_server_readonly_case_details,
        )

        ids = list(range(1, 52))
        facts = self._detail_facts("读取 51 条详情")
        facts = self._absorb_list_ids(facts, ids, "op-list-continue-51")
        seen = []

        def invoke(_skill, command):
            seen.append(command)
            return json.dumps({"case_id": 1, "steps": [], "expected_result": "可见"})

        task = SimpleNamespace(
            facts=facts,
            status="running",
            current_stage="query_case_detail",
            budget={},
            auth_scope={"readonly_verify": True},
            project_id=1,
            refresh_from_db=lambda fields=None: None,
        )
        try_server_readonly_case_details(task, invoke_tool=invoke)
        self.assertEqual(len(seen), 51)
        for cid in ids:
            self.assertTrue(any(f"--case_id {cid}" in cmd for cmd in seen), cid)

    def test_ui_case_list_pages_and_keeps_requested_delivery(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            sync_structured_results,
        )
        from orchestrator_integration.query_contract import apply_goal_query_contract
        from orchestrator_integration.readonly_list_continue import (
            format_readonly_list_reply,
        )
        from orchestrator_integration.task_goal import (
            parse_task_goal,
            persist_task_goal_into_facts,
        )
        from orchestrator_integration.task_state_closure import public_progress_view

        path = (
            Path(__file__).resolve().parents[2]
            / "bundled_skills"
            / "ui-automation-skill"
            / "ui_automation_tools.py"
        )
        spec = importlib.util.spec_from_file_location("ui_automation_tools_cases", path)
        tools = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tools)
        rows = [
            {
                "id": i,
                "name": f"ui-{i}",
                "level": "P1",
                "status": 1,
                "module": 2,
                "created_at": f"2026-12-01T00:00:{i % 60:02d}",
            }
            for i in range(1, 258)
        ]

        def _request(method, endpoint, data=None, params=None):
            params = params or {}
            ordered = list(rows)
            ordering = str(params.get("ordering") or "")
            if ordering == "id":
                ordered = sorted(ordered, key=lambda row: int(row["id"]))
            elif ordering == "-id":
                ordered = sorted(ordered, key=lambda row: int(row["id"]), reverse=True)
            page = int(params.get("page") or 1)
            size = min(int(params.get("page_size") or 20), 200)
            start = (page - 1) * size
            return {
                "status": "success",
                "data": {"count": 257, "results": ordered[start : start + size]},
            }

        with patch.object(tools, "_request", side_effect=_request):
            twenty_five = tools.get_testcases(1, 2, limit=25)
            ascending = tools.get_testcases(1, 2, limit=3, ordering="id")
        self.assertEqual(twenty_five["total"], 257)
        self.assertEqual(twenty_five["returned_count"], 25)
        self.assertEqual(twenty_five["returned_ids"], list(range(1, 26)))
        self.assertEqual(twenty_five["cases"][0]["case_id"], 1)
        self.assertFalse(twenty_five["truncated"])
        self.assertEqual(ascending["returned_ids"], [1, 2, 3])

        with patch.object(tools, "_request", side_effect=_request) as mocked:
            full = tools.get_testcases(1, 2, fetch_all=True)
        self.assertEqual(full["returned_count"], 257)
        self.assertEqual(full["total"], 257)
        self.assertFalse(full["truncated"])
        self.assertGreaterEqual(mocked.call_count, 2)

        goal = parse_task_goal("升序前三条")
        cmd = apply_goal_query_contract(
            "python ui_automation_tools.py --action get_testcases --project_id 1 --module_id 2",
            {"task_goal": goal.to_dict()},
        )
        self.assertIn("--limit 3", cmd)
        self.assertIn("--ordering id", cmd)

        all_goal = parse_task_goal("逐条列出所有用例")
        all_cmd = apply_goal_query_contract(
            "python ui_automation_tools.py --action get_testcases --project_id 1 --module_id 2 --limit 20",
            {"task_goal": all_goal.to_dict()},
        )
        self.assertIn("--all", all_cmd)
        self.assertNotIn("--limit", all_cmd)

        facts = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_case_list"}]},
            },
            parse_task_goal("列前25条用例"),
        )
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps(twenty_five),
            command=(
                "python ui_automation_tools.py --action get_testcases "
                "--project_id 1 --module_id 2 --limit 25"
            ),
            tool_succeeded=True,
            operation_id="op-ui-list-25",
            stage_id="query_case_list",
        )
        facts = sync_structured_results(facts)
        self.assertEqual(
            list((facts.get("discovery_evidence") or {}).get("list_case_ids") or []),
            list(range(1, 26)),
        )
        task = SimpleNamespace(
            facts=facts,
            status="running",
            current_stage="query_case_list",
            budget={},
            auth_scope={"readonly_verify": True},
        )
        reply = format_readonly_list_reply(task)
        self.assertIn("25", reply)
        self.assertFalse(public_progress_view(task).get("incomplete"))

        short_payload = dict(twenty_five)
        short_payload["cases"] = twenty_five["cases"][:20]
        short_payload["items"] = short_payload["cases"]
        short_payload["returned_ids"] = list(range(1, 21))
        short_payload["returned_count"] = 20
        short_payload["returned"] = 20
        short_payload["truncated"] = True
        short = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_case_list"}]},
            },
            parse_task_goal("列前25条用例"),
        )
        short = absorb_discovery_into_facts(
            short,
            json.dumps(short_payload),
            command=(
                "python ui_automation_tools.py --action get_testcases "
                "--project_id 1 --module_id 2 --limit 25"
            ),
            tool_succeeded=True,
            operation_id="op-ui-list-short",
            stage_id="query_case_list",
        )
        short = sync_structured_results(short)
        self.assertIn(
            "query_case_list",
            (short.get("structured_results") or {}).get("checkpoint_missing_evidence")
            or [],
        )
        short_task = SimpleNamespace(
            facts=short,
            status="blocked",
            current_stage="query_case_list",
            budget={},
            auth_scope={"readonly_verify": True},
        )
        self.assertTrue(public_progress_view(short_task).get("incomplete"))
        self.assertIn("还缺", format_readonly_list_reply(short_task))

    def test_batch_records_page_route_and_keep_requested_delivery(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_execution_history,
            sync_structured_results,
        )
        from orchestrator_integration.query_contract import apply_goal_query_contract
        from orchestrator_integration.readonly_list_continue import (
            format_readonly_history_reply,
            readonly_history_unfinished,
        )
        from orchestrator_integration.task_goal import (
            parse_task_goal,
            persist_task_goal_into_facts,
        )
        from orchestrator_integration.task_state_closure import public_progress_view

        path = (
            Path(__file__).resolve().parents[2]
            / "bundled_skills"
            / "ui-automation-skill"
            / "ui_automation_tools.py"
        )
        spec = importlib.util.spec_from_file_location("ui_automation_tools_batch", path)
        tools = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tools)
        rows = [
            {
                "id": i,
                "created_at": f"2026-12-{(i % 28) + 1:02d}T00:00:{i % 60:02d}",
                "total_cases": 3,
            }
            for i in range(1, 258)
        ]
        calls = []

        def _request(method, endpoint, data=None, params=None):
            params = params or {}
            calls.append((endpoint, dict(params)))
            page = int(params.get("page") or 1)
            size = min(int(params.get("page_size") or 20), 200)
            start = (page - 1) * size
            return {
                "status": "success",
                "data": {"count": 257, "results": rows[start : start + size]},
            }

        with patch.object(tools, "_request", side_effect=_request) as mocked:
            two = tools.get_batch_records(limit=2)
        self.assertEqual(calls[0][0], "batch-records/")
        self.assertEqual(two["total"], 257)
        self.assertEqual(two["returned_count"], 2)
        self.assertFalse(two["truncated"])
        self.assertGreaterEqual(mocked.call_count, 1)

        with patch.object(tools, "_request", side_effect=_request):
            twenty_five = tools.get_batch_records(limit=25)
            two_hundred = tools.get_batch_records(limit=200)
        self.assertEqual(twenty_five["returned_count"], 25)
        self.assertEqual(two_hundred["returned_count"], 200)

        with patch.object(tools, "_request", side_effect=_request):
            full = tools.get_batch_records(limit=257)
            all_rows = tools.get_batch_records(fetch_all=True)
            default_rows = tools.get_batch_records()
        self.assertEqual(full["returned_count"], 257)
        self.assertEqual(full["total"], 257)
        self.assertFalse(full["truncated"])
        self.assertEqual(all_rows["returned_count"], 257)
        self.assertEqual(default_rows["returned_count"], 257)
        self.assertFalse(default_rows["truncated"])

        goal = parse_task_goal("查询最近25条批量执行记录")
        self.assertEqual(goal.readonly_scope, "history")
        self.assertEqual(goal.list_count, 25)
        cmd = apply_goal_query_contract(
            "python ui_automation_tools.py --action get_batch_records",
            {"task_goal": goal.to_dict()},
        )
        self.assertIn("get_batch_records", cmd)
        self.assertIn("--limit 25", cmd)
        rewritten = apply_goal_query_contract(
            "python ui_automation_tools.py --action get_execution_records --limit 20",
            {"task_goal": goal.to_dict()},
        )
        self.assertIn("get_batch_records", rewritten)
        self.assertNotIn("get_execution_records", rewritten)
        self.assertIn("--limit 25", rewritten)

        all_goal = parse_task_goal("列出全部批量执行记录")
        self.assertEqual(all_goal.readonly_scope, "history")
        all_cmd = apply_goal_query_contract(
            "python ui_automation_tools.py --action get_batch_records --limit 20",
            {"task_goal": all_goal.to_dict()},
        )
        self.assertIn("--all", all_cmd)
        self.assertNotIn("--limit", all_cmd)

        ordinary = parse_task_goal("查询最近25条执行记录")
        ordinary_cmd = apply_goal_query_contract(
            "python ui_automation_tools.py --action get_batch_records --limit 20",
            {"task_goal": ordinary.to_dict()},
        )
        self.assertIn("get_execution_records", ordinary_cmd)
        self.assertNotIn("get_batch_records", ordinary_cmd)
        self.assertIn("--limit 25", ordinary_cmd)

        facts = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_execution_history"}]},
            },
            parse_task_goal("列出全部批量执行记录"),
        )
        facts = absorb_execution_history(
            facts,
            json.dumps(
                {
                    "total": 257,
                    "returned_count": 257,
                    "results": [{"id": i} for i in range(257, 0, -1)],
                    "returned_ids": list(range(257, 0, -1)),
                }
            ),
            command="python ui_automation_tools.py --action get_batch_records --all",
            operation_id="op-batch-257",
            tool_succeeded=True,
        )
        facts = sync_structured_results(facts)
        ckpt = (facts.get("checkpoint_evidence") or {}).get(
            "query_execution_history"
        ) or {}
        self.assertEqual(ckpt.get("status"), "passed")
        self.assertEqual(
            len((ckpt.get("evidence") or {}).get("record_ids") or []),
            257,
        )
        self.assertEqual(
            (facts.get("discovery_evidence") or {}).get("history_kind"),
            "batch",
        )
        task = SimpleNamespace(
            facts=facts,
            status="running",
            current_stage="query_execution_history",
            budget={},
            auth_scope={"readonly_verify": True},
        )
        view = public_progress_view(task)
        self.assertFalse(view.get("incomplete"))
        reply = format_readonly_history_reply(task)
        self.assertIn("批量执行记录共 257 条", reply)
        self.assertIn("已交付 257 条", reply)
        self.assertFalse(readonly_history_unfinished(task))

        short = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_execution_history"}]},
            },
            parse_task_goal("查询最近25条批量执行记录"),
        )
        short = absorb_execution_history(
            short,
            json.dumps(
                {
                    "total": 25,
                    "returned_count": 20,
                    "results": [{"id": i} for i in range(25, 5, -1)],
                }
            ),
            command=(
                "python ui_automation_tools.py --action get_batch_records "
                "--limit 25"
            ),
            operation_id="op-batch-short",
            tool_succeeded=True,
        )
        short = sync_structured_results(short)
        self.assertIn(
            "query_execution_history",
            (short.get("structured_results") or {}).get("checkpoint_missing_evidence")
            or [],
        )
        short_task = SimpleNamespace(
            facts=short,
            status="blocked",
            current_stage="query_execution_history",
            budget={},
            auth_scope={"readonly_verify": True},
        )
        self.assertTrue(public_progress_view(short_task).get("incomplete"))
        self.assertIn("还缺 5 条", format_readonly_history_reply(short_task))
        self.assertTrue(readonly_history_unfinished(short_task))

    def test_ui_discovery_lists_page_beyond_first_page(self):
        path = (
            Path(__file__).resolve().parents[2]
            / "bundled_skills"
            / "ui-automation-skill"
            / "ui_automation_tools.py"
        )
        spec = importlib.util.spec_from_file_location("ui_automation_tools_lists", path)
        tools = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tools)
        rows = [{"id": i, "name": f"n{i}", "key": f"k{i}"} for i in range(1, 258)]
        calls = []

        def _request(method, endpoint, data=None, params=None):
            params = dict(params or {})
            calls.append((endpoint, params))
            page_key = "page_num" if endpoint in {"elements/", "page-steps/"} else "page"
            page = int(params.get(page_key) or 1)
            size = min(int(params.get("page_size") or 20), 200)
            start = (page - 1) * size
            return {
                "status": "success",
                "data": {"count": 257, "results": rows[start : start + size]},
            }

        with patch.object(tools, "_request", side_effect=_request):
            pages = tools.get_ui_pages(1, 2)
            elements = tools.get_elements(9)
            steps = tools.get_page_steps(1, 9)
            public = tools.get_public_data(1)
            limited = tools.get_ui_pages(1, 2, limit=25, fetch_all=False)
        self.assertEqual(pages["returned_count"], 257)
        self.assertEqual(pages["total"], 257)
        self.assertFalse(pages["truncated"])
        self.assertEqual(elements["returned_count"], 257)
        self.assertEqual(steps["returned_count"], 257)
        self.assertEqual(public["returned_count"], 257)
        self.assertEqual(limited["returned_count"], 25)
        self.assertEqual(limited["total"], 257)
        self.assertTrue(
            any(item[0] == "elements/" and "page_num" in item[1] for item in calls)
        )
        self.assertTrue(
            any(item[0] == "page-steps/" and item[1].get("page") == 9 for item in calls)
        )
        self.assertFalse(
            any(item[0] == "elements/" and item[1].get("page") != 9 for item in calls)
        )

        env_rows = [
            {
                "id": i,
                "name": f"env-{i}",
                "base_url": f"https://admin.example/{i}",
                "extra_config": {"branch": "test", "module": "goods"},
            }
            for i in range(1, 26)
        ]

        def _env(method, endpoint, data=None, params=None):
            params = dict(params or {})
            page = int(params.get("page") or 1)
            size = min(int(params.get("page_size") or 20), 200)
            start = (page - 1) * size
            return {
                "status": "success",
                "data": {"count": 25, "results": env_rows[start : start + size]},
            }

        with patch.object(tools, "_request", side_effect=_env):
            envs = tools.get_env_configs(1)
        self.assertEqual(envs["count"], 25)
        self.assertEqual(envs["total"], 25)
        self.assertEqual(envs["returned_count"], 25)
        self.assertEqual(len(envs["items"]), 25)

    def test_executed_case_coverage_keeps_full_module_ids(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_executed_case_ids,
            assess_module_case_coverage,
            extract_executed_case_ids,
            sync_structured_results,
        )
        from orchestrator_integration.execute_step_ledger import (
            get_execute_ledger,
            mark_case_completed,
            seed_execute_ledger,
            sync_execute_ledger_from_discovery,
        )

        ids = list(range(1, 91))
        blob = "\n".join(
            f"python ui_automation_tools.py --action execute_testcase --testcase_id {cid}"
            for cid in ids
        )
        extracted = extract_executed_case_ids(blob, "", allow_ids=ids)
        self.assertEqual(extracted, ids)

        facts = {
            "playbook_id": "testcase_execute",
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": ids,
                "list_case_count_parsed": 90,
                "executed_case_ids": [],
            },
        }
        absorbed = absorb_executed_case_ids(
            facts,
            command=blob,
            output="ok",
            tool_succeeded=True,
        )
        stored = list(
            (absorbed.get("discovery_evidence") or {}).get("executed_case_ids") or []
        )
        self.assertEqual(stored, ids)
        cov = assess_module_case_coverage(absorbed)
        self.assertEqual(cov["listed"], 90)
        self.assertEqual(cov["executed"], 90)
        self.assertTrue(cov["complete"])
        self.assertEqual(cov["list_case_ids"], ids)
        self.assertEqual(cov["executed_case_ids"], ids)

        wide = list(range(1, 258))
        ledger_facts = {
            "playbook_id": "testcase_execute",
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": wide,
                "list_case_count_parsed": 257,
                "executed_case_ids": wide,
                "module_ids": [2],
            },
            "execute_ledger": {
                "version": 1,
                "enabled": True,
                "current_step": "run_cases",
                "completed_case_ids": [],
                "pending_case_ids": list(wide),
                "login_ready": True,
            },
        }
        for cid in wide:
            ledger_facts = mark_case_completed(ledger_facts, cid)
        ledger_facts = sync_execute_ledger_from_discovery(ledger_facts)
        ledger = get_execute_ledger(ledger_facts)
        self.assertEqual(
            [str(x) for x in (ledger.get("completed_case_ids") or [])],
            [str(x) for x in wide],
        )
        self.assertEqual(ledger.get("pending_case_ids") or [], [])

        reseeded = seed_execute_ledger(
            {
                **ledger_facts,
                "execute_ledger": {
                    **ledger,
                    "completed_case_ids": [str(x) for x in wide],
                },
            },
            playbook_id="testcase_execute",
            force=True,
        )
        self.assertEqual(
            len(get_execute_ledger(reseeded).get("completed_case_ids") or []),
            257,
        )

        structured = sync_structured_results(
            {
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": wide,
                    "executed_case_ids": wide,
                    "executed_case_count": 257,
                }
            }
        )
        kept = list(
            (structured.get("structured_results") or {}).get("executed_case_ids") or []
        )
        self.assertEqual(kept, wide)
        self.assertIn(1, kept)
        self.assertIn(257, kept)

    def test_project_and_file_lists_page_beyond_first_page(self):
        tools = _load_tools()
        projects = [{"id": i, "name": f"p{i}"} for i in range(1, 26)]
        files = [{"id": i, "original_name": f"f{i}.txt"} for i in range(1, 258)]

        def _get(url, headers=None, params=None, **kwargs):
            params = dict(params or {})
            page = int(params.get("page") or 1)
            size = min(int(params.get("page_size") or 20), 200)
            start = (page - 1) * size
            if str(url).rstrip("/").endswith("/api/projects"):
                rows, total = projects, 25
            else:
                rows, total = files, 257
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = {
                "status": "success",
                "data": {"count": total, "results": rows[start : start + size]},
            }
            return resp

        with patch.object(tools.requests, "get", side_effect=_get):
            listed = tools.get_projects()
            limited_projects = tools.get_projects(limit=21)
            file_list = tools.list_files(1)
            limited_files = tools.list_files(1, limit=25)
            short_files = tools.list_files(1, page=1, page_size=20, fetch_all=False)
        self.assertEqual(listed["total"], 25)
        self.assertEqual(listed["returned_count"], 25)
        self.assertEqual(
            [row["project_id"] for row in listed["projects"]],
            list(range(1, 26)),
        )
        self.assertFalse(listed["truncated"])
        self.assertEqual(limited_projects["returned_count"], 21)
        self.assertEqual(limited_projects["total"], 25)
        self.assertEqual(file_list["total"], 257)
        self.assertEqual(file_list["returned_count"], 257)
        self.assertEqual(file_list["results"][0]["id"], 1)
        self.assertEqual(file_list["results"][-1]["id"], 257)
        self.assertFalse(file_list["truncated"])
        self.assertEqual(limited_files["returned_count"], 25)
        self.assertEqual(limited_files["total"], 257)
        self.assertEqual(short_files["returned_count"], 20)
        self.assertEqual(short_files["total"], 257)
        self.assertTrue(short_files["truncated"])

    def test_requirement_lists_page_beyond_first_page(self):
        path = (
            Path(__file__).resolve().parents[2]
            / "bundled_skills"
            / "requirement-review-skill"
            / "requirement_tools.py"
        )
        spec = importlib.util.spec_from_file_location("requirement_tools_lists", path)
        tools = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tools)
        docs = [{"id": f"d{i}", "title": f"doc{i}", "status": "ready"} for i in range(1, 26)]
        modules = [{"id": i, "title": f"m{i}"} for i in range(1, 121)]
        issues = [{"id": i, "title": f"i{i}", "priority": "high"} for i in range(1, 61)]
        results = [{"id": i, "module_name": f"m{i}", "analysis_content": "ok"} for i in range(1, 121)]

        class _Resp:
            def __init__(self, payload):
                self._payload = payload
                self.status_code = 200
                self.text = ""

            def json(self):
                return self._payload

        def _get(url, headers=None, params=None, timeout=None):
            params = dict(params or {})
            page = int(params.get("page") or 1)
            size = min(int(params.get("page_size") or 20), 200)
            if str(url).endswith("/documents/"):
                rows, total = docs, 25
            elif str(url).endswith("/modules/"):
                rows, total = modules, 120
            elif str(url).endswith("/issues/"):
                rows, total = issues, 60
            elif str(url).endswith("/module-results/"):
                rows, total = results, 120
            else:
                raise AssertionError(url)
            start = (page - 1) * size
            return _Resp({
                "status": "success",
                "data": {"count": total, "results": rows[start : start + size]},
            })

        with patch.object(tools.requests, "get", side_effect=_get):
            documents = tools.list_documents(1)
            limited_docs = tools.list_documents(1, limit=21)
            short_docs = tools.list_documents(1, page=1, page_size=20, fetch_all=False)
            module_list = tools.list_modules(1, "doc")
            issue_list = tools.list_issues(1, report_id="r1")
            module_results = tools.list_module_results(1, report_id="r1")
        self.assertEqual(documents["total"], 25)
        self.assertEqual(documents["returned_count"], 25)
        self.assertEqual(documents["documents"][-1]["document_id"], "d25")
        self.assertFalse(documents["truncated"])
        self.assertEqual(limited_docs["returned_count"], 21)
        self.assertEqual(limited_docs["total"], 25)
        self.assertEqual(short_docs["returned_count"], 20)
        self.assertTrue(short_docs["truncated"])
        self.assertEqual(module_list["total"], 120)
        self.assertEqual(module_list["returned_count"], 120)
        self.assertEqual(issue_list["total"], 60)
        self.assertEqual(issue_list["returned_count"], 60)
        self.assertEqual(module_results["total"], 120)
        self.assertEqual(module_results["returned_count"], 120)

    def test_knowledge_base_lists_page_beyond_first_page(self):
        proto_path = (
            Path(__file__).resolve().parents[2]
            / "bundled_skills"
            / "prototype-vision-skill"
            / "prototype_vision_tools.py"
        )
        work_path = (
            Path(__file__).resolve().parents[2]
            / "bundled_skills"
            / "workorder-knowledge-skill"
            / "workorder_knowledge_tools.py"
        )
        proto_spec = importlib.util.spec_from_file_location("prototype_vision_lists", proto_path)
        work_spec = importlib.util.spec_from_file_location("workorder_knowledge_lists", work_path)
        proto = importlib.util.module_from_spec(proto_spec)
        work = importlib.util.module_from_spec(work_spec)
        proto_spec.loader.exec_module(proto)
        work_spec.loader.exec_module(work)
        bases = [
            {"id": i, "name": f"kb{i}", "project": 1, "is_active": True}
            for i in range(1, 121)
        ]
        docs = [{"id": i, "title": f"other-{i}"} for i in range(1, 61)]
        docs[54] = {"id": 55, "title": "目标文档"}

        class _Resp:
            def __init__(self, payload):
                self._payload = payload
                self.status_code = 200
                self.text = "{}"

            def json(self):
                return self._payload

        def _request(method, url, headers=None, params=None, json=None, timeout=None):
            params = dict(params or {})
            page = int(params.get("page") or 1)
            size = min(int(params.get("page_size") or 20), 200)
            if "knowledge-bases" in str(url):
                rows, total = bases, 120
            elif "documents" in str(url):
                rows, total = docs, 60
            else:
                raise AssertionError(url)
            start = (page - 1) * size
            return _Resp({
                "status": "success",
                "data": {"count": total, "results": rows[start : start + size]},
            })

        with patch.object(proto.requests, "request", side_effect=_request):
            listed = proto.list_knowledge_bases(1)
        with patch.object(work.requests, "request", side_effect=_request):
            work_listed = work.list_knowledge_bases(1)
            found = work._find_document_by_title("kb", "目标文档")
        self.assertEqual(listed["total"], 120)
        self.assertEqual(listed["returned_count"], 120)
        self.assertEqual(listed["knowledge_bases"][-1]["id"], 120)
        self.assertFalse(listed["truncated"])
        self.assertEqual(work_listed["total"], 120)
        self.assertEqual(work_listed["returned_count"], 120)
        self.assertEqual(work_listed["results"][0]["id"], 1)
        self.assertEqual(found["id"], 55)

    def test_api_lists_page_beyond_first_page(self):
        path = (
            Path(__file__).resolve().parents[2]
            / "bundled_skills"
            / "api-automation-skill"
            / "api_automation_tools.py"
        )
        spec = importlib.util.spec_from_file_location("api_automation_lists", path)
        tools = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tools)
        interfaces = [{"id": i, "name": f"api-{i}"} for i in range(1, 26)]
        cases = [{"id": i, "name": f"case-{i}"} for i in range(1, 258)]
        group_cases = [{"id": i, "name": f"g-{i}"} for i in range(1, 46)]
        available = [{"id": i, "name": f"avail-{i}"} for i in range(1, 121)]

        def _request(method, url, payload=None, params=None):
            params = dict(params or {})
            page = int(params.get("page") or 1)
            size = min(int(params.get("page_size") or 20), 200)
            if str(url).endswith("/api-interfaces/"):
                rows, total = interfaces, 25
            elif str(url).endswith("/api-testcases/"):
                rows, total = cases, 257
            elif "api-testcase-groups" in str(url) and str(url).endswith("/testcases/"):
                rows, total = group_cases, 45
            elif str(url).endswith("/available_interfaces/"):
                rows, total = available, 120
            elif str(url).endswith("/api-modules/tree/"):
                return {"status": "success", "data": [{"id": 1, "name": "root"}]}
            else:
                raise AssertionError(url)
            start = (page - 1) * size
            return {
                "status": "success",
                "data": {"count": total, "results": rows[start : start + size]},
            }

        args = SimpleNamespace(project_id=1, params_obj={}, group_id=9, testcase_id=1)
        page_args = SimpleNamespace(
            project_id=1, params_obj={"page": 1, "page_size": 20}, group_id=9, testcase_id=1
        )
        limit_args = SimpleNamespace(
            project_id=1, params_obj={}, group_id=9, testcase_id=1, limit=21
        )
        with patch.object(tools, "_request", side_effect=_request):
            listed = tools.ACTIONS["list_interfaces"](args)
            case_list = tools.ACTIONS["list_testcases"](args)
            short_list = tools.ACTIONS["list_interfaces"](page_args)
            limited = tools.ACTIONS["list_testcases"](limit_args)
            grouped = tools.ACTIONS["get_group_testcases"](args)
            available_list = tools.ACTIONS["get_available_interfaces"](args)
            tree = tools.ACTIONS["get_module_tree"](args)
        self.assertEqual(listed["data"]["total"], 25)
        self.assertEqual(listed["data"]["returned_count"], 25)
        self.assertEqual(listed["data"]["results"][-1]["id"], 25)
        self.assertFalse(listed["data"]["truncated"])
        self.assertEqual(case_list["data"]["total"], 257)
        self.assertEqual(case_list["data"]["returned_count"], 257)
        self.assertEqual(short_list["data"]["returned_count"], 20)
        self.assertTrue(short_list["data"]["truncated"])
        self.assertEqual(limited["data"]["returned_count"], 21)
        self.assertEqual(limited["data"]["total"], 257)
        self.assertEqual(grouped["data"]["returned_count"], 45)
        self.assertEqual(available_list["data"]["returned_count"], 120)
        self.assertEqual(tree["data"][0]["id"], 1)

    def test_unspecified_case_list_requires_full_delivery(self):
        from types import SimpleNamespace

        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            plan_query_targets,
            sync_structured_results,
        )
        from orchestrator_integration.query_contract import apply_goal_query_contract
        from orchestrator_integration.readonly_list_continue import (
            format_readonly_list_reply,
            readonly_list_unfinished,
        )
        from orchestrator_integration.task_goal import (
            parse_task_goal,
            persist_task_goal_into_facts,
        )
        from orchestrator_integration.task_state_closure import public_progress_view

        goal = parse_task_goal("列出模块2用例列表")
        self.assertTrue(goal.filters.get("deliver_all"))
        self.assertEqual((goal.counts or {}).get("list"), "all")
        cmd = apply_goal_query_contract(
            "python loca_stude_tools.py --action get_testcases --project_id 1 --module_id 2",
            {"task_goal": goal.to_dict()},
        )
        self.assertIn("--all", cmd)
        self.assertTrue(plan_query_targets({"task_goal": goal.to_dict()})["count_all"])

        facts = persist_task_goal_into_facts(
            {
                "readonly_verify": True,
                "task_plan": {"nodes": [{"node_id": "query_case_list"}]},
                "query_context": {"module_id": 2, "project_id": 1},
            },
            goal,
        )
        short = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "module_id": 2,
                    "total": 32,
                    "cases": [{"case_id": i, "module_id": 2} for i in range(1, 21)],
                }
            ),
            command="python loca_stude_tools.py --action get_testcases --project_id 1 --module_id 2",
            tool_succeeded=True,
            operation_id="op-list-20-of-32",
            stage_id="query_case_list",
        )
        short = sync_structured_results(short)
        self.assertIn(
            "query_case_list",
            (short.get("structured_results") or {}).get("checkpoint_missing_evidence")
            or [],
        )
        short_task = SimpleNamespace(
            facts=short,
            status="blocked",
            current_stage="query_case_list",
            budget={},
            auth_scope={"readonly_verify": True},
            refresh_from_db=lambda fields=None: None,
            project_id=1,
        )
        self.assertTrue(readonly_list_unfinished(short_task))
        self.assertTrue(public_progress_view(short_task).get("incomplete"))
        self.assertIn("还缺 12 条", format_readonly_list_reply(short_task))

        full = absorb_discovery_into_facts(
            facts,
            json.dumps(
                {
                    "module_id": 2,
                    "total": 32,
                    "cases": [{"case_id": i, "module_id": 2} for i in range(1, 33)],
                }
            ),
            command="python loca_stude_tools.py --action get_testcases --project_id 1 --module_id 2 --all",
            tool_succeeded=True,
            operation_id="op-list-32",
            stage_id="query_case_list",
        )
        full = sync_structured_results(full)
        ckpt = (full.get("checkpoint_evidence") or {}).get("query_case_list") or {}
        self.assertEqual(ckpt.get("status"), "passed")
        full_task = SimpleNamespace(
            facts=full,
            status="running",
            current_stage="query_case_list",
            budget={},
            auth_scope={"readonly_verify": True},
        )
        reply = format_readonly_list_reply(full_task)
        self.assertIn("已交付 32 条", reply)
        self.assertNotIn("…", reply)
        self.assertIn("32", reply)

    def test_unspecified_history_requires_full_delivery(self):
        from types import SimpleNamespace

        from orchestrator_integration.execute_flow_guard import (
            absorb_execution_history,
            sync_structured_results,
        )
        from orchestrator_integration.query_contract import apply_goal_query_contract
        from orchestrator_integration.readonly_list_continue import (
            format_readonly_history_reply,
            readonly_history_unfinished,
        )
        from orchestrator_integration.task_goal import (
            parse_task_goal,
            persist_task_goal_into_facts,
        )
        from orchestrator_integration.task_state_closure import public_progress_view

        for msg, action in (
            ("查询执行记录", "get_execution_records"),
            ("查询批量执行记录", "get_batch_records"),
        ):
            goal = parse_task_goal(msg)
            self.assertEqual(goal.readonly_scope, "history", msg)
            self.assertTrue(goal.filters.get("deliver_all"), msg)
            self.assertEqual((goal.counts or {}).get("list"), "all", msg)
            cmd = apply_goal_query_contract(
                f"python ui_automation_tools.py --action {action}",
                {"task_goal": goal.to_dict()},
            )
            self.assertIn("--all", cmd, msg)
            self.assertNotIn("--limit", cmd, msg)

            recent = parse_task_goal("查询最近25条执行记录")
            recent_cmd = apply_goal_query_contract(
                "python ui_automation_tools.py --action get_execution_records",
                {"task_goal": recent.to_dict()},
            )
            self.assertIn("--limit 25", recent_cmd)
            self.assertNotIn("--all", recent_cmd)

            facts = persist_task_goal_into_facts(
                {
                    "readonly_verify": True,
                    "task_plan": {"nodes": [{"node_id": "query_execution_history"}]},
                },
                goal,
            )
            short = absorb_execution_history(
                facts,
                json.dumps(
                    {
                        "total": 32,
                        "returned_count": 20,
                        "results": [{"id": i} for i in range(32, 12, -1)],
                    }
                ),
                command=f"python ui_automation_tools.py --action {action}",
                operation_id=f"op-{action}-20",
                tool_succeeded=True,
            )
            short = sync_structured_results(short)
            self.assertIn(
                "query_execution_history",
                (short.get("structured_results") or {}).get(
                    "checkpoint_missing_evidence"
                )
                or [],
            )
            short_task = SimpleNamespace(
                facts=short,
                status="blocked",
                current_stage="query_execution_history",
                budget={},
                auth_scope={"readonly_verify": True},
            )
            self.assertTrue(readonly_history_unfinished(short_task), msg)
            self.assertTrue(public_progress_view(short_task).get("incomplete"), msg)
            self.assertIn("还缺 12 条", format_readonly_history_reply(short_task), msg)

            full = absorb_execution_history(
                facts,
                json.dumps(
                    {
                        "total": 32,
                        "returned_count": 32,
                        "results": [{"id": i} for i in range(32, 0, -1)],
                    }
                ),
                command=f"python ui_automation_tools.py --action {action} --all",
                operation_id=f"op-{action}-32",
                tool_succeeded=True,
            )
            full = sync_structured_results(full)
            ckpt = (full.get("checkpoint_evidence") or {}).get(
                "query_execution_history"
            ) or {}
            self.assertEqual(ckpt.get("status"), "passed", msg)
            full_task = SimpleNamespace(
                facts=full,
                status="running",
                current_stage="query_execution_history",
                budget={},
                auth_scope={"readonly_verify": True},
            )
            reply = format_readonly_history_reply(full_task)
            self.assertIn("已交付 32 条", reply, msg)
            self.assertNotIn("…", reply, msg)
            self.assertFalse(readonly_history_unfinished(full_task), msg)

