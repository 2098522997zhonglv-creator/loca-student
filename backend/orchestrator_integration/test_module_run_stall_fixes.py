"""模块任务卡点修复：订单地址、断言续跑、追问绑回、工具与终答。"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from langgraph_integration.models import ChatSession
from orchestrator_integration.models import AgentTask


_PREVIEW_FACTS = {
    "preview_entry": {
        "url": (
            "https://ps-local-test-product-produce-1112.a.callie.cc/"
            "public/custom/aggre/index.html#/goods-preview?id=264370"
        ),
        "product_id": "264370",
    },
    "forced_next_action": {"action": "assert_on_preview"},
    "case_needs_order_evidence": True,
    "current_case_id": "612",
    "current_case_detail": "核对订单报文与待支付订单",
    "verified_frontend_url": (
        "https://callie-us-test-product-produce-1112-web.a.callie.cc"
    ),
    "user_admin_order_url": (
        "https://callie-us-test-product-produce-1112-web.a.callie.cc/"
        "wangXIang2020.php/order/manage?ref=addtabs"
    ),
}

_NF_ORDER = (
    "await page.goto("
    "'https://nf-custom-test-product-produce-1112-ks-web.local.bomiv.com/my-order')"
)
_CALLIE_ORDER = (
    "await page.goto("
    "'https://callie-us-test-product-produce-1112-web.a.callie.cc/my-order')"
)
_ADMIN_ORDER = (
    "await page.goto("
    "'https://callie-us-test-product-produce-1112-web.a.callie.cc/"
    "wangXIang2020.php/order/manage?ref=addtabs')"
)
_LOGIN_FOLLOWUP = (
    "callie-us后台站点账号刚才已经给过，这里为什么登不进去，"
    "为什么你会拼不出来地址，请回到原来的用例任务核对订单页"
)


def _module_facts(**kwargs):
    facts = {
        "discovery_evidence": {
            "list_case_ids": ["612", "606", "601"],
            "list_case_count_parsed": 3,
        },
        "execute_ledger": {
            "enabled": True,
            "current_step": "run_cases",
            "pending_case_ids": ["612", "606", "601"],
            "completed_case_ids": [],
        },
        "current_case_id": "612",
        "goal": "执行常规品多语言回归模块用例",
    }
    facts.update(kwargs)
    return facts


class PreviewOrderNavigationTests(SimpleTestCase):
    def test_order_case_can_open_callie_frontend_and_admin_order(self):
        from orchestrator_integration.preview_entry import navigation_refusal

        self.assertEqual(navigation_refusal(dict(_PREVIEW_FACTS), _CALLIE_ORDER), "")
        self.assertEqual(navigation_refusal(dict(_PREVIEW_FACTS), _ADMIN_ORDER), "")

    def test_pure_preview_step_still_refuses_unrelated_storefront(self):
        from orchestrator_integration.preview_entry import navigation_refusal

        facts = dict(_PREVIEW_FACTS)
        facts["case_needs_order_evidence"] = False
        facts.pop("current_case_detail", None)
        facts.pop("verified_frontend_url", None)
        facts.pop("user_admin_order_url", None)
        refusal = navigation_refusal(
            facts,
            "await page.goto('https://callie-us-test-product-produce-1112-web.a.callie.cc/')",
        )
        self.assertTrue(refusal)
        self.assertIn("预览", refusal)

    def test_unverified_nf_custom_order_host_is_refused_before_navigation(self):
        from orchestrator_integration.goal_artifacts import is_plausible_sales_web_host
        from orchestrator_integration.preview_entry import navigation_refusal

        host = "nf-custom-test-product-produce-1112-ks-web.local.bomiv.com"
        self.assertFalse(is_plausible_sales_web_host(host, "test-product-produce-1112"))
        self.assertFalse(is_plausible_sales_web_host(host, ""))
        refusal = navigation_refusal(dict(_PREVIEW_FACTS), _NF_ORDER)
        self.assertIn("unverified_order_host", refusal)
        self.assertIn("已验证前台", refusal)
        self.assertEqual(navigation_refusal(dict(_PREVIEW_FACTS), _CALLIE_ORDER), "")
        self.assertEqual(navigation_refusal(dict(_PREVIEW_FACTS), _ADMIN_ORDER), "")

    def test_failed_order_host_is_not_reopened_on_next_case(self):
        from orchestrator_integration.case_run_facts import remember_navigation_outcome
        from orchestrator_integration.preview_entry import navigation_refusal

        facts = remember_navigation_outcome(
            dict(_PREVIEW_FACTS),
            _NF_ORDER,
            "404 Not Found",
        )
        self.assertIn(
            "nf-custom-test-product-produce-1112-ks-web.local.bomiv.com",
            facts.get("failed_order_hosts") or [],
        )
        again = navigation_refusal(facts, _NF_ORDER)
        self.assertTrue(again)
        self.assertIn("404", again)
        facts["current_case_id"] = "606"
        self.assertTrue(navigation_refusal(facts, _NF_ORDER))

    def test_admin_api_fetch_on_nf_custom_still_allowed(self):
        from orchestrator_integration.preview_entry import navigation_refusal

        script = (
            "const r = await fetch("
            "'https://nf-custom-test-product-produce-1112-ks-web.local.bomiv.com/"
            "dpi/product_std/translateList?id=264370&site_id=1')"
        )
        self.assertEqual(navigation_refusal(dict(_PREVIEW_FACTS), script), "")


class CaseFailureContinueTests(SimpleTestCase):
    def test_first_failed_case_does_not_halt_remaining_module(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            _defect_assertion_deliver_notice,
        )
        from orchestrator_integration.case_run_facts import (
            record_case_assertion_failure,
        )
        from orchestrator_integration.preview_entry import should_skip_astream_halt

        facts = record_case_assertion_failure(
            _module_facts(),
            command="python loca_stude_tools.py --action get_testcase_detail --case_id 612",
            assertions=[
                {
                    "name": "user_input_not_translated",
                    "expected": "订单号",
                    "actual": "404",
                    "passed": False,
                }
            ],
        )
        self.assertEqual(facts["case_results"][-1]["case_id"], "612")
        self.assertEqual(facts["case_results"][-1]["status"], "failed")
        self.assertIn("606", facts["execute_ledger"]["pending_case_ids"])
        self.assertTrue(
            should_skip_astream_halt(
                halt_flag=True,
                halt_reason="assertion_failed",
                blocker_code="assertion_failed",
                facts=facts,
            )
        )
        note = _defect_assertion_deliver_notice(
            {
                "assertions": [
                    {
                        "name": "user_input_not_translated",
                        "expected": "订单号",
                        "actual": "404",
                        "passed": False,
                    }
                ]
            }
        )
        self.assertIn("下一条用例", note)
        self.assertNotIn("调用 report_task_blocked", note)

    def test_queue_hint_blocks_repeat_host_guess(self):
        from orchestrator_integration.case_run_facts import format_case_queue_hint
        from orchestrator_integration.execute_step_ledger import (
            format_execute_ledger_hint,
        )

        facts = _module_facts(
            verified_frontend_url=(
                "https://callie-us-test-product-produce-1112-web.a.callie.cc"
            ),
            failed_order_hosts=[
                "nf-custom-test-product-produce-1112-ks-web.local.bomiv.com"
            ],
            case_needs_order_evidence=True,
        )
        hint = format_case_queue_hint(facts)
        self.assertIn("当前用例=612", hint)
        self.assertIn("已验证前台=", hint)
        self.assertIn("不要再打开", hint)
        ledger_hint = format_execute_ledger_hint(facts)
        self.assertIn("当前用例队列", ledger_hint)
        self.assertIn("不要重新猜测前台主机", ledger_hint)

    def test_case_612_address_guesses_are_refused_before_repeat_open(self):
        from orchestrator_integration.case_run_facts import remember_navigation_outcome
        from orchestrator_integration.preview_entry import navigation_refusal

        # 摘录里 CASE_612 连续猜地址至少 3 轮。门禁应在导航前拒绝接口主机。
        logged_guess_rounds = 3
        facts = dict(_PREVIEW_FACTS)
        guesses = [
            _NF_ORDER,
            (
                "await page.goto("
                "'https://nf-custom-test-product-produce-1112-ks-web.local.bomiv.com/')"
            ),
            _NF_ORDER,
        ]
        allowed = 0
        for cmd in guesses:
            if not navigation_refusal(facts, cmd):
                allowed += 1
                facts = remember_navigation_outcome(facts, cmd, "404 Not Found")
        self.assertEqual(allowed, 0)
        self.assertLess(allowed, logged_guess_rounds)
        self.assertEqual(navigation_refusal(facts, _CALLIE_ORDER), "")


class FollowupBindTests(SimpleTestCase):
    def test_login_and_address_followup_without_correction_word_stays(self):
        from orchestrator_integration.turn_context import (
            TURN_NEW,
            TURN_SUPPLEMENT,
            PriorTaskContext,
            classify_turn_relation,
            looks_like_open_execute_followup,
            routing_text_for_classify,
            should_preserve_execution,
        )

        prior = PriorTaskContext(
            task_pk=277,
            public_task_id="2fc53fd82275",
            goal="执行“常规品多语言回归”模块用例：分支test-product-produce-1112",
            current_stage="run_or_browser",
            status="blocked",
            stage_plan=[{"stage_id": "run_or_browser"}],
            has_incomplete_execute_ledger=True,
        )
        self.assertGreater(len(_LOGIN_FOLLOWUP), 40)
        self.assertNotIn("不是", _LOGIN_FOLLOWUP)
        self.assertTrue(looks_like_open_execute_followup(_LOGIN_FOLLOWUP))
        rel = classify_turn_relation(_LOGIN_FOLLOWUP, prior, open_count=1)
        from orchestrator_integration.turn_context import TURN_CONTINUE

        self.assertIn(rel, {TURN_SUPPLEMENT, TURN_CONTINUE})
        self.assertTrue(should_preserve_execution(prior, rel))
        routed = routing_text_for_classify(_LOGIN_FOLLOWUP, prior, rel)
        self.assertIn("常规品多语言回归", routed)
        self.assertEqual(
            classify_turn_relation("翻译标识必填吗？", prior, open_count=1),
            TURN_NEW,
        )
        self.assertEqual(
            classify_turn_relation("执行模块35的全部用例", prior, open_count=1),
            TURN_NEW,
        )


class ExecuteToolKeepTests(SimpleTestCase):
    def test_open_execute_followup_keeps_execute_tool(self):
        from orchestrator_integration.intent_router import (
            apply_intent_routing,
            classify_user_intent,
        )
        from orchestrator_integration.skill_zones import resolve_skill_zone

        class _Tool:
            def __init__(self, name):
                self.name = name

        tools = [
            _Tool("execute_skill_script"),
            _Tool("knowledge_search"),
            _Tool("read_skill_content"),
        ]
        message = "为什么你会拼不出来地址"
        decision = classify_user_intent(message)
        zone = resolve_skill_zone(message, decision, None)
        _d, dropped, _h, _p = apply_intent_routing(
            message,
            tools,
            kb_active=True,
            skill_zone=zone,
        )
        self.assertNotIn(
            "execute_skill_script",
            [getattr(t, "name", "") for t in dropped],
        )
        _d2, kept, _h2, _p2 = apply_intent_routing(
            message,
            tools,
            kb_active=True,
            skill_zone=zone,
            keep_execute_for_open_task=True,
        )
        self.assertIn(
            "execute_skill_script",
            [getattr(t, "name", "") for t in kept],
        )
        _d3, qa_tools, _h3, _p3 = apply_intent_routing(
            "翻译标识必填吗？",
            tools,
            kb_active=True,
        )
        self.assertNotIn(
            "execute_skill_script",
            [getattr(t, "name", "") for t in qa_tools],
        )


class ProtocolRewriteTests(SimpleTestCase):
    def test_unmounted_tool_becomes_notice_instead_of_protocol_error(self):
        from langchain.agents.middleware.types import ModelResponse
        from langchain_core.messages import AIMessage
        from orchestrator_integration.model_tool_protocol import (
            rewrite_unmounted_tool_calls,
            validate_model_tool_calls,
        )

        response = ModelResponse(
            result=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "execute_skill_script",
                            "args": {},
                            "id": "call-1",
                        }
                    ],
                )
            ]
        )
        rewritten = rewrite_unmounted_tool_calls(
            response, [{"name": "knowledge_search"}]
        )
        validate_model_tool_calls(rewritten, [{"name": "knowledge_search"}])
        text = rewritten.result[0].content
        self.assertIn("未挂载", text)
        self.assertIn("knowledge_search", text)
        self.assertFalse(rewritten.result[0].tool_calls)


class FactualReplyTests(SimpleTestCase):
    def test_module_reply_starts_with_case_address_and_assertion(self):
        from orchestrator_integration.final_response_policy import factual_blocked_reply

        facts = {
            "current_case_id": "612",
            "last_failed_order_url": (
                "https://nf-custom-test-product-produce-1112-ks-web.local.bomiv.com/my-order"
            ),
            "last_refusal": "page_not_found: 当前缺的是预览页证据",
            "case_results": [
                {
                    "case_id": "612",
                    "status": "failed",
                    "assertions": [{"name": "user_input_not_translated", "passed": False}],
                }
            ],
            "execute_ledger": {"pending_case_ids": ["606", "601"]},
        }
        reply = factual_blocked_reply(
            acceptance={
                "unique_blocker_code": "assertion_failed",
                "reasons": ["user_input_not_translated: 期望 订单号 实际 404"],
            },
            current_stage="run_or_browser",
            unique_blocker={"blocker_code": "assertion_failed"},
            facts=facts,
        )
        first = reply.split("。", 1)[0]
        self.assertIn("612", first)
        self.assertIn("nf-custom", reply)
        self.assertIn("404", reply)
        self.assertIn("user_input_not_translated", reply)
        self.assertIn("下一条用例还会继续", reply)
        self.assertFalse(reply.startswith("当前事实是：任务卡为"))
        self.assertIn("assertion_failed", reply)


class OpenTaskPreferenceTests(TestCase):
    def test_side_task_does_not_steal_case_execute_prior(self):
        from orchestrator_integration.turn_context import load_open_task_context

        user = get_user_model().objects.create_user(username="stall-prior")
        chat = ChatSession.objects.create(
            user=user, session_id="stall-prior", title="stall"
        )
        case_task = AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id="2fc53fd82275",
            goal="执行“常规品多语言回归”模块用例",
            status="blocked",
            current_stage="run_or_browser",
            stage_plan=[{"stage_id": "run_or_browser"}],
            facts={
                "execute_ledger": {
                    "enabled": True,
                    "current_step": "run_cases",
                    "pending_case_ids": ["606", "601"],
                }
            },
        )
        AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id="08022951b3a3",
            goal="打开用户刚给的后台地址",
            status="blocked",
            current_stage="fetch_conditions",
            stage_plan=[{"stage_id": "fetch_conditions"}],
            auth_scope={"allow_actions": ["upload"]},
            facts={},
        )
        prior = load_open_task_context(
            session_id="stall-prior", user_id=user.id
        )
        self.assertIsNotNone(prior)
        self.assertEqual(prior.public_task_id, case_task.public_task_id)

    def test_remaining_cases_reopen_assertion_block(self):
        from orchestrator_integration.task_state_closure import close_task_after_stream

        user = get_user_model().objects.create_user(username="stall-close")
        chat = ChatSession.objects.create(
            user=user, session_id="stall-close", title="stall"
        )
        task = AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id="case-continue",
            goal="执行模块用例",
            status="blocked",
            current_stage="run_or_browser",
            facts={
                "unique_blocker": {"blocker_code": "assertion_failed"},
                "discovery_evidence": {
                    "list_case_ids": ["612", "606", "601"],
                    "list_case_count_parsed": 3,
                    "executed_case_ids": ["612"],
                },
                "execute_ledger": {
                    "enabled": True,
                    "current_step": "run_cases",
                    "pending_case_ids": ["606", "601"],
                    "completed_case_ids": ["612"],
                },
                "case_results": [{"case_id": "612", "status": "failed"}],
            },
        )
        result = close_task_after_stream(task, acceptance={"ok": False})
        task.refresh_from_db()
        self.assertEqual(result["status"], "running")
        self.assertEqual(task.status, "running")
        self.assertNotEqual(
            (task.facts or {}).get("unique_blocker", {}).get("blocker_code"),
            "assertion_failed",
        )
