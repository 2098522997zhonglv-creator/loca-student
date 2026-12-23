"""复验方案：结果可信度、查询契约和执行安全。"""

from __future__ import annotations

import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from langgraph_integration.models import ChatSession
from orchestrator_integration.action_receipt import apply_action_receipts
from orchestrator_integration.execute_flow_guard import (
    absorb_discovery_into_facts,
    aggregate_detail_object_results,
    build_absorb_text_from_tool_result,
)
from orchestrator_integration.execution_loop_control import reconcile_matches_pending
from orchestrator_integration.models import AgentTask
from orchestrator_integration.readonly_list_continue import format_readonly_list_reply
from orchestrator_integration.runtime.lease_service import (
    block_expired_approval,
    release_lease,
    try_claim_execution,
)
from orchestrator_integration.task_goal import parse_task_goal
from orchestrator_integration.task_orchestrator.env_readiness import (
    probe_required_capabilities,
)
from projects.models import Project


def _cases(ids):
    return [{"id": i, "case_id": i, "title": f"c{i}"} for i in ids]


def _list_facts(goal, module_id=2):
    parsed = parse_task_goal(goal)
    return {
        "goal": goal,
        "readonly_verify": True,
        "task_goal": parsed.to_dict(),
        "task_plan": {
            "goal": goal,
            "task_goal": parsed.to_dict(),
            "nodes": [
                {"node_id": "query_modules"},
                {"node_id": "query_case_list"},
                {"node_id": "query_case_detail"},
            ],
        },
        "query_context": {"module_id": module_id, "frozen_module_id": module_id},
        "checkpoint_evidence": {
            "query_modules": {"status": "passed", "evidence": {"operation_id": "mod"}},
            "query_case_list": {"status": "pending"},
            "query_case_detail": {"status": "pending"},
        },
    }


class AbsorbReplayTests(SimpleTestCase):
    goal = "定位模块2，按ID降序列前20条和总数，再核对前4条的步骤与预期；不要跑用例"

    def _absorb_list(self, facts, ids, op, summary=""):
        payload = {"cases": _cases(ids), "total": 32, "count": 32}
        text = build_absorb_text_from_tool_result(
            summary=summary,
            data=payload,
            command="python loca_stude_tools.py --action get_testcases --module_id 2 --limit 20 --ordering -id",
        )
        if summary:
            text = summary + "\n" + text
        return absorb_discovery_into_facts(
            facts,
            text,
            command="python loca_stude_tools.py --action get_testcases --module_id 2 --limit 20 --ordering -id",
            tool_succeeded=True,
            operation_id=op,
        )

    def test_summary_prefix_does_not_mark_complete_list_truncated(self):
        facts = _list_facts(self.goal)
        summary = '列表摘要 cases:[{"id":32,"title":"半条'
        facts = self._absorb_list(facts, list(range(32, 12, -1)), "op-list", summary="")
        facts = self._absorb_list(facts, list(range(32, 12, -1)), "op-list", summary=summary)
        disc = facts.get("discovery_evidence") or {}
        self.assertEqual(len(disc.get("list_case_ids") or []), 20)
        self.assertFalse(disc.get("list_echo_truncated"))
        self.assertTrue(disc.get("list_replay_reused"))

    def test_replay_twice_keeps_evidence(self):
        facts = _list_facts(self.goal)
        ids = list(range(32, 12, -1))
        facts = self._absorb_list(facts, ids, "op-same")
        before = list((facts.get("discovery_evidence") or {}).get("list_case_ids") or [])
        facts = self._absorb_list(facts, ids, "op-same", summary="再次摘要 {")
        after = list((facts.get("discovery_evidence") or {}).get("list_case_ids") or [])
        self.assertEqual(before, after)
        self.assertFalse((facts.get("discovery_evidence") or {}).get("list_echo_truncated"))

    def test_explicit_case_18_is_required_detail(self):
        goal = "查询用例 ID 18 的详情；不要跑用例"
        facts = _list_facts(goal)
        facts["task_goal"] = parse_task_goal(goal).to_dict()
        facts["discovery_evidence"] = {
            "list_query_ok": True,
            "list_operation_id": "op-list",
            "list_case_ids": [32, 31, 30, 18],
            "detail_reads": [18],
            "detail_operation_ids": ["op-18"],
            "detail_records": {
                "18": {
                    "case_id": 18,
                    "operation_id": "op-18",
                    "has_steps": True,
                    "has_expected": True,
                    "complete": True,
                    "missing": [],
                }
            },
        }
        agg = aggregate_detail_object_results(facts)
        self.assertEqual([str(x) for x in (agg.get("required_ids") or [])], ["18"])
        self.assertTrue(agg.get("complete"))

        facts["discovery_evidence"]["detail_reads"] = [32]
        facts["discovery_evidence"]["detail_records"] = {
            "32": {
                "case_id": 32,
                "operation_id": "op-32",
                "has_steps": True,
                "has_expected": True,
                "complete": True,
                "missing": [],
            }
        }
        wrong = aggregate_detail_object_results(facts)
        self.assertFalse(wrong.get("complete"))
        self.assertIn("18", [str(x) for x in (wrong.get("missing_ids") or [])])

    def test_child_list_does_not_replace_parent(self):
        goal = "查询模块2的用例列表和总数；不要跑用例"
        facts = _list_facts(goal, module_id=2)
        parent_ids = list(range(1, 11))
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps({"cases": _cases(parent_ids), "total": 10}, ensure_ascii=False),
            command="python loca_stude_tools.py --action get_testcases --module_id 2",
            tool_succeeded=True,
            operation_id="op-parent",
        )
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps({"cases": _cases([101, 102]), "total": 2}, ensure_ascii=False),
            command="python loca_stude_tools.py --action get_testcases --module_id 9",
            tool_succeeded=True,
            operation_id="op-child",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertEqual(list(disc.get("list_case_ids") or []), parent_ids)
        self.assertEqual(int(disc.get("list_module_id")), 2)
        records = disc.get("list_scope_records") or {}
        self.assertTrue(records)

    def test_child_only_does_not_complete_parent(self):
        goal = "查询模块2的用例列表和总数；不要跑用例"
        facts = _list_facts(goal, module_id=2)
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps({"cases": _cases([101, 102]), "total": 2}, ensure_ascii=False),
            command="python loca_stude_tools.py --action get_testcases --module_id 9",
            tool_succeeded=True,
            operation_id="op-child-only",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertFalse(disc.get("list_query_ok"))
        missing = (facts.get("structured_results") or {}).get(
            "checkpoint_missing_evidence"
        ) or []
        self.assertIn("query_case_list", missing)


