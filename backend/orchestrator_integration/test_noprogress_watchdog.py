"""无进展看门狗：同调用无新证据 / 墙钟超时 → 终止并写入同源阻塞终态。"""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone


class NoProgressWatchdogTests(TestCase):
    def _task(self, **kwargs):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"wd_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"wd-sess-{n}", title="wd"
        )
        defaults = dict(
            session=chat,
            user=user,
            public_task_id=f"wd{n:08d}",
            goal="查询模块2用例列表并核对前三条详情",
            status="running",
            current_stage="query_case_list",
            stage_plan=[
                {"stage_id": "query_case_list"},
                {"stage_id": "query_case_detail"},
            ],
            facts={
                "readonly_verify": True,
                "task_plan": {
                    "nodes": [
                        {"node_id": "query_case_list"},
                        {"node_id": "query_case_detail"},
                    ]
                },
            },
            budget={
                "max_tool_actions": 200,
                "used_tool_actions": 5,
                "expected_business_steps": 2,
                "completed_business_steps": 0,
            },
        )
        defaults.update(kwargs)
        return AgentTask.objects.create(**defaults)

    def test_same_call_without_new_evidence_blocks(self):
        from orchestrator_integration.execution_loop_control import (
            SAME_CALL_NO_EVIDENCE_LIMIT,
            apply_loop_block,
            note_tool_outcome,
        )
        from orchestrator_integration.task_state_closure import public_progress_view

        task = self._task()
        cmd = "--action get_testcases --project_id 1 --module_id 2"
        last = None
        for _ in range(SAME_CALL_NO_EVIDENCE_LIMIT):
            last = note_tool_outcome(
                task,
                skill_name="loca-stude",
                command=cmd,
                status="succeeded",
                summary="查询完成，共 5 条",
                operation_id="op-same",
            )
            task.refresh_from_db()
        self.assertTrue(last.get("block"), last)
        self.assertEqual(last.get("blocker_code"), "no_evidence_progress")
        self.assertEqual(last.get("wait_kind"), "same_call_no_evidence")
        apply_loop_block(task, last)
        task.refresh_from_db()
        self.assertEqual(task.status, "blocked")
        facts = dict(task.facts or {})
        self.assertTrue(facts.get("halt_agent_loop"))
        self.assertEqual(
            (facts.get("unique_blocker") or {}).get("blocker_code"),
            "no_evidence_progress",
        )
        # 任务卡与阻塞同源：调用台账 + wait_label
        view = public_progress_view(task)
        self.assertEqual(view.get("wait_kind"), "same_call_no_evidence")
        self.assertIn("相同调用", view.get("wait_label") or "")
        self.assertTrue(
            (view.get("tool_call_summary") or {}).get("text")
            or (facts.get("last_tool_call_summary") or {}).get("text")
        )
        # 进度事件与任务卡同源终态（payload + effective_config）
        from orchestrator_integration.runtime_progress import progress_event

        evt = progress_event(task.pk) or {}
        payload = dict(evt.get("payload") or {})
        eff = dict(evt.get("effective_config") or {})
        self.assertEqual(payload.get("wait_kind"), "same_call_no_evidence")
        self.assertEqual(eff.get("wait_kind"), "same_call_no_evidence")
        self.assertTrue(
            (payload.get("tool_call_summary") or {}).get("text")
            or (eff.get("tool_call_summary") or {}).get("text")
        )
        self.assertTrue(
            payload.get("same_call_no_evidence")
            or eff.get("same_call_no_evidence")
            or view.get("same_call_no_evidence")
        )
        # 预算未因看门狗被下调
        self.assertEqual(int((task.budget or {}).get("max_tool_actions") or 0), 200)

    def test_evidence_progress_resets_same_call_streak(self):
        from orchestrator_integration.execution_loop_control import note_tool_outcome

        task = self._task()
        cmd = "--action get_testcases --project_id 1 --module_id 2"
        note_tool_outcome(
            task,
            skill_name="loca-stude",
            command=cmd,
            status="succeeded",
            summary="共 5 条",
            operation_id="list-1",
        )
        # 写入新证据签名（列表成功入账）
        facts = dict(task.facts or {})
        facts["discovery_evidence"] = {
            "list_query_ok": True,
            "list_case_ids": [80, 79, 78],
            "list_operation_id": "list-1",
        }
        facts["structured_results"] = {
            "list_query_ok": True,
            "case_ids": [80, 79, 78],
            "list_operation_id": "list-1",
            "checkpoint_passed": 1,
            "checkpoint_total": 2,
        }
        task.facts = facts
        task.save(update_fields=["facts"])
        out = note_tool_outcome(
            task,
            skill_name="loca-stude",
            command=cmd,
            status="succeeded",
            summary="共 5 条",
            operation_id="list-1b",
        )
        self.assertFalse(out.get("block"), out)
        task.refresh_from_db()
        streak = int(
            ((task.facts or {}).get("same_call_no_evidence") or {}).get("streak") or 0
        )
        self.assertEqual(streak, 0)

    def test_wall_clock_watchdog_blocks(self):
        from orchestrator_integration.execution_loop_control import (
            NO_PROGRESS_WALL_SECONDS,
            apply_loop_block,
            evidence_progress_signature,
            note_tool_outcome,
        )

        task = self._task()
        # 建立基线
        note_tool_outcome(
            task,
            skill_name="loca-stude",
            command="--action get_testcases --project_id 1 --module_id 2",
            status="succeeded",
            summary="共 5 条",
            operation_id="base",
        )
        task.refresh_from_db()
        facts = dict(task.facts or {})
        # 把上次进展时间拨到阈值以外
        facts["last_evidence_progress_at"] = (
            timezone.now() - timedelta(seconds=NO_PROGRESS_WALL_SECONDS + 5)
        ).isoformat()
        facts["last_evidence_signature"] = evidence_progress_signature(facts)
        facts["tools_since_evidence_progress"] = 1
        task.facts = facts
        task.save(update_fields=["facts"])
        # 不同调用但证据不变，第二次非准备类触发墙钟（min tools=2）
        out = note_tool_outcome(
            task,
            skill_name="loca-stude",
            command="--action get_testcase_detail --project_id 1 --case_id 80",
            status="succeeded",
            summary="详情 keys only",
            operation_id="detail-empty",
        )
        self.assertTrue(out.get("block"), out)
        self.assertEqual(out.get("wait_kind"), "no_progress_wall_clock")
        apply_loop_block(task, out)
        task.refresh_from_db()
        self.assertEqual(task.status, "blocked")
        acc = dict(task.acceptance or {})
        self.assertEqual(acc.get("root_cause") or acc.get("unique_blocker_code") or (
            (task.facts or {}).get("unique_blocker") or {}
        ).get("blocker_code"), "no_evidence_progress")
