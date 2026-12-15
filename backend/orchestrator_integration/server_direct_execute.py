"""无 LLM：服务端直接对 pending 队首发 execute（平台通道）。"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from django.utils import timezone

logger = logging.getLogger(__name__)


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

        return {
            "ok": bool(soft_ok),
            "case_id": cid,
            "command": cmd,
            "result_preview": text[:500],
        }
    except Exception as err:
        logger.warning("try_server_execute_pending_head error: %s", err, exc_info=True)
        return {"ok": False, "error": str(err)[:400]}
