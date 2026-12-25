"""终态交付对账：任务卡、快照和终态事件必须读同一份终答。"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List

TERMINAL_EVENT_TYPES = ("task_completed", "task_blocked", "task_failed", "task_cancelled")
TERMINAL_STATUSES = frozenset({"completed", "blocked", "failed", "cancelled"})


def last_chat_assistant_text(task) -> str:
    """终态任务缺少终答时，回退到会话 checkpoint 里最后一条助手正文。"""
    session = getattr(task, "session", None)
    session_id = str(getattr(session, "session_id", "") or "")
    user_id = getattr(task, "user_id", None)
    project_id = getattr(task, "project_id", None)
    thread_ids = []
    checkpoint_ref = str(getattr(task, "checkpoint_ref", "") or "").strip()
    if checkpoint_ref:
        thread_ids.append(checkpoint_ref)
    if user_id and project_id and session_id:
        thread_ids.append(f"{user_id}_{project_id}_{session_id}")
    if not thread_ids:
        return ""
    try:
        from loca_stude_django.checkpointer import get_sync_checkpointer
    except Exception:
        return ""
    try:
        with get_sync_checkpointer() as checkpointer:
            for thread_id in thread_ids:
                try:
                    tup = checkpointer.get_tuple(
                        {"configurable": {"thread_id": thread_id}}
                    )
                except Exception:
                    continue
                if tup is None:
                    continue
                checkpoint = getattr(tup, "checkpoint", None) or {}
                values = (
                    checkpoint.get("channel_values")
                    if isinstance(checkpoint, dict)
                    else {}
                ) or {}
                messages = values.get("messages") if isinstance(values, dict) else None
                text = _last_ai_text(messages)
                if text:
                    return text
    except Exception:
        return ""
    return ""


def _last_ai_text(messages) -> str:
    if not isinstance(messages, (list, tuple)):
        return ""
    for msg in reversed(list(messages)):
        role = str(
            getattr(msg, "type", None)
            or (msg.get("type") if isinstance(msg, dict) else "")
            or (msg.get("role") if isinstance(msg, dict) else "")
            or ""
        ).lower()
        if role not in {"ai", "assistant"}:
            continue
        content = (
            getattr(msg, "content", None)
            if not isinstance(msg, dict)
            else msg.get("content")
        )
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict) and item.get("text"):
                    parts.append(str(item.get("text")))
            content = "".join(parts)
        text = str(content or "").strip()
        if text:
            return text[:8000]
    return ""


def _terminal_events(task) -> List[Any]:
    from orchestrator_integration.models import TaskEvent

    events = list(
        TaskEvent.objects.filter(
            task=task, event_type__in=TERMINAL_EVENT_TYPES
        ).order_by("sequence")
    )
    live = [
        ev
        for ev in events
        if not (isinstance(ev.payload, dict) and ev.payload.get("superseded"))
    ]
    return live or events


def supersede_live_terminal_events(task) -> int:
    """任务从终态恢复执行时，上一轮终态事件不再参与本轮对账。"""
    from orchestrator_integration.models import TaskEvent

    changed = 0
    for ev in TaskEvent.objects.filter(task=task, event_type__in=TERMINAL_EVENT_TYPES):
        payload = dict(ev.payload or {}) if isinstance(ev.payload, dict) else {}
        if payload.get("superseded"):
            continue
        payload["superseded"] = True
        ev.payload = payload
        ev.save(update_fields=["payload"])
        changed += 1
    return changed


def _status_event_type(status: str) -> str:
    return {
        "completed": "task_completed",
        "blocked": "task_blocked",
        "failed": "task_failed",
        "cancelled": "task_cancelled",
    }.get(str(status or ""), "")


def repair_terminal_task(task) -> Dict[str, Any]:
    """回填历史终态任务的终答，并把同轮重复终态事件标成 superseded。"""
    from django.utils import timezone

    from orchestrator_integration.agent_runtime import seal_terminal_delivery
    from orchestrator_integration.models import AgentTask, TaskEvent

    status = str(getattr(task, "status", "") or "")
    if status not in TERMINAL_STATUSES:
        return {"ok": True, "repaired": False, "status": status}
    facts = dict(getattr(task, "facts", None) or {})
    delivery = (
        facts.get("terminal_delivery")
        if isinstance(facts.get("terminal_delivery"), dict)
        else {}
    )
    events = list(
        TaskEvent.objects.filter(
            task=task, event_type__in=TERMINAL_EVENT_TYPES
        ).order_by("sequence")
    )
    expected_type = _status_event_type(status)
    matching = [ev for ev in events if ev.event_type == expected_type]
    keep = matching[-1] if matching else (events[-1] if events else None)
    changed = False
    for ev in events:
        payload = dict(ev.payload or {}) if isinstance(ev.payload, dict) else {}
        should_keep = keep is not None and ev.pk == keep.pk
        if should_keep and payload.get("superseded"):
            payload.pop("superseded", None)
            ev.payload = payload
            ev.save(update_fields=["payload"])
            changed = True
        elif not should_keep and not payload.get("superseded"):
            payload["superseded"] = True
            ev.payload = payload
            ev.save(update_fields=["payload"])
            changed = True
    text = str(
        delivery.get("final_response")
        or getattr(task, "final_response", "")
        or facts.get("last_final_report")
        or ""
    ).strip()
    if not text:
        acceptance = getattr(task, "acceptance", None) or {}
        if isinstance(acceptance, dict):
            text = str(
                acceptance.get("final_report") or acceptance.get("summary") or ""
            ).strip()
    if not text and keep is not None:
        payload = keep.payload if isinstance(keep.payload, dict) else {}
        text = str(payload.get("final_response") or "").strip()
        if not text:
            acc = payload.get("acceptance") if isinstance(payload.get("acceptance"), dict) else {}
            text = str(acc.get("final_report") or acc.get("summary") or "").strip()
    if not text:
        text = last_chat_assistant_text(task)
    if text and str(getattr(task, "final_response", "") or "").strip() != text:
        task.final_response = text[:8000]
        changed = True
    if text:
        facts["last_final_report"] = text[:8000]
        facts, _record = seal_terminal_delivery(
            task,
            status=status,
            final_response=text,
            event_id=str(getattr(keep, "event_id", "") or ""),
            event_sequence=int(getattr(keep, "sequence", 0) or 0),
        )
        if keep is not None:
            payload = dict(keep.payload or {}) if isinstance(keep.payload, dict) else {}
            if str(payload.get("final_response") or "").strip() != text:
                payload["final_response"] = text[:8000]
                keep.payload = payload
                keep.save(update_fields=["payload"])
                changed = True
        task.facts = facts
        changed = True
    if changed:
        AgentTask.objects.filter(pk=task.pk).update(
            facts=task.facts,
            final_response=str(getattr(task, "final_response", "") or "")[:8000],
            updated_at=timezone.now(),
        )
    return {"ok": True, "repaired": changed, "final_response": text, "status": status}


def check_terminal_consistency(task, *, repair: bool = True) -> Dict[str, Any]:
    """核对单个终态任务的卡片、快照和终态事件。非终态任务视为尚未交付。"""
    from orchestrator_integration.agent_runtime import task_snapshot

    status = str(getattr(task, "status", "") or "")
    if status not in TERMINAL_STATUSES:
        return {
            "ok": True,
            "terminal": False,
            "status": status,
            "reasons": [],
        }
    if repair:
        try:
            repair_terminal_task(task)
            if hasattr(task, "refresh_from_db"):
                task.refresh_from_db()
        except Exception:
            pass
    facts = dict(getattr(task, "facts", None) or {})
    delivery = facts.get("terminal_delivery") if isinstance(facts.get("terminal_delivery"), dict) else {}
    card_text = str(getattr(task, "final_response", "") or "").strip()
    delivery_text = str(delivery.get("final_response") or card_text).strip()
    snap = task_snapshot(task)
    snap_text = str(snap.get("final_response") or "").strip()
    events = _terminal_events(task)
    reasons: List[str] = []
    if not delivery_text and card_text:
        delivery_text = card_text
    if card_text and delivery_text and card_text != delivery_text:
        reasons.append("card_delivery_mismatch")
    if snap_text and delivery_text and snap_text != delivery_text:
        reasons.append("snapshot_delivery_mismatch")
    if len(events) > 1:
        reasons.append("duplicate_terminal_event")
    if events:
        payload = events[-1].payload if isinstance(events[-1].payload, dict) else {}
        event_text = str(payload.get("final_response") or "").strip()
        if delivery_text and event_text and event_text != delivery_text:
            reasons.append("event_delivery_mismatch")
        if delivery and delivery_text and not event_text:
            reasons.append("event_final_response_empty")
    elif delivery_text and delivery:
        reasons.append("terminal_event_missing")
    return {
        "ok": not reasons,
        "terminal": True,
        "status": status,
        "final_response": delivery_text or card_text,
        "terminal_event_count": len(events),
        "reasons": reasons,
        "late_receipt_count": len(facts.get("late_receipts") or []),
    }


def reconcile_terminal_tasks(tasks: Iterable[Any]) -> Dict[str, Any]:
    checked = 0
    consistent = 0
    duplicates = 0
    repaired = 0
    mismatches: List[Dict[str, Any]] = []
    stale_receipts = 0
    stale_rejected = 0
    for task in tasks:
        status = str(getattr(task, "status", "") or "")
        if status in TERMINAL_STATUSES:
            try:
                result = repair_terminal_task(task)
                if result.get("repaired"):
                    repaired += 1
                if hasattr(task, "refresh_from_db"):
                    task.refresh_from_db()
            except Exception:
                pass
        facts = dict(getattr(task, "facts", None) or {})
        late = list(facts.get("late_receipts") or [])
        if late:
            stale_receipts += len(late)
            delivery = facts.get("terminal_delivery") if isinstance(facts.get("terminal_delivery"), dict) else {}
            sealed = str(delivery.get("final_response") or getattr(task, "final_response", "") or "")
            current = str(getattr(task, "final_response", "") or "")
            if status in TERMINAL_STATUSES and sealed and current == sealed:
                stale_rejected += len(late)
        if status not in TERMINAL_STATUSES:
            continue
        checked += 1
        result = check_terminal_consistency(task)
        if result.get("ok"):
            consistent += 1
        else:
            mismatches.append(
                {
                    "task_id": getattr(task, "public_task_id", "") or str(getattr(task, "id", "")),
                    "reasons": result.get("reasons") or [],
                }
            )
        if int(result.get("terminal_event_count") or 0) > 1:
            duplicates += 1
    rate = round(consistent / checked, 4) if checked else None
    reject_rate = (
        round(stale_rejected / stale_receipts, 4) if stale_receipts else None
    )
    return {
        "terminal_checked": checked,
        "final_consistency_rate": rate,
        "duplicate_terminal_event": duplicates,
        "stale_receipt_count": stale_receipts,
        "stale_receipt_rejection_rate": reject_rate,
        "terminal_repaired": repaired,
        "mismatches": mismatches[:20],
    }
