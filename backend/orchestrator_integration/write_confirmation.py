"""
写库确认（按钮 HITL）

execute_skill_script 返回 needs_confirmation 时，主流发出与 HITL 同形的 interrupt SSE，
前端复用 ToolApprovalCard；用户点允许/拒绝后走 resume，不再要求打字「确认写入」。
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

WRITE_CONFIRM_PREFIX = "write_confirm_"
_PENDING_TTL_SECONDS = 1800

# 大体积 pending 暂存：工具返回给模型的文本只带 pending_ref，完整 commands 在此取回
_pending_ref_store: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_pending_ref_lock = threading.Lock()


def _cache_pending_key(ref: str) -> str:
    return f"write_pending_ref:{ref}"


def stash_pending_commands(pending: Dict[str, Any]) -> str:
    """缓存完整 pending，返回 pending_ref。

    进程内字典 + Django cache 双写，多 worker / 刷新后仍可取回。
    """
    ref = uuid.uuid4().hex
    payload = pending if isinstance(pending, dict) else {}
    with _pending_ref_lock:
        now = time.time()
        expired = [
            k for k, (ts, _) in _pending_ref_store.items() if now - ts > _PENDING_TTL_SECONDS
        ]
        for k in expired:
            del _pending_ref_store[k]
        _pending_ref_store[ref] = (now, payload)
    try:
        from django.core.cache import cache

        cache.set(_cache_pending_key(ref), payload, timeout=_PENDING_TTL_SECONDS)
    except Exception as exc:
        logger.debug("WriteConfirm: cache stash failed: %s", exc)
    return ref


def take_stashed_pending(ref: Optional[str]) -> Optional[Dict[str, Any]]:
    """按 pending_ref 取回完整 pending（不删除，允许 SSE/落库各读一次）。"""
    key = str(ref or "").strip()
    if not key:
        return None
    with _pending_ref_lock:
        now = time.time()
        entry = _pending_ref_store.get(key)
        if entry:
            ts, payload = entry
            if now - ts > _PENDING_TTL_SECONDS:
                _pending_ref_store.pop(key, None)
            else:
                return dict(payload) if isinstance(payload, dict) else None
    try:
        from django.core.cache import cache

        cached = cache.get(_cache_pending_key(key))
        if isinstance(cached, dict) and cached:
            # 回填进程内，减少跨请求抖动
            with _pending_ref_lock:
                _pending_ref_store[key] = (time.time(), cached)
            return dict(cached)
    except Exception as exc:
        logger.debug("WriteConfirm: cache take failed: %s", exc)
    return None


class WriteConfirmStore:
    """线程安全的待写入确认缓存（进程内）。"""

    def __init__(self, ttl_seconds: int = _PENDING_TTL_SECONDS):
        self._items: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._lock = threading.Lock()
        self._ttl = ttl_seconds

    def _purge_locked(self) -> None:
        now = time.time()
        expired = [k for k, (ts, _) in self._items.items() if now - ts > self._ttl]
        for k in expired:
            del self._items[k]

    def put(self, interrupt_id: str, payload: Dict[str, Any]) -> None:
        with self._lock:
            self._purge_locked()
            self._items[interrupt_id] = (time.time(), payload)

    def pop(self, interrupt_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            self._purge_locked()
            entry = self._items.pop(interrupt_id, None)
            return entry[1] if entry else None

    def get(self, interrupt_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            self._purge_locked()
            entry = self._items.get(interrupt_id)
            return entry[1] if entry else None


_store: Optional[WriteConfirmStore] = None
_store_lock = threading.Lock()


def get_write_confirm_store() -> WriteConfirmStore:
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = WriteConfirmStore()
    return _store


def is_write_confirm_interrupt(interrupt_id: Optional[str]) -> bool:
    return bool(interrupt_id) and str(interrupt_id).startswith(WRITE_CONFIRM_PREFIX)


def _coerce_needs_confirmation_dict(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """归一化为顶层含 pending 的 needs_confirmation（兼容 ToolResult 包装）。

    FR05.3 / D01：adapt 后形态为
    {status, data:{status,pending,...}, evidence:{pending}}，
    若仍取顶层 pending 会得到 {}，导致批准后无法恢复原动作。
    """
    if not isinstance(data, dict):
        return None
    if data.get("status") != "needs_confirmation":
        return None

    pending = data.get("pending")
    nested = data.get("data") if isinstance(data.get("data"), dict) else {}
    evidence = data.get("evidence") if isinstance(data.get("evidence"), dict) else {}

    if not isinstance(pending, dict) or not pending:
        for candidate in (
            nested.get("pending") if isinstance(nested, dict) else None,
            evidence.get("pending"),
        ):
            if isinstance(candidate, dict) and candidate:
                pending = candidate
                break
        else:
            pending = pending if isinstance(pending, dict) else {}

    # 模型侧精简载荷：用 pending_ref 取回完整 commands
    pending_ref = (
        data.get("pending_ref")
        or nested.get("pending_ref")
        or (pending.get("pending_ref") if isinstance(pending, dict) else None)
        or evidence.get("pending_ref")
    )
    if pending_ref:
        stashed = take_stashed_pending(str(pending_ref))
        if isinstance(stashed, dict) and stashed:
            pending = stashed

    mode = data.get("mode") or nested.get("mode") or "confirm"
    message = data.get("message") or nested.get("message") or data.get("summary") or ""
    executed_readonly = (
        data.get("executed_readonly")
        if isinstance(data.get("executed_readonly"), list)
        else nested.get("executed_readonly")
        if isinstance(nested.get("executed_readonly"), list)
        else []
    )
    return {
        "status": "needs_confirmation",
        "mode": mode,
        "message": message,
        "pending": pending if isinstance(pending, dict) else {},
        "executed_readonly": executed_readonly or [],
    }


def parse_needs_confirmation(content: Any) -> Optional[Dict[str, Any]]:
    """从工具输出解析 needs_confirmation；失败返回 None。"""
    if content is None:
        return None
    if isinstance(content, dict):
        return _coerce_needs_confirmation_dict(content)
    text = content if isinstance(content, str) else str(content)
    text = text.strip()
    if not text or "needs_confirmation" not in text:
        return None
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        # 偶发前后缀噪音：尝试截取首个 JSON 对象
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(text[start : end + 1])
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
    if not isinstance(data, dict):
        return None
    return _coerce_needs_confirmation_dict(data)


def _summarize_pending(pending: Optional[Dict[str, Any]]) -> str:
    if not isinstance(pending, dict):
        return "平台/数据库写入"
    commands = pending.get("commands")
    lines: List[str] = []
    if isinstance(commands, list) and commands:
        for item in commands[:8]:
            if not isinstance(item, dict):
                continue
            skill = item.get("skill_name") or "?"
            cmd = str(item.get("command") or "").strip()
            if len(cmd) > 120:
                cmd = cmd[:117] + "..."
            lines.append(f"{skill}: {cmd}" if cmd else str(skill))
        if len(commands) > 8:
            lines.append(f"…另有 {len(commands) - 8} 条")
        return "；".join(lines) if lines else f"{len(commands)} 条写入命令"
    skill = pending.get("skill_name") or ""
    cmd = str(pending.get("command") or "").strip()
    if cmd and len(cmd) > 160:
        cmd = cmd[:157] + "..."
    if skill and cmd:
        return f"{skill}: {cmd}"
    return cmd or skill or "平台/数据库写入"


def build_write_confirm_interrupt(
    *,
    session_id: str,
    thread_id: str,
    tool_name: str,
    confirmation: Dict[str, Any],
    task=None,
    step=None,
) -> Dict[str, Any]:
    """缓存 pending 并构造 interrupt SSE 载荷。"""
    interrupt_id = f"{WRITE_CONFIRM_PREFIX}{uuid.uuid4().hex}"
    pending = confirmation.get("pending") if isinstance(confirmation.get("pending"), dict) else {}
    summary = _summarize_pending(pending)
    mode = confirmation.get("mode") or "confirm"
    store_payload = {
        "session_id": session_id,
        "thread_id": thread_id,
        "tool_name": tool_name,
        "pending": pending,
        "mode": mode,
        "executed_readonly": confirmation.get("executed_readonly") or [],
        "raw_message": confirmation.get("message") or "",
    }
    get_write_confirm_store().put(interrupt_id, store_payload)
    # FR05.3：同步路径直接落库；已在 running event loop 时跳过（由调用方 sync_to_async 落库）
    try:
        import asyncio

        in_async = True
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            in_async = False
        if not in_async:
            _persist_approval_request(
                interrupt_id=interrupt_id,
                session_id=session_id,
                tool_name=tool_name or "execute_skill_script",
                pending=pending,
                summary=summary,
                mode=mode,
                task=task,
                step=step,
            )
    except Exception as exc:
        logger.warning("WriteConfirm: persist ApprovalRequest failed: %s", exc)
    logger.info(
        "WriteConfirm: stored interrupt_id=%s session_id=%s tool=%s summary=%s",
        interrupt_id,
        session_id,
        tool_name,
        summary[:200],
    )
    title = "确认写入（草稿）" if mode == "draft" else "确认写入"
    # RC07 / 交付物：前端须展示原动作（技能+命令），批准后只执行该快照
    cmds = normalize_pending_commands(pending if isinstance(pending, dict) else {})
    if cmds:
        original_action = "；".join(
            f"{c.get('skill_name')}: {c.get('command')}" for c in cmds
        )
    elif isinstance(pending, dict):
        original_action = str(
            pending.get("command") or pending.get("summary") or summary or ""
        )
    else:
        original_action = summary or ""
    # 说明「保存」具体是什么，避免用户以为在保存任务/用例结果
    skill_hint = ""
    if isinstance(pending, dict):
        skill_hint = str(pending.get("skill_name") or "")
        if not skill_hint and cmds:
            skill_hint = str((cmds[0] or {}).get("skill_name") or "")
    if mode == "draft":
        description = (
            f"草稿态（技能 {skill_hint or '未知'}）：确认后生成待落库变更"
            f"（仍不直接写库，除非后续正式确认）。具体命令：{summary}"
        )
    else:
        description = (
            f"将执行技能「{skill_hint or '未知'}」的平台/接口写入或调试命令"
            f"（不是保存聊天/任务卡进度）。具体：{summary}"
        )
    return {
        "type": "interrupt",
        "interrupt_id": interrupt_id,
        "kind": "write_confirmation",
        "action_requests": [
            {
                "name": title,
                "args": {
                    "tool": tool_name or "execute_skill_script",
                    "summary": summary,
                    "mode": mode,
                    "pending": pending,
                    "original_action": original_action[:2000],
                },
                "description": description[:800],
            }
        ],
        "session_id": session_id,
        "thread_id": thread_id,
    }


def _persist_approval_request(
    *,
    interrupt_id: str,
    session_id: str,
    tool_name: str,
    pending: Dict[str, Any],
    summary: str,
    mode: str,
    task=None,
    step=None,
) -> None:
    from datetime import timedelta

    from django.utils import timezone

    from orchestrator_integration.agent_runtime import fingerprint_payload
    from orchestrator_integration.models import ApprovalRequest
    from langgraph_integration.models import ChatSession
    from orchestrator_integration.runtime.execution_ownership import (
        bind_approval_step,
        resolve_open_task_for_session,
    )

    session = ChatSession.objects.filter(session_id=session_id).select_related("user", "project").first()
    if session is None or session.user_id is None:
        return
    bound_task = task
    if bound_task is None:
        # 同会话多项未完成时禁止按最近一条猜测
        bound_task = resolve_open_task_for_session(session)
    bound_step = step or bind_approval_step(bound_task, pending)
    ApprovalRequest.objects.update_or_create(
        interrupt_id=interrupt_id,
        defaults={
            "task": bound_task,
            "step": bound_step,
            "user_id": session.user_id,
            "project_id": session.project_id,
            "session_id": session_id,
            "action_name": tool_name,
            "action_args": {"pending": pending, "mode": mode},
            "param_fingerprint": fingerprint_payload(pending),
            "kind": "write_confirmation",
            "status": "pending",
            "expires_at": timezone.now() + timedelta(minutes=30),
            "summary": summary[:2000],
        },
    )


def consume_approval(
    interrupt_id: str,
    *,
    user_id: int,
    decision: str,
    expected_fingerprint: str = "",
    project_id: Optional[int] = None,
    session_id: str = "",
    expected_task_id: Optional[int] = None,
    expected_step_id: Optional[int] = None,
) -> Dict[str, Any]:
    """精确消费审批（FR05.4）：条件更新，防重复/过期/参数漂移/跨项目。"""
    from django.db import transaction
    from django.utils import timezone

    from orchestrator_integration.models import ApprovalRequest

    with transaction.atomic():
        row = (
            ApprovalRequest.objects.select_for_update()
            .filter(interrupt_id=interrupt_id)
            .first()
        )
        if row is None:
            # 兼容仅内存缓存的旧路径
            return {"ok": True, "mode": "memory_only", "decision": decision}
        if row.user_id != user_id:
            return {"ok": False, "error_code": "permission_denied"}
        if (
            project_id is not None
            and row.project_id is not None
            and int(row.project_id) != int(project_id)
        ):
            # 同会话确认卡：允许前端当前项目切换导致的 project_id 漂移，仍以审批记录为准
            same_session = bool(
                session_id and row.session_id and row.session_id == session_id
            )
            if not same_session:
                return {"ok": False, "error_code": "project_mismatch"}
        if session_id and row.session_id and row.session_id != session_id:
            return {"ok": False, "error_code": "session_mismatch"}
        if (
            expected_task_id is not None
            and row.task_id is not None
            and int(row.task_id) != int(expected_task_id)
        ):
            return {"ok": False, "error_code": "task_mismatch"}
        if (
            expected_step_id is not None
            and row.step_id is not None
            and int(row.step_id) != int(expected_step_id)
        ):
            return {"ok": False, "error_code": "step_mismatch"}
        if row.status in ("consumed", "rejected", "expired", "cancelled"):
            return {
                "ok": False,
                "error_code": f"approval_{row.status}",
                "status": row.status,
            }
        if row.expires_at and row.expires_at <= timezone.now():
            row.status = "expired"
            row.save(update_fields=["status", "updated_at"])
            return {"ok": False, "error_code": "approval_expired"}
        # R31：每次消费重新计算保存参数指纹，并与批准版本比较
        from orchestrator_integration.agent_runtime import fingerprint_payload

        if row.param_fingerprint and isinstance(row.action_args, dict):
            candidates = {
                fingerprint_payload(row.action_args),
            }
            if "pending" in row.action_args:
                candidates.add(fingerprint_payload(row.action_args.get("pending")))
            # 允许历史落库：指纹可能针对 pending 或整包 action_args
            if candidates and row.param_fingerprint not in candidates:
                return {"ok": False, "error_code": "param_fingerprint_mismatch"}

        fp = expected_fingerprint
        if not fp:
            mem = get_write_confirm_store().get(interrupt_id)
            if isinstance(mem, dict) and mem.get("pending") is not None:
                fp = fingerprint_payload(mem.get("pending"))
        if fp and row.param_fingerprint and fp != row.param_fingerprint:
            return {"ok": False, "error_code": "param_fingerprint_mismatch"}
        row.decision = decision
        args = dict(row.action_args or {})
        pending = args.get("pending") if isinstance(args.get("pending"), dict) else {}
        agreed = normalize_pending_commands(pending)
        args["agreed_actions"] = agreed
        args["approval_records_consent_only"] = True
        row.action_args = args
        if decision == "approve":
            row.status = "consumed"
            row.consumed_at = timezone.now()
        else:
            row.status = "rejected"
            row.consumed_at = timezone.now()
        row.save(
            update_fields=[
                "decision",
                "status",
                "consumed_at",
                "action_args",
                "updated_at",
            ]
        )
        # 阶段5：审批决策审计
        try:
            if row.task_id:
                from orchestrator_integration.production_observability import (
                    audit_approval_decision,
                )

                audit_approval_decision(
                    row.task,
                    decision=decision,
                    interrupt_id=interrupt_id,
                    actions=list(
                        (row.action_args or {}).get("actions")
                        or (row.action_args or {}).get("allow_actions")
                        or []
                    ),
                    actor=str(user_id),
                )
        except Exception:
            pass
        return {
            "ok": True,
            "status": row.status,
            "decision": decision,
            "action_args": row.action_args,
            "param_fingerprint": row.param_fingerprint,
            "task_id": row.task_id,
            "step_id": row.step_id,
        }


def normalize_pending_commands(pending: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把 pending 归一成 [{skill_name, command, session_id?}, ...]。"""
    if not isinstance(pending, dict):
        return []
    commands = pending.get("commands")
    out: List[Dict[str, Any]] = []
    if isinstance(commands, list) and commands:
        for item in commands:
            if not isinstance(item, dict):
                continue
            skill = str(item.get("skill_name") or "").strip()
            cmd = str(item.get("command") or "").strip()
            if not skill or not cmd:
                continue
            row = {"skill_name": skill, "command": cmd}
            if item.get("session_id"):
                row["session_id"] = str(item.get("session_id"))
            if item.get("step_id"):
                row["step_id"] = str(item.get("step_id"))
            out.append(row)
        return out
    skill = str(pending.get("skill_name") or "").strip()
    cmd = str(pending.get("command") or "").strip()
    if skill and cmd:
        row: Dict[str, Any] = {"skill_name": skill, "command": cmd}
        if pending.get("session_id"):
            row["session_id"] = str(pending.get("session_id"))
        if pending.get("step_id"):
            row["step_id"] = str(pending.get("step_id"))
        return [row]
    return []


