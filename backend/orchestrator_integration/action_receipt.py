"""动作回执与统一状态转换。

审批只记录同意了哪些动作。是否完成由逐项回执决定：
成功保留、未知先查远端、失败只补失败项、跳过须有匹配的历史成功凭证。
首次执行、自动续跑、审批恢复都走同一套本地事务写入。
远端动作在事务外执行，结果用幂等键核对。
"""
from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Callable, Dict, List, Optional

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

ITEM_STATUSES = ("success", "failed", "unknown", "blocked", "skipped")
COMPLETE_ITEM_STATUSES = frozenset({"success"})

# 测试可注入模拟远端；生产默认只查本地已落库凭证。
_REMOTE_LOOKUP: Optional[Callable[..., Optional[Dict[str, Any]]]] = None
_REMOTE_EXECUTE: Optional[Callable[..., Any]] = None


def set_remote_hooks(
    *,
    lookup: Optional[Callable[..., Optional[Dict[str, Any]]]] = None,
    execute: Optional[Callable[..., Any]] = None,
) -> None:
    global _REMOTE_LOOKUP, _REMOTE_EXECUTE
    _REMOTE_LOOKUP = lookup
    _REMOTE_EXECUTE = execute


def clear_remote_hooks() -> None:
    set_remote_hooks(lookup=None, execute=None)


def _norm_status(raw: Any) -> str:
    st = str(raw or "").strip().lower()
    if st in {"success", "succeeded", "ok", "completed"}:
        return "success"
    if st in {"failed", "error", "failure"}:
        return "failed"
    if st in {"unknown", "timeout", "timeout_unknown"}:
        return "unknown"
    if st in {"blocked", "denied", "action_denied"}:
        return "blocked"
    if st in {"skipped", "skip"}:
        return "skipped"
    if st in {"needs_confirmation"}:
        return "unknown"
    if st in {"cancelled", "canceled"}:
        return "failed"
    return ""


def _step_status_for(item_status: str) -> str:
    return {
        "success": "succeeded",
        "failed": "failed",
        "unknown": "unknown",
        "blocked": "failed",
        "skipped": "skipped",
    }.get(item_status, "unknown")


def extract_remote_object_id(payload: Any, text: str = "") -> str:
    blobs: List[Any] = [payload]
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict):
            blobs.append(data)
        nested = payload.get("structured_result")
        if isinstance(nested, dict):
            blobs.append(nested)
    keys = (
        "remote_object_id",
        "resource_id",
        "testcase_id",
        "case_id",
        "execution_id",
        "record_id",
        "id",
        "order_sn",
        "cart_id",
    )
    for blob in blobs:
        if not isinstance(blob, dict):
            continue
        for key in keys:
            val = blob.get(key)
            if val not in (None, "", "unknown", "null"):
                return str(val)
        for nest_key in ("testcase", "module", "record"):
            nest = blob.get(nest_key)
            if isinstance(nest, dict) and nest.get("id") not in (None, ""):
                return str(nest.get("id"))
    if text:
        try:
            from orchestrator_integration.tool_result import extract_typed_identifiers

            ids = extract_typed_identifiers(text)
            for key in (
                "testcase_id",
                "case_id",
                "execution_id",
                "record_id",
                "order_sn",
                "cart_id",
            ):
                if ids.get(key):
                    return str(ids[key])
        except Exception:
            pass
    return ""


def classify_item_receipt(
    raw: Any,
    *,
    error: str = "",
    skill_name: str = "",
    command: str = "",
    operation_id: str = "",
    idempotency_key: str = "",
) -> Dict[str, Any]:
    """把单项执行回执归到 success/failed/unknown/blocked/skipped。无法判定时记 unknown。"""
    text = ""
    payload: Dict[str, Any] = {}
    if isinstance(raw, dict):
        payload = dict(raw)
        text = json.dumps(raw, ensure_ascii=False)
        explicit = _norm_status(raw.get("status") or raw.get("execution_status"))
        if not explicit and raw.get("ok") is True:
            explicit = "success"
        if not explicit and raw.get("ok") is False:
            explicit = "failed"
    else:
        text = "" if raw is None else str(raw)
        try:
            parsed = json.loads(text) if text.strip().startswith("{") else None
            if isinstance(parsed, dict):
                payload = parsed
        except (TypeError, ValueError, json.JSONDecodeError):
            payload = {}
        explicit = _norm_status(payload.get("status") or payload.get("execution_status"))

    if error:
        status = "failed"
        summary = str(error)[:500]
        op_id = operation_id or ""
        remote_id = extract_remote_object_id(payload, text)
    elif explicit:
        status = explicit
        summary = str(
            payload.get("summary") or payload.get("message") or text or status
        )[:500]
        op_id = str(payload.get("operation_id") or operation_id or "")
        remote_id = extract_remote_object_id(payload, text)
    else:
        status = "unknown"
        summary = (text or "empty_receipt")[:500]
        op_id = operation_id or ""
        remote_id = extract_remote_object_id(payload, text)
        try:
            from orchestrator_integration.tool_result import classify_skill_output

            classified = classify_skill_output(
                text=text,
                skill_name=skill_name or "",
                command=command or "",
            )
            mapped = _norm_status(classified.status)
            # 空输出或无法识别时 classify 可能落到 succeeded，禁止默认成功
            if mapped and not (
                mapped == "success" and not (text or "").strip()
            ):
                if mapped == "success" and not _looks_like_success(text, payload):
                    status = "unknown"
                else:
                    status = mapped
            summary = str(classified.summary or summary)[:500]
            op_id = str(classified.operation_id or op_id)
            remote_id = (
                str(classified.resource_id or "")
                or extract_remote_object_id(classified.data, text)
                or remote_id
            )
            payload = classified.to_dict()
        except Exception as exc:
            logger.debug("classify_item_receipt fallback unknown: %s", exc)
            status = "unknown"

    if not op_id:
        try:
            from orchestrator_integration.tool_result import new_operation_id

            op_id = new_operation_id()
        except Exception:
            op_id = uuid.uuid4().hex[:16]

    reconcile = {
        "checked": False,
        "source": "",
        "matched": False,
        "idempotency_key": idempotency_key or "",
    }
    return {
        "status": status,
        "operation_id": op_id,
        "remote_object_id": remote_id,
        "receipt": text[:4000] if text else (error or ""),
        "summary": summary,
        "skill_name": skill_name or "",
        "command": command or "",
        "idempotency_key": idempotency_key or "",
        "reconcile": reconcile,
        "structured": payload if isinstance(payload, dict) else {},
        "credential_ok": status == "success",
    }


