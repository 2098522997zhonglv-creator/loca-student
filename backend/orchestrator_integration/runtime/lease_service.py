"""执行租约：认领 / 续租 / 释放 / 审批停放。"""

from __future__ import annotations

import time
from datetime import timedelta
from typing import Any, Dict, Optional

from django.db import OperationalError, transaction
from django.utils import timezone


def try_claim_execution(
    task,
    owner: str,
    ttl_minutes: int = 15,
    *,
    expected_version: Optional[int] = None,
    expected_holder: Optional[str] = None,
) -> Dict[str, Any]:
    """认领执行权（AC08）：成功或返回现有执行者状态，不抛异常。

    领取时核对当前持有者与版本。调用方传入领取前看到的持有者和版本时，
    任一已变化都拒绝，避免按过期快照抢走仍有效的租约。
    SQLite 并发锁冲突时重试，仍失败则返回 db_busy，不向外抛锁库异常。
    """
    last_locked = None
    for attempt in range(8):
        try:
            return _try_claim_execution_once(
                task,
                owner,
                ttl_minutes=ttl_minutes,
                expected_version=expected_version,
                expected_holder=expected_holder,
            )
        except OperationalError as exc:
            msg = str(exc).lower()
            if "locked" not in msg and "busy" not in msg:
                raise
            last_locked = exc
            time.sleep(0.04 * (attempt + 1))
            try:
                task.refresh_from_db()
            except Exception:
                pass
    return {
        "acquired": False,
        "error_code": "db_busy",
        "task_id": getattr(task, "public_task_id", None) or str(getattr(task, "id", "")),
        "detail": str(last_locked or "database is locked"),
    }


def _try_claim_execution_once(
    task,
    owner: str,
    ttl_minutes: int = 15,
    *,
    expected_version: Optional[int] = None,
    expected_holder: Optional[str] = None,
) -> Dict[str, Any]:
    from orchestrator_integration.models import AgentTask

    now = timezone.now()
    expires = now + timedelta(minutes=ttl_minutes)
    was_awaiting = False
    with transaction.atomic():
        row = AgentTask.objects.select_for_update().filter(pk=task.pk).first()
        if row is None:
            return {"acquired": False, "error_code": "task_missing"}
        if row.status == "cancelling":
            return {
                "acquired": False,
                "error_code": "task_cancelling",
                "status": row.status,
                "task_id": row.public_task_id or str(row.id),
            }
        if row.status in ("completed", "failed", "cancelled"):
            return {
                "acquired": False,
                "error_code": "task_terminal",
                "status": row.status,
                "task_id": row.public_task_id or str(row.id),
            }
        current_holder = str(row.lease_owner or "")
        current_version = int(row.version or 0)
        if expected_version is not None and current_version != int(expected_version):
            return {
                "acquired": False,
                "error_code": "version_conflict",
                "status": row.status,
                "lease_owner": current_holder,
                "version": current_version,
                "task_id": row.public_task_id or str(row.id),
            }
        if expected_holder is not None and current_holder != str(expected_holder or ""):
            return {
                "acquired": False,
                "error_code": "holder_mismatch",
                "status": row.status,
                "lease_owner": current_holder,
                "version": current_version,
                "task_id": row.public_task_id or str(row.id),
            }
        # 审批等待中允许 resume 接管租约（FLOW01）
        awaiting = row.status == "awaiting_approval"
        was_awaiting = awaiting
        lease_ok = (
            not current_holder
            or current_holder == owner
            or (row.lease_expires_at and row.lease_expires_at <= now)
            or awaiting
        )
        if not lease_ok:
            return {
                "acquired": False,
                "error_code": "lease_held",
                "status": row.status,
                "lease_owner": row.lease_owner,
                "lease_expires_at": row.lease_expires_at.isoformat()
                if row.lease_expires_at
                else None,
                "task_id": row.public_task_id or str(row.id),
                "version": row.version,
            }
        new_status = (
            "running"
            if row.status
            in ("pending", "queued", "blocked", "paused", "awaiting_approval")
            else row.status
        )
        current_generation = int(getattr(row, "lease_generation", 0) or 0)
        same_holder_live = bool(
            current_holder
            and current_holder == owner
            and row.lease_expires_at
            and row.lease_expires_at > now
        )
        next_generation = current_generation if same_holder_live else current_generation + 1
        updated = AgentTask.objects.filter(pk=row.pk, version=row.version).update(
            lease_owner=owner,
            lease_expires_at=expires,
            lease_generation=next_generation,
            version=row.version + 1,
            status=new_status,
            updated_at=now,
        )
        if not updated:
            return {"acquired": False, "error_code": "version_conflict"}
        task.lease_owner = owner
        task.lease_expires_at = expires
        task.lease_generation = next_generation
        task.version = row.version + 1
        task.status = new_status
        facts = dict(getattr(row, "facts", None) or getattr(task, "facts", None) or {})
        if str(row.status or "") == "blocked" and isinstance(facts.get("terminal_delivery"), dict):
            history = list(facts.get("terminal_delivery_history") or [])
            history.append(dict(facts.get("terminal_delivery") or {}))
            facts["terminal_delivery_history"] = history[-10:]
            facts.pop("terminal_delivery", None)
        facts["claim_lease_generation"] = next_generation
        facts["claim_lease_owner"] = owner
        AgentTask.objects.filter(pk=row.pk).update(facts=facts)
        task.facts = facts
        claimed = {
            "acquired": True,
            "status": new_status,
            "task_id": row.public_task_id or str(row.id),
            "version": task.version,
            "lease_owner": owner,
            "lease_generation": next_generation,
        }
    if was_awaiting and claimed.get("acquired"):
        try:
            from orchestrator_integration.latency_attribution import close_approval_wait

            close_approval_wait(task)
        except Exception:
            pass
    return claimed


