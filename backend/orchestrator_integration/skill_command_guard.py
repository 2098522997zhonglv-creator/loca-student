"""结构化工具调用的前置校验：排序参数、shell 元字符，以及 action/params 编译。"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from typing import Any, Dict, List, Optional

_ORDERING_SPACE_RE = re.compile(r"(?i)(--ordering)\s+(-[^\s]+)")
_SHELL_META_RE = re.compile(r"[&;|`\n\r]|\$\(|\brem\b", re.IGNORECASE)
_URL_READER_META_RE = re.compile(r"[;|`\n\r]|\$\(|\brem\b", re.IGNORECASE)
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
    "requirement-review": "python requirement_tools.py",
    "requirement-review-skill": "python requirement_tools.py",
    "prototype-vision": "python prototype_vision_tools.py",
    "prototype-vision-skill": "python prototype_vision_tools.py",
    "workorder-knowledge": "python workorder_knowledge_tools.py",
    "workorder-knowledge-skill": "python workorder_knowledge_tools.py",
    "weknora-kb": "python weknora_kb.py",
    "weknora-kb-skill": "python weknora_kb.py",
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
_PLATFORM_SKILL_SCRIPT = {
    "loca-stude": "loca_stude_tools.py",
    "loca_stude": "loca_stude_tools.py",
    "loca-stude-skill": "loca_stude_tools.py",
    "ui-automation": "ui_automation_tools.py",
    "ui-automation-skill": "ui_automation_tools.py",
    "api-automation": "api_automation_tools.py",
    "api-automation-skill": "api_automation_tools.py",
    "requirement-review": "requirement_tools.py",
    "requirement-review-skill": "requirement_tools.py",
    "prototype-vision": "prototype_vision_tools.py",
    "prototype-vision-skill": "prototype_vision_tools.py",
    "workorder-knowledge": "workorder_knowledge_tools.py",
    "workorder-knowledge-skill": "workorder_knowledge_tools.py",
    "weknora-kb": "weknora_kb.py",
    "weknora-kb-skill": "weknora_kb.py",
}
_PLATFORM_SCRIPTS = frozenset(_PLATFORM_SKILL_SCRIPT.values())
_PYTHON_NAMES = frozenset({"python", "python3", "py"})
_URL_READER_SKILLS = frozenset({"url-reader", "url_reader"})
_URL_READER_SCRIPTS = frozenset({"read_url.py"})
_PLAYWRIGHT_SKILLS = frozenset({"playwright-skill"})
_NODE_NAMES = frozenset({"node", "node.exe"})
_URL_READER_FLAGS = {
    "timeout": "--timeout",
    "max_bytes": "--max-bytes",
    "max-bytes": "--max-bytes",
    "text_chars": "--text-chars",
    "text-chars": "--text-chars",
    "api_discovery": "--api-discovery",
    "api-discovery": "--api-discovery",
    "output": "--output",
}


def looks_like_loca_tools_command(skill_name: str = "", command: str = "") -> bool:
    skill = str(skill_name or "").strip().lower()
    cmd = str(command or "")
    return (
        skill in {"loca-stude", "loca_stude", "loca-stude-skill"}
        or "loca_stude_tools.py" in cmd
    )


def platform_script_for(skill_name: str = "", command: str = "") -> str:
    skill = str(skill_name or "").strip().lower()
    if skill in _PLATFORM_SKILL_SCRIPT:
        return _PLATFORM_SKILL_SCRIPT[skill]
    cmd = str(command or "")
    for script in _PLATFORM_SCRIPTS:
        if script in cmd:
            return script
    return ""


def looks_like_platform_tools_command(skill_name: str = "", command: str = "") -> bool:
    if platform_script_for(skill_name, command):
        return True
    skill = str(skill_name or "").strip().lower()
    cmd = str(command or "").strip()
    return skill in _PLATFORM_SKILL_SCRIPT and cmd.startswith("--")


def looks_like_url_reader_command(skill_name: str = "", command: str = "") -> bool:
    skill = str(skill_name or "").strip().lower()
    cmd = str(command or "")
    if skill in _URL_READER_SKILLS:
        return True
    return "read_url.py" in cmd.replace("\\", "/")


def looks_like_playwright_runjs_command(skill_name: str = "", command: str = "") -> bool:
    skill = str(skill_name or "").strip().lower()
    cmd = str(command or "").strip()
    if skill in _PLAYWRIGHT_SKILLS and (
        cmd.startswith("node ") or cmd.startswith("node.exe ") or "run.js" in cmd
    ):
        return True
    return bool(re.match(r"^(?:node(?:\.exe)?\s+)?run\.js\b", cmd, re.IGNORECASE))


def looks_like_argv_skill_command(skill_name: str = "", command: str = "") -> bool:
    return (
        looks_like_platform_tools_command(skill_name, command)
        or looks_like_url_reader_command(skill_name, command)
        or looks_like_playwright_runjs_command(skill_name, command)
    )


def normalize_ordering_flag(command: str) -> str:
    return _ORDERING_SPACE_RE.sub(r"\1=\2", str(command or ""))


def prepare_skill_command(skill_name: str = "", command: str = "") -> Dict[str, Any]:
    """校验并改写平台 Skill 命令。不合格时拒绝执行。"""
    cmd = str(command or "")
    if looks_like_url_reader_command(skill_name, cmd):
        if _URL_READER_META_RE.search(cmd):
            return {
                "ok": False,
                "status": "failed",
                "error_kind": "shell_metachar_forbidden",
                "error": (
                    "url-reader 命令禁止使用 ;、|、反引号、命令替换或 rem 拼接。"
                    "查询参数请放在 URL 或 --header 里。"
                ),
                "recoverable": True,
                "command": cmd[:500],
            }
        return {"ok": True, "command": cmd}
    if not looks_like_platform_tools_command(skill_name, cmd):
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


def _script_basename(token: str) -> str:
    return os.path.basename(str(token or "").replace("\\", "/"))


def parse_url_reader_argv(
    skill_name: str = "",
    command: str = "",
    python_exe: str = "",
) -> Dict[str, Any]:
    """把 url-reader 命令拆成 argv。查询串里的 & 保留为参数。"""
    prepared = prepare_skill_command(skill_name, command)
    if not prepared.get("ok"):
        return prepared
    cmd = str(prepared.get("command") or "").strip()
    if not looks_like_url_reader_command(skill_name, cmd):
        return {"ok": True, "command": cmd, "argv": None, "shell": True}
    exe = python_exe or sys.executable or "python"
    script = "scripts/read_url.py"
    if cmd.startswith(("http://", "https://")):
        return {
            "ok": True,
            "command": f"{script} {shlex.quote(cmd)}",
            "argv": [exe, script, cmd],
            "shell": False,
            "script": script,
        }
    try:
        tokens = shlex.split(cmd, posix=True)
    except ValueError as exc:
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "platform_command_invalid",
            "error": f"url-reader 命令无法拆成参数：{exc}",
            "recoverable": True,
            "command": cmd[:500],
        }
    if not tokens:
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "platform_command_invalid",
            "error": "url-reader 命令为空。",
            "recoverable": True,
        }
    rest: List[str]
    head = tokens[0]
    head_base = _script_basename(head).lower()
    if head_base in _PYTHON_NAMES or os.path.basename(head) == os.path.basename(exe):
        if len(tokens) < 2 or _script_basename(tokens[1]) not in _URL_READER_SCRIPTS:
            return {
                "ok": False,
                "status": "failed",
                "error_kind": "platform_command_invalid",
                "error": "url-reader 只能执行 scripts/read_url.py。",
                "recoverable": True,
                "command": cmd[:500],
            }
        rest = tokens[2:]
    elif _script_basename(head) in _URL_READER_SCRIPTS:
        rest = tokens[1:]
    elif head.startswith(("http://", "https://")):
        rest = tokens
    else:
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "platform_command_invalid",
            "error": "url-reader 只允许调用 scripts/read_url.py。",
            "recoverable": True,
            "command": cmd[:500],
        }
    if not rest or rest[0].startswith("-"):
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "platform_command_invalid",
            "error": "url-reader 命令必须包含要读取的 URL。",
            "recoverable": True,
            "command": cmd[:500],
        }
    argv = [exe, script, *rest]
    return {
        "ok": True,
        "command": " ".join(shlex.quote(part) for part in argv[1:]),
        "argv": argv,
        "shell": False,
        "script": script,
    }


def parse_playwright_argv(
    skill_name: str = "",
    command: str = "",
    node_exe: str = "",
) -> Dict[str, Any]:
    """把 playwright-skill 的 node run.js 命令拆成 argv。JS 中的 & 保留。"""
    cmd = str(command or "").strip()
    if not looks_like_playwright_runjs_command(skill_name, cmd):
        return {"ok": True, "command": cmd, "argv": None, "shell": True}
    try:
        tokens = shlex.split(cmd, posix=True)
    except ValueError as exc:
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "platform_command_invalid",
            "error": f"playwright 命令无法拆成参数：{exc}",
            "recoverable": True,
            "command": cmd[:500],
        }
    if not tokens:
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "platform_command_invalid",
            "error": "playwright 命令为空。",
            "recoverable": True,
        }
    rest: List[str]
    head = tokens[0].lower()
    if head in _NODE_NAMES:
        if len(tokens) < 2 or _script_basename(tokens[1]) != "run.js":
            return {
                "ok": False,
                "status": "failed",
                "error_kind": "platform_command_invalid",
                "error": "playwright-skill 只能执行 run.js。",
                "recoverable": True,
                "command": cmd[:500],
            }
        rest = tokens[2:]
    elif _script_basename(tokens[0]) == "run.js":
        rest = tokens[1:]
    else:
        return {"ok": True, "command": cmd, "argv": None, "shell": True}
    exe = node_exe or "node"
    argv = [exe, "run.js", *rest]
    return {
        "ok": True,
        "command": " ".join(shlex.quote(part) for part in argv),
        "argv": argv,
        "shell": False,
        "script": "run.js",
    }


def parse_skill_argv(
    skill_name: str = "",
    command: str = "",
    python_exe: str = "",
) -> Dict[str, Any]:
    """平台 Python Skill、url-reader、playwright run.js 都拆成 argv。"""
    if looks_like_url_reader_command(skill_name, command):
        return parse_url_reader_argv(skill_name, command, python_exe=python_exe)
    if looks_like_playwright_runjs_command(skill_name, command):
        return parse_playwright_argv(skill_name, command)
    return parse_platform_argv(skill_name, command, python_exe=python_exe)


def parse_platform_argv(
    skill_name: str = "",
    command: str = "",
    python_exe: str = "",
) -> Dict[str, Any]:
    """把平台 Skill 命令拆成 argv，供无 shell 执行。"""
    prepared = prepare_skill_command(skill_name, command)
    if not prepared.get("ok"):
        return prepared
    cmd = str(prepared.get("command") or "")
    if not looks_like_platform_tools_command(skill_name, cmd):
        return {"ok": True, "command": cmd, "argv": None, "shell": True}
    script = platform_script_for(skill_name, cmd)
    if not script:
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "platform_command_invalid",
            "error": "无法识别平台 Skill 对应的工具脚本。",
            "recoverable": True,
            "command": cmd[:500],
        }
    try:
        tokens = shlex.split(cmd, posix=True)
    except ValueError as exc:
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "platform_command_invalid",
            "error": f"平台命令无法拆成参数：{exc}",
            "recoverable": True,
            "command": cmd[:500],
        }
    if not tokens:
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "platform_command_invalid",
            "error": "平台命令为空。",
            "recoverable": True,
        }
    rest: List[str]
    head = tokens[0]
    head_base = _script_basename(head).lower()
    if head_base in _PYTHON_NAMES or os.path.basename(head) == os.path.basename(
        python_exe or sys.executable
    ):
        if len(tokens) < 2 or _script_basename(tokens[1]) != script:
            return {
                "ok": False,
                "status": "failed",
                "error_kind": "platform_command_invalid",
                "error": f"平台命令必须执行 {script}。",
                "recoverable": True,
                "command": cmd[:500],
            }
        rest = tokens[2:]
    elif _script_basename(head) == script:
        rest = tokens[1:]
    elif head.startswith("--"):
        rest = tokens
    else:
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "platform_command_invalid",
            "error": "平台 Skill 只允许调用对应的 Python 工具脚本。",
            "recoverable": True,
            "command": cmd[:500],
        }
    if not rest or rest[0] != "--action" or len(rest) < 2:
        # 允许 --action=name
        if not rest or not (
            rest[0].startswith("--action=") and rest[0].split("=", 1)[1]
        ):
            return {
                "ok": False,
                "status": "failed",
                "error_kind": "platform_command_invalid",
                "error": "平台命令必须包含 --action。",
                "recoverable": True,
                "command": cmd[:500],
            }
    exe = python_exe or sys.executable or "python"
    argv = [exe, script, *rest]
    return {
        "ok": True,
        "command": " ".join(shlex.quote(part) for part in argv[1:]),
        "argv": argv,
        "shell": False,
        "script": script,
    }


def _cli_prefix(skill_name: str = "", command: str = "") -> str:
    skill = str(skill_name or "").strip().lower()
    if skill in _SKILL_CLI:
        return _SKILL_CLI[skill]
    cmd = str(command or "")
    for prefix in dict.fromkeys(_SKILL_CLI.values()):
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
                "结构化 action/params 用于带 --action 的平台 Python Skill。"
                "浏览器交互请继续用 script 或 browser_plan。"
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
    prepared = prepare_skill_command(skill_name, compiled)
    if not prepared.get("ok"):
        return prepared
    parsed = parse_skill_argv(skill_name, str(prepared.get("command") or compiled))
    if parsed.get("ok"):
        prepared["argv"] = parsed.get("argv")
        prepared["shell"] = parsed.get("shell")
    return prepared


def compile_url_reader_command(
    params: Any = None,
    command: str = "",
) -> Dict[str, Any]:
    """把 url-reader 的 params 编译成 read_url.py 命令。"""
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
    url = str(parsed.get("url") or "").strip()
    if not url and str(command or "").strip().startswith(("http://", "https://")):
        url = str(command).strip()
    if not url.startswith(("http://", "https://")):
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "structured_params_invalid",
            "error": "url-reader 需要 http 或 https 的 url。",
            "recoverable": True,
        }
    if _URL_READER_META_RE.search(url):
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "structured_params_invalid",
            "error": "url 含命令拼接字符，已拒绝编译",
            "recoverable": True,
        }
    parts = ["python", "scripts/read_url.py", shlex.quote(url)]
    headers = parsed.get("header", parsed.get("headers"))
    try:
        for key, value in parsed.items():
            flag_key = str(key or "").strip()
            if flag_key in {"url", "header", "headers"}:
                continue
            flag = _URL_READER_FLAGS.get(flag_key)
            if not flag:
                raise ValueError(f"非法参数名: {key}")
            rendered = _render_flag_value(value)
            parts.extend([flag, rendered])
        if headers not in (None, ""):
            header_items = headers if isinstance(headers, list) else [headers]
            for item in header_items:
                text = str(item or "").strip()
                if not text:
                    continue
                if _URL_READER_META_RE.search(text):
                    raise ValueError("header 含命令拼接字符，已拒绝编译")
                parts.extend(["--header", shlex.quote(text)])
    except ValueError as exc:
        return {
            "ok": False,
            "status": "failed",
            "error_kind": "structured_params_invalid",
            "error": str(exc),
            "recoverable": True,
        }
    compiled = " ".join(parts)
    prepared = prepare_skill_command("url-reader", compiled)
    if not prepared.get("ok"):
        return prepared
    argv_out = parse_url_reader_argv("url-reader", str(prepared.get("command") or compiled))
    if argv_out.get("ok"):
        prepared["argv"] = argv_out.get("argv")
        prepared["shell"] = argv_out.get("shell")
    return prepared


def resolve_skill_invocation(
    skill_name: str = "",
    command: Optional[str] = None,
    action: Optional[str] = None,
    params: Any = None,
) -> Dict[str, Any]:
    """优先编译结构化 action/params；否则沿用 command 字符串校验。"""
    act = str(action or "").strip()
    skill = str(skill_name or "").strip().lower()
    if act:
        if skill in _URL_READER_SKILLS:
            if act not in {"read", "read_url", "fetch"}:
                return {
                    "ok": False,
                    "status": "failed",
                    "error_kind": "structured_action_invalid",
                    "error": "url-reader 的 action 只能是 read。",
                    "recoverable": True,
                }
            return compile_url_reader_command(params, command=str(command or ""))
        return compile_structured_skill_command(
            skill_name,
            act,
            params,
            command=str(command or ""),
        )
    return prepare_skill_command(skill_name, str(command or ""))