class GoalAndDeliveryTests(SimpleTestCase):
    def test_ascending_sort_parsed(self):
        for msg in (
            "按ID升序列前三条用例",
            "把用例按从小到大列出前3条",
            "升序前三条",
            "从小到大",
        ):
            goal = parse_task_goal(msg)
            self.assertEqual((goal.filters or {}).get("ordering"), "id", msg)
            self.assertEqual(goal.list_count, 3, msg)
            self.assertIsNone(goal.detail_count, msg)
            self.assertEqual(goal.readonly_scope, "list", msg)

    def test_list_modules_without_cases_stays_modules_only(self):
        from orchestrator_integration.intent_router import classify_user_intent
        from orchestrator_integration.task_orchestrator.plan import (
            build_task_plan,
            classify_readonly_query_scope,
        )

        for msg in (
            "列出当前项目的模块",
            "列出当前项目的模块；不要跑用例",
            "列出模块",
            "模块清单",
            "当前项目有几个模块",
        ):
            goal = parse_task_goal(msg)
            self.assertEqual(goal.readonly_scope, "modules", msg)
            self.assertEqual(classify_readonly_query_scope(msg), "modules", msg)
            plan = build_task_plan(
                msg, classify_user_intent(msg, task_goal=goal), task_goal=goal
            )
            self.assertEqual(
                [n.node_id for n in plan.nodes], ["query_modules"], msg
            )

    def test_modules_and_list_without_details_stays_two_steps(self):
        from orchestrator_integration.intent_router import classify_user_intent
        from orchestrator_integration.task_orchestrator.plan import (
            build_task_plan,
            classify_readonly_query_scope,
        )

        for msg in (
            "列出当前项目模块和用例列表",
            "列出当前项目模块和用例列表；不要跑用例",
            "查询模块和用例列表",
            "列出当前项目的模块和前20条用例",
            "查模块、查模块2用例列表",
        ):
            goal = parse_task_goal(msg)
            self.assertEqual(goal.readonly_scope, "modules_list", msg)
            self.assertEqual(classify_readonly_query_scope(msg), "modules_list", msg)
            self.assertEqual(
                [a.action for a in goal.actions],
                ["query_modules", "list"],
                msg,
            )
            plan = build_task_plan(
                msg, classify_user_intent(msg, task_goal=goal), task_goal=goal
            )
            self.assertEqual(
                [n.node_id for n in plan.nodes],
                ["query_modules", "query_case_list"],
                msg,
            )
        three = "全面真实只读验收：查模块、查模块2用例列表、读取前三条用例详情；不要跑用例"
        self.assertEqual(parse_task_goal(three).readonly_scope, "three_step")
        listed = parse_task_goal("查询模块2的用例列表")
        self.assertEqual(listed.readonly_scope, "list")
        for msg in (
            "列出模块2全部用例",
            "列出模块2的用例",
            "列出模块2用例列表",
        ):
            goal = parse_task_goal(msg)
            self.assertEqual(goal.readonly_scope, "list", msg)
            self.assertEqual([a.action for a in goal.actions], ["list"], msg)

    def test_named_case_detail_stays_detail_only(self):
        from orchestrator_integration.intent_router import classify_user_intent
        from orchestrator_integration.task_orchestrator.plan import build_task_plan

        for msg in (
            "查询用例18详情；不要跑用例",
            "查询用例 ID 18 的详情；不要跑用例",
            "读取用例18详情；不要跑用例",
            "查看用例18的步骤与预期",
        ):
            goal = parse_task_goal(msg)
            self.assertEqual(goal.readonly_scope, "detail", msg)
            self.assertEqual([a.action for a in goal.actions], ["read_detail"], msg)
            plan = build_task_plan(
                msg, classify_user_intent(msg, task_goal=goal), task_goal=goal
            )
            self.assertEqual(
                [n.node_id for n in plan.nodes], ["query_case_detail"], msg
            )

    def test_unspaced_list_and_detail_keep_separate_counts(self):
        from orchestrator_integration.intent_router import classify_user_intent
        from orchestrator_integration.task_orchestrator.plan import build_task_plan

        for msg, list_n, detail_n in (
            ("列前20条并核对前4条详情", 20, 4),
            ("列前25条并核对前4条详情", 25, 4),
            ("升序前三条并读取详情", 3, 3),
        ):
            goal = parse_task_goal(msg)
            self.assertEqual(goal.readonly_scope, "list_detail", msg)
            self.assertEqual(goal.list_count, list_n, msg)
            self.assertEqual(goal.detail_count, detail_n, msg)
            plan = build_task_plan(
                msg, classify_user_intent(msg, task_goal=goal), task_goal=goal
            )
            self.assertEqual(
                [n.node_id for n in plan.nodes],
                ["query_case_list", "query_case_detail"],
                msg,
            )

    def test_detail_and_history_keep_both_readonly_steps(self):
        from orchestrator_integration.intent_router import classify_user_intent
        from orchestrator_integration.task_orchestrator.plan import build_task_plan

        msg = "查询用例18详情并查执行历史"
        goal = parse_task_goal(msg)
        self.assertEqual(goal.readonly_scope, "detail")
        self.assertEqual(
            [a.action for a in goal.actions], ["read_detail", "query_history"]
        )
        plan = build_task_plan(
            msg, classify_user_intent(msg, task_goal=goal), task_goal=goal
        )
        self.assertEqual(
            [n.node_id for n in plan.nodes],
            ["query_case_detail", "query_execution_history"],
        )
        history_only = parse_task_goal("查询用例18的执行历史")
        self.assertEqual(history_only.readonly_scope, "history")
        self.assertEqual([a.action for a in history_only.actions], ["query_history"])

    def test_front_n_and_readonly_prefix_keep_list_count(self):
        from orchestrator_integration.intent_router import classify_user_intent
        from orchestrator_integration.task_orchestrator.plan import build_task_plan

        for msg, count in (
            ("要前 21 条", 21),
            ("前 25 条", 25),
            ("只读列出前21条用例", 21),
            ("P0筛选前20条", 20),
            ("前 20", 20),
            ("前 21", 21),
            ("要前21", 21),
            ("列前 21", 21),
            ("P0筛选前20", 20),
            ("升序前3", 3),
            ("前二十五条", 25),
            ("前二十五", 25),
            ("要前二十五", 25),
            ("前三十条", 30),
            ("前十条", 10),
            ("前十一条", 11),
        ):
            goal = parse_task_goal(msg)
            self.assertEqual(goal.readonly_scope, "list", msg)
            self.assertEqual(goal.list_count, count, msg)
            self.assertIsNone(goal.detail_count, msg)
            plan = build_task_plan(
                msg, classify_user_intent(msg, task_goal=goal), task_goal=goal
            )
            self.assertEqual([n.node_id for n in plan.nodes], ["query_case_list"], msg)
        history = parse_task_goal("查询最近二十五条执行记录")
        self.assertEqual(history.readonly_scope, "history")
        self.assertEqual(history.list_count, 25)
        p0 = parse_task_goal("P0筛选前20条")
        self.assertEqual((p0.filters or {}).get("level"), "P0")
        modules = parse_task_goal("列出前 20 个模块")
        self.assertEqual(modules.readonly_scope, "modules")
        self.assertIsNone(modules.list_count)
        self.assertEqual((modules.counts or {}).get("modules"), 20)

    def test_which_cases_is_list_not_modules(self):
        for msg in (
            "当前模块有哪些用例",
            "项目里有哪些用例",
            "查询当前项目模块2的用例",
        ):
            goal = parse_task_goal(msg)
            self.assertEqual(goal.readonly_scope, "list", msg)
            self.assertEqual([a.action for a in goal.actions], ["list"], msg)

    def test_modules_and_named_detail_skip_list(self):
        from orchestrator_integration.intent_router import classify_user_intent
        from orchestrator_integration.task_orchestrator.plan import build_task_plan

        msg = "列出模块和用例18详情"
        goal = parse_task_goal(msg)
        self.assertEqual(goal.readonly_scope, "modules_detail")
        self.assertEqual(
            [a.action for a in goal.actions], ["query_modules", "read_detail"]
        )
        plan = build_task_plan(
            msg, classify_user_intent(msg, task_goal=goal), task_goal=goal
        )
        self.assertEqual(
            [n.node_id for n in plan.nodes],
            ["query_modules", "query_case_detail"],
        )
        named = parse_task_goal("读取用例18")
        self.assertEqual(named.readonly_scope, "detail")
        self.assertEqual([a.action for a in named.actions], ["read_detail"])
        queried = parse_task_goal("查询用例18")
        self.assertEqual(queried.readonly_scope, "detail")
        self.assertEqual([a.action for a in queried.actions], ["read_detail"])
        self.assertEqual((queried.filters or {}).get("case_ids"), [18])

    def test_history_continue_formats_requested_records(self):
        from types import SimpleNamespace

        from orchestrator_integration.readonly_list_continue import (
            format_readonly_history_reply,
        )

        task = SimpleNamespace(
            facts={
                "task_goal": parse_task_goal("查询最近2条执行记录").to_dict(),
                "discovery_evidence": {
                    "history_record_ids": [9, 8, 7],
                    "history_returned_count": 3,
                },
            }
        )
        text = format_readonly_history_reply(task)
        self.assertIn("已交付 2 条", text)
        self.assertIn("9、8", text)
        self.assertNotIn("7", text)

    def test_short_history_stays_unfinished_until_requested_count(self):
        from types import SimpleNamespace

        from orchestrator_integration.execute_flow_guard import absorb_execution_history
        from orchestrator_integration.readonly_list_continue import (
            readonly_history_unfinished,
        )

        goal = parse_task_goal("查询最近2条执行记录")
        facts = absorb_execution_history(
            {"task_goal": goal.to_dict(), "readonly_verify": True},
            '{"results":[{"id":9}],"returned_count":1,"total":9}',
            command="python ui_automation_tools.py --action get_execution_records --limit 2",
            operation_id="op-h",
            tool_succeeded=True,
        )
        task = SimpleNamespace(facts=facts, status="running")
        self.assertTrue(readonly_history_unfinished(task))
        facts = absorb_execution_history(
            {"task_goal": goal.to_dict(), "readonly_verify": True},
            '{"results":[{"id":9}],"returned_count":1,"total":1}',
            command="python ui_automation_tools.py --action get_execution_records --limit 2",
            operation_id="op-h-full",
            tool_succeeded=True,
        )
        task = SimpleNamespace(facts=facts, status="running")
        self.assertFalse(readonly_history_unfinished(task))

    def test_history_plan_queries_records(self):
        from orchestrator_integration.intent_router import classify_user_intent
        from orchestrator_integration.task_orchestrator.plan import build_task_plan

        msg = "查询用例18的执行历史"
        goal = parse_task_goal(msg)
        self.assertEqual(goal.readonly_scope, "history")
        plan = build_task_plan(
            msg, classify_user_intent(msg, task_goal=goal), task_goal=goal
        )
        self.assertEqual(
            [n.node_id for n in plan.nodes], ["query_execution_history"]
        )
        asked = parse_task_goal("查历史")
        self.assertEqual(asked.readonly_scope, "history")
        self.assertEqual([a.action for a in asked.actions], ["query_history"])

    def test_execute_and_history_plan_keeps_both_steps(self):
        from orchestrator_integration.intent_router import classify_user_intent
        from orchestrator_integration.task_orchestrator.plan import build_task_plan

        msg = "执行用例18并返回历史"
        goal = parse_task_goal(msg)
        plan = build_task_plan(
            msg, classify_user_intent(msg, task_goal=goal), task_goal=goal
        )
        ids = [n.node_id for n in plan.nodes]
        self.assertIn("run_or_browser", ids)
        self.assertEqual(ids[-1], "query_execution_history")

    def test_list_command_gets_goal_ordering_and_limit(self):
        from orchestrator_integration.query_contract import apply_goal_query_contract

        facts = {
            "task_goal": parse_task_goal("升序前三条").to_dict(),
        }
        cmd = apply_goal_query_contract(
            "python loca_stude_tools.py --action get_testcases --module_id 2",
            facts,
        )
        self.assertIn("--ordering id", cmd)
        self.assertIn("--limit 3", cmd)

    def test_history_command_rewrites_execute(self):
        from orchestrator_integration.query_contract import apply_goal_query_contract

        facts = {"task_goal": parse_task_goal("查询用例18的执行历史").to_dict()}
        cmd = apply_goal_query_contract(
            "python ui_automation_tools.py --action execute_testcase --testcase_id 18",
            facts,
        )
        self.assertIn("get_execution_records", cmd)
        self.assertIn("--testcase_id 18", cmd)
        self.assertNotIn("execute_testcase", cmd)

    def test_history_query_is_not_execute(self):
        goal = parse_task_goal("查询用例18的执行历史")
        self.assertNotEqual(goal.path, "execute")
        self.assertTrue(goal.do_not_execute)
        self.assertEqual(goal.actions[0].action, "query_history")

    def test_execute_and_history_are_split(self):
        goal = parse_task_goal("执行用例18并返回历史")
        self.assertEqual(goal.path, "execute")
        actions = [a.action for a in goal.actions]
        self.assertIn("execute", actions)
        self.assertIn("query_history", actions)

    def test_checkpoint_question_stays_knowledge(self):
        goal = parse_task_goal("商品中心的检查点有哪些？请只按知识库回答")
        self.assertEqual(goal.path, "qa")
        self.assertFalse(goal.path == "execute")

    def test_full_id_delivery_lists_every_id(self):
        class _Task:
            facts = {
                "task_goal": parse_task_goal("逐条列出所有用例 ID").to_dict(),
                "discovery_evidence": {
                    "list_case_ids": list(range(1, 33)),
                    "list_case_count_platform": 32,
                },
            }

        text = format_readonly_list_reply(_Task())
        self.assertNotIn("…", text)
        for i in range(1, 33):
            self.assertIn(str(i), text)

    def test_bare_all_listing_requires_full_delivery(self):
        from orchestrator_integration.query_contract import apply_goal_query_contract

        for msg in (
            "全部用例ID",
            "把模块2的用例全部列出来",
            "列出模块2全部用例",
        ):
            goal = parse_task_goal(msg)
            self.assertEqual(goal.readonly_scope, "list", msg)
            self.assertTrue(goal.execute_all, msg)
            self.assertTrue((goal.filters or {}).get("deliver_all"), msg)
            self.assertEqual([a.action for a in goal.actions], ["list"], msg)
            cmd = apply_goal_query_contract(
                "python loca_stude_tools.py --action get_testcases --module_id 2",
                {"task_goal": goal.to_dict()},
            )
            self.assertIn("--all", cmd, msg)
        execute = parse_task_goal("执行模块2的全部用例")
        self.assertEqual(execute.path, "execute")


class SafetyTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="recheck", password="x")
        self.project = Project.objects.create(name="recheck", creator=self.user)
        self.session = ChatSession.objects.create(
            user=self.user,
            project=self.project,
            session_id="sess-recheck",
            title="recheck",
        )
        self.task = AgentTask.objects.create(
            session=self.session,
            user=self.user,
            project=self.project,
            public_task_id="recheck001",
            goal="写入",
            status="running",
            facts={},
        )

    def test_acceptance_commits_final_response_with_event(self):
        from orchestrator_integration.agent_runtime import (
            apply_acceptance,
            commit_user_delivery,
        )
        from orchestrator_integration.models import TaskEvent

        self.task.status = "running"
        self.task.save(update_fields=["status"])
        evt = apply_acceptance(
            self.task,
            {
                "ok": True,
                "final_report": "已列出 3 条用例",
                "model_final_raw": "模型原稿",
            },
        )
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, "completed")
        self.assertEqual(self.task.final_response, "已列出 3 条用例")
        self.assertEqual((self.task.facts or {}).get("last_final_report"), "已列出 3 条用例")
        self.assertEqual((self.task.facts or {}).get("model_final_raw"), "模型原稿")
        row = TaskEvent.objects.get(event_id=evt["event_id"])
        self.assertEqual((row.payload or {}).get("final_response"), "已列出 3 条用例")
        self.assertEqual(
            TaskEvent.objects.filter(task=self.task, event_type="task_completed").count(),
            1,
        )
        commit_user_delivery(self.task, "已列出前 3 条用例", model_final_raw="模型原稿")
        self.task.refresh_from_db()
        row.refresh_from_db()
        self.assertEqual(self.task.final_response, "已列出前 3 条用例")
        self.assertEqual((self.task.facts or {}).get("last_final_report"), "已列出前 3 条用例")
        self.assertEqual((row.payload or {}).get("final_response"), "已列出前 3 条用例")
        from orchestrator_integration.agent_runtime import task_snapshot

        snap = task_snapshot(self.task)
        self.assertEqual(snap.get("final_response"), "已列出前 3 条用例")
        self.assertEqual(snap.get("final_report"), "已列出前 3 条用例")
        self.assertEqual(
            TaskEvent.objects.filter(task=self.task, event_type="task_completed").count(),
            1,
        )

    def test_step_keeps_claim_generation(self):
        from orchestrator_integration.runtime_progress import start_call
        from orchestrator_integration.models import AgentStep

        claimed = try_claim_execution(self.task, "executor-a")
        self.assertTrue(claimed.get("acquired"))
        start_call(
            self.task.pk,
            "call-gen-1",
            "execute_skill_script",
            {"skill_name": "loca-stude", "command": "python loca_stude_tools.py --action get_modules"},
        )
        step = AgentStep.objects.get(task=self.task, step_id="call-gen-1")
        self.assertEqual(
            int((step.evidence or {}).get("lease_generation") or 0),
            int(claimed.get("lease_generation") or 0),
        )
        self.assertEqual((step.evidence or {}).get("lease_owner"), "executor-a")

    def test_late_receipt_cannot_rewrite_completed_task(self):
        first = try_claim_execution(self.task, "executor-a")
        self.assertTrue(first.get("acquired"))
        gen_a = int(first.get("lease_generation") or 0)
        AgentTask.objects.filter(pk=self.task.pk).update(
            lease_expires_at=timezone.now() - timedelta(seconds=5)
        )
        self.task.refresh_from_db()
        second = try_claim_execution(self.task, "executor-b")
        self.assertTrue(second.get("acquired"))
        gen_b = int(second.get("lease_generation") or 0)
        self.assertGreater(gen_b, gen_a)
        self.task.refresh_from_db()
        done = apply_action_receipts(
            self.task,
            [
                {
                    "status": "success",
                    "idempotency_key": "write-1",
                    "operation_id": "op-b",
                    "summary": "保存成功",
                }
            ],
            finalize=True,
            lease_owner="executor-b",
            lease_generation=gen_b,
            release_lease_on_exit=True,
        )
        self.assertTrue(done.get("ok"))
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, "completed")
        late = apply_action_receipts(
            self.task,
            [
                {
                    "status": "failed",
                    "idempotency_key": "write-1",
                    "operation_id": "op-a",
                    "summary": "旧执行者失败",
                }
            ],
            finalize=True,
            lease_owner="executor-a",
            lease_generation=gen_a,
        )
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, "completed")
        self.assertFalse(late.get("ok"))

    def test_expired_approval_blocks_without_lease(self):
        self.task.status = "awaiting_approval"
        self.task.save(update_fields=["status"])
        claimed = try_claim_execution(self.task, "resume-1")
        self.assertTrue(claimed.get("acquired"))
        out = block_expired_approval(self.task, "resume-1", interrupt_id="ap-1")
        self.task.refresh_from_db()
        self.assertEqual(out.get("error_code"), "approval_expired")
        self.assertEqual(self.task.status, "blocked")
        self.assertEqual(self.task.lease_owner, "")
        self.assertEqual(
            ((self.task.facts or {}).get("unique_blocker") or {}).get("blocker_code"),
            "approval_expired",
        )

    def test_unrelated_title_does_not_clear_timeout(self):
        pending = {
            "command_preview": "await page.goto('https://shop.example/#/goods-preview/609'); click submit",
            "object_id": "609",
            "url": "shop.example",
        }
        self.assertFalse(
            reconcile_matches_pending(
                pending,
                command="console.log(await page.title())",
                summary="商品列表",
            )
        )

    def test_refresh_prefers_committed_final_response(self):
        from orchestrator_integration.agent_runtime import apply_acceptance, task_snapshot

        self.task.facts = {"last_final_report": "上一轮旧终答"}
        self.task.final_response = ""
        self.task.save(update_fields=["facts", "final_response"])
        apply_acceptance(
            self.task,
            {"ok": False, "final_report": "本轮阻塞说明", "reasons": ["缺证据"]},
        )
        self.task.refresh_from_db()
        snap = task_snapshot(self.task)
        self.assertEqual(self.task.final_response, "本轮阻塞说明")
        self.assertEqual(snap.get("final_response"), "本轮阻塞说明")
        self.assertEqual(snap.get("final_report"), "本轮阻塞说明")
        progress = snap.get("progress_view") or {}
        effective = snap.get("effective_config") or {}
        self.assertEqual(
            (effective.get("business_progress") or {}).get("text"),
            (progress.get("business_progress") or {}).get("text"),
        )
        self.assertTrue((effective.get("business_progress") or {}).get("text"))

    def test_optional_uncallable_skill_does_not_block(self):
        probe = probe_required_capabilities(
            required_skills=[],
            optional_skills=["missing-dir-skill"],
            skill_names_available=["missing-dir-skill"],
            project_id=self.project.id,
            mount_execute=False,
            executor_mounted=True,
        )
        self.assertTrue(probe.get("ok"))
        reasons = {m.get("reason") for m in (probe.get("optional_missing") or [])}
        self.assertTrue(reasons)

    def test_required_skill_not_callable_blocks(self):
        probe = probe_required_capabilities(
            required_skills=["missing-dir-skill"],
            skill_names_available=["missing-dir-skill"],
            project_id=self.project.id,
            mount_execute=True,
            executor_mounted=True,
        )
        self.assertFalse(probe.get("ok"))
        reasons = {m.get("reason") for m in (probe.get("missing") or [])}
        self.assertTrue(reasons)