def _default_execute_one(
    cmd: Dict[str, Any],
    *,
    user_id: int,
    project_id: int = 0,
    chat_session_id: str = "",
) -> str:
    from orchestrator_integration.action_receipt import _REMOTE_EXECUTE
    from orchestrator_integration.builtin_tools import get_builtin_tools

    if _REMOTE_EXECUTE is not None:
        raw = _REMOTE_EXECUTE(
            cmd,
            user_id=user_id,
            project_id=project_id,
            chat_session_id=chat_session_id,
        )
        return raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)

    tools = get_builtin_tools(
        user_id=int(user_id),
        project_id=int(project_id or 0),
        chat_session_id=chat_session_id or None,
        user_write_approved=True,
        allow_execute=True,
        include_meta_tools=False,
    )
    execute_tool = next(
        (t for t in tools if getattr(t, "name", "") == "execute_skill_script"),
        None,
    )
    if execute_tool is None:
        raise RuntimeError("execute_tool_missing")
    invoke = getattr(execute_tool, "invoke", None) or getattr(execute_tool, "run", None)
    if invoke is None:
        raise RuntimeError("execute_tool_not_callable")
    payload = {
        "skill_name": cmd.get("skill_name") or "",
        "command": cmd.get("command") or "",
        "user_confirmed": True,
    }
    if cmd.get("session_id"):
        payload["session_id"] = cmd.get("session_id")
    from orchestrator_integration.idempotency import idempotency_override

    with idempotency_override(str(cmd.get("idempotency_key") or "")):
        raw = invoke(payload)
    return raw if isinstance(raw, str) else str(raw)


