"""One persisted call ledger for live execution, resume, progress and delivery.

This adapts the existing AgentTask/AgentStep; it is not a second workflow engine.
The middleware owns call identity, so context propagation and SSE reconnects do
not create extra actions or leave the UI on an old in-memory task instance.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from dataclasses import replace

from orchestrator_integration.latency_attribution import (
    finish_model_timing,
    mark_model_started,
    record_latency,
    record_step_duration,
)

from asgiref.sync import sync_to_async
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import F, Max
from django.utils import timezone
from langchain.agents.middleware import AgentMiddleware, ModelResponse
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage

from . import browser_test_runtime as browser_tests
from .telemetry_context import get_telemetry_context, set_telemetry_context
from .tool_result import ToolResult, adapt_mcp_tool_result

_BACKGROUND_CALLS: set = set()
_NOOP_SCREENSHOT_DIR_READ = re.compile(
    r"\s*(?:(?:const|let|var)\s+[\w$]+\s*=\s*)?"
    r"process\.env\.SCREENSHOT_DIR\s*;?\s*",
    re.I,
)


def _command(args):
    commands = args.get("commands") or []
    if isinstance(commands, str):
        try:
            commands = json.loads(commands)
        except ValueError:
            commands = []
    return json.dumps(args.get("browser_plan") or {}, ensure_ascii=False) + "\n" + str(args.get("script") or args.get("command") or "") + "\n" + "\n".join(str(x.get("command") or x.get("script") or "") for x in commands if isinstance(x, dict))


def _sync_test_progress(task, state):
    facts = dict(task.facts or {})
    facts["browser_test"] = state
    facts["entry_url"] = state["target_url"]
    if state.get("page_checked"):
        facts["product_url"] = state["target_url"]
        facts["page_ok"] = True
    done = browser_tests.completed_nodes(state)
    facts["completed_stage_ids"] = done
    plan = dict(facts.get("task_plan") or {})
    for node in plan.get("nodes", []):
        node["status"] = "done" if node.get("node_id") in done else "pending"
    stages = list(task.stage_plan or [])
    stage_ids = [s.get("stage_id") for s in stages]
    current = next((s for s in stage_ids if s not in done), stage_ids[-1] if stage_ids else "verify_deliver")
    if task.current_stage != current:
        task.plan_version = int(task.plan_version or 0) + 1
    task.current_stage = current
    plan["current_node"] = current
    if plan:
        facts["task_plan"] = plan
    task.facts = facts
    budget = dict(task.budget or {})
    budget["completed_business_steps"] = len([s for s in stage_ids if s in done])
    task.budget = budget


@transaction.atomic
def _start_call_once(task_id, call_id, name, args):
    from .models import AgentTask, AgentStep
    from .agent_runtime import consume_budget, append_event

    task = AgentTask.objects.select_for_update().get(pk=task_id)
    previous = AgentStep.objects.filter(task=task, step_id=call_id).first()
    if previous:
        return {"replay": previous.structured_result or {"status": previous.status}, "precharged": False}
    skill = str((args or {}).get("skill_name") or name or "")
    command = str((args or {}).get("command") or (args or {}).get("script") or "") or _command(args)
    try:
        from orchestrator_integration.resume_execution import (
            is_side_effect_command,
            unresolved_write_blocks_dispatch,
        )

        write_call = is_side_effect_command(skill, command) or is_side_effect_command(
            name or "", command
        )
        if write_call:
            blocked = unresolved_write_blocks_dispatch(
                task, skill_name=skill, command=command
            )
            if blocked:
                return {
                    "replay": blocked,
                    "precharged": False,
                    "reject": "",
                    "stage": task.current_stage,
                }
    except Exception:
        write_call = False
    # 闭环工具：任意终态/取消中仍允许落 blocked 报告，避免「任务已结束却写不进阻塞」
    _CLOSURE_TOOLS = {
        "report_task_blocked",
        "assert_task_postcondition",
    }
    # 可恢复阻塞：允许只读发现类补证（模块/列表/详情），禁止当成终态永久拒绝
    _READONLY_RECOVERY_BLOCKERS = {
        "report_consistency_conflict",
        "missing_evidence",
        "evidence_gate_failed",
        "list_echo_truncated",
        "modules_echo_truncated",
        "list_total_unverified",
    }
    if task.status in {"completed", "failed", "cancelled", "cancelling", "blocked"}:
        if name in _CLOSURE_TOOLS:
            # 允许闭环工具写库；其它动作仍拒绝
            pass
        else:
            allow_recovery = False
            # 一致性冲突等可补救码：blocked / 误入 cancelling 都允许只读补证
            if task.status in {"blocked", "cancelling"}:
                try:
                    fx = dict(getattr(task, "facts", None) or {})
                    uniq = dict(fx.get("unique_blocker") or {})
                    code = str(
                        uniq.get("blocker_code")
                        or uniq.get("wait_kind")
                        or (getattr(task, "acceptance", None) or {}).get("root_cause")
                        or ""
                    )
                    disc = dict(fx.get("discovery_evidence") or {})
                    needs_recount = bool(
                        disc.get("list_echo_truncated")
                        or disc.get("modules_echo_truncated")
                        or disc.get("list_recount_failed")
                        or (fx.get("structured_results") or {}).get(
                            "checkpoint_missing_evidence"
                        )
                    )
                    try:
                        cmd_blob = _command(args)
                    except Exception:
                        cmd_blob = json.dumps(args or {}, ensure_ascii=False)
                    discovery_cmd = bool(
                        re.search(
                            r"(?i)get_modules|get_testcases|list_testcases|"
                            r"get_testcase_detail|get_case_detail",
                            cmd_blob,
                        )
                    )
                    if (
                        name in {"execute_skill_script", "loca-stude"}
                        and discovery_cmd
                        and (
                            code in _READONLY_RECOVERY_BLOCKERS
                            or needs_recount
                        )
                    ):
                        allow_recovery = True
                        # 恢复为 running，允许同一任务内补证（避免「任务已结束或正在取消」）
                        task.status = "running"
                        fx["halt_agent_loop"] = False
                        if fx.get("halt_agent_loop_reason") in _READONLY_RECOVERY_BLOCKERS:
                            fx.pop("halt_agent_loop_reason", None)
                        task.facts = fx
                        task.save(update_fields=["status", "facts", "updated_at"])
                except Exception:
                    allow_recovery = False
            if not allow_recovery:
                reason = (
                    "任务已阻塞" if task.status == "blocked" else "任务已结束或正在取消"
                )
                return {
                    "reject": f"{reason}，不启动新的动作。",
                    "precharged": False,
                    "reject_code": (
                        "task_blocked"
                        if task.status == "blocked"
                        else "task_terminal"
                    ),
                }
    latest_step = AgentStep.objects.filter(task=task).aggregate(value=Max("step_number"))["value"] or 0
    # `current_step` can lag after an interrupted write or be advanced by
    # budget accounting. The persisted ledger is authoritative for numbering.
    number = max(int(task.current_step or 0), int(latest_step)) + 1
    state = (task.facts or {}).get("browser_test") or browser_tests.contract_for_goal(task.goal)
    plan_rejection = ""
    plan_arg = args.get("browser_plan") or {}
    if state and plan_arg.get("action") == "run_form_test":
        plan_rejection = browser_tests.plan_precondition_error(state, plan_arg)
        expected = {
            row["key"]: row
            for row in browser_tests._expected_rows(state)
            if row.get("key")
        }
        # The compiled path shares the existing call ledger and row identity.
        # Never replay a completed or uncertain write through a new plan call.
        prior_plans = AgentStep.objects.filter(task=task, tool_name=name, tool_input__browser_plan__action="run_form_test")
        unresolved = prior_plans.filter(status__in=["running", "unknown"]).exists()
        completed = state.get("rows", {})
        plan_rows = plan_arg.get("rows") if isinstance(plan_arg.get("rows"), list) else []
        invalid = unresolved or any(
            not isinstance(row, dict)
            or row != expected.get(row.get("key"))
            or row.get("key") in completed
            for row in plan_rows
        )
        if invalid and not plan_rejection:
            plan_rejection = "计划含已执行、未知状态或不匹配的参数行；先核验已有结果，仅修复剩余节点。"
    rejected = plan_rejection or (browser_tests.guard_command(state, _command(args)) if state and name == "execute_skill_script" else "")
    precharged = not bool(args.get("commands"))
    if precharged:
        ok, reason = consume_budget(task, tool_steps=1)
        if not ok:
            rejected = reason
    try:
        from orchestrator_integration.agent_runtime import fingerprint_payload
        from orchestrator_integration.resume_execution import (
            allocate_business_operation_id,
            business_idempotency_key,
        )
        from orchestrator_integration.tool_result import new_operation_id

        if write_call:
            operation_id = allocate_business_operation_id(
                task, skill_name=skill, command=command
            )
            idem_key = business_idempotency_key(
                task,
                skill_name=skill,
                command=command,
                operation_id=operation_id,
            )
        else:
            operation_id = new_operation_id()
            idem_key = ""
        param_fingerprint = fingerprint_payload(
            {"skill_name": skill, "command": command}
        )
    except Exception:
        from orchestrator_integration.tool_result import new_operation_id

        operation_id = new_operation_id()
        idem_key = ""
        param_fingerprint = ""
    evidence = {
        "tool_call_id": call_id,
        "attempt_id": call_id,
        "process_instance_id": task.public_task_id or str(task.pk),
        "operation_id": operation_id,
        "idempotency_key": idem_key,
        "target": task.current_stage or "",
        "approved_action": write_call,
        "lease_owner": str(getattr(task, "lease_owner", "") or ""),
        "lease_generation": int(getattr(task, "lease_generation", 0) or 0),
    }
    AgentStep.objects.create(
        task=task,
        step_number=number,
        step_id=call_id,
        operation_id=operation_id,
        status="running",
        tool_name=name,
        tool_input=args,
        stage_id=task.current_stage or "",
        param_fingerprint=param_fingerprint,
        evidence=evidence,
        structured_result={
            "operation_id": operation_id,
            "idempotency_key": idem_key,
            "tool_call_id": call_id,
        },
    )
    task.current_step = max(int(task.current_step or 0), number)
    if state:
        facts = dict(task.facts or {}); facts["browser_test"] = state; task.facts = facts
    task.save(update_fields=["current_step", "facts", "updated_at"])
    append_event(
        task,
        "step_started",
        step_id=call_id,
        status="running",
        payload={
            "tool_name": name,
            "operation_id": operation_id,
            "tool_call_id": call_id,
        },
    )
    return {"reject": rejected, "precharged": precharged, "stage": task.current_stage}


def _is_step_allocation_conflict(exc):
    message = str(exc).lower()
    unique_step = (
        "unique constraint failed: agent_step.task_id, agent_step.step_number" in message
        or ("agent_step" in message and "step_number" in message
            and ("unique" in message or "duplicate" in message))
    )
    sqlite_busy = "locked" in message or "database is busy" in message
    return unique_step or sqlite_busy


def start_call(task_id, call_id, name, args):
    """Allocate a per-task step safely when parallel calls share SQLite."""
    started = time.monotonic()
    info = {}
    try:
        for attempt in range(4):
            try:
                info = _start_call_once(task_id, call_id, name, args)
                break
            except (IntegrityError, OperationalError) as exc:
                if attempt >= 3 or not _is_step_allocation_conflict(exc):
                    raise
                # The failed atomic transaction has rolled back, so re-read the
                # task and the maximum persisted step on the next attempt.
                time.sleep(0.02 * (attempt + 1))
        else:
            info = {"reject": "start_call_failed", "precharged": False}
        return info
    finally:
        db_wait_ms = max(0, int((time.monotonic() - started) * 1000))
        if isinstance(info, dict):
            info["db_wait_ms"] = db_wait_ms
        try:
            from .models import AgentTask

            task = AgentTask.objects.filter(pk=task_id).first()
            if task is not None and db_wait_ms:
                record_latency(task, db_wait_ms=db_wait_ms)
        except Exception:
            pass


def _record_finished_duration(task_id, name, duration_ms, queue_ms=0, exec_ms=None):
    try:
        from .models import AgentTask

        task = AgentTask.objects.filter(pk=task_id).first()
        if task is None:
            return
        record_step_duration(
            task,
            duration_ms,
            tool_name=name or "",
            queue_ms=queue_ms,
            exec_ms=exec_ms,
        )
    except Exception:
        pass


def finish_call(task_id, call_id, name, args, result, duration_ms, queue_ms=0, exec_ms=None):
    """工具收尾与阶段推进分成两段短事务。

    推进若包在本函数的 atomic 里，advance_task_stage 的 savepoint 就嵌在外层
    事务中；一旦连接被关掉，savepoint 会打在已关闭的 SQLite 上。
    先提交本步事实，再在事务外推进，最后用另一段短事务写入步骤。
    """
    outside = {}
    recorded = _finish_call_record(
        task_id, call_id, name, args, result, duration_ms, outside
    )
    if not outside.get("defer"):
        _record_finished_duration(task_id, name, duration_ms, queue_ms, exec_ms)
        return recorded
    from .models import AgentStep, AgentTask
    from .agent_runtime import advance_task_stage

    task = AgentTask.objects.get(pk=outside["task_pk"])
    adv = advance_task_stage(task, tool_results=[outside["tool_json"]])
    with transaction.atomic():
        task = AgentTask.objects.select_for_update().get(pk=outside["task_pk"])
        step = AgentStep.objects.select_for_update().get(pk=outside["step_pk"])
        result = outside["result"]
        _note_advance_failure(task, result, adv, outside["call_id"])
        task.save(
            update_fields=[
                "facts",
                "budget",
                "current_stage",
                "plan_version",
                "status",
                "error_message",
                "lease_owner",
                "lease_expires_at",
                "updated_at",
            ]
        )
        recorded = _persist_finished_step(
            task,
            step,
            result,
            name=outside["name"],
            call_id=outside["call_id"],
            duration_ms=outside["duration_ms"],
            loop_guard_blocked=outside["loop_guard_blocked"],
            state=outside["state"],
        )
    _record_finished_duration(
        task_id,
        name,
        duration_ms,
        queue_ms,
        exec_ms,
    )
    return recorded


def _note_advance_failure(task, result, adv, call_id):
    if not isinstance(adv, dict) or adv.get("reason") not in {
        "orchestrator_advance_failed",
        "orchestrator_advance_deferred",
    }:
        return
    err = str(adv.get("error") or "orchestrator advance failed")[:400]
    deferred = (
        adv.get("reason") == "orchestrator_advance_deferred"
        or bool(adv.get("retryable"))
        or "closed database" in err.lower()
    )
    data = dict(result.get("data") or {})
    data["next_action"] = (
        (
            "编排推进因 DB 连接关闭已推迟（阶段未写入）；"
            "工具结果仍会入账，下一轮或「继续」将用新连接重试推进。"
        )
        if deferred
        else (
            "编排状态推进失败并已回滚；勿继续假装阶段已推进。"
            "请「继续」前核对数据库锁/事务，再重试推进。"
        )
    )
    data["orchestrator_advance_error"] = err
    result["data"] = data
    facts = dict(task.facts or {})
    facts["orchestrator_advance_error"] = {
        "error": err,
        "at": timezone.now().isoformat(),
        "step_id": call_id,
        "deferred": deferred,
    }
    if deferred:
        facts["orchestrator_advance_deferred"] = True
        facts.pop("halt_agent_loop", None)
        facts.pop("halt_agent_loop_reason", None)
    else:
        facts["halt_agent_loop"] = True
        facts["halt_agent_loop_reason"] = "orchestrator_advance_failed"
        facts["unique_blocker"] = {
            "blocker_code": "orchestrator_advance_failed",
            "wait_kind": "orchestrator_advance_failed",
            "role": "root_cause",
            "reasons": [err],
            "recovery": (
                "编排推进已回滚；核对 SQLite 锁/并发写后发送「继续」。"
                "禁止在状态未写入时假装进入下一阶段。"
            ),
        }
        if str(getattr(task, "status", "") or "") == "running":
            task.status = "blocked"
            task.error_message = f"orchestrator_advance_failed: {err}"[:500]
    task.facts = facts


def _persist_finished_step(
    task,
    step,
    result,
    *,
    name,
    call_id,
    duration_ms,
    loop_guard_blocked,
    state,
):
    from .models import AgentTask
    from .agent_runtime import append_event, finalize_cancel

    if state and task.current_stage != "fetch_conditions":
        from .task_orchestrator.node_runtime import apply_remount_to_context

        apply_remount_to_context(["playwright-skill"])
    step.status = {"needs_confirmation": "awaiting_approval"}.get(
        result.get("status"), result.get("status") or "unknown"
    )
    op_id = str(
        result.get("operation_id") or step.operation_id or ""
    ).strip()
    if not op_id or op_id == str(call_id or ""):
        op_id = str(step.operation_id or "").strip() or op_id
    if not op_id:
        try:
            from orchestrator_integration.tool_result import new_operation_id

            op_id = new_operation_id()
        except Exception:
            op_id = str(step.operation_id or "")
    step.operation_id = op_id
    if op_id and not result.get("operation_id"):
        result["operation_id"] = op_id
    step.structured_result = result
    step.tool_output_summary = str(result.get("summary") or "")[:2000]
    step.duration_ms = duration_ms
    prior_ev = step.evidence if isinstance(step.evidence, dict) else {}
    evidence = {
        **prior_ev,
        **(result.get("evidence") or {}),
        "tool_call_id": call_id,
        "attempt_id": call_id,
        "process_instance_id": prior_ev.get("process_instance_id")
        or getattr(task, "public_task_id", "")
        or "",
        "operation_id": op_id,
        "idempotency_key": (
            (result.get("evidence") or {}).get("idempotency_key")
            or result.get("idempotency_key")
            or prior_ev.get("idempotency_key")
            or ""
        ),
        "target": prior_ev.get("target") or step.stage_id or "",
        "output_ref": result.get("output_ref") or "",
    }
    try:
        from orchestrator_integration.evidence_store import store_tool_output_evidence
        from orchestrator_integration.result_evidence_delivery import (
            classify_claim_level,
        )

        claim = classify_claim_level(
            tool_name=name or "",
            step_status=step.status or "",
            structured=result,
            evidence=evidence,
        )
        evidence["claim_level"] = claim
        full_text = ""
        data_blob = result.get("data") if isinstance(result.get("data"), dict) else {}
        if isinstance(data_blob.get("raw_text"), str) and data_blob.get("raw_text"):
            full_text = data_blob["raw_text"]
        else:
            try:
                full_text = json.dumps(result, ensure_ascii=False)[:32000]
            except Exception:
                full_text = str(result.get("summary") or "")
        stored = store_tool_output_evidence(
            task,
            step=step,
            tool_name=name or "",
            summary=str(result.get("summary") or "")[:2000],
            full_text=full_text,
            structured={**result, "operation_id": op_id},
            claim_type=claim,
        )
        if stored.get("ok"):
            evidence["output_ref"] = stored.get("output_ref") or evidence.get("output_ref")
            evidence["evidence_id"] = stored.get("evidence_id")
            evidence["content_hash"] = stored.get("content_hash")
            result = dict(result)
            result["output_ref"] = evidence["output_ref"]
            result["operation_id"] = op_id
            claim = classify_claim_level(
                tool_name=name or "",
                step_status=step.status or "",
                structured=result,
                evidence=evidence,
            )
            evidence["claim_level"] = claim
            result["claim_level"] = claim
            step.structured_result = result
        elif op_id and not evidence.get("output_ref"):
            evidence["output_ref"] = f"op://{op_id}"
            result = dict(result)
            result["output_ref"] = evidence["output_ref"]
            result["operation_id"] = op_id
            step.structured_result = result
    except Exception:
        if op_id and not evidence.get("output_ref"):
            evidence["output_ref"] = f"op://{op_id}"
            result = dict(result)
            result["output_ref"] = evidence["output_ref"]
            result["operation_id"] = op_id
            step.structured_result = result
    step.evidence = evidence
    step.save()
    append_event(
        task,
        "step_result",
        step_id=call_id,
        status=step.status,
        payload={
            "tool_name": name,
            "operation_id": step.operation_id,
            "stage": task.current_stage,
            "reason": (result or {}).get("reason") or "",
            "idempotency_key": (evidence or {}).get("idempotency_key")
            or (result or {}).get("idempotency_key")
            or "",
        },
    )
    if loop_guard_blocked:
        AgentTask.objects.filter(pk=task.pk).update(
            status="blocked", error_message=task.error_message
        )
        append_event(
            task,
            "task_blocked",
            status="blocked",
            step_id=call_id,
            payload={"blocker_code": "no_progress_repeated_probe"},
        )
    if task.status == "cancelling":
        finalize_cancel(task)
    try:
        from orchestrator_integration.action_receipt import (
            apply_action_receipts,
            build_item_idempotency_key,
            item_from_structured,
        )

        cmd = ""
        skill = name or ""
        if isinstance(args, dict):
            cmd = str(args.get("command") or args.get("script") or "")
            skill = str(args.get("skill_name") or skill)
        structured = result if isinstance(result, dict) else {}
        key = str(
            structured.get("idempotency_key")
            or (structured.get("evidence") or {}).get("idempotency_key")
            or build_item_idempotency_key(
                task,
                skill_name=skill,
                command=cmd,
                step_id=str(step.operation_id or ""),
            )
        )
        facts_now = dict(getattr(task, "facts", None) or {})
        source = (
            "auto_resume"
            if facts_now.get("resume_plan") or facts_now.get("action_receipts")
            else "first_execute"
        )
        apply_action_receipts(
            task,
            [
                item_from_structured(
                    {
                        **structured,
                        "status": step.status,
                        "operation_id": step.operation_id or "",
                        "idempotency_key": key,
                    },
                    skill_name=skill,
                    command=cmd,
                    summary=str(structured.get("summary") or ""),
                    idempotency_key=key,
                )
            ],
            source=source,
            finalize=False,
            persist_steps=False,
            emit_events=False,
            lease_owner=str(
                (step.evidence or {}).get("lease_owner")
                or getattr(task, "lease_owner", "")
                or ""
            ),
            lease_generation=(
                (step.evidence or {}).get("lease_generation")
                if (step.evidence or {}).get("lease_generation") is not None
                else getattr(task, "lease_generation", None)
            ),
        )
        task.refresh_from_db()
    except Exception:
        pass
    return result


@transaction.atomic
def _finish_call_record(task_id, call_id, name, args, result, duration_ms, outside):
    from .models import AgentStep, AgentTask

    task = AgentTask.objects.select_for_update().get(pk=task_id)
    step = AgentStep.objects.filter(task=task, step_id=call_id).first()
    if not step or step.status not in {"running", "unknown"}:
        return result
    result = dict(result)
    result["duration_ms"] = duration_ms
    data = dict(result.get("data") or {})
    obs = data.get("browser_observation")
    if isinstance(obs, dict):
        writes = obs.get("writes_started", obs.get("cart_writes_started", 0))
        responses = [
            x
            for x in obs.get("responses", [])
            if str(x.get("method") or "").upper() in {"POST", "PUT", "PATCH", "DELETE"}
        ]
        data["side_effects"] = [
            {
                "method": x.get("method"),
                "url": x.get("url"),
                "status": x.get("http_status"),
                "object_hint": (x.get("request_values") or [""])[0]
                if isinstance(x.get("request_values"), list) and x.get("request_values")
                else "",
            }
            for x in responses[:12]
        ]
        data["side_effect_possible"] = bool(writes > len(responses))
    result["data"] = data
    facts = dict(task.facts or {})
    script = str(args.get("script") or args.get("command") or "").strip()
    noop_probe = bool(
        name == "execute_skill_script"
        and not args.get("commands")
        and _NOOP_SCREENSHOT_DIR_READ.fullmatch(script)
    )
    loop_guard_blocked = False
    previous_probe = facts.get("last_noop_screenshot_dir_probe") or {}
    if noop_probe:
        same_probe = (
            previous_probe.get("command") == script
        )
        repeat_count = int(previous_probe.get("repeat_count") or 0) + 1 if same_probe else 1
        facts["last_noop_screenshot_dir_probe"] = {
            "command": script,
            "repeat_count": repeat_count,
        }
        if repeat_count >= 2:
            data["loop_guard"] = "repeated_no_progress_probe"
            data["next_action"] = (
                "SCREENSHOT_DIR 已读取过；复用第一次结果，禁止再次调用同一查询，继续页面验证。"
            )
            result["data"] = data
            result["summary"] = (
                "重复的 SCREENSHOT_DIR 查询已被识别；复用第一次结果并继续任务。"
            )
        if repeat_count >= 3:
            loop_guard_blocked = True
            result["status"] = "failed"
            result["error_code"] = "no_progress_repeated_probe"
            result["summary"] = (
                "同一 SCREENSHOT_DIR 只读探测已连续执行三次。任务已阻塞；"
                "用户继续后复用第一次结果，不要再次读取该变量。"
            )
    else:
        facts.pop("last_noop_screenshot_dir_probe", None)

    # 无论中间件是否已设 active_tool_call_id，工具结果必须入账检查点证据
    # 禁止对 modules/cases 做短截断二次入账（否则 20 个模块会被盖成 5）
    try:
        from .execute_flow_guard import (
            absorb_batch_sub_results_into_facts,
            absorb_discovery_into_facts,
            build_absorb_text_from_tool_result,
        )

        batch_cmds = [
            item
            for item in (args.get("commands") or [])
            if isinstance(item, dict)
        ]
        already_batched = bool(facts.get("batch_sub_results")) and bool(batch_cmds)
        if not facts.get("goal"):
            facts["goal"] = str(getattr(task, "goal", "") or "")
        if already_batched:
            # 批次已在 skill_tools 按子 operation_id 入账：禁止整包重入账改写列表证据
            facts["finish_call_absorb_skipped"] = "batch_already_absorbed"
        elif batch_cmds and isinstance(result.get("data"), dict) and isinstance(
            (result.get("data") or {}).get("results"), list
        ):
            # 有子结果清单时按子项入账，保留各自 operation_id
            facts = absorb_batch_sub_results_into_facts(
                facts,
                result.get("data"),
                stage_id=str(getattr(task, "current_stage", "") or ""),
            )
        else:
            cmd_bits = []
            if args.get("command"):
                cmd_bits.append(str(args.get("command")))
            if args.get("script"):
                cmd_bits.append(str(args.get("script")))
            for item in batch_cmds:
                if item.get("command"):
                    cmd_bits.append(str(item.get("command")))
            absorb_cmd = "\n".join(cmd_bits)[:800]
            # 混合列表+详情命令：只取主列表命令入账列表，避免详情 op 盖写列表
            if re.search(r"(?i)get_testcases|list_testcases", absorb_cmd) and re.search(
                r"(?i)get_testcase_detail|get_case_detail", absorb_cmd
            ):
                list_only = "\n".join(
                    c
                    for c in cmd_bits
                    if re.search(r"(?i)get_testcases|list_testcases", c)
                    and not re.search(r"(?i)get_testcase_detail|get_case_detail", c)
                )
                detail_only = "\n".join(
                    c
                    for c in cmd_bits
                    if re.search(r"(?i)get_testcase_detail|get_case_detail", c)
                )
                absorb_cmd = list_only or absorb_cmd
                # 详情部分留给后续；此处若仅有混合文本仍用 list_only
                if detail_only and not list_only:
                    absorb_cmd = detail_only
            absorb_text = build_absorb_text_from_tool_result(
                summary=str(result.get("summary") or ""),
                data=result.get("data"),
                command=absorb_cmd,
            )
            skill_hint = ""
            if batch_cmds:
                skill_hint = str(batch_cmds[0].get("skill_name") or "")
            facts = absorb_discovery_into_facts(
                facts,
                absorb_text,
                skill_name=skill_hint or name or "",
                command=absorb_cmd,
                stage_id=str(getattr(task, "current_stage", "") or ""),
                tool_succeeded=str(result.get("status") or "").lower()
                in {"succeeded", "success", "ok"},
                operation_id=str(result.get("operation_id") or step.operation_id or ""),
            )
        try:
            from orchestrator_integration.execution_evidence import (
                apply_record_to_facts,
                collect_execution_records,
                duplicate_write_notice,
            )

            rows = collect_execution_records(
                [json.dumps(result, ensure_ascii=False)],
                command=str(args.get("command") or args.get("script") or ""),
            )
            page_rows = [
                row
                for row in rows
                if row.get("source") in {"browser", "executor"} and row.get("status")
            ]
            if page_rows:
                notice = duplicate_write_notice(facts, page_rows[-1])
                facts = apply_record_to_facts(
                    facts,
                    page_rows[-1],
                    stage_id=str(getattr(task, "current_stage", "") or ""),
                    step_id=str(call_id or ""),
                )
                data = dict(result.get("data") or {})
                data["execution_evidence"] = page_rows[-1]
                if notice:
                    data["next_action"] = notice
                result["data"] = data
                if page_rows[-1].get("status") == "waiting_captcha":
                    captcha_hold = True
                    task.status = "paused"
                    task.error_message = "waiting_user_captcha"
                    task.lease_owner = ""
                    task.lease_expires_at = None
                    wait = dict(facts.get("captcha_wait") or {})
                    wait["browser_session_id"] = str(
                        args.get("session_id")
                        or wait.get("browser_session_id")
                        or ""
                    )
                    wait["task_id"] = str(
                        getattr(task, "public_task_id", "") or ""
                    )
                    facts["captcha_wait"] = wait
        except Exception:
            pass
        task.facts = facts
        # 单步只读入账后同步预算：通过数=证据数=唯一检查点
        try:
            struct = dict((facts.get("structured_results") or {}))
            total = int(struct.get("checkpoint_total") or 0)
            passed = int(struct.get("checkpoint_passed") or 0)
            if total > 0:
                budget = dict(getattr(task, "budget", None) or {})
                budget["expected_business_steps"] = total
                budget["completed_business_steps"] = min(passed, total)
                task.budget = budget
                if (
                    struct.get("checkpoint_all_passed")
                    and str(getattr(task, "status", "") or "")
                    in {"running", "blocked", "paused"}
                ):
                    # 唯一检查点已入账通过：允许收口为可完成态（由 closure 最终裁定）
                    facts["single_step_ready_to_complete"] = True
                    task.facts = facts
        except Exception:
            pass
    except Exception:
        pass

    captcha_hold = locals().get("captcha_hold", False)
    state = facts.get("browser_test")
    if state:
        state = browser_tests.observe(state, tool_name=name, result=result, command=_command(args))
        notice = browser_tests.directive(state)
        if notice:
            data["next_action"] = notice
        _sync_test_progress(task, state)
    elif not loop_guard_blocked and not captcha_hold:
        # 推进放到本事务提交之后，避免 savepoint 嵌在这个 atomic 里。
        outside["defer"] = True
        outside["tool_json"] = json.dumps(result, ensure_ascii=False)
    if loop_guard_blocked:
        task.status = "blocked"
        task.error_message = "no_progress_loop: repeated SCREENSHOT_DIR probe"
        facts["halt_agent_loop"] = True
        facts["halt_agent_loop_reason"] = "no_progress_loop"
        facts["unique_blocker"] = {
            "blocker_code": "no_progress_loop",
            "role": "root_cause",
            "reasons": ["重复探测截图目录，没有新的业务证据"],
            "recovery": "停止重复截图探测，改做当前检查点要求的页面操作后再「继续」。",
        }
        task.facts = facts
    task.save(
        update_fields=[
            "facts",
            "budget",
            "current_stage",
            "plan_version",
            "status",
            "error_message",
            "lease_owner",
            "lease_expires_at",
            "updated_at",
        ]
    )
    if outside.get("defer"):
        outside["task_pk"] = task.pk
        outside["step_pk"] = step.pk
        outside["result"] = result
        outside["name"] = name
        outside["call_id"] = call_id
        outside["duration_ms"] = duration_ms
        outside["loop_guard_blocked"] = loop_guard_blocked
        outside["state"] = state
        return result
    return _persist_finished_step(
        task,
        step,
        result,
        name=name,
        call_id=call_id,
        duration_ms=duration_ms,
        loop_guard_blocked=loop_guard_blocked,
        state=state,
    )


def progress_event(task_id):
    from .models import AgentTask
    from .task_state_closure import public_progress_view

    task = AgentTask.objects.get(pk=task_id)
    budget = task.budget or {}
    view = public_progress_view(task)
    acceptance = dict(task.acceptance or {})
    if view.get("wait_label") and not acceptance.get("wait_label"):
        acceptance["wait_label"] = view.get("wait_label")
    if view.get("wait_kind") and not acceptance.get("wait_kind"):
        acceptance["wait_kind"] = view.get("wait_kind")
    unique = dict((task.facts or {}).get("unique_blocker") or {})
    if unique.get("recovery") and not acceptance.get("recovery"):
        acceptance["recovery"] = unique.get("recovery")
    if view.get("root_cause") and not acceptance.get("root_cause"):
        acceptance["root_cause"] = view.get("root_cause")
    if view.get("stop_condition") and not acceptance.get("stop_condition"):
        acceptance["stop_condition"] = view.get("stop_condition")
    if unique.get("skill_name") and not acceptance.get("skill_name"):
        acceptance["skill_name"] = unique.get("skill_name")
    if view.get("evidence_summary") and not acceptance.get("evidence_summary"):
        acceptance["evidence_summary"] = view.get("evidence_summary")
    if view.get("retry_state") and not acceptance.get("retry_state"):
        acceptance["retry_state"] = view.get("retry_state")
    return {
        "type": "task_status",
        "task_id": task.public_task_id or str(task.pk),
        "status": task.status,
        "payload": {
            "stage": task.current_stage,
            "stage_plan": task.stage_plan,
            "acceptance": acceptance,
            "progress_view": view,
            "incomplete": view.get("incomplete"),
            "label": view.get("label"),
            "wait_kind": view.get("wait_kind"),
            "wait_label": view.get("wait_label"),
            "root_cause": view.get("root_cause"),
            "stop_condition": view.get("stop_condition"),
            "tool_call_summary": view.get("tool_call_summary") or {},
            "same_call_no_evidence": view.get("same_call_no_evidence") or {},
            "no_progress_wall_seconds": view.get("no_progress_wall_seconds") or 0,
            "last_evidence_progress_at": view.get("last_evidence_progress_at") or "",
            "last_evidence_signature": view.get("last_evidence_signature") or "",
            "business_artifacts": view.get("business_artifacts") or {},
            "retry_state": view.get("retry_state") or "",
        },
        "effective_config": {
            **{
                k: budget.get(k, 0)
                for k in (
                    "expected_business_steps",
                    "completed_business_steps",
                    "max_tool_actions",
                    "used_tool_actions",
                    "config_version",
                )
            },
            "progress_phase": view.get("phase") or "",
            "phase_label": view.get("phase_label") or "",
            "wait_kind": view.get("wait_kind") or "",
            "wait_label": view.get("wait_label") or "",
            "root_cause": view.get("root_cause") or "",
            "stop_condition": view.get("stop_condition") or "",
            "evidence_summary": view.get("evidence_summary") or {},
            "tool_call_summary": view.get("tool_call_summary") or {},
            "loop_guard": view.get("loop_guard") or {},
            "runtime_git": view.get("runtime_git") or "",
            "runtime_instance_id": view.get("runtime_instance_id") or "",
            "same_call_no_evidence": view.get("same_call_no_evidence") or {},
            "no_progress_wall_seconds": view.get("no_progress_wall_seconds") or 0,
            "last_evidence_progress_at": view.get("last_evidence_progress_at") or "",
            "last_evidence_signature": view.get("last_evidence_signature") or "",
            "business_artifacts": view.get("business_artifacts") or {},
            "no_progress_threshold": view.get("no_progress_threshold") or 0,
            "retry_state": view.get("retry_state") or "",
        },
    }


@transaction.atomic
def prepare_delivery(task_id):
    from .models import AgentTask
    task = AgentTask.objects.select_for_update().get(pk=task_id)
    state = (task.facts or {}).get("browser_test")
    if task.status in {"cancelling", "cancelled", "failed", "completed"} or not state or not browser_tests.delivery_ready(state):
        return None
    state = dict(state)
    state["report_prepared"] = True
    state["report_content"] = browser_tests.report(state)
    _sync_test_progress(task, state)
    task.save(update_fields=["facts", "budget", "current_stage", "plan_version", "updated_at"])
    return state["report_content"]


@transaction.atomic
def account_model_call(task_id, messages):
    from .models import AgentTask
    from langgraph_integration.models import ChatSession, TokenUsageRecord
    task = AgentTask.objects.select_for_update().get(pk=task_id)
    budget = dict(task.budget or {})
    seen = list(budget.get("accounted_model_messages") or [])
    for message in messages:
        if not isinstance(message, AIMessage):
            continue
        message_id = str(message.id or "")
        usage = message.usage_metadata
        if not usage or not message_id or message_id in seen:
            continue
        seen.append(message_id)
        input_tokens = int(usage.get("input_tokens") or 0)
        output_tokens = int(usage.get("output_tokens") or 0)
        cache = int((usage.get("input_token_details") or {}).get("cache_read") or 0)
        budget["used_tokens"] = int(budget.get("used_tokens") or 0) + input_tokens + output_tokens
        budget["used_model_calls"] = int(budget.get("used_model_calls") or 0) + 1
        if task.session_id:
            ChatSession.objects.filter(pk=task.session_id).update(
                total_input_tokens=F("total_input_tokens") + input_tokens,
                total_output_tokens=F("total_output_tokens") + output_tokens,
                total_tokens=F("total_tokens") + input_tokens + output_tokens,
                total_cache_read_tokens=F("total_cache_read_tokens") + cache)
            TokenUsageRecord.objects.create(user_id=task.user_id, project_id=task.project_id,
                session_id=task.session.session_id, input_tokens=input_tokens, output_tokens=output_tokens,
                total_tokens=input_tokens + output_tokens, cache_read_tokens=cache)
    budget["accounted_model_messages"] = seen
    task.budget = budget
    task.save(update_fields=["budget", "updated_at"])


class RuntimeProgressMiddleware(AgentMiddleware):
    def __init__(self, task_id):
        self.task_id = task_id
        self.context = get_telemetry_context()

    def _context(self, call_id, precharged, stage=""):
        ctx = replace(self.context, runtime_task_id=self.task_id,
                      active_tool_call_id=call_id, budget_precharged=precharged, current_stage=stage)
        set_telemetry_context(ctx)

    def _finish(self, call, result, started, queued_at=None, db_wait_ms=0):
        tr = adapt_mcp_tool_result(result.content, tool_name=call["name"]).to_dict()
        ended = time.monotonic()
        queue_ms = 0
        exec_ms = round((ended - started) * 1000)
        if queued_at is not None:
            queue_ms = max(
                0,
                round((queued_at - started) * 1000) - int(db_wait_ms or 0),
            )
            exec_ms = max(0, round((ended - queued_at) * 1000))
        tr = finish_call(
            self.task_id,
            call["id"],
            call["name"],
            call.get("args") or {},
            tr,
            queue_ms + exec_ms,
            queue_ms=queue_ms,
            exec_ms=exec_ms,
        )
        return result.model_copy(update={"content": json.dumps(tr, ensure_ascii=False)})

    def wrap_tool_call(self, request, handler):
        call = request.tool_call
        started = time.monotonic()
        info = start_call(self.task_id, call["id"], call["name"], call.get("args") or {})
        queued_at = time.monotonic()
        db_wait_ms = int(info.get("db_wait_ms") or 0)
        self._context(call["id"], info["precharged"], info.get("stage", ""))
        if info.get("replay"):
            return ToolMessage(content=json.dumps(info["replay"], ensure_ascii=False), tool_call_id=call["id"], name=call["name"])
        try:
            result = (
                self._rejected(
                    call,
                    info["reject"],
                    reject_code=str(info.get("reject_code") or ""),
                )
                if info.get("reject")
                else handler(request)
            )
        except Exception as error:
            self._finish(call, self._unknown(call, error), started, queued_at, db_wait_ms)
            raise
        return self._finish(call, result, started, queued_at, db_wait_ms)

    async def awrap_tool_call(self, request, handler):
        call = request.tool_call
        started = time.monotonic()
        info = await sync_to_async(start_call, thread_sensitive=True)(self.task_id, call["id"], call["name"], call.get("args") or {})
        queued_at = time.monotonic()
        db_wait_ms = int(info.get("db_wait_ms") or 0)
        self._context(call["id"], info["precharged"], info.get("stage", ""))
        if info.get("replay"):
            return ToolMessage(content=json.dumps(info["replay"], ensure_ascii=False), tool_call_id=call["id"], name=call["name"])
        if info.get("reject"):
            return await sync_to_async(self._finish, thread_sensitive=True)(
                call,
                self._rejected(
                    call,
                    info["reject"],
                    reject_code=str(info.get("reject_code") or ""),
                ),
                started,
                queued_at,
                db_wait_ms,
            )
        work = asyncio.create_task(handler(request))
        _BACKGROUND_CALLS.add(work)
        try:
            result = await asyncio.shield(work)
        except asyncio.CancelledError:
            async def settle():
                try:
                    result = await work
                    await sync_to_async(self._finish, thread_sensitive=True)(call, result, started, queued_at, db_wait_ms)
                except Exception as error:
                    await sync_to_async(self._finish, thread_sensitive=True)(call, self._unknown(call, error), started, queued_at, db_wait_ms)
                finally:
                    _BACKGROUND_CALLS.discard(work)
            observer = asyncio.create_task(settle())
            _BACKGROUND_CALLS.add(observer)
            observer.add_done_callback(_BACKGROUND_CALLS.discard)
            raise
        except Exception as error:
            _BACKGROUND_CALLS.discard(work)
            await sync_to_async(self._finish, thread_sensitive=True)(call, self._unknown(call, error), started, queued_at, db_wait_ms)
            raise
        else:
            _BACKGROUND_CALLS.discard(work)
            return await sync_to_async(self._finish, thread_sensitive=True)(call, result, started, queued_at, db_wait_ms)

    @staticmethod
    def _unknown(call, error):
        tr = ToolResult(status="unknown", operation_id="", error_code="tool_exception",
                        data={"side_effect_possible": call["name"] == "execute_skill_script", "tool_call_id": call["id"]}, summary=str(error)[:500])
        return ToolMessage(content=tr.to_tool_text(), tool_call_id=call["id"], name=call["name"])

    @staticmethod
    def _rejected(call, reason, reject_code: str = ""):
        # 任务终态拒绝 ≠ 浏览器行已观察；按原因区分 error_code
        code = reject_code or (
            "task_terminal"
            if "结束" in str(reason) or "取消" in str(reason) or "阻塞" in str(reason)
            else "test_row_already_observed"
        )
        tr = ToolResult(
            status="skipped",
            operation_id="",
            error_code=code,
            data={"next_action": reason, "reject_code": code},
            summary=reason,
        )
        return ToolMessage(content=tr.to_tool_text(), tool_call_id=call["id"], name=call["name"])

    def wrap_model_call(self, request, handler):
        report = prepare_delivery(self.task_id)
        if report:
            return ModelResponse(result=[AIMessage(content=report, additional_kwargs={"runtime_report": True})])
        mark_model_started(self.task_id)
        started = time.monotonic()
        response = handler(self._with_directive(request))
        account_model_call(self.task_id, response.result)
        try:
            from .models import AgentTask

            task = AgentTask.objects.filter(pk=self.task_id).first()
            finish_model_timing(
                task,
                total_ms=max(0, int((time.monotonic() - started) * 1000)),
            )
        except Exception:
            pass
        return response

    async def awrap_model_call(self, request, handler):
        report = await sync_to_async(prepare_delivery, thread_sensitive=True)(self.task_id)
        if report:
            return ModelResponse(result=[AIMessage(content=report, additional_kwargs={"runtime_report": True})])
        updated = await sync_to_async(self._with_directive, thread_sensitive=True)(request)
        mark_model_started(self.task_id)
        started = time.monotonic()
        response = await handler(updated)
        await sync_to_async(account_model_call, thread_sensitive=True)(self.task_id, response.result)
        try:
            from .models import AgentTask

            task = await sync_to_async(
                lambda: AgentTask.objects.filter(pk=self.task_id).first(),
                thread_sensitive=True,
            )()
            await sync_to_async(finish_model_timing, thread_sensitive=True)(
                task,
                total_ms=max(0, int((time.monotonic() - started) * 1000)),
            )
        except Exception:
            pass
        return response

    def _with_directive(self, request):
        from .models import AgentTask
        task = AgentTask.objects.get(pk=self.task_id)
        state = (task.facts or {}).get("browser_test")
        hint = "\n".join(filter(None, [browser_tests.directive(state), browser_tests.form_execution_hint(state)])) if state else ""
        if not hint:
            return request
        text = str(request.system_message.content or "") if request.system_message else ""
        return request.override(system_message=SystemMessage(content=text + "\n\n当前任务运行态（非新任务）：" + hint))
