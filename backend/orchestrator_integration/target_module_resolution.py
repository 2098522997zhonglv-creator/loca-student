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
RULE_VERSION = 2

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


def explicit_module_ids(text: str) -> List[int]:
    return [int(m.group(1)) for m in _EXPLICIT_ID_RE.finditer(text or "")]


def explicit_module_ref(text: str) -> Dict[str, Any]:
    """用户原话里显式的模块：{"module_id": int} 或 {"module_name": str}。"""
    t = text or ""
    ids = explicit_module_ids(t)
    if len(ids) == 1:
        return {"module_id": ids[0]}
    if len(ids) > 1:
        return {"module_ids": ids}
    m = _NAMED_MODULE_RE.search(t)
    if m:
        return {"module_name": m.group(1).strip()}
    return {}


def quoted_names(text: str) -> List[str]:
    return [m.group(1).strip() for m in _QUOTED_RE.finditer(text or "") if m.group(1).strip()]


def module_id_from_step_inputs(step_inputs: Iterable[Any]) -> Optional[int]:
    """只取写入类动作（保存/创建用例）里的 module_id；纯查询枚举不算目标。"""
    write_hit: Optional[int] = None
    for raw in step_inputs or []:
        try:
            blob = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
        except Exception:
            blob = str(raw)
        if not _WRITE_ACTION_RE.search(blob or ""):
            continue
        ids = [int(x) for x in _MODULE_ARG_RE.findall(blob or "")]
        if ids:
            write_hit = ids[-1]
    return write_hit


def module_id_from_facts(facts: Dict[str, Any]) -> Optional[int]:
    """只承接按当前规则锁定过的目标；探索性查询留下的 query_context 不算。"""
    f = facts if isinstance(facts, dict) else {}
    res = f.get("target_module_resolution")
    if (
        isinstance(res, dict)
        and res.get("module_id")
        and int(res.get("rule_version") or 0) >= RULE_VERSION
    ):
        return int(res["module_id"])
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


def _needs_confirmation(conflict: str, **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "module_id": None,
        "module_name": "",
        "source": extra.pop("source", "prior_task"),
        "evidence": str(extra.pop("evidence", "") or "")[:200],
        "needs_confirmation": True,
        "conflict": conflict,
        "rule_version": RULE_VERSION,
    }
    out.update(extra)
    return out


def _resolution(mod, *, source: str, evidence: str) -> Dict[str, Any]:
    return {
        "module_id": int(mod.pk),
        "module_name": str(getattr(mod, "name", "") or ""),
        "project_id": getattr(mod, "project_id", None),
        "source": source,
        "evidence": evidence[:200],
        "rule_version": RULE_VERSION,
    }


def _recent_session_tasks(session, limit: int = 12):
    from orchestrator_integration.models import AgentTask

    if session is None:
        return []
    return list(AgentTask.objects.filter(session=session).order_by("-updated_at")[:limit])


def _recent_written_module(session, tasks, project_id: Optional[int]) -> Optional[Dict[str, Any]]:
    """会话期间新保存的用例所在模块（「该模块」最常指刚保存到的模块）。"""
    from testcases.models import TestCase

    since = getattr(session, "created_at", None)
    starts = [getattr(t, "created_at", None) for t in tasks or []]
    starts = [s for s in starts if s is not None]
    if since is None and starts:
        since = min(starts)
    if since is None:
        return None
    qs = TestCase.objects.filter(created_at__gte=since)
    if project_id:
        qs = qs.filter(project_id=int(project_id))
    row = qs.select_related("module").order_by("-created_at").first()
    if row is None or row.module is None:
        return None
    return _resolution(row.module, source="prior_task", evidence=f"recent_saved_case={row.pk}")


def _resolve_from_task(task, project_id: Optional[int]) -> Optional[Dict[str, Any]]:
    pid = project_id or getattr(task, "project_id", None)
    facts = dict(getattr(task, "facts", None) or {})
    stored = None
    try:
        from orchestrator_integration.task_goal import stored_task_goal

        stored = stored_task_goal(facts)
    except Exception:
        stored = None
    if stored is not None and stored.module_id:
        ref = {"module_id": int(stored.module_id)}
        goal = stored.raw or ""
    elif stored is not None:
        goal = stored.raw or ""
        ref = explicit_module_ref(goal)
    else:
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
    mid = module_id_from_facts(facts)
    label = "pinned"
    if mid is None:
        mid = module_id_from_step_inputs(inputs)
        label = "write_steps"
    if mid is not None:
        mod = _lookup_module_by_id(mid, pid)
        if mod is not None:
            return _resolution(mod, source="prior_task", evidence=f"task={task.public_task_id} {label}")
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
        if ref.get("module_ids"):
            return _needs_confirmation(
                "本轮目标同时写了多个模块编号，不能沿用上一任务",
                source="user_explicit",
                requested_module_ids=list(ref["module_ids"]),
            )
        if ref.get("module_id"):
            mod = _lookup_module_by_id(ref["module_id"], project_id)
            if mod is not None:
                return _resolution(mod, source="user_explicit", evidence=f"module_id={mod.pk}")
            return _needs_confirmation(
                f"module_id={ref['module_id']} 在当前项目中不存在，不能改沿用上一任务",
                source="user_explicit",
                requested_module_id=ref["module_id"],
            )
        if ref.get("module_name"):
            mod = _lookup_module_by_name(ref["module_name"], project_id)
            if mod is not None:
                return _resolution(mod, source="user_explicit", evidence=f"「{mod.name}」")
            return _needs_confirmation(
                f"模块「{ref['module_name']}」无法唯一确定，不能改沿用上一任务",
                source="user_explicit",
                requested_module_name=ref["module_name"],
            )
        if not has_module_anaphora(text):
            return None
        tasks = _recent_session_tasks(session)
        for task in tasks:
            res = _resolve_from_task(task, project_id)
            if res is not None:
                return res
        return _recent_written_module(session, tasks, project_id)
    except Exception as exc:
        logger.debug("resolve_target_module skipped: %s", exc)
    return None


def seed_pinned_module(facts: Dict[str, Any], resolution: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out = dict(facts or {})
    if not isinstance(resolution, dict):
        return out
    record = {
        "module_id": resolution.get("module_id"),
        "module_name": resolution.get("module_name") or "",
        "source": resolution.get("source") or "",
        "evidence": resolution.get("evidence") or "",
        "inherited": resolution.get("source") == "prior_task",
        "needs_confirmation": bool(resolution.get("needs_confirmation")),
        "conflict": resolution.get("conflict") or "",
    }
    out["plan_inputs"] = {"target_module": record}
    out["target_module_resolution"] = dict(resolution)
    if record["needs_confirmation"] or not resolution.get("module_id"):
        return out
    ctx = dict(out.get("query_context") or {})
    mid = int(resolution["module_id"])
    ctx["module_id"] = mid
    ctx["frozen_module_id"] = mid
    ctx["frozen_module_source"] = PINNED_SOURCE
    if resolution.get("project_id") is not None and ctx.get("project_id") is None:
        ctx["project_id"] = int(resolution["project_id"])
    out["query_context"] = ctx
    return out


def format_target_module_hint(resolution: Optional[Dict[str, Any]]) -> str:
    if not isinstance(resolution, dict):
        return ""
    if resolution.get("needs_confirmation"):
        return (
            "【目标模块待确认】"
            + str(resolution.get("conflict") or "继承模块与本轮目标不一致")
            + "。请先确认 module_id，不要隐式沿用上一任务。"
        )
    if not resolution.get("module_id"):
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
