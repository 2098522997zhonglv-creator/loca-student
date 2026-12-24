"""AgentTask 持久化读写（无决策）。"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from django.utils import timezone

OPEN_STATUSES = (
    "queued",
    "pending",
    "running",
    "awaiting_approval",
    "blocked",
    "paused",
    "cancelling",
)
TERMINAL_STATUSES = frozenset({"cancelled", "completed", "failed"})


def _new_public_id() -> str:
    return uuid.uuid4().hex[:16]


def _extract_url(text: str) -> str:
    import re

    m = re.search(r"https?://[^\s]+", text or "", re.I)
    return m.group(0) if m else ""


class TaskStore:
    """会话维度的任务查询与写入。"""

    def open_queryset(self, session):
        from orchestrator_integration.models import AgentTask

        return AgentTask.objects.filter(session=session, status__in=OPEN_STATUSES)

    def resolve_existing(
        self, session, *, resume_task_id: str = ""
    ) -> Tuple[Any, Optional[Any], int]:
        """返回 (existing_open_or_none, terminal_if_resume_hit, executable_open_count)。"""
        from orchestrator_integration.models import AgentTask
        from orchestrator_integration.turn_context import (
            _task_to_prior,
            executable_open_tasks,
        )

        open_qs = self.open_queryset(session)
        rows = list(open_qs.order_by("-updated_at"))
        executable = executable_open_tasks(
            [_task_to_prior(row) for row in rows]
        )
        executable_ids = {item.task_pk for item in executable}
        open_count = len(executable_ids)
        existing = None
        terminal = None
        if resume_task_id:
            existing = (
                next(
                    (row for row in rows if str(row.public_task_id) == str(resume_task_id)),
                    None,
                )
                or AgentTask.objects.filter(
                    pk=resume_task_id, status__in=OPEN_STATUSES
                ).first()
            )
            if existing is None:
                terminal = (
                    AgentTask.objects.filter(public_task_id=resume_task_id).first()
                    or AgentTask.objects.filter(pk=resume_task_id).first()
                )
                if terminal is not None and str(terminal.status) not in TERMINAL_STATUSES:
                    terminal = None
        else:
            # Prefer the most recent actionable task. A newer KB-only shell
            # must not mask the single resumable browser/test task.
            existing = next(
                (row for row in rows if int(row.pk) in executable_ids),
                rows[0] if rows else None,
            )
        return existing, terminal, open_count

    def lookup_resume_target(
        self,
        public_task_id: str,
        *,
        session_id: str,
        user_id: int,
    ) -> Dict[str, Any]:
        """创建新任务前解析用户指定的 task_id。不匹配时不返回可创建的任务。"""
        from orchestrator_integration.models import AgentTask
        from orchestrator_integration.turn_context import resume_binding_error

        requested = str(public_task_id or "").strip()
        task = (
            AgentTask.objects.filter(public_task_id=requested)
            .select_related("session")
            .first()
        )
        error = resume_binding_error(
            task, session_id=session_id or "", user_id=int(user_id or 0)
        )
        resolved = ""
        if not error and task is not None:
            resolved = str(task.public_task_id or "")
        return {
            "ok": not error,
            "requested_task_id": requested,
            "resolved_task_id": resolved,
            "error": error,
            "task_pk": getattr(task, "pk", None) if not error else None,
        }

    def mark_ambiguous(self, task, *, open_count: int) -> Any:
        if task is None:
            return None
        scope = dict(task.task_scope or {})
        scope["ambiguous_resume"] = True
        scope["open_task_count"] = open_count
        task.task_scope = scope
        task.save(update_fields=["task_scope", "updated_at"])
        return task

    def apply_resume_scope(
        self,
        task,
        *,
        goal: str,
        relation: str,
        continue_like: bool,
        auth_scope: Optional[Dict[str, Any]],
        commission,
    ) -> Any:
        """续跑路径：写 scope / 合并授权 / 预算续额（不含租约）。"""
        from orchestrator_integration.turn_context import (
            TURN_CONTINUE,
            TURN_CORRECT,
            TURN_SUPPLEMENT,
            extract_constraint_patch,
        )

        # 延迟导入避免循环
        from orchestrator_integration.agent_runtime import (
            apply_goal_correction,
            topup_budget_for_user_continuation,
        )

        scope = dict(task.task_scope or {})
        scope.pop("ambiguous_resume", None)
        if not scope.get("raw_goal"):
            scope["raw_goal"] = task.goal or ""
        msg = (goal or "")[:2000]
        if relation == TURN_CORRECT:
            apply_goal_correction(task, msg)
            scope = dict(task.task_scope or {})
            scope["correction_message"] = msg
        elif relation == TURN_SUPPLEMENT or (
            not continue_like and relation != TURN_CONTINUE
        ):
            scope["supplement_message"] = msg
            constraints = dict(scope.get("constraints") or {})
            constraints.update(extract_constraint_patch(msg))
            if constraints:
                scope["constraints"] = constraints
        else:
            scope["continue_message"] = msg
            constraints = dict(scope.get("constraints") or {})
            constraints.update(extract_constraint_patch(msg))
            if constraints:
                scope["constraints"] = constraints
        task.task_scope = scope
        if auth_scope:
            # 阶段3：继续不静默扩权；新 allow 进入 pending
            try:
                from orchestrator_integration.task_orchestrator.tool_auth_orchestration import (
                    merge_auth_scope_for_continue,
                )

                prior_auth = dict(task.auth_scope or {})
                task.auth_scope = merge_auth_scope_for_continue(
                    prior_auth,
                    auth_scope,
                    require_l3_for_new_allows=True,
                )
                try:
                    from orchestrator_integration.production_observability import (
                        audit_auth_changed,
                    )

                    audit_auth_changed(
                        task,
                        prior_scope=prior_auth,
                        new_scope=task.auth_scope,
                        source="continue_merge",
                    )
                except Exception:
                    pass
            except Exception:
                merged = dict(task.auth_scope or {})
                allow = set(merged.get("allow_actions") or [])
                deny = set(merged.get("deny_actions") or [])
                allow |= set(auth_scope.get("allow_actions") or [])
                deny |= set(auth_scope.get("deny_actions") or [])
                allow -= deny
                merged["allow_actions"] = sorted(allow)
                merged["deny_actions"] = sorted(deny)
                for k, v in auth_scope.items():
                    if k not in {"allow_actions", "deny_actions"} and k not in merged:
                        merged[k] = v
                task.auth_scope = merged
        pb_id = ""
        if commission is not None:
            pb_id = str(getattr(commission, "playbook_id", "") or "")
        topup = topup_budget_for_user_continuation(task, playbook_id=pb_id)
        if topup.get("tool_topup") or topup.get("token_topup"):
            scope = dict(task.task_scope or {})
            scope["continuation_budget_topup"] = topup
            task.task_scope = scope
        # 阶段2：续跑时落盘 resume_plan，供提示词与防重放使用
        try:
            from orchestrator_integration.resume_execution import (
                build_resume_plan,
                format_resume_plan_hint,
            )
            from orchestrator_integration.agent_runtime import append_event

            plan = build_resume_plan(task)
            facts = dict(task.facts or {})
            struct_before = (
                facts.get("structured_results")
                if isinstance(facts.get("structured_results"), dict)
                else {}
            )
            facts["resume_progress_before"] = int(
                struct_before.get("checkpoint_passed")
                or (task.budget or {}).get("completed_business_steps")
                or 0
            )
            # 用户续跑：重置无证据墙钟，避免隔夜空档在首个工具立刻触发
            # no_evidence_progress（即使尚无 unique_blocker 也要重置）
            try:
                from orchestrator_integration.execution_loop_control import (
                    reset_evidence_progress_clock,
                )

                facts = reset_evidence_progress_clock(facts)
            except Exception:
                facts["tools_since_evidence_progress"] = 0
                facts["same_call_no_evidence"] = {}
            blocker = dict(facts.get("unique_blocker") or {})
            if (
                facts.get("captcha_wait")
                or str(blocker.get("blocker_code") or "") == "waiting_user_captcha"
            ):
                # 用户已经回来继续这一登录步。停环标记清掉。
                # 登录页还在则原地填写；页已丢则允许重新打开或登录。
                facts["halt_agent_loop"] = False
                facts.pop("halt_agent_loop_reason", None)
                wait = dict(facts.get("captcha_wait") or {})
                page_lost = False
                try:
                    from orchestrator_integration.builtin_tools.persistent_playwright import (
                        captcha_browser_page_lost,
                    )

                    page_lost = captcha_browser_page_lost(facts)
                except Exception:
                    page_lost = False
                wait["page_lost"] = bool(page_lost)
                wait["resume_in_place"] = not bool(page_lost)
                wait["resume_submitted"] = False
                facts["captcha_wait"] = wait
                if page_lost:
                    facts["session_login_required"] = True
                if str(blocker.get("blocker_code") or "") == "waiting_user_captcha":
                    facts.pop("unique_blocker", None)
                if str(getattr(task, "status", "") or "") in {"blocked", "paused"}:
                    task.status = "running"
                    task.error_message = ""
                plan["hint"] = format_resume_plan_hint(
                    {
                        "must_reconcile": plan.get("must_reconcile"),
                        "completed_steps": plan.get("completed_steps") or [],
                        "uncertain_steps": plan.get("uncertain_steps") or [],
                        "remaining_stages": plan.get("remaining_stages") or [],
                        "side_effect_idempotency_keys": plan.get(
                            "side_effect_idempotency_keys"
                        )
                        or [],
                        "frozen_query_target": plan.get("frozen_query_target") or {},
                        "captcha_wait": facts.get("captcha_wait") or {},
                        "write_ledger": facts.get("write_ledger") or [],
                        "session_login_required": bool(
                            facts.get("session_login_required")
                        ),
                    }
                )
            facts["resume_plan"] = {
                "must_reconcile": plan.get("must_reconcile"),
                "completed_count": len(plan.get("completed_steps") or []),
                "uncertain_count": len(plan.get("uncertain_steps") or []),
                "remaining_stages": plan.get("remaining_stages") or [],
                "side_effect_keys": plan.get("side_effect_idempotency_keys") or [],
                "hint": plan.get("hint") or "",
            }
            # 续跑恢复：不限 blocked——halt/粘滞常留在 running|awaiting_approval
            recovery = {"ok": True, "action": "no_blocker", "advanced": False}
            _status_now = str(getattr(task, "status", "") or "")
            _blocker_code = str(blocker.get("blocker_code") or "")
            _wait_kind = str(
                blocker.get("wait_kind") or blocker.get("stop_condition") or ""
            )
            _stall_codes = {
                "no_business_progress_threshold",
                "same_stage_no_progress",
                "prep_stall",
                "no_evidence_progress",
                "same_call_no_evidence",
                "no_progress_wall_clock",
                "probe_without_case_completion",
                "tools_per_case_cap",
                "missing_evidence",
                "evidence_gate_failed",
                "degraded_draft",
                "draft_human_handoff",
                "identical_failure_cap",
                "list_query_failed",
                "module_case_coverage_incomplete",
                # 无执行器误标 / 旧断言粘滞：续跑须清，否则一步 KB 后硬停
                "assertion_failed",
                # 助手甩执行 / 预算耗尽：用户「继续」必须清粘滞，不能 keep_blocked
                "assistant_deferred_executor_mount",
                "execution_budget_exhausted_no_progress",
            }
            _tools_since = int(facts.get("tools_since_business_progress") or 0)
            _stage_since = int(facts.get("tools_since_stage_progress") or 0)
            _needs_stall_clear = (
                _blocker_code in _stall_codes
                or _wait_kind in _stall_codes
                or (
                    bool(facts.get("halt_agent_loop"))
                    and _blocker_code in (_stall_codes | {""})
                )
                or _tools_since >= 8
                or _stage_since >= 8
            )
            _should_recover = bool(facts.get("unique_blocker")) or _needs_stall_clear
            if _should_recover and _status_now in {
                "blocked",
                "paused",
                "awaiting_approval",
                "running",
                "cancelling",
            }:
                try:
                    from orchestrator_integration.execution_loop_control import (
                        attempt_blocker_recovery,
                        _clear_no_progress_stall_on_resume,
                    )

                    # 无 unique_blocker 但计数已超阈：直接清粘滞（避免一步再拦）
                    if (
                        not facts.get("unique_blocker")
                        and _needs_stall_clear
                        and _status_now
                        in {"running", "awaiting_approval", "cancelling"}
                    ):
                        recovery = _clear_no_progress_stall_on_resume(
                            task,
                            stage=str(getattr(task, "current_stage", "") or ""),
                            code="no_business_progress_threshold",
                        )
                    else:
                        recovery = attempt_blocker_recovery(task)
                    try:
                        from orchestrator_integration.turn_context import (
                            looks_like_login_captcha_screenshot_ask,
                        )

                        _shot_ask = looks_like_login_captcha_screenshot_ask(msg)
                    except Exception:
                        _shot_ask = False
                    _keep_code = str(
                        (recovery or {}).get("blocker_code")
                        or blocker.get("blocker_code")
                        or ""
                    )
                    # 用户要登录验证码截图：business_steps_incomplete 不得 keep_blocked
                    # 把截图请求直接打回任务卡。缺 Skill / 详情上限仍保持阻塞。
                    if (
                        _shot_ask
                        and (recovery or {}).get("action") == "keep_blocked"
                        and _keep_code
                        not in {
                            "waiting_skill_authorization",
                            "detail_read_limit",
                        }
                    ):
                        recovery = _clear_no_progress_stall_on_resume(
                            task,
                            stage=str(
                                getattr(task, "current_stage", "") or ""
                            ),
                            code=_keep_code or "business_steps_incomplete",
                        )
                    # recovery 会 _save_facts，可能丢掉上面刚写的 resume_plan
                    prior_plan = dict(facts.get("resume_plan") or {})
                    facts = dict(task.facts or {})
                    rp = dict(facts.get("resume_plan") or prior_plan or {})
                    facts["last_blocker_recovery"] = {
                        "action": recovery.get("action"),
                        "advanced": bool(recovery.get("advanced")),
                        "blocker_code": recovery.get("blocker_code") or "",
                        "stage": recovery.get("stage")
                        or getattr(task, "current_stage", ""),
                        "message": (recovery.get("message") or "")[:400],
                        "public_task_id": getattr(task, "public_task_id", "")
                        or "",
                        "task_pk": getattr(task, "pk", None),
                        "from_status": _status_now,
                    }
                    if recovery.get("advanced"):
                        rp["hint"] = (
                            recovery.get("message")
                            or "阶段已真实推进；勿再重复条件检索。"
                        )
                        rp["stage_advanced"] = True
                        rp["to_stage"] = recovery.get("stage")
                    else:
                        rp["hint"] = (
                            recovery.get("message")
                            or recovery.get("recovery")
                            or rp.get("hint")
                            or ""
                        )
                        rp["stage_advanced"] = False
                    if recovery.get("session_login_required") is False:
                        rp["session_login_required"] = False
                        rp["stall_cleared"] = recovery.get("action") in {
                            "cleared_stall",
                            "advanced",
                        }
                    elif recovery.get("session_login_required") or recovery.get(
                        "action"
                    ) in {"cleared_stall", "advanced"}:
                        rp["session_login_required"] = True
                        rp["stall_cleared"] = recovery.get("action") in {
                            "cleared_stall",
                            "advanced",
                        }
                    facts["resume_plan"] = rp
                    try:
                        from orchestrator_integration.preview_entry import (
                            apply_forced_preview_on_resume,
                        )

                        # 「继续」清粘滞后仍保留入口封锁，并把点预览写入 hint
                        facts = apply_forced_preview_on_resume(facts)
                    except Exception:
                        pass
                    try:
                        from orchestrator_integration.execute_step_ledger import (
                            apply_pending_queue_on_resume,
                            sync_execute_ledger_from_discovery,
                        )

                        facts = sync_execute_ledger_from_discovery(facts)
                        facts = apply_pending_queue_on_resume(facts)
                    except Exception:
                        pass
                except Exception:
                    recovery = {
                        "ok": False,
                        "action": "keep_blocked",
                        "advanced": False,
                    }
            task.facts = facts
            # 仅当阶段真实推进才记「恢复成功」；无唯一阻塞的续跑不算恢复成功
            _sess = ""
            try:
                _sess = str(
                    getattr(getattr(task, "session", None), "session_id", "") or ""
                )
            except Exception:
                _sess = ""
            _pid = str(getattr(task, "public_task_id", "") or "")
            _pk = getattr(task, "pk", None)
            import logging as _logging

            _log = _logging.getLogger("orchestrator_integration")
            _resume_statuses = {
                "blocked",
                "paused",
                "awaiting_approval",
                "running",
                "cancelling",
            }
            if (
                task.status in _resume_statuses
                and recovery.get("advanced") is True
            ):
                task.status = "running"
                task.error_message = ""
                _log.info(
                    "blocker_recovery SUCCEEDED public_task_id=%s task_pk=%s "
                    "session_id=%s action=%s stage=%s→%s from_status=%s",
                    _pid,
                    _pk,
                    _sess,
                    recovery.get("action"),
                    recovery.get("from_stage") or "",
                    recovery.get("stage") or getattr(task, "current_stage", ""),
                    _status_now,
                )
            elif (
                task.status in _resume_statuses
                and recovery.get("action") == "cleared_stall"
                and not (facts.get("unique_blocker") or {})
            ):
                # 无进展粘滞已清：允许续跑；强制补登写在 resume_plan.hint
                task.status = "running"
                task.error_message = ""
                plan = dict(facts.get("resume_plan") or {})
                plan["hint"] = recovery.get("message") or plan.get("hint") or ""
                plan["session_login_required"] = (
                    recovery.get("session_login_required") is not False
                )
                plan["stall_cleared"] = True
                facts["resume_plan"] = plan
                task.facts = facts
                _log.info(
                    "blocker_recovery CLEARED_STALL public_task_id=%s task_pk=%s "
                    "session_id=%s stage=%s session_login_required=%s "
                    "from_status=%s",
                    _pid,
                    _pk,
                    _sess,
                    getattr(task, "current_stage", ""),
                    int(bool(plan.get("session_login_required"))),
                    _status_now,
                )
            elif (
                task.status in {"blocked", "paused", "awaiting_approval"}
                and not (facts.get("unique_blocker") or {})
                and recovery.get("action") == "no_blocker"
            ):
                # 无唯一阻塞码：允许续跑，但日志不得写「恢复成功」
                task.status = "running"
                _log.info(
                    "blocker_recovery RESUME_NO_UNIQUE_BLOCKER public_task_id=%s "
                    "task_pk=%s session_id=%s status→running stage=%s "
                    "(not a stage-advance recovery)",
                    _pid,
                    _pk,
                    _sess,
                    getattr(task, "current_stage", ""),
                )
            elif recovery.get("action") == "keep_blocked" and (
                facts.get("unique_blocker") or {}
            ):
                # 租约已把 blocked 改成 running。阻塞未解除时写回 blocked，
                # 避免 keep_blocked 短路看不到 blocked，模型再跑一步后被残留 halt 停住。
                if str(task.status or "") != "blocked":
                    task.status = "blocked"
                _log.info(
                    "blocker_recovery KEEP_BLOCKED public_task_id=%s task_pk=%s "
                    "session_id=%s action=%s advanced=%s status=%s stage=%s "
                    "from_status=%s",
                    _pid,
                    _pk,
                    _sess,
                    recovery.get("action"),
                    bool(recovery.get("advanced")),
                    task.status,
                    getattr(task, "current_stage", ""),
                    _status_now,
                )
            elif task.status in {"blocked", "paused"}:
                _log.info(
                    "blocker_recovery NOT_ADVANCED public_task_id=%s task_pk=%s "
                    "session_id=%s action=%s advanced=%s status=%s stage=%s",
                    _pid,
                    _pk,
                    _sess,
                    recovery.get("action"),
                    bool(recovery.get("advanced")),
                    task.status,
                    getattr(task, "current_stage", ""),
                )
            append_event(
                task,
                "resume_plan",
                status=task.status,
                payload={
                    **(facts.get("resume_plan") or {}),
                    "blocker_recovery": facts.get("last_blocker_recovery") or {},
                    "public_task_id": _pid,
                    "task_pk": _pk,
                    "session_id": _sess,
                    "recovery_advanced": bool(recovery.get("advanced")),
                },
            )
        except Exception:
            pass
        try:
            from orchestrator_integration.runtime.resume_policy import (
                evaluate_resume_execution,
            )

            facts = dict(task.facts or {})
            policy = evaluate_resume_execution(task, user_continue=True)
            facts["resume_policy"] = policy
            budget = dict(task.budget or {})
            budget["resume_count"] = int(budget.get("resume_count") or 0) + 1
            task.budget = budget
            facts["resume_count"] = budget["resume_count"]
            task.facts = facts
        except Exception:
            pass
        from orchestrator_integration.runtime.execution_ownership import cas_update_task

        owner = str(getattr(task, "lease_owner", "") or "")
        saved = cas_update_task(
            task,
            holder=owner,
            require_holder=bool(owner),
            task_scope=task.task_scope,
            auth_scope=task.auth_scope,
            budget=task.budget,
            facts=task.facts,
            max_steps=task.max_steps,
            lease_expires_at=task.lease_expires_at,
            status=task.status,
            error_message=task.error_message,
        )
        if not saved:
            try:
                task.refresh_from_db()
            except Exception:
                pass
        return task

    def create_running_task(
        self,
        *,
        session,
        user,
        project_id: Optional[int],
        goal: str,
        commission,
        auth_scope: Optional[Dict[str, Any]],
        stage_plan: Optional[List[Dict[str, Any]]],
        lease_owner: str,
        config_overrides: Optional[Dict[str, Any]],
        default_budget: Dict[str, Any],
    ) -> Any:
        from orchestrator_integration.models import AgentTask, AgentBlackboard
        from orchestrator_integration.task_execution_config import (
            budget_from_effective,
            build_effective_config,
            validate_config_overrides,
        )
        from orchestrator_integration.agent_runtime import append_event

        now = timezone.now()
        stages = stage_plan or []
        ov: Dict[str, Any] = {}
        if config_overrides:
            checked = validate_config_overrides(
                config_overrides if isinstance(config_overrides, dict) else {}
            )
            if checked.get("ok"):
                ov = checked.get("overrides") or {}
        effective = build_effective_config(
            stage_plan=stages,
            auth_scope=auth_scope or {},
            commission=commission,
            overrides=ov,
        )
        try:
            from orchestrator_integration.message_locale import infer_response_locale

            explicit_locale = ""
            if isinstance(ov, dict):
                explicit_locale = str(ov.get("response_locale") or "")
            budget_locale = infer_response_locale(goal or "", explicit=explicit_locale)
            effective["response_locale"] = budget_locale
        except Exception:
            effective.setdefault("response_locale", "auto")
        budget = budget_from_effective(effective)
        budget["response_locale"] = effective.get("response_locale", "auto")
        for k, v in (default_budget or {}).items():
            budget.setdefault(k, v)
        public_id = getattr(commission, "task_id", None) or _new_public_id()
        current_stage = stages[0]["stage_id"] if stages else ""
        merged_auth = dict(auth_scope or {})
        merged_auth.update(effective.get("auth_scope") or {})
        initial_facts: Dict[str, Any] = {}
        try:
            from orchestrator_integration.target_module_resolution import (
                resolve_target_module,
                seed_pinned_module,
            )

            initial_facts = seed_pinned_module(
                {},
                resolve_target_module(
                    goal or "", session=session, project_id=project_id
                ),
            )
            _pin = (
                (initial_facts.get("plan_inputs") or {}).get("target_module")
                if isinstance(initial_facts.get("plan_inputs"), dict)
                else None
            )
            if isinstance(_pin, dict) and (
                _pin.get("module_id") or _pin.get("needs_confirmation")
            ):
                import logging as _logging

                _logging.getLogger("orchestrator_integration").info(
                    "plan_input target_module module_id=%s source=%s inherited=%s "
                    "needs_confirmation=%s conflict=%s",
                    _pin.get("module_id"),
                    _pin.get("source"),
                    _pin.get("inherited"),
                    _pin.get("needs_confirmation"),
                    _pin.get("conflict") or "",
                )
        except Exception:
            initial_facts = {}
        if merged_auth.get("readonly_verify") or merged_auth.get("forbid_case_execution"):
            initial_facts["readonly_verify"] = True
        task = AgentTask.objects.create(
            session=session,
            project_id=project_id,
            user=user,
            public_task_id=public_id,
            goal=goal or "",
            status="running",
            max_steps=int(
                budget.get("max_tool_actions") or budget.get("max_tool_steps") or 28
            ),
            plan_version=1,
            current_stage=current_stage,
            stage_plan=stages,
            auth_scope=merged_auth,
            task_scope={
                "target_url": _extract_url(goal),
                "raw_goal": (goal or "")[:2000],
                "config_hash": budget.get("config_hash", ""),
                "schema_version": budget.get("schema_version", 1),
            },
            budget=budget,
            facts=initial_facts,
            lease_owner=lease_owner,
            lease_expires_at=now + timedelta(minutes=15),
            version=1,
        )
        AgentBlackboard.objects.get_or_create(task=task)
        append_event(
            task,
            "task_started",
            status="running",
            payload={"goal": task.goal[:500], "stage": current_stage},
        )
        return task
