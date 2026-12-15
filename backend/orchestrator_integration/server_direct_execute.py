"""无 LLM：服务端直接对 pending 队首发 execute（平台通道）。"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from django.utils import timezone

logger = logging.getLogger(__name__)


def _budget_snapshot(task) -> Dict[str, int]:
    budget = dict(getattr(task, "budget", None) or {})
    return {
        "used": int(budget.get("used_tool_actions") or budget.get("used_tool_steps") or 0),
        "reserved": int(budget.get("reserved_tool_actions") or 0),
        "max": int(budget.get("max_tool_actions") or budget.get("max_tool_steps") or 0),
    }


def align_budget_after_server_direct(
    task,
    *,
    soft_ok: bool,
    used_before: Optional[int] = None,
    charge_if_unchanged: bool = True,
) -> Dict[str, Any]:
    """直调后与 LLM 续跑对齐预算：刷新计数；成功且未入账则补扣 1 次工具步。

    经 execute_skill_script.invoke 的路径通常已扣预算；薄包装 invoke 可能未扣，
    此时补 consume_budget，避免续跑仍按旧 used 决策。
    """
    if task is None:
        return {"ok": False, "reason": "no_task"}
    try:
        # 强制从 DB 拉最新 budget（invoke 可能已写库）
        row = type(task).objects.filter(pk=task.pk).only("budget").first()
        if row is not None:
            task.budget = dict(getattr(row, "budget", None) or {})
    except Exception:
        pass

    snap = _budget_snapshot(task)
    used_before_i = int(used_before) if used_before is not None else snap["used"]
    charged = snap["used"] > used_before_i
    charged_now = False
    charge_detail = ""
    if soft_ok and charge_if_unchanged and not charged:
        try:
            from orchestrator_integration.agent_runtime import consume_budget

            ok_db, detail_db = consume_budget(task, tool_steps=1)
            charge_detail = str(detail_db or "")[:200]
            if ok_db:
                charged_now = True
                charged = True
                try:
                    row = (
                        type(task)
                        .objects.filter(pk=task.pk)
                        .only("budget")
                        .first()
                    )
                    if row is not None:
                        task.budget = dict(getattr(row, "budget", None) or {})
                except Exception:
                    pass
                snap = _budget_snapshot(task)
        except Exception as err:
            charge_detail = str(err)[:200]
            logger.debug("align_budget consume skipped: %s", err)

    remaining = max(0, snap["max"] - snap["used"] - snap["reserved"]) if snap["max"] else 0
    out = {
        "ok": True,
        "used": snap["used"],
        "reserved": snap["reserved"],
        "max": snap["max"],
        "remaining": remaining,
        "used_before": used_before_i,
        "charged": charged,
        "charged_now": charged_now,
        "charge_detail": charge_detail,
        "has_budget": bool(snap["max"] > 0 and remaining > 0),
    }
    try:
        facts = dict(getattr(task, "facts", None) or {})
        meta = dict(facts.get("server_direct_execute") or {})
        meta["budget_align"] = {
            "used": snap["used"],
            "max": snap["max"],
            "charged": charged,
            "charged_now": charged_now,
            "at": timezone.now().isoformat(),
        }
        facts["server_direct_execute"] = meta
        task.facts = facts
        type(task).objects.filter(pk=task.pk).update(
            facts=facts, updated_at=timezone.now()
        )
    except Exception:
        pass
    return out


def build_platform_head_command(facts: Optional[Dict[str, Any]] = None) -> str:
    try:
        from orchestrator_integration.execute_step_ledger import (
            executor_channel,
            next_pending_case_id,
        )

        if executor_channel(facts) == "playwright":
            return ""
        cid = next_pending_case_id(facts)
        if not cid:
            return ""
        return (
            "python ui_automation_tools.py --action execute_testcase "
            f"--testcase_id {cid} --wait_result"
        )
    except Exception:
        return ""


def try_server_execute_pending_head(
    task,
    *,
    invoke_tool=None,
    skill_name: str = "ui-automation",
) -> Dict[str, Any]:
    """尝试直接调执行工具跑队首；成功则入账并调度下一队首。

    invoke_tool: 可选 callable(skill_name, command) -> str/dict
    未提供时仅返回 planned 命令（供上层绑定 LangChain tool）。
    """
    if task is None:
        return {"ok": False, "skipped": True, "reason": "no_task"}
    facts = dict(getattr(task, "facts", None) or {})
    try:
        from orchestrator_integration.execution_loop_control import (
            is_human_wait_blocker,
        )

        if is_human_wait_blocker(facts):
            return {"ok": False, "skipped": True, "reason": "human_wait"}
    except Exception:
        pass
    try:
        from orchestrator_integration.execute_step_ledger import (
            executor_channel,
            next_pending_case_id,
            run_cases_pending_active,
        )

        if not run_cases_pending_active(facts):
            return {"ok": False, "skipped": True, "reason": "no_pending"}
        if executor_channel(facts) == "playwright":
            return {
                "ok": False,
                "skipped": True,
                "reason": "playwright_channel",
                "message": "playwright 通道仍走 helper 模板，不直调平台 execute。",
            }
        cid = next_pending_case_id(facts)
        cmd = build_platform_head_command(facts)
        if not cid or not cmd:
            return {"ok": False, "skipped": True, "reason": "no_command"}
        meta = dict(facts.get("pending_auto_consume") or {})
        attempts = int(meta.get("turn_attempts") or 0)
        if attempts >= 3:
            return {"ok": False, "skipped": True, "reason": "attempts_exhausted"}

        if invoke_tool is None:
            return {
                "ok": False,
                "planned": True,
                "case_id": cid,
                "skill_name": skill_name,
                "command": cmd,
                "reason": "tool_not_bound",
            }

        used_before = _budget_snapshot(task)["used"]
        try:
            raw = invoke_tool(skill_name, cmd)
        except Exception as exc:
            logger.warning("server_direct_execute failed: %s", exc, exc_info=True)
            return {
                "ok": False,
                "case_id": cid,
                "command": cmd,
                "error": str(exc)[:400],
            }

        text = raw if isinstance(raw, str) else str(raw)
        low = text.lower()
        succeeded = not any(
            x in low
            for x in (
                '"status": "error"',
                '"status":"error"',
                '"status": "skipped"',
                '"status": "blocked"',
                "traceback",
                "websocket",
                "platform_executor_unavailable",
            )
        ) and (
            "step_pass" in low
            or "succeeded" in low
            or "passed" in low
            or "case_" in low
            or "ok" in low
        )
        # 宽松：无显式失败也算尝试完成，交给 absorb
        soft_ok = succeeded or (
            "error" not in low[:200]
            and "skipped" not in low[:200]
            and len(text.strip()) > 0
        )
        try:
            from orchestrator_integration.execute_flow_guard import (
                absorb_executed_case_ids,
            )
            from orchestrator_integration.execute_step_ledger import (
                absorb_command_into_ledger,
            )

            facts2 = dict(getattr(task, "facts", None) or {})
            facts2 = absorb_command_into_ledger(
                facts2,
                command=cmd,
                skill_name=skill_name,
                tool_succeeded=bool(soft_ok),
                summary=text[:2000],
            )
            if soft_ok:
                facts2 = absorb_executed_case_ids(
                    facts2,
                    command=cmd,
                    output=text[:4000],
                    tool_succeeded=True,
                )
            facts2["server_direct_execute"] = {
                "case_id": cid,
                "ok": bool(soft_ok),
                "at": timezone.now().isoformat(),
            }
            task.facts = facts2
            type(task).objects.filter(pk=task.pk).update(
                facts=facts2,
                updated_at=timezone.now(),
            )
        except Exception as abs_err:
            logger.debug("server_direct absorb skipped: %s", abs_err)

        align = {}
        try:
            align = align_budget_after_server_direct(
                task,
                soft_ok=bool(soft_ok),
                used_before=used_before,
            )
        except Exception as align_err:
            logger.debug("budget align after direct skipped: %s", align_err)

        return {
            "ok": bool(soft_ok),
            "case_id": cid,
            "command": cmd,
            "result_preview": text[:500],
            "budget": align,
        }
    except Exception as err:
        logger.warning("try_server_execute_pending_head error: %s", err, exc_info=True)
        return {"ok": False, "error": str(err)[:400]}
