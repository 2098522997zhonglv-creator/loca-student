"""长任务独立运行：受理、检查点、事件序号与中断后重新排队。

聊天入口只受理、订阅、停止和恢复。执行权仍走现有 AgentTask 租约。
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Dict, Iterable, List, Optional

from django.utils import timezone

logger = logging.getLogger(__name__)

INDEPENDENT_FACT = "independent_run"
PENDING_TURN_FACT = "pending_turn"
CLAIMED_CHECKPOINT_FACT = "claimed_checkpoint"
SSE_EVENT_TYPE = "chat_sse"
COMPLEX_READONLY_SCOPES = frozenset(
    {"three_step", "list_detail", "modules_list", "modules_detail"}
)
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
SUBSCRIBE_OPEN_STATUSES = frozenset(
    {"pending", "queued", "running", "cancelling"}
)
PASSED_STATUSES = frozenset({"passed", "verified", "succeeded", "done"})
AUTH_WAIT_CODES = frozenset(
    {
        "waiting_skill_authorization",
        "skill_not_authorized",
        "waiting_approval",
        "awaiting_approval",
        "waiting_user_captcha",
        "captcha_required",
    }
)


def is_independent_run(task) -> bool:
    facts = dict(getattr(task, "facts", None) or {})
    return bool(facts.get(INDEPENDENT_FACT))


def is_complex_readonly_message(message: str) -> bool:
    from orchestrator_integration.task_goal import PATH_READONLY, parse_task_goal

    goal = parse_task_goal(message or "")
    return goal.path == PATH_READONLY and goal.readonly_scope in COMPLEX_READONLY_SCOPES


def session_independent_task(session, *, resume_task_id: str = ""):
    from orchestrator_integration.models import AgentTask

    if session is None:
        return None
    qs = AgentTask.objects.filter(session=session).exclude(
        status__in=TERMINAL_STATUSES
    )
    requested = str(resume_task_id or "").strip()
    if requested:
        hit = qs.filter(public_task_id=requested).first()
        if hit is None and requested.isdigit():
            hit = qs.filter(pk=int(requested)).first()
        if hit is not None and is_independent_run(hit):
            return hit
        return None
    rows = [
        row
        for row in qs.order_by("-updated_at")[:8]
        if is_independent_run(row)
    ]
    if len(rows) == 1:
        return rows[0]
    return None


def should_accept_independently(
    message: str, session=None, *, resume_task_id: str = ""
) -> bool:
    if is_complex_readonly_message(message):
        return True
    existing = session_independent_task(session, resume_task_id=resume_task_id)
    if existing is None:
        return False
    text = str(message or "").strip()
    if not text:
        return True
    from orchestrator_integration.turn_context import is_bare_continue_phrase

    return bool(is_bare_continue_phrase(text) or resume_task_id)


def remaining_checkpoints(task) -> List[str]:
    from orchestrator_integration.execute_flow_guard import (
        business_checkpoint_ids_from_facts,
        sync_structured_results,
    )

    facts = dict(getattr(task, "facts", None) or {})
    try:
        facts = sync_structured_results(facts)
    except Exception:
        pass
    ids = list(business_checkpoint_ids_from_facts(facts) or [])
    if not ids:
        plan = facts.get("task_plan") if isinstance(facts.get("task_plan"), dict) else {}
        ids = [
            str(node.get("node_id") or "")
            for node in (plan.get("nodes") or [])
            if isinstance(node, dict) and node.get("node_id")
        ]
    evidence = dict(facts.get("checkpoint_evidence") or {})
    current_version = int(facts.get("plan_version") or getattr(task, "plan_version", 1) or 1)
    remaining: List[str] = []
    for cid in ids:
        entry = evidence.get(cid) if isinstance(evidence.get(cid), dict) else {}
        stamped = entry.get("plan_version")
        if stamped not in (None, "") and int(stamped) != current_version:
            remaining.append(cid)
            continue
        status = str((entry or {}).get("status") or "")
        if status in PASSED_STATUSES:
            continue
        remaining.append(cid)
    return remaining


def next_claim_checkpoint(task) -> str:
    remaining = remaining_checkpoints(task)
    if remaining:
        return remaining[0]
    return str(getattr(task, "current_stage", "") or "")


def parse_sse_payload(chunk: Any) -> Optional[Dict[str, Any]]:
    text = chunk.decode("utf-8") if isinstance(chunk, (bytes, bytearray)) else str(chunk or "")
    payload = None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if not raw or raw == "[DONE]":
            continue
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            payload = parsed
    return payload


def persist_chat_sse(task, payload: Dict[str, Any]) -> Dict[str, Any]:
    from orchestrator_integration.agent_runtime import append_event

    body = dict(payload or {})
    evt = append_event(
        task,
        SSE_EVENT_TYPE,
        status=str(body.get("status") or getattr(task, "status", "") or ""),
        payload=body,
    )
    body["sequence"] = evt.get("sequence")
    body["event_id"] = body.get("event_id") or evt.get("event_id")
    body["task_id"] = body.get("task_id") or (
        getattr(task, "public_task_id", None) or str(getattr(task, "pk", ""))
    )
    return body


CHAT_SSE_PAGE = 200


def chat_sse_after(task, after_sequence: int = 0, limit: int = 200) -> List[Dict[str, Any]]:
    from orchestrator_integration.models import TaskEvent

    if task is None:
        return []
    rows = TaskEvent.objects.filter(
        task=task,
        event_type=SSE_EVENT_TYPE,
        sequence__gt=int(after_sequence or 0),
    ).order_by("sequence", "id")[: max(1, int(limit))]
    out = []
    for row in rows:
        payload = dict(row.payload or {})
        payload.setdefault("type", payload.get("event_type") or SSE_EVENT_TYPE)
        payload["sequence"] = row.sequence
        payload["event_id"] = payload.get("event_id") or row.event_id
        payload["task_id"] = payload.get("task_id") or (
            task.public_task_id or str(task.pk)
        )
        out.append(payload)
    return out


def drain_chat_sse(task, after_sequence: int = 0, *, limit: int = CHAT_SSE_PAGE) -> List[Dict[str, Any]]:
    """把 after_sequence 之后已落库的聊天事件全部读完，不因单页上限提前结束。"""
    cursor = int(after_sequence or 0)
    drained: List[Dict[str, Any]] = []
    page_size = max(1, int(limit or CHAT_SSE_PAGE))
    while True:
        page = chat_sse_after(task, cursor, limit=page_size)
        if not page:
            break
        drained.extend(page)
        next_cursor = int(page[-1].get("sequence") or cursor)
        if next_cursor <= cursor:
            break
        cursor = next_cursor
        if len(page) < page_size:
            break
    return drained


def last_event_sequence(task) -> int:
    from orchestrator_integration.models import TaskEvent

    if task is None:
        return 0
    seq = (
        TaskEvent.objects.filter(task=task)
        .order_by("-sequence")
        .values_list("sequence", flat=True)
        .first()
    )
    return int(seq or 0)


def _plan_facts(message: str) -> Dict[str, Any]:
    from orchestrator_integration.intent_router import classify_user_intent
    from orchestrator_integration.stage_plan import infer_auth_scope
    from orchestrator_integration.task_goal import parse_task_goal
    from orchestrator_integration.task_orchestrator.plan import build_task_plan

    goal = parse_task_goal(message or "")
    decision = classify_user_intent(message or "", task_goal=goal)
    auth_scope = infer_auth_scope(message or "", task_goal=goal)
    if goal.path == "readonly" or goal.do_not_execute:
        auth_scope["readonly_verify"] = True
        auth_scope["forbid_case_execution"] = True
    plan = build_task_plan(
        message or "",
        decision,
        auth_scope=auth_scope,
        task_goal=goal,
    )
    plan_dict = plan.to_dict()
    nodes = list(plan_dict.get("nodes") or [])
    stage_plan = [
        {"stage_id": str(node.get("node_id") or ""), "goal": str(node.get("goal") or "")}
        for node in nodes
        if isinstance(node, dict) and node.get("node_id")
    ]
    current = str(plan_dict.get("current_node") or "")
    if not current and stage_plan:
        current = stage_plan[0]["stage_id"]
    return {
        "goal": goal,
        "auth_scope": auth_scope,
        "plan": plan_dict,
        "stage_plan": stage_plan,
        "current_stage": current,
    }


def _store_pending_turn(task, turn: Dict[str, Any]) -> None:
    facts = dict(task.facts or {})
    facts[INDEPENDENT_FACT] = True
    facts[PENDING_TURN_FACT] = dict(turn or {})
    facts["readonly_verify"] = True
    task.facts = facts
    task.save(update_fields=["facts", "updated_at"])


def _resume_turn(message: str, resume_task_id: str = "") -> bool:
    if str(resume_task_id or "").strip():
        return True
    text = str(message or "").strip()
    if not text:
        return True
    from orchestrator_integration.turn_context import is_bare_continue_phrase

    return bool(is_bare_continue_phrase(text))


def _new_goal_conflicts(task, message: str, resume_task_id: str = "") -> bool:
    if task is None or _resume_turn(message, resume_task_id):
        return False
    from orchestrator_integration.task_goal import (
        goals_share_query_records,
        parse_task_goal,
        stored_task_goal,
    )

    stored = stored_task_goal(dict(getattr(task, "facts", None) or {}))
    if stored is None:
        stored = parse_task_goal(str(getattr(task, "goal", "") or ""))
    incoming = parse_task_goal(message or "")
    return not goals_share_query_records(stored, incoming)


def accept_long_task(
    *,
    user,
    project,
    session_id: str,
    message: str,
    resume_task_id: str = "",
    turn: Optional[Dict[str, Any]] = None,
):
    """聊天入口只落库受理，不领取租约、不跑模型。"""
    from langgraph_integration.models import ChatSession
    from orchestrator_integration.agent_runtime import append_event
    from orchestrator_integration.models import AgentBlackboard, AgentTask
    from orchestrator_integration.runtime.lease_service import foreign_lease_held

    chat, _created = ChatSession.objects.get_or_create(
        session_id=session_id,
        defaults={
            "user": user,
            "project": project,
            "title": f"新对话 - {(message or '')[:30]}",
            "resolved_module_key": "llm_chat",
            "resolved_source": "legacy",
            "resolved_runtime_mode": "auto",
        },
    )
    pending = dict(turn or {})
    pending.setdefault("message", message or "")
    pending.setdefault("session_id", session_id)
    pending.setdefault("project_id", getattr(project, "id", None) or pending.get("project_id"))
    pending.setdefault("user_id", getattr(user, "id", None))

    existing = session_independent_task(chat, resume_task_id=resume_task_id)
    if existing is None and is_complex_readonly_message(message):
        existing = session_independent_task(chat)

    if existing is not None and _new_goal_conflicts(existing, message, resume_task_id):
        # 新的模块目标不能挂到原任务上，否则会共用互相矛盾的检查点记录。
        existing = None

    if existing is not None:
        existing.refresh_from_db()
        live_holder = str(existing.lease_owner or "")
        if live_holder and foreign_lease_held(existing, owner=""):
            # 他人仍持有未过期租约：只更新待执行话术以外的订阅信息，不改计划。
            return existing
        _store_pending_turn(existing, pending)
        if existing.status in {"blocked", "paused", "pending"}:
            if waiting_for_authorization(existing):
                return existing
            AgentTask.objects.filter(pk=existing.pk).update(
                status="queued",
                lease_owner="",
                lease_expires_at=None,
                updated_at=timezone.now(),
            )
            existing.status = "queued"
            existing.lease_owner = ""
            existing.lease_expires_at = None
        append_event(
            existing,
            "task_accepted",
            status=existing.status,
            payload={
                "independent_run": True,
                "resume": True,
                "checkpoint": next_claim_checkpoint(existing),
            },
        )
        return existing

    planned = _plan_facts(message)
    facts = {
        INDEPENDENT_FACT: True,
        PENDING_TURN_FACT: pending,
        "readonly_verify": True,
        "task_goal": planned["goal"].to_dict(),
        "task_plan": planned["plan"],
        "authorization_scope": planned["auth_scope"],
    }
    public_id = uuid.uuid4().hex[:16]
    task = AgentTask.objects.create(
        session=chat,
        project=project,
        user=user,
        public_task_id=public_id,
        goal=message or "",
        status="queued",
        current_stage=planned["current_stage"],
        stage_plan=planned["stage_plan"],
        auth_scope=planned["auth_scope"],
        task_scope={
            "raw_goal": (message or "")[:2000],
            "independent_run": True,
        },
        facts=facts,
        lease_owner="",
        lease_expires_at=None,
        version=1,
        budget={
            "expected_business_steps": len(planned["stage_plan"]) or 3,
            "completed_business_steps": 0,
            "max_tool_actions": 28,
            "used_tool_actions": 0,
        },
    )
    AgentBlackboard.objects.get_or_create(task=task)
    append_event(
        task,
        "task_accepted",
        status="queued",
        payload={
            "independent_run": True,
            "goal": (message or "")[:500],
            "checkpoint": planned["current_stage"],
        },
    )
    persist_chat_sse(
        task,
        {
            "type": "task_started",
            "task_id": public_id,
            "status": "queued",
            "payload": {
                "stage": planned["current_stage"],
                "stage_plan": planned["stage_plan"],
                "independent_run": True,
            },
        },
    )
    return task


def lease_is_live(task, *, now=None) -> bool:
    holder = str(getattr(task, "lease_owner", "") or "")
    expires = getattr(task, "lease_expires_at", None)
    if not holder or expires is None:
        return False
    current = now or timezone.now()
    return expires > current


def waiting_for_authorization(task) -> bool:
    """阻塞原因是等待授权、审批或验证码时，回收不得重新排队。"""
    if task is None:
        return False
    status = str(getattr(task, "status", "") or "")
    if status == "awaiting_approval":
        return True
    if status != "blocked":
        return False
    facts = dict(getattr(task, "facts", None) or {})
    if facts.get("platform_auth_blocked"):
        return True
    acceptance = dict(getattr(task, "acceptance", None) or {})
    unique = dict(facts.get("unique_blocker") or {})
    codes = {
        str(unique.get("blocker_code") or ""),
        str(unique.get("wait_kind") or ""),
        str(acceptance.get("root_cause") or ""),
        str(acceptance.get("unique_blocker_code") or ""),
    }
    for blocker in acceptance.get("blockers") or []:
        if isinstance(blocker, dict):
            codes.add(str(blocker.get("blocker_code") or ""))
            codes.add(str(blocker.get("wait_kind") or ""))
    return bool(codes & AUTH_WAIT_CODES)


def has_unknown_writes(task) -> bool:
    from orchestrator_integration.models import AgentStep

    if task is None:
        return False
    facts = dict(getattr(task, "facts", None) or {})
    if facts.get("write_verification_entry") or facts.get("write_verification_entries"):
        return True
    return AgentStep.objects.filter(task=task, status="unknown").exists()


def requeue_independent_task(task, *, reason: str = "process_interrupted") -> bool:
    """合法进度保留；无未知写入时重新排队，由执行者按检查点领取。"""
    from orchestrator_integration.agent_runtime import append_event
    from orchestrator_integration.models import AgentTask

    if task is None or not is_independent_run(task):
        return False
    try:
        task.refresh_from_db()
    except Exception:
        return False
    if str(task.status or "") in TERMINAL_STATUSES | {"cancelling", "awaiting_approval"}:
        return False
    if lease_is_live(task):
        return False
    if waiting_for_authorization(task):
        return False
    if has_unknown_writes(task):
        return False
    facts = dict(task.facts or {})
    if str(task.status or "") == "blocked":
        from orchestrator_integration.runtime.resume_policy import (
            evaluate_resume_execution,
        )

        policy = evaluate_resume_execution(task, user_continue=False)
        facts["resume_policy"] = policy
        if not policy.get("allow"):
            AgentTask.objects.filter(pk=task.pk, status="blocked").update(
                facts=facts,
                updated_at=timezone.now(),
            )
            task.facts = facts
            return False
        budget = dict(getattr(task, "budget", None) or {})
        struct_before = (
            facts.get("structured_results")
            if isinstance(facts.get("structured_results"), dict)
            else {}
        )
        facts["resume_progress_before"] = int(
            struct_before.get("checkpoint_passed")
            or budget.get("completed_business_steps")
            or 0
        )
        budget["resume_count"] = int(budget.get("resume_count") or 0) + 1
        facts["resume_count"] = budget["resume_count"]
        task.budget = budget
    remaining = remaining_checkpoints(task)
    facts[CLAIMED_CHECKPOINT_FACT] = remaining[0] if remaining else facts.get(
        CLAIMED_CHECKPOINT_FACT
    )
    facts["independent_recovery"] = {
        "reason": reason,
        "remaining_checkpoints": remaining,
        "requeued_at": timezone.now().isoformat(),
    }
    updated = AgentTask.objects.filter(pk=task.pk).exclude(
        status__in=list(TERMINAL_STATUSES) + ["cancelling", "awaiting_approval"]
    ).update(
        status="queued",
        lease_owner="",
        lease_expires_at=None,
        facts=facts,
        budget=task.budget,
        current_stage=remaining[0] if remaining else task.current_stage,
        updated_at=timezone.now(),
    )
    if not updated:
        return False
    task.status = "queued"
    task.lease_owner = ""
    task.lease_expires_at = None
    task.facts = facts
    try:
        append_event(
            task,
            "task_requeued",
            status="queued",
            payload={
                "reason": reason,
                "remaining_checkpoints": remaining,
                "independent_run": True,
            },
        )
    except Exception:
        pass
    return True


def reclaim_independent_long_tasks(*, limit: int = 50) -> Dict[str, Any]:
    """租约过期的独立长任务：未知写入仍阻塞，只读进度重新排队。"""
    from orchestrator_integration.models import AgentTask
    from orchestrator_integration.resume_execution import mark_interrupted_steps

    now = timezone.now()
    requeued = []
    blocked = []
    qs = AgentTask.objects.filter(
        status__in=("running", "queued", "blocked", "pending")
    ).order_by("updated_at")[: max(1, int(limit) * 4)]
    scanned = 0
    for task in qs:
        if scanned >= limit:
            break
        if not is_independent_run(task):
            continue
        scanned += 1
        holder = str(getattr(task, "lease_owner", "") or "")
        if lease_is_live(task, now=now):
            # 有效持有者仍在：排队、运行中的任务都不能清租约或改状态。
            continue
        if task.status == "queued" and not holder:
            continue
        if waiting_for_authorization(task):
            continue
        try:
            marked = mark_interrupted_steps(task)
            task.refresh_from_db()
        except Exception:
            marked = {"unknown_writes": []}
        if lease_is_live(task, now=now) or waiting_for_authorization(task):
            continue
        unknown_writes = list(marked.get("unknown_writes") or [])
        if unknown_writes or has_unknown_writes(task):
            from orchestrator_integration.task_state_closure import _block_task
            from orchestrator_integration.resume_execution import VERIFICATION_RECOVERY

            _block_task(
                task,
                blocker_code="uncertain_side_effect",
                reasons=["执行中断时仍有未写回结果的写入，须先核对远端"],
                recovery=VERIFICATION_RECOVERY,
            )
            blocked.append(task.public_task_id or str(task.pk))
            continue
        if requeue_independent_task(task, reason="lease_expired_or_interrupted"):
            requeued.append(task.public_task_id or str(task.pk))
    return {
        "requeued": requeued,
        "blocked": blocked,
        "count": len(requeued) + len(blocked),
    }


def claimable_independent_tasks(*, limit: int = 20) -> Iterable[Any]:
    from orchestrator_integration.models import AgentTask

    now = timezone.now()
    rows = []
    qs = AgentTask.objects.filter(status__in=("queued", "pending", "running")).order_by(
        "updated_at"
    )[: max(1, int(limit) * 4)]
    for task in qs:
        if not is_independent_run(task):
            continue
        if lease_is_live(task, now=now):
            continue
        if waiting_for_authorization(task):
            continue
        rows.append(task)
        if len(rows) >= limit:
            break
    return rows
