"""第一阶段：终态不可变、指定 ID 范围、排序参数与 shell 元字符。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from langgraph_integration.models import ChatSession
from orchestrator_integration.action_receipt import apply_action_receipts
from orchestrator_integration.agent_runtime import apply_acceptance, task_snapshot
from orchestrator_integration.execute_flow_guard import business_checkpoint_ids_from_facts
from orchestrator_integration.intent_router import classify_user_intent
from orchestrator_integration.models import AgentTask, TaskEvent
from orchestrator_integration.query_contract import apply_goal_query_contract
from orchestrator_integration.skill_command_guard import prepare_skill_command
from orchestrator_integration.task_goal import parse_task_goal, persist_task_goal_into_facts
from orchestrator_integration.task_orchestrator.plan import build_task_plan
from projects.models import Project

DETAIL_EXCLUSION = (
    "只读查询用例 620 的详情，列出步骤和预期结果；"
    "不要查询模块或用例列表，不要执行用例，不要写入"
)


def _load_tools():
    path = (
        Path(__file__).resolve().parents[2]
        / "bundled_skills"
        / "loca_stude_skills"
        / "loca_stude_tools.py"
    )
    spec = importlib.util.spec_from_file_location("loca_stude_tools_phase1", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SpecifiedDetailScopeTests(SimpleTestCase):
    def test_exclusion_phrase_stays_detail_only(self):
        goal = parse_task_goal(DETAIL_EXCLUSION)
        self.assertEqual(goal.path, "readonly")
        self.assertEqual(goal.readonly_scope, "detail")
        self.assertEqual([a.action for a in goal.actions], ["read_detail"])
        self.assertEqual((goal.filters or {}).get("case_ids"), [620])
        plan = build_task_plan(
            DETAIL_EXCLUSION,
            classify_user_intent(DETAIL_EXCLUSION, task_goal=goal),
            task_goal=goal,
        )
        self.assertEqual([n.node_id for n in plan.nodes], ["query_case_detail"])

        facts = persist_task_goal_into_facts(
            {
                "goal": DETAIL_EXCLUSION,
                "task_plan": {
                    "nodes": [
                        {"node_id": "query_modules"},
                        {"node_id": "query_case_list"},
                        {"node_id": "query_case_detail"},
                    ]
                },
            },
            goal,
        )
        contract = facts.get("scope_contract") or {}
        self.assertEqual(contract.get("required_checkpoints"), ["query_case_detail"])
        self.assertIn("query_case_list", contract.get("excluded_actions") or [])
        self.assertEqual(
            business_checkpoint_ids_from_facts(facts),
            ["query_case_detail"],
        )

    def test_plain_named_detail_still_detail_only(self):
        goal = parse_task_goal("只读查询用例 620 的详情，列出步骤和预期结果")
        self.assertEqual(goal.readonly_scope, "detail")


class OrderingAndShellGuardTests(SimpleTestCase):
    def test_ordering_dash_id_parses(self):
        tools = _load_tools()
        self.assertEqual(
            tools._normalize_ordering_argv(["--ordering", "-id", "--limit", "3"]),
            ["--ordering=-id", "--limit", "3"],
        )
        self.assertEqual(
            tools._normalize_ordering_argv(["--ordering=-id"]),
            ["--ordering=-id"],
        )

    def test_desc_contract_uses_equals_form(self):
        goal = parse_task_goal("按ID降序列出模块2前3条用例")
        cmd = apply_goal_query_contract(
            "python loca_stude_tools.py --action get_testcases --module_id 2",
            {"task_goal": goal.to_dict()},
        )
        self.assertIn("--ordering=-id", cmd)
        self.assertNotIn("--ordering -id", cmd)

    def test_shell_metachar_rejected_and_ordering_rewritten(self):
        rejected = prepare_skill_command(
            "loca-stude",
            "python loca_stude_tools.py --action get_testcases --module_id 2 & rem x",
        )
        self.assertFalse(rejected.get("ok"))
        self.assertEqual(rejected.get("error_kind"), "shell_metachar_forbidden")
        rewritten = prepare_skill_command(
            "loca-stude",
            "python loca_stude_tools.py --action get_testcases --module_id 2 --ordering -id",
        )
        self.assertTrue(rewritten.get("ok"))
        self.assertIn("--ordering=-id", rewritten.get("command") or "")


class TerminalImmutabilityTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="phase1", password="x")
        self.project = Project.objects.create(name="phase1", creator=self.user)
        self.session = ChatSession.objects.create(
            user=self.user,
            project=self.project,
            session_id="sess-phase1",
            title="phase1",
        )
        self.task = AgentTask.objects.create(
            session=self.session,
            user=self.user,
            project=self.project,
            public_task_id="phase1term",
            goal="只读查询",
            status="running",
            facts={},
        )

    def _block(self, text="阻塞终答：缺少检查点证据"):
        apply_acceptance(
            self.task,
            {"ok": False, "final_report": text, "reasons": ["缺证据"]},
        )
        self.task.refresh_from_db()

    def test_blocked_late_receipt_only_audits(self):
        self._block()
        before_version = int((self.task.facts or {}).get("delivery_version") or 0)
        before_final = self.task.final_response
        late = apply_action_receipts(
            self.task,
            [
                {
                    "status": "success",
                    "idempotency_key": "late-1",
                    "operation_id": "op-late",
                    "summary": "已确认写入",
                }
            ],
            finalize=False,
            source="auto_resume",
        )
        self.task.refresh_from_db()
        self.assertFalse(late.get("ok"))
        self.assertEqual(late.get("error_code"), "already_terminal")
        self.assertEqual(self.task.status, "blocked")
        self.assertEqual(self.task.final_response, before_final)
        self.assertEqual(
            (self.task.facts or {}).get("last_final_report"),
            before_final,
        )
        self.assertEqual(
            int((self.task.facts or {}).get("delivery_version") or 0),
            before_version,
        )
        self.assertTrue((self.task.facts or {}).get("late_receipts"))
        snap = task_snapshot(self.task)
        self.assertEqual(snap.get("final_response"), before_final)
        self.assertNotIn("已确认写入", snap.get("final_response") or "")

    def test_failed_late_receipt_only_audits(self):
        self.task.status = "failed"
        self.task.final_response = "失败终答"
        self.task.facts = {
            "last_final_report": "失败终答",
            "delivery_version": 2,
            "terminal_delivery": {
                "status": "failed",
                "final_response": "失败终答",
                "delivery_version": 2,
            },
        }
        self.task.save(update_fields=["status", "final_response", "facts"])
        late = apply_action_receipts(
            self.task,
            [{"status": "success", "idempotency_key": "late-fail", "summary": "成功"}],
            finalize=True,
            source="auto_resume",
        )
        self.task.refresh_from_db()
        self.assertFalse(late.get("ok"))
        self.assertEqual(self.task.status, "failed")
        self.assertEqual(self.task.final_response, "失败终答")
        self.assertEqual((self.task.facts or {}).get("delivery_version"), 2)

    def test_blocked_snapshot_ignores_rewritten_last_report(self):
        self._block("卡片和对话的阻塞终答")
        facts = dict(self.task.facts or {})
        facts["last_final_report"] = "已确认写入，全部动作均有成功回执"
        AgentTask.objects.filter(pk=self.task.pk).update(facts=facts)
        self.task.refresh_from_db()
        snap = task_snapshot(self.task)
        self.assertEqual(snap.get("status"), "blocked")
        self.assertEqual(snap.get("final_response"), "卡片和对话的阻塞终答")
        event = (
            TaskEvent.objects.filter(task=self.task, event_type="task_blocked")
            .order_by("-sequence")
            .first()
        )
        self.assertIsNotNone(event)
        self.assertEqual(
            (event.payload or {}).get("final_response"),
            "卡片和对话的阻塞终答",
        )
        self.assertEqual(
            TaskEvent.objects.filter(task=self.task, event_type="task_blocked").count(),
            1,
        )
