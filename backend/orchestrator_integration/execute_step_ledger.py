"""P0：用例执行步骤账本——硬推进、冻结后禁回退 discovery、pending 续跑。

与 stage_plan / task_plan 并存：后者管挂载与节点图，本账本管「当前业务步」与命令门禁。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence

STEP_LIST_MODULES = "list_modules"
STEP_LIST_CASES = "list_cases"
STEP_LOGIN_READY = "login_ready"
STEP_RUN_CASES = "run_cases"
STEP_DELIVER = "deliver"

_PIPELINE: Sequence[str] = (
    STEP_LIST_MODULES,
    STEP_LIST_CASES,
    STEP_LOGIN_READY,
    STEP_RUN_CASES,
    STEP_DELIVER,
)

_EXECUTE_PLAYBOOKS = frozenset(
    {
        "testcase_execute",
        "platform_write",
        "platform_read",
    }
)

_GET_MODULES_RE = re.compile(
    r"(?i)(--action\s+)?(get_modules|get_module_tree|list_modules)\b"
)
_GET_TESTCASES_RE = re.compile(
    r"(?i)(--action\s+)?(get_testcases|list_testcases)\b"
)
_EXECUTE_CASE_RE = re.compile(
    r"(?i)(--action\s+)?(execute_testcase|run_testcase|batch_run)\b"
)
_DISCOVERY_NOISE_RE = re.compile(
    r"(?i)(--action\s+)?(get_ui_pages|get_actuators|get_execution_records|"
    r"get_batch_records|get_env|list_files|list_task_suites|list_interface_cases|"
    r"list_api.?testcases)\b"
)
# 详情读单独匹配：run_cases 时对 pending 用例放行（取步骤供浏览器实测）
# get_testcase\b 不会命中 get_testcases（s 前无词界）
_DETAIL_READ_RE = re.compile(
    r"(?i)(--action\s+)?(get_testcase_detail|get_case_detail|get_testcase)\b"
)
_MODULE_ID_RE = re.compile(r"(?i)--module_id(?:\s+|=)(\d+)")
_CASE_ID_RE = re.compile(
    r"(?i)--(?:testcase_id|case_id|ui_testcase_id)(?:\s+|=)(\d+)"
)
# run_cases 步禁止的长探测：再 discovery / 猜前台，而不碰队首用例
# （get_testcase_detail 对 pending 另开白名单，不放进本正则）
_LONG_EXPLORE_RE = re.compile(
    r"(?i)page\.goto\s*\(|page\.request\.|PRODUCT_LINKS|"
    r"list_files|get_env\b|get_actuators|"
    r"get_execution_records|get_batch_records|knowledge_search|get_modules|get_testcases"
)
_LOGIN_HELPER_RE = re.compile(
    r"(?i)loginWithPassword|loginAdminViaUC|helpers\.login|/login"
)
# 注释里的用例号不能把纯扫描/dump 放成队首执行
_RUN_CASES_DUMP_RE = re.compile(
    r"(?i)page\.evaluate\s*\(|\.evaluate\s*\(|\$\$eval\s*\(|querySelectorAll\s*\("
)
_RUN_CASES_CASE_WORK_RE = re.compile(
    r"(?i)(?:\.click\s*\(|\.fill\s*\(|\.type\s*\(|\.press\s*\(|"
    r"\.selectOption\s*\(|\.check\s*\(|\.uncheck\s*\(|\.setInputFiles\s*\(|"
    r"openGoodsRow\s*\(|goods_row_action|clickTableAction|clickButton\s*\(|"
    r"page\.goto\s*\(|execute_testcase|run_testcase|"
    r"loginWithPassword|loginAdminViaUC|helpers\.login)"
)
# 浏览器批跑：同脚本可覆盖队首起连续若干 pending
_PENDING_BATCH_WINDOW = 5
FORCED_ACTION_EXECUTE_HEAD = "execute_head"
# 同轮服务端自动消费 pending 的上限（避免死循环烧预算）
PENDING_AUTO_CONSUME_MAX_PER_TURN = 3


def _explicit_case_bind_re(cid: str) -> re.Pattern:
    """显式绑定用例 id（禁止「脚本里碰巧出现数字」冒充）。"""
    esc = re.escape(str(cid))
    return re.compile(
        r"(?i)(?:"
        rf"--(?:testcase_id|case_id|ui_testcase_id)\s*(?:=|\s)\s*{esc}\b"
        rf"|(?:testcase_id|case_id)\s*[=:：]\s*{esc}\b"
        rf"|CASE[_-]{esc}\b"
        rf"|用例\s*(?:ID|id|编号)?\s*[=:：]?\s*{esc}\b"
        r")"
    )


def _is_pending_detail_read(command: str, pending: Sequence[Any]) -> bool:
    """是否对 pending（含队首）用例读详情——平台执行器不可用时浏览器实测需要步骤。"""
    cmd = command or ""
    if not pending:
        return False
    try:
        from orchestrator_integration.execute_flow_guard import (
            is_case_detail_read_command,
        )

        if not is_case_detail_read_command(cmd):
            return False
    except Exception:
        if not (_DETAIL_READ_RE.search(cmd) and not _GET_TESTCASES_RE.search(cmd)):
            return False
        if re.search(r"(?i)execute_testcase|run_testcase|batch_run", cmd):
            return False
    cid = _cmd_case_id(cmd)
    if not cid:
        return False
    allowed = {str(x) for x in pending if x is not None}
    return cid in allowed


def _detail_reads_done(facts: Optional[Dict[str, Any]]) -> set:
    disc = (facts or {}).get("discovery_evidence")
    if not isinstance(disc, dict):
        return set()
    return {str(x) for x in (disc.get("detail_reads") or []) if x is not None}


def _pending_head_detail_gate(
    facts: Optional[Dict[str, Any]],
    command: str,
    pending: Sequence[Any],
) -> Optional[Dict[str, Any]]:
    """run_cases 已登录：仅允许队首 1 次详情；已读则硬绑执行，禁止批量扫详情。"""
    if not pending or not _is_pending_detail_read(command or "", pending):
        return None
    blob = dict(facts or {})
    ledger = get_execute_ledger(blob)
    step = str(ledger.get("current_step") or "")
    if step not in {STEP_RUN_CASES, STEP_LOGIN_READY}:
        return None
    # 未登录仍允许多条 pending 详情（供登录后实测）
    if step == STEP_LOGIN_READY and not _login_ready(blob, ledger):
        return None
    if step == STEP_RUN_CASES and not _login_ready(blob, ledger):
        return None
    head = str(pending[0])
    cid = _cmd_case_id(command or "") or ""
    if cid != head:
        return {
            "status": "skipped",
            "reason": "execute_step_detail_head_only",
            "blocker_code": "execute_step_gate",
            "current_step": step,
            "next_case_id": head,
            "pending_case_ids": list(pending)[:12],
            "forced_next_action": FORCED_ACTION_EXECUTE_HEAD,
            "message": (
                f"当前步={step}：仅允许对队首 testcase_id={head} "
                "get_testcase_detail；禁止批量扫 pending 详情。"
                f"下一调用：{pending_drive_command_hint(blob)}"
            ),
        }
    if cid in _detail_reads_done(blob):
        return {
            "status": "skipped",
            "reason": "execute_step_detail_already_read",
            "blocker_code": "execute_step_gate",
            "current_step": step,
            "next_case_id": head,
            "pending_case_ids": list(pending)[:12],
            "forced_next_action": FORCED_ACTION_EXECUTE_HEAD,
            "message": (
                f"队首 {head} 详情已读过：禁止再 get_testcase_detail。"
                f"立刻执行：{pending_drive_command_hint(blob)}"
            ),
        }
    return None


def readonly_query_stops_at_list(facts: Optional[Dict[str, Any]]) -> bool:
    """只读查询只取模块/列表/详情，不得把列表结果推进到执行用例。"""
    try:
        from orchestrator_integration.readonly_list_continue import (
            readonly_query_forbids_execute,
        )

        return readonly_query_forbids_execute(facts)
    except Exception:
        blob = dict(facts or {})
        goal = blob.get("task_goal") if isinstance(blob.get("task_goal"), dict) else {}
        return bool(goal.get("do_not_execute") or str(goal.get("path") or "") == "readonly")


def is_execute_playbook(facts: Optional[Dict[str, Any]]) -> bool:
    pb = str((facts or {}).get("playbook_id") or "").strip()
    if pb in _EXECUTE_PLAYBOOKS:
        return True
    # 无 playbook 时：已有执行阶段计划也启用
    plan = (facts or {}).get("task_plan") or {}
    nodes = plan.get("nodes") if isinstance(plan, dict) else None
    if isinstance(nodes, list):
        ids = {
            str(n.get("node_id") or n.get("id") or "")
            for n in nodes
            if isinstance(n, dict)
        }
        if ids & {"query_cases", "run_or_browser", "execute_testcase"}:
            return True
    return False


def get_execute_ledger(facts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    raw = (facts or {}).get("execute_ledger")
    return dict(raw) if isinstance(raw, dict) else {}


def _frozen_module_id(facts: Dict[str, Any]) -> Optional[int]:
    ctx = dict(facts.get("query_context") or {})
    disc = dict(facts.get("discovery_evidence") or {})
    mid = (
        ctx.get("frozen_module_id")
        or ctx.get("module_id")
        or disc.get("list_module_id")
    )
    if mid in (None, ""):
        return None
    try:
        return int(mid)
    except (TypeError, ValueError):
        return None


def _list_frozen(facts: Dict[str, Any]) -> bool:
    disc = dict(facts.get("discovery_evidence") or {})
    return bool(disc.get("list_query_ok") and (disc.get("list_case_ids") or []))


def _pending_from_facts(facts: Dict[str, Any]) -> List[Any]:
    disc = dict(facts.get("discovery_evidence") or {})
    ledger = get_execute_ledger(facts)
    done = {
        str(x)
        for x in (ledger.get("completed_case_ids") or [])
        if x is not None
    }
    # detail_reads 只表示读过详情，不代表用例已跑完；勿从 pending 剔除
    pending: List[Any] = []
    listed = list(disc.get("list_case_ids") or disc.get("case_ids") or [])
    source = listed or list(ledger.get("pending_case_ids") or [])
    try:
        from orchestrator_integration.execute_flow_guard import plan_query_targets

        targets = plan_query_targets(facts)
        explicit = [
            x for x in (targets.get("explicit_case_ids") or []) if x not in (None, "")
        ]
        if explicit:
            source = explicit
        elif targets.get("list_count") not in (None, "") and not targets.get("count_all"):
            source = listed[: int(targets.get("list_count"))]
        elif targets.get("count_all"):
            source = listed
        goal = facts.get("task_goal") if isinstance(facts.get("task_goal"), dict) else {}
        for action in goal.get("actions") or []:
            if not isinstance(action, dict) or action.get("action") != "execute":
                continue
            if action.get("count_all"):
                source = listed
            elif action.get("count") not in (None, ""):
                source = (explicit or listed)[: int(action.get("count"))]
            break
    except Exception:
        pass
    for item in source:
        if item is None or str(item) in done:
            continue
        pending.append(item)
    return pending


def next_pending_case_id(facts: Optional[Dict[str, Any]]) -> str:
    """队首 pending 用例 id（字符串）；无则空串。"""
    pending = _pending_from_facts(dict(facts or {}))
    if not pending:
        ledger = get_execute_ledger(facts)
        pending = list(ledger.get("pending_case_ids") or [])
    return str(pending[0]) if pending else ""


def executor_channel(facts: Optional[Dict[str, Any]]) -> str:
    """当前执行通道：platform | playwright。"""
    blob = dict(facts or {})
    ch = str(blob.get("executor_channel") or "").strip().lower()
    if ch in {"platform", "playwright"}:
        return ch
    if blob.get("platform_executor_unavailable"):
        return "playwright"
    return "platform"


def format_playwright_batch_template(facts: Optional[Dict[str, Any]]) -> str:
    """平台执行器不可用时的批跑模板：走固化 helper 流水线（登录/行内/断言截图）。"""
    batch = pending_batch_case_ids(facts)
    if not batch:
        return ""
    try:
        from orchestrator_integration.run_case_pipeline import (
            format_run_case_helper_script,
        )

        script = format_run_case_helper_script(facts, case_id=batch[0])
        if script:
            return script
    except Exception:
        pass
    lines = [
        "// playwright 批跑模板（executor_channel=playwright）",
        f"// 须显式绑定队首 CASE_{batch[0]}；可同批：{', '.join('CASE_'+x for x in batch)}",
        "const cases = [" + ", ".join(batch) + "];",
        "for (const caseId of cases) {",
        "  console.log('CASE_' + caseId + '_START');",
        "  if (/\\/login/i.test(page.url())) {",
        "    await helpers.loginAdminViaUC(page, ADMIN_URL, user, pass);",
        "  }",
        "  // helpers.openGoodsRow / 详情步骤…",
        "  await page.screenshot({ path: 'case_' + caseId + '.png', fullPage: true });",
        "  console.log('CASE_' + caseId + '_DONE');",
        "}",
    ]
    return "\n".join(lines)


def pending_drive_command_hint(facts: Optional[Dict[str, Any]]) -> str:
    cid = next_pending_case_id(facts)
    if not cid:
        return ""
    batch = pending_batch_case_ids(facts)
    pipe_hint = ""
    try:
        from orchestrator_integration.run_case_pipeline import (
            ensure_run_case_pipeline,
            format_run_case_pipeline_hint,
        )

        blob = ensure_run_case_pipeline(dict(facts or {}), reason="drive_hint")
        pipe_hint = format_run_case_pipeline_hint(blob)
    except Exception:
        pipe_hint = ""
    if executor_channel(facts) == "playwright":
        ids = ",".join(batch) if batch else cid
        base = (
            f"playwright-skill 单脚本显式绑定 CASE_{cid}"
            + (f" 起连续批 [{ids}]" if len(batch) > 1 else "")
            + "；禁止再调 execute_testcase；按固化 helper 流水线执行。"
            + (
                " 模板：\n" + format_playwright_batch_template(facts)
                if batch
                else ""
            )
        )
        return base + (("\n" + pipe_hint) if pipe_hint else "")
    batch_note = ""
    if len(batch) > 1:
        ids = ",".join(batch)
        batch_note = (
            f"；同窗口可并行/串行跑 pending[:{len(batch)}]=[{ids}]"
            f"（须带 --testcase_id，禁止窗外跳号）"
        )
    base = (
        "python ui_automation_tools.py --action execute_testcase "
        f"--testcase_id {cid} --wait_result"
        + batch_note
        + "；失败则切 playwright helper 流水线。"
    )
    return base + (("\n" + pipe_hint) if pipe_hint else "")


def pending_batch_case_ids(facts: Optional[Dict[str, Any]]) -> List[str]:
    """队首起连续窗口内的 pending id（字符串）。"""
    pending = _pending_from_facts(dict(facts or {}))
    if not pending:
        ledger = get_execute_ledger(facts)
        pending = list(ledger.get("pending_case_ids") or [])
    out: List[str] = []
    for item in pending[:_PENDING_BATCH_WINDOW]:
        if item is None:
            continue
        out.append(str(item))
    return out


def build_forced_execute_head(facts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """续跑/门禁用的强制下一步：跑队首（可附带批跑窗口 + 固化流水线）。"""
    blob = dict(facts or {})
    try:
        from orchestrator_integration.run_case_pipeline import ensure_run_case_pipeline

        blob = ensure_run_case_pipeline(blob, reason="forced_head")
    except Exception:
        pass
    cid = next_pending_case_id(blob)
    batch = pending_batch_case_ids(blob)
    pipe = dict(blob.get("run_case_pipeline") or {})
    return {
        "action": FORCED_ACTION_EXECUTE_HEAD,
        "next_case_id": cid,
        "batch_case_ids": batch,
        "command_hint": pending_drive_command_hint(blob),
        "pipeline_step": str(pipe.get("step") or ""),
        "pipeline_channel": str(pipe.get("channel") or ""),
        "message": (
            f"强制下一步：执行队首 testcase_id={cid}；"
            "禁止无用例绑定的 page.goto/knowledge_search；"
            + (
                f"允许同脚本显式绑定连续批 {batch}。"
                if len(batch) > 1
                else ""
            )
            + (
                f" 流水线 step={pipe.get('step')} channel={pipe.get('channel')}。"
                if pipe.get("step")
                else ""
            )
        ),
    }


def format_pending_queue_drive(facts: Optional[Dict[str, Any]]) -> str:
    """run_cases 步强制队首驱动文案（hint / resume / runtime_notices）。"""
    blob = dict(facts or {})
    ledger = get_execute_ledger(blob)
    if not ledger.get("enabled"):
        return ""
    if str(ledger.get("current_step") or "") != STEP_RUN_CASES:
        return ""
    if not _login_ready(blob, ledger):
        return ""
    cid = next_pending_case_id(blob)
    if not cid:
        return ""
    hint = pending_drive_command_hint(blob)
    pending = list(ledger.get("pending_case_ids") or [])[:8]
    batch = pending_batch_case_ids(blob)
    return (
        "【pending 队列驱动】current_step=run_cases。"
        f"下一调用优先跑队首用例 testcase_id={cid}："
        f"{hint}。"
        "仅允许对队首 1 次 get_testcase_detail 取步骤，随即必须实测/execute；"
        "禁止批量扫详情、禁止 get_testcases/get_modules/无目标长探测 "
        "page.goto/page.request/knowledge_search；"
        f"禁止跳号。可同脚本显式绑定连续批 {batch}。"
        f"pending≈{pending}"
    )


def schedule_pending_auto_consume(
    facts: Optional[Dict[str, Any]],
    *,
    reason: str = "",
) -> Dict[str, Any]:
    """用例入账/空闲后：写入 forced_next_action=execute_head，供同轮续跑硬消费队首。"""
    out = dict(facts or {})
    if not run_cases_pending_active(out):
        return out
    try:
        from orchestrator_integration.execution_loop_control import (
            is_human_wait_blocker,
        )

        if is_human_wait_blocker(out):
            return out
    except Exception:
        pass
    try:
        from orchestrator_integration.run_case_pipeline import ensure_run_case_pipeline

        out = ensure_run_case_pipeline(out, reason=reason or "auto_consume")
    except Exception:
        pass
    prior_forced = out.get("forced_next_action")
    prior_action = (
        str((prior_forced or {}).get("action") or "")
        if isinstance(prior_forced, dict)
        else ""
    )
    # 预览强制优先于队首执行
    if prior_action not in {"click_row_preview", "assert_on_preview"}:
        out["forced_next_action"] = build_forced_execute_head(out)
    meta = dict(out.get("pending_auto_consume") or {})
    meta["scheduled"] = True
    meta["reason"] = str(reason or "pending_drive")[:120]
    meta["next_case_id"] = next_pending_case_id(out)
    meta["batch_case_ids"] = pending_batch_case_ids(out)
    try:
        from django.utils import timezone as _tz

        meta["at"] = _tz.now().isoformat()
    except Exception:
        pass
    out["pending_auto_consume"] = meta
    return out


def bump_pending_auto_consume_attempt(
    facts: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """同轮每触发一次服务端 pending 续跑 +1。"""
    out = dict(facts or {})
    meta = dict(out.get("pending_auto_consume") or {})
    meta["turn_attempts"] = int(meta.get("turn_attempts") or 0) + 1
    out["pending_auto_consume"] = meta
    return out


def apply_pending_queue_on_resume(facts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """续跑时把队首驱动写入 resume_plan.hint，并设 forced_next_action=execute_head。"""
    out = dict(facts or {})
    note = format_pending_queue_drive(out)
    if not note:
        return out
    out = schedule_pending_auto_consume(out, reason="resume_pending_queue")
    # 预览强制优先于队首执行（入口未找到时先点预览）
    prior_forced = out.get("forced_next_action")
    prior_action = (
        str((prior_forced or {}).get("action") or "")
        if isinstance(prior_forced, dict)
        else ""
    )
    if prior_action not in {"click_row_preview", "assert_on_preview"}:
        out["forced_next_action"] = build_forced_execute_head(out)
    rp = dict(out.get("resume_plan") or {})
    prior = str(rp.get("hint") or "").strip()
    if note not in prior:
        rp["hint"] = (note + (" " + prior if prior else "")).strip()
    rp["pending_queue_drive"] = True
    rp["next_case_id"] = next_pending_case_id(out)
    if isinstance(out.get("forced_next_action"), dict):
        rp["forced_next_action"] = dict(out["forced_next_action"])
    out["resume_plan"] = rp
    return out


def run_cases_pending_active(facts: Optional[Dict[str, Any]]) -> bool:
    """是否处于 run_cases 且仍有 pending（效率门禁/反空转用）。"""
    blob = dict(facts or {})
    ledger = get_execute_ledger(blob)
    if not ledger.get("enabled"):
        return False
    if str(ledger.get("current_step") or "") != STEP_RUN_CASES:
        return False
    if readonly_query_stops_at_list(blob):
        return False
    pending = list(ledger.get("pending_case_ids") or []) or _pending_from_facts(blob)
    return bool(pending) and _login_ready(blob, ledger)


def explicit_case_bound_in_command(command: str, case_id: str) -> bool:
    """命令是否显式绑定指定 case_id（非裸数字子串）。"""
    cid = str(case_id or "").strip()
    if not cid or not cid.isdigit():
        return False
    return bool(_explicit_case_bind_re(cid).search(command or ""))


def command_is_run_cases_probe_dump(command: str) -> bool:
    """run_cases 下只扫描/dump、没有用例操作的脚本。"""
    cmd = command or ""
    if not _RUN_CASES_DUMP_RE.search(cmd):
        return False
    if _RUN_CASES_CASE_WORK_RE.search(cmd):
        return False
    if _DETAIL_READ_RE.search(cmd) and not _GET_TESTCASES_RE.search(cmd):
        return False
    return True


def command_binds_pending_batch(
    command: str,
    pending: Sequence[Any],
    *,
    require_head: bool = True,
) -> bool:
    """浏览器脚本是否显式绑定队首（及可选连续批内 id）。"""
    if not pending:
        return False
    head = str(pending[0])
    window = [str(x) for x in pending[:_PENDING_BATCH_WINDOW] if x is not None]
    if require_head and not explicit_case_bound_in_command(command, head):
        return False
    # 额外出现的显式 id 必须落在窗口内
    found: List[str] = []
    for cid in window:
        if explicit_case_bound_in_command(command, cid):
            found.append(cid)
    if require_head and head not in found:
        return False
    return bool(found)


_LOGIN_URL_RE = re.compile(r"/login(?:/|$|\?|#)|#/login", re.I)


def page_looks_like_login(url: str = "", text: str = "") -> bool:
    """URL 或正文是否像登录页（续跑会话失效时强制补登）。"""
    u = (url or "").strip()
    # 持久会话 idle 后常见空白页，等同会话丢失
    if not u or u in {"about:blank", "about:blank#blocked", "chrome://newtab/"}:
        return True
    blob = f"{u}\n{text or ''}"
    if _LOGIN_URL_RE.search(blob):
        return True
    # SSO / UC 登录落地
    if re.search(r"(?i)uc\.|oauth|/authorize|认证登录", blob) and re.search(
        r"(?i)login|登录|password|密码|username|账号", blob
    ):
        return True
    return False


def _login_ready(facts: Dict[str, Any], ledger: Dict[str, Any]) -> bool:
    # 续跑/会话失效：显式要求重新登录，不得因「无验证码」默认放行
    if facts.get("session_login_required"):
        return False
    if ledger.get("login_ready") is True:
        return True
    if facts.get("captcha_wait") and not (
        dict(facts.get("captcha_wait") or {}).get("resume_submitted")
    ):
        return False
    unique = dict(facts.get("unique_blocker") or {})
    code = str(unique.get("blocker_code") or unique.get("wait_kind") or "")
    if code in {"waiting_user_captcha", "captcha_required"}:
        return False
    # 无验证码阻塞且已进入/完成过浏览器或执行证据 → 视为可跑
    if facts.get("halt_agent_loop_reason") == "waiting_user_captcha":
        return False
    return bool(ledger.get("login_ready")) or not bool(facts.get("captcha_wait"))


def seed_execute_ledger(
    facts: Optional[Dict[str, Any]],
    *,
    playbook_id: str = "",
    force: bool = False,
) -> Dict[str, Any]:
    """任务启动/立项时写入执行账本。已存在且非 force 则只对齐冻结字段。"""
    out = dict(facts or {})
    if playbook_id:
        out["playbook_id"] = str(playbook_id).strip()
    if not is_execute_playbook(out) and str(playbook_id or "").strip() not in _EXECUTE_PLAYBOOKS:
        return out

    existing = get_execute_ledger(out)
    if existing and not force:
        # 对齐冻结模块与 pending
        return sync_execute_ledger_from_discovery(out)

    frozen = _frozen_module_id(out)
    if frozen is not None:
        step = STEP_LIST_CASES
    else:
        step = STEP_LIST_MODULES
    if _list_frozen(out):
        step = STEP_LOGIN_READY if not _login_ready(out, {}) else STEP_RUN_CASES

    out["execute_ledger"] = {
        "version": 1,
        "enabled": True,
        "current_step": step,
        "pipeline": list(_PIPELINE),
        "frozen_module_id": frozen,
        "pending_case_ids": _pending_from_facts(out),
        "completed_case_ids": list(existing.get("completed_case_ids") or [])[:500],
        "login_ready": bool(existing.get("login_ready")),
        "hard_advance": True,
    }
    return sync_execute_ledger_from_discovery(out)


def sync_execute_ledger_from_discovery(
    facts: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """discovery / captcha 变化后推进 current_step 与 pending。"""
    out = dict(facts or {})
    if not is_execute_playbook(out) and not get_execute_ledger(out).get("enabled"):
        return out
    ledger = get_execute_ledger(out)
    if not ledger.get("enabled") and not is_execute_playbook(out):
        return out
    if not ledger:
        return seed_execute_ledger(out, playbook_id=str(out.get("playbook_id") or ""))

    frozen = _frozen_module_id(out)
    if frozen is not None:
        ledger["frozen_module_id"] = frozen

    pending = _pending_from_facts(out)
    ledger["pending_case_ids"] = pending

    step = str(ledger.get("current_step") or STEP_LIST_MODULES)
    login_ok = _login_ready(out, ledger)
    ledger["login_ready"] = bool(login_ok)

    if frozen is None and step == STEP_LIST_MODULES:
        pass
    elif frozen is not None and step == STEP_LIST_MODULES:
        step = STEP_LIST_CASES

    if _list_frozen(out):
        if readonly_query_stops_at_list(out):
            step = STEP_DELIVER
        elif step in {STEP_LIST_MODULES, STEP_LIST_CASES}:
            step = STEP_LOGIN_READY if not login_ok else STEP_RUN_CASES
        elif step == STEP_LOGIN_READY and login_ok:
            step = STEP_RUN_CASES

    if step == STEP_RUN_CASES and not pending:
        # 有列表但 pending 空：全部完成或无可跑 → 交付
        disc = dict(out.get("discovery_evidence") or {})
        if disc.get("list_case_ids") or ledger.get("completed_case_ids"):
            step = STEP_DELIVER

    # 仍卡在验证码 / 会话需补登：不得跳到 run
    captcha = dict(out.get("captcha_wait") or {})
    unique = dict(out.get("unique_blocker") or {})
    captcha_block = bool(captcha) and not captcha.get("resume_submitted")
    captcha_block = captcha_block or str(
        unique.get("blocker_code") or ""
    ) in {"waiting_user_captcha", "captcha_required"}
    session_relogin = bool(out.get("session_login_required"))
    if (captcha_block or session_relogin) and step in {
        STEP_RUN_CASES,
        STEP_DELIVER,
    }:
        step = STEP_LOGIN_READY
        ledger["login_ready"] = False

    ledger["current_step"] = step
    ledger["enabled"] = True
    ledger["next_case_id"] = str(pending[0]) if pending else ""
    ledger["queue_drive"] = bool(
        step == STEP_RUN_CASES and pending and ledger.get("login_ready")
    )
    out["execute_ledger"] = ledger
    return out


def mark_case_completed(
    facts: Optional[Dict[str, Any]],
    case_id: Any,
    *,
    login_ready: Optional[bool] = None,
) -> Dict[str, Any]:
    out = dict(facts or {})
    ledger = get_execute_ledger(out)
    if not ledger.get("enabled"):
        out = seed_execute_ledger(out)
        ledger = get_execute_ledger(out)
    if case_id is not None and str(case_id).strip():
        done = [
            str(x)
            for x in (ledger.get("completed_case_ids") or [])
            if x is not None
        ]
        cid = str(case_id)
        if cid not in done:
            done.append(cid)
        ledger["completed_case_ids"] = done[:500]
        pending = [
            x
            for x in (ledger.get("pending_case_ids") or [])
            if str(x) != cid
        ]
        ledger["pending_case_ids"] = pending
    if login_ready is not None:
        ledger["login_ready"] = bool(login_ready)
    out["execute_ledger"] = ledger
    # 队首切换：清零单用例/探针计数，避免上一案 tools_per_case_cap 卡死后续
    try:
        from orchestrator_integration.execution_loop_control import (
            reset_case_tool_counters,
        )

        out = reset_case_tool_counters(out)
    except Exception:
        out["tools_on_current_case"] = 0
        out["probe_without_case_completion"] = 0
    out = sync_execute_ledger_from_discovery(out)
    # 入账后立刻调度下一队首，减少「等模型再想一步」的空档
    return schedule_pending_auto_consume(out, reason="case_completed")


def mark_login_ready(
    facts: Optional[Dict[str, Any]], *, ready: bool = True
) -> Dict[str, Any]:
    out = dict(facts or {})
    ledger = get_execute_ledger(out)
    if not ledger:
        out = seed_execute_ledger(out)
        ledger = get_execute_ledger(out)
    ledger["login_ready"] = bool(ready)
    if ready:
        out.pop("session_login_required", None)
    else:
        out["session_login_required"] = True
    out["execute_ledger"] = ledger
    out = sync_execute_ledger_from_discovery(out)
    if ready:
        out = schedule_pending_auto_consume(out, reason="login_ready")
    return out


def require_session_relogin(
    facts: Optional[Dict[str, Any]], *, reason: str = ""
) -> Dict[str, Any]:
    """续跑或观测到 /login 时：强制 login_ready=False，禁止跳过登录。"""
    out = dict(facts or {})
    out["session_login_required"] = True
    if reason:
        out["session_login_required_reason"] = str(reason)[:240]
    return mark_login_ready(out, ready=False)


def _cmd_module_id(command: str) -> Optional[int]:
    m = _MODULE_ID_RE.search(command or "")
    if not m:
        return None
    try:
        return int(m.group(1))
    except (TypeError, ValueError):
        return None


def _cmd_case_id(command: str) -> Optional[str]:
    m = _CASE_ID_RE.search(command or "")
    return m.group(1) if m else None


def assert_execute_step_allowed(
    facts: Optional[Dict[str, Any]],
    command: str,
    *,
    skill_name: str = "",
) -> Optional[Dict[str, Any]]:
    """命令门禁：违规返回可 JSON 序列化的 reject dict；放行返回 None。"""
    blob = dict(facts or {})
    ledger = get_execute_ledger(blob)
    if not ledger.get("enabled") and not is_execute_playbook(blob):
        return None
    if not ledger.get("hard_advance", True):
        return None
    # 懒种子：执行剧本但尚未落账本
    if not ledger.get("enabled"):
        blob = seed_execute_ledger(blob)
        ledger = get_execute_ledger(blob)

    step = str(ledger.get("current_step") or STEP_LIST_MODULES)
    skill = (skill_name or "").strip()
    # skill 名并入命令串，堵住 builtin knowledge_search 等无 command 的通道
    cmd = f"{skill}\n{command or ''}".strip()
    frozen = ledger.get("frozen_module_id")
    if frozen is None:
        frozen = _frozen_module_id(blob)
    list_frozen = _list_frozen(blob)
    pending = list(ledger.get("pending_case_ids") or []) or _pending_from_facts(blob)

    # pending 详情读：run_cases 已登录时仅队首 1 次；否则放行取步骤
    _detail_gate = _pending_head_detail_gate(blob, command or "", pending)
    if isinstance(_detail_gate, dict) and _detail_gate:
        return _detail_gate
    if _is_pending_detail_read(command or "", pending):
        return None

    # run_cases + pending：硬拒 knowledge_search（含仅 skill 名）
    if (
        step == STEP_RUN_CASES
        and pending
        and _login_ready(blob, ledger)
        and (
            skill.lower() == "knowledge_search"
            or re.search(r"(?i)\bknowledge_search\b", command or "")
        )
    ):
        head = str(pending[0])
        return {
            "status": "skipped",
            "reason": "execute_step_no_kb_on_run_cases",
            "blocker_code": "execute_step_gate",
            "current_step": step,
            "next_case_id": head,
            "forced_next_action": FORCED_ACTION_EXECUTE_HEAD,
            "message": (
                "run_cases 步禁止 knowledge_search；"
                f"请直接执行队首 testcase_id={head}："
                f"{pending_drive_command_hint(blob)}"
            ),
        }

    # ---- 回退 discovery ----
    if _GET_MODULES_RE.search(cmd):
        if list_frozen or step in {
            STEP_LIST_CASES,
            STEP_LOGIN_READY,
            STEP_RUN_CASES,
            STEP_DELIVER,
        }:
            # 列表未冻结且仍在 list_modules：允许
            if step == STEP_LIST_MODULES and not list_frozen and frozen is None:
                return None
            if step == STEP_LIST_MODULES and not list_frozen:
                return None
            return {
                "status": "skipped",
                "reason": "execute_step_no_rediscovery",
                "blocker_code": "execute_step_gate",
                "current_step": step,
                "frozen_module_id": frozen,
                "message": (
                    f"执行账本当前步={step}，用例列表已冻结或已越过模块发现。"
                    "禁止再 get_modules；请按 pending 用例执行或回答阻塞原因。"
                ),
            }

    if _GET_TESTCASES_RE.search(cmd):
        mid = _cmd_module_id(cmd)
        if mid is None and (frozen is not None or step != STEP_LIST_MODULES):
            return {
                "status": "skipped",
                "reason": "execute_step_module_id_required",
                "blocker_code": "execute_step_gate",
                "current_step": step,
                "frozen_module_id": frozen,
                "message": (
                    "get_testcases 必须带 --module_id。"
                    + (
                        f"请使用已冻结 module_id={int(frozen)}。"
                        if frozen is not None
                        else "请先 get_modules 再传入具体 module_id。"
                    )
                ),
            }
        if (
            frozen is not None
            and mid is not None
            and int(mid) != int(frozen)
            and (list_frozen or step in {STEP_RUN_CASES, STEP_LOGIN_READY, STEP_DELIVER})
        ):
            return {
                "status": "skipped",
                "reason": "stay_on_locked_module",
                "blocker_code": "execute_step_gate",
                "current_step": step,
                "locked_module_id": int(frozen),
                "command_module_id": int(mid),
                "message": (
                    f"已锁定 module_id={int(frozen)}。"
                    "不要再拉其他模块全量列表；从 pending 用例继续执行。"
                ),
            }
        # 已进入跑用例/交付：禁止再刷列表（同模块也不行）
        if step in {STEP_RUN_CASES, STEP_DELIVER} and list_frozen:
            return {
                "status": "skipped",
                "reason": "execute_step_list_frozen",
                "blocker_code": "execute_step_gate",
                "current_step": step,
                "pending_case_ids": pending[:12],
                "message": (
                    f"用例列表已冻结，当前步={step}。"
                    "禁止再 get_testcases；请对 pending 调用 execute_testcase "
                    f"或浏览器实测。pending≈{pending[:8]}"
                ),
            }

    # 非 pending 的详情读：仍视为空转 discovery
    if (
        _DETAIL_READ_RE.search(cmd)
        and not _GET_TESTCASES_RE.search(cmd)
        and step in {STEP_LOGIN_READY, STEP_RUN_CASES, STEP_DELIVER}
        and not _is_pending_detail_read(cmd, pending)
    ):
        return {
            "status": "skipped",
            "reason": "execute_step_no_noise_discovery",
            "blocker_code": "execute_step_gate",
            "current_step": step,
            "pending_case_ids": pending[:12],
            "message": (
                f"当前步={step}：仅允许对 pending 用例 get_testcase_detail；"
                f"请带 pending id（队首优先）。pending≈{pending[:8]}"
            ),
        }

    if _DISCOVERY_NOISE_RE.search(cmd) and step in {
        STEP_LOGIN_READY,
        STEP_RUN_CASES,
        STEP_DELIVER,
    }:
        return {
            "status": "skipped",
            "reason": "execute_step_no_noise_discovery",
            "blocker_code": "execute_step_gate",
            "current_step": step,
            "message": (
                f"当前步={step}：禁止 get_ui_pages/get_actuators/"
                "get_execution_records 等空转 discovery；"
                "请执行 pending 用例或处理登录/验证码。"
            ),
        }

    if _EXECUTE_CASE_RE.search(cmd):
        if step == STEP_LOGIN_READY and not _login_ready(blob, ledger):
            return {
                "status": "skipped",
                "reason": "execute_step_login_not_ready",
                "blocker_code": "waiting_user_captcha"
                if (blob.get("captcha_wait") or {})
                else "execute_step_gate",
                "current_step": step,
                "message": (
                    "仍停在 login_ready（验证码/登录未完成）。"
                    "禁止强行 execute_testcase；先完成登录挑战或等待用户回复验证码。"
                ),
            }
        if step in {STEP_LIST_MODULES, STEP_LIST_CASES} and not list_frozen:
            return {
                "status": "skipped",
                "reason": "execute_step_list_first",
                "blocker_code": "execute_step_gate",
                "current_step": step,
                "message": (
                    "尚未冻结用例列表，禁止提前 execute_testcase。"
                    "请先带 module_id 完成 get_testcases。"
                ),
            }
        # 队列驱动：允许队首起连续批窗口内 id；窗外禁止跳号
        if step == STEP_RUN_CASES and pending and _login_ready(blob, ledger):
            head = str(pending[0])
            window = {str(x) for x in pending[:_PENDING_BATCH_WINDOW] if x is not None}
            cid = _cmd_case_id(command or "") or _cmd_case_id(cmd) or ""
            # playwright 通道：禁平台 execute，改批跑模板
            if executor_channel(blob) == "playwright":
                return {
                    "status": "skipped",
                    "reason": "execute_step_channel_playwright",
                    "blocker_code": "platform_executor_unavailable",
                    "current_step": step,
                    "next_case_id": head,
                    "executor_channel": "playwright",
                    "message": (
                        "executor_channel=playwright：禁止再调 execute_testcase。"
                        f"{pending_drive_command_hint(blob)}"
                    ),
                }
            if cid and cid not in window:
                batch_ids = pending_batch_case_ids(blob)
                return {
                    "status": "skipped",
                    "reason": "execute_step_pending_batch_window",
                    "blocker_code": "execute_step_gate",
                    "current_step": step,
                    "next_case_id": head,
                    "command_case_id": cid,
                    "batch_case_ids": batch_ids,
                    "pending_case_ids": pending[:12],
                    "message": (
                        f"pending 批窗口驱动：仅允许 {batch_ids} 内的 "
                        f"testcase_id（队首优先 {head}），"
                        f"禁止窗外跳号执行 {cid}。"
                        f"请运行：{pending_drive_command_hint(blob)}"
                    ),
                }
            if not cid:
                return {
                    "status": "skipped",
                    "reason": "execute_step_pending_id_required",
                    "blocker_code": "execute_step_gate",
                    "current_step": step,
                    "next_case_id": head,
                    "message": (
                        "execute_testcase 必须带 --testcase_id。"
                        f"下一队首为 {head}："
                        f"{pending_drive_command_hint(blob)}"
                    ),
                }

    # run_cases：注释绑定用例号也不能放行纯扫描。队首必须有真实操作或跳转。
    if (
        step == STEP_RUN_CASES
        and pending
        and _login_ready(blob, ledger)
        and command_is_run_cases_probe_dump(command or "")
    ):
        head = str(pending[0])
        return {
            "status": "skipped",
            "reason": "execute_step_probe_dump",
            "blocker_code": "execute_step_gate",
            "current_step": step,
            "next_case_id": head,
            "pending_case_ids": pending[:12],
            "forced_next_action": FORCED_ACTION_EXECUTE_HEAD,
            "message": (
                f"run_cases 不能只扫描页面链接或 dump DOM。"
                f"注释里的用例号不算执行队首 {head}。"
                f"请打开对应用例页面并执行步骤：{pending_drive_command_hint(blob)}"
            ),
        }

    # run_cases：禁止长探测/再 discovery，逼回队首执行
    if (
        step == STEP_RUN_CASES
        and pending
        and _login_ready(blob, ledger)
        and _LONG_EXPLORE_RE.search(cmd)
        and not _EXECUTE_CASE_RE.search(cmd)
        and not _LOGIN_HELPER_RE.search(cmd)
    ):
        head = str(pending[0])
        # 仅显式绑定队首（或含队首的连续批）才放行；禁止裸数字子串冒充
        if command_binds_pending_batch(command or "", pending, require_head=True):
            return None
        if re.search(
            r"(?i)openGoodsRow|goods_row_action|button\s*[:=]\s*['\"]?预览",
            command or "",
        ):
            return None
        return {
            "status": "skipped",
            "reason": "execute_step_no_long_explore",
            "blocker_code": "execute_step_gate",
            "current_step": step,
            "next_case_id": head,
            "pending_case_ids": pending[:12],
            "forced_next_action": FORCED_ACTION_EXECUTE_HEAD,
            "message": (
                "run_cases 步禁止长探测/再 discovery（page.goto、page.request、"
                "get_execution_records、get_testcases、knowledge_search 等）。"
                "浏览器脚本须显式绑定队首 "
                f"（--testcase_id/--case_id/CASE_{head}），"
                f"可同批连续 {pending_batch_case_ids(blob)}。"
                f"下一调用优先：{pending_drive_command_hint(blob)}；"
                "若需步骤可先 get_testcase_detail --testcase_id "
                f"{head}。"
            ),
        }

    # forced execute_head：非登录/非队首绑定/非详情 → 拒
    forced = blob.get("forced_next_action")
    if (
        isinstance(forced, dict)
        and str(forced.get("action") or "") == FORCED_ACTION_EXECUTE_HEAD
        and step == STEP_RUN_CASES
        and pending
        and _login_ready(blob, ledger)
        and not _LOGIN_HELPER_RE.search(cmd)
        and not _is_pending_detail_read(command or "", pending)
        and not _EXECUTE_CASE_RE.search(cmd)
        and not command_binds_pending_batch(command or "", pending, require_head=True)
        and not re.search(
            r"(?i)openGoodsRow|goods_row_action|button\s*[:=]\s*['\"]?预览",
            command or "",
        )
    ):
        # 纯观测/探针也拒
        if re.search(
            r"(?i)page\.|screenshot|goto\(|knowledge_search|get_modules|get_testcases",
            cmd,
        ):
            head = str(pending[0])
            return {
                "status": "skipped",
                "reason": "execute_step_forced_head",
                "blocker_code": "execute_step_gate",
                "current_step": step,
                "next_case_id": head,
                "forced_next_action": FORCED_ACTION_EXECUTE_HEAD,
                "message": str(forced.get("message") or "")
                or (
                    f"forced_next_action=execute_head：请先跑队首 {head}："
                    f"{pending_drive_command_hint(blob)}"
                ),
            }

    return None


def format_execute_ledger_hint(facts: Optional[Dict[str, Any]]) -> str:
    """注入系统提示：当前步与 pending，禁止回退。"""
    blob = dict(facts or {})
    ledger = get_execute_ledger(blob)
    if not ledger.get("enabled"):
        return ""
    step = str(ledger.get("current_step") or "")
    frozen = ledger.get("frozen_module_id")
    pending = list(ledger.get("pending_case_ids") or [])[:10]
    done = list(ledger.get("completed_case_ids") or [])[:8]
    lines = [
        "【执行账本·硬推进】",
        f"- current_step={step} hard_advance=True",
    ]
    if frozen is not None:
        lines.append(f"- frozen_module_id={frozen}（禁止换模块重新 discovery）")
    if pending:
        lines.append(
            "- pending_case_ids="
            + ",".join(str(x) for x in pending)
            + "（只跑这些，禁止 get_modules 回流）"
        )
    if done:
        lines.append("- completed_case_ids=" + ",".join(str(x) for x in done))
    lines.append(f"- login_ready={bool(ledger.get('login_ready'))}")
    if blob.get("session_login_required"):
        lines.append(
            "- session_login_required=True："
            "浏览器会话可能已失效；先 helpers.loginAdminViaUC / 表单登录到业务页，"
            "确认 URL 离开 /login 后再跑用例；禁止未登录直接点列表复选框。"
        )
    if step == STEP_LIST_MODULES:
        lines.append("- 本步只允许 get_modules；拿到模块后带 module_id 拉用例。")
    elif step == STEP_LIST_CASES:
        lines.append(
            "- 本步只允许 get_testcases --module_id <冻结或选定模块>；禁止无 module_id。"
            "只要前 N 条时带 --limit，只要某等级时带 --level，明确全部时带 --all。"
            "20 只是默认页大小，不能当成查询总数或执行范围。"
        )
    elif step == STEP_LOGIN_READY:
        lines.append(
            "- 本步处理登录/验证码；未就绪禁止 execute_testcase；禁止再 discovery。"
        )
    elif step == STEP_RUN_CASES:
        head = next_pending_case_id(blob)
        lines.append(
            "- 本步 pending 队列驱动：只跑队首，禁止跳号、禁止长探测；"
            "按固化 helper 流水线（平台优先 / Playwright helper）。"
        )
        if head:
            lines.append(
                f"- 下一调用必须：{pending_drive_command_hint(blob)}"
            )
        drive = format_pending_queue_drive(blob)
        if drive:
            lines.append("- " + drive)
        try:
            from orchestrator_integration.case_run_facts import format_case_queue_hint

            queue_hint = format_case_queue_hint(blob)
            if queue_hint:
                lines.append(queue_hint)
        except Exception:
            pass
        try:
            from orchestrator_integration.run_case_pipeline import (
                format_run_case_pipeline_hint,
            )

            ph = format_run_case_pipeline_hint(blob)
            if ph:
                lines.append(ph)
        except Exception:
            pass
    elif step == STEP_DELIVER:
        lines.append("- 本步汇总交付/断言；禁止重新拉模块或列表。")
    return "\n".join(lines)


def absorb_command_into_ledger(
    facts: Optional[Dict[str, Any]],
    *,
    command: str = "",
    skill_name: str = "",
    tool_succeeded: bool = False,
    page_url: str = "",
    summary: str = "",
) -> Dict[str, Any]:
    """工具成功后根据命令类型推进账本（配合 discovery absorb）。"""
    out = sync_execute_ledger_from_discovery(dict(facts or {}))
    if not get_execute_ledger(out).get("enabled"):
        return out
    cmd = command or ""
    skill = (skill_name or "").strip().lower()
    obs_blob = f"{page_url or ''}\n{summary or ''}"
    # 单用例固化流水线微步进
    try:
        from orchestrator_integration.run_case_pipeline import (
            advance_run_case_pipeline,
        )

        out = advance_run_case_pipeline(
            out,
            command=cmd,
            summary=f"{summary or ''}\n{page_url or ''}",
            tool_succeeded=bool(tool_succeeded),
            skill_name=skill,
        )
    except Exception:
        pass

    # 浏览器落在登录页 / SSO：会话失效，强制补登
    browserish = skill in {
        "playwright-skill",
        "playwright-cli",
        "browser-use",
        "execute_skill_script",
    } or bool(re.search(r"(?i)page\.|helpers\.login|goto\(", cmd))
    if browserish and page_looks_like_login(page_url, summary):
        out = require_session_relogin(
            out, reason=f"observed_login_page:{str(page_url or '')[:120]}"
        )
        return sync_execute_ledger_from_discovery(out)

    if tool_succeeded and _EXECUTE_CASE_RE.search(cmd):
        cid = _cmd_case_id(cmd)
        if cid:
            out = mark_case_completed(out, cid, login_ready=True)
        else:
            out = mark_login_ready(out, ready=True)
    login_script = bool(
        re.search(
            r"(?i)loginAdminViaUC|loginWithPassword|helpers\.login|填.*验证码|"
            r"submit.*login|page\.fill\(.*password|getByLabel\(.*密码|"
            r"page\.fill\(|\.fill\(",
            cmd,
        )
    )
    left_login = bool(page_url) and not page_looks_like_login(page_url, "")
    entered_backend = bool(
        re.search(
            r"(?i)panelboard|product/manage|goods-list|wangXIang|"
            r"/product/index/tkid/",
            f"{page_url or ''}\n{summary or ''}",
        )
    )
    if tool_succeeded and (login_script or entered_backend):
        # 脚本登录离开 /login 并进入后台 → ready，不限助手函数名
        if not (out.get("captcha_wait") or {}) and (
            left_login or entered_backend
        ) and not page_looks_like_login(page_url, summary):
            if page_url and page_looks_like_login(page_url, ""):
                out = require_session_relogin(out, reason="login_still_on_login")
            else:
                out = mark_login_ready(out, ready=True)
        elif page_url and page_looks_like_login(page_url, "") and login_script:
            out = require_session_relogin(out, reason="login_helper_still_on_login")
    # Playwright 业务页（非 login）且有断言/探测信号 → 视为已登录可跑
    if (
        tool_succeeded
        and browserish
        and page_url
        and not page_looks_like_login(page_url, summary)
        and re.search(
            r"(?i)JUDGE_|ASSERT_|ENTRY_VISIBILITY|VISIBLE_BUTTONS|"
            r"business_check|STEP_PASS|用例",
            obs_blob + "\n" + cmd,
        )
    ):
        out = mark_login_ready(out, ready=True)
    return sync_execute_ledger_from_discovery(out)
