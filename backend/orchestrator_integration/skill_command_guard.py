"""结构化工具调用的前置校验：排序参数和 shell 元字符。"""

from __future__ import annotations

import re
from typing import Any, Dict

_ORDERING_SPACE_RE = re.compile(r"(?i)(--ordering)\s+(-[^\s]+)")
_SHELL_META_RE = re.compile(r"[&;|`\n\r]|\$\(|\brem\b", re.IGNORECASE)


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