class ReadonlyRemainContinueTests(SimpleTestCase):
    def test_three_step_early_stop_still_needs_list(self):
        from types import SimpleNamespace

        from orchestrator_integration.readonly_list_continue import (
            readonly_list_unfinished,
        )
        from orchestrator_integration.task_goal import parse_task_goal

        goal = parse_task_goal(
            "全面真实只读验收：查模块、查模块2用例列表、读取前三条用例详情；不要跑用例"
        )
        self.assertEqual(goal.readonly_scope, "three_step")
        task = SimpleNamespace(
            facts={
                "readonly_verify": True,
                "task_goal": goal.to_dict(),
            },
            current_stage="query_modules",
            auth_scope={"readonly_verify": True},
            status="running",
        )
        self.assertTrue(readonly_list_unfinished(task))

    def test_modules_list_early_stop_needs_modules_and_list_not_details(self):
        from types import SimpleNamespace

        from orchestrator_integration.readonly_list_continue import (
            readonly_detail_unfinished,
            readonly_list_unfinished,
            readonly_modules_unfinished,
        )
        from orchestrator_integration.task_goal import parse_task_goal

        goal = parse_task_goal("列出当前项目模块和用例列表；不要跑用例")
        self.assertEqual(goal.readonly_scope, "modules_list")
        task = SimpleNamespace(
            facts={
                "readonly_verify": True,
                "task_goal": goal.to_dict(),
            },
            current_stage="query_modules",
            auth_scope={"readonly_verify": True},
            status="running",
        )
        self.assertTrue(readonly_modules_unfinished(task))
        self.assertTrue(readonly_list_unfinished(task))
        self.assertFalse(readonly_detail_unfinished(task))

    def test_modules_only_query_does_not_start_list_continue(self):
        from types import SimpleNamespace

        from orchestrator_integration.readonly_list_continue import (
            readonly_list_unfinished,
        )

        task = SimpleNamespace(
            facts={
                "readonly_verify": True,
                "task_goal": {
                    "path": "readonly",
                    "readonly_scope": "modules",
                    "do_not_execute": True,
                },
            },
            current_stage="query_modules",
            auth_scope={"readonly_verify": True},
            status="running",
        )
        self.assertFalse(readonly_list_unfinished(task))

    def test_modules_only_query_stays_unfinished_until_modules_pass(self):
        from types import SimpleNamespace

        from orchestrator_integration.readonly_list_continue import (
            readonly_modules_unfinished,
        )

        task = SimpleNamespace(
            facts={
                "readonly_verify": True,
                "task_goal": {
                    "path": "readonly",
                    "readonly_scope": "modules",
                    "do_not_execute": True,
                },
            },
            current_stage="query_modules",
            auth_scope={"readonly_verify": True},
            status="running",
        )
        self.assertTrue(readonly_modules_unfinished(task))
        task.facts["checkpoint_evidence"] = {"query_modules": {"status": "passed"}}
        task.facts["discovery_evidence"] = {"module_ids": [2, 35]}
        self.assertFalse(readonly_modules_unfinished(task))

    def test_short_list_stays_unfinished_until_requested_count(self):
        from types import SimpleNamespace

        from orchestrator_integration.readonly_list_continue import (
            readonly_list_unfinished,
        )

        task = SimpleNamespace(
            facts={
                "readonly_verify": True,
                "task_goal": {
                    "path": "readonly",
                    "readonly_scope": "list",
                    "list_count": 25,
                    "do_not_execute": True,
                },
                "checkpoint_evidence": {"query_case_list": {"status": "passed"}},
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": list(range(1, 21)),
                    "list_case_count_platform": 32,
                },
            },
            current_stage="query_case_list",
            auth_scope={"readonly_verify": True},
            status="running",
        )
        self.assertTrue(readonly_list_unfinished(task))
        task.refresh_from_db = lambda fields=None: None
        from orchestrator_integration.readonly_list_continue import _list_ready

        self.assertFalse(_list_ready(task))
        task.facts["discovery_evidence"]["list_case_ids"] = list(range(1, 26))
        self.assertFalse(readonly_list_unfinished(task))
        self.assertTrue(_list_ready(task))
        task.facts["discovery_evidence"]["list_echo_truncated"] = True
        self.assertTrue(readonly_list_unfinished(task))
        task.status = "cancelled"
        self.assertFalse(readonly_list_unfinished(task))

    def test_modules_continue_calls_get_modules(self):
        from types import SimpleNamespace

        from orchestrator_integration.readonly_list_continue import (
            try_server_readonly_modules,
        )

        seen = []

        def invoke(_skill, command):
            seen.append(command)
            return json.dumps({"modules": [{"id": 2, "name": "模块2"}]})

        task = SimpleNamespace(
            facts={
                "readonly_verify": True,
                "task_goal": {
                    "path": "readonly",
                    "readonly_scope": "modules",
                    "do_not_execute": True,
                },
                "query_context": {"project_id": 1},
            },
            current_stage="query_modules",
            project_id=1,
            auth_scope={"readonly_verify": True},
            status="running",
            refresh_from_db=lambda fields=None: None,
        )
        result = try_server_readonly_modules(task, invoke_tool=invoke)
        self.assertTrue(any("get_modules" in cmd for cmd in seen))
        self.assertFalse(result.get("ok"))

    def test_three_step_uses_goal_module_for_list_command(self):
        from types import SimpleNamespace

        from orchestrator_integration.readonly_list_continue import (
            try_server_readonly_case_list,
        )

        seen = []

        def invoke(_skill, command):
            seen.append(command)
            return json.dumps({"total": 3, "cases": [{"case_id": 1, "module_id": 2}]})

        task = SimpleNamespace(
            facts={
                "readonly_verify": True,
                "task_goal": {
                    "path": "readonly",
                    "readonly_scope": "three_step",
                    "module_id": 2,
                    "detail_count": 3,
                    "do_not_execute": True,
                },
                "query_context": {"project_id": 1},
            },
            current_stage="query_modules",
            project_id=1,
            auth_scope={"readonly_verify": True},
            budget={},
            status="running",
            refresh_from_db=lambda fields=None: None,
        )
        try_server_readonly_case_list(task, invoke_tool=invoke)
        self.assertTrue(any("--module_id 2" in cmd for cmd in seen))
        self.assertFalse(any("get_modules" in cmd for cmd in seen))

    def test_query_reply_includes_verified_details(self):
        from types import SimpleNamespace

        from orchestrator_integration.readonly_list_continue import (
            format_readonly_query_reply,
        )

        task = SimpleNamespace(
            facts={
                "task_goal": {
                    "list_count": 3,
                    "detail_count": 3,
                    "readonly_scope": "three_step",
                },
                "discovery_evidence": {
                    "list_case_ids": [11, 12, 13],
                    "list_case_count_platform": 3,
                    "detail_reads": [{"case_id": 11}, {"case_id": 12}, {"case_id": 13}],
                    "detail_records": {
                        "11": {"case_id": 11, "complete": True},
                        "12": {"case_id": 12, "complete": True},
                        "13": {"case_id": 13, "complete": True},
                    },
                },
            }
        )
        text = format_readonly_query_reply(task)
        self.assertIn("已交付 3 条", text)
        self.assertIn("已核详情 3 条", text)
        self.assertIn("11、12、13", text)
        self.assertNotIn("尚缺", text)

    def test_query_reply_lists_missing_details(self):
        from types import SimpleNamespace

        from orchestrator_integration.readonly_list_continue import (
            format_readonly_query_reply,
        )

        task = SimpleNamespace(
            facts={
                "task_goal": parse_task_goal(
                    "全面真实只读验收：查模块、查模块2用例列表、读取前三条用例详情；不要跑用例"
                ).to_dict(),
                "query_context": {"module_id": 2},
                "discovery_evidence": {
                    "list_case_ids": [11, 12, 13, 14],
                    "list_case_count_platform": 4,
                    "detail_reads": [11],
                    "detail_records": {"11": {"case_id": 11, "complete": True}},
                },
            }
        )
        text = format_readonly_query_reply(task)
        self.assertIn("已核详情 1 条", text)
        self.assertIn("详情尚缺 2 条", text)
        self.assertIn("12", text)
        self.assertIn("13", text)


class ReleaseLeaseImportGuard(SimpleTestCase):
    def test_release_lease_symbol_exists(self):
        self.assertTrue(callable(release_lease))
