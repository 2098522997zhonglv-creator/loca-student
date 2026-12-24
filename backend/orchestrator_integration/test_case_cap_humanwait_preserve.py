"""单用例上限 / 人等待禁烧工具 / 未完成 ledger 防误开单。"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from orchestrator_integration.blocker_cta import resolve_blocker_cta
from orchestrator_integration.execution_loop_control import (
    PROBE_WITHOUT_CASE_COMPLETION_CAP,
    TOOLS_PER_CASE_CAP,
    classify_tool_call,
    is_human_wait_blocker,
    note_tool_outcome,
    reject_tools_over_case_cap,
    reject_tools_while_human_wait,
)
from orchestrator_integration.execute_step_ledger import (
    STEP_RUN_CASES,
    seed_execute_ledger,
    sync_execute_ledger_from_discovery,
)
from orchestrator_integration.turn_context import (
    TURN_CONTINUE,
    TURN_NEW,
    PriorTaskContext,
    classify_turn_relation,
    should_preserve_execution,
)


def _pending_facts():
    facts = {
        "playbook_id": "testcase_execute",
        "query_context": {"frozen_module_id": 14},
        "discovery_evidence": {
            "list_query_ok": True,
            "list_case_ids": [301, 302],
            "list_module_id": 14,
        },
        "discovery_cases_progress_cleared": True,
    }
    facts = seed_execute_ledger(facts, playbook_id="testcase_execute")
    facts = sync_execute_ledger_from_discovery(facts)
    facts["execute_ledger"]["current_step"] = STEP_RUN_CASES
    facts["execute_ledger"]["login_ready"] = True
    facts["captcha_wait"] = {}
    return sync_execute_ledger_from_discovery(facts)


class HumanWaitRejectTests(SimpleTestCase):
    def test_captcha_blocks_business_tools(self):
        facts = {
            "captcha_wait": {"page_url": "https://x/login", "resume_submitted": False},
            "unique_blocker": {"blocker_code": "waiting_user_captcha"},
        }
        self.assertTrue(is_human_wait_blocker(facts))
        rej = reject_tools_while_human_wait(
            facts,
            skill_name="playwright-skill",
            command="await page.goto('https://admin/list')",
        )
        self.assertIsNotNone(rej)
        self.assertEqual(rej["reason"], "human_wait_no_tools")

    def test_login_helper_still_allowed(self):
        facts = {
            "captcha_wait": {"resume_submitted": False},
            "unique_blocker": {"blocker_code": "waiting_user_captcha"},
        }
        ok = reject_tools_while_human_wait(
            facts,
            skill_name="playwright-skill",
            command="await helpers.loginAdminViaUC(page)",
        )
        self.assertIsNone(ok)


class CaseCapSimpleTests(SimpleTestCase):
    def test_probe_classified(self):
        self.assertEqual(
            classify_tool_call(
                skill_name="playwright-skill",
                command="await page.goto('https://admin.example/')",
            ),
            "probe",
        )

    def test_reject_over_cap(self):
        facts = _pending_facts()
        facts["tools_on_current_case"] = TOOLS_PER_CASE_CAP
        rej = reject_tools_over_case_cap(
            facts,
            skill_name="playwright-skill",
            command="// CASE_301\nawait page.click('button')",
        )
        self.assertIsNotNone(rej)
        self.assertEqual(rej["reason"], "tools_per_case_cap")

    def test_probe_cap_only_on_probe(self):
        facts = _pending_facts()
        facts["probe_without_case_completion"] = PROBE_WITHOUT_CASE_COMPLETION_CAP
        rej = reject_tools_over_case_cap(
            facts,
            skill_name="playwright-skill",
            command="await page.goto('https://admin.example/')",
        )
        self.assertIsNotNone(rej)
        self.assertEqual(rej["reason"], "probe_without_case_completion")
        ok = reject_tools_over_case_cap(
            facts,
            skill_name="ui-automation",
            command="python ui_automation_tools.py --action execute_testcase --testcase_id 301",
        )
        self.assertIsNone(ok)

    def test_cta_for_caps(self):
        cta = resolve_blocker_cta(blocker_code="tools_per_case_cap", facts=_pending_facts())
        self.assertEqual(cta.get("cta"), "execute_head")


class PreserveIncompleteLedgerTests(SimpleTestCase):
    def _prior(self, **kwargs):
        base = dict(
            task_pk=1,
            public_task_id="cap0001",
            goal="执行模块14全部用例",
            current_stage="fetch_conditions",
            status="blocked",
            stage_plan=[{"stage_id": "fetch_conditions"}],
            has_incomplete_execute_ledger=True,
        )
        base.update(kwargs)
        return PriorTaskContext(**base)

    def test_continue_preserves_incomplete_ledger(self):
        prior = self._prior()
        rel = classify_turn_relation("继续", prior, open_count=1)
        self.assertEqual(rel, TURN_CONTINUE)
        self.assertTrue(should_preserve_execution(prior, rel))

    def test_pure_qa_binds_incomplete_ledger(self):
        """任务进度/卡住类追问仍绑回执行；领域概念问答不得绑。"""
        prior = self._prior()
        rel = classify_turn_relation(
            "当前进度卡住了到底是什么意思", prior, open_count=1
        )
        self.assertEqual(rel, TURN_CONTINUE)
        self.assertTrue(should_preserve_execution(prior, rel))

    def test_domain_knowledge_qa_not_bound_to_exec(self):
        from orchestrator_integration.turn_context import is_domain_knowledge_qa

        prior = self._prior(
            current_stage="run_or_browser",
            stage_plan=[{"stage_id": "run_or_browser"}],
            goal="验证商品264370是否翻译与翻译标识联动",
        )
        for msg in ("是否翻译是什么意思", "翻译标识必填吗？", "166站点地址是什么"):
            with self.subTest(msg=msg):
                self.assertTrue(is_domain_knowledge_qa(msg), msg)
                rel = classify_turn_relation(msg, prior, open_count=1)
                self.assertEqual(rel, TURN_NEW, msg)
                self.assertFalse(should_preserve_execution(prior, rel), msg)

    def test_explicit_new_execute_still_new(self):
        prior = self._prior(
            current_stage="run_or_browser",
            stage_plan=[{"stage_id": "run_or_browser"}],
        )
        rel = classify_turn_relation("执行模块5的全部用例", prior, open_count=1)
        self.assertEqual(rel, TURN_NEW)
        self.assertFalse(should_preserve_execution(prior, rel))


class CaseCapDbTests(TestCase):
    def test_note_tool_outcome_hits_probe_cap(self):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        user = User.objects.create_user(username="cap_probe", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id="cap-probe-sess", title="cap"
        )
        facts = _pending_facts()
        facts["probe_without_case_completion"] = PROBE_WITHOUT_CASE_COMPLETION_CAP - 1
        facts["tools_on_current_case"] = 1
        task = AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id="capprobe01",
            goal="模块回归",
            status="running",
            current_stage="run_or_browser",
            stage_plan=[{"stage_id": "run_or_browser"}],
            auth_scope={"allow_actions": ["execute_testcase"]},
            facts=facts,
            budget={"max_tool_actions": 96, "used_tool_actions": 10},
        )
        out = note_tool_outcome(
            task,
            skill_name="playwright-skill",
            command="await page.goto('https://admin.example/modules')",
            status="succeeded",
            summary="TITLE: 列表",
        )
        self.assertTrue(out.get("block"))
        self.assertEqual(out.get("blocker_code"), "probe_without_case_completion")
