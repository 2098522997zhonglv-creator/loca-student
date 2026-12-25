"""只读用例列表：模型停在 Skill 说明后，由服务端继续查出列表或总数。"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)

InvokeTool = Callable[[str, str], str]


def _as_dict(value: Any) -> Dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _listed_ids(disc: Dict[str, Any]) -> list:
    out = []
    for item in disc.get("list_case_ids") or []:
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


def readonly_query_forbids_execute(
    facts: Optional[Dict[str, Any]] = None,
    *,
    auth_scope: Optional[Dict[str, Any]] = None,
    stage: str = "",
) -> bool:
    blob = _as_dict(facts)
    goal = _as_dict(blob.get("task_goal"))
    if not goal:
        goal = _as_dict(_as_dict(blob.get("task_plan")).get("task_goal"))
    auth = _as_dict(auth_scope) or _as_dict(blob.get("auth_scope"))
    if blob.get("forbid_case_execution") or blob.get("readonly_verify"):
        return True
    if auth.get("forbid_case_execution") or auth.get("readonly_verify"):
        return True
    if "execute_testcase" in set(auth.get("deny_actions") or []):
        return True
    if goal.get("do_not_execute") or str(goal.get("path") or "") == "readonly":
        return True
    _ = stage
    return False


def readonly_continue_env_ok(task, skill_name: str) -> bool:
    """续跑前重新确认只读 Skill 仍可调用。"""
    if task is None:
        return False
    status = str(getattr(task, "status", "") or "")
    if status in {"cancelled", "cancelling", "awaiting_approval", "waiting_approval"}:
        return False
    try:
        from orchestrator_integration.task_orchestrator.env_readiness import (
            probe_required_capabilities,
        )

        probe = probe_required_capabilities(
            required_skills=[skill_name],
            project_id=getattr(task, "project_id", None),
            task=task,
            auth_scope=dict(getattr(task, "auth_scope", None) or {}),
            mount_execute=True,
            executor_mounted=True,
        )
        if probe.get("ok"):
            return True
        reasons = {
            str(item.get("reason") or "")
            for item in (probe.get("missing") or [])
            if isinstance(item, dict)
        }
        return not bool(
            reasons
            & {
                "skill_dir_missing",
                "skill_inactive",
                "executor_not_mounted",
                "skill_missing",
                "skill_missing_or_inactive",
                "not_callable",
                "not_authorized",
            }
        )
    except Exception:
        logger.debug("readonly continue env recheck skipped", exc_info=True)
        return False


def readonly_history_unfinished(task) -> bool:
    if task is None:
        return False
    facts = _as_dict(getattr(task, "facts", None))
    goal = _as_dict(facts.get("task_goal"))
    actions = [
        str(a.get("action") or "")
        for a in (goal.get("actions") or [])
        if isinstance(a, dict)
    ]
    if "query_history" not in actions:
        return False
    if str(getattr(task, "status", "") or "") in {
        "cancelled",
        "cancelling",
        "awaiting_approval",
        "waiting_approval",
    }:
        return False
    ckpt = _as_dict(_as_dict(facts.get("checkpoint_evidence")).get("query_execution_history"))
    if str(ckpt.get("status") or "") == "passed":
        disc = _as_dict(facts.get("discovery_evidence"))
        ids = []
        for item in disc.get("history_record_ids") or []:
            try:
                ids.append(int(item))
            except (TypeError, ValueError):
                continue
        returned = disc.get("history_returned_count")
        try:
            returned_n = int(returned) if returned is not None else len(ids)
        except (TypeError, ValueError):
            returned_n = len(ids)
        total = disc.get("history_total")
        try:
            total_n = int(total) if total is not None else None
        except (TypeError, ValueError):
            total_n = None
        filters = _as_dict(goal.get("filters"))
        actions = [
            str(a.get("action") or "")
            for a in (goal.get("actions") or [])
            if isinstance(a, dict)
        ]
        deliver_all = bool(
            "list" not in actions
            and goal.get("list_count") in (None, "")
            and (
                goal.get("execute_all")
                or filters.get("deliver_all")
                or str(goal.get("path") or "") == "readonly"
            )
        )
        if deliver_all:
            if total_n is None:
                return False
            return returned_n < max(total_n, 0)
        need = goal.get("list_count")
        if need in (None, ""):
            return False
        try:
            need_n = int(need)
        except (TypeError, ValueError):
            return False
        target_n = need_n if total_n is None else min(need_n, max(total_n, 0))
        return returned_n < target_n
    if str(goal.get("path") or "") == "execute":
        disc = _as_dict(facts.get("discovery_evidence"))
        executed = bool(
            disc.get("execution_id")
            or facts.get("execution_id")
            or str(_as_dict(_as_dict(facts.get("checkpoint_evidence")).get("run_or_browser")).get("status") or "")
            == "passed"
        )
        if not executed:
            return False
    return True


def try_server_readonly_history(
    task,
    *,
    invoke_tool: Optional[InvokeTool] = None,
) -> Dict[str, Any]:
    if not readonly_history_unfinished(task):
        return {"ok": False, "skipped": True, "reason": "not_pending"}
    if invoke_tool is None:
        return {"ok": False, "skipped": True, "reason": "tool_not_bound"}
    if not readonly_continue_env_ok(task, "ui-automation"):
        return {"ok": False, "reason": "env_not_ready"}
    facts = _as_dict(getattr(task, "facts", None))
    goal = _as_dict(facts.get("task_goal"))
    filters = _as_dict(goal.get("filters"))
    case_ids = list(filters.get("case_ids") or [])
    actions = [
        str(a.get("action") or "")
        for a in (goal.get("actions") or [])
        if isinstance(a, dict)
    ]
    deliver_all = bool(
        "list" not in actions
        and goal.get("list_count") in (None, "")
        and (
            goal.get("execute_all")
            or filters.get("deliver_all")
            or str(goal.get("path") or "") == "readonly"
        )
    )
    try:
        from orchestrator_integration.query_contract import history_list_command

        cmd = history_list_command(
            goal, str(case_ids[0]) if case_ids else ""
        )
    except Exception:
        if deliver_all:
            cmd = "python ui_automation_tools.py --action get_execution_records --all"
        else:
            limit = goal.get("list_count") or 20
            cmd = (
                "python ui_automation_tools.py --action get_execution_records "
                f"--limit {int(limit)}"
            )
        if case_ids:
            cmd += f" --testcase_id {int(case_ids[0])}"
    try:
        from orchestrator_integration.query_contract import apply_goal_query_contract

        cmd = apply_goal_query_contract(cmd, facts)
    except Exception:
        pass
    try:
        raw = invoke_tool("ui-automation", cmd)
    except Exception as exc:
        logger.warning("readonly history failed: %s", exc, exc_info=True)
        return {"ok": False, "reason": "get_execution_records_failed", "error": str(exc)[:400]}
    try:
        task.refresh_from_db(fields=["facts"])
    except Exception:
        pass
    ok = not readonly_history_unfinished(task)
    return {
        "ok": bool(ok),
        "command": cmd,
        "output": (raw if isinstance(raw, str) else str(raw))[:800],
    }


def readonly_list_unfinished(task) -> bool:
    if task is None:
        return False
    facts = _as_dict(getattr(task, "facts", None))
    stage = str(getattr(task, "current_stage", "") or "")
    goal = _as_dict(facts.get("task_goal"))
    from orchestrator_integration.list_objects import (
        goal_list_object,
        is_generic_list_object,
        object_list_ready,
    )

    if is_generic_list_object(goal_list_object(goal)):
        scope = str(goal.get("readonly_scope") or "")
        wants_list = stage in {"query_case_list", "query_cases"} or scope in {
            "list",
            "modules_list",
            "list_detail",
            "three_step",
        }
        if not wants_list:
            return False
        if str(getattr(task, "status", "") or "") in {
            "cancelled",
            "cancelling",
            "awaiting_approval",
            "waiting_approval",
        }:
            return False
        if not readonly_query_forbids_execute(
            facts,
            auth_scope=_as_dict(getattr(task, "auth_scope", None)),
            stage=stage,
        ):
            return False
        return not object_list_ready(facts)
    scope = str(goal.get("readonly_scope") or "")
    wants_list = stage in {"query_case_list", "query_cases"} or scope in {
        "list",
        "modules_list",
        "list_detail",
        "three_step",
    }
    if stage == "query_modules" and scope in {"list", "modules_list", "list_detail", "three_step"}:
        wants_list = True
    if not wants_list:
        return False
    if str(getattr(task, "status", "") or "") in {
        "cancelled",
        "cancelling",
        "awaiting_approval",
        "waiting_approval",
    }:
        return False
    if not readonly_query_forbids_execute(
        facts,
        auth_scope=_as_dict(getattr(task, "auth_scope", None)),
        stage=stage,
    ):
        return False
    disc = _as_dict(facts.get("discovery_evidence"))
    ckpt = _as_dict(_as_dict(facts.get("checkpoint_evidence")).get("query_case_list"))
    list_passed = str(ckpt.get("status") or "") == "passed"
    listed = _listed_ids(disc)
    if (
        list_passed
        and disc.get("list_query_ok")
        and not disc.get("list_query_failed")
        and not disc.get("list_echo_truncated")
        and (
            listed
            or disc.get("list_empty_confirmed")
            or disc.get("list_case_count_parsed") is not None
        )
    ):
        need = goal.get("list_count")
        platform = disc.get("list_case_count_platform")
        try:
            platform_n = int(platform)
        except (TypeError, ValueError):
            platform_n = None
        if need in (None, ""):
            if platform_n is None:
                return False
            return len(listed) < platform_n
        try:
            need_n = int(need)
        except (TypeError, ValueError):
            return False
        if platform_n is not None:
            need_n = min(need_n, platform_n)
        return len(listed) < need_n
    return True


def readonly_modules_unfinished(task) -> bool:
    if task is None:
        return False
    facts = _as_dict(getattr(task, "facts", None))
    goal = _as_dict(facts.get("task_goal"))
    scope = str(goal.get("readonly_scope") or "")
    stage = str(getattr(task, "current_stage", "") or "")
    wants_modules = scope in {"modules", "modules_list", "modules_detail"} or (
        stage == "query_modules"
        and scope in {"modules", "modules_list", "modules_detail", "three_step"}
    )
    if not wants_modules:
        return False
    if not readonly_query_forbids_execute(
        facts,
        auth_scope=_as_dict(getattr(task, "auth_scope", None)),
        stage=stage,
    ):
        return False
    if str(getattr(task, "status", "") or "") in {
        "cancelled",
        "cancelling",
        "awaiting_approval",
        "waiting_approval",
    }:
        return False
    disc = _as_dict(facts.get("discovery_evidence"))
    ckpt = _as_dict(_as_dict(facts.get("checkpoint_evidence")).get("query_modules"))
    ids = list(disc.get("module_list_ids") or disc.get("module_ids") or [])
    if (
        str(ckpt.get("status") or "") == "passed"
        and not disc.get("modules_echo_truncated")
        and ids
    ):
        need = (goal.get("counts") or {}).get("modules")
        total = disc.get("module_list_total") or disc.get("module_list_count")
        try:
            total_n = int(total)
        except (TypeError, ValueError):
            total_n = None
        if need not in (None, "", "all"):
            try:
                need_n = int(need)
            except (TypeError, ValueError):
                return False
            if total_n is not None:
                need_n = min(need_n, total_n)
            return len(ids) < need_n
        if total_n is not None and len(ids) < total_n:
            return True
        return False
    return True


def format_readonly_modules_reply(task) -> str:
    facts = _as_dict(getattr(task, "facts", None))
    disc = _as_dict(facts.get("discovery_evidence"))
    goal = _as_dict(facts.get("task_goal"))
    ids = list(disc.get("module_list_ids") or disc.get("module_ids") or [])
    total = disc.get("module_list_total") or disc.get("module_list_count") or len(ids)
    try:
        total_i = int(total)
    except (TypeError, ValueError):
        total_i = len(ids)
    need = (goal.get("counts") or {}).get("modules")
    deliver_all = need in (None, "", "all")
    try:
        show_n = len(ids) if deliver_all else int(need)
    except (TypeError, ValueError):
        show_n = len(ids)
    if ids:
        shown_ids = ids[: max(1, show_n)]
        shown = "、".join(str(x) for x in shown_ids)
        extra = "…" if len(ids) > len(shown_ids) else ""
        delivered = len(shown_ids)
        missing = ""
        need_n = total_i if deliver_all else show_n
        if total_i:
            need_n = min(need_n, total_i) if not deliver_all else total_i
        if delivered < need_n:
            missing = f"还缺 {need_n - delivered} 个。"
        return (
            f"当前项目模块共 {total_i} 个，已取 {len(ids)} 个，已交付 {delivered} 个。"
            f"{missing}模块：{shown}{extra}。"
        )
    return f"当前项目模块共 {total_i} 个。"


def try_server_readonly_modules(
    task,
    *,
    invoke_tool: Optional[InvokeTool] = None,
) -> Dict[str, Any]:
    """只查模块且提前结束时，服务端继续查出模块列表。"""
    if not readonly_modules_unfinished(task):
        return {"ok": False, "skipped": True, "reason": "not_pending"}
    if invoke_tool is None:
        return {"ok": False, "skipped": True, "reason": "tool_not_bound"}
    if not readonly_continue_env_ok(task, "loca-stude"):
        return {"ok": False, "reason": "env_not_ready"}
    facts = _as_dict(getattr(task, "facts", None))
    project_id = _project_id(task, facts)
    if project_id is None:
        return {"ok": False, "skipped": True, "reason": "no_project"}
    cmd = (
        "python loca_stude_tools.py --action get_modules "
        f"--project_id {project_id}"
    )
    try:
        from orchestrator_integration.query_contract import apply_goal_query_contract

        cmd = apply_goal_query_contract(cmd, facts)
    except Exception:
        cmd = cmd.rstrip() + " --all"
    try:
        raw = invoke_tool("loca-stude", cmd)
    except Exception as exc:
        logger.warning("readonly modules failed: %s", exc, exc_info=True)
        return {"ok": False, "reason": "get_modules_failed", "error": str(exc)[:400]}
    try:
        task.refresh_from_db(fields=["facts"])
    except Exception:
        pass
    return {
        "ok": not readonly_modules_unfinished(task),
        "project_id": project_id,
        "command": cmd,
        "output": (raw if isinstance(raw, str) else str(raw))[:800],
    }


def _project_id(task, facts: Dict[str, Any]) -> Optional[int]:
    for raw in (
        getattr(task, "project_id", None),
        _as_dict(facts.get("query_context")).get("project_id"),
        _as_dict(facts.get("plan_inputs")).get("project_id"),
    ):
        if raw in (None, "", 0, "0"):
            continue
        try:
            return int(raw)
        except (TypeError, ValueError):
            continue
    return None


def _module_id(facts: Dict[str, Any]) -> Optional[int]:
    ctx = _as_dict(facts.get("query_context"))
    pinned = _as_dict(_as_dict(facts.get("plan_inputs")).get("target_module"))
    disc = _as_dict(facts.get("discovery_evidence"))
    goal = _as_dict(facts.get("task_goal")) or _as_dict(
        _as_dict(facts.get("task_plan")).get("task_goal")
    )
    for raw in (
        ctx.get("frozen_module_id"),
        ctx.get("module_id"),
        pinned.get("module_id"),
        goal.get("module_id"),
        disc.get("list_module_id"),
        _as_dict(facts.get("target_module_resolution")).get("module_id"),
    ):
        if raw in (None, ""):
            continue
        try:
            return int(raw)
        except (TypeError, ValueError):
            continue
    return None


def _module_name(facts: Dict[str, Any]) -> str:
    pinned = _as_dict(_as_dict(facts.get("plan_inputs")).get("target_module"))
    resolution = _as_dict(facts.get("target_module_resolution"))
    goal = _as_dict(facts.get("task_goal"))
    for raw in (
        pinned.get("module_name"),
        resolution.get("module_name"),
        resolution.get("requested_module_name"),
        goal.get("module_name"),
    ):
        text = str(raw or "").strip()
        if text:
            return text
    return ""


def _parse_modules(text: str) -> list:
    blob = text or ""
    try:
        payload = json.loads(blob)
    except Exception:
        match = re.search(r"\{.*\}", blob, re.S)
        if not match:
            return []
        try:
            payload = json.loads(match.group(0))
        except Exception:
            return []
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("modules", "data", "items", "list"):
        rows = payload.get(key)
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]
    return []


def _match_module_id(rows: list, name: str) -> Optional[int]:
    want = (name or "").strip()
    if not want:
        return None
    hits = []
    for row in rows:
        label = str(row.get("name") or row.get("title") or row.get("module_name") or "")
        if label.strip() != want:
            continue
        raw = row.get("id") or row.get("module_id")
        try:
            hits.append(int(raw))
        except (TypeError, ValueError):
            continue
    if len(hits) == 1:
        return hits[0]
    return None


def _list_ready(task) -> bool:
    try:
        task.refresh_from_db(fields=["facts", "budget", "status", "current_stage"])
    except Exception:
        pass
    return not readonly_list_unfinished(task)


def format_readonly_list_reply(task) -> str:
    facts = _as_dict(getattr(task, "facts", None))
    disc = _as_dict(facts.get("discovery_evidence"))
    goal = _as_dict(facts.get("task_goal"))
    from orchestrator_integration.list_objects import (
        format_object_list_reply,
        goal_list_object,
        is_generic_list_object,
    )

    if is_generic_list_object(goal_list_object(goal)):
        return format_object_list_reply(facts)
    ids = list(disc.get("list_case_ids") or [])
    count = disc.get("list_case_count_platform")
    if (
        disc.get("list_case_count_platform_unverified")
        or str(disc.get("list_case_count_source") or "") == "parsed_ids"
    ):
        count = disc.get("list_case_count_parsed")
        if count is None:
            count = len(ids)
    if count is None:
        count = disc.get("list_case_count_parsed")
    if count is None:
        count = len(ids)
    try:
        count_i = int(count)
    except (TypeError, ValueError):
        count_i = len(ids)
    list_count = goal.get("list_count")
    deliver_all = bool(
        goal.get("execute_all")
        or (goal.get("counts") or {}).get("list") == "all"
        or (goal.get("filters") or {}).get("deliver_all")
        or list_count in (None, "")
    )
    try:
        if deliver_all:
            show_n = len(ids)
        elif list_count is not None:
            show_n = int(list_count)
        else:
            show_n = 20
    except (TypeError, ValueError):
        show_n = 20
    module = _module_name(facts)
    prefix = f"模块「{module}」" if module else "当前模块"
    if ids:
        shown_ids = ids[: max(1, show_n)]
        shown = "、".join(str(x) for x in shown_ids)
        extra = "…" if len(ids) > len(shown_ids) else ""
        delivered = len(shown_ids)
        missing = ""
        if deliver_all:
            need_n = count_i or delivered
            if delivered < need_n:
                missing = f"还缺 {need_n - delivered} 条。"
        elif list_count is not None:
            try:
                need_n = int(list_count)
            except (TypeError, ValueError):
                need_n = delivered
            if count_i:
                need_n = min(need_n, count_i)
            if delivered < need_n:
                missing = f"还缺 {need_n - delivered} 条。"
        return (
            f"{prefix}用例共 {count_i} 条，已取 {len(ids)} 条，已交付 {delivered} 条。"
            f"{missing}列表：{shown}{extra}。"
        )
    return f"{prefix}用例共 {count_i} 条。"


def format_readonly_history_reply(task) -> str:
    facts = _as_dict(getattr(task, "facts", None))
    disc = _as_dict(facts.get("discovery_evidence"))
    goal = _as_dict(facts.get("task_goal"))
    ids = []
    for item in disc.get("history_record_ids") or []:
        try:
            ids.append(int(item))
        except (TypeError, ValueError):
            continue
    fetched = disc.get("history_returned_count")
    if fetched is None:
        fetched = len(ids)
    try:
        fetched_i = int(fetched)
    except (TypeError, ValueError):
        fetched_i = len(ids)
    total = disc.get("history_total")
    try:
        total_i = int(total) if total is not None else fetched_i
    except (TypeError, ValueError):
        total_i = fetched_i
    need = goal.get("list_count")
    filters = _as_dict(goal.get("filters"))
    actions = [
        str(a.get("action") or "")
        for a in (goal.get("actions") or [])
        if isinstance(a, dict)
    ]
    deliver_all = bool(
        "list" not in actions
        and need in (None, "")
        and (
            goal.get("execute_all")
            or filters.get("deliver_all")
            or str(goal.get("path") or "") == "readonly"
        )
    )
    try:
        if deliver_all:
            show_n = len(ids) or fetched_i
        elif need not in (None, ""):
            show_n = int(need)
        else:
            show_n = len(ids) or fetched_i
    except (TypeError, ValueError):
        show_n = len(ids) or fetched_i
    label = "批量执行记录" if (
        str(disc.get("history_kind") or "") == "batch"
        or re.search(r"批量.{0,8}(?:执行记录|执行历史|运行记录|运行历史)", str(goal.get("raw") or ""))
    ) else "执行记录"
    if ids:
        shown_ids = ids[: max(1, show_n)]
        shown = "、".join(str(x) for x in shown_ids)
        extra = "…" if len(ids) > len(shown_ids) else ""
        delivered = len(shown_ids)
        missing = ""
        need_n = total_i if deliver_all else (
            min(int(need), total_i) if need not in (None, "") else delivered
        )
        try:
            need_n = int(need_n)
        except (TypeError, ValueError):
            need_n = delivered
        if delivered < need_n:
            missing = f"还缺 {need_n - delivered} 条。"
        return (
            f"{label}共 {total_i} 条，已取 {fetched_i} 条，已交付 {delivered} 条。"
            f"{missing}记录：{shown}{extra}。"
        )
    if total_i == 0 and fetched_i == 0:
        return f"未查到{label}。"
    return f"{label}共 {total_i} 条，已取 {fetched_i} 条。"


def format_readonly_modules_list_reply(task) -> str:
    """模块和列表都齐时，用同一份证据生成终答。"""
    return f"{format_readonly_modules_reply(task)}{format_readonly_list_reply(task)}"


def format_readonly_query_reply(task) -> str:
    """列表和已读详情都齐时，用同一份证据生成终答。"""
    facts = _as_dict(getattr(task, "facts", None))
    disc = _as_dict(facts.get("discovery_evidence"))
    goal = _as_dict(facts.get("task_goal"))
    scope = str(goal.get("readonly_scope") or "")
    reads = []
    for row in disc.get("detail_reads") or []:
        if isinstance(row, dict) and row.get("case_id") not in (None, ""):
            reads.append(str(row.get("case_id")))
        elif row not in (None, ""):
            reads.append(str(row))
    unread = []
    try:
        from orchestrator_integration.execute_flow_guard import (
            aggregate_detail_object_results,
        )

        agg = aggregate_detail_object_results(facts)
        unread = [
            str(x)
            for x in list(agg.get("missing_ids") or [])
            + list(agg.get("incomplete_ids") or [])
            if x not in (None, "")
        ]
    except Exception:
        unread = []
    detail_text = ""
    if reads:
        detail_text = f"已核详情 {len(reads)} 条：{'、'.join(reads)}。"
        records = _as_dict(disc.get("detail_records"))
        extras = []
        for cid in reads:
            rec = _as_dict(records.get(str(cid)) or records.get(cid))
            pre = str(rec.get("precondition") or "").strip()
            step = str(rec.get("first_step") or "").strip()
            expected = str(rec.get("expected_result") or "").strip()
            if not (pre or step or expected):
                try:
                    from orchestrator_integration.execute_flow_guard import (
                        extract_detail_delivery_fields,
                    )

                    fields = extract_detail_delivery_fields(str(rec.get("content") or ""))
                    pre = str(fields.get("precondition") or "").strip()
                    step = str(fields.get("first_step") or "").strip()
                    expected = str(fields.get("expected_result") or "").strip()
                except Exception:
                    pass
            if pre or step or expected:
                extras.append(
                    f"用例 {cid}：前置条件：{pre or '无'}；"
                    f"第一步操作：{step or '无'}；预期结果：{expected or '无'}。"
                )
        if extras:
            detail_text += "".join(extras)
    if unread:
        detail_text += f"详情尚缺 {len(unread)} 条：{'、'.join(unread)}。"
    if scope == "detail":
        return detail_text or "用例详情尚未读完。"
    if scope == "modules_detail":
        modules_text = format_readonly_modules_reply(task)
        if not detail_text:
            return modules_text
        return f"{modules_text}{detail_text}"
    list_text = format_readonly_list_reply(task)
    if not detail_text:
        return list_text
    return f"{list_text}{detail_text}"


def try_server_readonly_case_list(
    task,
    *,
    invoke_tool: Optional[InvokeTool] = None,
) -> Dict[str, Any]:
    """列表检查点未齐时，服务端直调 get_modules / get_testcases。"""
    if not readonly_list_unfinished(task):
        return {"ok": False, "skipped": True, "reason": "not_pending"}
    if invoke_tool is None:
        return {"ok": False, "skipped": True, "reason": "tool_not_bound"}

    facts = _as_dict(getattr(task, "facts", None))
    goal = _as_dict(facts.get("task_goal"))
    from orchestrator_integration.list_objects import (
        build_object_list_command,
        goal_list_object,
        is_generic_list_object,
        spec_for_object,
    )

    listed_object = goal_list_object(goal)
    if is_generic_list_object(listed_object):
        spec = spec_for_object(listed_object) or {}
        skill = str(spec.get("skill") or "loca-stude")
        if not readonly_continue_env_ok(task, skill):
            return {"ok": False, "reason": "env_not_ready"}
        project_id = _project_id(task, facts)
        ctx = _as_dict(facts.get("query_context"))
        page_id = ctx.get("page_id") or goal.get("page_id")
        try:
            page_id = int(page_id) if page_id not in (None, "") else None
        except (TypeError, ValueError):
            page_id = None
        list_count = goal.get("list_count")
        ordering = str(
            (goal.get("filters") or {}).get("ordering") or goal.get("ordering") or ""
        ).strip()
        deliver_all = bool(
            goal.get("execute_all")
            or (goal.get("counts") or {}).get("list") == "all"
            or (goal.get("filters") or {}).get("deliver_all")
            or list_count in (None, "")
            or ordering
        )
        cmd = build_object_list_command(
            listed_object,
            project_id=project_id,
            module_id=_module_id(facts),
            page_id=page_id,
            list_count=int(list_count) if list_count not in (None, "") else None,
            deliver_all=deliver_all,
            ordering=ordering,
        )
        if not cmd:
            return {"ok": False, "skipped": True, "reason": "object_scope_unresolved"}
        try:
            from orchestrator_integration.query_contract import apply_goal_query_contract

            cmd = apply_goal_query_contract(cmd, facts)
        except Exception:
            pass
        try:
            raw = invoke_tool(skill, cmd)
        except Exception as exc:
            logger.warning("readonly object list failed: %s", exc, exc_info=True)
            return {"ok": False, "reason": "object_list_failed", "error": str(exc)[:400]}
        ok = _list_ready(task)
        return {
            "ok": bool(ok),
            "project_id": project_id,
            "command": cmd,
            "output": (raw if isinstance(raw, str) else str(raw))[:800],
        }

    if not readonly_continue_env_ok(task, "loca-stude"):
        return {"ok": False, "reason": "env_not_ready"}

    project_id = _project_id(task, facts)
    if project_id is None:
        return {"ok": False, "skipped": True, "reason": "no_project"}

    module_id = _module_id(facts)
    module_name = _module_name(facts)
    outputs = []
    if module_id is None:
        cmd = (
            "python loca_stude_tools.py --action get_modules "
            f"--project_id {project_id} --all"
        )
        try:
            raw = invoke_tool("loca-stude", cmd)
        except Exception as exc:
            logger.warning("readonly list get_modules failed: %s", exc, exc_info=True)
            return {"ok": False, "reason": "get_modules_failed", "error": str(exc)[:400]}
        text = raw if isinstance(raw, str) else str(raw)
        outputs.append(text[:500])
        try:
            task.refresh_from_db(fields=["facts"])
        except Exception:
            pass
        facts = _as_dict(getattr(task, "facts", None))
        module_id = _module_id(facts) or _match_module_id(_parse_modules(text), module_name)
        if module_id is None:
            return {
                "ok": False,
                "reason": "module_unresolved",
                "module_name": module_name,
            }

    goal = _as_dict(facts.get("task_goal"))
    filters = _as_dict(goal.get("filters"))
    cmd = (
        "python loca_stude_tools.py --action get_testcases "
        f"--project_id {project_id} --module_id {module_id}"
    )
    detail_count = goal.get("detail_count")
    list_count = goal.get("list_count")
    if (
        goal.get("execute_all")
        or goal.get("counts", {}).get("list") == "all"
        or (goal.get("filters") or {}).get("deliver_all")
        or list_count in (None, "")
    ):
        cmd += " --all"
    elif list_count not in (None, ""):
        cmd += f" --limit {int(list_count)}"
    elif detail_count not in (None, "") and int(detail_count) > 20:
        cmd += f" --limit {int(detail_count)}"
    level = filters.get("level") or goal.get("level")
    if level:
        cmd += f" --level {level}"
    ordering = filters.get("ordering") or goal.get("ordering")
    if ordering:
        if str(ordering).startswith("-"):
            cmd += f" --ordering={ordering}"
        else:
            cmd += f" --ordering {ordering}"
    try:
        raw = invoke_tool("loca-stude", cmd)
    except Exception as exc:
        logger.warning("readonly list get_testcases failed: %s", exc, exc_info=True)
        return {"ok": False, "reason": "get_testcases_failed", "error": str(exc)[:400]}
    outputs.append((raw if isinstance(raw, str) else str(raw))[:500])
    ok = _list_ready(task)
    if ok:
        logger.info(
            "server_readonly_case_list ok task=%s module_id=%s",
            getattr(task, "public_task_id", "") or getattr(task, "pk", ""),
            module_id,
        )
    return {
        "ok": bool(ok),
        "module_id": module_id,
        "project_id": project_id,
        "command": cmd,
        "output": "\n".join(outputs)[:800],
    }


def readonly_detail_unfinished(task) -> bool:
    if task is None:
        return False
    facts = _as_dict(getattr(task, "facts", None))
    goal = _as_dict(facts.get("task_goal"))
    scope = str(goal.get("readonly_scope") or "")
    stage = str(getattr(task, "current_stage", "") or "")
    wants_detail = stage in {"query_case_detail", "query_cases"} or scope in {
        "detail",
        "list_detail",
        "modules_detail",
        "three_step",
    }
    if not wants_detail:
        return False
    if not readonly_query_forbids_execute(
        facts,
        auth_scope=_as_dict(getattr(task, "auth_scope", None)),
        stage=stage,
    ):
        return False
    if str(getattr(task, "status", "") or "") in {
        "cancelled",
        "cancelling",
        "awaiting_approval",
        "waiting_approval",
    }:
        return False
    try:
        from orchestrator_integration.execute_flow_guard import next_detail_batch

        batch = next_detail_batch(facts)
    except Exception:
        return False
    unread = list(batch.get("unread_ids") or batch.get("next_ids") or [])
    return bool(unread)


def try_server_readonly_case_details(
    task,
    *,
    invoke_tool: Optional[InvokeTool] = None,
) -> Dict[str, Any]:
    """列表已齐、详情未齐时，按剩余对象清单补读，不重复已完成动作。"""
    if not readonly_detail_unfinished(task):
        return {"ok": False, "skipped": True, "reason": "not_pending"}
    if invoke_tool is None:
        return {"ok": False, "skipped": True, "reason": "tool_not_bound"}
    if not readonly_continue_env_ok(task, "loca-stude"):
        return {"ok": False, "reason": "env_not_ready"}
    facts = _as_dict(getattr(task, "facts", None))
    project_id = _project_id(task, facts)
    if project_id is None:
        return {"ok": False, "skipped": True, "reason": "no_project"}
    from orchestrator_integration.execute_flow_guard import next_detail_batch

    batch = next_detail_batch(facts)
    unread = list(batch.get("unread_ids") or batch.get("next_ids") or [])
    outputs = []
    commands = []
    seen = set()
    for case_id in unread[:500]:
        try:
            cid = int(case_id)
        except (TypeError, ValueError):
            continue
        if cid in seen:
            continue
        seen.add(cid)
        cmd = (
            "python loca_stude_tools.py --action get_testcase_detail "
            f"--project_id {project_id} --case_id {cid}"
        )
        commands.append(cmd)
        try:
            raw = invoke_tool("loca-stude", cmd)
        except Exception as exc:
            logger.warning("readonly detail read failed: %s", exc, exc_info=True)
            return {
                "ok": False,
                "reason": "get_testcase_detail_failed",
                "error": str(exc)[:400],
                "case_id": cid,
                "commands": commands,
            }
        outputs.append((raw if isinstance(raw, str) else str(raw))[:300])
        try:
            task.refresh_from_db(fields=["facts"])
        except Exception:
            pass
    still = readonly_detail_unfinished(task)
    return {
        "ok": not still,
        "project_id": project_id,
        "commands": commands,
        "output": "\n".join(outputs)[:800],
    }
