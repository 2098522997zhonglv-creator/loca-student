"""用例执行区流程护栏：禁止「只查询不执行」与过早 degraded_draft。

app.log 核对：zone=execute / playbook=testcase_execute 多次只跑
get_testcases / get_testcase_detail / get_env / list_files，然后
report_task_blocked(degraded_draft)，全程无 execute_testcase / 有效浏览器实测。

发现结果（模块/用例/环境 URL/截图）必须解析并持久化为 facts.discovery_evidence，
不能只留在对话上下文；工具 succeeded ≠ 检查点通过，但有效结果必须入账。
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

_DISCOVERY_RE = re.compile(
    r"(?i)--action\s+(?:"
    r"get_modules|get_testcases|get_testcase(?:_detail)?|get_ui_modules|"
    r"get_ui_pages|get_page_steps|get_env_configs|get_public_data|"
    r"get_actuators|get_execution_records?|get_batch_records|list_files|list_testcases|"
    r"list_environments|get_module_tree"
    r")|"
    r"\b(?:get_modules|get_testcases|get_testcase_detail|get_env_configs|"
    r"list_files|get_execution_records|get_batch_records)\b"
)

_RUN_RE = re.compile(
    r"(?i)(?:--action\s+)?(?:execute_testcase|run_testcase|batch_run_testcases|"
    r"run_interface(?:_case)?|execute_task_suite)\b|"
    r"node\s+run\.js|page\.goto\s*\(|chromium\.launch|"
    r"playwright-skill[^\n]{0,80}(?:goto|click|fill|screenshot)"
)

# 已有本次执行终态（含业务 failed）也算「跑完」，任务可收口（AC07）
_TERMINAL_RUN_RE = re.compile(
    r"(?i)(?:execution_id|record_id)\s*[:=]\S+.{0,120}"
    r"(?:终态|test_result|断言|passed|failed|error|skipped)|"
    r"终态\s*[:=]\s*(?:passed|failed|error|skipped)"
)

_CASE_EVIDENCE_RE = re.compile(
    r"(?i)\"case_id\"\s*:\s*\d+|\"testcase_id\"\s*:\s*\d+|"
    r"case_id\s*[:=]\s*\d+|testcase_id\s*[:=]\s*\d+|get_testcases"
)

_CASE_ID_RE = re.compile(
    r'(?i)"(?:case_id|testcase_id)"\s*:\s*(\d+)|(?:case_id|testcase_id)\s*[:=]\s*(\d+)'
)
_MODULE_ID_RE = re.compile(
    r'(?i)"(?:module_id|moduleId)"\s*:\s*(\d+)|module_id\s*[:=]\s*(\d+)'
)
_PROJECT_ID_RE = re.compile(
    r'(?i)"(?:project_id|projectId)"\s*:\s*(\d+)|(?:--project[_-]?id|project_id)\s*[:=\s]+(\d+)'
)
_CMD_MODULE_RE = re.compile(
    r"(?i)--module(?:_id)?\s+(\d+)|module_id\s*[:=]\s*(\d+)"
)
_CMD_CASE_RE = re.compile(
    r"(?i)--(?:case|testcase)_?id\s+(\d+)|(?:case_id|testcase_id)\s*[:=]\s*(\d+)"
)
_MODULE_NAME_RE = re.compile(
    r'(?i)"(?:module_name|moduleName|name)"\s*:\s*"([^"]{1,80})"'
)
_URL_RE = re.compile(r"https?://[^\s\"'<>\]\)]+", re.I)
_SCREENSHOT_PATH_RE = re.compile(
    r"(?i)(?:\[SCREENSHOT_DIR\]\s*(\S+)|"
    # 勿匹配 https://host/…/xxx.png（host. 前的 `.` 也要挡）
    r"(?<![:=\w./])((?:/|\./|[a-z]:[\\/])?[\w./\\-]+\.(?:png|jpe?g|webp)))"
)
_SCREENSHOT_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
_SCREENSHOT_DIR_MARK_RE = re.compile(r"(?i)\[SCREENSHOT_DIR\]\s*(\S+)")


def screenshot_search_dirs(blob: str = "") -> List[str]:
    """截图落盘搜索目录：工具输出里的 SCREENSHOT_DIR 优先，其次进程环境。"""
    dirs: List[str] = []
    seen = set()

    def _add(raw: str) -> None:
        value = str(raw or "").strip().rstrip(".,;）)'\"")
        if not value:
            return
        abs_path = os.path.abspath(value)
        if abs_path in seen:
            return
        seen.add(abs_path)
        dirs.append(abs_path)

    mark = _SCREENSHOT_DIR_MARK_RE.search(blob or "")
    if mark:
        _add(mark.group(1))
    for key in (
        "SCREENSHOT_DIR",
        "PLAYWRIGHT_SCREENSHOT_DIR",
        "AGENT_BROWSER_SCREENSHOT_DIR",
        "ARTIFACT_DIR",
    ):
        _add(os.environ.get(key) or "")
    return dirs


def resolve_screenshot_disk_entry(path: str, blob: str = "") -> Dict[str, Any]:
    """确认截图文件已落盘。相对路径按 SCREENSHOT_DIR 解析；目录本身不算截图。"""
    raw = str(path or "").strip().rstrip(".,;）)'\"")
    ext = os.path.splitext(raw.replace("\\", "/"))[1].lower()
    entry: Dict[str, Any] = {
        "path": raw,
        "exists": False,
        "resolved_path": raw,
        "bytes": 0,
    }
    if not raw or ext not in _SCREENSHOT_IMAGE_EXTS:
        return entry
    candidates = [raw]
    if not os.path.isabs(raw):
        for folder in screenshot_search_dirs(blob):
            candidates.append(os.path.join(folder, os.path.basename(raw)))
            if raw not in {os.path.basename(raw)}:
                candidates.append(os.path.join(folder, raw))
    seen = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        try:
            if os.path.isfile(candidate):
                size = int(os.path.getsize(candidate) or 0)
                if size <= 0:
                    continue
                entry["exists"] = True
                entry["resolved_path"] = os.path.abspath(candidate)
                entry["bytes"] = size
                return entry
        except OSError:
            continue
    return entry


def refresh_screenshot_disk_entries(
    shots: Optional[List[Any]], blob: str = ""
) -> List[Dict[str, Any]]:
    """已记录的截图路径在文件随后落盘时补记 exists=true。"""
    out: List[Dict[str, Any]] = []
    for item in shots or []:
        if isinstance(item, dict):
            path = str(item.get("path") or item.get("resolved_path") or "")
        else:
            path = str(item or "")
        resolved = resolve_screenshot_disk_entry(path, blob)
        if isinstance(item, dict) and item.get("exists") and not resolved.get("exists"):
            # 先前已确认落盘的绝对路径，本轮解析失败时保留原确认
            if os.path.isfile(str(item.get("resolved_path") or item.get("path") or "")):
                kept = dict(item)
                kept["exists"] = True
                out.append(kept)
                continue
        out.append(resolved)
    return out
_PAGE_TITLE_RE = re.compile(
    r'(?i)"(?:title|page_title)"\s*:\s*"([^"]{1,120})"|'
    r"(?:page\.title|document\.title)\s*[:=]\s*[\"']([^\"']{1,120})|"
    r"(?:^|\n)\s*TITLE\s*:\s*(.+?)(?:\s*$|\n)"
)
_PAGE_URL_RE = re.compile(
    r'(?i)"(?:url|page_url|current_url)"\s*:\s*"(https?://[^"]+)"|'
    r"(?:page\.url|current_url)\s*[:=]\s*(https?://\S+)|"
    r"(?:^|\n)\s*(?:FINAL_URL|URL)\s*:\s*(https?://\S+)"
)
_PAGE_ROWS_RE = re.compile(
    r"(?i)(?:^|\n)\s*ROWS(?:_COUNT)?\s*:\s*(\d+)"
)

# 明确「无结构化 UI 用例 → 转临时浏览器」的合格信号
_EMPTY_UI_CASES_RE = re.compile(
    r"(?i)(?:"
    r"\"(?:cases|testcases|ui_testcases|items)\"\s*:\s*\[\s*\]|"
    r"\"(?:total|count|total_count|case_count)\"\s*:\s*0\b|"
    r"无\s*(?:结构化\s*)?(?:UI|Ui)?\s*用例|"
    r"UiTestCase[^\n]{0,40}(?:为\s*0|为空|不存在|未找到)|"
    r"(?:no|没有|未找到)\s*(?:structured\s+)?(?:ui\s+)?(?:test\s*)?cases?|"
    r"转(?:为|入)?临时浏览器|ad[_-]?hoc[_-]?browser|browser_fallback|"
    r"无\s*UiTestCase\s*时\s*记录可转临时浏览器"
    r")"
)
_QUERY_ATTEMPTED_RE = re.compile(
    r"(?i)(?:get_testcases|list_testcases|get_ui_modules|get_modules|"
    r"get_testcase_detail|--action\s+get_testcases)"
)


def _is_specific_product_url(url: str) -> bool:
    """站点首页、后台列表不能当作已定位的商品前台地址。"""
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        from urllib.parse import urlparse

        from orchestrator_integration.goal_artifacts import is_admin_url

        if is_admin_url(raw):
            return False
        parsed = urlparse(raw)
    except Exception:
        return False
    path = (parsed.path or "").strip("/")
    if not path:
        return False
    low = path.lower()
    if low in {"index.html", "index.htm", "home", "public"}:
        return False
    if "goods-list" in low or low.endswith("/admin") or "/admin/" in f"/{low}/":
        return False
    return True

# 真正「读详情」命令；execute_testcase --testcase_id 不得命中
_DETAIL_READ_ACTION_RE = re.compile(
    r"(?i)get_testcase_detail|get_case_detail|"
    r"(?:--action\s+)?get_testcase(?:\s|$)"
)
_EXECUTE_CASE_ACTION_RE = re.compile(
    r"(?i)(?:--action\s+)?(?:execute_testcase|run_testcase|batch_run_testcases)\b"
)


def is_case_detail_read_command(command: str = "") -> bool:
    """是否用例详情读取（非列表、非执行）。

    只认 get_testcase / get_testcase_detail / get_case_detail。
    `--testcase_id` 也出现在 get_execution_records、update_testcase 等命令上，
    这些失败不得记成详情读取失败并停机。
    """
    cmd = command or ""
    if _EXECUTE_CASE_ACTION_RE.search(cmd):
        return False
    if re.search(r"(?i)get_testcases|list_testcases", cmd):
        return False
    return bool(_DETAIL_READ_ACTION_RE.search(cmd))

FORCE_RUN_NUDGE = (
    "\n\n【编排强制推进】已查到可执行用例线索，但尚未真正执行。"
    "立刻二选一；最多对队首 1 条 get_testcase_detail 取步骤，"
    "禁止批量 get_testcase_detail / 再 get_testcases / list_files / get_env / "
    "get_execution_records / get_actuators：\n"
    "1) 优先 playwright-skill 按队首用例步骤对目标环境登录/列表/断言并截图"
    "（脚本须显式 CASE_id / --testcase_id 绑定队首；"
    "平台 execute_testcase 缺 websocket-client 等依赖时不要反复重试）。\n"
    "2) 仅当确认本机执行器可用时："
    "python ui_automation_tools.py --action execute_testcase "
    "--testcase_id <UiTestCase的id> --wait_result\n"
    "loca-stude 的功能 case_id 不是 UiTestCase，禁止拿去 execute_testcase。"
    "登录用 helpers.loginAdminViaUC；菜单用 helpers.clickAdminMenuItem。"
    "\n在完成上述其一之前：禁止 report_task_blocked / assert_task_postcondition。"
)

PLATFORM_EXECUTOR_UNAVAILABLE_NUDGE = (
    "\n\n【执行器不可用→改 playwright】平台 execute_testcase 依赖缺失"
    "（如 websocket-client）。不要再重试 execute_testcase，也不要把这当成"
    "detail_read_failed。同一轮立刻用 playwright-skill + 已授权账号打开"
    "测试分支后台，按 pending 批窗口显式 CASE_id 实测并截图交付"
    "（executor_channel=playwright，禁止回流平台执行）。"
)


def switch_executor_channel_to_playwright(
    facts: Optional[Dict[str, Any]] = None,
    *,
    reason: str = "websocket_or_actuator_missing",
) -> Dict[str, Any]:
    """一次性切到 playwright 通道：落 facts、强制队首批跑、禁回流平台 execute。"""
    out = dict(facts or {})
    out["executor_channel"] = "playwright"
    out["platform_executor_unavailable"] = {
        "reason": str(reason or "websocket_or_actuator_missing")[:120],
        "prefer": "playwright-skill",
        "switched_at": _utcnow_iso(),
    }
    out.pop("detail_read_failed", None)
    try:
        from orchestrator_integration.execute_step_ledger import (
            FORCED_ACTION_EXECUTE_HEAD,
            build_forced_execute_head,
            format_playwright_batch_template,
            pending_drive_command_hint,
            seed_execute_ledger,
            sync_execute_ledger_from_discovery,
        )

        out = seed_execute_ledger(
            out, playbook_id=str(out.get("playbook_id") or "testcase_execute")
        )
        out = sync_execute_ledger_from_discovery(out)
        try:
            from orchestrator_integration.run_case_pipeline import (
                ensure_run_case_pipeline,
            )

            out["executor_channel"] = "playwright"
            out = ensure_run_case_pipeline(
                out, reason="switch_channel_playwright"
            )
        except Exception:
            pass
        forced = build_forced_execute_head(out)
        forced["action"] = FORCED_ACTION_EXECUTE_HEAD
        forced["executor_channel"] = "playwright"
        forced["command_hint"] = pending_drive_command_hint(out)
        tpl = format_playwright_batch_template(out)
        if tpl:
            forced["playwright_batch_template"] = tpl
            out["playwright_batch_template"] = tpl
        out["forced_next_action"] = forced
    except Exception:
        out.setdefault(
            "forced_next_action",
            {
                "action": "execute_head",
                "executor_channel": "playwright",
                "message": "平台执行器不可用，请改 playwright 批跑队首用例。",
            },
        )
    return out

MODULE_CASE_COVERAGE_NUDGE = (
    "\n\n【模块用例覆盖未完成】列表已入账 {listed} 条，本轮仅执行/举证 {executed} 条"
    "（剩余 {remaining}）。禁止用抽样 10 条冒充「模块全部用例已执行」。"
    "请按 list_case_ids / index 继续逐条实测并截图，"
    "直至 executed≥listed 或对跳过项写入明确 skip 理由后再交付。"
)


def looks_like_platform_executor_unavailable(text: str = "") -> bool:
    blob = text or ""
    return bool(
        re.search(
            r"(?i)websocket-client|pip install websocket|"
            r"执行功能需要\s*websocket|actuator.*not\s*ready|"
            r"执行器.*(不可用|未就绪|缺失)|"
            # 「没有可用的执行器，请先启动执行器服务」——执行器在「可用」之后
            r"没有可用的执行器|请先启动执行器|无可用执行器|"
            r"no\s+available\s+actuator|actuator\s+service\s+(?:not\s+)?(?:running|started)",
            blob,
        )
    )


def append_platform_executor_nudge(text: str = "", *, enabled: bool = True) -> str:
    base = text or ""
    if not enabled:
        return base
    if "执行器不可用→改 playwright" in base:
        return base
    return base + PLATFORM_EXECUTOR_UNAVAILABLE_NUDGE


def is_platform_execute_command(command: str = "") -> bool:
    """是否平台 execute_testcase / run_testcase（非 playwright 脚本）。"""
    return bool(_EXECUTE_CASE_ACTION_RE.search(command or ""))


def command_counts_as_case_execution(command: str = "") -> bool:
    """只有真实执行回执才能记已执行。只读查询标题里的 case-21 不算。"""
    cmd = command or ""
    if not cmd.strip():
        return False
    if is_platform_execute_command(cmd) or _RUN_RE.search(cmd):
        return True
    return bool(
        re.search(
            r"(?i)playwright|page\.|screenshot|browser_plan|run_cases|跑用例",
            cmd,
        )
    )


def reject_platform_execute_if_unavailable(
    facts: Optional[Dict[str, Any]] = None,
    *,
    command: str = "",
) -> Optional[str]:
    """facts 已标记执行器不可用时，硬拒再次 execute_testcase，迫使改 playwright。"""
    if not is_platform_execute_command(command):
        return None
    facts = dict(facts or {})
    sticky = facts.get("platform_executor_unavailable")
    if not sticky:
        return None
    import json as _json

    body = {
        "status": "rejected",
        "execution_status": "rejected",
        "reason": "platform_executor_unavailable",
        "root_cause": "websocket_or_actuator_missing",
        "retryable": False,
        "summary": (
            "平台 execute_testcase 执行器不可用（缺 websocket-client 等），"
            "禁止再重试；请改用 playwright-skill 实测。"
        ),
        "prefer": (sticky.get("prefer") if isinstance(sticky, dict) else None)
        or "playwright-skill",
        "soft_reject": True,
    }
    return append_platform_executor_nudge(
        _json.dumps(body, ensure_ascii=False), enabled=True
    )


def append_module_case_coverage_nudge(
    text: str = "",
    *,
    facts: Optional[Dict[str, Any]] = None,
    enabled: bool = True,
) -> str:
    base = text or ""
    if not enabled:
        return base
    if "模块用例覆盖未完成" in base:
        return base
    cov = assess_module_case_coverage(facts)
    if cov.get("complete") or int(cov.get("listed") or 0) < 2:
        return base
    return base + MODULE_CASE_COVERAGE_NUDGE.format(
        listed=int(cov.get("listed") or 0),
        executed=int(cov.get("executed") or 0),
        remaining=int(cov.get("remaining") or 0),
    )


_EXEC_CASE_ID_RE = re.compile(
    r"(?i)(?:"
    r"--(?:case|testcase)_?id\s*[=\s]\s*"
    r"|(?:case|testcase)_?id\s*[=:：]\s*"
    r"|case[_-]"
    r"|用例\s*(?:ID|id|编号)?\s*[=:：]?\s*"
    r")(\d{1,6})"
)


def extract_executed_case_ids(
    command: str = "",
    output: str = "",
    *,
    allow_ids: Optional[Sequence[Any]] = None,
) -> List[Any]:
    """从执行命令/输出提取已触达的 case_id（execute / playwright 截图命名等）。

    有模块列表时只保留列表内 ID，避免商品 id / 时间戳误计入覆盖。
    """
    blob = f"{command or ''}\n{output or ''}"
    allow = None
    if allow_ids:
        allow = {str(x) for x in allow_ids if x not in (None, "", "browser_fallback")}
    found: List[Any] = []
    seen = set()
    for m in _EXEC_CASE_ID_RE.finditer(blob):
        try:
            cid = int(m.group(1))
        except (TypeError, ValueError):
            continue
        if cid <= 0 or cid in seen:
            continue
        # 过滤过大编号；用例 id 通常 < 1e6，可为 1–6 位
        if cid >= 10_000_000:
            continue
        if allow is not None and str(cid) not in allow:
            continue
        seen.add(cid)
        found.append(cid)
    return found[:500]


def _merge_executed_case_ids(
    prior: Sequence[Any],
    extra: Sequence[Any],
) -> List[Any]:
    out: List[Any] = []
    seen = set()
    for cid in list(prior or []) + list(extra or []):
        if cid in (None, "", "browser_fallback"):
            continue
        key = str(cid)
        if key in seen:
            continue
        seen.add(key)
        try:
            out.append(int(cid))
        except (TypeError, ValueError):
            out.append(cid)
    return out[-500:]


_CASE_TERMINAL_LINE_RE = re.compile(
    r"(?im)^\s*CASE[_-]?(\d+)[_-](DONE|BLOCKED)\b(.*)$"
)


def extract_case_terminal_outcomes(
    output: str = "",
    *,
    allow_ids: Optional[Sequence[Any]] = None,
) -> List[Dict[str, Any]]:
    """解析 CASE_613_DONE status=blocked / CASE_612_BLOCKED 等终态行。

    前置 unmet 的 BLOCKED 也算「已处理」，应入账并推进队首，
    避免 tools_per_case_cap 卡死后续用例。
    """
    allow = None
    if allow_ids:
        allow = {str(x) for x in allow_ids if x not in (None, "", "browser_fallback")}
    out: List[Dict[str, Any]] = []
    seen = set()
    for m in _CASE_TERMINAL_LINE_RE.finditer(output or ""):
        try:
            cid = int(m.group(1))
        except (TypeError, ValueError):
            continue
        if cid <= 0 or cid in seen:
            continue
        if allow is not None and str(cid) not in allow:
            continue
        kind = str(m.group(2) or "").upper()
        tail = str(m.group(3) or "")
        status = ""
        sm = re.search(
            r"(?i)status\s*=\s*(blocked|skipped|passed|failed|ok|succeeded)",
            tail,
        )
        if sm:
            status = sm.group(1).lower()
        reason = ""
        rm = re.search(r"(?i)reason\s*=\s*(.+)$", tail)
        if rm:
            reason = rm.group(1).strip()[:240]
        # BLOCKED 行或 DONE+blocked/skipped → 记完成（跳过）
        terminal = kind == "BLOCKED" or status in {
            "blocked",
            "skipped",
            "passed",
            "ok",
            "succeeded",
        }
        if kind == "DONE" and not status:
            # 裸 DONE 默认视为已处理（脚本约定终态）
            terminal = True
            status = "done"
        if not terminal:
            continue
        seen.add(cid)
        out.append(
            {
                "case_id": cid,
                "kind": kind.lower(),
                "status": status or ("blocked" if kind == "BLOCKED" else "done"),
                "reason": reason,
            }
        )
    return out[:40]


def absorb_case_terminal_outcomes(
    facts: Optional[Dict[str, Any]],
    *,
    output: str = "",
    command: str = "",
) -> Dict[str, Any]:
    """不论工具成功与否：把 CASE_*_DONE/BLOCKED 终态入账并推进 pending。"""
    out = dict(facts or {})
    disc = dict(out.get("discovery_evidence") or {})
    listed = list(disc.get("list_case_ids") or [])
    terminals = extract_case_terminal_outcomes(
        output or "", allow_ids=listed or None
    )
    if not terminals:
        # 无列表约束时仍解析（单测/冷启动）
        terminals = extract_case_terminal_outcomes(output or "")
    if not terminals:
        return out
    try:
        from orchestrator_integration.execute_step_ledger import (
            mark_case_completed,
            schedule_pending_auto_consume,
            sync_execute_ledger_from_discovery,
        )
    except Exception:
        return out

    blocked_meta = list(disc.get("blocked_case_outcomes") or [])
    prior_exec = list(disc.get("executed_case_ids") or [])
    for row in terminals:
        cid = row.get("case_id")
        out = mark_case_completed(out, cid, login_ready=True)
        if cid not in (None, ""):
            prior_exec = _merge_executed_case_ids(prior_exec, [cid])
        blocked_meta.append(
            {
                "case_id": cid,
                "kind": row.get("kind"),
                "status": row.get("status"),
                "reason": row.get("reason") or "",
                "command": (command or "")[:120],
                "at": _utcnow_iso(),
            }
        )
    disc = dict(out.get("discovery_evidence") or disc)
    disc["executed_case_ids"] = prior_exec[-500:]
    disc["executed_case_count"] = len(disc["executed_case_ids"])
    disc["blocked_case_outcomes"] = blocked_meta[-40:]
    disc["updated_at"] = _utcnow_iso()
    out["discovery_evidence"] = disc
    try:
        out = sync_execute_ledger_from_discovery(out)
        out = schedule_pending_auto_consume(out, reason="case_terminal")
    except Exception:
        pass
    try:
        out = sync_structured_results(out)
    except Exception:
        pass
    return out


def absorb_executed_case_ids(
    facts: Optional[Dict[str, Any]],
    *,
    command: str = "",
    output: str = "",
    tool_succeeded: bool = True,
) -> Dict[str, Any]:
    """执行成功时把触达的 case_id 记入 discovery_evidence.executed_case_ids。

    无论成败，都会先吸收 CASE_*_DONE/BLOCKED 终态（前置 unmet 跳过也要推进队首）。
    """
    out = absorb_case_terminal_outcomes(
        facts, output=output or "", command=command or ""
    )
    if not tool_succeeded:
        return out
    if not command_counts_as_case_execution(command):
        return out
    disc = dict(out.get("discovery_evidence") or {})
    listed = list(disc.get("list_case_ids") or [])
    ids = extract_executed_case_ids(
        command, output, allow_ids=listed or None
    )
    if not ids:
        return out
    prior = list(disc.get("executed_case_ids") or [])
    merged = _merge_executed_case_ids(prior, ids)
    if merged == list(prior)[-500:]:
        return out
    disc["executed_case_ids"] = merged
    disc["executed_case_count"] = len(disc["executed_case_ids"])
    disc["updated_at"] = _utcnow_iso()
    out["discovery_evidence"] = disc
    # 同步 pending 账本，并为下一队首写 forced_next（同轮可自动消费）
    try:
        from orchestrator_integration.execute_step_ledger import (
            mark_case_completed,
            schedule_pending_auto_consume,
            sync_execute_ledger_from_discovery,
        )

        newly = [x for x in merged if str(x) not in {str(p) for p in prior}]
        for cid in newly:
            out = mark_case_completed(out, cid)
        out = sync_execute_ledger_from_discovery(out)
        out = schedule_pending_auto_consume(out, reason="absorb_executed")
    except Exception:
        pass
    try:
        out = sync_structured_results(out)
    except Exception:
        pass
    return out


def backfill_executed_case_ids_from_ledger(
    facts: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """从 execute_ledger / tool_call_ledger 回填已执行 case_id（续跑可纠正漏记）。"""
    out = dict(facts or {})
    disc = dict(out.get("discovery_evidence") or {})
    listed = list(disc.get("list_case_ids") or [])
    prior = list(disc.get("executed_case_ids") or [])
    extra: List[Any] = []
    ledger = out.get("execute_ledger")
    if isinstance(ledger, dict):
        extra.extend(ledger.get("completed_case_ids") or [])
    for row in out.get("tool_call_ledger") or []:
        if not isinstance(row, dict):
            continue
        st = str(row.get("status") or "").lower()
        if st and st not in {"succeeded", "ok", "passed", "skipped"}:
            continue
        command = str(row.get("command") or "")
        if not command_counts_as_case_execution(command):
            continue
        extra.extend(
            extract_executed_case_ids(
                command,
                str(row.get("summary") or ""),
                allow_ids=listed or None,
            )
        )
    merged = _merge_executed_case_ids(prior, extra)
    if listed:
        allow = {str(x) for x in listed}
        merged = [x for x in merged if str(x) in allow]
    if merged == list(prior)[-500:]:
        return out
    disc["executed_case_ids"] = merged[-500:]
    disc["executed_case_count"] = len(disc["executed_case_ids"])
    disc["executed_case_backfilled"] = True
    disc["updated_at"] = _utcnow_iso()
    out["discovery_evidence"] = disc
    try:
        out = sync_structured_results(out)
    except Exception:
        pass
    return out


def _executed_ids_for_coverage(facts: Dict[str, Any]) -> List[Any]:
    """合并 discovery / execute_ledger / tool_call_ledger 中的已执行 case_id（只读）。"""
    disc = dict(facts.get("discovery_evidence") or {})
    listed = list(disc.get("list_case_ids") or [])
    allow = {str(x) for x in listed} if listed else None
    ids = list(disc.get("executed_case_ids") or [])
    ledger = facts.get("execute_ledger")
    if isinstance(ledger, dict):
        ids = _merge_executed_case_ids(ids, ledger.get("completed_case_ids") or [])
    for row in facts.get("tool_call_ledger") or []:
        if not isinstance(row, dict):
            continue
        st = str(row.get("status") or "").lower()
        if st and st not in {"succeeded", "ok", "passed", "skipped"}:
            continue
        command = str(row.get("command") or "")
        # 只读查询标题里的 case-21 不能算已执行；只消费真实执行回执
        if not command_counts_as_case_execution(command):
            continue
        ids = _merge_executed_case_ids(
            ids,
            extract_executed_case_ids(
                command,
                str(row.get("summary") or ""),
                allow_ids=listed or None,
            ),
        )
    if allow is not None:
        ids = [x for x in ids if str(x) in allow]
    return ids


def assess_module_case_coverage(
    facts: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """模块列表条数 vs 已执行条数；用于禁止抽样交付冒充全量。"""
    facts = dict(facts or {})
    disc = dict(facts.get("discovery_evidence") or {})
    struct = dict(facts.get("structured_results") or {})
    listed_ids = [
        x
        for x in (disc.get("list_case_ids") or struct.get("case_ids") or [])
        if x not in (None, "", "browser_fallback")
    ]
    listed = int(
        disc.get("list_case_count_parsed")
        or struct.get("case_count_parsed")
        or struct.get("case_count")
        or len(listed_ids)
        or 0
    )
    if listed <= 0 and listed_ids:
        listed = len(listed_ids)
    executed_ids = _executed_ids_for_coverage(facts)
    executed = len({str(x) for x in executed_ids if x not in (None, "")})
    readonly = False
    try:
        from orchestrator_integration.readonly_list_continue import (
            readonly_query_forbids_execute,
        )

        readonly = readonly_query_forbids_execute(facts)
    except Exception:
        goal = facts.get("task_goal") if isinstance(facts.get("task_goal"), dict) else {}
        readonly = bool(
            facts.get("readonly_verify")
            or facts.get("forbid_case_execution")
            or goal.get("do_not_execute")
            or str(goal.get("path") or "") == "readonly"
        )
    # 无列表时不拦；列表≥2 才要求覆盖。只读查询禁止执行，不以执行条数验收。
    remaining = 0 if readonly else (max(0, listed - executed) if listed >= 2 else 0)
    complete = True if readonly else (listed < 2 or executed >= listed)
    return {
        "listed": listed,
        "executed": executed,
        "remaining": remaining,
        "complete": complete,
        "list_case_ids": listed_ids[:500],
        "executed_case_ids": executed_ids[:500],
    }


# 只读核验：列表命中 ≠ 详情已核；禁止把「列表已观察」当跳过详情的理由
READONLY_DETAIL_NUDGE = (
    "\n\n【只读核验·操作级】列表查询与详情查询是不同操作。"
    "列表里已出现的 case_id 不能自动跳过 get_testcase_detail；"
    "请按计划抽样读取详情并校验 project_id/module_id 归属。"
    "禁止因「列表已观察」而跳过详情；禁止打开浏览器/执行用例。"
)


def classify_readonly_operation(command: str = "", skill_name: str = "") -> str:
    """只读操作种类：列表/详情/UI/截图/知识检索等互不替代。"""
    cmd = f"{skill_name or ''}\n{command or ''}".lower()
    if "knowledge_search" in cmd:
        return "knowledge_search"
    if _EXECUTE_CASE_ACTION_RE.search(cmd):
        return "other"
    if is_case_detail_read_command(command or ""):
        return "detail_case"
    if re.search(r"get_testcases|list_testcases", cmd):
        return "list_cases"
    if re.search(r"get_modules|get_module_tree|list_modules", cmd):
        return "list_modules"
    if re.search(r"get_ui_pages|get_page_steps|get_ui_modules", cmd):
        return "ui_coverage"
    if re.search(r"screenshot|page\.screenshot|SCREENSHOT_DIR", cmd):
        return "screenshot"
    if re.search(r"get_env|list_environments|get_env_configs", cmd):
        return "list_env"
    if re.search(r"--action\s+get_|--action\s+list_", cmd):
        return "readonly_other"
    return "other"

PREMATURE_BLOCKED_MSG = (
    "拒绝过早 report_task_blocked：本轮已查询到用例/环境线索，但尚未调用 "
    "execute_testcase / run_testcase，也未用 playwright 做页面实测。"
    "请先执行（UI 有脚本则 execute_testcase --wait_result；否则 playwright "
    "按功能步骤实测），策略用尽后再 blocked。"
)


def _join_texts(texts: Optional[Sequence[Any]]) -> str:
    return "\n".join(str(x) for x in (texts or []) if x)


def detect_browser_fallback_decision(
    text: str = "",
    *,
    facts: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """识别「已查询且无结构化 UI 用例 → 可转浏览器实测」的合格结果。"""
    facts = dict(facts or {})
    blob = text if isinstance(text, str) else str(text or "")
    disc = dict(facts.get("discovery_evidence") or {})
    explicit = str(facts.get("query_outcome") or "").strip().lower() in {
        "browser_fallback",
        "ad_hoc_browser",
        "temp_browser_script",
        "no_ui_cases",
    }
    source = ""
    if isinstance(facts.get("case_ref"), dict):
        source = str(facts["case_ref"].get("source_type") or "")
    if source in {
        "ad_hoc_browser",
        "browser_fallback",
        "functional_browser",
        "temp_browser_script",
    }:
        explicit = True
    empty = bool(_EMPTY_UI_CASES_RE.search(blob)) or bool(disc.get("ui_cases_empty"))
    queried = bool(_QUERY_ATTEMPTED_RE.search(blob)) or bool(
        disc.get("has_discovery") or disc.get("query_attempted")
    )
    # 功能用例 ID 存在但明确不是 UiTestCase，也可转浏览器
    functional_only = bool(disc.get("case_ids")) and empty
    ok = explicit or (empty and queried) or functional_only
    return {
        "ok": ok,
        "empty_ui_cases": empty,
        "query_attempted": queried,
        "explicit": explicit,
        "reason": (
            "browser_fallback"
            if ok
            else ("ui_cases_empty_unconfirmed" if empty else "missing_case_ref")
        ),
    }


def analyze_execute_progress(
    tool_results: Optional[Sequence[Any]] = None,
    *,
    extra_commands: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """统计执行区进展：是否有用例证据、是否已真正跑起来、discovery 次数。"""
    parts: List[str] = [str(x) for x in (tool_results or []) if x]
    for cmd in extra_commands or []:
        if cmd:
            parts.append(str(cmd))
    joined = "\n".join(parts)
    discovery_hits = len(_DISCOVERY_RE.findall(joined))
    has_cases = bool(_CASE_EVIDENCE_RE.search(joined))
    has_run = bool(_RUN_RE.search(joined))
    fallback = detect_browser_fallback_decision(joined)
    return {
        "discovery_hits": discovery_hits,
        "has_cases": has_cases,
        "has_run": has_run,
        "joined_len": len(joined),
        "browser_fallback": bool(fallback.get("ok")),
        "empty_ui_cases": bool(fallback.get("empty_ui_cases")),
    }


def should_nudge_force_run(
    progress: Dict[str, Any],
    *,
    readonly_verify: bool = False,
) -> bool:
    """查到用例后仍在 discovery 空转 → 需要强制推进提示。

    只读核验不走「禁止详情」的执行强制推进。
    """
    if readonly_verify:
        return False
    if not progress or progress.get("has_run"):
        return False
    if not progress.get("has_cases"):
        return False
    # 至少两轮查询类动作后强制推进（get_testcases + 再探环境/详情）
    return int(progress.get("discovery_hits") or 0) >= 2


def should_nudge_readonly_detail(facts: Optional[Dict[str, Any]] = None) -> bool:
    """列表已有 case，但尚未做过任何详情读取 → 提醒必须抽样详情。"""
    facts = dict(facts or {})
    disc = dict(facts.get("discovery_evidence") or {})
    case_ids = list(disc.get("case_ids") or [])
    if not case_ids:
        return False
    if len(case_ids) == 1 and str(case_ids[0]) == "browser_fallback":
        return False
    detail_reads = list(disc.get("detail_reads") or [])
    return len(detail_reads) == 0


def is_premature_blocked(
    progress: Dict[str, Any],
    *,
    readonly_verify: bool = False,
) -> bool:
    """有用例线索但从未执行就想 degraded → 过早。只读核验例外。"""
    if readonly_verify:
        return False
    if not progress:
        return False
    return bool(progress.get("has_cases")) and not bool(progress.get("has_run"))


def has_execute_run_evidence(tool_results: Optional[Sequence[Any]]) -> bool:
    texts = [str(x) for x in (tool_results or []) if x]
    try:
        from orchestrator_integration.execution_evidence import (
            collect_execution_records,
            page_records,
        )

        pages = page_records(collect_execution_records(texts))
        if any(row.get("status") in {"passed", "failed"} for row in pages):
            return True
    except Exception:
        pages = []
    actionable: List[str] = []
    for text in texts:
        compact = text.replace(" ", "")
        reference_only = (
            '"reference_content":true' in compact
            and "execution_audit" not in text
            and "browser_observation" not in text
        )
        if reference_only:
            continue
        actionable.append(text)
    joined = _join_texts(actionable)
    if _RUN_RE.search(joined):
        return True
    # execution_id/record_id + 终态/断言：含业务失败的完整执行证据
    return bool(_TERMINAL_RUN_RE.search(joined))


def append_force_run_nudge(
    text: str,
    *,
    enabled: bool,
    readonly_verify: bool = False,
    facts: Optional[Dict[str, Any]] = None,
) -> str:
    if not enabled:
        return text
    base = text if isinstance(text, str) else str(text)
    if readonly_verify:
        if "【只读核验·操作级】" in base:
            return base
        if should_nudge_readonly_detail(facts):
            return base + READONLY_DETAIL_NUDGE
        return base
    if "【编排强制推进】" in base or "【pending 队列驱动】" in base:
        return base
    # 有执行账本队首时，用队列驱动文案替代泛化「二选一」
    try:
        from orchestrator_integration.execute_step_ledger import (
            format_pending_queue_drive,
        )

        drive = format_pending_queue_drive(facts)
        if drive:
            return base + "\n\n" + drive
    except Exception:
        pass
    return base + FORCE_RUN_NUDGE


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _uniq_ints(values: Sequence[Any], *, limit: int = 50) -> List[int]:
    out: List[int] = []
    seen = set()
    for v in values:
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n in seen:
            continue
        seen.add(n)
        out.append(n)
        if len(out) >= limit:
            break
    return out


def _uniq_strs(values: Sequence[Any], *, limit: int = 30) -> List[str]:
    out: List[str] = []
    seen = set()
    for v in values:
        s = str(v or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
        if len(out) >= limit:
            break
    return out


def _extract_cmd_context(command: str = "") -> Dict[str, Any]:
    cmd = command or ""
    out: Dict[str, Any] = {}
    m = _CMD_MODULE_RE.search(cmd)
    if m:
        out["module_id"] = int(next(g for g in m.groups() if g))
    c = _CMD_CASE_RE.search(cmd)
    if c:
        out["case_id"] = int(next(g for g in c.groups() if g))
    p = _PROJECT_ID_RE.search(cmd)
    if p:
        out["project_id"] = int(next(g for g in p.groups() if g))
    lv = re.search(r"(?i)--level\s+([Pp][0-3])", cmd)
    if lv:
        out["level"] = lv.group(1).upper()
    pg = re.search(r"(?i)--page\s+(\d+)", cmd)
    if pg:
        out["page"] = int(pg.group(1))
    lim = re.search(r"(?i)--(?:limit|page_size)\s+(\d+)", cmd)
    if lim:
        out["limit"] = int(lim.group(1))
    od = re.search(r"(?i)--ordering(?:=|\s+)(\S+)", cmd)
    if od:
        out["ordering"] = od.group(1)
    if re.search(r"(?i)(?:^|\s)--all(?:\s|$)", cmd):
        out["fetch_all"] = True
    return out


def list_query_scope_from_command(
    command: str = "",
    *,
    cmd_ctx: Optional[Dict[str, Any]] = None,
    blob: str = "",
) -> Dict[str, Any]:
    """列表查询范围：项目、模块、筛选、排序、页码。子模块不能冒充父模块。"""
    ctx = dict(cmd_ctx or _extract_cmd_context(command))
    scope = {
        "project_id": ctx.get("project_id"),
        "module_id": ctx.get("module_id"),
        "level": ctx.get("level") or "",
        "page": int(ctx.get("page") or 1),
        "limit": ctx.get("limit"),
        "ordering": ctx.get("ordering") or "",
        "fetch_all": bool(ctx.get("fetch_all")),
        "scope_includes_descendants": True,
    }
    if scope["module_id"] is None:
        m = _MODULE_ID_RE.search(blob or "")
        if m:
            try:
                scope["module_id"] = int(next(g for g in m.groups() if g))
            except (TypeError, ValueError, StopIteration):
                pass
    return scope


def list_query_scopes_match(left: Any, right: Any) -> bool:
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    keys = (
        "project_id",
        "module_id",
        "level",
        "page",
        "limit",
        "ordering",
        "fetch_all",
        "scope_includes_descendants",
    )
    for key in keys:
        lv = left.get(key)
        rv = right.get(key)
        if lv in (None, "") and rv in (None, ""):
            continue
        if str(lv) != str(rv):
            return False
    return True


def list_query_scope_key(scope: Optional[Dict[str, Any]]) -> str:
    scope = dict(scope or {})
    return "|".join(
        str(scope.get(key) if scope.get(key) not in (None, "") else "-")
        for key in (
            "project_id",
            "module_id",
            "level",
            "page",
            "limit",
            "ordering",
            "fetch_all",
        )
    )


def _parse_case_module_pairs(blob: str) -> Dict[str, int]:
    """从列表/详情 JSON 中解析 case_id→module_id（就近窗口，不整表冒充）。"""
    out: Dict[str, int] = {}
    text = blob or ""
    # case 在前
    for m in re.finditer(
        r'(?is)"(?:case_id|testcase_id)"\s*:\s*(\d+).{0,240}?"(?:module_id|moduleId)"\s*:\s*(\d+)',
        text,
    ):
        out[str(int(m.group(1)))] = int(m.group(2))
    # module 在前
    for m in re.finditer(
        r'(?is)"(?:module_id|moduleId)"\s*:\s*(\d+).{0,240}?"(?:case_id|testcase_id)"\s*:\s*(\d+)',
        text,
    ):
        out.setdefault(str(int(m.group(2))), int(m.group(1)))
    return out


def reconcile_card_facts_for_consistency(
    facts: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """冲突降级时纠正卡片数据：去掉未确认总数，重算同源检查点通过数。"""
    out = dict(facts or {})
    disc = dict(out.get("discovery_evidence") or {})
    changed = False
    if disc.get("list_case_count_platform") is not None and (
        disc.get("list_echo_truncated")
        or disc.get("list_case_count_platform_unverified")
    ):
        # 平台声明保留在旁路字段，主口径只用解析数
        disc["list_case_count_source"] = "parsed_ids"
        changed = True
    if disc.get("modules_echo_truncated"):
        sampled = int(
            disc.get("module_list_sampled")
            or len(disc.get("module_list_ids") or [])
            or 0
        )
        declared = int(disc.get("module_list_total") or 0)
        if sampled and declared > sampled:
            # 权威 total 已入账：清除虚截断，任务卡与终答同源用声明总数
            disc["modules_echo_truncated"] = False
            changed = True
        elif sampled and declared != sampled:
            # 无更大权威总数：卡片退回已解析数，避免虚报
            disc["module_list_total"] = sampled
            disc["module_list_count"] = sampled
            changed = True
    if changed:
        out["discovery_evidence"] = disc
    out = sync_structured_results(out)
    # 截断检查点强制 pending
    ckpt = dict(out.get("checkpoint_evidence") or {})
    if disc.get("list_echo_truncated") and isinstance(ckpt.get("query_case_list"), dict):
        if ckpt["query_case_list"].get("status") == "passed":
            ckpt["query_case_list"] = {
                **ckpt["query_case_list"],
                "status": "pending",
            }
            out["checkpoint_evidence"] = ckpt
            out = sync_structured_results(out)
    if disc.get("modules_echo_truncated") and isinstance(
        ckpt.get("query_modules"), dict
    ):
        if ckpt["query_modules"].get("status") == "passed":
            ckpt["query_modules"] = {
                **ckpt["query_modules"],
                "status": "pending",
            }
            out["checkpoint_evidence"] = ckpt
            out = sync_structured_results(out)
    if disc.get("history_echo_truncated") and isinstance(
        ckpt.get("query_execution_history"), dict
    ):
        if ckpt["query_execution_history"].get("status") == "passed":
            ckpt["query_execution_history"] = {
                **ckpt["query_execution_history"],
                "status": "pending",
            }
            out["checkpoint_evidence"] = ckpt
            out = sync_structured_results(out)
    return out


def build_absorb_text_from_tool_result(
    *,
    summary: str = "",
    data: Any = None,
    command: str = "",
) -> str:
    """构造入账文本：发现类结果优先保留完整 modules/cases，禁止短截断盖写。"""
    cmd = command or ""
    summary = str(summary or "")
    discovery = bool(
        re.search(
            r"(?i)get_modules|get_testcases|list_testcases|get_testcase_detail|"
            r"get_case_detail|(?:--action\s+)?get_testcase(?:\s|$)",
            cmd,
        )
    )
    payload = data
    if isinstance(data, dict):
        # 若 data 内嵌 modules/cases，直接序列化完整结构
        compact = data
        if discovery:
            try:
                # 尽量抽出列表字段，避免无关大字段挤占
                keys = set(data.keys())
                prefer = [
                    k
                    for k in (
                        "modules",
                        "cases",
                        "data",
                        "items",
                        "list",
                        "total",
                        "count",
                        "total_count",
                        "module_count",
                        "case_count",
                        "case_id",
                        "module_id",
                        "project_id",
                        "steps",
                        "expected_result",
                        "precondition",
                        "name",
                        "status",
                    )
                    if k in keys
                ]
                if prefer:
                    compact = {k: data.get(k) for k in prefer}
                    # data 嵌套再展开一层常用列表
                    nested = data.get("data")
                    if isinstance(nested, dict):
                        for k in ("modules", "cases", "items", "list", "total"):
                            if k in nested and k not in compact:
                                compact[k] = nested.get(k)
            except Exception:
                compact = data
        try:
            dump = json.dumps(compact, ensure_ascii=False)
        except Exception:
            dump = str(compact)
        # 发现类给足空间；其它仍限幅
        limit = 200000 if discovery else 8000
        if len(dump) > limit:
            dump = dump[:limit] + "\n/* truncated_absorb_dump */"
        # 摘要只用于展示。发现类入账只保留结构化 JSON，避免摘要里的半条花括号把完整列表判成截断。
        if discovery:
            return dump
        return (summary + "\n" + dump).strip()
    if payload not in (None, ""):
        blob = str(payload)
        limit = 200000 if discovery else 8000
        if len(blob) > limit:
            blob = blob[:limit] + "\n/* truncated_absorb_dump */"
        if discovery:
            primary = _primary_json_slice(blob)
            return primary or blob
        return (summary + "\n" + blob).strip()
    return summary


def _primary_json_slice(blob: str) -> str:
    """取可解析的主 JSON。优先带 cases/modules/详情字段的对象，避免摘要里的半条花括号抢先。"""
    text = blob or ""
    decoder = json.JSONDecoder()
    preferred_keys = {
        "cases",
        "modules",
        "items",
        "list",
        "total",
        "count",
        "case_id",
        "steps",
        "expected_result",
        "returned_ids",
    }
    idx = 0
    fallback = ""
    while True:
        starts = [pos for pos in (text.find("{", idx), text.find("[", idx)) if pos >= 0]
        if not starts:
            break
        start = min(starts)
        try:
            obj, end = decoder.raw_decode(text[start:])
        except Exception:
            idx = start + 1
            continue
        if isinstance(obj, (dict, list)):
            sliced = text[start : start + end]
            if isinstance(obj, dict) and preferred_keys.intersection(obj.keys()):
                return sliced
            if isinstance(obj, list) and obj and isinstance(obj[0], dict):
                return sliced
            if not fallback:
                fallback = sliced
        idx = start + 1
    if fallback:
        return fallback
    end = text.rfind("}")
    start = text.find("{")
    if start >= 0 and end > start:
        raw = text[start : end + 1]
        try:
            json.loads(raw)
            return raw
        except Exception:
            return ""
    return ""


def _looks_like_truncated_json(blob: str) -> bool:
    text = (blob or "").strip()
    if not text:
        return False
    if "/* truncated_absorb_dump */" in text:
        return True
    # 主 JSON 能完整解析 → 不因摘要省略号或周边散文多余括号误判截断
    primary = _primary_json_slice(text)
    if primary:
        return False
    if text.endswith("…"):
        return True
    # 仅当存在明显 JSON 开头却无法解析，且括号不闭合时才判截断
    if "{" in text or "[" in text:
        if text.count("{") > text.count("}") or text.count("[") > text.count("]"):
            return True
    return False


def _extract_modules_from_blob(blob: str) -> Dict[str, Any]:
    """从 get_modules 原始回显提取模块 ID 与总数。

    同时识别 modules[].id 与 module_id，避免「部分带 module_id」时只入账 5 条。
    """
    text = blob or ""
    ids: List[int] = []
    total: Optional[int] = None
    # 优先结构化 JSON（对象或裸数组）
    try:
        data = None
        # 裸数组：get_modules 完整 stdout
        a0 = text.find("[")
        o0 = text.find("{")
        if a0 >= 0 and (o0 < 0 or a0 < o0):
            try:
                decoder = json.JSONDecoder()
                data, _ = decoder.raw_decode(text[a0:])
            except Exception:
                data = None
        if data is None and o0 >= 0:
            end = text.rfind("}")
            raw = text[o0 : end + 1] if end > o0 else ""
            data = json.loads(raw) if raw else None
        if isinstance(data, list):
            for row in data:
                if not isinstance(row, dict):
                    continue
                mid = row.get("module_id")
                if mid is None:
                    mid = row.get("moduleId")
                if mid is None:
                    mid = row.get("id")
                try:
                    ids.append(int(mid))
                except (TypeError, ValueError):
                    continue
            if ids:
                total = len(ids)
        elif isinstance(data, dict):
            for key in ("total", "count", "total_count", "module_count"):
                if data.get(key) is not None:
                    try:
                        total = int(data.get(key))
                        break
                    except (TypeError, ValueError):
                        pass
            rows = (
                data.get("index")
                if data.get("_compacted") and isinstance(data.get("index"), list)
                else None
            ) or (
                data.get("modules")
                or data.get("data")
                or data.get("items")
                or data.get("list")
                or []
            )
            if isinstance(rows, dict):
                rows = rows.get("modules") or rows.get("items") or []
            if isinstance(rows, list):
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    mid = row.get("module_id")
                    if mid is None:
                        mid = row.get("moduleId")
                    if mid is None:
                        mid = row.get("id")
                    try:
                        ids.append(int(mid))
                    except (TypeError, ValueError):
                        continue
            # compact 预览：total 大于采样数时保留权威总数
            if (
                total is not None
                and ids
                and int(total) > len(ids)
                and data.get("_compacted")
            ):
                pass  # total 已取自字段，勿被采样盖掉
    except Exception:
        pass
    # 正则兜底：id / module_id 都收
    if len(ids) < 2:
        ids = _uniq_ints(
            re.findall(
                r'(?i)"(?:module_id|moduleId|id)"\s*:\s*(\d+)',
                text,
            ),
            limit=500,
        )
    else:
        extra = _uniq_ints(
            [g for m in _MODULE_ID_RE.finditer(text) for g in m.groups() if g]
            + re.findall(r'(?i)"(?:id)"\s*:\s*(\d+)', text),
            limit=500,
        )
        # 合并：以 JSON 列表为主，补充正则漏网
        seen = set(ids)
        for n in extra:
            if n not in seen:
                ids.append(n)
                seen.add(n)
    ids = _uniq_ints(ids, limit=500)
    if total is None:
        tm = re.search(
            r'(?i)"(?:total|count|total_count|module_count)"\s*:\s*(\d+)',
            text,
        )
        if tm:
            total = int(tm.group(1))
    if total is None:
        tm2 = re.search(r"共\s*(\d+)\s*个(?:模块)?", text)
        if tm2:
            total = int(tm2.group(1))
    if total is None:
        total = len(ids)
    elif total < len(ids):
        # 权威 total 不应小于已解析 ID；上调到采样数
        total = len(ids)
    return {
        "module_ids": ids,
        "module_list_total": int(total or 0),
        "module_list_sampled": len(ids),
    }


def _is_list_recount_or_verify_command(command: str = "", blob: str = "") -> bool:
    """独立计数/复核命令：失败不得反写已成功的 get_testcases 列表。"""
    cmd = command or ""
    text = f"{cmd}\n{blob or ''}"
    if re.search(
        r"(?i)\blen\s*\(|\.count\s*\(|\bwc\b|独立计数|复核(?:总数|条数)|"
        r"case_count\s*=|print\s*\(\s*len|exit_code\s*=\s*255",
        text,
    ):
        # 纯 get_testcases 主查询不算复核
        if re.search(r"(?i)--action\s+get_testcases\b", cmd) and not re.search(
            r"(?i)python|len\s*\(|wc\b|count\s*\(", cmd
        ):
            return False
        return True
    if re.search(r"(?i)python(?:3)?\b", cmd) and not re.search(
        r"(?i)--action\s+get_testcases\b", cmd
    ):
        return True
    return False


def extract_case_affiliation(text: str, case_id: Any = None) -> Dict[str, Any]:
    """从详情正文提取指定 case 的权威 project/module，避免整篇误抓零星 id。"""
    blob = text or ""
    pairs = _parse_case_module_pairs(blob)
    cid = None
    try:
        if case_id not in (None, ""):
            cid = int(case_id)
    except (TypeError, ValueError):
        cid = None
    if cid is None:
        found = _uniq_ints(
            [g for m in _CASE_ID_RE.finditer(blob) for g in m.groups() if g]
        )
        cid = found[0] if found else None
    module_id = None
    if cid is not None and str(cid) in pairs:
        module_id = int(pairs[str(cid)])
    elif cid is not None:
        # 仅取该 case 邻近窗口内的 module_id
        m = re.search(
            rf'(?is)"(?:case_id|testcase_id)"\s*:\s*{cid}\b.{{0,400}}?'
            rf'"(?:module_id|moduleId)"\s*:\s*(\d+)',
            blob,
        )
        if not m:
            m = re.search(
                rf'(?is)"(?:module_id|moduleId)"\s*:\s*(\d+).{{0,400}}?'
                rf'"(?:case_id|testcase_id)"\s*:\s*{cid}\b',
                blob,
            )
        if m:
            module_id = int(m.group(1))
    if module_id is None:
        # 非严格 JSON：module_id=2 / module=2 / 归属 module=2
        m2 = re.search(
            rf"(?i)(?:module_id|moduleId|module)\s*[=:：]\s*(\d+)",
            blob,
        )
        if m2:
            module_id = int(m2.group(1))
        else:
            tops_m = _uniq_ints(
                [g for m in _MODULE_ID_RE.finditer(blob) for g in m.groups() if g],
                limit=3,
            )
            if len(tops_m) == 1:
                module_id = tops_m[0]
    project_id = None
    if cid is not None:
        pm = re.search(
            rf'(?is)"(?:case_id|testcase_id)"\s*:\s*{cid}\b.{{0,400}}?'
            rf'"(?:project_id|projectId)"\s*:\s*(\d+)',
            blob,
        )
        if not pm:
            pm = re.search(
                rf'(?is)"(?:project_id|projectId)"\s*:\s*(\d+).{{0,400}}?'
                rf'"(?:case_id|testcase_id)"\s*:\s*{cid}\b',
                blob,
            )
        if pm:
            project_id = int(pm.group(1))
    if project_id is None:
        # 详情常见顶层 project_id（非列表噪声）
        tops = _uniq_ints(
            [g for m in _PROJECT_ID_RE.finditer(blob) for g in m.groups() if g],
            limit=3,
        )
        if len(tops) == 1:
            project_id = tops[0]
        else:
            p2 = re.search(
                r"(?i)(?:project_id|projectId|project)\s*[=:：]\s*(\d+)",
                blob,
            )
            if p2:
                project_id = int(p2.group(1))
    return {
        "case_id": cid,
        "module_id": module_id,
        "project_id": project_id,
    }


def detail_module_under_ancestor(detail_module, ancestor_module) -> bool:
    """详情模块是查询/声明模块自己或子孙时，属于该模块回归范围。"""
    if detail_module in (None, "") or ancestor_module in (None, ""):
        return False
    try:
        detail_id = int(detail_module)
        ancestor_id = int(ancestor_module)
    except (TypeError, ValueError):
        return False
    if detail_id == ancestor_id:
        return True
    try:
        from testcases.models import TestCaseModule

        root = TestCaseModule.objects.filter(pk=ancestor_id).first()
        if root is not None and detail_id in set(root.get_all_descendant_ids() or []):
            return True
        node = TestCaseModule.objects.filter(pk=detail_id).select_related("parent").first()
        seen = set()
        while node is not None and node.pk not in seen:
            if int(node.pk) == ancestor_id:
                return True
            seen.add(node.pk)
            node = getattr(node, "parent", None)
    except Exception:
        return False
    return False


def detect_affiliation_conflict(
    facts: Optional[Dict[str, Any]],
    text: str,
    *,
    command: str = "",
) -> Optional[Dict[str, Any]]:
    """列表查询上下文与详情归属不一致 → data_conflict。

    归属规则（只读验收）：
    1) 查询 module_id=N 的列表可能包含子模块用例（平台父子口径）；
    2) 详情返回的 module_id 为该 case 的权威归属（就近提取，禁止整篇误抓）；
    3) 若列表项声明了 module_id，详情必须与声明一致，否则硬冲突；
    4) 若无列表声明、仅与查询父模块不同：记 scope_includes_descendants，**不**硬冲突
       （父模块列表含子孙用例是合法平台口径）。
    """
    facts = dict(facts or {})
    blob = text if isinstance(text, str) else str(text or "")
    cmd = command or ""
    # 列表类动作不在此校验（避免把列表自身的 module_id 误判为冲突）
    if re.search(r"(?i)get_testcases|list_testcases|get_modules\b", cmd):
        return None
    ctx = dict(facts.get("query_context") or {})
    disc = dict(facts.get("discovery_evidence") or {})
    cmd_ctx = _extract_cmd_context(cmd)
    expected_module = cmd_ctx.get("module_id") or ctx.get("module_id")
    expected_project = cmd_ctx.get("project_id") or ctx.get("project_id")
    # 详情类：get_testcase_detail / get_testcase（单数）；排除 execute_testcase
    is_detail = is_case_detail_read_command(cmd)
    if not is_detail:
        return None
    case_id = cmd_ctx.get("case_id")
    aff = extract_case_affiliation(blob, case_id)
    detail_module = aff.get("module_id")
    detail_project = aff.get("project_id")
    detail_case = aff.get("case_id") or case_id
    case_map = dict(ctx.get("case_module_map") or {})
    list_ids = {
        str(x)
        for x in (
            disc.get("list_case_ids")
            or disc.get("case_ids")
            or []
        )
    }
    in_list = detail_case is not None and str(detail_case) in list_ids
    declared = (
        case_map.get(str(detail_case)) if detail_case is not None else None
    )
    conflicts: List[str] = []
    soft_notes: List[str] = []
    policy = {
        "rule": "detail_module_authoritative_per_case",
        "parent_list_may_include_descendants": True,
        "requested_module_id": expected_module,
        "requested_project_id": expected_project,
        "note": (
            "父模块列表可含子孙模块用例；仅当详情与列表项声明不一致，"
            "或详情 case 不在成功列表中时记硬冲突。"
        ),
    }
    # 列表项「权威声明」：仅 payload 显式给出的 per-case module_id；
    # 查询父模块回填的 map 不算声明（见 absorb 的 inferred_from_query_scope）。
    inferred_map = dict(ctx.get("case_module_inferred") or {})
    declared_is_inferred = (
        detail_case is not None
        and str(detail_case) in inferred_map
        and declared is not None
        and int(inferred_map.get(str(detail_case)) or -1) == int(declared)
    )
    # 硬冲突：列表项真实声明与详情不一致（推断填充不算）。
    # 详情模块是声明模块或查询模块的子孙时，仍属该回归范围。
    if (
        declared is not None
        and detail_module is not None
        and int(declared) != int(detail_module)
        and not declared_is_inferred
    ):
        under_declared = detail_module_under_ancestor(detail_module, declared)
        under_query = detail_module_under_ancestor(detail_module, expected_module)
        if under_declared or under_query:
            soft_notes.append(
                f"子孙模块：case_id={detail_case} 详情 module_id={detail_module} "
                f"属于列表/查询模块 {declared if under_declared else expected_module}，"
                "不记 data_conflict"
            )
            soft_notes.append("scope_includes_descendants=true")
        else:
            conflicts.append(
                f"case_id={detail_case} 列表声明 module_id={declared}，"
                f"详情返回 module_id={detail_module}"
            )
    # 父子口径：查询父模块 ≠ 详情归属
    # - case 在成功列表内 → soft descendants
    # - 仅有查询范围推断声明 → soft（平台父子过滤合法）
    # - 否则硬冲突
    elif (
        expected_module not in (None, "")
        and detail_module is not None
        and int(detail_module) != int(expected_module)
    ):
        if in_list or declared_is_inferred or disc.get("scope_includes_descendants"):
            soft_notes.append(
                f"父子口径：查询 module_id={expected_module}，"
                f"case_id={detail_case} 详情归属 module_id={detail_module}"
                f"（列表可含子孙模块，不记硬冲突）"
            )
            soft_notes.append("scope_includes_descendants=true")
        else:
            # 尝试平台子树：详情模块是查询模块子孙 → soft
            in_subtree = False
            try:
                from testcases.models import TestCaseModule

                root = TestCaseModule.objects.filter(pk=int(expected_module)).first()
                if root is not None:
                    desc = set(root.get_all_descendant_ids() or [])
                    in_subtree = int(detail_module) in desc
            except Exception:
                in_subtree = False
            if in_subtree or detail_module_under_ancestor(
                detail_module, expected_module
            ):
                soft_notes.append(
                    f"子树口径：module_id={detail_module} 属于查询模块 "
                    f"{expected_module} 的子孙；不记硬冲突"
                )
                soft_notes.append("scope_includes_descendants=true")
            else:
                conflicts.append(
                    f"module_id 冲突：查询上下文 module_id={expected_module}，"
                    f"详情 case_id={detail_case} 返回 module_id={detail_module}，"
                    f"且该 case 不在成功列表/子树中"
                )
    if (
        expected_project not in (None, "")
        and detail_project is not None
        and int(detail_project) != int(expected_project)
    ):
        conflicts.append(
            f"project_id 冲突：查询上下文 project_id={expected_project}，"
            f"详情返回 project_id={detail_project}"
        )
    detail_affiliation = {
        "case_id": detail_case,
        "module_id": detail_module,
        "project_id": detail_project,
        "query_module_id": expected_module,
        "query_project_id": expected_project,
        "list_declared_module_id": declared,
        "in_successful_list": in_list,
        "detail_operation_id": (
            (disc.get("detail_operation_ids") or [None])[-1]
            if disc.get("detail_operation_ids")
            else None
        ),
        "list_operation_id": disc.get("list_operation_id") or "",
        "modules_operation_id": disc.get("modules_operation_id") or "",
        "detail_command": (cmd or "")[:240],
    }
    # 父子口径软提示：不硬阻塞，由调用方写入 discovery_evidence
    if soft_notes and not conflicts:
        return {
            "soft": True,
            "blocker_code": "",
            "affiliation_notes": soft_notes[:4],
            "detail_affiliation": detail_affiliation,
            "scope_includes_descendants": True,
            "affiliation_policy": policy,
        }
    if not conflicts:
        return None
    return {
        "soft": False,
        "blocker_code": "data_conflict",
        "wait_kind": "data_conflict",
        "conflicts": conflicts[:8],
        "expected_module_id": expected_module,
        "expected_project_id": expected_project,
        "detail_module_id": detail_module,
        "detail_project_id": detail_project,
        "detail_case_id": detail_case,
        "list_declared_module_id": declared,
        "in_successful_list": in_list,
        "list_operation_id": disc.get("list_operation_id") or "",
        "detail_operation_id": detail_affiliation.get("detail_operation_id") or "",
        "modules_operation_id": disc.get("modules_operation_id") or "",
        "detail_command": (cmd or "")[:240],
        "detail_affiliation": detail_affiliation,
        "affiliation_policy": policy,
        "affiliation_notes": soft_notes[:4],
        "raw_excerpt": (blob or "")[:500],
        "skip_case": detail_case is not None,
        "block_task": detail_case is None,
    }


def classify_empty_query_result(
    text: str = "",
    *,
    command: str = "",
    facts: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """区分：本次查询未发现记录 / 关联未核验 / 确认为零覆盖。"""
    blob = f"{command or ''}\n{text or ''}"
    empty = bool(
        re.search(
            r'(?i)"(?:cases|testcases|pages|items|ui_pages)"\s*:\s*\[\s*\]|'
            r'"(?:total|count|total_count)"\s*:\s*0\b|'
            r"0\s*条|为空|未找到|no\s+records?",
            blob,
        )
    )
    if not empty:
        return {"kind": "has_records", "label": "查询返回了记录"}
    # 有明确目标 module 且结果证明同 module → verified_zero
    ctx = dict((facts or {}).get("query_context") or {})
    target = ctx.get("module_id")
    detail_modules = _uniq_ints(
        [g for m in _MODULE_ID_RE.finditer(text or "") for g in m.groups() if g]
    )
    unrelated = bool(detail_modules and target and all(
        int(m) != int(target) for m in detail_modules
    ))
    if unrelated:
        return {
            "kind": "unrelated_scope",
            "label": (
                "本次查询返回了无关模块/范围，不能据此断言目标模块覆盖为零"
            ),
            "target_module_id": target,
            "returned_module_ids": detail_modules[:10],
        }
    if target and not unrelated:
        # 空且无无关模块 → 本次查询未发现记录（尚未核验「确认为零」除非显式确认）
        return {
            "kind": "query_no_records",
            "label": "本次查询未发现记录（不等于已核验的零覆盖）",
            "target_module_id": target,
        }
    return {
        "kind": "query_no_records",
        "label": "本次查询未发现记录",
    }


def update_checkpoint_evidence(
    facts: Optional[Dict[str, Any]],
    *,
    stage_id: str,
    status: str,
    evidence: Optional[Dict[str, Any]] = None,
    reason: str = "",
) -> Dict[str, Any]:
    """检查点证据账本：pending / passed / failed / blocked。

    evidence 建议含：tool_call_id / object_id / summary / file_path / op_kind。
    截图类证据仅当 exists=true（落盘确认）才可把 status 标为 passed。
    """
    out = dict(facts or {})
    ledger = dict(out.get("checkpoint_evidence") or {})
    sid = str(stage_id or "").strip() or "unknown"
    prev = dict(ledger.get(sid) or {})
    ev = dict(evidence or {})
    # 截图：引用 ≠ 落盘；未确认不得记为通过（只读查询不因截图降级检查点）
    readonly_ckpt = bool(
        out.get("readonly_verify")
        or (out.get("authorization_scope") or {}).get("readonly_verify")
        or (out.get("auth_scope") or {}).get("readonly_verify")
        or (out.get("auth_scope") or {}).get("forbid_case_execution")
    )
    if (
        status == "passed"
        and ev.get("screenshot_refs")
        and not ev.get("screenshot_confirmed")
        and not readonly_ckpt
    ):
        if not ev.get("file_path") and not ev.get("exists"):
            status = "pending"
            reason = reason or "screenshot_unconfirmed"
            ev["trace_note"] = "截图引用未落盘，不计本轮验收证据"
    # 硬失败/阻塞可覆盖已通过（列表拒绝、详情失败、归属冲突）
    # 注意：data_conflict / detail_* 不得覆盖已通过的列表检查点
    hard_override = status in {"failed", "blocked"} and reason in {
        "list_query_failed",
        "detail_read_failed",
        "data_conflict",
        "detail_read_limit",
        "readonly_list_detail_conflict",
    }
    if (
        hard_override
        and reason in {
            "data_conflict",
            "detail_read_failed",
            "detail_read_limit",
            "readonly_list_detail_conflict",
        }
        and str(sid) in {"query_case_list", "query_modules"}
        and str(prev.get("status") or "") == "passed"
    ):
        # 列表/模块已通过：冲突记到旁路，不回退 2/2→1/2 的列表侧
        entry = dict(prev)
        entry["related_detail_block"] = {
            "reason": reason,
            "evidence": ev,
            "at": _utcnow_iso(),
        }
        ledger[sid] = entry
        out["checkpoint_evidence"] = ledger
        return out
    # 列表已失败时，禁止同阶段被后续详情/旁路步骤改回 passed
    prev_failed_list = (
        str(sid) in {"query_case_list", "query_cases"}
        and str(prev.get("status") or "") == "failed"
        and str(prev.get("reason") or "") == "list_query_failed"
        and status == "passed"
    )
    disc_now = out.get("discovery_evidence") if isinstance(out.get("discovery_evidence"), dict) else {}
    # 后续真正成功的列表查询可以覆盖先前失败；详情/旁路步骤仍不得把失败列表改回通过。
    failed_scope = disc_now.get("list_failed_scope")
    current_scope = disc_now.get("list_query_scope")
    same_scope = (not failed_scope) or list_query_scopes_match(
        failed_scope, current_scope
    )
    list_recovered = bool(
        status == "passed"
        and str(sid) == "query_case_list"
        and disc_now.get("list_query_ok")
        and not disc_now.get("list_query_failed")
        and disc_now.get("list_operation_id")
        and same_scope
        and (
            disc_now.get("list_case_ids")
            or disc_now.get("list_empty_confirmed")
        )
    )
    if (not list_recovered) and (
        prev_failed_list or (
            status == "passed"
            and str(sid) in {"query_case_list", "query_cases"}
            and disc_now.get("list_query_failed")
            and not disc_now.get("list_query_ok")
        )
    ):
        entry = dict(prev) if prev else {
            "status": "failed",
            "reason": "list_query_failed",
            "evidence": dict(prev.get("evidence") or {}) if prev else {},
            "updated_at": _utcnow_iso(),
        }
        entry["status"] = "failed"
        entry["reason"] = "list_query_failed"
        entry["last_rejected_pass"] = {
            "reason": reason,
            "evidence": ev,
            "at": _utcnow_iso(),
        }
        ledger[sid] = entry
        out["checkpoint_evidence"] = ledger
        return out
    # 已通过的不被普通失败/pending 静默覆盖（批量部分失败场景）
    # 详情按对象重算：任一目标缺字段时，允许从通过回到 pending
    detail_object_recompute = (
        str(sid) in {"query_case_detail", "query_cases"}
        and reason in {
            "detail_fields_incomplete",
            "detail_objects_incomplete",
            "detail_missing_operation_id",
            "detail_read_ok",
        }
    )
    if (
        prev.get("status") == "passed"
        and status in {"failed", "pending"}
        and not hard_override
        and not detail_object_recompute
    ):
        entry = dict(prev)
        entry["last_failed_attempt"] = {
            "reason": reason,
            "evidence": ev,
            "at": _utcnow_iso(),
        }
    else:
        # 合并可追溯字段
        merged_ev = {
            **(dict(prev.get("evidence") or {})),
            **ev,
        }
        for k in (
            "tool_call_id",
            "object_id",
            "summary",
            "file_path",
            "op_kind",
            "case_id",
            "module_id",
        ):
            if k in ev and ev[k] not in (None, ""):
                merged_ev[k] = ev[k]
        entry = {
            "status": status,
            "reason": reason or prev.get("reason") or "",
            "evidence": merged_ev,
            "updated_at": _utcnow_iso(),
            "plan_version": int(out.get("plan_version") or prev.get("plan_version") or 1),
        }
    ledger[sid] = entry
    out["checkpoint_evidence"] = ledger
    return out


_SYNTHETIC_BATCH_OP_RE = re.compile(r"^(?:skip|err|batch)-\d+$")


def extract_batch_sub_operation_id(row: Optional[Dict[str, Any]]) -> str:
    """从批量子结果取出真实 operation_id，忽略 skip-/err-/batch- 占位。"""
    item = row if isinstance(row, dict) else {}
    candidates = [item.get("operation_id")]
    text = str(item.get("result") or item.get("error") or "")
    parsed = _parse_jsonish(text)
    if isinstance(parsed, dict):
        candidates.append(parsed.get("operation_id"))
        data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        candidates.append(data.get("operation_id"))
        evidence = (
            parsed.get("evidence") if isinstance(parsed.get("evidence"), dict) else {}
        )
        candidates.append(evidence.get("operation_id"))
    match = re.search(r'(?i)"operation_id"\s*:\s*"([^"]+)"', text)
    if match:
        candidates.append(match.group(1))
    match = re.search(r"(?i)operation_id=([A-Za-z0-9_-]{8,})", text)
    if match:
        candidates.append(match.group(1))
    for raw in candidates:
        value = str(raw or "").strip()
        if value and not _SYNTHETIC_BATCH_OP_RE.match(value):
            return value
    return ""


def _parse_jsonish(text: str) -> Any:
    blob = (text or "").strip()
    if not blob:
        return None
    if blob.startswith("{") or blob.startswith("["):
        try:
            return json.loads(blob)
        except Exception:
            pass
    start = blob.find("{")
    end = blob.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(blob[start : end + 1])
        except Exception:
            return None
    return None


def extract_detail_delivery_fields(text: str) -> Dict[str, Any]:
    """从详情正文取出前置条件、第一步操作和预期结果，供终答直接交付。"""
    parsed = _parse_jsonish(text)
    payload = parsed if isinstance(parsed, dict) else {}
    if isinstance(payload.get("data"), dict) and (
        payload["data"].get("steps") or payload["data"].get("case_id")
    ):
        payload = payload["data"]
    elif isinstance(payload.get("data"), dict) and isinstance(
        payload["data"].get("raw_text"), str
    ):
        nested = _parse_jsonish(payload["data"].get("raw_text") or "")
        if isinstance(nested, dict):
            payload = nested.get("data") if isinstance(nested.get("data"), dict) else nested
    steps = payload.get("steps") if isinstance(payload.get("steps"), list) else []
    first = steps[0] if steps and isinstance(steps[0], dict) else {}
    expected = (
        first.get("expected_result")
        or payload.get("expected_result")
        or payload.get("expected")
        or ""
    )
    return {
        "precondition": str(payload.get("precondition") or "").strip(),
        "first_step": str(
            first.get("description") or first.get("action") or first.get("step") or ""
        ).strip(),
        "expected_result": str(expected or "").strip(),
        "name": str(payload.get("name") or "").strip(),
        "case_id": payload.get("case_id") or payload.get("id"),
        "module_id": payload.get("module_id") or payload.get("module"),
        "project_id": payload.get("project_id") or payload.get("project"),
    }


def batch_sub_absorb_text(row: Optional[Dict[str, Any]], command: str = "") -> str:
    """批量子结果入账文本：解开 ToolResult 包装，保留列表/详情正文。"""
    item = row if isinstance(row, dict) else {}
    text = str(item.get("result") or item.get("error") or "")
    parsed = _parse_jsonish(text)
    if not isinstance(parsed, dict):
        return text
    data = parsed.get("data") if isinstance(parsed.get("data"), dict) else None
    if data is None and not parsed.get("status") and not parsed.get("operation_id"):
        return text
    payload = data if isinstance(data, dict) else parsed
    raw = payload.get("raw_text") if isinstance(payload, dict) else ""
    built = build_absorb_text_from_tool_result(
        summary=str(parsed.get("summary") or ""),
        data=payload,
        command=command,
    )
    built_has_fields = bool(
        built
        and re.search(
            r'(?i)"(?:cases|steps|case_id|precondition|expected_result)"\s*:',
            built,
        )
    )
    if built_has_fields:
        return built
    if isinstance(raw, str) and raw.strip():
        return raw
    return built or text


def complete_detail_delivery_evidence(
    facts: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """用已入账详情正文补全前置条件、第一步操作和预期结果。"""
    out = dict(facts or {})
    disc = dict(out.get("discovery_evidence") or {})
    records = _detail_records_map(disc)
    changed = False
    for cid, rec in list(records.items()):
        fields = extract_detail_delivery_fields(str(rec.get("content") or ""))
        for key in ("precondition", "first_step", "expected_result"):
            if not rec.get(key) and fields.get(key):
                rec[key] = fields.get(key)
                changed = True
        records[cid] = rec
    if changed or records:
        disc["detail_records"] = records
        out["discovery_evidence"] = disc
    return out


def required_details_already_complete(facts: Optional[Dict[str, Any]]) -> bool:
    """计划要求的详情对象都已有成功凭证。无明确详情目标时不得提前收口。"""
    blob = dict(facts or {})
    goal = blob.get("task_goal") if isinstance(blob.get("task_goal"), dict) else {}
    scope = str(goal.get("readonly_scope") or "")
    has_detail_goal = bool(
        goal.get("detail_count") not in (None, "")
        or scope in {"detail", "list_detail", "modules_detail", "three_step"}
        or (goal.get("filters") or {}).get("case_ids")
    )
    if not has_detail_goal:
        return False
    filled = complete_detail_delivery_evidence(blob)
    agg = aggregate_detail_object_results(filled)
    required_n = int(agg.get("required_detail_count") or 0)
    return bool(
        agg.get("complete")
        and required_n > 0
        and int(agg.get("complete_count") or 0) >= required_n
    )


def cached_detail_reuse_payload(
    facts: Optional[Dict[str, Any]],
    case_id: Any = None,
) -> str:
    """把已成功读取的详情复用为本次工具结果，避免再撞读取上限。"""
    filled = complete_detail_delivery_evidence(facts)
    disc = (
        filled.get("discovery_evidence")
        if isinstance(filled.get("discovery_evidence"), dict)
        else {}
    )
    records = _detail_records_map(disc)
    rec = dict(records.get(str(case_id)) or {}) if case_id not in (None, "") else {}
    if not rec:
        for item in records.values():
            if item.get("complete") and item.get("operation_id"):
                rec = dict(item)
                break
    first_step = str(rec.get("first_step") or "")
    expected = str(rec.get("expected_result") or "")
    payload = {
        "status": "succeeded",
        "operation_id": rec.get("operation_id") or "",
        "reused": True,
        "summary": f"复用已读取的用例 {rec.get('case_id') or case_id} 详情",
        "data": {
            "case_id": rec.get("case_id") or case_id,
            "module_id": (rec.get("affiliation") or {}).get("module_id"),
            "project_id": (rec.get("affiliation") or {}).get("project_id"),
            "precondition": rec.get("precondition") or "",
            "steps": [
                {
                    "description": first_step,
                    "expected_result": expected,
                }
            ]
            if first_step or expected
            else [],
            "expected_result": expected,
            "content": rec.get("content") or "",
        },
    }
    return json.dumps(payload, ensure_ascii=False)


def detail_case_already_complete(
    facts: Optional[Dict[str, Any]], case_id: Any
) -> bool:
    """该用例已有成功详情凭证，再次读取应复用而不是撞上限。"""
    if case_id in (None, ""):
        return False
    disc = (
        (facts or {}).get("discovery_evidence")
        if isinstance((facts or {}).get("discovery_evidence"), dict)
        else {}
    )
    records = _detail_records_map(disc)
    rec = records.get(str(case_id)) or {}
    reads = {str(x) for x in (disc.get("detail_reads") or []) if x not in (None, "")}
    return bool(
        str(case_id) in reads
        and rec.get("complete")
        and rec.get("operation_id")
    )


def absorb_batch_sub_results_into_facts(
    facts: Optional[Dict[str, Any]],
    batch_payload: Any,
    *,
    stage_id: str = "",
) -> Dict[str, Any]:
    """批量工具：按子操作拆分入账；成功项推进证据，失败项单独记录。"""
    out = dict(facts or {})
    data = batch_payload
    if isinstance(batch_payload, str):
        try:
            import json as _json

            data = _json.loads(batch_payload)
        except Exception:
            data = None
    if not isinstance(data, dict):
        return out
    results = data.get("results")
    if not isinstance(results, list):
        return out
    summary = dict(data.get("summary") or {})
    sub_ledger = list(out.get("batch_sub_results") or [])
    ok_n = 0
    fail_n = 0
    for r in results:
        if not isinstance(r, dict):
            continue
        status = str(r.get("status") or "").lower()
        cmd = str(r.get("command") or "")
        skill = str(r.get("skill_name") or "")
        raw_text = str(r.get("result") or r.get("error") or "")
        text = batch_sub_absorb_text(r, cmd) or raw_text
        cmd_ctx = _extract_cmd_context(cmd)
        delivery_from_text = extract_detail_delivery_fields(text)
        delivery_from_raw = extract_detail_delivery_fields(raw_text)
        delivery = {
            key: delivery_from_text.get(key) or delivery_from_raw.get(key)
            for key in (
                "precondition",
                "first_step",
                "expected_result",
                "name",
                "case_id",
                "module_id",
                "project_id",
            )
        }
        entry = {
            "index": r.get("index"),
            "step_id": r.get("step_id"),
            "skill_name": skill,
            "command": cmd[:240],
            "status": status,
            "at": _utcnow_iso(),
            "project_id": cmd_ctx.get("project_id") or delivery.get("project_id"),
            "module_id": cmd_ctx.get("module_id") or delivery.get("module_id"),
            "case_id": cmd_ctx.get("case_id") or delivery.get("case_id"),
            "content": (text or raw_text)[:800],
        }
        sub_op_id = extract_batch_sub_operation_id(r)
        if sub_op_id:
            entry["operation_id"] = sub_op_id
        if status in {"succeeded", "success", "ok"}:
            ok_n += 1
            out = absorb_discovery_into_facts(
                out,
                text,
                skill_name=skill,
                command=cmd,
                stage_id=stage_id,
                tool_succeeded=True,
                operation_id=sub_op_id,
            )
            # 冲突检测（soft 父子口径不计入失败）
            conflict = detect_affiliation_conflict(out, text, command=cmd)
            if (
                isinstance(conflict, dict)
                and conflict.get("conflicts")
                and not conflict.get("soft")
                and not conflict.get("skip_case")
            ):
                fail_n += 1
                entry["status"] = "data_conflict"
                entry["conflict"] = conflict
                out["data_conflict"] = conflict
                # 冲突只挡详情检查点，禁止改写/回退已通过的列表检查点
                out = update_checkpoint_evidence(
                    out,
                    stage_id="query_case_detail",
                    status="blocked",
                    evidence={
                        "conflict": conflict,
                        "command": cmd[:200],
                        "operation_id": conflict.get("detail_operation_id") or sub_op_id,
                        "list_operation_id": conflict.get("list_operation_id")
                        or (out.get("discovery_evidence") or {}).get("list_operation_id")
                        or "",
                        "summary": (
                            "详情归属冲突（列表成功证据已保留）："
                            + "；".join(conflict.get("conflicts") or [])[:200]
                        ),
                    },
                    reason="data_conflict",
                )
            else:
                entry["absorbed"] = True
                if isinstance(conflict, dict) and conflict.get("soft"):
                    entry["affiliation"] = conflict.get("detail_affiliation")
        elif status in {"failed", "error", "unknown"}:
            fail_n += 1
            entry["error"] = str(r.get("error") or text)[:240]
            # 失败子项也要吸收：列表拒绝/详情失败不得被成功兄弟项盖过
            out = absorb_discovery_into_facts(
                out,
                text or entry["error"],
                skill_name=skill,
                command=cmd,
                stage_id=stage_id,
                tool_succeeded=False,
                operation_id=sub_op_id,
            )
        sub_ledger.append(entry)
    out["batch_sub_results"] = sub_ledger[-40:]
    out["last_batch_summary"] = {
        "total": summary.get("total") or len(results),
        "success": summary.get("success") if "success" in summary else ok_n,
        "error": summary.get("error") if "error" in summary else fail_n,
        "partial": bool(ok_n and fail_n),
        "message": summary.get("message") or "",
    }
    # 有成功子项：推进证据账本；列表失败/冲突优先
    if ok_n > 0 or fail_n > 0:
        disc_b = out.get("discovery_evidence") or {}
        list_ok = bool(
            (disc_b or {}).get("list_query_ok")
            and (disc_b or {}).get("list_case_ids")
        )
        list_failed = bool((disc_b or {}).get("list_query_failed"))
        has_case = bool(
            list_ok
            or (disc_b or {}).get("list_case_ids")
            or (
                isinstance(out.get("case_ref"), dict)
                and out["case_ref"].get("case_id")
                and str(out["case_ref"].get("case_id")) != "browser_fallback"
            )
        )
        detail_reads = list((disc_b or {}).get("detail_reads") or [])
        # 只读业务三步：列表与详情分账；列表命中 ≠ 详情通过
        readonlyish = bool(
            (out.get("authorization_scope") or {}).get("readonly_verify")
            or (out.get("auth_scope") or {}).get("readonly_verify")
            or out.get("readonly_verify")
            or stage_id
            in {
                "query_cases",
                "query_case_list",
                "query_case_detail",
                "kb_rules",
                "verify_ui_coverage",
            }
        )
        detail_ops_b = list((disc_b or {}).get("detail_operation_ids") or [])
        list_op_b = (disc_b or {}).get("list_operation_id") or ""
        if not list_op_b:
            for entry in sub_ledger:
                if not isinstance(entry, dict):
                    continue
                cmd_l = str(entry.get("command") or "")
                if not re.search(r"(?i)get_testcases|list_testcases", cmd_l):
                    continue
                if re.search(r"(?i)get_testcase_detail|get_case_detail", cmd_l):
                    continue
                if str(entry.get("status") or "").lower() not in {
                    "succeeded",
                    "success",
                    "ok",
                }:
                    continue
                list_op_b = str(entry.get("operation_id") or "").strip()
                if list_op_b:
                    disc_b = dict(disc_b or {})
                    disc_b["list_operation_id"] = list_op_b
                    out["discovery_evidence"] = disc_b
                    break
        # 列表检查点
        if list_failed and not list_ok:
            out = update_checkpoint_evidence(
                out,
                stage_id="query_case_list",
                status="failed",
                evidence={
                    "op_kind": "batch",
                    "list_operation_id": list_op_b,
                    "summary": f"batch list failed ok={ok_n} fail={fail_n}",
                },
                reason="list_query_failed",
            )
        elif list_ok:
            list_entry = next(
                (
                    entry
                    for entry in reversed(sub_ledger)
                    if isinstance(entry, dict)
                    and str(entry.get("operation_id") or "") == str(list_op_b)
                ),
                {},
            )
            out = update_checkpoint_evidence(
                out,
                stage_id="query_case_list",
                status="passed" if list_op_b else "pending",
                evidence={
                    "op_kind": "batch",
                    "list_operation_id": list_op_b,
                    "operation_id": list_op_b,
                    "project_id": (list_entry or {}).get("project_id")
                    or (disc_b or {}).get("list_project_id"),
                    "module_id": (list_entry or {}).get("module_id")
                    or (disc_b or {}).get("list_module_id"),
                    "content": (list_entry or {}).get("content") or "",
                    "ids": list((disc_b or {}).get("list_case_ids") or [])[:10],
                    "summary": f"batch list ok={ok_n}",
                },
                reason="list_query_ok" if list_op_b else "list_missing_operation_id",
            )
        # 详情检查点（只读必须独立）
        if out.get("data_conflict") and not (
            isinstance(out.get("data_conflict"), dict)
            and out["data_conflict"].get("soft")
        ):
            out = update_checkpoint_evidence(
                out,
                stage_id="query_case_detail",
                status="blocked",
                evidence={
                    "op_kind": "batch",
                    "detail_operation_ids": detail_ops_b[:10],
                    "conflict": out.get("data_conflict"),
                    "summary": f"batch detail blocked ok={ok_n} fail={fail_n}",
                },
                reason="data_conflict",
            )
        elif (disc_b or {}).get("detail_read_failures") and not detail_reads:
            out = update_checkpoint_evidence(
                out,
                stage_id="query_case_detail",
                status="failed",
                evidence={
                    "op_kind": "batch",
                    "summary": "batch detail read failed",
                },
                reason="detail_read_failed",
            )
        elif detail_reads and detail_ops_b and not out.get("detail_read_failed"):
            out = complete_detail_delivery_evidence(out)
            disc_b = out.get("discovery_evidence") or disc_b
            out = update_checkpoint_evidence(
                out,
                stage_id="query_case_detail",
                status="passed",
                evidence={
                    "op_kind": "batch",
                    "detail_reads": detail_reads[:10],
                    "detail_operation_ids": detail_ops_b[:10],
                    "operation_id": detail_ops_b[-1],
                    "objects": [
                        {
                            "case_id": rec.get("case_id"),
                            "operation_id": rec.get("operation_id"),
                            "project_id": (rec.get("affiliation") or {}).get("project_id"),
                            "module_id": (rec.get("affiliation") or {}).get("module_id"),
                            "status": "succeeded" if rec.get("complete") else "pending",
                        }
                        for rec in (
                            ((disc_b or {}).get("detail_records") or {}).values()
                            if isinstance((disc_b or {}).get("detail_records"), dict)
                            else []
                        )
                        if isinstance(rec, dict)
                    ][:10],
                    "summary": f"batch detail ok={ok_n}",
                },
                reason="batch_list_and_detail",
            )
        elif readonlyish and list_ok and not detail_reads:
            out = update_checkpoint_evidence(
                out,
                stage_id="query_case_detail",
                status="pending",
                evidence={
                    "op_kind": "batch",
                    "summary": "列表已入账，详情尚未核验",
                },
                reason="readonly_detail_required",
            )
        elif has_case and not readonlyish:
            out = update_checkpoint_evidence(
                out,
                stage_id=stage_id or "query_case_list",
                status="passed" if not fail_n else "pending",
                evidence={
                    "batch_partial_success": bool(fail_n),
                    "success": ok_n,
                    "error": fail_n,
                    "case_ids": list((disc_b or {}).get("list_case_ids") or [])[:10]
                    if list_ok
                    else [],
                    "detail_reads": detail_reads[:10],
                    "list_operation_id": list_op_b,
                    "detail_operation_ids": detail_ops_b[:10],
                    "op_kind": "batch",
                    "summary": f"batch ok={ok_n} fail={fail_n}",
                },
                reason="batch_success" if not fail_n else "batch_partial_success",
            )
        # 兼容旧 query_cases 合并节点
        if stage_id == "query_cases" or (
            isinstance((out.get("checkpoint_evidence") or {}).get("query_cases"), dict)
        ):
            both_ok = bool(
                list_ok
                and list_op_b
                and detail_reads
                and detail_ops_b
                and not out.get("detail_read_failed")
                and not out.get("data_conflict")
            )
            out = update_checkpoint_evidence(
                out,
                stage_id="query_cases",
                status="passed" if both_ok else ("failed" if list_failed else "pending"),
                evidence={
                    "list_operation_id": list_op_b,
                    "detail_operation_ids": detail_ops_b[:10],
                    "detail_reads": detail_reads[:10],
                    "summary": f"compat query_cases ok={ok_n} fail={fail_n}",
                },
                reason="batch_list_and_detail" if both_ok else "readonly_detail_required",
            )
    return out


# 跨续跑硬限：同一任务最多读取 N 条用例详情
MAX_CASE_DETAIL_READS = 3
MAX_EXEC_CASE_DETAIL_READS = 500


def detail_read_cap(
    facts: Optional[Dict[str, Any]],
    case_id: Any = None,
    *,
    auth_scope: Optional[Dict[str, Any]] = None,
) -> int:
    """详情上限从同一计划目标读取。3 是默认批大小，不是任务硬顶。"""
    f = facts if isinstance(facts, dict) else {}
    auth = auth_scope if isinstance(auth_scope, dict) else {}
    targets = plan_query_targets(f)
    required = int(targets.get("required_detail_count") or 1)
    readonly = bool(
        f.get("readonly_verify")
        or auth.get("readonly_verify")
        or auth.get("forbid_case_execution")
    )
    if readonly:
        return max(MAX_CASE_DETAIL_READS, min(required, MAX_EXEC_CASE_DETAIL_READS))
    disc = f.get("discovery_evidence") if isinstance(f.get("discovery_evidence"), dict) else {}
    listed = {str(x) for x in (disc.get("list_case_ids") or [])}
    if not (disc.get("list_query_ok") and listed):
        return max(MAX_CASE_DETAIL_READS, min(required, MAX_EXEC_CASE_DETAIL_READS))
    if case_id is not None and str(case_id) not in listed:
        return MAX_CASE_DETAIL_READS
    return max(
        MAX_CASE_DETAIL_READS,
        min(max(len(listed), required), MAX_EXEC_CASE_DETAIL_READS),
    )


def next_detail_batch(
    facts: Optional[Dict[str, Any]] = None,
    *,
    batch_size: Optional[int] = None,
) -> Dict[str, Any]:
    """超过默认批次时按游标给出下一批待读详情。"""
    f = facts if isinstance(facts, dict) else {}
    disc = f.get("discovery_evidence") if isinstance(f.get("discovery_evidence"), dict) else {}
    targets = plan_query_targets(f)
    size = int(batch_size or targets.get("batch_size") or DEFAULT_DETAIL_BATCH_SIZE)
    required_n = int(targets.get("required_detail_count") or 1)
    listed = [x for x in (disc.get("list_case_ids") or []) if str(x) != "browser_fallback"]
    explicit_ids = [
        x for x in (targets.get("explicit_case_ids") or []) if x not in (None, "")
    ]
    if explicit_ids:
        target_ids = explicit_ids
    else:
        target_ids = listed[:required_n] if listed else []
    done = set()
    for item in disc.get("detail_reads") or []:
        if isinstance(item, dict) and item.get("case_id") not in (None, ""):
            done.add(str(item.get("case_id")))
        elif item not in (None, ""):
            done.add(str(item))
    records = disc.get("detail_records") if isinstance(disc.get("detail_records"), dict) else {}
    unread = []
    for cid in target_ids:
        rec = records.get(str(cid)) if isinstance(records.get(str(cid)), dict) else {}
        if str(cid) not in done or rec.get("complete") is False:
            unread.append(cid)
    cursor = int(disc.get("detail_cursor") or 0)
    batch = unread[:size]
    return {
        "batch_size": size,
        "cursor": cursor,
        "next_ids": batch,
        "unread_ids": unread,
        "required_detail_count": required_n,
        "has_more": len(unread) > len(batch),
    }


def _blob_looks_like_business_failure(blob: str) -> bool:
    """工具文本是否为业务失败（不得记成功）。"""
    text = blob or ""
    if re.search(r"(?i)业务失败，不得记为成功|business_rejected|不得记为成功", text):
        return True
    if re.search(
        r'(?i)"status"\s*:\s*"(failed|error)"|"execution_status"\s*:\s*"failed"',
        text,
    ):
        return True
    if re.search(r'(?i)"ok"\s*:\s*false|"success"\s*:\s*false', text):
        return True
    return False


def assess_kb_rules_satisfaction(text: str = "") -> Dict[str, Any]:
    """区分知识库「检索命中」与「内容满足检查点」。

    full：含模块/用例列表/详情查询规则或动作参数说明
    partial：仅入口/手册/环境地址（须可打开 URL/主机），或缺查询规则
    miss：无关（商城下单/支付等）、空、或仅有文本命中无可打开入口
    """
    blob = text or ""
    # 正向查询规则：动作名/参数说明；单纯「未包含模块列表」等否定叙述不算满足
    has_query_rules = bool(
        re.search(
            r"(?i)get_modules|get_testcases|get_testcase_detail|list_testcases|"
            r"--action\s+get_(?:modules|testcases|testcase)",
            blob,
        )
        or re.search(
            r"(?i)(?:如何|用以|用于|使用|调用|执行|查询|获取|读取)"
            r".{0,16}(?:模块列表|用例列表|用例详情|查询规则)"
            r"|(?:模块列表|用例列表|用例详情).{0,24}"
            r"(?:--action|project_id|module_id|case_id|get_modules|get_testcases|get_testcase)",
            blob,
        )
        or re.search(
            r"(?i)project_id.{0,48}(?:get_modules|模块)"
            r"|module_id.{0,48}(?:get_testcases|用例列表|用例)"
            r"|case_id.{0,48}(?:get_testcase|详情)",
            blob,
        )
    )
    has_platform_entry = bool(
        re.search(
            r"(?i)测试管理|loca-?stude|手册|入口|环境地址|操作要点|知识库",
            blob,
        )
    )
    # 可打开入口：http(s) URL 或明确主机（避免「有文本命中」冒充可进）
    openable_urls = re.findall(r"https?://[^\s\"'<>]+", blob, flags=re.I)
    has_openable_host = bool(
        re.search(
            r"(?i)\b(?:admin|tm|portal|docs?)[.\-][\w.-]+\.[a-z]{2,}\b|"
            r"\b[\w.-]+\.(?:com|cn|io|net|cc)\b",
            blob,
        )
    )
    has_openable_entry = bool(openable_urls) or has_openable_host
    unrelated = bool(
        re.search(
            r"(?i)加购|下单|支付|购物车|商城商品|sku|结算",
            blob,
        )
    )
    # 入口命中但缺查询规则 → partial；入口词有但无可打开 URL/主机 → miss
    if has_query_rules:
        grade = "full"
    elif has_platform_entry and has_openable_entry:
        grade = "partial"
    elif has_platform_entry and not has_openable_entry:
        grade = "miss"
    elif unrelated or not blob.strip():
        grade = "miss"
    else:
        grade = "miss"
    return {
        "grade": grade,
        "has_query_rules": has_query_rules,
        "has_platform_entry": has_platform_entry,
        "has_openable_entry": has_openable_entry,
        "openable_urls": openable_urls[:5],
        "unrelated_docs": bool(unrelated and not has_query_rules),
        "hit": bool(blob.strip()),
        "satisfies_checkpoint": grade == "full",
    }


def sync_structured_results(
    facts: Optional[Dict[str, Any]],
    *,
    op_kind: str = "",
) -> Dict[str, Any]:
    """任务卡与最终报告唯一结构化口径。"""
    target = dict(facts or {})
    # 执行计划：查到功能用例或确认可转浏览器后，query_cases 即可通过
    if execute_query_cases_ready(target):
        disc_ready = (
            target.get("discovery_evidence")
            if isinstance(target.get("discovery_evidence"), dict)
            else {}
        )
        target = update_checkpoint_evidence(
            target,
            stage_id="query_cases",
            status="passed",
            evidence={
                "op_kind": "query_cases",
                "operation_id": disc_ready.get("list_operation_id") or "",
                "list_operation_id": disc_ready.get("list_operation_id") or "",
                "ids": list(disc_ready.get("list_case_ids") or [])[:500],
                "object_id": str(
                    disc_ready.get("first_case_id")
                    or (
                        (disc_ready.get("list_case_ids") or [""])[0]
                        if disc_ready.get("list_case_ids")
                        else ""
                    )
                ),
                "summary": (
                    "执行计划已确认用例来源"
                    if disc_ready.get("list_case_ids")
                    else "无结构化 UI 用例，可转浏览器实测"
                ),
            },
            reason=(
                "execute_case_bound"
                if disc_ready.get("list_case_ids")
                else "browser_fallback"
            ),
        )
    d = dict(target.get("discovery_evidence") or {})
    case_ids_now = list(d.get("list_case_ids") or d.get("case_ids") or [])
    # 模块数优先用 get_modules 成功列表，避免详情零星 module_id 污染
    module_list_ids = list(d.get("module_list_ids") or [])
    module_ids_now = module_list_ids or list(d.get("module_ids") or [])
    detail_reads_now = list(d.get("detail_reads") or [])
    shots_now = list(d.get("screenshot_paths") or [])
    shots_ok = [
        s for s in shots_now if isinstance(s, dict) and s.get("exists")
    ]
    first_case = (
        d.get("first_case_id")
        or (target.get("query_context") or {}).get("first_case_id")
        or (
            case_ids_now[0]
            if case_ids_now and str(case_ids_now[0]) != "browser_fallback"
            else None
        )
    )
    detail_fails = list(d.get("detail_read_failures") or [])
    kb = dict(target.get("kb_rules_assessment") or d.get("kb_rules_assessment") or {})
    ckpt = dict(target.get("checkpoint_evidence") or {})
    # 闸门：成功列表 + operation_id；展示：有成功列表正文即可（缺 op 仍显示已解析）
    list_empty_confirmed = bool(
        d.get("list_empty_confirmed")
        and d.get("list_operation_id")
        and d.get("list_query_ok")
        and not d.get("list_query_failed")
    )
    list_observed = bool(
        d.get("list_query_ok")
        and (d.get("list_case_ids") or list_empty_confirmed)
        and not d.get("list_query_failed")
    )
    list_ok = bool(list_observed and d.get("list_operation_id"))
    from orchestrator_integration.list_objects import (
        goal_list_object,
        is_generic_list_object,
        object_list_ready,
    )

    goal_now = target.get("task_goal") if isinstance(target.get("task_goal"), dict) else {}
    generic_list = is_generic_list_object(goal_list_object(goal_now))
    if generic_list:
        list_ok = object_list_ready(target)
        list_observed = list_ok
        d["list_echo_truncated"] = not list_ok
    target_module = plan_query_targets(target).get("module_id")
    if (
        list_ok
        and target_module is not None
        and d.get("list_module_id") not in (None, "")
        and int(d.get("list_module_id")) != int(target_module)
    ):
        list_ok = False
    list_case_count = 0
    if list_observed:
        # 未复核的平台 total 不得作为卡片/终报主口径
        if list_empty_confirmed and not d.get("list_case_ids"):
            list_case_count = 0
        else:
            parsed_count = int(
                d.get("list_case_count_parsed")
                or len(
                    [c for c in case_ids_now if str(c) != "browser_fallback"]
                )
                or 0
            )
            platform_count = d.get("list_case_count_platform")
            if (
                platform_count is not None
                and not d.get("list_case_count_platform_unverified")
                and str(d.get("list_case_count_source") or "") != "parsed_ids"
            ):
                list_case_count = int(platform_count)
            else:
                list_case_count = parsed_count
    detail_agg = aggregate_detail_object_results(target)
    detail_fields_now = dict(d.get("detail_fields") or {})
    if d.get("detail_records") or d.get("detail_reads"):
        detail_fields_now = {
            **detail_fields_now,
            "complete": bool(detail_agg.get("complete")),
            "has_steps": bool(detail_agg.get("has_steps")),
            "has_expected": bool(detail_agg.get("has_expected")),
            "missing": list(detail_agg.get("missing") or []),
            "objects": list(detail_agg.get("objects") or []),
            "incomplete_ids": list(detail_agg.get("incomplete_ids") or []),
            "missing_ids": list(detail_agg.get("missing_ids") or []),
        }
    detail_ops_now = list(d.get("detail_operation_ids") or [])
    required_details = required_detail_count_from_facts(target)
    explicit_detail_ids = [
        x
        for x in (plan_query_targets(target).get("explicit_case_ids") or [])
        if x not in (None, "")
    ]
    read_set = {str(x) for x in detail_reads_now}
    explicit_ok = (not explicit_detail_ids) or all(
        str(x) in read_set for x in explicit_detail_ids
    )
    detail_ok = (
        bool(detail_reads_now)
        and bool(detail_ops_now)
        and len(detail_reads_now) >= required_details
        and len(detail_ops_now) >= min(required_details, len(detail_reads_now))
        and explicit_ok
        and not (target.get("detail_read_failed") and not detail_reads_now)
        and detail_fields_now.get("complete", True) is not False
        and not target.get("no_matching_objects")
    )
    modules_op = str(d.get("modules_operation_id") or "").strip()
    if not modules_op:
        qm_ev = (
            (ckpt.get("query_modules") or {}).get("evidence")
            if isinstance(ckpt.get("query_modules"), dict)
            else {}
        )
        if isinstance(qm_ev, dict):
            modules_op = str(
                qm_ev.get("modules_operation_id") or qm_ev.get("operation_id") or ""
            ).strip()
    raw_module_total = int(
        d.get("module_list_total")
        or d.get("module_list_count")
        or len(module_ids_now)
        or 0
    )
    # 无 modules_operation_id 的模块数不得进入终报口径
    module_count_reportable = raw_module_total if modules_op else 0
    # 期望检查点：只读业务三步（KB/准备不算）；旧计划兼容 query_cases
    expected_ids = business_checkpoint_ids_from_facts(target)
    if not expected_ids:
        # 非只读：沿用计划节点（排除清理/断言）
        plan = target.get("task_plan") if isinstance(target.get("task_plan"), dict) else {}
        for n in plan.get("nodes") or []:
            if not isinstance(n, dict):
                continue
            nid = str(n.get("node_id") or "").strip()
            if nid and is_business_checkpoint_stage(nid):
                expected_ids.append(nid)
        if not expected_ids:
            expected_ids = [
                str(k)
                for k in ckpt.keys()
                if k and is_business_checkpoint_stage(str(k))
            ]
    # 通过数只计期望业务检查点，禁止因 kb_rules 等内部项虚增
    def _checkpoint_passed(sid: str, entry: Any) -> bool:
        if not isinstance(entry, dict):
            return False
        if entry.get("status") == "passed":
            return True
        if sid == "run_or_browser":
            try:
                from orchestrator_integration.execution_evidence import (
                    preview_screenshot_progress,
                )

                return preview_screenshot_progress(entry)
            except Exception:
                return False
        return False

    passed_n = sum(
        1
        for sid in expected_ids
        if _checkpoint_passed(sid, ckpt.get(sid))
    )
    blocked_n = sum(
        1
        for sid in expected_ids
        if isinstance(ckpt.get(sid), dict) and ckpt[sid].get("status") == "blocked"
    )
    failed_n = sum(
        1
        for sid in expected_ids
        if isinstance(ckpt.get(sid), dict) and ckpt[sid].get("status") == "failed"
    )
    missing_ev = []
    for sid in expected_ids:
        entry = ckpt.get(sid) if isinstance(ckpt.get(sid), dict) else None
        if not entry or not _checkpoint_passed(sid, entry):
            missing_ev.append(sid)
            continue
        raw_ev = entry.get("evidence")
        ev = raw_ev if isinstance(raw_ev, dict) else {}
        shot_ok = isinstance(raw_ev, list) and any(
            isinstance(item, dict) and item.get("exists") for item in raw_ev
        )
        if sid == "run_or_browser" and (
            shot_ok or entry.get("progress") == "preview_screenshot"
        ):
            continue
        if not (
            ev.get("operation_id")
            or ev.get("object_id")
            or ev.get("list_operation_id")
            or ev.get("modules_operation_id")
            or ev.get("detail_operation_ids")
            or (ev.get("summary") and (ev.get("operation_id") or ev.get("ids")))
            or ev.get("ids")
            or shot_ok
        ):
            missing_ev.append(sid)
    # 分步硬要求：模块须 op；列表须成功+op；详情须 reads+ops+字段
    # 截断回显 → 对应检查点不得计入通过（待补证）
    module_total_known = int(
        d.get("module_list_total") or d.get("module_count") or 0
    ) > 0
    module_goal = (
        target.get("task_goal") if isinstance(target.get("task_goal"), dict) else {}
    )
    module_need = (module_goal.get("counts") or {}).get("modules")
    module_deliver_all = bool(module_goal) and module_need in (None, "", "all")
    if "query_modules" in expected_ids and (
        not modules_op
        or (
            d.get("modules_echo_truncated")
            and (module_deliver_all or not module_total_known)
        )
    ):
        if "query_modules" not in missing_ev:
            missing_ev.append("query_modules")
    if "query_case_list" in expected_ids and (
        not list_ok
        or (not generic_list and d.get("list_echo_truncated"))
        or d.get("list_query_failed")
    ):
        if "query_case_list" not in missing_ev:
            missing_ev.append("query_case_list")
    if "query_case_detail" in expected_ids and not detail_ok:
        if "query_case_detail" not in missing_ev:
            missing_ev.append("query_case_detail")
    if "query_execution_history" in expected_ids and d.get("history_echo_truncated"):
        if "query_execution_history" not in missing_ev:
            missing_ev.append("query_execution_history")
    # 旧合并节点 query_cases：只读要列表+详情；执行计划查到用例或可转浏览器即可
    if "query_cases" in expected_ids:
        if plan_is_execute_query(target):
            if not execute_query_cases_ready(target) and "query_cases" not in missing_ev:
                missing_ev.append("query_cases")
        elif not list_ok or not detail_ok:
            if "query_cases" not in missing_ev:
                missing_ev.append("query_cases")
    # kb_rules 若仍在期望中（旧计划）则要求内容满足
    if "kb_rules" in expected_ids and kb.get("satisfies_checkpoint") is not True:
        if "kb_rules" not in missing_ev:
            missing_ev.append("kb_rules")
    # 有阻塞/失败/缺证据/列表失败时禁止全通过；通过数=期望−缺证据口径
    evidence_all_passed = (
        bool(expected_ids)
        and not missing_ev
        and not blocked_n
        and not failed_n
        and not target.get("data_conflict")
        and not d.get("list_query_failed")
        and passed_n >= len(expected_ids)
    )
    # 与 missing_evidence 同源：缺证据阶段不得计入 passed
    reportable_passed = (
        max(0, len(expected_ids) - len(missing_ev))
        if missing_ev
        else passed_n
    )
    if missing_ev:
        reportable_passed = min(reportable_passed, passed_n)
        # 若 entry 标 passed 但仍缺证据引用，按缺证据扣减
        reportable_passed = max(0, len(expected_ids) - len(set(missing_ev)))
    target["structured_results"] = {
        # 展示口径：有成功列表正文即可；闸门仍看 list_query_ok（含 op）
        "case_count": list_case_count if list_observed else 0,
        "executed_case_count": int(
            d.get("executed_case_count")
            or len(d.get("executed_case_ids") or [])
            or 0
        ),
        "executed_case_ids": list(d.get("executed_case_ids") or [])[:500],
        "case_count_parsed": int(d.get("list_case_count_parsed") or 0)
        if list_observed
        else 0,
        "case_count_platform": int(d.get("list_case_count_platform") or 0)
        if list_observed and d.get("list_case_count_platform") is not None
        else None,
        "case_count_source": (
            d.get("list_case_count_source") or ""
        )
        if list_observed
        else "",
        "list_echo_truncated": bool(d.get("list_echo_truncated"))
        if list_observed
        else False,
        "modules_echo_truncated": bool(d.get("modules_echo_truncated")),
        "history_echo_truncated": bool(d.get("history_echo_truncated")),
        "history_record_ids": list(d.get("history_record_ids") or [])[:500],
        "history_returned_count": d.get("history_returned_count"),
        "history_total": d.get("history_total"),
        "case_ids": case_ids_now[:500] if list_observed else [],
        "first_case_id": first_case if list_observed else None,
        "module_ids": module_ids_now[:500] if modules_op else [],
        "module_count": module_count_reportable,
        "module_list_total": module_count_reportable,
        "module_list_sampled": (
            int(d.get("module_list_sampled") or len(module_list_ids) or 0)
            if modules_op
            else 0
        ),
        "module_list_ids": module_list_ids[:500] if modules_op else [],
        "detail_reads": detail_reads_now[:500],
        "detail_read_count": len(detail_reads_now) if detail_ops_now else 0,
        "required_detail_count": int(required_details),
        "detail_fields": detail_fields_now,
        "detail_fields_ok": bool(detail_fields_now.get("complete", True)),
        "detail_objects": list(detail_agg.get("objects") or [])[:500],
        "detail_batch_size": int(d.get("detail_batch_size") or DEFAULT_DETAIL_BATCH_SIZE),
        "detail_cursor": int(d.get("detail_cursor") or 0),
        "detail_next_ids": list(d.get("detail_next_ids") or [])[:10],
        "list_empty_confirmed": bool(list_empty_confirmed),
        "no_matching_objects": bool(target.get("no_matching_objects")),
        "detail_failed": bool(target.get("detail_read_failed") or detail_fails),
        "detail_read_failures": detail_fails[-5:],
        "list_query_ok": list_ok,
        "list_query_failed": bool(d.get("list_query_failed")),
        "list_operation_id": d.get("list_operation_id") or "",
        "detail_operation_ids": detail_ops_now[:500],
        "modules_operation_id": modules_op,
        "kb_grade": kb.get("grade") or "",
        "kb_satisfies_checkpoint": bool(kb.get("satisfies_checkpoint")),
        "coverage_claim": d.get("coverage_claim") or "",
        "empty_queries": d.get("empty_queries") or {},
        "screenshot_confirmed": len(shots_ok),
        "screenshot_ref_count": len(shots_now),
        "screenshot_unconfirmed_refs": max(0, len(shots_now) - len(shots_ok)),
        "query_context": dict(target.get("query_context") or {}),
        "scope_includes_descendants": bool(
            d.get("scope_includes_descendants")
            or (target.get("query_context") or {}).get(
                "scope_includes_descendants"
            )
        ),
        "data_conflict": bool(target.get("data_conflict")),
        "checkpoint_passed": reportable_passed if missing_ev else passed_n,
        "checkpoint_blocked": blocked_n,
        "checkpoint_failed": failed_n,
        "checkpoint_total": len(expected_ids) or max(len(ckpt), 0),
        "checkpoint_expected": expected_ids[:20],
        "checkpoint_missing_evidence": missing_ev[:20],
        "checkpoint_all_passed": evidence_all_passed,
        "op_kind_last": op_kind or "",
        "updated_at": _utcnow_iso(),
    }
    return target


def assess_detail_required_fields(text: str) -> Dict[str, Any]:
    """详情是否含步骤与预期结果等交付要求字段。

    仅字段键名列表（无正文）不算完整；要求键后有非空值/数组/对象内容。
    """
    blob = text or ""

    def _has_nonempty_field(patterns: Sequence[str]) -> bool:
        for pat in patterns:
            m = re.search(pat, blob)
            if not m:
                continue
            # 捕获组取正文；无组则看匹配后邻近非空
            body = ""
            if m.lastindex:
                body = str(m.group(m.lastindex) or "")
            else:
                tail = blob[m.end() : m.end() + 120]
                body = tail
            body = body.strip().strip(",").strip()
            if body in {"", "null", "None", "[]", "{}", '""', "''"}:
                continue
            if body.startswith("[") and body.endswith("]") and len(body) <= 2:
                continue
            return True
        return False

    has_steps = _has_nonempty_field(
        [
            r'(?is)"(?:steps|step_list|case_steps|test_steps)"\s*:\s*(\[[^\]]*\]|\{[^\}]*\}|"[^"]+"|[^,\{\}\[\]]+)',
            r"(?i)操作步骤\s*[：:]\s*(.+)",
            r"(?i)步骤\s*[：:]\s*([1-9].{0,80})",
            r"(?i)step\s*\d+\s*[：:.\)]\s*(\S.+)",
        ]
    )
    has_expected = _has_nonempty_field(
        [
            r'(?is)"(?:expected(?:_result|_results)?|expect)"\s*:\s*(\[[^\]]*\]|\{[^\}]*\}|"[^"]+"|[^,\{\}\[\]]+)',
            r"(?i)预期结果\s*[：:]\s*(.+)",
            r"(?i)期望结果\s*[：:]\s*(.+)",
            r"(?i)expected\s*result\s*[：:=]\s*(.+)",
        ]
    )
    return {
        "has_steps": has_steps,
        "has_expected": has_expected,
        "complete": bool(has_steps and has_expected),
        "missing": [
            x
            for x, ok in (("steps", has_steps), ("expected_result", has_expected))
            if not ok
        ],
    }


def _detail_records_map(disc: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    raw = (disc or {}).get("detail_records")
    if isinstance(raw, dict):
        return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
    out: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("case_id") is not None:
                out[str(item.get("case_id"))] = dict(item)
    return out


def aggregate_detail_object_results(
    facts: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """按对象汇总详情：每条保留归属、字段、校验结果和操作 ID。"""
    facts = dict(facts or {})
    disc = facts.get("discovery_evidence") if isinstance(facts.get("discovery_evidence"), dict) else {}
    records = _detail_records_map(disc)
    # 兼容旧账：仅有末条 detail_fields 时补进对象表
    legacy = disc.get("detail_fields") if isinstance(disc.get("detail_fields"), dict) else {}
    reads_now = list(disc.get("detail_reads") or [])
    ops_now = list(disc.get("detail_operation_ids") or [])
    if legacy.get("case_id") is not None and str(legacy.get("case_id")) not in records:
        records[str(legacy.get("case_id"))] = {
            "case_id": legacy.get("case_id"),
            "operation_id": legacy.get("operation_id") or "",
            "has_steps": legacy.get("has_steps"),
            "has_expected": legacy.get("has_expected"),
            "complete": legacy.get("complete"),
            "missing": list(legacy.get("missing") or []),
            "affiliation": dict(disc.get("detail_affiliation") or {}),
        }
    elif not records and reads_now and legacy:
        # 旧夹具只有末条字段、没有对象表：按已读 case 回填，避免误伤已通过台账
        for idx, cid in enumerate(reads_now):
            records[str(cid)] = {
                "case_id": cid,
                "operation_id": (
                    ops_now[idx] if idx < len(ops_now) else (ops_now[-1] if ops_now else "")
                ),
                "has_steps": legacy.get("has_steps"),
                "has_expected": legacy.get("has_expected"),
                "complete": legacy.get("complete"),
                "missing": list(legacy.get("missing") or []),
                "affiliation": dict(disc.get("detail_affiliation") or {}),
            }
    targets = plan_query_targets(facts)
    required_n = int(targets.get("required_detail_count") or 1)
    listed = [
        x
        for x in (disc.get("list_case_ids") or [])
        if str(x) != "browser_fallback"
    ]
    explicit_ids = [
        str(x) for x in (targets.get("explicit_case_ids") or []) if x not in (None, "")
    ]
    if explicit_ids:
        required_ids = explicit_ids
    else:
        required_ids = [
            str(x)
            for x in (listed[:required_n] if listed else list(records.keys())[:required_n])
        ]
    if not required_ids:
        required_ids = [str(x) for x in (disc.get("detail_reads") or [])][:required_n]
    objects = []
    missing_ids = []
    incomplete_ids = []
    for cid in required_ids:
        rec = dict(records.get(str(cid)) or {})
        if not rec:
            missing_ids.append(cid)
            objects.append(
                {
                    "case_id": cid,
                    "complete": False,
                    "missing": ["record"],
                    "operation_id": "",
                }
            )
            continue
        objects.append(rec)
        if rec.get("complete") is not True:
            incomplete_ids.append(cid)
    complete_n = sum(1 for rec in objects if rec.get("complete") is True)
    all_complete = bool(required_ids) and not missing_ids and not incomplete_ids
    last = objects[-1] if objects else dict(legacy)
    return {
        "required_ids": required_ids,
        "objects": objects,
        "complete_count": complete_n,
        "required_detail_count": required_n,
        "complete": all_complete,
        "missing_ids": missing_ids,
        "incomplete_ids": incomplete_ids,
        "has_steps": all(bool(rec.get("has_steps")) for rec in objects) if objects else bool(legacy.get("has_steps")),
        "has_expected": all(bool(rec.get("has_expected")) for rec in objects) if objects else bool(legacy.get("has_expected")),
        "missing": list(
            dict.fromkeys(
                x
                for rec in objects
                for x in (rec.get("missing") or [])
            )
        )
        or list(legacy.get("missing") or []),
        "case_id": last.get("case_id") if isinstance(last, dict) else legacy.get("case_id"),
        "operation_id": last.get("operation_id") if isinstance(last, dict) else legacy.get("operation_id"),
        "records": records,
    }


def refresh_detail_cursor(facts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out = dict(facts or {})
    disc = dict(out.get("discovery_evidence") or {})
    batch = next_detail_batch({**out, "discovery_evidence": disc})
    disc["detail_batch_size"] = batch.get("batch_size")
    disc["detail_cursor"] = len(disc.get("detail_reads") or [])
    disc["detail_next_ids"] = list(batch.get("next_ids") or [])
    disc["detail_unread_ids"] = list(batch.get("unread_ids") or [])
    out["discovery_evidence"] = disc
    return out


# 只读业务验收检查点（知识库/读说明不算业务项）
READONLY_BUSINESS_STAGES = (
    "query_modules",
    "query_case_list",
    "query_case_detail",
    "query_execution_history",
)
NON_BUSINESS_CHECKPOINT_STAGES = frozenset(
    {
        "kb_rules",
        "summarize",
        "single",
        "assert_and_deliver",
        "cleanup_data",
        "tool_prep",
        "fetch_conditions",
        "verify_ui_coverage",
        "verify_readonly",
        "verify_deliver",
        "deliver",
        "check_executable",
        "execute",
    }
)


def plan_is_execute_query(facts: Optional[Dict[str, Any]] = None) -> bool:
    """执行计划含 run_or_browser 等节点；只读授权仍按只读处理。"""
    facts = dict(facts or {})
    auth = facts.get("authorization_scope") or facts.get("auth_scope") or {}
    if not isinstance(auth, dict):
        auth = {}
    if (
        facts.get("readonly_verify")
        or auth.get("readonly_verify")
        or auth.get("forbid_case_execution")
        or "execute_testcase" in (auth.get("deny_actions") or [])
    ):
        return False
    plan = facts.get("task_plan") if isinstance(facts.get("task_plan"), dict) else {}
    nids = {
        str(n.get("node_id") or "")
        for n in (plan.get("nodes") or [])
        if isinstance(n, dict)
    }
    return bool(
        nids
        & {
            "run_or_browser",
            "prepare_data",
            "api_prepare_or_run",
            "execute",
            "execute_testcase",
        }
    )


def execute_query_cases_ready(facts: Optional[Dict[str, Any]] = None) -> bool:
    """执行计划的 query_cases：已绑定功能用例，或已确认无 UI 用例可转浏览器。"""
    facts = dict(facts or {})
    if not plan_is_execute_query(facts):
        return False
    disc = (
        facts.get("discovery_evidence")
        if isinstance(facts.get("discovery_evidence"), dict)
        else {}
    )
    struct = (
        facts.get("structured_results")
        if isinstance(facts.get("structured_results"), dict)
        else {}
    )
    list_failed = bool(disc.get("list_query_failed") or struct.get("list_query_failed"))
    ids = [
        x
        for x in (
            list(disc.get("list_case_ids") or [])
            or list(struct.get("case_ids") or [])
            or list(disc.get("case_ids") or [])
        )
        if x not in (None, "", "browser_fallback")
    ]
    list_ok = bool(
        not list_failed
        and ids
        and (
            disc.get("list_query_ok")
            or struct.get("list_query_ok")
            or disc.get("list_operation_id")
            or struct.get("list_operation_id")
        )
    )
    if list_ok:
        return True
    outcome = str(facts.get("query_outcome") or "")
    if outcome in {"browser_fallback", "temp_browser_script", "ad_hoc_browser"}:
        return True
    if disc.get("ui_cases_empty") and disc.get("query_attempted"):
        return True
    return False


def is_business_checkpoint_stage(stage_id: str = "") -> bool:
    sid = str(stage_id or "").strip()
    if not sid or sid in NON_BUSINESS_CHECKPOINT_STAGES:
        return False
    return True


def reconcile_platform_write_progress(facts: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """平台写入剧本：以落库成功为业务检查点，禁止列表截断把已写入任务卡成 0/1。

    用户可见矛盾是「文案说 9/9 成功，任务卡却 acceptance_failed」。根因是
    get_testcases 截断把 query_case_list 留在 pending，而 add_testcase 成功未入账业务进度。
    """
    out = dict(facts or {})
    ops = [x for x in (out.get("platform_write_ops") or []) if isinstance(x, dict)]
    if not ops:
        return out
    auth = dict(out.get("auth_scope") or out.get("authorization_scope") or {})
    readonly = bool(
        out.get("readonly_verify")
        or auth.get("readonly_verify")
        or auth.get("forbid_case_execution")
    )
    if readonly:
        return out
    pb = str(
        out.get("playbook_id")
        or auth.get("playbook_id")
        or (
            (out.get("task_plan") or {}).get("playbook_id")
            if isinstance(out.get("task_plan"), dict)
            else ""
        )
        or ""
    ).strip()
    # 有落库台账即按写入验收；收敛为单检查点，避免列表截断否决落库成功
    ckpt = dict(out.get("checkpoint_evidence") or {})
    last = ops[-1]
    op_ids = []
    for i, x in enumerate(ops[-20:]):
        oid = str(x.get("operation_id") or "").strip()
        if not oid:
            # 无 op 时仍保留可核对引用（保存成功摘要 / 序号），避免缺证据假阴性
            oid = str(x.get("summary") or f"platform-write-{len(ops) - 20 + i + 1}")[:64]
        op_ids.append(oid[:64])
    last_oid = str(last.get("operation_id") or "").strip() or (
        op_ids[-1] if op_ids else f"platform-write-n{len(ops)}"
    )
    ckpt["platform_write"] = {
        "status": "passed",
        "evidence": {
            "write_count": len(ops),
            "operation_id": last_oid[:64],
            "ids": op_ids,
            "summary": f"platform_write_ops={len(ops)}",
        },
    }
    out["checkpoint_evidence"] = ckpt
    out["platform_write_complete"] = True
    out["single_step_checkpoint"] = "platform_write"
    out["playbook_id"] = pb or "platform_write"
    try:
        out = sync_structured_results(out)
    except Exception:
        pass
    struct = dict(out.get("structured_results") or {})
    # 强制 1/1：写入剧本的业务验收口径就是落库台账
    struct["checkpoint_total"] = 1
    struct["checkpoint_passed"] = 1
    struct["checkpoint_blocked"] = 0
    struct["checkpoint_failed"] = 0
    struct["checkpoint_all_passed"] = True
    struct["checkpoint_expected"] = ["platform_write"]
    struct["checkpoint_missing_evidence"] = []
    out["structured_results"] = struct
    return out


DEFAULT_DETAIL_BATCH_SIZE = 3


def plan_query_targets(facts: Optional[Dict[str, Any]] = None, goal: str = "") -> Dict[str, Any]:
    """详情上限与数量解析共用同一份已落盘计划目标。"""
    facts = dict(facts or {})
    plan = facts.get("task_plan") if isinstance(facts.get("task_plan"), dict) else {}
    text = (goal or _goal_text_from_facts(facts) or "").strip()
    from orchestrator_integration.task_goal import resolve_task_goal

    parsed = resolve_task_goal(text, facts=facts, plan=plan)
    if not text:
        text = str(parsed.raw or "").strip()
    list_count = parsed.list_count
    detail_count = parsed.detail_count
    scope = str(parsed.readonly_scope or "")
    module_id = parsed.module_id
    required_details = 1
    explicit_ids = []
    filters = parsed.filters if isinstance(parsed.filters, dict) else {}
    for raw_id in filters.get("case_ids") or []:
        try:
            explicit_ids.append(int(raw_id))
        except (TypeError, ValueError):
            continue
    if explicit_ids:
        required_details = max(1, len(explicit_ids))
    elif detail_count is not None:
        try:
            required_details = max(1, int(detail_count))
        except (TypeError, ValueError):
            required_details = 1
    elif re.search(r"全部详情|所有详情|每条.{0,6}详情|全部用例详情", text):
        disc = (
            facts.get("discovery_evidence")
            if isinstance(facts.get("discovery_evidence"), dict)
            else {}
        )
        listed_n = len(
            [
                x
                for x in (disc.get("list_case_ids") or [])
                if str(x) != "browser_fallback"
            ]
        )
        if listed_n:
            required_details = listed_n
        elif list_count is not None:
            required_details = max(1, int(list_count))
        else:
            required_details = 1
    elif list_count is not None:
        required_details = 1
    actions = {getattr(a, "action", "") for a in (parsed.actions or [])}
    if scope == "detail" or (
        "read_detail" in actions
        and scope not in {"list", "modules", "modules_list", "modules_detail", "list_detail", "three_step"}
    ):
        purpose = "detail"
    elif scope in {"list", "modules", "modules_list"} or (
        list_count is not None and detail_count is None and "read_detail" not in actions
    ):
        purpose = "quantity"
    elif scope in {"list_detail", "modules_detail", "three_step"}:
        purpose = "detail" if detail_count is not None or "read_detail" in actions else "quantity"
    else:
        purpose = "query"
    return {
        "goal": parsed.raw or text,
        "list_count": list_count,
        "detail_count": required_details,
        "required_detail_count": required_details,
        "explicit_case_ids": explicit_ids,
        "count_all": bool(
            parsed.execute_all
            or filters.get("deliver_all")
            or (parsed.counts or {}).get("list") == "all"
            or (
                list_count is None
                and str(parsed.path or "") == "readonly"
                and scope in {"list", "modules_list", "list_detail", "three_step"}
            )
        ),
        "level": (filters.get("level") or ""),
        "ordering": (filters.get("ordering") or ""),
        "deliver_all": bool(
            parsed.execute_all
            or (parsed.counts or {}).get("list") == "all"
            or filters.get("deliver_all")
        ),
        "batch_size": DEFAULT_DETAIL_BATCH_SIZE,
        "readonly_scope": scope or "none",
        "module_id": module_id,
        "project_id": parsed.project_id,
        "purpose": purpose,
        "task_goal": parsed.to_dict(),
    }


def required_detail_count_from_goal(goal: str = "") -> int:
    """从同一份已解析目标读取需核验的详情条数；默认 1。

    列表数量与详情数量分开记录：「列前 20 条，读前 3 条详情」只要 3 条详情。
    数量与详情上限都走 plan_query_targets。
    """
    return int(plan_query_targets(goal=goal).get("required_detail_count") or 1)


def required_detail_count_from_facts(facts: Optional[Dict[str, Any]] = None) -> int:
    return int(plan_query_targets(facts).get("required_detail_count") or 1)


def business_checkpoint_ids_from_facts(facts: Optional[Dict[str, Any]]) -> List[str]:
    """从任务计划提取业务检查点 id（排除 KB/清理/断言等内部节点）。"""
    facts = dict(facts or {})
    contract = facts.get("scope_contract")
    if not isinstance(contract, dict):
        plan_blob = facts.get("task_plan") if isinstance(facts.get("task_plan"), dict) else {}
        contract = plan_blob.get("scope_contract") if isinstance(plan_blob.get("scope_contract"), dict) else {}
    required = [
        str(item).strip()
        for item in (contract.get("required_checkpoints") or [])
        if str(item).strip() and is_business_checkpoint_stage(str(item).strip())
    ]
    if required:
        return required
    # 单步只读已按实际调用收敛时，以收敛结果为准
    pinned = facts.get("single_step_checkpoint")
    if isinstance(pinned, str) and pinned.strip() and is_business_checkpoint_stage(
        pinned.strip()
    ):
        return [pinned.strip()]
    plan = facts.get("task_plan") if isinstance(facts.get("task_plan"), dict) else {}
    out: List[str] = []
    for n in plan.get("nodes") or []:
        if not isinstance(n, dict):
            continue
        nid = str(n.get("node_id") or "").strip()
        if nid and is_business_checkpoint_stage(nid):
            out.append(nid)
    if not out:
        # 兼容：按已出现的检查点键推断，禁止只读标记就默认升格三步
        keys = [
            str(k)
            for k in ((facts.get("checkpoint_evidence") or {}).keys())
            if k and is_business_checkpoint_stage(str(k))
        ]
        auth = dict(facts.get("authorization_scope") or facts.get("auth_scope") or {})
        readonly = bool(
            facts.get("readonly_verify")
            or auth.get("readonly_verify")
            or auth.get("forbid_case_execution")
        )
        stage_ids = []
        for s in facts.get("stage_plan") or []:
            if isinstance(s, dict):
                sid = str(s.get("stage_id") or s.get("node_id") or "").strip()
                if sid and is_business_checkpoint_stage(sid):
                    stage_ids.append(sid)
        if keys:
            # 已有证据键：原样作为期望（单步只保留单步）
            preferred = [
                "query_modules",
                "query_case_list",
                "query_case_detail",
                "query_execution_history",
                "query_cases",
            ]
            out = [k for k in preferred if k in keys] or keys
        elif stage_ids:
            out = stage_ids
        elif readonly:
            # 只读但无计划/无证据：不预置三步，留给调用方按实际操作补
            out = []
    return out


def _goal_text_from_facts(facts: Dict[str, Any]) -> str:
    plan = facts.get("task_plan") if isinstance(facts.get("task_plan"), dict) else {}
    return str(
        facts.get("goal")
        or facts.get("raw_goal")
        or plan.get("goal")
        or (facts.get("task_scope") or {}).get("raw_goal")
        or ""
    )


def resolve_single_step_checkpoint(facts: Optional[Dict[str, Any]]) -> str:
    """单步只读应使用的唯一检查点；多步验收返回空串。"""
    facts = dict(facts or {})
    pinned = str(facts.get("single_step_checkpoint") or "").strip()
    scope = "none"
    try:
        from orchestrator_integration.task_orchestrator.plan import (
            classify_readonly_query_scope,
        )

        scope = classify_readonly_query_scope(facts=facts) or "none"
    except Exception:
        scope = "none"
    # 已按单步目标钉住，且目标仍是单步：保持
    if (
        pinned
        and is_business_checkpoint_stage(pinned)
        and scope in {"modules", "list", "detail", "history", "none"}
    ):
        if scope == "none" or {
            "modules": "query_modules",
            "list": "query_case_list",
            "detail": "query_case_detail",
            "history": "query_execution_history",
        }.get(scope) == pinned:
            return pinned
    plan = facts.get("task_plan") if isinstance(facts.get("task_plan"), dict) else {}
    biz = [
        str(n.get("node_id") or "").strip()
        for n in (plan.get("nodes") or [])
        if isinstance(n, dict)
        and is_business_checkpoint_stage(str(n.get("node_id") or ""))
    ]
    if scope in {"three_step", "list_detail", "modules_list", "modules_detail"}:
        return ""
    # 单步目标：即使错误计划带了 query_cases 等多余节点也强制收敛
    if scope == "modules":
        return "query_modules"
    if scope == "list":
        return "query_case_list"
    if scope == "history":
        return "query_execution_history"
    if scope == "detail":
        return "query_case_detail"
    # 无单步话术：尊重已有多步计划，避免三步中途被收成一步
    if len(biz) >= 2:
        return ""
    if len(biz) == 1:
        return biz[0]
    disc = dict(facts.get("discovery_evidence") or {})
    kinds = []
    if disc.get("modules_operation_id"):
        kinds.append("query_modules")
    if disc.get("list_operation_id"):
        kinds.append("query_case_list")
    if disc.get("detail_operation_ids"):
        kinds.append("query_case_detail")
    if len(kinds) == 1:
        return kinds[0]
    return ""


def align_single_step_readonly_ledger(
    facts: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """单步只读：按实际调用收敛唯一检查点，去掉无关 query_cases 等，对齐卡片口径。

    成功入账后同时更新：检查点状态、证据数、structured_results（任务卡摘要同源）。
    """
    out = dict(facts or {})
    target = resolve_single_step_checkpoint(out)
    if not target:
        return out
    out["single_step_checkpoint"] = target
    out["readonly_query_scope"] = {
        "query_modules": "modules",
        "query_case_list": "list",
        "query_case_detail": "detail",
        "query_execution_history": "history",
    }.get(target, "single")

    # 计划节点收敛为唯一业务检查点
    plan = dict(out.get("task_plan") or {})
    nodes = list(plan.get("nodes") or [])
    kept: List[Dict[str, Any]] = []
    saw_target = False
    for n in nodes:
        if not isinstance(n, dict):
            continue
        nid = str(n.get("node_id") or "").strip()
        if not nid:
            continue
        if is_business_checkpoint_stage(nid):
            if nid == target and not saw_target:
                kept.append({**n, "node_id": target, "status": n.get("status") or "pending"})
                saw_target = True
            # 丢弃其它业务检查点（含无关 query_cases）
            continue
        kept.append(n)
    if not saw_target:
        kept.insert(
            0,
            {
                "node_id": target,
                "goal": f"单步只读：{target}",
                "status": "pending",
                "depends_on": [],
            },
        )
    plan["nodes"] = kept
    plan["current_node"] = target
    plan["estimated_nodes"] = len(kept)
    out["task_plan"] = plan

    # 证据账本：只保留目标检查点（业务类）
    ckpt = dict(out.get("checkpoint_evidence") or {})
    pruned = {
        k: v
        for k, v in ckpt.items()
        if not is_business_checkpoint_stage(str(k)) or str(k) == target
    }
    out["checkpoint_evidence"] = pruned

    disc = dict(out.get("discovery_evidence") or {})
    # 若目标已有成功 op，确保检查点为 passed 并带上数量证据
    if target == "query_modules" and disc.get("modules_operation_id") and not disc.get(
        "modules_echo_truncated"
    ):
        total = int(
            disc.get("module_list_total")
            or disc.get("module_list_count")
            or len(disc.get("module_list_ids") or [])
            or 0
        )
        out = update_checkpoint_evidence(
            out,
            stage_id="query_modules",
            status="passed",
            evidence={
                "op_kind": "list_modules",
                "operation_id": disc.get("modules_operation_id"),
                "modules_operation_id": disc.get("modules_operation_id"),
                "module_count": total,
                "module_list_total": total,
                "module_ids": list(disc.get("module_list_ids") or [])[:500],
                "summary": f"模块列表成功，共 {total} 个",
            },
            reason="single_step_modules_aligned",
        )
    elif target == "query_case_list" and disc.get("list_operation_id") and disc.get(
        "list_query_ok"
    ) and not disc.get("list_echo_truncated"):
        parsed = int(
            disc.get("list_case_count_parsed")
            or len(disc.get("list_case_ids") or [])
            or 0
        )
        out = update_checkpoint_evidence(
            out,
            stage_id="query_case_list",
            status="passed",
            evidence={
                "op_kind": "list_cases",
                "operation_id": disc.get("list_operation_id"),
                "list_operation_id": disc.get("list_operation_id"),
                "case_count": parsed,
                "ids": list(disc.get("list_case_ids") or [])[:500],
                "first_case_id": disc.get("first_case_id"),
                "summary": f"用例列表成功，回显解析 {parsed} 条",
            },
            reason="single_step_list_aligned",
        )
    elif target == "query_case_detail" and disc.get("detail_operation_ids") and (
        aggregate_detail_object_results(out).get("complete")
        or (disc.get("detail_fields") or {}).get("complete")
    ):
        dop = list(disc.get("detail_operation_ids") or [])
        out = update_checkpoint_evidence(
            out,
            stage_id="query_case_detail",
            status="passed",
            evidence={
                "op_kind": "detail_case",
                "operation_id": dop[-1] if dop else "",
                "detail_operation_ids": dop[:10],
                "detail_fields": disc.get("detail_fields") or {},
                "summary": f"已核详情（op={dop[-1] if dop else '-'}）",
            },
            reason="single_step_detail_aligned",
        )
    return out


def canonical_checkpoint_stage(
    *,
    command: str = "",
    skill_name: str = "",
    stage_id: str = "",
    op_kind: str = "",
) -> str:
    """证据写入用规范检查点 id，避免当前对话阶段把模块证据写到 kb_rules。"""
    cmd = command or ""
    kind = op_kind or classify_readonly_operation(command, skill_name)
    if kind == "knowledge_search" or "knowledge_search" in (skill_name or "").lower():
        return "kb_rules"
    if kind == "list_modules" or re.search(
        r"(?i)get_modules\b|get_module_tree|list_modules", cmd
    ):
        return "query_modules"
    if kind == "list_cases" or (
        re.search(r"(?i)get_testcases|list_testcases", cmd)
        and not re.search(
            r"(?i)get_testcase_detail|get_case_detail|(?:--action\s+)?get_testcase(?:\s|$)",
            cmd,
        )
    ):
        return "query_case_list"
    if kind == "list_object":
        return "query_case_list"
    if kind == "detail_case" or (
        re.search(
            r"(?i)get_testcase_detail|get_case_detail|"
            r"(?:--action\s+)?get_testcase(?:\s|$)",
            cmd,
        )
        and not re.search(r"(?i)get_testcases|list_testcases", cmd)
    ):
        return "query_case_detail"
    if re.search(r"(?i)get_execution_records|get_batch_records", cmd):
        return "query_execution_history"
    sid = str(stage_id or "").strip()
    if sid in {
        "kb_rules",
        "query_modules",
        "query_case_list",
        "query_case_detail",
        "query_execution_history",
        "query_cases",
        "verify_ui_coverage",
    }:
        return sid
    return sid or "query_case_list"


def backfill_discovery_from_agent_steps(task) -> Dict[str, Any]:
    """从已落库 AgentStep 回填检查点证据：结果已返回但未入账时复用，禁止为此反复查询。"""
    out = dict(getattr(task, "facts", None) or {})
    try:
        from orchestrator_integration.models import AgentStep
    except Exception:
        return out
    try:
        steps = list(
            AgentStep.objects.filter(task_id=getattr(task, "pk", None)).order_by(
                "-id"
            )[:40]
        )
    except Exception:
        return out
    changed = False
    for step in reversed(steps):
        st = str(getattr(step, "status", "") or "").lower()
        if st not in {"succeeded", "success", "ok", "passed"}:
            continue
        structured = (
            dict(getattr(step, "structured_result", None) or {})
            if isinstance(getattr(step, "structured_result", None), dict)
            else {}
        )
        tool_input = (
            dict(getattr(step, "tool_input", None) or {})
            if isinstance(getattr(step, "tool_input", None), dict)
            else {}
        )
        cmd = str(tool_input.get("command") or "")
        args_obj = tool_input.get("args")
        if not cmd and isinstance(args_obj, dict):
            cmd = str(args_obj.get("command") or args_obj.get("script") or "")
        if not cmd and isinstance(tool_input.get("commands"), list):
            for c in tool_input.get("commands") or []:
                if isinstance(c, dict) and c.get("command"):
                    cmd = str(c.get("command"))
                    break
        if not cmd and isinstance(args_obj, dict) and isinstance(
            args_obj.get("commands"), list
        ):
            for c in args_obj.get("commands") or []:
                if isinstance(c, dict) and c.get("command"):
                    cmd = str(c.get("command"))
                    break
        if not re.search(
            r"(?i)get_modules|get_testcases|list_testcases|get_testcase_detail|"
            r"get_case_detail|(?:--action\s+)?get_testcase(?:\s|$)",
            cmd or str(getattr(step, "tool_output_summary", "") or ""),
        ):
            # 从 summary 兜底
            cmd = str(getattr(step, "tool_output_summary", "") or "")[:240]
            if not re.search(
                r"(?i)get_modules|get_testcases|get_testcase_detail|case_id|module_id",
                cmd,
            ):
                continue
        text = build_absorb_text_from_tool_result(
            summary=str(getattr(step, "tool_output_summary", "") or ""),
            data=structured.get("data") or structured,
            command=cmd,
        )
        before = json.dumps(
            {
                "list": (out.get("discovery_evidence") or {}).get("list_operation_id"),
                "detail": (out.get("discovery_evidence") or {}).get(
                    "detail_operation_ids"
                ),
                "modules": (out.get("discovery_evidence") or {}).get(
                    "modules_operation_id"
                ),
            },
            ensure_ascii=False,
        )
        out = absorb_discovery_into_facts(
            out,
            text,
            skill_name=str(getattr(step, "tool_name", "") or ""),
            command=cmd,
            stage_id=str(getattr(task, "current_stage", "") or ""),
            tool_succeeded=True,
            operation_id=str(
                getattr(step, "operation_id", "")
                or structured.get("operation_id")
                or ""
            ),
        )
        after = json.dumps(
            {
                "list": (out.get("discovery_evidence") or {}).get("list_operation_id"),
                "detail": (out.get("discovery_evidence") or {}).get(
                    "detail_operation_ids"
                ),
                "modules": (out.get("discovery_evidence") or {}).get(
                    "modules_operation_id"
                ),
            },
            ensure_ascii=False,
        )
        if after != before:
            changed = True
    if changed:
        out["discovery_backfilled_from_steps"] = True
        try:
            type(task).objects.filter(pk=task.pk).update(facts=out)
            task.facts = out
        except Exception:
            pass
    return out


_CLI_PARAM_ERROR_RE = re.compile(
    r"(?i)unrecognized arguments|the following arguments are required|"
    r"invalid choice:|error: argument |"
    r"需要同时提供\s*--project_id|缺少\s*--?project_id|"
    r"usage:\s+\S*loca_stude_tools|exit(?:_code)?[=:\s]+2\b"
)
# 第 1、2 次参数错误只把报错还给模型；第 3 次仍失败才熔断。
_CLI_PARAM_BLOCK_AFTER = 3


def is_recoverable_cli_param_error(blob: str) -> bool:
    """缺参、参数名不对这类 argparse 错误，模型看到报错后可以改命令。"""
    return bool(_CLI_PARAM_ERROR_RE.search(blob or ""))


def absorb_discovery_into_facts(
    facts: Optional[Dict[str, Any]],
    text: str,
    *,
    skill_name: str = "",
    command: str = "",
    stage_id: str = "",
    tool_succeeded: Optional[bool] = None,
    operation_id: str = "",
) -> Dict[str, Any]:
    """把模块/用例/环境 URL/截图等发现结果写入 facts.discovery_evidence。

    工具调用成功本身不推进检查点；这里只做「有效结果入账」，供验收与任务卡引用。
    详情业务失败不得写入 detail_reads，应记 detail_read_failures 并保持检查点未完成。
    """
    out = dict(facts or {})
    blob = text if isinstance(text, str) else str(text or "")
    if not blob.strip():
        return out

    disc = dict(out.get("discovery_evidence") or {})
    changed = False
    cmd_ctx = _extract_cmd_context(command)
    ctx = dict(out.get("query_context") or {})
    op_kind = classify_readonly_operation(command, skill_name)
    # 命令缺失时按载荷识别，避免 get_modules 结果无法入账
    # 但：已有成功列表时，cases 形详情/混合载荷不得再升格为 list_cases
    _prior_list_frozen = bool(
        (out.get("discovery_evidence") or {}).get("list_query_ok")
        and (out.get("discovery_evidence") or {}).get("list_operation_id")
    )
    _cmd_is_detail = is_case_detail_read_command(command or "")
    _cmd_has_primary_list = bool(
        re.search(r"(?i)--action\s+get_testcases\b|list_testcases", command or "")
    )
    if op_kind in {"other", "readonly_other", ""}:
        if re.search(r'(?i)"modules"\s*:\s*\[', blob) and not re.search(
            r'(?i)"(?:cases|testcases)"\s*:\s*\[', blob
        ):
            op_kind = "list_modules"
        elif re.search(r'(?i)"(?:cases|testcases)"\s*:\s*\[', blob):
            # 详情命令 / 已冻结列表 / 混合命令含详情 → 禁止升格列表
            if _cmd_is_detail or _prior_list_frozen or (
                re.search(r"(?i)get_testcase_detail|get_case_detail", command or "")
            ):
                op_kind = "detail_case" if _cmd_is_detail else "readonly_other"
            else:
                op_kind = "list_cases"
    # 规范检查点：模块→query_modules，列表→query_case_list，详情→query_case_detail
    caller_stage = str(stage_id or "").strip()
    stage_id = canonical_checkpoint_stage(
        command=command,
        skill_name=skill_name,
        stage_id=stage_id,
        op_kind=op_kind,
    )
    op_id = str(operation_id or "").strip()
    from orchestrator_integration.list_objects import (
        absorb_object_list,
        command_list_object,
        goal_list_object,
        object_list_complete,
    )

    listed_cmd_object = command_list_object(command or "")
    goal_now = out.get("task_goal") if isinstance(out.get("task_goal"), dict) else {}
    if not goal_now:
        plan_goal = (
            (out.get("task_plan") or {}).get("task_goal")
            if isinstance(out.get("task_plan"), dict)
            else {}
        )
        goal_now = plan_goal if isinstance(plan_goal, dict) else {}
    if listed_cmd_object and goal_list_object(goal_now) == listed_cmd_object:
        out = absorb_object_list(
            out,
            blob,
            command=command or "",
            operation_id=op_id,
            tool_succeeded=tool_succeeded is not False and not (
                tool_succeeded is None and _blob_looks_like_business_failure(blob)
            ),
        )
        disc = dict(out.get("discovery_evidence") or {})
        record = dict(disc.get("object_list") or {})
        complete = object_list_complete(record, goal_now)
        goal_object = goal_list_object(goal_now)
        if (
            record.get("ok")
            and record.get("operation_id")
            and goal_object == listed_cmd_object
        ):
            status = "passed" if complete else "pending"
            out = update_checkpoint_evidence(
                out,
                stage_id="query_case_list",
                status=status,
                evidence={
                    "op_kind": "list_object",
                    "operation_id": record.get("operation_id"),
                    "list_operation_id": record.get("operation_id"),
                    "object": listed_cmd_object,
                    "ids": list(record.get("ids") or [])[:500],
                    "returned_count": record.get("returned"),
                    "total": record.get("total"),
                    "echo_truncated": not complete,
                    "summary": (
                        f"{record.get('label') or listed_cmd_object}列表"
                        f"共 {record.get('total')} 条，已取 {record.get('returned')} 条"
                    ),
                },
                reason="object_list_ok" if complete else "object_list_incomplete",
            )
        out["discovery_evidence"] = disc
        return sync_structured_results(out, op_kind="list_object")
    biz_failed = (
        tool_succeeded is False
        or (tool_succeeded is None and _blob_looks_like_business_failure(blob))
    )
    # 发现类有效载荷：即使上游曾启发式判失败，也按内容入账成功列表
    # 明确业务失败标记优先，避免「无权查询用例列表」被短语误判为成功
    if (
        tool_succeeded is False
        and re.search(r"(?i)get_testcases|list_testcases|get_modules", command or "")
        and not re.search(
            r"(?i)business_rejected|业务拒绝|无权|permission denied|"
            r"status\s*=\s*failed|\"status\"\s*:\s*\"failed\"",
            blob,
        )
    ):
        try:
            from orchestrator_integration.tool_result import (
                looks_like_discovery_success_payload,
            )

            if looks_like_discovery_success_payload(blob, command):
                biz_failed = False
                tool_succeeded = True
        except Exception:
            pass

    # 知识库：命中 ≠ 满足检查点
    if op_kind == "knowledge_search" or "knowledge_search" in (
        skill_name or ""
    ).lower():
        assess = assess_kb_rules_satisfaction(blob)
        prev = dict(out.get("kb_rules_assessment") or {})
        # 多次检索取最高满足度：full > partial > miss
        rank = {"miss": 0, "partial": 1, "full": 2}
        if rank.get(assess.get("grade"), 0) >= rank.get(prev.get("grade"), -1):
            out["kb_rules_assessment"] = assess
            disc["kb_rules_assessment"] = assess
        hits = list(disc.get("kb_hits") or [])
        hits.append(
            {
                "grade": assess.get("grade"),
                "satisfies_checkpoint": assess.get("satisfies_checkpoint"),
                "operation_id": op_id,
                "at": _utcnow_iso(),
                "excerpt": blob[:240],
            }
        )
        disc["kb_hits"] = hits[-10:]
        if op_id:
            disc["kb_operation_id"] = op_id
        # 查前站：把命中文本中的销售站 -web 主机入账，避免候选拼装空转
        try:
            from orchestrator_integration.goal_artifacts import (
                merge_kb_storefront_into_facts,
            )

            merged = merge_kb_storefront_into_facts(out, blob)
            out.update(merged)
            disc = dict(out.get("discovery_evidence") or disc)
        except Exception:
            pass
        out = update_checkpoint_evidence(
            out,
            stage_id=stage_id or "kb_rules",
            status="passed" if assess.get("satisfies_checkpoint") else "pending",
            evidence={
                "op_kind": "knowledge_search",
                "grade": assess.get("grade"),
                "satisfies_checkpoint": assess.get("satisfies_checkpoint"),
                "operation_id": op_id,
                "summary": (
                    "知识库规则满足检查点"
                    if assess.get("satisfies_checkpoint")
                    else f"检索命中但内容未满足检查点（{assess.get('grade')}）"
                ),
            },
            reason=(
                "kb_rules_satisfied"
                if assess.get("satisfies_checkpoint")
                else "kb_rules_partial_or_miss"
            ),
        )
        changed = True

    # 执行类命令：清掉粘滞的详情失败标记，避免 execute_testcase 失败被当成详情读停机
    if _EXECUTE_CASE_ACTION_RE.search(command or ""):
        if out.pop("detail_read_failed", None) is not None:
            changed = True
        fails = list(disc.get("detail_read_failures") or [])
        if fails:
            disc["detail_read_failures"] = [
                f
                for f in fails
                if "execute_testcase" not in str((f or {}).get("command") or "")
            ]
            changed = True
        if tool_succeeded and not biz_failed:
            out = absorb_executed_case_ids(
                out, command=command or "", output=blob, tool_succeeded=True
            )
            disc = dict(out.get("discovery_evidence") or {})
            changed = True

    # 详情读取计数（跨续跑硬限）；失败不得记入成功详情
    is_detail_cmd = is_case_detail_read_command(command or "")
    if is_detail_cmd:
        detail_ids = list(disc.get("detail_reads") or [])
        cid = cmd_ctx.get("case_id")
        if cid is None:
            found = _uniq_ints(
                [g for m in _CASE_ID_RE.finditer(blob) for g in m.groups() if g]
            )
            cid = found[0] if found else None
        if biz_failed:
            param_error = is_recoverable_cli_param_error(blob)
            param_errs = list(disc.get("detail_param_errors") or [])
            if param_error:
                param_errs.append(
                    {
                        "case_id": cid,
                        "operation_id": op_id,
                        "summary": "参数错误，先返回报错供模型改命令",
                        "command": (command or "")[:200],
                        "at": _utcnow_iso(),
                    }
                )
                disc["detail_param_errors"] = param_errs[-8:]
            if param_error and len(param_errs) < _CLI_PARAM_BLOCK_AFTER:
                out.pop("detail_read_failed", None)
                disc["updated_at"] = _utcnow_iso()
                out["discovery_evidence"] = disc
                changed = True
            else:
                fails = list(disc.get("detail_read_failures") or [])
                fails.append(
                    {
                        "case_id": cid,
                        "op_kind": "detail_case",
                        "operation_id": op_id,
                        "summary": "业务失败，不得记为成功",
                        "command": (command or "")[:200],
                        "skill_name": skill_name or "",
                        "stage_id": stage_id or "query_case_list",
                        "at": _utcnow_iso(),
                    }
                )
                disc["detail_read_failures"] = fails[-20:]
                already_read = cid is not None and str(cid) in {
                    str(x) for x in (disc.get("detail_reads") or [])
                }
                executing = caller_stage in {
                    "run_or_browser",
                    "execute",
                    "execute_testcase",
                }
                # 执行阶段补读详情失败，或该用例详情此前已成功：只记账，不打断浏览器执行
                if executing or already_read:
                    out.pop("detail_read_failed", None)
                    disc["updated_at"] = _utcnow_iso()
                    out["discovery_evidence"] = disc
                    changed = True
                else:
                    out["detail_read_failed"] = {
                        "blocker_code": "detail_read_failed",
                        "case_id": cid,
                        "operation_id": op_id,
                        "summary": "详情读取业务失败，不得记为成功",
                    }
                    out = update_checkpoint_evidence(
                        out,
                        stage_id=stage_id or "query_case_list",
                        status="failed",
                        evidence={
                            "op_kind": "detail_case",
                            "object_id": str(cid) if cid is not None else "",
                            "operation_id": op_id,
                            "summary": "详情业务失败，不得记为成功",
                            "detail_read_failures": disc["detail_read_failures"][-3:],
                        },
                        reason="detail_read_failed",
                    )
                    disc["updated_at"] = _utcnow_iso()
                    out["discovery_evidence"] = disc
                    changed = True
            # 失败详情不入成功账，继续吸收列表/模块等其它字段
        elif cid is not None:
            prior_fields = (
                disc.get("detail_fields")
                if isinstance(disc.get("detail_fields"), dict)
                else {}
            )
            already = str(cid) in {str(x) for x in detail_ids}
            prior_complete = bool(
                already
                and prior_fields.get("complete")
                and str(prior_fields.get("case_id") or "") == str(cid)
            )
            fields = assess_detail_required_fields(blob)
            records_now = _detail_records_map(disc)
            prior_rec = dict(records_now.get(str(cid)) or {})
            prior_complete = bool(
                already
                and (
                    prior_rec.get("complete")
                    or (
                        prior_fields.get("complete")
                        and str(prior_fields.get("case_id") or "") == str(cid)
                    )
                )
            )
            # 同 case 首次空键名/缺正文后，允许后续完整详情覆盖入账
            allow_upgrade = already and (not prior_complete) and bool(
                fields.get("complete")
            )
            if already and not allow_upgrade:
                pass
            else:
                _cap = detail_read_cap({**out, "discovery_evidence": disc}, cid)
                if (not already) and len(detail_ids) >= _cap:
                    out["detail_read_limit"] = {
                        "blocker_code": "detail_read_limit",
                        "limit": _cap,
                        "attempted_case_id": cid,
                        "already": detail_ids[:_cap],
                    }
                    out = update_checkpoint_evidence(
                        out,
                        stage_id=stage_id or "query_case_list",
                        status="blocked",
                        evidence={
                            "detail_read_limit": out["detail_read_limit"],
                            "op_kind": "detail_case",
                            "object_id": str(cid),
                            "summary": "详情读取已达上限",
                        },
                        reason="detail_read_limit",
                    )
                    disc["detail_limit_hit"] = True
                    disc["updated_at"] = _utcnow_iso()
                    out["discovery_evidence"] = disc
                    return sync_structured_results(out, op_kind=op_kind)
                if not already:
                    detail_ids.append(cid)
                    disc["detail_reads"] = detail_ids
                if out.get("detail_read_failed"):
                    out.pop("detail_read_failed", None)
                traces = list(disc.get("op_traces") or [])
                traces.append(
                    {
                        "op_kind": "detail_case",
                        "object_id": str(cid),
                        "operation_id": op_id,
                        "command": (command or "")[:200],
                        "skill_name": skill_name or "",
                        "stage_id": stage_id or "",
                        "at": _utcnow_iso(),
                        "status": (
                            "succeeded"
                            if fields.get("complete")
                            else "incomplete_fields"
                        ),
                        "upgraded": bool(allow_upgrade),
                    }
                )
                disc["op_traces"] = traces[-40:]
                if op_id:
                    dop = list(disc.get("detail_operation_ids") or [])
                    if allow_upgrade:
                        prior_op = str(prior_fields.get("operation_id") or "")
                        if (
                            prior_op
                            and prior_op in dop
                            and not prior_complete
                            and prior_op != op_id
                        ):
                            dop = [x for x in dop if str(x) != prior_op]
                        if op_id not in dop:
                            dop.append(op_id)
                    elif op_id not in dop:
                        dop.append(op_id)
                    disc["detail_operation_ids"] = dop[-500:]
                aff = extract_case_affiliation(blob, cid)
                delivery_fields = extract_detail_delivery_fields(blob)
                records_now[str(cid)] = {
                    "case_id": cid,
                    "operation_id": op_id,
                    "has_steps": bool(fields.get("has_steps")),
                    "has_expected": bool(fields.get("has_expected")),
                    "complete": bool(fields.get("complete") and op_id),
                    "missing": list(fields.get("missing") or [])
                    + ([] if op_id else ["operation_id"]),
                    "affiliation": {
                        "case_id": aff.get("case_id") or cid,
                        "module_id": aff.get("module_id")
                        or delivery_fields.get("module_id")
                        or cmd_ctx.get("module_id"),
                        "project_id": aff.get("project_id")
                        or delivery_fields.get("project_id")
                        or cmd_ctx.get("project_id"),
                    },
                    "precondition": delivery_fields.get("precondition") or "",
                    "first_step": delivery_fields.get("first_step") or "",
                    "expected_result": delivery_fields.get("expected_result") or "",
                    "content": (blob or "")[:800],
                    "required_fields": ["steps", "expected_result"],
                }
                disc["detail_records"] = records_now
                out["discovery_evidence"] = disc
                agg = aggregate_detail_object_results(out)
                disc["detail_fields"] = {
                    **fields,
                    "case_id": cid,
                    "operation_id": op_id,
                    "complete": bool(agg.get("complete")),
                    "has_steps": bool(agg.get("has_steps")),
                    "has_expected": bool(agg.get("has_expected")),
                    "missing": list(agg.get("missing") or []),
                    "objects": list(agg.get("objects") or []),
                    "incomplete_ids": list(agg.get("incomplete_ids") or []),
                    "missing_ids": list(agg.get("missing_ids") or []),
                }
                required_n = required_detail_count_from_facts(out)
                detail_status = (
                    "passed"
                    if agg.get("complete")
                    and op_id
                    and len(detail_ids) >= required_n
                    else "pending"
                )
                detail_ev = {
                    "op_kind": "detail_case",
                    "object_id": str(cid),
                    "operation_id": op_id,
                    "detail_operation_ids": list(
                        disc.get("detail_operation_ids")
                        or ([op_id] if op_id else [])
                    )[:500],
                    "list_operation_id": disc.get("list_operation_id") or "",
                    "summary": (
                        f"已核详情 {agg.get('complete_count')}/{required_n}（op={op_id}）"
                        if detail_status == "passed"
                        else (
                            f"详情对象未齐: 缺字段 {','.join(agg.get('missing') or fields.get('missing') or [])}"
                            f"；未完成 {','.join(str(x) for x in (agg.get('incomplete_ids') or agg.get('missing_ids') or [cid]))}"
                            if not agg.get("complete")
                            else f"详情缺 operation_id，不得标通过 case_id={cid}"
                        )
                    ),
                    "detail_reads": detail_ids[:500],
                    "detail_fields": disc["detail_fields"],
                    "detail_objects": list(agg.get("objects") or []),
                    "detail_affiliation": disc.get("detail_affiliation") or aff,
                    "upgraded_from_incomplete": bool(allow_upgrade),
                }
                out = update_checkpoint_evidence(
                    out,
                    stage_id=stage_id or "query_case_detail",
                    status=detail_status,
                    evidence=detail_ev,
                    reason=(
                        "detail_read_ok"
                        if detail_status == "passed"
                        else (
                            "detail_objects_incomplete"
                            if not agg.get("complete")
                            else "detail_missing_operation_id"
                        )
                    ),
                )
                if detail_status == "passed" and (
                    disc.get("list_query_ok") and disc.get("list_operation_id")
                ):
                    out = update_checkpoint_evidence(
                        out,
                        stage_id="query_cases",
                        status="passed",
                        evidence={
                            **detail_ev,
                            "list_operation_id": disc.get("list_operation_id") or "",
                            "ids": list(disc.get("list_case_ids") or [])[:500],
                            "summary": (
                                f"列表+详情齐备 first={disc.get('first_case_id')} "
                                f"detail_op={op_id}"
                            ),
                        },
                        reason="batch_list_and_detail",
                    )
                out["discovery_evidence"] = disc
                out = refresh_detail_cursor(out)
                disc = dict(out.get("discovery_evidence") or disc)
                changed = True

    # 列表/模块查询：冻结查询上下文（project/module）
    is_list_cases = bool(
        re.search(r"(?i)get_testcases|list_testcases", command or "")
    ) or op_kind == "list_cases"
    is_list_modules = bool(
        re.search(r"(?i)get_modules\b|get_module_tree|list_modules", command or "")
        or op_kind == "list_modules"
        or (
            not is_list_cases
            and re.search(r'(?i)"modules"\s*:\s*\[', blob)
            and re.search(r'(?i)"(?:total|count|module_count)"\s*:\s*\d+', blob)
        )
    )

    # 独立计数/复核失败（python/len/wc 等）不得反写已成功列表
    if (
        biz_failed
        and disc.get("list_query_ok")
        and disc.get("list_operation_id")
        and _is_list_recount_or_verify_command(command, blob)
        and not (
            is_list_cases
            and re.search(r"(?i)--action\s+get_testcases\b", command or "")
            and not re.search(r"(?i)python|len\s*\(|wc\b", command or "")
        )
    ):
        fails = list(disc.get("list_recount_failures") or [])
        fails.append(
            {
                "operation_id": op_id,
                "summary": "独立计数/复核失败，不反写已成功列表",
                "at": _utcnow_iso(),
                "exit_hint": "exit_code=255" if "255" in (blob or "") else "",
            }
        )
        disc["list_recount_failures"] = fails[-10:]
        disc["list_recount_failed"] = True
        disc["list_query_failed"] = False
        out["discovery_evidence"] = disc
        changed = True

    # 同一操作回放：完整列表不得被较短摘要或截断回显降级。
    if is_list_cases and op_id and str(disc.get("list_operation_id") or "") == str(op_id):
        if (
            disc.get("list_query_ok")
            and not disc.get("list_echo_truncated")
            and not disc.get("list_query_failed")
        ):
            disc["list_replay_reused"] = {
                "operation_id": op_id,
                "case_ids": list(disc.get("list_case_ids") or [])[:500],
                "at": _utcnow_iso(),
            }
            out["discovery_evidence"] = disc
            return sync_structured_results(out, op_kind=op_kind)

    # 父范围失败后，子模块或其它筛选的结果单独记账，不清父错误，也不改冻结目标。
    if is_list_cases and disc.get("list_query_failed") and disc.get("list_failed_scope"):
        current_scope = list_query_scope_from_command(
            command, cmd_ctx=cmd_ctx, blob=blob
        )
        if not list_query_scopes_match(disc.get("list_failed_scope"), current_scope):
            child_cases = _uniq_ints(
                [g for m in _CASE_ID_RE.finditer(blob) for g in m.groups() if g],
                limit=500,
            )
            records = dict(disc.get("list_scope_records") or {})
            records[list_query_scope_key(current_scope)] = {
                "scope": current_scope,
                "operation_id": op_id,
                "case_ids": list(child_cases)[:500],
                "status": "failed" if biz_failed else "succeeded",
                "at": _utcnow_iso(),
            }
            disc["list_scope_records"] = records
            out["discovery_evidence"] = disc
            return sync_structured_results(out, op_kind=op_kind)

    if is_list_cases or is_list_modules:
        # 冻结已确认的 project/module：禁止后续工具静默改目标（2→16 漂移）
        frozen_module = ctx.get("frozen_module_id")
        if frozen_module is None:
            frozen_module = ctx.get("module_id") or disc.get("list_module_id")
        frozen_project = ctx.get("frozen_project_id")
        if frozen_project is None:
            frozen_project = ctx.get("project_id") or disc.get("list_project_id")

        if cmd_ctx.get("module_id") is not None:
            new_mid = int(cmd_ctx["module_id"])
            if frozen_module is not None and int(frozen_module) != new_mid:
                # 子树核对 / 复用证据：子模块核对 ≠ 目标漂移
                child_of_frozen = False
                try:
                    from testcases.models import TestCaseModule

                    root = TestCaseModule.objects.filter(pk=int(frozen_module)).first()
                    if root is not None:
                        child_of_frozen = int(new_mid) in set(
                            root.get_all_descendant_ids() or []
                        )
                except Exception:
                    child_of_frozen = False
                frozen_source = str(ctx.get("frozen_module_source") or "")
                new_has_cases = bool(
                    is_list_cases
                    and not biz_failed
                    and _CASE_ID_RE.search(blob or "")
                )
                exploring = bool(
                    frozen_source == "auto"
                    and not disc.get("detail_operation_ids")
                    and not disc.get("detail_reads")
                )
                if not child_of_frozen and frozen_source == "pinned":
                    off = list(disc.get("off_target_queries") or [])
                    off.append(
                        {
                            "module_id": new_mid,
                            "operation_id": op_id,
                            "pinned_module_id": int(frozen_module),
                            "at": _utcnow_iso(),
                        }
                    )
                    disc["off_target_queries"] = off[-20:]
                    out["discovery_evidence"] = disc
                    out["query_context"] = ctx
                    return sync_structured_results(out, op_kind=op_kind)
                if not child_of_frozen and exploring:
                    explored = [
                        int(x) for x in (disc.get("explored_module_ids") or [])
                    ]
                    for x in (int(frozen_module), new_mid):
                        if x not in explored:
                            explored.append(x)
                    disc["explored_module_ids"] = explored[-50:]
                    if new_has_cases or not disc.get("list_case_ids"):
                        ctx["module_id"] = new_mid
                        ctx["frozen_module_id"] = new_mid
                        ctx["frozen_module_source"] = "auto"
                        frozen_module = new_mid
                        changed = True
                    else:
                        out["discovery_evidence"] = disc
                        out["query_context"] = ctx
                        return sync_structured_results(out, op_kind=op_kind)
            if frozen_module is not None and int(frozen_module) != new_mid:
                verify_only = bool(
                    disc.get("scope_includes_descendants")
                    or disc.get("list_query_ok")
                    or out.get("data_conflict")
                    or re.search(
                        r"(?i)核对|冲突|子模块|归属|descendant|verify",
                        command or blob[:200],
                    )
                )
                if child_of_frozen or (
                    verify_only and disc.get("list_operation_id")
                ):
                    soft_drift = {
                        "soft": True,
                        "blocker_code": "",
                        "note": (
                            f"子树核对：冻结查询 module_id={frozen_module}，"
                            f"本次触及子模块 {new_mid}；复用已有列表证据，"
                            "不记 query_target_drift。"
                        ),
                        "frozen_module_id": int(frozen_module),
                        "attempted_module_id": new_mid,
                        "list_operation_id": disc.get("list_operation_id") or "",
                    }
                    disc["last_subtree_verify"] = soft_drift
                    disc["scope_includes_descendants"] = True
                    out["discovery_evidence"] = disc
                    out["query_context"] = ctx
                    changed = True
                else:
                    drift = {
                        "blocker_code": "query_target_drift",
                        "soft": False,
                        "conflicts": [
                            (
                                f"查询目标漂移：已冻结 module_id={frozen_module}，"
                                f"本次命令改用 module_id={new_mid}；"
                                "禁止静默换目标，须续接原任务或用户明确纠正。"
                            )
                        ],
                        "frozen_module_id": int(frozen_module),
                        "attempted_module_id": new_mid,
                        "list_operation_id": disc.get("list_operation_id") or "",
                        "modules_operation_id": disc.get("modules_operation_id") or "",
                    }
                    out["data_conflict"] = drift
                    disc["last_conflict"] = drift
                    disc["query_target_drift"] = drift
                    out = update_checkpoint_evidence(
                        out,
                        stage_id=stage_id
                        or ("query_case_list" if is_list_cases else "query_modules"),
                        status="blocked",
                        evidence={
                            "conflict": drift,
                            "op_kind": "list_cases" if is_list_cases else "list_modules",
                            "operation_id": op_id,
                            "summary": drift["conflicts"][0][:200],
                        },
                        reason="query_target_drift",
                    )
                    out["discovery_evidence"] = disc
                    out["query_context"] = ctx
                    return sync_structured_results(out, op_kind=op_kind)
            if frozen_module is None or int(frozen_module) == int(new_mid):
                if frozen_module is None and not ctx.get("frozen_module_source"):
                    ctx["frozen_module_source"] = "auto"
                ctx["module_id"] = new_mid
                ctx["frozen_module_id"] = new_mid
                changed = True
            else:
                # 子树核对路径：保留冻结父模块作为查询范围
                ctx["module_id"] = int(frozen_module)
                ctx.setdefault("frozen_module_id", int(frozen_module))
                ctx["last_verified_child_module_id"] = new_mid
                changed = True
        if cmd_ctx.get("project_id") is not None:
            new_pid = int(cmd_ctx["project_id"])
            if frozen_project is not None and int(frozen_project) != new_pid:
                drift = {
                    "blocker_code": "query_target_drift",
                    "soft": False,
                    "conflicts": [
                        (
                            f"查询目标漂移：已冻结 project_id={frozen_project}，"
                            f"本次命令改用 project_id={new_pid}；"
                            "禁止静默换项目。"
                        )
                    ],
                    "frozen_project_id": int(frozen_project),
                    "attempted_project_id": new_pid,
                }
                out["data_conflict"] = drift
                disc["last_conflict"] = drift
                disc["query_target_drift"] = drift
                out = update_checkpoint_evidence(
                    out,
                    stage_id=stage_id
                    or ("query_case_list" if is_list_cases else "query_modules"),
                    status="blocked",
                    evidence={
                        "conflict": drift,
                        "op_kind": "list_cases" if is_list_cases else "list_modules",
                        "operation_id": op_id,
                        "summary": drift["conflicts"][0][:200],
                    },
                    reason="query_target_drift",
                )
                out["discovery_evidence"] = disc
                out["query_context"] = ctx
                return sync_structured_results(out, op_kind=op_kind)
            ctx["project_id"] = new_pid
            ctx["frozen_project_id"] = new_pid
            changed = True

        # get_modules 成功：单独记账 module_list_*，供「模块 N 个」展示
        if is_list_modules and not biz_failed:
            parsed_mods = _extract_modules_from_blob(blob)
            mod_ids = list(parsed_mods.get("module_ids") or [])
            truncated_mods = _looks_like_truncated_json(blob)
            # compact 预览但带权威 total：不算「总数未确认」截断
            authoritative_total = int(parsed_mods.get("module_list_total") or 0)
            compact_with_total = bool(
                re.search(r'"_compacted"\s*:\s*true', blob or "", re.I)
                and authoritative_total > len(mod_ids)
            )
            prior_ids = list(disc.get("module_list_ids") or [])
            prior_total = int(disc.get("module_list_total") or 0)
            # 截断二次入账不得把更大的已入账模块列表盖小
            if truncated_mods and prior_ids and len(mod_ids) < len(prior_ids) and not compact_with_total:
                mod_ids = prior_ids
                total_m = max(
                    prior_total,
                    authoritative_total,
                    len(mod_ids),
                )
                disc["modules_echo_truncated"] = True
            elif mod_ids:
                total_m = max(authoritative_total, len(mod_ids))
                if compact_with_total:
                    # 预览截断但 total 权威：总数可上卡，是否通过看已解析 ID 是否盖住交付数量
                    total_m = authoritative_total
                    disc["modules_echo_truncated"] = len(mod_ids) < int(authoritative_total)
                elif truncated_mods and total_m <= len(mod_ids):
                    # 截断且无平台 total：总数未确认
                    disc["modules_echo_truncated"] = True
                elif truncated_mods:
                    disc["modules_echo_truncated"] = True
                else:
                    disc["modules_echo_truncated"] = False
            else:
                total_m = 0
            if mod_ids:
                sampled_m = len(mod_ids)
                # 截断且无更大权威总数时，卡片只报已解析数，不把截断样本当全量
                reportable_total = int(total_m)
                if disc.get("modules_echo_truncated") and not (
                    authoritative_total > sampled_m
                ):
                    # 若 total 仅来自 len(mod_ids) 的截断样本，标记未确认
                    if authoritative_total <= sampled_m:
                        reportable_total = sampled_m
                elif authoritative_total > sampled_m:
                    reportable_total = authoritative_total
                goal_now = dict(out.get("task_goal") or {})
                module_need = (goal_now.get("counts") or {}).get("modules")
                requested_m = None
                if module_need not in (None, "", "all"):
                    try:
                        requested_m = int(module_need)
                    except (TypeError, ValueError):
                        requested_m = None
                if requested_m is not None:
                    need_m = requested_m
                    if reportable_total:
                        need_m = min(requested_m, int(reportable_total))
                    if sampled_m < need_m:
                        disc["modules_echo_truncated"] = True
                elif reportable_total > sampled_m:
                    disc["modules_echo_truncated"] = True
                disc["module_list_ids"] = mod_ids[:500]
                disc["module_list_sampled"] = sampled_m
                disc["module_list_total"] = int(reportable_total)
                disc["module_list_count"] = int(reportable_total)
                disc["module_ids"] = mod_ids[:500]
                if cmd_ctx.get("project_id") is not None:
                    disc["modules_project_id"] = cmd_ctx.get("project_id")
                if op_id:
                    disc["modules_operation_id"] = op_id
                modules_status = "passed" if op_id and not disc.get(
                    "modules_echo_truncated"
                ) else ("pending" if op_id else "pending")
                module_goal = dict(out.get("task_goal") or {})
                module_need = (module_goal.get("counts") or {}).get("modules")
                module_deliver_all = bool(module_goal) and module_need in (
                    None,
                    "",
                    "all",
                )
                # 有 op 且未截断可通过；仅要总数时，权威 total 也可通过。全量交付仍待补页。
                if op_id and not disc.get("modules_echo_truncated"):
                    modules_status = "passed"
                elif (
                    op_id
                    and int(reportable_total or 0) > 0
                    and not module_deliver_all
                ):
                    modules_status = "passed"
                elif op_id:
                    modules_status = "pending"
                out = update_checkpoint_evidence(
                    out,
                    stage_id=stage_id or "query_modules",
                    status=modules_status,
                    evidence={
                        "op_kind": "list_modules",
                        "operation_id": op_id,
                        "modules_operation_id": op_id,
                        "project_id": cmd_ctx.get("project_id"),
                        "module_count": int(reportable_total),
                        "module_list_total": int(reportable_total),
                        "module_list_sampled": sampled_m,
                        "module_ids": mod_ids[:500],
                        "echo_truncated": bool(disc.get("modules_echo_truncated")),
                        "summary": (
                            f"模块列表成功，共 {reportable_total} 个"
                            if modules_status == "passed"
                            else (
                                f"模块回显截断，已解析 {sampled_m} 个 ID，"
                                f"总数待补证（op={op_id or '-'}）"
                                if disc.get("modules_echo_truncated")
                                else f"模块列表未通过（op={op_id or '-'}）"
                            )
                        ),
                    },
                    reason=(
                        "modules_list_ok"
                        if modules_status == "passed"
                        else (
                            "modules_echo_truncated"
                            if disc.get("modules_echo_truncated")
                            else "modules_missing_operation_id"
                        )
                    ),
                )
                changed = True

        list_cases = _uniq_ints(
            [g for m in _CASE_ID_RE.finditer(blob) for g in m.groups() if g],
            limit=500,
        )
        pairs = _parse_case_module_pairs(blob)
        mid = ctx.get("module_id")

        # 用例列表业务失败：明确失败，禁止后续用失败正文冒充成功列表
        # 执行账本跳过（例如批次里夹带 get_modules 被拒）不是列表查询失败。
        list_gate_skip = bool(
            is_list_cases
            and biz_failed
            and re.search(
                r'(?i)"status"\s*:\s*"skipped"|execute_step_no_rediscovery|'
                r"execute_step_gate|execute_step_module_id_required|"
                r"execute_step_list_frozen",
                blob or "",
            )
        )
        if list_gate_skip:
            changed = True
        elif is_list_cases and biz_failed:
            prior_list_ok = bool(
                disc.get("list_query_ok") and disc.get("list_operation_id")
            )
            primary_list_cmd = bool(
                re.search(r"(?i)--action\s+get_testcases\b", command or "")
            ) and not _is_list_recount_or_verify_command(command, blob)
            # 已有成功列表（含用例）时：其它技能的 get_testcases 失败、
            # 计数复核失败都不得反写台账或把检查点改成失败。
            # ui-automation 对功能模块查询会固定 400，不能覆盖 loca-stude 的成功列表。
            if prior_list_ok and (
                not primary_list_cmd
                or disc.get("list_case_ids")
                or disc.get("list_empty_confirmed")
            ):
                fails = list(disc.get("list_recount_failures") or [])
                fails.append(
                    {
                        "operation_id": op_id,
                        "summary": "已有成功用例列表，本次查询失败不反写",
                        "at": _utcnow_iso(),
                    }
                )
                disc["list_recount_failures"] = fails[-10:]
                disc["list_recount_failed"] = True
                disc["list_query_failed"] = False
                changed = True
            else:
                param_error = is_recoverable_cli_param_error(blob)
                param_errs = list(disc.get("list_param_errors") or [])
                if param_error:
                    param_errs.append(
                        {
                            "operation_id": op_id,
                            "summary": "参数错误，先返回报错供模型改命令",
                            "at": _utcnow_iso(),
                        }
                    )
                    disc["list_param_errors"] = param_errs[-8:]
                if param_error and len(param_errs) < _CLI_PARAM_BLOCK_AFTER:
                    disc["list_query_failed"] = False
                    disc["updated_at"] = _utcnow_iso()
                    out["discovery_evidence"] = disc
                    changed = True
                else:
                    disc["list_query_failed"] = True
                    disc["list_query_ok"] = False
                    disc["list_failed_scope"] = list_query_scope_from_command(
                        command, cmd_ctx=cmd_ctx, blob=blob
                    )
                    if op_id:
                        disc["list_failed_operation_id"] = op_id
                    fails = list(disc.get("list_query_failures") or [])
                    fails.append(
                        {
                            "operation_id": op_id,
                            "summary": "业务失败，不得记为成功",
                            "at": _utcnow_iso(),
                        }
                    )
                    disc["list_query_failures"] = fails[-10:]
                    fail_ev = {
                        "op_kind": "list_cases",
                        "operation_id": op_id,
                        "list_operation_id": op_id,
                        "summary": "用例列表业务拒绝，不得标通过",
                    }
                    out = update_checkpoint_evidence(
                        out,
                        stage_id=stage_id or "query_case_list",
                        status="failed",
                        evidence=fail_ev,
                        reason="list_query_failed",
                    )
                    # 旧合并节点同步失败态
                    out = update_checkpoint_evidence(
                        out,
                        stage_id="query_cases",
                        status="failed",
                        evidence=fail_ev,
                        reason="list_query_failed",
                    )
                    changed = True
        elif is_list_cases and not biz_failed and list_cases:
            current_scope = list_query_scope_from_command(
                command, cmd_ctx=cmd_ctx, blob=blob
            )
            targets_scope = plan_query_targets(out)
            target_module = targets_scope.get("module_id")
            if target_module is None:
                target_module = ctx.get("frozen_module_id") or ctx.get("module_id")
            cmd_module = current_scope.get("module_id")
            if cmd_module is None:
                cmd_module = cmd_ctx.get("module_id")
            # 子模块或其它范围的列表单独保存，不能覆盖或冒充父模块主查询。
            if (
                target_module is not None
                and cmd_module is not None
                and int(target_module) != int(cmd_module)
            ):
                records = dict(disc.get("list_scope_records") or {})
                records[list_query_scope_key(current_scope)] = {
                    "scope": current_scope,
                    "operation_id": op_id,
                    "case_ids": list(list_cases)[:500],
                    "status": "succeeded",
                    "at": _utcnow_iso(),
                }
                disc["list_scope_records"] = records
                disc["last_subtree_verify"] = {
                    "soft": True,
                    "target_module_id": int(target_module),
                    "attempted_module_id": int(cmd_module),
                    "case_count": len(list_cases),
                    "operation_id": op_id,
                    "note": "子范围列表已单独记账，父模块主查询结果保持不变",
                }
                out["discovery_evidence"] = disc
                out["query_context"] = ctx
                return sync_structured_results(out, op_kind=op_kind)
            failed_scope = disc.get("list_failed_scope")
            if (
                disc.get("list_query_failed")
                and failed_scope
                and not list_query_scopes_match(failed_scope, current_scope)
            ):
                records = dict(disc.get("list_scope_records") or {})
                records[list_query_scope_key(current_scope)] = {
                    "scope": current_scope,
                    "operation_id": op_id,
                    "case_ids": list(list_cases)[:500],
                    "status": "succeeded",
                    "at": _utcnow_iso(),
                }
                disc["list_scope_records"] = records
                out["discovery_evidence"] = disc
                changed = True
            else:
                # 列表证据冻结：已成功入账后，非主列表调用不得改写 list_operation_id / 首条 ID
                primary_list_cmd = bool(
                    re.search(r"(?i)--action\s+get_testcases\b|list_testcases", command or "")
                ) and not re.search(
                    r"(?i)get_testcase_detail|get_case_detail|"
                    r"(?:--action\s+)?get_testcase(?:\s|$)",
                    command or "",
                )
                list_frozen = bool(
                    disc.get("list_query_ok") and disc.get("list_operation_id")
                )
                if list_frozen and not primary_list_cmd:
                    # 仅允许补充 module map，禁止改写列表台账
                    cmap = dict(ctx.get("case_module_map") or {})
                    for cid in list_cases:
                        key = str(cid)
                        if key in pairs:
                            cmap[key] = int(pairs[key])
                        elif mid is not None and key not in cmap:
                            cmap[key] = int(mid)
                    ctx["case_module_map"] = cmap
                    disc["list_rewrite_rejected"] = {
                        "attempted_operation_id": op_id,
                        "kept_list_operation_id": disc.get("list_operation_id"),
                        "kept_first_case_id": disc.get("first_case_id"),
                        "reason": "detail_or_mixed_must_not_rewrite_list",
                        "at": _utcnow_iso(),
                    }
                    out["discovery_evidence"] = disc
                    out["query_context"] = ctx
                    changed = True
                else:
                    cmap = dict(ctx.get("case_module_map") or {})
                    inferred = dict(ctx.get("case_module_inferred") or {})
                    descendant_hits = 0
                    for cid in list_cases:
                        key = str(cid)
                        if key in pairs:
                            cmap[key] = int(pairs[key])
                            inferred.pop(key, None)  # 载荷显式声明优先
                            if mid is not None and int(pairs[key]) != int(mid):
                                descendant_hits += 1
                        elif mid is not None and key not in cmap:
                            # 仅记录查询范围推断，不得当作列表权威声明
                            inferred[key] = int(mid)
                            cmap[key] = int(mid)
                    ctx["case_module_map"] = cmap
                    ctx["case_module_inferred"] = inferred
                    if descendant_hits or inferred:
                        ctx["scope_includes_descendants"] = True
                        disc["scope_includes_descendants"] = True
                        if descendant_hits:
                            disc["descendant_case_count"] = descendant_hits
                    first = list_cases[0]
                    disc["list_case_ids"] = list_cases[:500]
                    disc["first_case_id"] = first
                    ctx["first_case_id"] = first
                    disc["case_ids"] = list_cases[:500]
                    disc["list_query_ok"] = True
                    disc["list_query_failed"] = False
                    disc["list_query_scope"] = current_scope
                    if list_query_scopes_match(
                        disc.get("list_failed_scope"), current_scope
                    ):
                        disc.pop("list_failed_scope", None)
                    # 平台 total 与本轮返回条数分开。只要前 N 条时，页长短于总数不算缺总数。
                    platform_total = None
                    tm = re.search(
                        r'(?i)"(?:total|count|total_count|case_count)"\s*:\s*(\d+)',
                        blob,
                    )
                    if tm:
                        try:
                            platform_total = int(tm.group(1))
                        except (TypeError, ValueError):
                            platform_total = None
                    parsed_n = len(list_cases)
                    disc["list_case_count_parsed"] = parsed_n
                    targets_now = plan_query_targets(out)
                    list_count_now = targets_now.get("list_count")
                    count_all_now = bool(
                        targets_now.get("count_all") or current_scope.get("fetch_all")
                    )
                    echo_truncated = bool(_looks_like_truncated_json(blob))
                    truncated_list = echo_truncated
                    if count_all_now and (
                        platform_total is None or parsed_n < int(platform_total)
                    ):
                        truncated_list = True
                    elif list_count_now is not None:
                        need_n = int(list_count_now)
                        if platform_total is not None:
                            need_n = min(need_n, int(platform_total))
                        if parsed_n < need_n:
                            truncated_list = True
                    disc["list_echo_truncated"] = bool(truncated_list)
                    if platform_total is not None:
                        disc["list_case_count_platform"] = platform_total
                        # 回显被截断时，平台声明不能当作已复核总数上卡
                        if echo_truncated:
                            disc["list_case_count_platform_unverified"] = True
                            disc["list_case_count_source"] = "parsed_ids"
                        else:
                            disc["list_case_count_platform_unverified"] = False
                            disc["list_case_count_source"] = "platform_count"
                    else:
                        disc["list_case_count_source"] = "parsed_ids"
                    if op_id:
                        disc["list_operation_id"] = op_id
                    if mid is not None:
                        disc["list_module_id"] = mid
                    elif current_scope.get("module_id") is not None:
                        disc["list_module_id"] = current_scope.get("module_id")
                    if ctx.get("project_id") is not None:
                        disc["list_project_id"] = ctx.get("project_id")
                    count_for_card = (
                        int(platform_total)
                        if platform_total is not None and not echo_truncated
                        else parsed_n
                    )
                    list_status = (
                        "passed"
                        if op_id and not truncated_list
                        else ("pending" if op_id else "pending")
                    )
                    list_ev = {
                        "op_kind": "list_cases",
                        "operation_id": op_id,
                        "list_operation_id": op_id,
                        "object_id": str(first),
                        "ids": list_cases[:500],
                        "case_count": count_for_card,
                        "case_count_parsed": parsed_n,
                        "case_count_platform": platform_total,
                        "case_count_source": disc.get("list_case_count_source"),
                        "echo_truncated": bool(truncated_list),
                        "module_id": mid,
                        "project_id": ctx.get("project_id"),
                        "first_case_id": first,
                        "scope": current_scope,
                        "summary": (
                            f"用例列表成功，共 {count_for_card} 条，本页 {parsed_n} 条，首条={first}"
                            + (
                                "；回显截断，总数待补证"
                                if truncated_list and platform_total is None
                                else ""
                            )
                            + (f"（op={op_id}）" if op_id else "（缺 list_operation_id）")
                        ),
                    }
                    out["discovery_evidence"] = disc
                    out = update_checkpoint_evidence(
                        out,
                        stage_id=stage_id or "query_case_list",
                        status=list_status,
                        evidence=list_ev,
                        reason=(
                            "list_query_ok"
                            if list_status == "passed"
                            else (
                                "list_echo_truncated"
                                if truncated_list
                                else "list_missing_operation_id"
                            )
                        ),
                    )
                    # 旧合并节点兼容：只读列表后仍待详情；执行计划有用例即可过 query_cases
                    if stage_id == "query_cases" or "query_cases" in (
                        out.get("checkpoint_evidence") or {}
                    ):
                        if plan_is_execute_query(out) and list_cases:
                            out = update_checkpoint_evidence(
                                out,
                                stage_id="query_cases",
                                status="passed",
                                evidence={
                                    **list_ev,
                                    "summary": f"执行计划已入账用例，首条={first}",
                                },
                                reason="execute_case_bound",
                            )
                        else:
                            out = update_checkpoint_evidence(
                                out,
                                stage_id="query_cases",
                                status="pending",
                                evidence={**list_ev, "summary": "列表已入账，详情待核验"},
                                reason="readonly_detail_required",
                            )
                    out["discovery_evidence"] = disc
                    out = refresh_detail_cursor(out)
                    disc = dict(out.get("discovery_evidence") or disc)
                    changed = True
        elif is_list_cases and not biz_failed and not list_cases:
            current_scope = list_query_scope_from_command(
                command, cmd_ctx=cmd_ctx, blob=blob
            )
            failed_scope = disc.get("list_failed_scope")
            if (
                disc.get("list_query_failed")
                and failed_scope
                and not list_query_scopes_match(failed_scope, current_scope)
            ):
                records = dict(disc.get("list_scope_records") or {})
                records[list_query_scope_key(current_scope)] = {
                    "scope": current_scope,
                    "operation_id": op_id,
                    "case_ids": [],
                    "status": "succeeded",
                    "at": _utcnow_iso(),
                }
                disc["list_scope_records"] = records
                out["discovery_evidence"] = disc
                changed = True
                empty_payload = False
            else:
                empty_payload = bool(
                    re.search(
                        r'(?i)"(?:cases|testcases|items)"\s*:\s*\[\s*\]|'
                        r'"(?:total|count|total_count|case_count)"\s*:\s*0\b',
                        blob or "",
                    )
                )
            if empty_payload:
                targets = plan_query_targets(out)
                scope_ok = bool(
                    cmd_ctx.get("module_id") is not None
                    or ctx.get("module_id") is not None
                    or ctx.get("project_id") is not None
                    or cmd_ctx.get("project_id") is not None
                )
                prior_functional_ids = [
                    x
                    for x in (disc.get("list_case_ids") or [])
                    if x not in (None, "", "browser_fallback")
                ]
                if (
                    prior_functional_ids
                    and disc.get("list_query_ok")
                    and disc.get("list_operation_id")
                ):
                    # UI 用例空列表不得冲掉已成功的功能用例列表
                    disc["ui_cases_empty"] = True
                    disc["query_attempted"] = True
                    out["discovery_evidence"] = disc
                    changed = True
                elif op_id and scope_ok:
                    disc["list_query_ok"] = True
                    disc["list_query_failed"] = False
                    disc["list_case_ids"] = []
                    disc["case_ids"] = []
                    disc["list_case_count_parsed"] = 0
                    disc["list_case_count_source"] = "parsed_ids"
                    disc["list_empty_confirmed"] = True
                    disc["list_operation_id"] = op_id
                    if cmd_ctx.get("module_id") is not None:
                        disc["list_module_id"] = cmd_ctx.get("module_id")
                    elif ctx.get("module_id") is not None:
                        disc["list_module_id"] = ctx.get("module_id")
                    empty_kind = {
                        "kind": "confirmed_zero",
                        "label": "数量查询已确认 0 条",
                        "target_module_id": disc.get("list_module_id"),
                        "operation_id": op_id,
                        "query_scope": {
                            "module_id": disc.get("list_module_id"),
                            "project_id": ctx.get("project_id")
                            or cmd_ctx.get("project_id"),
                        },
                    }
                    if targets.get("purpose") == "detail" or targets.get(
                        "readonly_scope"
                    ) == "detail":
                        empty_kind = {
                            **empty_kind,
                            "kind": "no_matching_objects",
                            "label": "详情目标无匹配对象",
                        }
                        out["no_matching_objects"] = {
                            "reason": "no_matching_objects",
                            "operation_id": op_id,
                            "scope": empty_kind.get("query_scope"),
                            "label": "详情目标无匹配对象",
                        }
                    empty_ops = dict(disc.get("empty_queries") or {})
                    empty_ops["list_cases"] = empty_kind
                    disc["empty_queries"] = empty_ops
                    list_status = (
                        "passed"
                        if targets.get("purpose") != "detail"
                        else "pending"
                    )
                    if targets.get("purpose") == "detail":
                        # 列表本身仍可确认 0 条；详情检查点保持未完成
                        list_status = "passed"
                    out["discovery_evidence"] = disc
                    out = update_checkpoint_evidence(
                        out,
                        stage_id=stage_id or "query_case_list",
                        status=list_status,
                        evidence={
                            "op_kind": "list_cases",
                            "operation_id": op_id,
                            "list_operation_id": op_id,
                            "ids": [],
                            "case_count": 0,
                            "case_count_parsed": 0,
                            "module_id": disc.get("list_module_id"),
                            "project_id": ctx.get("project_id")
                            or cmd_ctx.get("project_id"),
                            "summary": empty_kind.get("label"),
                        },
                        reason=(
                            "list_empty_confirmed"
                            if list_status == "passed"
                            else "no_matching_objects"
                        ),
                    )
                    if targets.get("purpose") == "detail" or out.get(
                        "no_matching_objects"
                    ):
                        out = update_checkpoint_evidence(
                            out,
                            stage_id="query_case_detail",
                            status="pending",
                            evidence={
                                "op_kind": "detail_case",
                                "operation_id": op_id,
                                "summary": "详情目标无匹配对象",
                            },
                            reason="no_matching_objects",
                        )
                    changed = True
        out["query_context"] = ctx

    # 非列表：允许补充 case_ids，但不得在无成功列表时冒充 list_case_ids
    if not is_list_cases:
        frozen = list(disc.get("list_case_ids") or [])
        # 失败详情/其它文本里的 case_id 不得新建列表证据
        if frozen:
            extra = _uniq_ints(
                [g for m in _CASE_ID_RE.finditer(blob) for g in m.groups() if g]
            )
            merged = list(frozen)
            seen = {str(x) for x in frozen}
            for cid in extra:
                if str(cid) not in seen:
                    merged.append(cid)
                    seen.add(str(cid))
            if merged != list(disc.get("case_ids") or []):
                disc["case_ids"] = merged[:500]
                changed = True

    # 详情成功：记录 operation_id
    if is_detail_cmd and not biz_failed and op_id:
        dop = list(disc.get("detail_operation_ids") or [])
        if op_id not in dop:
            dop.append(op_id)
        disc["detail_operation_ids"] = dop[-500:]
        changed = True

    # 模块 id：仅 get_modules 路径写入 module_list；其它路径不覆盖列表计数
    if not is_list_modules:
        module_ids = _uniq_ints(
            list(disc.get("module_ids") or [])
            + [g for m in _MODULE_ID_RE.finditer(blob) for g in m.groups() if g]
        )
        if module_ids != list(disc.get("module_ids") or []):
            # 保留 module_list_ids 权威
            if disc.get("module_list_ids"):
                disc["module_ids"] = list(disc.get("module_list_ids") or [])[:500]
            else:
                disc["module_ids"] = module_ids
            changed = True

    # 先回写 disc，供归属检测读取本轮已登记的 list/detail operation_id
    out["discovery_evidence"] = disc
    out["query_context"] = ctx

    # 详情归属：硬冲突阻塞；父子口径仅记备注并保留列表/详情成功证据
    conflict = detect_affiliation_conflict(out, blob, command=command)
    if isinstance(conflict, dict) and conflict.get("soft"):
        if conflict.get("scope_includes_descendants"):
            disc["scope_includes_descendants"] = True
            ctx["scope_includes_descendants"] = True
            out["query_context"] = ctx
        if conflict.get("affiliation_notes"):
            disc["affiliation_notes"] = list(conflict.get("affiliation_notes") or [])[
                :4
            ]
        if conflict.get("detail_affiliation"):
            disc["detail_affiliation"] = conflict.get("detail_affiliation")
        # 清除历史误报硬冲突，避免父模块合法子孙仍卡等待确认
        old = (
            out.get("data_conflict")
            if isinstance(out.get("data_conflict"), dict)
            else {}
        )
        if old and not old.get("soft"):
            old_bits = "；".join(str(x) for x in (old.get("conflicts") or []))
            if "列表声明" not in old_bits and "不在成功列表" not in old_bits:
                out.pop("data_conflict", None)
                disc.pop("last_conflict", None)
        changed = True
    elif is_detail_cmd and not biz_failed and not (
        isinstance(conflict, dict) and conflict.get("conflicts")
    ):
        # 无硬冲突时也登记详情归属字段，供任务卡核对
        aff = extract_case_affiliation(blob, cmd_ctx.get("case_id"))
        if aff.get("case_id") is not None or aff.get("module_id") is not None:
            filled_module = aff.get("module_id")
            if filled_module in (None, ""):
                filled_module = (
                    disc.get("list_module_id")
                    or ctx.get("module_id")
                    or cmd_ctx.get("module_id")
                )
            filled_project = aff.get("project_id")
            if filled_project in (None, ""):
                filled_project = (
                    disc.get("list_project_id")
                    or ctx.get("project_id")
                    or cmd_ctx.get("project_id")
                )
            disc["detail_affiliation"] = {
                **aff,
                "module_id": filled_module,
                "project_id": filled_project,
                "query_module_id": ctx.get("module_id"),
                "query_project_id": ctx.get("project_id"),
                "list_declared_module_id": (
                    (ctx.get("case_module_map") or {}).get(str(aff.get("case_id")))
                    if aff.get("case_id") is not None
                    else None
                ),
                "in_successful_list": (
                    str(aff.get("case_id"))
                    in {str(x) for x in (disc.get("list_case_ids") or [])}
                ),
                "detail_operation_id": op_id or (
                    (disc.get("detail_operation_ids") or [None])[-1]
                    if disc.get("detail_operation_ids")
                    else None
                ),
                "list_operation_id": disc.get("list_operation_id") or "",
                "modules_operation_id": disc.get("modules_operation_id") or "",
                "detail_command": (command or "")[:240],
            }
            changed = True
    if (
        isinstance(conflict, dict)
        and conflict.get("conflicts")
        and not conflict.get("soft")
        and conflict.get("skip_case")
    ):
        skipped = list(disc.get("skipped_cases") or [])
        skipped.append(
            {
                "case_id": conflict.get("detail_case_id"),
                "summary": "；".join(conflict.get("conflicts") or [])[:240],
                "operation_id": op_id,
                "at": _utcnow_iso(),
            }
        )
        disc["skipped_cases"] = skipped[-20:]
        disc["list_query_failed"] = False
        out["last_case_skip"] = skipped[-1]
        out["discovery_evidence"] = disc
        changed = True
    elif isinstance(conflict, dict) and conflict.get("conflicts") and not conflict.get("soft"):
        # 没有可跳过的单条用例时，才阻塞详情检查点
        if not conflict.get("detail_operation_id") and op_id:
            conflict["detail_operation_id"] = op_id
            if isinstance(conflict.get("detail_affiliation"), dict):
                conflict["detail_affiliation"]["detail_operation_id"] = op_id
        out["data_conflict"] = conflict
        disc["last_conflict"] = conflict
        if conflict.get("detail_affiliation"):
            disc["detail_affiliation"] = conflict.get("detail_affiliation")
        # 禁止把成功列表改写成失败
        disc["list_query_failed"] = False
        changed = True
        out["discovery_evidence"] = disc
        out = update_checkpoint_evidence(
            out,
            stage_id=stage_id or "query_case_detail",
            status="blocked",
            evidence={
                "conflict": conflict,
                "op_kind": "detail_case",
                "operation_id": conflict.get("detail_operation_id") or op_id,
                "detail_operation_ids": [
                    conflict.get("detail_operation_id") or op_id
                ],
                "list_operation_id": conflict.get("list_operation_id") or "",
                "object_id": str(conflict.get("detail_case_id") or ""),
                "summary": (
                    "详情归属冲突（列表/详情成功证据已保留）："
                    + "；".join(conflict.get("conflicts") or [])[:200]
                ),
                "detail_affiliation": conflict.get("detail_affiliation") or {},
            },
            reason="data_conflict",
        )
        return sync_structured_results(out, op_kind=op_kind)

    # 空查询分类：按操作种类分桶，避免 UI 空结果覆盖用例列表证据
    empty_kind = classify_empty_query_result(blob, command=command, facts=out)
    prior_empty = (
        (disc.get("empty_queries") or {}).get(op_kind or "other")
        if isinstance(disc.get("empty_queries"), dict)
        else None
    )
    if isinstance(prior_empty, dict) and prior_empty.get("kind") in {
        "confirmed_zero",
        "no_matching_objects",
    }:
        empty_kind = prior_empty
    if empty_kind.get("kind") in {"query_no_records", "unrelated_scope"}:
        empty_ops = dict(disc.get("empty_queries") or {})
        empty_ops[op_kind or "other"] = empty_kind
        disc["empty_queries"] = empty_ops
        # 兼容旧字段：仅当本操作是 UI/空列表且尚无用例 ID 时写入
        if op_kind in {"ui_coverage", "list_cases"} and not disc.get("case_ids"):
            disc["empty_query"] = empty_kind
        changed = True
        if op_kind == "ui_coverage":
            if empty_kind.get("kind") == "unrelated_scope":
                disc["coverage_claim"] = "unverified"
            elif empty_kind.get("kind") == "query_no_records":
                disc["coverage_claim"] = "query_no_records"
        elif empty_kind.get("kind") == "unrelated_scope" and op_kind == "list_cases":
            disc["coverage_claim"] = "unverified"

    module_names = _uniq_strs(
        list(disc.get("module_names") or [])
        + [g for m in _MODULE_NAME_RE.finditer(blob) for g in m.groups() if g],
        limit=500,
    )
    # 过滤过泛的 name（整段 JSON 里大量 "name" 键）
    if "get_modules" in (command or "").lower() or "module" in blob.lower()[:800]:
        if module_names != list(disc.get("module_names") or []):
            disc["module_names"] = module_names[:500]
            changed = True

    urls = _uniq_strs(
        list(disc.get("urls") or []) + _URL_RE.findall(blob),
        limit=20,
    )
    if urls != list(disc.get("urls") or []):
        disc["urls"] = urls
        changed = True

    # 入口 URL 入账（不覆盖已有人工/上游绑定；后台地址不得冒充前台入口）
    def _non_admin_urls(candidates: List[str]) -> List[str]:
        try:
            from orchestrator_integration.goal_artifacts import is_admin_url

            return [u for u in candidates if u and not is_admin_url(u)]
        except Exception:
            return list(candidates)

    public_urls = _non_admin_urls(urls)
    if public_urls and not out.get("entry_url"):
        out["entry_url"] = public_urls[0]
        changed = True
    if public_urls and not out.get("env_base_url"):
        out["env_base_url"] = public_urls[0]
        changed = True
    if public_urls and not out.get("product_url") and any(
        k in (command or "").lower() for k in ("product", "goods", "sku")
    ):
        # 仅非后台、且带商品路径的 URL 可作为 product_url。
        # goods-list 探测里的站点首页不能冒充已定位商品。
        product_like = [
            u for u in public_urls if _is_specific_product_url(u)
        ]
        if product_like:
            out["product_url"] = product_like[0]
            changed = True

    # 查询动作与空用例结果入账（供 query_cases 浏览器回退验收）
    cmd_blob = f"{command or ''}\n{blob}"
    if _QUERY_ATTEMPTED_RE.search(cmd_blob) and not disc.get("query_attempted"):
        disc["query_attempted"] = True
        changed = True
    if _EMPTY_UI_CASES_RE.search(blob) and not disc.get("ui_cases_empty"):
        disc["ui_cases_empty"] = True
        changed = True
    # 已查询且确认空 UI 用例 → 记录可转浏览器（不冒充 UiTestCase 通过）
    if disc.get("ui_cases_empty") and disc.get("query_attempted"):
        if out.get("query_outcome") not in {
            "browser_fallback",
            "ad_hoc_browser",
            "temp_browser_script",
            "case_bound",
        }:
            out["query_outcome"] = "browser_fallback"
            out["source_type"] = "temp_browser_script"
            changed = True
        if not (
            isinstance(out.get("case_ref"), dict) and out["case_ref"].get("case_id")
        ):
            try:
                from orchestrator_integration.task_orchestrator.execution_refs import (
                    CASE_SOURCE_TEMP_BROWSER,
                    make_case_ref,
                )

                out["case_ref"] = make_case_ref(
                    source_type=CASE_SOURCE_TEMP_BROWSER,
                    case_id="browser_fallback",
                )
                changed = True
            except Exception:
                out["case_ref"] = {
                    "source_type": "temp_browser_script",
                    "case_id": "browser_fallback",
                }
                changed = True

    # case_ref：优先绑定冻结的首条用例，禁止用详情尾号冒充
    bind_cases = list(
        disc.get("list_case_ids")
        or disc.get("case_ids")
        or []
    )
    bind_first = disc.get("first_case_id") or (
        bind_cases[0] if bind_cases else None
    )
    if bind_first not in (None, "", "browser_fallback") and not (
        isinstance(out.get("case_ref"), dict)
        and out["case_ref"].get("case_id")
        and str(out["case_ref"].get("source_type") or "")
        not in {"ad_hoc_browser", "temp_browser_script", "browser_fallback"}
    ):
        try:
            from orchestrator_integration.task_orchestrator.execution_refs import (
                make_case_ref,
            )

            out["case_ref"] = make_case_ref(
                source_type="ui_testcase",
                case_id=bind_first,
            )
            out.setdefault("case_id", bind_first)
            out["query_outcome"] = "case_bound"
            changed = True
        except Exception:
            out.setdefault("case_id", bind_first)
            out["query_outcome"] = "case_bound"
            changed = True

    # 截图路径：记录存在性，供交付引用
    # 跳过 http(s) CDN/页面图 URL：对伪路径 stat 无意义，Windows 上偶发极慢
    shot_paths: List[str] = list(disc.get("screenshot_paths") or [])
    for m in _SCREENSHOT_PATH_RE.finditer(blob):
        p = next((g for g in m.groups() if g), None)
        if not p:
            continue
        p = p.strip().rstrip(".,;）)")
        if re.match(r"(?i)^https?://", p) or "://" in p:
            continue
        if re.match(r"(?i)^uploads?/\d+/", p):
            continue
        # host/path 形（cloudfront.net/uploads/…）不是本地截图
        _first = p.replace("\\", "/").split("/", 1)[0]
        if re.match(
            r"(?i)^[\w-]+\.(?:net|com|cc|org|io|cdn|cloudfront)(?:\.|$)",
            _first,
        ):
            continue
        resolved = resolve_screenshot_disk_entry(p, blob)
        if not resolved.get("path") or os.path.splitext(
            str(resolved.get("path") or "").replace("\\", "/")
        )[1].lower() not in _SCREENSHOT_IMAGE_EXTS:
            continue
        entry = {
            "path": resolved.get("path") or p,
            "exists": bool(resolved.get("exists")),
            "resolved_path": resolved.get("resolved_path") or p,
            "bytes": int(resolved.get("bytes") or 0),
        }
        existing = next(
            (
                x
                for x in shot_paths
                if isinstance(x, dict) and str(x.get("path") or "") == entry["path"]
            ),
            None,
        )
        if existing is None:
            shot_paths.append(entry)
        elif entry["exists"] and not existing.get("exists"):
            existing.update(entry)
    shot_paths = refresh_screenshot_disk_entries(shot_paths, blob)
    if shot_paths != list(disc.get("screenshot_paths") or []):
        disc["screenshot_paths"] = shot_paths[:30]
        changed = True

    page_url = None
    for m in _PAGE_URL_RE.finditer(blob):
        page_url = next((g for g in m.groups() if g), None)
        if page_url:
            page_url = str(page_url).strip().rstrip(".,;）)'\"")
            break
    page_title = None
    for m in _PAGE_TITLE_RE.finditer(blob):
        page_title = next((g for g in m.groups() if g), None)
        if page_title:
            page_title = str(page_title).strip()[:120]
            break
    rows_count = None
    rm = _PAGE_ROWS_RE.search(blob)
    if rm:
        try:
            rows_count = int(rm.group(1))
        except (TypeError, ValueError):
            rows_count = None
    observations = list(disc.get("page_observations") or [])
    if page_url or page_title or rows_count is not None:
        obs = {
            "url": page_url or "",
            "title": page_title or "",
            "rows_count": rows_count,
            "skill_name": skill_name or "",
            "stage_id": stage_id or "",
            "operation_id": op_id or "",
            "observed_at": _utcnow_iso(),
        }
        # 去重：同 URL+title+rows 不重复堆；新页面态才入账并推进证据签名
        key = (obs["url"], obs["title"], obs.get("rows_count"))
        if key != ("", "", None) and key not in {
            (
                str(x.get("url") or ""),
                str(x.get("title") or ""),
                x.get("rows_count"),
            )
            for x in observations
            if isinstance(x, dict)
        }:
            observations.append(obs)
            disc["page_observations"] = observations[-20:]
            disc["last_page_url"] = obs["url"] or disc.get("last_page_url") or ""
            disc["last_page_title"] = obs["title"] or disc.get("last_page_title") or ""
            if rows_count is not None:
                disc["last_page_rows"] = rows_count
            changed = True

    # 查前台地址：从 FINAL_URL / PRODUCT_LINK_EVIDENCE 入账非后台 frontend_url
    try:
        from orchestrator_integration.goal_artifacts import (
            evaluate_lookup_artifacts,
            extract_target_url_key,
            is_admin_url,
            is_non_storefront_host,
            is_plausible_sales_web_host,
            is_product_frontend_lookup_goal,
            normalize_bomiv_host,
            pick_frontend_url,
        )
        from urllib.parse import urlparse as _urlparse_lookup

        def _lookup_url_ok(u: str) -> bool:
            if not u.startswith("http") or is_admin_url(u):
                return False
            try:
                host = normalize_bomiv_host(_urlparse_lookup(u).netloc or "")
            except Exception:
                return False
            if is_non_storefront_host(host):
                return False
            if host.endswith("-web.local.bomiv.com") and not is_plausible_sales_web_host(
                host, ""
            ):
                return False
            return True

        if is_product_frontend_lookup_goal("", out):
            cand_urls: List[str] = []
            if page_url:
                cand_urls.append(page_url)
            # PRODUCT_LINK_EVIDENCE: { "page_url": "https://..." }
            for m in re.finditer(
                r'(?i)(?:PRODUCT_LINK_EVIDENCE|page_url|canonical|og_url)'
                r'["\s:=]+(https?://[^\s"\'<>]+)',
                blob,
            ):
                cand_urls.append(m.group(1).rstrip(".,;）)'\""))
            # PROBE RESULTS 行内 FINAL_URL=
            for m in re.finditer(r"(?i)FINAL_URL=(\S+)", blob):
                cand_urls.append(m.group(1).rstrip(".,;）)'\""))
            target_key = extract_target_url_key("", out)
            picked = ""
            for u in cand_urls:
                if not _lookup_url_ok(u):
                    continue
                if target_key and target_key.lower() not in u.lower():
                    continue
                picked = u
                break
            if not picked:
                # 无 key 命中时仍可取第一个可信非后台 URL（后续由 evaluate 校验）
                for u in cand_urls:
                    if _lookup_url_ok(u):
                        picked = u
                        break
            # 页面核验证据：HTTP / TITLE / H1 / SCREENSHOT（验收与 completed 必需）
            verify = (
                dict(disc.get("lookup_verify") or {})
                if isinstance(disc.get("lookup_verify"), dict)
                else {}
            )
            m_http = re.search(
                r"(?im)^(?:HTTP(?:_STATUS)?|HTTP)\s*[:=]\s*(\d{3})\b", blob
            )
            if m_http:
                try:
                    verify["http_status"] = int(m_http.group(1))
                except ValueError:
                    pass
            m_title = re.search(r"(?im)^TITLE\s*[:=]\s*(.+)$", blob)
            if m_title:
                verify["title"] = m_title.group(1).strip()[:240]
            m_h1 = re.search(r"(?im)^H1\s*[:=]\s*(.+)$", blob)
            if m_h1:
                verify["h1"] = m_h1.group(1).strip()[:240]
            m_req = re.search(
                r"(?im)^(?:REQ_URL|REQUEST_URL|REQUEST)\s*[:=]\s*(https?://\S+)",
                blob,
            )
            if m_req:
                verify["request_url"] = m_req.group(1).rstrip(".,;）)'\"")[:500]
            if page_url:
                verify["final_url"] = page_url
            elif re.search(r"(?im)^FINAL_URL\s*[:=]\s*(https?://\S+)", blob):
                verify["final_url"] = re.search(
                    r"(?im)^FINAL_URL\s*[:=]\s*(https?://\S+)", blob
                ).group(1).rstrip(".,;）)'\"")
            shot_entries = []
            for m in re.finditer(
                r"(?im)^(?:SCREENSHOT|SCREENSHOT_PATH)\s*[:=]\s*(\S+)", blob
            ):
                p = m.group(1).strip().rstrip(".,;）)'\"")
                if p:
                    shot_entries.append(resolve_screenshot_disk_entry(p, blob))
            if shot_entries:
                verify["screenshot_paths"] = shot_entries[:10]
            if verify:
                disc["lookup_verify"] = verify
                out["lookup_verify"] = verify
                changed = True

            if picked:
                if disc.get("frontend_url") != picked:
                    disc["frontend_url"] = picked
                    changed = True
                if out.get("frontend_url") != picked:
                    out["frontend_url"] = picked
                    out["product_url"] = picked
                    changed = True
                verify["final_url"] = verify.get("final_url") or picked
                disc["lookup_verify"] = verify
                matched = {"url_key": target_key} if target_key else {}
                if target_key and target_key.lower() in picked.lower():
                    matched["url_key"] = target_key
                arts = evaluate_lookup_artifacts(
                    goal="",
                    facts={**out, "frontend_url": picked, "discovery_evidence": disc},
                    ids={"frontend_url": picked, "url_key": target_key},
                )
                if arts.get("page_verified"):
                    disc["lookup_page_verified"] = True
                    out["lookup_page_verified"] = True
                    out["lookup_phase"] = "verified"
                elif arts.get("candidate_ready"):
                    out["lookup_candidate_ready"] = True
                    out["lookup_phase"] = "verify_candidate"
                biz = {
                    "matched_product": arts.get("matched_product") or matched,
                    "frontend_url": arts.get("frontend_url") or picked,
                    "target_url_key": arts.get("target_url_key") or target_key,
                    "status": arts.get("status") or "partial",
                    "note": "工具 succeeded ≠ 业务产物完成；须页面核验证据才可 completed",
                    "page_verified": bool(arts.get("page_verified")),
                }
                if arts.get("complete"):
                    biz["status"] = "complete"
                out["business_artifacts"] = biz
                out["target_url_key"] = biz.get("target_url_key") or ""
                # 已核验：写入 verify_deliver 检查点，避免 assert ok 却 biz=0/1
                if arts.get("complete"):
                    out = update_checkpoint_evidence(
                        {**out, "discovery_evidence": disc},
                        stage_id=str(stage_id or "verify_deliver"),
                        status="passed",
                        evidence={
                            "frontend_url": picked,
                            "lookup_verify": verify,
                            "operation_id": operation_id or "",
                            "summary": f"lookup page verified: {picked}",
                        },
                        reason="lookup_page_verified",
                    )
                    disc = dict(out.get("discovery_evidence") or disc)
                changed = True
            # 确保已有 frontend_url 时同步 business_artifacts
            elif pick_frontend_url({}, {**out, "discovery_evidence": disc}):
                arts = evaluate_lookup_artifacts(
                    goal="",
                    facts={**out, "discovery_evidence": disc},
                )
                out["business_artifacts"] = {
                    "matched_product": arts.get("matched_product") or {},
                    "frontend_url": arts.get("frontend_url") or "",
                    "target_url_key": arts.get("target_url_key") or "",
                    "status": arts.get("status") or "missing",
                    "note": "工具 succeeded ≠ 业务产物完成",
                    "page_verified": bool(arts.get("page_verified")),
                }
                if arts.get("page_verified"):
                    out["lookup_page_verified"] = True
                changed = True
    except Exception:
        pass

    if changed:
        disc["updated_at"] = _utcnow_iso()
        if skill_name:
            disc["last_skill"] = skill_name
        if command:
            disc["last_command"] = (command or "")[:240]
        if stage_id:
            disc["last_stage_id"] = stage_id
        if _DISCOVERY_RE.search(command or "") or _CASE_EVIDENCE_RE.search(blob):
            disc["has_discovery"] = True
        out["discovery_evidence"] = disc

    # 统一结构化结果：任务卡与最终报告共用
    if changed:
        out["discovery_evidence"] = disc
    # 单步只读：按实际成功调用收敛唯一检查点（禁止无关 query_cases）
    out = align_single_step_readonly_ledger(out)
    return sync_structured_results(out, op_kind=op_kind)


def summarize_discovery_evidence(facts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """任务卡/阻塞说明用的已采集证据摘要（采到≠检查点通过）。"""
    facts = dict(facts or {})
    disc = dict(facts.get("discovery_evidence") or {})
    struct = dict(facts.get("structured_results") or {})
    list_ok_early = bool(
        struct.get("list_query_ok")
        if "list_query_ok" in struct
        else (disc.get("list_query_ok") and disc.get("list_case_ids"))
    )
    list_failed_early = bool(
        struct.get("list_query_failed") or disc.get("list_query_failed")
    )
    # 展示：缺 list_operation_id 时 list_query_ok=False，但仍应显示已解析用例
    list_display = bool(
        not list_failed_early
        and (
            list_ok_early
            or disc.get("list_query_ok")
            or struct.get("case_ids")
            or disc.get("list_case_ids")
        )
    )
    # 失败列表不得用 case_ref / 散落 id 冒充成功用例数
    case_ids: List[Any] = []
    if list_display:
        case_ids = list(struct.get("case_ids") or disc.get("list_case_ids") or [])
        if not case_ids:
            case_ids = list(disc.get("case_ids") or [])
        if not case_ids and isinstance(facts.get("case_ref"), dict):
            cid = facts["case_ref"].get("case_id")
            if cid not in (None, "", "browser_fallback"):
                case_ids = [cid]
        elif not case_ids and facts.get("case_id") not in (None, "", "browser_fallback"):
            case_ids = [facts.get("case_id")]
    real_cases = [c for c in case_ids if str(c) != "browser_fallback"]
    urls = list(disc.get("urls") or [])
    if facts.get("entry_url") and facts["entry_url"] not in urls:
        urls = [facts["entry_url"]] + urls
    if facts.get("env_base_url") and facts["env_base_url"] not in urls:
        urls.append(facts["env_base_url"])
    shots = list(disc.get("screenshot_paths") or [])
    shots_exist = sum(
        1 for s in shots if isinstance(s, dict) and s.get("exists")
    )
    observations = list(disc.get("page_observations") or [])
    parts: List[str] = []
    kb = dict(
        facts.get("kb_rules_assessment")
        or disc.get("kb_rules_assessment")
        or {}
    )
    if kb.get("grade"):
        if kb.get("satisfies_checkpoint"):
            parts.append("知识库规则已满足")
        else:
            parts.append(
                f"知识库检索命中但未满足检查点（{kb.get('grade')}）"
            )
    # 模块数：优先 get_modules 成功列表计数，避免详情零星 id 污染
    module_ids = list(
        struct.get("module_list_ids")
        or disc.get("module_list_ids")
        or struct.get("module_ids")
        or disc.get("module_ids")
        or []
    )
    module_n = int(
        struct.get("module_list_total")
        or struct.get("module_count")
        or disc.get("module_list_total")
        or disc.get("module_list_count")
        or len(module_ids)
        or len(disc.get("module_names") or [])
        or 0
    )
    module_sampled = int(
        struct.get("module_list_sampled")
        or disc.get("module_list_sampled")
        or len(disc.get("module_list_ids") or [])
        or 0
    )
    mop = struct.get("modules_operation_id") or disc.get(
        "modules_operation_id"
    )
    module_goal = facts.get("task_goal") if isinstance(facts.get("task_goal"), dict) else {}
    module_need = (module_goal.get("counts") or {}).get("modules")
    module_deliver_all = bool(module_goal) and module_need in (None, "", "all")
    if mop and disc.get("modules_echo_truncated") and (
        module_deliver_all or not module_n
    ):
        parts.append(
            f"模块回显截断，已解析 {module_sampled or module_n} 个，总数待补证"
        )
        parts.append(f"模块查询 op={mop}")
    elif module_n and mop:
        if module_sampled and module_sampled < module_n:
            parts.append(
                f"模块共 {module_n} 个（已采样展示 {module_sampled} 个）"
            )
        else:
            parts.append(f"模块共 {module_n} 个")
        parts.append(f"模块查询 op={mop}")
    elif module_n and not mop:
        parts.append(
            f"模块计数 {module_n} 缺 modules_operation_id，不计本轮终报"
        )
    list_ok = bool(
        struct.get("list_query_ok")
        if "list_query_ok" in struct
        else (disc.get("list_query_ok") and disc.get("list_case_ids"))
    )
    list_failed = bool(
        struct.get("list_query_failed") or disc.get("list_query_failed")
    )
    if list_failed and not list_ok:
        flop = (
            struct.get("list_operation_id")
            or disc.get("list_failed_operation_id")
            or disc.get("list_operation_id")
            or ""
        )
        parts.append(
            "用例列表查询失败"
            + (f"（op={flop}）" if flop else "")
            + "，不得标通过"
        )
    # 仅成功列表可展示用例数/首条；缺 op 时 list_ok=False 仍展示已解析
    if real_cases and not list_failed and (list_ok or list_display):
        parsed_n = int(
            struct.get("case_count_parsed")
            or disc.get("list_case_count_parsed")
            or struct.get("case_count")
            or len(real_cases)
        )
        platform_n = struct.get("case_count_platform")
        if platform_n in (None, "", 0):
            platform_n = disc.get("list_case_count_platform")
        id_preview = ", ".join(str(x) for x in real_cases[:5])
        if struct.get("list_echo_truncated") or disc.get("list_echo_truncated"):
            parts.append(
                f"用例回显解析 {parsed_n} 条（ID {id_preview}"
                + ("…" if parsed_n > 5 else "")
                + "），总数待复核"
            )
            if platform_n not in (None, ""):
                parts.append(f"平台声明 {int(platform_n)} 条（未确认，不上卡）")
        else:
            parts.append(
                f"用例 {parsed_n} 条（ID {id_preview}"
                + ("…" if parsed_n > 5 else "")
                + "）"
            )
        if disc.get("list_recount_failed"):
            parts.append("独立计数/复核失败（不反写已成功列表）")
    history_ids = list(
        struct.get("history_record_ids") or disc.get("history_record_ids") or []
    )
    history_total = struct.get("history_total")
    if history_total in (None, ""):
        history_total = disc.get("history_total")
    hop = disc.get("history_operation_id") or ""
    if hop or history_ids:
        sampled_h = len(history_ids)
        if disc.get("history_echo_truncated"):
            parts.append(
                f"执行记录已取 {sampled_h} 条，总数待补证"
            )
        elif history_total not in (None, ""):
            parts.append(
                f"执行记录共 {int(history_total)} 条，已取 {sampled_h} 条"
            )
        elif sampled_h:
            parts.append(f"执行记录已取 {sampled_h} 条")
        if hop:
            parts.append(f"执行记录 op={hop}")
    lop = struct.get("list_operation_id") or disc.get("list_operation_id")
    if lop:
        parts.append(f"列表 op={lop}")
    elif list_display and not list_ok:
        parts.append("列表缺 list_operation_id，不计本轮终报")
    first_case = struct.get("first_case_id") or disc.get("first_case_id")
    if first_case not in (None, "") and list_display:
        parts.append(f"首条用例 ID {first_case}")
    dops = list(
        struct.get("detail_operation_ids")
        or disc.get("detail_operation_ids")
        or []
    )
    detail_n = int(
        struct.get("detail_read_count")
        or (len(disc.get("detail_reads") or []) if dops else 0)
    )
    if struct.get("detail_failed") or disc.get("detail_read_failures"):
        parts.append("详情读取失败（未完成）")
    elif detail_n and dops:
        parts.append(f"已核详情 {detail_n} 条（op={dops[-1]}）")
    elif detail_n and not dops:
        parts.append(
            f"详情引用 {detail_n} 条但缺 detail_operation_id，不计通过"
        )
    elif list_display or disc.get("detail_reads") or dops:
        parts.append("详情尚未抽样核验")
    if disc.get("ui_cases_empty") or facts.get("query_outcome") in {
        "browser_fallback",
        "temp_browser_script",
        "ad_hoc_browser",
    }:
        parts.append("已确认无结构化 UI 用例→可转浏览器实测")
    if urls:
        parts.append(f"入口/环境 URL {len(urls)} 个")
    # 只读查询：截图不是检查点条件，未落盘引用不展示为阻塞
    readonlyish = bool(
        facts.get("readonly_verify")
        or (facts.get("authorization_scope") or {}).get("readonly_verify")
        or (facts.get("auth_scope") or {}).get("readonly_verify")
        or (facts.get("auth_scope") or {}).get("forbid_case_execution")
    )
    shot_confirmed = int(struct.get("screenshot_confirmed") or shots_exist or 0)
    shot_refs = int(
        struct.get("screenshot_ref_count")
        or len(shots)
        or 0
    )
    shot_unref = int(
        struct.get("screenshot_unconfirmed_refs")
        or max(0, shot_refs - shots_exist)
    )
    # 引用数与落盘确认数分开展示；只读任务完全隐藏未落盘引用
    if readonlyish:
        shot_unref = 0
        shot_refs = shot_confirmed
    if shot_confirmed:
        parts.append(
            f"截图落盘确认 {shot_confirmed}"
            + (
                f"（引用 {shot_refs}）"
                if shot_refs > shot_confirmed and not readonlyish
                else ""
            )
        )
    elif shot_unref and not readonlyish:
        parts.append(
            f"截图引用 {shot_unref}（均未落盘，不计本轮证据）"
        )
    aff = disc.get("detail_affiliation") if isinstance(disc.get("detail_affiliation"), dict) else {}
    if aff:
        qctx = dict(facts.get("query_context") or {})
        aff_module = aff.get("module_id")
        if aff_module in (None, ""):
            aff_module = (
                disc.get("list_module_id")
                or qctx.get("module_id")
                or aff.get("query_module_id")
            )
        aff_project = aff.get("project_id")
        if aff_project in (None, ""):
            aff_project = (
                disc.get("list_project_id")
                or qctx.get("project_id")
                or aff.get("query_project_id")
            )
        parts.append(
            "详情归属 "
            f"case={aff.get('case_id')} module={aff_module} "
            f"project={aff_project} "
            f"（查询 module={aff.get('query_module_id') or qctx.get('module_id')} "
            f"list_op={aff.get('list_operation_id') or '-'} "
            f"detail_op={aff.get('detail_operation_id') or '-'}）"
        )
    conflict = facts.get("data_conflict")
    if isinstance(conflict, dict) and conflict.get("conflicts") and not conflict.get("soft"):
        bits = list(conflict.get("conflicts") or [])[:2]
        parts.append(
            "数据冲突：第三检查点归属冲突（列表/详情成功证据已保留）："
            + ("；".join(bits) if bits else "列表与详情归属不一致")
        )
        if conflict.get("detail_operation_id") or conflict.get("list_operation_id"):
            parts.append(
                f"核对字段 op list={conflict.get('list_operation_id') or '-'} "
                f"detail={conflict.get('detail_operation_id') or '-'}"
            )
    elif disc.get("affiliation_notes"):
        parts.append(
            "归属说明："
            + "；".join(str(x) for x in (disc.get("affiliation_notes") or [])[:2])
        )
    if observations:
        last = observations[-1] if isinstance(observations[-1], dict) else {}
        bit = str(last.get("url") or last.get("title") or "已观测")
        parts.append(f"页面观测 {len(observations)}（最近 {bit[:60]}）")
    pending = facts.get("pending_timeout_reconcile")
    if isinstance(pending, dict) and pending:
        parts.append("有未核超时（结果未知）")
    empty_ops = (
        disc.get("empty_queries")
        if isinstance(disc.get("empty_queries"), dict)
        else {}
    )
    empty_q = None
    if not real_cases:
        empty_q = (
            disc.get("empty_query")
            if isinstance(disc.get("empty_query"), dict)
            else None
        )
    ui_empty = empty_ops.get("ui_coverage") if isinstance(empty_ops, dict) else None
    if isinstance(ui_empty, dict) and ui_empty.get("label"):
        parts.append("UI：" + str(ui_empty.get("label")))
    elif empty_q and empty_q.get("label") and not real_cases:
        parts.append(str(empty_q.get("label")))
    ckpt = dict(facts.get("checkpoint_evidence") or {})
    if ckpt or struct.get("checkpoint_total") or struct.get("checkpoint_expected"):
        passed = int(struct.get("checkpoint_passed") or 0)
        blocked = int(struct.get("checkpoint_blocked") or 0)
        failed_n = int(struct.get("checkpoint_failed") or 0)
        expected_n = len(list(struct.get("checkpoint_expected") or []))
        total = int(struct.get("checkpoint_total") or expected_n or len(ckpt))
        if not struct.get("checkpoint_total") and not expected_n:
            passed = sum(
                1
                for v in ckpt.values()
                if isinstance(v, dict) and v.get("status") == "passed"
            )
            blocked = sum(
                1
                for v in ckpt.values()
                if isinstance(v, dict) and v.get("status") == "blocked"
            )
            failed_n = sum(
                1
                for v in ckpt.values()
                if isinstance(v, dict) and v.get("status") == "failed"
            )
            total = len(ckpt)
        missing_ev = list(struct.get("checkpoint_missing_evidence") or [])
        # 缺证据阶段从「通过」中扣除，避免卡显示 3/3 通过
        if missing_ev:
            passed = min(passed, max(0, total - len(missing_ev)))
        pending_n = max(0, total - passed - blocked - failed_n)
        all_ok = bool(struct.get("checkpoint_all_passed")) and not missing_ev
        # 有阻塞/缺证据时禁止显示「通过 total/total」
        if (
            blocked
            or failed_n
            or facts.get("data_conflict")
            or missing_ev
            or not all_ok
        ):
            bit = (
                f"检查点证据 通过{passed}/阻塞{blocked}/失败{failed_n}/未完成{pending_n}/共{total}"
                f"（未全通过）"
            )
            if missing_ev:
                bit += "；缺证据 " + ",".join(str(x) for x in missing_ev[:5])
            parts.append(bit)
        else:
            parts.append(
                f"检查点证据 通过{passed}/阻塞{blocked}/未完成{pending_n}/共{total}"
            )
    batch = facts.get("last_batch_summary")
    if isinstance(batch, dict) and batch.get("partial"):
        parts.append(
            f"批量子结果 {batch.get('success')}/{batch.get('total')} 成功"
        )
    text_out = "；".join(parts) if parts else "本轮尚无已入账的发现证据"
    return {
        "text": text_out,
        "case_ids": (
            real_cases[:500]
            if real_cases and not list_failed and (list_ok or list_display)
            else []
        ),
        "case_count": int(
            struct.get("case_count")
            or (
                len(real_cases)
                if real_cases and not list_failed and (list_ok or list_display)
                else 0
            )
        ),
        "executed_case_count": int(
            struct.get("executed_case_count")
            or len(disc.get("executed_case_ids") or [])
            or 0
        ),
        "detail_read_count": int(
            struct.get("detail_read_count")
            or len(disc.get("detail_reads") or [])
        ),
        "module_ids": (
            (module_ids or list(disc.get("module_ids") or []))[:500]
            if mop
            else []
        ),
        "history_record_ids": list(
            struct.get("history_record_ids") or disc.get("history_record_ids") or []
        )[:500],
        "history_total": (
            struct.get("history_total")
            if struct.get("history_total") not in (None, "")
            else disc.get("history_total")
        ),
        "module_count": module_n if mop else 0,
        "module_names": list(disc.get("module_names") or [])[:500],
        "list_query_ok": list_ok,
        "list_query_failed": list_failed,
        "kb_grade": kb.get("grade") or "",
        "kb_satisfies_checkpoint": bool(kb.get("satisfies_checkpoint")),
        "urls": urls[:10],
        "screenshot_paths": (shots[:10] if not readonlyish else []),
        "screenshot_confirmed": shot_confirmed,
        "screenshot_unconfirmed_refs": 0 if readonlyish else shot_unref,
        "page_observations": observations[-5:],
        "has_discovery": bool(disc.get("has_discovery") or parts),
        "ui_cases_empty": bool(disc.get("ui_cases_empty")),
        "query_outcome": str(facts.get("query_outcome") or ""),
        "pending_timeout_reconcile": bool(
            isinstance(pending, dict) and pending
        ),
        "data_conflict": conflict if isinstance(conflict, dict) else None,
        "empty_query": empty_q if not real_cases else None,
        "empty_queries": empty_ops or {},
        "coverage_claim": str(
            struct.get("coverage_claim") or disc.get("coverage_claim") or ""
        ),
        "checkpoint_evidence": ckpt,
        "structured_results": struct,
        "last_batch_summary": batch if isinstance(batch, dict) else None,
        "updated_at": disc.get("updated_at") or struct.get("updated_at") or "",
    }


def _history_goal(facts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    blob = dict(facts or {})
    goal = blob.get("task_goal")
    if isinstance(goal, dict) and goal:
        return goal
    plan = blob.get("task_plan") if isinstance(blob.get("task_plan"), dict) else {}
    nested = plan.get("task_goal")
    return dict(nested) if isinstance(nested, dict) else {}


def _history_requested_count(
    facts: Optional[Dict[str, Any]],
    command: str = "",
) -> tuple:
    """返回 (请求条数或 None, 是否要求全量)。"""
    goal = _history_goal(facts)
    filters = goal.get("filters") if isinstance(goal.get("filters"), dict) else {}
    actions = [
        str(a.get("action") or "")
        for a in (goal.get("actions") or [])
        if isinstance(a, dict)
    ]
    history_only = "query_history" in actions and "list" not in actions
    deliver_all = bool(
        re.search(r"(?i)(?:^|\s)--all(?:\s|$)", command or "")
        or (
            history_only
            and goal.get("list_count") in (None, "")
            and (
                goal.get("execute_all")
                or filters.get("deliver_all")
                or str(goal.get("path") or "") == "readonly"
            )
        )
    )
    need = goal.get("list_count")
    matched = re.search(r"(?i)--limit\s+(\d+)", command or "")
    if matched:
        try:
            need = int(matched.group(1))
        except (TypeError, ValueError):
            pass
    try:
        need_n = int(need) if need not in (None, "") else None
    except (TypeError, ValueError):
        need_n = None
    if deliver_all:
        need_n = None
    return need_n, deliver_all


def _parse_history_blob(text: str) -> Dict[str, Any]:
    blob = text or ""
    ids: List[int] = []
    returned = None
    total = None
    parsed = None
    try:
        parsed = json.loads(blob)
    except Exception:
        start = blob.find("{")
        end = blob.rfind("}")
        if start >= 0 and end > start:
            try:
                parsed = json.loads(blob[start : end + 1])
            except Exception:
                parsed = None
    rows = []
    if isinstance(parsed, dict):
        data = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
        for key in ("results", "records", "items", "list"):
            value = data.get(key) if isinstance(data, dict) else None
            if isinstance(value, list):
                rows = [row for row in value if isinstance(row, dict)]
                break
        if isinstance(data, dict):
            if data.get("returned_count") is not None:
                returned = data.get("returned_count")
            if data.get("total") is not None:
                total = data.get("total")
            elif data.get("count") is not None:
                total = data.get("count")
        if parsed.get("returned_count") is not None:
            returned = parsed.get("returned_count")
        if parsed.get("total") is not None:
            total = parsed.get("total")
        raw_ids = None
        if isinstance(data, dict):
            raw_ids = data.get("returned_ids")
        if raw_ids is None:
            raw_ids = parsed.get("returned_ids")
        if isinstance(raw_ids, list) and raw_ids:
            for item in raw_ids:
                try:
                    ids.append(int(item))
                except (TypeError, ValueError):
                    continue
        if not ids:
            for row in rows:
                raw = row.get("id", row.get("record_id"))
                try:
                    ids.append(int(raw))
                except (TypeError, ValueError):
                    continue
    if not ids:
        ids = [int(x) for x in re.findall(r'"id"\s*:\s*(\d+)', blob)]
        if not ids:
            ids = [int(x) for x in re.findall(r'"record_id"\s*:\s*(\d+)', blob)]
    if returned is None:
        matched = re.search(r'"returned_count"\s*:\s*(\d+)', blob)
        if matched:
            returned = int(matched.group(1))
        elif ids:
            returned = len(ids)
    if total is None:
        matched = re.search(r'"total"\s*:\s*(\d+)', blob)
        if matched:
            total = int(matched.group(1))
        else:
            matched = re.search(r'"count"\s*:\s*(\d+)', blob)
            if matched:
                total = int(matched.group(1))
    try:
        returned_n = int(returned) if returned is not None else len(ids)
    except (TypeError, ValueError):
        returned_n = len(ids)
    try:
        total_n = int(total) if total is not None else None
    except (TypeError, ValueError):
        total_n = None
    return {
        "ids": ids,
        "returned_count": returned_n,
        "total": total_n,
        "truncated_echo": bool(
            returned_n and len(ids) < returned_n
        ),
    }


def absorb_execution_history(
    facts: Optional[Dict[str, Any]],
    text: str,
    *,
    command: str = "",
    operation_id: str = "",
    tool_succeeded: bool = False,
) -> Dict[str, Any]:
    """执行记录查询入账。成功结果写入 history 检查点，不改用例列表范围。"""
    out = dict(facts or {})
    if not re.search(r"(?i)get_execution_records|get_batch_records", command or ""):
        return out
    parsed = _parse_history_blob(text or "")
    ids = list(parsed.get("ids") or [])
    prior = dict(out.get("discovery_evidence") or {})
    prior_ids = []
    for item in prior.get("history_record_ids") or []:
        try:
            prior_ids.append(int(item))
        except (TypeError, ValueError):
            continue
    if parsed.get("truncated_echo") and prior_ids and len(ids) < len(prior_ids):
        ids = prior_ids
    returned = parsed.get("returned_count")
    if returned is None:
        returned = len(ids)
    if len(ids) > int(returned or 0):
        returned = len(ids)
    total = parsed.get("total")
    if total is None and prior.get("history_total") is not None:
        total = prior.get("history_total")
    need_n, deliver_all = _history_requested_count(out, command)
    sampled = len(ids)
    truncated = bool(parsed.get("truncated_echo"))
    if need_n is not None:
        target = need_n if total is None else min(need_n, max(int(total), 0))
        if sampled < target:
            truncated = True
    elif deliver_all and total is not None and sampled < int(total):
        truncated = True
    disc = dict(prior)
    disc["history_record_ids"] = ids[:500]
    disc["history_returned_count"] = returned
    disc["history_sampled"] = sampled
    disc["history_kind"] = (
        "batch" if re.search(r"(?i)get_batch_records", command or "") else "execution"
    )
    if total is not None:
        disc["history_total"] = int(total)
    disc["history_echo_truncated"] = truncated
    disc["history_operation_id"] = operation_id or disc.get("history_operation_id") or ""
    disc["history_query_ok"] = bool(tool_succeeded) and not truncated
    out["discovery_evidence"] = disc
    if tool_succeeded and operation_id:
        status = "pending" if truncated else "passed"
        out = update_checkpoint_evidence(
            out,
            stage_id="query_execution_history",
            status=status,
            evidence={
                "operation_id": operation_id,
                "record_ids": ids[:500],
                "returned_count": returned,
                "total": total,
                "echo_truncated": truncated,
                "op_kind": "execution_history",
            },
        )
    return out
