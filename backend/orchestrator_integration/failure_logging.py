"""失败明细日志：把 blocker / 脚本语法 / postcond 原因落到可检索的单行+多行输出。

现场只看 tool_telemetry ok=False 不够；这里补「错在哪段代码 / 哪条原因」。
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict, List, Optional, Sequence

logger = logging.getLogger("orchestrator_integration.failure_detail")

_LINE_NO_RE = re.compile(
    r"(?i)(?:at\s+(?:evalmachine\.)?<anonymous>:|at\s+run\.js:)"
    r"(?P<line>\d+)(?::(?P<col>\d+))?"
)
_CARET_BLOCK_RE = re.compile(
    r"(?m)^(?P<code>[^\n]{1,200})\n(?P<sp>\s*)\^\s*$"
)


def excerpt_text(text: str = "", *, limit: int = 900) -> str:
    raw = (text or "").replace("\r\n", "\n").strip()
    if not raw:
        return ""
    if len(raw) <= limit:
        return raw
    head = limit // 2
    tail = limit - head - 20
    return raw[:head] + "\n…[截断]…\n" + raw[-tail:]


_FILL_SECRET_RE = re.compile(
    r"(?i)((?:fill|type)\(\s*['\"][^'\"]*(?:user|account|password|passwd|pwd|captcha|验证码)"
    r"[^'\"]*['\"]\s*,\s*['\"])([^'\"]*)(['\"])"
)
_KV_SECRET_RE = re.compile(
    r"(?i)((?:password|passwd|pwd|captcha|验证码|token|secret)\s*[:=]\s*['\"]?)"
    r"([^\s'\",)]+)"
)
_SHOT_RE = re.compile(r"""['\"]([^'\"]+\.(?:png|jpe?g|webp))['\"]""", re.I)
_BUSINESS_MARK_RE = re.compile(
    r"ASSERT_OK|ASSERT_PASS|BUSINESS_CHECK_PASSED|验收通过"
)


def redact_secrets(text: str) -> str:
    """工具命令与脚本输出入库前去掉账号、密码、验证码字面量。"""
    raw = text or ""
    raw = _FILL_SECRET_RE.sub(r"\1[FILLED]\3", raw)
    return _KV_SECRET_RE.sub(r"\1[FILLED]", raw)


def excerpt_command(command: str = "", *, limit: int = 700) -> str:
    return excerpt_text(redact_secrets(command), limit=limit)


def build_browser_execution_audit(
    command: str = "",
    output: str = "",
    *,
    screenshot_dir: str = "",
    tool_call_success: bool = False,
) -> Dict[str, Any]:
    """脚本没抛错只说明 tool_call_success；业务验收看断言标记和截图是否落盘。"""
    shots: list[Dict[str, Any]] = []
    seen: set[str] = set()
    blob = f"{command or ''}\n{output or ''}"
    for match in _SHOT_RE.finditer(blob):
        raw_path = match.group(1)
        if raw_path in seen:
            continue
        seen.add(raw_path)
        candidates = [raw_path]
        if screenshot_dir:
            base = os.path.basename(raw_path.replace("\\", "/"))
            candidates.append(os.path.join(screenshot_dir, base))
        resolved = raw_path
        exists = False
        size = 0
        for candidate in candidates:
            if candidate and os.path.isfile(candidate):
                exists = True
                size = os.path.getsize(candidate)
                resolved = candidate
                break
        shots.append({"path": resolved, "exists": exists, "bytes": size})
        if len(shots) >= 8:
            break
    stdout = redact_secrets(output or "")
    return {
        "tool_call_success": bool(tool_call_success),
        "business_check_passed": bool(_BUSINESS_MARK_RE.search(output or "")),
        "screenshots": shots,
        "stdout_excerpt": stdout[:800],
    }


def _runtime_git() -> str:
    try:
        from django.conf import settings

        return str(getattr(settings, "RUNTIME_GIT_HEAD", "") or "")[:12]
    except Exception:
        return ""


