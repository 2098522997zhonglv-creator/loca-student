"""本地验收复核：原先线上失败的范围、排序、终态与其余平台 Skill argv。"""

from __future__ import annotations

import json
import sys

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from rest_framework_simplejwt.tokens import RefreshToken

from langgraph_integration.models import ChatSession
from orchestrator_integration.action_receipt import apply_action_receipts
from orchestrator_integration.agent_loop_view import AgentTaskSnapshotAPIView
from orchestrator_integration.agent_runtime import apply_acceptance, task_snapshot
from orchestrator_integration.execute_flow_guard import business_checkpoint_ids_from_facts
from orchestrator_integration.intent_router import classify_user_intent
from orchestrator_integration.models import AgentTask, TaskEvent
from orchestrator_integration.query_contract import apply_goal_query_contract
from orchestrator_integration.skill_command_guard import (
    compile_structured_skill_command,
    parse_platform_argv,
    prepare_skill_command,
)
from orchestrator_integration.task_goal import parse_task_goal, persist_task_goal_into_facts
from orchestrator_integration.task_orchestrator.plan import build_task_plan
from projects.models import Project, ProjectMember

DETAIL_EXCLUSION = (
    "只读查询用例 620 的详情，列出步骤和预期结果；"
    "不要查询模块或用例列表，不要执行用例，不要写入"
)
DESC_GOAL = "按ID降序列出模块2前3条用例"
BLOCK_TEXT = "阻塞终答：缺少检查点证据"


def _token(user) -> str:
    return str(RefreshToken.for_user(user).access_token)


