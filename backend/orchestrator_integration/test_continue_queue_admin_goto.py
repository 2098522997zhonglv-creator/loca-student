"""继续执行队首用例须续跑；商品中心后台根地址不得被预览门禁当成前台猜测。"""

from __future__ import annotations

from django.test import SimpleTestCase

from orchestrator_integration.runtime.resume_policy import ResumeAction, ResumePolicy
from orchestrator_integration.turn_context import (
    TURN_CONTINUE,
    TURN_NEW,
    PriorTaskContext,
    classify_turn_relation,
    is_bare_continue_phrase,
    looks_like_continue_queue_execute,
    looks_like_new_execute_command,
    should_preserve_execution,
)


def _blocked_exec_prior(**kwargs):
    base = dict(
        task_pk=313,
        public_task_id="093ce1798daf",
        goal="执行模块2全部用例",
        current_stage="run_or_browser",
        status="blocked",
        stage_plan=[{"stage_id": "run_or_browser"}],
        has_incomplete_execute_ledger=True,
    )
    base.update(kwargs)
    return PriorTaskContext(**base)


class ContinueQueueExecuteClassifyTests(SimpleTestCase):
    def test_live_continue_head_case_resumes_blocked_task(self):
        prior = _blocked_exec_prior()
        msg = "继续执行队首用例 683"
        self.assertTrue(looks_like_continue_queue_execute(msg))
        self.assertFalse(looks_like_new_execute_command(msg))
        self.assertFalse(is_bare_continue_phrase(msg))
        rel = classify_turn_relation(msg, prior, open_count=3)
        self.assertEqual(rel, TURN_CONTINUE)
        self.assertTrue(should_preserve_execution(prior, rel))
        decision = ResumePolicy.decide(
            goal=msg,
            turn_relation=rel,
            open_count=3,
            has_existing=True,
        )
        self.assertEqual(decision.action, ResumeAction.RESUME)

    def test_explicit_new_module_execute_stays_new(self):
        prior = _blocked_exec_prior()
        for msg in (
            "执行模块5的全部用例",
            "执行 skill 继续推进执行 SKU素材同步 模块用例",
            "继续执行模块5的全部用例",
        ):
            with self.subTest(msg=msg):
                self.assertFalse(looks_like_continue_queue_execute(msg), msg)
                self.assertTrue(looks_like_new_execute_command(msg), msg)
                rel = classify_turn_relation(msg, prior, open_count=1)
                self.assertEqual(rel, TURN_NEW, msg)
                self.assertFalse(should_preserve_execution(prior, rel), msg)


class GoodsCenterAdminGotoTests(SimpleTestCase):
    def test_ps_admin_root_goto_is_not_storefront_guess(self):
        from orchestrator_integration.preview_entry import (
            absorb_navigation_facts,
            navigation_refusal,
        )

        root = "await page.goto('https://ps-local-test1.a.callie.cc/')"
        admin = (
            "await page.goto("
            "'https://ps-local-test1.a.callie.cc/public/admin/index.html#/goods-list')"
        )
        self.assertEqual(navigation_refusal({}, root), "")
        self.assertEqual(navigation_refusal({}, admin), "")
        facts = absorb_navigation_facts(
            {},
            root,
            "page_url=https://ps-local-test1.a.callie.cc/public/admin/index.html#/403\n403",
            stage="run_or_browser",
        )
        self.assertNotIn("navigation_guess_blocked", facts)
        self.assertEqual(navigation_refusal(facts, admin), "")

    def test_storefront_and_failed_preview_guess_still_locked(self):
        from orchestrator_integration.preview_entry import (
            absorb_navigation_facts,
            navigation_refusal,
        )

        storefront = navigation_refusal(
            {},
            "await page.goto('https://callie-us-test-product-produce-1112-web.a.callie.cc/')",
        )
        self.assertIn("url_guess_forbidden=yes", storefront)
        facts = absorb_navigation_facts(
            {},
            "await page.goto('https://other.example/goods')",
            "404 Not Found",
            stage="run_or_browser",
        )
        self.assertEqual(facts["navigation_guess_blocked"]["reason"], "entry_not_found")
        refused = navigation_refusal(
            facts,
            "await page.goto('https://guess.example/product/1')",
        )
        self.assertIn("url_guess_forbidden=yes", refused)
        self.assertIn("预览", refused)
        listed = navigation_refusal(
            facts,
            "await page.goto('https://admin.example/public/admin/index.html#/goods-list')",
        )
        self.assertEqual(listed, "")
