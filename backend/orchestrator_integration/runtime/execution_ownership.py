"""一份任务只有一个执行者：条件更新、等待态判定、审批绑定。"""

from __future__ import annotations

from typing import Any, Dict, Iterable, Optional

from django.db.models import Q
from django.utils import timezone


OPEN_SUBSCRIBE_STATUSES = frozenset(
    {"pending", "queued", "running", "cancelling"}
)
PROCESSABLE_APPROVAL_STATUSES = frozenset({"pending", "approved"})


def holds_execution(task, owner: str) -> bool:
    """当前连接是否持有未过期执行权。"""
    held = str(getattr(task, "lease_owner", "") or "")
    self_owner = str(owner or "")
    if not held or not self_owner or held != self_owner:
        return False
    expires = getattr(task, "lease_expires_at", None)
    if expires is not None and expires <= timezone.now():
        return False
    return True


def stale_executor(task, owner: str) -> bool:
    """调用方曾是执行者，但租约已易主或版本已前进。"""
    held = str(getattr(task, "lease_owner", "") or "")
    self_owner = str(owner or "")
    if not self_owner:
        return False
    if not held:
        return False
    return held != self_owner


def cas_update_task(
    task,
    *,
    holder: str = "",
    expected_version: Optional[int] = None,
    require_holder: bool = False,
    **fields: Any,
) -> bool:
    """用任务 ID、租约持有者、版本一起做条件更新。失败则旧执行者不得收尾。"""
    from orchestrator_integration.models import AgentTask

    if task is None or getattr(task, "pk", None) is None:
        return False
    version = (
        int(expected_version)
        if expected_version is not None
        else int(getattr(task, "version", 0) or 0)
    )
    qs = AgentTask.objects.filter(pk=task.pk, version=version)
    owner = str(holder or "")
    if owner:
        if require_holder:
            qs = qs.filter(lease_owner=owner)
        else:
            qs = qs.filter(Q(lease_owner=owner) | Q(lease_owner=""))
    payload = dict(fields)
    payload["version"] = version + 1
    payload["updated_at"] = timezone.now()
    updated = qs.update(**payload)
    if not updated:
        return False
    for key, value in payload.items():
        setattr(task, key, value)
    return True


def has_processable_approval(task) -> bool:
    if task is None or getattr(task, "pk", None) is None:
        return False
    from orchestrator_integration.models import ApprovalRequest

    now = timezone.now()
    qs = ApprovalRequest.objects.filter(
        task=task, status__in=PROCESSABLE_APPROVAL_STATUSES
    )
    for row in qs.only("expires_at"):
        if row.expires_at is None or row.expires_at > now:
            return True
    return False


def has_explicit_human_request(task) -> bool:
    facts = dict(getattr(task, "facts", None) or {})
    hitl = facts.get("pending_human_interrupt") or facts.get("hitl_interrupt")
    if isinstance(hitl, dict) and str(hitl.get("interrupt_id") or "").strip():
        return True
    if str(hitl or "").strip():
        return True
    wait_kind = str(
        (facts.get("unique_blocker") or {}).get("wait_kind")
        or (facts.get("unique_blocker") or {}).get("blocker_code")
        or ""
    )
    return wait_kind in {
        "waiting_user_captcha",
        "needs_confirmation",
        "hitl",
    }


def may_enter_waiting(task) -> bool:
    """只有可处理审批或明确人机交互请求才允许进入等待。"""
    return has_processable_approval(task) or has_explicit_human_request(task)


def resolve_open_task_for_session(session, *, resume_task_id: str = ""):
    """同会话多项未完成时禁止按最近一条猜测；仅唯一开放任务可回退。"""
    from orchestrator_integration.models import AgentTask
    from orchestrator_integration.runtime.task_store import OPEN_STATUSES

    if session is None:
        return None
    qs = AgentTask.objects.filter(session=session, status__in=OPEN_STATUSES)
    if resume_task_id:
        hit = qs.filter(public_task_id=resume_task_id).first()
        if hit is None:
            hit = qs.filter(pk=resume_task_id).first()
        return hit
    rows = list(qs.order_by("-updated_at")[:3])
    if len(rows) == 1:
        return rows[0]
    return None


def task_for_approval(interrupt_id: str):
    from orchestrator_integration.models import ApprovalRequest

    if not interrupt_id:
        return None
    row = (
        ApprovalRequest.objects.select_related("task", "step")
        .filter(interrupt_id=interrupt_id)
        .first()
    )
    if row is None:
        return None
    return row.task


def bind_approval_step(task, pending: Optional[Dict[str, Any]] = None):
    from orchestrator_integration.models import AgentStep

    if task is None:
        return None
    pending = pending if isinstance(pending, dict) else {}
    step_key = str(pending.get("step_id") or "").strip()
    if step_key:
        hit = AgentStep.objects.filter(task=task, step_id=step_key).first()
        if hit is not None:
            return hit
    return (
        AgentStep.objects.filter(
            task=task, status__in=("pending", "running", "awaiting_approval")
        )
        .order_by("-step_number")
        .first()
    )


def events_after(task, after_sequence: int = 0, limit: int = 100) -> Iterable[Dict[str, Any]]:
    from orchestrator_integration.models import TaskEvent

    if task is None:
        return []
    rows = TaskEvent.objects.filter(task=task, sequence__gt=int(after_sequence or 0)).order_by(
        "sequence", "id"
    )[:limit]
    out = []
    for row in rows:
        out.append(
            {
                "event_id": row.event_id,
                "sequence": row.sequence,
                "event_type": row.event_type,
                "status": row.status,
                "step_id": row.step_id,
                "payload": row.payload or {},
            }
        )
    return out


def drain_events_after(
    task, after_sequence: int = 0, limit: int = 100
) -> list:
    """把 after_sequence 之后已落库的任务事件全部读完。"""
    cursor = int(after_sequence or 0)
    page_size = max(1, int(limit or 100))
    drained = []
    while True:
        page = list(events_after(task, cursor, limit=page_size))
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
