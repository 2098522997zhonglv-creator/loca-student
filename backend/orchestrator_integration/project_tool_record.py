"""按项目解析工具记录：候选 / 已授权 / 已安装启用 / 执行器可调用分开判定。

环境预检与工具执行共用本模块，避免把授权名单当成已安装可用。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

from orchestrator_integration.skill_catalog import load_skill_catalog


class BundledSkillRecord:
    """打包目录中的平台 Skill，供运行时读取说明并执行脚本。"""

    def __init__(self, name: str, skill_content: str, path: Path):
        self.name = name
        self.skill_content = skill_content
        self.is_active = True
        self.skill_path = str(path)
        self.id = None
        self.project_id = None
        self._path = path

    def get_full_path(self) -> str:
        return str(self._path)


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


def platform_shared_skill_names() -> Set[str]:
    """平台预置 Skill 名称：目录登记名与打包目录中的 SKILL.md 名。"""
    names: Set[str] = set()
    try:
        names |= {str(n).strip() for n in load_skill_catalog().skills.keys() if n}
    except Exception:
        pass
    root = bundled_skills_root()
    if root.is_dir():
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
                parsed = ""
                for line in text.splitlines()[:20]:
                    if line.lower().startswith("name:"):
                        parsed = line.split(":", 1)[1].strip()
                        break
                if parsed:
                    names.add(parsed)
        except Exception:
            pass
    return {n for n in names if n}


def is_platform_shared_skill(name: str) -> bool:
    want = _norm_name(name)
    if not want:
        return False
    if want in platform_shared_skill_names():
        return True
    return bundled_skill_dir(want) is not None


def _bundled_skill_record(name: str) -> Optional[BundledSkillRecord]:
    path = bundled_skill_dir(name)
    if path is None:
        return None
    skill_md = path / "SKILL.md"
    try:
        content = skill_md.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        content = ""
    return BundledSkillRecord(name=_norm_name(name), skill_content=content, path=path)


def _lookup_platform_db_skill(qs, *, active_only: bool):
    if active_only:
        return qs.filter(is_active=True).order_by("id").first()
    hit = qs.filter(is_active=True).order_by("id").first()
    if hit is not None:
        return hit
    return qs.order_by("id").first()


def lookup_project_skill(
    name: str,
    project_id: Optional[int] = None,
    *,
    active_only: bool = False,
):
    """按项目查找 Skill。

    用户上传的同名 Skill 只认本项目记录。平台预置 Skill 在本项目没有覆盖
    记录时，回落到其它项目已安装副本或打包目录，避免运行时注册表被滤空。
    """
    want = _norm_name(name)
    if not want:
        return None
    try:
        from skills.models import Skill
    except Exception:
        Skill = None  # type: ignore[assignment]
    pid = None
    if project_id not in (None, "", 0, "0"):
        try:
            pid = int(project_id)
        except (TypeError, ValueError):
            pid = None
    try:
        qs = Skill.objects.filter(name=want) if Skill is not None else None
        if pid and qs is not None:
            skill = qs.filter(project_id=pid).first()
            if skill is not None:
                if active_only and not bool(getattr(skill, "is_active", False)):
                    return None
                return skill
            if not is_platform_shared_skill(want):
                return None
            platform = _lookup_platform_db_skill(qs, active_only=active_only)
            if platform is not None:
                return platform
            bundled = _bundled_skill_record(want)
            if bundled is None:
                return None
            if active_only and not bundled.is_active:
                return None
            return bundled
        if qs is None:
            if is_platform_shared_skill(want):
                return _bundled_skill_record(want)
            return None
        if pid is None and is_platform_shared_skill(want) and not qs.exists():
            return _bundled_skill_record(want)
        if active_only:
            qs = qs.filter(is_active=True)
        return qs.first()
    except Exception:
        # 异步流里直接查库会失败；平台预置 Skill 仍可从打包目录读取。
        if is_platform_shared_skill(want):
            bundled = _bundled_skill_record(want)
            if bundled is None:
                return None
            if active_only and not bundled.is_active:
                return None
            return bundled
        return None


def list_visible_project_skill_names(
    project_id: Optional[int] = None,
    *,
    active_only: bool = True,
) -> List[str]:
    """当前项目运行时可见的 Skill 名：本项目记录 + 未覆盖的平台预置。"""
    pid = None
    if project_id not in (None, "", 0, "0"):
        try:
            pid = int(project_id)
        except (TypeError, ValueError):
            pid = None
    names: Set[str] = set()
    inactive: Set[str] = set()
    try:
        from skills.models import Skill

        qs = Skill.objects.all()
        if pid:
            local = qs.filter(project_id=pid)
            if active_only:
                names |= {
                    str(n).strip()
                    for n in local.filter(is_active=True).values_list("name", flat=True)
                    if n
                }
            else:
                names |= {
                    str(n).strip() for n in local.values_list("name", flat=True) if n
                }
            inactive = {
                str(n).strip()
                for n in Skill.objects.filter(project_id=pid, is_active=False).values_list(
                    "name", flat=True
                )
                if n
            }
        else:
            if active_only:
                qs = qs.filter(is_active=True)
            names |= {str(n).strip() for n in qs.values_list("name", flat=True) if n}
    except Exception:
        pass
    if pid:
        for shared in platform_shared_skill_names():
            if shared in inactive:
                continue
            try:
                rec = lookup_project_skill(shared, pid, active_only=active_only)
            except Exception:
                rec = _bundled_skill_record(shared)
            if rec is None:
                continue
            if active_only and not bool(getattr(rec, "is_active", False)):
                continue
            names.add(shared)
    return sorted(names)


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
    try:
        names: Set[str] = set(list_visible_project_skill_names(pid, active_only=True))
    except Exception:
        names = set()
    inactive: Set[str] = set()
    if pid:
        try:
            from skills.models import Skill

            inactive = {
                str(n).strip()
                for n in Skill.objects.filter(project_id=pid, is_active=False).values_list(
                    "name", flat=True
                )
                if n
            }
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
