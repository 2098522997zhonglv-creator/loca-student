"""按项目解析工具记录：候选 / 已授权 / 已安装启用 / 执行器可调用分开判定。

环境预检与工具执行共用本模块，避免把授权名单当成已安装可用。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

from orchestrator_integration.skill_catalog import load_skill_catalog


def _norm_name(name: Any) -> str:
    return str(name or "").strip()


def _as_name_set(values: Optional[Iterable[Any]]) -> Set[str]:
    return {n for n in (_norm_name(v) for v in (values or [])) if n}


def bundled_skills_root() -> Path:
    return Path(__file__).resolve().parents[2] / "bundled_skills"


def list_bundled_skill_names() -> Set[str]:
    names: Set[str] = set()
    root = bundled_skills_root()
    if not root.is_dir():
        return names
    try:
        for child in root.iterdir():
            if not child.is_dir():
                continue
            names.add(child.name)
            skill_md = child / "SKILL.md"
            if not skill_md.is_file():
                continue
            try:
                text = skill_md.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            for line in text.splitlines()[:20]:
                if line.lower().startswith("name:"):
                    parsed = line.split(":", 1)[1].strip()
                    if parsed:
                        names.add(parsed)
                    break
    except Exception:
        pass
    return names


def bundled_skill_dir(name: str) -> Optional[Path]:
    want = _norm_name(name)
    if not want:
        return None
    root = bundled_skills_root()
    direct = root / want
    if direct.is_dir() and (direct / "SKILL.md").is_file():
        return direct
    if not root.is_dir():
        return None
    try:
        for child in root.iterdir():
            if not child.is_dir():
                continue
            skill_md = child / "SKILL.md"
            if not skill_md.is_file():
                continue
            try:
                text = skill_md.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            for line in text.splitlines()[:20]:
                if line.lower().startswith("name:") and line.split(":", 1)[1].strip() == want:
                    return child
    except Exception:
        return None
    return None


def resolve_task_project_id(task=None, project_id: Optional[int] = None) -> Optional[int]:
    if project_id not in (None, "", 0, "0"):
        try:
            return int(project_id)
        except (TypeError, ValueError):
            pass
    if task is None:
        return None
    pid = getattr(task, "project_id", None)
    if pid not in (None, "", 0, "0"):
        try:
            return int(pid)
        except (TypeError, ValueError):
            pass
    session = getattr(task, "session", None)
    sp = getattr(session, "project_id", None) if session is not None else None
    if sp not in (None, "", 0, "0"):
        try:
            return int(sp)
        except (TypeError, ValueError):
            return None
    return None


def collect_authorized_skill_names(
    *,
    task=None,
    auth_scope: Optional[Dict[str, Any]] = None,
    extra: Optional[Iterable[Any]] = None,
) -> Set[str]:
    names: Set[str] = set(_as_name_set(extra))
    scope = dict(auth_scope or {})
    facts: Dict[str, Any] = {}
    if task is not None:
        if not scope:
            scope = dict(getattr(task, "auth_scope", None) or {})
        facts = dict(getattr(task, "facts", None) or {})
    for key in ("allowed_skills", "granted_skills", "effective_allowlist", "allowlist"):
        names |= _as_name_set(scope.get(key))
    names |= _as_name_set(facts.get("granted_auxiliary"))
    names |= _as_name_set(facts.get("activated_fallbacks"))
    names |= _as_name_set(facts.get("granted_skills"))
    return names


def lookup_project_skill(
    name: str,
    project_id: Optional[int] = None,
    *,
    active_only: bool = False,
):
    """按项目查找 Skill。有项目 ID 时绝不回落到其它项目的同名记录。"""
    want = _norm_name(name)
    if not want:
        return None
    try:
        from skills.models import Skill
    except Exception:
        return None
    qs = Skill.objects.filter(name=want)
    pid = None
    if project_id not in (None, "", 0, "0"):
        try:
            pid = int(project_id)
        except (TypeError, ValueError):
            pid = None
    if pid:
        skill = qs.filter(project_id=pid).first()
        if skill is None:
            return None
        if active_only and not bool(getattr(skill, "is_active", False)):
            return None
        return skill
    if active_only:
        qs = qs.filter(is_active=True)
    return qs.first()


def _skill_dir_ready(skill) -> bool:
    if skill is None:
        return False
    try:
        path = skill.get_full_path()
    except Exception:
        path = None
    return bool(path and os.path.isdir(path))


def parse_skill_capability_contract(
    *,
    skill_name: str = "",
    skill_content: str = "",
    catalog_entry: Any = None,
) -> Dict[str, Any]:
    """读取能力声明、输入输出、风险等级和证据类型。目录内置 Skill 有缺省值。"""
    name = _norm_name(skill_name)
    entry = catalog_entry
    if entry is None and name:
        try:
            entry = load_skill_catalog().get(name)
        except Exception:
            entry = None

    contract = {
        "capability": name,
        "inputs": ["command"],
        "outputs": "Skill 脚本结果",
        "risk": str(getattr(entry, "side_effect", "") or "unknown"),
        "evidence_type": "tool_output",
        "source": "catalog_default" if entry is not None else "undeclared",
    }
    if entry is not None:
        contract["inputs"] = ["command", "action"]
        if getattr(entry, "inputs", None):
            contract["inputs"] = list(entry.inputs)
        if getattr(entry, "outputs", None):
            contract["outputs"] = entry.outputs
        if getattr(entry, "risk", None):
            contract["risk"] = entry.risk
        if getattr(entry, "evidence_type", None):
            contract["evidence_type"] = entry.evidence_type

    frontmatter = _frontmatter_from_skill_md(skill_content)
    if frontmatter:
        cap = frontmatter.get("capability") or frontmatter.get("name") or name
        if cap:
            contract["capability"] = str(cap).strip()
        if frontmatter.get("inputs") is not None:
            contract["inputs"] = _normalize_io_list(frontmatter.get("inputs"))
        if frontmatter.get("outputs") is not None:
            outputs = frontmatter.get("outputs")
            contract["outputs"] = (
                ", ".join(_normalize_io_list(outputs))
                if isinstance(outputs, (list, tuple))
                else str(outputs)
            )
        risk = frontmatter.get("risk") or frontmatter.get("risk_level")
        if risk:
            contract["risk"] = str(risk).strip()
        evidence = frontmatter.get("evidence_type") or frontmatter.get("evidence")
        if evidence:
            contract["evidence_type"] = str(evidence).strip()
        contract["source"] = "skill_md"

    contract["complete"] = bool(
        contract.get("capability")
        and contract.get("inputs")
        and contract.get("outputs")
        and contract.get("risk")
        and contract.get("evidence_type")
    )
    return contract


def _normalize_io_list(raw: Any) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw.strip()] if raw.strip() else []
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [str(raw).strip()] if str(raw).strip() else []


def _frontmatter_from_skill_md(content: str) -> Dict[str, Any]:
    text = content or ""
    if not text.startswith("---"):
        return {}
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}
    try:
        import yaml

        data = yaml.safe_load(parts[1]) or {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def skill_contract_allows_integration(name: str, contract: Dict[str, Any]) -> bool:
    """目录内置 Skill 沿用既有声明；新增 Skill 须具备四项合同字段。"""
    want = _norm_name(name)
    try:
        if load_skill_catalog().get(want) is not None:
            return True
    except Exception:
        pass
    if want in list_bundled_skill_names():
        return True
    return bool((contract or {}).get("complete"))


def resolve_project_tool_record(
    name: str,
    *,
    project_id: Optional[int] = None,
    task=None,
    auth_scope: Optional[Dict[str, Any]] = None,
    authorized_names: Optional[Iterable[Any]] = None,
    candidate_names: Optional[Iterable[Any]] = None,
    executor_mounted: bool = True,
    mount_execute: bool = True,
    skill_content: str = "",
) -> Dict[str, Any]:
    """解析单个工具在指定项目下的四轴状态。"""
    want = _norm_name(name)
    pid = resolve_task_project_id(task, project_id)
    authorized_set = collect_authorized_skill_names(
        task=task, auth_scope=auth_scope, extra=authorized_names
    )
    candidates = _as_name_set(candidate_names)
    skill = lookup_project_skill(want, pid, active_only=False)
    bundled_dir = bundled_skill_dir(want)
    bundled = bundled_dir is not None
    installed = skill is not None or bundled
    enabled = False
    if skill is not None:
        enabled = bool(getattr(skill, "is_active", False))
    elif bundled:
        # 平台预置 Skill：本项目没有覆盖记录时，打包目录视为已安装启用
        enabled = True

    content = skill_content or (getattr(skill, "skill_content", "") if skill is not None else "")
    if not content and bundled_dir is not None:
        try:
            content = (bundled_dir / "SKILL.md").read_text(encoding="utf-8", errors="ignore")
        except Exception:
            content = ""
    contract = parse_skill_capability_contract(skill_name=want, skill_content=content)
    contract_ok = skill_contract_allows_integration(want, contract)

    candidate = bool(
        want
        and (
            want in candidates
            or want in authorized_set
            or skill is not None
            or bundled
            or contract_ok
        )
    )
    authorized = want in authorized_set
    installed_enabled = bool(installed and enabled)
    skill_dir_ok = _skill_dir_ready(skill) if skill is not None else bool(bundled)
    executor_callable = bool(
        installed_enabled
        and skill_dir_ok
        and ((not mount_execute) or bool(executor_mounted))
    )
    callable_now = bool(authorized and installed_enabled and executor_callable)

    reason = ""
    if not want:
        reason = "empty_name"
    elif not installed:
        reason = "skill_missing"
    elif not enabled:
        reason = "skill_inactive"
    elif not skill_dir_ok:
        reason = "skill_dir_missing"
    elif mount_execute and not executor_mounted:
        reason = "executor_not_mounted"
    elif not authorized:
        reason = "not_authorized"
    elif not contract_ok:
        reason = "skill_contract_incomplete"

    return {
        "name": want,
        "project_id": pid,
        "candidate": candidate,
        "authorized": authorized,
        "installed": installed,
        "enabled": enabled,
        "installed_enabled": installed_enabled,
        "executor_callable": executor_callable,
        "callable": callable_now,
        "skill_id": getattr(skill, "id", None) if skill is not None else None,
        "skill_project_id": getattr(skill, "project_id", None) if skill is not None else None,
        "bundled": bundled,
        "contract": contract,
        "contract_ok": contract_ok,
        "reason": reason,
    }


def resolve_project_tool_records(
    names: Sequence[str],
    **kwargs: Any,
) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for name in names or []:
        rec = resolve_project_tool_record(name, **kwargs)
        if rec.get("name"):
            out[str(rec["name"])] = rec
    return out


def installed_enabled_skill_names(
    *,
    project_id: Optional[int] = None,
    task=None,
) -> Set[str]:
    """环境是否具备该 Skill：只看本项目安装启用或平台预置，不看授权名单。"""
    pid = resolve_task_project_id(task, project_id)
    names: Set[str] = set()
    try:
        from skills.models import Skill

        qs = Skill.objects.filter(is_active=True)
        if pid:
            qs = qs.filter(project_id=pid)
        names |= {str(n).strip() for n in qs.values_list("name", flat=True) if n}
        if pid:
            # 本项目已有记录但未启用的名字，不能被打包目录重新算作可用
            inactive = {
                str(n).strip()
                for n in Skill.objects.filter(project_id=pid, is_active=False).values_list(
                    "name", flat=True
                )
                if n
            }
        else:
            inactive = set()
    except Exception:
        inactive = set()
    for bundled in list_bundled_skill_names():
        if bundled not in inactive:
            names.add(bundled)
    return {n for n in names if n}


def current_action_callable(
    name: str,
    *,
    project_id: Optional[int] = None,
    task=None,
    auth_scope: Optional[Dict[str, Any]] = None,
    authorized_names: Optional[Iterable[Any]] = None,
    executor_mounted: bool = True,
    mount_execute: bool = True,
) -> bool:
    rec = resolve_project_tool_record(
        name,
        project_id=project_id,
        task=task,
        auth_scope=auth_scope,
        authorized_names=authorized_names,
        executor_mounted=executor_mounted,
        mount_execute=mount_execute,
    )
    return bool(rec.get("callable"))


def resume_after_authorization(
    task,
    *,
    skill_name: str = "",
    project_id: Optional[int] = None,
    executor_mounted: bool = True,
) -> Dict[str, Any]:
    """授权落库后判断能否从原步骤恢复；可用时不要求用户重发整个任务。"""
    if task is None:
        return {
            "ok": False,
            "retry_current_action": False,
            "require_user_resend": False,
            "reason": "no_task",
        }
    stage = str(getattr(task, "current_stage", "") or "")
    facts = dict(getattr(task, "facts", None) or {})
    step = stage or str(facts.get("current_step") or facts.get("blocked_step") or "")
    name = _norm_name(skill_name)
    rec = None
    callable_now = False
    if name:
        rec = resolve_project_tool_record(
            name,
            project_id=project_id,
            task=task,
            executor_mounted=executor_mounted,
            mount_execute=True,
        )
        callable_now = bool(rec.get("callable"))
    return {
        "ok": callable_now,
        "authorized": bool((rec or {}).get("authorized")),
        "callable": callable_now,
        "installed_enabled": bool((rec or {}).get("installed_enabled")),
        "executor_callable": bool((rec or {}).get("executor_callable")),
        "retry_current_action": callable_now,
        "resume_from_step": step,
        "require_user_resend": False,
        "record": rec,
        "reason": "" if callable_now else str((rec or {}).get("reason") or "not_callable"),
    }