def reopen_generation_for_resume(task) -> Dict[str, Any]:
    """显式恢复时开启新的执行轮次。blocked/failed 的旧终答归档，迟到回执不得借此改写。"""
    from orchestrator_integration.models import AgentTask

    if task is None:
        return {"ok": False, "error_code": "task_missing"}
    with transaction.atomic():
        row = AgentTask.objects.select_for_update().filter(pk=task.pk).first()
        if row is None:
            return {"ok": False, "error_code": "task_missing"}
        status = str(row.status or "")
        if status not in {"blocked", "failed"}:
            return {"ok": True, "reopened": False, "status": status}
        facts = dict(row.facts or {})
        delivery = facts.get("terminal_delivery")
        if isinstance(delivery, dict) and delivery:
            history = list(facts.get("terminal_delivery_history") or [])
            history.append(dict(delivery))
            facts["terminal_delivery_history"] = history[-10:]
            facts.pop("terminal_delivery", None)
        next_generation = int(getattr(row, "lease_generation", 0) or 0) + 1
        AgentTask.objects.filter(pk=row.pk).update(
            status="running",
            lease_generation=next_generation,
            facts=facts,
            error_message="",
            updated_at=timezone.now(),
            version=int(row.version or 0) + 1,
        )
        task.status = "running"
        task.lease_generation = next_generation
        task.facts = facts
        task.version = int(row.version or 0) + 1
        return {
            "ok": True,
            "reopened": True,
            "status": "running",
            "lease_generation": next_generation,
        }


def acquire_lease(task, owner: str, ttl_minutes: int = 15) -> bool:
    """条件更新获取执行权（FR04.3）。"""
    result = try_claim_execution(task, owner, ttl_minutes=ttl_minutes)
    return bool(result.get("acquired"))


def foreign_lease_held(task, owner: str) -> bool:
    """他人仍持有未过期租约。STREAM_END / 续跑不得改写该任务状态。"""
    held = str(getattr(task, "lease_owner", "") or "")
    self_owner = str(owner or "")
    if not held or held == self_owner:
        return False
    expires = getattr(task, "lease_expires_at", None)
    if expires is not None and expires <= timezone.now():
        return False
    return True


def should_skip_hang_close(task, owner: str) -> bool:
    """挂起收口前刷新租约；他人持租时跳过，避免把仍在跑的 resume 收成 waiting_approval。"""
    try:
        task.refresh_from_db()
    except Exception:
        pass
    return foreign_lease_held(task, owner)


def heartbeat_lease(task, owner: str, ttl_minutes: int = 15) -> bool:
    """续租心跳；非持有者失败。"""
    from orchestrator_integration.models import AgentTask

    now = timezone.now()
    expires = now + timedelta(minutes=ttl_minutes)
    n = AgentTask.objects.filter(pk=task.pk, lease_owner=owner).update(
        lease_expires_at=expires, updated_at=now
    )
    if n:
        task.lease_expires_at = expires
    return bool(n)


