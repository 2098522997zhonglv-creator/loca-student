"""把已落盘目标里的排序、条数、筛选和历史查询写进实际工具命令。"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional


def _goal(facts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    blob = dict(facts or {})
    goal = blob.get("task_goal")
    if isinstance(goal, dict) and goal:
        return goal
    plan = blob.get("task_plan") if isinstance(blob.get("task_plan"), dict) else {}
    nested = plan.get("task_goal")
    return dict(nested) if isinstance(nested, dict) else {}


def _actions(goal: Dict[str, Any]) -> list:
    return [a for a in (goal.get("actions") or []) if isinstance(a, dict)]


def history_only(goal: Dict[str, Any]) -> bool:
    actions = [str(a.get("action") or "") for a in _actions(goal)]
    return (
        str(goal.get("path") or "") == "readonly"
        and "query_history" in actions
        and "execute" not in actions
    )


def batch_history(goal: Dict[str, Any]) -> bool:
    raw = str(goal.get("raw") or "")
    return bool(re.search(r"批量.{0,8}(?:执行记录|执行历史|运行记录|运行历史)", raw))


def history_list_command(goal: Dict[str, Any], case_id: str = "") -> str:
    action = "get_batch_records" if batch_history(goal) else "get_execution_records"
    history_all = bool(
        goal.get("execute_all")
        or (goal.get("filters") or {}).get("deliver_all")
        or (
            goal.get("list_count") in (None, "")
            and str(goal.get("path") or "") == "readonly"
        )
    )
    if history_all and goal.get("list_count") in (None, ""):
        cmd = f"python ui_automation_tools.py --action {action} --all"
    else:
        limit = goal.get("list_count") or 20
        cmd = f"python ui_automation_tools.py --action {action} --limit {int(limit)}"
    if case_id and action == "get_execution_records":
        cmd += f" --testcase_id {int(case_id)}"
    return cmd


def _flag_assignment(flag: str, value: str) -> str:
    # argparse 会把「--ordering -id」里的 -id 当成新选项，负号值必须写成 --ordering=-id。
    if str(value).startswith("-"):
        return f"{flag}={value}"
    return f"{flag} {value}"


def _set_flag(command: str, flag: str, value: str) -> str:
    pattern = re.compile(rf"(?i)({re.escape(flag)})(?:=|\s+)\S+")
    rendered = _flag_assignment(flag, value)
    if pattern.search(command):
        return pattern.sub(rendered, command, count=1)
    return command.rstrip() + f" {rendered}"


def _drop_flag(command: str, flag: str) -> str:
    return re.sub(rf"(?i)\s*{re.escape(flag)}(?:=|\s+)\S+|\s*{re.escape(flag)}(?=\s|$)", "", command).strip()


def apply_goal_query_contract(command: str, facts: Optional[Dict[str, Any]] = None) -> str:
    """按存储目标改写查询命令。查历史时把误发的执行命令改成记录查询。"""
    cmd = str(command or "")
    if not cmd.strip():
        return cmd
    goal = _goal(facts)
    if not goal:
        return cmd
    filters = goal.get("filters") if isinstance(goal.get("filters"), dict) else {}

    if history_only(goal) and re.search(r"(?i)execute_testcase|run_testcase", cmd):
        case_ids = list(filters.get("case_ids") or [])
        case_id = ""
        matched = re.search(r"(?i)--testcase_id\s+(\d+)|--case_id\s+(\d+)", cmd)
        if matched:
            case_id = next(g for g in matched.groups() if g)
        elif case_ids:
            case_id = str(case_ids[0])
        return history_list_command(goal, case_id)

    if re.search(r"(?i)get_execution_records|get_batch_records", cmd):
        if history_only(goal) and batch_history(goal) and re.search(
            r"(?i)get_execution_records", cmd
        ):
            cmd = history_list_command(goal)
        elif history_only(goal) and not batch_history(goal) and re.search(
            r"(?i)get_batch_records", cmd
        ):
            case_ids = list(filters.get("case_ids") or [])
            cmd = history_list_command(
                goal, str(case_ids[0]) if case_ids else ""
            )
        if re.search(r"(?i)get_execution_records", cmd):
            case_ids = list(filters.get("case_ids") or [])
            if case_ids and not re.search(r"(?i)--testcase_id\s+\d+", cmd):
                cmd = _set_flag(cmd, "--testcase_id", str(int(case_ids[0])))
        history_all = history_only(goal) and bool(
            goal.get("execute_all")
            or filters.get("deliver_all")
            or (
                goal.get("list_count") in (None, "")
                and str(goal.get("path") or "") == "readonly"
            )
        )
        limit = goal.get("list_count")
        if history_all:
            cmd = _drop_flag(cmd, "--limit")
            if not re.search(r"(?i)(?:^|\s)--all(?:\s|$)", cmd):
                cmd = cmd.rstrip() + " --all"
        elif limit not in (None, ""):
            cmd = _drop_flag(cmd, "--all")
            cmd = _set_flag(cmd, "--limit", str(int(limit)))
        return cmd

    if re.search(r"(?i)get_modules\b", cmd):
        if re.search(r"(?i)ui_automation_tools\.py", cmd) and not re.search(
            r"(?i)loca_stude_tools\.py", cmd
        ):
            return cmd
        module_need = (goal.get("counts") or {}).get("modules")
        if module_need not in (None, "", "all"):
            cmd = _drop_flag(cmd, "--all")
            cmd = _set_flag(cmd, "--limit", str(int(module_need)))
        else:
            cmd = _drop_flag(cmd, "--limit")
            if not re.search(r"(?i)(?:^|\s)--all(?:\s|$)", cmd):
                cmd = cmd.rstrip() + " --all"
        return cmd

    from orchestrator_integration.list_objects import (
        apply_object_list_contract,
        command_list_object,
        goal_list_object,
    )


    listed = command_list_object(cmd)
    if listed and goal_list_object(goal) == listed:
        return apply_object_list_contract(cmd, goal)

    if not re.search(r"(?i)get_testcases|list_testcases", cmd):
        return cmd

    ordering = str(filters.get("ordering") or goal.get("ordering") or "").strip()
    if ordering:
        cmd = _set_flag(cmd, "--ordering", ordering)
    level = str(filters.get("level") or goal.get("level") or "").strip()
    if level:
        cmd = _set_flag(cmd, "--level", level)
    list_count = goal.get("list_count")
    deliver_all = bool(
        goal.get("execute_all")
        or filters.get("deliver_all")
        or (goal.get("counts") or {}).get("list") == "all"
        or (
            list_count in (None, "")
            and str(goal.get("path") or "") == "readonly"
        )
    )
    if deliver_all:
        cmd = _drop_flag(cmd, "--limit")
        if not re.search(r"(?i)(?:^|\s)--all(?:\s|$)", cmd):
            cmd = cmd.rstrip() + " --all"
    elif list_count not in (None, ""):
        cmd = _drop_flag(cmd, "--all")
        cmd = _set_flag(cmd, "--limit", str(int(list_count)))
    return cmd