def _snapshot_get(*, token: str, **params):
    factory = RequestFactory()
    req = factory.get(
        "/api/orchestrator/agent-loop/task/",
        params,
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    return async_to_sync(AgentTaskSnapshotAPIView.as_view())(req)


class RemainingPlatformArgvTests(SimpleTestCase):
    def test_requirement_review_compiles_and_parses(self):
        compiled = compile_structured_skill_command(
            "requirement-review",
            "list_documents",
            {"project_id": 1, "all": True, "search": "素材库"},
        )
        self.assertTrue(compiled.get("ok"), compiled)
        argv = compiled.get("argv") or []
        self.assertEqual(argv[0], sys.executable)
        self.assertEqual(argv[1], "requirement_tools.py")
        self.assertIn("--action", argv)
        self.assertIn("list_documents", argv)
        self.assertIn("--all", argv)
        self.assertIn("素材库", argv)
        self.assertFalse(compiled.get("shell"))

    def test_prototype_workorder_weknora_run_without_shell(self):
        cases = (
            (
                "prototype-vision",
                "python prototype_vision_tools.py --action list_knowledge_bases --project_id 1",
                "prototype_vision_tools.py",
            ),
            (
                "workorder-knowledge",
                "python workorder_knowledge_tools.py --action list_knowledge_bases --project_id 1",
                "workorder_knowledge_tools.py",
            ),
            (
                "weknora-kb",
                "python weknora_kb.py --action search_knowledge --query 接口",
                "weknora_kb.py",
            ),
        )
        for skill, command, script in cases:
            out = parse_platform_argv(skill, command)
            self.assertTrue(out.get("ok"), out)
            self.assertFalse(out.get("shell"), skill)
            self.assertEqual((out.get("argv") or [None, None])[1], script)

    def test_platform_parser_leaves_url_reader_and_playwright_alone(self):
        url_out = parse_platform_argv(
            "url-reader",
            'python scripts/read_url.py "https://example.com/page"',
        )
        self.assertTrue(url_out.get("ok"), url_out)
        self.assertIsNone(url_out.get("argv"))
        self.assertTrue(url_out.get("shell"))
        pw_out = parse_platform_argv(
            "playwright-skill",
            "node run.js goto https://example.com",
        )
        self.assertTrue(pw_out.get("ok"), pw_out)
        self.assertIsNone(pw_out.get("argv"))
        self.assertTrue(pw_out.get("shell"))

    def test_requirement_shell_metachar_rejected(self):
        out = prepare_skill_command(
            "requirement-review",
            "python requirement_tools.py --action list_documents --project_id 1 & rem x",
        )
        self.assertFalse(out.get("ok"))
        self.assertEqual(out.get("error_kind"), "shell_metachar_forbidden")


class AcceptanceFailureRecheckTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="phase6-owner", password="pass-owner"
        )
        self.project = Project.objects.create(name="phase6", creator=self.user)
        ProjectMember.objects.create(project=self.project, user=self.user, role="owner")
        self.session = ChatSession.objects.create(
            user=self.user,
            project=self.project,
            session_id="sess-phase6-recheck",
            title="phase6",
        )
        self.task = AgentTask.objects.create(
            session=self.session,
            user=self.user,
            project=self.project,
            public_task_id="phase6recheck1",
            goal=DETAIL_EXCLUSION,
            status="running",
            facts={},
        )

    def test_specified_detail_620_excludes_list(self):
        goal = parse_task_goal(DETAIL_EXCLUSION)
        self.assertEqual(goal.readonly_scope, "detail")
        self.assertEqual((goal.filters or {}).get("case_ids"), [620])
        plan = build_task_plan(
            DETAIL_EXCLUSION,
            classify_user_intent(DETAIL_EXCLUSION, task_goal=goal),
            task_goal=goal,
        )
        self.assertEqual([n.node_id for n in plan.nodes], ["query_case_detail"])
        facts = persist_task_goal_into_facts({"goal": DETAIL_EXCLUSION}, goal)
        contract = facts.get("scope_contract") or {}
        self.assertEqual(contract.get("required_checkpoints"), ["query_case_detail"])
        self.assertIn("query_case_list", contract.get("excluded_actions") or [])
        self.assertEqual(business_checkpoint_ids_from_facts(facts), ["query_case_detail"])

    def test_desc_ordering_rewrites_then_executes_as_argv(self):
        goal = parse_task_goal(DESC_GOAL)
        rewritten = apply_goal_query_contract(
            "python loca_stude_tools.py --action get_testcases --module_id 2",
            {"task_goal": goal.to_dict()},
        )
        self.assertIn("--ordering=-id", rewritten)
        self.assertNotIn("--ordering -id", rewritten)
        parsed = parse_platform_argv("loca-stude", rewritten)
        self.assertTrue(parsed.get("ok"), parsed)
        self.assertFalse(parsed.get("shell"))
        argv = parsed.get("argv") or []
        self.assertEqual(argv[0], sys.executable)
        self.assertIn("--ordering=-id", argv)
        self.assertNotIn("-id", argv)
        compiled = compile_structured_skill_command(
            "loca-stude",
            "get_testcases",
            {"module_id": 2, "ordering": "-id", "limit": 3},
        )
        self.assertTrue(compiled.get("ok"), compiled)
        self.assertFalse(compiled.get("shell"))
        self.assertIn("--ordering=-id", compiled.get("argv") or [])

    def test_blocked_late_receipt_keeps_http_snapshot(self):
        apply_acceptance(
            self.task,
            {"ok": False, "final_report": BLOCK_TEXT, "reasons": ["缺证据"]},
        )
        self.task.refresh_from_db()
        before_version = int((self.task.facts or {}).get("delivery_version") or 0)
        late = apply_action_receipts(
            self.task,
            [
                {
                    "status": "success",
                    "idempotency_key": "late-phase6",
                    "operation_id": "op-late-phase6",
                    "summary": "已确认写入，全部动作均有成功回执",
                }
            ],
            finalize=True,
            source="auto_resume",
        )
        self.task.refresh_from_db()
        self.assertFalse(late.get("ok"))
        self.assertEqual(late.get("error_code"), "already_terminal")
        self.assertEqual(self.task.status, "blocked")
        self.assertEqual(self.task.final_response, BLOCK_TEXT)
        self.assertEqual(
            int((self.task.facts or {}).get("delivery_version") or 0),
            before_version,
        )

        snap = task_snapshot(self.task)
        self.assertEqual(snap.get("status"), "blocked")
        self.assertEqual(snap.get("final_response"), BLOCK_TEXT)
        self.assertEqual(snap.get("final_report"), BLOCK_TEXT)
        self.assertNotIn("已确认写入", snap.get("final_response") or "")
        event = (
            TaskEvent.objects.filter(task=self.task, event_type="task_blocked")
            .order_by("-sequence")
            .first()
        )
        self.assertIsNotNone(event)
        self.assertEqual((event.payload or {}).get("final_response"), BLOCK_TEXT)
        self.assertEqual(
            TaskEvent.objects.filter(task=self.task, event_type="task_blocked").count(),
            1,
        )

        resp = _snapshot_get(token=_token(self.user), task_id=self.task.public_task_id)
        self.assertEqual(resp.status_code, 200, resp.content)
        payload = json.loads(resp.content.decode("utf-8"))
        data = payload.get("data") or payload
        self.assertEqual(data.get("status"), "blocked")
        self.assertEqual(data.get("final_response"), BLOCK_TEXT)
        self.assertEqual(data.get("final_report"), BLOCK_TEXT)
        self.assertNotIn("已确认写入", data.get("final_response") or "")
