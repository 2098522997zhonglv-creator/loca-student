"""统一 Agent 运行时辅助层（FR04/FR07/FR10）。

HTTP 入口仍在 agent_loop_view；本模块负责任务持久化、租约、预算、事件与验收收尾。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import traceback
import uuid
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

from asgiref.sync import sync_to_async
from django.db import transaction
from django.utils import timezone

from orchestrator_integration.runtime.lease_service import (
    acquire_lease,
    heartbeat_lease,
    park_for_approval,
    release_lease,
    try_claim_execution,
)

logger = logging.getLogger(__name__)

DEFAULT_BUDGET = {
    "max_tool_steps": 28,
    "used_tool_steps": 0,
    "max_retries": 3,
    "used_retries": 0,
    "max_tokens": 0,
    "used_tokens": 0,
    "max_duration_ms": 0,
    "used_duration_ms": 0,
}


def _new_public_id() -> str:
    return uuid.uuid4().hex[:16]


def fingerprint_payload(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def apply_goal_correction(task, message: str) -> Dict[str, Any]:
    """RC20：商品/素材纠正 → bump plan_version + evidence_epoch，作废下游证据。"""
    from orchestrator_integration.models import AgentTask
    from orchestrator_integration.turn_context import extract_goal_correction

    patch = extract_goal_correction(message)
    if not patch:
        return {"ok": False, "error_code": "no_correction_detected"}
    scope = dict(task.task_scope or {})
    facts = dict(task.facts or {})
    old_url = str(scope.get("target_url") or "")
    if patch.get("target_url"):
        scope["target_url"] = patch["target_url"]
        scope["previous_target_url"] = old_url
    if patch.get("material_path"):
        scope["material_path"] = patch["material_path"]
    if patch.get("material_changed"):
        scope["material_changed"] = True
    # 作废下游证据，并把旧 typed id 记入 stale 列表（RC22）
    epoch = int(facts.get("evidence_epoch") or 0) + 1
    facts["evidence_epoch"] = epoch
    stale = list(facts.get("stale_typed_ids") or [])
    for k in ("cart_id", "cart_item_id", "order_sn"):
        old = facts.get(k)
        if old:
            stale.append(str(old))
    for item in facts.get("typed_ids") or []:
        if isinstance(item, dict) and item.get("id"):
            stale.append(str(item["id"]))
        elif item:
            stale.append(str(item))
    facts["stale_typed_ids"] = list(dict.fromkeys(stale))[-50:]
    for k in list(facts.keys()):
        if k.startswith("cart_") or k in {
            "cart_id",
            "cart_item_id",
            "order_sn",
            "typed_ids",
            "last_delivery",
        }:
            facts.pop(k, None)
    facts["invalidated_downstream"] = {
        "reason": "goal_correction",
        "epoch": epoch,
        "at": timezone.now().isoformat(),
        "patch": patch,
    }
    new_ver = int(task.plan_version or 1) + 1
    AgentTask.objects.filter(pk=task.pk).update(
        task_scope=scope,
        facts=facts,
        plan_version=new_ver,
        updated_at=timezone.now(),
    )
    task.task_scope = scope
    task.facts = facts
    task.plan_version = new_ver
    append_event(
        task,
        "goal_corrected",
        status=task.status or "running",
        payload={
            "plan_version": new_ver,
            "evidence_epoch": epoch,
            "patch": patch,
        },
    )
    return {
        "ok": True,
        "plan_version": new_ver,
        "evidence_epoch": epoch,
        "patch": patch,
    }


def create_or_resume_task(
    *,
    session,
    user,
    project_id: Optional[int],
    goal: str,
    commission,
    auth_scope: Optional[Dict[str, Any]] = None,
    stage_plan: Optional[List[Dict[str, Any]]] = None,
    lease_owner: str = "",
    turn_relation: str = "",
    config_overrides: Optional[Dict[str, Any]] = None,
    resume_task_id: str = "",
) -> Any:
    """创建新任务或复用同会话未完成任务。

    实现已迁至 ``orchestrator_integration.runtime``：
    ResumePolicy 决策 → LeaseService 租约 → TaskStore 持久化。
    """
    from orchestrator_integration.runtime.create_or_resume import (
        create_or_resume_task as _impl,
    )

    return _impl(
        session=session,
        user=user,
        project_id=project_id,
        goal=goal,
        commission=commission,
        auth_scope=auth_scope,
        stage_plan=stage_plan,
        lease_owner=lease_owner,
        turn_relation=turn_relation,
        config_overrides=config_overrides,
        resume_task_id=resume_task_id,
    )


def topup_budget_for_user_continuation(
    task,
    *,
    playbook_id: str = "",
    tool_add: int = 0,
    token_add: int = 50_000,
) -> Dict[str, Any]:
    """每次用户明确续跑且预算耗尽时分配下一预算批次，不改 deny/allow。

    用户续跑是显式的新执行请求；不能用“上一批次没有业务进展”拒绝它。
    自动循环仍由当前轮的工具硬上限、任务时长和服务端总硬上限约束。
    """
    from orchestrator_integration.action_auth import expand_budget_only
    from orchestrator_integration.models import AgentTask
    from orchestrator_integration.task_execution_config import SERVER_HARD_CAPS
    from orchestrator_integration.task_orchestrator.budget_presets import (
        build_layer_budget_preset,
        infer_plan_kind,
        topup_add_for_plan_kind,
    )

    budget = dict(task.budget or {})
    task_scope = dict(getattr(task, "task_scope", None) or {})
    auth_scope = dict(getattr(task, "auth_scope", None) or {})
    stage_plan = list(getattr(task, "stage_plan", None) or [])
    node_ids = [
        str(stage.get("stage_id") or "")
        for stage in stage_plan
        if isinstance(stage, dict) and stage.get("stage_id")
    ]
    saved_preset = auth_scope.get("budget_preset")
    if not isinstance(saved_preset, dict):
        saved_preset = {}
    persisted_kind = str(
        auth_scope.get("plan_kind")
        or saved_preset.get("plan_kind")
        or ""
    )
    _facts_for_goal = dict(getattr(task, "facts", None) or {})
    plan_kind = infer_plan_kind(
        node_ids=node_ids,
        playbook_id=persisted_kind or playbook_id,
        message=str(task_scope.get("raw_goal") or getattr(task, "goal", "") or ""),
        task_goal=_facts_for_goal.get("task_goal")
        or ((_facts_for_goal.get("task_plan") or {}).get("task_goal") if isinstance(_facts_for_goal.get("task_plan"), dict) else None),
    )
    preset = build_layer_budget_preset(
        plan_kind=plan_kind,
        estimated_nodes=len(stage_plan),
        message=str(task_scope.get("raw_goal") or getattr(task, "goal", "") or ""),
    )
    used = int(
        budget.get("used_tool_actions") or budget.get("used_tool_steps") or 0
    )
    reserved = int(budget.get("reserved_tool_actions") or 0)
    max_a = int(
        budget.get("max_tool_actions") or budget.get("max_tool_steps") or 28
    )
    remaining = max_a - used - reserved
    out: Dict[str, Any] = {
        "tool_topup": None,
        "token_topup": None,
        "remaining_before": remaining,
    }

    if tool_add > 0:
        add = int(tool_add)
    else:
        add = topup_add_for_plan_kind(plan_kind)
    if remaining <= add:
        # Existing tasks may have been created under a smaller/incorrect profile.
        # Rebase to the persisted goal's current profile before adding a new tranche.
        planned_max = preset.total_tool_actions()
        target_max = min(
            max(max_a + add, planned_max),
            int(SERVER_HARD_CAPS.get("max_tool_actions") or 1000),
        )
        add = max(1, target_max - max_a)
        expanded = expand_budget_only(
            task,
            add_tool_actions=add,
            reason="user_continuation_auto_topup",
        )
        out["tool_topup"] = expanded
        if expanded.get("ok"):
            logger.info(
                "AgentTask user continuation budget batch task=%s +%s → max=%s",
                getattr(task, "public_task_id", None) or task.pk,
                add,
                expanded.get("max_tool_actions"),
            )
        out["plan_kind"] = plan_kind
        out["planned_tool_actions"] = planned_max

    # Migrate older tasks to the workload-sized resource profile on explicit resume.
    used_tok = int(budget.get("used_tokens") or 0)
    max_tok = int(budget.get("max_tokens") or 0)
    hard_tok = int(SERVER_HARD_CAPS.get("max_tokens") or 2_000_000)
    token_target = max(max_tok, int(preset.max_tokens or 0))
    if max_tok > 0 and used_tok >= max_tok and token_add > 0:
        token_target = max(token_target, max_tok + int(token_add))
    token_target = min(token_target, hard_tok)

    fresh = dict(task.budget or {})
    changed = False
    if token_target > max_tok:
        fresh["max_tokens"] = token_target
        fresh["last_token_expand"] = {
            "from": max_tok,
            "to": token_target,
            "reason": "user_continuation_workload_rebase",
            "used_tokens_at_expand": used_tok,
            "plan_kind": plan_kind,
            "at": timezone.now().isoformat(),
        }
        out["token_topup"] = {"ok": True, "max_tokens": token_target}
        changed = True
    for key, value in (
        ("max_model_calls", preset.max_model_calls),
        ("max_duration_seconds", preset.max_duration_seconds),
        ("max_duration_ms", preset.max_duration_seconds * 1000),
    ):
        if int(fresh.get(key) or 0) < int(value or 0):
            fresh[key] = int(value)
            changed = True
    if changed:
        AgentTask.objects.filter(pk=task.pk).update(
            budget=fresh,
            updated_at=timezone.now(),
        )
        task.budget = fresh
    return out


def assert_task_access(
    task, *, user_id: int, project_id: Optional[int] = None, session_id: str = ""
) -> Dict[str, Any]:
    """归属校验（FR05.1）：用户/项目成员/任务归属统一入口（R25）。"""
    if task.user_id and int(task.user_id) != int(user_id):
        return {"ok": False, "error_code": "permission_denied"}
    if (
        project_id is not None
        and task.project_id is not None
        and int(task.project_id) != int(project_id)
    ):
        return {"ok": False, "error_code": "project_mismatch"}
    # 任务绑定项目时，当前用户必须是项目成员（即便任务归属本人）
    effective_project_id = task.project_id
    if effective_project_id is not None:
        try:
            from projects.models import Project, ProjectMember

            project = Project.objects.filter(pk=effective_project_id).first()
            if project is not None:
                is_creator = int(getattr(project, "creator_id", 0) or 0) == int(user_id)
                is_member = ProjectMember.objects.filter(
                    project_id=effective_project_id, user_id=user_id
                ).exists()
                if not is_creator and not is_member:
                    return {"ok": False, "error_code": "project_membership_denied"}
        except Exception:
            # 项目模块不可用时不放宽：有 project_id 却无法核验则拒绝
            return {"ok": False, "error_code": "project_membership_denied"}
    if session_id:
        try:
            sid = task.session.session_id
        except Exception:
            sid = ""
        if sid and sid != session_id:
            return {"ok": False, "error_code": "session_mismatch"}
    return {"ok": True}


def resume_preflight(task) -> Dict[str, Any]:
    """恢复前核对：不确定步骤必须先 reconcile；附带续跑幂等计划（阶段2）。"""
    try:
        from orchestrator_integration.resume_execution import resume_preflight_v2

        return resume_preflight_v2(task)
    except Exception:
        from orchestrator_integration.models import AgentStep
        from orchestrator_integration.reconcile import collect_uncertain_steps

        steps = list(
            AgentStep.objects.filter(task=task)
            .order_by("step_number")
            .values(
                "step_id",
                "tool_name",
                "status",
                "tool_output_summary",
                "structured_result",
                "operation_id",
                "evidence",
                "param_fingerprint",
                "tool_input",
            )[:100]
        )
        uncertain = collect_uncertain_steps(steps)
        return {
            "must_reconcile": bool(uncertain),
            "uncertain_steps": uncertain,
            "hint": (
                "存在未核对的副作用步骤：先查询原动作状态，禁止盲目重放。"
                if uncertain
                else ""
            ),
        }


def _budget_remaining(budget: Dict[str, Any]) -> Tuple[int, int, int, int]:
    """返回 (used, reserved, max_steps, remaining)。"""
    used = int(
        budget.get("used_tool_actions", budget.get("used_tool_steps", 0)) or 0
    )
    reserved = int(budget.get("reserved_tool_actions") or 0)
    max_steps = int(
        budget.get("max_tool_actions", budget.get("max_tool_steps", 28)) or 28
    )
    remaining = max(0, max_steps - used - reserved)
    return used, reserved, max_steps, remaining


def reserve_tool_actions(task, n: int) -> Tuple[bool, int, str]:
    """批次预留工具额度（FR07 / 交付物：预算预留结算）。

    预留占用可用额度，未启动项在 release 后不计实耗。
    """
    from orchestrator_integration.models import AgentTask

    want = max(0, int(n or 0))
    if want <= 0:
        return True, 0, "ok"
    with transaction.atomic():
        row = AgentTask.objects.select_for_update().filter(pk=task.pk).first()
        if row is None:
            return False, 0, "task_missing"
        budget = dict(DEFAULT_BUDGET)
        budget.update(row.budget or {})
        used, reserved, max_steps, remaining = _budget_remaining(budget)
        take = min(want, remaining)
        if take <= 0:
            return (
                False,
                0,
                f"budget_tool_actions_exhausted:{used}/{max_steps}",
            )
        budget["reserved_tool_actions"] = reserved + take
        AgentTask.objects.filter(pk=row.pk, version=row.version).update(
            budget=budget,
            version=row.version + 1,
            updated_at=timezone.now(),
        )
        task.budget = budget
        task.version = row.version + 1
        return True, take, "ok"


def release_tool_reservation(task, n: Optional[int] = None) -> int:
    """释放未使用的预留；n=None 表示全部释放。返回实际释放数。"""
    from orchestrator_integration.models import AgentTask

    with transaction.atomic():
        row = AgentTask.objects.select_for_update().filter(pk=task.pk).first()
        if row is None:
            return 0
        budget = dict(DEFAULT_BUDGET)
        budget.update(row.budget or {})
        reserved = int(budget.get("reserved_tool_actions") or 0)
        if reserved <= 0:
            return 0
        release = reserved if n is None else max(0, min(int(n), reserved))
        budget["reserved_tool_actions"] = reserved - release
        AgentTask.objects.filter(pk=row.pk, version=row.version).update(
            budget=budget,
            version=row.version + 1,
            updated_at=timezone.now(),
        )
        task.budget = budget
        task.version = row.version + 1
        return release


def settle_reserved_action(task) -> Tuple[bool, str]:
    """将 1 次预留转为实耗；无预留时回退 consume_budget(tool_steps=1)。"""
    from orchestrator_integration.models import AgentTask

    with transaction.atomic():
        row = AgentTask.objects.select_for_update().filter(pk=task.pk).first()
        if row is None:
            return False, "task_missing"
        budget = dict(DEFAULT_BUDGET)
        budget.update(row.budget or {})
        used, reserved, max_steps, _rem = _budget_remaining(budget)
        if reserved >= 1:
            budget["reserved_tool_actions"] = reserved - 1
            next_used = used + 1
            budget["used_tool_actions"] = next_used
            budget["used_tool_steps"] = next_used
            AgentTask.objects.filter(pk=row.pk, version=row.version).update(
                budget=budget,
                current_step=next_used,
                version=row.version + 1,
                updated_at=timezone.now(),
            )
            task.budget = budget
            task.current_step = next_used
            task.version = row.version + 1
            return True, "ok"
    return consume_budget(task, tool_steps=1)


def consume_budget(
    task,
    *,
    tool_steps: int = 0,
    retries: int = 0,
    tokens: int = 0,
    duration_ms: int = 0,
) -> Tuple[bool, str]:
    """原子扣减预算（FR07）。"""
    from orchestrator_integration.models import AgentTask

    with transaction.atomic():
        row = AgentTask.objects.select_for_update().filter(pk=task.pk).first()
        if row is None:
            return False, "task_missing"
        budget = dict(DEFAULT_BUDGET)
        budget.update(row.budget or {})
        used_tools, reserved, max_steps, _rem = _budget_remaining(budget)
        next_steps = used_tools + tool_steps
        next_retries = int(budget.get("used_retries", 0)) + retries
        next_tokens = int(budget.get("used_tokens", 0)) + tokens
        next_duration = int(budget.get("used_duration_ms", 0)) + max(0, duration_ms)
        max_retries = int(
            budget.get("max_attempts_per_step", budget.get("max_retries", 3)) or 3
        )
        max_duration = int(
            budget.get("max_duration_ms")
            or (int(budget.get("max_duration_seconds") or 0) * 1000)
            or 0
        )
        max_tokens = int(budget.get("max_tokens", 0) or 0)
        # RC05：未启动不计实耗；可用额度 = max - used - reserved
        if tool_steps and (used_tools + reserved + tool_steps) > max_steps:
            return (
                False,
                f"budget_tool_actions_exhausted:{used_tools}/{max_steps}"
                f"|budget_tool_steps_exceeded:{used_tools}/{max_steps}"
                f"|reserved={reserved}",
            )
        if retries and next_retries > max_retries:
            return (
                False,
                f"budget_retries_exceeded:{int(budget.get('used_retries', 0))}/{max_retries}",
            )
        # R21：Token/时长等实际已发生开销仍入账；超额标记 over_budget
        exceeded = ""
        if max_duration and duration_ms and next_duration > max_duration:
            exceeded = f"budget_duration_exceeded:{next_duration}/{max_duration}"
        elif tokens and max_tokens and next_tokens > max_tokens:
            exceeded = f"budget_tokens_exceeded:{next_tokens}/{max_tokens}"
        if tool_steps:
            budget["used_tool_steps"] = next_steps
            budget["used_tool_actions"] = next_steps
        if retries:
            budget["used_retries"] = next_retries
        if tokens:
            budget["used_tokens"] = next_tokens
        if duration_ms:
            budget["used_duration_ms"] = next_duration
        if exceeded:
            budget["over_budget"] = True
            budget["over_budget_reason"] = exceeded
        AgentTask.objects.filter(pk=row.pk, version=row.version).update(
            budget=budget,
            current_step=next_steps if tool_steps else row.current_step,
            version=row.version + 1,
            updated_at=timezone.now(),
        )
        task.budget = budget
        if tool_steps:
            task.current_step = next_steps
        task.version = row.version + 1
        if exceeded:
            return False, exceeded
        return True, "ok"


def request_cancel(task) -> Dict[str, Any]:
    """将任务置为 cancelling（FR07.3）。在途步骤保留查询能力。"""
    from orchestrator_integration.models import AgentStep, AgentTask
    from orchestrator_integration.stop_signal import set_stop_signal

    task.refresh_from_db()
    if task.status in {"completed", "failed", "cancelled"}:
        return {"status": task.status, "task_id": task.public_task_id or str(task.pk), "in_flight": []}

    AgentTask.objects.filter(pk=task.pk).exclude(
        status__in=("completed", "failed", "cancelled")
    ).update(status="cancelling", updated_at=timezone.now())
    in_flight = list(
        AgentStep.objects.filter(task=task, status__in=("pending", "running")).values(
            "step_id", "tool_name", "status", "operation_id"
        )[:50]
    )
    try:
        set_stop_signal(task.session.session_id)
    except Exception:
        pass
    evt = append_event(
        task,
        "task_cancelling",
        status="cancelling",
        payload={"in_flight": in_flight},
    )
    if not in_flight:
        settled = finalize_cancel(task)
        if settled.get("status") == "cancelled":
            return {**settled, "in_flight": [], "event_id": evt.get("event_id"), "note": "无在途或未核对动作，已取消。"}
    return {
        "status": "cancelling",
        "task_id": task.public_task_id or str(task.id),
        "in_flight": in_flight,
        "event_id": evt.get("event_id"),
        "note": "已阻止新步骤；在途外部动作需继续查询，不能视为已撤销",
    }


def reopen_cancelling_task_for_resume(task) -> Dict[str, Any]:
    """用户新轮续跑时：强制收口 cancelling → 再打开为 running。

    停键后在途 finalize 可拖数分钟；期间 status=cancelling 导致 acquire_lease
    失败并被误报成 lease_held，补充指令无法接管。此处 force 取消后重开同任务。
    """
    from orchestrator_integration.models import AgentStep, AgentTask
    from orchestrator_integration.stop_signal import clear_stop_signal

    if task is None:
        return {"reopened": False, "reason": "no_task"}
    try:
        task.refresh_from_db()
    except Exception:
        pass
    st = str(getattr(task, "status", "") or "")
    if st != "cancelling":
        return {"reopened": False, "reason": f"status={st}", "status": st}

    settled = finalize_cancel(task, force=True)
    try:
        task.refresh_from_db()
    except Exception:
        pass
    # 清停键，否则新轮工具仍被 should_stop 掐掉
    try:
        sid = str(getattr(getattr(task, "session", None), "session_id", "") or "")
        if sid:
            clear_stop_signal(sid)
    except Exception:
        pass
    # 在途步骤强制收尾，避免再次被当成 uncertain 粘住
    # AgentStep 无 updated_at 字段，勿写入
    try:
        AgentStep.objects.filter(
            task=task, status__in=("pending", "running", "unknown")
        ).update(status="cancelled")
    except Exception:
        logger.warning(
            "reopen_cancelling: step cancel failed task=%s",
            getattr(task, "pk", None),
            exc_info=True,
        )

    now = timezone.now()
    AgentTask.objects.filter(pk=task.pk).update(
        status="running",
        completed_at=None,
        lease_owner="",
        lease_expires_at=None,
        error_message="",
        updated_at=now,
    )
    task.status = "running"
    task.completed_at = None
    task.lease_owner = ""
    task.lease_expires_at = None
    task.error_message = ""
    try:
        facts = dict(getattr(task, "facts", None) or {})
        facts["halt_agent_loop"] = False
        facts.pop("halt_agent_loop_reason", None)
        facts["reopened_from_cancelling"] = {
            "at": now.isoformat(),
            "prior_finalize": str(settled.get("status") or ""),
        }
        task.facts = facts
        AgentTask.objects.filter(pk=task.pk).update(facts=facts, updated_at=now)
    except Exception:
        pass
    logger.info(
        "reopen_cancelling_task_for_resume task=%s settled=%s → running",
        getattr(task, "public_task_id", None) or getattr(task, "pk", None),
        settled.get("status"),
    )
    return {
        "reopened": True,
        "status": "running",
        "task_id": task.public_task_id or str(task.pk),
        "finalize": settled,
    }


def finalize_cancel(task, *, force: bool = False) -> Dict[str, Any]:
    """确认在途结束后标记 cancelled（FR07.4 / FLOW04）。

    unknown 且带外部 execution/operation 的步骤视为未核对副作用，禁止宣称已取消。
    """
    from orchestrator_integration.models import AgentStep, AgentTask

    in_flight = list(
        AgentStep.objects.filter(task=task, status__in=("pending", "running")).values(
            "step_id", "status", "operation_id"
        )[:50]
    )
    uncertain = []
    for s in AgentStep.objects.filter(task=task, status="unknown").values(
        "step_id", "operation_id", "structured_result", "tool_output_summary"
    )[:50]:
        structured = s.get("structured_result") or {}
        data = structured.get("data") if isinstance(structured, dict) else {}
        if isinstance(data, dict) and data.get("side_effect_possible") is False:
            continue
        has_ext = bool(
            s.get("operation_id")
            or (isinstance(data, dict) and data.get("execution_id"))
            or "execution_id" in str(s.get("tool_output_summary") or "")
        )
        if has_ext:
            uncertain.append(s)
    if (in_flight or uncertain) and not force:
        return {
            "status": "cancelling",
            "task_id": task.public_task_id or str(task.id),
            "in_flight_count": len(in_flight),
            "uncertain_count": len(uncertain),
            "uncertain_steps": uncertain,
            "note": "仍有在途或未核对外部动作，保持 cancelling，不能视为业务影响已停止",
        }
    task.refresh_from_db()
    if str(getattr(task, "status", "") or "") == "cancelled":
        # 已取消：禁止再追加 task_completed / 重复终态事件
        return {
            "status": "cancelled",
            "task_id": task.public_task_id or str(task.id),
            "in_flight_count": 0,
            "uncertain_count": 0,
            "deduped": True,
        }
    updated = AgentTask.objects.filter(pk=task.pk, status="cancelling").update(
        status="cancelled",
        completed_at=timezone.now(),
        updated_at=timezone.now(),
        lease_owner="",
        lease_expires_at=None,
    )
    if not updated and str(getattr(task, "status", "") or "") != "cancelling":
        # 非 cancelling 且非 cancelled：不伪造完成事件
        return {
            "status": str(getattr(task, "status", "") or ""),
            "task_id": task.public_task_id or str(task.id),
            "in_flight_count": len(in_flight),
            "uncertain_count": len(uncertain),
            "note": "任务非 cancelling，未写入取消终态",
        }
    try:
        task.refresh_from_db()
    except Exception:
        pass
    append_event(
        task,
        "task_cancelled",
        status="cancelled",
        payload={
            "public_task_id": getattr(task, "public_task_id", "") or "",
            "task_pk": getattr(task, "pk", None),
        },
    )
    return {
        "status": "cancelled",
        "task_id": task.public_task_id or str(task.id),
        "in_flight_count": 0,
        "uncertain_count": 0,
    }


def create_task_event(
    task,
    event_type: str,
    *,
    status: str = "",
    step_id: str = "",
    payload: Optional[Dict[str, Any]] = None,
):
    """在任务行锁内分配序号并写入事件。并发插入不会拿到同一个序号。"""
    import time

    from django.db import IntegrityError, OperationalError
    from django.db.models import F, Max

    from orchestrator_integration.models import AgentTask, TaskEvent

    safe_payload = dict(_redact(payload or {}) or {})
    last_error = None
    for attempt in range(32):
        try:
            with transaction.atomic():
                locked = (
                    AgentTask.objects.select_for_update().filter(pk=task.pk).first()
                )
                if locked is None:
                    raise RuntimeError("task_missing")
                # SQLite 忽略行锁。先写任务行，让本事务拿到写锁后再读最大序号。
                AgentTask.objects.filter(pk=task.pk).update(
                    lease_owner=F("lease_owner")
                )
                terminal_types = {
                    "task_completed",
                    "task_blocked",
                    "task_failed",
                    "task_cancelled",
                }
                current_gen = int(getattr(locked, "lease_generation", 0) or 0)
                if event_type in terminal_types:
                    if safe_payload.get("lease_generation") in (None, ""):
                        safe_payload["lease_generation"] = current_gen
                    expected_type = {
                        "completed": "task_completed",
                        "blocked": "task_blocked",
                        "failed": "task_failed",
                        "cancelled": "task_cancelled",
                    }.get(str(locked.status or ""), "")
                    existing_terminal = list(
                        TaskEvent.objects.filter(
                            task_id=task.pk, event_type__in=terminal_types
                        ).order_by("sequence")
                    )
                    live_terminal = [
                        ev
                        for ev in existing_terminal
                        if not (
                            isinstance(ev.payload, dict) and ev.payload.get("superseded")
                        )
                    ]

                    def _same_generation(ev) -> bool:
                        payload = ev.payload if isinstance(ev.payload, dict) else {}
                        ev_gen = payload.get("lease_generation")
                        if ev_gen in (None, ""):
                            return current_gen == 0
                        return int(ev_gen or 0) == current_gen

                    same_type = [
                        ev
                        for ev in live_terminal
                        if ev.event_type == event_type and _same_generation(ev)
                    ]
                    if same_type:
                        return same_type[-1]
                    if expected_type and event_type != expected_type:
                        matching = [
                            ev for ev in live_terminal if ev.event_type == expected_type
                        ]
                        if matching:
                            return matching[-1]
                        if live_terminal:
                            return live_terminal[-1]
                current = (
                    TaskEvent.objects.filter(task_id=task.pk).aggregate(
                        top=Max("sequence")
                    )["top"]
                    or 0
                )
                seq = int(current) + 1
                event_id = (
                    f"{task.public_task_id or task.id}-{seq}-{uuid.uuid4().hex[:6]}"
                )
                created = TaskEvent.objects.create(
                    task_id=task.pk,
                    event_id=event_id,
                    sequence=seq,
                    step_id=step_id or "",
                    event_type=event_type,
                    status=status or "",
                    payload=safe_payload,
                )
                if event_type in terminal_types:
                    for ev in TaskEvent.objects.filter(
                        task_id=task.pk, event_type__in=terminal_types
                    ).exclude(pk=created.pk):
                        payload = dict(ev.payload or {}) if isinstance(ev.payload, dict) else {}
                        if payload.get("superseded"):
                            continue
                        payload["superseded"] = True
                        ev.payload = payload
                        ev.save(update_fields=["payload"])
                return created
        except (IntegrityError, OperationalError) as exc:
            last_error = exc
            time.sleep(min(0.02 * (attempt + 1), 0.25))
    raise last_error


def append_event(
    task,
    event_type: str,
    *,
    status: str = "",
    step_id: str = "",
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    from django.utils import timezone

    row = create_task_event(
        task,
        event_type,
        status=status,
        step_id=step_id,
        payload=payload,
    )
    seq = int(row.sequence)
    event_id = row.event_id
    safe_payload = dict(row.payload or {})
    # D11/FR10.1：普通 append_event 返回必须含时间与配置版本字段
    occurred = row.created_at or timezone.now()
    occurred_iso = occurred.isoformat()
    budget = getattr(task, "budget", None) or {}
    config_version = (
        budget.get("config_version")
        or getattr(task, "plan_version", None)
        or getattr(task, "version", None)
        or 0
    )
    return {
        "schema_version": 1,
        "type": event_type,
        "event_type": event_type,
        "task_id": task.public_task_id or str(task.id),
        "event_id": event_id,
        "sequence": seq,
        "step_id": step_id or "",
        "status": status or "",
        "payload": safe_payload,
        "occurred_at": occurred_iso,
        "observed_at": occurred_iso,
        "time": occurred_iso,
        "created_at": occurred_iso,
        "config_version": int(config_version or 0),
    }


def record_step_result(
    task,
    *,
    tool_name: str,
    tool_input: Any,
    structured: Dict[str, Any],
    summary: str = "",
    stage_id: str = "",
) -> Any:
    from django.db import close_old_connections, connection

    close_old_connections()
    try:
        connection.ensure_connection()
    except Exception:
        close_old_connections()
        connection.ensure_connection()
    from orchestrator_integration.models import AgentStep, AgentTask

    # RC08/RC10：终态任务拒绝迟到步骤写入（不复活）。以库内状态为准。
    db_status = (
        AgentTask.objects.filter(pk=getattr(task, "pk", None))
        .values_list("status", flat=True)
        .first()
    )
    live_status = str(db_status or getattr(task, "status", "") or "")
    if live_status in {
        "completed",
        "blocked",
        "failed",
        "cancelled",
    }:
        append_event(
            task,
            "late_step_ignored",
            status=live_status,
            payload={
                "tool_name": tool_name,
                "reason": "task_already_terminal",
            },
        )
        return None

    step_number = (task.current_step or 0) + 1
    status = structured.get("status") or "succeeded"
    status_map = {
        "succeeded": "succeeded",
        "failed": "failed",
        "skipped": "skipped",
        "cancelled": "cancelled",
        "running": "running",
        "pending": "pending",
        "unknown": "unknown",
        "needs_confirmation": "awaiting_approval",
    }
    step_status = status_map.get(str(status), "unknown")
    if step_status not in dict(AgentStep.STATUS_CHOICES):
        step_status = "unknown"
    evidence = dict(structured.get("evidence") or {})
    # FR06.3：unknown 步骤附带核对计划，恢复时禁止盲目重放
    if step_status == "unknown":
        try:
            from orchestrator_integration.reconcile import build_reconcile_plan

            plan = build_reconcile_plan(
                skill_name=tool_name or "",
                text=summary or structured.get("summary") or "",
                status="unknown",
                structured=structured,
            )
            evidence["reconcile"] = plan
            structured = dict(structured)
            structured["reconcile"] = plan
        except Exception:
            pass
    if structured.get("idempotency_key"):
        evidence["idempotency_key"] = structured.get("idempotency_key")
    # 阶段2：保存输入摘要与副作用前后态，供续跑跳过/核对
    try:
        from orchestrator_integration.resume_execution import _input_summary

        evidence.setdefault(
            "input_summary",
            _input_summary(
                tool_input if isinstance(tool_input, dict) else {"raw": tool_input}
            ),
        )
    except Exception:
        pass
    if not evidence.get("idempotency_key"):
        try:
            from orchestrator_integration.idempotency import build_idempotency_key

            cmd = ""
            if isinstance(tool_input, dict):
                cmd = str(
                    tool_input.get("command")
                    or tool_input.get("script")
                    or tool_input.get("raw")
                    or ""
                )
            evidence["idempotency_key"] = build_idempotency_key(
                task_id=str(task.public_task_id or task.pk),
                skill_name=tool_name or "",
                command=cmd,
            )
            structured = dict(structured)
            structured["idempotency_key"] = evidence["idempotency_key"]
        except Exception:
            pass

    step = AgentStep.objects.create(
        task=task,
        step_number=step_number,
        step_id=structured.get("operation_id") or f"step-{step_number}",
        stage_id=stage_id or task.current_stage or "",
        status=step_status,
        tool_name=tool_name or "",
        tool_input=tool_input if isinstance(tool_input, dict) else {"raw": tool_input},
        tool_output_summary=(summary or structured.get("summary") or "")[:2000],
        operation_id=structured.get("operation_id") or "",
        structured_result=structured,
        evidence=evidence,
        attempt_count=1,
        duration_ms=int(structured.get("duration_ms") or 0),
        param_fingerprint=fingerprint_payload(tool_input),
    )
    # RC16：完整输出入证据库，摘要可追溯 output_ref
    try:
        from orchestrator_integration.evidence_store import store_tool_output_evidence

        full_text = ""
        data = structured.get("data") if isinstance(structured.get("data"), dict) else {}
        if isinstance(data.get("raw_text"), str):
            full_text = data.get("raw_text") or ""
        elif isinstance(structured.get("summary"), str):
            full_text = structured.get("summary") or ""
        else:
            full_text = summary or ""
        # 阶段4：区分已执行/已观察/已验证
        try:
            from orchestrator_integration.result_evidence_delivery import (
                classify_claim_level,
            )

            _claim = classify_claim_level(
                tool_name=tool_name or "",
                step_status=step_status,
                structured=structured,
                evidence=evidence,
            )
        except Exception:
            _claim = "executed"
        evidence["claim_level"] = _claim
        stored = store_tool_output_evidence(
            task,
            step=step,
            tool_name=tool_name or "",
            summary=summary or structured.get("summary") or "",
            full_text=full_text,
            structured=structured,
            claim_type=_claim,
        )
        if stored.get("ok"):
            evidence["output_ref"] = stored.get("output_ref")
            evidence["evidence_id"] = stored.get("evidence_id")
            evidence["content_hash"] = stored.get("content_hash")
            structured = dict(structured)
            structured["output_ref"] = stored.get("output_ref")
            # 入库拿到引用后再分级：此前无 ref 时 verified 会被降级
            try:
                _claim = classify_claim_level(
                    tool_name=tool_name or "",
                    step_status=step_status,
                    structured=structured,
                    evidence=evidence,
                )
            except Exception:
                pass
            evidence["claim_level"] = _claim
            structured["claim_level"] = _claim
            AgentStep.objects.filter(pk=step.pk).update(
                evidence=evidence, structured_result=structured
            )
            step.evidence = evidence
            step.structured_result = structured
        else:
            # 无引用则禁止残留 verified 声明
            if _claim == "verified":
                _claim = "executed"
                evidence["claim_level"] = _claim
                structured = dict(structured)
                structured["claim_level"] = _claim
                AgentStep.objects.filter(pk=step.pk).update(
                    evidence=evidence, structured_result=structured
                )
                step.evidence = evidence
                step.structured_result = structured
    except Exception as evid_err:
        logger.warning("store_tool_output_evidence failed: %s", evid_err)

    # RC19：同阶段同参数指纹无进展计数；达阈值则 blocked 核查
    # 合法轮询：输出哈希变化则清零；带 poll+间隔的同参读取按间隔窗口计次，避免误去重误拦
    no_progress_blocked = False
    facts = dict(getattr(task, "facts", None) or {})
    out_hash = (evidence or {}).get("content_hash") or fingerprint_payload(
        summary or structured.get("summary") or ""
    )
    # 指纹不含瞬时 poll 时间戳，避免「同页轮询」被当成新进展
    poll_input = dict(tool_input or {}) if isinstance(tool_input, dict) else {}
    is_poll = bool(
        poll_input.pop("poll", False)
        or poll_input.pop("is_poll", False)
        or str(tool_name or "").lower() in {"poll", "wait_for", "observe_poll"}
    )
    for transient in ("observed_at", "poll_ts", "timestamp", "attempt_ts"):
        poll_input.pop(transient, None)
    fp = fingerprint_payload(
        {
            "tool": tool_name or "",
            "stage": stage_id or task.current_stage or "",
            "input": poll_input if isinstance(tool_input, dict) else tool_input,
            "out_hash": out_hash,
        }
    )
    last_fp = str(facts.get("last_step_fingerprint") or "")
    streak = int(facts.get("no_progress_streak") or 0)
    now_ts = timezone.now().timestamp()
    last_np_at = float(facts.get("last_no_progress_at") or 0)
    min_poll_interval = float(
        (task.budget or {}).get("min_poll_interval_sec")
        or poll_input.get("min_interval_sec")
        or 0
    )
    if last_fp and last_fp == fp:
        # 合法轮询：同一窗口内重复观测只计 1 次，跨间隔才累加
        if is_poll and min_poll_interval > 0 and (now_ts - last_np_at) < min_poll_interval:
            pass  # 同间隔窗口，不累加
        else:
            streak += 1
            facts["retry_of"] = facts.get("last_step_id") or ""
            facts["last_no_progress_at"] = now_ts
    else:
        streak = 0
        facts.pop("retry_of", None)
        facts["last_no_progress_at"] = now_ts
    facts["last_step_fingerprint"] = fp
    facts["last_step_id"] = step.step_id
    facts["no_progress_streak"] = streak
    max_np = int(
        (task.budget or {}).get("max_no_progress_repeats")
        or 3
    )
    update_fields: Dict[str, Any] = {
        "current_step": step_number,
        "facts": facts,
        "updated_at": timezone.now(),
    }
    if streak >= max_np and str(getattr(task, "status", "") or "") not in {
        "completed",
        "failed",
        "cancelled",
        "cancelling",
    }:
        no_progress_blocked = True
        update_fields["status"] = "blocked"
        update_fields["error_message"] = (
            f"no_progress_loop: fingerprint repeated {streak} times "
            f"(limit {max_np})"
        )[:2000]
        facts["halt_agent_loop"] = True
        facts["halt_agent_loop_reason"] = "no_progress_loop"
        facts["unique_blocker"] = {
            "blocker_code": "no_progress_loop",
            "role": "root_cause",
            "reasons": [
                f"同一无进展指纹已重复 {streak} 次（上限 {max_np}）"
            ],
            "recovery": "更换页面操作或缩小目标后再发送「继续」，不要原样重试。",
        }
        update_fields["facts"] = facts
        task.status = "blocked"

    AgentTask.objects.filter(pk=task.pk).update(**update_fields)
    task.current_step = step_number
    task.facts = facts
    append_event(
        task,
        "step_result",
        status=step.status,
        step_id=step.step_id,
        payload={
            "tool_name": tool_name,
            "status": step.status,
            "stage": stage_id or task.current_stage or "",
            "resource_type": structured.get("resource_type"),
            "resource_id": structured.get("resource_id"),
            "execution_method": structured.get("execution_method"),
            "output_ref": (evidence or {}).get("output_ref")
            or structured.get("output_ref"),
            "param_fingerprint": fp,
            "no_progress_streak": streak,
            "retry_of": facts.get("retry_of") or "",
            "reason": structured.get("reason") or "",
            "idempotency_key": (evidence or {}).get("idempotency_key")
            or structured.get("idempotency_key")
            or "",
        },
    )
    if no_progress_blocked:
        append_event(
            task,
            "task_blocked",
            status="blocked",
            step_id=step.step_id,
            payload={
                "blocker_code": "no_progress_loop",
                "fingerprint": fp,
                "streak": streak,
                "max_no_progress_repeats": max_np,
                "retry_of": facts.get("retry_of") or "",
            },
        )
    try:
        from orchestrator_integration.action_receipt import (
            apply_action_receipts,
            build_item_idempotency_key,
            item_from_structured,
        )

        cmd = ""
        skill = tool_name or ""
        if isinstance(tool_input, dict):
            cmd = str(
                tool_input.get("command")
                or tool_input.get("script")
                or tool_input.get("raw")
                or ""
            )
            skill = str(tool_input.get("skill_name") or skill)
        key = str(
            (structured or {}).get("idempotency_key")
            or (evidence or {}).get("idempotency_key")
            or build_item_idempotency_key(task, skill_name=skill, command=cmd)
        )
        facts_now = dict(getattr(task, "facts", None) or {})
        source = (
            "auto_resume"
            if facts_now.get("resume_plan") or facts_now.get("action_receipts")
            else "first_execute"
        )
        apply_action_receipts(
            task,
            [
                item_from_structured(
                    {
                        **(structured or {}),
                        "status": step.status,
                        "operation_id": step.operation_id
                        or (structured or {}).get("operation_id")
                        or "",
                        "resource_id": (structured or {}).get("resource_id") or "",
                        "idempotency_key": key,
                    },
                    skill_name=skill,
                    command=cmd,
                    summary=summary or (structured or {}).get("summary") or "",
                    idempotency_key=key,
                )
            ],
            source=source,
            finalize=False,
            persist_steps=False,
            emit_events=False,
            lease_owner=str(
                (evidence or {}).get("lease_owner")
                or getattr(task, "lease_owner", "")
                or ""
            ),
            lease_generation=(
                (evidence or {}).get("lease_generation")
                if isinstance(evidence, dict)
                and (evidence or {}).get("lease_generation") is not None
                else getattr(task, "lease_generation", None)
            ),
        )
        task.refresh_from_db()
    except Exception as receipt_err:
        logger.debug("receipt transition skipped: %s", receipt_err)
    try:
        from orchestrator_integration.latency_attribution import record_step_duration

        duration = int(structured.get("duration_ms") or getattr(step, "duration_ms", 0) or 0)
        if duration:
            record_step_duration(task, duration, tool_name=tool_name or "")
            task.refresh_from_db(fields=["facts", "budget"])
    except Exception:
        logger.debug("record step duration skipped", exc_info=True)
    return step


def apply_acceptance(task, acceptance: Dict[str, Any]) -> Dict[str, Any]:
    """终态条件更新：不可逆；完成事件唯一（R20）。"""
    from orchestrator_integration.models import AgentTask, TaskEvent

    # 阶段4：证据缺失或矛盾禁止 completed
    if acceptance and acceptance.get("ok"):
        try:
            from orchestrator_integration.result_evidence_delivery import (
                gate_completion_on_evidence,
            )

            gated = gate_completion_on_evidence(task, acceptance)
            acceptance = gated.get("acceptance") or acceptance
        except Exception as gate_err:
            logger.warning("evidence gate skipped: %s", gate_err)

    # 业务步未齐禁止 completed（防 assert ok / 伪交付导致 biz=0/1 却 completed）
    if acceptance and acceptance.get("ok"):
        try:
            budget = dict(getattr(task, "budget", None) or {})
            expected = int(budget.get("expected_business_steps") or 0)
            done = int(budget.get("completed_business_steps") or 0)
            facts = dict(getattr(task, "facts", None) or {})
            struct = dict(facts.get("structured_results") or {})
            ck_pass = int(struct.get("checkpoint_passed") or 0)
            ck_total = int(struct.get("checkpoint_total") or 0)
            lookup_verified = bool(
                facts.get("lookup_page_verified")
                or acceptance.get("lookup_page_verified")
                or (
                    (facts.get("discovery_evidence") or {}).get("lookup_page_verified")
                )
            )
            # 查前站：无页面核验不得 completed
            from orchestrator_integration.goal_artifacts import (
                evaluate_lookup_artifacts,
                is_product_frontend_lookup_goal,
            )

            if is_product_frontend_lookup_goal("", facts):
                arts = evaluate_lookup_artifacts(goal="", facts=facts)
                if not arts.get("complete"):
                    acceptance = dict(acceptance)
                    acceptance["ok"] = False
                    acceptance["root_cause"] = "lookup_unverified_or_incomplete"
                    reasons = list(acceptance.get("reasons") or [])
                    reasons.append(
                        "查前站未核验完成：禁止在 biz 未齐/无页面证据时标 completed"
                    )
                    acceptance["reasons"] = reasons
            elif expected > 0 and done < expected and not (
                ck_total > 0 and ck_pass >= ck_total
            ):
                acceptance = dict(acceptance)
                acceptance["ok"] = False
                acceptance["root_cause"] = "business_steps_incomplete"
                reasons = list(acceptance.get("reasons") or [])
                reasons.append(
                    f"业务检查点未齐（biz={done}/{expected}），禁止 completed"
                )
                acceptance["reasons"] = reasons
            elif lookup_verified and expected > 0 and done < expected:
                # 已核验查前站：抬齐 biz，避免展示 0/1
                budget["completed_business_steps"] = expected
                type(task).objects.filter(pk=task.pk).update(budget=budget)
                task.budget = budget
        except Exception as biz_gate_err:
            logger.debug("biz complete gate skipped: %s", biz_gate_err)

    try:
        from orchestrator_integration.release_evidence import stamp_acceptance_release

        acceptance = stamp_acceptance_release(task, acceptance)
    except Exception as release_err:
        logger.debug("release evidence skipped: %s", release_err)

    ok = bool(acceptance.get("ok"))
    status = "completed" if ok else "blocked"
    terminal = ("completed", "failed", "cancelled", "blocked")
    prior_status = ""
    with transaction.atomic():
        row = AgentTask.objects.select_for_update().filter(pk=task.pk).first()
        if row is None:
            return {"type": "error", "error_code": "task_missing"}
        prior_status = str(row.status or "")
        # RC10：取消中/已终态不得被迟到验收复活为 completed/blocked。
        # blocked 在本执行轮次也是终态；恢复须先领取新 generation 并把状态改回 running。
        if row.status in terminal or row.status == "cancelling":
            return {
                "type": "task_status",
                "status": row.status,
                "task_id": row.public_task_id or str(row.id),
                "ignored": True,
                "error_code": (
                    "task_cancelling"
                    if row.status == "cancelling"
                    else "already_terminal"
                ),
            }
        if ok:
            already = any(
                not (isinstance(ev.payload, dict) and ev.payload.get("superseded"))
                for ev in TaskEvent.objects.filter(
                    task=row, event_type="task_completed"
                )
            )
            if already:
                return {
                    "type": "task_completed",
                    "status": "completed",
                    "task_id": row.public_task_id or str(row.id),
                    "ignored": True,
                    "error_code": "duplicate_completion",
                }
        facts_row = dict(row.facts or {})
        raw_model = str((acceptance or {}).get("model_final_raw") or "").strip()
        if raw_model:
            facts_row["model_final_raw"] = raw_model[:8000]
        if not ok:
            blockers = [
                b for b in (acceptance.get("blockers") or []) if isinstance(b, dict)
            ]
            code = str(
                acceptance.get("unique_blocker_code")
                or acceptance.get("root_cause")
                or acceptance.get("primary_blocker")
                or (blockers[0].get("blocker_code") if blockers else "")
                or "acceptance_failed"
            )
            acceptance["unique_blocker_code"] = code
            acceptance["root_cause"] = acceptance.get("root_cause") or code
            prev = dict(facts_row.get("unique_blocker") or {})
            if not prev.get("blocker_code"):
                facts_row["unique_blocker"] = {
                    "blocker_code": code,
                    "role": "root_cause",
                    "reasons": [
                        str(item)
                        for item in (acceptance.get("reasons") or [])
                        if item
                    ][:4],
                    "recovery": str(acceptance.get("recovery") or ""),
                }
                facts_row["halt_agent_loop"] = True
                facts_row["halt_agent_loop_reason"] = code
        final_text = str(
            (acceptance or {}).get("final_report")
            or (acceptance or {}).get("summary")
            or getattr(task, "final_response", "")
            or ""
        )[:20000]
        update_fields = {
            "acceptance": acceptance or {},
            "facts": facts_row,
            "status": status,
            "completed_at": timezone.now() if ok else None,
            "error_message": (
                ""
                if ok
                else "; ".join(acceptance.get("reasons") or [])[:2000]
            ),
            "updated_at": timezone.now(),
            "lease_owner": "",
            "lease_expires_at": None,
        }
        if final_text:
            update_fields["final_response"] = final_text
            facts_row["last_final_report"] = final_text[:8000]
            update_fields["facts"] = facts_row
        updated = (
            AgentTask.objects.filter(pk=row.pk)
            .exclude(status__in=terminal)
            .update(**update_fields)
        )
        if not updated:
            return {
                "type": "task_status",
                "status": row.status,
                "task_id": row.public_task_id or str(row.id),
                "ignored": True,
                "error_code": "already_terminal",
            }
        task.status = status
        task.acceptance = acceptance or {}
        task.facts = facts_row
        if final_text:
            task.final_response = final_text
        row.status = status
        row.acceptance = acceptance or {}
        row.facts = facts_row
        if final_text:
            row.final_response = final_text
        # 终态、完成时间、最终报告和终态事件同一事务提交；提交后再发完成消息。
        evt = append_event(
            row,
            "task_completed" if ok else "task_blocked",
            status=status,
            payload={
                "acceptance": acceptance,
                "final_response": final_text,
                "error_message": update_fields.get("error_message") or "",
                "lease_generation": int(getattr(row, "lease_generation", 0) or 0),
            },
        )
        facts_row, _record = seal_terminal_delivery(
            row,
            status=status,
            final_response=final_text or str(row.final_response or ""),
            event_id=str(evt.get("event_id") or ""),
            event_sequence=int(evt.get("sequence") or 0),
            reason="" if ok else str(acceptance.get("root_cause") or ""),
        )
        AgentTask.objects.filter(pk=row.pk).update(
            facts=facts_row,
            final_response=final_text or row.final_response or "",
            updated_at=timezone.now(),
        )
        row.facts = facts_row
        task.facts = facts_row
        if final_text:
            row.final_response = final_text
            task.final_response = final_text
    # 阶段5：状态迁移 + 最终交付审计
    try:
        from orchestrator_integration.production_observability import (
            audit_final_delivery,
            audit_status_transition,
        )

        audit_status_transition(
            task,
            from_status=prior_status,
            to_status=status,
            reason="apply_acceptance",
            blocker_code=""
            if ok
            else str(
                ((acceptance.get("blockers") or [{}])[0] or {}).get("blocker_code")
                or ""
            ),
        )
        audit_final_delivery(task, acceptance=acceptance)
    except Exception as audit_err:
        logger.debug("acceptance audit skipped: %s", audit_err)
    # 统一时间字段
    if "time" not in evt:
        evt["time"] = timezone.now().isoformat()
    return evt


def sequence_after_event_id(task, event_id: str) -> int:
    """把事件 ID 解析成续读游标。未知 ID 返回 0，避免跳过未读事件。"""
    from orchestrator_integration.models import TaskEvent

    eid = str(event_id or "").strip()
    if task is None or not eid:
        return 0
    seq = (
        TaskEvent.objects.filter(task=task, event_id=eid)
        .values_list("sequence", flat=True)
        .first()
    )
    return int(seq or 0)


GENERATION_TERMINAL_STATES = frozenset({"completed", "blocked", "failed", "cancelled"})


def seal_terminal_delivery(
    row,
    *,
    status: str,
    final_response: str,
    event_id: str = "",
    event_sequence: int = 0,
    reason: str = "",
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """把当前执行轮次的终态交付写成一份不可变记录。"""
    facts = dict(getattr(row, "facts", None) or {})
    prev = facts.get("terminal_delivery") if isinstance(facts.get("terminal_delivery"), dict) else {}
    version = int(facts.get("delivery_version") or prev.get("delivery_version") or 0)
    if version <= 0:
        version = 1
        facts["delivery_version"] = version
    text = str(final_response or prev.get("final_response") or "")[:20000]
    record = {
        "status": str(status or getattr(row, "status", "") or ""),
        "final_response": text,
        "reason": str(reason or prev.get("reason") or "")[:2000],
        "acceptance_ok": str(status or "") == "completed",
        "event_id": str(event_id or prev.get("event_id") or ""),
        "event_sequence": int(event_sequence or prev.get("event_sequence") or 0),
        "delivery_version": version,
        "lease_generation": int(getattr(row, "lease_generation", 0) or 0),
    }
    facts["terminal_delivery"] = record
    if text:
        facts["last_final_report"] = text[:8000]
    return facts, record


def committed_terminal_text(task) -> str:
    facts = dict(getattr(task, "facts", None) or {})
    delivery = facts.get("terminal_delivery") if isinstance(facts.get("terminal_delivery"), dict) else {}
    text = str(delivery.get("final_response") or getattr(task, "final_response", "") or "").strip()
    if text:
        return text
    acceptance = getattr(task, "acceptance", None) or {}
    if isinstance(acceptance, dict):
        return str(acceptance.get("final_report") or acceptance.get("summary") or "").strip()
    return ""


def commit_user_delivery(
    task,
    text: str,
    *,
    model_final_raw: str = "",
) -> Dict[str, Any]:
    """终答与已落库终态事件同一事务对齐。不另发第二条完成事件。"""
    from orchestrator_integration.models import AgentTask, TaskEvent

    delivery = str(text or "")[:8000]
    raw = str(model_final_raw or "")[:8000]
    if task is None or not delivery:
        return {"ok": False, "reason": "empty"}
    with transaction.atomic():
        row = AgentTask.objects.select_for_update().filter(pk=task.pk).first()
        if row is None:
            return {"ok": False, "reason": "task_missing"}
        facts = dict(row.facts or {})
        if raw:
            facts["model_final_raw"] = raw
        facts["last_final_report"] = delivery
        if str(row.status or "") in GENERATION_TERMINAL_STATES:
            facts, _record = seal_terminal_delivery(
                row,
                status=str(row.status or ""),
                final_response=delivery,
            )
            if raw:
                facts["model_final_raw"] = raw
        row.facts = facts
        row.final_response = delivery
        row.save(update_fields=["facts", "final_response", "updated_at"])
        event_type = {
            "completed": "task_completed",
            "blocked": "task_blocked",
            "failed": "task_failed",
            "cancelled": "task_cancelled",
        }.get(str(row.status or ""), "")
        event = None
        if event_type:
            event = None
            for candidate in (
                TaskEvent.objects.select_for_update()
                .filter(task=row, event_type=event_type)
                .order_by("-sequence")
            ):
                payload = candidate.payload if isinstance(candidate.payload, dict) else {}
                if payload.get("superseded"):
                    continue
                event = candidate
                break
            if event is not None:
                payload = dict(event.payload or {})
                payload["final_response"] = delivery
                event.payload = payload
                event.save(update_fields=["payload"])
        delivery_version = int(
            ((facts.get("terminal_delivery") or {}) if isinstance(facts.get("terminal_delivery"), dict) else {}).get(
                "delivery_version"
            )
            or facts.get("delivery_version")
            or 0
        )
        for audit_event in (
            TaskEvent.objects.select_for_update()
            .filter(task=row, event_type="final_delivery")
            .order_by("-sequence")
        ):
            payload = dict(audit_event.payload or {}) if isinstance(audit_event.payload, dict) else {}
            payload["final_response"] = delivery
            if delivery_version:
                payload["delivery_version"] = delivery_version
            audit_event.payload = payload
            audit_event.save(update_fields=["payload"])
            break
        task.facts = facts
        task.final_response = delivery
    return {
        "ok": True,
        "final_response": delivery,
        "event_id": getattr(event, "event_id", "") if event_type else "",
        "sequence": getattr(event, "sequence", 0) if event_type else 0,
    }


def task_snapshot(
    task, *, after_event_id: str = "", after_sequence: int = 0, limit: int = 200
) -> Dict[str, Any]:
    from orchestrator_integration.models import AgentStep, ApprovalRequest, TaskEvent

    if str(getattr(task, "status", "") or "") in GENERATION_TERMINAL_STATES:
        try:
            from orchestrator_integration.terminal_reconcile import repair_terminal_task

            repair_terminal_task(task)
            if hasattr(task, "refresh_from_db"):
                task.refresh_from_db()
        except Exception:
            pass

    steps = list(
        AgentStep.objects.filter(task=task).order_by("step_number").values(
            "step_number",
            "step_id",
            "stage_id",
            "status",
            "tool_name",
            "tool_output_summary",
            "operation_id",
            "structured_result",
            "evidence",
        )[:100]
    )
    # RC07/08：刷新后可恢复等待确认的原动作
    pending_approval: Optional[Dict[str, Any]] = None
    if str(getattr(task, "status", "") or "") == "awaiting_approval":
        appr = (
            ApprovalRequest.objects.filter(task=task, status="pending")
            .order_by("-created_at")
            .first()
        )
        if appr is not None:
            args = appr.action_args if isinstance(appr.action_args, dict) else {}
            pending = args.get("pending") if isinstance(args.get("pending"), dict) else {}
            cmds = []
            try:
                from orchestrator_integration.write_confirmation import (
                    normalize_pending_commands,
                )

                cmds = normalize_pending_commands(pending)
            except Exception:
                cmds = []
            original = "；".join(
                f"{c.get('skill_name')}: {c.get('command')}" for c in cmds
            ) or str(pending.get("command") or appr.summary or "")
            pending_approval = {
                "interrupt_id": appr.interrupt_id,
                "kind": appr.kind or "write_confirmation",
                "status": appr.status,
                "summary": appr.summary or "",
                "expires_at": appr.expires_at.isoformat() if appr.expires_at else None,
                "param_fingerprint": appr.param_fingerprint or "",
                "original_action": original[:2000],
                "pending": pending,
                "action_requests": [
                    {
                        "name": "确认写入",
                        "args": {
                            "tool": appr.action_name or "execute_skill_script",
                            "summary": appr.summary or "",
                            "pending": pending,
                            "original_action": original[:2000],
                            "mode": args.get("mode") or "confirm",
                        },
                        "description": "刷新后恢复的原动作确认，批准后只执行该快照一次。",
                    }
                ],
            }
    event_qs = TaskEvent.objects.filter(task=task).order_by("sequence", "id")
    after_seq = int(after_sequence or 0)
    if after_seq > 0:
        event_qs = event_qs.filter(sequence__gt=after_seq)
    elif after_event_id:
        after = (
            TaskEvent.objects.filter(event_id=after_event_id, task=task)
            .values_list("sequence", flat=True)
            .first()
        )
        if after is not None:
            after_seq = int(after)
            event_qs = event_qs.filter(sequence__gt=after_seq)
    total_after = event_qs.count()
    events = list(
        event_qs.values(
            "event_id",
            "sequence",
            "event_type",
            "status",
            "step_id",
            "payload",
            "created_at",
        )[: max(1, int(limit))]
    )
    has_more = total_after > len(events)
    next_cursor = events[-1]["event_id"] if events else after_event_id or ""
    # 与进度事件对齐：刷新后恢复 wait_kind / 证据 / 最终报告
    progress_view: Dict[str, Any] = {}
    try:
        from orchestrator_integration.task_state_closure import public_progress_view

        progress_view = public_progress_view(task)
    except Exception:
        progress_view = {}
    acceptance = dict(task.acceptance or {})
    if progress_view.get("wait_label") and not acceptance.get("wait_label"):
        acceptance["wait_label"] = progress_view.get("wait_label")
    if progress_view.get("wait_kind") and not acceptance.get("wait_kind"):
        acceptance["wait_kind"] = progress_view.get("wait_kind")
    if progress_view.get("root_cause") and not acceptance.get("root_cause"):
        acceptance["root_cause"] = progress_view.get("root_cause")
    if progress_view.get("evidence_summary") and not acceptance.get(
        "evidence_summary"
    ):
        acceptance["evidence_summary"] = progress_view.get("evidence_summary")
    facts = dict(task.facts or {})
    committed = str(getattr(task, "final_response", "") or "").strip()
    if str(getattr(task, "status", "") or "") in GENERATION_TERMINAL_STATES:
        # 终态快照只读本轮已提交终答，不回退到迟到回执改写过的 last_final_report。
        last_report = committed_terminal_text(task) or committed
    else:
        last_report = committed or str(facts.get("last_final_report") or "").strip()
    bound_project = facts.get("bound_project") if isinstance(
        facts.get("bound_project"), dict
    ) else {
        "project_id": getattr(task, "project_id", None),
        "name": "",
    }
    return {
        "task_id": task.public_task_id or str(task.id),
        "status": task.status,
        "goal": task.goal,
        "plan_version": task.plan_version,
        "current_stage": task.current_stage,
        "stage_plan": task.stage_plan,
        "auth_scope": task.auth_scope,
        "task_scope": task.task_scope,
        "budget": task.budget,
        "acceptance": acceptance,
        "facts": task.facts,
        "version": task.version,
        "steps": steps,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "last_event_sequence": (
            int(events[-1]["sequence"]) if events else after_seq
        ),
        "progress_view": progress_view,
        "latency": (
            (task.facts or {}).get("latency")
            if isinstance((task.facts or {}).get("latency"), dict)
            else ((task.budget or {}).get("latency") or {})
        ),
        "final_report": last_report,
        "final_response": last_report,
        "delivery_version": int(facts.get("delivery_version") or 0),
        "action_receipts": facts.get("action_receipts") or {},
        "bound_project": bound_project,
        "events": [
            {
                **e,
                "created_at": e["created_at"].isoformat() if e.get("created_at") else None,
                "time": e["created_at"].isoformat() if e.get("created_at") else None,
                "occurred_at": e["created_at"].isoformat()
                if e.get("created_at")
                else None,
                "observed_at": e["created_at"].isoformat()
                if e.get("created_at")
                else None,
                "schema_version": 1,
                "config_version": int(
                    (task.budget or {}).get("config_version")
                    or task.plan_version
                    or 0
                ),
            }
            for e in events
        ],
        "effective_config": {
            "schema_version": (task.budget or {}).get("schema_version", 1),
            "config_version": (task.budget or {}).get("config_version", 1),
            "config_hash": (task.budget or {}).get("config_hash", ""),
            "expected_business_steps": (task.budget or {}).get(
                "expected_business_steps", 0
            ),
            "completed_business_steps": (task.budget or {}).get(
                "completed_business_steps", 0
            ),
            "max_tool_actions": (task.budget or {}).get(
                "max_tool_actions",
                (task.budget or {}).get("max_tool_steps"),
            ),
            "used_tool_actions": (task.budget or {}).get(
                "used_tool_actions",
                (task.budget or {}).get("used_tool_steps", 0),
            ),
            "response_locale": (task.budget or {}).get("response_locale", "auto"),
            "progress_phase": progress_view.get("phase") or "",
            "phase_label": progress_view.get("phase_label") or "",
            "wait_kind": progress_view.get("wait_kind") or "",
            "wait_label": progress_view.get("wait_label") or "",
            "root_cause": progress_view.get("root_cause") or "",
            "stop_condition": progress_view.get("stop_condition") or "",
            "evidence_summary": progress_view.get("evidence_summary") or {},
            "tool_call_summary": progress_view.get("tool_call_summary") or {},
            "loop_guard": progress_view.get("loop_guard") or {},
            "runtime_git": progress_view.get("runtime_git") or "",
            "runtime_instance_id": progress_view.get("runtime_instance_id") or "",
            "no_progress_threshold": progress_view.get("no_progress_threshold") or 0,
            "retry_state": progress_view.get("retry_state") or "",
            "bound_project": bound_project,
            "business_progress": progress_view.get("business_progress") or {},
            "case_coverage": progress_view.get("case_coverage"),
            "primary_cta": progress_view.get("primary_cta"),
        },
        "pending_approval": pending_approval,
        "deploy": runtime_deploy_info(),
        "release": (
            (acceptance.get("release") if isinstance(acceptance.get("release"), dict) else None)
            or runtime_deploy_info()
        ),
    }


def _ping_domain(url_or_host: str, timeout: float = 2.5) -> Dict[str, Any]:
    """对目标域名做轻量可达探测（不跟随复杂登录态）。"""
    import socket
    from urllib.parse import urlparse
    from urllib.request import Request, urlopen

    raw = (url_or_host or "").strip()
    if not raw:
        return {"ok": False, "error": "empty_host"}
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urlparse(raw)
    host = parsed.hostname or ""
    if not host:
        return {"ok": False, "error": "bad_host"}
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    dns_ok = False
    tcp_ok = False
    http_status = None
    err = ""
    try:
        socket.getaddrinfo(host, port)
        dns_ok = True
    except OSError as exc:
        err = f"dns:{exc}"
    if dns_ok:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                tcp_ok = True
        except OSError as exc:
            err = f"tcp:{exc}"
    if tcp_ok:
        try:
            req = Request(
                f"{parsed.scheme}://{host}/",
                method="HEAD",
                headers={"User-Agent": "loca-stude-probe/1.0"},
            )
            with urlopen(req, timeout=timeout) as resp:  # nosec B310 - user target
                http_status = getattr(resp, "status", None) or 200
        except Exception as exc:
            # HEAD 失败不否定 TCP 可达
            err = f"http:{type(exc).__name__}"
            http_status = None
    return {
        "ok": bool(tcp_ok),
        "host": host,
        "dns_ok": dns_ok,
        "tcp_ok": tcp_ok,
        "http_status": http_status,
        "error": err,
    }


def probe_browser_resources(
    *,
    session_id: str = "",
    file_path: str = "",
    target_url: str = "",
) -> Dict[str, Any]:
    """会话/文件/域名资源探测（FR04.5）——本地 + 轻量网络检查。"""
    import os
    from datetime import datetime

    import platform as _platform
    import socket as _socket

    observed_at = datetime.now().isoformat(timespec="seconds")
    result = {
        "session_ref": session_id or "",
        "file_ref": file_path or "",
        "target_url": target_url or "",
        "observed_at": observed_at,
        # RC17：本次 probe 结构化字段（时间/环境/URL/登录/素材哈希）
        "env": {
            "hostname": _socket.gethostname(),
            "platform": _platform.system(),
            "python": _platform.python_version(),
        },
        "probe_result": {},
        "ok_to_reuse": False,
    }
    if target_url:
        result["probe_result"]["domain"] = _ping_domain(target_url)
    if file_path:
        exists = os.path.isfile(file_path)
        size = os.path.getsize(file_path) if exists else 0
        content_version = ""
        if exists:
            try:
                h = hashlib.sha256()
                with open(file_path, "rb") as fh:
                    for chunk in iter(lambda: fh.read(65536), b""):
                        h.update(chunk)
                content_version = h.hexdigest()[:16]
            except OSError:
                content_version = ""
        result["probe_result"]["file"] = {
            "accessible": exists,
            "size": size,
            "format": os.path.splitext(file_path)[1].lower(),
            "content_version": content_version,
        }
        if not exists:
            result["probe_result"]["file"]["note"] = "file_missing_do_not_claim_upload"
    if session_id:
        alive = None
        note = "unchecked_until_playwright_ping"
        login_state = "unknown"
        page_url = ""
        cookie_count = 0
        login_hint = ""
        try:
            from orchestrator_integration.builtin_tools.skill_tools import (
                _get_playwright_session_manager,
            )

            mgr = _get_playwright_session_manager()
            with mgr._lock:
                entry = mgr._entries.get(session_id)
            if entry is None:
                alive = False
                note = "session_not_in_process_memory"
                login_state = "unavailable"
            else:
                meta = mgr.probe_session(session_id) or {}
                alive = meta.get("alive")
                if alive is None:
                    # 回退进程存活判断
                    proc = getattr(entry, "proc", None)
                    alive = bool(
                        proc
                        and getattr(proc, "_proc", None) is not None
                        and getattr(proc._proc, "poll", lambda: 0)() is None
                    )
                note = str(meta.get("login_hint") or (
                    "alive_in_manager" if alive else "process_exited"
                ))
                page_url = str(meta.get("last_url") or "")
                cookie_count = int(meta.get("cookie_count") or 0)
                login_hint = str(meta.get("login_hint") or "")
                if meta.get("logged_in") is True:
                    login_state = "logged_in"
                elif meta.get("logged_in") is False:
                    login_state = "logged_out"
                elif alive:
                    login_state = "process_alive_login_unchecked"
                else:
                    login_state = "offline"
        except Exception as exc:
            alive = None
            note = f"probe_error:{type(exc).__name__}"
            login_state = "probe_error"
        result["probe_result"]["session"] = {
            "claimed_id": session_id,
            "alive": alive,
            "note": note,
            "login_state": login_state,
            "login_hint": login_hint,
            "page_url": page_url,
            "cookie_count": cookie_count,
        }
        domain = (result["probe_result"].get("domain") or {})
        # 可复用：进程活着 + 域名可达；登录态仅作提示，不单独否决加购页匿名态
        result["ok_to_reuse"] = bool(alive is True and domain.get("ok", True))
    elif file_path:
        file_ok = bool((result["probe_result"].get("file") or {}).get("accessible"))
        domain = result["probe_result"].get("domain") or {}
        result["ok_to_reuse"] = file_ok and domain.get("ok", True)
    elif target_url:
        result["ok_to_reuse"] = bool((result["probe_result"].get("domain") or {}).get("ok"))
    return result


def format_probe_hint(probe: Dict[str, Any]) -> str:
    """把探测结果写成提示，禁止在探测失败时宣称复用成功。"""
    if not probe:
        return ""
    lines = ["# 资源探测（FR04.5）"]
    sess = (probe.get("probe_result") or {}).get("session") or {}
    file_info = (probe.get("probe_result") or {}).get("file") or {}
    domain = (probe.get("probe_result") or {}).get("domain") or {}
    if domain:
        if domain.get("ok"):
            lines.append(
                f"- 域名 {domain.get('host')} 可达"
                + (
                    f"（HTTP {domain.get('http_status')}）"
                    if domain.get("http_status")
                    else "（TCP ok）"
                )
            )
        else:
            lines.append(
                f"- 域名 {domain.get('host') or '(未知)'} 不可达"
                f"（{domain.get('error') or 'ping_failed'}）："
                "禁止宣称页面已打开。"
            )
    if sess:
        alive = sess.get("alive")
        login = sess.get("login_state") or "unknown"
        if alive is True:
            lines.append(
                f"- session_id={sess.get('claimed_id')} 进程内存活；"
                f"login_state={login}"
                + (f"；page={sess.get('page_url')}" if sess.get("page_url") else "")
                + "。登录态未核验前勿假设已登录。"
            )
        elif alive is False:
            lines.append(
                f"- session_id={sess.get('claimed_id')} 不可用（{sess.get('note')}）："
                "禁止宣称复用成功，须重新开会话。"
            )
        else:
            lines.append(
                f"- session_id={sess.get('claimed_id')} 未确认存活（{sess.get('note')}）："
                "先探测/重建，勿直接当作已打开页面。"
            )
    if file_info:
        if file_info.get("accessible"):
            lines.append(
                f"- 文件可访问 size={file_info.get('size')} "
                f"format={file_info.get('format')} "
                f"content_version={file_info.get('content_version') or '-'}"
            )
        else:
            lines.append(
                f"- 文件不可访问（{file_info.get('note') or 'missing'}）："
                "禁止宣称上传成功。"
            )
    if sess:
        cookie_count = sess.get("cookie_count")
        if cookie_count is not None:
            lines.append(
                f"- cookie_count={cookie_count} 仅为探测快照，不等于当前登录有效；"
                "禁止据此写「cookie 仍在」或「会话仍存活」。"
            )
    lines.append(f"- observed_at={probe.get('observed_at')}")
    lines.append(f"- ok_to_reuse={probe.get('ok_to_reuse')}")
    lines.append(
        "- 历史文件/会话存在 ≠ 本轮可读或登录有效；ok_to_reuse=False 时禁止宣称"
        "「完整执行输入已具备」。"
    )
    lines.append(
        "- 上一轮 HTTP 502/5xx 只能标「历史异常，尚未复核」；禁止当作本轮仍失败，"
        "也禁止据此要求用户先恢复环境（除非本轮探测再次失败）。"
    )
    return "\n".join(lines)


def stage_acceptance_heuristic(
    stage_id: str,
    tool_results: Optional[List[str]] = None,
    *,
    facts: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """阶段级启发式验收（AC16）：用于自动推进，非整任务终态。

    失败/拒绝文本不得仅凭动作名被当作已完成（FLOW07）。
    """
    joined = "\n".join(str(x) for x in (tool_results or []) if x)
    sid = stage_id or ""
    low = joined.lower()
    failure_markers = (
        '"status": "failed"',
        '"status":"failed"',
        "permission denied",
        "权限不足",
        "无权限",
        "余额不足",
        "业务拒绝",
        "错误:",
        "错误：",
        "timeout",
        "超时",
    )
    if any(m in low or m in joined for m in failure_markers):
        # 允许 execute 阶段报告「测试失败终态」为完成；其它阶段失败不得推进
        if sid not in {"execute", "execute_testcase"} or "终态" not in joined:
            if not (
                sid in {"execute", "execute_testcase"}
                and any(k in joined for k in ("终态", "execution_id", "get_execution_records"))
                and '"status": "failed"' not in joined  # tool failed vs test failed
            ):
                if any(
                    m in low
                    for m in (
                        "permission denied",
                        "权限不足",
                        "无权限",
                        "余额不足",
                        "业务拒绝",
                    )
                ) or '"status": "failed"' in joined or '"status":"failed"' in joined:
                    return {
                        "ok": False,
                        "reason": "failure_evidence_present",
                        "stage_id": sid,
                    }
                if any(m in low for m in ("timeout", "超时")) and "终态" not in joined:
                    return {
                        "ok": False,
                        "reason": "timeout_without_terminal",
                        "stage_id": sid,
                    }

    # 编排节点（prepare/run/cleanup 等）优先走专用启发
    if sid in {
        "query_cases",
        "prepare_data",
        "api_prepare_or_run",
        "run_or_browser",
        "assert_and_deliver",
        "cleanup_data",
        "fetch_conditions",
        "check_executable",
        "add_to_cart",
        "submit_order",
        "upload",
        "deliver",
    }:
        try:
            from orchestrator_integration.task_orchestrator.node_runtime import (
                orch_node_acceptance,
            )

            return orch_node_acceptance(sid, tool_results, facts=facts)
        except Exception:
            pass

    ok = False
    reason = ""
    if sid in {"kb_research", "single"} and (
        "预检索" in joined
        or "knowledge_search" in joined
        or ("来源" in joined and "失败" not in joined)
        or '"status": "succeeded"' in joined
    ):
        ok, reason = True, "kb_or_generic_evidence"
    elif sid == "generate_draft" and any(
        k in joined for k in ("草稿", "testcase", "steps", "用例")
    ):
        ok, reason = True, "draft_markers"
    elif sid == "persist":
        # 必须有真实产物 ID，禁止仅凭 add_testcase 命令名
        if re.search(
            r"(testcase_id|case_id)\s*[:=]\s*[A-Za-z0-9_-]+|创建成功.*id|\"id\"\s*:\s*\d+",
            joined,
            re.I,
        ):
            ok, reason = True, "persist_id"
        else:
            ok, reason = False, "persist_missing_id"
    elif sid in {"execute", "execute_testcase"} and any(
        k in joined for k in ("execution_id", "终态", "get_execution_records")
    ):
        ok, reason = True, "execution_evidence"
    elif sid == "browser_interact":
        has_cart = bool(
            re.search(
                r"(cart_id|cart_item_id)\s*[:=]\s*(?!unknown\b|null\b|none\b)\S+",
                joined,
                re.I,
            )
        )
        upload_blocked = bool(
            re.search(
                r"Please upload your photo|requires personalization|"
                r"计数器始终停在\s*0\s*/\s*1|无任何上传请求|upload\.svg|"
                r"传图类所见所得商品未能通过",
                joined,
                re.I,
            )
        )
        substituted = bool(
            re.search(
                r"Name Stacking|Number of Names|Ring Size|Stacking Rings|刻字|名字戒指",
                joined,
                re.I,
            )
        )
        if has_cart and upload_blocked and substituted:
            ok, reason = False, "wysiwyg_substituted_cart"
        elif has_cart and not upload_blocked:
            ok, reason = True, "browser_typed_id"
        elif has_cart and upload_blocked:
            # 传图失败却有 cart：多半是换品交差，不推进验收
            ok, reason = False, "upload_blocked_with_cart"
    elif sid == "summarize":
        ok, reason = True, "summarize_ready"
    return {"ok": ok, "reason": reason, "stage_id": sid}


def ensure_sqlite_connection_for_write():
    """推进写库前做真探活。

    close_old_connections() 在 atomic 内会因为 autocommit 已关闭而直接关掉
    SQLite 句柄，随后 savepoint() 报 Cannot operate on a closed database。
    健康的外层事务只做 SELECT 1，不关连接。
    已经死掉的外层事务先标成 closed_in_transaction，让外层 Atomic.__exit__
    不再对关闭的句柄发 SQL，然后抛出 closed database，调用方必须在事务外重试。
    """
    from django.db import close_old_connections, connection
    from django.db.utils import OperationalError

    conn = connection

    def _probe() -> None:
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1")

    if conn.in_atomic_block:
        dead = bool(
            conn.closed_in_transaction
            or conn.needs_rollback
            or conn.connection is None
        )
        if not dead:
            try:
                _probe()
                return
            except Exception:
                dead = True
        conn.needs_rollback = True
        conn.closed_in_transaction = True
        try:
            if conn.connection is not None:
                conn._close()
        except Exception:
            pass
        raise OperationalError("Cannot operate on a closed database.")

    close_old_connections()
    try:
        conn.ensure_connection()
        _probe()
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        close_old_connections()
        conn.ensure_connection()
        _probe()


def advance_task_stage(
    task,
    *,
    tool_results: Optional[List[str]] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """阶段验收通过则推进并递增 plan_version（FR08.3 / AC16）。"""
    from orchestrator_integration.models import AgentTask
    from orchestrator_integration.stage_plan import StageSpec, advance_stage

    # RC10：终态/取消中禁止阶段推进（避免迟到事件复活任务）
    if str(getattr(task, "status", "") or "") in {
        "completed",
        "failed",
        "cancelled",
        "cancelling",
    }:
        return {
            "advanced": False,
            "current_stage": task.current_stage or "",
            "reason": "task_terminal",
            "status": task.status,
        }

    # 编排路径：同步 TaskPlan.current_node + 同轮 Skill 扩权
    facts0 = dict(getattr(task, "facts", None) or {})
    auth0 = dict(getattr(task, "auth_scope", None) or {})
    strategy = (
        str(facts0.get("strategy_version") or auth0.get("strategy_version") or "")
    )
    if strategy == "task_orchestrator_v1" and isinstance(facts0.get("task_plan"), dict):
        # 独立 savepoint：推进失败必须回滚，禁止 fallback 到 stage_plan 在烂事务上续写
        from django.db import transaction

        from orchestrator_integration.task_orchestrator.node_runtime import (
            advance_orchestrator_on_task,
            apply_remount_to_context,
        )

        origin = task
        persisted_stage = str(getattr(origin, "current_stage", "") or "")
        persisted_version = getattr(origin, "plan_version", None)
        persisted_status = str(getattr(origin, "status", "") or "")

        def _align_origin_to_db() -> None:
            """推进回滚后，调用方手里的实例必须回到已提交的阶段。"""
            try:
                origin.refresh_from_db()
            except Exception:
                origin.current_stage = persisted_stage
                origin.plan_version = persisted_version
                origin.status = persisted_status

        joined = "\n".join(str(x) for x in (tool_results or []) if x)
        hard_fail = any(
            m in joined
            for m in ("前置SQL失败", "不支持的步骤类型", "已阻止执行")
        ) and not any(
            k in joined for k in ("record_id", "execution_id", "终态")
        )
        # 短事务：探活在 atomic 之外。死掉的外层事务不能在里面重连。
        last_err = None
        last_tb = ""
        for attempt in range(4):
            try:
                ensure_sqlite_connection_for_write()
            except Exception as probe_err:
                last_err = probe_err
                last_tb = traceback.format_exc()
                break
            try:
                with transaction.atomic():
                    sp = transaction.savepoint()
                    try:
                        orch = advance_orchestrator_on_task(
                            task,
                            tool_results=tool_results,
                            force=force,
                            failed=hard_fail,
                        )
                        if sp is not None:
                            transaction.savepoint_commit(sp)
                    except Exception:
                        if sp is not None:
                            try:
                                transaction.savepoint_rollback(sp)
                            except Exception:
                                pass
                        raise
                if orch.get("remount_skills"):
                    apply_remount_to_context(orch.get("remount_skills") or [])
                _align_origin_to_db()
                orch = dict(orch)
                orch["current_stage"] = str(getattr(origin, "current_stage", "") or "")
                orch["persisted"] = True
                return orch
            except Exception as orch_err:
                last_err = orch_err
                last_tb = traceback.format_exc()
                msg = str(orch_err).lower()
                locked = (
                    "database is locked" in msg
                    or "database is busy" in msg
                    or "current transaction is no longer usable" in msg
                    or "can't execute queries until the end" in msg
                    or "closed database" in msg
                    or "cannot operate on a closed database" in msg
                )
                if locked and attempt < 3:
                    try:
                        pk = getattr(task, "pk", None)
                        if pk is not None:
                            task = AgentTask.objects.get(pk=pk)
                        else:
                            task.refresh_from_db()
                    except Exception:
                        try:
                            ensure_sqlite_connection_for_write()
                            task.refresh_from_db()
                        except Exception:
                            pass
                    import time as _time

                    _time.sleep(0.1 * (attempt + 1))
                    continue
                break
        _align_origin_to_db()
        import logging

        logging.getLogger("orchestrator_integration").error(
            "orchestrator advance failed (rolled back, no stage_plan fallback): %s\n%s",
            last_err,
            last_tb or "traceback_unavailable",
        )
        try:
            from orchestrator_integration.failure_logging import log_failure_detail

            _msg = str(last_err)[:500] if last_err else "unknown"
            _closed = "closed database" in _msg.lower()
            log_failure_detail(
                kind=(
                    "orchestrator_advance_deferred"
                    if _closed
                    else "orchestrator_advance_failed"
                ),
                tool="advance_task_stage",
                task_id=str(getattr(origin, "public_task_id", "") or ""),
                stage=str(getattr(origin, "current_stage", "") or ""),
                reasons=[_msg],
                recovery=(
                    "请求被 Daphne 中断导致 DB 连接关闭：阶段未写入；"
                    "下一轮工具结果或「继续」会用新连接重试推进，"
                    "勿在未恢复前宣称阶段已推进。"
                    if _closed
                    else (
                        "SQLite locked/事务污染：关闭并发写或重试「继续」；"
                        "勿在未恢复前宣称阶段已推进。"
                    )
                ),
                extra={
                    "exc_type": type(last_err).__name__ if last_err else "",
                    "traceback": (last_tb or "")[:2000],
                },
            )
        except Exception:
            pass
        _msg_l = str(last_err or "").lower()
        _closed_final = "closed database" in _msg_l
        # closed-db：可恢复，不建议立刻 unique halt（浏览器工具可能仍在跑）
        return {
            "advanced": False,
            "current_stage": str(getattr(origin, "current_stage", "") or ""),
            "persisted": True,
            "reason": (
                "orchestrator_advance_deferred"
                if _closed_final
                else "orchestrator_advance_failed"
            ),
            "error": str(last_err)[:500] if last_err else "",
            "halt_recommended": not _closed_final,
            "retryable": _closed_final,
        }

    stages_raw = list(task.stage_plan or [])
    if len(stages_raw) <= 1:
        return {
            "advanced": False,
            "current_stage": task.current_stage or "",
            "reason": "single_or_empty_plan",
        }
    stages = [
        StageSpec(
            stage_id=str(s.get("stage_id") or ""),
            goal=str(s.get("goal") or ""),
            tool_capabilities=list(s.get("tool_capabilities") or []),
            depends_on=list(s.get("depends_on") or []),
            acceptance=str(s.get("acceptance") or ""),
            auth_actions=list(s.get("auth_actions") or []),
        )
        for s in stages_raw
        if isinstance(s, dict)
    ]
    cur = task.current_stage or (stages[0].stage_id if stages else "")
    facts = dict(task.facts or {})
    verdict = stage_acceptance_heuristic(cur, tool_results, facts=facts)
    if not force and not verdict.get("ok"):
        return {
            "advanced": False,
            "current_stage": cur,
            "reason": "stage_not_accepted",
            "verdict": verdict,
        }
    completed_ids = set(facts.get("completed_stage_ids") or [])
    failed_ids = set(facts.get("failed_stage_ids") or [])
    completed_ids.add(cur)
    nxt = advance_stage(
        stages,
        cur,
        accepted=True,
        completed_ids=completed_ids,
        failed_ids=failed_ids,
    )
    if nxt == cur:
        return {
            "advanced": False,
            "current_stage": cur,
            "reason": "already_last_stage",
            "verdict": verdict,
            "completed_stage_ids": sorted(completed_ids),
        }
    from orchestrator_integration.stage_plan import ready_stages

    ready = ready_stages(
        stages, completed_ids=completed_ids, failed_ids=failed_ids
    )
    waiting = [
        s.stage_id
        for s in stages
        if s.stage_id not in completed_ids
        and s.stage_id not in failed_ids
        and s.stage_id not in ready
        and s.stage_id != nxt
    ]
    new_version = int(task.plan_version or 1) + 1
    # D04/RC06：阶段验收通过才增加业务完成数，与工具调用数分开
    budget = dict(task.budget or {})
    done = int(budget.get("completed_business_steps") or 0) + 1
    expected = int(budget.get("expected_business_steps") or len(stages) or 0)
    budget["completed_business_steps"] = min(done, expected) if expected else done
    facts["completed_stage_ids"] = sorted(completed_ids)
    facts["ready_stages"] = ready
    facts["waiting_stages"] = waiting
    AgentTask.objects.filter(pk=task.pk).update(
        current_stage=nxt,
        plan_version=new_version,
        budget=budget,
        facts=facts,
        updated_at=timezone.now(),
    )
    task.current_stage = nxt
    task.plan_version = new_version
    task.budget = budget
    task.facts = facts
    evt = append_event(
        task,
        "stage_changed",
        status="running",
        payload={
            "from_stage": cur,
            "to_stage": nxt,
            "plan_version": new_version,
            "verdict": verdict,
            "completed_business_steps": budget.get("completed_business_steps"),
            "expected_business_steps": expected,
            "ready_stages": ready,
            "waiting_stages": waiting,
        },
    )
    return {
        "advanced": True,
        "from_stage": cur,
        "current_stage": nxt,
        "plan_version": new_version,
        "ready_stages": ready,
        "waiting_stages": waiting,
        "event": evt,
        "verdict": verdict,
    }


def _extract_url(text: str) -> str:
    import re

    m = re.search(r"https?://[^\s]+", text or "", re.I)
    return m.group(0) if m else ""


def _redact(payload: Any) -> Any:
    """递归脱敏 dict/list/tuple（R27）。"""
    sensitive = ("api_key", "password", "token", "secret", "authorization")
    if isinstance(payload, dict):
        out: Dict[str, Any] = {}
        for k, v in payload.items():
            if any(s in str(k).lower() for s in sensitive):
                out[k] = "***"
            else:
                out[k] = _redact(v)
        return out
    if isinstance(payload, list):
        return [_redact(x) for x in payload]
    if isinstance(payload, tuple):
        return tuple(_redact(x) for x in payload)
    return payload


def acceptance_evidence_ready(facts: Optional[Dict[str, Any]] = None) -> bool:
    """业务检查点 / 浏览器断言已具备完成证据。

    用于：多阶段未到末节点时，避免 accept(ok) → deferred → finalize 打 False
    → 假 acceptance_failed（检查点已 1/1 通过仍停机）。
    """
    fx = facts if isinstance(facts, dict) else {}
    try:
        from orchestrator_integration.execution_policy import (
            execute_browser_acceptance_unresolved,
        )

        if execute_browser_acceptance_unresolved(fx):
            return False
    except Exception:
        pass
    if str(fx.get("business_check_status") or "").strip().lower() == "passed":
        return True
    if str(fx.get("tool_execution_status") or "") == "succeeded":
        reason = str(fx.get("business_check_reason") or "").strip().lower()
        if reason == "assertions_passed":
            return True
        asserts = fx.get("business_assertions")
        if isinstance(asserts, list) and asserts:
            if all(
                isinstance(a, dict) and a.get("passed") for a in asserts
            ) and not any(
                isinstance(a, dict) and a.get("passed") is False for a in asserts
            ):
                return True
    struct = (
        fx.get("structured_results")
        if isinstance(fx.get("structured_results"), dict)
        else {}
    )
    if not struct.get("checkpoint_all_passed"):
        return False
    total = int(struct.get("checkpoint_total") or 0)
    passed = int(struct.get("checkpoint_passed") or 0)
    if total > 0:
        return passed >= total
    return True


class AgentRuntime:
    """统一运行时门面（FR04.1）。

    HTTP/SSE 仍由 agent_loop_view 负责；任务状态、租约、预算、探测、
    阶段推进、验收与指标经由此类，保证首次执行与 resume 共用规则。
    """

    def __init__(self, *, lease_owner: str = ""):
        self.lease_owner = lease_owner or f"worker-{uuid.uuid4().hex[:8]}"
        self.lease_generation = 0
        self.task = None

    def start(
        self,
        *,
        session,
        user,
        project_id: Optional[int],
        goal: str,
        commission,
        auth_scope: Optional[Dict[str, Any]] = None,
        stage_plan: Optional[List[Dict[str, Any]]] = None,
        turn_relation: str = "",
        config_overrides: Optional[Dict[str, Any]] = None,
        resume_task_id: str = "",
    ):
        self.task = create_or_resume_task(
            session=session,
            user=user,
            project_id=project_id,
            goal=goal,
            commission=commission,
            auth_scope=auth_scope,
            stage_plan=stage_plan,
            lease_owner=self.lease_owner,
            turn_relation=turn_relation,
            config_overrides=config_overrides,
            resume_task_id=resume_task_id,
        )
        return self.task

    def claim(self, task) -> Dict[str, Any]:
        self.task = task
        claimed = try_claim_execution(task, self.lease_owner)
        if claimed.get("acquired"):
            self.lease_generation = int(claimed.get("lease_generation") or 0)
        return claimed

    def heartbeat(self) -> bool:
        if self.task is None:
            return False
        return heartbeat_lease(self.task, self.lease_owner)

    def access_ok(
        self, *, user_id: int, project_id: Optional[int] = None, session_id: str = ""
    ) -> Dict[str, Any]:
        if self.task is None:
            return {"ok": False, "error_code": "task_missing"}
        return assert_task_access(
            self.task, user_id=user_id, project_id=project_id, session_id=session_id
        )

    def preflight(self) -> Dict[str, Any]:
        if self.task is None:
            return {"must_reconcile": False}
        return resume_preflight(self.task)

    def probe(
        self,
        *,
        session_id: str = "",
        file_path: str = "",
        target_url: str = "",
    ) -> Dict[str, Any]:
        url = target_url
        if not url and self.task is not None:
            url = str((self.task.task_scope or {}).get("target_url") or "")
        return probe_browser_resources(
            session_id=session_id, file_path=file_path, target_url=url
        )

    def spend(
        self, *, tool_steps: int = 0, retries: int = 0, tokens: int = 0, duration_ms: int = 0
    ) -> Tuple[bool, str]:
        if self.task is None:
            return False, "task_missing"
        return consume_budget(
            self.task,
            tool_steps=tool_steps,
            retries=retries,
            tokens=tokens,
            duration_ms=duration_ms,
        )

    def record_step(self, **kwargs):
        if self.task is None:
            return None
        return record_step_result(self.task, **kwargs)

    def maybe_advance(self, tool_results: Optional[List[str]] = None) -> Dict[str, Any]:
        if self.task is None:
            return {"advanced": False}
        return advance_task_stage(self.task, tool_results=tool_results)

    def accept(self, acceptance: Dict[str, Any]) -> Dict[str, Any]:
        if self.task is None:
            return {}
        self.task.refresh_from_db()
        from .browser_test_runtime import delivered_acceptance
        delivered = delivered_acceptance(self.task)
        if delivered and acceptance.get("execution_completed"):
            return apply_acceptance(self.task, delivered)
        # 多阶段：未到末阶段不得标 completed；推进只由 maybe_advance 负责（FLOW02）
        # R11：刚进入末阶段但末阶段自身验收未通过时，也不得整任务 completed
        # 单阶段 browser_interact 同样要求阶段证据，禁止无动作 completed
        # 例外：业务检查点/浏览器断言已通过时跳到末阶段再 completed，
        # 避免 deferred → finalize 把 ok 打 False → 假 acceptance_failed
        stages = self.task.stage_plan or []
        cur = self.task.current_stage or ""
        if acceptance.get("ok"):
            ids = [str(s.get("stage_id") or "") for s in stages if isinstance(s, dict)]
            _facts = dict(getattr(self.task, "facts", None) or {})
            evidence_ready = acceptance_evidence_ready(_facts)
            if len(stages) > 1 and cur and ids and cur != ids[-1]:
                if evidence_ready:
                    last = ids[-1]
                    try:
                        from django.utils import timezone as _tz

                        type(self.task).objects.filter(pk=self.task.pk).update(
                            current_stage=last,
                            updated_at=_tz.now(),
                        )
                        self.task.current_stage = last
                        cur = last
                    except Exception:
                        return {
                            "type": "stage_changed",
                            "status": "running",
                            "payload": {
                                "current_stage": cur,
                                "advanced": False,
                                "reason": "not_last_stage_defer_completion",
                                "plan_version": self.task.plan_version,
                            },
                            "deferred_completion": True,
                        }
                else:
                    return {
                        "type": "stage_changed",
                        "status": "running",
                        "payload": {
                            "current_stage": cur,
                            "advanced": False,
                            "reason": "not_last_stage_defer_completion",
                            "plan_version": self.task.plan_version,
                        },
                        "deferred_completion": True,
                    }
            need_stage_proof = bool(
                cur == "browser_interact"
                or (len(stages) > 1 and cur and ids and cur == ids[-1])
            )
            if need_stage_proof and not evidence_ready:
                tool_results = list((acceptance.get("tool_results") or []))
                last_verdict = stage_acceptance_heuristic(
                    cur, tool_results, facts=_facts
                )
                if not tool_results:
                    try:
                        from orchestrator_integration.models import AgentStep

                        recent = list(
                            AgentStep.objects.filter(task=self.task, stage_id=cur)
                            .order_by("-step_number")
                            .values_list("tool_output_summary", flat=True)[:20]
                        )
                        last_verdict = stage_acceptance_heuristic(
                            cur, recent, facts=_facts
                        )
                    except Exception:
                        last_verdict = {"ok": False, "reason": "last_stage_unproven"}
                if not last_verdict.get("ok"):
                    return {
                        "type": "stage_changed",
                        "status": "running",
                        "payload": {
                            "current_stage": cur,
                            "advanced": False,
                            "reason": "last_stage_pending_evidence",
                            "verdict": last_verdict,
                            "plan_version": self.task.plan_version,
                        },
                        "deferred_completion": True,
                    }
        return apply_acceptance(self.task, acceptance)

    def cancel(self) -> Dict[str, Any]:
        if self.task is None:
            return {"status": "missing"}
        return request_cancel(self.task)

    def snapshot(self) -> Dict[str, Any]:
        if self.task is None:
            return {}
        return task_snapshot(self.task)

    def release(self) -> None:
        if self.task is not None:
            release_lease(self.task, self.lease_owner)


def runtime_deploy_info() -> Dict[str, Any]:
    """RC23：部署版本与配置 schema，供截图/回放核对。"""
    import os

    from django.conf import settings
    from orchestrator_integration.task_execution_config import SCHEMA_VERSION

    git_sha = getattr(settings, "GIT_COMMIT", None) or os.environ.get(
        "LOCA_STUDE_GIT_SHA", ""
    )
    if not git_sha:
        try:
            import subprocess

            git_sha = (
                subprocess.check_output(
                    ["git", "rev-parse", "--short", "HEAD"],
                    cwd=str(getattr(settings, "BASE_DIR", ".")),
                    stderr=subprocess.DEVNULL,
                )
                .decode()
                .strip()
            )
        except Exception:
            git_sha = "unknown"
    info = {
        "git_sha": git_sha,
        "config_schema_version": SCHEMA_VERSION,
        "event_schema_version": 1,
        "service": "orchestrator_agent_loop",
    }
    try:
        from orchestrator_integration.release_evidence import collect_release_evidence

        evidence = collect_release_evidence()
        info.update(
            {
                "frontend_build_id": evidence.get("frontend_build_id"),
                "backend_commit": evidence.get("backend_commit"),
                "executor_version": evidence.get("executor_version"),
                "model_version": evidence.get("model_version"),
                "strategy_version": evidence.get("strategy_version"),
            }
        )
        if evidence.get("git_sha") and (not git_sha or git_sha == "unknown"):
            info["git_sha"] = evidence.get("git_sha")
    except Exception as release_err:
        logger.debug("runtime deploy evidence skipped: %s", release_err)
    return info


def quality_metrics(*, user_id: Optional[int] = None, limit: int = 200) -> Dict[str, Any]:
    """质量指标（FR10.4）：任务验收 + 工具遥测聚合。"""
    from orchestrator_integration.models import AgentTask, TaskEvent
    from orchestrator_integration.tool_telemetry import aggregate_telemetry

    qs = AgentTask.objects.all()
    if user_id:
        qs = qs.filter(user_id=user_id)
    recent = list(qs.order_by("-updated_at")[:limit])
    total = len(recent) or 1
    by_status = {}
    false_complete = 0
    blocked = 0
    completed = 0
    for t in recent:
        st = t.status or "unknown"
        by_status[st] = by_status.get(st, 0) + 1
        if st == "completed":
            completed += 1
            acc = t.acceptance or {}
            if acc and not acc.get("ok", True):
                false_complete += 1
        if st == "blocked":
            blocked += 1
    task_pks = [t.id for t in recent]
    related_events = list(
        TaskEvent.objects.filter(task_id__in=task_pks).values("event_type", "payload")
    )
    stage_events = sum(1 for e in related_events if e["event_type"] == "stage_changed")
    # RC23：无进展 / 重确认可计算（不跨项目：上游已按 user_id 过滤任务）
    no_progress_events = 0
    reconfirm_events = 0
    for e in related_events:
        et = e["event_type"] or ""
        pl = e["payload"] if isinstance(e["payload"], dict) else {}
        if et == "task_blocked" and pl.get("blocker_code") == "no_progress_loop":
            no_progress_events += 1
        if et in {"approval_requested", "write_confirmation", "needs_confirmation"}:
            reconfirm_events += 1
    # R26：遥测按用户过滤，与任务列表范围一致
    telem = aggregate_telemetry(limit=2000, user_id=user_id)
    # 阶段5：运营可观测指标
    ops = {}
    try:
        from orchestrator_integration.production_observability import (
            compute_ops_metrics,
            detect_anomalies,
        )

        ops = compute_ops_metrics(user_id=user_id, limit=limit)
        anomalies = detect_anomalies(user_id=user_id)
    except Exception as ops_err:
        logger.debug("ops metrics skipped: %s", ops_err)
        anomalies = {"ok": True, "alerts": []}
    return {
        "tasks_sampled": len(recent),
        "status_counts": by_status,
        "completion_rate": round(completed / total, 4),
        "block_rate": round(blocked / total, 4),
        "false_complete_count": false_complete,
        "stage_advance_events": stage_events,
        "no_progress_count": no_progress_events,
        "reconfirm_count": reconfirm_events,
        "deploy": runtime_deploy_info(),
        "telemetry": {
            "governance_kpis": telem.get("governance_kpis"),
            "error_kinds": telem.get("error_kinds"),
            "playbook_hits": telem.get("playbook_hits"),
            "total_tool_events": telem.get("total"),
        },
        "ops": ops,
        "anomalies": anomalies,
        "hanging_task_count": ops.get("hanging_task_count"),
        "resume_success_rate": ops.get("resume_success_rate"),
        "final_consistency_rate": ops.get("final_consistency_rate"),
        "duplicate_terminal_event": ops.get("duplicate_terminal_event"),
        "stale_receipt_rejection_rate": ops.get("stale_receipt_rejection_rate"),
        "duplicate_op_rate": ops.get("duplicate_op_rate"),
        "duplicate_request_count": ops.get("duplicate_request_count"),
        "successful_intercept_count": ops.get("successful_intercept_count"),
        "remote_confirmed_duplicate_write_count": ops.get(
            "remote_confirmed_duplicate_write_count"
        ),
        "by_task_type": ops.get("by_task_type") or {},
        "by_stage": ops.get("by_stage") or {},
        "avg_wait_user_ms": ops.get("avg_wait_user_ms"),
        "avg_active_execution_ms": ops.get("avg_active_execution_ms"),
        "avg_duration_ms": ops.get("avg_duration_ms"),
        "production_distribution": False,
    }


# async wrappers for agent_loop_view
create_or_resume_task_async = sync_to_async(create_or_resume_task)
append_event_async = sync_to_async(append_event)
apply_acceptance_async = sync_to_async(apply_acceptance)
consume_budget_async = sync_to_async(consume_budget)
task_snapshot_async = sync_to_async(task_snapshot)
record_step_result_async = sync_to_async(record_step_result)
try_claim_execution_async = sync_to_async(try_claim_execution)
heartbeat_lease_async = sync_to_async(heartbeat_lease)
resume_preflight_async = sync_to_async(resume_preflight)
assert_task_access_async = sync_to_async(assert_task_access)
finalize_cancel_async = sync_to_async(finalize_cancel)
advance_task_stage_async = sync_to_async(advance_task_stage)
quality_metrics_async = sync_to_async(quality_metrics)
