"""需求正文问答不能被平台实体查询抢走工具路由。"""
from django.test import SimpleTestCase

from orchestrator_integration.intent_router import (
    INTENT_PLATFORM,
    apply_intent_routing,
    classify_user_intent,
    decide_kb_access_policy,
)
from orchestrator_integration.playbooks import resolve_playbook
from orchestrator_integration.skill_zones import ZONE_KB_QA, resolve_skill_zone
from orchestrator_integration.stage_plan import (
    build_stage_plan,
    infer_auth_scope,
    stage_mount_policy,
)
from orchestrator_integration.task_goal import parse_task_goal
from orchestrator_integration.task_orchestrator.plan import build_task_plan


class _Tool:
    def __init__(self, name):
        self.name = name


class RequirementContentRoutingTests(SimpleTestCase):
    def test_requirement_content_keeps_knowledge_path(self):
        for message in (
            "查看需求V2.13内容",
            "查看需求 V2.13",
            "查看v2.13需求说明",
            "看看需求文档写了什么",
            "查询需求里的业务规则",
        ):
            with self.subTest(message=message):
                decision = classify_user_intent(message)
                self.assertTrue(decision.pure_kb_qa, decision)
                policy = decide_kb_access_policy(message, decision)
                self.assertTrue(policy.allow_knowledge_search)
                zone = resolve_skill_zone(message, decision, policy)
                self.assertEqual(zone.zone_id, ZONE_KB_QA)
                self.assertFalse(zone.allow_execute)
                self.assertIsNone(resolve_playbook(message, zone, decision, policy))
                stages = build_stage_plan(message, decision)
                mount = stage_mount_policy(stages, stages[0].stage_id)
                # 若阶段未限制工具，就由知识库问答策略决定挂载。
                self.assertTrue(
                    not mount.get("restrict")
                    or "knowledge_search" in mount.get("builtin_tools", [])
                )
                _, tools, _, _ = apply_intent_routing(
                    message,
                    [_Tool("knowledge_search"), _Tool("execute_skill_script"),
                     _Tool("read_skill_content")],
                    kb_active=True,
                )
                names = {tool.name for tool in tools}
                self.assertIn("knowledge_search", names)
                self.assertNotIn("execute_skill_script", names)

    def test_document_changes_keep_kb_path_when_listing_items(self):
        for message in (
            "查看需求 V2.3.2 内容",
            "查看需求 V2.3.2 内容，有哪些主要改动，请列出两项",
            "查看需求 V2.3.2 内容，有哪些主要改动",
        ):
            with self.subTest(message=message):
                goal = parse_task_goal(message)
                self.assertEqual(goal.path, "qa", goal)
                self.assertTrue(goal.retrieve_docs, goal)
                self.assertIn("requirement_doc", goal.objects)
                self.assertNotIn("testcase", goal.objects)
                self.assertEqual(goal.readonly_scope, "none")
                self.assertFalse(goal.platform_record, goal)
                decision = classify_user_intent(message, task_goal=goal)
                self.assertTrue(decision.pure_kb_qa, decision)
                policy = decide_kb_access_policy(message, decision, task_goal=goal)
                zone = resolve_skill_zone(message, decision, policy)
                self.assertEqual(zone.zone_id, ZONE_KB_QA, zone)
                plan = build_task_plan(
                    message,
                    decision,
                    auth_scope=infer_auth_scope(message),
                    task_goal=goal,
                )
                self.assertEqual([n.node_id for n in plan.nodes], ["single"])
                self.assertNotIn("query_case_list", [n.node_id for n in plan.nodes])
                if "列出两项" in message:
                    self.assertEqual(goal.counts.get("answer_items"), 2)
                    self.assertEqual(goal.actions[0].count, 2)

    def test_platform_records_and_mixed_actions_still_use_platform(self):
        for message in (
            "查看需求列表",
            "查询项目2有哪些需求",
            "查看需求ID为13的详情",
            "查看V2.13需求对应的用例",
            "执行需求V2.13的测试用例",
            "查看项目2的需求附件文件",
            "查看需求V2.13内容并创建用例",
        ):
            with self.subTest(message=message):
                decision = classify_user_intent(message)
                self.assertFalse(decision.pure_kb_qa, decision)
                self.assertTrue(
                    INTENT_PLATFORM in decision.intents or "write" in decision.intents
                )