def extract_script_error_locus(
    output: str = "", command: str = ""
) -> Dict[str, Any]:
    """从脚本 stderr/stdout 抽出行号，并对照 command 给出邻域代码。"""
    out = output or ""
    cmd = command or ""
    locus: Dict[str, Any] = {
        "error_head": "",
        "line_no": None,
        "col_no": None,
        "code_context": "",
        "caret_snippet": "",
    }
    # 优先 caret 块（Node 常打印 offending line + ^）
    m_caret = _CARET_BLOCK_RE.search(out)
    if m_caret:
        locus["caret_snippet"] = (
            f"{m_caret.group('code')}\n{m_caret.group('sp')}^"
        ).strip()
    # 错误首行
    for line in out.splitlines():
        s = line.strip()
        if not s:
            continue
        if re.search(r"(?i)error|exception|failed|拒绝|失败", s):
            locus["error_head"] = s[:300]
            break
    if not locus["error_head"]:
        for line in out.splitlines():
            if line.strip():
                locus["error_head"] = line.strip()[:300]
                break
    m = _LINE_NO_RE.search(out)
    line_no: Optional[int] = None
    col_no: Optional[int] = None
    if m:
        if m.group("line"):
            line_no = int(m.group("line"))
        if m.group("col"):
            col_no = int(m.group("col"))
    locus["line_no"] = line_no
    locus["col_no"] = col_no
    if line_no and cmd:
        lines = cmd.replace("\r\n", "\n").split("\n")
        # 1-based；越界则忽略
        if 1 <= line_no <= len(lines):
            i = line_no - 1
            lo = max(0, i - 2)
            hi = min(len(lines), i + 3)
            chunk = []
            for idx in range(lo, hi):
                mark = ">>" if idx == i else "  "
                chunk.append(f"{mark}{idx + 1:4d}| {lines[idx]}")
            locus["code_context"] = "\n".join(chunk)
        elif locus.get("caret_snippet"):
            locus["code_context"] = locus["caret_snippet"]
    elif locus.get("caret_snippet"):
        locus["code_context"] = locus["caret_snippet"]
    elif cmd and locus.get("error_head"):
        # 无行号时仍给出命令头尾，便于对照
        locus["code_context"] = excerpt_command(cmd, limit=500)
    return locus


def format_reasons(reasons: Optional[Sequence[Any]] = None, *, limit: int = 6) -> str:
    items = [str(r).strip() for r in (reasons or []) if str(r).strip()]
    if not items:
        return ""
    return " | ".join(items[:limit])


def log_failure_detail(
    *,
    kind: str,
    tool: str = "",
    skill: str = "",
    task_id: str = "",
    stage: str = "",
    reasons: Optional[Sequence[Any]] = None,
    recovery: str = "",
    command: str = "",
    output: str = "",
    extra: Optional[Dict[str, Any]] = None,
    level: int = logging.WARNING,
) -> Dict[str, Any]:
    """统一失败明细：单行摘要 + 代码邻域（若有）。"""
    locus = extract_script_error_locus(output, command) if (output or command) else {}
    reason_s = format_reasons(reasons)
    git = _runtime_git()
    payload: Dict[str, Any] = {
        "kind": kind or "unknown",
        "tool": tool or "",
        "skill": skill or "",
        "task_id": task_id or "",
        "stage": stage or "",
        "git": git,
        "reasons": list(reasons or [])[:8],
        "recovery": (recovery or "")[:400],
        "command_excerpt": excerpt_command(command, limit=700),
        "output_excerpt": excerpt_text(output, limit=700),
        "error_head": locus.get("error_head") or "",
        "line_no": locus.get("line_no"),
        "code_context": locus.get("code_context") or "",
    }
    if extra:
        # 只保留可序列化短字段
        for k, v in list(extra.items())[:12]:
            if isinstance(v, (str, int, float, bool)) or v is None:
                payload[f"x_{k}"] = v
            elif isinstance(v, (list, dict)):
                payload[f"x_{k}"] = str(v)[:400]

    logger.log(
        level,
        "FAILURE_DETAIL kind=%s tool=%s skill=%s task=%s stage=%s git=%s "
        "reasons=%s error_head=%s line=%s recovery=%s",
        payload["kind"],
        payload["tool"] or "-",
        payload["skill"] or "-",
        payload["task_id"] or "-",
        payload["stage"] or "-",
        payload["git"] or "-",
        reason_s or "-",
        (payload["error_head"] or "-")[:200],
        payload["line_no"] if payload["line_no"] is not None else "-",
        (payload["recovery"] or "-")[:180],
    )
    if payload.get("code_context"):
        logger.log(
            level,
            "FAILURE_CODE_CONTEXT kind=%s task=%s\n%s",
            payload["kind"],
            payload["task_id"] or "-",
            payload["code_context"],
        )
    elif payload.get("command_excerpt"):
        logger.log(
            level,
            "FAILURE_COMMAND kind=%s task=%s\n%s",
            payload["kind"],
            payload["task_id"] or "-",
            payload["command_excerpt"],
        )
    if payload.get("output_excerpt") and payload.get("error_head"):
        # 输出里有错误时再打一段，避免与 code_context 完全重复
        if payload["output_excerpt"] not in (payload.get("code_context") or ""):
            logger.log(
                level,
                "FAILURE_OUTPUT kind=%s task=%s\n%s",
                payload["kind"],
                payload["task_id"] or "-",
                payload["output_excerpt"],
            )
    return payload
