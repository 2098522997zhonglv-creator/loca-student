"""把请求各段耗时分开记账，并累计任务实耗。

检索、模型首字、模型总时长、工具排队、工具执行、数据库等待、摘要、等待审批
各自独立累计。任务 used_duration_ms 只累计主动执行段，等待审批单独保留。
"""
from __future__ import annotations

import time
from typing import Any, Dict, Optional

from datetime import datetime

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

LATENCY_BUCKETS = (
    "retrieval_ms",
    "model_first_token_ms",
    "model_total_ms",
    "tool_queue_ms",
    "tool_exec_ms",
    "db_wait_ms",
    "summary_ms",
    "approval_wait_ms",
)

# 首字是模型总时长的子集；等待审批是用户等待，不计入任务实耗。
ACTIVE_DURATION_BUCKETS = (
    "retrieval_ms",
    "model_total_ms",
    "tool_queue_ms",
    "tool_exec_ms",
    "db_wait_ms",
    "summary_ms",
)

RETRIEVAL_TOOLS = frozenset({"knowledge_search", "knowledge", "kb_search"})

_MODEL_CLOCK: Dict[int, Dict[str, Any]] = {}


def empty_latency() -> Dict[str, int]:
    return {key: 0 for key in LATENCY_BUCKETS}


def latency_snapshot(task) -> Dict[str, int]:
    facts = dict(getattr(task, "facts", None) or {})
    raw = facts.get("latency") if isinstance(facts.get("latency"), dict) else {}
    budget = dict(getattr(task, "budget", None) or {})
    budget_lat = budget.get("latency") if isinstance(budget.get("latency"), dict) else {}
    out = empty_latency()
    for key in LATENCY_BUCKETS:
        out[key] = int(raw.get(key) or budget_lat.get(key) or 0)
    out["used_duration_ms"] = int(budget.get("used_duration_ms") or 0)
    out["used_model_calls"] = int(budget.get("used_model_calls") or 0)
    out["used_tokens"] = int(budget.get("used_tokens") or 0)
    return out


def active_duration_ms(latency: Optional[Dict[str, Any]] = None) -> int:
    data = latency or {}
    return sum(max(0, int(data.get(key) or 0)) for key in ACTIVE_DURATION_BUCKETS)


def record_latency(task, **buckets: Any) -> Dict[str, int]:
    """原子累加各段耗时；主动执行段同步写入 used_duration_ms。"""
    from orchestrator_integration.models import AgentTask

    if task is None:
        return empty_latency()
    deltas = {
        key: max(0, int(buckets.get(key) or 0))
        for key in LATENCY_BUCKETS
        if buckets.get(key)
    }
    if not deltas:
        try:
            task.refresh_from_db(fields=["facts", "budget"])
        except Exception:
            pass
        return latency_snapshot(task)

    pk = getattr(task, "pk", None) or task
    with transaction.atomic():
        row = AgentTask.objects.select_for_update().filter(pk=pk).first()
        if row is None:
            return empty_latency()
        facts = dict(row.facts or {})
        latency = empty_latency()
        prior = facts.get("latency") if isinstance(facts.get("latency"), dict) else {}
        for key in LATENCY_BUCKETS:
            latency[key] = int(prior.get(key) or 0) + int(deltas.get(key) or 0)
        facts["latency"] = latency
        budget = dict(row.budget or {})
        budget["latency"] = dict(latency)
        added_active = sum(int(deltas.get(key) or 0) for key in ACTIVE_DURATION_BUCKETS)
        if added_active:
            budget["used_duration_ms"] = int(budget.get("used_duration_ms") or 0) + added_active
        AgentTask.objects.filter(pk=row.pk).update(
            facts=facts,
            budget=budget,
            updated_at=timezone.now(),
        )
        row.facts = facts
        row.budget = budget
    if hasattr(task, "facts"):
        task.facts = facts
        task.budget = budget
    return latency_snapshot(row)