def _looks_like_success(text: str, payload: Dict[str, Any]) -> bool:
    if isinstance(payload, dict):
        if _norm_status(payload.get("status") or payload.get("execution_status")) == "success":
            return True
        if payload.get("success") is True or payload.get("ok") is True:
            return True
        msg = str(payload.get("message") or "")
        if "成功" in msg and "失败" not in msg:
            return True
        if extract_remote_object_id(payload, text):
            return True
    blob = (text or "").lower()
    if '"status": "succeeded"' in blob or '"status":"succeeded"' in blob:
        return True
    if "保存成功" in (text or "") or "写入成功" in (text or ""):
        return True
    return False


def item_from_structured(
    structured: Optional[Dict[str, Any]],
    *,
    skill_name: str = "",
    command: str = "",
    summary: str = "",
    idempotency_key: str = "",
) -> Dict[str, Any]:
    data = dict(structured or {})
    status = _norm_status(data.get("status")) or "unknown"
    op_id = str(data.get("operation_id") or "")
    key = str(
        idempotency_key
        or data.get("idempotency_key")
        or (data.get("evidence") or {}).get("idempotency_key")
        or ""
    )
    remote_id = str(
        data.get("remote_object_id")
        or data.get("resource_id")
        or extract_remote_object_id(data, summary)
        or ""
    )
    return {
        "status": status,
        "operation_id": op_id,
        "remote_object_id": remote_id,
        "receipt": summary or str(data.get("summary") or "")[:4000],
        "summary": (summary or str(data.get("summary") or status))[:500],
        "skill_name": skill_name or str(data.get("skill_name") or ""),
        "command": command or "",
        "idempotency_key": key,
        "reconcile": dict(data.get("reconcile") or {"checked": False}),
        "structured": data,
        "credential_ok": status == "success" and bool(op_id or remote_id or key),
        "step_id": str(data.get("step_id") or op_id or ""),
    }


def build_item_idempotency_key(
    task,
    *,
    skill_name: str = "",
    command: str = "",
    step_id: str = "",
) -> str:
    from orchestrator_integration.idempotency import build_idempotency_key

    task_id = ""
    if task is not None:
        task_id = str(
            getattr(task, "public_task_id", None) or getattr(task, "pk", "") or ""
        )
    return build_idempotency_key(
        task_id=task_id,
        skill_name=skill_name or "",
        command=command or "",
        resource_key=step_id or "",
    )


def _ledger(task) -> Dict[str, Any]:
    facts = dict(getattr(task, "facts", None) or {})
    ledger = facts.get("action_receipts")
    return dict(ledger) if isinstance(ledger, dict) else {}


