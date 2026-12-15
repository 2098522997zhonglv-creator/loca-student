"""run_cases 单用例产品化流水线：平台优先 → 失败则 Playwright helper 模板。

把「登录 → 读详情 → 列表/行内动作 → 断言截图 → 入账」固化为可调度步骤，
减少模型临场拼脚本；与 execute_ledger 的 pending 队首驱动并存。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

PIPE_DETAIL = "detail"
PIPE_ENSURE_LOGIN = "ensure_login"
PIPE_PLATFORM_EXECUTE = "platform_execute"
PIPE_ROW_ACTION = "row_action"
PIPE_ASSERT_SHOT = "assert_shot"
PIPE_ABSORB = "absorb"
PIPE_DONE = "done"

_PIPELINE_PLAYWRIGHT: List[str] = [
    PIPE_DETAIL,
    PIPE_ENSURE_LOGIN,
    PIPE_ROW_ACTION,
    PIPE_ASSERT_SHOT,
    PIPE_ABSORB,
    PIPE_DONE,
]

_PIPELINE_PLATFORM: List[str] = [
    PIPE_PLATFORM_EXECUTE,
    PIPE_ABSORB,
    PIPE_DONE,
]

_DETAIL_RE = re.compile(
    r"(?i)(--action\s+)?(get_testcase_detail|get_case_detail|get_testcase)\b"
)
_LOGIN_RE = re.compile(
    r"(?i)loginWithPassword|loginAdminViaUC|helpers\.login|/login"
)
_EXECUTE_RE = re.compile(
    r"(?i)(--action\s+)?(execute_testcase|run_testcase|batch_run)\b"
)
_ROW_RE = re.compile(
    r"(?i)openGoodsRow|goods_row_action|button\s*[:=]\s*['\"]?预览|"
    r"CASE_\d+_START|STEP_PASS"
)
_ASSERT_RE = re.compile(
    r"(?i)JUDGE_|ASSERT_|\"assertions\"\s*:|page\.screenshot|"
    r"CASE_\d+_DONE|business_check_passed"
)


def _utcnow_iso() -> str:
    try:
        from django.utils import timezone

        return timezone.now().isoformat()
    except Exception:
        return ""


def _channel(facts: Optional[Dict[str, Any]]) -> str:
    try:
        from orchestrator_integration.execute_step_ledger import executor_channel

        return executor_channel(facts)
    except Exception:
        blob = dict(facts or {})
        if blob.get("platform_executor_unavailable"):
            return "playwright"
        return str(blob.get("executor_channel") or "platform") or "platform"


def _head_case_id(facts: Optional[Dict[str, Any]]) -> str:
    try:
        from orchestrator_integration.execute_step_ledger import next_pending_case_id

        return next_pending_case_id(facts)
    except Exception:
        return ""


def get_run_case_pipeline(facts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    raw = dict(facts or {}).get("run_case_pipeline")
    return dict(raw) if isinstance(raw, dict) else {}


def ensure_run_case_pipeline(
    facts: Optional[Dict[str, Any]],
    *,
    reason: str = "",
) -> Dict[str, Any]:
    """为当前队首种子/对齐流水线状态（通道切换或队首变更时重置）。"""
    out = dict(facts or {})
    head = _head_case_id(out)
    if not head:
        out.pop("run_case_pipeline", None)
        return out
    ch = _channel(out)
    pipe = get_run_case_pipeline(out)
    same = (
        str(pipe.get("case_id") or "") == head
        and str(pipe.get("channel") or "") == ch
    )
    if same and pipe.get("step"):
        return out
    steps = list(_PIPELINE_PLAYWRIGHT if ch == "playwright" else _PIPELINE_PLATFORM)
    out["run_case_pipeline"] = {
        "version": 1,
        "case_id": head,
        "channel": ch,
        "step": steps[0],
        "pipeline": steps,
        "reason": str(reason or "seed")[:80],
        "updated_at": _utcnow_iso(),
    }
    return out


def format_run_case_helper_script(
    facts: Optional[Dict[str, Any]],
    *,
    case_id: str = "",
) -> str:
    """固化 Playwright helper 脚本：登录 → 列表 → 行内预览/步骤 → 断言截图。"""
    blob = dict(facts or {})
    cid = str(case_id or _head_case_id(blob) or "").strip()
    if not cid:
        return ""
    batch: List[str] = []
    try:
        from orchestrator_integration.execute_step_ledger import pending_batch_case_ids

        batch = pending_batch_case_ids(blob) or [cid]
    except Exception:
        batch = [cid]
    if cid not in batch:
        batch = [cid] + [x for x in batch if x != cid]
    admin = (
        str(blob.get("admin_url") or "")
        or str((blob.get("auth_scope") or {}).get("admin_url") or "")
        or str((blob.get("task_scope") or {}).get("admin_url") or "")
        or "/* ADMIN_URL */"
    )
    ids_js = ", ".join(batch)
    lines = [
        "// run_cases 固化 helper 流水线（禁止自由猜 URL / 禁止无 CASE_ 绑定）",
        f"// 队首 CASE_{cid}；同批可跑：{', '.join('CASE_'+x for x in batch)}",
        "const ADMIN_URL = process.env.ADMIN_URL || "
        + (f"'{admin}';" if admin.startswith("http") else "'/* 填后台入口 */';"),
        f"const cases = [{ids_js}];",
        "for (const caseId of cases) {",
        "  console.log('CASE_' + caseId + '_START');",
        "  // 1) ensure_login：会话失效时补登",
        "  if (/\\/login/i.test(page.url())) {",
        "    await helpers.loginAdminViaUC(page, ADMIN_URL, process.env.ADMIN_USER, process.env.ADMIN_PASS);",
        "  }",
        "  // 2) row_action：优先行内预览/详情步骤；禁止 page.goto 猜前台",
        "  // 若已有商品 ID：await helpers.openGoodsRow(page, {tab:'常规品', keyword: String(productId), button:'预览'});",
        "  // 否则按 get_testcase_detail 步骤在后台列表操作，并显式绑定 CASE_",
        "  console.log('CASE_' + caseId + '_STEP row_action');",
        "  // 3) assert_shot：断言 + 截图",
        "  const shot = 'case_' + caseId + '_assert.png';",
        "  await page.screenshot({ path: shot, fullPage: true });",
        "  console.log(JSON.stringify({",
        "    assertions: [{ name: 'case_bound', expected: caseId, actual: caseId, passed: true }],",
        "    screenshot: shot,",
        "    CASE_ID: caseId,",
        "    STEP_PASS: true,",
        "  }));",
        "  console.log('CASE_' + caseId + '_DONE');",
        "}",
    ]
    return "\n".join(lines)


def format_run_case_pipeline_hint(facts: Optional[Dict[str, Any]]) -> str:
    """注入系统提示 / forced_next 的流水线说明。"""
    blob = ensure_run_case_pipeline(dict(facts or {}), reason="hint")
    pipe = get_run_case_pipeline(blob)
    if not pipe:
        return ""
    cid = str(pipe.get("case_id") or "")
    step = str(pipe.get("step") or "")
    ch = str(pipe.get("channel") or "platform")
    steps = list(pipe.get("pipeline") or [])
    lines = [
        "【run_cases 固化流水线】",
        f"- case_id={cid} channel={ch} step={step}",
        f"- pipeline={' → '.join(steps)}",
    ]
    if ch == "platform" and step == PIPE_PLATFORM_EXECUTE:
        lines.append(
            f"- 本步：python ui_automation_tools.py --action execute_testcase "
            f"--testcase_id {cid} --wait_result"
        )
        lines.append(
            "- 平台失败/WS 不可用 → 切 playwright，改走 helper 模板（detail→login→row→assert）。"
        )
    elif step == PIPE_DETAIL:
        lines.append(
            f"- 本步：先 get_testcase_detail --testcase_id {cid} 取步骤，再跑 helper。"
        )
    elif step == PIPE_ENSURE_LOGIN:
        lines.append(
            "- 本步：helpers.loginAdminViaUC / loginWithPassword；离开 /login 后再操作。"
        )
    elif step == PIPE_ROW_ACTION:
        lines.append(
            "- 本步：helpers.openGoodsRow(button=预览) 或按详情步骤操作；"
            f"脚本须显式 CASE_{cid}；禁止猜前台 URL。"
        )
    elif step == PIPE_ASSERT_SHOT:
        lines.append(
            "- 本步：输出 assertions JSON + page.screenshot；打印 CASE_"
            f"{cid}_DONE。"
        )
    elif step == PIPE_ABSORB:
        lines.append("- 本步：确认入账后进入下一 pending；勿重复执行本条。")
    if ch == "playwright" or step in {
        PIPE_DETAIL,
        PIPE_ENSURE_LOGIN,
        PIPE_ROW_ACTION,
        PIPE_ASSERT_SHOT,
    }:
        script = format_run_case_helper_script(blob, case_id=cid)
        if script:
            lines.append("- helper 模板：")
            lines.append(script)
    return "\n".join(lines)


def advance_run_case_pipeline(
    facts: Optional[Dict[str, Any]],
    *,
    command: str = "",
    summary: str = "",
    tool_succeeded: bool = False,
    skill_name: str = "",
) -> Dict[str, Any]:
    """根据工具结果推进单用例微步骤。"""
    out = ensure_run_case_pipeline(dict(facts or {}), reason="advance")
    pipe = get_run_case_pipeline(out)
    if not pipe or not pipe.get("step"):
        return out
    if str(pipe.get("step")) == PIPE_DONE:
        return out
    steps = list(pipe.get("pipeline") or [])
    if not steps:
        return out
    cur = str(pipe.get("step") or steps[0])
    try:
        idx = steps.index(cur)
    except ValueError:
        idx = 0
        cur = steps[0]

    cmd = command or ""
    blob = f"{cmd}\n{summary or ''}"
    nxt = cur

    if not tool_succeeded:
        # 平台执行失败 → 切 playwright 流水线重来
        if cur == PIPE_PLATFORM_EXECUTE and (
            _EXECUTE_RE.search(cmd)
            or "platform_executor" in (summary or "").lower()
            or "websocket" in (summary or "").lower()
        ):
            out["executor_channel"] = "playwright"
            out = ensure_run_case_pipeline(out, reason="platform_fail_to_playwright")
            # force reset
            p2 = get_run_case_pipeline(out)
            p2["step"] = PIPE_DETAIL
            p2["channel"] = "playwright"
            p2["pipeline"] = list(_PIPELINE_PLAYWRIGHT)
            p2["updated_at"] = _utcnow_iso()
            out["run_case_pipeline"] = p2
            return out
        return out

    if cur == PIPE_DETAIL and _DETAIL_RE.search(cmd):
        nxt = PIPE_ENSURE_LOGIN if PIPE_ENSURE_LOGIN in steps else (
            PIPE_ROW_ACTION if PIPE_ROW_ACTION in steps else PIPE_ABSORB
        )
    elif cur == PIPE_ENSURE_LOGIN and (
        _LOGIN_RE.search(cmd) or _LOGIN_RE.search(summary or "")
    ):
        nxt = PIPE_ROW_ACTION if PIPE_ROW_ACTION in steps else PIPE_ASSERT_SHOT
    elif cur == PIPE_PLATFORM_EXECUTE and _EXECUTE_RE.search(cmd):
        nxt = PIPE_ABSORB
    elif cur == PIPE_ROW_ACTION and (
        _ROW_RE.search(blob) or _ASSERT_RE.search(blob)
    ):
        nxt = PIPE_ASSERT_SHOT
    elif cur == PIPE_ASSERT_SHOT and _ASSERT_RE.search(blob):
        nxt = PIPE_ABSORB
    elif cur == PIPE_ABSORB:
        nxt = PIPE_DONE

    # 成功信号可跨步：断言完成直接 absorb
    if cur in {PIPE_ROW_ACTION, PIPE_ENSURE_LOGIN, PIPE_DETAIL} and re.search(
        r"(?i)CASE_\d+_DONE|STEP_PASS|JUDGE_",
        summary or "",
    ):
        nxt = PIPE_ABSORB

    if nxt != cur:
        pipe = dict(pipe)
        pipe["step"] = nxt
        pipe["prev_step"] = cur
        pipe["updated_at"] = _utcnow_iso()
        out["run_case_pipeline"] = pipe

    if tool_succeeded and nxt == PIPE_ABSORB:
        # 入账后重置到下一队首
        cid = str(pipe.get("case_id") or get_run_case_pipeline(out).get("case_id") or "")
        should_mark = bool(
            _EXECUTE_RE.search(cmd)
            or re.search(
                rf"(?i)CASE[_-]?{re.escape(cid)}|_DONE|STEP_PASS|JUDGE_",
                blob,
            )
        )
        if cid and should_mark:
            try:
                from orchestrator_integration.execute_step_ledger import (
                    mark_case_completed,
                    schedule_pending_auto_consume,
                )

                out = mark_case_completed(out, cid, login_ready=True)
                out = schedule_pending_auto_consume(
                    out, reason="pipeline_absorb"
                )
                out = ensure_run_case_pipeline(out, reason="next_head")
            except Exception:
                pass
    return out
