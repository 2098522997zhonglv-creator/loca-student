"""诊断追问「为什么其余用例没有运行」须绑定 prior 执行卡，禁止当新执行单。"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from langgraph_integration.models import ChatSession
from orchestrator_integration.intent_router import (
    looks_like_execution_diagnosis_ask,
    looks_like_testcase_execute_keywords,
)
from orchestrator_integration.models import AgentTask
from orchestrator_integration.resume_execution import format_execution_diagnosis_hint
from orchestrator_integration.turn_context import (
    TURN_CONTINUE,
    TURN_NEW,
    PriorTaskContext,
    classify_turn_relation,
    looks_like_new_execute_command,
    should_preserve_execution,
)


_WHY_MSG = "为什么其余用例没有运行 给我具体原因"


class ExecutionDiagnosisKeywordTests(SimpleTestCase):
    def test_why_remaining_not_run_is_diagnosis_not_execute(self):
        self.assertTrue(looks_like_execution_diagnosis_ask(_WHY_MSG))
        self.assertFalse(looks_like_testcase_execute_keywords(_WHY_MSG))
        self.assertFalse(looks_like_new_execute_command(_WHY_MSG))

    def test_negated_run_phrase_not_platform_run(self):
        self.assertFalse(looks_like_testcase_execute_keywords("其余用例没有运行"))
        self.assertFalse(looks_like_testcase_execute_keywords("用例未执行完"))
        self.assertTrue(looks_like_testcase_execute_keywords("执行模块14全部用例"))
        self.assertTrue(looks_like_testcase_execute_keywords("帮我把用例都运行一遍"))

    def test_why_without_prior_markers_still_diagnosis(self):
        self.assertTrue(
            looks_like_execution_diagnosis_ask("为什么没有运行给我具体原因")
        )


class ExecutionDiagnosisTurnBindTests(SimpleTestCase):
    def _prior(self, **kwargs):
        base = dict(
            task_pk=1,
            public_task_id="ab8e49b865de",
            goal="执行模块14全部用例",
            current_stage="run_or_browser",
            status="blocked",
            stage_plan=[
                {"stage_id": "query_cases"},
                {"stage_id": "run_or_browser"},
            ],
            waiting_captcha=True,
        )
        base.update(kwargs)
        return PriorTaskContext(**base)

    def test_why_ask_continues_prior_executable(self):
        prior = self._prior()
        relation = classify_turn_relation(_WHY_MSG, prior, open_count=2)
        self.assertEqual(relation, TURN_CONTINUE)
        self.assertTrue(should_preserve_execution(prior, relation))

    def test_real_new_execute_still_new_question(self):
        prior = self._prior()
        msg = "执行模块5的全部用例"
        relation = classify_turn_relation(msg, prior, open_count=2)
        self.assertEqual(relation, TURN_NEW)
        self.assertFalse(should_preserve_execution(prior, relation))


class ExecutionDiagnosisHintTests(TestCase):
    def test_hint_surfaces_captcha_blocker(self):
        User = get_user_model()
        user = User.objects.create_user(username="why-bind", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id="sess-why-bind", title="why"
        )
        task = AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id="ab8e49b865de",
            goal="执行模块14全部用例",
            status="blocked",
            current_stage="run_or_browser",
            stage_plan=[{"stage_id": "run_or_browser"}],
            facts={
                "unique_blocker": {
                    "blocker_code": "waiting_user_captcha",
                    "wait_kind": "waiting_user_captcha",
                    "message": "登录页需要验证码",
                },
                "captcha_wait": {
                    "page_url": "https://example.com/login",
                    "screenshot": "cap.png",
                    "resume_submitted": False,
                    "browser_session_id": "bs-1",
                    "task_id": "ab8e49b865de",
                },
                "halt_agent_loop_reason": "waiting_user_captcha",
            },
            acceptance={
                "unique_blocker_code": "waiting_user_captcha",
                "root_cause": "waiting_user_captcha",
            },
        )
        hint = format_execution_diagnosis_hint(task)
        self.assertIn("执行诊断", hint)
        self.assertIn("waiting_user_captcha", hint)
        self.assertIn("禁止重新 get_modules", hint)
        self.assertIn("cap.png", hint)
        self.assertIn("其余用例未跑是因为卡在登录/验证码等待", hint)