def find_success_credential(
    task,
    *,
    idempotency_key: str = "",
    operation_id: str = "",
    remote_object_id: str = "",
    skill_name: str = "",
    command: str = "",
) -> Optional[Dict[str, Any]]:
    """匹配的历史成功凭证：同幂等键 / 操作 ID / 远端对象 ID，且状态为成功。"""
    if task is None:
        return None
    key = idempotency_key or ""
    if not key and (skill_name or command):
        key = build_item_idempotency_key(
            task, skill_name=skill_name, command=command
        )
    ledger = _ledger(task)
    for item in ledger.values():
        if not isinstance(item, dict):
            continue
        if _norm_status(item.get("status")) != "success":
            continue
        if key and str(item.get("idempotency_key") or "") == key:
            return dict(item)
        if operation_id and str(item.get("operation_id") or "") == str(operation_id):
            return dict(item)
        if remote_object_id and str(item.get("remote_object_id") or "") == str(
            remote_object_id
        ):
            return dict(item)
    try:
        from orchestrator_integration.models import AgentStep

        qs = AgentStep.objects.filter(task=task, status="succeeded")
        for step in qs:
            ev = step.evidence if isinstance(step.evidence, dict) else {}
            st = (
                step.structured_result
                if isinstance(step.structured_result, dict)
                else {}
            )
            step_key = str(
                ev.get("idempotency_key") or st.get("idempotency_key") or ""
            )
            if key and step_key == key:
                return {
                    "status": "success",
                    "operation_id": step.operation_id or "",
                    "remote_object_id": str(
                        st.get("remote_object_id")
                        or st.get("resource_id")
                        or ev.get("remote_object_id")
                        or ""
                    ),
                    "idempotency_key": step_key,
                    "receipt": step.tool_output_summary or "",
                    "credential_ok": True,
                }
            if operation_id and str(step.operation_id or "") == str(operation_id):
                return {
                    "status": "success",
                    "operation_id": step.operation_id or "",
                    "remote_object_id": str(st.get("resource_id") or ""),
                    "idempotency_key": step_key,
                    "receipt": step.tool_output_summary or "",
                    "credential_ok": True,
                }
    except Exception as exc:
        logger.debug("find_success_credential skipped: %s", exc)
    return None


def lookup_remote_record(
    task,
    *,
    idempotency_key: str = "",
    skill_name: str = "",
    command: str = "",
    operation_id: str = "",
    remote_object_id: str = "",
) -> Dict[str, Any]:
    """按远端单号或幂等键查远端（可注入）或本地已确认凭证。"""
    local = find_success_credential(
        task,
        idempotency_key=idempotency_key,
        operation_id=operation_id,
        remote_object_id=remote_object_id,
        skill_name=skill_name,
        command=command,
    )
    if local:
        return {
            "found": True,
            "status": "success",
            "source": "local_credential",
            "record": local,
        }
    lookup = _REMOTE_LOOKUP
    if lookup is None:
        return {"found": False, "status": "unknown", "source": "no_remote_lookup"}
    try:
        hit = lookup(
            task=task,
            idempotency_key=idempotency_key,
            skill_name=skill_name,
            command=command,
            operation_id=operation_id,
            remote_object_id=remote_object_id,
        )
    except Exception as exc:
        logger.warning("remote lookup failed: %s", exc)
        return {
            "found": False,
            "status": "unknown",
            "source": "lookup_error",
            "error": str(exc),
        }
    if not hit:
        return {"found": False, "status": "unknown", "source": "remote_miss"}
    if isinstance(hit, dict):
        status = _norm_status(hit.get("status")) or "success"
        return {
            "found": True,
            "status": status,
            "source": "remote",
            "record": hit,
        }
    return {"found": False, "status": "unknown", "source": "remote_miss"}


def reconcile_unknown_item(task, item: Dict[str, Any]) -> Dict[str, Any]:
    """未知项先查远端；查到成功则改记成功，查不到保持未知。"""
    out = dict(item)
    key = str(out.get("idempotency_key") or "")
    looked = lookup_remote_record(
        task,
        idempotency_key=key,
        skill_name=str(out.get("skill_name") or ""),
        command=str(out.get("command") or ""),
        operation_id=str(out.get("operation_id") or ""),
        remote_object_id=str(out.get("remote_object_id") or ""),
    )
    recon = dict(out.get("reconcile") or {})
    recon["checked"] = True
    recon["source"] = looked.get("source") or ""
    recon["idempotency_key"] = key
    if looked.get("found") and _norm_status(looked.get("status")) == "success":
        rec = looked.get("record") if isinstance(looked.get("record"), dict) else {}
        out["status"] = "success"
        out["credential_ok"] = True
        out["operation_id"] = str(
            rec.get("operation_id") or out.get("operation_id") or ""
        )
        out["remote_object_id"] = str(
            rec.get("remote_object_id")
            or rec.get("id")
            or out.get("remote_object_id")
            or ""
        )
        if rec.get("receipt"):
            out["receipt"] = str(rec.get("receipt"))[:4000]
        recon["matched"] = True
        out["reconcile"] = recon
        out["summary"] = "未知结果已按幂等键核对为成功"
        return out
    if looked.get("found") and _norm_status(looked.get("status")) == "failed":
        out["status"] = "failed"
        recon["matched"] = True
        out["reconcile"] = recon
        return out
    recon["matched"] = False
    out["status"] = "unknown"
    out["credential_ok"] = False
    out["reconcile"] = recon
    return out


