"""查前台地址后置条件 + SQLite locked 不污染事务。"""

from __future__ import annotations

from unittest.mock import patch

from django.db import OperationalError
from django.test import SimpleTestCase


class LookupFrontendPostconditionTests(SimpleTestCase):
    def test_absorb_storefront_final_url_and_assert_ok(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )
        from orchestrator_integration.execution_policy import evaluate_post_condition

        goal = (
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple 这是mc站点的urlkey 给我对应 "
            "mc-test-svg-cut-1110.local.bomiv.com 这个分支的这个商品的前站地址"
        )
        blob = (
            "FINAL_URL: https://getnamenecklace-test-svg-cut-1110-web.local.bomiv.com/"
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple\n"
            "TITLE: Personalized Oil Painting Night Light\n"
            "HTTP: 200\n"
            "ADD_TO_CART_FOUND: true\n"
            "H1: [\"Personalized Oil Painting\"]\n"
        )
        facts = absorb_discovery_into_facts(
            {"goal": goal, "readonly_verify": True},
            blob,
            skill_name="playwright-skill",
            command="await page.goto('https://getnamenecklace-.../'+key)",
            tool_succeeded=True,
            operation_id="pdp-1",
        )
        self.assertIn("getnamenecklace", str(facts.get("frontend_url") or ""))
        self.assertEqual(
            (facts.get("business_artifacts") or {}).get("status"), "complete"
        )

        verdict = evaluate_post_condition(
            post_condition="交付匹配商品的前台地址",
            tool_results=[blob],
            playbook_id="browser_act",
            auth_scope={"readonly_verify": True, "deny_actions": ["add_to_cart"]},
            facts=facts,
        )
        self.assertTrue(verdict.get("ok"), verdict)
        self.assertTrue((verdict.get("lookup_artifacts") or {}).get("complete"))

    def test_add_to_cart_found_not_cart_evidence(self):
        from orchestrator_integration.execution_policy import (
            evaluate_browser_checkpoints,
        )

        out = evaluate_browser_checkpoints(
            "ADD_TO_CART_FOUND: true\nFINAL_URL: https://x.example/p\nTITLE: P"
        )
        self.assertFalse((out.get("checks") or {}).get("has_cart_evidence"))


class SaveFactsSqliteRetryTests(SimpleTestCase):
    def test_save_facts_retries_locked_then_succeeds(self):
        from orchestrator_integration import execution_loop_control as elc

        class _QS:
            def __init__(self):
                self.n = 0

            def filter(self, **kwargs):
                return self

            def update(self, **kwargs):
                self.n += 1
                if self.n < 3:
                    raise OperationalError("database is locked")
                return 1

        class _Task:
            pk = 1
            facts = {}

            class objects:
                @staticmethod
                def filter(**kwargs):
                    return _QS()

        # patch type(task).objects — use a real type with objects=_QS pattern
        class T:
            pk = 9
            facts = {}

        qs = _QS()

        class _Mgr:
            def filter(self, **kwargs):
                return qs

        T.objects = _Mgr()
        task = T()
        with patch(
            "orchestrator_integration.execution_loop_control.close_old_connections",
            create=True,
        ):
            # close_old_connections imported inside function from django.db
            with patch(
                "django.db.close_old_connections",
            ):
                elc._save_facts(task, {"a": 1})
        self.assertEqual(qs.n, 3)
        self.assertEqual(task.facts.get("a"), 1)
