"""解析本轮执行/查询的目标模块，并在新任务上锁定（pinned）。

- 用户明确给出：module_id=N / 模块N / 「模块名」→ source=user_explicit
- 用户用指代（该模块/这个模块/此模块…）→ 回溯同会话最近任务写入/查询过的模块
  → source=prior_task

锁定后 query_context.frozen_module_source="pinned"：探索性列出其它模块只做旁路记录，
不改写列表台账，也不记 query_target_drift。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

PINNED_SOURCE = "pinned"
AUTO_SOURCE = "auto"

_ANAPHORA_RE = re.compile(
    r"(该|这个|此|本|上述|上面的?|刚才的?|刚刚的?|前面的?|那个)\s*模块"
)
_EXPLICIT_ID_RE = re.compile(
    r"(?i)(?:module[_\s]?id\s*[=:：]?\s*|模块\s*(?:id|ID|编号)?\s*[=:：#]?\s*)(\d{1,7})(?!\d)"
)
_QUOTED_RE = re.compile(r"[“\"「『【《]([^”\"」』】》\n]{1,100})[”\"」』】》]")
_NAMED_MODULE_RE = re.compile(
    r"[“\"「『【《]([^”\"」』】》\n]{1,100})[”\"」』】》]\s*(?:这个|该)?\s*模块"
)
_MODULE_ARG_RE = re.compile(
    r"(?i)(?:--module[_-]?id[\s=]+|\\?\"module_id\\?\"\s*:\s*)(\d{1,7})"
)
_WRITE_ACTION_RE = re.compile(
    r"(?i)(create|save|add|import|batch|upload|update)_?(test)?cases?|"
    r"(create|save|add|import)_testcase"
)


def has_module_anaphora(text: str) -> bool:
    return bool(_ANAPHORA_RE.search(text or ""))


def explicit_module_ref(text: str) -> Dict[str, Any]:
    """用户原话里显式的模块：{"module_id": int} 或 {"module_name": str}。"""
    t = text or ""
    m = _EXPLICIT_ID_RE.search(t)
    if m:
        return {"module_id": int(m.group(1))}
    m = _NAMED_MODULE_RE.search(t)
    if m:
        return {"module_name": m.group(1).strip()}
    return {}


def quoted_names(text: str) -> List[str]:
    return [m.group(1).strip() for m in _QUOTED_RE.finditer(text or "") if m.group(1).strip()]


def module_id_from_step_inputs(step_inputs: Iterable[Any]) -> Optional[int]:
    """优先取写入类动作里的 module_id，其次取最后一次出现的 module_id。"""
    write_hit: Optional[int] = None
    any_hit: Optional[int] = None
    for raw in step_inputs or []:
        try:
            blob = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
        except Exception:
            blob = str(raw)
        ids = [int(x) for x in _MODULE_ARG_RE.findall(blob or "")]
        if not ids:
            continue
        any_hit = ids[-1]
        if _WRITE_ACTION_RE.search(blob or ""):
            write_hit = ids[-1]
    return write_hit if write_hit is not None else any_hit


def module_id_from_facts(facts: Dict[str, Any]) -> Optional[int]:
    f = facts if isinstance(facts, dict) else {}
    ctx = f.get("query_context") if isinstance(f.get("query_context"), dict) else {}
    if ctx.get("frozen_module_source") == PINNED_SOURCE and ctx.get("frozen_module_id"):
        return int(ctx["frozen_module_id"])
    res = f.get("target_module_resolution")
    if isinstance(res, dict) and res.get("module_id"):
        return int(res["module_id"])
    disc = f.get("discovery_evidence") if isinstance(f.get("discovery_evidence"), dict) else {}
    for v in (
        ctx.get("frozen_module_id"),
        ctx.get("module_id"),
        disc.get("list_module_id"),
    ):
        if v not in (None, ""):
            try:
                return int(v)
            except (TypeError, ValueError):
                continue
    return None


def _lookup_module_by_name(name: str, project_id: Optional[int]):
    from testcases.models import TestCaseModule

    qs = TestCaseModule.objects.filter(name=name)
    if project_id:
        qs = qs.filter(project_id=int(project_id))
    rows = list(qs[:2])
    return rows[0] if len(rows) == 1 else None


def _lookup_module_by_id(module_id: int, project_id: Optional[int]):
    from testcases.models import TestCaseModule

    qs = TestCaseModule.objects.filter(pk=int(module_id))
    if project_id:
        qs = qs.filter(project_id=int(project_id))
    return qs.first()


def _resolution(mod, *, source: str, evidence: str) -> Dict[str, Any]:
    return {
        "module_id": int(mod.pk),
        "module_name": str(getattr(mod, "name", "") or ""),
        "project_id": getattr(mod, "project_id", None),
        "source": source,
        "evidence": evidence[:200],
    }


def _recent_session_tasks(session, limit: int = 6):
    from orchestrator_integration.models import AgentTask

    if session is None:
        return []
    return list(AgentTask.objects.filter(session=session).order_by("-updated_at")[:limit])


def _resolve_from_task(task, project_id: Optional[int]) -> Optional[Dict[str, Any]]:
    pid = project_id or getattr(task, "project_id", None)
    goal = str(getattr(task, "goal", "") or "")
    ref = explicit_module_ref(goal)
    if ref.get("module_id"):
        mod = _lookup_module_by_id(ref["module_id"], pid)
        if mod is not None:
            return _resolution(mod, source="prior_task", evidence=f"task={task.public_task_id} goal")
    for name in ([ref["module_name"]] if ref.get("module_name") else []) + quoted_names(goal):
        mod = _lookup_module_by_name(name, pid)
        if mod is not None:
            return _resolution(mod, source="prior_task", evidence=f"task={task.public_task_id} goal「{name}」")
    try:
        from orchestrator_integration.models import AgentStep

        inputs = list(
            AgentStep.objects.filter(task=task)
            .order_by("step_number")
            .values_list("tool_input", flat=True)[:200]
        )
    except Exception:
        inputs = []
    mid = module_id_from_step_inputs(inputs)
    if mid is None:
        mid = module_id_from_facts(dict(getattr(task, "facts", None) or {}))
    if mid is not None:
        mod = _lookup_module_by_id(mid, pid)
        if mod is not None:
            return _resolution(mod, source="prior_task", evidence=f"task={task.public_task_id} steps/facts")
    return None


def resolve_target_module(
    goal: str,
    *,
    session=None,
    project_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """返回锁定目标模块；无法唯一确定时返回 None（不猜）。"""
    text = goal or ""
    try:
        ref = explicit_module_ref(text)
        if ref.get("module_id"):
            mod = _lookup_module_by_id(ref["module_id"], project_id)
            if mod is not None:
                return _resolution(mod, source="user_explicit", evidence=f"module_id={mod.pk}")
        if ref.get("module_name"):
            mod = _lookup_module_by_name(ref["module_name"], project_id)
            if mod is not None:
                return _resolution(mod, source="user_explicit", evidence=f"「{mod.name}」")
        if not has_module_anaphora(text):
            return None
        for task in _recent_session_tasks(session):
            res = _resolve_from_task(task, project_id)
            if res is not None:
                return res
    except Exception as exc:
        logger.debug("resolve_target_module skipped: %s", exc)
    return None


def seed_pinned_module(facts: Dict[str, Any], resolution: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out = dict(facts or {})
    if not isinstance(resolution, dict) or not resolution.get("module_id"):
        return out
    ctx = dict(out.get("query_context") or {})
    mid = int(resolution["module_id"])
    ctx["module_id"] = mid
    ctx["frozen_module_id"] = mid
    ctx["frozen_module_source"] = PINNED_SOURCE
    if resolution.get("project_id") is not None and ctx.get("project_id") is None:
        ctx["project_id"] = int(resolution["project_id"])
    out["query_context"] = ctx
    out["target_module_resolution"] = dict(resolution)
    return out


def format_target_module_hint(resolution: Optional[Dict[str, Any]]) -> str:
    if not isinstance(resolution, dict) or not resolution.get("module_id"):
        return ""
    name = resolution.get("module_name") or ""
    label = f"module_id={resolution['module_id']}" + (f"（{name}）" if name else "")
    origin = "用户指定" if resolution.get("source") == "user_explicit" else "承接上一任务"
    return (
        "【目标模块已锁定】"
        f"本任务目标模块：{label}，来源：{origin}。"
        "直接用该 module_id 查询/执行用例，禁止逐个枚举其它模块找用例；"
        "其它模块的查询结果不计入本任务证据。"
    )
