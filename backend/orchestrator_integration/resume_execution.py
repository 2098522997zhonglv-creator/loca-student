"""第 2 阶段：续跑与幂等。

恢复时先读步骤记录：已完成跳过；未知结果先核对；副作用同键禁止盲目重放。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from orchestrator_integration.idempotency import (
    build_idempotency_key,
    should_inject_idempotency,
)
from orchestrator_integration.reconcile import (
    build_reconcile_plan,
    collect_uncertain_steps,
    is_uncertain_result,
)


_SIDE_EFFECT_MARKERS = (
    "add_to_cart",
    "submit_order",
    "checkout",
    "pay",
    "create_",
    "update_",
    "delete_",
    "publish",
    "upload",
    "write",
    "set_input_files",
    "execute_testcase",
    "run_testcase",
    "click",
    "submit",
    "fill(",
    "type(",
    "press(",
)

# 只读核对：超时后允许用持久会话检查状态，不算副作用重做
_READ_INSPECT_MARKERS = (
    "page_info",
    "page.url",
    "page.title",
    "screenshot",
    "current_url",
    "wait_for_load",
    "content()",
    "title()",
    "final_url",
    "http_status",
    "get_execution_record",
    "get_execution_records",
    "--action get_",
    "--action list_",
    "--action search",
    "--action preview",
)


VERIFICATION_RECOVERY = (
    "未决写入须先按远端单号或幂等键核对。"
    "核对入口：查询原业务操作记录；无法确认前保持阻塞，禁止更换调用 ID 重做写入。"
)


def _step_idempotency_key(step: Dict[str, Any]) -> str:
    evidence = step.get("evidence") if isinstance(step.get("evidence"), dict) else {}
    structured = (
        step.get("structured_result")
        if isinstance(step.get("structured_result"), dict)
        else {}
    )
    key = (
        (evidence or {}).get("idempotency_key")
        or structured.get("idempotency_key")
        or ""
    )
    return str(key or "")


def _normalize_command(command: str = "") -> str:
    return " ".join(str(command or "").split())


def skill_from_step(step: Dict[str, Any]) -> str:
    tool_input = step.get("tool_input") if isinstance(step.get("tool_input"), dict) else {}
    return str(
        (tool_input or {}).get("skill_name")
        or step.get("tool_name")
        or ""
    )


def command_from_step(step: Dict[str, Any]) -> str:
    return _command_from_input(step.get("tool_input"))


def is_write_step(step: Dict[str, Any]) -> bool:
    return is_side_effect_command(skill_from_step(step), command_from_step(step)) or (
        is_side_effect_command(str(step.get("tool_name") or ""), command_from_step(step))
    )


def business_idempotency_key(
    task,
    *,
    skill_name: str = "",
    command: str = "",
    operation_id: str = "",
) -> str:
    """业务动作幂等键：不含模型调用 ID，同一动作的多次尝试共用。"""
    return build_idempotency_key(
        task_id=str(
            getattr(task, "public_task_id", None) or getattr(task, "pk", "") or ""
        ),
        skill_name=skill_name or "",
        command=command or "",
        resource_key=operation_id or "",
    )


def same_business_action(
    step: Dict[str, Any], skill_name: str = "", command: str = ""
) -> bool:
    step_cmd = _normalize_command(command_from_step(step))
    cand_cmd = _normalize_command(command)
    if step_cmd and cand_cmd and step_cmd == cand_cmd:
        return True
    return fingerprint_match(step, skill_name, command)


def find_prior_action_step(
    task,
    *,
    skill_name: str = "",
    command: str = "",
    statuses: Optional[Sequence[str]] = None,
) -> Optional[Dict[str, Any]]:
    wanted = set(statuses or [])
    for step in reversed(load_task_steps(task)):
        if wanted and str(step.get("status") or "") not in wanted:
            continue
        if same_business_action(step, skill_name, command):
            return step
    return None


def allocate_business_operation_id(
    task,
    *,
    skill_name: str = "",
    command: str = "",
) -> str:
    """批准/业务动作 ID：重试沿用原 ID，不用模型调用 ID。"""
    prior = find_prior_action_step(
        task,
        skill_name=skill_name,
        command=command,
        statuses=("succeeded", "failed", "unknown", "running", "pending"),
    )
    if prior and str(prior.get("operation_id") or "").strip():
        return str(prior.get("operation_id")).strip()
    try:
        from orchestrator_integration.tool_result import new_operation_id

        return new_operation_id()
    except Exception:
        import uuid

        return uuid.uuid4().hex[:16]


def unresolved_write_steps(task) -> List[Dict[str, Any]]:
    rows = []
    for step in load_task_steps(task):
        st = str(step.get("status") or "")
        if st not in {"pending", "running", "unknown"}:
            continue
        if is_write_step(step):
            rows.append(step)
    return rows


def unresolved_write_blocks_dispatch(
    task,
    *,
    skill_name: str = "",
    command: str = "",
) -> Optional[Dict[str, Any]]:
    """未决写入未核对前，禁止再派发写入。只读核对仍允许。"""
    if not (
        is_side_effect_command(skill_name, command)
        or is_side_effect_command("", command)
    ):
        return None
    prior_ok = find_prior_action_step(
        task,
        skill_name=skill_name,
        command=command,
        statuses=("succeeded",),
    )
    if prior_ok:
        return {
            "status": "skipped",
            "execution_status": "skipped",
            "reason": "idempotent_replay_blocked",
            "skip": True,
            "operation_id": prior_ok.get("operation_id") or "",
            "idempotency_key": _step_idempotency_key(prior_ok),
            "summary": "成功动作不重做，复用原业务操作凭证。",
        }
    unresolved = unresolved_write_steps(task)
    if not unresolved:
        return None
    hit = unresolved[0]
    key = _step_idempotency_key(hit) or business_idempotency_key(
        task,
        skill_name=skill_from_step(hit),
        command=command_from_step(hit),
        operation_id=str(hit.get("operation_id") or ""),
    )
    plan = build_reconcile_plan(
        skill_name=skill_from_step(hit) or skill_name,
        text=str(hit.get("tool_output_summary") or ""),
        status="unknown",
        structured=hit.get("structured_result")
        if isinstance(hit.get("structured_result"), dict)
        else None,
    )
    return {
        "status": "unknown",
        "execution_status": "unknown",
        "reason": "uncertain_must_reconcile",
        "must_reconcile": True,
        "skip": True,
        "operation_id": hit.get("operation_id") or "",
        "idempotency_key": key,
        "step_id": hit.get("step_id") or "",
        "reconcile": plan,
        "summary": VERIFICATION_RECOVERY,
        "verification_entry": verification_entry_for_step(task, hit),
    }


def verification_entry_for_step(task, step: Dict[str, Any]) -> Dict[str, Any]:
    key = _step_idempotency_key(step) or business_idempotency_key(
        task,
        skill_name=skill_from_step(step),
        command=command_from_step(step),
        operation_id=str(step.get("operation_id") or ""),
    )
    structured = (
        step.get("structured_result")
        if isinstance(step.get("structured_result"), dict)
        else {}
    )
    evidence = step.get("evidence") if isinstance(step.get("evidence"), dict) else {}
    remote_id = str(
        structured.get("remote_object_id")
        or evidence.get("remote_object_id")
        or ""
    )
    return {
        "cta": "reconcile_write",
        "label": "核对远端写入结果",
        "operation_id": str(step.get("operation_id") or ""),
        "idempotency_key": key,
        "remote_object_id": remote_id,
        "hint": VERIFICATION_RECOVERY,
    }


def load_task_steps(task) -> List[Dict[str, Any]]:
    from orchestrator_integration.models import AgentStep

    rows = (
        AgentStep.objects.filter(task=task)
        .order_by("step_number")
        .values(
            "id",
            "step_number",
            "step_id",
            "stage_id",
            "status",
            "tool_name",
            "tool_input",
            "tool_output_summary",
            "param_fingerprint",
            "operation_id",
            "structured_result",
            "evidence",
            "attempt_count",
        )
    )
    return [dict(r) for r in rows]


def is_side_effect_command(skill_name: str = "", command: str = "") -> bool:
    blob = (command or "").lower()
    if not blob.strip():
        # 空命令无法证明是写入；结构化 action/params 必须先编译再判定
        return False
    try:
        from orchestrator_integration.skill_catalog import resolve_action_side_effect

        effect = resolve_action_side_effect(skill_name or "", command or "")
        if effect == "read":
            return False
        if effect in {"write", "irreversible", "execute"}:
            return True
    except Exception:
        pass
    if any(m in blob for m in _READ_INSPECT_MARKERS):
        return False
    if not should_inject_idempotency(skill_name or "", command or ""):
        # should_inject false means read-like → not side effect for replay guard
        if any(m in blob for m in _SIDE_EFFECT_MARKERS):
            return True
        return False
    return True


def build_resume_plan(task) -> Dict[str, Any]:
    """根据已保存步骤生成续跑计划。"""
    steps = load_task_steps(task)
    completed: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    uncertain: List[Dict[str, Any]] = []
    open_steps: List[Dict[str, Any]] = []
    side_effect_keys: List[str] = []

    for s in steps:
        st = str(s.get("status") or "")
        item = {
            "step_number": s.get("step_number"),
            "step_id": s.get("step_id"),
            "stage_id": s.get("stage_id"),
            "tool_name": s.get("tool_name"),
            "status": st,
            "param_fingerprint": s.get("param_fingerprint") or "",
            "operation_id": s.get("operation_id") or "",
            "idempotency_key": _step_idempotency_key(s),
            "input_summary": _input_summary(s.get("tool_input")),
            "output_summary": (s.get("tool_output_summary") or "")[:240],
        }
        if st in {"succeeded", "skipped"}:
            if st == "succeeded":
                completed.append(item)
            else:
                skipped.append(item)
            key = item["idempotency_key"]
            if key and is_side_effect_command(
                str(s.get("tool_name") or ""),
                _command_from_input(s.get("tool_input")),
            ):
                side_effect_keys.append(key)
        elif st == "failed":
            failed.append(item)
        elif st == "unknown" or is_uncertain_result(
            str(s.get("tool_output_summary") or ""), st
        ) or (
            st in {"pending", "running"} and is_write_step(s)
        ):
            plan = build_reconcile_plan(
                skill_name=str(s.get("tool_name") or ""),
                text=str(s.get("tool_output_summary") or ""),
                status="unknown" if st in {"pending", "running"} else (st or "unknown"),
                structured=s.get("structured_result")
                if isinstance(s.get("structured_result"), dict)
                else None,
            )
            item["status"] = "unknown" if st in {"pending", "running"} else st
            item["skill_name"] = skill_from_step(s)
            item["command"] = command_from_step(s)
            item["reconcile"] = plan
            item["verification_entry"] = verification_entry_for_step(task, s)
            uncertain.append(item)
        elif st in {"pending", "running", "awaiting_approval"}:
            open_steps.append(item)

    # 阶段完成情况
    facts = dict(getattr(task, "facts", None) or {})
    done_stages = [
        str(x)
        for x in (facts.get("completed_stage_ids") or [])
        if not isinstance(x, dict)
    ]
    stages = [
        str(s.get("stage_id") or "")
        for s in (getattr(task, "stage_plan", None) or [])
        if isinstance(s, dict) and s.get("stage_id")
    ]
    remaining_stages = [sid for sid in stages if sid and sid not in set(done_stages)]

    must_reconcile = bool(uncertain)
    return {
        "task_id": getattr(task, "public_task_id", None) or str(getattr(task, "pk", "")),
        "must_reconcile": must_reconcile,
        "completed_steps": completed,
        "skipped_steps": skipped,
        "failed_steps": failed,
        "uncertain_steps": uncertain,
        "open_steps": open_steps,
        "side_effect_idempotency_keys": sorted(set(side_effect_keys)),
        "completed_stage_ids": done_stages,
        "remaining_stages": remaining_stages,
        "hint": format_resume_plan_hint(
            {
                "must_reconcile": must_reconcile,
                "completed_steps": completed,
                "uncertain_steps": uncertain,
                "remaining_stages": remaining_stages,
                "side_effect_idempotency_keys": side_effect_keys,
                "frozen_query_target": _frozen_query_target_from_task(task),
                "captcha_wait": facts.get("captcha_wait") or {},
                "write_ledger": facts.get("write_ledger") or [],
                "session_login_required": bool(
                    facts.get("session_login_required")
                    or (
                        isinstance(facts.get("resume_plan"), dict)
                        and facts["resume_plan"].get("session_login_required")
                    )
                ),
            }
        ),
        "frozen_query_target": _frozen_query_target_from_task(task),
        "session_login_required": bool(facts.get("session_login_required")),
    }


def _frozen_query_target_from_task(task) -> Dict[str, Any]:
    """续跑时锁定原 project/module/case 与已成功 operation_id。"""
    facts = dict(getattr(task, "facts", None) or {})
    ctx = dict(facts.get("query_context") or {})
    disc = dict(facts.get("discovery_evidence") or {})
    struct = dict(facts.get("structured_results") or {})
    module_id = (
        ctx.get("frozen_module_id")
        or ctx.get("module_id")
        or disc.get("list_module_id")
        or struct.get("list_module_id")
    )
    project_id = (
        ctx.get("frozen_project_id")
        or ctx.get("project_id")
        or disc.get("list_project_id")
        or disc.get("modules_project_id")
        or struct.get("list_project_id")
    )
    first_case = (
        ctx.get("first_case_id")
        or disc.get("first_case_id")
        or struct.get("first_case_id")
    )
    return {
        "project_id": project_id,
        "module_id": module_id,
        "first_case_id": first_case,
        "modules_operation_id": disc.get("modules_operation_id")
        or struct.get("modules_operation_id")
        or "",
        "list_operation_id": disc.get("list_operation_id")
        or struct.get("list_operation_id")
        or "",
        "detail_operation_ids": list(
            disc.get("detail_operation_ids")
            or struct.get("detail_operation_ids")
            or []
        )[:10],
        "pending_case_ids": _pending_case_ids(disc),
        "public_task_id": str(getattr(task, "public_task_id", "") or ""),
    }


def _pending_case_ids(disc: Dict[str, Any]) -> list:
    done = {str(item) for item in (disc.get("detail_reads") or []) if item is not None}
    pending = []
    for item in disc.get("list_case_ids") or []:
        if item is None or str(item) in done:
            continue
        pending.append(item)
        if len(pending) >= 8:
            break
    return pending


def format_resume_plan_hint(plan: Dict[str, Any]) -> str:
    lines = ["【续跑计划·操作级幂等】"]
    completed = plan.get("completed_steps") or []
    if completed:
        lines.append(
            f"- 已完成 {len(completed)} 步中的副作用动作可跳过"
            f"（operation_id="
            + ",".join(
                str(s.get("operation_id") or s.get("step_id") or "")
                for s in completed[:6]
            )
            + "）。"
        )
    lines.append(
        "- 只读操作按种类幂等：列表查询 ≠ 详情查询 ≠ 截图读取；"
        "同一 case_id 出现在列表中，不能当作已完成详情/截图而跳过。"
    )
    frozen = plan.get("frozen_query_target") or {}
    if frozen:
        bits = []
        if frozen.get("project_id") is not None:
            bits.append(f"project_id={frozen.get('project_id')}")
        if frozen.get("module_id") is not None:
            bits.append(f"module_id={frozen.get('module_id')}")
        if frozen.get("first_case_id") is not None:
            bits.append(f"first_case_id={frozen.get('first_case_id')}")
        if bits:
            lines.append(
                "- 必须续接原查询目标（禁止静默改换）：" + "，".join(bits)
            )
        ops = []
        if frozen.get("modules_operation_id"):
            ops.append(f"modules_op={frozen.get('modules_operation_id')}")
        if frozen.get("list_operation_id"):
            ops.append(f"list_op={frozen.get('list_operation_id')}")
        if frozen.get("detail_operation_ids"):
            ops.append(
                "detail_ops="
                + ",".join(str(x) for x in (frozen.get("detail_operation_ids") or [])[:4])
            )
        if ops:
            lines.append("- 已有证据 operation_id 必须沿用：" + "；".join(ops))
        lines.append(
            "- 「继续」= 同一 task_id / 同一检查点账本；禁止重新规划换 module。"
        )
        pending = frozen.get("pending_case_ids") or []
        if frozen.get("module_id") is not None:
            sample = "、".join(str(item) for item in pending[:8]) or "该模块列表里还没读过详情的用例"
            lines.append(
                "- 「继续执行其他用例」只从 module_id="
                + str(frozen.get("module_id"))
                + " 尚未跑过的用例里选："
                + sample
                + "。不要再并发 get_testcases 其他模块。"
            )
    uncertain = plan.get("uncertain_steps") or []
    if uncertain:
        lines.append(
            "- 存在结果未知步骤：先核对原动作状态（查询记录/页面/接口），"
            "禁止盲目重放同一写入。"
        )
        for u in uncertain[:3]:
            rec = u.get("reconcile") or {}
            lines.append(
                f"  · step={u.get('step_id')} tool={u.get('tool_name')} "
                f"→ {rec.get('reconcile_action') or 'query_original_record'}"
            )
    remaining = plan.get("remaining_stages") or []
    if remaining:
        lines.append(
            "- 未完成阶段（计划未完成前禁止结束执行器）："
            + " → ".join(remaining[:8])
        )
    keys = plan.get("side_effect_idempotency_keys") or []
    if keys:
        lines.append(
            f"- 已成功副作用幂等键 {len(set(keys))} 个：相同键再次调用应跳过/返回原证据。"
        )
    captcha = plan.get("captcha_wait") or {}
    if isinstance(captcha, dict) and (
        captcha.get("page_url") or captcha.get("screenshot")
    ):
        lines.append(
            "- 停在验证码等待：任务 "
            + str(captcha.get("task_id") or "")
            + "，浏览器会话 "
            + str(captcha.get("browser_session_id") or "当前会话")
            + "，页面 "
            + str(captcha.get("page_url") or "当前登录页")
            + "，截图 "
            + str(captcha.get("screenshot") or "")
            + (
                "。登录页已丢失，先重新打开业务页或登录，再继续原任务。"
                if captcha.get("page_lost") or captcha.get("resume_in_place") is False
                else (
                    "。本轮用户原文就是验证码。留在当前 page 上填写用户名、密码和验证码并点击登录。"
                    "禁止 page.goto、page.reload 和 location 跳转，刷新后验证码会变。"
                )
            )
        )
    if plan.get("session_login_required"):
        lines.append(
            "- session_login_required=True：先登录到业务页（离开 /login），"
            "再继续用例/工具栏探测；未登录的 checkbox 超时不算进展。"
        )
    writes = [
        row
        for row in (plan.get("write_ledger") or [])
        if isinstance(row, dict) and row.get("success")
    ]
    if writes:
        last = writes[-1]
        lines.append(
            "- 已核对写入 "
            + f"{last.get('method')} {last.get('url')} "
            + f"对象 {last.get('object_hint') or '-'}。"
            "恢复时先确认该写入是否生效，再决定复用、更新或新建。"
        )
    if len(lines) == 1:
        lines.append("- 无已保存步骤；按当前阶段正常执行。")
    return "\n".join(lines)


def format_execution_diagnosis_hint(task) -> str:
    """诊断追问：把 prior 任务卡阻塞/未完成原因压成可直接回答的约束提示。"""
    facts = dict(getattr(task, "facts", None) or {})
    try:
        from orchestrator_integration.task_state_closure import public_progress_view

        view = public_progress_view(task) or {}
    except Exception:
        view = {}
    lines = [
        "【执行诊断·回答约束】",
        "用户在追问「为什么其余用例没有运行 / 具体原因」。"
        "本轮禁止重新 get_modules / get_testcases / list_* discovery，"
        "禁止新开执行批次；必须基于下列任务卡事实用中文给出具体原因。",
    ]
    tid = (
        view.get("task_id")
        or getattr(task, "public_task_id", None)
        or getattr(task, "pk", "")
    )
    lines.append(
        f"- task_id={tid} status={view.get('status') or getattr(task, 'status', '')} "
        f"stage={view.get('current_stage') or getattr(task, 'current_stage', '')}"
    )
    wait_label = str(view.get("wait_label") or "").strip()
    root = str(view.get("root_cause") or view.get("wait_kind") or "").strip()
    if wait_label or root:
        lines.append(
            f"- 主阻塞：{wait_label or root}"
            + (f"（code={root}）" if root and root != wait_label else "")
        )
    reasons = list(view.get("reasons") or [])
    if reasons:
        lines.append("- 未完成原因：" + "；".join(str(r) for r in reasons[:8]))
    remaining = list(view.get("remaining_stages") or [])
    if remaining:
        lines.append("- 未完成阶段：" + " → ".join(str(s) for s in remaining[:8]))
    biz = view.get("business_progress") or {}
    if isinstance(biz, dict) and (biz.get("expected") or biz.get("text")):
        lines.append(
            f"- 业务进度：{biz.get('text') or (str(biz.get('completed')) + '/' + str(biz.get('expected')))}"
        )
    unique = dict(facts.get("unique_blocker") or {})
    if unique:
        detail = (
            unique.get("message")
            or unique.get("reason")
            or unique.get("detail")
            or unique.get("stop_condition")
            or ""
        )
        lines.append(
            "- unique_blocker="
            + str(unique.get("blocker_code") or unique.get("wait_kind") or "")
            + (f" detail={detail}" if detail else "")
        )
    captcha = dict(facts.get("captcha_wait") or {})
    if captcha:
        lines.append(
            "- captcha_wait："
            + f"page={captcha.get('page_url') or '当前登录页'} "
            + f"screenshot={captcha.get('screenshot') or '-'} "
            + f"resume_submitted={captcha.get('resume_submitted')} "
            + f"browser_session={captcha.get('browser_session_id') or '当前会话'}。"
            "其余用例未跑是因为卡在登录/验证码等待，不是被静默跳过。"
        )
    ledger = dict(facts.get("execute_ledger") or {})
    if ledger.get("enabled"):
        lines.append(
            "- execute_ledger："
            f"step={ledger.get('current_step')} "
            f"frozen_module={ledger.get('frozen_module_id')} "
            f"pending={list(ledger.get('pending_case_ids') or [])[:8]} "
            f"completed={list(ledger.get('completed_case_ids') or [])[:8]} "
            f"login_ready={ledger.get('login_ready')}"
        )
    if facts.get("session_login_required") or (
        isinstance(facts.get("resume_plan"), dict)
        and facts["resume_plan"].get("session_login_required")
    ):
        lines.append(
            "- session_login_required=True：持久浏览器会话可能已 idle 掉线。"
            "续跑第一步必须登录（helpers.loginAdminViaUC 或表单），"
            "确认 URL 离开 /login / SSO 后再点列表/工具栏；"
            "未登录时的 checkbox 超时不算业务进展。"
        )
    if isinstance(facts.get("resume_cleared_no_progress"), dict):
        cleared = facts["resume_cleared_no_progress"]
        lines.append(
            "- 已清除无进展粘滞："
            f"from_blocker={cleared.get('from_blocker') or '-'} "
            f"from_stage={cleared.get('from_stage') or '-'}；"
            "计数已归零，请先补登再推进检查点。"
        )
    halt = str(facts.get("halt_agent_loop_reason") or "").strip()
    if halt:
        lines.append(f"- halt_agent_loop_reason={halt}")
    acceptance = dict(getattr(task, "acceptance", None) or {})
    if acceptance.get("unique_blocker_code") or acceptance.get("root_cause"):
        lines.append(
            "- acceptance："
            + str(
                acceptance.get("unique_blocker_code")
                or acceptance.get("root_cause")
                or ""
            )
            + (
                f" stop={acceptance.get('stop_condition')}"
                if acceptance.get("stop_condition")
                else ""
            )
        )
    lines.append(
        "- 回答时只引用以上 blocker_code / wait_kind / reasons / captcha_wait；"
        "不要编造预算门控或未出现在卡片上的原因。"
    )
    return "\n".join(lines)


def _command_from_input(tool_input: Any) -> str:
    if isinstance(tool_input, dict):
        command = str(
            tool_input.get("command")
            or tool_input.get("script")
            or tool_input.get("raw")
            or ""
        )
        if command.strip():
            return command
        action = str(tool_input.get("action") or "").strip()
        if action:
            try:
                from orchestrator_integration.skill_command_guard import (
                    resolve_skill_invocation,
                )

                resolved = resolve_skill_invocation(
                    str(tool_input.get("skill_name") or ""),
                    command="",
                    action=action,
                    params=tool_input.get("params"),
                )
                if resolved.get("ok"):
                    return str(resolved.get("command") or "")
            except Exception:
                return command
        return command
    return str(tool_input or "")


def _input_summary(tool_input: Any, limit: int = 240) -> str:
    if tool_input is None:
        return ""
    if isinstance(tool_input, dict):
        blob = {
            k: tool_input.get(k)
            for k in ("skill_name", "command", "script", "action", "testcase_id")
            if k in tool_input
        } or tool_input
        text = str(blob)
    else:
        text = str(tool_input)
    text = " ".join(text.split())
    return text[:limit]


def find_succeeded_side_effect(
    task,
    *,
    skill_name: str = "",
    command: str = "",
    idempotency_key: str = "",
) -> Optional[Dict[str, Any]]:
    """若相同幂等键（或指纹）已成功，返回原步骤摘要供跳过重放。"""
    key = idempotency_key or ""
    if not key and skill_name:
        key = build_idempotency_key(
            task_id=str(
                getattr(task, "public_task_id", None) or getattr(task, "pk", "") or ""
            ),
            skill_name=skill_name,
            command=command or "",
        )
    if not key:
        return None
    for s in load_task_steps(task):
        if str(s.get("status") or "") != "succeeded":
            continue
        if _step_idempotency_key(s) == key or same_business_action(
            s, skill_name, command
        ):
            return {
                "skip": True,
                "reason": "idempotent_replay_blocked",
                "idempotency_key": key,
                "step_id": s.get("step_id"),
                "operation_id": s.get("operation_id"),
                "output_summary": (s.get("tool_output_summary") or "")[:500],
                "structured_result": s.get("structured_result") or {},
                "evidence": s.get("evidence") or {},
            }
    return None


def guard_side_effect_replay(
    task,
    *,
    skill_name: str = "",
    command: str = "",
) -> Dict[str, Any]:
    """执行前守卫：副作用且同键已成功 → 跳过；同键未知 → 禁止重放并要求核对。"""
    if task is None:
        return {"skip": False}
    if not is_side_effect_command(skill_name, command):
        return {"skip": False, "reason": "not_side_effect"}
    hit = find_succeeded_side_effect(
        task, skill_name=skill_name, command=command
    )
    if hit:
        return hit
    # 同键未知：不得盲目重试
    key = build_idempotency_key(
        task_id=str(
            getattr(task, "public_task_id", None) or getattr(task, "pk", "") or ""
        ),
        skill_name=skill_name or "",
        command=command or "",
    )
    for s in load_task_steps(task):
        st = str(s.get("status") or "")
        if (
            st not in {"unknown", "running", "pending"}
            and not is_uncertain_result(
                str(s.get("tool_output_summary") or ""), st
            )
        ):
            continue
        if st in {"running", "pending"} and not is_write_step(s):
            continue
        if (
            _step_idempotency_key(s) == key
            or same_business_action(s, skill_name, command)
            or (
                not _step_idempotency_key(s)
                and fingerprint_match(s, skill_name, command)
            )
        ):
            plan = build_reconcile_plan(
                skill_name=skill_name or str(s.get("tool_name") or ""),
                text=str(s.get("tool_output_summary") or ""),
                status="unknown",
                structured=s.get("structured_result")
                if isinstance(s.get("structured_result"), dict)
                else None,
            )
            return {
                "skip": True,
                "reason": "uncertain_must_reconcile",
                "must_reconcile": True,
                "idempotency_key": key,
                "step_id": s.get("step_id"),
                "operation_id": s.get("operation_id"),
                "reconcile": plan,
                "output_summary": (s.get("tool_output_summary") or "")[:500],
                "structured_result": {
                    "status": "unknown",
                    "reason": "uncertain_must_reconcile",
                    "reconcile": plan,
                },
                "evidence": s.get("evidence") or {},
            }
    return {"skip": False, "reason": "no_prior_success"}


def fingerprint_match(step: Dict[str, Any], skill_name: str, command: str) -> bool:
    """无幂等键时，用工具名+命令指纹近似匹配。"""
    from orchestrator_integration.agent_runtime import fingerprint_payload

    fp = str(step.get("param_fingerprint") or "")
    if not fp:
        return False
    candidate = fingerprint_payload(
        {"skill_name": skill_name, "command": command}
    )
    # 也比对仅 command / tool_input 形态
    alt = fingerprint_payload({"command": command})
    ti = step.get("tool_input")
    if isinstance(ti, dict):
        step_cmd = _command_from_input(ti)
        if step_cmd and step_cmd.strip() == (command or "").strip():
            return True
    return fp in {candidate, alt}


def enrich_structured_with_side_effect_state(
    structured: Optional[Dict[str, Any]],
    *,
    before: Optional[Dict[str, Any]] = None,
    after: Optional[Dict[str, Any]] = None,
    idempotency_key: str = "",
) -> Dict[str, Any]:
    """写入调用前后状态，供未知结果核对。"""
    data = dict(structured or {})
    evidence = dict(data.get("evidence") or {})
    if before is not None:
        evidence["side_effect_before"] = before
    if after is not None:
        evidence["side_effect_after"] = after
    if idempotency_key:
        evidence["idempotency_key"] = idempotency_key
        data["idempotency_key"] = idempotency_key
    data["evidence"] = evidence
    return data


def mark_interrupted_steps(task) -> Dict[str, Any]:
    """过期/中断时同步处理未结束步骤：可能已发出的写入置 unknown，沿用原业务操作 ID。"""
    from orchestrator_integration.models import AgentStep

    marked_writes: List[Dict[str, Any]] = []
    marked_reads: List[Dict[str, Any]] = []
    for step in AgentStep.objects.filter(
        task=task, status__in=("pending", "running")
    ).order_by("step_number"):
        row = {
            "step_id": step.step_id,
            "operation_id": step.operation_id,
            "tool_name": step.tool_name,
            "tool_input": step.tool_input,
            "status": step.status,
            "structured_result": step.structured_result,
            "evidence": step.evidence,
            "tool_output_summary": step.tool_output_summary,
        }
        skill = skill_from_step(row)
        command = command_from_step(row)
        evidence = dict(step.evidence or {}) if isinstance(step.evidence, dict) else {}
        structured = (
            dict(step.structured_result or {})
            if isinstance(step.structured_result, dict)
            else {}
        )
        op_id = str(step.operation_id or "").strip()
        key = str(
            evidence.get("idempotency_key")
            or structured.get("idempotency_key")
            or ""
        )
        if not key and is_write_step(row):
            key = business_idempotency_key(
                task,
                skill_name=skill,
                command=command,
                operation_id=op_id,
            )
        evidence.update(
            {
                "tool_call_id": evidence.get("tool_call_id") or step.step_id,
                "process_instance_id": getattr(task, "public_task_id", "") or "",
                "operation_id": op_id,
                "idempotency_key": key,
                "target": step.stage_id or getattr(task, "current_stage", "") or "",
            }
        )
        structured["operation_id"] = op_id
        if key:
            structured["idempotency_key"] = key
        if is_write_step(row):
            step.status = "unknown"
            step.tool_output_summary = (
                step.tool_output_summary
                or "执行中断：写入请求可能已发出，结果未写回"
            )[:2000]
            structured["status"] = "unknown"
            evidence["interrupted_write"] = True
            marked_writes.append(
                {
                    "step_id": step.step_id,
                    "operation_id": op_id,
                    "idempotency_key": key,
                }
            )
        else:
            step.status = "failed"
            step.tool_output_summary = (
                step.tool_output_summary or "只读步骤在中断时未完成，可按策略重试"
            )[:2000]
            structured["status"] = "failed"
            marked_reads.append({"step_id": step.step_id, "operation_id": op_id})
        step.evidence = evidence
        step.structured_result = structured
        step.save(
            update_fields=[
                "status",
                "tool_output_summary",
                "evidence",
                "structured_result",
            ]
        )
    return {
        "unknown_writes": marked_writes,
        "interrupted_reads": marked_reads,
    }


def recover_unresolved_writes(
    task,
    *,
    lease_owner: str = "",
    mark_interrupted: bool = True,
) -> Dict[str, Any]:
    """恢复时先按远端单号或幂等键查证未决写入；无法核对则保持阻塞并给出核对入口。"""
    from orchestrator_integration.action_receipt import (
        apply_action_receipts,
        item_from_structured,
    )
    from orchestrator_integration.models import AgentStep

    if mark_interrupted:
        mark_interrupted_steps(task)
        try:
            task.refresh_from_db()
        except Exception:
            pass

    items: List[Dict[str, Any]] = []
    entries: List[Dict[str, Any]] = []
    for step in AgentStep.objects.filter(task=task, status="unknown").order_by(
        "step_number"
    ):
        row = {
            "step_id": step.step_id,
            "operation_id": step.operation_id,
            "tool_name": step.tool_name,
            "tool_input": step.tool_input,
            "status": step.status,
            "structured_result": step.structured_result,
            "evidence": step.evidence,
            "tool_output_summary": step.tool_output_summary,
        }
        skill = skill_from_step(row)
        command = command_from_step(row)
        key = _step_idempotency_key(row) or business_idempotency_key(
            task,
            skill_name=skill,
            command=command,
            operation_id=str(step.operation_id or ""),
        )
        structured = (
            dict(step.structured_result)
            if isinstance(step.structured_result, dict)
            else {}
        )
        evidence = dict(step.evidence) if isinstance(step.evidence, dict) else {}
        item = item_from_structured(
            {
                "status": "unknown",
                "operation_id": step.operation_id or "",
                "remote_object_id": structured.get("remote_object_id")
                or evidence.get("remote_object_id")
                or "",
                "idempotency_key": key,
                "skill_name": skill,
                "summary": step.tool_output_summary or "uncertain_must_reconcile",
                "step_id": step.step_id,
            },
            skill_name=skill,
            command=command,
            summary=step.tool_output_summary or "",
            idempotency_key=key,
        )
        item["step_id"] = step.step_id
        items.append(item)
        entries.append(verification_entry_for_step(task, row))

    if not items:
        return {
            "still_unknown": False,
            "checked": False,
            "items": [],
            "verification_entries": [],
            "hint": "",
        }

    try:
        from orchestrator_integration.runtime.lease_service import (
            reopen_generation_for_resume,
        )

        reopen_generation_for_resume(task)
        task.refresh_from_db()
    except Exception:
        pass
    transition = apply_action_receipts(
        task,
        items,
        source="auto_resume",
        finalize=False,
        persist_steps=True,
        lease_owner=lease_owner or str(getattr(task, "lease_owner", "") or ""),
        lease_generation=getattr(task, "lease_generation", None),
        release_lease_on_exit=False,
    )
    try:
        task.refresh_from_db()
    except Exception:
        pass

    remaining = []
    remaining_entries = []
    for step in AgentStep.objects.filter(task=task, status="unknown").order_by(
        "step_number"
    ):
        row = {
            "step_id": step.step_id,
            "operation_id": step.operation_id,
            "tool_name": step.tool_name,
            "tool_input": step.tool_input,
            "status": step.status,
            "structured_result": step.structured_result,
            "evidence": step.evidence,
            "tool_output_summary": step.tool_output_summary,
        }
        remaining.append(row)
        remaining_entries.append(verification_entry_for_step(task, row))

    still_unknown = bool(remaining)
    hint = ""
    if still_unknown:
        hint = VERIFICATION_RECOVERY
        try:
            from orchestrator_integration.task_state_closure import _block_task

            keys = [
                str(e.get("idempotency_key") or e.get("operation_id") or "")
                for e in remaining_entries
                if e
            ]
            _block_task(
                task,
                blocker_code="uncertain_side_effect",
                reasons=["存在结果未写回的写入，须先核对远端结果"],
                recovery=hint
                + ((" 核对键：" + "，".join(k for k in keys if k)) if keys else ""),
            )
            facts = dict(getattr(task, "facts", None) or {})
            facts["write_verification_entry"] = remaining_entries[0]
            facts["write_verification_entries"] = remaining_entries
            task.facts = facts
            type(task).objects.filter(pk=task.pk).update(facts=facts)
        except Exception:
            pass
    else:
        facts = dict(getattr(task, "facts", None) or {})
        facts.pop("write_verification_entry", None)
        facts.pop("write_verification_entries", None)
        unique = dict(facts.get("unique_blocker") or {})
        update_fields = {"facts": facts}
        if str(unique.get("blocker_code") or "") in {
            "uncertain_side_effect",
            "process_interrupted",
        }:
            facts.pop("unique_blocker", None)
            facts["halt_agent_loop"] = False
            facts.pop("halt_agent_loop_reason", None)
            if str(getattr(task, "status", "") or "") == "blocked":
                update_fields["status"] = "running"
                update_fields["error_message"] = ""
                task.status = "running"
        task.facts = facts
        type(task).objects.filter(pk=task.pk).update(**update_fields)
        _mark_recovered_write_checkpoint(task, transition)

    try:
        from orchestrator_integration.long_task_runtime import remaining_checkpoints

        remaining_after = remaining_checkpoints(task)
    except Exception:
        remaining_after = []

    return {
        "still_unknown": still_unknown,
        "remaining_checkpoints": remaining_after,
        "checked": True,
        "items": (transition or {}).get("items") or items,
        "transition": transition,
        "verification_entries": remaining_entries or entries,
        "hint": hint,
        "verification_entry": (remaining_entries or entries or [None])[0],
    }


def _mark_recovered_write_checkpoint(task, transition: Optional[Dict[str, Any]]) -> None:
    """远端核对成功后，已完成的写入检查点不再留在剩余步骤里。回读仍单独保留。"""
    from orchestrator_integration.action_receipt import _plan_requires_readback
    from orchestrator_integration.execute_flow_guard import update_checkpoint_evidence

    if task is None:
        return
    facts = dict(getattr(task, "facts", None) or {})
    if _plan_requires_readback(task, facts):
        return
    stage = str(getattr(task, "current_stage", "") or "").strip()
    if not stage:
        return
    items = list((transition or {}).get("items") or [])
    success = next(
        (
            item
            for item in items
            if isinstance(item, dict) and str(item.get("status") or "") == "success"
        ),
        None,
    )
    if success is None:
        ledger = facts.get("action_receipts") if isinstance(facts.get("action_receipts"), dict) else {}
        success = next(
            (
                item
                for item in ledger.values()
                if isinstance(item, dict) and str(item.get("status") or "") == "success"
            ),
            None,
        )
    if success is None:
        return
    facts = update_checkpoint_evidence(
        facts,
        stage_id=stage,
        status="passed",
        evidence={
            "source": "write_reconcile",
            "operation_id": success.get("operation_id") or "",
            "remote_object_id": success.get("remote_object_id") or "",
        },
        reason="remote_write_confirmed",
    )
    task.facts = facts
    type(task).objects.filter(pk=task.pk).update(facts=facts)


def resume_preflight_v2(task) -> Dict[str, Any]:
    """扩展 resume_preflight：附带完整续跑计划。"""
    # 续跑入口才收口未结束步骤；首次执行不走这里。
    try:
        mark_interrupted_steps(task)
        task.refresh_from_db()
    except Exception:
        pass
    plan = build_resume_plan(task)
    uncertain = collect_uncertain_steps(load_task_steps(task))
    extra_writes = [
        s
        for s in (plan.get("uncertain_steps") or [])
        if str(s.get("status") or "") == "unknown"
    ]
    merged = list(plan.get("uncertain_steps") or []) or list(uncertain)
    if extra_writes and not merged:
        merged = extra_writes
    must = bool(plan.get("must_reconcile") or merged or uncertain)
    hint = plan.get("hint") or ""
    if must and VERIFICATION_RECOVERY not in hint:
        hint = (hint + "\n" if hint else "") + VERIFICATION_RECOVERY
    resume_policy = {}
    try:
        from orchestrator_integration.runtime.resume_policy import (
            evaluate_resume_execution,
        )

        resume_policy = evaluate_resume_execution(task, user_continue=True)
    except Exception:
        resume_policy = {}
    return {
        "must_reconcile": must,
        "uncertain_steps": merged or uncertain,
        "resume_plan": plan,
        "resume_policy": resume_policy,
        "hint": hint,
        "verification_entry": (
            (merged[0].get("verification_entry") if merged else None)
            or (
                verification_entry_for_step(task, load_task_steps(task)[-1])
                if must and load_task_steps(task)
                else None
            )
        ),
    }
