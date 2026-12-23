"""第 3 阶段：执行环境就绪检查。

缺失能力时立即 blocked，列出缺口与恢复路径；不交给模型虚报已执行。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Set  # noqa: F401 — Optional used by gate

from django.utils import timezone


def probe_required_capabilities(
    *,
    required_skills: Optional[Sequence[str]] = None,
    required_builtins: Optional[Sequence[str]] = None,
    mount_execute: bool = True,
    executor_mounted: bool = True,
    skill_names_available: Optional[Sequence[str]] = None,
    mcp_ok: bool = True,
    browser_required: bool = False,
    browser_alive: Optional[bool] = None,
    optional_skills: Optional[Sequence[str]] = None,
    project_id: Optional[int] = None,
    task=None,
    auth_scope: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """探测任务所需能力是否可用。

    required_skills：硬依赖（缺则 blocked）
    optional_skills：仅记录缺口，不阻塞启动
    """
    missing: List[Dict[str, str]] = []
    optional_missing: List[Dict[str, str]] = []
    recovery: List[str] = []

    available: Set[str] = set(skill_names_available or [])
    # 若未提供 available 列表，按项目解析已安装启用的 Skill，授权名单不算可用
    if skill_names_available is None:
        available = resolve_available_skill_names(
            project_id=project_id, task=task, auth_scope=auth_scope
        )

    tool_records: Dict[str, Any] = {}
    try:
        from orchestrator_integration.project_tool_record import (
            resolve_project_tool_records,
        )

        probe_names = [
            str(n).strip()
            for n in list(required_skills or []) + list(optional_skills or [])
            if str(n or "").strip()
        ]
        if probe_names:
            tool_records = resolve_project_tool_records(
                probe_names,
                project_id=project_id,
                task=task,
                auth_scope=auth_scope,
                candidate_names=probe_names,
                executor_mounted=executor_mounted,
                mount_execute=mount_execute,
            )
    except Exception:
        tool_records = {}

    for name in required_skills or []:
        n = str(name or "").strip()
        if not n:
            continue
        rec = tool_records.get(n) if isinstance(tool_records, dict) else None
        if n not in available:
            missing.append(
                {
                    "capability": n,
                    "kind": "skill",
                    "reason": "skill_missing_or_inactive",
                }
            )
            recovery.append(f"在项目 Skills 中启用或安装「{n}」后发送「继续」。")
        elif isinstance(rec, dict) and rec.get("callable") is False and str(
            rec.get("reason") or ""
        ) != "not_authorized":
            missing.append(
                {
                    "capability": n,
                    "kind": "skill",
                    "reason": str(rec.get("reason") or "not_callable"),
                }
            )
            recovery.append(
                f"「{n}」已登记但当前不可调用（{rec.get('reason') or 'not_callable'}），修复目录或挂载后发送「继续」。"
            )

    for name in optional_skills or []:
        n = str(name or "").strip()
        if not n:
            continue
        rec = tool_records.get(n) if isinstance(tool_records, dict) else None
        if n not in available:
            optional_missing.append(
                {
                    "capability": n,
                    "kind": "skill",
                    "reason": "optional_skill_unavailable",
                }
            )
            continue
        if isinstance(rec, dict) and rec.get("callable") is False and str(
            rec.get("reason") or ""
        ) != "not_authorized":
            optional_missing.append(
                {
                    "capability": n,
                    "kind": "skill",
                    "reason": str(rec.get("reason") or "not_callable"),
                }
            )

    if mount_execute and not executor_mounted:
        missing.append(
            {
                "capability": "execute_skill_script",
                "kind": "builtin",
                "reason": "executor_not_mounted",
            }
        )
        recovery.append(
            "服务端将自动挂载执行工具；勿要求用户重挂。若仍失败请检查分区 allowlist。"
        )

    for b in required_builtins or []:
        # builtins 由运行时挂载；此处仅记录期望
        _ = b

    if not mcp_ok:
        missing.append(
            {
                "capability": "mcp",
                "kind": "mcp",
                "reason": "mcp_unavailable",
            }
        )
        recovery.append("检查 MCP 连接与凭证后发送「继续」；可先用已挂载 Skill 路径。")

    if browser_required and browser_alive is False:
        missing.append(
            {
                "capability": "browser_session",
                "kind": "browser",
                "reason": "browser_not_alive",
            }
        )
        recovery.append(
            "重新建立 Playwright/浏览器会话后发送「继续」；勿重复下单或重放已成功副作用。"
        )

    ok = len(missing) == 0
    return {
        "ok": ok,
        "missing": missing,
        "optional_missing": optional_missing,
        "recovery": recovery,
        "blocker_code": "missing_capability" if not ok else "",
        "message": (
            "执行环境缺少必要能力："
            + ", ".join(m["capability"] for m in missing)
            if not ok
            else "ready"
        ),
        "tool_records": tool_records,
    }


def required_skills_from_manifest(manifest: Optional[Dict[str, Any]]) -> List[str]:
    """兼容旧接口：返回清单中全部工具名（含 fallback）。"""
    names: List[str] = []
    for step in (manifest or {}).get("steps") or []:
        for t in step.get("tools") or []:
            if t and t not in names:
                names.append(str(t))
    return names


def required_primary_skills_for_probe(
    manifest: Optional[Dict[str, Any]],
    *,
    current_stage: str = "",
    completed_stage_ids: Optional[Sequence[str]] = None,
    task_plan: Optional[Dict[str, Any]] = None,
) -> Dict[str, List[str]]:
    """环境探测只要求「当前未完成步骤的主候选」，fallback 不硬拦。

    避免整份计划把 playwright-cli / url-reader 等备用路径当成启动前置，
    导致任务一开局就 blocked（真实回归里工具本可挂载运行）。
    """
    completed = {str(x) for x in (completed_stage_ids or []) if x}
    primary: List[str] = []
    optional: List[str] = []

    # 优先从 task_plan 节点读取 primary vs fallback
    nodes = []
    if isinstance(task_plan, dict):
        nodes = list(task_plan.get("nodes") or [])
    if not nodes:
        for step in (manifest or {}).get("steps") or []:
            if not isinstance(step, dict):
                continue
            sid = str(step.get("step_id") or "")
            if sid and sid in completed:
                continue
            if current_stage and sid and sid != current_stage:
                # 只盯当前阶段；若无 current 则取第一个未完成
                if primary or optional:
                    continue
            tools = [str(t) for t in (step.get("tools") or []) if t]
            # manifest 未区分时：第一个视作 primary，其余 optional
            if tools:
                if tools[0] not in primary:
                    primary.append(tools[0])
                for t in tools[1:]:
                    if t not in optional and t not in primary:
                        optional.append(t)
            if current_stage and sid == current_stage:
                break
            if not current_stage and (primary or optional):
                break
        return {"primary": primary, "optional": optional}

    # 有结构化 plan：按节点
    selected = None
    for node in nodes:
        if not isinstance(node, dict):
            continue
        nid = str(node.get("node_id") or node.get("stage_id") or "")
        if nid and nid in completed:
            continue
        if current_stage and nid == current_stage:
            selected = node
            break
        if selected is None:
            selected = node
    if selected is None and nodes:
        selected = nodes[0] if isinstance(nodes[0], dict) else None

    def _names(raw) -> List[str]:
        out: List[str] = []
        for t in raw or []:
            if isinstance(t, dict):
                n = str(t.get("skill") or t.get("name") or "")
            else:
                n = str(t or "")
            if n and n not in out:
                out.append(n)
        return out

    if selected:
        primary = _names(selected.get("primary_candidates") or [])
        optional = _names(selected.get("fallback_candidates") or [])
        # 去掉与 primary 重复的 optional
        optional = [n for n in optional if n not in primary]

    return {"primary": primary, "optional": optional}


def resolve_available_skill_names(
    *,
    auth_scope: Optional[Dict[str, Any]] = None,
    mounted_tool_names: Optional[Sequence[str]] = None,
    project_id: Optional[int] = None,
    task=None,
) -> Set[str]:
    """按项目解析已安装启用的 Skill。授权名单只表示已授权，不表示环境就绪。"""
    available: Set[str] = set()
    try:
        from orchestrator_integration.project_tool_record import (
            installed_enabled_skill_names,
            resolve_task_project_id,
        )

        pid = resolve_task_project_id(task, project_id)
        available |= installed_enabled_skill_names(project_id=pid, task=task)
    except Exception:
        try:
            from skills.models import Skill

            qs = Skill.objects.filter(is_active=True)
            if project_id not in (None, "", 0, "0"):
                qs = qs.filter(project_id=int(project_id))
            available |= set(qs.values_list("name", flat=True))
        except Exception:
            pass
        try:
            from orchestrator_integration.project_tool_record import (
                list_bundled_skill_names,
            )

            available |= set(list_bundled_skill_names())
        except Exception:
            pass

    # 挂载的是执行器/内置工具名，不是 Skill 安装证明；仅保留非授权语义的工具名
    _ = auth_scope
    for n in mounted_tool_names or []:
        if n:
            available.add(str(n))

    return available


def apply_env_readiness_unique_gate(
    facts: Optional[Dict[str, Any]],
    probe: Dict[str, Any],
) -> Dict[str, Any]:
    """环境探测结果写为唯一启动门：ok 时清能力类粘滞；失败时独占 unique_blocker。"""
    out = dict(facts or {})
    code = str(probe.get("blocker_code") or "missing_capability")
    checked_at = timezone.now().isoformat()
    if probe.get("ok"):
        out["env_readiness"] = {
            "ok": True,
            "missing": [],
            "optional_missing": list(probe.get("optional_missing") or []),
            "checked_at": checked_at,
            "unique_gate": True,
        }
        # 清掉环境类粘滞，避免与其它 unique_blocker 打架
        ub = out.get("unique_blocker") if isinstance(out.get("unique_blocker"), dict) else {}
        ub_code = str((ub or {}).get("blocker_code") or "")
        if ub_code in {
            "missing_capability",
            "missing_environment",
            "env_readiness_probe_error",
            "executor_not_mounted",
        }:
            out.pop("unique_blocker", None)
        halt = str(out.get("halt_agent_loop_reason") or "")
        if halt in {
            "missing_capability",
            "missing_environment",
            "env_readiness_probe_error",
        }:
            out.pop("halt_agent_loop", None)
            out.pop("halt_agent_loop_reason", None)
        return out

    out["env_readiness"] = {
        "ok": False,
        "missing": list(probe.get("missing") or []),
        "recovery": list(probe.get("recovery") or []),
        "checked_at": checked_at,
        "unique_gate": True,
        "blocker_code": code,
    }
    # 独占：覆盖其它非人等待阻塞，避免多路并发拦
    prior = out.get("unique_blocker") if isinstance(out.get("unique_blocker"), dict) else {}
    prior_code = str((prior or {}).get("blocker_code") or "")
    humanish = prior_code in {
        "waiting_user_captcha",
        "captcha_required",
        "waiting_approval",
        "awaiting_approval",
        "waiting_skill_authorization",
    }
    if not humanish:
        out["unique_blocker"] = {
            "blocker_code": code,
            "wait_kind": code,
            "source": "env_readiness",
            "unique_gate": True,
            "missing": list(probe.get("missing") or []),
            "message": str(probe.get("message") or "missing_capability")[:400],
            "recovery": "；".join(probe.get("recovery") or [])[:500],
            "at": checked_at,
        }
        out["halt_agent_loop"] = True
        out["halt_agent_loop_reason"] = code
    return out


def block_task_for_missing_env(
    task,
    probe: Dict[str, Any],
) -> Dict[str, Any]:
    """将任务标为 blocked，并持久化缺口与恢复路径（唯一环境门）。"""
    from orchestrator_integration.agent_runtime import append_event, apply_acceptance

    if task is None:
        return {"action": "no_task"}
    if probe.get("ok"):
        try:
            facts = apply_env_readiness_unique_gate(
                dict(getattr(task, "facts", None) or {}), probe
            )
            task.facts = facts
            type(task).objects.filter(pk=task.pk).update(
                facts=facts, updated_at=timezone.now()
            )
        except Exception:
            pass
        return {"action": "ready", "status": getattr(task, "status", "")}

    reasons = [probe.get("message") or "missing_capability"]
    reasons.extend(
        f"{m.get('capability')}:{m.get('reason')}" for m in (probe.get("missing") or [])
    )
    recovery = "；".join(probe.get("recovery") or []) or (
        "补齐缺失能力后发送「继续」，保留原任务进度与授权。"
    )
    acceptance = {
        "ok": False,
        "reasons": reasons,
        "blockers": [
            {
                "blocker_code": probe.get("blocker_code") or "missing_capability",
                "recovery": recovery,
                "missing": probe.get("missing") or [],
                "step": "env_readiness",
                "unique_gate": True,
            }
        ],
        "recovery": recovery,
        "closure": True,
        "root_cause": probe.get("blocker_code") or "missing_capability",
    }
    st = str(getattr(task, "status", "") or "")
    if st in {"completed", "failed", "cancelled", "cancelling"}:
        return {"action": "already_terminal", "status": st}

    evt = apply_acceptance(task, acceptance)
    try:
        facts = apply_env_readiness_unique_gate(
            dict(getattr(task, "facts", None) or {}), probe
        )
        task.facts = facts
        type(task).objects.filter(pk=task.pk).update(
            facts=facts, updated_at=timezone.now()
        )
        append_event(
            task,
            "env_readiness",
            status="blocked",
            payload=facts.get("env_readiness") or {},
        )
    except Exception:
        pass
    return {
        "action": "blocked",
        "status": "blocked",
        "acceptance": acceptance,
        "event": evt,
        "probe": probe,
    }