def record_step_duration(
    task,
    duration_ms: Any,
    *,
    tool_name: str = "",
    queue_ms: Any = 0,
    exec_ms: Any = None,
) -> Dict[str, int]:
    """步骤耗时入账。未拆分时整段落到检索或工具执行。"""
    total = max(0, int(float(duration_ms or 0)))
    queue = max(0, int(float(queue_ms or 0)))
    if exec_ms is None:
        execution = max(0, total - queue)
    else:
        execution = max(0, int(float(exec_ms or 0)))
    if total <= 0 and queue <= 0 and execution <= 0:
        return latency_snapshot(task) if task is not None else empty_latency()
    if str(tool_name or "") in RETRIEVAL_TOOLS:
        return record_latency(
            task,
            retrieval_ms=execution or total,
            tool_queue_ms=queue,
        )
    return record_latency(
        task,
        tool_queue_ms=queue,
        tool_exec_ms=execution or total,
    )


def mark_model_started(task_id: Any) -> None:
    if not task_id:
        return
    _MODEL_CLOCK[int(task_id)] = {
        "started": time.monotonic(),
        "first_token_ms": None,
    }


def note_model_first_token(task_id: Any) -> Optional[int]:
    if not task_id:
        return None
    clock = _MODEL_CLOCK.get(int(task_id))
    if not clock or clock.get("first_token_ms") is not None:
        return clock.get("first_token_ms") if clock else None
    elapsed = max(0, int((time.monotonic() - float(clock["started"])) * 1000))
    clock["first_token_ms"] = elapsed
    return elapsed


def finish_model_timing(task, *, total_ms: Optional[int] = None) -> Dict[str, int]:
    task_id = getattr(task, "pk", None) or task
    clock = _MODEL_CLOCK.pop(int(task_id), None) if task_id else None
    if total_ms is None and clock:
        total_ms = max(0, int((time.monotonic() - float(clock["started"])) * 1000))
    first = None
    if clock and clock.get("first_token_ms") is not None:
        first = int(clock["first_token_ms"])
    elif total_ms is not None:
        first = int(total_ms)
    buckets: Dict[str, int] = {}
    if first:
        buckets["model_first_token_ms"] = first
    if total_ms:
        buckets["model_total_ms"] = int(total_ms)
    if not buckets:
        return latency_snapshot(task) if task is not None else empty_latency()
    return record_latency(task, **buckets)


def mark_approval_wait_started(task) -> None:
    from orchestrator_integration.models import AgentTask

    if task is None:
        return
    pk = getattr(task, "pk", None)
    if not pk:
        return
    with transaction.atomic():
        row = AgentTask.objects.select_for_update().filter(pk=pk).first()
        if row is None:
            return
        facts = dict(row.facts or {})
        if facts.get("approval_wait_started_at"):
            return
        facts["approval_wait_started_at"] = timezone.now().isoformat()
        AgentTask.objects.filter(pk=row.pk).update(
            facts=facts, updated_at=timezone.now()
        )
        row.facts = facts
    if hasattr(task, "facts"):
        task.facts = facts


def close_approval_wait(task) -> Dict[str, int]:
    from orchestrator_integration.models import AgentTask

    if task is None:
        return empty_latency()
    pk = getattr(task, "pk", None)
    if not pk:
        return empty_latency()
    started = ""
    with transaction.atomic():
        row = AgentTask.objects.select_for_update().filter(pk=pk).first()
        if row is None:
            return empty_latency()
        facts = dict(row.facts or {})
        started = str(facts.pop("approval_wait_started_at", "") or "")
        if started:
            AgentTask.objects.filter(pk=row.pk).update(
                facts=facts, updated_at=timezone.now()
            )
            row.facts = facts
    if not started:
        if hasattr(task, "refresh_from_db"):
            try:
                task.refresh_from_db(fields=["facts", "budget"])
            except Exception:
                pass
        return latency_snapshot(task)
    waited = 0
    try:
        started_at = parse_datetime(started) or datetime.fromisoformat(started)
        if timezone.is_naive(started_at):
            started_at = timezone.make_aware(started_at, timezone.get_current_timezone())
        waited = max(0, int((timezone.now() - started_at).total_seconds() * 1000))
    except Exception:
        waited = 0
    if hasattr(task, "facts"):
        try:
            task.refresh_from_db(fields=["facts", "budget"])
        except Exception:
            pass
    if waited:
        return record_latency(task, approval_wait_ms=waited)
    return latency_snapshot(task)