def apply_skip_credential_rule(task, item: Dict[str, Any]) -> Dict[str, Any]:
    """跳过项只有匹配的历史成功凭证才可复用为成功。"""
    out = dict(item)
    if _norm_status(out.get("status")) != "skipped":
        return out
    cred = find_success_credential(
        task,
        idempotency_key=str(out.get("idempotency_key") or ""),
        operation_id=str(out.get("operation_id") or ""),
        remote_object_id=str(out.get("remote_object_id") or ""),
        skill_name=str(out.get("skill_name") or ""),
        command=str(out.get("command") or ""),
    )
    recon = dict(out.get("reconcile") or {})
    recon["checked"] = True
    recon["source"] = "skip_credential"
    if cred:
        out["status"] = "success"
        out["credential_ok"] = True
        out["reused_skip"] = True
        out["operation_id"] = str(
            cred.get("operation_id") or out.get("operation_id") or ""
        )
        out["remote_object_id"] = str(
            cred.get("remote_object_id") or out.get("remote_object_id") or ""
        )
        recon["matched"] = True
        out["summary"] = "跳过项复用已匹配的历史成功凭证"
    else:
        out["credential_ok"] = False
        recon["matched"] = False
        out["summary"] = out.get("summary") or "跳过项缺少匹配的历史成功凭证"
    out["reconcile"] = recon
    return out


