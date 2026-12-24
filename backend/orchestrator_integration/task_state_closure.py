"""第 1 阶段：任务状态闭环。

目标：对话流结束后，任务不得无事件、无原因地停在 running。
统一状态：queued → running → waiting_approval / blocked / completed / failed / cancelled
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from django.db.models import Q
from django.utils import timezone

# 对外统一名；DB 仍兼容 pending / awaiting_approval
CANONICAL_STATUSES = (
    "queued",
    "running",
    "waiting_approval",
    "blocked",
    "completed",
    "failed",
    "cancelled",
)

TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
OPEN_STATUSES = frozenset({"queued", "pending", "running", "paused"})


def normalize_status(status: str) -> str:
    """映射历史别名到统一状态名。"""
    st = (status or "").strip().lower()
    if st in {"pending", "queued"}:
        return "queued"
    if st in {"awaiting_approval", "waiting_approval"}:
        return "waiting_approval"
    if st == "cancelling":
        return "cancelled"  # 展示层：取消中视为终态过程；库内可仍为 cancelling
    if st in CANONICAL_STATUSES or st == "cancelling":
        return st if st != "cancelling" else "cancelled"
    return st or "queued"


def budget_snapshot(task) -> Dict[str, int]:
    budget = dict(getattr(task, "budget", None) or {})
    return {
        "completed_business_steps": int(budget.get("completed_business_steps") or 0),
        "expected_business_steps": int(budget.get("expected_business_steps") or 0),
        "used_tool_actions": int(
            budget.get("used_tool_actions") or budget.get("used_tool_steps") or 0
        ),
        "max_tool_actions": int(
            budget.get("max_tool_actions") or budget.get("max_tool_steps") or 0
        ),
        "reserved_tool_actions": int(budget.get("reserved_tool_actions") or 0),
    }


def incomplete_checkpoints(task) -> Dict[str, Any]:
    """未完成的业务检查点（阶段 / 预算计数 / 证据账本）。"""
    snap = budget_snapshot(task)
    expected = snap["expected_business_steps"]
    completed = snap["completed_business_steps"]
    stages = list(getattr(task, "stage_plan", None) or [])
    facts = dict(getattr(task, "facts", None) or {})
    raw_done = facts.get("completed_stage_ids") or []
    done_ids = set()
    for item in raw_done:
        if isinstance(item, dict):
            sid = item.get("stage_id") or item.get("id")
            if sid:
                done_ids.add(str(sid))
        elif item:
            done_ids.add(str(item))
    stage_ids = [
        str(s.get("stage_id") or "")
        for s in stages
        if isinstance(s, dict) and s.get("stage_id")
    ]
    # 平台写入：先把落库成功收敛为业务检查点，再同步台账 / 判定 incomplete
    try:
        from orchestrator_integration.execute_flow_guard import (
            reconcile_platform_write_progress,
        )

        if facts.get("platform_write_ops"):
            facts = reconcile_platform_write_progress(facts)
            setattr(task, "facts", facts)
    except Exception:
        pass
    # 与编排计划业务节点对齐（KB/清理/断言不计业务验收）
    try:
        from orchestrator_integration.execute_flow_guard import (
            business_checkpoint_ids_from_facts,
            is_business_checkpoint_stage,
            sync_structured_results,
        )

        biz_ids = business_checkpoint_ids_from_facts(facts)
        pinned = str(facts.get("single_step_checkpoint") or "").strip()
        if pinned:
            stage_ids = [pinned]
        elif biz_ids:
            stage_ids = list(biz_ids)
        else:
            stage_ids = [
                sid for sid in stage_ids if is_business_checkpoint_stage(sid)
            ]
            plan = (
                facts.get("task_plan")
                if isinstance(facts.get("task_plan"), dict)
                else {}
            )
            for n in plan.get("nodes") or []:
                if not isinstance(n, dict):
                    continue
                nid = str(n.get("node_id") or "").strip()
                if (
                    nid
                    and is_business_checkpoint_stage(nid)
                    and nid not in stage_ids
                ):
                    stage_ids.append(nid)
        # 单源台账：同步 structured_results 后再读 missing/passed
        facts = sync_structured_results(facts)
        setattr(task, "facts", facts)
    except Exception:
        plan = facts.get("task_plan") if isinstance(facts.get("task_plan"), dict) else {}
        for n in plan.get("nodes") or []:
            if not isinstance(n, dict):
                continue
            nid = str(n.get("node_id") or "").strip()
            if nid and nid not in stage_ids and nid not in {
                "cleanup_data",
                "assert_and_deliver",
                "kb_rules",
            }:
                stage_ids.append(nid)
    remaining_stages = [sid for sid in stage_ids if sid and sid not in done_ids]
    # 证据账本：与 structured_results 同源（禁止卡显示 3/3 却 missing_evidence）
    ledger = (
        facts.get("checkpoint_evidence")
        if isinstance(facts.get("checkpoint_evidence"), dict)
        else {}
    )
    struct = (
        facts.get("structured_results")
        if isinstance(facts.get("structured_results"), dict)
        else {}
    )
    missing_evidence: List[str] = list(
        struct.get("checkpoint_missing_evidence") or []
    )
    # 台账已同步时以 structured_results 为准；空列表表示没有缺证据，不能再按 dict 口径误判截图列表
    if "checkpoint_missing_evidence" not in struct:
        for sid in stage_ids:
            if not sid:
                continue
            entry = ledger.get(sid) if isinstance(ledger.get(sid), dict) else None
            if not entry or entry.get("status") != "passed":
                missing_evidence.append(sid)
                continue
            raw_ev = entry.get("evidence")
            ev = raw_ev if isinstance(raw_ev, dict) else {}
            shot_ok = isinstance(raw_ev, list) and any(
                isinstance(item, dict) and item.get("exists") for item in raw_ev
            )
            has_ref = bool(
                ev.get("operation_id")
                or ev.get("object_id")
                or ev.get("list_operation_id")
                or ev.get("modules_operation_id")
                or ev.get("detail_operation_ids")
                or ev.get("ids")
                or shot_ok
            )
            if not has_ref:
                missing_evidence.append(sid)
    # 业务进度与证据通过数同源：先用 structured_results 回写 budget，再判定 incomplete
    ledger_passed = int(struct.get("checkpoint_passed") or 0)
    ledger_total = int(
        struct.get("checkpoint_total") or len(stage_ids) or 0
    )
    try:
        budget = dict(getattr(task, "budget", None) or {})
        if ledger_total > 0:
            budget["expected_business_steps"] = ledger_total
            budget["completed_business_steps"] = min(ledger_passed, ledger_total)
            setattr(task, "budget", budget)
            snap = {
                **snap,
                "expected_business_steps": ledger_total,
                "completed_business_steps": min(ledger_passed, ledger_total),
            }
            expected = snap["expected_business_steps"]
            completed = snap["completed_business_steps"]
    except Exception:
        pass
    incomplete = False
    reasons: List[str] = []
    if expected > 0 and completed < expected:
        incomplete = True
        reasons.append(f"业务检查点未完成 {completed}/{expected}")
    if len(stage_ids) > 1 and remaining_stages:
        incomplete = True
        reasons.append(
            "未完成阶段: " + ",".join(remaining_stages[:8])
        )
    if missing_evidence:
        incomplete = True
        reasons.append(
            "缺少检查点证据: " + ",".join(missing_evidence[:8])
        )
    if struct.get("checkpoint_all_passed") is False and (
        expected > 0 or stage_ids
    ):
        incomplete = True
        if "证据未全通过" not in "；".join(reasons):
            reasons.append("证据未全通过")
    if facts.get("data_conflict") or struct.get("data_conflict"):
        incomplete = True
        reasons.append("存在数据冲突，检查点不得标通过")
    # 台账已全通过：不得因陈旧预算残留「未完成」
    if (
        struct.get("checkpoint_all_passed")
        and not missing_evidence
        and not (facts.get("data_conflict") or struct.get("data_conflict"))
    ):
        incomplete = False
        reasons = [r for r in reasons if "缺" not in r and "未完成" not in r and "冲突" not in r]
    return {
        "incomplete": incomplete,
        "reasons": reasons,
        "remaining_stages": remaining_stages if incomplete else [],
        "missing_evidence_stages": missing_evidence,
        "budget": snap,
        "business_checkpoint_ids": stage_ids,
        "checkpoint_passed": ledger_passed,
        "checkpoint_total": ledger_total,
        "checkpoint_all_passed": bool(struct.get("checkpoint_all_passed")),
    }


def public_progress_view(task) -> Dict[str, Any]:
    """前端/刷新可见的进度投影（业务检查点 + 工具预算）。

    明确区分「工具准备/权限检查」与「业务执行」，避免工具调用数被当成业务进度。
    """
    snap = budget_snapshot(task)
    chk = incomplete_checkpoints(task)
    st = normalize_status(getattr(task, "status", "") or "")
    facts = dict(getattr(task, "facts", None) or {})
    display_status = st
    if st == "blocked" or chk["incomplete"]:
        # 未完成不得显示成功
        if st == "completed":
            display_status = "blocked"
    # 缺 key 默认 False：禁止无证据时成功可见
    success_visible = (
        st == "completed"
        and not chk["incomplete"]
        and not facts.get("data_conflict")
        and not (facts.get("structured_results") or {}).get("data_conflict")
        and bool(
            (facts.get("structured_results") or {}).get("checkpoint_all_passed", False)
        )
        and snap["expected_business_steps"] > 0
        and snap["completed_business_steps"]
        >= snap["expected_business_steps"]
    )
    # 工具准备：业务 0 且仅在门禁/扩权/阻塞，或显式标记
    phase = str(facts.get("progress_phase") or "").strip()
    if not phase:
        if facts.get("platform_auth_blocked") or facts.get("expansion_awaiting_retry"):
            phase = "tool_prep"
        elif (
            snap["expected_business_steps"] > 0
            and snap["completed_business_steps"] <= 0
            and snap["used_tool_actions"] > 0
            and st in {"running", "blocked", "waiting_approval"}
        ):
            phase = "tool_prep"
        elif snap["completed_business_steps"] > 0:
            phase = "business_exec"
        else:
            phase = "business_exec" if st == "completed" else "tool_prep"
    phase_label = (
        "工具准备/权限检查" if phase == "tool_prep" else "业务执行"
    )
    label = (
        "已完成"
        if success_visible
        else ("未完全完成" if chk["incomplete"] or st == "blocked" else st)
    )
    if phase == "tool_prep" and st in {"running", "blocked"} and not success_visible:
        label = f"{label} · {phase_label}"
    unique = dict(facts.get("unique_blocker") or {})
    wait_kind = str(unique.get("wait_kind") or unique.get("blocker_code") or "")
    stop_condition = str(
        unique.get("stop_condition")
        or (getattr(task, "acceptance", None) or {}).get("stop_condition")
        or ""
    )
    root_cause = str(
        unique.get("blocker_code")
        or (getattr(task, "acceptance", None) or {}).get("root_cause")
        or wait_kind
        or ""
    )
    wait_label = ""
    if wait_kind in {"waiting_skill_authorization", "skill_not_authorized"}:
        wait_label = "等待 Skill 授权"
        skill = str(unique.get("skill_name") or "").strip()
        if skill:
            wait_label = f"等待 Skill 授权（{skill}）"
        if stop_condition and stop_condition != wait_kind:
            wait_label = f"{wait_label} · 停止条件 {stop_condition}"
        label = wait_label
    elif wait_kind in {"missing_capability", "missing_environment", "executor_bind_mismatch"}:
        wait_label = "执行环境不可用"
        label = wait_label
    elif wait_kind in {"waiting_approval", "awaiting_approval"}:
        wait_label = "等待用户批准"
        label = wait_label
    elif wait_kind in {"waiting_user_captcha", "captcha_required"}:
        wait_label = "等待用户完成验证码/登录挑战"
        label = wait_label
    elif wait_kind == "fetch_conditions_stall":
        wait_label = "条件检索停滞（未转入下一阶段）"
        label = wait_label
    elif wait_kind == "no_business_progress_threshold":
        wait_label = "无业务进展已停工具"
        label = wait_label
    elif wait_kind == "prep_stall":
        wait_label = "准备/读说明空转已停"
        label = wait_label
    elif wait_kind == "same_stage_no_progress":
        wait_label = "同阶段无迁移已停工具"
        label = wait_label
    elif wait_kind == "same_call_no_evidence":
        wait_label = "相同调用无新证据（已终止）"
        label = wait_label
    elif wait_kind == "no_progress_wall_clock":
        wait_label = "无证据进展超时（已终止）"
        label = wait_label
    elif wait_kind == "no_evidence_progress":
        wait_label = "无证据进展看门狗（已终止）"
        label = wait_label
    elif wait_kind == "orchestrator_advance_failed":
        wait_label = "编排状态推进失败（已回滚）"
        label = wait_label
    elif wait_kind in {"action_not_allowed", "action_denied"}:
        wait_label = "动作未授权（能力预检未通过）"
        label = wait_label
    elif wait_kind in {"browser_oneshot_exhausted", "browser_oneshot_login_blocked"}:
        wait_label = "浏览器只读回退已结束"
        label = wait_label
    elif wait_kind == "data_conflict":
        wait_label = "数据冲突（列表与详情归属不一致）"
        label = wait_label
    elif wait_kind in {"degraded_draft", "draft_human_handoff"}:
        wait_label = "已降级（人工托管草稿）"
        label = wait_label
    elif wait_kind == "identical_failure_cap":
        wait_label = "同类失败已达上限（已阻塞）"
        label = wait_label
    elif wait_kind == "list_query_failed":
        wait_label = "用例列表业务拒绝（已阻塞）"
        label = wait_label
    elif wait_kind == "kb_rules_partial_or_miss":
        wait_label = "知识库规则未满足检查点"
        label = wait_label
    elif wait_kind == "report_consistency_conflict":
        wait_label = "报告与执行台账冲突（可补证）"
        label = wait_label
    elif wait_kind == "lookup_admin_explore_forbidden":
        wait_label = "禁止后台探索（须核验前台 URL）"
        label = wait_label
    elif wait_kind == "lookup_mapping_required":
        wait_label = "须先确认商品前站映射"
        label = wait_label
    elif wait_kind == "detail_read_limit":
        wait_label = "用例详情读取已达上限"
        label = wait_label
    elif wait_kind == "detail_read_failed":
        wait_label = "用例详情读取失败（检查点未完成）"
        label = wait_label
    elif wait_kind == "project_context_drift":
        wait_label = "项目上下文漂移"
        label = wait_label
    elif wait_kind in {"evidence_gate_failed", "missing_evidence"}:
        wait_label = "证据门禁未通过"
        label = wait_label
    elif wait_kind == "module_case_coverage_incomplete":
        wait_label = "模块用例覆盖未完成"
        label = wait_label
    elif wait_kind == "platform_executor_unavailable":
        wait_label = "平台执行器不可用（改 Playwright）"
        label = wait_label
    elif wait_kind in {
        "acceptance_without_checkpoints",
        "tool_error_incomplete",
        "budget_exhausted",
        "budget_exhausted_no_business_progress",
        "last_stage_pending_evidence",
    }:
        wait_label = {
            "acceptance_without_checkpoints": "未完全完成",
            "tool_error_incomplete": "未完全完成",
            "budget_exhausted": "未完全完成",
            "budget_exhausted_no_business_progress": "无业务进展已停工具",
            "last_stage_pending_evidence": "证据门禁未通过",
        }[wait_kind]
        label = wait_label
    elif st == "blocked" and unique.get("blocker_code"):
        wait_label = "未完全完成"
        label = wait_label
    evidence_summary: Dict[str, Any] = {}
    try:
        from orchestrator_integration.execute_flow_guard import (
            summarize_discovery_evidence,
        )

        evidence_summary = summarize_discovery_evidence(facts)
    except Exception:
        evidence_summary = {"text": "", "has_discovery": False}
    # 与进度卡明细同一口径：证据摘要已显示全通过时，勿再挂「证据门禁未通过」标题
    if wait_label == "证据门禁未通过":
        evidence_text = str(evidence_summary.get("text") or "")
        biz_failed = str(facts.get("business_check_status") or "") == "failed"
        evidence_all_ok = (
            "检查点证据 通过" in evidence_text
            and "（未全通过）" not in evidence_text
            and "缺证据" not in evidence_text
        )
        if evidence_all_ok and not biz_failed and not chk.get("incomplete"):
            wait_kind = ""
            wait_label = ""
            if st in {"running", "awaiting_approval"}:
                label = "执行中"
            elif st == "blocked":
                label = "未完全完成"
            elif success_visible:
                label = "已完成"
    tool_call_summary: Dict[str, Any] = {}
    loop_guard: Dict[str, Any] = {}
    try:
        from orchestrator_integration.execution_loop_control import (
            loop_guard_config_snapshot,
            summarize_tool_call_ledger,
        )

        tool_call_summary = (
            dict(facts.get("last_tool_call_summary") or {})
            or summarize_tool_call_ledger(facts)
        )
        loop_guard = dict(facts.get("loop_guard") or {}) or loop_guard_config_snapshot()
    except Exception:
        tool_call_summary = {}
        loop_guard = {}
    retry_state = ""
    pending_to = facts.get("pending_timeout_reconcile")
    if isinstance(pending_to, dict) and pending_to:
        retry_state = "timeout_reconcile_pending"
    elif facts.get("halt_agent_loop"):
        retry_state = "halted"
    biz_exp = int(
        chk.get("checkpoint_total") or snap["expected_business_steps"] or 0
    )
    biz_done_raw = int(
        chk.get("checkpoint_passed")
        if chk.get("checkpoint_total")
        else snap["completed_business_steps"]
    )
    # 进度数字与检查点台账同源；阻塞态用文案标明未完成，不再把 1/1 改成 0/1
    biz_done = biz_done_raw
    # 模块用例覆盖：卡面主进度优先 executed/listed（工具预算降为次级）
    progress_source = "structured_results_checkpoint"
    case_coverage: Dict[str, Any] = {}
    try:
        from orchestrator_integration.execute_flow_guard import (
            assess_module_case_coverage,
        )

        case_coverage = assess_module_case_coverage(facts)
        listed_n = int(case_coverage.get("listed") or 0)
        executed_n = int(case_coverage.get("executed") or 0)
        readonly_progress = False
        try:
            from orchestrator_integration.readonly_list_continue import (
                readonly_query_forbids_execute,
            )

            readonly_progress = readonly_query_forbids_execute(facts)
        except Exception:
            readonly_progress = bool(
                facts.get("readonly_verify") or facts.get("forbid_case_execution")
            )
        if listed_n >= 2 and not readonly_progress:
            biz_done = executed_n
            biz_exp = listed_n
            progress_source = "module_case_coverage"
            # 与 budget 同写，避免卡面与验收分叉
            try:
                budget = dict(getattr(task, "budget", None) or {})
                budget["expected_business_steps"] = max(
                    int(budget.get("expected_business_steps") or 0), listed_n
                )
                budget["completed_business_steps"] = min(executed_n, listed_n)
                task.budget = budget
            except Exception:
                pass
    except Exception:
        case_coverage = {}
    primary_cta: Dict[str, Any] = {}
    try:
        from orchestrator_integration.blocker_cta import resolve_blocker_cta

        primary_cta = resolve_blocker_cta(
            blocker_code=root_cause,
            wait_kind=wait_kind,
            facts=facts,
        )
        # 覆盖未完成且无其它强阻塞时，默认 CTA=继续跑队首
        if (
            not primary_cta
            and progress_source == "module_case_coverage"
            and int(case_coverage.get("remaining") or 0) > 0
        ):
            primary_cta = resolve_blocker_cta(
                blocker_code="module_case_coverage_incomplete",
                facts=facts,
            )
    except Exception:
        primary_cta = {}
    return {
        "task_id": getattr(task, "public_task_id", None) or str(getattr(task, "pk", "")),
        "status": st,
        "display_status": display_status,
        "label": label,
        "wait_kind": wait_kind,
        "wait_label": wait_label,
        "root_cause": root_cause,
        "stop_condition": stop_condition,
        "phase": phase,
        "phase_label": phase_label,
        "current_stage": str(getattr(task, "current_stage", "") or ""),
        "incomplete": bool(chk["incomplete"]),
        "success_visible": success_visible,
        "business_progress": {
            "completed": biz_done,
            "expected": biz_exp,
            "text": (f"{biz_done}/{biz_exp}" if biz_exp else f"{biz_done}/-"),
            "source": progress_source,
        },
        "case_coverage": case_coverage or None,
        "primary_cta": primary_cta or None,
        "executor_channel": str(facts.get("executor_channel") or "")
        or (
            "playwright"
            if facts.get("platform_executor_unavailable")
            else ""
        ),
        "tool_budget": {
            "used": snap["used_tool_actions"],
            "max": snap["max_tool_actions"],
            "text": (
                f"{snap['used_tool_actions']}/{snap['max_tool_actions']}"
                if snap["max_tool_actions"]
                else f"{snap['used_tool_actions']}/-"
            ),
            "is_prep_only": phase == "tool_prep",
            # 口径分离：业务工具调用 vs 模型/Skill 事件
            "business_tool_call_count": int(snap["used_tool_actions"] or 0),
            "model_skill_event_count": len(
                [
                    x
                    for x in (facts.get("tool_call_ledger") or [])
                    if isinstance(x, dict)
                ]
            ),
            "ledger_count": len(
                [
                    x
                    for x in (facts.get("tool_call_ledger") or [])
                    if isinstance(x, dict)
                ]
            ),
            "ledger_vs_budget_note": (
                "业务工具调用数=预算 used；"
                "模型/Skill 事件数=tool_call_ledger 条数（含读说明/断言等），二者可不一致"
            ),
            "count_labels": {
                "business_tool_calls": "业务工具调用数",
                "model_skill_events": "模型/Skill 事件数",
            },
        },
        "remaining_stages": chk.get("remaining_stages") or [],
        "reasons": list(chk.get("reasons") or []),
        "primary_blocker": root_cause or "",
        "evidence_summary": evidence_summary,
        "tool_call_summary": tool_call_summary,
        "tool_execution_status": str(facts.get("tool_execution_status") or ""),
        "business_check_status": str(facts.get("business_check_status") or ""),
        "business_assertions": list(facts.get("business_assertions") or [])[:12],
        "recovery_position": (
            dict(facts.get("recovery_position") or {})
            if isinstance(facts.get("recovery_position"), dict)
            else {}
        ),
        "loop_guard": loop_guard,
        "runtime_git": str((loop_guard or {}).get("runtime_git") or ""),
        "runtime_instance_id": str(
            (loop_guard or {}).get("runtime_instance_id") or ""
        ),
        "same_call_no_evidence": dict(facts.get("same_call_no_evidence") or {}),
        "no_progress_wall_seconds": int(facts.get("no_progress_wall_seconds") or 0),
        "last_evidence_progress_at": str(
            facts.get("last_evidence_progress_at") or ""
        ),
        "last_evidence_signature": str(facts.get("last_evidence_signature") or ""),
        "business_artifacts": (
            dict(facts.get("business_artifacts") or {})
            if isinstance(facts.get("business_artifacts"), dict)
            else {}
        ),
        "no_progress_threshold": int(
            (loop_guard or {}).get("no_progress_tool_threshold") or 0
        ),
        "retry_state": retry_state,
        "checkpoint_evidence": dict(facts.get("checkpoint_evidence") or {}),
        "structured_results": dict(facts.get("structured_results") or {}),
        # 业务进度与证据摘要必须同源：有阻塞时禁止 success_visible
        "evidence_checkpoint_all_passed": bool(
            (facts.get("structured_results") or {}).get("checkpoint_all_passed")
        ),
        "data_conflict": (
            dict(facts.get("data_conflict") or {})
            if isinstance(facts.get("data_conflict"), dict)
            else None
        ),
        "affected_checkpoints": [
            {
                "blocker_code": "missing_evidence",
                "role": "affected_acceptance",
                "step": sid,
            }
            for sid in (chk.get("remaining_stages") or [])
            if root_cause
            in {
                "waiting_skill_authorization",
                "skill_not_authorized",
                "missing_capability",
                "fetch_conditions_stall",
                "no_business_progress_threshold",
                "data_conflict",
            }
        ],
    }


def no_business_progress(task) -> bool:
    snap = budget_snapshot(task)
    expected = snap["expected_business_steps"]
    completed = snap["completed_business_steps"]
    if expected > 0:
        return completed <= 0
    facts = dict(getattr(task, "facts", None) or {})
    done = facts.get("completed_stage_ids") or []
    return len(done) == 0


def budget_remaining(task) -> bool:
    snap = budget_snapshot(task)
    max_a = snap["max_tool_actions"]
    if max_a <= 0:
        return True
    used = snap["used_tool_actions"] + snap["reserved_tool_actions"]
    return used < max_a


def _block_task(
    task,
    *,
    blocker_code: str,
    reasons: List[str],
    recovery: str,
    acceptance: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    from orchestrator_integration.agent_runtime import append_event, apply_acceptance

    code = str(blocker_code or "blocked").strip() or "blocked"
    acc = dict(acceptance or {})
    acc["ok"] = False
    acc_reasons = list(acc.get("reasons") or [])
    for r in reasons:
        if r and r not in acc_reasons:
            acc_reasons.append(r)
    acc["reasons"] = acc_reasons
    # 合并任务已有 blockers，同 code 只保留一条
    existing_acc = {}
    try:
        existing_acc = dict(getattr(task, "acceptance", None) or {})
    except Exception:
        existing_acc = {}
    prior_blockers = [
        b
        for b in (existing_acc.get("blockers") or [])
        if isinstance(b, dict) and str(b.get("blocker_code") or "") != code
    ]
    seed = next(
        (
            b
            for b in (acc.get("blockers") or [])
            if isinstance(b, dict) and str(b.get("blocker_code") or "") == code
        ),
        {},
    )
    if not isinstance(seed, dict):
        seed = {}
    unique_entry = {
        "blocker_code": code,
        "role": "root_cause",
        "recovery": recovery,
        "step": str(
            seed.get("step")
            or getattr(task, "current_stage", "")
            or "stream_closure"
        ),
    }
    for k, v in seed.items():
        if k not in {"blocker_code", "recovery", "step", "role"} and v is not None:
            unique_entry[k] = v
    # 入口主阻塞 vs 受影响验收项分层：缺证据不是与授权并列的根因
    _AFFECTED = frozenset(
        {
            "missing_evidence",
            "incomplete_checkpoints",
            "verified_without_evidence",
            "acceptance_without_checkpoints",
            "evidence_gate_failed",
        }
    )
    kept: List[Dict[str, Any]] = []
    affected: List[Dict[str, Any]] = []
    for b in prior_blockers + [
        x for x in (acc.get("blockers") or []) if isinstance(x, dict)
    ]:
        bc = str(b.get("blocker_code") or "")
        if not bc or bc == code:
            continue
        if bc in _AFFECTED or str(b.get("role") or "") == "affected_acceptance":
            item = dict(b)
            item["role"] = "affected_acceptance"
            if not any(str(x.get("blocker_code")) == bc for x in affected):
                affected.append(item)
        elif not any(str(x.get("blocker_code")) == bc for x in kept):
            kept.append(b)
    # 入口阻塞时，把未完成检查点投影为受影响验收项（非新根因）
    if code in {
        "waiting_skill_authorization",
        "skill_not_authorized",
        "missing_capability",
        "missing_environment",
        "fetch_conditions_stall",
        "no_business_progress_threshold",
    }:
        chk_now = incomplete_checkpoints(task)
        for sid in chk_now.get("remaining_stages") or []:
            item = {
                "blocker_code": "missing_evidence",
                "role": "affected_acceptance",
                "step": sid,
                "wait_kind": "missing_evidence",
                "note": "尚未执行到该检查点；入口阻塞解除并产出证据前不更新为通过",
            }
            if not any(
                str(x.get("step") or "") == sid and str(x.get("blocker_code")) == "missing_evidence"
                for x in affected
            ):
                affected.append(item)
    acc["blockers"] = kept + [unique_entry] + affected
    acc["affected_checkpoints"] = affected
    acc["primary_blocker"] = code
    acc["root_cause"] = code
    acc["recovery"] = recovery
    acc["closure"] = True
    acc["unique_blocker_code"] = code

    st = str(getattr(task, "status", "") or "")
    if st in TERMINAL_STATUSES or st == "cancelling":
        return {
            "action": "already_terminal",
            "status": normalize_status(st),
            "acceptance": acc,
            "blocker_code": code,
        }

    if st == "awaiting_approval":
        return {
            "action": "keep_waiting_approval",
            "status": "waiting_approval",
            "acceptance": acc,
            "blocker_code": code,
        }

    # 已 blocked：同码去重；更高/同级根因不得被 evidence_gate 等次级码覆盖
    facts = dict(getattr(task, "facts", None) or {})
    prev_unique = dict(facts.get("unique_blocker") or {})
    prev_code = str(prev_unique.get("blocker_code") or "")
    if st == "blocked" and prev_code:
        try:
            from orchestrator_integration.execution_loop_control import (
                blocker_priority,
            )

            keep_prev = prev_code == code or blocker_priority(prev_code) >= blocker_priority(
                code
            )
        except Exception:
            keep_prev = prev_code == code
        if keep_prev:
            try:
                unique = dict(prev_unique)
                unique["blocker_code"] = prev_code
                unique["recovery"] = prev_unique.get("recovery") or recovery
                unique["reasons"] = list(prev_unique.get("reasons") or acc_reasons)[:6]
                unique["wait_kind"] = (
                    prev_unique.get("wait_kind") or seed.get("wait_kind") or prev_code
                )
                if prev_code != code:
                    related = [
                        str(x)
                        for x in (unique.get("related_stop_conditions") or [])
                        if x
                    ]
                    if code and code not in related:
                        related.append(code)
                    unique["related_stop_conditions"] = related[:8]
                facts["unique_blocker"] = unique
                facts["halt_agent_loop"] = True
                facts["halt_agent_loop_reason"] = prev_code
                task.facts = facts
                type(task).objects.filter(pk=task.pk).update(facts=facts)
            except Exception:
                pass
            return {
                "action": "already_blocked_keep_root",
                "status": "blocked",
                "acceptance": acc,
                "blocker_code": prev_code,
                "deduped": True,
            }

    evt = apply_acceptance(task, acc)
    try:
        from django.utils import timezone as _tz

        facts = dict(getattr(task, "facts", None) or {})
        facts["unique_blocker"] = {
            "blocker_code": code,
            "recovery": recovery,
            "reasons": acc_reasons[:6],
            "wait_kind": seed.get("wait_kind") or code,
            "skill_name": seed.get("skill_name") or "",
            "updated_at": _tz.now().isoformat(),
        }
        task.facts = facts
        type(task).objects.filter(pk=task.pk).update(facts=facts)
    except Exception:
        pass
    # 补充显式闭环事件，便于刷新后还原
    try:
        append_event(
            task,
            "stream_closure",
            status="blocked",
            payload={
                "blocker_code": code,
                "reasons": acc_reasons,
                "recovery": recovery,
                "budget": budget_snapshot(task),
                "checkpoints": incomplete_checkpoints(task),
            },
        )
    except Exception:
        pass
    return {
        "action": "blocked",
        "status": "blocked",
        "acceptance": acc,
        "event": evt,
        "blocker_code": code,
        "recovery": recovery,
        "deduped": False,
    }


def close_task_after_stream(
    task,
    *,
    user_stopped: bool = False,
    interrupt_detected: bool = False,
    acceptance: Optional[Dict[str, Any]] = None,
    auto_continue_attempted: bool = False,
    auto_continue_succeeded: bool = False,
    tool_error: bool = False,
    lease_owner: str = "",
    stream_disconnected: bool = False,
    executor_crashed: bool = False,
) -> Dict[str, Any]:
    """SSE / 对话流结束后强制收口。

    规则：
    - 用户停止 → cancelled
    - 仅当存在可处理审批或明确人机交互请求时 → waiting_approval
    - 聊天连接关闭、执行者崩溃分别处理，不得写成假审批
    - 旧执行者（租约已易主）不得收尾
    - 验收通过且有证据 → completed（已由 apply_acceptance 处理则保留）
    - 未完成检查点且预算足够：若本轮已尝试续跑仍未完成 → blocked + 恢复方式
    - 预算耗尽 / 工具异常 → blocked
    - 禁止无原因的 running 悬挂
    """
    if task is None:
        return {"action": "no_task", "status": ""}

    from orchestrator_integration.agent_runtime import (
        append_event,
        apply_acceptance,
        finalize_cancel,
        request_cancel,
    )

    try:
        task.refresh_from_db()
    except Exception:
        pass

    from orchestrator_integration.runtime.execution_ownership import (
        cas_update_task,
        may_enter_waiting,
        stale_executor,
    )

    if lease_owner and stale_executor(task, lease_owner):
        return {
            "action": "stale_executor",
            "status": str(getattr(task, "status", "") or ""),
            "lease_owner": getattr(task, "lease_owner", ""),
        }

    if executor_crashed and not user_stopped:
        tool_error = True
        interrupt_detected = False
        acceptance = dict(acceptance or {})
        acceptance.setdefault("ok", False)
        acceptance.setdefault("root_cause", "executor_crashed")
        acceptance.setdefault(
            "reasons", ["执行者崩溃，任务未完成，不能进入审批等待"]
        )
        try:
            append_event(
                task,
                "executor_crashed",
                status="blocked",
                payload={
                    "reason": "executor_crashed",
                    "recovery": "执行者已中断。发送「继续」由新执行者接管，勿当作审批等待。",
                },
            )
        except Exception:
            pass

    # 流结束前回填：工具台账已有成功结果但检查点未登记时复用，避免误判缺证据
    try:
        from orchestrator_integration.execute_flow_guard import (
            backfill_discovery_from_agent_steps,
        )

        backfill_discovery_from_agent_steps(task)
        task.refresh_from_db()
    except Exception:
        pass

    st = str(getattr(task, "status", "") or "")
    acceptance_now = getattr(task, "acceptance", None) or {}
    incomplete_terminal = (
        st == "completed"
        and not (isinstance(acceptance_now, dict) and acceptance_now.get("ok"))
        and not getattr(task, "completed_at", None)
    )
    if st in TERMINAL_STATUSES and not incomplete_terminal:
        return {
            "action": "already_terminal",
            "status": normalize_status(st),
            "acceptance": acceptance_now or acceptance,
        }
    if incomplete_terminal:
        # 计划推进曾提前写成 completed，验收字段尚未提交。退回 running 再收口。
        try:
            type(task).objects.filter(pk=task.pk, status="completed").update(
                status="running",
                updated_at=timezone.now(),
            )
            task.status = "running"
            st = "running"
            from orchestrator_integration.terminal_reconcile import (
                supersede_live_terminal_events,
            )

            supersede_live_terminal_events(task)
        except Exception:
            pass

    facts_now = dict(getattr(task, "facts", None) or {})
    blocker_now = dict(facts_now.get("unique_blocker") or {})
    _captcha_wait = dict(facts_now.get("captcha_wait") or {})
    _captcha_code = str(
        blocker_now.get("blocker_code") or blocker_now.get("wait_kind") or ""
    )
    # 用户「继续」后会清掉停环和唯一阻塞。leftover captcha_wait 不能单独把本轮再标回 paused。
    _captcha_still_blocking = (
        _captcha_code == "waiting_user_captcha"
        or str(facts_now.get("halt_agent_loop_reason") or "") == "waiting_user_captcha"
        or (
            bool(_captcha_wait)
            and not _captcha_wait.get("resume_submitted")
            and not _captcha_wait.get("resume_in_place")
            and bool(facts_now.get("halt_agent_loop"))
        )
    )
    if _captcha_still_blocking:
        if st != "paused":
            task.status = "paused"
            task.error_message = "waiting_user_captcha"
            task.lease_owner = ""
            task.lease_expires_at = None
            try:
                task.save(
                    update_fields=[
                        "status",
                        "error_message",
                        "lease_owner",
                        "lease_expires_at",
                        "updated_at",
                    ]
                )
            except Exception:
                pass
        return {
            "action": "waiting_user_captcha",
            "status": "paused",
            "acceptance": getattr(task, "acceptance", None) or acceptance,
            "blocker_code": "waiting_user_captcha",
            "recovery": (
                "把验证码发回这个 task_id，从当前登录页和浏览器会话继续。"
                "不要新开任务，也不要重新登录。"
            ),
        }

    # A stream exception is not a completed QA delivery, even with prefetch
    # hits or a stale final response in history and no business checkpoints.
    if tool_error and not user_stopped and not interrupt_detected:
        error_acceptance = dict(acceptance or {})
        return _block_task(
            task,
            blocker_code=str(error_acceptance.get("root_cause") or (
                "tool_error_incomplete" if incomplete_checkpoints(task)["incomplete"]
                else "stream_exception"
            )),
            reasons=list(error_acceptance.get("reasons") or ["执行流异常，未完成本轮交付"]),
            recovery="已保留任务进度；恢复模型或工具后从未完成步骤续跑。",
            acceptance=error_acceptance,
        )

    # 纯 KB QA 必须先于通用 blocked 短路处理：finalize_task_acceptance 可能
    # 先因无业务检查点（例如 single 的 0/1）写入 business_steps_incomplete，
    # 否则下面的 blocked 分支会直接返回，导致已有 KB 命中和实质回答无法交付。
    # should_complete_kb_qa_from_knowledge 会排除浏览器执行、必需 Skill 和无命中。
    try:
        from orchestrator_integration.execution_loop_control import (
            clear_optional_kb_qa_skill_auth_block,
            should_complete_kb_qa_from_knowledge,
        )

        reply_early = ""
        if isinstance(acceptance, dict):
            reply_early = str(
                acceptance.get("final_report")
                or acceptance.get("summary")
                or ""
            ).strip()
        if not reply_early:
            reply_early = str(
                (dict(getattr(task, "facts", None) or {})).get("last_final_report")
                or ""
            ).strip()
        qa_recovery_safe = not user_stopped and not interrupt_detected and st not in {
            "awaiting_approval",
            "cancelling",
            "cancelled",
            "failed",
        }
        acceptance_blockers = (
            (acceptance.get("blockers") or [])
            if isinstance(acceptance, dict)
            else []
        )
        blocker_codes = {
            str((item or {}).get("blocker_code") or "")
            for item in acceptance_blockers
            if isinstance(item, dict)
        }
        acceptance_root = str(
            (acceptance or {}).get("root_cause")
            or (acceptance or {}).get("unique_blocker_code")
            or ""
        ) if isinstance(acceptance, dict) else ""
        unique_blocker = dict(
            (dict(getattr(task, "facts", None) or {})).get("unique_blocker") or {}
        )
        unique_code = str(unique_blocker.get("blocker_code") or "")
        recoverable_codes = blocker_codes | {
            code for code in (acceptance_root, unique_code) if code
        }
        qa_recoverable_block = st != "blocked" or (
            bool(recoverable_codes)
            and recoverable_codes
            <= {"business_steps_incomplete", "waiting_skill_authorization"}
        )
        if (
            qa_recovery_safe
            and qa_recoverable_block
            and should_complete_kb_qa_from_knowledge(task, response_text=reply_early)
        ):
            clear_optional_kb_qa_skill_auth_block(task)
            try:
                task.refresh_from_db()
            except Exception:
                pass
            if str(getattr(task, "status", "") or "") == "blocked":
                type(task).objects.filter(pk=task.pk, status="blocked").update(
                    status="running",
                    updated_at=timezone.now(),
                )
                task.status = "running"
                try:
                    from orchestrator_integration.terminal_reconcile import (
                        supersede_live_terminal_events,
                    )

                    supersede_live_terminal_events(task)
                except Exception:
                    pass
            from orchestrator_integration.execution_loop_control import (
                mark_kb_qa_budget_complete,
            )

            mark_kb_qa_budget_complete(task)
            acc_kb = dict(
                acceptance
                if isinstance(acceptance, dict) and acceptance
                else (getattr(task, "acceptance", None) or {})
            )
            acc_kb["ok"] = True
            acc_kb["kb_qa_delivered"] = True
            acc_kb["unique_blocker_code"] = ""
            acc_kb["root_cause"] = ""
            if reply_early:
                acc_kb["final_report"] = reply_early[:8000]
            reasons = list(acc_kb.get("reasons") or [])
            note = "知识库命中且终答可交付；纯问答无需业务检查点或 Skill 授权门"
            if note not in reasons:
                reasons.insert(0, note)
            acc_kb["reasons"] = reasons[:6]
            evt = apply_acceptance(task, acc_kb)
            try:
                append_event(
                    task,
                    "stream_closure",
                    status="completed",
                    payload={
                        "acceptance_ok": True,
                        "kb_qa_from_knowledge": True,
                        "recovered_from_preclosure_block": st == "blocked",
                    },
                )
            except Exception:
                pass
            return {
                "action": "completed",
                "status": "completed",
                "event": evt,
                "acceptance": acc_kb,
                "kb_qa_from_knowledge": True,
                "recovered_from_preclosure_block": st == "blocked",
            }
    except Exception:
        pass

    # 已 blocked：保持根因，禁止流结束用 evidence_gate/missing_evidence 覆盖
    if st == "blocked":
        try:
            from orchestrator_integration.case_run_facts import (
                module_should_continue_after_case_failure,
            )

            _fx_case = dict(getattr(task, "facts", None) or {})
            _ub_case = dict(_fx_case.get("unique_blocker") or {})
            _case_code = str(
                _ub_case.get("blocker_code")
                or (getattr(task, "acceptance", None) or {}).get("unique_blocker_code")
                or ""
            )
            if (
                module_should_continue_after_case_failure(_fx_case)
                and _case_code in {"assertion_failed", "degraded_draft"}
            ):
                _fx_case.pop("unique_blocker", None)
                _fx_case["halt_agent_loop"] = False
                _fx_case.pop("halt_agent_loop_reason", None)
                _fx_case["continue_after_case_failure"] = True
                task.facts = _fx_case
                task.status = "running"
                task.error_message = ""
                task.save(update_fields=["facts", "status", "error_message", "updated_at"])
                return {
                    "action": "continue_remaining_cases",
                    "status": "running",
                    "blocker_code": "module_case_coverage_incomplete",
                    "acceptance": getattr(task, "acceptance", None) or acceptance,
                }
        except Exception:
            pass
        # kb_qa + 知识命中 + 非必需 Skill 授权阻塞：撤销后继续正常收口/交答
        try:
            from orchestrator_integration.execution_loop_control import (
                clear_optional_kb_qa_skill_auth_block,
            )

            dismissed = clear_optional_kb_qa_skill_auth_block(task)
            if dismissed.get("cleared"):
                try:
                    task.refresh_from_db()
                except Exception:
                    pass
                if str(getattr(task, "status", "") or "") == "blocked":
                    type(task).objects.filter(pk=task.pk, status="blocked").update(
                        status="running",
                        updated_at=timezone.now(),
                    )
                    task.status = "running"
                    try:
                        from orchestrator_integration.terminal_reconcile import (
                            supersede_live_terminal_events,
                        )

                        supersede_live_terminal_events(task)
                    except Exception:
                        pass
                # 知识命中已在 dismiss 条件中校验；直接 completed，避免缺检查点再卡纯问答
                from orchestrator_integration.execution_loop_control import (
                    mark_kb_qa_budget_complete,
                )

                mark_kb_qa_budget_complete(task)
                acc_done = dict(
                    acceptance
                    if isinstance(acceptance, dict) and acceptance
                    else (getattr(task, "acceptance", None) or {})
                )
                acc_done["ok"] = True
                reasons = list(acc_done.get("reasons") or [])
                note = "知识库问答已可交付（已撤销非必需 Skill 授权阻塞）"
                if note not in reasons:
                    reasons.insert(0, note)
                acc_done["reasons"] = reasons[:6]
                acc_done["kb_qa_delivered"] = True
                acc_done["unique_blocker_code"] = ""
                acc_done["root_cause"] = ""
                if isinstance(acceptance, dict):
                    report = str(
                        acceptance.get("final_report")
                        or acceptance.get("summary")
                        or ""
                    ).strip()
                    if report:
                        acc_done["final_report"] = report[:8000]
                evt = apply_acceptance(task, acc_done)
                try:
                    append_event(
                        task,
                        "stream_closure",
                        status="completed",
                        payload={
                            "acceptance_ok": True,
                            "kb_qa_skill_auth_dismissed": True,
                        },
                    )
                except Exception:
                    pass
                return {
                    "action": "completed",
                    "status": "completed",
                    "event": evt,
                    "acceptance": acc_done,
                    "kb_qa_skill_auth_dismissed": True,
                }
        except Exception:
            pass
        facts = dict(getattr(task, "facts", None) or {})
        unique = dict(facts.get("unique_blocker") or {})
        root = str(
            unique.get("blocker_code")
            or (getattr(task, "acceptance", None) or {}).get("unique_blocker_code")
            or (getattr(task, "acceptance", None) or {}).get("root_cause")
            or ""
        )
        if root:
            facts["halt_agent_loop"] = True
            facts["halt_agent_loop_reason"] = root
            # 持久化本轮最终报告摘要，供刷新恢复
            if isinstance(acceptance, dict):
                report = str(
                    acceptance.get("final_report")
                    or acceptance.get("summary")
                    or ""
                ).strip()
                sealed = facts.get("terminal_delivery") if isinstance(facts.get("terminal_delivery"), dict) else {}
                if report and not str(sealed.get("final_response") or "").strip():
                    facts["last_final_report"] = report[:8000]
            try:
                type(task).objects.filter(pk=task.pk).update(
                    facts=facts, updated_at=timezone.now()
                )
                task.facts = facts
            except Exception:
                pass
            return {
                "action": "keep_blocked",
                "status": "blocked",
                "blocker_code": root,
                "acceptance": getattr(task, "acceptance", None) or acceptance,
                "recovery": unique.get("recovery")
                or (getattr(task, "acceptance", None) or {}).get("recovery")
                or "",
            }

    wait_ok = may_enter_waiting(task)
    if (interrupt_detected or st == "awaiting_approval") and wait_ok:
        if st != "awaiting_approval":
            cas_update_task(
                task,
                holder=lease_owner,
                require_holder=bool(lease_owner),
                status="awaiting_approval",
                error_message="waiting_approval: 等待用户确认后恢复",
            )
            try:
                task.refresh_from_db()
            except Exception:
                task.status = "awaiting_approval"
            try:
                append_event(
                    task,
                    "stream_closure",
                    status="awaiting_approval",
                    payload={
                        "blocker_code": "waiting_approval",
                        "recovery": "在对话中批准工具写入/审批后继续，或调用 resume API。",
                    },
                )
            except Exception:
                pass
        return {
            "action": "waiting_approval",
            "status": "waiting_approval",
            "recovery": "批准或拒绝后 resume；勿重新下发整单。",
        }

    if st == "awaiting_approval" and not wait_ok:
        # 假审批：没有可处理审批，退回可续跑，不得继续停在 waiting_approval
        cas_update_task(
            task,
            holder=lease_owner,
            status="running",
            error_message="",
        )
        try:
            task.refresh_from_db()
        except Exception:
            task.status = "running"
        st = "running"

    if stream_disconnected and not user_stopped and not executor_crashed:
        try:
            append_event(
                task,
                "stream_disconnected",
                status=str(getattr(task, "status", "") or "running"),
                payload={
                    "reason": "chat_connection_closed",
                    "recovery": "聊天连接已关闭。任务仍由当前执行者推进，或发送「继续」接管。",
                },
            )
        except Exception:
            pass
        # 断流不是停止，也不是审批。未完成则按普通收口，禁止写成 waiting_approval。
        interrupt_detected = False

    if user_stopped or st == "cancelling":
        if st == "cancelling":
            fin = finalize_cancel(task, force=True)
        else:
            request_cancel(task)
            try:
                task.refresh_from_db()
            except Exception:
                pass
            fin = finalize_cancel(task, force=True)
        return {
            "action": "cancelled",
            "status": "cancelled",
            "finalize": fin,
            "recovery": "任务已取消；需要结果请新开任务或明确续跑指令。",
        }

    # 列表业务失败：优先于通用 acceptance_failed / 写入草稿文案
    facts_early = dict(getattr(task, "facts", None) or {})
    disc_early = dict(facts_early.get("discovery_evidence") or {})
    chk_early = incomplete_checkpoints(task)
    if disc_early.get("list_query_failed") and not disc_early.get("list_query_ok"):
        return _block_task(
            task,
            blocker_code="list_query_failed",
            reasons=list(chk_early.get("reasons") or [])
            + [
                "用例列表查询失败，检查点未完成；详情入账不能代替列表验收",
            ],
            recovery=(
                "发送「继续」按原 module_id 重试 get_testcases；"
                "列表成功后再核验约定条数的详情；禁止把任务卡标成已完成。"
            ),
            acceptance=acceptance
            or {
                "ok": False,
                "root_cause": "list_query_failed",
                "structured_results": dict(
                    facts_early.get("structured_results") or {}
                ),
            },
        )
    # 列表成功 + 详情失败：优先于通用 acceptance_failed，明确 blocked
    if chk_early["incomplete"] and (
        facts_early.get("detail_read_failed")
        or (facts_early.get("discovery_evidence") or {}).get("detail_read_failures")
    ):
        drf = dict(facts_early.get("detail_read_failed") or {})
        return _block_task(
            task,
            blocker_code="detail_read_failed",
            reasons=list(chk_early["reasons"] or [])
            + [
                x
                for x in (
                    "用例列表已读但详情业务失败，检查点未完成",
                    f"case_id={drf.get('case_id')}" if drf.get("case_id") else "",
                )
                if x
            ],
            recovery=(
                "发送「继续」重试 first_case_id 详情，或确认阻塞后保持 blocked；"
                "禁止把任务卡标成已完成。"
            ),
            acceptance=acceptance
            or {
                "ok": False,
                "root_cause": "detail_read_failed",
                "structured_results": dict(
                    facts_early.get("structured_results") or {}
                ),
            },
        )

    # 验收已明确通过 → completed
    if acceptance and acceptance.get("ok"):
        # deferred_completion 可能仍把库留在 running
        if st in OPEN_STATUSES or st == "running":
            try:
                from orchestrator_integration.execution_policy import (
                    execute_browser_acceptance_unresolved,
                )

                _unresolved = execute_browser_acceptance_unresolved(
                    dict(getattr(task, "facts", None) or {}),
                    list((acceptance or {}).get("tool_results") or []),
                )
            except Exception:
                _unresolved = ""
            if _unresolved:
                return _block_task(
                    task,
                    blocker_code="tool_unknown"
                    if str(
                        (getattr(task, "facts", None) or {}).get(
                            "tool_execution_status"
                        )
                        or ""
                    )
                    == "unknown"
                    else "business_check_pending",
                    reasons=[_unresolved],
                    recovery=(
                        "末次浏览器结果未知或业务检查未通过；"
                        "发送「继续」核对页面后再断言，禁止把 pending/unknown 标成已完成。"
                    ),
                    acceptance={
                        **dict(acceptance or {}),
                        "ok": False,
                        "reasons": list((acceptance or {}).get("reasons") or [])
                        + [_unresolved],
                    },
                )
            # 再验检查点：无完成证据不得 completed
            chk = incomplete_checkpoints(task)
            if chk["incomplete"]:
                return _block_task(
                    task,
                    blocker_code="acceptance_without_checkpoints",
                    reasons=chk["reasons"]
                    or ["验收标记通过但业务检查点未完成"],
                    recovery="发送「继续」保留原任务与授权，完成剩余检查点后再交付。",
                    acceptance=acceptance,
                )
            # 阶段4：证据门禁（缺失/矛盾 → blocked）
            try:
                from orchestrator_integration.result_evidence_delivery import (
                    gate_completion_on_evidence,
                )

                gated = gate_completion_on_evidence(task, acceptance)
                acceptance = gated.get("acceptance") or acceptance
                if not acceptance.get("ok"):
                    try:
                        from orchestrator_integration.final_response_policy import (
                            recovery_for_missing_evidence,
                        )

                        _rec = recovery_for_missing_evidence(
                            executor_mounted=bool(
                                (getattr(task, "facts", None) or {}).get(
                                    "executor_mounted", True
                                )
                            ),
                            budget_remaining=budget_remaining(task),
                            auto_continue_attempted=bool(auto_continue_attempted),
                            auto_continue_succeeded=bool(auto_continue_succeeded),
                        )
                    except Exception:
                        _rec = str(
                            acceptance.get("recovery")
                            or "服务端将自动续跑采集证据；禁止要求用户代为提供执行证据。"
                        )
                    return _block_task(
                        task,
                        blocker_code="evidence_gate_failed",
                        reasons=list(acceptance.get("reasons") or ["证据门禁未通过"]),
                        recovery=str(acceptance.get("recovery") or _rec),
                        acceptance=acceptance,
                    )
            except Exception:
                pass
            evt = apply_acceptance(task, acceptance)
            try:
                append_event(
                    task,
                    "stream_closure",
                    status="completed",
                    payload={"acceptance_ok": True},
                )
            except Exception:
                pass
            return {
                "action": "completed",
                "status": "completed",
                "event": evt,
                "acceptance": acceptance,
            }
        return {
            "action": "keep",
            "status": normalize_status(st),
            "acceptance": acceptance,
        }

    # 验收已失败且已 blocked
    if acceptance is not None and not acceptance.get("ok"):
        if st in OPEN_STATUSES or st == "running":
            _acc_recovery = str(acceptance.get("recovery") or "")
            _reasons_early = [str(x) for x in (acceptance.get("reasons") or [])]
            _deferred_early = bool(acceptance.get("deferred_completion")) or any(
                x in _reasons_early
                for x in (
                    "not_last_stage_defer_completion",
                    "last_stage_pending_evidence",
                )
            )
            # 检查点/浏览器断言已过却因未末阶段 defer：禁止假 acceptance_failed
            if _deferred_early:
                try:
                    from orchestrator_integration.agent_runtime import (
                        acceptance_evidence_ready,
                        apply_acceptance,
                    )

                    _fx_ready = dict(getattr(task, "facts", None) or {})
                    if acceptance_evidence_ready(_fx_ready):
                        stages = list(getattr(task, "stage_plan", None) or [])
                        ids = [
                            str(s.get("stage_id") or "")
                            for s in stages
                            if isinstance(s, dict) and s.get("stage_id")
                        ]
                        cur = str(getattr(task, "current_stage", "") or "")
                        if ids and cur and cur != ids[-1]:
                            type(task).objects.filter(pk=task.pk).update(
                                current_stage=ids[-1],
                                updated_at=timezone.now(),
                            )
                            task.current_stage = ids[-1]
                        # 清粘滞 missing_evidence / acceptance_failed
                        try:
                            fx2 = dict(getattr(task, "facts", None) or {})
                            ub = dict(fx2.get("unique_blocker") or {})
                            code = str(
                                ub.get("blocker_code")
                                or fx2.get("halt_agent_loop_reason")
                                or ""
                            )
                            if code in {
                                "missing_evidence",
                                "evidence_gate_failed",
                                "acceptance_failed",
                            }:
                                fx2.pop("unique_blocker", None)
                                fx2["halt_agent_loop"] = False
                                fx2.pop("halt_agent_loop_reason", None)
                                task.facts = fx2
                                type(task).objects.filter(pk=task.pk).update(
                                    facts=fx2,
                                    updated_at=timezone.now(),
                                )
                        except Exception:
                            pass
                        acc2 = dict(acceptance)
                        acc2["ok"] = True
                        acc2.pop("deferred_completion", None)
                        acc2["reasons"] = [
                            r
                            for r in _reasons_early
                            if r
                            not in {
                                "not_last_stage_defer_completion",
                                "last_stage_pending_evidence",
                            }
                        ]
                        evt = apply_acceptance(task, acc2)
                        if str(evt.get("status") or "") == "completed" or (
                            getattr(task, "status", "") == "completed"
                        ):
                            return {
                                "action": "completed",
                                "status": "completed",
                                "event": evt,
                                "acceptance": acc2,
                            }
                        # 门禁仍拦：保持 running，勿标 acceptance_failed
                        if str(getattr(task, "status", "") or "") in OPEN_STATUSES | {
                            "running",
                        }:
                            try:
                                type(task).objects.filter(pk=task.pk).update(
                                    status="running",
                                    updated_at=timezone.now(),
                                )
                                task.status = "running"
                            except Exception:
                                pass
                        return {
                            "action": "keep",
                            "status": "running",
                            "acceptance": {
                                **acc2,
                                "ok": False,
                                "deferred_completion": False,
                                "reasons": list(acc2.get("reasons") or [])
                                + ["evidence_ready_keep_running"],
                            },
                            "recovery": (
                                "检查点已通过但终验未完成：服务端保持 running 续跑；"
                                "禁止要求用户代为提供执行证据。"
                            ),
                        }
                except Exception:
                    pass
            try:
                from orchestrator_integration.final_response_policy import (
                    recovery_for_missing_evidence,
                )

                _codes = {
                    str((b or {}).get("blocker_code") or "")
                    for b in (acceptance.get("blockers") or [])
                    if isinstance(b, dict)
                }
                # 缺证据文案必须反映本轮是否已尝试续跑，避免「将自动续跑」却已 STREAM_END
                if _codes & {
                    "missing_evidence",
                    "verified_without_evidence",
                    "evidence_gate_failed",
                    "executor_bind_mismatch",
                }:
                    _acc_recovery = recovery_for_missing_evidence(
                        executor_mounted=bool(
                            (getattr(task, "facts", None) or {}).get(
                                "executor_mounted", True
                            )
                        )
                        and "executor_bind_mismatch" not in _codes,
                        budget_remaining=budget_remaining(task),
                        auto_continue_attempted=bool(auto_continue_attempted),
                        auto_continue_succeeded=bool(auto_continue_succeeded),
                    )
                elif not _acc_recovery:
                    _acc_recovery = (
                        "查看 acceptance.reasons 与工具明细；"
                        "由服务端续跑或恢复挂载，禁止要求用户代为提供执行证据。"
                    )
            except Exception:
                if not _acc_recovery:
                    _acc_recovery = (
                        "查看 acceptance.reasons 与工具明细；由服务端续跑恢复。"
                    )
            _acc_codes = {
                str((b or {}).get("blocker_code") or "")
                for b in (acceptance.get("blockers") or [])
                if isinstance(b, dict)
            }
            _primary = "acceptance_failed"
            if "module_case_coverage_incomplete" in _acc_codes:
                _primary = "module_case_coverage_incomplete"
                _acc_recovery = (
                    "同一 session 继续执行剩余模块用例并落截图/断言；"
                    "禁止抽样交付；发送「继续」由服务端续跑。"
                )
            elif _acc_codes & {
                "missing_evidence",
                "evidence_gate_failed",
                "verified_without_evidence",
            }:
                _primary = next(
                    iter(
                        _acc_codes
                        & {
                            "missing_evidence",
                            "evidence_gate_failed",
                            "verified_without_evidence",
                        }
                    )
                )
            return _block_task(
                task,
                blocker_code=_primary,
                reasons=list(acceptance.get("reasons") or ["业务验收未通过"]),
                recovery=_acc_recovery,
                acceptance=acceptance,
            )
        return {
            "action": "keep",
            "status": normalize_status(st),
            "acceptance": acceptance,
        }

    chk = incomplete_checkpoints(task)
    has_budget = budget_remaining(task)

    # 预算已耗尽：优先给出预算类阻塞码（比无进展阈值更具体）
    if chk["incomplete"] and not has_budget:
        snap = chk["budget"]
        if no_business_progress(task) and snap["used_tool_actions"] > 0:
            return _block_task(
                task,
                blocker_code="budget_exhausted_no_business_progress",
                reasons=chk["reasons"]
                + [
                    f"工具预算已耗尽 "
                    f"{snap['used_tool_actions']}/{snap['max_tool_actions']}，"
                    f"但业务检查点仍为 "
                    f"{snap['completed_business_steps']}/{snap['expected_business_steps']}"
                    "（工具调用很多但业务未推进）"
                ],
                recovery=(
                    "发送「继续」前先核对超时/选择器/浏览器异常；"
                    "缩小目标或提高预算，禁止把工具空转告成已完成。"
                ),
                acceptance=acceptance,
            )
        return _block_task(
            task,
            blocker_code="budget_exhausted",
            reasons=chk["reasons"]
            + [
                f"工具预算已耗尽 "
                f"{snap['used_tool_actions']}/{snap['max_tool_actions']}"
            ],
            recovery="提高预算或缩小目标后发送「继续」；勿要求用户点名工具。",
            acceptance=acceptance,
        )

    if tool_error and chk["incomplete"]:
        return _block_task(
            task,
            blocker_code="tool_error_incomplete",
            reasons=chk["reasons"] + ["工具调用异常，任务未完成"],
            recovery="检查工具错误与环境后发送「继续」；未知结果先核对再重试。",
            acceptance=acceptance,
        )

    # 执行循环护栏：预算仍有余量时的无进展阈值 / fetch 滞留 / 同类失败
    try:
        from orchestrator_integration.execution_loop_control import (
            FETCH_CONDITIONS_STALL_TOOLS,
            NO_PROGRESS_TOOL_THRESHOLD,
            effective_tools_without_business_progress,
        )

        from orchestrator_integration.execution_loop_control import (
            apply_loop_block as _apply_loop_block,
        )

        facts = dict(getattr(task, "facts", None) or {})
        tools_since = effective_tools_without_business_progress(task)
        identical = dict(facts.get("identical_failure") or {})
        if (
            no_business_progress(task)
            and tools_since >= NO_PROGRESS_TOOL_THRESHOLD
            and chk["incomplete"]
        ):
            return _apply_loop_block(
                task,
                {
                    "block": True,
                    "blocker_code": "no_business_progress_threshold",
                    "wait_kind": "no_business_progress_threshold",
                    "reasons": list(chk["reasons"])
                    + [
                        f"工具调用 {tools_since} 次仍无业务进展"
                        f"（阈值 {NO_PROGRESS_TOOL_THRESHOLD}）；"
                        "工具准备/权限检查空转不能继续显示为正常执行。"
                    ],
                    "recovery": (
                        "取得检查点合格证据后再继续；禁止把工具空转告成正常执行中。"
                    ),
                    "acceptance": acceptance or {},
                },
            )
        if (
            str(getattr(task, "current_stage", "") or "") == "fetch_conditions"
            and tools_since >= FETCH_CONDITIONS_STALL_TOOLS
            and chk["incomplete"]
        ):
            return _apply_loop_block(
                task,
                {
                    "block": True,
                    "blocker_code": "fetch_conditions_stall",
                    "wait_kind": "fetch_conditions_stall",
                    "reasons": list(chk["reasons"])
                    + [
                        "条件检索阶段滞留过久；完成后必须转入 check_executable，"
                        "缺环境时明确阻塞。"
                    ],
                    "recovery": (
                        "推进到可执行性检查，或报告缺失的 Skill/执行器后 blocked。"
                    ),
                    "acceptance": acceptance or {},
                },
            )
        if int(identical.get("streak") or 0) >= 2 and chk["incomplete"]:
            return _block_task(
                task,
                blocker_code="identical_failure_cap",
                reasons=chk["reasons"]
                + [
                    f"同类失败连续 {identical.get('streak')} 次："
                    f"{identical.get('error_code') or identical.get('summary') or ''}"
                ],
                recovery="停止原样重试；核对超时/选择器后更换策略再「继续」。",
                acceptance=acceptance,
            )
    except Exception:
        pass

    if chk["incomplete"] and has_budget:
        # 本轮应已尝试 auto-continue；仍未完成则明确阻塞，禁止悬挂 running
        if auto_continue_attempted and auto_continue_succeeded:
            # 续跑成功但检查点仍未齐：再给 blocked（模型可能只说了话没做完）
            return _block_task(
                task,
                blocker_code="incomplete_after_continue",
                reasons=chk["reasons"],
                recovery="发送「继续」完成剩余检查点；系统将保留原任务进度与授权。",
                acceptance=acceptance,
            )
        if auto_continue_attempted and not auto_continue_succeeded:
            return _block_task(
                task,
                blocker_code="auto_continue_failed",
                reasons=chk["reasons"] + ["服务端自动续跑未完成业务检查点"],
                recovery="发送「继续」或检查执行器/浏览器会话后恢复；勿重新下发整单。",
                acceptance=acceptance,
            )
        # 未尝试续跑（例如无 commission 路径）：仍不得留 running
        return _block_task(
            task,
            blocker_code="incomplete_checkpoints",
            reasons=chk["reasons"] + ["对话流已结束但业务检查点未完成"],
            recovery="发送「继续」自动续跑未完成步骤；预算充足时不应重新挂载工具。",
            acceptance=acceptance,
        )

    # 无明确检查点（expected=0）但仍 running：流结束必须收口
    if st in OPEN_STATUSES or st == "running":
        if acceptance and acceptance.get("ok"):
            evt = apply_acceptance(task, acceptance)
            return {"action": "completed", "status": "completed", "event": evt}
        return _block_task(
            task,
            blocker_code="stream_ended_without_terminal",
            reasons=["对话流结束时任务仍为执行中，且无完整验收证据"],
            recovery="若任务应继续，发送「继续」；若已完成请补充证据后 assert/交付。",
            acceptance=acceptance
            or {"ok": False, "reasons": ["stream_ended_without_terminal"]},
        )

    if st == "blocked":
        facts_keep = dict(getattr(task, "facts", None) or {})
        unique_keep = dict(facts_keep.get("unique_blocker") or {})
        if not unique_keep.get("blocker_code"):
            err = str(getattr(task, "error_message", "") or "")
            if err.startswith("no_progress_loop"):
                code = "no_progress_loop"
            elif "orchestrator_advance_failed" in err:
                code = "orchestrator_advance_failed"
            elif chk.get("incomplete"):
                code = "incomplete_checkpoints"
            else:
                code = "blocked_without_code"
            biz = str(facts_keep.get("business_check_status") or "")
            reasons = list(chk.get("reasons") or [])
            if biz == "passed":
                reasons.append("单次脚本业务检查已通过，任务仍有未收口项")
            elif biz:
                reasons.append(f"business_check_status={biz}")
            if err:
                reasons.append(err[:240])
            return _block_task(
                task,
                blocker_code=code,
                reasons=reasons or ["任务已阻塞，但原先没有记录阻塞码"],
                recovery=(
                    "发送「继续」按剩余检查点推进。"
                    "没有断言的探测脚本不能当作业务通过。"
                ),
                acceptance=acceptance,
            )
    return {
        "action": "keep",
        "status": normalize_status(st),
        "acceptance": acceptance,
    }


def reconcile_stale_running_tasks(
    *,
    older_than_seconds: int = 900,
    limit: int = 50,
) -> Dict[str, Any]:
    """进程重启后：租约过期仍 running 的任务 → blocked。"""
    from datetime import timedelta

    from orchestrator_integration.models import AgentTask

    now = timezone.now()
    cutoff = now - timedelta(seconds=max(60, older_than_seconds))
    # 告警写入会刷新 updated_at；租约已过期的 running 仍须回收，避免悬挂被账面刷新掩盖。
    qs = (
        AgentTask.objects.filter(status="running")
        .filter(Q(updated_at__lt=cutoff) | Q(lease_expires_at__lt=now))
        .order_by("updated_at")[:limit]
    )
    closed = []
    for task in qs:
        lease_exp = getattr(task, "lease_expires_at", None)
        if lease_exp and lease_exp > now:
            continue
        marked = {"unknown_writes": []}
        try:
            from orchestrator_integration.resume_execution import (
                VERIFICATION_RECOVERY,
                mark_interrupted_steps,
            )

            marked = mark_interrupted_steps(task)
            task.refresh_from_db()
        except Exception:
            marked = {"unknown_writes": []}
        unknown_writes = list(marked.get("unknown_writes") or [])
        if unknown_writes:
            keys = [
                str(item.get("idempotency_key") or item.get("operation_id") or "")
                for item in unknown_writes
            ]
            result = _block_task(
                task,
                blocker_code="uncertain_side_effect",
                reasons=["执行中断时仍有未写回结果的写入，须先核对远端"],
                recovery=VERIFICATION_RECOVERY
                + ((" 核对键：" + "，".join(k for k in keys if k)) if keys else ""),
            )
            try:
                facts = dict(task.facts or {})
                facts["write_verification_entries"] = unknown_writes
                if unknown_writes:
                    facts["write_verification_entry"] = {
                        "cta": "reconcile_write",
                        "label": "核对远端写入结果",
                        **unknown_writes[0],
                    }
                task.facts = facts
                type(task).objects.filter(pk=task.pk).update(facts=facts)
            except Exception:
                pass
        else:
            result = _block_task(
                task,
                blocker_code="process_interrupted",
                reasons=["执行进程中断或租约过期，任务未正常收口"],
                recovery="发送「继续」从已保存进度恢复；有副作用步骤先核对再执行。",
            )
        closed.append(
            {
                "task_id": task.public_task_id or str(task.pk),
                "result": result.get("action"),
            }
        )
    return {"closed": closed, "count": len(closed)}
