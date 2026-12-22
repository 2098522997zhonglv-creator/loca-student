"""第 4 项：用户只说一次，意图识别与计划构建共用一份结构化任务目标。"""

from __future__ import annotations

from django.test import SimpleTestCase

from orchestrator_integration.execute_flow_guard import (
    plan_query_targets,
    required_detail_count_from_goal,
    resolve_single_step_checkpoint,
)
from orchestrator_integration.intent_router import (
    classify_user_intent,
    decide_kb_access_policy,
    is_testcase_execute_intent,
    looks_like_testcase_execute_keywords,
)
from orchestrator_integration.playbooks import resolve_playbook
from orchestrator_integration.skill_zones import (
    ZONE_BROWSER,
    ZONE_EXECUTE,
    ZONE_KB_QA,
    ZONE_PLATFORM,
    ZONE_TICKET_KB,
    resolve_skill_zone,
)
from orchestrator_integration.stage_plan import infer_auth_scope
from orchestrator_integration.goal_artifacts import is_product_frontend_lookup_goal
from orchestrator_integration.task_goal import (
    parse_task_goal,
    persist_task_goal_into_facts,
    resolve_task_goal,
    select_shared_task_goal,
)
from orchestrator_integration.turn_context import is_turn_control_reply
from orchestrator_integration.task_orchestrator.plan import (
    build_task_plan,
    classify_readonly_query_scope,
)