def block_expired_approval(task, owner: str = "", *, interrupt_id: str = "") -> Dict[str, Any]:
    """审批过期后收口为 blocked，释放租约，并留下重新申请入口。"""
    from orchestrator_integration.agent_runtime import create_task_event
    from orchestrator_integration.models import AgentTask

    if task is None:
        return {"ok": False, "error_code": "task_missing"}
    now = timezone.now()
    with transaction.atomic():
        row = AgentTask.objects.select_for_update().filter(pk=task.pk).first()
        if row is None:
            return {"ok": False, "error_code": "task_missing"}
        if str(row.status or "") in {"completed", "failed", "cancelled"}:
            return {
                "ok": False,
                "error_code": "task_terminal",
                "status": row.status,
            }
        facts = dict(row.facts or {})
        facts["unique_blocker"] = {
            "blocker_code": "approval_expired",
            "role": "root_cause",
            "reasons": ["审批已过期，未派发写入。请重新发起写入确认。"],
            "reapply_entry": "重新发起写入确认",
        }
        facts["approval_expired"] = {
            "interrupt_id": interrupt_id or "",
            "at": now.isoformat(),
        }
        acceptance = dict(row.acceptance or {})
        acceptance.update(
            {
                "ok": False,
                "root_cause": "approval_expired",
                "unique_blocker_code": "approval_expired",
                "reasons": ["审批已过期，未派发写入。请重新发起写入确认。"],
            }
        )
        AgentTask.objects.filter(pk=row.pk).update(
            status="blocked",
            lease_owner="",
            lease_expires_at=None,
            facts=facts,
            acceptance=acceptance,
            error_message="审批已过期，未派发写入。请重新发起写入确认。",
            version=int(row.version or 0) + 1,
            updated_at=now,
        )
        row.status = "blocked"
        row.facts = facts
        row.acceptance = acceptance
        ev = create_task_event(
            row,
            "task_blocked",
            status="blocked",
            payload={
                "blocker_code": "approval_expired",
                "interrupt_id": interrupt_id or "",
                "reapply_entry": "重新发起写入确认",
            },
        )
    task.status = "blocked"
    task.lease_owner = ""
    task.lease_expires_at = None
    task.facts = facts
    return {
        "ok": True,
        "status": "blocked",
        "error_code": "approval_expired",
        "event_id": getattr(ev, "event_id", ""),
        "sequence": getattr(ev, "sequence", None),
    }


def release_lease(task, owner: str = "") -> None:
    from orchestrator_integration.models import AgentTask

    qs = AgentTask.objects.filter(pk=task.pk)
    if owner:
        qs = qs.filter(lease_owner=owner)
    qs.update(lease_owner="", lease_expires_at=None, updated_at=timezone.now())
    task.lease_owner = ""
    task.lease_expires_at = None


def park_for_approval(task, *, interrupt_id: str = "") -> None:
    """写入确认发出时释放租约并进入 awaiting_approval，供 resume 接管（FLOW01）。

    没有可处理审批、也没有明确人机交互 interrupt 时不得进入等待。
    """
    from orchestrator_integration.models import ApprovalRequest
    from orchestrator_integration.runtime.execution_ownership import (
        cas_update_task,
        has_processable_approval,
    )

    try:
        task.refresh_from_db()
    except Exception:
        pass
    iid = str(interrupt_id or "").strip()
    pending_row = None
    if iid:
        pending_row = ApprovalRequest.objects.filter(interrupt_id=iid).first()
    explicit_hitl = bool(iid)
    if not explicit_hitl and not has_processable_approval(task) and pending_row is None:
        return
    facts = dict(getattr(task, "facts", None) or {})
    if iid:
        facts["pending_human_interrupt"] = {
            "interrupt_id": iid,
            "kind": "approval" if pending_row is not None else "hitl",
        }
    owner = str(getattr(task, "lease_owner", "") or "")
    version = int(getattr(task, "version", 0) or 0)
    ok = cas_update_task(
        task,
        holder=owner,
        expected_version=version,
        require_holder=bool(owner),
        status="awaiting_approval",
        lease_owner="",
        lease_expires_at=None,
        facts=facts,
    )
    if not ok:
        try:
            task.refresh_from_db()
        except Exception:
            pass
        if str(getattr(task, "status", "") or "") == "awaiting_approval":
            return
        return
    # 延迟导入，避免与 agent_runtime 循环依赖
    from orchestrator_integration.agent_runtime import append_event

    append_event(
        task,
        "approval_required",
        status="awaiting_approval",
        payload={"interrupt_id": iid},
    )
    try:
        from orchestrator_integration.latency_attribution import (
            mark_approval_wait_started,
        )

        mark_approval_wait_started(task)
    except Exception:
        pass


class LeaseService:
    """面向对象门面；函数式 API 仍可直接调用模块级函数。"""

    claim = staticmethod(try_claim_execution)
    acquire = staticmethod(acquire_lease)
    heartbeat = staticmethod(heartbeat_lease)
    release = staticmethod(release_lease)
    park = staticmethod(park_for_approval)
    foreign_held = staticmethod(foreign_lease_held)
    skip_hang_close = staticmethod(should_skip_hang_close)
