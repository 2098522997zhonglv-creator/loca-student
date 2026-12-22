"""后台执行者：按检查点领取长任务，聊天连接关闭不影响执行。"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from types import SimpleNamespace
from typing import Any, Callable, Dict, Optional

from django.db import close_old_connections
from django.utils import timezone

from orchestrator_integration.long_task_runtime import (
    CLAIMED_CHECKPOINT_FACT,
    PENDING_TURN_FACT,
    TERMINAL_STATUSES,
    claimable_independent_tasks,
    is_independent_run,
    next_claim_checkpoint,
    persist_chat_sse,
    reclaim_independent_long_tasks,
    remaining_checkpoints,
)
from orchestrator_integration.runtime.lease_service import (
    heartbeat_lease,
    release_lease,
    try_claim_execution,
)

logger = logging.getLogger(__name__)

_RUNNER: Optional[Callable[..., Any]] = None
_DISPATCH_SYNC = False
_ACTIVE: set = set()
_ACTIVE_LOCK = threading.Lock()
_SCHEDULER_STARTED = False


def set_long_task_runner(runner: Optional[Callable[..., Any]]) -> None:
    global _RUNNER
    _RUNNER = runner


def set_dispatch_sync(enabled: bool) -> None:
    global _DISPATCH_SYNC
    _DISPATCH_SYNC = bool(enabled)


def _load_task(task_pk: int):
    from orchestrator_integration.models import AgentTask

    return AgentTask.objects.filter(pk=task_pk).first()


def _record_claim(task, owner: str) -> str:
    checkpoint = next_claim_checkpoint(task)
    facts = dict(task.facts or {})
    facts[CLAIMED_CHECKPOINT_FACT] = checkpoint
    facts["executor_owner"] = owner
    facts["claimed_at"] = timezone.now().isoformat()
    task.facts = facts
    task.current_stage = checkpoint or task.current_stage
    task.save(update_fields=["facts", "current_stage", "updated_at"])
    persist_chat_sse(
        task,
        {
            "type": "task_status",
            "task_id": task.public_task_id or str(task.pk),
            "status": "running",
            "payload": {
                "stage": checkpoint,
                "claimed_checkpoint": checkpoint,
                "remaining_checkpoints": remaining_checkpoints(task),
                "lease_owner": owner,
                "independent_run": True,
            },
        },
    )
    return checkpoint


def _default_runner(task, turn: Dict[str, Any], owner: str) -> None:
    """复用现有 Agent Loop，但由后台执行者持有租约。"""
    from projects.models import Project
    from orchestrator_integration.agent_loop_view import AgentLoopStreamAPIView

    turn = dict(turn or {})
    user = task.user
    project_id = turn.get("project_id") or getattr(task, "project_id", None)
    project = task.project or (
        Project.objects.filter(pk=project_id).first() if project_id else None
    )
    if user is None or project is None:
        raise RuntimeError("independent executor missing user or project")
    message = str(turn.get("message") or task.goal or "继续")
    remaining = remaining_checkpoints(task)
    progressed = bool((task.facts or {}).get("checkpoint_evidence"))
    if progressed and remaining:
        message = "继续"
    request = SimpleNamespace(user=user, META={}, GET={})
    view = AgentLoopStreamAPIView()

    async def drain() -> None:
        from asgiref.sync import sync_to_async

        # drain 跑在 asyncio 循环里。persist_chat_sse 会同步查事件数并写库，
        # 直接调用会在第一次模型调用前触发 SynchronousOnlyOperation。
        persist = sync_to_async(persist_chat_sse)
        async for chunk in view._create_stream_generator(
            request,
            message,
            str(turn.get("session_id") or getattr(task.session, "session_id", "")),
            str(project_id),
            project,
            turn.get("knowledge_base_id"),
            bool(turn.get("use_knowledge_base", True)),
            turn.get("prompt_id"),
            turn.get("uploaded_images_base64"),
            bool(turn.get("generate_playwright_script", False)),
            turn.get("test_case_id"),
            bool(turn.get("use_pytest", True)),
            turn.get("file_ids") or [],
            float(turn.get("similarity_threshold") or 0.3),
            int(turn.get("top_k") or 5),
            turn.get("config_overrides"),
            str(task.public_task_id or ""),
            executor_lease_owner=owner,
        ):
            from orchestrator_integration.long_task_runtime import parse_sse_payload

            payload = parse_sse_payload(chunk)
            if payload:
                await persist(task, payload)

    asyncio.run(drain())


def execute_claimed_task(task_pk: int, *, owner: str = "") -> Dict[str, Any]:
    close_old_connections()
    task = _load_task(task_pk)
    if task is None:
        with _ACTIVE_LOCK:
            _ACTIVE.discard(int(task_pk))
        return {"ok": False, "error": "task_missing"}
    if not is_independent_run(task):
        with _ACTIVE_LOCK:
            _ACTIVE.discard(int(task_pk))
        return {"ok": False, "error": "not_independent"}
    if str(task.status or "") in TERMINAL_STATUSES | {"cancelling"}:
        with _ACTIVE_LOCK:
            _ACTIVE.discard(int(task_pk))
        return {"ok": False, "error": "task_terminal", "status": task.status}

    owner = owner or f"executor-{uuid.uuid4().hex[:8]}"
    claim = try_claim_execution(
        task,
        owner,
        expected_version=int(getattr(task, "version", 0) or 0),
        expected_holder=str(getattr(task, "lease_owner", "") or ""),
    )
    if not claim.get("acquired"):
        with _ACTIVE_LOCK:
            _ACTIVE.discard(int(task_pk))
        return {"ok": False, "error": claim.get("error_code") or "lease_held", "claim": claim}

    task.refresh_from_db()
    checkpoint = _record_claim(task, owner)
    turn = dict((task.facts or {}).get(PENDING_TURN_FACT) or {})
    runner = _RUNNER or _default_runner
    stop_heartbeat = threading.Event()

    def _beat() -> None:
        while not stop_heartbeat.wait(20):
            close_old_connections()
            live = _load_task(task_pk)
            if live is None:
                return
            heartbeat_lease(live, owner)

    beat = threading.Thread(target=_beat, name=f"lt-beat-{task_pk}", daemon=True)
    beat.start()
    error = ""
    try:
        runner(task, turn, owner)
    except Exception as exc:
        error = str(exc)
        logger.warning("independent executor failed task=%s: %s", task_pk, exc, exc_info=True)
        persist_chat_sse(
            task,
            {
                "type": "error",
                "message": "后台执行中断，任务将按检查点重新领取。",
                "task_id": task.public_task_id or str(task.pk),
            },
        )
    finally:
        stop_heartbeat.set()
        close_old_connections()
        live = _load_task(task_pk)
        if live is not None:
            live.refresh_from_db()
            status_now = str(live.status or "")
            remaining = remaining_checkpoints(live)
            if remaining and status_now not in TERMINAL_STATUSES | {
                "awaiting_approval",
                "cancelling",
                "blocked",
                "paused",
            }:
                persist_chat_sse(
                    live,
                    {
                        "type": "task_status",
                        "status": status_now,
                        "payload": {
                            "remaining_checkpoints": remaining,
                            "claimed_checkpoint": checkpoint,
                        },
                    },
                )
            if status_now not in {"awaiting_approval", "paused"}:
                if str(live.lease_owner or "") == owner:
                    release_lease(live, owner)
            live.refresh_from_db()
            if str(live.status or "") not in {
                "queued",
                "pending",
                "running",
                "cancelling",
            }:
                persist_chat_sse(
                    live,
                    {
                        "type": "complete",
                        "status": live.status,
                        "task_status": live.status,
                        "task_id": live.public_task_id or str(live.pk),
                        "independent_run": True,
                    },
                )
        with _ACTIVE_LOCK:
            _ACTIVE.discard(int(task_pk))
    return {
        "ok": not error,
        "error": error,
        "owner": owner,
        "checkpoint": checkpoint,
        "task_id": getattr(task, "public_task_id", "") or str(task_pk),
    }


def dispatch_long_task(task_pk: int) -> None:
    pk = int(task_pk)
    with _ACTIVE_LOCK:
        if pk in _ACTIVE:
            return
        _ACTIVE.add(pk)
    if _DISPATCH_SYNC:
        execute_claimed_task(pk)
        return

    def _run() -> None:
        try:
            execute_claimed_task(pk)
        except Exception:
            logger.exception("dispatch_long_task crashed pk=%s", pk)
            with _ACTIVE_LOCK:
                _ACTIVE.discard(pk)

    worker = threading.Thread(target=_run, name=f"long-task-{pk}", daemon=True)
    worker.start()


def run_long_task_tick(*, limit: int = 10) -> Dict[str, Any]:
    """回收过期独立任务并领取排队任务。可被管理命令、Beat 或进程内调度调用。"""
    close_old_connections()
    reclaimed = reclaim_independent_long_tasks(limit=limit)
    claimed = []
    for task in claimable_independent_tasks(limit=limit):
        dispatch_long_task(task.pk)
        claimed.append(task.public_task_id or str(task.pk))
    stale = {}
    try:
        from orchestrator_integration.production_observability import reclaim_stale_tasks

        stale = reclaim_stale_tasks(older_than_seconds=900, emit_alerts=False)
    except Exception as exc:
        stale = {"error": str(exc)}
    return {
        "independent": reclaimed,
        "claimed": claimed,
        "stale": {
            "reclaimed": (stale or {}).get("reclaimed"),
            "hanging_before": (stale or {}).get("hanging_before"),
        },
    }


def start_inprocess_scheduler(*, interval_seconds: float = 15.0) -> bool:
    """默认 Django 单体启动时安排回收与领取。测试与 migrate 不启动。"""
    global _SCHEDULER_STARTED
    if _SCHEDULER_STARTED:
        return False
    _SCHEDULER_STARTED = True
    interval = max(5.0, float(interval_seconds or 15.0))

    def _loop() -> None:
        while True:
            try:
                run_long_task_tick()
            except Exception:
                logger.exception("long task scheduler tick failed")
            threading.Event().wait(interval)

    thread = threading.Thread(target=_loop, name="long-task-scheduler", daemon=True)
    thread.start()
    logger.info("long task in-process scheduler started interval=%s", interval)
    return True
