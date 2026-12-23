"""稳定性指标：重复类事件分开计，按任务类型观测耗时与介入。

一个事件只按一个类别计数，不因事件类型和原因相同而加两次。
重复请求、成功拦截、远端确认的重复写入分开统计。成功拦截不算重复写入。
完成耗时与无进展时长只累计主动执行，等待用户单独保留。
这里只汇总已落库样本，不代表生产分布。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from orchestrator_integration.task_goal import PATH_OTHER

INTERCEPT_TYPES = frozenset({"idempotent_replay_blocked", "duplicate_step"})
INTERCEPT_REASONS = frozenset({"idempotent_replay_blocked"})
REQUEST_TYPES = frozenset(
    {"lease_held", "duplicate_request", "request_replayed", "duplicate_continue"}
)
REQUEST_REASONS = frozenset(
    {
        "lease_held",
        "duplicate_request",
        "request_replayed",
        "duplicate_continue",
        "duplicate_completion",
    }
)
REMOTE_WRITE_TYPES = frozenset(
    {"remote_duplicate_write_confirmed", "duplicate_write_confirmed"}
)
REMOTE_WRITE_REASONS = frozenset(
    {"remote_confirmed_duplicate_write", "duplicate_write_confirmed"}
)

WAIT_STATUSES = frozenset({"awaiting_approval", "waiting_approval", "paused"})
RECOVERY_EVENT_TYPES = frozenset(
    {
        "resume_plan",
        "task_resumed",
        "continuation_budget_topup",
        "stale_reclaim",
        "long_task_requeued",
    }
)
HUMAN_EVENT_TYPES = frozenset(
    {
        "approval_required",
        "approval_requested",
        "write_confirmation",
        "needs_confirmation",
        "approval_decision",
        "waiting_user_captcha",
    }
)
HUMAN_BLOCKERS = frozenset(
    {
        "waiting_user_captcha",
        "captcha_required",
        "approval_required",
        "needs_confirmation",
    }
)
PROGRESS_STEP_STATUSES = frozenset({"succeeded"})
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "blocked"})


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _parse_dt(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        dt = parse_datetime(str(value))
        if dt is None:
            try:
                dt = datetime.fromisoformat(str(value))
            except Exception:
                return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def _ms_between(start: Any, end: Any) -> Optional[float]:
    a = _parse_dt(start)
    b = _parse_dt(end)
    if a is None or b is None:
        return None
    return max(0.0, (b - a).total_seconds() * 1000.0)


def percentile(values: Sequence[float], p: float) -> Optional[float]:
    nums = sorted(float(v) for v in values if v is not None)
    if not nums:
        return None
    if len(nums) == 1:
        return round(nums[0], 2)
    rank = max(0.0, min(1.0, float(p))) * (len(nums) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(nums) - 1)
    frac = rank - lo
    return round(nums[lo] * (1.0 - frac) + nums[hi] * frac, 2)


def task_type_of(task) -> str:
    facts = _as_dict(getattr(task, "facts", None))
    stored = _as_dict(facts.get("task_goal"))
    path = str(stored.get("path") or "").strip()
    if path:
        return path
    plan = getattr(task, "stage_plan", None)
    if isinstance(plan, dict):
        nested = _as_dict(plan.get("task_goal"))
        if nested.get("path"):
            return str(nested.get("path"))
    goal = str(getattr(task, "goal", "") or "")
    try:
        from orchestrator_integration.task_goal import resolve_task_goal

        parsed = resolve_task_goal(goal, facts=facts)
        return str(getattr(parsed, "path", "") or PATH_OTHER)
    except Exception:
        return PATH_OTHER


def _event_payload(event: Dict[str, Any]) -> Dict[str, Any]:
    return _as_dict(event.get("payload"))


def _step_structured(step: Dict[str, Any]) -> Dict[str, Any]:
    return _as_dict(step.get("structured_result"))


def _step_evidence(step: Dict[str, Any]) -> Dict[str, Any]:
    return _as_dict(step.get("evidence"))


def _reason_of(payload: Dict[str, Any]) -> str:
    return str(
        payload.get("reason")
        or payload.get("error_code")
        or _as_dict(payload.get("acceptance")).get("error_code")
        or ""
    )


def classify_event(event: Dict[str, Any]) -> str:
    """一个事件只归一类。拦截优先于重复请求，远端确认写入单独一类。"""
    et = str(event.get("event_type") or "")
    pl = _event_payload(event)
    reason = _reason_of(pl)
    if et in INTERCEPT_TYPES or reason in INTERCEPT_REASONS:
        return "successful_intercept"
    if et in REMOTE_WRITE_TYPES or reason in REMOTE_WRITE_REASONS:
        return "remote_confirmed_duplicate_write"
    if pl.get("remote_confirmed") and (
        pl.get("duplicate_write") or reason in REMOTE_WRITE_REASONS
    ):
        return "remote_confirmed_duplicate_write"
    if et in REQUEST_TYPES or reason in REQUEST_REASONS:
        return "duplicate_request"
    if et == "duplicate_completion":
        return "duplicate_request"
    return ""


def _intercept_key(task_id: Any, *, step_id: str = "", event_id: str = "", fallback: str = "") -> str:
    if step_id:
        return f"{task_id}:step:{step_id}"
    if event_id:
        return f"{task_id}:event:{event_id}"
    return f"{task_id}:other:{fallback}"


def _remote_id_of(step: Dict[str, Any]) -> str:
    structured = _step_structured(step)
    evidence = _step_evidence(step)
    return str(
        structured.get("remote_object_id")
        or evidence.get("remote_object_id")
        or structured.get("resource_id")
        or evidence.get("resource_id")
        or ""
    )


def _step_key(step: Dict[str, Any]) -> str:
    evidence = _step_evidence(step)
    structured = _step_structured(step)
    return str(
        evidence.get("idempotency_key")
        or structured.get("idempotency_key")
        or ""
    )


def _remote_confirmed_step(step: Dict[str, Any]) -> bool:
    evidence = _step_evidence(step)
    structured = _step_structured(step)
    reconcile = _as_dict(evidence.get("reconcile") or structured.get("reconcile"))
    if evidence.get("remote_confirmed") or structured.get("remote_confirmed"):
        return True
    if reconcile.get("checked") and (
        reconcile.get("found") or reconcile.get("remote_object_id")
    ):
        return True
    return bool(_remote_id_of(step))


def classify_duplicate_signals(
    events: Iterable[Dict[str, Any]],
    steps: Iterable[Dict[str, Any]],
) -> Dict[str, Any]:
    """按唯一键统计三类信号。同一拦截的事件和步骤只计一次。"""
    request_keys: Set[str] = set()
    intercept_keys: Set[str] = set()
    remote_keys: Set[str] = set()
    succeeded_by_key: Dict[Tuple[Any, str], List[Dict[str, Any]]] = {}

    for event in events:
        kind = classify_event(event)
        task_id = event.get("task_id")
        event_id = str(event.get("event_id") or "")
        step_id = str(event.get("step_id") or "")
        if kind == "successful_intercept":
            intercept_keys.add(
                _intercept_key(
                    task_id,
                    step_id=step_id,
                    event_id=event_id,
                    fallback=str(event.get("sequence") or ""),
                )
            )
        elif kind == "duplicate_request":
            request_keys.add(f"{task_id}:event:{event_id or event.get('sequence')}")
        elif kind == "remote_confirmed_duplicate_write":
            remote_keys.add(f"{task_id}:event:{event_id or event.get('sequence')}")

    for step in steps:
        task_id = step.get("task_id")
        status = str(step.get("status") or "")
        structured = _step_structured(step)
        reason = str(structured.get("reason") or "")
        step_id = str(step.get("step_id") or step.get("id") or "")
        if status == "skipped" and reason in INTERCEPT_REASONS:
            intercept_keys.add(_intercept_key(task_id, step_id=step_id, fallback=step_id))
        key = _step_key(step)
        if key and status == "succeeded":
            succeeded_by_key.setdefault((task_id, key), []).append(step)

    for (task_id, key), rows in succeeded_by_key.items():
        if len(rows) < 2:
            continue
        remote_ids = {_remote_id_of(row) for row in rows if _remote_id_of(row)}
        confirmed = [row for row in rows if _remote_confirmed_step(row)]
        if len(remote_ids) >= 2 and len(confirmed) >= 2:
            remote_keys.add(f"{task_id}:key:{key}")

    return {
        "duplicate_request_count": len(request_keys),
        "successful_intercept_count": len(intercept_keys),
        "remote_confirmed_duplicate_write_count": len(remote_keys),
        "duplicate_request_keys": sorted(request_keys),
        "successful_intercept_keys": sorted(intercept_keys),
        "remote_confirmed_duplicate_write_keys": sorted(remote_keys),
    }


def _latency_of(task) -> Dict[str, Any]:
    facts = _as_dict(getattr(task, "facts", None))
    budget = _as_dict(getattr(task, "budget", None))
    lat = _as_dict(facts.get("latency") or budget.get("latency"))
    return lat


def wait_user_ms(task, events: Sequence[Dict[str, Any]] = ()) -> float:
    """等待用户：审批、验证码、暂停。不计入主动执行。"""
    facts = _as_dict(getattr(task, "facts", None))
    budget = _as_dict(getattr(task, "budget", None))
    lat = _latency_of(task)
    waited = float(lat.get("approval_wait_ms") or 0)
    waited += float(facts.get("user_wait_ms") or budget.get("user_wait_ms") or 0)
    now = timezone.now()
    status = str(getattr(task, "status", "") or "")
    if status in WAIT_STATUSES or facts.get("halt_agent_loop_reason") in HUMAN_BLOCKERS:
        started = (
            facts.get("approval_wait_started_at")
            or facts.get("user_wait_started_at")
            or ""
        )
        extra = _ms_between(started, now) if started else None
        if extra:
            waited += extra
        elif status in WAIT_STATUSES:
            # 没有起点时，用最近一次进入等待的事件。
            wait_events = [
                e
                for e in events
                if str(e.get("event_type") or "") in HUMAN_EVENT_TYPES
                or str(e.get("status") or "") in WAIT_STATUSES
            ]
            if wait_events:
                last = wait_events[-1]
                extra = _ms_between(last.get("created_at"), now)
                if extra:
                    waited += extra
    return max(0.0, waited)


def active_execution_ms(task, events: Sequence[Dict[str, Any]] = ()) -> float:
    """主动执行耗时。优先用已入账 used_duration_ms，否则墙钟减去等待用户。"""
    budget = _as_dict(getattr(task, "budget", None))
    used = float(budget.get("used_duration_ms") or 0)
    if used > 0:
        return used
    created = getattr(task, "created_at", None)
    ended = (
        getattr(task, "completed_at", None)
        or getattr(task, "updated_at", None)
        or timezone.now()
    )
    wall = _ms_between(created, ended) or 0.0
    return max(0.0, wall - wait_user_ms(task, events))


def first_effective_result_ms(
    task,
    *,
    steps: Sequence[Dict[str, Any]],
    events: Sequence[Dict[str, Any]],
) -> Optional[float]:
    created = getattr(task, "created_at", None)
    times: List[datetime] = []
    for step in steps:
        if str(step.get("status") or "") not in PROGRESS_STEP_STATUSES:
            continue
        dt = _parse_dt(step.get("created_at"))
        if dt is not None:
            times.append(dt)
    for event in events:
        et = str(event.get("event_type") or "")
        status = str(event.get("status") or "")
        if et in {"task_completed", "final_delivery"} or (
            et == "step_result" and status == "succeeded"
        ):
            dt = _parse_dt(event.get("created_at"))
            if dt is not None:
                times.append(dt)
    if not times and str(getattr(task, "status", "") or "") == "completed":
        dt = _parse_dt(getattr(task, "completed_at", None) or getattr(task, "updated_at", None))
        if dt is not None:
            times.append(dt)
    if not times:
        return None
    first = min(times)
    delta = _ms_between(created, first)
    return None if delta is None else round(delta, 2)


def no_progress_ms(
    task,
    *,
    steps: Sequence[Dict[str, Any]],
    events: Sequence[Dict[str, Any]],
) -> float:
    """主动执行中没有有效进展的时长。等待用户不计入。"""
    active = active_execution_ms(task, events)
    progress = 0.0
    for step in steps:
        if str(step.get("status") or "") in PROGRESS_STEP_STATUSES:
            progress += max(0.0, float(step.get("duration_ms") or 0))
    stalled = 0.0
    for event in events:
        pl = _event_payload(event)
        streak = int(pl.get("no_progress_streak") or 0)
        if streak > 0:
            stalled += max(0.0, float(pl.get("duration_ms") or 0))
        if str(event.get("event_type") or "") == "task_blocked" and str(
            pl.get("blocker_code") or ""
        ) in {"no_progress_loop", "no_progress_repeated_probe", "no_evidence_progress"}:
            stalled += 1.0
    leftover = max(0.0, active - progress)
    return round(max(leftover, stalled), 2)


def _recovery_moments(task, events: Sequence[Dict[str, Any]]) -> List[datetime]:
    moments: List[datetime] = []
    budget = _as_dict(getattr(task, "budget", None))
    facts = _as_dict(getattr(task, "facts", None))
    for event in events:
        et = str(event.get("event_type") or "")
        pl = _event_payload(event)
        resumed = et in RECOVERY_EVENT_TYPES or (
            et == "status_transition" and "续跑" in str(pl.get("reason") or "")
        )
        if resumed:
            dt = _parse_dt(event.get("created_at"))
            if dt is not None:
                moments.append(dt)
    if (budget.get("resume_count") or facts.get("resume_plan")) and not moments:
        dt = _parse_dt(getattr(task, "updated_at", None))
        if dt is not None:
            moments.append(dt)
    return moments


def recovered_and_progressed(
    task,
    *,
    steps: Sequence[Dict[str, Any]],
    events: Sequence[Dict[str, Any]],
) -> Tuple[bool, bool]:
    moments = _recovery_moments(task, events)
    if not moments:
        return False, False
    last = max(moments)
    progressed = str(getattr(task, "status", "") or "") == "completed"
    if not progressed:
        for step in steps:
            if str(step.get("status") or "") not in PROGRESS_STEP_STATUSES:
                continue
            dt = _parse_dt(step.get("created_at"))
            if dt is None or dt >= last:
                progressed = True
                break
    return True, progressed


def needed_human_intervention(
    task,
    *,
    events: Sequence[Dict[str, Any]],
    approval_count: int = 0,
) -> bool:
    if approval_count > 0:
        return True
    status = str(getattr(task, "status", "") or "")
    if status in WAIT_STATUSES:
        return True
    facts = _as_dict(getattr(task, "facts", None))
    if facts.get("pending_human_interrupt") or facts.get("awaiting_tool_approval"):
        return True
    if str(facts.get("halt_agent_loop_reason") or "") in HUMAN_BLOCKERS:
        return True
    for event in events:
        et = str(event.get("event_type") or "")
        pl = _event_payload(event)
        if et in HUMAN_EVENT_TYPES:
            return True
        if str(pl.get("blocker_code") or "") in HUMAN_BLOCKERS:
            return True
        if str(event.get("status") or "") in WAIT_STATUSES:
            return True
    return False


def _empty_type_bucket() -> Dict[str, Any]:
    return {
        "tasks": 0,
        "first_effective_result_ms_p50": None,
        "first_effective_result_ms_p95": None,
        "completion_p50_ms": None,
        "completion_p95_ms": None,
        "avg_no_progress_ms": None,
        "recovery_attempts": 0,
        "recovery_progress_count": 0,
        "recovery_progress_rate": None,
        "human_intervention_count": 0,
        "human_intervention_rate": None,
        "avg_wait_user_ms": None,
        "avg_active_execution_ms": None,
        "completion_samples": 0,
        "first_result_samples": 0,
    }


def compute_task_type_metrics(
    tasks: Sequence[Any],
    *,
    events: Sequence[Dict[str, Any]],
    steps: Sequence[Dict[str, Any]],
    approval_counts: Optional[Dict[Any, int]] = None,
) -> Dict[str, Any]:
    events_by_task: Dict[Any, List[Dict[str, Any]]] = {}
    steps_by_task: Dict[Any, List[Dict[str, Any]]] = {}
    for event in events:
        events_by_task.setdefault(event.get("task_id"), []).append(event)
    for step in steps:
        steps_by_task.setdefault(step.get("task_id"), []).append(step)
    approval_counts = approval_counts or {}

    grouped: Dict[str, Dict[str, List[float]]] = {}
    buckets: Dict[str, Dict[str, Any]] = {}

    for task in tasks:
        kind = task_type_of(task)
        bucket = buckets.setdefault(kind, _empty_type_bucket())
        series = grouped.setdefault(
            kind,
            {
                "first": [],
                "complete": [],
                "no_progress": [],
                "wait": [],
                "active": [],
            },
        )
        task_events = events_by_task.get(task.id, [])
        task_steps = steps_by_task.get(task.id, [])
        bucket["tasks"] += 1
        wait_ms = wait_user_ms(task, task_events)
        active_ms = active_execution_ms(task, task_events)
        series["wait"].append(wait_ms)
        series["active"].append(active_ms)
        first = first_effective_result_ms(task, steps=task_steps, events=task_events)
        if first is not None:
            series["first"].append(first)
        status = str(getattr(task, "status", "") or "")
        if status == "completed":
            series["complete"].append(active_ms)
        series["no_progress"].append(
            no_progress_ms(task, steps=task_steps, events=task_events)
        )
        recovered, progressed = recovered_and_progressed(
            task, steps=task_steps, events=task_events
        )
        if recovered:
            bucket["recovery_attempts"] += 1
            if progressed:
                bucket["recovery_progress_count"] += 1
        if needed_human_intervention(
            task,
            events=task_events,
            approval_count=int(approval_counts.get(task.id) or 0),
        ):
            bucket["human_intervention_count"] += 1

    for kind, bucket in buckets.items():
        series = grouped[kind]
        n = bucket["tasks"] or 1
        bucket["first_effective_result_ms_p50"] = percentile(series["first"], 0.50)
        bucket["first_effective_result_ms_p95"] = percentile(series["first"], 0.95)
        bucket["completion_p50_ms"] = percentile(series["complete"], 0.50)
        bucket["completion_p95_ms"] = percentile(series["complete"], 0.95)
        bucket["avg_no_progress_ms"] = (
            round(sum(series["no_progress"]) / len(series["no_progress"]), 2)
            if series["no_progress"]
            else None
        )
        bucket["avg_wait_user_ms"] = (
            round(sum(series["wait"]) / len(series["wait"]), 2) if series["wait"] else None
        )
        bucket["avg_active_execution_ms"] = (
            round(sum(series["active"]) / len(series["active"]), 2)
            if series["active"]
            else None
        )
        bucket["completion_samples"] = len(series["complete"])
        bucket["first_result_samples"] = len(series["first"])
        attempts = bucket["recovery_attempts"]
        bucket["recovery_progress_rate"] = (
            round(bucket["recovery_progress_count"] / attempts, 4) if attempts else None
        )
        bucket["human_intervention_rate"] = round(
            bucket["human_intervention_count"] / n, 4
        )

    return buckets


def _step_failure_reason(step: Dict[str, Any]) -> str:
    structured = _step_structured(step)
    evidence = _step_evidence(step)
    for blob in (structured, evidence):
        for key in ("error_code", "reason", "blocker_code", "error"):
            value = str(blob.get(key) or "").strip()
            if value:
                return value[:80]
    summary = str(step.get("tool_output_summary") or "").strip()
    if summary:
        return summary[:80]
    return str(step.get("status") or "failed")


def compute_stage_metrics(
    steps: Sequence[Dict[str, Any]],
    events: Sequence[Dict[str, Any]] = (),
) -> Dict[str, Any]:
    """按业务阶段汇总有效推进耗时和失败原因。"""
    buckets: Dict[str, Dict[str, Any]] = {}

    def _bucket(stage_id: str) -> Dict[str, Any]:
        key = str(stage_id or "").strip() or "unknown"
        return buckets.setdefault(
            key,
            {
                "steps": 0,
                "progress_steps": 0,
                "failed_steps": 0,
                "progress_ms": 0.0,
                "failed_ms": 0.0,
                "failure_reasons": {},
            },
        )

    for step in steps:
        bucket = _bucket(str(step.get("stage_id") or ""))
        bucket["steps"] += 1
        status = str(step.get("status") or "")
        duration = max(0.0, float(step.get("duration_ms") or 0))
        if status in PROGRESS_STEP_STATUSES:
            bucket["progress_steps"] += 1
            bucket["progress_ms"] += duration
        elif status in {"failed", "unknown"}:
            bucket["failed_steps"] += 1
            bucket["failed_ms"] += duration
            reason = _step_failure_reason(step)
            reasons = bucket["failure_reasons"]
            reasons[reason] = int(reasons.get(reason) or 0) + 1

    for event in events:
        if str(event.get("event_type") or "") != "task_blocked":
            continue
        payload = _event_payload(event)
        stage_id = str(
            payload.get("stage_id")
            or payload.get("current_stage")
            or payload.get("step")
            or ""
        )
        reason = str(
            payload.get("blocker_code")
            or payload.get("reason")
            or payload.get("error_code")
            or ""
        ).strip()
        if not reason:
            continue
        bucket = _bucket(stage_id)
        reasons = bucket["failure_reasons"]
        reasons[reason] = int(reasons.get(reason) or 0) + 1

    for bucket in buckets.values():
        progress_n = int(bucket["progress_steps"] or 0)
        bucket["progress_ms"] = round(float(bucket["progress_ms"]), 2)
        bucket["failed_ms"] = round(float(bucket["failed_ms"]), 2)
        bucket["avg_progress_ms"] = (
            round(bucket["progress_ms"] / progress_n, 2) if progress_n else None
        )
    return buckets


def compute_stability_metrics(
    tasks: Sequence[Any],
    *,
    events: Sequence[Dict[str, Any]],
    steps: Sequence[Dict[str, Any]],
    approval_counts: Optional[Dict[Any, int]] = None,
) -> Dict[str, Any]:
    signals = classify_duplicate_signals(events, steps)
    by_type = compute_task_type_metrics(
        tasks,
        events=events,
        steps=steps,
        approval_counts=approval_counts,
    )
    by_stage = compute_stage_metrics(steps, events)
    tool_steps = len(list(steps)) or 1
    intercepts = int(signals["successful_intercept_count"])
    remote_writes = int(signals["remote_confirmed_duplicate_write_count"])
    requests = int(signals["duplicate_request_count"])
    wait_vals = []
    active_vals = []
    events_by_task: Dict[Any, List[Dict[str, Any]]] = {}
    for event in events:
        events_by_task.setdefault(event.get("task_id"), []).append(event)
    for task in tasks:
        task_events = events_by_task.get(task.id, [])
        wait_vals.append(wait_user_ms(task, task_events))
        active_vals.append(active_execution_ms(task, task_events))
    return {
        "duplicate_request_count": requests,
        "successful_intercept_count": intercepts,
        "remote_confirmed_duplicate_write_count": remote_writes,
        "duplicate_request_rate": round(requests / tool_steps, 4),
        "successful_intercept_rate": round(intercepts / tool_steps, 4),
        "remote_confirmed_duplicate_write_rate": round(remote_writes / tool_steps, 4),
        "duplicate_op_events": intercepts,
        "duplicate_op_rate": round(remote_writes / tool_steps, 4),
        "by_task_type": by_type,
        "by_stage": by_stage,
        "avg_wait_user_ms": (
            round(sum(wait_vals) / len(wait_vals), 2) if wait_vals else None
        ),
        "avg_active_execution_ms": (
            round(sum(active_vals) / len(active_vals), 2) if active_vals else None
        ),
        "sample_scope": "recent_or_injected_tasks",
        "production_distribution": False,
        "production_distribution_note": "仅汇总当前抽样或注入样本，未测量真实生产分布。",
    }