class SharedTaskGoalParseTests(SimpleTestCase):
    def test_qa_inputs_stay_on_knowledge_path(self):
        for msg in (
            "素材库的文件排序方式是什么",
            "查看需求 V2.13 内容",
            "查看需求 V2.3.2 内容，有哪些主要改动，请列出两项",
            "只查钉钉文档，执行用例的流程是什么",
        ):
            with self.subTest(msg=msg):
                goal = parse_task_goal(msg)
                self.assertEqual(goal.path, "qa", goal)
                decision = classify_user_intent(msg, task_goal=goal)
                self.assertTrue(decision.pure_kb_qa, decision)
                self.assertFalse(is_testcase_execute_intent(msg, decision), msg)
                kb = decide_kb_access_policy(msg, decision)
                zone = resolve_skill_zone(msg, decision, kb)
                self.assertEqual(zone.zone_id, ZONE_KB_QA, zone)
                self.assertFalse(zone.allow_execute)
                plan = build_task_plan(
                    msg, decision, auth_scope=infer_auth_scope(msg), task_goal=goal
                )
                self.assertEqual([n.node_id for n in plan.nodes], ["single"])
                self.assertNotIn("run_or_browser", [n.node_id for n in plan.nodes])
                self.assertEqual((plan.task_goal or {}).get("path"), "qa")

    def test_explain_only_and_do_not_execute_take_priority(self):
        for msg in ("只解释，不要执行", "不要执行模块 27 的全部用例"):
            with self.subTest(msg=msg):
                goal = parse_task_goal(msg)
                self.assertTrue(goal.explain_only or goal.do_not_execute, goal)
                self.assertNotEqual(goal.path, "execute")
                self.assertFalse(looks_like_testcase_execute_keywords(msg), msg)
                plan = build_task_plan(
                    msg,
                    classify_user_intent(msg, task_goal=goal),
                    auth_scope=infer_auth_scope(msg),
                    task_goal=goal,
                )
                ids = [n.node_id for n in plan.nodes]
                self.assertNotIn("run_or_browser", ids)
                self.assertNotIn("query_cases", ids)

    def test_execute_module_all_cases_builds_run_plan(self):
        msg = "执行模块 27 的全部用例"
        goal = parse_task_goal(msg)
        self.assertEqual(goal.path, "execute")
        self.assertEqual(goal.module_id, 27)
        self.assertTrue(goal.execute_all)
        self.assertEqual(classify_readonly_query_scope(msg), "none")
        decision = classify_user_intent(msg, task_goal=goal)
        self.assertTrue(is_testcase_execute_intent(msg, decision))
        kb = decide_kb_access_policy(msg, decision)
        zone = resolve_skill_zone(msg, decision, kb)
        self.assertEqual(zone.zone_id, ZONE_EXECUTE)
        plan = build_task_plan(
            msg, decision, auth_scope=infer_auth_scope(msg), task_goal=goal
        )
        ids = [n.node_id for n in plan.nodes]
        self.assertEqual(ids, ["query_cases", "run_or_browser", "assert_and_deliver"])
        self.assertEqual((plan.task_goal or {}).get("filters", {}).get("module_id"), 27)
        self.assertEqual(plan.plan_kind, "testcase_execute")

    def test_list_twenty_read_three_details_keeps_separate_counts(self):
        msg = "列前 20 条，读前 3 条详情"
        goal = parse_task_goal(msg)
        self.assertEqual(goal.path, "readonly")
        self.assertEqual(goal.list_count, 20)
        self.assertEqual(goal.detail_count, 3)
        self.assertEqual(goal.counts.get("list"), 20)
        self.assertEqual(goal.counts.get("detail"), 3)
        self.assertEqual(required_detail_count_from_goal(msg), 3)
        self.assertEqual(classify_readonly_query_scope(msg), "list_detail")
        decision = classify_user_intent(msg, task_goal=goal)
        self.assertFalse(is_testcase_execute_intent(msg, decision))
        plan = build_task_plan(
            msg, decision, auth_scope=infer_auth_scope(msg), task_goal=goal
        )
        self.assertEqual(
            [n.node_id for n in plan.nodes],
            ["query_case_list", "query_case_detail"],
        )
        self.assertEqual((plan.task_goal or {}).get("list_count"), 20)
        self.assertEqual((plan.task_goal or {}).get("detail_count"), 3)
        actions = {
            a["action"]: a for a in (plan.task_goal or {}).get("actions") or []
        }
        self.assertEqual(actions["list"]["count"], 20)
        self.assertEqual(actions["read_detail"]["count"], 3)

    def test_intent_and_plan_share_one_parsed_goal(self):
        msg = "执行模块 27 的全部用例"
        goal = parse_task_goal(msg)
        again = parse_task_goal(msg)
        self.assertIs(goal, again)
        decision = classify_user_intent(msg, task_goal=goal)
        plan = build_task_plan(msg, decision, task_goal=goal)
        self.assertEqual(plan.task_goal.get("raw"), goal.raw)
        self.assertEqual(plan.task_goal.get("path"), goal.path)
        self.assertEqual(
            [a["action"] for a in plan.task_goal.get("actions") or []],
            [a.action for a in goal.actions],
        )

    def test_module_number_only_limits_query_scope(self):
        msg = "查询模块2的用例列表"
        goal = parse_task_goal(msg)
        self.assertEqual(goal.path, "readonly")
        self.assertEqual(goal.module_id, 2)
        self.assertEqual(classify_readonly_query_scope(msg), "list")
        plan = build_task_plan(
            msg,
            classify_user_intent(msg, task_goal=goal),
            auth_scope=infer_auth_scope(msg),
            task_goal=goal,
        )
        self.assertEqual([n.node_id for n in plan.nodes], ["query_case_list"])

    def test_existing_readonly_and_execute_phrases_kept(self):
        three = "全面真实只读验收：查模块、查模块2用例列表、读取首条用例详情；不要跑用例"
        self.assertEqual(classify_readonly_query_scope(three), "three_step")
        plan = build_task_plan(
            three,
            classify_user_intent(three),
            auth_scope=infer_auth_scope(three),
        )
        self.assertEqual(
            [n.node_id for n in plan.nodes],
            ["query_modules", "query_case_list", "query_case_detail"],
        )
        long_exec = (
            '执行项目1中“定制器-矢量蒙版支持在画布上调整位置”（模块27）的全部用例'
        )
        self.assertTrue(looks_like_testcase_execute_keywords(long_exec))
        exec_plan = build_task_plan(long_exec, classify_user_intent(long_exec))
        self.assertIn("query_cases", [n.node_id for n in exec_plan.nodes])
        self.assertIn("run_or_browser", [n.node_id for n in exec_plan.nodes])
        self.assertEqual(required_detail_count_from_goal("核对前三条详情"), 3)


