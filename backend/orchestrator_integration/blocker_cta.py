"""阻塞码 → 固定人机 CTA（前端可渲染为按钮）。"""
from __future__ import annotations

from typing import Any, Dict, Optional

# cta id 稳定，供前端映射；label 给人看
_CTA_BY_BLOCKER: Dict[str, Dict[str, str]] = {
    "waiting_user_captcha": {
        "cta": "provide_captcha",
        "label": "提交验证码",
    },
    "captcha_required": {
        "cta": "provide_captcha",
        "label": "提交验证码",
    },
    "waiting_approval": {
        "cta": "approve_write",
        "label": "批准写入",
    },
    "awaiting_approval": {
        "cta": "approve_write",
        "label": "批准写入",
    },
    "identical_failure_cap": {
        "cta": "execute_head",
        "label": "执行队首用例",
    },
    "module_case_coverage_incomplete": {
        "cta": "execute_head",
        "label": "继续跑剩余用例",
    },
    "platform_executor_unavailable": {
        "cta": "playwright_batch",
        "label": "改用 Playwright 批跑",
    },
    "no_business_progress_threshold": {
        "cta": "execute_head",
        "label": "执行队首用例",
    },
    "no_evidence_progress": {
        "cta": "execute_head",
        "label": "换策略执行队首",
    },
    "same_call_no_evidence": {
        "cta": "execute_head",
        "label": "换策略执行队首",
    },
    "session_login_required": {
        "cta": "relogin",
        "label": "重新登录",
    },
    "waiting_skill_authorization": {
        "cta": "authorize_skill",
        "label": "授权 Skill",
    },
    "skill_not_authorized": {
        "cta": "authorize_skill",
        "label": "授权 Skill",
    },
    "list_query_failed": {
        "cta": "retry_list",
        "label": "重试用例列表",
    },
    "degraded_draft": {
        "cta": "human_handoff",
        "label": "人工接管",
    },
    "draft_human_handoff": {
        "cta": "human_handoff",
        "label": "人工接管",
    },
    "tools_per_case_cap": {
        "cta": "execute_head",
        "label": "换策略执行队首",
    },
    "probe_without_case_completion": {
        "cta": "execute_head",
        "label": "绑定队首入账",
    },
    "human_wait_no_tools": {
        "cta": "provide_captcha",
        "label": "完成人机等待后继续",
    },
    "uncertain_side_effect": {
        "cta": "reconcile_write",
        "label": "核对远端写入结果",
    },
    "process_interrupted": {
        "cta": "reconcile_write",
        "label": "核对中断前的写入",
    },
}


def resolve_blocker_cta(
    *,
    blocker_code: str = "",
    wait_kind: str = "",
    facts: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """根据阻塞码 / 事实返回 primary_cta；无匹配则空 dict。"""
    code = str(blocker_code or wait_kind or "").strip()
    fx = dict(facts or {})
    if not code and fx.get("session_login_required"):
        code = "session_login_required"
    if not code and fx.get("platform_executor_unavailable"):
        code = "platform_executor_unavailable"
    if not code and fx.get("captcha_wait") and not (
        dict(fx.get("captcha_wait") or {}).get("resume_submitted")
    ):
        code = "waiting_user_captcha"
    hit = dict(_CTA_BY_BLOCKER.get(code) or {})
    if not hit:
        return {}
    out = {
        "cta": hit["cta"],
        "label": hit["label"],
        "blocker_code": code,
    }
    # 附带队首 / 批窗口，方便前端一键续跑
    try:
        from orchestrator_integration.execute_step_ledger import (
            next_pending_case_id,
            pending_batch_case_ids,
            pending_drive_command_hint,
        )

        head = next_pending_case_id(fx)
        if head:
            out["next_case_id"] = head
            out["batch_case_ids"] = pending_batch_case_ids(fx)
            out["command_hint"] = pending_drive_command_hint(fx)
    except Exception:
        pass
    if hit["cta"] == "playwright_batch":
        tpl = fx.get("playwright_batch_template")
        if tpl:
            out["playwright_batch_template"] = str(tpl)[:4000]
    return out
