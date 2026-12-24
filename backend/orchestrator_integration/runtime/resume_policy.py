"""续跑 / 新建 / 消歧决策（纯函数，无 DB 副作用）。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from orchestrator_integration.turn_context import (
    TURN_AMBIGUOUS,
    TURN_CONTINUE,
    TURN_CORRECT,
    TURN_NEW,
    TURN_NONE,
    TURN_SUPPLEMENT,
    is_bare_continue_phrase,
    looks_like_new_execute_command,
)


class ResumeAction(str, Enum):
    CREATE_NEW = "create_new"
    RESUME = "resume"
    AMBIGUOUS = "ambiguous"
    RETURN_TERMINAL = "return_terminal"


@dataclass(frozen=True)
class ResumeDecision:
    action: ResumeAction
    reason: str = ""
    continue_like: bool = False


class ResumePolicy:
    """根据话术与会话开放任务数量决定任务生命周期动作。"""

    @staticmethod
    def decide(
        *,
        goal: str = "",
        turn_relation: str = "",
        open_count: int = 0,
        has_existing: bool = False,
        resume_task_id: str = "",
        terminal_hit: bool = False,
    ) -> ResumeDecision:
        relation = (turn_relation or "").strip()
        goal_text = goal or ""
        new_execute = looks_like_new_execute_command(goal_text)
        bare_continue = is_bare_continue_phrase(goal_text)

        if resume_task_id and terminal_hit and not has_existing:
            return ResumeDecision(
                action=ResumeAction.RETURN_TERMINAL,
                reason="resume_terminal_forbidden",
            )

        force_new = (not resume_task_id) and (
            new_execute or relation in {TURN_NEW, TURN_NONE}
        )
        if force_new:
            return ResumeDecision(
                action=ResumeAction.CREATE_NEW,
                reason="force_new_execute_or_relation",
            )

        if relation == TURN_AMBIGUOUS or (
            open_count >= 2 and not resume_task_id and bare_continue
        ):
            return ResumeDecision(
                action=ResumeAction.AMBIGUOUS,
                reason="multi_open_bare_continue",
            )

        continue_like = bare_continue and not new_execute
        should_resume = bool(has_existing) and (
            relation in {TURN_CONTINUE, TURN_SUPPLEMENT, TURN_CORRECT}
            or continue_like
            or bool(resume_task_id)
        )
        if should_resume:
            return ResumeDecision(
                action=ResumeAction.RESUME,
                reason="explicit_or_bare_continue",
                continue_like=continue_like,
            )

        return ResumeDecision(
            action=ResumeAction.CREATE_NEW,
            reason="default_create",
        )


AUTO_RESUME_CAP = 3

_AUTH_CODES = frozenset(
    {
        "waiting_skill_authorization",
        "skill_not_authorized",
        "waiting_approval",
        "awaiting_approval",
        "waiting_user_captcha",
        "captcha_required",
    }
)
_SKILL_CODES = frozenset({"missing_capability", "skill_not_ready", "skill_missing"})
_ENV_CODES = frozenset(
    {
        "missing_environment",
        "executor_bind_mismatch",
        "environment_unreachable",
        "preview_unreachable",
    }
)


def classify_resume_blocker(code: str = "") -> str:
    """把阻塞码分成缺授权、缺技能、环境不可达、证据不足。"""
    raw = str(code or "").strip()
    if not raw:
        return "none"
    if raw in _AUTH_CODES:
        return "missing_auth"
    if raw in _SKILL_CODES:
        return "missing_skill"
    if raw in _ENV_CODES:
        return "environment_unreachable"
    return "missing_evidence"


def evaluate_resume_execution(
    task,
    *,
    user_continue: bool = False,
    lease_generation: int | None = None,
) -> dict:
    """恢复前校验租约代次、计划版本、范围契约、预算和阻塞类型。"""
    status = str(getattr(task, "status", "") or "")
    facts = dict(getattr(task, "facts", None) or {})
    budget = dict(getattr(task, "budget", None) or {})
    blocker = dict(facts.get("unique_blocker") or {})
    code = str(
        blocker.get("blocker_code")
        or (getattr(task, "acceptance", None) or {}).get("unique_blocker_code")
        or (getattr(task, "acceptance", None) or {}).get("root_cause")
        or ""
    )
    kind = classify_resume_blocker(code)
    contract = facts.get("scope_contract") if isinstance(facts.get("scope_contract"), dict) else {}
    plan_version = int(
        facts.get("plan_version") or getattr(task, "plan_version", 1) or 1
    )
    contract_version = int(contract.get("plan_version") or plan_version)
    resume_count = int(budget.get("resume_count") or facts.get("resume_count") or 0)
    goal = facts.get("task_goal") if isinstance(facts.get("task_goal"), dict) else {}
    readonly = str(goal.get("path") or "") == "readonly" or bool(
        facts.get("readonly_verify")
    )
    writeish = str(goal.get("path") or "") in {"write", "execute", "browser"}
    current_generation = int(getattr(task, "lease_generation", 0) or 0)

    decision = {
        "allow": True,
        "auto": False,
        "reason": "resume_allowed",
        "blocker_kind": kind,
        "blocker_code": code,
        "remaining_checkpoints": [],
        "plan_version": plan_version,
        "lease_generation": current_generation,
        "resume_count": resume_count,
        "requires_human": False,
    }
    if status in {"completed", "cancelled"}:
        decision.update(allow=False, reason="already_terminal")
        return decision
    if lease_generation is not None and int(lease_generation) != current_generation:
        decision.update(allow=False, reason="stale_generation")
        return decision
    if contract and contract_version != plan_version:
        decision.update(allow=False, reason="plan_version_mismatch", requires_human=True)
        return decision
    try:
        from orchestrator_integration.long_task_runtime import remaining_checkpoints

        decision["remaining_checkpoints"] = remaining_checkpoints(task)
    except Exception:
        decision["remaining_checkpoints"] = []

    if kind in {"missing_auth", "missing_skill", "environment_unreachable"}:
        decision.update(
            allow=bool(user_continue),
            auto=False,
            requires_human=True,
            reason=kind,
        )
        return decision
    if writeish and not user_continue:
        decision.update(
            allow=False,
            auto=False,
            requires_human=True,
            reason="write_requires_confirmation",
        )
        return decision
    if resume_count >= AUTO_RESUME_CAP and not user_continue:
        decision.update(
            allow=False,
            auto=False,
            requires_human=True,
            reason="auto_resume_cap",
        )
        return decision
    if readonly and kind in {"none", "missing_evidence"} and resume_count < AUTO_RESUME_CAP:
        decision.update(auto=not user_continue, reason="readonly_remaining")
        return decision
    decision.update(auto=False, reason="user_continue" if user_continue else "manual_resume")
    return decision
