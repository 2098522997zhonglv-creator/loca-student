"""Deterministic guard for assistant replies that defer execution to the user."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence


_EXECUTOR_REMOUNT_REQUEST = re.compile(
    r"(?:需要你|请你|麻烦你|请先).{0,32}(?:重新)?挂载.{0,32}"
    r"(?:执行类工具|执行工具|浏览器工具|execute_skill_script|playwright)"
    r"|重新挂载.{0,24}(?:执行类工具|执行工具|浏览器工具|execute_skill_script|playwright)"
    r"|工具恢复后.{0,40}(?:我|再|将).{0,20}(?:执行|跑|继续)",
    re.I | re.S,
)

_USER_TRIGGER_DEFERRAL = re.compile(
    r"(?:需要你|请你|麻烦你|请).{0,24}(?:触发|重发|再发|回复|回一句|重新下发)"
    r".{0,50}(?:任务|目标|继续|执行|跑|回归|工具)"
    r"|(?:再发|重新发|回复|回一句|发一句).{0,50}"
    r"(?:就会|即可|之后|后).{0,40}(?:执行|跑|自动|切回|继续)"
    r"|(?:请回|回复).{0,20}(?:继续执行|继续跑|继续回归)",
    re.I | re.S,
)

_UNVERIFIED_BUSINESS_CLAIM = re.compile(
    r"(?:商品检查(?:已)?完成|已完成商品检查|检查点(?:已)?(?:全部)?完成|"
    r"回归(?:已)?完成|已完成回归|已验证(?:全部|所有)?(?:商品|检查点|页面)|"
    r"本轮已验证|已核对(?:全部|所有)?商品|"
    r"(?:矩阵|缺陷列表)(?:已)?交付)",
    re.I,
)

_HISTORICAL_EVIDENCE_DIR = re.compile(
    r"reg_std_\w+|上一轮|上一次|历史截图|历史证据",
    re.I,
)


def requests_user_to_remount_executor(text: str) -> bool:
    text = text or ""
    return bool(
        _EXECUTOR_REMOUNT_REQUEST.search(text)
        or _USER_TRIGGER_DEFERRAL.search(text)
    )


def should_correct_executor_deferral(
    text: str, *, pure_knowledge_qa: bool = False
) -> bool:
    """Executor recovery applies to execution tasks, never to conversation QA."""
    return not pure_knowledge_qa and requests_user_to_remount_executor(text)


def executor_deferral_match(text: str) -> str:
    """Return the bounded fragment used by the correction guard for diagnostics."""
    match = _EXECUTOR_REMOUNT_REQUEST.search(text or "") or _USER_TRIGGER_DEFERRAL.search(text or "")
    return match.group(0)[:160] if match else ""


_BLOCKED_REPLY_HINT = re.compile(
    r"waiting_skill_authorization|fetch_conditions_stall|"
    r"当前事实是|任务卡为|不会放行|唯一阻塞|等待 Skill 授权|"
    r"停止条件|【已收敛】|【等待 Skill 授权】|【平台阻塞】",
    re.I,
)


def deferred_execution_actually_recovered(
    *,
    response_text: str = "",
    task_status: str = "",
    stage_before: str = "",
    stage_after: str = "",
    completed_before: int = 0,
    completed_after: int = 0,
    unique_blocker: Optional[Dict[str, Any]] = None,
    last_blocker_recovery: Optional[Dict[str, Any]] = None,
) -> bool:
    """判定「deferred execution recovered」是否成立。

    仅当持久任务真实推进（阶段变化或业务步数增加），且终态非 blocked、
    无唯一阻塞、答复不是阻塞更正文案时，才算恢复成功。
    有最终文案 ≠ 已恢复；工具 succeeded ≠ 业务检查点通过。
    """
    text = (response_text or "").strip()
    if not text:
        return False
    if requests_user_to_remount_executor(text):
        return False
    if _BLOCKED_REPLY_HINT.search(text):
        return False
    status = str(task_status or "").strip().lower()
    if status in {"blocked", "failed", "cancelled", "cancelling", "paused"}:
        return False
    unique = dict(unique_blocker or {})
    if unique.get("blocker_code"):
        return False
    last = dict(last_blocker_recovery or {})
    if last.get("advanced") is True:
        return True
    stage_moved = bool(stage_after) and str(stage_after) != str(stage_before or "")
    biz_moved = int(completed_after or 0) > int(completed_before or 0)
    return bool(stage_moved or biz_moved)


_EARLY_FINAL_CLAIM = re.compile(
    r"(?:任务(?:已)?完成|已全部完成|全部检查点|交付完成|验收通过|"
    r"只读验收已完成|验收已完成|核验已完成|检查已完成|"
    r"查询(?:已)?成功|已成功查询|查询完成|已完成查询|"
    r"最终结果|最终回复|到此结束|无需再执行|可以结束了|"
    r"completed successfully|all (?:done|complete)|mission accomplished)",
    re.I,
)

_KB_DONE_CLAIM = re.compile(
    r"(?:知识库(?:规则)?(?:已)?(?:检索)?完成|规则(?:已)?(?:齐全|满足|命中)|"
    r"查询规则(?:已)?找到|检索完成(?:即可|已)|kb_rules\s*(?:通过|完成|passed))",
    re.I,
)
_CASE_COUNT_CLAIM = re.compile(
    r"(?:用例(?:列表)?(?:共|有|返回)?\s*(\d+)\s*条|共\s*(\d+)\s*条用例)",
    re.I,
)
_MODULE_COUNT_CLAIM = re.compile(
    r"(?:模块(?:列表)?(?:共|有|返回)?\s*(\d+)\s*个|共\s*(\d+)\s*个模块)",
    re.I,
)
_TESTCASES_ONCE_CLAIM = re.compile(
    r"(?:get_testcases.{0,24}(?:只|仅)(?:调用|执行)?\s*一\s*次|"
    r"(?:只|仅)(?:调用|执行)\s*一\s*次.{0,24}get_testcases)",
    re.I,
)


def looks_like_early_final_answer(text: str) -> bool:
    """模型在业务未完成时给出终答/交付口吻。"""
    text = (text or "").strip()
    if not text:
        return False
    if requests_user_to_remount_executor(text):
        return False
    return bool(_EARLY_FINAL_CLAIM.search(text))


def detect_final_reply_ledger_conflicts(
    text: str,
    *,
    facts: Optional[Dict[str, Any]] = None,
    budget: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """最终回复与持久化台账/检查点冲突检测。"""
    text = (text or "").strip()
    facts = dict(facts or {})
    budget = dict(budget or {})
    conflicts: List[str] = []
    if not text:
        return conflicts
    disc = dict(facts.get("discovery_evidence") or {})
    struct = dict(facts.get("structured_results") or {})
    kb = dict(
        facts.get("kb_rules_assessment")
        or disc.get("kb_rules_assessment")
        or {}
    )
    ledger = [
        x
        for x in (facts.get("tool_call_ledger") or [])
        if isinstance(x, dict)
    ]

    if _KB_DONE_CLAIM.search(text) and kb.get("satisfies_checkpoint") is not True:
        conflicts.append(
            f"回复宣称知识库规则完成，但评估为 {kb.get('grade') or 'miss'}/未满足"
        )

    m_cases = _CASE_COUNT_CLAIM.search(text)
    if m_cases:
        claimed = int(next(g for g in m_cases.groups() if g))
        actual = int(struct.get("case_count") or 0)
        if not struct.get("list_query_ok") or disc.get("list_query_failed"):
            conflicts.append(
                f"回复宣称用例 {claimed} 条，但列表未成功"
                f"（list_query_ok={bool(struct.get('list_query_ok'))}）"
            )
        elif claimed != actual:
            conflicts.append(
                f"回复宣称用例 {claimed} 条，台账为 {actual} 条"
            )
    # 「用例统计维持 10 条 / 通过 7 失败 3」类抽样交付 vs 列表全量
    try:
        from orchestrator_integration.execute_flow_guard import (
            assess_module_case_coverage,
        )

        cov = assess_module_case_coverage(facts)
        listed_n = int(cov.get("listed") or 0)
        executed_n = int(cov.get("executed") or 0)
        if listed_n >= 2 and executed_n < listed_n:
            if re.search(
                rf"(?:用例统计|本轮(?:共|执行)?|通过\s*\d+\s*/\s*失败)\s*.{{0,24}}"
                rf"(?:{executed_n}|10)\s*条"
                r"|维持\s*\d+\s*条",
                text,
            ) or (
                re.search(r"(?:全部|模块).{0,12}(?:用例|执行).{0,12}(?:完成|交付)", text)
                and not cov.get("complete")
            ):
                conflicts.append(
                    f"回复按 {executed_n or '抽样'} 条统计/交付，但列表台账为 {listed_n} 条，"
                    f"剩余 {cov.get('remaining')} 未覆盖"
                )
    except Exception:
        pass

    m_mods = _MODULE_COUNT_CLAIM.search(text)
    if m_mods:
        claimed_m = int(next(g for g in m_mods.groups() if g))
        actual_m = int(struct.get("module_count") or disc.get("module_list_count") or 0)
        mop = struct.get("modules_operation_id") or disc.get("modules_operation_id")
        if claimed_m and not mop:
            conflicts.append(
                f"回复宣称模块 {claimed_m} 个，但缺少 modules_operation_id"
            )
        elif claimed_m and actual_m and claimed_m != actual_m:
            conflicts.append(
                f"回复宣称模块 {claimed_m} 个，台账为 {actual_m} 个"
            )

    if _TESTCASES_ONCE_CLAIM.search(text):
        n_list = sum(
            1
            for x in ledger
            if re.search(
                r"(?i)get_testcases|list_testcases",
                str(x.get("command") or x.get("action") or ""),
            )
        )
        if n_list >= 2:
            conflicts.append(
                f"回复称 get_testcases 只调用一次，台账实际 {n_list} 次"
            )

    used = int(budget.get("used_tool_actions") or 0)
    if used and re.search(rf"(?:工具|调用).{{0,8}}{used}\s*/\s*\d+", text):
        pass  # aligned mention ok
    missing_ev = list(struct.get("checkpoint_missing_evidence") or [])
    expected_n = len(list(struct.get("checkpoint_expected") or []))
    passed_n = int(struct.get("checkpoint_passed") or 0)
    incomplete_ledger = bool(
        missing_ev
        or struct.get("checkpoint_all_passed") is False
        or (
            expected_n > 0
            and passed_n < expected_n
        )
        or (
            int(budget.get("expected_business_steps") or 0) > 0
            and int(budget.get("completed_business_steps") or 0)
            < int(budget.get("expected_business_steps") or 0)
        )
    )

    # 检查点全通过口吻但 structured 未全通过
    if (
        re.search(
            r"(?:检查点|验收|业务).{0,16}(?:3/3|全部通过|全通过|全部完成|100\s*%)",
            text,
        )
        or re.search(r"\b3\s*/\s*3\b", text)
        or re.search(r"100\s*%", text)
    ) and incomplete_ledger:
        conflicts.append(
            "回复宣称检查点全通过/完成，但台账未全通过"
            + (
                f"（缺证据 {','.join(str(x) for x in missing_ev[:5])}）"
                if missing_ev
                else ""
            )
        )

    # 任何「只读验收完成」类终答，只要台账未全通过就必须纠偏
    if looks_like_early_final_answer(text) and incomplete_ledger:
        conflicts.append(
            "回复宣称任务/验收完成，但持久化检查点未全通过"
        )

    if re.search(r"有效业务证据\s*\d+", text):
        ledger = [
            x
            for x in (facts.get("tool_call_ledger") or [])
            if isinstance(x, dict)
        ]
        prep_n = sum(
            1
            for x in ledger
            if str(x.get("category") or "") == "tool_prep"
            or str(x.get("skill_name") or "") == "read_skill_content"
        )
        if prep_n:
            conflicts.append(
                "回复把 Skill 说明/准备类调用计入有效业务证据"
            )

    detail_fields = dict(
        disc.get("detail_fields") or struct.get("detail_fields") or {}
    )
    if detail_fields.get("complete") is False and re.search(
        r"(?:详情(?:已)?(?:完整|齐全)|步骤与预期|完整步骤)", text
    ):
        conflicts.append(
            "回复宣称详情完整，但缺字段: "
            + ",".join(detail_fields.get("missing") or [])
        )

    if re.search(r"已核详情\s*\d+", text):
        dops = list(
            struct.get("detail_operation_ids")
            or disc.get("detail_operation_ids")
            or []
        )
        if not dops:
            conflicts.append(
                "回复宣称已核详情，但缺少 detail_operation_id"
            )

    if re.search(r"服务端将(?:在预算内)?自动续跑|已经自动续跑", text):
        if not facts.get("resume_event") and not facts.get("auto_continued"):
            conflicts.append(
                "回复宣称服务端将自动续跑，但无恢复事件登记"
            )

    return conflicts


def should_correct_ledger_conflict(
    text: str,
    *,
    facts: Optional[Dict[str, Any]] = None,
    budget: Optional[Dict[str, Any]] = None,
) -> bool:
    return bool(
        detect_final_reply_ledger_conflicts(text, facts=facts, budget=budget)
    )


def correction_for_ledger_conflict(
    *,
    conflicts: Sequence[str],
    facts: Optional[Dict[str, Any]] = None,
    budget: Optional[Dict[str, Any]] = None,
    current_stage: str = "",
) -> str:
    facts = dict(facts or {})
    budget = dict(budget or {})
    unique = dict(facts.get("unique_blocker") or {})
    code = str(
        unique.get("blocker_code")
        or (
            "list_query_failed"
            if (facts.get("discovery_evidence") or {}).get("list_query_failed")
            else "report_consistency_conflict"
        )
    )
    biz = (
        f"{int(budget.get('completed_business_steps') or 0)}/"
        f"{int(budget.get('expected_business_steps') or 0)}"
        if budget.get("expected_business_steps")
        else f"{int(budget.get('completed_business_steps') or 0)}/—"
    )
    tools = (
        f"{int(budget.get('used_tool_actions') or 0)}/"
        f"{int(budget.get('max_tool_actions') or 0)}"
        if budget.get("max_tool_actions")
        else f"{int(budget.get('used_tool_actions') or 0)}/—"
    )
    conflict_line = "；".join(str(c) for c in list(conflicts)[:4] if c)
    evidence = ""
    try:
        from orchestrator_integration.execute_flow_guard import (
            summarize_discovery_evidence,
        )

        evidence = str(
            (summarize_discovery_evidence(facts) or {}).get("text") or ""
        )
    except Exception:
        evidence = ""
    lines = [
        f"当前事实是：任务卡为 {code or 'report_consistency_conflict'}，"
        f"阶段仍在 {current_stage or '(未知)'}，进度 {biz}，工具 {tools}。",
        f"报告与执行台账冲突：{conflict_line or '最终回复与持久化结果不一致'}。",
    ]
    if evidence:
        lines.append(f"已入账发现（不等于检查点通过）：{evidence}。")
    lines.append(
        "以任务卡与工具台账为准，本轮未通过；"
        "禁止把自然语言总结覆盖失败调用或缺失证据。"
    )
    return "".join(lines)


def acceptance_delivery_ready(
    *,
    acceptance: Optional[Dict[str, Any]] = None,
    task_status: str = "",
) -> bool:
    """验收已确定且任务已完成时，才允许最终交付。"""
    status = str(task_status or "").strip().lower()
    if status and status not in {"completed", "succeeded", "ok"}:
        return False
    acc = acceptance if isinstance(acceptance, dict) else {}
    if not acc:
        # 无验收对象时：仅当任务已 completed 才算就绪
        return status in {"completed", "succeeded", "ok"}
    if acc.get("ok") is False:
        return False
    gate = acc.get("evidence_gate") if isinstance(acc.get("evidence_gate"), dict) else {}
    if gate and gate.get("ok") is False:
        return False
    return True


def mark_interim_result_reply(text: str, *, reason: str = "") -> str:
    """验收未完成时，将回复明确标为阶段性结果（非最终交付）。

    禁止把任务 status（completed/blocked）塞进括号，避免
    「验收尚未结束…（completed）」这种矛盾终态。
    """
    body = (text or "").strip()
    if not body:
        body = "查询已产出中间结果，验收尚未完成。"
    prefix = "【阶段性结果】"
    if body.startswith(prefix):
        out = body
    else:
        out = f"{prefix}{body}"
    note = "验收尚未结束；任务卡进度与最终结论以验收完成后的统一结果为准。"
    reason_bit = str(reason or "").strip()
    # 过滤任务态字面量，只保留 blocker / pending 原因码
    if reason_bit.lower() in {
        "completed",
        "succeeded",
        "ok",
        "blocked",
        "failed",
        "cancelled",
        "cancelling",
        "running",
        "paused",
    }:
        reason_bit = ""
    if reason_bit:
        note = f"{note}（原因：{reason_bit}）"
    if note not in out:
        out = f"{out}\n\n{note}"
    return out


def claims_unverified_business_completion(text: str) -> bool:
    """终态答复含未绑定本轮证据的验证性/完成性表述。"""
    text = (text or "").strip()
    if not text:
        return False
    if _UNVERIFIED_BUSINESS_CLAIM.search(text):
        return True
    if looks_like_early_final_answer(text) and _HISTORICAL_EVIDENCE_DIR.search(text):
        return True
    return False


def should_correct_unverified_delivery(
    *,
    response_text: str,
    acceptance: Optional[Dict[str, Any]] = None,
    completed_business_steps: int = 0,
    expected_business_steps: int = 0,
) -> bool:
    """证据门禁失败或业务未完成时，剥离未关联本轮证据的验证性终态表述。"""
    text = (response_text or "").strip()
    if not text:
        return False
    acc = acceptance or {}
    blockers = acc.get("blockers") or []
    codes = {
        str((b or {}).get("blocker_code") or "")
        for b in blockers
        if isinstance(b, dict)
    }
    reasons = "；".join(str(r) for r in (acc.get("reasons") or []))
    evidence_gap = (
        (acc.get("evidence_gate") or {}).get("ok") is False
        or "verified_without_evidence" in codes
        or "missing_evidence" in codes
        or "声明已验证但缺少可追溯证据引用" in reasons
    )
    incomplete_biz = expected_business_steps > 0 and (
        completed_business_steps < expected_business_steps
    )
    zero_biz_blocked = (
        expected_business_steps <= 0
        and completed_business_steps <= 0
        and acc.get("ok") is False
    )
    if not (evidence_gap or incomplete_biz or zero_biz_blocked):
        return False
    if claims_unverified_business_completion(text):
        return True
    # 业务检查点未齐却宣告完成 → 必须纠偏（含「只读验收已完成」）
    if incomplete_biz and looks_like_early_final_answer(text):
        return True
    if zero_biz_blocked and looks_like_early_final_answer(text):
        return True
    if evidence_gap and looks_like_early_final_answer(text):
        return True
    if evidence_gap and _HISTORICAL_EVIDENCE_DIR.search(text):
        return True
    return False


def correction_for_unverified_delivery(
    *,
    acceptance: Optional[Dict[str, Any]] = None,
    completed_business_steps: int = 0,
    expected_business_steps: int = 0,
    executor_mounted: bool = True,
    budget_remaining: bool = True,
) -> str:
    acc = acceptance or {}
    reasons = [str(r) for r in (acc.get("reasons") or []) if r]
    reason_line = ("；".join(reasons[:3])) if reasons else "缺少可追溯的本轮证据引用"
    biz = (
        f"{completed_business_steps}/{expected_business_steps}"
        if expected_business_steps
        else f"{completed_business_steps}/—"
    )
    root = str(
        acc.get("root_cause")
        or acc.get("unique_blocker_code")
        or ""
    )
    incomplete = expected_business_steps > completed_business_steps
    if incomplete or root:
        next_step = (
            f"当前停滞：业务检查点 {biz}"
            + (f"，阻塞码 {root}" if root else "")
            + "；界面以任务卡「未完全完成」为准。"
            "可验证恢复条件：补齐缺失检查点证据（含详情步骤与预期结果）后发送「继续」。"
            "禁止把计划中的自动续跑说成已经发生。"
        )
    elif executor_mounted and budget_remaining:
        next_step = (
            "若服务端已登记恢复事件，才会自动续跑采集本轮证据；"
            "禁止要求用户代为提供执行证据或手动重挂工具。"
            "最终结论必须以任务卡持久化状态为准，聊天回复不得先行宣告完成。"
        )
    elif not executor_mounted:
        next_step = (
            "当前缺少已绑定的执行工具，属工具挂载阻塞；"
            "由服务端恢复挂载后继续，禁止要求用户替 Agent 提供执行证据。"
        )
    else:
        next_step = (
            "工具预算已耗尽且仍缺本轮证据；缩小目标或提高预算后再发送「继续」，"
            "禁止要求用户代为提供执行证据。"
        )
    conflict_hint = ""
    blockers = acc.get("blockers") or []
    codes = {
        str((b or {}).get("blocker_code") or "")
        for b in blockers
        if isinstance(b, dict)
    }
    if (
        "data_conflict" in codes
        or str(acc.get("root_cause") or "") == "data_conflict"
        or str(acc.get("unique_blocker_code") or "") == "data_conflict"
    ):
        conflict_hint = (
            "检测到列表与详情归属冲突（data_conflict），"
            "冲突详情不得作为通过依据。"
        )
    return (
        "更正：本轮不能据此声称只读验收/业务验收已完成。"
        f"任务卡业务进度 {biz}，持久化状态未进入终态；{reason_line}。"
        f"{conflict_hint}"
        "历史截图目录或上一轮产物不得当作本轮验证证据。"
        f"聊天回复必须与任务卡一致；{next_step}"
    )


def should_attempt_executor_recovery(
    *,
    response_text: str,
    executor_mounted: bool,
    user_stopped: bool,
    interrupt_detected: bool,
    used_tool_actions: int,
    reserved_tool_actions: int,
    max_tool_actions: int,
    completed_business_steps: int,
    expected_business_steps: int,
) -> bool:
    """Allow one bounded continuation for a stale executor-unavailable answer."""
    has_budget = (
        max_tool_actions > 0
        and used_tool_actions + reserved_tool_actions < max_tool_actions
    )
    has_work = (
        expected_business_steps <= 0
        or completed_business_steps < expected_business_steps
    )
    return bool(
        not user_stopped
        and not interrupt_detected
        and executor_mounted
        and requests_user_to_remount_executor(response_text)
        and has_budget
        and has_work
    )


def task_signals_missing_evidence(task: Any = None, *, facts: Optional[Dict[str, Any]] = None) -> bool:
    """从任务 facts / structured_results 判断是否仍缺本轮证据。

    不能只看 completed_business_steps==0：工具已跑过、进度>0 时仍可能缺截图/页面证据。
    """
    src = facts
    if src is None and task is not None:
        src = getattr(task, "facts", None)
    if not isinstance(src, dict):
        src = {}
    struct = src.get("structured_results")
    if not isinstance(struct, dict):
        struct = {}
    missing = list(
        struct.get("checkpoint_missing_evidence")
        or src.get("checkpoint_missing_evidence")
        or []
    )
    if missing:
        return True
    ub = src.get("unique_blocker") if isinstance(src.get("unique_blocker"), dict) else {}
    code = str(ub.get("blocker_code") or src.get("blocker_code") or "")
    if code in {
        "missing_evidence",
        "evidence_gate_failed",
        "verified_without_evidence",
        "module_case_coverage_incomplete",
    }:
        return True
    halt = str(src.get("halt_agent_loop_reason") or "")
    if halt in {
        "missing_evidence",
        "evidence_gate_failed",
        "module_case_coverage_incomplete",
    }:
        return True
    wait = str(src.get("wait_kind") or "")
    if wait in {
        "missing_evidence",
        "evidence_gate_failed",
        "module_case_coverage_incomplete",
    }:
        return True
    try:
        from orchestrator_integration.execute_flow_guard import (
            assess_module_case_coverage,
        )

        cov = assess_module_case_coverage(src)
        if int(cov.get("listed") or 0) >= 2 and not cov.get("complete"):
            return True
    except Exception:
        pass
    return False


def should_attempt_pending_consume(
    *,
    facts: Optional[Dict[str, Any]] = None,
    executor_mounted: bool,
    user_stopped: bool,
    interrupt_detected: bool,
    used_tool_actions: int,
    reserved_tool_actions: int,
    max_tool_actions: int,
    already_attempted: int = 0,
) -> bool:
    """run_cases+pending 且有预算时，同轮强制再消费队首（压缩 LLM 空档）。"""
    fx = dict(facts or {})
    try:
        from orchestrator_integration.readonly_list_continue import (
            readonly_query_forbids_execute,
        )

        if readonly_query_forbids_execute(fx):
            return False
    except Exception:
        pass
    try:
        from orchestrator_integration.execute_step_ledger import (
            PENDING_AUTO_CONSUME_MAX_PER_TURN,
            run_cases_pending_active,
        )

        max_n = int(PENDING_AUTO_CONSUME_MAX_PER_TURN)
    except Exception:
        max_n = 3
        run_cases_pending_active = None  # type: ignore
    if int(already_attempted or 0) >= max_n:
        return False
    has_budget = (
        max_tool_actions > 0
        and used_tool_actions + reserved_tool_actions < max_tool_actions
    )
    if (
        user_stopped
        or interrupt_detected
        or not executor_mounted
        or not has_budget
    ):
        return False
    if run_cases_pending_active is None or not run_cases_pending_active(fx):
        return False
    try:
        from orchestrator_integration.execution_loop_control import (
            is_human_wait_blocker,
        )

        if is_human_wait_blocker(fx):
            return False
    except Exception:
        pass
    # 已有不可恢复唯一阻塞且非覆盖未完成 → 不空转续跑
    ub = fx.get("unique_blocker") if isinstance(fx.get("unique_blocker"), dict) else {}
    code = str(ub.get("blocker_code") or "")
    if code and code not in {
        "",
        "module_case_coverage_incomplete",
        "no_business_progress_threshold",
        "no_evidence_progress",
        "identical_failure_cap",
        "tools_per_case_cap",
        "probe_without_case_completion",
        "same_call_no_evidence",
    }:
        # 人等待 / 授权类已在 is_human_wait 覆盖；其它强阻塞不硬消费
        if code.startswith("waiting_") or code in {
            "missing_capability",
            "missing_environment",
            "platform_executor_unavailable",
        }:
            # platform unavailable 仍应用 playwright 批跑，允许续跑
            if code != "platform_executor_unavailable":
                return False
    return True


def should_attempt_checkpoint_continue(
    *,
    response_text: str,
    executor_mounted: bool,
    user_stopped: bool,
    interrupt_detected: bool,
    used_tool_actions: int,
    reserved_tool_actions: int,
    max_tool_actions: int,
    completed_business_steps: int,
    expected_business_steps: int,
    acceptance_ok: Optional[bool] = None,
    missing_evidence: bool = False,
) -> bool:
    """检查点未齐 + 有预算 + 执行工具已挂载时，做一次受控同轮续跑。

    触发条件（满足其一即可）：
    - 模型提前终答 / 假称验收通过
    - 业务进度仍为 0（有检查点却未推进）
    - 证据门禁缺本轮证据（缺证据应继续执行，勿甩给用户补证）
    """
    has_budget = (
        max_tool_actions > 0
        and used_tool_actions + reserved_tool_actions < max_tool_actions
    )
    unfinished_steps = (
        expected_business_steps > 0
        and completed_business_steps < expected_business_steps
    )
    # 缺证据本身就是未完成工作，即使进度计数已「看起来」推进也要续跑
    has_work = unfinished_steps or bool(missing_evidence)
    stalled_zero = (
        expected_business_steps > 0 and completed_business_steps <= 0
    )
    early = looks_like_early_final_answer(response_text) or acceptance_ok is True
    needs_evidence_run = bool(missing_evidence) or claims_unverified_business_completion(
        response_text
    )
    trigger = early or stalled_zero or needs_evidence_run
    return bool(
        not user_stopped
        and not interrupt_detected
        and executor_mounted
        and has_budget
        and has_work
        and trigger
        and not requests_user_to_remount_executor(response_text)
    )


def recovery_for_missing_evidence(
    *,
    executor_mounted: bool,
    budget_remaining: bool,
    auto_continue_attempted: bool = False,
    auto_continue_succeeded: bool = False,
) -> str:
    """缺证据时的恢复文案：有工具+预算 → 服务端续跑；缺挂载 → 挂载阻塞。"""
    if not executor_mounted:
        return (
            "工具挂载阻塞：服务端将恢复绑定 execute_skill_script 后继续采集证据；"
            "禁止要求用户替 Agent 提供执行证据或手动重挂。"
        )
    if not budget_remaining:
        return (
            "工具预算已耗尽且仍缺本轮证据；提高预算或缩小目标后由服务端续跑，"
            "禁止要求用户代为提供执行证据。"
        )
    if auto_continue_attempted and not auto_continue_succeeded:
        return (
            "服务端已自动续跑但仍缺本轮页面/截图/工具证据；"
            "将再次由服务端采集，禁止要求用户代为提供执行证据。"
        )
    return (
        "执行工具可用且预算充足：服务端将自动续跑采集本轮页面/截图/工具证据；"
        "禁止要求用户代为提供执行证据。"
    )


def correction_for_executor_deferral(*, executor_mounted: bool) -> str:
    if executor_mounted:
        return (
            "更正：本轮执行工具已挂载，但没有完成任何业务执行。任务保持未完成；"
            "我不应要求你重新挂载工具或重发任务。"
        )
    return (
        "更正：本轮没有可用的执行工具，也没有完成业务执行。任务保持未完成；"
        "我不应要求你重新挂载工具或重发任务，需由服务端恢复执行能力后继续。"
    )


_INVENTED_BUDGET_GATE = re.compile(
    r"运行时预算门控|预算门控|budget\s*gate|一律返回|任务已阻塞后.{0,20}返回",
    re.I,
)
_FALSE_CONTINUE_PROMISE = re.compile(
    r"(?:再发|发送|回复).{0,12}「?继续」?.{0,24}(?:就会|即可|可以|将).{0,24}"
    r"(?:放行|恢复|推进|继续执行|从第\s*1\s*步)"
    r"|从第\s*1\s*步(?:接着|继续)跑"
    r"|不再重复条件检索",
    re.I,
)


def should_correct_mismatched_block_reply(
    *,
    response_text: str,
    acceptance: Optional[Dict[str, Any]] = None,
    current_stage: str = "",
    completed_business_steps: int = 0,
    expected_business_steps: int = 0,
) -> bool:
    """终答与任务卡阻塞事实不一致时需要纠偏。"""
    text = (response_text or "").strip()
    if not text:
        return False
    acc = acceptance or {}
    blockers = acc.get("blockers") or []
    codes = {
        str((b or {}).get("blocker_code") or "")
        for b in blockers
        if isinstance(b, dict)
    }
    unique = str(acc.get("unique_blocker_code") or "")
    if unique:
        codes.add(unique)
    if not codes and acc.get("ok") is not False:
        return False
    # 编造预算门控，或与卡片阻塞码无关的放行承诺
    if _INVENTED_BUDGET_GATE.search(text):
        return True
    if _FALSE_CONTINUE_PROMISE.search(text):
        # 若阶段仍停在 fetch_conditions 且业务未推进，承诺无效
        if (current_stage or "") in {"fetch_conditions", "kb_research", ""}:
            return True
        if expected_business_steps > 0 and completed_business_steps <= 0:
            return True
    # 卡片是 fetch_conditions_stall，答复却完全不提该码/条件检索停滞
    if "fetch_conditions_stall" in codes:
        if "fetch_conditions_stall" not in text and "条件检索" not in text:
            if _INVENTED_BUDGET_GATE.search(text) or "继续" in text:
                return True
    if "waiting_skill_authorization" in codes:
        if "授权" not in text and "Skill" not in text and "skill" not in text.lower():
            return True
    return False


def factual_blocked_reply_from_task(task) -> str:
    """从持久化任务卡生成阻塞终答（续跑 keep_blocked / 流结束纠偏共用）。"""
    if task is None:
        return factual_blocked_reply()
    acc = dict(getattr(task, "acceptance", None) or {})
    facts = dict(getattr(task, "facts", None) or {})
    unique = dict(facts.get("unique_blocker") or {})
    budget = dict(getattr(task, "budget", None) or {})
    completed_steps = int(budget.get("completed_business_steps") or 0)
    expected_steps = int(budget.get("expected_business_steps") or 0)
    used_tools = int(
        budget.get("used_tool_actions") or budget.get("used_tool_steps") or 0
    )
    max_tools = int(budget.get("max_tool_actions") or budget.get("max_tool_steps") or 0)
    try:
        from orchestrator_integration.task_state_closure import public_progress_view

        progress = public_progress_view(task)
        biz = dict(progress.get("business_progress") or {})
        if biz.get("expected") not in (None, ""):
            expected_steps = int(biz.get("expected") or 0)
            completed_steps = int(biz.get("completed") or 0)
        tools = dict(progress.get("tool_budget") or {})
        if tools.get("used") not in (None, ""):
            used_tools = int(tools.get("used") or 0)
        if tools.get("max") not in (None, ""):
            max_tools = int(tools.get("max") or 0)
    except Exception:
        pass
    recovery_msg = ""
    last = dict(facts.get("last_blocker_recovery") or {})
    if last.get("message"):
        recovery_msg = str(last.get("message") or "")
    if recovery_msg and recovery_msg not in (acc.get("reasons") or []):
        reasons = list(acc.get("reasons") or [])
        reasons.insert(0, recovery_msg)
        acc["reasons"] = reasons[:6]
    if last.get("recovery") and not acc.get("recovery"):
        acc["recovery"] = last.get("recovery")
    if unique.get("recovery") and not acc.get("recovery"):
        acc["recovery"] = unique.get("recovery")
    if unique.get("stop_condition") and not acc.get("stop_condition"):
        acc["stop_condition"] = unique.get("stop_condition")
    if unique.get("skill_name") and not acc.get("skill_name"):
        acc["skill_name"] = unique.get("skill_name")
    if not acc.get("root_cause"):
        acc["root_cause"] = (
            unique.get("blocker_code")
            or acc.get("unique_blocker_code")
            or ""
        )
    evidence_text = ""
    try:
        from orchestrator_integration.execute_flow_guard import (
            summarize_discovery_evidence,
        )

        evidence_text = str(
            (summarize_discovery_evidence(facts) or {}).get("text") or ""
        )
    except Exception:
        evidence_text = ""
    return factual_blocked_reply(
        acceptance=acc,
        current_stage=str(getattr(task, "current_stage", "") or ""),
        completed_business_steps=completed_steps,
        expected_business_steps=expected_steps,
        used_tool_actions=used_tools,
        max_tool_actions=max_tools,
        unique_blocker=unique,
        evidence_summary_text=evidence_text,
        facts=facts,
    )


def factual_blocked_reply(
    *,
    acceptance: Optional[Dict[str, Any]] = None,
    current_stage: str = "",
    completed_business_steps: int = 0,
    expected_business_steps: int = 0,
    used_tool_actions: int = 0,
    max_tool_actions: int = 0,
    unique_blocker: Optional[Dict[str, Any]] = None,
    evidence_summary_text: str = "",
    facts: Optional[Dict[str, Any]] = None,
) -> str:
    """仅用任务卡事实生成阻塞说明，禁止编造预算门控或未发生的调用。"""
    acc = acceptance or {}
    case_lead = ""
    try:
        from orchestrator_integration.case_run_facts import format_module_case_reply

        case_lead = format_module_case_reply(facts or {})
    except Exception:
        case_lead = ""
    unique = dict(unique_blocker or {})
    blockers = [
        b for b in (acc.get("blockers") or []) if isinstance(b, dict)
    ]
    code = str(
        unique.get("blocker_code")
        or acc.get("unique_blocker_code")
        or ((blockers[0] or {}).get("blocker_code") if blockers else "")
        or "blocked"
    )
    reasons = [str(r) for r in (acc.get("reasons") or []) if r]
    if not reasons:
        reasons = [str(r) for r in (unique.get("reasons") or []) if r]
    recovery = str(
        acc.get("recovery") or unique.get("recovery") or ""
    ).strip()
    stage = current_stage or "(未知)"
    biz = (
        f"{completed_business_steps}/{expected_business_steps}"
        if expected_business_steps
        else f"{completed_business_steps}/—"
    )
    tools = (
        f"{used_tool_actions}/{max_tool_actions}"
        if max_tool_actions
        else f"{used_tool_actions}/—"
    )
    missing_ckpt = ""
    if expected_business_steps > 0 and completed_business_steps <= 0:
        if expected_business_steps == 3:
            missing_ckpt = "三个检查点都缺证据"
        else:
            missing_ckpt = (
                f"{expected_business_steps} 个检查点都缺证据"
            )
    elif expected_business_steps > completed_business_steps:
        missing_ckpt = (
            f"业务检查点仍缺证据"
            f"（{completed_business_steps}/{expected_business_steps}）"
        )

    if code == "fetch_conditions_stall":
        # 与任务卡事实对齐的口径（禁止编造预算门控 / 未发生的一律阻塞）
        evidence_bit = missing_ckpt or "业务检查点仍缺证据"
        lines = [
            f"当前事实是：任务卡为 {code}，阶段仍在 {stage}，"
            f"进度 {biz}，工具 {tools}；{evidence_bit}。",
        ]
        if evidence_summary_text:
            lines.append(
                f"已入账发现（不等于检查点通过）：{evidence_summary_text}。"
            )
        lines.extend(
            [
                "单发「继续」不会放行，也没有证据证明未列出的工具调用都被阻塞。",
                "恢复依赖入口证据齐全且执行 Skill 已授权；"
                "满足后，服务端才会把持久化阶段切到 check_executable 并自动续跑。"
                "未发生阶段迁移和证据更新前，任务仍未推进。",
            ]
        )
        return "".join(lines)

    reason_line = "；".join(reasons[:3]) if reasons else "见任务卡阻塞码"
    lines = []
    if case_lead:
        lines.append(case_lead)
        lines.append(
            f"排查用阻塞码 {code}，阶段仍在 {stage}，"
            f"进度 {biz}，工具 {tools}。"
        )
    else:
        lines.append(
            f"当前事实是：任务卡为 {code}，阶段仍在 {stage}，"
            f"进度 {biz}，工具 {tools}。"
        )
    lines.append(f"原因：{reason_line}。")
    if evidence_summary_text:
        lines.append(
            f"已入账发现（不等于检查点通过）：{evidence_summary_text}。"
        )
    if missing_ckpt:
        lines.append(f"{missing_ckpt}。")
    if code == "waiting_skill_authorization":
        skill = str(
            unique.get("skill_name")
            or acc.get("skill_name")
            or ""
        ).strip()
        skill_bit = f"「{skill}」" if skill else "所需 Skill"
        stop = str(
            unique.get("stop_condition")
            or acc.get("stop_condition")
            or ""
        ).strip()
        # 与工具结果停因关联展示，避免像两个无关故障
        if stop and stop != code:
            head = (
                f"当前事实是：根因 waiting_skill_authorization（缺少 {skill_bit} 授权），"
                f"停止条件 {stop}；阶段仍在 {stage}，进度 {biz}，工具 {tools}。"
            )
            if missing_ckpt:
                head += f"{missing_ckpt}。"
            return (
                head
                + "单发「继续」不会放行。"
                + f"恢复路径：先为 {skill or '所需 Skill'} 请求授权，获批后再续跑。"
                + "未切到 check_executable、未产生业务证据前，不算任务恢复。"
            )
        lines.append(
            f"根因：等待 Skill 授权{skill_bit}；检索到资料不能代替授权。"
            "在扩权完成前阶段不会切换。"
        )
        lines.append(
            "恢复路径：先请求授权并获批后再续跑；单发「继续」不会放行。"
            "未切到下一阶段、未产生业务证据前，不算任务恢复。"
        )
        return "".join(lines)
    if recovery:
        rec = recovery.rstrip("。.;；") + "。"
        lines.append(f"恢复条件：{rec}")
    else:
        lines.append(
            "单发「继续」不会放行；"
            "未发生阶段迁移和证据更新前，任务仍未推进。"
        )
    lines.append(
        "也没有证据证明未列出的工具调用都被阻塞；"
        "以任务卡阶段、阻塞码与业务进度为准。"
    )
    return "".join(lines)
