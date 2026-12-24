"""结构化工具调用的前置校验：排序参数、shell 元字符，以及 action/params 编译。"""

from __future__ import annotations

import json
import re
import shlex
from typing import Any, Dict, Optional

_ORDERING_SPACE_RE = re.compile(r"(?i)(--ordering)\s+(-[^\s]+)")
_SHELL_META_RE = re.compile(r"[&;|`\n\r]|\$\(|\brem\b", re.IGNORECASE)
_ACTION_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_FLAG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_SKILL_CLI = {
    "loca-stude": "python loca_stude_tools.py",
    "loca_stude": "python loca_stude_tools.py",
    "loca-stude-skill": "python loca_stude_tools.py",
    "ui-automation": "python ui_automation_tools.py",
    "ui-automation-skill": "python ui_automation_tools.py",
    "api-automation": "python api_automation_tools.py",
    "api-automation-skill": "python api_automation_tools.py",
}
_STORE_TRUE_FLAGS = frozenset(
    {
        "all",
        "is_optimization",
        "wait_result",
        "refresh",
        "headless",
        "is_default",
        "is_iframe",
        "is_enabled",
    }
)


def looks_like_loca_tools_command(skill_name: str = "", command: str = "") -> bool:
    skill = str(skill_name or "").strip().lower()
    cmd = str(command or "")
    return (
        skill in {"loca-stude", "loca_stude", "loca-stude-skill"}
        or "loca_stude_tools.py" in cmd
    )


def normalize_ordering_flag(command: str) -> str:
    return _ORDERING_SPACE_RE.sub(r"\1=\2", str(command or ""))


def prepare_skill_command(skill_name: str = "", command: str = "") -> Dict[str, Any]:
    """校验并改写 loca 平台命令。不合格时拒绝执行，不把命令交给 shell。"""
    cmd = str(command or "")
    if not looks_like_loca_tools_command(skill_name, cmd):
        return {"ok": True, "command": cmd}
    if _SHELL_META_RE.search(cmd):
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "shell_metachar_forbidden",
            "error": (
                "平台命令禁止使用 &、;、|、反引号、命令替换或 rem 拼接。"
                "降序请写 --ordering=-id，不要绕过排序参数。"
            ),
            "recoverable": True,
            "command": cmd[:500],
        }
    return {"ok": True, "command": normalize_ordering_flag(cmd)}


def _cli_prefix(skill_name: str = "", command: str = "") -> str:
    skill = str(skill_name or "").strip().lower()
    if skill in _SKILL_CLI:
        return _SKILL_CLI[skill]
    cmd = str(command or "")
    for prefix in (
        "python loca_stude_tools.py",
        "python ui_automation_tools.py",
        "python api_automation_tools.py",
    ):
        if prefix in cmd:
            return prefix
    return ""


def _normalize_params(params: Any) -> Dict[str, Any]:
    if params in (None, ""):
        return {}
    if isinstance(params, str):
        text = params.strip()
        if not text:
            return {}
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("params 必须是对象")
        return data
    if isinstance(params, dict):
        return dict(params)
    raise ValueError("params 必须是对象")


def _render_flag_value(value: Any) -> str:
    if isinstance(value, (dict, list)):
        if isinstance(value, list) and all(
            not isinstance(item, (dict, list)) for item in value
        ):
            text = ",".join("" if item is None else str(item) for item in value)
        else:
            text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    else:
        text = "" if value is None else str(value)
    if _SHELL_META_RE.search(text):
        raise ValueError("结构化参数含 shell 元字符，已拒绝编译")
    if text.startswith("-") and not text.startswith("--"):
        return text
    return shlex.quote(text) if text != "" else "''"


def compile_structured_skill_command(
    skill_name: str = "",
    action: str = "",
    params: Any = None,
    command: str = "",
) -> Dict[str, Any]:
    """把 action + params 编译成平台 CLI。不经过模型拼接的 shell 字符串。"""
    act = str(action or "").strip()
    if not _ACTION_RE.match(act):
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "structured_action_invalid",
            "error": "结构化调用的 action 只能是字母开头的标识符。",
            "recoverable": True,
        }
    prefix = _cli_prefix(skill_name, command)
    if not prefix:
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "structured_skill_unsupported",
            "error": (
                "结构化 action/params 目前用于 loca-stude、ui-automation、"
                "api-automation。浏览器交互请继续用 script 或 browser_plan。"
            ),
            "recoverable": True,
        }
    try:
        parsed = _normalize_params(params)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "structured_params_invalid",
            "error": str(exc),
            "recoverable": True,
        }
    parts = [prefix, "--action", act]
    try:
        for key, value in parsed.items():
            flag = str(key or "").strip().lstrip("-")
            if not _FLAG_RE.match(flag) or flag == "action":
                raise ValueError(f"非法参数名: {key}")
            if isinstance(value, bool):
                if not value:
                    continue
                if flag in _STORE_TRUE_FLAGS:
                    parts.append(f"--{flag}")
                    continue
                parts.append(f"--{flag}")
                parts.append("true")
                continue
            rendered = _render_flag_value(value)
            if rendered.startswith("-") and not rendered.startswith("--"):
                parts.append(f"--{flag}={rendered}")
            else:
                parts.append(f"--{flag}")
                parts.append(rendered)
    except ValueError as exc:
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "structured_params_invalid",
            "error": str(exc),
            "recoverable": True,
        }
    compiled = " ".join(parts)
    return prepare_skill_command(skill_name, compiled)


def resolve_skill_invocation(
    skill_name: str = "",
    command: Optional[str] = None,
    action: Optional[str] = None,
    params: Any = None,
) -> Dict[str, Any]:
    """优先编译结构化 action/params；否则沿用 command 字符串校验。"""
    if str(action or "").strip():
        return compile_structured_skill_command(
            skill_name,
            str(action or ""),
            params,
            command=str(command or ""),
        )
    return prepare_skill_command(skill_name, str(command or ""))
