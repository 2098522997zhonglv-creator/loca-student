"""元工具：Escape Hatch / 降级草稿说明（逃生舱，限 1 次扩权）。"""

from __future__ import annotations

import json
import logging
import re
from typing import Optional

from langchain_core.tools import tool as langchain_tool

logger = logging.getLogger("orchestrator_integration")


def get_meta_tools() -> list:
    """挂载到小工具面：允许申请辅类扩展，禁止无限扩权。"""

    @langchain_tool
    def request_tool_expansion(skill_name: str, reason: str = "") -> str:
        """启用备用能力或（旧路径）申请辅类扩展。

        新编排路径（task-orchestrator）：在已有授权内自动启用二层备用，不向用户扩权。
        旧路径：Escape Hatch，每任务最多 1 次，skill 须在辅类清单内。

        Args:
            skill_name: 要启用的备用 / 辅类 Skill 名
            reason: 简短原因（主工具失败、缺条件、核验等）
        """
        from orchestrator_integration.telemetry_context import get_telemetry_context
        from orchestrator_integration.tool_telemetry import record_tool_telemetry

        ctx = get_telemetry_context()
        commission = ctx.commission

        # 唯一授权阻塞未解除时：禁止改道申请其它 Skill（防 loca-stude→url-reader 漂移）
        try:
            from orchestrator_integration.execution_loop_control import (
                short_circuit_unique_auth_block,
            )
            from orchestrator_integration.models import AgentTask

            task = None
            if getattr(ctx, "runtime_task_id", None):
                task = AgentTask.objects.filter(pk=ctx.runtime_task_id).first()
            sc = short_circuit_unique_auth_block(
                task, skill_name=skill_name or "", action="expand"
            )
            if sc:
                record_tool_telemetry(
                    zone=ctx.zone,
                    playbook=ctx.playbook,
                    tool_name="request_tool_expansion",
                    skill_name=skill_name,
                    success=False,
                    error_kind="unique_auth_block",
                    attribution="planning",
                    tools_mounted=ctx.tools_mounted,
                    session_id=ctx.session_id,
                    user_id=ctx.user_id,
                )
                return json.dumps(
                    {
                        "status": "denied",
                        "reason": "waiting_skill_authorization",
                        "root_cause": "waiting_skill_authorization",
                        "skill_name": sc.get("skill_name") or "",
                        "requested": skill_name,
                        "message": sc.get("message"),
                        "recovery": sc.get("recovery"),
                        "converge": True,
                        "public_task_id": getattr(task, "public_task_id", "")
                        if task is not None
                        else "",
                        "task_pk": getattr(task, "pk", None) if task is not None else None,
                    },
                    ensure_ascii=False,
                )
        except Exception as gate_err:
            logger.debug("expansion unique-block gate skipped: %s", gate_err)

        # 新编排路径：request_tool_expansion 适配为二层自动启用（不另维护 Escape 授权）
        orch = getattr(ctx, "orchestrator_mount", None)
        if orch is not None:
            from orchestrator_integration.task_orchestrator.runtime_bridge import (
                try_activate_fallback_from_expansion,
            )

            ok, detail, new_mount = try_activate_fallback_from_expansion(
                orch, skill_name, reason=reason or ""
            )
            record_tool_telemetry(
                zone=ctx.zone,
                playbook=ctx.playbook,
                tool_name="request_tool_expansion",
                skill_name=skill_name,
                success=ok,
                error_kind="" if ok else "fallback_denied",
                attribution="planning",
                tools_mounted=ctx.tools_mounted,
                session_id=ctx.session_id,
                user_id=ctx.user_id,
            )
            if ok:
                allow = set(getattr(new_mount, "skill_allowlist", None) or []) | {
                    skill_name
                }
                persisted = {"ok": True, "retry_blocked_step": False, "allowed_skills": sorted(allow)}
                task = None
                try:
                    from orchestrator_integration.models import AgentTask
                    from orchestrator_integration.task_orchestrator.tool_auth_orchestration import (
                        persist_granted_skills,
                    )

                    if getattr(ctx, "runtime_task_id", None):
                        task = AgentTask.objects.filter(
                            pk=ctx.runtime_task_id
                        ).first()
                    if task is not None:
                        persisted = persist_granted_skills(
                            task, allow | {skill_name}, commission=commission
                        )
                        allow = set(persisted.get("allowed_skills") or allow)
                except Exception as persist_err:
                    logger.warning(
                        "[request_tool_expansion] persist grant failed: %s",
                        persist_err,
                    )
                    persisted = {"ok": False, "reason": "persist_failed"}
                if task is not None and not persisted.get("ok"):
                    return json.dumps(
                        {
                            "status": "denied",
                            "layer": 2,
                            "reason": persisted.get("reason") or "persist_failed",
                            "skill_name": skill_name,
                            "message": "授权未能写入任务记录，未更新内存授权。",
                            "retry_blocked_step": False,
                        },
                        ensure_ascii=False,
                    )
                ctx.orchestrator_mount = new_mount
                # 并入而非覆盖：保留已有主类/获批 Skill
                ctx.granted_skills = set(ctx.granted_skills or []) | allow
                if commission is not None:
                    try:
                        if hasattr(commission, "grant_skills"):
                            allow = set(commission.grant_skills(allow) or allow)
                        else:
                            commission.granted_auxiliary = set(
                                commission.granted_auxiliary or []
                            ) | {skill_name}
                            commission.primary_skills = frozenset(
                                set(commission.primary_skills or []) | allow
                            )
                            allow = set(commission.effective_allowlist() or allow)
                    except Exception:
                        pass
                # 同轮重绑定：落库成功后再更新 commission / mount
                try:
                    from orchestrator_integration.task_orchestrator.node_runtime import (
                        apply_remount_to_context,
                    )

                    apply_remount_to_context(allow | {skill_name})
                    allow = set(ctx.granted_skills or []) | allow | {skill_name}
                except Exception as remount_err:
                    logger.warning(
                        "[request_tool_expansion] remount failed: %s",
                        remount_err,
                    )
                retry = bool(persisted.get("retry_blocked_step"))
                if task is None:
                    retry = True
                logger.info(
                    "[request_tool_expansion] orch L2 skill=%s reason=%s allow=%s retry=%s",
                    skill_name,
                    (reason or "")[:120],
                    sorted(allow),
                    retry,
                )
                note = (
                    "二层备用已写入任务有效授权；请立即重试刚才被拦截的 "
                    "read_skill_content / execute_skill_script 步骤，"
                    "无需用户发送「继续」。"
                    if retry
                    else (
                        "授权已落库，但当前动作尚不可调用。"
                        "保留原步骤，待 Skill 已安装启用且执行器可调用后再从该步恢复，"
                        "无需重发整个任务。"
                    )
                )
                return json.dumps(
                    {
                        "status": "granted",
                        "layer": 2,
                        "message": detail,
                        "skill_name": skill_name,
                        "effective_allowlist": sorted(allow),
                        "note": note,
                        "retry_blocked_step": retry,
                        "require_user_resend": False,
                    },
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "status": "denied",
                    "layer": 2,
                    "message": detail,
                    "degrade": (
                        "备用能力无法在已有授权内启用。"
                        "若确需超授权动作，请说明对象与影响并等待三层批准；"
                        "禁止换工具绕过拒绝。"
                    ),
                    "skill_name": skill_name,
                },
                ensure_ascii=False,
            )

        if commission is None:
            msg = "当前无任务立项上下文，无法扩权。请在明确任务下重试。"
            record_tool_telemetry(
                zone=ctx.zone,
                tool_name="request_tool_expansion",
                skill_name=skill_name,
                success=False,
                error_kind="no_commission",
                attribution="planning",
            )
            return msg

        # 先确认可授权，落库成功后再改 commission 内存
        name = (skill_name or "").strip()
        preview_ok = bool(name) and (
            name in (commission.primary_skills or [])
            or name in (commission.granted_auxiliary or [])
            or (
                name in (commission.auxiliary_skills or [])
                and commission.can_escape()
            )
        )
        if not preview_ok:
            ok, detail = commission.grant_auxiliary(skill_name)
        else:
            ok, detail = True, f"准备授权「{name}」"
        persisted = {"ok": True, "retry_blocked_step": False}
        task = None
        if ok:
            try:
                from orchestrator_integration.models import AgentTask
                from orchestrator_integration.task_orchestrator.tool_auth_orchestration import (
                    persist_granted_skills,
                )

                if getattr(ctx, "runtime_task_id", None):
                    task = AgentTask.objects.filter(pk=ctx.runtime_task_id).first()
                if task is not None:
                    persisted = persist_granted_skills(
                        task, {name}, commission=None
                    )
                    if not persisted.get("ok"):
                        ok = False
                        detail = "授权未能写入任务记录，未更新内存授权。"
            except Exception as persist_err:
                logger.warning(
                    "[request_tool_expansion] persist escape grant failed: %s",
                    persist_err,
                )
                if task is not None:
                    ok = False
                    detail = "授权未能写入任务记录，未更新内存授权。"
                    persisted = {"ok": False, "reason": "persist_failed"}
        if ok:
            granted_ok, detail = commission.grant_auxiliary(skill_name)
            ok = bool(granted_ok)
        record_tool_telemetry(
            zone=commission.zone_id,
            playbook=commission.playbook_id,
            tool_name="request_tool_expansion",
            skill_name=skill_name,
            success=ok,
            error_kind="" if ok else "escape_denied",
            attribution="planning",
            tools_mounted=ctx.tools_mounted,
            session_id=ctx.session_id,
            user_id=ctx.user_id,
        )
        if ok:
            # 同步 allowlist 到上下文 + 任务持久化，供后续 execute 校验
            allow = commission.effective_allowlist() or set()
            ctx.granted_skills = set(ctx.granted_skills or []) | set(allow)
            try:
                from orchestrator_integration.task_orchestrator.node_runtime import (
                    apply_remount_to_context,
                )

                apply_remount_to_context({skill_name} | set(allow))
                allow = set(ctx.granted_skills or []) | set(allow) | {skill_name}
            except Exception as remount_err:
                logger.warning(
                    "[request_tool_expansion] escape remount failed: %s",
                    remount_err,
                )
            retry = bool(persisted.get("retry_blocked_step"))
            if task is None:
                retry = True
            logger.info(
                "[request_tool_expansion] granted skill=%s task=%s escape=%s reason=%s retry=%s",
                skill_name,
                commission.task_id,
                commission.escape_used,
                (reason or "")[:120],
                retry,
            )
            note = (
                "授权已持久化；请立即重试刚才被拦截的步骤，"
                "无需用户发送「继续」。"
                if retry
                else (
                    "授权已落库，但当前动作尚不可调用。"
                    "保留原步骤，待能力就绪后恢复，无需重发整个任务。"
                )
            )
            return json.dumps(
                {
                    "status": "granted",
                    "message": detail,
                    "skill_name": skill_name,
                    "effective_allowlist": sorted(allow),
                    "escape_used": commission.escape_used,
                    "note": note,
                    "retry_blocked_step": retry,
                    "require_user_resend": False,
                },
                ensure_ascii=False,
            )

        logger.info(
            "[request_tool_expansion] denied skill=%s task=%s detail=%s",
            skill_name,
            commission.task_id,
            detail,
        )
        return json.dumps(
            {
                "status": "denied",
                "message": detail,
                "degrade": (
                    "请停止继续试工具。向用户说明缺口，整理已掌握参数，"
                    "建议人工处理或下一条消息明确授权辅类/写入。"
                ),
                "skill_name": skill_name,
            },
            ensure_ascii=False,
        )

    @langchain_tool
    def assert_task_postcondition(had_unconfirmed_write: bool = False) -> str:
        """对任务退出条件做确定性断言（不靠模型自评）。

        在即将结束回复前调用；失败则应 report_task_blocked 或继续补齐，不得宣称已完成。

        Args:
            had_unconfirmed_write: 本轮是否仍有未确认写入挂起
        """
        from orchestrator_integration.execution_policy import evaluate_post_condition
        from orchestrator_integration.telemetry_context import get_telemetry_context
        from orchestrator_integration.tool_telemetry import record_tool_telemetry

        ctx = get_telemetry_context()
        commission = ctx.commission
        if commission is None:
            return json.dumps(
                {"ok": False, "reasons": ["无任务立项"]}, ensure_ascii=False
            )
        facts: dict = {}
        stage_plan: list = []
        target_url = ""
        auth_scope = {}
        task = getattr(ctx, "task", None)
        if task is None:
            try:
                from orchestrator_integration.models import AgentTask

                if getattr(ctx, "runtime_task_id", None):
                    task = AgentTask.objects.filter(pk=ctx.runtime_task_id).first()
                if task is None and getattr(ctx, "task_id", None):
                    task = AgentTask.objects.filter(task_id=ctx.task_id).first()
            except Exception:
                task = None
        if task is not None:
            # 断言前先从 AgentStep 回填：工具已返回但检查点未入账时复用，禁止为此重查
            try:
                from orchestrator_integration.execute_flow_guard import (
                    backfill_discovery_from_agent_steps,
                )

                backfill_discovery_from_agent_steps(task)
                try:
                    task.refresh_from_db()
                except Exception:
                    pass
            except Exception:
                pass
            facts = dict(getattr(task, "facts", None) or {})
            stage_plan = list(getattr(task, "stage_plan", None) or [])
            auth_scope = dict(getattr(task, "auth_scope", None) or {})
            target_url = str(
                (getattr(task, "task_scope", None) or {}).get("target_url") or ""
            )
            # 只读计划：从任务计划/否认动作推断，避免后置条件误套「必须跑测试」
            plan = (
                facts.get("task_plan")
                if isinstance(facts.get("task_plan"), dict)
                else {}
            )
            node_ids = {
                str(n.get("node_id") or "")
                for n in (plan.get("nodes") or [])
                if isinstance(n, dict)
            }
            readonly_nodes = node_ids and node_ids.issubset(
                {
                    "kb_rules",
                    "query_modules",
                    "query_cases",
                    "query_case_list",
                    "query_case_detail",
                    "verify_ui_coverage",
                    "verify_readonly",
                    "assert_and_deliver",
                    "summarize",
                }
            )
            playbook_now = str(getattr(commission, "playbook_id", "") or "").strip()
            if (
                plan.get("readonly_verify")
                or plan.get("mode") == "readonly"
                or auth_scope.get("readonly_verify")
                or auth_scope.get("forbid_case_execution")
                or "execute_testcase" in (auth_scope.get("deny_actions") or [])
                or readonly_nodes
                or playbook_now == "platform_read"
            ):
                auth_scope["readonly_verify"] = True
                facts.setdefault("readonly_verify", True)
                # 持久化，避免后续轮次再次套用执行门槛
                try:
                    merged_auth = dict(auth_scope)
                    merged_auth["readonly_verify"] = True
                    merged_auth["forbid_case_execution"] = True
                    deny = list(merged_auth.get("deny_actions") or [])
                    for a in ("execute_testcase", "run_testcase"):
                        if a not in deny:
                            deny.append(a)
                    merged_auth["deny_actions"] = deny
                    type(task).objects.filter(pk=task.pk).update(
                        auth_scope=merged_auth
                    )
                    task.auth_scope = merged_auth
                    auth_scope = merged_auth
                except Exception:
                    pass
        verdict = evaluate_post_condition(
            post_condition=commission.post_condition,
            tool_results=list(commission.last_tool_results),
            had_unconfirmed_write=bool(had_unconfirmed_write),
            playbook_id=commission.playbook_id,
            auth_scope=auth_scope,
            target_url=target_url,
            stage_plan=stage_plan,
            facts=facts,
            evidence_epoch=facts.get("evidence_epoch"),
        )
        record_tool_telemetry(
            zone=commission.zone_id,
            playbook=commission.playbook_id,
            tool_name="assert_task_postcondition",
            success=bool(verdict.get("ok")),
            error_kind="" if verdict.get("ok") else "postcondition_failed",
            attribution="" if verdict.get("ok") else "planning",
            session_id=ctx.session_id,
            user_id=ctx.user_id,
        )
        if not verdict.get("ok"):
            try:
                from orchestrator_integration.failure_logging import log_failure_detail

                arts = (verdict.get("lookup_artifacts") or {}) if isinstance(
                    verdict.get("lookup_artifacts"), dict
                ) else {}
                checks = verdict.get("browser_checks") or verdict.get("checks") or {}
                log_failure_detail(
                    kind="postcondition_failed",
                    tool="assert_task_postcondition",
                    task_id=str(
                        getattr(task, "public_task_id", None)
                        or getattr(commission, "task_id", "")
                        or ""
                    ),
                    stage=str(
                        getattr(task, "current_stage", None)
                        or getattr(ctx, "current_stage", "")
                        or ""
                    ),
                    reasons=list(verdict.get("reasons") or []),
                    recovery=str(verdict.get("recovery") or "")[:400],
                    extra={
                        "playbook": commission.playbook_id,
                        "frontend_url": arts.get("frontend_url") or "",
                        "target_url_key": arts.get("target_url_key") or "",
                        "lookup_status": arts.get("status") or "",
                        "browser_checks": checks if isinstance(checks, dict) else str(checks)[:300],
                    },
                )
            except Exception:
                pass
        return json.dumps(verdict, ensure_ascii=False, indent=2)

    @langchain_tool
    def request_executor_heal(
        from_skill: str,
        to_skill: str,
        reason: str = "",
    ) -> str:
        """RC03：在已授权的等价执行器组内有界切换（不扩权、不改 deny）。

        仅当当前执行器不可用且备用在同组且已授权时使用。禁止要求用户改路由话术。
        """
        from orchestrator_integration.action_auth import (
            record_heal_switch,
            resolve_equivalent_executor,
        )
        from orchestrator_integration.models import AgentTask
        from orchestrator_integration.telemetry_context import get_telemetry_context
        from orchestrator_integration.tool_telemetry import record_tool_telemetry

        ctx = get_telemetry_context()
        commission = ctx.commission
        allowed = set()
        if commission is not None:
            allowed = set(commission.effective_allowlist() or set())
        allowed |= set(ctx.granted_skills or set())
        # 与 skill 门禁一致：读任务持久化授权（扩权后同轮/跨轮）
        try:
            if getattr(ctx, "runtime_task_id", None):
                task_for_auth = AgentTask.objects.filter(
                    pk=ctx.runtime_task_id
                ).first()
                if task_for_auth is not None:
                    auth = dict(getattr(task_for_auth, "auth_scope", None) or {})
                    facts = dict(getattr(task_for_auth, "facts", None) or {})
                    allowed |= {
                        str(s).strip()
                        for s in (auth.get("allowed_skills") or [])
                        if s
                    }
                    allowed |= {
                        str(s).strip()
                        for s in (facts.get("granted_auxiliary") or [])
                        if s
                    }
                    allowed |= {
                        str(s).strip()
                        for s in (facts.get("activated_fallbacks") or [])
                        if s
                    }
        except Exception:
            pass
        resolved = resolve_equivalent_executor(
            current=from_skill,
            candidates=[to_skill],
            allowed_skills=allowed,
        )
        if not resolved.get("ok"):
            record_tool_telemetry(
                zone=ctx.zone,
                tool_name="request_executor_heal",
                skill_name=to_skill,
                success=False,
                error_kind="no_authorized_equivalent",
                attribution="planning",
                session_id=ctx.session_id,
                user_id=ctx.user_id,
            )
            return json.dumps(
                {
                    "status": "denied",
                    "message": resolved.get("message"),
                    "hint": "请在已授权能力内重试或 report_task_blocked；禁止让用户重写指令。",
                },
                ensure_ascii=False,
            )
        count = 0
        if ctx.runtime_task_id:
            task = AgentTask.objects.filter(pk=ctx.runtime_task_id).first()
            if task is not None:
                rec = record_heal_switch(
                    task,
                    from_skill=from_skill,
                    to_skill=to_skill,
                    reason=reason or "executor_unavailable",
                )
                count = int(rec.get("count") or 0)
        record_tool_telemetry(
            zone=ctx.zone,
            tool_name="request_executor_heal",
            skill_name=to_skill,
            success=True,
            error_kind="",
            attribution="planning",
            session_id=ctx.session_id,
            user_id=ctx.user_id,
        )
        return json.dumps(
            {
                "status": "switched",
                "from": from_skill,
                "to": to_skill,
                "reason": reason or "equivalent_authorized_executor",
                "heal_switch_count": count,
                "message": f"已切换到已授权等价执行器 {to_skill}（第 {count} 次自愈）。",
            },
            ensure_ascii=False,
        )

    @langchain_tool
    def report_task_blocked(summary: str, missing_capability: str = "") -> str:
        """任务无法由当前工具面完成时的降级出口（草稿/人工托管说明）。

        仅当策略已用尽或确认技术不可达时调用。若你已想出可执行改法（换序/换上传方式），
        必须先同轮继续 execute_skill_script 自愈，禁止用本工具代替「下一步请续跑」。

        Args:
            summary: 已收集的参数与进展摘要
            missing_capability: 缺少的能力/权限说明
        """
        from orchestrator_integration.execute_flow_guard import (
            PREMATURE_BLOCKED_MSG,
            analyze_execute_progress,
            is_premature_blocked,
        )
        from orchestrator_integration.telemetry_context import get_telemetry_context
        from orchestrator_integration.tool_telemetry import record_tool_telemetry

        ctx = get_telemetry_context()
        commission = ctx.commission
        prior = list(getattr(commission, "last_tool_results", None) or []) if commission else []
        # 摘要里常含 case_id / get_testcases，一并计入进展判定
        progress = analyze_execute_progress(
            prior + [summary or "", missing_capability or ""]
        )
        # 只读核验 / 已有列表失败或同类封顶：允许落 blocked，不强迫 execute_testcase
        readonly_verify = False
        _existing_fail_code = ""
        _tro = None
        try:
            from orchestrator_integration.models import AgentTask as _ATRO

            if getattr(ctx, "runtime_task_id", None):
                _tro = _ATRO.objects.filter(pk=ctx.runtime_task_id).first()
            # 查前站已有可信前台 URL：禁止 degraded_draft，强制交付
            if _tro is not None:
                try:
                    from orchestrator_integration.case_run_facts import (
                        module_should_continue_after_case_failure,
                    )

                    _fx_cont = dict(getattr(_tro, "facts", None) or {})
                    _hard = re.search(
                        r"验证码|无法登录|登不进|环境不可达|浏览器不可用",
                        f"{summary or ''} {missing_capability or ''}",
                    )
                    if module_should_continue_after_case_failure(_fx_cont) and not _hard:
                        return json.dumps(
                            {
                                "status": "running",
                                "blocker_code": "",
                                "message": (
                                    "本条用例断言失败已记录。模块还有未跑用例，"
                                    "请继续执行下一条，不要把整张任务停成 blocked。"
                                ),
                            },
                            ensure_ascii=False,
                        )
                except Exception:
                    pass
                try:
                    from orchestrator_integration.goal_artifacts import (
                        evaluate_lookup_artifacts,
                        force_complete_lookup_delivery,
                        is_product_frontend_lookup_goal,
                        propose_storefront_candidate,
                    )

                    _fx_lu = dict(getattr(_tro, "facts", None) or {})
                    _goal_lu = str(
                        _fx_lu.get("goal") or getattr(_tro, "goal", "") or ""
                    )
                    if is_product_frontend_lookup_goal(_goal_lu, _fx_lu):
                        _arts_lu = evaluate_lookup_artifacts(
                            goal=_goal_lu, facts=_fx_lu
                        )
                        _url_lu = str(
                            _arts_lu.get("frontend_url")
                            or propose_storefront_candidate(_goal_lu, _fx_lu)
                            or ""
                        ).strip()
                        if _arts_lu.get("complete") or (
                            _url_lu.startswith("http")
                            and str(_arts_lu.get("target_url_key") or "").lower()
                            in _url_lu.lower()
                        ):
                            _forced_lu = force_complete_lookup_delivery(
                                _tro, _url_lu
                            )
                            _deliver = (
                                _forced_lu.get("frontend_url") or _url_lu
                            )
                            if _forced_lu.get("ok"):
                                record_tool_telemetry(
                                    zone=ctx.zone,
                                    playbook=ctx.playbook,
                                    tool_name="report_task_blocked",
                                    skill_name="",
                                    success=False,
                                    error_kind="lookup_deliver_ready",
                                    attribution="planning",
                                    session_id=ctx.session_id,
                                    user_id=ctx.user_id,
                                )
                                return json.dumps(
                                    {
                                        "status": "rejected",
                                        "error_code": "lookup_deliver_ready",
                                        "ok": True,
                                        "frontend_url": _deliver,
                                        "message": (
                                            "查前站前台地址已核验，禁止 report_task_blocked/"
                                            "degraded_draft。请直接向用户交付该 URL，任务已收口。"
                                        ),
                                        "summary": f"前台地址：{_deliver}",
                                        "lookup_force_delivered": True,
                                        "converge": True,
                                    },
                                    ensure_ascii=False,
                                    indent=2,
                                )
                            # 有候选未核验：拒 degraded_draft，但不伪造成 completed
                            record_tool_telemetry(
                                zone=ctx.zone,
                                playbook=ctx.playbook,
                                tool_name="report_task_blocked",
                                skill_name="",
                                success=False,
                                error_kind="lookup_verify_required",
                                attribution="planning",
                                session_id=ctx.session_id,
                                user_id=ctx.user_id,
                            )
                            return json.dumps(
                                {
                                    "status": "rejected",
                                    "error_code": "lookup_verify_required",
                                    "ok": False,
                                    "frontend_url": _deliver,
                                    "message": (
                                        "禁止 degraded_draft：候选前台已具备，"
                                        "请单次核验该 URL（HTTP/TITLE/H1/截图）后再交付；"
                                        "未核验不得 completed。"
                                    ),
                                    "summary": _forced_lu.get("message")
                                    or f"待核验前台：{_deliver}",
                                    "recovery": _forced_lu.get("recovery") or "",
                                    "lookup_phase": "verify_candidate",
                                    "converge": True,
                                },
                                ensure_ascii=False,
                                indent=2,
                            )
                except Exception:
                    pass
            if _tro is not None:
                _auth = dict(_tro.auth_scope or {})
                _facts_ro = dict(_tro.facts or {})
                _disc_ro = dict(_facts_ro.get("discovery_evidence") or {})
                _uniq_ro = dict(_facts_ro.get("unique_blocker") or {})
                _existing_fail_code = str(
                    _uniq_ro.get("blocker_code")
                    or (
                        "list_query_failed"
                        if _disc_ro.get("list_query_failed")
                        else ""
                    )
                    or (
                        "identical_failure_cap"
                        if int(
                            (_facts_ro.get("identical_failure") or {}).get(
                                "streak"
                            )
                            or 0
                        )
                        >= 2
                        else ""
                    )
                    or ""
                )
                readonly_verify = bool(
                    _auth.get("readonly_verify")
                    or _auth.get("forbid_case_execution")
                    or "execute_testcase" in (_auth.get("deny_actions") or [])
                    or _facts_ro.get("data_conflict")
                    or _disc_ro.get("list_query_failed")
                    or _existing_fail_code
                )
                # 已有浏览器断言/预览证据时，禁止再用 login_ready/execute_step_gate
                # 走 degraded_draft；自动推进 login_ready 并要求继续跑用例
                _miss_gate = f"{summary or ''}\n{missing_capability or ''}"
                _cites_login_gate = bool(
                    re.search(
                        r"(?i)login_ready|execute_step_gate|session_login|"
                        r"callie-us|验证码|重新登录",
                        _miss_gate,
                    )
                )
                _has_browser_progress = bool(
                    _facts_ro.get("playwright_succeeded")
                    or _facts_ro.get("browser_ok")
                    or _facts_ro.get("browser_assertion_progress_at")
                    or re.search(
                        r"(?i)goods-preview|preview_product_id|"
                        r"\"assertions\".*\"passed\"\s*:\s*true|"
                        r"business_check_passed",
                        "\n".join(str(x) for x in prior[-8:]),
                    )
                )
                if (
                    (ctx.zone or "").strip() == "execute"
                    and _cites_login_gate
                    and _has_browser_progress
                ):
                    try:
                        from orchestrator_integration.execute_step_ledger import (
                            mark_login_ready as _mlr_blk,
                        )

                        _fx_adv = _mlr_blk(dict(_facts_ro), ready=True)
                        _fx_adv.pop("session_login_required", None)
                        _uniq_clear = dict(_fx_adv.get("unique_blocker") or {})
                        if str(_uniq_clear.get("blocker_code") or "") in {
                            "degraded_draft",
                            "draft_human_handoff",
                            "execute_step_gate",
                        }:
                            _fx_adv.pop("unique_blocker", None)
                            _fx_adv.pop("halt_agent_loop", None)
                            _fx_adv.pop("halt_agent_loop_reason", None)
                        _tro.facts = _fx_adv
                        type(_tro).objects.filter(pk=_tro.pk).update(
                            facts=_fx_adv
                        )
                    except Exception:
                        pass
                    record_tool_telemetry(
                        zone=ctx.zone,
                        playbook=ctx.playbook,
                        tool_name="report_task_blocked",
                        skill_name="",
                        success=False,
                        error_kind="login_gate_already_satisfied",
                        attribution="planning",
                        session_id=ctx.session_id,
                        user_id=ctx.user_id,
                    )
                    return json.dumps(
                        {
                            "status": "rejected",
                            "error_code": "login_gate_already_satisfied",
                            "ok": False,
                            "message": (
                                "浏览器已有预览/断言证据，禁止再用 login_ready/"
                                "execute_step_gate 做 degraded_draft。"
                                "账本已标 login_ready；请继续跑队列用例并截图交付。"
                            ),
                            "summary": (summary or "").strip()[:2000],
                            "recovery": (
                                "同一轮立刻 playwright 或 execute_testcase 推进"
                                " pending 用例，勿再 report_task_blocked。"
                            ),
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
        except Exception:
            readonly_verify = False
        if (
            (ctx.zone or "").strip() == "execute"
            and is_premature_blocked(progress)
            and not readonly_verify
        ):
            record_tool_telemetry(
                zone=ctx.zone,
                playbook=ctx.playbook,
                tool_name="report_task_blocked",
                skill_name="",
                success=False,
                error_kind="premature_blocked",
                attribution="planning",
                session_id=ctx.session_id,
                user_id=ctx.user_id,
            )
            logger.info(
                "[report_task_blocked] premature reject discovery=%s has_cases=%s",
                progress.get("discovery_hits"),
                progress.get("has_cases"),
            )
            return json.dumps(
                {
                    "status": "rejected",
                    "error_code": "premature_blocked",
                    "message": PREMATURE_BLOCKED_MSG,
                    "summary": (summary or "").strip()[:2000],
                    "missing_capability": (missing_capability or "").strip()[:500],
                    "next": (
                        "UI 有用例 → execute_testcase --wait_result；"
                        "UI 为空 → playwright 按功能步骤实测（可 knowledge_search 取入口 URL）。"
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        record_tool_telemetry(
            zone=ctx.zone,
            playbook=ctx.playbook,
            tool_name="report_task_blocked",
            skill_name="",
            success=True,
            error_kind="degraded_draft",
            attribution="planning",
            session_id=ctx.session_id,
            user_id=ctx.user_id,
        )
        summary_s = (summary or "").strip()[:2000]
        missing_s = (missing_capability or "").strip()[:500]
        # 持久化 blocked + halt，避免聊天写 degraded 而任务卡仍「执行中」
        persist_meta: dict = {"persisted": False}
        try:
            from orchestrator_integration.execution_loop_control import (
                apply_loop_block,
            )
            from orchestrator_integration.models import AgentTask

            task = None
            if getattr(ctx, "runtime_task_id", None):
                task = AgentTask.objects.filter(pk=ctx.runtime_task_id).first()
            if task is not None:
                from django.utils import timezone as _tz

                # 终态/取消中也强制落 blocked，保证报告与任务卡同源
                st_now = str(getattr(task, "status", "") or "")
                if st_now in {"cancelled", "cancelling", "completed", "failed"}:
                    try:
                        type(task).objects.filter(pk=task.pk).update(
                            status="blocked",
                            updated_at=_tz.now(),
                        )
                        task.status = "blocked"
                    except Exception:
                        task.status = "blocked"
                # 优先沿用已有业务失败根因；勿把 list_query_failed 盖成 degraded_draft
                _facts_blk = dict(getattr(task, "facts", None) or {})
                _disc_blk = dict(_facts_blk.get("discovery_evidence") or {})
                _uniq_blk = dict(_facts_blk.get("unique_blocker") or {})
                _ident_blk = dict(_facts_blk.get("identical_failure") or {})
                _biz_failed = (
                    str(_facts_blk.get("business_check_status") or "").lower()
                    == "failed"
                    or str(
                        _facts_blk.get("business_check_reason") or ""
                    ).startswith("assertion_failed")
                )
                prefer_code = str(
                    _uniq_blk.get("blocker_code")
                    or (
                        "assertion_failed"
                        if _biz_failed
                        else ""
                    )
                    or (
                        "list_query_failed"
                        if _disc_blk.get("list_query_failed")
                        else ""
                    )
                    or (
                        "identical_failure_cap"
                        if int(_ident_blk.get("streak") or 0) >= 2
                        else ""
                    )
                    or _existing_fail_code
                    or ""
                )
                if prefer_code in {
                    "list_query_failed",
                    "identical_failure_cap",
                    "detail_read_failed",
                    "data_conflict",
                    "kb_rules_partial_or_miss",
                    "assertion_failed",
                }:
                    block_code = prefer_code
                    wait_kind = prefer_code
                    root = prefer_code
                    mode = "runtime_blocked"
                else:
                    block_code = "degraded_draft"
                    wait_kind = "degraded_draft"
                    root = "degraded_draft"
                    mode = "draft_human_handoff"
                applied = apply_loop_block(
                    task,
                    {
                        "block": True,
                        "blocker_code": block_code,
                        "wait_kind": wait_kind,
                        "message": summary_s
                        or (
                            "用例列表业务拒绝，任务已阻塞"
                            if block_code == "list_query_failed"
                            else "任务降级为人工托管草稿"
                        ),
                        "reasons": [
                            x
                            for x in (
                                summary_s[:240] if summary_s else "",
                                f"missing_capability: {missing_s}" if missing_s else "",
                                (
                                    f"identical_streak="
                                    f"{_ident_blk.get('streak')}"
                                    if _ident_blk.get("streak")
                                    else ""
                                ),
                                (
                                    f"list_failed_op="
                                    f"{_disc_blk.get('list_failed_operation_id')}"
                                    if _disc_blk.get("list_failed_operation_id")
                                    else ""
                                ),
                            )
                            if x
                        ]
                        or [root],
                        "acceptance": {
                            "ok": False,
                            "root_cause": root,
                            "mode": mode,
                        },
                    },
                )
                try:
                    task.refresh_from_db()
                except Exception:
                    pass
                # 回写结构化结果，供任务卡与最终报告同口径
                try:
                    from orchestrator_integration.execute_flow_guard import (
                        sync_structured_results,
                    )

                    _fx = dict(task.facts or {})
                    _fx = sync_structured_results(_fx)
                    _fx["last_final_report"] = (
                        summary_s or _fx.get("last_final_report") or ""
                    )[:8000]
                    task.facts = _fx
                    task.save(update_fields=["facts", "updated_at"])
                except Exception:
                    pass
                persist_meta = {
                    "persisted": True,
                    "task_status": str(getattr(task, "status", "") or ""),
                    "apply_action": (applied or {}).get("action"),
                    "blocker_code": (applied or {}).get("blocker_code")
                    or block_code,
                }
        except Exception:
            logger.debug("report_task_blocked persist skipped", exc_info=True)
            persist_meta = {"persisted": False}
        _final_code = str(
            persist_meta.get("blocker_code") or "degraded_draft"
        )
        payload = {
            "status": "blocked",
            "mode": (
                "runtime_blocked"
                if _final_code
                in {
                    "list_query_failed",
                    "identical_failure_cap",
                    "detail_read_failed",
                    "data_conflict",
                }
                else "draft_human_handoff"
            ),
            "blocker_code": _final_code,
            "wait_kind": _final_code,
            "summary": summary_s,
            "missing_capability": missing_s,
            "persist": persist_meta,
            "message": (
                f"任务已登记为 blocked（{_final_code}）。"
                "任务卡与持久化状态必须同步为未完成/阻塞，禁止仍显示「执行中」"
                "或「等待确认」。"
                "把下列进展与技术阻塞原样告知用户，不要再调用执行工具。"
                "禁止要求用户重写指令、说「执行」、点名 Skill，或二选一确认目标。"
            ),
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    return [
        request_tool_expansion,
        request_executor_heal,
        assert_task_postcondition,
        report_task_blocked,
    ]
