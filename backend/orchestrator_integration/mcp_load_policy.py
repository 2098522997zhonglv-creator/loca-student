"""先确定请求需求，再按需加载已启用的远程 MCP 工具。"""
from __future__ import annotations

import logging
import re
from typing import Any, Iterable, List, Optional, Sequence

from asgiref.sync import sync_to_async

logger = logging.getLogger(__name__)

_MCP_HINT_RE = re.compile(r"(?i)(?:\bmcp\b|mcp:|远程\s*mcp|远程工具)")
_EXECUTE_ZONES = frozenset(
    {"execute", "browser", "platform", "web", "general", "ticket_kb"}
)
_QA_ZONES = frozenset({"kb_qa"})


def _plan_mentions_mcp(plan: Any) -> bool:
    if plan is None:
        return False
    nodes = getattr(plan, "nodes", None) or []
    for node in nodes:
        for name in list(getattr(node, "primary_candidates", None) or []) + list(
            getattr(node, "skill_allowlist", None) or []
        ):
            if str(name or "").startswith("mcp:"):
                return True
    return False


def _task_used_mcp(task: Any) -> bool:
    if task is None:
        return False
    facts = dict(getattr(task, "facts", None) or {})
    latency = facts.get("latency") if isinstance(facts.get("latency"), dict) else {}
    if facts.get("mcp_tools_loaded"):
        return True
    names: Iterable[Any] = []
    auth = dict(getattr(task, "auth_scope", None) or {})
    names = list(auth.get("allowed_skills") or []) + list(auth.get("primary_skills") or [])
    if any(str(n or "").startswith("mcp:") for n in names):
        return True
    zone = str(
        facts.get("skill_zone")
        or facts.get("zone_id")
        or getattr(task, "current_stage", "")
        or ""
    )
    if zone in _EXECUTE_ZONES:
        return True
    return bool(latency.get("mcp_loaded"))


def demand_needs_mcp_tools(
    *,
    message: str = "",
    zone_id: str = "",
    allow_execute: bool = False,
    preserve_exec: bool = False,
    plan: Any = None,
    prior_task: Any = None,
    resume_task: Any = None,
) -> bool:
    """根据已判定的需求决定是否连接远程 MCP。问答路径不加载。"""
    if _MCP_HINT_RE.search(str(message or "")):
        return True
    if _plan_mentions_mcp(plan):
        return True
    if preserve_exec:
        return True
    zone = str(zone_id or "")
    if zone in _QA_ZONES:
        return False
    if allow_execute:
        return True
    if zone in _EXECUTE_ZONES:
        return True
    if _task_used_mcp(prior_task) or _task_used_mcp(resume_task):
        return True
    if resume_task is not None:
        goal = str(getattr(resume_task, "goal", "") or "")
        try:
            from orchestrator_integration.task_goal import PATH_QA, resolve_task_goal

            stored = resolve_task_goal(
                goal, facts=dict(getattr(resume_task, "facts", None) or {})
            )
            if stored.path == PATH_QA and not allow_execute:
                return False
        except Exception:
            pass
        return True
    return False


async def load_mcp_tools_for_demand(
    *,
    needed: bool,
    user_id: Any,
    project_id: Any,
    session_id: str,
) -> List[Any]:
    """仅在需求成立时连接全部已启用 MCP；否则立即返回空列表。"""
    if not needed:
        return []
    from mcp_tools.models import RemoteMCPConfig
    from mcp_tools.persistent_client import mcp_session_manager

    active_mcp_configs = await sync_to_async(list)(
        RemoteMCPConfig.objects.filter(is_active=True)
    )
    if not active_mcp_configs:
        return []
    client_config = {}
    for cfg in active_mcp_configs:
        key = cfg.name or f"remote_{cfg.id}"
        client_config[key] = {
            "url": cfg.url,
            "transport": (cfg.transport or "streamable_http").replace("-", "_"),
        }
        if cfg.headers:
            client_config[key]["headers"] = cfg.headers
    if not client_config:
        return []
    tools = await mcp_session_manager.get_tools_for_config(
        client_config,
        user_id=str(user_id),
        project_id=str(project_id or "0"),
        session_id=session_id,
    )
    logger.info("Loaded %s MCP tools after demand check", len(tools or []))
    return list(tools or [])


def remember_mcp_loaded(task: Any, loaded: Sequence[Any]) -> None:
    if task is None or not loaded:
        return
    try:
        facts = dict(getattr(task, "facts", None) or {})
        facts["mcp_tools_loaded"] = True
        task.facts = facts
        task.save(update_fields=["facts", "updated_at"])
    except Exception:
        logger.debug("remember_mcp_loaded skipped", exc_info=True)
