"""阻塞答复与任务卡对齐；继续时须真实推进或明确不可恢复。"""

from __future__ import annotations

import json

from django.contrib.auth import get_user_model
from django.test import TestCase


class BlockerReplyAlignAcceptance(TestCase):
    RESULTS = []

    @classmethod
    def tearDownClass(cls):
        print("\n===== 阻塞答复对齐验收 =====")
        for row in cls.RESULTS:
            print(json.dumps(row, ensure_ascii=False))
        print("===== END =====\n")
        super().tearDownClass()

    def _record(self, case_id: str, ok: bool, detail: str):
        self.RESULTS.append({"case": case_id, "ok": ok, "detail": detail})
        self.assertTrue(ok, msg=f"{case_id}: {detail}")

    def _task(self, **kwargs):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"bra_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"bra-sess-{n}", title="bra"
        )
        defaults = dict(
            session=chat,
            user=user,
            public_task_id=f"bra{n:08d}",
            goal="常规品功能回归",
            status="blocked",
            current_stage="fetch_conditions",
            stage_plan=[
                {"stage_id": "fetch_conditions", "tool_capabilities": ["knowledge_search"]},
                {
                    "stage_id": "check_executable",
                    "tool_capabilities": ["playwright-skill"],
                },
            ],
            auth_scope={"granted_skills": []},
            facts={
                "unique_blocker": {
                    "blocker_code": "fetch_conditions_stall",
                    "wait_kind": "fetch_conditions_stall",
                    "recovery": "补齐入口证据或授权后再继续",
                    "reasons": ["条件检索停滞"],
                },
                "stage_skill_requirements": {
                    "check_executable": ["playwright-skill"],
                },
            },
            acceptance={
                "ok": False,
                "unique_blocker_code": "fetch_conditions_stall",
                "reasons": ["条件检索停滞"],
                "recovery": "补齐入口证据或授权后再继续",
                "blockers": [
                    {"blocker_code": "fetch_conditions_stall", "step": "fetch_conditions"}
                ],
            },
            budget={
                "max_tool_actions": 76,
                "used_tool_actions": 8,
                "expected_business_steps": 3,
                "completed_business_steps": 0,
            },
        )
        defaults.update(kwargs)
        return AgentTask.objects.create(**defaults)

    def test_v1_factual_reply_matches_card(self):
        from orchestrator_integration.final_response_policy import (
            factual_blocked_reply,
            factual_blocked_reply_from_task,
            should_correct_mismatched_block_reply,
        )

        invented = (
            "原因是运行时预算门控。后续所有执行调用一律返回任务已阻塞。"
            "请再发「继续」就会放行，从第 1 步接着跑，不再重复条件检索。"
        )
        need = should_correct_mismatched_block_reply(
            response_text=invented,
            acceptance={
                "ok": False,
                "unique_blocker_code": "fetch_conditions_stall",
                "blockers": [{"blocker_code": "fetch_conditions_stall"}],
            },
            current_stage="fetch_conditions",
            completed_business_steps=0,
            expected_business_steps=3,
        )
        fixed = factual_blocked_reply(
            acceptance={
                "ok": False,
                "unique_blocker_code": "fetch_conditions_stall",
                "reasons": ["条件检索停滞"],
                "recovery": "服务端仅在证据+授权齐全时切到 check_executable",
                "blockers": [{"blocker_code": "fetch_conditions_stall"}],
            },
            current_stage="fetch_conditions",
            completed_business_steps=0,
            expected_business_steps=3,
            used_tool_actions=8,
            max_tool_actions=76,
            unique_blocker={"blocker_code": "fetch_conditions_stall"},
        )
        task = self._task()
        from_task = factual_blocked_reply_from_task(task)
        self._record(
            "BRA-V1-factual-align",
            need is True
            and "任务卡为 fetch_conditions_stall" in fixed
            and "阶段仍在 fetch_conditions" in fixed
            and "进度 0/3" in fixed
            and "三个检查点都缺证据" in fixed
            and "单发「继续」不会放行" in fixed
            and "没有证据证明未列出的工具调用都被阻塞" in fixed
            and "入口证据齐全且执行 Skill 已授权" in fixed
            and "check_executable" in fixed
            and "仍未推进" in fixed
            and "运行时预算门控" not in fixed
            and "从第 1 步" not in fixed
            and "任务卡为 fetch_conditions_stall" in from_task
            and "单发「继续」不会放行" in from_task
            and "运行时预算门控" not in from_task,
            f"need={need} fixed={fixed[:160]} from_task={from_task[:160]}",
        )

    def test_v1b_keep_blocked_resume_stays_factual(self):
        from orchestrator_integration.final_response_policy import (
            factual_blocked_reply_from_task,
        )
        from orchestrator_integration.runtime.task_store import TaskStore

        task = self._task()
        store = TaskStore()
        out = store.apply_resume_scope(
            task,
            goal="继续",
            relation="continue",
            continue_like=True,
            auth_scope={},
            commission=None,
        )
        out.refresh_from_db()
        reply = factual_blocked_reply_from_task(out)
        recovery = (out.facts or {}).get("last_blocker_recovery") or {}
        self._record(
            "BRA-V1b-keep-blocked-factual",
            out.status == "blocked"
            and recovery.get("advanced") is not True
            and "任务卡为 fetch_conditions_stall" in reply
            and "单发「继续」不会放行" in reply
            and "没有证据证明未列出的工具调用都被阻塞" in reply
            and "check_executable" in reply
            and "仍未推进" in reply
            and "就会放行" not in reply
            and "运行时预算门控" not in reply
            and "后续所有执行调用一律返回" not in reply,
            f"status={out.status} recovery={recovery.get('action')} reply={reply[:180]}",
        )

    def test_v1c_stop_condition_correlates_with_auth_root(self):
        """无进展停因不得覆盖授权根因；任务卡/终答应关联展示。"""
        from orchestrator_integration.execution_loop_control import (
            apply_loop_block,
            block_skill_not_authorized,
        )
        from orchestrator_integration.final_response_policy import (
            factual_blocked_reply_from_task,
        )
        from orchestrator_integration.task_state_closure import public_progress_view

        task = self._task(
            facts={
                "unique_blocker": {},
                "stage_skill_requirements": {
                    "check_executable": ["loca-stude"],
                },
            },
            auth_scope={"granted_skills": []},
            acceptance={},
        )
        block_skill_not_authorized(
            task,
            skill_name="loca-stude",
            message="Skill「loca-stude」不在本任务授权内。",
        )
        applied = apply_loop_block(
            task,
            {
                "block": True,
                "blocker_code": "no_business_progress_threshold",
                "wait_kind": "no_business_progress_threshold",
                "reasons": ["工具已调用 15 次仍无业务进展"],
                "recovery": "取得检查点合格证据后再继续",
            },
        )
        task.refresh_from_db()
        unique = (task.facts or {}).get("unique_blocker") or {}
        acc = dict(task.acceptance or {})
        view = public_progress_view(task)
        reply = factual_blocked_reply_from_task(task)
        self._record(
            "BRA-V1c-correlate-stop-and-root",
            unique.get("blocker_code") == "waiting_skill_authorization"
            and (
                unique.get("stop_condition") == "no_business_progress_threshold"
                or acc.get("stop_condition") == "no_business_progress_threshold"
            )
            and applied.get("stop_condition") == "no_business_progress_threshold"
            and "loca-stude" in (view.get("wait_label") or "")
            and "no_business_progress_threshold" in (view.get("wait_label") or "")
            and "waiting_skill_authorization" in reply
            and "no_business_progress_threshold" in reply
            and "loca-stude" in reply
            and "不算任务恢复" in reply
            and task.current_stage == "fetch_conditions"
            and int((task.budget or {}).get("completed_business_steps") or 0) == 0,
            f"unique={unique.get('blocker_code')} stop={unique.get('stop_condition')} "
            f"applied={applied.get('action')} label={view.get('wait_label')} "
            f"reply={reply[:180]}",
        )

    def test_v1d_no_progress_promotes_to_auth_when_skill_missing(self):
        from orchestrator_integration.execution_loop_control import (
            apply_loop_block,
            promote_block_decision,
        )

        task = self._task(
            facts={
                "stage_skill_requirements": {
                    "check_executable": ["loca-stude"],
                },
            },
            auth_scope={"granted_skills": []},
            acceptance={},
        )
        promoted = promote_block_decision(
            task,
            {
                "block": True,
                "blocker_code": "no_business_progress_threshold",
                "reasons": ["工具空转"],
            },
        )
        applied = apply_loop_block(task, promoted)
        task.refresh_from_db()
        unique = (task.facts or {}).get("unique_blocker") or {}
        self._record(
            "BRA-V1d-promote-no-progress-to-auth",
            promoted.get("blocker_code") == "waiting_skill_authorization"
            and promoted.get("stop_condition") == "no_business_progress_threshold"
            and promoted.get("skill_name") == "loca-stude"
            and unique.get("blocker_code") == "waiting_skill_authorization"
            and unique.get("stop_condition") == "no_business_progress_threshold"
            and applied.get("blocker_code") == "waiting_skill_authorization",
            f"promoted={promoted.get('blocker_code')} stop={promoted.get('stop_condition')} "
            f"unique={unique}",
        )

    def test_v2_continue_without_evidence_keeps_blocked(self):
        from orchestrator_integration.execution_loop_control import (
            attempt_blocker_recovery,
        )

        task = self._task()
        result = attempt_blocker_recovery(task)
        task.refresh_from_db()
        self._record(
            "BRA-V2-continue-no-fake-release",
            result.get("advanced") is not True
            and result.get("action") == "keep_blocked"
            and task.current_stage == "fetch_conditions"
            and task.status == "blocked"
            and int((task.budget or {}).get("completed_business_steps") or 0) == 0
            and "不会" in (result.get("message") or result.get("recovery") or "不会"),
            f"result={result.get('action')} stage={task.current_stage} "
            f"status={task.status} msg={(result.get('message') or '')[:120]}",
        )

    def test_v3_resume_scope_does_not_blank_running(self):
        from orchestrator_integration.runtime.task_store import TaskStore

        task = self._task()
        store = TaskStore()
        out = store.apply_resume_scope(
            task,
            goal="继续",
            relation="continue",
            continue_like=True,
            auth_scope={},
            commission=None,
        )
        out.refresh_from_db()
        facts = out.facts or {}
        recovery = facts.get("last_blocker_recovery") or {}
        self._record(
            "BRA-V3-resume-keeps-block",
            out.status == "blocked"
            and recovery.get("advanced") is not True
            and out.current_stage == "fetch_conditions"
            and int((out.budget or {}).get("completed_business_steps") or 0) == 0,
            f"status={out.status} stage={out.current_stage} recovery={recovery}",
        )