def persist_dispatch_intent(task, item: Dict[str, Any]) -> bool:
    """调用远端前先落操作 ID、输入摘要和幂等键。写库失败则不得派发。"""
    if task is None:
        return True
    key = str(item.get("idempotency_key") or "")
    if not key:
        return False
    try:
        from django.db import transaction
        from orchestrator_integration.models import AgentTask

        with transaction.atomic():
            row = AgentTask.objects.select_for_update().filter(pk=task.pk).first()
            if row is None:
                return False
            facts = dict(row.facts or {})
            ledger = dict(facts.get("action_receipts") or {})
            ledger[key] = dict(item)
            facts["action_receipts"] = ledger
            row.facts = facts
            row.save(update_fields=["facts", "updated_at"])
        task.facts = facts
        return True
    except Exception:
        logger.exception("persist_dispatch_intent failed")
        return False


def execute_approved_pending(
    pending: Optional[Dict[str, Any]],
    *,
    user_id: int,
    project_id: int = 0,
    chat_session_id: str = "",
    task=None,
    executor=None,
) -> Dict[str, Any]:
    """FR05.4 / RC07：服务端按回执执行已批准动作，不依赖模型自批。

    远端调用发生在本地事务之外。已成功项保留；未知项先按幂等键查远端；
    失败项才重试；跳过项须有匹配的历史成功凭证。
    """
    from orchestrator_integration.action_receipt import (
        apply_skip_credential_rule,
        build_item_idempotency_key,
        classify_item_receipt,
        decide_batch_outcome,
        find_success_credential,
        receipts_from_prior_ledger,
        reconcile_unknown_item,
    )

    cmds = normalize_pending_commands(pending)
    if not cmds:
        return {
            "ok": False,
            "error_code": "empty_pending",
            "message": "审批记录中缺少可执行的 pending 命令",
            "results": [],
            "items": [],
        }

    prior = receipts_from_prior_ledger(task) if task is not None else {}
    items: List[Dict[str, Any]] = []
    results: List[Dict[str, Any]] = []
    run_one = executor or (
        lambda cmd: _default_execute_one(
            cmd,
            user_id=int(user_id),
            project_id=int(project_id or 0),
            chat_session_id=chat_session_id or "",
        )
    )

    for cmd in cmds:
        skill = str(cmd.get("skill_name") or "")
        command = str(cmd.get("command") or "")
        step_id = str(cmd.get("step_id") or "")
        key = build_item_idempotency_key(
            task, skill_name=skill, command=command, step_id=step_id
        )
        prev = prior.get(key) if isinstance(prior.get(key), dict) else None
        try:
            from orchestrator_integration.agent_runtime import fingerprint_payload
            from orchestrator_integration.tool_result import new_operation_id

            input_digest = fingerprint_payload(
                {"skill_name": skill, "command": command, "step_id": step_id}
            )
            operation_id = str((prev or {}).get("operation_id") or "") or new_operation_id()
        except Exception:
            input_digest = ""
            operation_id = str((prev or {}).get("operation_id") or "") or uuid.uuid4().hex[:16]
        cmd = {
            **cmd,
            "idempotency_key": key,
            "operation_id": operation_id,
            "input_digest": input_digest,
        }

        cred = find_success_credential(
            task, idempotency_key=key, skill_name=skill, command=command
        )
        if cred:
            item = {
                "status": "success",
                "operation_id": str(cred.get("operation_id") or ""),
                "remote_object_id": str(cred.get("remote_object_id") or ""),
                "receipt": str(cred.get("receipt") or ""),
                "summary": "已成功动作保留，未重复写入",
                "skill_name": skill,
                "command": command,
                "idempotency_key": key,
                "reconcile": {
                    "checked": True,
                    "matched": True,
                    "source": "kept_success",
                    "idempotency_key": key,
                },
                "credential_ok": True,
                "kept": True,
            }
            items.append(item)
            results.append({"commands": [cmd], "output": item["receipt"], "item": item})
            continue

        prior_dispatch = str((prev or {}).get("dispatch_state") or "")
        prior_status = str((prev or {}).get("status") or "")
        if prev and (
            prior_status == "unknown"
            or prior_dispatch in {"pending_dispatch", "dispatched"}
        ):
            looked = reconcile_unknown_item(
                task,
                {
                    **prev,
                    "skill_name": skill,
                    "command": command,
                    "idempotency_key": key,
                    "operation_id": operation_id,
                },
            )
            looked_status = str(looked.get("status") or "")
            recon = looked.get("reconcile") if isinstance(looked.get("reconcile"), dict) else {}
            source = str(recon.get("source") or "")
            if looked_status == "success" or (
                looked_status == "failed" and prior_status != "failed"
            ):
                items.append(looked)
                results.append(
                    {
                        "commands": [cmd],
                        "output": looked.get("receipt") or "",
                        "item": looked,
                    }
                )
                continue
            remote_miss = (
                looked_status != "success"
                and source in {"remote_miss", "remote"}
                and not recon.get("matched")
            )
            # 明确失败可在核对未命中后重试；发出前中断也可重试。
            # 已发出但无法证明未写入时保持未知，禁止再发。
            can_retry = remote_miss and (
                prior_status == "failed" or prior_dispatch == "pending_dispatch"
            )
            if not can_retry:
                looked["status"] = "unknown"
                looked["dispatch_state"] = prior_dispatch or "dispatched"
                items.append(looked)
                results.append(
                    {
                        "commands": [cmd],
                        "output": looked.get("receipt") or "",
                        "item": looked,
                    }
                )
                continue

        if prev and str(prev.get("status") or "") == "skipped":
            skipped = apply_skip_credential_rule(
                task,
                {
                    **prev,
                    "skill_name": skill,
                    "command": command,
                    "idempotency_key": key,
                },
            )
            if skipped.get("status") == "success":
                items.append(skipped)
                results.append(
                    {
                        "commands": [cmd],
                        "output": skipped.get("receipt") or "",
                        "item": skipped,
                    }
                )
                continue

        # 失败项或首次执行：先落意图，再在事务外调用远端
        intent = {
            "status": "unknown",
            "dispatch_state": "pending_dispatch",
            "operation_id": operation_id,
            "input_digest": input_digest,
            "idempotency_key": key,
            "skill_name": skill,
            "command": command,
            "summary": "已记录待派发写入，尚未收到回执",
        }
        if not persist_dispatch_intent(task, intent):
            blocked = {
                **intent,
                "status": "unknown",
                "dispatch_state": "not_dispatched",
                "summary": "派发前落库失败，未调用远端",
            }
            items.append(blocked)
            results.append({"commands": [cmd], "item": blocked, "error": "persist_before_dispatch_failed"})
            continue
        prior[key] = intent
        # 即将发出：先改成 dispatched。发出后中断只能核对，不能按未派发重发。
        dispatched_intent = {
            **intent,
            "dispatch_state": "dispatched",
            "summary": "写入已发出，等待回执",
        }
        if not persist_dispatch_intent(task, dispatched_intent):
            blocked = {
                **intent,
                "status": "unknown",
                "dispatch_state": "not_dispatched",
                "summary": "发出前状态落库失败，未调用远端",
            }
            items.append(blocked)
            results.append(
                {
                    "commands": [cmd],
                    "item": blocked,
                    "error": "persist_before_dispatch_failed",
                }
            )
            continue
        prior[key] = dispatched_intent
        error = ""
        text = ""
        try:
            text = run_one(cmd)
        except Exception as exc:
            logger.exception("execute_approved_pending item failed: %s", exc)
            error = str(exc)
        if parse_needs_confirmation(text) is not None:
            item = classify_item_receipt(
                text,
                skill_name=skill,
                command=command,
                idempotency_key=key,
            )
            item["status"] = "unknown"
            item["summary"] = "批准后仍返回待确认，结果未知"
        else:
            item = classify_item_receipt(
                text,
                error=error,
                skill_name=skill,
                command=command,
                idempotency_key=key,
            )
            # 已发出后进程中断且没有回执，按未知处理，恢复时先核对。
            if error and not text:
                item["status"] = "unknown"
                item["credential_ok"] = False
                item["summary"] = "调用中断，结果未知"
        item["skill_name"] = skill
        item["command"] = command
        item["idempotency_key"] = key
        item["operation_id"] = str(item.get("operation_id") or operation_id)
        item["input_digest"] = input_digest
        item["dispatch_state"] = "dispatched"
        persist_dispatch_intent(task, item)
        if item.get("status") == "unknown":
            item = reconcile_unknown_item(task, item)
        elif item.get("status") == "skipped":
            item = apply_skip_credential_rule(task, item)
        items.append(item)
        row = {"commands": [cmd], "item": item}
        if error:
            row["error"] = error
        else:
            row["output"] = text
        results.append(row)

    try:
        from orchestrator_integration.agent_runtime import fingerprint_payload

        fp = fingerprint_payload(pending if isinstance(pending, dict) else {})
    except Exception:
        fp = ""

    outcome = decide_batch_outcome(items)
    all_ok = bool(outcome.get("can_complete"))
    return {
        "ok": all_ok,
        "error_code": "" if all_ok else "approved_execute_incomplete",
        "message": (
            "已批准动作均有成功回执"
            if all_ok
            else "已批准动作未全部得到成功回执"
        ),
        "results": results,
        "items": items,
        "counts": outcome.get("counts") or {},
        "pending_fingerprint": fp,
        "claim_complete": all_ok,
    }


