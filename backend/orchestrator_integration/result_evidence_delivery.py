"""第 4 阶段：结果证据与交付。

结论由执行结果支撑，而非模型措辞。
- 验收条件绑定证据（工具返回 / 页面状态 / DB / 文件）
- 区分已执行 / 已观察 / 已验证
- 交付列出目标、步骤、证据、失败与未完成项
- 证据缺失或矛盾时禁止 completed
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from django.utils import timezone

# 证据声明层级（由弱到强）
CLAIM_EXECUTED = "executed"  # 工具已调用并返回
CLAIM_OBSERVED = "observed"  # 观察到外部状态（页面/DB/文件）
CLAIM_VERIFIED = "verified"  # 对照期望完成校验

CLAIM_RANK = {
    CLAIM_EXECUTED: 1,
    CLAIM_OBSERVED: 2,
    CLAIM_VERIFIED: 3,
    # 兼容旧值
    "observation": 2,
    "document": 2,
    "inference": 1,
}

# 会话占位 + 编排脚手架：不得发明验收条件（例如 fetch_conditions:check:0），
# 否则检查点台账已 1/1 通过仍会被 claim_insufficient / missing_evidence 卡住。
# 注意：不排除 run_or_browser / assert_and_deliver / execute —— 写入/执行流仍需证据门禁。
_NON_ACCEPTANCE_STAGE_IDS = frozenset(
    {
        "",
        "single",
        "kb_rules",
        "summarize",
        "tool_prep",
        "fetch_conditions",
        "check_executable",
        "verify_ui_coverage",
        "verify_readonly",
        "verify_deliver",
        "deliver",
        "cleanup_data",
    }
)


def _is_business_stage(stage_id: str) -> bool:
    return str(stage_id or "").strip() not in _NON_ACCEPTANCE_STAGE_IDS


def _has_query_result_payload(
    structured: Optional[Dict[str, Any]] = None,
    evidence: Optional[Dict[str, Any]] = None,
) -> bool:
    """只读查询结构化结果：modules/cases/total 等即可作为观察证据载荷。"""
    structured = structured or {}
    evidence = evidence or {}
    data = structured.get("data") if isinstance(structured.get("data"), dict) else {}
    nested = (
        structured.get("evidence")
        if isinstance(structured.get("evidence"), dict)
        else {}
    )
    for blob in (structured, data, evidence, nested):
        if not isinstance(blob, dict):
            continue
        if blob.get("modules") or blob.get("cases") or blob.get("testcases"):
            return True
        if blob.get("module_list_ids") or blob.get("list_case_ids"):
            return True
        if blob.get("total") is not None and (
            blob.get("modules") is not None
            or blob.get("cases") is not None
            or blob.get("module_count") is not None
            or blob.get("case_count") is not None
        ):
            return True
        if blob.get("case_id") not in (None, "") or blob.get("module_id") not in (
            None,
            "",
        ):
            return True
        if blob.get("first_case_id") not in (None, ""):
            return True
    return False


def _has_traceable_evidence_ref(
    structured: Optional[Dict[str, Any]] = None,
    evidence: Optional[Dict[str, Any]] = None,
    *,
    operation_id: str = "",
) -> bool:
    """可追溯引用：output_ref / evidence_id / operation_id（只读查询调用 ID）。"""
    structured = structured or {}
    evidence = evidence or {}
    nested = (
        structured.get("evidence")
        if isinstance(structured.get("evidence"), dict)
        else {}
    )
    op = str(
        operation_id
        or evidence.get("operation_id")
        or structured.get("operation_id")
        or nested.get("operation_id")
        or evidence.get("tool_call_id")
        or ""
    ).strip()
    return bool(
        evidence.get("output_ref")
        or evidence.get("evidence_id")
        or structured.get("output_ref")
        or structured.get("evidence_id")
        or nested.get("output_ref")
        or nested.get("evidence_id")
        or op
    )


def _has_persisted_evidence_handle(
    structured: Optional[Dict[str, Any]] = None,
    evidence: Optional[Dict[str, Any]] = None,
) -> bool:
    """verified 所需的持久化句柄：output_ref / evidence_id（operation_id 不够）。"""
    structured = structured or {}
    evidence = evidence or {}
    nested = (
        structured.get("evidence")
        if isinstance(structured.get("evidence"), dict)
        else {}
    )
    return bool(
        evidence.get("output_ref")
        or evidence.get("evidence_id")
        or structured.get("output_ref")
        or structured.get("evidence_id")
        or nested.get("output_ref")
        or nested.get("evidence_id")
    )


def _demote_unreferenced_verified(
    level: str,
    *,
    structured: Optional[Dict[str, Any]] = None,
    evidence: Optional[Dict[str, Any]] = None,
    operation_id: str = "",
) -> str:
    """verified 必须带持久化证据句柄；仅有 operation_id 最高降为 observed。"""
    if level != CLAIM_VERIFIED:
        return level
    # verified ≠ observed：调用 ID 可追溯查询，但不能单独维持 verified
    if _has_persisted_evidence_handle(structured, evidence):
        return CLAIM_VERIFIED
    structured = structured or {}
    evidence = evidence or {}
    data = structured.get("data") if isinstance(structured.get("data"), dict) else {}
    if (
        any(
            data.get(k) or structured.get(k) or evidence.get(k)
            for k in (
                "page_state",
                "page_url",
                "dom_snapshot",
                "db_row",
                "file_path",
                "resource_id",
                "source_url",
                "side_effect_before",
                "side_effect_after",
            )
        )
        or _has_query_result_payload(structured, evidence)
        or _has_traceable_evidence_ref(
            structured, evidence, operation_id=operation_id
        )
    ):
        return CLAIM_OBSERVED
    return CLAIM_EXECUTED


def classify_claim_level(
    *,
    tool_name: str = "",
    step_status: str = "",
    structured: Optional[Dict[str, Any]] = None,
    evidence: Optional[Dict[str, Any]] = None,
) -> str:
    """根据步骤结果判定证据层级。"""
    structured = structured or {}
    evidence = evidence or {}
    name = (tool_name or "").strip().lower()
    status = (step_status or structured.get("status") or "").strip().lower()

    level = CLAIM_EXECUTED

    # 显式声明优先（仍受引用门禁约束）
    explicit = (
        structured.get("claim_level")
        or structured.get("claim_type")
        or evidence.get("claim_level")
        or evidence.get("claim_type")
        or ""
    )
    if explicit in CLAIM_RANK and explicit in {
        CLAIM_EXECUTED,
        CLAIM_OBSERVED,
        CLAIM_VERIFIED,
    }:
        level = str(explicit)
    elif name in {"assert_task_postcondition", "assert_and_deliver"} or (
        "assert" in name and "postcondition" in name
    ):
        # 工具调用成功 ≠ 业务验收通过；ok=false 最高只能 executed
        verdict_ok = structured.get("ok")
        if verdict_ok is None and isinstance(structured.get("data"), dict):
            verdict_ok = structured["data"].get("ok")
        if verdict_ok is False:
            level = CLAIM_EXECUTED
        elif status in {"succeeded", "ok", "passed"} and verdict_ok is not False:
            level = CLAIM_VERIFIED
        else:
            level = CLAIM_EXECUTED
    else:
        # 副作用前后态变化 → 已观察
        before = evidence.get("side_effect_before")
        after = evidence.get("side_effect_after")
        if before is None:
            before = (structured.get("evidence") or {}).get("side_effect_before")
        if after is None:
            after = (structured.get("evidence") or {}).get("side_effect_after")
        if before is not None and after is not None and before != after:
            level = CLAIM_OBSERVED
        else:
            # 页面/资源观测字段
            data = (
                structured.get("data")
                if isinstance(structured.get("data"), dict)
                else {}
            )
            obs = (
                evidence.get("browser_observation")
                if isinstance(evidence.get("browser_observation"), dict)
                else {}
            )
            nested_ev = (
                structured.get("evidence")
                if isinstance(structured.get("evidence"), dict)
                else {}
            )
            shots = (
                evidence.get("screenshots")
                or nested_ev.get("screenshots")
                or obs.get("screenshots")
                or structured.get("screenshots")
                or data.get("screenshots")
            )
            summary_blob = " ".join(
                str(x)
                for x in (
                    evidence.get("summary"),
                    structured.get("summary"),
                    data.get("summary"),
                    evidence.get("stdout_head"),
                    structured.get("stdout_head"),
                )
                if x
            )
            browser_observed = bool(
                any(
                    data.get(k) or structured.get(k) or evidence.get(k) or obs.get(k)
                    for k in (
                        "page_state",
                        "page_url",
                        "dom_snapshot",
                        "db_row",
                        "file_path",
                        "resource_id",
                        "source_url",
                        "url",
                    )
                )
                or shots
                or evidence.get("screenshot_path")
                or nested_ev.get("screenshot_path")
                or (
                    "OK_GOTO:" in summary_blob
                    or "FINAL_URL:" in summary_blob
                    or "PAGE_COUNT:" in summary_blob
                )
            )
            if browser_observed or _has_query_result_payload(structured, evidence):
                if status in {"succeeded", "ok", "passed", "skipped"}:
                    # 页面/截图/查询成功 → observed（已观察 ≠ verified）
                    level = CLAIM_OBSERVED
                else:
                    level = CLAIM_EXECUTED
            elif status in {"succeeded", "ok", "passed", "skipped"}:
                level = CLAIM_EXECUTED
            elif status in {"failed", "cancelled", "unknown", "blocked"}:
                level = CLAIM_EXECUTED
            else:
                level = CLAIM_EXECUTED

    op_id = str(
        evidence.get("operation_id")
        or structured.get("operation_id")
        or ""
    ).strip()
    return _demote_unreferenced_verified(
        level,
        structured=structured,
        evidence=evidence,
        operation_id=op_id,
    )


def _criteria_from_stage_plan(stage_plan: Sequence[Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for s in stage_plan or []:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("stage_id") or s.get("node_id") or "")
        if not _is_business_stage(sid):
            continue
        checks = list(s.get("completion_checks") or [])
        if s.get("acceptance") and not checks:
            checks = [s.get("acceptance")]
        # 兼容 tool_auth manifest 风格
        if not checks and s.get("acceptance_evidence"):
            checks = list(s.get("acceptance_evidence") or [])
        # summarize without acceptance is not a business checkpoint
        if sid == "summarize" and not checks:
            continue
        for i, c in enumerate(checks):
            if isinstance(c, dict):
                cid = str(c.get("criterion_id") or c.get("id") or f"{sid}:{i}")
                desc = str(c.get("description") or c.get("text") or c)
                required = str(c.get("required_claim") or CLAIM_OBSERVED)
                kind = str(c.get("evidence_kind") or c.get("kind") or "tool_return")
            else:
                cid = f"{sid}:{i}"
                desc = str(c)
                required = CLAIM_OBSERVED
                kind = "tool_return"
            out.append(
                {
                    "criterion_id": cid,
                    "stage_id": sid,
                    "description": desc,
                    "required_claim": required
                    if required in CLAIM_RANK
                    else CLAIM_OBSERVED,
                    "evidence_kind": kind,  # tool_return|page_state|db_record|file
                }
            )
    return out


def _criteria_from_task_plan(facts: Dict[str, Any]) -> List[Dict[str, Any]]:
    plan = facts.get("task_plan") if isinstance(facts.get("task_plan"), dict) else {}
    nodes = list(plan.get("nodes") or [])
    out: List[Dict[str, Any]] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        nid = str(node.get("node_id") or "")
        if not _is_business_stage(nid):
            continue
        for i, c in enumerate(node.get("completion_checks") or []):
            if isinstance(c, dict):
                out.append(
                    {
                        "criterion_id": str(
                            c.get("criterion_id") or f"{nid}:check:{i}"
                        ),
                        "stage_id": nid,
                        "description": str(
                            c.get("description") or c.get("text") or c
                        ),
                        "required_claim": str(
                            c.get("required_claim") or CLAIM_OBSERVED
                        ),
                        "evidence_kind": str(
                            c.get("evidence_kind") or "tool_return"
                        ),
                    }
                )
            else:
                out.append(
                    {
                        "criterion_id": f"{nid}:check:{i}",
                        "stage_id": nid,
                        "description": str(c),
                        "required_claim": CLAIM_OBSERVED,
                        "evidence_kind": "tool_return",
                    }
                )
    return out


def list_acceptance_criteria(task) -> List[Dict[str, Any]]:
    """收集任务验收条件（阶段计划 + 编排计划）。"""
    facts = dict(getattr(task, "facts", None) or {})
    criteria = _criteria_from_task_plan(facts)
    if not criteria:
        criteria = _criteria_from_stage_plan(
            list(getattr(task, "stage_plan", None) or [])
        )
    # 去重
    seen = set()
    uniq: List[Dict[str, Any]] = []
    for c in criteria:
        cid = c["criterion_id"]
        if cid in seen:
            continue
        seen.add(cid)
        uniq.append(c)
    return uniq


def _step_rows(task) -> List[Dict[str, Any]]:
    from orchestrator_integration.models import AgentStep

    rows = list(
        AgentStep.objects.filter(task=task)
        .order_by("step_number")
        .values(
            "step_number",
            "step_id",
            "stage_id",
            "status",
            "tool_name",
            "tool_output_summary",
            "tool_input",
            "operation_id",
            "structured_result",
            "evidence",
        )
    )
    for r in rows:
        ev = r.get("evidence") if isinstance(r.get("evidence"), dict) else {}
        st = r.get("structured_result") if isinstance(r.get("structured_result"), dict) else {}
        # 仅使用显式 operation_id / tool_call_id，禁止用 step_id 冒充证据引用
        op_id = str(
            r.get("operation_id")
            or ev.get("operation_id")
            or st.get("operation_id")
            or ev.get("tool_call_id")
            or ""
        ).strip()
        # 把 operation_id 归一进 evidence，供分级与绑定共用
        if op_id and not ev.get("operation_id"):
            ev = dict(ev)
            ev["operation_id"] = op_id
            r["evidence"] = ev
        if op_id and not st.get("operation_id"):
            st = dict(st)
            st["operation_id"] = op_id
            r["structured_result"] = st
        level = classify_claim_level(
            tool_name=r.get("tool_name") or "",
            step_status=r.get("status") or "",
            structured=st,
            evidence=ev,
        )
        r["claim_level"] = level
        # 可追溯引用：优先 output_ref/evidence_id；否则用 op://operation_id
        ref = (
            ev.get("output_ref")
            or st.get("output_ref")
            or ""
        )
        if not ref and op_id:
            ref = f"op://{op_id}"
        r["output_ref"] = ref
        r["evidence_id"] = ev.get("evidence_id") or st.get("evidence_id")
        r["operation_id"] = op_id
        r["side_effect_before"] = ev.get("side_effect_before")
        r["side_effect_after"] = ev.get("side_effect_after")
    return rows


def _is_discovery_stage(stage_id: str = "") -> bool:
    sid = str(stage_id or "").strip().lower()
    if not sid:
        return False
    needles = (
        "query_case",
        "query_module",
        "list_case",
        "list_module",
        "open_detail",
        "query_cases",
        "query_modules",
    )
    return any(n in sid for n in needles)


def _discovery_claim_from_facts(
    facts: Optional[Dict[str, Any]],
    *,
    stage_id: str = "",
) -> Optional[Dict[str, Any]]:
    """discovery_evidence 已有列表/op 时，查询类条件至少算 observed。

    AgentStep 上偶发只有 executed（结构化未写入步骤），但 facts 已回显用例 ID，
    不得再以 claim_insufficient:executed → missing_evidence 卡住浏览器已通过任务。
    """
    facts = facts if isinstance(facts, dict) else {}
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
    sid = str(stage_id or "").lower()
    case_ids = list(disc.get("list_case_ids") or struct.get("case_ids") or [])
    case_count = disc.get("list_case_count_parsed")
    if case_count is None:
        case_count = struct.get("case_count")
    list_op = str(
        disc.get("list_operation_id")
        or disc.get("cases_operation_id")
        or struct.get("list_operation_id")
        or ""
    ).strip()
    module_ids = list(disc.get("list_module_ids") or struct.get("module_list_ids") or [])
    modules_op = str(
        disc.get("modules_operation_id") or struct.get("modules_operation_id") or ""
    ).strip()

    wants_modules = "module" in sid and "case" not in sid
    wants_detail = "detail" in sid
    if wants_modules:
        if not (module_ids or modules_op or disc.get("module_count") is not None):
            return None
        op = modules_op
        summary = f"modules={len(module_ids) or disc.get('module_count') or 0}"
    elif wants_detail:
        detail_ops = [
            str(x)
            for x in (
                disc.get("detail_operation_ids")
                or struct.get("detail_operation_ids")
                or []
            )
            if x
        ]
        detail_reads = list(disc.get("detail_reads") or struct.get("detail_reads") or [])
        if not (detail_ops or detail_reads):
            return None
        op = detail_ops[-1] if detail_ops else ""
        summary = f"detail_reads={len(detail_reads) or len(detail_ops)}"
    else:
        if not (
            case_ids
            or list_op
            or case_count not in (None, "")
            or disc.get("list_empty_confirmed")
            or struct.get("list_empty_confirmed")
        ):
            return None
        if not _is_discovery_stage(sid) and sid:
            return None
        op = list_op
        summary = f"list_case_ids={len(case_ids) or int(case_count or 0)}"
    return {
        "claim_level": CLAIM_OBSERVED,
        "bound": True,
        "operation_id": op,
        "output_ref": f"op://{op}" if op else "facts://discovery_evidence",
        "summary": summary,
        "tool_name": "discovery_evidence",
        "step_status": "succeeded",
    }


_EXPLAIN_TOOLS = frozenset(
    {
        "read_skill_content",
        "knowledge_search",
        "read_skill",
    }
)


def _step_command(step: Optional[Dict[str, Any]]) -> str:
    step = step or {}
    raw = step.get("tool_input")
    inp = raw if isinstance(raw, dict) else {}
    bits = [
        str(inp.get("command") or ""),
        str(inp.get("script") or ""),
        str(step.get("tool_output_summary") or ""),
    ]
    return "\n".join(x for x in bits if x)


def _step_operation_kind(step: Optional[Dict[str, Any]]) -> str:
    step = step or {}
    tool = str(step.get("tool_name") or "").strip().lower()
    if tool in _EXPLAIN_TOOLS or "knowledge_search" in tool or "skill_content" in tool:
        return "explain"
    cmd = _step_command(step)
    try:
        from orchestrator_integration.execute_flow_guard import (
            classify_readonly_operation,
            is_case_detail_read_command,
        )

        if is_case_detail_read_command(cmd):
            return "detail_case"
        kind = classify_readonly_operation(cmd, step.get("tool_name") or "")
        if kind and kind not in {"other", "readonly_other"}:
            return str(kind)
    except Exception:
        pass
    sid = str(step.get("stage_id") or "").lower()
    if "detail" in sid:
        return "detail_case"
    if "list" in sid or sid == "query_cases":
        return "list_cases"
    if "module" in sid:
        return "list_modules"
    return ""


def _criterion_operation_kind(criterion: Optional[Dict[str, Any]]) -> str:
    sid = str((criterion or {}).get("stage_id") or "").lower()
    desc = str((criterion or {}).get("description") or "").lower()
    blob = f"{sid} {desc}"
    if "detail" in blob or "详情" in blob:
        return "detail_case"
    if "module" in sid and "case" not in sid:
        return "list_modules"
    if "list" in sid or sid in {"query_cases", "query_case_list"} or "列表" in desc:
        return "list_cases"
    return ""


def _facts_operation_ids(facts: Dict[str, Any], kind: str) -> List[str]:
    disc = facts.get("discovery_evidence") if isinstance(facts.get("discovery_evidence"), dict) else {}
    struct = facts.get("structured_results") if isinstance(facts.get("structured_results"), dict) else {}
    if kind == "list_modules":
        op = str(disc.get("modules_operation_id") or struct.get("modules_operation_id") or "")
        return [op] if op else []
    if kind == "detail_case":
        return [
            str(x)
            for x in (
                disc.get("detail_operation_ids")
                or struct.get("detail_operation_ids")
                or []
            )
            if x
        ]
    op = str(disc.get("list_operation_id") or struct.get("list_operation_id") or "")
    return [op] if op else []


def _step_matches_criterion(
    step: Dict[str, Any],
    criterion: Dict[str, Any],
    facts: Optional[Dict[str, Any]] = None,
) -> bool:
    """交付绑定只接受匹配步骤、操作、目标及类型的凭证。"""
    facts = facts or {}
    kind = _step_operation_kind(step)
    want = _criterion_operation_kind(criterion)
    sid = str(criterion.get("stage_id") or "")
    if kind == "explain":
        # 模块/列表/详情检查点不接受 Skill 说明；其它阶段保持原绑定
        return sid not in {
            "query_modules",
            "query_case_list",
            "query_case_detail",
        }
    if want and kind and kind != want:
        # query_cases 合并节点允许列表凭证，详情仍须详情类型
        if not (want == "list_cases" and str(criterion.get("stage_id") or "") == "query_cases"):
            return False
        if kind == "detail_case":
            return False
    step_stage = str(step.get("stage_id") or "")
    if want and not kind:
        # 类型未知时不得把断言/浏览步骤绑到查询检查点
        if not step_stage or (sid and step_stage != sid):
            return False
    if sid and step_stage and step_stage != sid and want and kind and kind != want:
        return False
    cmd = _step_command(step)
    qctx = facts.get("query_context") if isinstance(facts.get("query_context"), dict) else {}
    target_mid = qctx.get("frozen_module_id") or qctx.get("module_id")
    if target_mid not in (None, "") and cmd:
        m = None
        try:
            from orchestrator_integration.execute_flow_guard import _extract_cmd_context

            m = _extract_cmd_context(cmd).get("module_id")
        except Exception:
            m = None
        if m is not None and int(m) != int(target_mid) and want == "list_cases":
            return False
    return True


def bind_criteria_to_evidence(
    task,
    *,
    criteria: Optional[Sequence[Dict[str, Any]]] = None,
    steps: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """将验收条件绑定到步骤证据。"""
    criteria = list(criteria if criteria is not None else list_acceptance_criteria(task))
    steps = list(steps if steps is not None else _step_rows(task))
    facts = dict(getattr(task, "facts", None) or {})
    bindings: List[Dict[str, Any]] = []

    for c in criteria:
        sid = c.get("stage_id") or ""
        want = _criterion_operation_kind(c)
        discovery = _is_discovery_stage(str(sid)) or str(sid) in {
            "query_case_list",
            "query_case_detail",
            "query_modules",
            "query_cases",
        }
        if discovery:
            matched = [s for s in steps if _step_matches_criterion(s, c, facts)]
            preferred_ops = set(_facts_operation_ids(facts, want or "list_cases"))
            preferred = [
                s
                for s in matched
                if str(s.get("operation_id") or "") in preferred_ops
            ]
            candidates = preferred or matched
        else:
            stage_steps = [
                s for s in steps if (not sid) or str(s.get("stage_id") or "") == sid
            ]
            # 优先同阶段；详情不得回落到列表步骤去重
            if "detail" in str(sid).lower():
                candidates = stage_steps
            else:
                candidates = [
                    s
                    for s in (stage_steps or list(steps))
                    if _step_operation_kind(s) != "explain"
                ]
        best = None
        # 按匹配质量选，不按回执顺序取末条
        ranked = sorted(
            candidates,
            key=lambda s: (
                1 if str(s.get("status") or "") in {"succeeded", "skipped", "ok", "passed"} else 0,
                1 if str(s.get("operation_id") or "") in set(_facts_operation_ids(facts, want or "")) else 0,
                int(s.get("step_number") or 0),
            ),
            reverse=True,
        )
        for s in ranked:
            st = str(s.get("status") or "")
            if st in {"failed", "cancelled", "unknown", "blocked"}:
                # 失败步骤也可作为「已执行」证据，但不能满足 verified
                if best is None:
                    best = s
                continue
            if st in {"succeeded", "skipped", "ok", "passed"}:
                best = s
                break
        claim = (best or {}).get("claim_level") or ""
        required = c.get("required_claim") or CLAIM_OBSERVED
        rank_ok = CLAIM_RANK.get(claim, 0) >= CLAIM_RANK.get(required, 2)
        best_ev = (
            (best or {}).get("evidence")
            if isinstance((best or {}).get("evidence"), dict)
            else {}
        )
        best_st = (
            (best or {}).get("structured_result")
            if isinstance((best or {}).get("structured_result"), dict)
            else {}
        )
        best_op = str(
            (best or {}).get("operation_id")
            or best_ev.get("operation_id")
            or best_st.get("operation_id")
            or ""
        ).strip()
        has_ref = _has_traceable_evidence_ref(
            best_st, best_ev, operation_id=best_op
        ) or bool((best or {}).get("output_ref") or (best or {}).get("evidence_id"))
        # 成功只读查询：结构化结果本身也可绑定（无需截图/文件）
        if not has_ref and best is not None:
            has_ref = _has_query_result_payload(best_st, best_ev)
        out_ref = (best or {}).get("output_ref") or ""
        if not out_ref and best_op:
            out_ref = f"op://{best_op}"
        claim_ok = bool(rank_ok and has_ref and best)
        summary = ((best or {}).get("tool_output_summary") or "")[:500]
        tool_name = (best or {}).get("tool_name")
        step_id = (best or {}).get("step_id")
        step_status = (best or {}).get("status")
        evidence_id = (best or {}).get("evidence_id")

        # 步骤只有 executed、但 facts 已有用例/模块列表 → 用 discovery 升为 observed
        if (not claim_ok) and _is_discovery_stage(str(sid)):
            disc_claim = _discovery_claim_from_facts(facts, stage_id=str(sid))
            if disc_claim:
                disc_level = str(disc_claim.get("claim_level") or CLAIM_OBSERVED)
                if CLAIM_RANK.get(disc_level, 0) >= CLAIM_RANK.get(required, 2):
                    claim = disc_level
                    claim_ok = True
                    has_ref = True
                    best_op = str(disc_claim.get("operation_id") or best_op or "")
                    out_ref = str(disc_claim.get("output_ref") or out_ref or "")
                    summary = str(disc_claim.get("summary") or summary)
                    tool_name = tool_name or disc_claim.get("tool_name")
                    step_status = step_status or disc_claim.get("step_status")

        bindings.append(
            {
                **c,
                "bound": bool((best is not None and has_ref) or claim_ok),
                "claim_level": claim or None,
                "claim_ok": claim_ok,
                "step_id": step_id,
                "step_status": step_status,
                "tool_name": tool_name,
                "output_ref": out_ref,
                "evidence_id": evidence_id,
                "operation_id": best_op,
                "summary": summary,
            }
        )
    return bindings


def detect_evidence_contradictions(
    steps: Sequence[Dict[str, Any]],
    bindings: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """检测证据矛盾：工具成功但状态未变；期望≠观察；声明 verified 但无观察。"""
    issues: List[Dict[str, Any]] = []
    for s in steps:
        status = str(s.get("status") or "")
        before = s.get("side_effect_before")
        after = s.get("side_effect_after")
        # 验证方法1：工具返回成功，但页面/业务状态未改变
        st = s.get("structured_result") if isinstance(s.get("structured_result"), dict) else {}
        if (
            status in {"succeeded", "ok", "passed"}
            and before is not None
            and after is not None
            and before == after
            and not st.get("no_side_effect")
            and not st.get("read_only")
        ):
            issues.append(
                {
                    "code": "success_but_state_unchanged",
                    "step_id": s.get("step_id"),
                    "tool_name": s.get("tool_name"),
                    "message": (
                        "工具返回成功，但观测到的业务/页面状态未改变"
                        f"（before={before} after={after}）。"
                    ),
                    "before": before,
                    "after": after,
                }
            )

        # expected vs observed on structured evidence
        st = s.get("structured_result") if isinstance(s.get("structured_result"), dict) else {}
        expected = st.get("expected")
        observed = st.get("observed")
        if expected is not None and observed is not None and expected != observed:
            issues.append(
                {
                    "code": "expected_observed_mismatch",
                    "step_id": s.get("step_id"),
                    "tool_name": s.get("tool_name"),
                    "message": f"期望与观察不一致：expected={expected} observed={observed}",
                    "expected": expected,
                    "observed": observed,
                }
            )

        st_claim = str(
            (st.get("claim_level") if isinstance(st, dict) else None)
            or (
                (s.get("evidence") or {}).get("claim_level")
                if isinstance(s.get("evidence"), dict)
                else None
            )
            or s.get("claim_level")
            or ""
        )
        tool_l = str(s.get("tool_name") or "").lower()
        is_assert = (
            tool_l in {"assert_task_postcondition", "assert_and_deliver"}
            or ("assert" in tool_l and "postcondition" in tool_l)
        )
        assert_claimed_ok = bool(
            isinstance(st, dict) and st.get("ok") is True
        )
        ev = s.get("evidence") if isinstance(s.get("evidence"), dict) else {}
        has_ref = _has_traceable_evidence_ref(
            st,
            ev,
            operation_id=str(s.get("operation_id") or ""),
        ) or bool(s.get("output_ref") or s.get("evidence_id"))
        if (
            st_claim == CLAIM_VERIFIED or (is_assert and assert_claimed_ok)
        ) and not has_ref:
            # 降级内存中的声明，避免交付报告继续以 verified 对外
            s["claim_level"] = CLAIM_EXECUTED
            issues.append(
                {
                    "code": "verified_without_evidence",
                    "step_id": s.get("step_id"),
                    "tool_name": s.get("tool_name"),
                    "message": "声明已验证但缺少可追溯证据引用",
                }
            )

    for b in bindings or []:
        if b.get("claim_ok") and b.get("required_claim") == CLAIM_VERIFIED:
            if (b.get("claim_level") or "") != CLAIM_VERIFIED:
                issues.append(
                    {
                        "code": "claim_below_required",
                        "criterion_id": b.get("criterion_id"),
                        "message": (
                            f"条件 {b.get('criterion_id')} 需要 verified，"
                            f"实际为 {b.get('claim_level')}"
                        ),
                    }
                )
    return issues


def build_delivery_report(
    task,
    *,
    bindings: Optional[Sequence[Dict[str, Any]]] = None,
    steps: Optional[Sequence[Dict[str, Any]]] = None,
    contradictions: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """交付报告：目标、步骤结果、证据、失败项、未完成项。"""
    steps = list(steps if steps is not None else _step_rows(task))
    bindings = list(
        bindings
        if bindings is not None
        else bind_criteria_to_evidence(task, steps=steps)
    )
    contradictions = list(
        contradictions
        if contradictions is not None
        else detect_evidence_contradictions(steps, bindings)
    )

    completed_items = [
        {
            "criterion_id": b["criterion_id"],
            "description": b.get("description"),
            "claim_level": b.get("claim_level"),
            "output_ref": b.get("output_ref"),
            "evidence_id": b.get("evidence_id"),
            "step_id": b.get("step_id"),
        }
        for b in bindings
        if b.get("claim_ok")
    ]
    incomplete_items = [
        {
            "criterion_id": b["criterion_id"],
            "description": b.get("description"),
            "reason": (
                "missing_evidence"
                if not b.get("bound")
                else f"claim_insufficient:{b.get('claim_level')}"
            ),
            "required_claim": b.get("required_claim"),
            "claim_level": b.get("claim_level"),
        }
        for b in bindings
        if not b.get("claim_ok")
    ]
    failures = [
        {
            "step_id": s.get("step_id"),
            "stage_id": s.get("stage_id"),
            "tool_name": s.get("tool_name"),
            "status": s.get("status"),
            "summary": (s.get("tool_output_summary") or "")[:500],
            "output_ref": s.get("output_ref") or "",
        }
        for s in steps
        if str(s.get("status") or "") in {"failed", "cancelled", "unknown", "blocked"}
    ]

    step_results = [
        {
            "step_id": s.get("step_id"),
            "stage_id": s.get("stage_id"),
            "status": s.get("status"),
            "tool_name": s.get("tool_name"),
            "claim_level": s.get("claim_level"),
            "output_ref": s.get("output_ref") or "",
            "summary": (s.get("tool_output_summary") or "")[:300],
        }
        for s in steps
    ]

    ok = (
        len(incomplete_items) == 0
        and len(contradictions) == 0
        and (len(bindings) == 0 or len(completed_items) == len(bindings))
        and not any(f.get("status") == "failed" for f in failures)
    )
    # 无准则时：至少要有一步 verified/observed 成功证据才允许完成由上游决定；
    # 此处 ok 仅表示「证据门禁未发现缺口」
    if not bindings:
        ok = len(contradictions) == 0 and not any(
            f.get("status") == "failed" for f in failures
        )

    facts = dict(getattr(task, "facts", None) or {})
    struct = (
        facts.get("structured_results")
        if isinstance(facts.get("structured_results"), dict)
        else {}
    )
    if not struct:
        try:
            from orchestrator_integration.execute_flow_guard import (
                sync_structured_results,
            )

            struct = dict(
                (sync_structured_results(facts) or {}).get("structured_results") or {}
            )
        except Exception:
            struct = {}
    checkpoint_passed = struct.get("checkpoint_passed")
    checkpoint_total = struct.get("checkpoint_total")

    return {
        "goal": getattr(task, "goal", "") or "",
        "task_id": getattr(task, "public_task_id", None) or str(getattr(task, "pk", "")),
        "status": getattr(task, "status", "") or "",
        "step_results": step_results,
        "evidence_bindings": bindings,
        "completed_items": completed_items,
        "incomplete_items": incomplete_items,
        "failures": failures,
        "contradictions": contradictions,
        "ok": ok,
        "checkpoint_passed": checkpoint_passed,
        "checkpoint_total": checkpoint_total,
        "checkpoint_missing_evidence": list(
            struct.get("checkpoint_missing_evidence") or []
        ),
        "result_version": struct.get("updated_at") or "",
        "structured_results": {
            "checkpoint_passed": checkpoint_passed,
            "checkpoint_total": checkpoint_total,
            "checkpoint_all_passed": struct.get("checkpoint_all_passed"),
            "checkpoint_missing_evidence": list(
                struct.get("checkpoint_missing_evidence") or []
            ),
            "case_count": struct.get("case_count"),
            "detail_read_count": struct.get("detail_read_count"),
            "required_detail_count": struct.get("required_detail_count"),
            "detail_objects": list(struct.get("detail_objects") or [])[:500],
            "list_empty_confirmed": struct.get("list_empty_confirmed"),
            "updated_at": struct.get("updated_at") or "",
        },
        "summary": {
            "criteria_total": len(bindings),
            "criteria_ok": len(completed_items),
            "failures": len(failures),
            "contradictions": len(contradictions),
            "checkpoint_passed": checkpoint_passed,
            "checkpoint_total": checkpoint_total,
        },
    }


def gate_completion_on_evidence(
    task,
    acceptance: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """完成门禁：证据缺失或矛盾 → 禁止 completed。

    返回：
      ok: 是否允许 completed
      acceptance: 修订后的 acceptance（失败时 ok=False）
      delivery: 交付报告
    """
    acceptance = dict(acceptance or getattr(task, "acceptance", None) or {})
    steps = _step_rows(task)
    bindings = bind_criteria_to_evidence(task, steps=steps)
    contradictions = detect_evidence_contradictions(steps, bindings)
    delivery = build_delivery_report(
        task,
        bindings=bindings,
        steps=steps,
        contradictions=contradictions,
    )

    reasons: List[str] = list(acceptance.get("reasons") or [])
    blockers: List[Dict[str, Any]] = list(acceptance.get("blockers") or [])
    allow_complete = True

    if contradictions:
        allow_complete = False
        for c in contradictions:
            msg = c.get("message") or c.get("code") or "evidence_contradiction"
            reasons.append(str(msg))
            blockers.append(
                {
                    "blocker_code": c.get("code") or "evidence_contradiction",
                    "step": "evidence_gate",
                    "detail": c,
                }
            )

    # 推断本轮是否仍有执行通道与预算（用于 recovery 归因，不改变门禁结论）
    try:
        from orchestrator_integration.task_state_closure import (
            budget_remaining as _budget_remaining_fn,
        )

        _has_budget = bool(_budget_remaining_fn(task))
    except Exception:
        snap_b = dict(getattr(task, "budget", None) or {})
        used = int(snap_b.get("used_tool_actions") or 0)
        mx = int(snap_b.get("max_tool_actions") or 0)
        _has_budget = mx <= 0 or used < mx
    _facts_for_mount = dict(getattr(task, "facts", None) or {})
    if "executor_mounted" in _facts_for_mount:
        _executor_mounted = bool(_facts_for_mount.get("executor_mounted"))
    else:
        # 默认按已挂载处理：缺证据优先归因「应续跑」，仅显式标记未挂载才报挂载阻塞
        _executor_mounted = True
        for _b in blockers:
            if str((_b or {}).get("blocker_code") or "") in {
                "executor_bind_mismatch",
                "missing_capability",
            } and "execute" in str(
                (_b or {}).get("capability")
                or (_b or {}).get("detail")
                or (_b or {})
            ).lower():
                _executor_mounted = False
                break
    try:
        from orchestrator_integration.final_response_policy import (
            recovery_for_missing_evidence,
        )

        _evidence_recovery = recovery_for_missing_evidence(
            executor_mounted=_executor_mounted,
            budget_remaining=_has_budget,
        )
    except Exception:
        _evidence_recovery = (
            "服务端将在预算内自动续跑采集本轮证据；禁止要求用户代为提供执行证据。"
        )

    # 模块用例覆盖未完成：禁止用「探针/抽样」冒充交付；优先于 claim 缺口
    _cov = {}
    try:
        from orchestrator_integration.execute_flow_guard import (
            assess_module_case_coverage,
            backfill_executed_case_ids_from_ledger,
        )

        _facts_cov = dict(getattr(task, "facts", None) or {})
        _before_exec = list(
            ((_facts_cov.get("discovery_evidence") or {}).get("executed_case_ids") or [])
        )
        _facts_cov = backfill_executed_case_ids_from_ledger(_facts_cov)
        _after_exec = list(
            ((_facts_cov.get("discovery_evidence") or {}).get("executed_case_ids") or [])
        )
        if _after_exec != _before_exec:
            try:
                task.facts = _facts_cov
                type(task).objects.filter(pk=task.pk).update(facts=_facts_cov)
            except Exception:
                pass
        _cov = assess_module_case_coverage(_facts_cov)
    except Exception:
        _cov = {}
    if (
        isinstance(_cov, dict)
        and int(_cov.get("listed") or 0) >= 2
        and not _cov.get("complete")
    ):
        allow_complete = False
        listed_n = int(_cov.get("listed") or 0)
        executed_n = int(_cov.get("executed") or 0)
        remaining_n = int(_cov.get("remaining") or max(0, listed_n - executed_n))
        reasons.append(
            f"模块用例覆盖未完成：列表 {listed_n} 条，已执行 {executed_n} 条，"
            f"剩余 {remaining_n}；禁止抽样交付"
        )
        blockers.append(
            {
                "blocker_code": "module_case_coverage_incomplete",
                "step": "evidence_gate",
                "listed": listed_n,
                "executed": executed_n,
                "remaining": remaining_n,
                "recovery": (
                    "同一 session 继续执行剩余用例并落截图/断言证据；"
                    "禁止仅用 goto 探针冒充模块交付。"
                ),
            }
        )
        # 覆盖缺口时对齐预算，避免任务卡进度 1/1 与「已执行 0/20」矛盾
        try:
            budget = dict(getattr(task, "budget", None) or {})
            budget["expected_business_steps"] = max(
                int(budget.get("expected_business_steps") or 0), listed_n
            )
            budget["completed_business_steps"] = min(
                executed_n, int(budget.get("expected_business_steps") or listed_n)
            )
            task.budget = budget
            type(task).objects.filter(pk=task.pk).update(
                budget=budget,
                updated_at=timezone.now(),
            )
        except Exception:
            pass

    # 有明确验收条件时，必须全部 claim_ok
    if bindings and delivery.get("incomplete_items"):
        # 覆盖未完成时不再叠 missing_evidence，避免假「缺证据停机」掩盖「继续跑用例」
        _skip_claim_block = any(
            str((b or {}).get("blocker_code") or "") == "module_case_coverage_incomplete"
            for b in blockers
            if isinstance(b, dict)
        )
        # 检查点台账 / 业务断言已通过：查询类 claim_insufficient:executed 不得冒充缺证据
        _facts_gate = dict(getattr(task, "facts", None) or {})
        _struct_gate = (
            _facts_gate.get("structured_results")
            if isinstance(_facts_gate.get("structured_results"), dict)
            else {}
        )
        _browser_done = bool(
            _struct_gate.get("checkpoint_all_passed")
            or str(_facts_gate.get("business_check_status") or "") == "passed"
            or any(
                str(b.get("stage_id") or "")
                in {"run_or_browser", "assert_and_deliver", "execute", "execute_testcase"}
                and b.get("claim_ok")
                and CLAIM_RANK.get(str(b.get("claim_level") or ""), 0)
                >= CLAIM_RANK[CLAIM_OBSERVED]
                for b in bindings
            )
        )
        _pending_claim_items = []
        for item in delivery["incomplete_items"]:
            cid = str(item.get("criterion_id") or "")
            reason = str(item.get("reason") or "")
            stage_hint = cid.split(":")[0] if ":" in cid else cid
            # 检查点/业务断言已通过：脚手架条件缺绑定不得再冒充缺证据
            # （含 claim_insufficient / missing_evidence；否则 deferred 跳末后仍假 blocked）
            if _browser_done and (
                "claim_insufficient" in reason
                or reason in {"missing_evidence", "unbound", "no_evidence"}
                or reason.startswith("missing_evidence")
            ):
                continue
            if (
                _browser_done
                and _is_discovery_stage(stage_hint)
                and ("claim" in reason or "missing" in reason)
            ):
                continue
            _pending_claim_items.append(item)
        if _pending_claim_items and not _skip_claim_block:
            allow_complete = False
            for item in _pending_claim_items:
                reasons.append(
                    f"验收条件缺少合格证据: {item.get('criterion_id')} "
                    f"({item.get('reason')})"
                )
                blockers.append(
                    {
                        "blocker_code": (
                            "executor_bind_mismatch"
                            if not _executor_mounted
                            else "missing_evidence"
                        ),
                        "step": "evidence_gate",
                        "criterion_id": item.get("criterion_id"),
                        "recovery": _evidence_recovery,
                    }
                )
        elif not _pending_claim_items and delivery.get("incomplete_items"):
            # 全部是已被浏览器通过吸收的查询条件：同步交付口径
            delivery = dict(delivery)
            delivery["incomplete_items"] = []
            delivery["ok"] = (
                len(delivery.get("contradictions") or []) == 0
                and not any(
                    f.get("status") == "failed"
                    for f in (delivery.get("failures") or [])
                )
            )

    # 上游已 ok=False 则保持
    if acceptance.get("ok") is False:
        allow_complete = False

    # 末次浏览器 unknown/failed 或业务检查 pending：检查点台账不得单独放行 completed
    try:
        from orchestrator_integration.execution_policy import (
            execute_browser_acceptance_unresolved,
        )

        _unresolved_gate = execute_browser_acceptance_unresolved(
            dict(getattr(task, "facts", None) or {}),
            list((acceptance or {}).get("tool_results") or []),
        )
        if _unresolved_gate:
            allow_complete = False
            reasons.append(_unresolved_gate)
            blockers.append(
                {
                    "blocker_code": "business_check_pending",
                    "step": "evidence_gate",
                    "message": _unresolved_gate,
                }
            )
    except Exception:
        pass

    # 上游声称 ok，但门禁失败 → 翻转为 blocked
    if acceptance.get("ok") and not allow_complete:
        acceptance = dict(acceptance)
        acceptance["ok"] = False
        acceptance["reasons"] = list(dict.fromkeys(reasons))
        acceptance["blockers"] = blockers
        acceptance["recovery"] = (
            "证据缺失或互相矛盾，禁止标记完成；" + _evidence_recovery
        )
        acceptance["delivery"] = delivery
        acceptance["evidence_gate"] = {
            "ok": False,
            "contradictions": contradictions,
            "incomplete": delivery.get("incomplete_items") or [],
            "auto_continue_eligible": bool(_executor_mounted and _has_budget),
        }
    elif allow_complete:
        acceptance = dict(acceptance)
        acceptance.setdefault("ok", True)
        acceptance["delivery"] = delivery
        acceptance["evidence_gate"] = {"ok": True}
    else:
        acceptance = dict(acceptance)
        acceptance["ok"] = False
        acceptance["reasons"] = list(dict.fromkeys(reasons)) or [
            "证据门禁未通过"
        ]
        acceptance["blockers"] = blockers
        acceptance["recovery"] = _evidence_recovery
        acceptance["delivery"] = delivery
        acceptance["evidence_gate"] = {
            "ok": False,
            "auto_continue_eligible": bool(_executor_mounted and _has_budget),
        }

    # 持久化交付快照
    try:
        facts = dict(getattr(task, "facts", None) or {})
        facts["delivery_report"] = delivery
        task.facts = facts
        type(task).objects.filter(pk=task.pk).update(facts=facts)
    except Exception:
        pass

    return {
        "ok": bool(allow_complete and acceptance.get("ok")),
        "acceptance": acceptance,
        "delivery": delivery,
        "contradictions": contradictions,
        "bindings": bindings,
    }


def persist_step_claim_level(step, claim_level: str) -> None:
    """回写步骤 evidence.claim_level。"""
    try:
        ev = dict(getattr(step, "evidence", None) or {})
        ev["claim_level"] = claim_level
        step.evidence = ev
        type(step).objects.filter(pk=step.pk).update(evidence=ev)
    except Exception:
        pass
