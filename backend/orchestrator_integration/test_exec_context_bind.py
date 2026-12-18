"""未完成执行任务上的纠正必须绑回原任务，并保留原目标供路由。"""
from __future__ import annotations

from django.test import SimpleTestCase

from orchestrator_integration.runtime.resume_policy import ResumeAction, ResumePolicy
from orchestrator_integration.turn_context import (
    TURN_CORRECT,
    TURN_NEW,
    TURN_SUPPLEMENT,
    PriorTaskContext,
    classify_turn_relation,
    looks_like_open_execute_followup,
    routing_text_for_classify,
    should_preserve_execution,
)

_ADMIN_CORRECTION = (
    "callie后台https://callie-us-test-product-produce-1112-web.a.callie.cc/"
    "wangXIang2020.php/order/manage?ref=addtabs不是可以进入吗"
)


def _exec_prior(**kwargs) -> PriorTaskContext:
    base = dict(
        task_pk=277,
        public_task_id="2fc53fd82275",
        goal="执行“常规品多语言回归”模块用例：分支test-product-produce-1112",
        current_stage="run_or_browser",
        status="blocked",
        stage_plan=[{"stage_id": "run_or_browser"}],
        has_incomplete_execute_ledger=True,
    )
    base.update(kwargs)
    return PriorTaskContext(**base)


class ExecContextBindTests(SimpleTestCase):
    def test_long_admin_url_correction_stays_on_open_execute_task(self):
        prior = _exec_prior()
        self.assertGreater(len(_ADMIN_CORRECTION), 80)
        self.assertTrue(looks_like_open_execute_followup(_ADMIN_CORRECTION))
        rel = classify_turn_relation(_ADMIN_CORRECTION, prior, open_count=1)
        self.assertEqual(rel, TURN_SUPPLEMENT)
        self.assertTrue(should_preserve_execution(prior, rel))
        routed = routing_text_for_classify(_ADMIN_CORRECTION, prior, rel)
        self.assertIn("常规品多语言回归", routed)
        self.assertIn("用户补充：", routed)
        decision = ResumePolicy.decide(
            goal=_ADMIN_CORRECTION,
            turn_relation=rel,
            open_count=1,
            has_existing=True,
        )
        self.assertEqual(decision.action, ResumeAction.RESUME)

    def test_domain_qa_and_new_execute_still_open_new_turn(self):
        prior = _exec_prior()
        self.assertEqual(
            classify_turn_relation("翻译标识必填吗？", prior, open_count=1),
            TURN_NEW,
        )
        self.assertEqual(
            classify_turn_relation(
                "另外问 https://example.test/order 是什么",
                prior,
                open_count=1,
            ),
            TURN_NEW,
        )
        self.assertEqual(
            classify_turn_relation("执行模块35的全部用例", prior, open_count=1),
            TURN_NEW,
        )

    def test_product_swap_remains_correction(self):
        prior = _exec_prior(
            goal="加购 https://shop.example/p/1",
            current_stage="browser_interact",
            has_incomplete_execute_ledger=False,
        )
        rel = classify_turn_relation(
            "换商品 https://shop.example/p/2", prior, open_count=1
        )
        self.assertEqual(rel, TURN_CORRECT)
        routed = routing_text_for_classify(
            "换商品 https://shop.example/p/2", prior, rel
        )
        self.assertIn("加购 https://shop.example/p/1", routed)
