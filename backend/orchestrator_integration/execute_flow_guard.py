"""用例执行区流程护栏：禁止「只查询不执行」与过早 degraded_draft。

app.log 核对：zone=execute / playbook=testcase_execute 多次只跑
get_testcases / get_testcase_detail / get_env / list_files，然后
report_task_blocked(degraded_draft)，全程无 execute_testcase / 有效浏览器实测。

发现结果（模块/用例/环境 URL/截图）必须解析并持久化为 facts.discovery_evidence，
不能只留在对话上下文；工具 succeeded ≠ 检查点通过，但有效结果必须入账。
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

_DISCOVERY_RE = re.compile(
    r"(?i)--action\s+(?:"
    r"get_modules|get_testcases|get_testcase(?:_detail)?|get_ui_modules|"
    r"get_ui_pages|get_page_steps|get_env_configs|get_public_data|"
    r"get_actuators|get_execution_records?|list_files|list_testcases|"
    r"list_environments|get_module_tree"
    r")|"
    r"\b(?:get_modules|get_testcases|get_testcase_detail|get_env_configs|"
    r"list_files|get_execution_records)\b"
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
    r"((?:/|\./)?[\w./-]+\.(?:png|jpe?g|webp)))"
)
_PAGE_TITLE_RE = re.compile(
    r'(?i)"(?:title|page_title)"\s*:\s*"([^"]{1,120})"|'
    r"(?:page\.title|document\.title)\s*[:=]\s*[\"']([^\"']{1,120})"
)
_PAGE_URL_RE = re.compile(
    r'(?i)"(?:url|page_url|current_url)"\s*:\s*"(https?://[^"]+)"|'
    r"(?:page\.url|current_url)\s*[:=]\s*(https?://\S+)"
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

FORCE_RUN_NUDGE = (
    "\n\n【编排强制推进】已查到可执行用例线索，但尚未真正执行。"
    "立刻二选一，禁止再堆 get_testcase_detail / list_files / get_env / "
    "get_execution_records / get_actuators：\n"
    "1) UI 自动化有用例：python ui_automation_tools.py --action execute_testcase "
    "--testcase_id <UiTestCase的id> --wait_result\n"
    "2) UI 用例为空：playwright-skill 按功能用例步骤对目标环境 goto 实测并截图；"
    "缺入口 URL 时用 knowledge_search 只查环境地址/账号，取到后立刻打开页面。\n"
    "loca-stude 的功能 case_id 不是 UiTestCase，禁止拿去 execute_testcase。\n"
    "在完成上述其一之前：禁止 report_task_blocked / assert_task_postcondition。"
)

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
    if re.search(r"get_testcase_detail|get_case_detail|(?:--action\s+)?get_testcase(?:\s|$)", cmd) and not re.search(
        r"get_testcases|list_testcases", cmd
    ):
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
    joined = _join_texts(tool_results)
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
    if "【编排强制推进】" in base:
        return base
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
    return out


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


def detect_affiliation_conflict(
    facts: Optional[Dict[str, Any]],
    text: str,
    *,
    command: str = "",
) -> Optional[Dict[str, Any]]:
    """列表查询上下文与详情归属不一致 → data_conflict。

    归属规则（只读验收）：
    1) 查询 module_id=N 的列表可能包含子模块用例（平台父子口径）；
    2) 详情返回的 module_id 为权威归属；
    3) 若详情归属 ≠ 查询上下文 module_id，且也不等于该 case 在列表项中声明的
       module_id，则记 data_conflict；列表项声明与查询上下文不同时，记
       scope_includes_descendants，详情仍须与声明一致。
    例：get_testcases --module_id 35 列表含 603，详情返回 module_id=41 → 冲突。
    """
    facts = dict(facts or {})
    blob = text if isinstance(text, str) else str(text or "")
    cmd = command or ""
    # 列表类动作不在此校验（避免把列表自身的 module_id 误判为冲突）
    if re.search(r"(?i)get_testcases|list_testcases|get_modules\b", cmd):
        return None
    ctx = dict(facts.get("query_context") or {})
    cmd_ctx = _extract_cmd_context(cmd)
    expected_module = cmd_ctx.get("module_id") or ctx.get("module_id")
    expected_project = cmd_ctx.get("project_id") or ctx.get("project_id")
    # 详情类：get_testcase_detail / get_testcase（单数，非 get_testcases）
    is_detail = bool(
        re.search(
            r"(?i)get_testcase_detail|get_case_detail|"
            r"(?:--action\s+)?get_testcase(?:\s|$)|"
            r"--(?:case|testcase)_?id\s+\d+",
            cmd,
        )
    )
    detail_modules = _uniq_ints(
        [g for m in _MODULE_ID_RE.finditer(blob) for g in m.groups() if g]
    )
    detail_projects = _uniq_ints(
        [g for m in _PROJECT_ID_RE.finditer(blob) for g in m.groups() if g]
    )
    detail_cases = _uniq_ints(
        [g for m in _CASE_ID_RE.finditer(blob) for g in m.groups() if g]
    )
    # 命令指定的 case 优先
    if cmd_ctx.get("case_id") is not None:
        detail_cases = _uniq_ints([cmd_ctx.get("case_id")] + detail_cases)
    case_map = dict(ctx.get("case_module_map") or {})
    # 无详情信号且无 case→module 映射可对时，跳过
    if not is_detail and not (case_map and detail_cases and detail_modules):
        return None
    conflicts: List[str] = []
    policy = {
        "rule": "detail_module_is_authoritative",
        "parent_list_may_include_descendants": True,
        "requested_module_id": expected_module,
        "note": (
            "父模块列表可含子孙模块用例；详情 module_id 为权威归属，"
            "与查询上下文或列表项声明不一致即 data_conflict"
        ),
    }
    # 详情权威归属 vs 查询上下文
    if expected_module not in (None, "") and detail_modules:
        bad = [m for m in detail_modules if int(m) != int(expected_module)]
        if bad:
            # 若列表项声明了不同 module，冲突文案标明父子口径
            declared = None
            if detail_cases:
                declared = case_map.get(str(detail_cases[0]))
            if declared is not None and int(declared) != int(expected_module):
                conflicts.append(
                    f"module_id 冲突：查询父模块 module_id={expected_module}，"
                    f"列表项声明 module_id={declared}，详情返回 {bad}"
                    f"（父子口径：详情权威，不得记查询模块通过）"
                )
            else:
                conflicts.append(
                    f"module_id 冲突：查询上下文 module_id={expected_module}，"
                    f"详情返回 {bad}"
                )
    if expected_project not in (None, "") and detail_projects:
        bad_p = [p for p in detail_projects if int(p) != int(expected_project)]
        if bad_p:
            conflicts.append(
                f"project_id 冲突：查询上下文 project_id={expected_project}，"
                f"详情返回 {bad_p}"
            )
    # 列表项声明归属与详情不一致（比查询上下文更贴近单条）
    if case_map and detail_cases and detail_modules:
        for cid in detail_cases:
            exp = case_map.get(str(cid))
            if exp is None:
                continue
            for mid in detail_modules:
                if int(mid) != int(exp):
                    conflicts.append(
                        f"case_id={cid} 列表声明 module_id={exp}，"
                        f"详情返回 module_id={mid}"
                    )
    if not conflicts:
        return None
    return {
        "blocker_code": "data_conflict",
        "wait_kind": "data_conflict",
        "conflicts": conflicts[:8],
        "expected_module_id": expected_module,
        "detail_module_ids": detail_modules[:10],
        "detail_case_ids": detail_cases[:10],
        "affiliation_policy": policy,
        "raw_excerpt": (blob or "")[:500],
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
    # 截图：引用 ≠ 落盘；未确认不得记为通过
    if status == "passed" and ev.get("screenshot_refs") and not ev.get(
        "screenshot_confirmed"
    ):
        if not ev.get("file_path") and not ev.get("exists"):
            status = "pending"
            reason = reason or "screenshot_unconfirmed"
            ev["trace_note"] = "截图引用未落盘，不计本轮验收证据"
    # 已通过的不被失败静默覆盖（批量部分失败场景）
    if prev.get("status") == "passed" and status in {"failed", "pending"}:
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
        }
    ledger[sid] = entry
    out["checkpoint_evidence"] = ledger
    return out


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
        text = str(r.get("result") or r.get("error") or "")
        cmd = str(r.get("command") or "")
        skill = str(r.get("skill_name") or "")
        entry = {
            "index": r.get("index"),
            "step_id": r.get("step_id"),
            "skill_name": skill,
            "command": cmd[:240],
            "status": status,
            "at": _utcnow_iso(),
        }
        if status in {"succeeded", "success", "ok"}:
            ok_n += 1
            out = absorb_discovery_into_facts(
                out,
                text,
                skill_name=skill,
                command=cmd,
                stage_id=stage_id,
            )
            # 冲突检测
            conflict = detect_affiliation_conflict(out, text, command=cmd)
            if conflict:
                fail_n += 1
                entry["status"] = "data_conflict"
                entry["conflict"] = conflict
                out["data_conflict"] = conflict
                out = update_checkpoint_evidence(
                    out,
                    stage_id=stage_id or "query_cases",
                    status="blocked",
                    evidence={"conflict": conflict, "command": cmd[:200]},
                    reason="data_conflict",
                )
            else:
                entry["absorbed"] = True
        elif status in {"failed", "error", "unknown"}:
            fail_n += 1
            entry["error"] = str(r.get("error") or text)[:240]
        sub_ledger.append(entry)
    out["batch_sub_results"] = sub_ledger[-40:]
    out["last_batch_summary"] = {
        "total": summary.get("total") or len(results),
        "success": summary.get("success") if "success" in summary else ok_n,
        "error": summary.get("error") if "error" in summary else fail_n,
        "partial": bool(ok_n and fail_n),
        "message": summary.get("message") or "",
    }
    # 有成功子项：推进证据账本；失败/冲突不回滚已吸收结果
    if ok_n > 0:
        disc_b = out.get("discovery_evidence") or {}
        has_case = bool(
            (disc_b or {}).get("case_ids")
            or (
                isinstance(out.get("case_ref"), dict)
                and out["case_ref"].get("case_id")
            )
        )
        detail_reads = list((disc_b or {}).get("detail_reads") or [])
        # 只读三段：列表命中但无详情 → 不得标 query_cases 通过
        readonlyish = bool(
            (out.get("authorization_scope") or {}).get("readonly_verify")
            or (out.get("auth_scope") or {}).get("readonly_verify")
            or stage_id in {"query_cases", "kb_rules", "verify_ui_coverage"}
        )
        ckpt_status = "pending"
        if out.get("data_conflict"):
            ckpt_status = "blocked"
        elif has_case and (detail_reads or not readonlyish):
            ckpt_status = "passed"
        out = update_checkpoint_evidence(
            out,
            stage_id=stage_id or "query_cases",
            status=ckpt_status,
            evidence={
                "batch_partial_success": bool(fail_n or out.get("data_conflict")),
                "success": ok_n,
                "error": fail_n,
                "case_ids": list((disc_b or {}).get("case_ids") or [])[:10],
                "detail_reads": detail_reads[:10],
                "op_kind": "batch",
                "summary": f"batch ok={ok_n} fail={fail_n}",
            },
            reason=(
                "data_conflict"
                if out.get("data_conflict")
                else (
                    "readonly_detail_required"
                    if has_case and readonlyish and not detail_reads
                    else (
                        "batch_partial_success" if fail_n else "batch_success"
                    )
                )
            ),
        )
    return out


# 跨续跑硬限：同一任务最多读取 N 条用例详情
MAX_CASE_DETAIL_READS = 3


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


def sync_structured_results(
    facts: Optional[Dict[str, Any]],
    *,
    op_kind: str = "",
) -> Dict[str, Any]:
    """任务卡与最终报告唯一结构化口径。"""
    target = dict(facts or {})
    d = dict(target.get("discovery_evidence") or {})
    case_ids_now = list(d.get("list_case_ids") or d.get("case_ids") or [])
    module_ids_now = list(d.get("module_ids") or [])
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
    ckpt = dict(target.get("checkpoint_evidence") or {})
    passed_n = sum(
        1
        for v in ckpt.values()
        if isinstance(v, dict) and v.get("status") == "passed"
    )
    blocked_n = sum(
        1
        for v in ckpt.values()
        if isinstance(v, dict) and v.get("status") == "blocked"
    )
    failed_n = sum(
        1
        for v in ckpt.values()
        if isinstance(v, dict) and v.get("status") == "failed"
    )
    # 有阻塞/失败时禁止对外呈现「全通过」
    evidence_all_passed = (
        bool(ckpt)
        and passed_n == len(ckpt)
        and not blocked_n
        and not failed_n
        and not target.get("data_conflict")
    )
    target["structured_results"] = {
        "case_count": len(
            [c for c in case_ids_now if str(c) != "browser_fallback"]
        ),
        "case_ids": case_ids_now[:50],
        "first_case_id": first_case,
        "module_ids": module_ids_now[:20],
        "module_count": len(module_ids_now),
        "detail_reads": detail_reads_now[:20],
        "detail_read_count": len(detail_reads_now),
        "detail_failed": bool(target.get("detail_read_failed") or detail_fails),
        "detail_read_failures": detail_fails[-5:],
        "coverage_claim": d.get("coverage_claim") or "",
        "empty_queries": d.get("empty_queries") or {},
        "screenshot_confirmed": len(shots_ok),
        "screenshot_unconfirmed_refs": max(0, len(shots_now) - len(shots_ok)),
        "query_context": dict(target.get("query_context") or {}),
        "scope_includes_descendants": bool(
            d.get("scope_includes_descendants")
            or (target.get("query_context") or {}).get(
                "scope_includes_descendants"
            )
        ),
        "data_conflict": bool(target.get("data_conflict")),
        "checkpoint_passed": passed_n,
        "checkpoint_blocked": blocked_n,
        "checkpoint_failed": failed_n,
        "checkpoint_total": len(ckpt),
        "checkpoint_all_passed": evidence_all_passed,
        "op_kind_last": op_kind or "",
        "updated_at": _utcnow_iso(),
    }
    return target


def absorb_discovery_into_facts(
    facts: Optional[Dict[str, Any]],
    text: str,
    *,
    skill_name: str = "",
    command: str = "",
    stage_id: str = "",
    tool_succeeded: Optional[bool] = None,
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
    biz_failed = (
        tool_succeeded is False
        or (tool_succeeded is None and _blob_looks_like_business_failure(blob))
    )

    # 详情读取计数（跨续跑硬限）；失败不得记入成功详情
    is_detail_cmd = bool(
        re.search(
            r"(?i)get_testcase_detail|get_case_detail|"
            r"(?:--action\s+)?get_testcase(?:\s|$)|"
            r"--(?:case|testcase)_?id\s+\d+",
            command or "",
        )
    ) and not re.search(r"(?i)get_testcases|list_testcases", command or "")
    if is_detail_cmd:
        detail_ids = list(disc.get("detail_reads") or [])
        cid = cmd_ctx.get("case_id")
        if cid is None:
            found = _uniq_ints(
                [g for m in _CASE_ID_RE.finditer(blob) for g in m.groups() if g]
            )
            cid = found[0] if found else None
        if biz_failed:
            fails = list(disc.get("detail_read_failures") or [])
            fails.append(
                {
                    "case_id": cid,
                    "op_kind": "detail_case",
                    "summary": "业务失败，不得记为成功",
                    "command": (command or "")[:200],
                    "skill_name": skill_name or "",
                    "stage_id": stage_id or "query_cases",
                    "at": _utcnow_iso(),
                }
            )
            disc["detail_read_failures"] = fails[-20:]
            out["detail_read_failed"] = {
                "blocker_code": "detail_read_failed",
                "case_id": cid,
                "summary": "详情读取业务失败，不得记为成功",
            }
            out = update_checkpoint_evidence(
                out,
                stage_id=stage_id or "query_cases",
                status="failed",
                evidence={
                    "op_kind": "detail_case",
                    "object_id": str(cid) if cid is not None else "",
                    "summary": "详情业务失败，不得记为成功",
                    "detail_read_failures": disc["detail_read_failures"][-3:],
                },
                reason="detail_read_failed",
            )
            disc["updated_at"] = _utcnow_iso()
            out["discovery_evidence"] = disc
            changed = True
            # 失败详情不入成功账，继续吸收列表/模块等其它字段
        elif cid is not None and str(cid) not in {str(x) for x in detail_ids}:
            if len(detail_ids) >= MAX_CASE_DETAIL_READS:
                out["detail_read_limit"] = {
                    "blocker_code": "detail_read_limit",
                    "limit": MAX_CASE_DETAIL_READS,
                    "attempted_case_id": cid,
                    "already": detail_ids[:MAX_CASE_DETAIL_READS],
                }
                out = update_checkpoint_evidence(
                    out,
                    stage_id=stage_id or "query_cases",
                    status="blocked",
                    evidence={
                        "detail_read_limit": out["detail_read_limit"],
                        "op_kind": "detail_case",
                        "object_id": str(cid),
                        "summary": "详情读取已达上限",
                    },
                    reason="detail_read_limit",
                )
                # 超限：保留原文但不继续当作新详情入账
                disc["detail_limit_hit"] = True
                disc["updated_at"] = _utcnow_iso()
                out["discovery_evidence"] = disc
                return sync_structured_results(out, op_kind=op_kind)
            detail_ids.append(cid)
            disc["detail_reads"] = detail_ids
            # 成功详情后清除「仅失败」阻塞标记
            if out.get("detail_read_failed"):
                out.pop("detail_read_failed", None)
            # 操作级追溯：详情读取 ≠ 列表观察
            traces = list(disc.get("op_traces") or [])
            traces.append(
                {
                    "op_kind": "detail_case",
                    "object_id": str(cid),
                    "command": (command or "")[:200],
                    "skill_name": skill_name or "",
                    "stage_id": stage_id or "",
                    "at": _utcnow_iso(),
                    "status": "succeeded",
                }
            )
            disc["op_traces"] = traces[-40:]
            out = update_checkpoint_evidence(
                out,
                stage_id=stage_id or "query_cases",
                status="pending",
                evidence={
                    "op_kind": "detail_case",
                    "object_id": str(cid),
                    "summary": f"已核详情 case_id={cid}",
                    "detail_reads": detail_ids[:10],
                },
                reason="detail_read_ok",
            )
            changed = True

    # 列表/模块查询：冻结查询上下文（project/module）
    is_list_cases = bool(
        re.search(r"(?i)get_testcases|list_testcases", command or "")
    )
    is_list_modules = bool(re.search(r"(?i)get_modules\b", command or ""))
    if is_list_cases or is_list_modules:
        if cmd_ctx.get("module_id") is not None:
            ctx["module_id"] = cmd_ctx["module_id"]
            changed = True
        if cmd_ctx.get("project_id") is not None:
            ctx["project_id"] = cmd_ctx["project_id"]
            changed = True
        list_cases = _uniq_ints(
            [g for m in _CASE_ID_RE.finditer(blob) for g in m.groups() if g]
        )
        pairs = _parse_case_module_pairs(blob)
        mid = ctx.get("module_id")
        if list_cases:
            cmap = dict(ctx.get("case_module_map") or {})
            descendant_hits = 0
            for cid in list_cases:
                key = str(cid)
                if key in pairs:
                    cmap[key] = int(pairs[key])
                    if mid is not None and int(pairs[key]) != int(mid):
                        descendant_hits += 1
                elif mid is not None and key not in cmap:
                    # 列表项未声明 module 时，才回退为查询上下文（并标注可能含子孙）
                    cmap[key] = int(mid)
            ctx["case_module_map"] = cmap
            if descendant_hits:
                ctx["scope_includes_descendants"] = True
                disc["scope_includes_descendants"] = True
                disc["descendant_case_count"] = descendant_hits
            changed = True
        # 首条/列表：只在用例列表成功时冻结，详情/失败不得改写
        if (
            list_cases
            and is_list_cases
            and not biz_failed
            and not disc.get("list_case_ids")
        ):
            first = list_cases[0]
            disc["list_case_ids"] = list_cases[:50]
            disc["first_case_id"] = first
            ctx["first_case_id"] = first
            disc["case_ids"] = list_cases[:50]
            changed = True
        elif list_cases and is_list_cases and not biz_failed:
            # 同任务再次列表：刷新冻结列表与首条
            first = list_cases[0]
            disc["list_case_ids"] = list_cases[:50]
            disc["first_case_id"] = first
            ctx["first_case_id"] = first
            disc["case_ids"] = list_cases[:50]
            changed = True
        out["query_context"] = ctx

    # 非列表：允许补充 case_ids，但不得打乱已冻结的 list_case_ids 顺序
    if not is_list_cases:
        frozen = list(disc.get("list_case_ids") or [])
        extra = _uniq_ints(
            [g for m in _CASE_ID_RE.finditer(blob) for g in m.groups() if g]
        )
        if frozen:
            # 保持列表顺序，仅追加未见过的 id
            merged = list(frozen)
            seen = {str(x) for x in frozen}
            for cid in extra:
                if str(cid) not in seen:
                    merged.append(cid)
                    seen.add(str(cid))
            if merged != list(disc.get("case_ids") or []):
                disc["case_ids"] = merged[:50]
                changed = True
        else:
            case_ids = _uniq_ints(
                list(disc.get("case_ids") or []) + extra
            )
            if case_ids != list(disc.get("case_ids") or []):
                disc["case_ids"] = case_ids
                changed = True

    module_ids = _uniq_ints(
        list(disc.get("module_ids") or [])
        + [g for m in _MODULE_ID_RE.finditer(blob) for g in m.groups() if g]
    )
    if module_ids != list(disc.get("module_ids") or []):
        disc["module_ids"] = module_ids
        changed = True

    # 详情归属冲突：不得入账为合格证据
    conflict = detect_affiliation_conflict(out, blob, command=command)
    if conflict:
        out["data_conflict"] = conflict
        disc["last_conflict"] = conflict
        changed = True
        out["discovery_evidence"] = disc
        out = update_checkpoint_evidence(
            out,
            stage_id=stage_id or "query_cases",
            status="blocked",
            evidence={
                "conflict": conflict,
                "op_kind": "detail_case",
                "summary": "；".join(conflict.get("conflicts") or [])[:240],
            },
            reason="data_conflict",
        )
        return sync_structured_results(out, op_kind=op_kind)

    # 空查询分类：按操作种类分桶，避免 UI 空结果覆盖用例列表证据
    empty_kind = classify_empty_query_result(blob, command=command, facts=out)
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
        + [g for m in _MODULE_NAME_RE.finditer(blob) for g in m.groups() if g]
    )
    # 过滤过泛的 name（整段 JSON 里大量 "name" 键）
    if "get_modules" in (command or "").lower() or "module" in blob.lower()[:800]:
        if module_names != list(disc.get("module_names") or []):
            disc["module_names"] = module_names[:20]
            changed = True

    urls = _uniq_strs(
        list(disc.get("urls") or []) + _URL_RE.findall(blob),
        limit=20,
    )
    if urls != list(disc.get("urls") or []):
        disc["urls"] = urls
        changed = True

    # 入口 URL 入账（不覆盖已有人工/上游绑定）
    if urls and not out.get("entry_url"):
        out["entry_url"] = urls[0]
        changed = True
    if urls and not out.get("env_base_url"):
        out["env_base_url"] = urls[0]
        changed = True
    if urls and not out.get("product_url") and any(
        k in (command or "").lower() for k in ("product", "goods", "sku")
    ):
        out["product_url"] = urls[0]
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
    shot_paths: List[str] = list(disc.get("screenshot_paths") or [])
    for m in _SCREENSHOT_PATH_RE.finditer(blob):
        p = next((g for g in m.groups() if g), None)
        if not p:
            continue
        p = p.strip().rstrip(".,;）)")
        exists = bool(p and (os.path.isdir(p) or os.path.isfile(p)))
        entry = {"path": p, "exists": exists}
        if entry not in shot_paths and p not in {x.get("path") for x in shot_paths if isinstance(x, dict)}:
            shot_paths.append(entry)
    if shot_paths != list(disc.get("screenshot_paths") or []):
        disc["screenshot_paths"] = shot_paths[:30]
        changed = True

    page_url = None
    for m in _PAGE_URL_RE.finditer(blob):
        page_url = next((g for g in m.groups() if g), None)
        if page_url:
            break
    page_title = None
    for m in _PAGE_TITLE_RE.finditer(blob):
        page_title = next((g for g in m.groups() if g), None)
        if page_title:
            break
    observations = list(disc.get("page_observations") or [])
    if page_url or page_title:
        obs = {
            "url": page_url or "",
            "title": page_title or "",
            "skill_name": skill_name or "",
            "stage_id": stage_id or "",
            "observed_at": _utcnow_iso(),
        }
        # 去重：同 URL+title 不重复堆
        key = (obs["url"], obs["title"])
        if key != ("", "") and key not in {
            (str(x.get("url") or ""), str(x.get("title") or ""))
            for x in observations
            if isinstance(x, dict)
        }:
            observations.append(obs)
            disc["page_observations"] = observations[-20:]
            changed = True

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
    return sync_structured_results(out, op_kind=op_kind)


def summarize_discovery_evidence(facts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """任务卡/阻塞说明用的已采集证据摘要（采到≠检查点通过）。"""
    facts = dict(facts or {})
    disc = dict(facts.get("discovery_evidence") or {})
    struct = dict(facts.get("structured_results") or {})
    case_ids = list(disc.get("case_ids") or [])
    if struct.get("case_ids"):
        case_ids = list(struct.get("case_ids") or case_ids)
    if not case_ids and isinstance(facts.get("case_ref"), dict):
        cid = facts["case_ref"].get("case_id")
        if cid not in (None, ""):
            case_ids = [cid]
    elif not case_ids and facts.get("case_id") not in (None, ""):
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
    module_ids = list(struct.get("module_ids") or disc.get("module_ids") or [])
    if module_ids or disc.get("module_names"):
        n = len(module_ids or disc.get("module_names") or [])
        parts.append(f"模块 {n} 个")
    # 有用例列表时禁止同时展示「未发现记录」（避免卡与报告矛盾）
    if real_cases:
        n_cases = int(struct.get("case_count") or len(real_cases))
        id_preview = ", ".join(str(x) for x in real_cases[:5])
        parts.append(
            f"用例 {n_cases} 条（ID {id_preview}"
            + ("…" if n_cases > 5 else "")
            + "）"
        )
        first_case = struct.get("first_case_id") or disc.get("first_case_id")
        if first_case not in (None, ""):
            parts.append(f"首条用例 ID {first_case}")
        detail_n = int(
            struct.get("detail_read_count")
            or len(disc.get("detail_reads") or [])
        )
        if struct.get("detail_failed") or disc.get("detail_read_failures"):
            parts.append("详情读取失败（未完成）")
        elif detail_n:
            parts.append(f"已核详情 {detail_n} 条")
        else:
            parts.append("详情尚未抽样核验")
    if disc.get("ui_cases_empty") or facts.get("query_outcome") in {
        "browser_fallback",
        "temp_browser_script",
        "ad_hoc_browser",
    }:
        parts.append("已确认无结构化 UI 用例→可转浏览器实测")
    if urls:
        parts.append(f"入口/环境 URL {len(urls)} 个")
    # 仅落盘确认的截图计入验收证据；未落盘引用单独标注
    shot_confirmed = int(struct.get("screenshot_confirmed") or shots_exist or 0)
    shot_unref = int(
        struct.get("screenshot_unconfirmed_refs")
        or max(0, len(shots) - shots_exist)
    )
    if shot_confirmed:
        parts.append(f"截图落盘确认 {shot_confirmed}")
    elif shot_unref:
        parts.append(f"截图引用 {shot_unref}（均未落盘，不计本轮证据）")
    if observations:
        last = observations[-1] if isinstance(observations[-1], dict) else {}
        bit = str(last.get("url") or last.get("title") or "已观测")
        parts.append(f"页面观测 {len(observations)}（最近 {bit[:60]}）")
    pending = facts.get("pending_timeout_reconcile")
    if isinstance(pending, dict) and pending:
        parts.append("有未核超时（结果未知）")
    conflict = facts.get("data_conflict")
    if isinstance(conflict, dict) and conflict:
        bits = list(conflict.get("conflicts") or [])[:2]
        parts.append(
            "数据冲突：" + ("；".join(bits) if bits else "列表与详情归属不一致")
        )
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
    if ckpt or struct.get("checkpoint_total"):
        passed = int(struct.get("checkpoint_passed") or 0)
        blocked = int(struct.get("checkpoint_blocked") or 0)
        failed_n = int(struct.get("checkpoint_failed") or 0)
        total = int(struct.get("checkpoint_total") or len(ckpt))
        if not struct.get("checkpoint_total"):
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
        pending_n = max(0, total - passed - blocked - failed_n)
        # 有阻塞时禁止显示「通过 total/total」
        if blocked or failed_n or facts.get("data_conflict"):
            parts.append(
                f"检查点证据 通过{passed}/阻塞{blocked}/失败{failed_n}/未完成{pending_n}/共{total}"
                f"（未全通过）"
            )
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
        "case_ids": real_cases[:10] if real_cases else case_ids[:10],
        "case_count": int(struct.get("case_count") or len(real_cases)),
        "detail_read_count": int(
            struct.get("detail_read_count")
            or len(disc.get("detail_reads") or [])
        ),
        "module_ids": (module_ids or list(disc.get("module_ids") or []))[:10],
        "module_names": list(disc.get("module_names") or [])[:10],
        "urls": urls[:10],
        "screenshot_paths": shots[:10],
        "screenshot_confirmed": shot_confirmed,
        "screenshot_unconfirmed_refs": shot_unref,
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