def decide_batch_outcome(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """失败、未知、阻塞、无凭证跳过都不能宣称完成。"""
    counts = {k: 0 for k in ITEM_STATUSES}
    blocking: List[str] = []
    for item in items:
        st = _norm_status(item.get("status")) or "unknown"
        if st == "skipped" and item.get("credential_ok"):
            st = "success"
        if st not in counts:
            st = "unknown"
        counts[st] += 1
        if st != "success":
            blocking.append(st)
    can_complete = bool(items) and not blocking and counts["success"] == len(items)
    if can_complete:
        task_status = "completed"
        sse_status = "finished"
        event_type = "task_completed"
        report = _build_report(items, can_complete=True)
    elif counts["unknown"] or counts["blocked"] or counts["skipped"]:
        task_status = "blocked"
        sse_status = "blocked"
        event_type = "task_blocked"
        report = _build_report(items, can_complete=False)
    elif counts["failed"]:
        task_status = "failed"
        sse_status = "failed"
        event_type = "task_failed"
        report = _build_report(items, can_complete=False)
    else:
        task_status = "blocked"
        sse_status = "blocked"
        event_type = "task_blocked"
        report = _build_report(items, can_complete=False)
    return {
        "can_complete": can_complete,
        "task_status": task_status,
        "sse_status": sse_status,
        "event_type": event_type,
        "counts": counts,
        "report": report,
        "claim_complete": can_complete,
    }


def _build_report(items: List[Dict[str, Any]], *, can_complete: bool) -> str:
    lines = []
    if can_complete:
        lines.append("已确认写入，全部动作均有成功回执。")
    else:
        lines.append("写入未完成：存在失败、未知、阻塞或无凭证跳过项，不能宣称完成。")
    for idx, item in enumerate(items, start=1):
        st = _norm_status(item.get("status")) or "unknown"
        lines.append(
            f"{idx}. {st} op={item.get('operation_id') or '-'} "
            f"remote={item.get('remote_object_id') or '-'} "
            f"key={str(item.get('idempotency_key') or '')[:12]} "
            f"{(item.get('summary') or '')[:120]}"
        )
    return "\n".join(lines)


def _next_step_number(task) -> int:
    from orchestrator_integration.models import AgentStep

    last = (
        AgentStep.objects.filter(task=task)
        .order_by("-step_number")
        .values_list("step_number", flat=True)
        .first()
    )
    current = int(getattr(task, "current_step", 0) or 0)
    return max(int(last or 0), current) + 1


def _plan_requires_readback(task, facts: Optional[Dict[str, Any]] = None) -> bool:
    blob_parts = []
    plan = getattr(task, "task_plan", None)
    if not isinstance(plan, dict):
        plan = (facts or {}).get("task_plan") if isinstance(facts, dict) else {}
    if isinstance(plan, dict):
        blob_parts.append(json.dumps(plan, ensure_ascii=False))
    goal = str(getattr(task, "goal", "") or "")
    blob_parts.append(goal)
    blob = "\n".join(blob_parts)
    return "回读" in blob


def _readback_done(task, facts: Dict[str, Any], items: List[Dict[str, Any]]) -> bool:
    if facts.get("write_readback_ok"):
        return True
    readback = facts.get("write_readback") if isinstance(facts.get("write_readback"), dict) else {}
    if readback.get("ok"):
        return True
    remote_ids = {
        str(item.get("remote_object_id") or "")
        for item in items
        if str(item.get("remote_object_id") or "")
    }
    if not remote_ids:
        return False
    try:
        from orchestrator_integration.models import AgentStep

        for step in AgentStep.objects.filter(task=task, status="succeeded"):
            args = step.tool_input if isinstance(getattr(step, "tool_input", None), dict) else {}
            cmd = str(args.get("command") or "")
            ev = step.evidence if isinstance(step.evidence, dict) else {}
            if "get_testcase" not in cmd and "get_testcase_detail" not in cmd:
                if str(ev.get("op_kind") or "") not in {"detail_case", "readback"}:
                    continue
            oid = str(
                ev.get("object_id")
                or ev.get("remote_object_id")
                or (step.structured_result or {}).get("case_id")
                or ""
            )
            if oid and oid in remote_ids:
                return True
            if any(rid in cmd for rid in remote_ids):
                return True
    except Exception:
        return False
    return False


def _readback_pending(task, facts: Dict[str, Any], items: List[Dict[str, Any]]) -> bool:
    return _plan_requires_readback(task, facts) and not _readback_done(task, facts, items)


def apply_action_receipts(
    task,
    items: List[Dict[str, Any]],
    *,
    source: str = "first_execute",
    finalize: bool = False,
    persist_steps: bool = True,
    lease_owner: str = "",
    lease_generation: Optional[int] = None,
    interrupt_id: str = "",
    release_lease_on_exit: bool = False,
    emit_events: bool = True,
) -> Dict[str, Any]:
    """统一状态转换：同一本地事务写入任务状态、步骤、事件和交付版本。

    调用方必须在本方法返回（事务已提交）之后再推送 SSE。
    远端写入不得放进本方法。
    """
    from orchestrator_integration.agent_runtime import (
        create_task_event,
        task_snapshot,
    )
    from orchestrator_integration.models import AgentStep, AgentTask

    if task is None:
        return {"ok": False, "error_code": "task_missing"}

    normalized: List[Dict[str, Any]] = []
    for raw in items or []:
        item = dict(raw or {})
        item["status"] = _norm_status(item.get("status")) or "unknown"
        if item["status"] == "unknown":
            item = reconcile_unknown_item(task, item)
        elif item["status"] == "skipped":
            item = apply_skip_credential_rule(task, item)
        elif item["status"] == "success":
            item["credential_ok"] = True
        else:
            item["credential_ok"] = False
        normalized.append(item)

    outcome = decide_batch_outcome(normalized)
    events_out: List[Dict[str, Any]] = []

    with transaction.atomic():
        row = AgentTask.objects.select_for_update().filter(pk=task.pk).first()
        if row is None:
            return {"ok": False, "error_code": "task_missing"}
        if str(row.status or "") in {"cancelled", "cancelling"}:
            facts = dict(row.facts or {})
            late = list(facts.get("late_receipts") or [])
            late.append(
                {
                    "status": row.status,
                    "source": source,
                    "lease_owner": lease_owner or "",
                    "lease_generation": lease_generation,
                    "at": timezone.now().isoformat(),
                    "finalize": bool(finalize),
                }
            )
            facts["late_receipts"] = late[-40:]
            AgentTask.objects.filter(pk=row.pk).update(
                facts=facts, updated_at=timezone.now()
            )
            return {
                "ok": False,
                "error_code": "task_cancelling"
                if row.status == "cancelling"
                else "already_terminal",
                "status": row.status,
                "audited": True,
            }
        held = str(row.lease_owner or "")
        if lease_owner and held and held != str(lease_owner):
            return {
                "ok": False,
                "error_code": "stale_executor",
                "status": row.status,
                "lease_owner": held,
            }
        current_generation = int(getattr(row, "lease_generation", 0) or 0)
        if lease_generation is not None and int(lease_generation) != current_generation:
            return {
                "ok": False,
                "error_code": "stale_generation",
                "status": row.status,
                "lease_owner": held,
                "lease_generation": current_generation,
            }

        facts = dict(row.facts or {})
        ledger = dict(facts.get("action_receipts") or {})
        if str(row.status or "") in {"blocked", "failed"}:
            late = list(facts.get("late_receipts") or [])
            late.append(
                {
                    "status": row.status,
                    "source": source,
                    "lease_owner": lease_owner or "",
                    "lease_generation": lease_generation,
                    "incoming_can_complete": bool(outcome.get("can_complete")),
                    "at": timezone.now().isoformat(),
                    "finalize": bool(finalize),
                }
            )
            facts["late_receipts"] = late[-40:]
            AgentTask.objects.filter(pk=row.pk).update(
                facts=facts, updated_at=timezone.now()
            )
            return {
                "ok": False,
                "error_code": "already_terminal",
                "status": row.status,
                "idempotent": False,
                "audited": True,
                "report": str(
                    ((facts.get("terminal_delivery") or {}) if isinstance(facts.get("terminal_delivery"), dict) else {}).get("final_response")
                    or row.final_response
                    or ""
                ),
            }
        if str(row.status or "") == "completed":
            conflict = False
            for item in normalized:
                key = str(item.get("idempotency_key") or "")
                prev = ledger.get(key) if key else None
                if isinstance(prev, dict) and _norm_status(prev.get("status")) not in {
                    "",
                    item["status"],
                }:
                    conflict = True
                    break
            same_terminal = (not conflict) and bool(outcome.get("can_complete"))
            audit = list(facts.get("receipt_terminal_conflicts") or [])
            if not same_terminal:
                audit.append(
                    {
                        "status": row.status,
                        "incoming_can_complete": bool(outcome.get("can_complete")),
                        "lease_owner": lease_owner or "",
                        "lease_generation": lease_generation,
                        "at": timezone.now().isoformat(),
                    }
                )
                facts["receipt_terminal_conflicts"] = audit[-20:]
                AgentTask.objects.filter(pk=row.pk).update(
                    facts=facts, updated_at=timezone.now()
                )
                return {
                    "ok": False,
                    "error_code": "already_terminal",
                    "status": row.status,
                    "idempotent": False,
                }
            return {
                "ok": True,
                "error_code": "",
                "status": row.status,
                "idempotent": True,
                "task_status": row.status,
                "can_complete": row.status == "completed",
                "report": row.final_response or "",
                "events": [],
            }

        persisted_steps: List[Dict[str, Any]] = []

        if persist_steps:
            for item in normalized:
                key = str(item.get("idempotency_key") or "")
                existing = None
                op_id = str(item.get("operation_id") or "")
                step_hint = str(item.get("step_id") or "")
                for step in AgentStep.objects.filter(task=row).order_by(
                    "step_number"
                ):
                    ev = step.evidence if isinstance(step.evidence, dict) else {}
                    st = (
                        step.structured_result
                        if isinstance(step.structured_result, dict)
                        else {}
                    )
                    step_key = str(
                        ev.get("idempotency_key")
                        or st.get("idempotency_key")
                        or ""
                    )
                    if key and step_key == key:
                        existing = step
                        break
                    if op_id and str(step.operation_id or "") == op_id:
                        existing = step
                        break
                    if step_hint and str(step.step_id or "") == step_hint:
                        existing = step
                        break
                step_status = _step_status_for(
                    "success"
                    if item.get("status") == "success"
                    or (
                        item.get("status") == "skipped" and item.get("credential_ok")
                    )
                    else item.get("status")
                )
                structured = dict(item.get("structured") or {})
                structured.update(
                    {
                        "status": step_status,
                        "item_status": item.get("status"),
                        "operation_id": item.get("operation_id") or "",
                        "remote_object_id": item.get("remote_object_id") or "",
                        "idempotency_key": key,
                        "receipt": item.get("receipt") or "",
                        "reconcile": item.get("reconcile") or {},
                        "source": source,
                    }
                )
                evidence = {
                    "operation_id": item.get("operation_id") or "",
                    "remote_object_id": item.get("remote_object_id") or "",
                    "idempotency_key": key,
                    "receipt": item.get("receipt") or "",
                    "reconcile": item.get("reconcile") or {},
                    "item_status": item.get("status"),
                    "source": source,
                }
                if existing is not None:
                    # 已成功的动作保留，不覆盖为更差状态
                    if existing.status == "succeeded" and step_status != "succeeded":
                        persisted_steps.append(
                            {
                                "step_id": existing.step_id,
                                "status": existing.status,
                                "kept": True,
                            }
                        )
                    else:
                        existing.status = step_status
                        existing.operation_id = (
                            existing.operation_id
                            or item.get("operation_id")
                            or ""
                        )
                        existing.tool_output_summary = str(
                            item.get("summary") or item.get("receipt") or ""
                        )[:2000]
                        structured["operation_id"] = existing.operation_id
                        if item.get("remote_object_id"):
                            structured["remote_object_id"] = item.get(
                                "remote_object_id"
                            )
                        existing.structured_result = structured
                        prior_ev = (
                            existing.evidence
                            if isinstance(existing.evidence, dict)
                            else {}
                        )
                        evidence["operation_id"] = existing.operation_id
                        evidence["tool_call_id"] = (
                            prior_ev.get("tool_call_id") or existing.step_id
                        )
                        existing.evidence = {**prior_ev, **evidence}
                        existing.attempt_count = int(existing.attempt_count or 0) + 1
                        existing.save(
                            update_fields=[
                                "status",
                                "operation_id",
                                "tool_output_summary",
                                "structured_result",
                                "evidence",
                                "attempt_count",
                            ]
                        )
                        persisted_steps.append(
                            {
                                "step_id": existing.step_id,
                                "status": existing.status,
                                "updated": True,
                            }
                        )
                    step_id = existing.step_id
                else:
                    step_number = _next_step_number(row)
                    step_id = str(
                        item.get("step_id")
                        or item.get("operation_id")
                        or f"receipt-{step_number}"
                    )[:64]
                    AgentStep.objects.create(
                        task=row,
                        step_number=step_number,
                        step_id=step_id,
                        stage_id=row.current_stage or "",
                        status=step_status,
                        tool_name=str(item.get("skill_name") or "execute_skill_script"),
                        tool_input={
                            "skill_name": item.get("skill_name") or "",
                            "command": item.get("command") or "",
                        },
                        tool_output_summary=str(
                            item.get("summary") or item.get("receipt") or ""
                        )[:2000],
                        operation_id=str(item.get("operation_id") or "")[:64],
                        structured_result=structured,
                        evidence=evidence,
                        attempt_count=1,
                    )
                    row.current_step = step_number
                    persisted_steps.append(
                        {"step_id": step_id, "status": step_status, "created": True}
                    )
                if key:
                    ledger[key] = {
                        "status": item.get("status"),
                        "operation_id": item.get("operation_id") or "",
                        "remote_object_id": item.get("remote_object_id") or "",
                        "receipt": item.get("receipt") or "",
                        "reconcile": item.get("reconcile") or {},
                        "idempotency_key": key,
                        "skill_name": item.get("skill_name") or "",
                        "command": item.get("command") or "",
                        "credential_ok": bool(item.get("credential_ok")),
                        "summary": item.get("summary") or "",
                        "dispatch_state": item.get("dispatch_state") or "",
                        "input_digest": item.get("input_digest") or "",
                    }
                item["step_id"] = step_id
        else:
            for item in normalized:
                key = str(item.get("idempotency_key") or "")
                if not key:
                    continue
                prev = ledger.get(key) if isinstance(ledger.get(key), dict) else {}
                if _norm_status(prev.get("status")) == "success" and item.get(
                    "status"
                ) != "success":
                    continue
                ledger[key] = {
                    "status": item.get("status"),
                    "operation_id": item.get("operation_id") or "",
                    "remote_object_id": item.get("remote_object_id") or "",
                    "receipt": item.get("receipt") or "",
                    "reconcile": item.get("reconcile") or {},
                    "idempotency_key": key,
                    "skill_name": item.get("skill_name") or "",
                    "command": item.get("command") or "",
                    "credential_ok": bool(item.get("credential_ok")),
                    "summary": item.get("summary") or "",
                    "dispatch_state": item.get("dispatch_state")
                    or prev.get("dispatch_state")
                    or "",
                    "input_digest": item.get("input_digest")
                    or prev.get("input_digest")
                    or "",
                }

        delivery_version = int(facts.get("delivery_version") or 0) + 1
        report = outcome["report"]
        facts["action_receipts"] = ledger
        facts["delivery_version"] = delivery_version
        facts["last_final_report"] = report
        facts["last_receipt_source"] = source
        facts["last_receipt_outcome"] = {
            "can_complete": outcome["can_complete"],
            "counts": outcome["counts"],
            "source": source,
            "interrupt_id": interrupt_id or "",
        }
        if interrupt_id:
            facts["last_approval_interrupt_id"] = interrupt_id

        next_status = row.status
        acceptance = dict(row.acceptance or {})
        completed_at = row.completed_at
        error_message = row.error_message or ""
        final_response = row.final_response or ""

        if finalize:
            if outcome["can_complete"] and not _readback_pending(row, facts, normalized):
                next_status = "completed"
                acceptance = {
                    "ok": True,
                    "root_cause": "",
                    "final_report": report,
                    "delivery_version": delivery_version,
                    "receipt_counts": outcome["counts"],
                }
                final_response = report
                completed_at = timezone.now()
                error_message = ""
            elif outcome["can_complete"]:
                next_status = "running"
                acceptance = {
                    "ok": False,
                    "root_cause": "readback_required",
                    "unique_blocker_code": "readback_required",
                    "final_report": report,
                    "delivery_version": delivery_version,
                    "receipt_counts": outcome["counts"],
                    "reasons": ["写入已成功，计划要求的回读尚未完成"],
                }
                final_response = report
                error_message = ""
                facts["unique_blocker"] = {
                    "blocker_code": "readback_required",
                    "role": "root_cause",
                    "reasons": ["写入已成功，计划要求的回读尚未完成"],
                }
            else:
                next_status = outcome["task_status"]
                acceptance = {
                    "ok": False,
                    "root_cause": _root_cause_for(outcome),
                    "unique_blocker_code": _root_cause_for(outcome),
                    "final_report": report,
                    "delivery_version": delivery_version,
                    "receipt_counts": outcome["counts"],
                    "reasons": [report.split("\n", 1)[0]],
                }
                final_response = report
                error_message = report[:2000]
                facts["unique_blocker"] = {
                    "blocker_code": _root_cause_for(outcome),
                    "role": "root_cause",
                    "reasons": [report.split("\n", 1)[0]],
                }
        else:
            # 非收口路径只同步交付版本与报告，不额外改任务终态
            acceptance = dict(row.acceptance or {})
            if report and not acceptance.get("final_report"):
                acceptance["delivery_version"] = delivery_version

        update_fields = {
            "facts": facts,
            "acceptance": acceptance,
            "final_response": final_response,
            "error_message": error_message,
            "status": next_status,
            "current_step": row.current_step,
            "completed_at": completed_at,
            "version": int(row.version or 0) + 1,
            "updated_at": timezone.now(),
        }
        if finalize or release_lease_on_exit:
            if not lease_owner or str(row.lease_owner or "") in {"", lease_owner}:
                update_fields["lease_owner"] = ""
                update_fields["lease_expires_at"] = None

        cas_qs = AgentTask.objects.filter(pk=row.pk, version=int(row.version or 0))
        if lease_owner:
            cas_qs = cas_qs.filter(lease_owner__in=["", str(lease_owner)])
        if lease_generation is not None:
            cas_qs = cas_qs.filter(lease_generation=int(lease_generation))
        updated = cas_qs.update(**update_fields)
        if not updated:
            transaction.set_rollback(True)
            return {
                "ok": False,
                "error_code": "version_conflict",
                "status": row.status,
            }

        def _append(event_type: str, status: str, payload: Dict[str, Any], step_id: str = ""):
            ev = create_task_event(
                row,
                event_type,
                status=status or "",
                step_id=step_id or "",
                payload=payload or {},
            )
            events_out.append(
                {
                    "event_id": ev.event_id,
                    "sequence": ev.sequence,
                    "event_type": event_type,
                    "status": status,
                    "step_id": step_id,
                    "payload": dict(ev.payload or {}),
                    "created_at": ev.created_at.isoformat() if ev.created_at else None,
                }
            )

        if emit_events:
            if interrupt_id:
                _append(
                    "approval_recorded",
                    "consumed",
                    {
                        "interrupt_id": interrupt_id,
                        "source": source,
                        "agreed_count": len(normalized),
                    },
                )
            for item in normalized:
                _append(
                    "action_receipt",
                    str(item.get("status") or "unknown"),
                    {
                        "operation_id": item.get("operation_id") or "",
                        "remote_object_id": item.get("remote_object_id") or "",
                        "idempotency_key": item.get("idempotency_key") or "",
                        "item_status": item.get("status") or "unknown",
                        "reconcile": item.get("reconcile") or {},
                        "source": source,
                        "delivery_version": delivery_version,
                    },
                    step_id=str(item.get("step_id") or item.get("operation_id") or ""),
                )
            _append(
                "delivery_committed",
                next_status,
                {
                    "delivery_version": delivery_version,
                    "can_complete": outcome["can_complete"],
                    "source": source,
                    "report": report[:2000],
                },
            )
            if finalize:
                _append(
                    outcome["event_type"],
                    next_status,
                    {
                        "delivery_version": delivery_version,
                        "can_complete": outcome["can_complete"],
                        "counts": outcome["counts"],
                        "source": source,
                        "final_response": final_response or report,
                    },
                )
                if next_status in {"completed", "blocked", "failed", "cancelled"}:
                    from orchestrator_integration.agent_runtime import (
                        seal_terminal_delivery,
                    )

                    row.facts = facts
                    row.status = next_status
                    sealed_facts, _record = seal_terminal_delivery(
                        row,
                        status=next_status,
                        final_response=final_response or report,
                        reason=_root_cause_for(outcome) if next_status != "completed" else "",
                    )
                    AgentTask.objects.filter(pk=row.pk).update(
                        facts=sealed_facts,
                        final_response=final_response or report,
                        updated_at=timezone.now(),
                    )

    task.refresh_from_db()
    snapshot = {}
    try:
        snapshot = task_snapshot(task)
    except Exception as exc:
        logger.debug("task_snapshot after receipts failed: %s", exc)
        snapshot = {
            "task_id": task.public_task_id or str(task.id),
            "status": task.status,
            "final_report": (task.facts or {}).get("last_final_report") or "",
        }
    return {
        "ok": True,
        "source": source,
        "items": normalized,
        "can_complete": outcome["can_complete"],
        "claim_complete": outcome["claim_complete"],
        "task_status": task.status,
        "sse_status": outcome["sse_status"] if finalize else task.status,
        "report": report,
        "delivery_version": delivery_version,
        "events": events_out,
        "snapshot": snapshot,
        "counts": outcome["counts"],
        "persisted_steps": persisted_steps if persist_steps else [],
    }


def _root_cause_for(outcome: Dict[str, Any]) -> str:
    counts = outcome.get("counts") or {}
    if counts.get("unknown"):
        return "uncertain_side_effect"
    if counts.get("blocked"):
        return "action_blocked"
    if counts.get("skipped"):
        return "skip_without_credential"
    if counts.get("failed"):
        return "approved_execute_failed"
    return "receipt_incomplete"


def sse_events_for_transition(transition: Dict[str, Any]) -> List[Dict[str, Any]]:
    """事务提交后再推送；完成文案只在全部成功回执时出现。"""
    report = str(transition.get("report") or "")
    status = str(transition.get("sse_status") or transition.get("task_status") or "")
    can_complete = bool(transition.get("can_complete"))
    events: List[Dict[str, Any]] = [
        {
            "type": "stream",
            "data": report,
            "message_kind": "final",
        },
        {
            "type": "task_status",
            "status": transition.get("task_status") or status,
            "task_id": (transition.get("snapshot") or {}).get("task_id") or "",
            "delivery_version": transition.get("delivery_version") or 0,
            "final_report": report,
            "can_complete": can_complete,
        },
        {
            "type": "complete",
            "status": "finished" if can_complete else (status or "blocked"),
            "task_status": transition.get("task_status") or status,
            "approval_executed": True,
            "can_complete": can_complete,
            "delivery_version": transition.get("delivery_version") or 0,
        },
    ]
    if not can_complete:
        events.insert(
            1,
            {
                "type": "task_blocked"
                if (transition.get("task_status") == "blocked")
                else "task_status",
                "status": transition.get("task_status") or "blocked",
                "message": report.split("\n", 1)[0],
            },
        )
    return events


def receipts_from_prior_ledger(task) -> Dict[str, Dict[str, Any]]:
    return {
        str(k): dict(v)
        for k, v in _ledger(task).items()
        if isinstance(v, dict)
    }
