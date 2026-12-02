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
        self.assertTrue(facts.get("lookup_page_verified") or (
            (facts.get("discovery_evidence") or {}).get("lookup_verify") or {}
        ).get("http_status") == 200)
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
        self.assertTrue((verdict.get("lookup_artifacts") or {}).get("page_verified"))

    def test_candidate_without_verify_assert_fails(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        key = (
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple"
        )
        url = f"https://foreverygift-test-svg-cut-1110-web.local.bomiv.com/{key}"
        goal = f"{key} 这是mc站点的urlkey 给我对应 mc-test-svg-cut-1110 前站地址"
        facts = {
            "goal": goal,
            "frontend_url": url,
            "matched_url_key": key,
            "discovery_evidence": {"frontend_url": url},
        }
        verdict = evaluate_post_condition(
            post_condition="交付匹配商品的前台地址",
            tool_results=["候选已提出但未打开页面"],
            playbook_id="browser_act",
            auth_scope={"readonly_verify": True},
            facts=facts,
        )
        self.assertFalse(verdict.get("ok"), verdict)
        arts = verdict.get("lookup_artifacts") or {}
        self.assertTrue(arts.get("candidate_ready"), arts)
        self.assertFalse(arts.get("page_verified"), arts)
        self.assertFalse(arts.get("complete"), arts)

    def test_force_complete_lookup_delivery_marks_completed(self):
        from orchestrator_integration.goal_artifacts import (
            force_complete_lookup_delivery,
        )

        key = (
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple"
        )
        url = (
            f"https://foreverygift-test-svg-cut-1110-web.local.bomiv.com/{key}"
        )
        goal = (
            f"{key} 这是mc站点的urlkey 给我对应 "
            "mc-test-svg-cut-1110.local.bomiv.com 这个分支的这个商品的前站地址"
        )

        class _QS:
            def filter(self, **kwargs):
                return self

            def update(self, **kwargs):
                self.kwargs = kwargs
                return 1

        class T:
            pk = 77
            status = "running"
            objects = _QS()

        task = T()
        task.goal = goal
        task.facts = {
            "goal": goal,
            "frontend_url": url,
            "matched_url_key": key,
            "lookup_page_verified": True,
            "discovery_evidence": {
                "frontend_url": url,
                "lookup_verify": {
                    "http_status": 200,
                    "title": "Night Light",
                    "final_url": url,
                },
            },
        }
        task.budget = {
            "expected_business_steps": 1,
            "completed_business_steps": 0,
        }
        task.stage_plan = [
            {"stage_id": "fetch_conditions"},
            {"stage_id": "verify_deliver"},
        ]
        out = force_complete_lookup_delivery(task, url)
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out.get("frontend_url"), url)
        self.assertEqual(task.status, "completed")
        self.assertEqual(
            (task.facts.get("business_artifacts") or {}).get("status"), "complete"
        )
        self.assertEqual(
            int((task.budget or {}).get("completed_business_steps") or 0), 1
        )
        self.assertTrue(task.facts.get("lookup_force_delivered"))
        struct = task.facts.get("structured_results") or {}
        self.assertTrue(
            int(struct.get("checkpoint_passed") or 0) >= 1
            or (task.facts.get("checkpoint_evidence") or {}).get("verify_deliver"),
            struct,
        )

    def test_force_complete_without_verify_stays_candidate(self):
        from orchestrator_integration.goal_artifacts import (
            force_complete_lookup_delivery,
        )

        key = "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-Wedding-Gift-for-Couple"
        url = f"https://foreverygift-test-svg-cut-1110-web.local.bomiv.com/{key}"
        goal = f"{key} 给我对应 mc-test-svg-cut-1110 分支前站地址"

        class _QS:
            def filter(self, **kwargs):
                return self

            def update(self, **kwargs):
                return 1

        class T:
            pk = 78
            status = "running"
            objects = _QS()

        task = T()
        task.goal = goal
        task.facts = {"goal": goal, "frontend_url": url, "matched_url_key": key}
        task.budget = {"expected_business_steps": 1, "completed_business_steps": 0}
        task.stage_plan = [{"stage_id": "verify_deliver"}]
        out = force_complete_lookup_delivery(task, "")
        self.assertFalse(out.get("ok"), out)
        self.assertEqual(out.get("reason"), "lookup_unverified")
        self.assertTrue(out.get("candidate_ready"))
        self.assertEqual(task.status, "running")
        self.assertEqual(
            int((task.budget or {}).get("completed_business_steps") or 0), 0
        )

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
