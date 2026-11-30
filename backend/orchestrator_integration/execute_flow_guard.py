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


def should_nudge_force_run(progress: Dict[str, Any]) -> bool:
    """查到用例后仍在 discovery 空转 → 需要强制推进提示。"""
    if not progress or progress.get("has_run"):
        return False
    if not progress.get("has_cases"):
        return False
    # 至少两轮查询类动作后强制推进（get_testcases + 再探环境/详情）
    return int(progress.get("discovery_hits") or 0) >= 2


def is_premature_blocked(progress: Dict[str, Any]) -> bool:
    """有用例线索但从未执行就想 degraded → 过早。"""
    if not progress:
        return False
    return bool(progress.get("has_cases")) and not bool(progress.get("has_run"))


def has_execute_run_evidence(tool_results: Optional[Sequence[Any]]) -> bool:
    joined = _join_texts(tool_results)
    if _RUN_RE.search(joined):
        return True
    # execution_id/record_id + 终态/断言：含业务失败的完整执行证据
    return bool(_TERMINAL_RUN_RE.search(joined))


def append_force_run_nudge(text: str, *, enabled: bool) -> str:
    if not enabled:
        return text
    base = text if isinstance(text, str) else str(text)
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


def absorb_discovery_into_facts(
    facts: Optional[Dict[str, Any]],
    text: str,
    *,
    skill_name: str = "",
    command: str = "",
    stage_id: str = "",
) -> Dict[str, Any]:
    """把模块/用例/环境 URL/截图等发现结果写入 facts.discovery_evidence。

    工具调用成功本身不推进检查点；这里只做「有效结果入账」，供验收与任务卡引用。
    """
    out = dict(facts or {})
    blob = text if isinstance(text, str) else str(text or "")
    if not blob.strip():
        return out

    disc = dict(out.get("discovery_evidence") or {})
    changed = False

    case_ids = _uniq_ints(
        list(disc.get("case_ids") or [])
        + [g for m in _CASE_ID_RE.finditer(blob) for g in m.groups() if g]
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

    # case_ref：有用例 ID 且尚未绑定（真实 UiTestCase 优先于浏览器回退占位）
    if case_ids and not (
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
                case_id=case_ids[0],
            )
            out.setdefault("case_id", case_ids[0])
            out["query_outcome"] = "case_bound"
            changed = True
        except Exception:
            out.setdefault("case_id", case_ids[0])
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

    return out


def summarize_discovery_evidence(facts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """任务卡/阻塞说明用的已采集证据摘要（采到≠检查点通过）。"""
    facts = dict(facts or {})
    disc = dict(facts.get("discovery_evidence") or {})
    case_ids = list(disc.get("case_ids") or [])
    if not case_ids and isinstance(facts.get("case_ref"), dict):
        cid = facts["case_ref"].get("case_id")
        if cid not in (None, ""):
            case_ids = [cid]
    elif not case_ids and facts.get("case_id") not in (None, ""):
        case_ids = [facts.get("case_id")]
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
    if disc.get("module_ids") or disc.get("module_names"):
        n = len(disc.get("module_ids") or disc.get("module_names") or [])
        parts.append(f"模块 {n} 个")
    if case_ids and not (
        len(case_ids) == 1 and str(case_ids[0]) == "browser_fallback"
    ):
        parts.append(f"用例 ID {', '.join(str(x) for x in case_ids[:5])}")
    if disc.get("ui_cases_empty") or facts.get("query_outcome") in {
        "browser_fallback",
        "temp_browser_script",
        "ad_hoc_browser",
    }:
        parts.append("已确认无结构化 UI 用例→可转浏览器实测")
    if urls:
        parts.append(f"入口/环境 URL {len(urls)} 个")
    if shots:
        parts.append(f"截图引用 {len(shots)}（落盘确认 {shots_exist}）")
    if observations:
        last = observations[-1] if isinstance(observations[-1], dict) else {}
        bit = str(last.get("url") or last.get("title") or "已观测")
        parts.append(f"页面观测 {len(observations)}（最近 {bit[:60]}）")
    pending = facts.get("pending_timeout_reconcile")
    if isinstance(pending, dict) and pending:
        parts.append("有未核超时（结果未知）")
    text = "；".join(parts) if parts else "本轮尚无已入账的发现证据"
    return {
        "text": text,
        "case_ids": case_ids[:10],
        "module_ids": list(disc.get("module_ids") or [])[:10],
        "module_names": list(disc.get("module_names") or [])[:10],
        "urls": urls[:10],
        "screenshot_paths": shots[:10],
        "page_observations": observations[-5:],
        "has_discovery": bool(disc.get("has_discovery") or parts),
        "ui_cases_empty": bool(disc.get("ui_cases_empty")),
        "query_outcome": str(facts.get("query_outcome") or ""),
        "pending_timeout_reconcile": bool(
            isinstance(pending, dict) and pending
        ),
        "updated_at": disc.get("updated_at") or "",
    }