def run_approval_write_flow(
    pending: Optional[Dict[str, Any]],
    *,
    task,
    user_id: int,
    project_id: int = 0,
    chat_session_id: str = "",
    interrupt_id: str = "",
    lease_owner: str = "",
    source: str = "approval_resume",
    executor=None,
) -> Dict[str, Any]:
    """审批恢复：事务外执行远端动作，再统一落库。首次执行/自动续跑也走同一转换。"""
    from orchestrator_integration.action_receipt import apply_action_receipts

    claimed_generation = getattr(task, "lease_generation", None) if task is not None else None
    claimed_owner = lease_owner or (
        str(getattr(task, "lease_owner", "") or "") if task is not None else ""
    )
    executed = execute_approved_pending(
        pending,
        user_id=user_id,
        project_id=project_id,
        chat_session_id=chat_session_id,
        task=task,
        executor=executor,
    )
    items = list(executed.get("items") or [])
    if task is None:
        executed["transition"] = None
        return executed
    try:
        from orchestrator_integration.runtime.lease_service import (
            reopen_generation_for_resume,
        )

        reopen_generation_for_resume(task)
        task.refresh_from_db()
        claimed_generation = getattr(task, "lease_generation", claimed_generation)
    except Exception:
        pass
    transition = apply_action_receipts(
        task,
        items,
        source=source,
        finalize=True,
        persist_steps=True,
        lease_owner=claimed_owner,
        lease_generation=claimed_generation,
        interrupt_id=interrupt_id,
        release_lease_on_exit=True,
    )
    executed["transition"] = transition
    executed["ok"] = bool(transition.get("can_complete"))
    executed["claim_complete"] = bool(transition.get("can_complete"))
    return executed


