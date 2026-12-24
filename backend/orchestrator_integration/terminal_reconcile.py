"""终态交付对账：任务卡、快照和终态事件必须读同一份终答。"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List

TERMINAL_EVENT_TYPES = ("task_completed", "task_blocked", "task_failed", "task_cancelled")
TERMINAL_STATUSES = frozenset({"completed", "blocked", "failed", "cancelled"})


def _terminal_events(task) -> List[Any]:
    from orchestrator_integration.models import TaskEvent

    return list(
        TaskEvent.objects.filter(
            task=task, event_type__in=TERMINAL_EVENT_TYPES
        ).order_by("sequence")
    )


def check_terminal_consistency(task) -> Dict[str, Any]:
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
    mismatches: List[Dict[str, Any]] = []
    stale_receipts = 0
    stale_rejected = 0
    for task in tasks:
        status = str(getattr(task, "status", "") or "")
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
        "mismatches": mismatches[:20],
    }
