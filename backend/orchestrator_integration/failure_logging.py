"""失败明细日志：把 blocker / 脚本语法 / postcond 原因落到可检索的单行+多行输出。

现场只看 tool_telemetry ok=False 不够；这里补「错在哪段代码 / 哪条原因」。
"""

from __future__ import annotations

import json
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
_SHOT_PREFIX_RE = re.compile(
    r"(?i)^(?:shot|screenshot|截图)\s*[:：]\s*"
)
_UNRESOLVED_RE = re.compile(
    r"execution_deadline|process exited|persistent process is not running|"
    r"命令执行超时|结果未知",
    re.I,
)
_PREVIEW_ID_RE = re.compile(r"goods-preview\?id=(\d+)", re.I)
_CANVAS_RE = re.compile(
    r"(?:canvases|canvas_count|canvas)\D{0,12}(\d+)",
    re.I,
)


def redact_secrets(text: str) -> str:
    """工具命令与脚本输出入库前去掉账号、密码、验证码字面量。"""
    raw = text or ""
    raw = _FILL_SECRET_RE.sub(r"\1[FILLED]\3", raw)
    return _KV_SECRET_RE.sub(r"\1[FILLED]", raw)


def excerpt_command(command: str = "", *, limit: int = 700) -> str:
    return excerpt_text(redact_secrets(command), limit=limit)


def execution_is_unresolved(output: str = "") -> bool:
    """进程退出或总时限到达时，调用结果未知，不能再记成成功。"""
    return bool(_UNRESOLVED_RE.search(output or ""))


# 运行时拼到 stdout 的提示/自愈文案（常含示例 assertions JSON），不得参与业务验收
_RUNTIME_NOTICE_SPLIT_RE = re.compile(
    r"\n(?:"
    r"\[自愈\]|\[提示\]|\[注意\]|"
    r"运行时强制|入口探测失败|工作页已打开|预览页已打开|"
    r"把读取当前值、修改、保存"
    r")"
)
_HINT_ASSERTION_NAMES = {
    "EXAMPLE_ONLY",
    "EXAMPLE_ASSERTION",
    "HINT_ONLY",
    "__hint_example__",
}


def script_stdout_for_audit(output: str = "") -> str:
    """去掉拼在脚本输出后的运行时提示，避免示例 JSON 伪造成 assertions_passed。"""
    raw = output or ""
    match = _RUNTIME_NOTICE_SPLIT_RE.search(raw)
    if not match:
        return raw
    return raw[: match.start()]