class PersistedTaskGoalDownstreamTests(SimpleTestCase):
    def test_intent_reads_shared_goal_before_keywords(self):
        stored = parse_task_goal("只查钉钉文档，执行用例的流程是什么")
        self.assertEqual(stored.path, "qa")
        decision = classify_user_intent(
            "执行模块 27 的全部用例",
            task_goal=stored,
        )
        self.assertTrue(decision.pure_kb_qa, decision)
        self.assertFalse(
            is_testcase_execute_intent(
                "执行模块 27 的全部用例", decision, task_goal=stored
            )
        )

    def test_plan_and_auth_keep_stored_readonly_goal(self):
        stored = parse_task_goal("查询模块2的用例列表")
        plan = build_task_plan(
            "执行模块 27 的全部用例",
            classify_user_intent("查询模块2的用例列表", task_goal=stored),
            auth_scope=infer_auth_scope(
                "执行模块 27 的全部用例", task_goal=stored
            ),
            task_goal=stored,
        )
        self.assertEqual([n.node_id for n in plan.nodes], ["query_case_list"])
        self.assertEqual((plan.task_goal or {}).get("path"), "readonly")
        self.assertTrue(
            infer_auth_scope("执行模块 27 的全部用例", task_goal=stored).get(
                "readonly_verify"
            )
        )

    def test_execution_and_acceptance_read_persisted_goal(self):
        stored = parse_task_goal("核验 4 条详情")
        facts = persist_task_goal_into_facts(
            {
                "goal": "列前 20 条",
                "task_plan": {"nodes": [{"node_id": "query_case_detail"}]},
            },
            stored,
        )
        targets = plan_query_targets(facts)
        self.assertEqual(targets["required_detail_count"], 4)
        self.assertEqual(targets["readonly_scope"], stored.readonly_scope)
        self.assertEqual(resolve_single_step_checkpoint(facts), "query_case_detail")
        self.assertEqual(
            resolve_task_goal("列前 20 条", facts=facts).detail_count, 4
        )

    def test_continue_reuses_stored_goal_instead_of_reparsing_text(self):
        stored = parse_task_goal("列前 20 条，读前 3 条详情")
        facts = persist_task_goal_into_facts({"goal": "继续"}, stored)
        self.assertEqual(plan_query_targets(facts)["list_count"], 20)
        self.assertEqual(plan_query_targets(facts)["required_detail_count"], 3)
        self.assertEqual(
            classify_readonly_query_scope(facts=facts),
            stored.readonly_scope,
        )

    def test_lookup_acceptance_reads_persisted_goal(self):
        stored = parse_task_goal(
            "根据商品 URL key=summer-ring-01 和分支，找到该商品的前台地址"
        )
        self.assertTrue(stored.lookup_storefront)
        self.assertEqual(stored.url_key, "summer-ring-01")
        facts = persist_task_goal_into_facts(
            {"goal": "执行模块 27 的全部用例"},
            stored,
        )
        self.assertTrue(is_product_frontend_lookup_goal("", facts))
        self.assertTrue(
            is_product_frontend_lookup_goal("执行模块 27 的全部用例", facts)
        )

    def test_api_prepare_plan_reads_persisted_goal(self):
        stored = parse_task_goal("执行接口用例并准备数据")
        self.assertTrue(stored.api_execute)
        self.assertTrue(stored.need_prepare)
        plan = build_task_plan(
            "查询模块2的用例列表",
            classify_user_intent("查询模块2的用例列表", task_goal=stored),
            task_goal=stored,
        )
        ids = [n.node_id for n in plan.nodes]
        self.assertIn("query_cases", ids)
        self.assertIn("prepare_data", ids)
        self.assertNotEqual(ids, ["query_case_list"])

    def test_auth_cart_order_pay_reads_persisted_goal(self):
        stored = parse_task_goal("只加购，不要支付，不要下单")
        self.assertIn("add_to_cart", stored.allow_actions)
        self.assertIn("pay", stored.deny_actions)
        self.assertIn("submit_order", stored.deny_actions)
        scope = infer_auth_scope("提交订单并支付", task_goal=stored)
        self.assertIn("add_to_cart", scope["allow_actions"])
        self.assertNotIn("pay", scope["allow_actions"])
        self.assertNotIn("submit_order", scope["allow_actions"])
        self.assertIn("pay", scope["deny_actions"])
        self.assertIn("submit_order", scope["deny_actions"])

    def test_continue_and_confirm_reuse_stored_goal(self):
        stored = parse_task_goal("列前 20 条，读前 3 条详情")
        facts = persist_task_goal_into_facts({"goal": stored.raw}, stored)
        self.assertTrue(is_turn_control_reply("继续"))
        self.assertTrue(is_turn_control_reply("确认写入"))
        reused, is_new = select_shared_task_goal(
            "继续",
            prior_facts=facts,
            turn_relation="continue",
            preserve_exec=True,
            control_reply=True,
        )
        self.assertFalse(is_new)
        self.assertEqual(reused.list_count, 20)
        self.assertEqual(reused.detail_count, 3)
        confirmed, confirm_new = select_shared_task_goal(
            "确认写入",
            prior_facts=facts,
            turn_relation="supplement",
            preserve_exec=True,
            control_reply=True,
        )
        self.assertFalse(confirm_new)
        self.assertEqual(confirmed.detail_count, 3)

    def test_new_requirement_reparses_once_and_updates_goal(self):
        stored = parse_task_goal("查询模块2的用例列表")
        facts = persist_task_goal_into_facts({"goal": stored.raw}, stored)
        updated, is_new = select_shared_task_goal(
            "执行模块 27 的全部用例",
            prior_facts=facts,
            turn_relation="new_question",
        )
        self.assertTrue(is_new)
        self.assertEqual(updated.path, "execute")
        self.assertEqual(updated.module_id, 27)

    def test_prior_module_lock_reads_persisted_goal(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from orchestrator_integration import target_module_resolution as tmr
        from orchestrator_integration.task_goal import persist_task_goal_into_facts

        stored = parse_task_goal("查询模块35的用例列表")
        prior = SimpleNamespace(
            public_task_id="t-prior",
            project_id=1,
            goal="执行模块 2 的全部用例",
            facts=persist_task_goal_into_facts({}, stored),
        )
        mod = SimpleNamespace(pk=35, name="m35", project_id=1)
        with patch.object(tmr, "_recent_session_tasks", return_value=[prior]), patch.object(
            tmr, "_lookup_module_by_id", side_effect=lambda mid, p: mod if mid == 35 else None
        ):
            res = tmr.resolve_target_module(
                "执行该模块用例", session=object(), project_id=1
            )
        self.assertEqual(res["module_id"], 35)

    def test_zone_routing_keeps_stored_goal_against_keywords(self):
        cases = (
            (
                parse_task_goal("只查钉钉文档，执行用例的流程是什么"),
                "打开浏览器加购下单 https://callie-us-test.example.callie.cc",
                ZONE_KB_QA,
            ),
            (
                parse_task_goal(
                    "打开 https://callie-us-test.example.callie.cc 加购，不要支付"
                ),
                "查询模块2的用例列表",
                ZONE_BROWSER,
            ),
            (
                parse_task_goal("查询模块2的用例列表"),
                "用 playwright 打开站点截图并加购",
                ZONE_PLATFORM,
            ),
            (
                parse_task_goal("把上面用例保存入库"),
                "读取 https://example.com/docs 的内容",
                ZONE_PLATFORM,
            ),
            (
                parse_task_goal(
                    "https://www.teambition.com/task/6ad57ab55690775793262052查看下这个钉钉工单"
                ),
                "读取 https://example.com/docs 的内容",
                ZONE_TICKET_KB,
            ),
        )
        for stored, conflict, zone_id in cases:
            with self.subTest(path=stored.path, conflict=conflict):
                decision = classify_user_intent(conflict, task_goal=stored)
                kb = decide_kb_access_policy(
                    conflict, decision, task_goal=stored
                )
                zone = resolve_skill_zone(
                    conflict, decision, kb, task_goal=stored
                )
                self.assertEqual(zone.zone_id, zone_id, (stored.path, zone, decision))
                playbook = resolve_playbook(
                    conflict, zone, decision, kb, task_goal=stored
                )
                if zone_id == ZONE_BROWSER:
                    self.assertEqual(playbook.playbook_id, "browser_act")
                if zone_id == ZONE_TICKET_KB:
                    self.assertEqual(playbook.playbook_id, "ticket_kb_upsert")
                if zone_id == ZONE_KB_QA:
                    self.assertTrue(decision.pure_kb_qa, decision)

    def test_old_task_continue_falls_back_to_facts_goal(self):
        goal, is_new = select_shared_task_goal(
            "继续",
            prior_facts={"goal": "打开 https://callie-us-test.example.callie.cc 加购，不要支付"},
            prior_goal_text="打开 https://callie-us-test.example.callie.cc 加购，不要支付",
            turn_relation="continue",
            preserve_exec=True,
            control_reply=True,
        )
        self.assertFalse(is_new)
        self.assertEqual(goal.path, "browser")
        decision = classify_user_intent("继续", task_goal=goal)
        kb = decide_kb_access_policy("继续", decision, task_goal=goal)
        zone = resolve_skill_zone("继续", decision, kb, task_goal=goal)
        self.assertEqual(zone.zone_id, ZONE_BROWSER)