def build_resume_user_message(
    decision: str,
    pending_payload: Optional[Dict[str, Any]],
    *,
    server_executed: Optional[Dict[str, Any]] = None,
) -> str:
    """构造 resume 时注入的用户消息。

    批准且服务端已执行时：只要求模型汇总，禁止再次发起写入。
    """
    pending = (pending_payload or {}).get("pending") if pending_payload else None
    summary = _summarize_pending(pending if isinstance(pending, dict) else None)
    if decision == "approve":
        if isinstance(server_executed, dict) and server_executed.get("ok"):
            outputs = []
            for item in server_executed.get("results") or []:
                if isinstance(item, dict) and item.get("output"):
                    outputs.append(str(item["output"]))
            joined = "\n\n".join(outputs) if outputs else "(无输出摘要)"
            return (
                "确认写入。界面按钮已同意；服务端已精确执行下列原动作一次，"
                "请用中文汇总交付结果与证据，禁止再次调用写入类 execute_skill_script：\n"
                f"{summary}\n\n执行结果：\n{joined}"
            )
        if isinstance(server_executed, dict) and server_executed.get("error_code"):
            return (
                "确认写入。界面已同意，但服务端执行已批准动作失败"
                f"（{server_executed.get('error_code')}）："
                f"{server_executed.get('message') or ''}。"
                "请报告该阻塞，不要重新编造写入命令，也不要要求用户再说继续。"
            )
        # 兼容旧路径：仍提示模型带 pending 执行（不应作为主路径）
        body = (
            "确认写入。界面按钮已同意本次写入；服务端已按原授权重挂 execute_skill_script。"
            "请立即以 user_confirmed=true 执行下列待写入命令，不要再询问确认；"
            "禁止要求用户「放行工具 / 重新授权路由 / 再说继续」：\n"
            f"{summary}"
        )
        if isinstance(pending, dict):
            try:
                body += "\n\npending_json=\n" + json.dumps(
                    pending, ensure_ascii=False, indent=2
                )
            except (TypeError, ValueError):
                pass
        return body
    return (
        "取消写入。界面按钮已拒绝本次写入，请确认已取消，不要执行任何写入命令。"
        f"原计划：{summary}"
    )
