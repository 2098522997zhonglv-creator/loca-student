"""执行循环护栏：超时先核对、同类失败封顶、无进展转阻塞、阶段退出。

对应验收要求：
1. 超时结果先核对（持久会话），未确认前不重做副作用动作
2. 同类失败设重试上限，记录失败原因与恢复条件
3. 工具调用 ≠ 业务进度；无进展超阈值 → blocked
4. fetch_conditions 完成后须转入 check_executable；缺环境时明确阻塞
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional

from django.utils import timezone

_BROWSER_SKILLS = frozenset(
    {"playwright-skill", "playwright-cli", "browser-use"}
)

# 同类失败（同指纹）连续上限
MAX_IDENTICAL_FAILURES = 2
# 业务进度仍为 0 时，非准备类工具调用超过该阈值 → 无进展阻塞
# （截图里的「12」对应此常量，不是总预算上限）
NO_PROGRESS_TOOL_THRESHOLD = 12
# 同一持久阶段无迁移时（非准备类）工具调用上限
SAME_STAGE_NO_PROGRESS_THRESHOLD = 8
# 执行已查到的功能用例：登录 + 逐步操作远超 8 次，且阶段要等整批做完才迁移
CASE_EXEC_STAGE_NO_PROGRESS_THRESHOLD = 48
# 长期停在 fetch_conditions 烧预算的上限
FETCH_CONDITIONS_STALL_TOOLS = 8
# 查前站类目标：条件检索更早收口，避免反复 knowledge_search
LOOKUP_FETCH_CONDITIONS_STALL_TOOLS = 4
# 准备/读说明/扩权空转上限（不与业务无进展阈值混用）
PREP_STALL_TOOL_THRESHOLD = 8
# 相同工具调用反复执行且证据签名未变 → 终止本轮（不计预算加码）
SAME_CALL_NO_EVIDENCE_LIMIT = 3
# 自上次证据进展起的墙钟秒数；超时且仍无新证据 → 看门狗终止
NO_PROGRESS_WALL_SECONDS = 90
# 功能用例在同一页填表、点选，URL 往往不变。同页操作允许更长，
# 真正的原样重试仍由相同调用上限拦住。
CASE_EXEC_NO_PROGRESS_WALL_SECONDS = 600
# 墙钟看门狗至少再经过若干非准备类调用，避免首轮刚启动误杀
NO_PROGRESS_WALL_MIN_TOOLS = 2
# 工具调用台账保留条数
TOOL_CALL_LEDGER_LIMIT = 24
# 单用例工具上限（自上次用例入账/队首变更起）
TOOLS_PER_CASE_CAP = 16
# pending 下无用例入账的探针次数上限
PROBE_WITHOUT_CASE_COMPLETION_CAP = 6
# 人等待类阻塞：禁止继续烧业务工具
_HUMAN_WAIT_BLOCKERS = frozenset(
    {
        "waiting_user_captcha",
        "captcha_required",
        "waiting_approval",
        "awaiting_approval",
        "waiting_skill_authorization",
        "degraded_draft",
        "draft_human_handoff",
    }
)

_PREP_TOOLS = frozenset(
    {
        "read_skill_content",
        "request_tool_expansion",
        "request_executor_heal",
    }
)
_PREP_COMMAND_RE = re.compile(
    r"(?i)SKILL\.md|read_skill_content|request_tool_expansion|"
    r"list_available_skills|tool_catalog|扩权|授权申请"
)

# 可操作根因优先于纯停止条件，避免无进展码覆盖授权缺口
_ROOT_CAUSE_PRIORITY = {
    "waiting_skill_authorization": 100,
    "skill_not_authorized": 100,
    "action_not_allowed": 95,
    "action_denied": 95,
    "lookup_mapping_required": 92,
    "lookup_admin_explore_forbidden": 93,
    "data_conflict": 94,
    "degraded_draft": 93,
    "draft_human_handoff": 93,
    "missing_capability": 90,
    "missing_environment": 90,
    "executor_bind_mismatch": 90,
    "project_context_drift": 88,
    "detail_read_limit": 85,
    "list_query_failed": 86,
    "identical_failure_cap": 84,
    "tools_per_case_cap": 84,
    "probe_without_case_completion": 84,
    "no_evidence_progress": 83,
    "report_consistency_conflict": 82,
    "kb_rules_partial_or_miss": 80,
    "fetch_conditions_stall": 40,
    "browser_oneshot_exhausted": 30,
    "evidence_gate_failed": 25,
    "missing_evidence": 20,
    "acceptance_failed": 18,
    "incomplete_checkpoints": 15,
    "no_business_progress_threshold": 10,
}
_STOP_CONDITION_CODES = frozenset(
    {
        "no_business_progress_threshold",
        "fetch_conditions_stall",
        "identical_failure_cap",
        "no_evidence_progress",
        "browser_oneshot_exhausted",
        "browser_oneshot_login_blocked",
        "same_stage_no_progress",
        "same_call_no_evidence",
        "no_progress_wall_clock",
        "prep_stall",
        "tools_per_case_cap",
        "probe_without_case_completion",
    }
)

_TIMEOUT_RE = re.compile(r"timeout|timed out|超时", re.I)


def is_human_wait_blocker(facts: Optional[Dict[str, Any]] = None) -> bool:
    """验证码/写确认/Skill 授权等人等待态：应停工具，等用户动作。

    用户已经「继续」后，停环和唯一阻塞会清掉。这时 leftover captcha_wait
    只表示还要完成登录，不再把第一步挡在旧的等待条件上。
    """
    fx = dict(facts or {})
    unique = dict(fx.get("unique_blocker") or {})
    code = str(unique.get("blocker_code") or unique.get("wait_kind") or "")
    if code in _HUMAN_WAIT_BLOCKERS:
        return True
    if fx.get("halt_agent_loop_reason") in _HUMAN_WAIT_BLOCKERS:
        return True
    wait = dict(fx.get("captcha_wait") or {})
    still_waiting_user = bool(fx.get("halt_agent_loop")) or code in {
        "waiting_user_captcha",
        "captcha_required",
    }
    if still_waiting_user and fx.get("session_login_required") and wait:
        return True
    if still_waiting_user and wait and not wait.get("resume_submitted"):
        return True
    return False


def reject_tools_while_human_wait(
    facts: Optional[Dict[str, Any]] = None,
    *,
    skill_name: str = "",
    command: str = "",
) -> Optional[Dict[str, Any]]:
    """人等待时硬拒非准备类工具，避免后台空转烧预算。"""
    if not is_human_wait_blocker(facts):
        return None
    name = (skill_name or "").strip().lower()
    if name in _PREP_TOOLS or name in {
        "report_task_blocked",
        "assert_task_postcondition",
        "request_tool_expansion",
    }:
        return None
    # 允许登录/验证码相关浏览器补登，其余拒
    cmd = command or ""
    if re.search(
        r"(?i)loginAdminViaUC|helpers\.login|captcha|验证码|/login",
        cmd,
    ):
        return None
    unique = dict((facts or {}).get("unique_blocker") or {})
    code = str(
        unique.get("blocker_code")
        or unique.get("wait_kind")
        or (facts or {}).get("halt_agent_loop_reason")
        or "waiting_user_captcha"
    )
    try:
        from orchestrator_integration.blocker_cta import resolve_blocker_cta

        cta = resolve_blocker_cta(blocker_code=code, facts=facts)
    except Exception:
        cta = {}
    return {
        "status": "skipped",
        "reason": "human_wait_no_tools",
        "blocker_code": code,
        "soft_reject": True,
        "primary_cta": cta or None,
        "message": (
            f"当前处于人等待阻塞（{code}），禁止继续调用业务工具烧预算。"
            "请按卡面 CTA 完成验证码/批准/授权后再「继续」。"
        ),
        "retryable": False,
    }


def loop_guard_config_snapshot() -> Dict[str, Any]:
    """任务卡可展示的护栏阈值与来源（便于对齐线上进程版本）。"""
    git_sha = ""
    runtime_id = ""
    try:
        from django.conf import settings as _dj_settings

        git_sha = str(getattr(_dj_settings, "RUNTIME_GIT_HEAD", "") or "")
        runtime_id = str(getattr(_dj_settings, "RUNTIME_INSTANCE_ID", "") or "")
    except Exception:
        git_sha = ""
        runtime_id = ""
    return {
        "no_progress_tool_threshold": NO_PROGRESS_TOOL_THRESHOLD,
        "same_stage_no_progress_threshold": SAME_STAGE_NO_PROGRESS_THRESHOLD,
        "fetch_conditions_stall_tools": FETCH_CONDITIONS_STALL_TOOLS,
        "lookup_fetch_conditions_stall_tools": LOOKUP_FETCH_CONDITIONS_STALL_TOOLS,
        "prep_stall_tool_threshold": PREP_STALL_TOOL_THRESHOLD,
        "max_identical_failures": MAX_IDENTICAL_FAILURES,
        "same_call_no_evidence_limit": SAME_CALL_NO_EVIDENCE_LIMIT,
        "no_progress_wall_seconds": NO_PROGRESS_WALL_SECONDS,
        "no_progress_wall_min_tools": NO_PROGRESS_WALL_MIN_TOOLS,
        "tools_per_case_cap": TOOLS_PER_CASE_CAP,
        "probe_without_case_completion_cap": PROBE_WITHOUT_CASE_COMPLETION_CAP,
        "threshold_source": "execution_loop_control.NO_PROGRESS_TOOL_THRESHOLD",
        "runtime_git": git_sha,
        "runtime_instance_id": runtime_id,
    }


def reset_case_tool_counters(facts: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """用例入账或队首切换后清零单用例/探针计数。"""
    fx = dict(facts or {})
    fx["tools_on_current_case"] = 0
    fx["probe_without_case_completion"] = 0
    return fx


def _playbook_skips_case_probe_cap(facts: Optional[Dict[str, Any]] = None) -> bool:
    """platform_read 等只读探索剧本：探针帽不适用（需逛页面补场景，非 pending 批跑）。"""
    fx = dict(facts or {})
    pb = str(fx.get("playbook_id") or "").strip()
    if not pb:
        pb = str((fx.get("auth_scope") or {}).get("playbook_id") or "").strip()
    if not pb:
        pb = str((fx.get("task_plan") or {}).get("playbook_id") or "").strip()
    return pb in {"platform_read"}


def reject_tools_over_case_cap(
    facts: Optional[Dict[str, Any]] = None,
    *,
    skill_name: str = "",
    command: str = "",
) -> Optional[Dict[str, Any]]:
    """pending 下超单用例/探针上限时硬拒业务工具。"""
    fx = dict(facts or {})
    if _playbook_skips_case_probe_cap(fx):
        return None
    try:
        from orchestrator_integration.execute_step_ledger import (
            run_cases_pending_active,
        )

        if not run_cases_pending_active(fx):
            return None
    except Exception:
        return None
    name = (skill_name or "").strip().lower()
    if name in _PREP_TOOLS:
        return None
    category = classify_tool_call(skill_name=skill_name, command=command)
    if category == "tool_prep":
        return None
    tools_on = int(fx.get("tools_on_current_case") or 0)
    probes = int(fx.get("probe_without_case_completion") or 0)
    if tools_on >= TOOLS_PER_CASE_CAP:
        return {
            "status": "skipped",
            "reason": "tools_per_case_cap",
            "blocker_code": "tools_per_case_cap",
            "soft_reject": True,
            "tools_on_current_case": tools_on,
            "cap": TOOLS_PER_CASE_CAP,
            "message": (
                f"当前队首用例已连续调用 {tools_on} 次工具"
                f"（上限 {TOOLS_PER_CASE_CAP}）。"
                "请入账本条或换策略执行队首，禁止继续空转。"
            ),
            "retryable": False,
        }
    if probes >= PROBE_WITHOUT_CASE_COMPLETION_CAP and category == "probe":
        return {
            "status": "skipped",
            "reason": "probe_without_case_completion",
            "blocker_code": "probe_without_case_completion",
            "soft_reject": True,
            "probe_without_case_completion": probes,
            "cap": PROBE_WITHOUT_CASE_COMPLETION_CAP,
            "message": (
                f"pending 下已连续探针 {probes} 次仍无用例入账"
                f"（上限 {PROBE_WITHOUT_CASE_COMPLETION_CAP}）。"
                "请绑定队首执行/断言入账，禁止纯探测。"
            ),
            "retryable": False,
        }
    return None


_PLATFORM_WRITE_CALL_RE = re.compile(
    r"(?i)(?:--action\s+)?(?:"
    r"add_testcase|update_testcase|edit_testcase|delete_testcase|"
    r"batch_delete_testcases|add_module|update_module|delete_module|"
    r"upload_screenshot|add_screenshots|upload_screenshots"
    r")\b"
)


_CASE_BIND_HINT_RE = re.compile(
    r"(?i)(?:--(?:case|testcase)_?id\b|case_id\s*[=:：]|CASE[_-]\d+|execute_testcase|"
    r"run_testcase|batch_run|用例\s*(?:ID|id|编号)?)"
)
_LOGIN_HINT_RE = re.compile(
    r"(?i)loginWithPassword|loginAdminViaUC|helpers\.login|/login"
)
_LOGIN_PAGE_RE = re.compile(r"/login(?:/|$|\?|#)|#/login|/index/login", re.I)
_BACKEND_AFTER_LOGIN_RE = re.compile(
    r"panelboard|product/manage|goods-list|wangXIang|/product/index/tkid/",
    re.I,
)
_ROW_ACTION_RE = re.compile(
    r"(?i)openGoodsRow\s*\(|goods_row_action|clickTableAction"
)
_ROW_STALL_PAGE_RE = re.compile(
    r"panelboard|product/manage",
    re.I,
)
_PREVIEW_PROGRESS_RE = re.compile(
    r"goods-preview\?id=\d+|TITLE:\s*(?:商品)?预览|/product/index/tkid/|"
    r"\"(?:title|page_title)\"\s*:\s*\"(?:商品)?预览\"",
    re.I,
)
# 真实 UI 操作（点/填/选）：中段执行常不带 case_id，不得记成廉价探针
_UI_ACTUATION_RE = re.compile(
    r"(?i)(?:\.click\s*\(|\.fill\s*\(|\.type\s*\(|\.press\s*\(|"
    r"\.selectOption\s*\(|\.check\s*\(|\.uncheck\s*\(|\.setInputFiles\s*\(|"
    r"clickButton\s*\(|openGoodsRow\s*\(|selectOption\s*\()"
)
# 纯 dump / 只截图 / 裸 evaluate：仍算探针
_UI_PROBE_DUMP_RE = re.compile(
    r"(?i)(?:page\.screenshot\s*\(|\.evaluate\s*\(|\$\$eval\s*\(|"
    r"querySelectorAll\s*\(|innerText|RESULT_JSON|GROUPS|DIALOG|"
    r"console\.log\s*\()"
)


def _command_has_case_binding(command: str = "") -> bool:
    return bool(_CASE_BIND_HINT_RE.search(command or ""))


def _command_has_ui_actuation(command: str = "") -> bool:
    return bool(_UI_ACTUATION_RE.search(command or ""))


def classify_tool_call(
    *,
    skill_name: str = "",
    command: str = "",
    tool_name: str = "",
) -> str:
    """区分准备 / 发现 / 探针 / 业务执行，避免读说明或裸 goto 被当成业务进展。"""
    name = (tool_name or skill_name or "").strip()
    cmd = command or ""
    low = f"{name}\n{cmd}".lower()
    if name in _PREP_TOOLS or _PREP_COMMAND_RE.search(cmd):
        return "tool_prep"
    # 平台写入（add_testcase 等）是明确业务副作用，不得记为 other
    if _PLATFORM_WRITE_CALL_RE.search(cmd):
        return "business"
    if name in {"knowledge_search"} or "knowledge_search" in low:
        return "discovery"
    try:
        from orchestrator_integration.execute_flow_guard import _DISCOVERY_RE, _RUN_RE

        browserish = name in {
            "playwright-skill",
            "playwright-cli",
            "browser-use",
            "execute_skill_script",
        } or bool(re.search(r"(?i)page\.goto|page\.request|page\.screenshot", cmd))
        # 裸 page.goto / request 且无用例绑定 → 探针
        # （_RUN_RE 含 page.goto，须先于 business 判定）
        if (
            browserish
            and not _command_has_case_binding(cmd)
            and not _LOGIN_HINT_RE.search(cmd)
            and not _command_has_ui_actuation(cmd)
            and "execute_testcase" not in low
            and "run_testcase" not in low
            and "batch_run" not in low
            and re.search(r"(?i)page\.goto|page\.request|PRODUCT_LINKS", cmd)
        ):
            return "probe"
        if any(
            k in low
            for k in (
                "execute_testcase",
                "run_testcase",
                "batch_run",
                "run_form_test",
                "add_to_cart",
            )
        ):
            return "business"
        # 注释里写了用例号，但脚本只 evaluate/querySelectorAll，仍是探针
        if (
            browserish
            and _UI_PROBE_DUMP_RE.search(cmd)
            and not _command_has_ui_actuation(cmd)
            and not _LOGIN_HINT_RE.search(cmd)
            and not re.search(r"(?i)page\.goto|page\.request", cmd)
        ):
            return "probe"
        if _command_has_case_binding(cmd) or _LOGIN_HINT_RE.search(cmd):
            if browserish or _RUN_RE.search(cmd):
                return "business"
        # 点/填/选 = 业务操作（即使未写 case_id）；禁止把「保存成功」误累进探针帽
        if browserish and _command_has_ui_actuation(cmd):
            return "business"
        # 仅截图 / dump / evaluate 且无真实操作 → 探针
        if browserish and (
            "page.screenshot" in low
            or _UI_PROBE_DUMP_RE.search(cmd)
        ):
            return "probe"
        if _DISCOVERY_RE.search(cmd) or any(
            k in low
            for k in (
                "get_modules",
                "get_testcases",
                "get_env",
            )
        ):
            return "discovery"
        if _RUN_RE.search(cmd) and (
            _command_has_case_binding(cmd) or _LOGIN_HINT_RE.search(cmd)
        ):
            return "business"
    except Exception:
        pass
    if name in {"execute_skill_script", "playwright-skill", "playwright-cli", "browser-use"}:
        if (
            _command_has_case_binding(cmd)
            or _LOGIN_HINT_RE.search(cmd)
            or _command_has_ui_actuation(cmd)
        ):
            return "business"
        return "probe"
    return "other"


def append_tool_call_ledger(
    facts: Dict[str, Any],
    *,
    skill_name: str = "",
    command: str = "",
    status: str = "",
    category: str = "",
    summary: str = "",
    operation_id: str = "",
    error_code: str = "",
    retryable: Optional[bool] = None,
) -> Dict[str, Any]:
    """追加可追溯的调用分类台账，供阻塞卡展示重复名与最近有效结果。"""
    out = dict(facts or {})
    ledger = list(out.get("tool_call_ledger") or [])
    action = ""
    params = ""
    try:
        from orchestrator_integration.tool_result import command_action_param_summary

        meta = command_action_param_summary(command)
        action = meta.get("action") or ""
        params = meta.get("params") or ""
    except Exception:
        pass
    entry = {
        "skill_name": (skill_name or "")[:80],
        "command": (command or "")[:160],
        "status": (status or "")[:40],
        "category": category or "other",
        "summary": (summary or "")[:240],
        "operation_id": (operation_id or "")[:64],
        "error_code": (error_code or "")[:64],
        "action": action[:80],
        "params": params[:120],
        "retryable": retryable,
        "at": timezone.now().isoformat(),
    }
    ledger.append(entry)
    out["tool_call_ledger"] = ledger[-TOOL_CALL_LEDGER_LIMIT:]
    counts = dict(out.get("tool_call_category_counts") or {})
    counts[category or "other"] = int(counts.get(category or "other") or 0) + 1
    out["tool_call_category_counts"] = counts
    # 重复调用名（同 skill+category）
    repeats: Dict[str, int] = {}
    for item in out["tool_call_ledger"]:
        if not isinstance(item, dict):
            continue
        key = f"{item.get('category')}:{item.get('skill_name') or '?'}"
        repeats[key] = int(repeats.get(key) or 0) + 1
    out["tool_call_repeats"] = {
        k: v for k, v in sorted(repeats.items(), key=lambda kv: (-kv[1], kv[0])) if v >= 2
    }
    return out


def summarize_tool_call_ledger(facts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    facts = dict(facts or {})
    ledger = [x for x in (facts.get("tool_call_ledger") or []) if isinstance(x, dict)]
    counts = dict(facts.get("tool_call_category_counts") or {})
    repeats = dict(facts.get("tool_call_repeats") or {})
    last_valid = None
    for item in reversed(ledger):
        if str(item.get("status") or "").lower() in {"succeeded", "success", "ok"}:
            if str(item.get("category") or "") in {"discovery", "business"}:
                last_valid = item
                break
    top_repeats = [
        f"{k}×{v}" for k, v in list(repeats.items())[:5]
    ]
    parts = []
    if counts:
        parts.append(
            "分类 "
            + ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        )
    if top_repeats:
        parts.append("重复 " + "；".join(top_repeats))
    if last_valid:
        parts.append(
            "最近有效 "
            f"{last_valid.get('category')}/{last_valid.get('skill_name')}: "
            f"{(last_valid.get('summary') or last_valid.get('command') or '')[:80]}"
        )
    prep_n = int(counts.get("tool_prep") or 0) + sum(
        1
        for x in ledger
        if str(x.get("skill_name") or "") == "read_skill_content"
        and str(x.get("category") or "") != "tool_prep"
    )
    business_n = int(counts.get("business") or 0) + int(
        counts.get("discovery") or 0
    )
    if prep_n or business_n:
        parts.append(
            f"业务/发现证据 {business_n}；准备类（Skill说明等）{prep_n}（不计业务检查点）"
        )
    return {
        "text": "；".join(parts) if parts else "尚无调用分类台账",
        "category_counts": counts,
        "business_or_discovery_count": business_n,
        "prep_count": prep_n,
        "repeats": repeats,
        "last_valid": last_valid,
        "ledger_tail": ledger[-8:],
    }


def blocker_priority(code: str) -> int:
    return int(_ROOT_CAUSE_PRIORITY.get(str(code or ""), 50))


def promote_block_decision(task, decision: Dict[str, Any]) -> Dict[str, Any]:
    """无进展/停滞若其实缺下一阶段 Skill，提升为可操作的授权根因，并保留停止条件。"""
    if not decision:
        return decision
    code = str(decision.get("blocker_code") or "")
    if code not in {
        "no_business_progress_threshold",
        "fetch_conditions_stall",
    }:
        return decision
    stage = str(getattr(task, "current_stage", "") or "")
    target = "check_executable" if stage in {"fetch_conditions", ""} else stage
    missing = missing_skills_for_stage(task, target) or missing_skills_for_stage(
        task, "check_executable"
    )
    if not missing:
        return decision
    skill = str(missing[0] or "").strip()
    if not skill:
        return decision
    out = dict(decision)
    out["blocker_code"] = "waiting_skill_authorization"
    out["wait_kind"] = "waiting_skill_authorization"
    out["skill_name"] = skill
    out["stop_condition"] = code
    out["root_cause"] = "waiting_skill_authorization"
    out["reasons"] = [
        f"停止条件：{code}（工具调用持续无业务进展，已停止继续烧预算）。",
        f"根因：Skill「{skill}」未授权，无法转入 {target or '下一阶段'}。",
    ] + [str(r) for r in (decision.get("reasons") or [])[:2] if r]
    out["recovery"] = (
        f"先 request_tool_expansion(skill_name={skill}) 获批后再续跑；"
        "单发「继续」不会放行。未切到下一阶段、未产生业务证据前不算恢复。"
    )
    acceptance = dict(out.get("acceptance") or {})
    acceptance["root_cause"] = "waiting_skill_authorization"
    acceptance["stop_condition"] = code
    acceptance["unique_blocker_code"] = "waiting_skill_authorization"
    acceptance["blockers"] = [
        {
            "blocker_code": "waiting_skill_authorization",
            "wait_kind": "waiting_skill_authorization",
            "role": "root_cause",
            "skill_name": skill,
            "step": stage or "tool_prep",
            "missing_skills": list(missing),
        },
        {
            "blocker_code": code,
            "wait_kind": code,
            "role": "stop_condition",
            "step": stage or "tool_prep",
        },
    ]
    out["acceptance"] = acceptance
    return out


def attach_related_stop_condition(
    task, stop_code: str, decision: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """已有更高优先级根因时，只挂接停止条件，不覆盖 unique_blocker。"""
    if task is None:
        return {"action": "none"}
    code = str(stop_code or "").strip()
    if not code:
        return {"action": "none"}
    facts = _facts(task)
    unique = dict(facts.get("unique_blocker") or {})
    root = str(unique.get("blocker_code") or "")
    related = [
        str(x)
        for x in (unique.get("related_stop_conditions") or [])
        if x
    ]
    if code not in related:
        related.append(code)
    unique["stop_condition"] = code
    unique["related_stop_conditions"] = related[:6]
    if decision:
        for r in decision.get("reasons") or []:
            reasons = list(unique.get("reasons") or [])
            text = str(r or "")
            if text and text not in reasons:
                reasons.append(text)
            unique["reasons"] = reasons[:8]
    facts["unique_blocker"] = unique
    _save_facts(task, facts)

    acc = dict(getattr(task, "acceptance", None) or {})
    acc["root_cause"] = root or acc.get("root_cause") or acc.get(
        "unique_blocker_code"
    )
    acc["stop_condition"] = code
    blockers = [
        b for b in (acc.get("blockers") or []) if isinstance(b, dict)
    ]
    if root and not any(
        str(b.get("blocker_code") or "") == root for b in blockers
    ):
        blockers.insert(
            0,
            {
                "blocker_code": root,
                "role": "root_cause",
                "wait_kind": unique.get("wait_kind") or root,
                "skill_name": unique.get("skill_name") or "",
                "step": str(getattr(task, "current_stage", "") or ""),
            },
        )
    if not any(str(b.get("blocker_code") or "") == code for b in blockers):
        blockers.append(
            {
                "blocker_code": code,
                "role": "stop_condition",
                "wait_kind": code,
                "step": str(getattr(task, "current_stage", "") or ""),
            }
        )
    else:
        for b in blockers:
            if str(b.get("blocker_code") or "") == code:
                b["role"] = b.get("role") or "stop_condition"
            if str(b.get("blocker_code") or "") == root:
                b["role"] = "root_cause"
    acc["blockers"] = blockers
    try:
        type(task).objects.filter(pk=task.pk).update(
            acceptance=acc, updated_at=timezone.now()
        )
        task.acceptance = acc
    except Exception:
        task.acceptance = acc
    return {
        "action": "attached_stop_condition",
        "status": "blocked",
        "blocker_code": root or code,
        "root_cause": root,
        "stop_condition": code,
        "acceptance": acc,
        "deduped": True,
    }


def failure_fingerprint(
    *,
    skill_name: str = "",
    command: str = "",
    error_code: str = "",
    summary: str = "",
) -> str:
    """同类失败指纹：skill + 规范化命令片段 + error_code/摘要头。"""
    cmd = " ".join((command or "").split())[:160]
    # 去掉易变的时间戳/随机串，保留选择器与动作语义
    cmd = re.sub(r"\b\d{10,}\b", "<n>", cmd)
    head = " ".join((summary or "").split())[:120]
    raw = f"{(skill_name or '').strip()}|{cmd}|{(error_code or '').strip()}|{head}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def browser_step_key(command: str = "") -> str:
    """同一浏览器步骤的稳定身份：方法 + 引号字面量。

    去掉注释、等待毫秒和截图文件名，避免「只改注释/截图名」重置 streak。
    点「新增」和选「单行文字」字面量不同，不算同一次调用。
    """
    cmd = command or ""
    cmd = re.sub(r"//.*?$", "", cmd, flags=re.M)
    cmd = re.sub(r"(?is)screenshot\s*\([^)]*\)", "screenshot()", cmd)
    cmd = re.sub(r"(?i)waitForTimeout\s*\(\s*\d+\s*\)", "wait()", cmd)
    methods = re.findall(
        r"\.(goto|click|dblclick|fill|press|check|uncheck|selectOption|"
        r"evaluate|locator|type|hover)\b",
        cmd,
        re.I,
    )
    literals = re.findall(r"""['"]([^'"\n]{1,48})['"]""", cmd)
    kept = []
    for item in literals:
        if re.fullmatch(r"\d+", item):
            continue
        if re.search(r"\.(png|jpe?g|webp)$", item, re.I):
            continue
        if "screenshot" in item.lower():
            continue
        kept.append(item)
        if len(kept) >= 12:
            break
    raw = ",".join(m.lower() for m in methods[:10]) + "|" + "|".join(kept)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def call_identity_fingerprint(*, skill_name: str = "", command: str = "") -> str:
    """相同工具调用身份：skill + action + 关键参数（不含易变时间戳）。

    浏览器探索脚本微差归并为动作桶，再叠加步骤字面量，
    避免换一段相似脚本重置 streak，也避免把填表的连续步骤收成同一次调用。
    """
    action = ""
    params = ""
    try:
        from orchestrator_integration.tool_result import command_action_param_summary

        meta = command_action_param_summary(command or "")
        action = str(meta.get("action") or "")
        params = str(meta.get("params") or "")
    except Exception:
        pass
    explore_bucket = ""
    try:
        from orchestrator_integration.goal_artifacts import explore_action_identity

        explore_bucket = explore_action_identity(
            skill_name=skill_name, command=command
        )
    except Exception:
        explore_bucket = ""
    cmd = " ".join((command or "").split())[:160]
    cmd = re.sub(r"\b\d{10,}\b", "<n>", cmd)
    if explore_bucket:
        # 探索类：动作桶 + 步骤字面量。同 URL 只改注释仍相同；换按钮文案则不同。
        raw = (
            f"{(skill_name or '').strip()}|explore|{explore_bucket}|"
            f"{browser_step_key(command)}"
        )
    else:
        raw = f"{(skill_name or '').strip()}|{action}|{params}|{cmd}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def evidence_progress_signature(facts: Optional[Dict[str, Any]]) -> str:
    """证据进展签名：检查点通过数、关键 operation_id、详情读取集合。

    签名不变 = 本轮无新增可验收证据（工具成功 ≠ 进展）。
    """
    import json

    facts = dict(facts or {})
    struct = (
        facts.get("structured_results")
        if isinstance(facts.get("structured_results"), dict)
        else {}
    )
    disc = (
        facts.get("discovery_evidence")
        if isinstance(facts.get("discovery_evidence"), dict)
        else {}
    )
    ckpt = (
        facts.get("checkpoint_evidence")
        if isinstance(facts.get("checkpoint_evidence"), dict)
        else {}
    )
    ckpt_status = {
        str(k): str((v or {}).get("status") or "")
        for k, v in ckpt.items()
        if isinstance(v, dict)
    }
    biz = (
        facts.get("business_artifacts")
        if isinstance(facts.get("business_artifacts"), dict)
        else {}
    )
    payload = {
        "checkpoint_passed": struct.get("checkpoint_passed"),
        "checkpoint_total": struct.get("checkpoint_total"),
        "modules_operation_id": disc.get("modules_operation_id")
        or struct.get("modules_operation_id")
        or "",
        "list_operation_id": disc.get("list_operation_id")
        or struct.get("list_operation_id")
        or "",
        "detail_operation_ids": list(
            disc.get("detail_operation_ids")
            or struct.get("detail_operation_ids")
            or []
        )[:20],
        "detail_reads": list(disc.get("detail_reads") or [])[:20],
        "list_query_ok": bool(disc.get("list_query_ok") or struct.get("list_query_ok")),
        "list_query_failed": bool(
            disc.get("list_query_failed") or struct.get("list_query_failed")
        ),
        "module_count": struct.get("module_count") or disc.get("module_list_total"),
        "case_count": struct.get("case_count") or disc.get("list_case_count_parsed"),
        "ckpt_status": ckpt_status,
        # 商品前台地址等目标产物：与工具 ok 分列
        "frontend_url": biz.get("frontend_url")
        or disc.get("frontend_url")
        or facts.get("frontend_url")
        or facts.get("product_url")
        or "",
        "matched_product": biz.get("matched_product") or {},
        "target_url_key": biz.get("target_url_key") or facts.get("target_url_key") or "",
        "entry_url": disc.get("entry_url") or facts.get("entry_url") or "",
        # 浏览器只读页态：FINAL_URL/TITLE/ROWS 入账后须推进签名，避免空转撞墙钟
        "last_page_url": disc.get("last_page_url") or "",
        "last_page_title": disc.get("last_page_title") or "",
        "last_page_rows": disc.get("last_page_rows"),
        "page_obs_n": len(list(disc.get("page_observations") or [])),
        # 查前站：销售站 -web 主机入账算证据进展，避免重复 KB 被当成 0 进展
        "storefront_web_hosts": list(disc.get("storefront_web_hosts") or [])[:20],
        "lookup_kb_search_count": int(facts.get("lookup_kb_search_count") or 0),
        # 平台写入成功条数：批量 add_testcase 应推进证据签名，避免墙钟误杀
        "platform_write_n": len(list(facts.get("platform_write_ops") or [])),
        "platform_write_tail": list(facts.get("platform_write_ops") or [])[-8:],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _parse_iso_ts(value: str = ""):
    from datetime import datetime as _dt

    text = str(value or "").strip()
    if not text:
        return None
    try:
        # Django/ISO：允许 Z
        return _dt.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        return None


def _case_execution_facts(facts: Optional[Dict[str, Any]]) -> bool:
    """看门狗没有 task 对象时，用事实判断是不是在执行已列出的功能用例。"""
    fx = dict(facts or {})
    if fx.get("readonly_verify") or fx.get("forbid_case_execution"):
        return False
    return discovery_cases_ready(fx)


def _executed_case_count(facts: Optional[Dict[str, Any]]) -> int:
    fx = dict(facts or {})
    disc = dict(fx.get("discovery_evidence") or {})
    ids = list(disc.get("executed_case_ids") or [])
    ledger = fx.get("execute_ledger")
    if isinstance(ledger, dict):
        for cid in ledger.get("completed_case_ids") or []:
            if cid not in (None, "") and cid not in ids:
                ids.append(cid)
    return len({str(x) for x in ids if x not in (None, "")})


def _login_left_login_page(blob: str) -> bool:
    text = blob or ""
    if not _BACKEND_AFTER_LOGIN_RE.search(text):
        return False
    urls = re.findall(r"https?://[^\s\"']+", text)
    if urls and all(_LOGIN_PAGE_RE.search(u) for u in urls):
        return False
    if _LOGIN_PAGE_RE.search(text) and not _BACKEND_AFTER_LOGIN_RE.search(text):
        return False
    return True


def _row_action_stalled(command: str, summary: str) -> bool:
    if not _ROW_ACTION_RE.search(command or ""):
        return False
    blob = f"{command or ''}\n{summary or ''}"
    if _PREVIEW_PROGRESS_RE.search(blob):
        return False
    if re.search(r"iframe", blob, re.I) and re.search(r"预览", blob):
        return False
    return bool(_ROW_STALL_PAGE_RE.search(blob))


def _case_coverage_or_login_progressed(
    facts: Optional[Dict[str, Any]],
    *,
    skill_name: str = "",
    command: str = "",
    status: str = "",
    summary: str = "",
) -> bool:
    """pending 场景下：仅用例入账 / 平台执行成功 / 登录 helper 才算业务进展。"""
    st = (status or "").lower()
    if st not in {"succeeded", "ok", "passed", "skipped"}:
        return False
    cmd = command or ""
    low = f"{skill_name or ''}\n{cmd}\n{summary or ''}".lower()
    blob = f"{cmd}\n{summary or ''}"
    if _row_action_stalled(cmd, summary or ""):
        return False
    if _login_left_login_page(blob):
        return True
    if (
        (_LOGIN_HINT_RE.search(cmd) or _LOGIN_HINT_RE.search(summary or ""))
        and not _LOGIN_PAGE_RE.search(summary or "")
    ):
        return True
    if _PREVIEW_PROGRESS_RE.search(summary or "") or _PREVIEW_PROGRESS_RE.search(
        blob
    ):
        return True
    if re.search(r"(?i)execute_testcase|run_testcase|batch_run", cmd):
        return True
    if _command_has_case_binding(cmd) and re.search(
        r"(?i)\b(?:JUDGE_|ASSERT_|STEP_PASS|business_check|CASE_)",
        summary or "",
    ):
        return True
    # absorb 后 executed 计数已升（由调用方保证 facts 已同步）
    try:
        from orchestrator_integration.execute_flow_guard import extract_executed_case_ids

        found = extract_executed_case_ids(cmd, summary or "")
        if found:
            return True
    except Exception:
        pass
    # 覆盖计数相对任务 facts 里的「本轮前」无法直接比；用 completed 非空+本命令绑定
    if _command_has_case_binding(cmd) and _executed_case_count(facts) > 0:
        # 有绑定且已有入账：仍要求本轮 summary/command 体现执行，避免纯 goto 清零
        if re.search(
            r"(?i)execute_testcase|JUDGE_|ASSERT_|STEP_PASS|截图入账|case_pass",
            low,
        ):
            return True
    return False


def evaluate_no_evidence_progress_watchdog(
    facts: Dict[str, Any],
    *,
    skill_name: str = "",
    command: str = "",
    category: str = "",
) -> Dict[str, Any]:
    """按实际无进展判定：同调用无新证据 / 墙钟无进展 → 终止本轮。

    不增加预算或授权限制；只根据证据签名与墙钟时间。
    """
    out = dict(facts or {})
    now = timezone.now()
    sig = evidence_progress_signature(out)
    call_fp = call_identity_fingerprint(skill_name=skill_name, command=command)
    prev_sig = str(out.get("last_evidence_signature") or "")
    last_at = _parse_iso_ts(str(out.get("last_evidence_progress_at") or ""))
    tools_since_ev = int(out.get("tools_since_evidence_progress") or 0)

    progressed = bool(sig) and sig != prev_sig
    if not prev_sig:
        # 首次建立基线：记签名与时间，不记为「进展突破」
        out["last_evidence_signature"] = sig
        out["last_evidence_progress_at"] = now.isoformat()
        out["tools_since_evidence_progress"] = 0
        out["same_call_no_evidence"] = {
            "fingerprint": call_fp,
            "streak": 1 if category != "tool_prep" else 0,
            "skill_name": skill_name,
            "command": (command or "")[:160],
            "evidence_signature": sig,
            "updated_at": now.isoformat(),
        }
        return {
            "facts": out,
            "block": False,
            "progressed": False,
            "baseline": True,
            "evidence_signature": sig,
        }

    if progressed:
        out["last_evidence_signature"] = sig
        out["last_evidence_progress_at"] = now.isoformat()
        out["tools_since_evidence_progress"] = 0
        out["same_call_no_evidence"] = {
            "fingerprint": call_fp,
            "streak": 0,
            "skill_name": skill_name,
            "command": (command or "")[:160],
            "evidence_signature": sig,
            "updated_at": now.isoformat(),
        }
        return {
            "facts": out,
            "block": False,
            "progressed": True,
            "evidence_signature": sig,
        }

    # 无新证据
    if category != "tool_prep":
        tools_since_ev += 1
    out["tools_since_evidence_progress"] = tools_since_ev

    same = dict(out.get("same_call_no_evidence") or {})
    if category == "tool_prep":
        # 准备类不累计同调用 streak，但仍走墙钟
        pass
    elif same.get("fingerprint") == call_fp and same.get("evidence_signature") == sig:
        streak = int(same.get("streak") or 0) + 1
        same.update(
            {
                "streak": streak,
                "skill_name": skill_name,
                "command": (command or "")[:160],
                "updated_at": now.isoformat(),
            }
        )
    else:
        streak = 1
        same = {
            "fingerprint": call_fp,
            "streak": streak,
            "skill_name": skill_name,
            "command": (command or "")[:160],
            "evidence_signature": sig,
            "updated_at": now.isoformat(),
        }
    out["same_call_no_evidence"] = same
    streak = int(same.get("streak") or 0)

    wall_seconds = 0.0
    if last_at is not None:
        try:
            if timezone.is_naive(last_at):
                last_at = timezone.make_aware(last_at, timezone.get_current_timezone())
            wall_seconds = max(0.0, (now - last_at).total_seconds())
        except Exception:
            wall_seconds = 0.0
    out["no_progress_wall_seconds"] = int(wall_seconds)

    ledger_sum = summarize_tool_call_ledger(out)
    wall_limit = (
        CASE_EXEC_NO_PROGRESS_WALL_SECONDS
        if _case_execution_facts(out)
        else NO_PROGRESS_WALL_SECONDS
    )
    if streak >= SAME_CALL_NO_EVIDENCE_LIMIT:
        return {
            "facts": out,
            "block": True,
            "blocker_code": "no_evidence_progress",
            "wait_kind": "same_call_no_evidence",
            "stop_condition": "same_call_no_evidence",
            "reasons": [
                f"相同工具调用已连续 {streak} 次且未新增检查点证据"
                f"（上限 {SAME_CALL_NO_EVIDENCE_LIMIT}）；工具成功 ≠ 证据进展。",
                f"skill={skill_name or '?'} call_fp={call_fp} evidence_sig={sig}",
                f"调用台账：{ledger_sum.get('text') or '无'}",
            ],
            "recovery": (
                "停止原样重复该工具调用；更换 action/参数或补齐缺失检查点证据后发送「继续」。"
                "任务卡与对话以本阻塞终态为准。"
            ),
            "tool_call_summary": ledger_sum,
            "loop_guard": loop_guard_config_snapshot(),
            "evidence_signature": sig,
            "same_call_streak": streak,
            "wall_seconds": int(wall_seconds),
        }

    if (
        wall_seconds >= wall_limit
        and tools_since_ev >= NO_PROGRESS_WALL_MIN_TOOLS
    ):
        return {
            "facts": out,
            "block": True,
            "blocker_code": "no_evidence_progress",
            "wait_kind": "no_progress_wall_clock",
            "stop_condition": "no_progress_wall_clock",
            "reasons": [
                f"自上次证据进展起已过 {int(wall_seconds)} 秒"
                f"（阈值 {wall_limit}s），期间非准备类调用 "
                f"{tools_since_ev} 次仍无新增可验收证据。",
                f"evidence_sig={sig}；最近调用 skill={skill_name or '?'}",
                f"调用台账：{ledger_sum.get('text') or '无'}",
            ],
            "recovery": (
                "本轮已由无进展看门狗终止；核对任务卡证据台账后更换策略再「继续」。"
                "禁止在无新证据时重复同一调用烧时间。"
            ),
            "tool_call_summary": ledger_sum,
            "loop_guard": loop_guard_config_snapshot(),
            "evidence_signature": sig,
            "same_call_streak": streak,
            "wall_seconds": int(wall_seconds),
        }

    return {
        "facts": out,
        "block": False,
        "progressed": False,
        "evidence_signature": sig,
        "same_call_streak": streak,
        "wall_seconds": int(wall_seconds),
        "tools_since_evidence_progress": tools_since_ev,
    }


def _facts(task) -> Dict[str, Any]:
    return dict(getattr(task, "facts", None) or {})


def discovery_cases_ready(facts: Optional[Dict[str, Any]] = None) -> bool:
    """执行区：用例列表已入账（≠ 检查点通过，但足以停止枚举模块）。"""
    fx = dict(facts or {})
    disc = fx.get("discovery_evidence") if isinstance(fx.get("discovery_evidence"), dict) else {}
    struct = (
        fx.get("structured_results")
        if isinstance(fx.get("structured_results"), dict)
        else {}
    )
    ids = (
        list(disc.get("list_case_ids") or [])
        or list(disc.get("case_ids") or [])
        or list(struct.get("case_ids") or [])
    )
    failed = bool(disc.get("list_query_failed") or struct.get("list_query_failed"))
    ok = bool(disc.get("list_query_ok") or struct.get("list_query_ok"))
    # 成功列表的 operation_id 与用例 ID 已入账时，即使标志被旁路失败清掉，也视为已查到用例。
    if not ok and not failed and ids:
        ok = bool(disc.get("list_operation_id") or struct.get("list_operation_id"))
    return bool(ok and ids)


def allow_browser_evidence_after_progress_threshold(
    task,
    *,
    skill_name: str = "",
    command: str = "",
) -> bool:
    """知识库发现烧满无进展阈值后，仍允许一次浏览器取证。

    阈值用于拦住继续 knowledge_search / 空转；第一次 page.goto 或浏览器脚本
    正是恢复文案要求的检查点证据，不得在脚本执行前被同一阈值掐死。
    已有页面观察、业务步已推进、或本宽限已用过，则不再放行。
    """
    if task is None:
        return False
    facts = _facts(task)
    if facts.get("progress_threshold_browser_grace_used"):
        return False
    budget = dict(getattr(task, "budget", None) or {})
    if int(budget.get("completed_business_steps") or 0) > 0:
        return False
    disc = (
        facts.get("discovery_evidence")
        if isinstance(facts.get("discovery_evidence"), dict)
        else {}
    )
    if disc.get("page_observations") or disc.get("last_page_url") or facts.get("page_ok"):
        return False
    if classify_tool_call(skill_name=skill_name, command=command) == "tool_prep":
        return False
    name = (skill_name or "").strip().lower()
    cmd = command or ""
    if name in {"playwright-skill", "playwright-cli", "browser-use"}:
        return True
    return bool(
        re.search(
            r"(?i)page\.goto|page\.click|page\.screenshot|browser_plan",
            cmd,
        )
    )


def mark_browser_evidence_grace_used(task) -> None:
    if task is None:
        return
    facts = _facts(task)
    facts["progress_threshold_browser_grace_used"] = True
    _save_facts(task, facts)


def _nonprep_tool_actions(task, facts: Optional[Dict[str, Any]] = None) -> int:
    """总工具次数减去已登记准备类次数。"""
    fx = facts if isinstance(facts, dict) else _facts(task)
    budget = dict(getattr(task, "budget", None) or {})
    used = int(budget.get("used_tool_actions") or 0)
    prep = int(fx.get("prep_tool_calls") or 0)
    return max(0, used - prep)


def snapshot_progress_window(
    task,
    facts: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """把当前非准备类累计记为新窗口基线。

    续跑清粘滞、阶段推进、断言进展都会把 tools_since 归零，但
    used_tool_actions 是任务总预算，不能回退。若不记基线，兜底度量
    仍等于历史累计，下一工具会立刻再次触发 no_business_progress_threshold。
    """
    out = dict(facts) if isinstance(facts, dict) else _facts(task)
    out["progress_nonprep_baseline"] = _nonprep_tool_actions(task, out)
    return out


def used_non_prep_in_progress_window(
    task,
    facts: Optional[Dict[str, Any]] = None,
) -> int:
    """自上次进展窗口重置以来的非准备类工具次数。"""
    fx = facts if isinstance(facts, dict) else _facts(task)
    baseline = int(fx.get("progress_nonprep_baseline") or 0)
    return max(0, _nonprep_tool_actions(task, fx) - baseline)


def effective_tools_without_business_progress(task) -> int:
    """无业务进展时的非准备类工具消耗。

    优先用 tools_since_business_progress（已排除 tool_prep）；
    兜底用本窗口内 used_tool_actions 减去 prep 与窗口基线，
    避免续跑清零后又被历史累计立刻顶回阈值。
    用例列表已入账后：只用自入账起的 tools_since，避免历史 discovery 枚举烧尽阈值。
    """
    facts = _facts(task)
    tools_since = int(facts.get("tools_since_business_progress") or 0)
    budget = dict(getattr(task, "budget", None) or {})
    biz_done = int(budget.get("completed_business_steps") or 0)
    used_non_prep = used_non_prep_in_progress_window(task, facts)
    if discovery_cases_ready(facts):
        return tools_since
    if biz_done <= 0:
        return max(tools_since, used_non_prep)
    return tools_since


def _save_facts(task, facts: Dict[str, Any]) -> None:
    """持久化 facts；SQLite locked 时重试，禁止吞掉 OperationalError 污染外层 atomic。"""
    import time

    from django.db import OperationalError, close_old_connections, connection, transaction

    task.facts = facts
    last_exc: Optional[BaseException] = None
    manager = getattr(type(task), "objects", None)
    for attempt in range(6):
        try:
            if getattr(connection, "needs_rollback", False):
                try:
                    transaction.rollback()
                except Exception:
                    close_old_connections()
            if manager is not None and hasattr(manager, "filter"):
                manager.filter(pk=task.pk).update(
                    facts=facts, updated_at=timezone.now()
                )
            elif hasattr(task, "save"):
                # 测试替身 / 非 ORM 任务：直接 save
                task.save(update_fields=["facts"])
            return
        except OperationalError as exc:
            last_exc = exc
            msg = str(exc).lower()
            if (
                "locked" not in msg
                and "busy" not in msg
                and "closed database" not in msg
            ):
                raise
            try:
                if getattr(connection, "needs_rollback", False):
                    transaction.rollback()
            except Exception:
                pass
            close_old_connections()
            try:
                connection.ensure_connection()
            except Exception:
                pass
            time.sleep(0.08 * (attempt + 1))
        except Exception as exc:
            # 外层 atomic 已被锁污染 / 连接被 Daphne 关掉：尽量重开再试
            msg = str(exc).lower()
            if (
                "can't execute queries until the end" in msg
                or "current transaction is no longer usable" in msg
                or "closed database" in msg
            ):
                last_exc = exc
                try:
                    transaction.rollback()
                except Exception:
                    pass
                close_old_connections()
                try:
                    connection.ensure_connection()
                except Exception:
                    pass
                time.sleep(0.08 * (attempt + 1))
                continue
            raise
    if last_exc is not None:
        raise last_exc


def browser_timeout_reconcile_hint(skill_name: str = "") -> str:
    name = (skill_name or "").strip()
    if name not in _BROWSER_SKILLS:
        return ""
    return (
        "超时结果未确认：请用持久会话执行只读核对（page_info / 当前 URL / 截图），"
        "确认页面或操作状态后再决定是否重试；"
        "结果未确认前，禁止重复点击、提交、加购、上传等有副作用动作。"
    )


def enhance_reconcile_for_browser(
    plan: Dict[str, Any],
    *,
    skill_name: str = "",
) -> Dict[str, Any]:
    """在已有核对计划上补充浏览器持久会话指引。"""
    out = dict(plan or {})
    hint = browser_timeout_reconcile_hint(skill_name)
    if not hint:
        return out
    if out.get("must_reconcile"):
        prev = str(out.get("hint") or "")
        if "持久会话" not in prev:
            out["hint"] = f"{prev} {hint}".strip() if prev else hint
        out["reconcile_action"] = out.get("reconcile_action") or "persistent_session_inspect"
        out["allow_replay"] = False
    return out


_TIMEOUT_WRITE_MARKERS = (
    "fill(",
    ".fill",
    "type(",
    "press(",
    "setinputfiles",
    "set_input_files",
    "submit",
    "checkout",
    "add_to_cart",
    "create_",
    "update_",
    "delete_",
    "publish",
    "upload",
    "execute_testcase",
    "request.post",
)


def _timeout_may_have_written(command: str) -> bool:
    """只读搜索或普通点击超时不必单独插一轮对账。填写、提交、保存才强制核对。"""
    blob = (command or "").lower()
    return any(marker in blob for marker in _TIMEOUT_WRITE_MARKERS)


def note_tool_outcome(
    task,
    *,
    skill_name: str = "",
    command: str = "",
    status: str = "",
    error_code: str = "",
    summary: str = "",
    advanced_stage: bool = False,
    operation_id: str = "",
    retryable: Optional[bool] = None,
) -> Dict[str, Any]:
    """记录工具结果指纹与无进展计数；必要时返回应阻塞原因。"""
    if task is None:
        return {"ok": True}
    facts = _facts(task)
    st = (status or "").lower()
    code = (error_code or "").strip()
    is_fail = st in {"failed", "unknown", "error", "blocked"} or bool(code)
    # 平台执行器缺失：切 playwright，勿记 identical/assertion 硬停机
    if is_fail:
        try:
            from orchestrator_integration.execute_flow_guard import (
                is_platform_execute_command,
                looks_like_platform_executor_unavailable,
                switch_executor_channel_to_playwright,
            )

            _fail_blob = f"{summary or ''}\n{code}"
            if is_platform_execute_command(command or "") and (
                looks_like_platform_executor_unavailable(_fail_blob)
            ):
                facts = switch_executor_channel_to_playwright(
                    facts, reason="actuator_missing_runtime"
                )
                facts["identical_failure"] = {}
                # 通道软切不是业务验收通过，清掉 sticky passed 避免 STREAM_END 误报
                if str(facts.get("business_check_status") or "") == "passed":
                    facts["business_check_status"] = "pending"
                _ub = dict(facts.get("unique_blocker") or {})
                if str(_ub.get("blocker_code") or "") in {
                    "assertion_failed",
                    "identical_failure_cap",
                    "platform_executor_unavailable",
                }:
                    facts.pop("unique_blocker", None)
                    facts["halt_agent_loop"] = False
                    facts.pop("halt_agent_loop_reason", None)
                _save_facts(task, facts)
                return {
                    "ok": True,
                    "block": False,
                    "soft_channel_switch": True,
                    "prefer": "playwright-skill",
                    "reasons": [
                        "平台执行器不可用（无执行器/websocket），"
                        "已切换 playwright；勿原样重试 execute_testcase。"
                    ],
                }
        except Exception:
            pass
    fp = failure_fingerprint(
        skill_name=skill_name,
        command=command,
        error_code=code or st,
        summary=summary,
    )

    stage_now = str(getattr(task, "current_stage", "") or "")
    category = classify_tool_call(skill_name=skill_name, command=command)
    facts = append_tool_call_ledger(
        facts,
        skill_name=skill_name,
        command=command,
        status=st,
        category=category,
        summary=summary,
        operation_id=operation_id,
        error_code=code,
        retryable=retryable,
    )
    # 业务阶段推进则清零无进展与同类失败 streak
    if advanced_stage:
        facts["identical_failure"] = {}
        facts["tools_since_business_progress"] = 0
        facts["tools_since_stage_progress"] = 0
        facts["prep_tool_calls"] = 0
        facts["stage_at_last_progress"] = stage_now
        facts["tools_since_evidence_progress"] = 0
        facts["last_evidence_signature"] = evidence_progress_signature(facts)
        facts["last_evidence_progress_at"] = timezone.now().isoformat()
        facts["same_call_no_evidence"] = {}
        facts = reset_case_tool_counters(facts)
        _clear_pending_timeout_if_matched(
            facts,
            command=command or "",
            summary=summary or "",
            status=st,
        )
        facts = snapshot_progress_window(task, facts)
        _save_facts(task, facts)
        return {"ok": True, "cleared": True, "category": category}

    # 用例列表刚入账：清零无进展计数，给执行/登录留预算
    cases_ready = discovery_cases_ready(facts)
    if cases_ready and not facts.get("discovery_cases_progress_cleared"):
        facts["tools_since_business_progress"] = 0
        facts["tools_since_stage_progress"] = 0
        facts["discovery_cases_progress_cleared"] = True
        facts["discovery_cases_ready_at"] = timezone.now().isoformat()
        facts = snapshot_progress_window(task, facts)

    # 超时后只读核对：按准备类计，不烧业务无进展阈值
    reconcile_read = bool(
        facts.get("pending_timeout_reconcile")
        and _is_timeout_reconcile_read(command or "")
    )
    # 用例已入账后的继续枚举（get_modules/get_testcases）：不烧阈值。
    # run_cases+pending 时 discovery/probe 必须烧计数，禁止廉价空转。
    _run_pending = False
    try:
        from orchestrator_integration.execute_step_ledger import (
            run_cases_pending_active,
        )

        _run_pending = run_cases_pending_active(facts)
    except Exception:
        _run_pending = False
    freeze_discovery = bool(
        cases_ready and category == "discovery" and not _run_pending
    )

    # 准备类（读说明/扩权）与发现/业务分计数，避免准备空转冒充业务无进展
    if category == "tool_prep" or reconcile_read:
        if category == "tool_prep":
            prep_tools = int(facts.get("prep_tool_calls") or 0) + 1
            facts["prep_tool_calls"] = prep_tools
        else:
            prep_tools = int(facts.get("prep_tool_calls") or 0)
        tools_since = int(facts.get("tools_since_business_progress") or 0)
        stage_tools = int(facts.get("tools_since_stage_progress") or 0)
    elif freeze_discovery:
        # 有用例后禁止靠多模块枚举烧尽阈值；计数冻结
        tools_since = int(facts.get("tools_since_business_progress") or 0)
        stage_tools = int(facts.get("tools_since_stage_progress") or 0)
        prep_tools = int(facts.get("prep_tool_calls") or 0)
        facts["discovery_post_cases_frozen"] = int(
            facts.get("discovery_post_cases_frozen") or 0
        ) + 1
    else:
        tools_since = int(facts.get("tools_since_business_progress") or 0) + 1
        facts["tools_since_business_progress"] = tools_since
        stage_at = str(facts.get("stage_at_last_progress") or stage_now)
        if stage_at != stage_now:
            facts["tools_since_stage_progress"] = 1
            facts["stage_at_last_progress"] = stage_now
        else:
            facts["tools_since_stage_progress"] = int(
                facts.get("tools_since_stage_progress") or 0
            ) + 1
        stage_tools = int(facts.get("tools_since_stage_progress") or 0)
        prep_tools = int(facts.get("prep_tool_calls") or 0)

    # pending 下累计单用例工具数 / 无入账探针数（prep 不计）
    if (
        _run_pending
        and category not in {"tool_prep"}
        and not reconcile_read
        and not freeze_discovery
    ):
        facts["tools_on_current_case"] = int(
            facts.get("tools_on_current_case") or 0
        ) + 1
        if category == "probe":
            facts["probe_without_case_completion"] = int(
                facts.get("probe_without_case_completion") or 0
            ) + 1
        elif category == "business" and st in {
            "succeeded",
            "ok",
            "passed",
        }:
            # 真实 UI/业务步成功：清零「连续探针」 streak，避免填表保存后
            # 再 dump 控件就被 probe 帽误杀（用例入账前的中段执行）
            facts["probe_without_case_completion"] = 0

    budget = dict(getattr(task, "budget", None) or {})
    biz_done = int(budget.get("completed_business_steps") or 0)
    # 无进展度量：只用非准备类计数；本窗口 used 扣 prep 后作兜底
    used_non_prep = used_non_prep_in_progress_window(task, facts)
    if cases_ready:
        progress_metric = tools_since
    else:
        progress_metric = max(
            tools_since,
            used_non_prep if biz_done <= 0 else tools_since,
        )

    if is_fail:
        prev = dict(facts.get("identical_failure") or {})
        if prev.get("fingerprint") == fp:
            streak = int(prev.get("streak") or 0) + 1
        else:
            streak = 1
        facts["identical_failure"] = {
            "fingerprint": fp,
            "streak": streak,
            "skill_name": skill_name,
            "error_code": code or st,
            "summary": (summary or "")[:240],
            "operation_id": (operation_id or "")[:64],
            "command": (command or "")[:160],
            "retryable": retryable,
            "updated_at": timezone.now().isoformat(),
        }
        # 用例列表连续业务拒绝：专用阻塞码，供终态与报告对齐
        if (
            code == "business_rejected"
            and re.search(r"(?i)get_testcases|list_testcases", command or "")
        ):
            disc = dict(facts.get("discovery_evidence") or {})
            prior_list_ok = bool(
                disc.get("list_query_ok")
                and disc.get("list_operation_id")
                and (disc.get("list_case_ids") or disc.get("list_empty_confirmed"))
            )
            # 已有成功列表时，后续 get_testcases 拒绝不得反写成功台账
            if prior_list_ok:
                fails = list(disc.get("list_recount_failures") or [])
                fails.append(
                    {
                        "operation_id": operation_id,
                        "error_code": code,
                        "summary": "已有成功用例列表，本次拒绝不反写",
                        "command": (command or "")[:160],
                        "at": timezone.now().isoformat(),
                    }
                )
                disc["list_recount_failures"] = fails[-10:]
                disc["list_recount_failed"] = True
                disc["list_query_failed"] = False
                facts["discovery_evidence"] = disc
            else:
                disc["list_query_failed"] = True
                disc["list_query_ok"] = False
                if operation_id:
                    disc["list_failed_operation_id"] = operation_id
                fails = list(disc.get("list_query_failures") or [])
                fails.append(
                    {
                        "operation_id": operation_id,
                        "error_code": code,
                        "summary": (summary or "")[:240],
                        "command": (command or "")[:160],
                        "at": timezone.now().isoformat(),
                    }
                )
                disc["list_query_failures"] = fails[-10:]
                facts["discovery_evidence"] = disc
        # 超时/未知：标记必须先核对（结果未知 ≠ 已确认失败/成功）
        if st == "unknown" or code == "timeout_unknown" or _TIMEOUT_RE.search(
            summary or ""
        ):
            from orchestrator_integration.resume_execution import (
                is_side_effect_command,
            )

            side_effect = is_side_effect_command(skill_name or "", command or "")
            wrote = _timeout_may_have_written(command or "")
            if wrote:
                object_ids, hosts = _reconcile_identity(command or "")
                facts["pending_timeout_reconcile"] = {
                    "skill_name": skill_name,
                    "fingerprint": fp,
                    "result_status": "unknown",
                    "side_effect_unknown": bool(side_effect),
                    "command_preview": (command or "")[:240],
                    "object_id": next(iter(object_ids), ""),
                    "url": next(iter(hosts), ""),
                    "operation_id": (operation_id or "")[:64],
                    "updated_at": timezone.now().isoformat(),
                    "hint": browser_timeout_reconcile_hint(skill_name)
                    or "超时结果先核对，禁止盲目重放副作用动作。",
                }
            else:
                facts.pop("pending_timeout_reconcile", None)
        _save_facts(task, facts)
        from orchestrator_integration.execute_flow_guard import (
            is_recoverable_cli_param_error,
        )

        paramish = is_recoverable_cli_param_error(
            "\n".join(part for part in (summary, command) if part)
        )
        # 参数错误至少给模型两轮自愈；第三次仍相同才熔断。
        failure_limit = 3 if paramish else MAX_IDENTICAL_FAILURES
        if streak >= failure_limit:
            list_reject = bool(
                code == "business_rejected"
                and re.search(r"(?i)get_testcases|list_testcases", command or "")
            )
            block_code = (
                "list_query_failed" if list_reject else "identical_failure_cap"
            )
            return {
                "ok": False,
                "block": True,
                "blocker_code": block_code,
                "wait_kind": block_code,
                "reasons": [
                    f"同类失败已连续 {streak} 次（上限 {MAX_IDENTICAL_FAILURES}）："
                    f"skill={skill_name or '?'} code={code or st}",
                    (summary or "")[:240],
                    (
                        f"operation_id={operation_id}"
                        if operation_id
                        else "缺少可核对 operation_id"
                    ),
                ],
                "recovery": (
                    "停止原样重试；根据错误详情调整 action/参数或授权后再「继续」。"
                    "禁止对同一失败指纹盲目重复。"
                    if list_reject
                    else (
                        "停止当前循环并记录失败原因；恢复条件："
                        "先核对超时/选择器/环境后更换策略或缩小目标，"
                        "再发送「继续」。禁止对同一失败原样重试。"
                    )
                ),
                "tool_call_summary": summarize_tool_call_ledger(facts),
            }
    else:
        # 成功/跳过：打断同类失败链；平台写入成功清零无进展计数（批量 add_testcase 不算空转）
        facts["identical_failure"] = {}
        # 成功即清掉 identical_failure_cap 粘滞，否则下一步 astream 仍被掐成 awaiting_approval
        _ub_clear = dict(facts.get("unique_blocker") or {})
        if str(_ub_clear.get("blocker_code") or "") in {
            "identical_failure_cap",
            "list_query_failed",
        }:
            facts.pop("unique_blocker", None)
            facts["halt_agent_loop"] = False
            facts.pop("halt_agent_loop_reason", None)
            facts["identical_failure_cap_cleared_on_success"] = {
                "from": str(_ub_clear.get("blocker_code") or ""),
                "at": timezone.now().isoformat(),
                "skill": (skill_name or "")[:40],
            }
            try:
                acc = dict(getattr(task, "acceptance", None) or {})
                if str(acc.get("unique_blocker_code") or "") in {
                    "identical_failure_cap",
                    "list_query_failed",
                }:
                    acc["unique_blocker_code"] = ""
                    acc["root_cause"] = ""
                    acc.pop("recovery", None)
                    blockers = [
                        b
                        for b in (acc.get("blockers") or [])
                        if isinstance(b, dict)
                        and str(b.get("blocker_code") or "")
                        not in {"identical_failure_cap", "list_query_failed"}
                    ]
                    acc["blockers"] = blockers
                    task.acceptance = acc
                    type(task).objects.filter(pk=task.pk).update(
                        acceptance=acc,
                        status="running",
                        error_message="",
                        updated_at=timezone.now(),
                    )
                    task.status = "running"
                    task.error_message = ""
            except Exception:
                pass
        if st in {"succeeded", "success"}:
            _clear_pending_timeout_if_matched(
                facts,
                command=command or "",
                summary=summary or "",
                status=st,
            )
        if st == "succeeded" and (
            category == "business" and _PLATFORM_WRITE_CALL_RE.search(command or "")
        ):
            writes = list(facts.get("platform_write_ops") or [])
            writes.append(
                {
                    "skill_name": (skill_name or "")[:40],
                    "command": (command or "")[:120],
                    "summary": (summary or "")[:120],
                    "operation_id": (operation_id or "")[:64],
                    "at": timezone.now().isoformat(),
                }
            )
            facts["platform_write_ops"] = writes[-40:]
            try:
                from orchestrator_integration.execute_flow_guard import (
                    reconcile_platform_write_progress,
                )

                facts = reconcile_platform_write_progress(facts)
            except Exception:
                pass
            # 业务进度与落库台账对齐，避免文案 9/9 成功而卡面 0/1
            try:
                budget = dict(getattr(task, "budget", None) or {})
                struct = dict(facts.get("structured_results") or {})
                passed = int(struct.get("checkpoint_passed") or 0) or 1
                total = int(struct.get("checkpoint_total") or 0) or max(1, passed)
                budget["completed_business_steps"] = min(passed, total)
                budget["expected_business_steps"] = max(
                    int(budget.get("expected_business_steps") or 0), total
                )
                task.budget = budget
            except Exception:
                pass
            facts["tools_since_business_progress"] = 0
            facts["tools_since_stage_progress"] = 0
            facts = snapshot_progress_window(task, facts)
            tools_since = 0
            stage_tools = 0
            progress_metric = 0
        # Playwright 带 JUDGE_/ASSERT_/assertions 等检查点信号：清无进展计数
        # （含 probe 分类：摘要已有断言/预览证据时不得因分类丢失 login_ready）
        elif st == "succeeded" and category in {"business", "probe"} and re.search(
            r"(?i)\b(?:JUDGE_|ASSERT_|ENTRY_VISIBILITY|RES D0|RES C0|"
            r"business_check_passed[\"']?\s*[:=]\s*True)|"
            r"\"assertions\"\s*:\s*\[[^\]]*(?:\"passed\"\s*:\s*true)|"
            r"goods-preview\?id=\d+|TITLE:\s*(?:商品)?预览|/product/index/tkid/|"
            r"\"(?:title|page_title)\"\s*:\s*\"(?:商品)?预览\"",
            summary or "",
        ) and not _row_action_stalled(command or "", summary or ""):
            facts["tools_since_business_progress"] = 0
            facts["tools_since_stage_progress"] = 0
            facts["browser_assertion_progress_at"] = timezone.now().isoformat()
            facts = snapshot_progress_window(task, facts)
            tools_since = 0
            stage_tools = 0
            progress_metric = 0
            # 离开登录页的断言成功 → 清 session_login_required，推进 login_ready
            if not re.search(r"/login(?:/|$|\?|#)|#/login", summary or "", re.I):
                facts.pop("session_login_required", None)
                try:
                    from orchestrator_integration.execute_step_ledger import (
                        mark_login_ready,
                    )

                    facts = mark_login_ready(facts, ready=True)
                except Exception:
                    pass
        _save_facts(task, facts)

    # 已有唯一阻塞则不再叠加 stall / 无进展诊断
    if has_unique_blocker(task):
        return {
            "ok": False,
            "block": False,
            "already_blocked": True,
            "tools_since_business_progress": tools_since,
            "fingerprint": fp,
        }

    # 无进展看门狗：墙钟 + 同调用无新证据（优先于纯调用次数阈值）
    try:
        # 入账后刷新 structured_results，保证证据签名与任务卡同源
        from orchestrator_integration.execute_flow_guard import (
            sync_structured_results,
        )

        facts = sync_structured_results(facts)
    except Exception:
        pass
    wd = evaluate_no_evidence_progress_watchdog(
        facts,
        skill_name=skill_name,
        command=command,
        category=category,
    )
    facts = dict(wd.get("facts") or facts)
    # 执行功能用例空转计数：
    # - 有 pending：仅用例/登录真进展可清（页态变化不够）
    # - 无 pending：证据签名进展可清（登录/填表换 URL）
    try:
        if _is_case_execution_task(task, facts):
            try:
                from orchestrator_integration.execute_step_ledger import (
                    run_cases_pending_active as _rcp2,
                )

                pending_active = _rcp2(facts)
            except Exception:
                pending_active = False
            case_prog = _case_coverage_or_login_progressed(
                facts,
                skill_name=skill_name,
                command=command,
                status=st,
                summary=summary or "",
            )
            allow_clear = False
            if pending_active:
                allow_clear = case_prog
            elif wd.get("progressed") or case_prog:
                allow_clear = True
            if allow_clear:
                facts["tools_since_business_progress"] = 0
                facts["tools_since_stage_progress"] = 0
                facts = reset_case_tool_counters(facts)
                facts = snapshot_progress_window(task, facts)
                tools_since = 0
                stage_tools = 0
                progress_metric = 0
    except Exception:
        pass
    _save_facts(task, facts)

    # pending：单用例工具上限 / 无入账探针上限
    # platform_read 只读逛页补场景：不按 pending 批跑探针帽硬杀
    if _run_pending and not _playbook_skips_case_probe_cap(facts):
        tools_on_case = int(facts.get("tools_on_current_case") or 0)
        probes_n = int(facts.get("probe_without_case_completion") or 0)
        if tools_on_case >= TOOLS_PER_CASE_CAP:
            return promote_block_decision(
                task,
                {
                    "ok": False,
                    "block": True,
                    "blocker_code": "tools_per_case_cap",
                    "wait_kind": "tools_per_case_cap",
                    "stop_condition": "tools_per_case_cap",
                    "reasons": [
                        f"当前队首用例已连续 {tools_on_case} 次工具调用"
                        f"（上限 {TOOLS_PER_CASE_CAP}），仍无入账进展。",
                        f"调用台账：{summarize_tool_call_ledger(facts).get('text') or '无'}",
                    ],
                    "recovery": (
                        "停止对本条空转；入账本条或换策略执行队首，"
                        "再继续下一条。"
                    ),
                    "loop_guard": loop_guard_config_snapshot(),
                    "tool_call_summary": summarize_tool_call_ledger(facts),
                },
            )
        if (
            probes_n >= PROBE_WITHOUT_CASE_COMPLETION_CAP
            and category == "probe"
        ):
            return promote_block_decision(
                task,
                {
                    "ok": False,
                    "block": True,
                    "blocker_code": "probe_without_case_completion",
                    "wait_kind": "probe_without_case_completion",
                    "stop_condition": "probe_without_case_completion",
                    "reasons": [
                        f"pending 下已连续探针 {probes_n} 次仍无用例入账"
                        f"（上限 {PROBE_WITHOUT_CASE_COMPLETION_CAP}）。",
                        f"调用台账：{summarize_tool_call_ledger(facts).get('text') or '无'}",
                    ],
                    "recovery": (
                        "禁止纯 page.goto/探测；绑定队首 execute/断言并入账。"
                    ),
                    "loop_guard": loop_guard_config_snapshot(),
                    "tool_call_summary": summarize_tool_call_ledger(facts),
                },
            )

    if wd.get("block"):
        return promote_block_decision(
            task,
            {
                "ok": False,
                "block": True,
                "blocker_code": wd.get("blocker_code") or "no_evidence_progress",
                "wait_kind": wd.get("wait_kind") or "no_evidence_progress",
                "stop_condition": wd.get("stop_condition") or "no_evidence_progress",
                "reasons": list(wd.get("reasons") or []),
                "recovery": wd.get("recovery") or "",
                "loop_guard": wd.get("loop_guard") or loop_guard_config_snapshot(),
                "tool_call_summary": wd.get("tool_call_summary")
                or summarize_tool_call_ledger(facts),
                "acceptance": {
                    "ok": False,
                    "root_cause": "no_evidence_progress",
                    "stop_condition": wd.get("wait_kind") or "no_evidence_progress",
                    "structured_results": dict(
                        facts.get("structured_results") or {}
                    ),
                    "tool_call_summary": wd.get("tool_call_summary")
                    or summarize_tool_call_ledger(facts),
                    "same_call_no_evidence": dict(
                        facts.get("same_call_no_evidence") or {}
                    ),
                    "no_progress_wall_seconds": int(
                        facts.get("no_progress_wall_seconds") or 0
                    ),
                },
            },
        )

    stage = str(getattr(task, "current_stage", "") or "")
    ledger_sum = summarize_tool_call_ledger(facts)
    evidence_bit = ""
    try:
        from orchestrator_integration.execute_flow_guard import (
            summarize_discovery_evidence,
        )

        evidence_bit = str(
            (summarize_discovery_evidence(facts) or {}).get("text") or ""
        )
    except Exception:
        evidence_bit = ""

    # 准备类空转：读说明/扩权循环，尚未进入 get_modules/get_testcases
    if (
        category == "tool_prep"
        and int(facts.get("prep_tool_calls") or 0) >= PREP_STALL_TOOL_THRESHOLD
        and int(facts.get("tools_since_business_progress") or 0) <= 0
        and biz_done <= 0
    ):
        reasons = [
            f"准备/权限/读说明已连续 {facts.get('prep_tool_calls')} 次"
            f"（阈值 {PREP_STALL_TOOL_THRESHOLD}），仍无 get_modules/get_testcases 等发现动作。",
            f"调用台账：{ledger_sum.get('text') or '无'}",
        ]
        if evidence_bit:
            reasons.append(f"已入账发现：{evidence_bit}")
        return promote_block_decision(
            task,
            {
                "ok": False,
                "block": True,
                "blocker_code": "no_business_progress_threshold",
                "wait_kind": "prep_stall",
                "stop_condition": "prep_stall",
                "reasons": reasons,
                "recovery": (
                    "停止重复 read_skill_content；立刻执行 get_modules / get_testcases；"
                    "无 UiTestCase 时记录转浏览器实测并进入 run_or_browser。"
                ),
                "loop_guard": loop_guard_config_snapshot(),
                "tool_call_summary": ledger_sum,
            },
        )

    # 无业务进展（仅非准备类计数）
    if biz_done <= 0 and progress_metric >= NO_PROGRESS_TOOL_THRESHOLD:
        reasons = [
            f"非准备类工具已调用 {progress_metric} 次仍无业务检查点进展"
            f"（阈值 {NO_PROGRESS_TOOL_THRESHOLD}，来源 "
            f"execution_loop_control.NO_PROGRESS_TOOL_THRESHOLD）；"
            "工具成功 ≠ 检查点验收。",
            f"当前阶段「{stage or '(空)'}」未完成验收；"
            f"准备类调用 {int(facts.get('prep_tool_calls') or 0)} 次已分列计数。",
            f"调用台账：{ledger_sum.get('text') or '无'}",
        ]
        if evidence_bit:
            reasons.append(f"已入账发现（未等于检查点通过）：{evidence_bit}")
        return promote_block_decision(
            task,
            {
                "ok": False,
                "block": True,
                "blocker_code": "no_business_progress_threshold",
                "wait_kind": "no_business_progress_threshold",
                "reasons": reasons,
                "recovery": (
                    "取得当前检查点合格证据后再继续；"
                    "query_cases 需有 case_id 或明确「无 UI 用例→浏览器实测」记录；"
                    "勿在准备阶段空转烧预算。"
                ),
                "loop_guard": loop_guard_config_snapshot(),
                "tool_call_summary": ledger_sum,
            },
        )

    # 同阶段工具成功但未迁移：暂停，避免 49 次工具仍 0/3 式空转。
    # 执行已入账用例时登录+逐步操作单独放宽，空转仍由同调用/墙钟看门狗收口。
    # query_cases 已有用例列表却仍在浏览器实测：按执行放宽，避免 8 次探测误杀。
    stage_limit = SAME_STAGE_NO_PROGRESS_THRESHOLD
    try:
        if stage in {"run_or_browser", "execute", "execute_testcase"} and (
            _is_case_execution_task(task, facts)
        ):
            stage_limit = CASE_EXEC_STAGE_NO_PROGRESS_THRESHOLD
        elif stage in {"query_cases", "run_or_browser"} and discovery_cases_ready(
            facts
        ):
            stage_limit = CASE_EXEC_STAGE_NO_PROGRESS_THRESHOLD
    except Exception:
        stage_limit = SAME_STAGE_NO_PROGRESS_THRESHOLD
    if stage_tools >= stage_limit:
        reasons = [
            f"阶段「{stage or '(空)'}」内已连续 {stage_tools} 次非准备类工具调用"
            f"仍未迁移（阈值 {stage_limit}）；"
            "页面 inspect / 工具 succeeded 不能替代检查点证据。",
            f"调用台账：{ledger_sum.get('text') or '无'}",
        ]
        if evidence_bit:
            reasons.append(f"已入账发现（未等于检查点通过）：{evidence_bit}")
        return promote_block_decision(
            task,
            {
                "ok": False,
                "block": True,
                "blocker_code": "no_business_progress_threshold",
                "wait_kind": "same_stage_no_progress",
                "stop_condition": "same_stage_no_progress",
                "reasons": reasons,
                "recovery": (
                    "保存可追溯的页面状态/截图/检查点证据后再「继续」；"
                    "未变化的只读检查结果应复用，禁止原样重跑烧预算。"
                ),
                "loop_guard": loop_guard_config_snapshot(),
                "tool_call_summary": ledger_sum,
            },
        )

    _fc_stall_limit = FETCH_CONDITIONS_STALL_TOOLS
    try:
        from orchestrator_integration.goal_artifacts import (
            is_product_frontend_lookup_goal,
        )

        if is_product_frontend_lookup_goal("", facts):
            _fc_stall_limit = LOOKUP_FETCH_CONDITIONS_STALL_TOOLS
    except Exception:
        pass
    if stage == "fetch_conditions" and progress_metric >= _fc_stall_limit:
        # 有入口证据但缺下一阶段授权 → 转唯一授权阻塞，而非重复 stall
        missing = missing_skills_for_stage(task, "check_executable")
        if missing:
            return {
                "ok": False,
                "block": True,
                "blocker_code": "waiting_skill_authorization",
                "wait_kind": "waiting_skill_authorization",
                "skill_name": missing[0],
                "stop_condition": "fetch_conditions_stall",
                "root_cause": "waiting_skill_authorization",
                "reasons": [
                    "停止条件：fetch_conditions_stall（条件检索阶段滞留过久）。",
                    f"根因：Skill「{missing[0]}」未授权，无法转入 check_executable。",
                ],
                "recovery": (
                    f"先 request_tool_expansion(skill_name={missing[0]}) 获批后再续跑；"
                    "单发「继续」不会放行。"
                ),
                "acceptance": {
                    "root_cause": "waiting_skill_authorization",
                    "stop_condition": "fetch_conditions_stall",
                    "blockers": [
                        {
                            "blocker_code": "waiting_skill_authorization",
                            "role": "root_cause",
                            "skill_name": missing[0],
                            "wait_kind": "waiting_skill_authorization",
                            "step": "fetch_conditions",
                        },
                        {
                            "blocker_code": "fetch_conditions_stall",
                            "role": "stop_condition",
                            "wait_kind": "fetch_conditions_stall",
                            "step": "fetch_conditions",
                        },
                    ],
                },
            }
        return {
            "ok": False,
            "block": True,
            "blocker_code": "fetch_conditions_stall",
            "wait_kind": "fetch_conditions_stall",
            "reasons": [
                f"长期停在 fetch_conditions（工具 {progress_metric} 次），"
                "条件检索完成后必须转入 check_executable；"
                "禁止在本阶段反复消耗预算。"
            ],
            "recovery": (
                "若入口/规则已具备：推进到 check_executable 做可执行性检查；"
                "若缺环境或工具：明确阻塞并列出缺口，勿继续 knowledge_search 空转。"
            ),
        }

    return {"ok": True, "tools_since_business_progress": tools_since, "fingerprint": fp}


_RECONCILE_OBJECT_RE = re.compile(
    r"(?:testcase_id|case_id|goods_id|product_id|--testcase_id|--case_id|--goods_id)"
    r"\s*[=: ]\s*(\d{2,8})"
    r"|CASE[_-]?(\d{2,8})"
    r"|/(?:goods-preview|goods|products?|preview|cases?)/(\d{2,8})",
    re.I,
)
_RECONCILE_HOST_RE = re.compile(r"https?://([^/\s\"']+)", re.I)


def _reconcile_identity(text: str = "") -> tuple:
    ids = set()
    for match in _RECONCILE_OBJECT_RE.finditer(text or ""):
        token = next((g for g in match.groups() if g), "")
        if token:
            ids.add(token)
    hosts = {m.group(1).lower() for m in _RECONCILE_HOST_RE.finditer(text or "")}
    return ids, hosts


_SESSION_LOST_RE = re.compile(
    r"about:blank|page_session_lost|open_tabs\s*=\s*about:blank|"
    r"tabs?\s*=\s*\[?\s*[\"']?about:blank",
    re.I,
)
_RECORD_RECONCILE_RE = re.compile(
    r"get_execution_records?|get_batch_records|--action\s+get_",
    re.I,
)


def _pending_is_browser_action(pending: Dict[str, Any]) -> bool:
    """浏览器超时与用例执行超时分开：空白页只能证明页面现场已丢。"""
    blob = " ".join(
        str(pending.get(key) or "")
        for key in ("skill_name", "command_preview")
    )
    if re.search(r"execute_testcase|run_testcase", blob, re.I):
        return False
    skill = str(pending.get("skill_name") or "").strip()
    if skill in {"playwright-skill", "playwright-cli", "browser-use"}:
        return True
    return bool(
        re.search(
            r"page\.|fill\s*\(|click\s*\(|submit|add_to_cart|login",
            blob,
            re.I,
        )
    )


def _reconcile_observes_session_lost(command: str = "", summary: str = "") -> bool:
    """只读核对看到空白页或会话丢失：原超时动作已无法在当前页上留下现场。"""
    if not _is_timeout_reconcile_read(command or ""):
        return False
    if _RECORD_RECONCILE_RE.search(command or ""):
        return False
    return bool(_SESSION_LOST_RE.search(f"{command or ''}\n{summary or ''}"))


def _record_reconcile_matches_pending(
    pending: Dict[str, Any],
    *,
    command: str = "",
    summary: str = "",
) -> bool:
    """执行记录查询对上原 operation_id / 用例号时，视为已核对。"""
    if not _RECORD_RECONCILE_RE.search(command or ""):
        return False
    blob = f"{command or ''}\n{summary or ''}"
    op_id = str(pending.get("operation_id") or "").strip()
    if op_id and op_id in blob:
        return True
    object_id = str(pending.get("object_id") or "").strip()
    if object_id and object_id in blob:
        return True
    return False


def reconcile_matches_pending(
    pending: Optional[Dict[str, Any]],
    *,
    command: str = "",
    summary: str = "",
) -> bool:
    """只有与原超时操作、对象匹配的只读核对才能清除未知标记。"""
    if not isinstance(pending, dict) or not pending:
        return True
    if not _is_timeout_reconcile_read(command or ""):
        return False
    # 浏览器会话已丢：再要求核对到原 URL/对象会把登录导航永久锁死
    if _pending_is_browser_action(pending) and _reconcile_observes_session_lost(
        command, summary
    ):
        return True
    if _record_reconcile_matches_pending(
        pending, command=command, summary=summary
    ):
        return True
    want_ids, want_hosts = _reconcile_identity(
        " ".join(
            str(pending.get(key) or "")
            for key in ("command_preview", "object_id", "url", "hint")
        )
    )
    if pending.get("object_id"):
        want_ids.add(str(pending.get("object_id")))
    got_ids, got_hosts = _reconcile_identity(f"{command or ''}\n{summary or ''}")
    # 原超时命令没留下对象/域名时，成功的只读核对即可放行，避免永远无法 goto
    if not want_ids and not want_hosts:
        return _pending_is_browser_action(pending) or bool(
            _RECORD_RECONCILE_RE.search(command or "")
        )
    if want_ids and not (want_ids & got_ids):
        return False
    if want_hosts and not (want_hosts & got_hosts):
        return False
    blob = (command or "").lower()
    if "page.title" in blob or blob.strip().endswith("title()"):
        if not (want_ids & got_ids or want_hosts & got_hosts):
            return False
    return True


def _clear_pending_timeout_if_matched(
    facts: Dict[str, Any],
    *,
    command: str = "",
    summary: str = "",
    status: str = "",
) -> bool:
    pending = facts.get("pending_timeout_reconcile")
    if not isinstance(pending, dict) or not pending:
        facts.pop("pending_timeout_reconcile", None)
        return True
    st = str(status or "").strip().lower()
    if st and st not in {"succeeded", "success", "ok"}:
        return False
    if reconcile_matches_pending(pending, command=command, summary=summary):
        facts.pop("pending_timeout_reconcile", None)
        return True
    return False


def _is_timeout_reconcile_read(command: str = "") -> bool:
    """超时后仅允许这些只读核对；page.goto / inspect_form 导航不算核对完成。"""
    blob = (command or "").lower()
    if _RECORD_RECONCILE_RE.search(command or ""):
        return True
    markers = (
        "page_info",
        "page.url",
        "page.title",
        "screenshot",
        "current_url",
        "wait_for_load",
        "content()",
        "title()",
        "console.log('final_url'",
        'console.log("final_url"',
        "console.log(`final_url",
        "final_url:",
        "http_status",
        "tabs=",
        "cookies=",
    )
    if any(m in blob for m in markers):
        # 含 goto/fill/click 的「顺带 title」仍不算纯核对
        if re.search(
            r"(?i)page\.goto\s*\(|location\.href\s*=|fill\s*\(|click\s*\(|"
            r"inspect_form|run_form_test|add_to_cart",
            blob,
        ):
            return False
        return True
    return False


_CAPTCHA_NAV_RE = re.compile(
    r"page\.goto|page\.reload|"
    r"(?:window\.)?location(?:\.href)?\s*=(?!=)|"
    r"(?:window\.)?location\.(?:assign|replace|reload)\s*\(|"
    r"browser\.newPage|context\.newPage",
    re.I,
)


def captcha_resume_navigation_block(
    task,
    *,
    command: str = "",
) -> Dict[str, Any]:
    """验证码已回传时，禁止刷新或重新打开登录页。"""
    if task is None:
        return {"ok": True}
    facts = _facts(task)
    wait = facts.get("captcha_wait")
    if not isinstance(wait, dict) or not wait.get("resume_in_place"):
        return {"ok": True}
    # 登录页已经不在：允许重新打开业务页或登录，不能再按「验证码还在当前页」拦导航。
    if wait.get("page_lost"):
        return {"ok": True}
    if not _CAPTCHA_NAV_RE.search(command or ""):
        wait = dict(wait)
        if re.search(r"loginAdminViaUC|loginWithPassword|\.fill\(|clickButton\(", command or "", re.I):
            wait["resume_submitted"] = True
            facts["captcha_wait"] = wait
            try:
                task.facts = facts
                task.save(update_fields=["facts", "updated_at"])
            except Exception:
                pass
        return {"ok": True}
    return {
        "ok": False,
        "block_execute": True,
        "blocker_code": "captcha_keep_page",
        "message": (
            "验证码还在当前页上。禁止 page.goto、reload 或新开页面。"
            "请在现有 page 填写用户名、密码和用户刚发来的验证码，然后点击登录。"
        ),
        "recovery": "沿用当前浏览器会话，不要刷新登录页。",
    }


def preflight_side_effect_after_timeout(
    task,
    *,
    skill_name: str = "",
    command: str = "",
) -> Dict[str, Any]:
    """执行前：若有未核超时，禁止除只读核对外的任何浏览器/脚本动作（含 page.goto）。"""
    if task is None:
        return {"ok": True}
    facts = _facts(task)
    pending = facts.get("pending_timeout_reconcile")
    if not isinstance(pending, dict) or not pending:
        return {"ok": True}

    if _is_timeout_reconcile_read(command or ""):
        return {
            "ok": True,
            "reconcile_read_allowed": True,
            "pending": pending,
        }

    # 待核对期间仍允许非导航、非写入的只读发现，避免把列表/记录查询一并锁死
    try:
        from orchestrator_integration.resume_execution import (
            is_side_effect_command,
        )

        browser_mutate = bool(
            re.search(
                r"(?i)page\.goto\s*\(|page\.reload|location\.href\s*=|"
                r"fill\s*\(|click\s*\(|inspect_form|run_form_test|"
                r"add_to_cart|execute_testcase|run_testcase",
                command or "",
            )
        )
        if not browser_mutate and not is_side_effect_command(
            skill_name or "", command or ""
        ):
            return {
                "ok": True,
                "reconcile_read_allowed": True,
                "pending": pending,
            }
    except Exception:
        pass

    hint = str(pending.get("hint") or "") or browser_timeout_reconcile_hint(
        skill_name
    )
    side_unknown = bool(pending.get("side_effect_unknown"))
    return {
        "ok": False,
        "block_execute": True,
        "blocker_code": "timeout_must_reconcile_first",
        "message": (
            "上一轮浏览器/工具调用已超时，结果未知"
            + ("（可能已产生页面副作用）" if side_unknown else "")
            + "；请先用持久会话只读核对 page.url / title / 截图，"
            "或查询原执行记录；确认状态后再决定是否重试；"
            "禁止直接 page.goto / inspect_form / 填写提交。"
            + (f" {hint}" if hint else "")
        ),
        "recovery": hint
        or (
            "用持久会话执行：console.log(await page.url()); "
            "console.log(await page.title()); 或 screenshot；"
            "确认失败后再单次有界重试。"
        ),
        "pending": pending,
        "result_status": "unknown",
    }


def clear_timeout_reconcile_if_inspect(
    task, *, command: str = "", summary: str = ""
) -> None:
    """只读核对命令成功且对象匹配后，才清除 pending。"""
    if task is None:
        return
    if not _is_timeout_reconcile_read(command or ""):
        return
    facts = _facts(task)
    if _clear_pending_timeout_if_matched(
        facts,
        command=command or "",
        summary=summary or "",
        status="succeeded",
    ):
        _save_facts(task, facts)


def mark_business_progress(task) -> None:
    """业务检查点推进时清零无进展计数。"""
    if task is None:
        return
    facts = _facts(task)
    facts["tools_since_business_progress"] = 0
    facts["tools_since_stage_progress"] = 0
    facts["stage_at_last_progress"] = str(
        getattr(task, "current_stage", "") or ""
    )
    facts["identical_failure"] = {}
    facts["progress_phase"] = "business_exec"
    facts.pop("unique_blocker", None)
    facts.pop("halt_agent_loop", None)
    facts = snapshot_progress_window(task, facts)
    _save_facts(task, facts)


# 无 UI 用例时浏览器只读回退：最多 N 次发现/导航尝试
BROWSER_ONESHOT_MAX_ATTEMPTS = 4


def _is_case_execution_task(task, facts: Dict[str, Any]) -> bool:
    """非只读且已有功能用例列表：浏览器是在逐条执行用例，不是只读可达性回退。"""
    auth = dict(getattr(task, "auth_scope", None) or {})
    if (
        facts.get("readonly_verify")
        or auth.get("readonly_verify")
        or auth.get("forbid_case_execution")
        or "execute_testcase" in set(auth.get("deny_actions") or [])
    ):
        return False
    return discovery_cases_ready(facts)


def ensure_browser_oneshot_plan(task) -> Dict[str, Any]:
    """无结构化 UI 用例时写入一次性只读回退计划。"""
    if task is None:
        return {}
    facts = _facts(task)
    plan = dict(facts.get("browser_oneshot") or {})
    if plan.get("active"):
        return plan
    if _is_case_execution_task(task, facts):
        return {}
    disc = dict(facts.get("discovery_evidence") or {})
    entry = (
        str(facts.get("entry_url") or "")
        or str(facts.get("env_base_url") or "")
        or ((disc.get("urls") or [""])[0] if disc.get("urls") else "")
    )
    plan = {
        "active": True,
        "mode": "readonly_reachability",
        "max_attempts": BROWSER_ONESHOT_MAX_ATTEMPTS,
        "attempts": 0,
        "entry_url": entry,
        "allowed_actions": ["navigate"],
        "denied_actions": [
            "login",
            "add_to_cart",
            "submit_order",
            "pay",
            "upload",
            "save",
            "edit",
            "publish",
            "delete",
        ],
        "done_checks": [
            "确定分支入口 URL",
            "有限只读打开页面",
            "记录可达性/URL/截图引用",
        ],
        "created_at": timezone.now().isoformat(),
    }
    facts["browser_oneshot"] = plan
    if facts.get("query_outcome") in {
        "browser_fallback",
        "temp_browser_script",
        "ad_hoc_browser",
    }:
        facts["progress_phase"] = "business_exec"
    _save_facts(task, facts)
    return plan


def note_browser_oneshot_attempt(
    task,
    *,
    skill_name: str = "",
    command: str = "",
    status: str = "",
    summary: str = "",
) -> Dict[str, Any]:
    """回退路径计数；超限或登录墙 → 明确 blocked，禁止继续重复发现。"""
    if task is None:
        return {"ok": True}
    facts = _facts(task)
    plan = dict(facts.get("browser_oneshot") or {})
    if not plan.get("active"):
        return {"ok": True}
    if _is_case_execution_task(task, facts):
        plan["active"] = False
        plan["deactivated_reason"] = "case_execution"
        facts["browser_oneshot"] = plan
        _save_facts(task, facts)
        return {"ok": True}
    attempts = int(plan.get("attempts") or 0) + 1
    plan["attempts"] = attempts
    plan["last_skill"] = skill_name
    plan["last_summary"] = (summary or "")[:200]
    facts["browser_oneshot"] = plan
    _save_facts(task, facts)

    auth = dict(getattr(task, "auth_scope", None) or {})
    allow = {str(a) for a in (auth.get("allow_actions") or [])}
    deny = {str(a) for a in (auth.get("deny_actions") or [])}
    from orchestrator_integration.action_auth import infer_actions_from_command

    inferred = infer_actions_from_command(command or "")
    if "login" in inferred and (
        "login" in deny or (allow and "login" not in allow and "*" not in allow)
    ):
        return {
            "ok": False,
            "block": True,
            "blocker_code": "action_not_allowed",
            "wait_kind": "action_not_allowed",
            "root_cause": "action_not_allowed",
            "stop_condition": "browser_oneshot_login_blocked",
            "reasons": [
                "只读回退路径需要登录，但 login 不在 allow_actions / 已在 deny 中。",
                "能力预检未通过：区分只读导航与登录；缺少登录授权时应尽早阻塞。",
                f"已尝试 {attempts}/{plan.get('max_attempts') or BROWSER_ONESHOT_MAX_ATTEMPTS} 次。",
            ],
            "recovery": (
                "若必须登录才能核验：明确授权 login（仍可 deny 写操作）后「继续」；"
                "若坚持只读且页面需登录：结束该路径并记录「登录墙不可达」。"
            ),
        }
    if attempts >= int(plan.get("max_attempts") or BROWSER_ONESHOT_MAX_ATTEMPTS):
        return {
            "ok": False,
            "block": True,
            "blocker_code": "no_business_progress_threshold",
            "wait_kind": "browser_oneshot_exhausted",
            "stop_condition": "browser_oneshot_exhausted",
            "reasons": [
                f"无 UI 用例浏览器只读回退已尝试 {attempts} 次仍未完成页面可达性核验。",
                "回退路径应为一次性：确定入口 → 有限只读访问 → 记录证据或明确阻塞。",
                "禁止继续重复 knowledge_search / 读说明 / 发现空转。",
            ],
            "recovery": (
                "提供可匿名访问的商品详情 URL，或授权必要只读登录后「继续」；"
                "否则本检查点记为 blocked（页面不可达/缺证据）。"
            ),
        }
    return {"ok": True, "attempts": attempts}


def preflight_stage_capabilities(
    task,
    *,
    stage_id: str = "",
    skill_name: str = "",
    command: str = "",
) -> Dict[str, Any]:
    """阶段入口能力/授权预检：缺能力尽早 blocked，避免烧多轮工具。

    只读任务：任意阶段只要命令推断含 login/写动作，调用前即拦截。
    """
    if task is None:
        return {"ok": True}
    stage = str(stage_id or getattr(task, "current_stage", "") or "")
    facts = _facts(task)
    auth = dict(getattr(task, "auth_scope", None) or {})
    readonly = bool(
        facts.get("readonly_verify")
        or auth.get("readonly_verify")
        or auth.get("forbid_case_execution")
        or "login" in {str(a) for a in (auth.get("deny_actions") or []) if a}
    )
    browserish = (skill_name or "") in {
        "playwright-skill",
        "playwright-cli",
        "browser-use",
        "execute_skill_script",
    } or bool(
        re.search(r"(?i)page\.goto|login|signIn|password", command or "")
    )
    stage_gated = stage in {
        "run_or_browser",
        "check_executable",
        "execute",
        "execute_testcase",
        "fetch_conditions",
        "deliver",
        "verify_deliver",
    }
    # 只读 + 浏览器/login：全阶段预检；其它仍按原阶段门控
    if not (stage_gated or (readonly and browserish)):
        return {"ok": True}
    if facts.get("query_outcome") in {
        "browser_fallback",
        "temp_browser_script",
        "ad_hoc_browser",
    }:
        ensure_browser_oneshot_plan(task)
    allow = {str(a) for a in (auth.get("allow_actions") or []) if a}
    deny = {str(a) for a in (auth.get("deny_actions") or []) if a}
    from orchestrator_integration.action_auth import (
        check_auth_actions,
        infer_actions_from_command,
    )

    inferred = infer_actions_from_command(command or "")
    # 显式 login 字样也纳入推断
    if re.search(r"(?i)\blogin\b|sign[_-]?in|密码登录", command or ""):
        inferred = set(inferred or set()) | {"login"}
    if inferred:
        verdict = check_auth_actions(
            command=command or "",
            skill_name=skill_name or "",
            auth_scope=auth,
            claimed_actions=list(inferred),
        )
        if not verdict.get("ok"):
            return {
                "ok": False,
                "block": True,
                "blocker_code": str(
                    verdict.get("error_code") or "action_not_allowed"
                ),
                "wait_kind": str(verdict.get("error_code") or "action_not_allowed"),
                "root_cause": str(verdict.get("error_code") or "action_not_allowed"),
                "reasons": [
                    str(verdict.get("message") or "动作未授权"),
                    f"阶段 {stage or '(any)'} 预检失败：所需动作 {sorted(inferred)}；"
                    f"allow={sorted(allow) or '∅'} deny={sorted(deny) or '∅'}。",
                    "请在启动浏览器核验前完成能力与授权交集检查；"
                    "只读任务禁止 login，应改用已授权的查询/公开前站路径。",
                ],
                "recovery": (
                    "扩大 allow_actions 覆盖所需动作，或改写命令为已授权的只读导航；"
                    "单发「继续」不会放行未授权动作。"
                ),
                "auth": verdict,
            }
    # 前站查询：禁止后台空转；仅允许「含 url_key 的非后台」单次核验
    try:
        from orchestrator_integration.goal_artifacts import (
            command_enumerates_storefronts,
            command_has_justified_storefront_goto,
            command_targets_admin,
            command_targets_implausible_storefront,
            evaluate_lookup_artifacts,
            is_product_frontend_lookup_goal,
            propose_storefront_candidate,
        )

        goal_text = ""
        if is_product_frontend_lookup_goal("", facts):
            arts = evaluate_lookup_artifacts(goal="", facts=facts)
            candidate = propose_storefront_candidate(
                "", facts, command=command or ""
            )
            adminish = command_targets_admin(command or "")
            gotoish = bool(
                re.search(
                    r"(?i)page\.goto\s*\(|location\.href\s*=|"
                    r"(?:page|context)\.request\.get|request\.get\s*\(",
                    command or "",
                )
            )
            justified = command_has_justified_storefront_goto(
                command or "", goal=goal_text, facts=facts
            )
            enum_info = command_enumerates_storefronts(
                command or "", goal=goal_text, facts=facts
            )
            host_n = int(enum_info.get("host_count") or 0)
            # 多主机一律禁止：即便产物已 complete / 每条都含 url_key
            enumerating = bool(enum_info.get("enumerating"))
            _lookup_recovery = (
                (
                    f"请直接打开并核验前台候选（仅 1 个主机，禁止 sites[] for 循环）："
                    f"{candidate}"
                    if candidate
                    else (
                        "先 knowledge_search 销售站 -web 域名（禁止把 mc-/sale- "
                        "臆造成 -web，禁止 test1-web/custom-web），再拼 url_key 单次 goto。"
                    )
                )
                + " console.log FINAL_URL/TITLE/HTTP；不要再进后台或枚举多主机。"
            )
            # 后台 / 多站枚举：即使查前站产物已 complete 也必须拦
            if adminish and (
                gotoish
                or re.search(r"(?i)frames|left\.php|菜单|goods\.php", command or "")
            ):
                return {
                    "ok": False,
                    "block": True,
                    "blocker_code": "lookup_admin_explore_forbidden",
                    "wait_kind": "lookup_admin_explore_forbidden",
                    "root_cause": "lookup_admin_explore_forbidden",
                    "reasons": [
                        "查前台地址：禁止在 /_site_admin 或 goods.php 后台空转探索。",
                        f"target_url_key={arts.get('target_url_key') or '?'}；"
                        "后台页不能作为 verify_deliver 证据。",
                    ],
                    "recovery": _lookup_recovery,
                    "candidate_frontend_url": candidate,
                }
            _key = str(arts.get("target_url_key") or "").lower()
            _front = str(arts.get("frontend_url") or "").strip()
            _lookup_ready = bool(
                arts.get("complete")
                or arts.get("matched_ok")
                or (_front.startswith("http") and _key and _key in _front.lower())
            )
            _deliver_url = candidate or _front
            _deliver_recovery = (
                (
                    f"前台地址已具备：{_deliver_url}。"
                    "禁止再枚举/换站/打开首页。"
                    "请立即 assert_task_postcondition 交付该 URL"
                    "（附 FINAL_URL/TITLE/HTTP 证据），然后结束。"
                )
                if _deliver_url
                else _lookup_recovery
            )

            def _soft_deliver(*, reasons: list) -> Dict[str, Any]:
                # soft_reject：拒本次脚本但不 unique-block，留给模型改去 assert
                return {
                    "ok": False,
                    "block": False,
                    "soft_reject": True,
                    "blocker_code": "lookup_deliver_required",
                    "wait_kind": "lookup_deliver_required",
                    "root_cause": "lookup_deliver_required",
                    "reasons": list(reasons or []),
                    "recovery": _deliver_recovery,
                    "candidate_frontend_url": _deliver_url,
                }

            if enumerating:
                site_bit = ""
                if enum_info.get("sites"):
                    site_bit = f"sites={enum_info.get('sites')}; "
                # 已有前台证据 → soft 拒并逼交付；仅有候选 → soft 拒并逼单次 goto
                # 避免 unique block 在「答案已在手」时掐死整轮
                if _lookup_ready and _deliver_url:
                    return _soft_deliver(
                        reasons=[
                            "前台候选已核验，禁止再枚举多销售站。",
                            f"{site_bit}检测到 {host_n} 个主机/站点；请直接交付。",
                        ]
                    )
                if candidate:
                    return {
                        "ok": False,
                        "block": False,
                        "soft_reject": True,
                        "blocker_code": "lookup_mapping_required",
                        "wait_kind": "lookup_mapping_required",
                        "root_cause": "lookup_mapping_required",
                        "reasons": [
                            "禁止一次脚本枚举多个销售站主机猜测前台地址。",
                            f"{site_bit}检测到 {host_n} 个主机/站点；"
                            f"target_url_key={arts.get('target_url_key') or '?'}。",
                        ],
                        "recovery": _lookup_recovery,
                        "candidate_frontend_url": candidate,
                    }
                return {
                    "ok": False,
                    "block": True,
                    "blocker_code": "lookup_mapping_required",
                    "wait_kind": "lookup_mapping_required",
                    "root_cause": "lookup_mapping_required",
                    "reasons": [
                        "禁止一次脚本枚举多个销售站主机猜测前台地址。",
                        f"{site_bit}检测到 {host_n} 个主机/站点；"
                        f"target_url_key={arts.get('target_url_key') or '?'}。",
                    ],
                    "recovery": _lookup_recovery,
                    "candidate_frontend_url": candidate,
                }
            # 假销售站 -web（custom-/https- 等）：即使带 url_key / 产物 complete 也拦
            if gotoish:
                bad_hosts = command_targets_implausible_storefront(command or "")
                if bad_hosts and not justified:
                    return {
                        "ok": False,
                        "block": True,
                        "blocker_code": "lookup_mapping_required",
                        "wait_kind": "lookup_mapping_required",
                        "root_cause": "lookup_mapping_required",
                        "reasons": [
                            "禁止打开 custom-/https-/test1- 等假销售站 -web。",
                            f"脚本主机={bad_hosts[:3]}；请改用真实品牌站 "
                            f"（foreverygift/doldols/…）+ url_key。",
                        ],
                        "recovery": _lookup_recovery,
                        "candidate_frontend_url": candidate,
                    }
            # 已核验后禁止跳首页/换站空转：soft 拒，逼交付
            if gotoish and _lookup_ready and not justified:
                return _soft_deliver(
                    reasons=[
                        "前台 url_key 页已入账，禁止再打开站点首页或其他主机。",
                        f"请交付：{_deliver_url or arts.get('target_url_key') or '?'}",
                    ]
                )
            # 以下仅在产物未完成时约束单次 goto / 换站
            if not arts.get("complete"):
                # 已有单一候选时，禁止改跳到另一个销售站 -web（换站盲探）
                if gotoish and candidate and not enumerating:
                    try:
                        from orchestrator_integration.goal_artifacts import (
                            normalize_bomiv_host,
                        )
                        from urllib.parse import urlparse as _urlparse

                        cand_host = normalize_bomiv_host(
                            _urlparse(candidate).netloc or ""
                        )
                        cmd_hosts = [
                            normalize_bomiv_host(h)
                            for h in (enum_info.get("hosts") or [])
                            if str(h).endswith("-web.local.bomiv.com")
                        ]
                        for raw in re.findall(
                            r"(?i)\b([a-z0-9._-]+-web\.local\.bomiv\.com)\b",
                            command or "",
                        ):
                            nh = normalize_bomiv_host(raw)
                            if nh and nh not in cmd_hosts:
                                cmd_hosts.append(nh)
                        other = [
                            h
                            for h in cmd_hosts
                            if h and cand_host and h != cand_host
                        ]
                        if other:
                            return {
                                "ok": False,
                                "block": True,
                                "blocker_code": "lookup_mapping_required",
                                "wait_kind": "lookup_mapping_required",
                                "root_cause": "lookup_mapping_required",
                                "reasons": [
                                    "已有有依据的前台候选，禁止改跳其他销售站主机盲探。",
                                    f"候选主机={cand_host}；脚本改跳={other[:3]}。",
                                ],
                                "recovery": _lookup_recovery,
                                "candidate_frontend_url": candidate,
                            }
                    except Exception:
                        pass
                if gotoish and not justified and not arts.get("matched_ok"):
                    return {
                        "ok": False,
                        "block": True,
                        "blocker_code": "lookup_mapping_required",
                        "root_cause": "lookup_mapping_required",
                        "wait_kind": "lookup_mapping_required",
                        "reasons": [
                            "跨工具查前站地址：仅允许打开「含目标 url_key 的非后台」候选页。",
                            f"当前 target_url_key={arts.get('target_url_key') or '?'}；"
                            "禁止无依据枚举或转向 login/后台。",
                        ],
                        "recovery": _lookup_recovery,
                        "candidate_frontend_url": candidate,
                    }
    except Exception as _lookup_pref_err:
        import logging as _logging

        _logging.getLogger(__name__).warning(
            "lookup preflight failed (not skipped silently): %s",
            _lookup_pref_err,
            exc_info=True,
        )
    # 浏览器技能未挂载
    if (skill_name or "") in {"playwright-skill", "playwright-cli", "browser-use"}:
        live = authorized_skill_names(task)
        if skill_name and skill_name not in live and live:
            # live 非空但缺该 skill → 授权缺口
            return {
                "ok": False,
                "block": True,
                "blocker_code": "waiting_skill_authorization",
                "wait_kind": "waiting_skill_authorization",
                "skill_name": skill_name,
                "reasons": [
                    f"阶段 {stage} 需要 Skill「{skill_name}」，当前未授权。",
                ],
                "recovery": (
                    f"先 request_tool_expansion(skill_name={skill_name}) 获批后再续跑。"
                ),
            }
    return {"ok": True}


def try_reuse_readonly_inspect(task, browser_plan: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """同一 URL 的 inspect_form 结果未变时复用，避免续跑重复烧预算。"""
    if task is None or not isinstance(browser_plan, dict):
        return None
    action = str(browser_plan.get("action") or "").strip()
    if action != "inspect_form":
        return None
    url = str(browser_plan.get("url") or "").strip().rstrip("/")
    if not url or re.search(r"/login(?:/|$|\?|#)|#/login", url, re.I):
        return None
    facts = _facts(task)
    state = dict(facts.get("browser_test") or {})
    cached = dict(state.get("form_plan") or {})
    cached_url = str(
        state.get("inspect_url")
        or state.get("target_url")
        or facts.get("entry_url")
        or ""
    ).strip().rstrip("/")
    if not cached.get("bindings") and cached.get("status") not in {
        "ok",
        "succeeded",
        "needs_binding",
    }:
        return None
    if cached_url and cached_url != url:
        return None
    # 指纹：url + bindings 键集合
    keys = sorted(
        str(k)
        for k in (cached.get("bindings") or {}).keys()
        if k
    ) if isinstance(cached.get("bindings"), dict) else []
    fp = hashlib.sha1(f"{url}|{','.join(keys)}".encode("utf-8")).hexdigest()[:16]
    prev_fp = str(facts.get("last_inspect_fingerprint") or "")
    if prev_fp and prev_fp != fp and keys:
        # bindings 已变化 → 不复用
        return None
    facts["last_inspect_fingerprint"] = fp or prev_fp or hashlib.sha1(
        url.encode("utf-8")
    ).hexdigest()[:16]
    state["inspect_url"] = url
    state["form_plan"] = cached
    facts["browser_test"] = state
    _save_facts(task, facts)
    return {
        "status": "succeeded",
        "execution_status": "succeeded",
        "reused": True,
        "summary": (
            "复用未变化的只读 inspect_form 结果；"
            "页面结构未变，不重复打开列表页烧预算。"
        ),
        "data": {
            "browser_plan": cached,
            "reused_inspect": True,
            "inspect_url": url,
            "fingerprint": facts["last_inspect_fingerprint"],
        },
    }


def remember_inspect_form_result(task, browser_plan: Optional[Dict[str, Any]], result_data: Optional[Dict[str, Any]]) -> None:
    """成功 inspect 后缓存 form_plan，供续跑复用。"""
    if task is None or not isinstance(browser_plan, dict):
        return
    if str(browser_plan.get("action") or "").strip() != "inspect_form":
        return
    plan = {}
    if isinstance(result_data, dict):
        plan = dict(result_data.get("browser_plan") or {})
    if not plan:
        return
    from orchestrator_integration.browser_test_runtime import is_login_or_list_page

    if is_login_or_list_page(plan) or is_login_or_list_page(result_data or {}):
        return
    url = str(browser_plan.get("url") or "").strip().rstrip("/")
    facts = _facts(task)
    state = dict(facts.get("browser_test") or {})
    state["form_plan"] = {
        k: plan[k]
        for k in ("action", "status", "bindings", "message", "snapshot", "duration_ms")
        if k in plan
    }
    if url:
        state["inspect_url"] = url
    keys = sorted(
        str(k)
        for k in (state["form_plan"].get("bindings") or {}).keys()
        if k
    ) if isinstance(state["form_plan"].get("bindings"), dict) else []
    facts["last_inspect_fingerprint"] = hashlib.sha1(
        f"{url}|{','.join(keys)}".encode("utf-8")
    ).hexdigest()[:16]
    facts["browser_test"] = state
    _save_facts(task, facts)


_BUILTIN_CAPS = frozenset(
    {
        "knowledge_search",
        "read_skill_content",
        "execute_skill_script",
        "generate",
        "request_tool_expansion",
        "request_executor_heal",
        "assert_task_postcondition",
        "report_task_blocked",
    }
)


def stage_skill_requirements_from_plan(stage_plan: Optional[List[Any]]) -> Dict[str, List[str]]:
    """从 stage_plan 提取各阶段所需 Skill（排除内置工具名）。"""
    out: Dict[str, List[str]] = {}
    for raw in stage_plan or []:
        if not isinstance(raw, dict):
            continue
        sid = str(raw.get("stage_id") or raw.get("node_id") or "").strip()
        if not sid:
            continue
        caps = list(raw.get("tool_capabilities") or [])
        caps.extend(raw.get("required_skills") or [])
        caps.extend(raw.get("primary_candidates") or [])
        skills: List[str] = []
        for c in caps:
            name = str(c or "").strip()
            if not name or name in _BUILTIN_CAPS:
                continue
            if name not in skills:
                skills.append(name)
        out[sid] = skills
    return out


def persist_stage_skill_requirements(task) -> Dict[str, List[str]]:
    """任务启动时写入 facts.stage_skill_requirements（仅主候选，冻结）。

    fallback（如 url-reader）写入 stage_skill_optional，不得升格为必需，
    避免执行中技能需求漂移。
    """
    if task is None:
        return {}
    req = stage_skill_requirements_from_plan(
        getattr(task, "stage_plan", None) or []
    )
    optional: Dict[str, List[str]] = {}
    # 编排 task_plan.nodes：主候选=必需，fallback=可选
    facts = _facts(task)
    plan = facts.get("task_plan") if isinstance(facts.get("task_plan"), dict) else {}
    for n in plan.get("nodes") or []:
        if not isinstance(n, dict):
            continue
        sid = str(n.get("node_id") or "").strip()
        if not sid:
            continue
        caps = list(n.get("primary_candidates") or [])
        skills = [
            str(c).strip()
            for c in caps
            if str(c).strip() and str(c).strip() not in _BUILTIN_CAPS
        ]
        if skills:
            prev = list(req.get(sid) or [])
            for s in skills:
                if s not in prev:
                    prev.append(s)
            req[sid] = prev
        fb = [
            str(c).strip()
            for c in (n.get("fallback_candidates") or [])
            if str(c).strip() and str(c).strip() not in _BUILTIN_CAPS
        ]
        if fb:
            optional[sid] = [s for s in fb if s not in (req.get(sid) or [])]
    # 一旦冻结，后续轮次勿用漂移后的 plan 覆盖（除非显式清空）
    if facts.get("stage_skills_frozen") and facts.get("stage_skill_requirements"):
        return dict(facts.get("stage_skill_requirements") or {})
    facts["stage_skill_requirements"] = req
    facts["stage_skill_optional"] = optional
    facts["stage_skills_frozen"] = True
    _save_facts(task, facts)
    return req


def frozen_required_skills(task) -> List[str]:
    """全任务已冻结的必需 Skill（去重保序）。"""
    facts = _facts(task)
    req_map = dict(facts.get("stage_skill_requirements") or {})
    out: List[str] = []
    for skills in req_map.values():
        for s in skills or []:
            name = str(s or "").strip()
            if name and name not in out:
                out.append(name)
    return out


def grant_frozen_required_skills(
    task,
    *,
    commission=None,
) -> List[str]:
    """把冻结的必需 Skill 写入主类授权，避免「主类(无)」却卡 waiting_skill_authorization。

    计划主键已声明的 Skill（如 check_executable→playwright-skill）在启动时授予；
    不问用户点名，也不要求先 request_tool_expansion。
    """
    if task is None:
        return []
    needed = frozen_required_skills(task)
    if not needed:
        # 兜底：从 task_plan / stage_plan 再取一次
        needed = []
        for skills in stage_skill_requirements_from_plan(
            getattr(task, "stage_plan", None) or []
        ).values():
            for s in skills or []:
                if s and s not in needed:
                    needed.append(s)
        facts0 = _facts(task)
        plan = facts0.get("task_plan") if isinstance(facts0.get("task_plan"), dict) else {}
        for n in plan.get("nodes") or []:
            if not isinstance(n, dict):
                continue
            for c in n.get("primary_candidates") or []:
                name = str(c or "").strip()
                if name and name not in _BUILTIN_CAPS and name not in needed:
                    needed.append(name)
    if not needed:
        return []
    live = set(needed)
    if commission is not None:
        try:
            if hasattr(commission, "grant_skills"):
                commission.grant_skills(live)
            else:
                commission.primary_skills = frozenset(
                    set(commission.primary_skills or []) | live
                )
        except Exception:
            pass
    auth = dict(getattr(task, "auth_scope", None) or {})
    for key in ("granted_skills", "effective_allowlist", "allowlist"):
        prev = {str(x).strip() for x in (auth.get(key) or []) if x}
        auth[key] = sorted(prev | live)
    try:
        task.auth_scope = auth
        type(task).objects.filter(pk=task.pk).update(auth_scope=auth)
    except Exception:
        pass
    facts = _facts(task)
    prev_g = {str(x).strip() for x in (facts.get("granted_skills") or []) if x}
    facts["granted_skills"] = sorted(prev_g | live)
    facts["primary_skills_granted_at_start"] = sorted(live)
    _save_facts(task, facts)
    try:
        from orchestrator_integration.telemetry_context import get_telemetry_context

        ctx = get_telemetry_context()
        ctx.granted_skills = set(ctx.granted_skills or []) | live
        if commission is not None:
            ctx.commission = commission
    except Exception:
        pass
    return sorted(live)


def short_circuit_unique_auth_block(
    task,
    *,
    skill_name: str = "",
    action: str = "execute",
) -> Optional[Dict[str, Any]]:
    """已有 waiting_skill_authorization 唯一阻塞时，禁止继续烧工具。

    仅允许针对同一 skill 的 request_tool_expansion；其它 read/execute/扩权一律短路。
    """
    if task is None or not has_unique_blocker(task, "waiting_skill_authorization"):
        return None
    unique = dict((_facts(task).get("unique_blocker") or {}))
    blocked_skill = str(unique.get("skill_name") or "").strip()
    want = (skill_name or "").strip()
    if action == "expand" and want and blocked_skill and want == blocked_skill:
        return None
    return {
        "ok": False,
        "block": True,
        "already_blocked": True,
        "blocker_code": "waiting_skill_authorization",
        "skill_name": blocked_skill,
        "stop_condition": unique.get("stop_condition") or "",
        "message": (
            f"任务已因 Skill「{blocked_skill or '(未知)'}」未授权而唯一阻塞"
            f"（waiting_skill_authorization）。"
            f"禁止继续 {action}"
            + (f"「{want}」" if want else "")
            + "；"
            f"仅可 request_tool_expansion(skill_name={blocked_skill or '该Skill'}) "
            "获批后发送「继续」。不要改道申请其它备用 Skill（如 url-reader）。"
        ),
        "recovery": unique.get("recovery")
        or (
            f"request_tool_expansion(skill_name={blocked_skill}) 获批后再续跑。"
            if blocked_skill
            else "先完成当前唯一阻塞的授权再续跑。"
        ),
    }


def authorized_skill_names(task) -> set:
    """当前任务已授权 Skill 集合。"""
    live: set = set()
    if task is None:
        return live
    auth = dict(getattr(task, "auth_scope", None) or {})
    for key in ("allowed_skills", "granted_skills", "effective_allowlist", "allowlist"):
        for s in auth.get(key) or []:
            if s:
                live.add(str(s).strip())
    facts = _facts(task)
    for s in facts.get("granted_skills") or []:
        if s:
            live.add(str(s).strip())
    try:
        from orchestrator_integration.telemetry_context import get_telemetry_context

        ctx = get_telemetry_context()
        for s in getattr(ctx, "granted_skills", None) or []:
            if s:
                live.add(str(s).strip())
        commission = getattr(ctx, "commission", None)
        if commission is not None:
            for s in commission.primary_skills or []:
                if s:
                    live.add(str(s).strip())
            granted = commission.effective_allowlist()
            if granted:
                live |= set(granted)
    except Exception:
        pass
    return {x for x in live if x}


def missing_skills_for_stage(task, stage_id: str) -> List[str]:
    """某阶段声明的 Skill 中尚未授权的列表。"""
    facts = _facts(task)
    req_map = dict(facts.get("stage_skill_requirements") or {})
    if not req_map:
        req_map = stage_skill_requirements_from_plan(
            getattr(task, "stage_plan", None) or []
        )
    needed = list(req_map.get(str(stage_id or "").strip()) or [])
    if not needed:
        return []
    live = authorized_skill_names(task)
    return [s for s in needed if s not in live]


def has_unique_blocker(task, blocker_code: str = "") -> bool:
    facts = _facts(task)
    unique = dict(facts.get("unique_blocker") or {})
    code = str(unique.get("blocker_code") or "")
    if not blocker_code:
        return bool(code)
    return code == str(blocker_code)


def evaluate_stage_exit_fetch_conditions(
    task,
    *,
    tool_results: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """fetch_conditions 有入口证据且下一阶段 Skill 已授权 → 才可推进。"""
    if task is None:
        return {"ok": True}
    stage = str(getattr(task, "current_stage", "") or "")
    if stage != "fetch_conditions":
        return {"ok": True, "reason": "not_fetch_stage"}

    from orchestrator_integration.task_orchestrator.node_runtime import (
        orch_node_acceptance,
    )

    # 已有唯一阻塞则不再叠加 stall 诊断
    if has_unique_blocker(task):
        return {
            "ok": False,
            "block": False,
            "already_blocked": True,
            "blocker_code": (_facts(task).get("unique_blocker") or {}).get(
                "blocker_code"
            ),
        }

    facts_now = _facts(task)
    verdict = orch_node_acceptance(
        "fetch_conditions", tool_results or [], facts=facts_now
    )
    if not verdict.get("ok"):
        tools_since = effective_tools_without_business_progress(task)
        # 阻塞说明附带已入账证据，区分「没采到」与「采到了但未入账/未达标」
        evidence_bit = ""
        try:
            from orchestrator_integration.execute_flow_guard import (
                summarize_discovery_evidence,
            )

            evidence_bit = str(
                (summarize_discovery_evidence(facts_now) or {}).get("text") or ""
            )
        except Exception:
            evidence_bit = ""
        stall_limit = FETCH_CONDITIONS_STALL_TOOLS
        try:
            from orchestrator_integration.goal_artifacts import (
                is_product_frontend_lookup_goal,
                propose_storefront_candidate,
            )

            if is_product_frontend_lookup_goal("", facts_now):
                stall_limit = LOOKUP_FETCH_CONDITIONS_STALL_TOOLS
        except Exception:
            pass
        if tools_since >= stall_limit:
            reasons = [
                "fetch_conditions 未取得可推进证据且持续消耗工具预算。",
                str(verdict.get("reason") or "stage_not_accepted"),
            ]
            if evidence_bit:
                reasons.append(f"已入账发现：{evidence_bit}")
            recovery = (
                "补齐入口 URL/规则后推进；缺执行器或 Skill 时报告环境缺口并 blocked。"
                "停止重复诊断，勿继续烧预算。"
            )
            try:
                cand = propose_storefront_candidate(_goal_fc, facts_now)
                if cand:
                    recovery = (
                        f"停止重复 knowledge_search；直接打开并核验前台候选：{cand}；"
                        "console.log FINAL_URL/TITLE/HTTP。"
                    )
            except Exception:
                pass
            return {
                "ok": False,
                "block": True,
                "blocker_code": "fetch_conditions_stall",
                "wait_kind": "fetch_conditions_stall",
                "reasons": reasons,
                "recovery": recovery,
                "verdict": verdict,
            }
        return {"ok": True, "advance": False, "verdict": verdict}

    # 证据已具备：检查 check_executable 所需 Skill 是否已授权
    missing = missing_skills_for_stage(task, "check_executable")
    if missing:
        skill = missing[0]
        return {
            "ok": False,
            "block": True,
            "advance": False,
            "blocker_code": "waiting_skill_authorization",
            "wait_kind": "waiting_skill_authorization",
            "reasons": [
                f"条件检索已有入口证据，但无法转入 check_executable："
                f"Skill「{skill}」未授权。",
                f"本阶段后继所需: {', '.join(missing)}。",
                "检索到环境资料不能替代执行 Skill 授权。",
            ],
            "recovery": (
                f"调用 request_tool_expansion(skill_name={skill}) 完成授权后发送「继续」；"
                "禁止在未授权时重复尝试 playwright 执行。"
            ),
            "acceptance": {
                "blockers": [
                    {
                        "blocker_code": "waiting_skill_authorization",
                        "wait_kind": "waiting_skill_authorization",
                        "skill_name": skill,
                        "step": "check_executable",
                        "missing_skills": missing,
                    }
                ]
            },
            "verdict": verdict,
        }

    return {
        "ok": True,
        "advance": True,
        "verdict": verdict,
        "next_stage": "check_executable",
        "message": (
            "条件检索已具备入口证据且执行 Skill 已授权，"
            "转入 check_executable；仅实际切换阶段后业务进度才递增。"
        ),
    }


def apply_loop_block(task, decision: Dict[str, Any]) -> Dict[str, Any]:
    """将护栏决策落为任务 blocked（同码去重）。"""
    if not decision or not (decision.get("block") or decision.get("block_execute")):
        return {"action": "none"}
    decision = promote_block_decision(task, decision)
    code = str(decision.get("blocker_code") or "execution_loop_guard")
    if has_unique_blocker(task, code):
        # 同根因再来停止条件时挂接，而不是只返回 dedupe
        stop = str(
            decision.get("stop_condition")
            or (
                code
                if code in _STOP_CONDITION_CODES
                else ""
            )
            or ""
        )
        if stop and stop != code:
            return attach_related_stop_condition(task, stop, decision)
        if code in _STOP_CONDITION_CODES:
            return attach_related_stop_condition(task, code, decision)
        return {
            "action": "already_blocked_same_code",
            "status": "blocked",
            "blocker_code": code,
            "deduped": True,
        }

    # 已有更高优先级根因：新码只作停止条件，禁止覆盖授权缺口
    prev_unique = dict((_facts(task).get("unique_blocker") or {}))
    prev_code = str(prev_unique.get("blocker_code") or "")
    if prev_code and blocker_priority(prev_code) > blocker_priority(code):
        return attach_related_stop_condition(task, code, decision)

    try:
        from orchestrator_integration.failure_logging import log_failure_detail

        log_failure_detail(
            kind=code,
            tool="apply_loop_block",
            skill=str(decision.get("skill_name") or ""),
            task_id=str(getattr(task, "public_task_id", "") or ""),
            stage=str(getattr(task, "current_stage", "") or ""),
            reasons=list(decision.get("reasons") or []),
            recovery=str(decision.get("recovery") or ""),
            command=str(decision.get("command") or decision.get("tool_call_summary") or ""),
            extra={
                "root_cause": decision.get("root_cause") or "",
                "wait_kind": decision.get("wait_kind") or "",
                "candidate": decision.get("candidate_frontend_url") or "",
            },
        )
    except Exception:
        pass

    from orchestrator_integration.task_state_closure import _block_task

    reasons = list(decision.get("reasons") or [])
    if not reasons:
        reasons = [str(decision.get("message") or "执行循环护栏触发")]
    acceptance = dict(decision.get("acceptance") or {})
    if decision.get("root_cause"):
        acceptance["root_cause"] = decision.get("root_cause")
    if decision.get("stop_condition"):
        acceptance["stop_condition"] = decision.get("stop_condition")
    blockers = [
        b for b in (acceptance.get("blockers") or []) if isinstance(b, dict)
    ]
    if not any(str(b.get("blocker_code") or "") == code for b in blockers):
        blockers.append(
            {
                "blocker_code": code,
                "wait_kind": decision.get("wait_kind") or code,
                "skill_name": decision.get("skill_name") or "",
                "role": (
                    "root_cause"
                    if code not in _STOP_CONDITION_CODES
                    else "stop_condition"
                ),
                "step": str(getattr(task, "current_stage", "") or "execution"),
            }
        )
    stop = str(decision.get("stop_condition") or "")
    if stop and stop != code and not any(
        str(b.get("blocker_code") or "") == stop for b in blockers
    ):
        blockers.append(
            {
                "blocker_code": stop,
                "wait_kind": stop,
                "role": "stop_condition",
                "step": str(getattr(task, "current_stage", "") or "execution"),
            }
        )
    acceptance["blockers"] = blockers
    if decision.get("loop_guard"):
        acceptance["loop_guard"] = decision.get("loop_guard")
    else:
        acceptance["loop_guard"] = loop_guard_config_snapshot()
    if decision.get("tool_call_summary"):
        acceptance["tool_call_summary"] = decision.get("tool_call_summary")
    else:
        acceptance["tool_call_summary"] = summarize_tool_call_ledger(_facts(task))
    result = _block_task(
        task,
        blocker_code=code,
        reasons=reasons,
        recovery=str(
            decision.get("recovery")
            or "核对超时/环境后发送「继续」；禁止盲目重试同一失败。"
        ),
        acceptance=acceptance,
    )
    # 授权等待 / 无进展 / 数据冲突 / 降级：立即停 agent 循环，禁止再烧模型轮次
    if result.get("status") == "blocked" and code in {
        "waiting_skill_authorization",
        "skill_not_authorized",
        "no_business_progress_threshold",
        "fetch_conditions_stall",
        "identical_failure_cap",
        "list_query_failed",
        "action_not_allowed",
        "action_denied",
        "lookup_mapping_required",
        "data_conflict",
        "degraded_draft",
        "draft_human_handoff",
        "detail_read_limit",
        "detail_read_failed",
        "project_context_drift",
        "same_stage_no_progress",
        "same_call_no_evidence",
        "no_progress_wall_clock",
        "no_evidence_progress",
        "prep_stall",
        "evidence_gate_failed",
        "missing_evidence",
        "kb_rules_partial_or_miss",
        "report_consistency_conflict",
    }:
        try:
            facts = _facts(task)
            # 先落阻塞终态摘要，再 halt，避免补救/report 时任务已不可写
            reasons_txt = "；".join(str(x) for x in reasons[:4] if x)
            if reasons_txt and not facts.get("last_final_report"):
                facts["last_final_report"] = (
                    f"[blocked:{code}] {reasons_txt}"
                )[:8000]
            facts["halt_agent_loop"] = True
            facts["halt_agent_loop_reason"] = code
            facts["loop_guard"] = acceptance.get("loop_guard") or loop_guard_config_snapshot()
            if acceptance.get("tool_call_summary"):
                facts["last_tool_call_summary"] = acceptance.get("tool_call_summary")
            # 无进展看门狗字段：任务卡 / 对话 / 终态同源
            if acceptance.get("same_call_no_evidence") is not None:
                facts["same_call_no_evidence"] = dict(
                    acceptance.get("same_call_no_evidence") or {}
                )
            if acceptance.get("no_progress_wall_seconds") is not None:
                facts["no_progress_wall_seconds"] = int(
                    acceptance.get("no_progress_wall_seconds") or 0
                )
            try:
                unique = dict(facts.get("unique_blocker") or {})
                if decision.get("wait_kind"):
                    unique["wait_kind"] = decision.get("wait_kind")
                if acceptance.get("same_call_no_evidence"):
                    unique["same_call_no_evidence"] = acceptance.get(
                        "same_call_no_evidence"
                    )
                if acceptance.get("tool_call_summary"):
                    unique["tool_call_summary"] = acceptance.get("tool_call_summary")
                if acceptance.get("no_progress_wall_seconds") is not None:
                    unique["no_progress_wall_seconds"] = int(
                        acceptance.get("no_progress_wall_seconds") or 0
                    )
                facts["unique_blocker"] = unique
            except Exception:
                pass
            # 同步 structured_results 到任务卡口径
            try:
                from orchestrator_integration.execute_flow_guard import (
                    summarize_discovery_evidence as _sum_disc,
                )

                facts["progress_evidence_snapshot"] = _sum_disc(facts)
            except Exception:
                pass
            _save_facts(task, facts)
        except Exception:
            pass
    # 把停止条件写入 unique_blocker，供任务卡/终答关联展示
    if stop and result.get("status") == "blocked":
        try:
            facts = _facts(task)
            unique = dict(facts.get("unique_blocker") or {})
            unique["stop_condition"] = stop
            related = [
                str(x)
                for x in (unique.get("related_stop_conditions") or [])
                if x
            ]
            if stop not in related:
                related.append(stop)
            unique["related_stop_conditions"] = related[:6]
            if decision.get("skill_name"):
                unique["skill_name"] = decision.get("skill_name")
            facts["unique_blocker"] = unique
            _save_facts(task, facts)
        except Exception:
            pass
    return result


def resolve_task_zone(task) -> str:
    """本轮分区：优先 telemetry / commission，其次任务 facts。"""
    try:
        from orchestrator_integration.telemetry_context import get_telemetry_context

        ctx = get_telemetry_context()
        zone = str(getattr(ctx, "zone", "") or "").strip()
        if zone:
            return zone
        commission = getattr(ctx, "commission", None)
        if commission is not None:
            zone = str(getattr(commission, "zone_id", "") or "").strip()
            if zone:
                return zone
    except Exception:
        pass
    if task is None:
        return ""
    facts = _facts(task)
    return str(
        facts.get("zone_id") or facts.get("skill_zone") or ""
    ).strip()


def task_has_knowledge_hits(task) -> bool:
    """knowledge_search 已写入非空命中（≠ 检查点满足）。"""
    if task is None:
        return False
    facts = _facts(task)
    cache = facts.get("knowledge_search_cache")
    if isinstance(cache, dict):
        for entry in cache.values():
            if isinstance(entry, dict):
                text = str(entry.get("text") or "").strip()
                if text and not entry.get("empty"):
                    return True
            elif isinstance(entry, str) and entry.strip():
                return True
    disc = facts.get("discovery_evidence")
    if isinstance(disc, dict) and disc.get("kb_hits"):
        return True
    assess = facts.get("kb_rules_assessment")
    if isinstance(assess, dict) and (
        assess.get("hit") or assess.get("grade") in {"partial", "full"}
    ):
        return True
    return False


def book_knowledge_excerpt_into_facts(
    facts: Optional[Dict[str, Any]],
    excerpt: str,
    *,
    query: str = "",
    source: str = "knowledge_search",
) -> Dict[str, Any]:
    """把预检索/工具检索正文记入 facts，供 KB QA 收口判定命中。

    避免只吸收销售站 -web 主机（hosts=0）时 knowledge_search_cache / kb_hits
    仍为空，导致有实质终答仍被 incomplete-checkpoint 打成 blocked。
    """
    out = dict(facts or {})
    text = str(excerpt or "").strip()
    if not text:
        return out

    # 非空检索摘录 → 写入 cache（与工具侧 knowledge_search_cache 对齐）
    try:
        import hashlib

        from django.utils import timezone as _tz

        q = (query or "").strip()
        qkey = hashlib.sha1(
            f"{source}|{q.lower() or text[:80].lower()}".encode("utf-8")
        ).hexdigest()[:16]
        cache = dict(out.get("knowledge_search_cache") or {})
        prev = cache.get(qkey) if isinstance(cache.get(qkey), dict) else {}
        # 保留更长正文；不把非空覆盖成 empty
        if not (isinstance(prev, dict) and prev.get("empty") is False and len(
            str(prev.get("text") or "")
        ) >= len(text)):
            cache[qkey] = {
                "query": (q or text[:120])[:200],
                "text": text[:8000],
                "updated_at": _tz.now().isoformat(),
                "source": source,
            }
            if len(cache) > 24:
                for k in list(cache.keys())[: len(cache) - 24]:
                    cache.pop(k, None)
            out["knowledge_search_cache"] = cache
    except Exception:
        pass

    # discovery_evidence.kb_hits / kb_rules_assessment
    try:
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        out = absorb_discovery_into_facts(
            out,
            text[:6000],
            skill_name="knowledge_search",
            command=f"knowledge_search:{(query or source)[:200]}",
            stage_id=str(out.get("current_stage") or ""),
        )
    except Exception:
        pass

    # 销售站 -web 主机（查前站）；纯问答无主机时也无害
    try:
        from orchestrator_integration.goal_artifacts import (
            merge_kb_storefront_into_facts,
        )

        out = merge_kb_storefront_into_facts(out, text[:6000])
    except Exception:
        pass

    if int(out.get("lookup_kb_search_count") or 0) < 1:
        out["lookup_kb_search_count"] = 1
    return out


def should_soft_reject_kb_qa_optional_skill(
    task, *, skill_name: str = ""
) -> bool:
    """纯 KB QA：未冻结必需的 Skill 拒权不得升唯一阻塞（有知识命中时可交答）。

    不削弱 execute/automation：必需 Skill 或非 kb_qa / 无知识命中仍走硬阻塞。
    """
    if task is None:
        return False
    name = (skill_name or "").strip()
    required = set(frozen_required_skills(task))
    if name and name in required:
        return False
    if not task_has_knowledge_hits(task):
        return False
    zone = resolve_task_zone(task)
    if zone == "kb_qa":
        return True
    # 流结束时 telemetry zone 可能已空：无冻结必需 + 单步业务预算 ≈ 纯问答
    if required:
        return False
    budget = dict(getattr(task, "budget", None) or {})
    expected = int(budget.get("expected_business_steps") or 0)
    return expected <= 1


def is_dismissible_kb_qa_skill_auth_block(task) -> bool:
    """已落下的 waiting_skill_authorization 是否可因 KB QA 命中而撤销。"""
    if task is None:
        return False
    unique = dict(_facts(task).get("unique_blocker") or {})
    if str(unique.get("blocker_code") or "") != "waiting_skill_authorization":
        return False
    skill = str(unique.get("skill_name") or "").strip()
    return should_soft_reject_kb_qa_optional_skill(task, skill_name=skill)


def task_has_live_browser_execution(task) -> bool:
    """用例执行或浏览器已跑过时，终答不能再改写成纯知识库问答。"""
    if task is None:
        return False
    stage = str(getattr(task, "current_stage", "") or "")
    if stage in {"run_or_browser", "execute", "execute_testcase"}:
        return True
    facts = _facts(task)
    disc = facts.get("discovery_evidence")
    if isinstance(disc, dict) and (
        disc.get("page_observations") or disc.get("last_page_url")
    ):
        return True
    for row in facts.get("tool_call_ledger") or []:
        if not isinstance(row, dict):
            continue
        skill = str(row.get("skill_name") or row.get("skill") or "")
        if "playwright" in skill:
            return True
    return False


def should_complete_kb_qa_from_knowledge(
    task, *, response_text: str = ""
) -> bool:
    """纯问答：知识命中 + 实质终答 → 允许 completed（无冻结必需 Skill）。"""
    if task is None:
        return False
    if task_has_live_browser_execution(task):
        return False
    text = (response_text or "").strip()
    if not text:
        return False
    if not task_has_knowledge_hits(task):
        return False
    if frozen_required_skills(task):
        return False
    # A KB hit must never turn a real platform/read-only operation into chat QA.
    # Inspect the persisted business plan, because a one-step query is still a
    # business checkpoint even when the surrounding zone/telemetry says kb_qa.
    facts = _facts(task)
    plan = facts.get("task_plan") if isinstance(facts.get("task_plan"), dict) else {}
    try:
        from orchestrator_integration.execute_flow_guard import (
            business_checkpoint_ids_from_facts,
        )

        checkpoint_facts = dict(facts)
        checkpoint_facts.setdefault(
            "stage_plan", getattr(task, "stage_plan", None) or []
        )
        checkpoints = business_checkpoint_ids_from_facts(checkpoint_facts)
        # Legacy QA tasks contain a synthetic single 0/1 checkpoint. Explicit
        # platform checkpoints (list/detail/write/etc.) must still be verified.
        if checkpoints and not (
            resolve_task_zone(task) == "kb_qa"
            and set(checkpoints) == {"single"}
        ):
            return False
    except Exception:
        # Fail closed if a planned business operation cannot be classified.
        if plan.get("nodes"):
            return False
    unique = dict(_facts(task).get("unique_blocker") or {})
    code = str(unique.get("blocker_code") or "")
    if code and code not in {"waiting_skill_authorization", "business_steps_incomplete"}:
        return False
    if code == "waiting_skill_authorization":
        skill = str(unique.get("skill_name") or "").strip()
        if skill and skill in set(frozen_required_skills(task)):
            return False
    zone = resolve_task_zone(task)
    if zone == "kb_qa":
        return True
    budget = dict(getattr(task, "budget", None) or {})
    return int(budget.get("expected_business_steps") or 0) <= 1


def mark_kb_qa_budget_complete(task) -> None:
    """纯问答不含业务检查点；清除误生成的 0/1 业务预算，不伪造通过数。"""
    if task is None:
        return
    budget = dict(getattr(task, "budget", None) or {})
    budget["expected_business_steps"] = 0
    budget["completed_business_steps"] = 0
    try:
        type(task).objects.filter(pk=task.pk).update(
            budget=budget, updated_at=timezone.now()
        )
    except Exception:
        pass
    task.budget = budget
    facts = _facts(task)
    completed = set(facts.get("completed_stage_ids") or [])
    stage = str(getattr(task, "current_stage", "") or "").strip()
    if stage:
        completed.add(stage)
    if not completed:
        completed.add("single")
    facts["completed_stage_ids"] = sorted(completed)
    struct = dict(facts.get("structured_results") or {})
    # QA has no business evidence checkpoint. Remove only the synthetic
    # checkpoint projection; do not claim a business step passed without one.
    for key in (
        "checkpoint_total",
        "checkpoint_passed",
        "checkpoint_blocked",
        "checkpoint_failed",
        "checkpoint_expected",
        "checkpoint_missing_evidence",
        "checkpoint_all_passed",
    ):
        struct.pop(key, None)
    facts["structured_results"] = struct
    _save_facts(task, facts)


def clear_optional_kb_qa_skill_auth_block(task) -> Dict[str, Any]:
    """撤销可丢弃的 KB QA 可选 Skill 授权阻塞，允许交付知识问答。"""
    if task is None or not is_dismissible_kb_qa_skill_auth_block(task):
        return {"cleared": False, "action": "none"}
    facts = _facts(task)
    unique = dict(facts.get("unique_blocker") or {})
    skill = str(unique.get("skill_name") or "").strip()
    facts.pop("unique_blocker", None)
    facts["halt_agent_loop"] = False
    facts.pop("halt_agent_loop_reason", None)
    facts["platform_auth_blocked"] = False
    facts["kb_qa_skill_auth_dismissed"] = {
        "skill_name": skill,
        "at": timezone.now().isoformat(),
        "reason": "knowledge_hits_present",
    }
    _save_facts(task, facts)
    mark_kb_qa_budget_complete(task)
    acc = dict(getattr(task, "acceptance", None) or {})
    acc["ok"] = True
    acc["reasons"] = [
        "知识库已命中且终答可交付；已撤销非必需 Skill 的 waiting_skill_authorization。"
    ]
    acc["root_cause"] = ""
    acc["unique_blocker_code"] = ""
    acc["recovery"] = ""
    acc["kb_qa_delivered"] = True
    blockers = [
        b
        for b in (acc.get("blockers") or [])
        if isinstance(b, dict)
        and str(b.get("blocker_code") or "") != "waiting_skill_authorization"
    ]
    acc["blockers"] = blockers
    try:
        from orchestrator_integration.models import AgentTask

        AgentTask.objects.filter(pk=task.pk).update(
            status="running",
            acceptance=acc,
            error_message="",
            updated_at=timezone.now(),
        )
        task.status = "running"
        task.acceptance = acc
        task.error_message = ""
    except Exception:
        task.status = "running"
        task.acceptance = acc
    return {
        "cleared": True,
        "action": "dismiss_optional_skill_auth",
        "skill_name": skill,
        "status": "running",
    }


def block_skill_not_authorized(
    task,
    *,
    skill_name: str = "",
    message: str = "",
) -> Dict[str, Any]:
    """Skill 拒权后立即唯一阻塞，停止重试。"""
    if task is None:
        return {"action": "none"}
    name = (skill_name or "").strip() or "unknown"
    required = set(frozen_required_skills(task))
    is_required = name in required
    # kb_qa + 知识命中 + 非冻结必需：软拒，勿把问答卡死在 waiting_skill_authorization
    if should_soft_reject_kb_qa_optional_skill(task, skill_name=name):
        return {
            "action": "soft_reject",
            "status": str(getattr(task, "status", "") or "running"),
            "blocker_code": "",
            "soft_reject": True,
            "skill_name": name,
            "message": (
                message
                or f"Skill「{name}」不在本任务授权内，且非冻结必需 Skill。"
            ),
            "recovery": (
                "知识库已有命中：请直接基于 knowledge_search / 预检索结果作答；"
                "禁止再 read_skill_content 或 request_tool_expansion 阻挡问答交付。"
            ),
        }
    # 可选知识搜索缺失不得挡住已授权的用例/浏览器主路径
    zone = resolve_task_zone(task)
    if name == "knowledge_search" and not is_required and zone != "kb_qa":
        facts = _facts(task)
        kb_id = facts.get("knowledge_base_id") or facts.get("kb_id")
        facts["kb_unavailable"] = {
            "reason": "not_in_frozen_auth",
            "knowledge_base_configured": bool(kb_id),
            "skill_name": name,
        }
        unique = dict(facts.get("unique_blocker") or {})
        if str(unique.get("blocker_code") or "") in {
            "",
            "waiting_skill_authorization",
        }:
            facts.pop("unique_blocker", None)
            facts["halt_agent_loop"] = False
            facts.pop("halt_agent_loop_reason", None)
            facts["platform_auth_blocked"] = False
        _save_facts(task, facts)
        return {
            "action": "soft_reject",
            "status": str(getattr(task, "status", "") or "running"),
            "blocker_code": "",
            "soft_reject": True,
            "skill_name": name,
            "message": (
                "【知识库不可用】knowledge_search 不在冻结授权内"
                + ("，且未配置知识库 ID。" if not kb_id else "。")
            ),
            "recovery": (
                "请改用已授权的 loca-stude、api-automation 或 ui-automation 主路径继续；"
                "不要因可选的知识搜索缺失而阻塞浏览器或用例执行，也不要为此申请扩权。"
            ),
        }
    if is_required:
        reasons = [
            message
            or f"Skill「{name}」不在本任务授权内，已停止重复尝试。",
            "等待 Skill 授权；不是业务验收通过，也未自动转入下一阶段。",
            "已冻结为本阶段必需 Skill；禁止改道连续申请其它备用能力。",
        ]
        recovery = (
            f"调用 request_tool_expansion(skill_name={name}) 获批后发送「继续」；"
            "禁止在未授权时反复执行或改读其它 Skill 说明。"
        )
    else:
        reasons = [
            message
            or f"Skill「{name}」不在本任务授权内，且非当前冻结的必需 Skill。",
            "已停止重复尝试；请改回已授权主路径，勿把备用能力当新必需。",
        ]
        recovery = (
            "改用任务启动时冻结的已授权主类 Skill 继续；"
            f"不要为非必需的「{name}」反复 request_tool_expansion。"
            "若确需该备用能力，须先说明主路径失败证据。"
        )
    decision = {
        "block": True,
        "blocker_code": "waiting_skill_authorization",
        "wait_kind": "waiting_skill_authorization",
        "skill_name": name,
        "reasons": reasons,
        "recovery": recovery,
        "acceptance": {
            "blockers": [
                {
                    "blocker_code": "waiting_skill_authorization",
                    "wait_kind": "waiting_skill_authorization",
                    "skill_name": name,
                    "role": "root_cause",
                    "required_skill": is_required,
                    "step": str(getattr(task, "current_stage", "") or "tool_prep"),
                }
            ]
        },
    }
    return apply_loop_block(task, decision)


def _execute_progress_allows_skip_forced_relogin(facts: Dict[str, Any]) -> bool:
    """已有预览工作页 / 非登录业务 URL 时，续跑勿强制 loginAdminViaUC。"""
    pe = facts.get("preview_entry")
    if isinstance(pe, dict) and str(pe.get("url") or "").startswith("http"):
        return True
    forced = facts.get("forced_next_action")
    if isinstance(forced, dict) and str(forced.get("action") or "") in {
        "assert_on_preview",
        "click_row_preview",
    }:
        return True
    urls: list[str] = []
    disc = facts.get("discovery_evidence")
    if isinstance(disc, dict):
        urls.extend(str(u) for u in (disc.get("urls") or []) if u)
    for key in ("entry_url", "last_page_url", "working_page_url"):
        val = facts.get(key)
        if val:
            urls.append(str(val))
    blob = " ".join(urls).lower()
    if "goods-preview" in blob or "/#/" in blob:
        if "/login" not in blob and "sso" not in blob:
            return True
    return False


def _clear_identical_failure_cap_on_resume(
    task,
    *,
    stage: str = "",
    code: str = "identical_failure_cap",
) -> Dict[str, Any]:
    """清同类失败熔断粘滞；换策略续跑，默认不强制补登。"""
    facts = _facts(task)
    from_stage = stage or str(getattr(task, "current_stage", "") or "")
    facts.pop("unique_blocker", None)
    facts.pop("halt_agent_loop", None)
    facts.pop("halt_agent_loop_reason", None)
    facts["tools_since_business_progress"] = 0
    facts["tools_since_stage_progress"] = 0
    facts["identical_failure"] = {}
    facts["same_call_no_evidence"] = {}
    facts["stage_at_last_progress"] = from_stage
    facts = snapshot_progress_window(task, facts)
    facts["resume_cleared_identical_failure_cap"] = {
        "from_blocker": code,
        "from_stage": from_stage,
        "at": timezone.now().isoformat(),
    }
    # 已有非 blank 业务页 / 预览 → 跳过补登；否则也不强制（由下一脚本自行 login/goto）
    if _execute_progress_allows_skip_forced_relogin(facts) or facts.get(
        "playwright_succeeded"
    ) or facts.get("browser_ok"):
        facts.pop("session_login_required", None)
        facts.pop("session_login_required_reason", None)
        facts["resume_skipped_forced_relogin"] = True
    _save_facts(task, facts)
    try:
        type(task).objects.filter(pk=task.pk).update(
            status="running",
            error_message="",
            updated_at=timezone.now(),
        )
        task.status = "running"
        task.error_message = ""
    except Exception:
        task.status = "running"
    return {
        "ok": True,
        "action": "cleared_stall",
        "advanced": False,
        "from_stage": from_stage,
        "stage": from_stage,
        "blocker_code": "",
        "session_login_required": False,
        "message": (
            f"已清除同类失败熔断（原阻塞 {code}）；请换策略继续执行剩余用例，"
            "禁止原样重放失败指纹。"
        ),
        "recovery": (
            "同一 session_id 换策略执行（login/goto/断言）；"
            "模块列表未跑完时禁止交付。"
        ),
    }


def _resume_detail_read_limit_on_continue(
    task,
    *,
    stage: str = "",
) -> Dict[str, Any]:
    """「继续」时按当前事实重算详情上限。

    列表已入账且已读条数仍低于上限时，清停环并保留 detail_reads。
    上限仍用满时保持阻塞，不清已读记录。
    """
    from orchestrator_integration.execute_flow_guard import detail_read_cap

    facts = _facts(task)
    disc = dict(facts.get("discovery_evidence") or {})
    reads = list(disc.get("detail_reads") or [])
    auth = dict(getattr(task, "auth_scope", None) or {})
    cap = int(detail_read_cap(facts, None, auth_scope=auth) or 0)
    from_stage = stage or str(getattr(task, "current_stage", "") or "")
    if len(reads) < cap:
        facts.pop("unique_blocker", None)
        facts.pop("halt_agent_loop", None)
        facts.pop("halt_agent_loop_reason", None)
        facts.pop("detail_read_limit", None)
        if disc.get("detail_limit_hit"):
            disc.pop("detail_limit_hit", None)
            facts["discovery_evidence"] = disc
        skip_forced_relogin = _execute_progress_allows_skip_forced_relogin(facts)
        if skip_forced_relogin:
            facts.pop("session_login_required", None)
            facts.pop("session_login_required_reason", None)
            facts["resume_skipped_forced_relogin"] = True
        facts["resume_cleared_detail_read_limit"] = {
            "already": reads[:20],
            "cap": cap,
            "from_stage": from_stage,
            "at": timezone.now().isoformat(),
        }
        _save_facts(task, facts)
        try:
            type(task).objects.filter(pk=task.pk).update(
                status="running",
                error_message="",
                updated_at=timezone.now(),
            )
            task.status = "running"
            task.error_message = ""
        except Exception:
            task.status = "running"
        return {
            "ok": True,
            "action": "cleared_stall",
            "advanced": False,
            "from_stage": from_stage,
            "stage": from_stage,
            "blocker_code": "",
            "session_login_required": not skip_forced_relogin,
            "message": (
                f"当前详情读取上限 {cap}，已读 {len(reads)} 条，可继续读取；"
                "已读记录保留。"
            ),
        }
    return {
        "ok": False,
        "action": "keep_blocked",
        "blocker_code": "detail_read_limit",
        "stage": from_stage,
        "advanced": False,
        "message": (
            f"详情读取上限仍为 {cap}，已读 {reads}。"
            "发送「继续」不会抬高上限，也不会清空已读记录。"
        ),
        "recovery": str((facts.get("unique_blocker") or {}).get("recovery") or ""),
    }


def reset_evidence_progress_clock(
    facts: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """用户「继续」时重置无证据墙钟，避免隔夜空档立刻触发 no_evidence_progress。

    保留 last_evidence_signature：仍要求新证据才算进展，只是不把
    休息时间算进 wall_seconds。
    """
    out = dict(facts or {})
    out["tools_since_evidence_progress"] = 0
    out["last_evidence_progress_at"] = timezone.now().isoformat()
    out["same_call_no_evidence"] = {}
    out["no_progress_wall_seconds"] = 0
    return out


def _clear_no_progress_stall_on_resume(
    task,
    *,
    stage: str = "",
    code: str = "no_business_progress_threshold",
) -> Dict[str, Any]:
    """续跑时清除无进展粘滞；默认要求补登，已有预览工作页则跳过强制补登。

    不假装检查点已通过：只给新预算；若用例已入账则尝试推进到
    run_or_browser，避免卡在 query_cases 被同阶段阈值再次误杀。
    """
    facts = _facts(task)
    from_stage = stage or str(getattr(task, "current_stage", "") or "")
    facts.pop("unique_blocker", None)
    facts.pop("halt_agent_loop", None)
    facts.pop("halt_agent_loop_reason", None)
    facts["tools_since_business_progress"] = 0
    facts["tools_since_stage_progress"] = 0
    facts["prep_tool_calls"] = 0
    facts["identical_failure"] = {}
    facts = reset_evidence_progress_clock(facts)
    facts = reset_case_tool_counters(facts)
    facts["stage_at_last_progress"] = from_stage
    # prep 已归零后再记基线，下一窗从 0 起算；历史 used 仍留在总预算里
    facts = snapshot_progress_window(task, facts)
    facts.pop("progress_threshold_browser_grace_used", None)
    facts["resume_cleared_no_progress"] = {
        "from_blocker": code,
        "from_stage": from_stage,
        "at": timezone.now().isoformat(),
    }
    skip_forced_relogin = _execute_progress_allows_skip_forced_relogin(facts)
    try:
        from orchestrator_integration.execute_step_ledger import (
            mark_login_ready,
            require_session_relogin,
            sync_execute_ledger_from_discovery,
        )

        if skip_forced_relogin:
            # 预览页/业务 hash 已在：勿逼模型对 #/ 首页 fill username
            facts = mark_login_ready(facts, ready=True)
            facts.pop("session_login_required", None)
            facts.pop("session_login_required_reason", None)
            facts["resume_skipped_forced_relogin"] = True
        else:
            facts = require_session_relogin(
                facts, reason=f"resume_after_{code}"
            )
        facts = sync_execute_ledger_from_discovery(facts)
    except Exception:
        if not skip_forced_relogin:
            facts["session_login_required"] = True
    _save_facts(task, facts)

    new_stage = from_stage
    advanced = False
    # 用例已入账且仍停在 query_cases：尝试硬推进到浏览器/执行阶段
    if from_stage in {"query_cases", "query_case_list"} and discovery_cases_ready(
        facts
    ):
        try:
            from orchestrator_integration.task_orchestrator.node_runtime import (
                advance_orchestrator_on_task,
            )

            result = advance_orchestrator_on_task(
                task,
                tool_results=list(
                    [
                        "resume clear no_progress; cases ready → run_or_browser",
                        "session_login_required=1",
                    ]
                ),
            )
            if result.get("advanced"):
                advanced = True
                new_stage = str(
                    result.get("current_stage")
                    or getattr(task, "current_stage", "")
                    or from_stage
                )
                facts = _facts(task)
                facts["tools_since_business_progress"] = 0
                facts["tools_since_stage_progress"] = 0
                facts["stage_at_last_progress"] = new_stage
                facts = snapshot_progress_window(task, facts)
                # 推进后仍需补登
                try:
                    from orchestrator_integration.execute_step_ledger import (
                        require_session_relogin,
                    )

                    facts = require_session_relogin(
                        facts, reason=f"resume_after_{code}_stage_advanced"
                    )
                except Exception:
                    facts["session_login_required"] = True
                _save_facts(task, facts)
        except Exception:
            advanced = False

    try:
        type(task).objects.filter(pk=task.pk).update(status="running")
        task.status = "running"
    except Exception:
        task.status = "running"

    facts_now = _facts(task)
    need_login = bool(facts_now.get("session_login_required")) and not bool(
        facts_now.get("resume_skipped_forced_relogin")
    )
    msg = (
        f"已清除无进展粘滞（原阻塞 {code}）；计数归零。"
        + (
            "浏览器会话可能已失效：先完成登录（离开 /login）再继续业务探测。"
            if need_login
            else "已有预览/业务页证据：直接断言或点预览，勿对首页 fill 用户名。"
        )
    )
    if advanced:
        msg = (
            f"已从 {from_stage} 推进到 {new_stage}，并清除无进展粘滞；"
            + (
                "请先补登再执行 pending 用例。"
                if need_login
                else "沿用工作页继续 pending 用例。"
            )
        )
    return {
        "ok": True,
        "action": "cleared_stall" if not advanced else "advanced",
        "advanced": bool(advanced),
        "from_stage": from_stage,
        "stage": new_stage,
        "blocker_code": "",
        "session_login_required": bool(need_login),
        "message": msg,
        "recovery": (
            "同一 session_id 打开目标页；若落在 /login 或 SSO，"
            "立即 helpers.loginAdminViaUC / 表单登录；"
            "确认业务页后再点复选框/工具栏；禁止未登录重复空转探测。"
            if need_login
            else (
                "同一 session_id 回到 goods-preview / 业务工作页做断言；"
                "仅当 URL 含 /login 或 SSO 时再 loginAdminViaUC。"
            )
        ),
    }


def _has_execute_progress_for_resume(facts: Dict[str, Any]) -> bool:
    if _execute_progress_allows_skip_forced_relogin(facts):
        return True
    struct = dict(facts.get("structured_results") or {})
    if int(struct.get("checkpoint_passed") or 0) > 0:
        return True
    if struct.get("checkpoint_all_passed"):
        return True
    ledger = dict(facts.get("execute_ledger") or {})
    if ledger.get("pending_case_ids") or ledger.get("completed_case_ids"):
        return True
    return False


def evidence_gate_blocker_is_stale(task) -> bool:
    """检查点台账已全通过时，旧的 evidence_gate/missing_evidence 粘滞视为过期。

    进度卡若仍展示「证据门禁未通过」会与「检查点通过1/1」矛盾。
    """
    if task is None:
        return False
    facts = _facts(task)
    unique = dict(facts.get("unique_blocker") or {})
    code = str(
        unique.get("blocker_code")
        or unique.get("wait_kind")
        or unique.get("stop_condition")
        or ""
    )
    if code not in {"evidence_gate_failed", "missing_evidence"}:
        return False
    if str(facts.get("business_check_status") or "") == "failed":
        return False
    try:
        from orchestrator_integration.execute_flow_guard import (
            summarize_discovery_evidence,
        )
        from orchestrator_integration.task_state_closure import (
            incomplete_checkpoints,
        )

        # 先同步台账再判：与进度卡 evidence_summary 同一套口径
        chk = incomplete_checkpoints(task)
        facts = _facts(task)
        summary = summarize_discovery_evidence(facts)
        text = str(summary.get("text") or "")
        evidence_all_ok = (
            "检查点证据 通过" in text
            and "（未全通过）" not in text
            and "缺证据" not in text
        )
        return evidence_all_ok and not bool(chk.get("incomplete"))
    except Exception:
        struct = dict(facts.get("structured_results") or {})
        if list(struct.get("checkpoint_missing_evidence") or []):
            return False
        total = int(struct.get("checkpoint_total") or 0)
        passed = int(struct.get("checkpoint_passed") or 0)
        if total > 0:
            return bool(struct.get("checkpoint_all_passed")) and passed >= total
        return bool(struct.get("checkpoint_all_passed"))


def _has_real_failed_assertion_evidence(facts: Optional[Dict[str, Any]] = None) -> bool:
    """unique_blocker / execution_evidence 是否带有真实失败断言列表。"""
    fx = facts if isinstance(facts, dict) else {}
    ub = fx.get("unique_blocker") if isinstance(fx.get("unique_blocker"), dict) else {}
    assertions = ub.get("assertions") if isinstance(ub, dict) else None
    if isinstance(assertions, list) and any(
        isinstance(row, dict) and not row.get("passed") for row in assertions
    ):
        return True
    for row in fx.get("execution_evidence") or []:
        if not isinstance(row, dict) or row.get("status") != "failed":
            continue
        failed = [
            a
            for a in (row.get("assertions") or [])
            if isinstance(a, dict) and not a.get("passed")
        ]
        if failed:
            return True
    return False


def attempt_blocker_recovery(
    task,
    *,
    tool_results: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """用户「继续」时按唯一阻塞码尝试真实恢复。

    - 不得仅凭「继续」把 blocked 改成 running 却不改阶段
    - fetch_conditions_stall：有证据且授权齐全 → 真正推进到 check_executable
    - no_business_progress（非 fetch）：清粘滞计数 + 强制补登，可顺带推进 query_cases
    - waiting_skill_authorization：保持 blocked，说明缺哪个 Skill
    - assistant_deferred_executor_mount / execution_budget_exhausted_no_progress：
      清 halt 后续跑；预算加额后不得再短路
    - 恢复成功才清 unique_blocker，并返回 advanced/stage 事实
    """
    if task is None:
        return {"ok": False, "action": "none"}
    facts = _facts(task)
    unique = dict(facts.get("unique_blocker") or {})
    code = str(unique.get("blocker_code") or "")
    stage = str(getattr(task, "current_stage", "") or "")

    # 已有执行进展时：degraded_draft 粘滞不得挡住「继续」
    if code in {"degraded_draft", "draft_human_handoff"} and _has_execute_progress_for_resume(
        facts
    ):
        return _clear_no_progress_stall_on_resume(
            task, stage=stage, code=code or "degraded_draft"
        )

    # 同类失败熔断：用户已按恢复文案换策略发「继续」→ 清粘滞放行（勿强制补登）
    if code in {"identical_failure_cap", "list_query_failed"}:
        return _clear_identical_failure_cap_on_resume(
            task, stage=stage, code=code or "identical_failure_cap"
        )

    # assertion_failed 粘滞：常由无执行器/误分类留下；用户续跑应清 halt 再试
    # （真实断言失败也需「继续」换策略重试，勿一步 knowledge_search 后硬停）
    if code == "assertion_failed" or str(
        facts.get("halt_agent_loop_reason") or ""
    ) == "assertion_failed":
        # 通道已切 playwright / 无执行器：一并清 sticky business_check=passed
        if str(facts.get("business_check_status") or "") == "passed" and (
            facts.get("platform_executor_unavailable")
            or str((facts.get("executor_channel") or "")).lower() == "playwright"
            or not _has_real_failed_assertion_evidence(facts)
        ):
            facts = _facts(task)
            facts["business_check_status"] = "pending"
            _save_facts(task, facts)
        return _clear_identical_failure_cap_on_resume(
            task, stage=stage, code="assertion_failed"
        )

    # acceptance_failed 粘滞：上轮终验失败；用户「继续」须清 halt 再采/再验，
    # 禁止一步 browser 断言通过后仍 stop astream → awaiting_approval
    if code == "acceptance_failed" or str(
        facts.get("halt_agent_loop_reason") or ""
    ) == "acceptance_failed":
        return _clear_identical_failure_cap_on_resume(
            task, stage=stage, code="acceptance_failed"
        )

    # 模块覆盖未完成：续跑清粘滞，继续跑剩余用例
    if code == "module_case_coverage_incomplete":
        return _clear_identical_failure_cap_on_resume(
            task, stage=stage, code=code
        )

    # 助手把执行甩给用户（要求再发「继续」/重挂工具），或上轮预算耗尽后的粘滞。
    # 终答纠偏会把任务标成 blocked；用户再说「继续」必须清 halt 续跑。
    # 否则 keep_blocked 短路，模型进不去，预算加额也用不上。
    if code in {
        "assistant_deferred_executor_mount",
        "execution_budget_exhausted_no_progress",
    }:
        return _clear_no_progress_stall_on_resume(
            task, stage=stage, code=code
        )

    # 详情上限：按当前列表/只读事实重算。未用满则恢复读取；用满则保持阻塞。
    if code == "detail_read_limit":
        return _resume_detail_read_limit_on_continue(task, stage=stage)

    if code in {"evidence_gate_failed", "missing_evidence"} and evidence_gate_blocker_is_stale(
        task
    ):
        return _clear_no_progress_stall_on_resume(
            task, stage=stage, code=code or "evidence_gate_failed"
        )

    if code == "waiting_skill_authorization":
        skill = str(unique.get("skill_name") or "").strip()
        missing = missing_skills_for_stage(task, "check_executable") or (
            [skill] if skill else []
        )
        live = authorized_skill_names(task)
        still = [s for s in missing if s not in live]
        if still:
            return {
                "ok": False,
                "action": "keep_blocked",
                "blocker_code": "waiting_skill_authorization",
                "stage": stage,
                "advanced": False,
                "message": (
                    f"仍缺 Skill 授权：{', '.join(still)}。"
                    "阶段未变化；发送「继续」不会自动放行。"
                    f"请先 request_tool_expansion(skill_name={still[0]})。"
                ),
                "recovery": (
                    f"request_tool_expansion(skill_name={still[0]}) 获批后再继续；"
                    "服务端不会在未授权时把阶段切到 check_executable。"
                ),
            }
        # 授权已补齐：允许尝试阶段推进
        code = "fetch_conditions_stall"

    wait_kind = str(unique.get("wait_kind") or unique.get("stop_condition") or "")
    # 无进展粘滞（非 fetch_conditions）：用户「继续」清计数 + 强制补登。
    # 浏览器持久会话常在 idle_timeout 后掉线，续跑必须先 login 再点业务控件。
    # no_evidence_progress / 墙钟 / 同调用无证据：隔夜「继续」必须清粘滞并重置墙钟，
    # 否则首轮 blank/login 自愈会被 8万秒墙钟立刻再次拦死。
    if (
        code
        in {
            "no_business_progress_threshold",
            "no_evidence_progress",
            "same_call_no_evidence",
            "no_progress_wall_clock",
            "probe_without_case_completion",
            "tools_per_case_cap",
        }
        or wait_kind
        in {
            "no_business_progress_threshold",
            "same_stage_no_progress",
            "prep_stall",
            "no_evidence_progress",
            "same_call_no_evidence",
            "no_progress_wall_clock",
            "probe_without_case_completion",
            "tools_per_case_cap",
        }
    ) and stage not in {"fetch_conditions"} and code != "fetch_conditions_stall":
        return _clear_no_progress_stall_on_resume(
            task,
            stage=stage,
            code=code
            or wait_kind
            or "no_business_progress_threshold",
        )

    if stage == "fetch_conditions" or code in {
        "fetch_conditions_stall",
        "no_business_progress_threshold",
    }:
        exit_decision = evaluate_stage_exit_fetch_conditions(
            task, tool_results=tool_results
        )
        if exit_decision.get("advance"):
            try:
                from orchestrator_integration.task_orchestrator.node_runtime import (
                    advance_orchestrator_on_task,
                )

                advanced = advance_orchestrator_on_task(
                    task,
                    tool_results=list(tool_results or [])
                    + ["entry_url recovery continue"],
                )
            except Exception as exc:
                return {
                    "ok": False,
                    "action": "keep_blocked",
                    "blocker_code": code or "fetch_conditions_stall",
                    "stage": stage,
                    "advanced": False,
                    "message": f"尝试转入 check_executable 失败：{exc}",
                }
            if advanced.get("advanced"):
                facts = _facts(task)
                facts.pop("unique_blocker", None)
                facts.pop("halt_agent_loop", None)
                facts.pop("halt_agent_loop_reason", None)
                facts["tools_since_business_progress"] = 0
                facts["tools_since_stage_progress"] = 0
                facts["stage_at_last_progress"] = str(
                    advanced.get("current_stage")
                    or getattr(task, "current_stage", "")
                    or ""
                )
                facts = snapshot_progress_window(task, facts)
                _save_facts(task, facts)
                try:
                    type(task).objects.filter(pk=task.pk).update(status="running")
                    task.status = "running"
                except Exception:
                    pass
                new_stage = str(
                    advanced.get("current_stage")
                    or getattr(task, "current_stage", "")
                    or ""
                )
                return {
                    "ok": True,
                    "action": "advanced",
                    "advanced": True,
                    "from_stage": stage,
                    "stage": new_stage,
                    "blocker_code": "",
                    "message": (
                        f"已从 {stage} 真实推进到 {new_stage}；"
                        "业务进度仅在检查点有证据后递增。"
                    ),
                }
            return {
                "ok": False,
                "action": "keep_blocked",
                "blocker_code": code or "fetch_conditions_stall",
                "stage": stage,
                "advanced": False,
                "message": (
                    "未能切换阶段：编排未接受推进。"
                    f"当前仍为 {stage}，业务进度未变。"
                ),
            }
        if exit_decision.get("block"):
            apply_loop_block(task, exit_decision)
            return {
                "ok": False,
                "action": "keep_blocked",
                "blocker_code": exit_decision.get("blocker_code") or code,
                "stage": stage,
                "advanced": False,
                "message": "；".join(exit_decision.get("reasons") or [])
                or "阻塞条件未解除，阶段未变化。",
                "recovery": exit_decision.get("recovery") or "",
            }
        return {
            "ok": False,
            "action": "keep_blocked",
            "blocker_code": code or "fetch_conditions_stall",
            "stage": stage,
            "advanced": False,
            "message": (
                f"仍停在 {stage}：尚未取得可转入下一阶段的入口证据，"
                "也未发生阶段切换。仅发送「继续」不会放行。"
            ),
            "recovery": (
                "补齐入口 URL/规则证据，或修复环境/Skill 授权缺口后再继续；"
                "服务端只会在证据+授权齐全时把阶段切到 check_executable。"
            ),
        }

    if code:
        return {
            "ok": False,
            "action": "keep_blocked",
            "blocker_code": code,
            "stage": stage,
            "advanced": False,
            "message": (
                f"阻塞码 {code} 未自动解除；当前阶段 {stage or '(无)'}。"
                "发送「继续」不会假装已恢复。"
            ),
            "recovery": str(unique.get("recovery") or ""),
        }
    return {"ok": True, "action": "no_blocker", "advanced": False, "stage": stage}