def _assertion_row_from_item(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """脚本写出的单条断言；忽略 agent 误标的 source=observed，一律记为 script。"""
    if not isinstance(item, dict):
        return None
    name = str(item.get("name") or "").strip()
    if "expected" not in item or "actual" not in item or not name:
        return None
    if name.upper() in {"ASSERT_OK", "ASSERT_PASS", "BUSINESS_CHECK_PASSED"}:
        return None
    if name in _HINT_ASSERTION_NAMES or name.upper() in _HINT_ASSERTION_NAMES:
        return None
    return {
        "name": name,
        "expected": item.get("expected"),
        "actual": item.get("actual"),
        "passed": bool(item.get("passed")),
        "source": "script",
    }


def _looks_like_assertion_list(items: Any) -> bool:
    if not isinstance(items, list) or not items:
        return False
    sample = [x for x in items[:6] if isinstance(x, dict)]
    if not sample:
        return False
    return any(
        ("expected" in row and "actual" in row and str(row.get("name") or "").strip())
        for row in sample
    )


def _json_arrays(text: str) -> List[List[Any]]:
    """抽出 stdout 里的 JSON 数组（如 ASSERTIONS [...]）。"""
    found: List[List[Any]] = []
    decoder = json.JSONDecoder()
    index = 0
    raw = text or ""
    while index < len(raw) and len(found) < 20:
        start = raw.find("[", index)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(raw[start:])
        except json.JSONDecodeError:
            index = start + 1
            continue
        if isinstance(obj, list):
            found.append(obj)
        index = start + max(end, 1)
    return found


def parse_business_assertions(output: str = "") -> List[Dict[str, Any]]:
    """只认带 expected/actual 的断言。截图落盘和笼统 ASSERT_OK 不算业务通过。

    兼容两种脚本写法：
    - ``{"assertions":[...], CASE_ID:...}``
    - ``ASSERTIONS [{name,expected,actual,passed},...]``（常见但曾漏解析）
    """
    rows: List[Dict[str, Any]] = []
    seen: set[str] = set()
    clean = script_stdout_for_audit(output or "")

    def _absorb(items: Any) -> None:
        if not isinstance(items, list):
            return
        for item in items[:12]:
            row = _assertion_row_from_item(item) if isinstance(item, dict) else None
            if not row:
                continue
            key = str(row.get("name") or "")
            if key in seen:
                continue
            seen.add(key)
            rows.append(row)

    for obj in _json_objects(clean):
        _absorb(obj.get("assertions"))
    # 裸数组：ASSERTIONS [...] / console.log(JSON.stringify([{...}]))
    for arr in _json_arrays(clean):
        if _looks_like_assertion_list(arr):
            _absorb(arr)

    blob = clean
    if not any(row.get("name") == "preview_product_id" for row in rows):
        preview = _PREVIEW_ID_RE.search(blob)
        if preview:
            product_id = preview.group(1)
            rows.append(
                {
                    "name": "preview_product_id",
                    "expected": product_id,
                    "actual": product_id,
                    "passed": True,
                    "source": "observed",
                }
            )
    if not any(row.get("name") == "canvas_rendered" for row in rows):
        canvas = _CANVAS_RE.search(blob)
        if canvas and "goods-preview" in blob:
            count = int(canvas.group(1))
            rows.append(
                {
                    "name": "canvas_rendered",
                    "expected": ">=1",
                    "actual": count,
                    "passed": count >= 1,
                    "source": "observed",
                }
            )
    return rows[:12]


def explicit_business_assertions(
    assertions: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """页面 URL、画布数量是观察，不能代替脚本自己写的断言。"""
    return [
        row
        for row in assertions
        if isinstance(row, dict) and row.get("source") != "observed"
    ]


def business_assertions_passed(assertions: Sequence[Dict[str, Any]]) -> bool:
    judged = [
        row
        for row in explicit_business_assertions(assertions)
        if row.get("expected") not in (None, "")
        and row.get("actual") not in (None, "")
    ]
    if not judged:
        return False
    return all(bool(row.get("passed")) for row in judged)


def _json_objects(text: str) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    decoder = json.JSONDecoder()
    index = 0
    raw = text or ""
    while index < len(raw) and len(found) < 20:
        start = raw.find("{", index)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(raw[start:])
        except json.JSONDecodeError:
            index = start + 1
            continue
        if isinstance(obj, dict):
            found.append(obj)
        index = start + max(end, 1)
    return found


def _remote_artifact_path(path: str) -> bool:
    """网页图片地址不是本地截图，不能拿去 stat，更不能下载。"""
    lowered = (path or "").strip().lower()
    return lowered.startswith(("http://", "https://", "//"))


def build_browser_execution_audit(
    command: str = "",
    output: str = "",
    *,
    screenshot_dir: str = "",
    extra_dirs: Optional[list[str]] = None,
    tool_call_success: bool = False,
) -> Dict[str, Any]:
    """脚本没抛错只说明 tool_call_success；业务验收看断言标记和截图是否落盘。"""
    shots: list[Dict[str, Any]] = []
    seen: set[str] = set()
    blob = f"{command or ''}\n{output or ''}"
    search_dirs = [
        d
        for d in [screenshot_dir, *(extra_dirs or [])]
        if isinstance(d, str) and d.strip()
    ]
    for match in _SHOT_RE.finditer(blob):
        raw_path = _SHOT_PREFIX_RE.sub("", match.group(1)).strip()
        if raw_path in seen:
            continue
        seen.add(raw_path)
        if _remote_artifact_path(raw_path):
            shots.append({
                "path": raw_path[:240],
                "exists": None,
                "bytes": 0,
                "remote": True,
                "skipped": "remote_url",
            })
            if len(shots) >= 8:
                break
            continue
        candidates = [raw_path]
        base = os.path.basename(raw_path.replace("\\", "/"))
        for folder in search_dirs:
            candidates.append(os.path.join(folder, base))
        resolved = raw_path
        exists = False
        size = 0
        for candidate in candidates:
            if candidate and os.path.isfile(candidate):
                exists = True
                size = os.path.getsize(candidate)
                resolved = candidate
                break
        shots.append({
            "path": resolved,
            "exists": exists,
            "bytes": size,
            "remote": False,
        })
        if len(shots) >= 8:
            break
    stdout = redact_secrets(output or "")
    unresolved = execution_is_unresolved(output)
    assertions = [] if unresolved else parse_business_assertions(output)
    explicit = explicit_business_assertions(assertions)
    judged = (not unresolved) and business_assertions_passed(explicit)
    if unresolved:
        passed = False
    elif not explicit:
        passed = None
    else:
        passed = judged
    failed_names = [
        str(item.get("name") or "")
        for item in explicit
        if item.get("passed") is False and item.get("name")
    ]
    if unresolved:
        check_reason = "unresolved_execution"
    elif not explicit:
        check_reason = "exploring_no_assertion"
    elif passed:
        check_reason = "assertions_passed"
    else:
        check_reason = "assertion_failed:" + ",".join(failed_names[:6])
    return {
        "tool_call_success": bool(tool_call_success) and not unresolved,
        "business_check_passed": passed,
        "business_check_reason": check_reason,
        "business_check_status": (
            "failed"
            if unresolved or failed_names
            else ("passed" if passed else "pending")
        ),
        "assertions": assertions,
        "screenshots": shots,
        "stdout_excerpt": stdout[:800],
        "image_probe_note": (
            "外部图片 URL 未命中不能单独判定预览失败；"
            "图片是否加载以浏览器里的实测断言为准。"
            if re.search(r"图片|image", output or "", re.I)
            and re.search(r"不存在|404|not found", output or "", re.I)
            else ""
        ),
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
