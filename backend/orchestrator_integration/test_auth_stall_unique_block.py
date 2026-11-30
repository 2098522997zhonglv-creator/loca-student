"""授权缺口唯一阻塞、stall 去重、阶段 Skill 声明与真实推进。"""

from __future__ import annotations

import json

from django.contrib.auth import get_user_model
from django.test import TestCase


class AuthStallUniqueBlockAcceptance(TestCase):
    RESULTS = []

    @classmethod
    def tearDownClass(cls):
        print("\n===== 授权/停滞唯一阻塞验收 =====")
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
        user = User.objects.create_user(username=f"asub_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"asub-sess-{n}", title="asub"
        )
        defaults = dict(
            session=chat,
            user=user,
            public_task_id=f"asub{n:08d}",
            goal="常规品功能回归",
            status="running",
            current_stage="fetch_conditions",
            stage_plan=[
                {
                    "stage_id": "fetch_conditions",
                    "tool_capabilities": ["knowledge_search"],
                },
                {
                    "stage_id": "check_executable",
                    "tool_capabilities": [
                        "playwright-skill",
                        "execute_skill_script",
                    ],
                },
                {
                    "stage_id": "verify_deliver",
                    "tool_capabilities": ["playwright-skill"],
                },
            ],
            auth_scope={"granted_skills": []},
            facts={},
            budget={
                "max_tool_actions": 76,
                "used_tool_actions": 8,
                "expected_business_steps": 3,
                "completed_business_steps": 0,
            },
        )
        defaults.update(kwargs)
        return AgentTask.objects.create(**defaults)

    def test_v1_persist_stage_skill_requirements(self):
        from orchestrator_integration.execution_loop_control import (
            persist_stage_skill_requirements,
        )

        task = self._task()
        req = persist_stage_skill_requirements(task)
        task.refresh_from_db()
        stored = (task.facts or {}).get("stage_skill_requirements") or {}
        self._record(
            "ASUB-V1-stage-skills",
            "playwright-skill" in (req.get("check_executable") or [])
            and stored.get("check_executable") == req.get("check_executable"),
            f"req={req}",
        )

    def test_v2_skill_deny_unique_waiting_auth(self):
        from orchestrator_integration.execution_loop_control import (
            block_skill_not_authorized,
        )
        from orchestrator_integration.task_state_closure import public_progress_view

        task = self._task()
        r1 = block_skill_not_authorized(
            task,
            skill_name="playwright-skill",
            message="Skill「playwright-skill」不在本任务主类授权内。",
        )
        r2 = block_skill_not_authorized(
            task,
            skill_name="playwright-skill",
            message="Skill「playwright-skill」不在本任务主类授权内。",
        )
        task.refresh_from_db()
        acc = dict(getattr(task, "acceptance", None) or {})
        codes = [
            str((b or {}).get("blocker_code") or "")
            for b in (acc.get("blockers") or [])
            if isinstance(b, dict)
        ]
        stall_dup = codes.count("waiting_skill_authorization")
        view = public_progress_view(task)
        self._record(
            "ASUB-V2-unique-auth-block",
            r1.get("blocker_code") == "waiting_skill_authorization"
            and r2.get("deduped") is True
            and stall_dup == 1
            and task.status == "blocked"
            and "等待 Skill 授权" in (view.get("label") or ""),
            f"r1={r1.get('action')} r2={r2.get('action')} codes={codes} "
            f"label={view.get('label')} wait={view.get('wait_kind')}",
        )

    def test_v3_fetch_evidence_without_auth_does_not_advance(self):
        from orchestrator_integration.execution_loop_control import (
            apply_loop_block,
            evaluate_stage_exit_fetch_conditions,
            persist_stage_skill_requirements,
        )

        task = self._task()
        persist_stage_skill_requirements(task)
        exit_decision = evaluate_stage_exit_fetch_conditions(
            task,
            tool_results=["entry_url=https://ps-local-test.example/p1"],
        )
        if exit_decision.get("block"):
            apply_loop_block(task, exit_decision)
        task.refresh_from_db()
        self._record(
            "ASUB-V3-no-fake-advance",
            exit_decision.get("advance") is not True
            and exit_decision.get("blocker_code") == "waiting_skill_authorization"
            and task.current_stage == "fetch_conditions"
            and task.status == "blocked"
            and int((task.budget or {}).get("completed_business_steps") or 0) == 0,
            f"decision={exit_decision.get('blocker_code')} "
            f"advance={exit_decision.get('advance')} stage={task.current_stage}",
        )

    def test_v7_grant_frozen_required_into_primary(self):
        from orchestrator_integration.execution_loop_control import (
            grant_frozen_required_skills,
            persist_stage_skill_requirements,
        )
        from orchestrator_integration.task_commission import TaskCommission

        task = self._task()
        task.facts = {
            **(task.facts or {}),
            "task_plan": {
                "nodes": [
                    {
                        "node_id": "fetch_conditions",
                        "primary_candidates": ["knowledge_search"],
                    },
                    {
                        "node_id": "check_executable",
                        "primary_candidates": ["playwright-skill", "execute_skill_script"],
                    },
                ]
            },
        }
        task.save(update_fields=["facts"])
        persist_stage_skill_requirements(task)
        commission = TaskCommission(
            task_id="t1",
            zone_id="kb_qa",
            playbook_id="",
            primary_skills=frozenset(),
            auxiliary_skills=frozenset(),
            short_circuit=False,
            draft_writes=False,
            channel="light",
        )
        granted = grant_frozen_required_skills(task, commission=commission)
        task.refresh_from_db()
        auth = dict(task.auth_scope or {})
        self._record(
            "ASUB-V7-grant-frozen-primary",
            "playwright-skill" in granted
            and "playwright-skill" in (commission.primary_skills or [])
            and "playwright-skill" in set(auth.get("granted_skills") or [])
            and "playwright-skill" in set(auth.get("effective_allowlist") or []),
            f"granted={granted} primary={sorted(commission.primary_skills)} "
            f"auth={auth.get('granted_skills')}",
        )

    def test_v5_auth_block_converges_and_blocks_url_reader_drift(self):
        from orchestrator_integration.execution_loop_control import (
            block_skill_not_authorized,
            persist_stage_skill_requirements,
            short_circuit_unique_auth_block,
        )

        task = self._task()
        persist_stage_skill_requirements(task)
        block_skill_not_authorized(
            task,
            skill_name="loca-stude",
            message="Skill「loca-stude」不在本任务主类授权内。",
        )
        task.refresh_from_db()
        sc_read = short_circuit_unique_auth_block(
            task, skill_name="url-reader", action="read_skill_content"
        )
        sc_exec = short_circuit_unique_auth_block(
            task, skill_name="url-reader", action="execute"
        )
        sc_expand_other = short_circuit_unique_auth_block(
            task, skill_name="url-reader", action="expand"
        )
        sc_expand_same = short_circuit_unique_auth_block(
            task, skill_name="loca-stude", action="expand"
        )
        frozen = (task.facts or {}).get("stage_skill_requirements") or {}
        optional = (task.facts or {}).get("stage_skill_optional") or {}
        self._record(
            "ASUB-V5-converge-no-url-reader-drift",
            task.status == "blocked"
            and sc_read is not None
            and sc_exec is not None
            and sc_expand_other is not None
            and sc_expand_same is None
            and "url-reader" in (sc_read.get("message") or "")
            and "loca-stude" in (sc_read.get("message") or "")
            and bool((task.facts or {}).get("stage_skills_frozen")),
            f"sc_read={bool(sc_read)} sc_expand_other={bool(sc_expand_other)} "
            f"sc_expand_same={sc_expand_same} frozen={frozen} optional={optional}",
        )

    def test_v6_recovery_log_only_on_advance(self):
        from orchestrator_integration.execution_loop_control import (
            block_skill_not_authorized,
        )
        from orchestrator_integration.runtime.task_store import TaskStore

        task = self._task(status="blocked")
        block_skill_not_authorized(task, skill_name="playwright-skill")
        task.refresh_from_db()
        out = TaskStore().apply_resume_scope(
            task,
            goal="继续",
            relation="continue",
            continue_like=True,
            auth_scope={},
            commission=None,
        )
        out.refresh_from_db()
        recovery = (out.facts or {}).get("last_blocker_recovery") or {}
        self._record(
            "ASUB-V6-recovery-not-fake-success",
            out.status == "blocked"
            and recovery.get("advanced") is not True
            and recovery.get("action") == "keep_blocked"
            and bool(recovery.get("public_task_id"))
            and out.current_stage == "fetch_conditions"
            and int((out.budget or {}).get("completed_business_steps") or 0) == 0,
            f"status={out.status} recovery={recovery}",
        )

    def test_v4_stall_deduped(self):
        from orchestrator_integration.execution_loop_control import (
            apply_loop_block,
            persist_stage_skill_requirements,
        )

        task = self._task()
        persist_stage_skill_requirements(task)
        d = {
            "block": True,
            "blocker_code": "fetch_conditions_stall",
            "wait_kind": "fetch_conditions_stall",
            "reasons": ["条件检索停滞"],
            "recovery": "转入 check_executable 或报告缺口",
        }
        a1 = apply_loop_block(task, d)
        a2 = apply_loop_block(task, d)
        task.refresh_from_db()
        unique = (task.facts or {}).get("unique_blocker") or {}
        codes = [
            str((b or {}).get("blocker_code") or "")
            for b in ((getattr(task, "acceptance", None) or {}).get("blockers") or [])
            if isinstance(b, dict)
        ]
        # 缺下一阶段 Skill 时：根因提升为授权阻塞，stall 仅作停止条件；二次 apply 去重挂接
        self._record(
            "ASUB-V4-stall-dedupe",
            a1.get("blocker_code") == "waiting_skill_authorization"
            and unique.get("blocker_code") == "waiting_skill_authorization"
            and unique.get("stop_condition") == "fetch_conditions_stall"
            and a2.get("deduped") is True
            and codes.count("waiting_skill_authorization") == 1
            and codes.count("fetch_conditions_stall") == 1,
            f"a1={a1.get('action')}/{a1.get('blocker_code')} "
            f"a2={a2.get('action')} unique={unique.get('blocker_code')} "
            f"stop={unique.get('stop_condition')} codes={codes}",
        )
