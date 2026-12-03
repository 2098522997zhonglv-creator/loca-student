"""编排推进事务回滚 + 商品前台地址目标产物门禁 + 探索动作收敛。"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from django.db import OperationalError
from django.test import SimpleTestCase, TestCase


class GoalArtifactTests(SimpleTestCase):
    def test_lookup_goal_rejects_admin_edit_as_progress(self):
        from orchestrator_integration.goal_artifacts import (
            evaluate_lookup_artifacts,
            is_product_frontend_lookup_goal,
            lookup_node_gate,
        )

        goal = "根据商品 URL key=summer-ring-01 和分支，找到该商品的前台地址"
        self.assertTrue(is_product_frontend_lookup_goal(goal))
        arts = evaluate_lookup_artifacts(
            goal=goal,
            ids={
                "product_url": "https://admin.example.com/catalog/product/52/edit",
                "product_id": "52",
            },
        )
        self.assertFalse(arts["complete"])
        self.assertFalse(arts["frontend_ok"])

        gate = lookup_node_gate(
            "check_executable",
            goal=goal,
            ids={"product_url": "https://shop.example.com/summer-ring-01.html"},
        )
        self.assertIsNotNone(gate)
        self.assertTrue(gate[0])

    def test_explore_identity_buckets_similar_scripts(self):
        from orchestrator_integration.execution_loop_control import (
            call_identity_fingerprint,
        )
        from orchestrator_integration.goal_artifacts import explore_action_identity

        a = explore_action_identity(
            skill_name="playwright-skill",
            command="await page.goto('https://admin.x/catalog/product/list'); // v1",
        )
        b = explore_action_identity(
            skill_name="playwright-skill",
            command="await page.goto('https://admin.x/catalog/product/list'); // retry notes",
        )
        self.assertEqual(a.split("|")[0], b.split("|")[0])
        fa = call_identity_fingerprint(
            skill_name="playwright-skill",
            command="await page.goto('https://admin.x/catalog/product/list'); // v1",
        )
        fb = call_identity_fingerprint(
            skill_name="playwright-skill",
            command="await page.goto('https://admin.x/catalog/product/list'); // retry notes",
        )
        self.assertEqual(fa, fb)

    def test_shortest_path_hint(self):
        from orchestrator_integration.goal_artifacts import shortest_path_hint_for_goal

        hint = shortest_path_hint_for_goal("找到该商品的前台地址，url_key=abc")
        self.assertIn("最短路径", hint)
        self.assertIn("ok=True", hint)


class AdvanceSavepointTests(TestCase):
    def _task(self):
        from django.contrib.auth import get_user_model
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"adv_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"adv-sess-{n}", title="adv"
        )
        return AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id=f"adv{n:08d}",
            goal="根据商品 URL key=summer-ring-01 找到前台地址",
            status="running",
            current_stage="fetch_conditions",
            stage_plan=[{"stage_id": "fetch_conditions"}, {"stage_id": "check_executable"}],
            facts={
                "strategy_version": "task_orchestrator_v1",
                "goal": "根据商品 URL key=summer-ring-01 找到前台地址",
                "task_plan": {
                    "strategy_version": "task_orchestrator_v1",
                    "goal": "根据商品 URL key=summer-ring-01 找到前台地址",
                    "current_node": "fetch_conditions",
                    "status": "running",
                    "nodes": [
                        {"node_id": "fetch_conditions", "goal": "取环境"},
                        {"node_id": "check_executable", "goal": "定位商品前台"},
                    ],
                },
            },
            budget={
                "max_tool_actions": 80,
                "used_tool_actions": 3,
                "expected_business_steps": 2,
                "completed_business_steps": 0,
            },
        )

    def test_advance_failure_rolls_back_without_stage_plan_fallback(self):
        from orchestrator_integration.agent_runtime import advance_task_stage

        task = self._task()
        with patch(
            "orchestrator_integration.task_orchestrator.node_runtime.advance_orchestrator_on_task",
            side_effect=OperationalError("database is locked"),
        ):
            out = advance_task_stage(task, tool_results=['{"status":"succeeded"}'])
        self.assertEqual(out.get("reason"), "orchestrator_advance_failed")
        self.assertTrue(out.get("halt_recommended"))
        self.assertFalse(out.get("advanced"))
        task.refresh_from_db()
        # 不得假装推进到 check_executable
        self.assertEqual(task.current_stage, "fetch_conditions")
        self.assertEqual(int((task.budget or {}).get("completed_business_steps") or 0), 0)

    def test_closed_database_advance_is_deferred_not_halt(self):
        from orchestrator_integration.agent_runtime import advance_task_stage

        task = self._task()
        with patch(
            "orchestrator_integration.task_orchestrator.node_runtime.advance_orchestrator_on_task",
            side_effect=OperationalError("Cannot operate on a closed database."),
        ):
            out = advance_task_stage(task, tool_results=['{"status":"succeeded"}'])
        self.assertEqual(out.get("reason"), "orchestrator_advance_deferred")
        self.assertTrue(out.get("retryable"))
        self.assertFalse(out.get("halt_recommended"))
        self.assertFalse(out.get("advanced"))
        task.refresh_from_db()
        self.assertEqual(task.current_stage, "fetch_conditions")

    def test_rolled_back_stage_is_reloaded_onto_the_caller(self):
        from django.db import OperationalError

        from orchestrator_integration.agent_runtime import advance_task_stage

        task = self._task()

        def _mutate_then_fail(bound, **kwargs):
            bound.current_stage = "run_or_browser"
            raise OperationalError("database is locked")

        with patch(
            "orchestrator_integration.task_orchestrator.node_runtime.advance_orchestrator_on_task",
            side_effect=_mutate_then_fail,
        ):
            out = advance_task_stage(task, tool_results=['{"status":"succeeded"}'])
        self.assertFalse(out.get("advanced"))
        self.assertEqual(out.get("current_stage"), "fetch_conditions")
        self.assertEqual(task.current_stage, "fetch_conditions")

    def test_finish_call_advances_after_its_atomic_exits(self):
        from django.db import connection

        from orchestrator_integration.runtime_progress import finish_call, start_call

        task = self._task()
        before = len(connection.atomic_blocks)
        seen = {}

        def _spy(bound, tool_results=None, force=False):
            seen["depth"] = len(connection.atomic_blocks)
            seen["in_atomic"] = connection.in_atomic_block
            return {
                "advanced": False,
                "current_stage": bound.current_stage,
                "reason": "stage_not_accepted",
            }

        start_call(task.pk, "call-adv-1", "loca-stude", {"command": "get_modules"})
        with patch(
            "orchestrator_integration.agent_runtime.advance_task_stage",
            side_effect=_spy,
        ):
            finish_call(
                task.pk,
                "call-adv-1",
                "loca-stude",
                {"command": "get_modules"},
                {"status": "succeeded", "summary": "ok", "data": {}},
                duration_ms=10,
            )
        self.assertEqual(seen.get("depth"), before)
        self.assertTrue(seen.get("in_atomic"))

    def test_dead_atomic_probe_does_not_savepoint(self):
        from django.db.utils import OperationalError as DBOp

        from orchestrator_integration.agent_runtime import (
            ensure_sqlite_connection_for_write,
        )

        class _Dead:
            in_atomic_block = True
            closed_in_transaction = True
            needs_rollback = False
            connection = object()

            def _close(self):
                self.closed = True
                self.connection = None

        dead = _Dead()
        with patch("django.db.connection", dead):
            with self.assertRaises(DBOp) as ctx:
                ensure_sqlite_connection_for_write()
        self.assertIn("closed database", str(ctx.exception).lower())
        self.assertTrue(dead.closed_in_transaction)
        self.assertTrue(dead.needs_rollback)
        self.assertIsNone(dead.connection)

    def test_any_https_not_enough_for_lookup_fetch(self):
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        goal = "根据商品 URL key=summer-ring-01 找到该商品的前台地址"
        verdict = orch_node_acceptance(
            "fetch_conditions",
            tool_results=[
                '{"status":"succeeded","summary":"opened https://admin.example.com/dashboard"}'
            ],
            facts={"goal": goal},
        )
        self.assertFalse(verdict.get("ok"), verdict)
        self.assertIn("lookup", str(verdict.get("reason") or ""))
