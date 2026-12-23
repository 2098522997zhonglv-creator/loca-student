"""只读列表的目标对象：识别、命令、入账和交付口径共用这一份。"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

OBJECT_TESTCASE = "testcase"
OBJECT_MODULE = "module"
OBJECT_FILE = "file"
OBJECT_PROJECT = "project"
OBJECT_UI_PAGE = "ui_page"
OBJECT_ELEMENT = "element"
OBJECT_PAGE_STEP = "page_step"
OBJECT_PUBLIC_DATA = "public_data"
OBJECT_ENV = "env_config"
OBJECT_INTERFACE = "interface"
OBJECT_REQUIREMENT = "requirement_doc"
OBJECT_KNOWLEDGE_BASE = "knowledge_base"
OBJECT_EXECUTION = "execution_record"

_OBJECT_SPECS: Tuple[Dict[str, Any], ...] = (
    {
        "object": OBJECT_FILE,
        "label": "文件",
        "pattern": re.compile(
            r"文件列表|列出.{0,12}文件|查询文件|有哪些文件|项目文件|附件文件"
        ),
        "actions": ("list_files",),
        "skill": "loca-stude",
        "script": "loca_stude_tools.py",
        "id_keys": ("id", "file_id"),
        "row_keys": ("results", "files", "items"),
        "cli_paging": True,
        "needs_project": True,
    },
    {
        "object": OBJECT_INTERFACE,
        "label": "接口",
        "pattern": re.compile(r"接口列表|列出.{0,8}接口|查询接口|有哪些接口"),
        "actions": ("list_interfaces", "list_interface_cases"),
        "skill": "api-automation",
        "script": "api_automation_tools.py",
        "id_keys": ("id", "interface_id"),
        "row_keys": ("results", "interfaces", "items"),
        "cli_paging": True,
        "needs_project": True,
    },
    {
        "object": OBJECT_KNOWLEDGE_BASE,
        "label": "知识库",
        "pattern": re.compile(
            r"列出.{0,8}知识库|知识库列表|有哪些知识库|查询知识库列表|查询.{0,8}知识库"
        ),
        "actions": ("list_knowledge_bases",),
        "skill": "workorder-knowledge",
        "script": "workorder_knowledge_tools.py",
        "id_keys": ("id", "knowledge_base_id"),
        "row_keys": ("knowledge_bases", "results", "items"),
        "cli_paging": False,
        "needs_project": True,
    },
    {
        "object": OBJECT_REQUIREMENT,
        "label": "需求",
        "pattern": re.compile(
            r"需求列表|需求文档列表|有哪些需求|列出需求|查看需求列表|列出需求文档"
        ),
        "actions": ("list_documents",),
        "skill": "requirement-review",
        "script": "requirement_tools.py",
        "id_keys": ("id", "document_id"),
        "row_keys": ("results", "documents", "items"),
        "cli_paging": True,
        "needs_project": True,
    },
    {
        "object": OBJECT_PAGE_STEP,
        "label": "页面步骤",
        "pattern": re.compile(r"页面步骤|步骤列表"),
        "actions": ("get_page_steps",),
        "skill": "ui-automation",
        "script": "ui_automation_tools.py",
        "id_keys": ("id", "step_id"),
        "row_keys": ("results", "steps", "items"),
        "cli_paging": True,
        "needs_project": True,
    },
    {
        "object": OBJECT_ELEMENT,
        "label": "元素",
        "pattern": re.compile(r"元素列表|列出.{0,8}元素|查询元素|有哪些元素"),
        "actions": ("get_elements",),
        "skill": "ui-automation",
        "script": "ui_automation_tools.py",
        "id_keys": ("id", "element_id"),
        "row_keys": ("results", "elements", "items"),
        "cli_paging": True,
        "needs_project": False,
        "needs_page": True,
    },
    {
        "object": OBJECT_UI_PAGE,
        "label": "页面",
        "pattern": re.compile(
            r"UI\s*页面|页面列表|列出页面|查询页面|有哪些页面|列出UI页面"
        ),
        "actions": ("get_ui_pages",),
        "skill": "ui-automation",
        "script": "ui_automation_tools.py",
        "id_keys": ("id", "page_id"),
        "row_keys": ("results", "pages", "ui_pages", "items"),
        "cli_paging": True,
        "needs_project": True,
    },
    {
        "object": OBJECT_PUBLIC_DATA,
        "label": "公共数据",
        "pattern": re.compile(r"公共数据"),
        "actions": ("get_public_data",),
        "skill": "ui-automation",
        "script": "ui_automation_tools.py",
        "id_keys": ("id", "data_id"),
        "row_keys": ("results", "items"),
        "cli_paging": True,
        "needs_project": True,
    },
    {
        "object": OBJECT_ENV,
        "label": "环境配置",
        "pattern": re.compile(r"环境配置|环境列表|列出环境"),
        "actions": ("get_env_configs", "get_env", "list_environments"),
        "skill": "ui-automation",
        "script": "ui_automation_tools.py",
        "id_keys": ("id", "config_id"),
        "row_keys": ("results", "configs", "items"),
        "cli_paging": True,
        "needs_project": True,
    },
    {
        "object": OBJECT_PROJECT,
        "label": "项目",
        "pattern": re.compile(
            r"项目列表|列出项目|列出当前项目|查询项目列表|有哪些项目"
        ),
        "actions": ("get_projects",),
        "skill": "loca-stude",
        "script": "loca_stude_tools.py",
        "id_keys": ("project_id", "id"),
        "row_keys": ("projects", "results", "items"),
        "cli_paging": True,
        "needs_project": False,
    },
)

_ACTION_TO_SPEC = {
    action: spec
    for spec in _OBJECT_SPECS
    for action in spec["actions"]
}
_OBJECT_TO_SPEC = {spec["object"]: spec for spec in _OBJECT_SPECS}

_LIST_ACTION_RE = re.compile(
    r"(?i)(?:--action\s+)?("
    + "|".join(sorted(_ACTION_TO_SPEC, key=len, reverse=True))
    + r")\b"
)
_LIST_ASK_RE = re.compile(r"列出|列一下|列前|列\s*前|列表|清单|有哪些|查询|查一下|查下|查看")


def spec_for_object(name: str) -> Optional[Dict[str, Any]]:
    return _OBJECT_TO_SPEC.get(str(name or ""))


def spec_for_action(action: str) -> Optional[Dict[str, Any]]:
    return _ACTION_TO_SPEC.get(str(action or ""))


def detect_list_object(text: str) -> str:
    """从用户原话识别列表对象。用例仍是默认平台列表对象。"""
    raw = str(text or "")
    if re.search(
        r"用例列表|用例清单|列出.{0,12}用例|查询用例|查用例|有哪些用例|get_testcases",
        raw,
    ):
        return OBJECT_TESTCASE
    if not _LIST_ASK_RE.search(raw) and "列表" not in raw:
        return ""
    for spec in _OBJECT_SPECS:
        if spec["pattern"].search(raw):
            if spec["object"] == OBJECT_PROJECT and re.search(
                r"模块|用例|文件|接口|需求", raw
            ):
                continue
            if spec["object"] == OBJECT_UI_PAGE and re.search(r"页面步骤", raw):
                continue
            return spec["object"]
    if re.search(r"用例", raw):
        return OBJECT_TESTCASE
    return ""


def command_list_action(command: str) -> str:
    matched = _LIST_ACTION_RE.search(command or "")
    return matched.group(1) if matched else ""


def command_list_object(command: str) -> str:
    spec = spec_for_action(command_list_action(command))
    return str(spec["object"]) if spec else ""


def goal_mapping(goal: Any) -> Dict[str, Any]:
    if isinstance(goal, dict):
        return dict(goal)
    if goal is None:
        return {}
    to_dict = getattr(goal, "to_dict", None)
    if callable(to_dict):
        return dict(to_dict())
    return {}


def goal_list_object(goal: Optional[Any]) -> str:
    blob = goal_mapping(goal)
    for action in blob.get("actions") or []:
        if isinstance(action, dict) and action.get("action") == "list":
            obj = str(action.get("object") or "")
            if obj:
                return obj
    objects = [str(x) for x in (blob.get("objects") or []) if x]
    for name in objects:
        if name in _OBJECT_TO_SPEC or name == OBJECT_TESTCASE:
            return name
    return detect_list_object(str(blob.get("raw") or "")) or OBJECT_TESTCASE


def is_generic_list_object(name: str) -> bool:
    return str(name or "") in _OBJECT_TO_SPEC


def _row_id(row: Dict[str, Any], keys: Iterable[str]) -> Optional[str]:
    for key in keys:
        value = row.get(key)
        if value not in (None, ""):
            return str(value)
    return None


def _as_rows(value: Any) -> List[Dict[str, Any]]:
    if isinstance(value, list):
        return [row for row in value if isinstance(row, dict)]
    return []


def parse_object_list_payload(
    blob: str, *, object_name: str = "", command: str = ""
) -> Dict[str, Any]:
    spec = spec_for_object(object_name) or spec_for_action(command_list_action(command))
    if spec is None:
        return {}
    parsed = None
    text = blob or ""
    try:
        parsed = json.loads(text)
    except Exception:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                parsed = json.loads(text[start : end + 1])
            except Exception:
                parsed = None
    rows: List[Dict[str, Any]] = []
    total = None
    returned = None
    truncated = None
    payload = parsed
    if isinstance(parsed, dict) and isinstance(parsed.get("data"), (dict, list)):
        inner = parsed.get("data")
        if isinstance(inner, dict) and any(key in inner for key in spec["row_keys"]):
            payload = inner
        elif isinstance(inner, list):
            rows = [row for row in inner if isinstance(row, dict)]
    if isinstance(payload, dict):
        for key in spec["row_keys"]:
            if key in payload:
                rows = _as_rows(payload.get(key))
                if rows or payload.get(key) == []:
                    break
        for key in ("total", "count", "total_count"):
            if payload.get(key) is not None:
                try:
                    total = int(payload.get(key))
                    break
                except (TypeError, ValueError):
                    continue
        if payload.get("returned_count") is not None:
            try:
                returned = int(payload.get("returned_count"))
            except (TypeError, ValueError):
                returned = None
        if "truncated" in payload:
            truncated = bool(payload.get("truncated"))
    elif isinstance(payload, list):
        rows = [row for row in payload if isinstance(row, dict)]
    ids: List[str] = []
    seen = set()
    for row in rows:
        rid = _row_id(row, spec["id_keys"])
        if rid is None or rid in seen:
            continue
        seen.add(rid)
        ids.append(rid)
    if returned is None:
        returned = len(ids)
    if total is None:
        total = returned
    if truncated is None:
        truncated = returned < total
    return {
        "object": spec["object"],
        "label": spec["label"],
        "ids": ids[:500],
        "total": total,
        "returned": returned,
        "truncated": bool(truncated),
    }


def _goal_ordering(goal: Optional[Any]) -> str:
    blob = goal_mapping(goal)
    filters = blob.get("filters") if isinstance(blob.get("filters"), dict) else {}
    return str(filters.get("ordering") or blob.get("ordering") or "").strip()


def _sort_object_ids(ids: List[str], ordering: str) -> List[str]:
    if not ordering or not ids:
        return list(ids)
    reverse = str(ordering).startswith("-")

    def _key(value: str):
        try:
            return (0, int(value))
        except (TypeError, ValueError):
            return (1, str(value))

    return sorted((str(x) for x in ids), key=_key, reverse=reverse)


def _deliver_all(goal: Dict[str, Any]) -> bool:
    need = goal.get("list_count")
    return bool(
        goal.get("execute_all")
        or (goal.get("filters") or {}).get("deliver_all")
        or (goal.get("counts") or {}).get("list") == "all"
        or need in (None, "")
    )


def object_list_complete(
    record: Optional[Dict[str, Any]], goal: Optional[Any]
) -> bool:
    blob = dict(record or {})
    if not blob.get("ok") or not blob.get("operation_id"):
        return False
    ids = list(blob.get("ids") or [])
    returned = blob.get("returned")
    try:
        returned_n = int(returned) if returned is not None else len(ids)
    except (TypeError, ValueError):
        returned_n = len(ids)
    total = blob.get("total")
    try:
        total_n = int(total) if total is not None else None
    except (TypeError, ValueError):
        total_n = None
    goal_blob = goal_mapping(goal)
    need = goal_blob.get("list_count")
    deliver_all = _deliver_all(goal_blob)
    if blob.get("truncated") and (deliver_all or _goal_ordering(goal_blob)):
        return False
    if deliver_all:
        if total_n is None:
            return bool(ids) or returned_n == 0
        return returned_n >= total_n and not blob.get("truncated")
    try:
        need_n = int(need)
    except (TypeError, ValueError):
        return False
    if total_n is not None:
        need_n = min(need_n, total_n)
    return returned_n >= need_n


def object_list_ready(facts: Optional[Dict[str, Any]]) -> bool:
    blob = dict(facts or {})
    goal = blob.get("task_goal") if isinstance(blob.get("task_goal"), dict) else {}
    if not goal:
        plan = blob.get("task_plan") if isinstance(blob.get("task_plan"), dict) else {}
        goal = plan.get("task_goal") if isinstance(plan.get("task_goal"), dict) else {}
    obj = goal_list_object(goal)
    if not is_generic_list_object(obj):
        return False
    disc = blob.get("discovery_evidence") if isinstance(blob.get("discovery_evidence"), dict) else {}
    record = disc.get("object_list") if isinstance(disc.get("object_list"), dict) else {}
    if str(record.get("object") or "") != obj:
        return False
    return object_list_complete(record, goal)


def build_object_list_command(
    object_name: str,
    *,
    project_id: Optional[int] = None,
    module_id: Optional[int] = None,
    page_id: Optional[int] = None,
    list_count: Optional[int] = None,
    deliver_all: bool = True,
    ordering: str = "",
) -> str:
    spec = spec_for_object(object_name)
    if spec is None:
        return ""
    if spec.get("needs_project") and project_id is None:
        return ""
    if spec.get("needs_page") and page_id is None:
        return ""
    action = spec["actions"][0]
    parts = [f"python {spec['script']} --action {action}"]
    if project_id is not None and object_name != OBJECT_PROJECT:
        parts.append(f"--project_id {int(project_id)}")
    if module_id is not None and object_name in {OBJECT_UI_PAGE, OBJECT_PAGE_STEP}:
        parts.append(f"--module_id {int(module_id)}")
    if page_id is not None and object_name in {OBJECT_ELEMENT, OBJECT_PAGE_STEP}:
        parts.append(f"--page_id {int(page_id)}")
    if spec.get("cli_paging"):
        # 非用例列表接口多数不能按 ID 排序；有排序要求时先取齐再在交付侧排序。
        if deliver_all or list_count in (None, "") or str(ordering or "").strip():
            parts.append("--all")
        else:
            parts.append(f"--limit {int(list_count)}")
    return " ".join(parts)


def apply_object_list_contract(command: str, goal: Dict[str, Any]) -> str:
    cmd = str(command or "")
    action = command_list_action(cmd)
    spec = spec_for_action(action)
    if spec is None:
        return cmd
    if not spec.get("cli_paging"):
        cmd = re.sub(r"(?i)\s*--limit(?:\s+\S+)?", "", cmd).strip()
        cmd = re.sub(r"(?i)\s*--all(?:\s|$)", " ", cmd).strip()
        return cmd
    filters = goal.get("filters") if isinstance(goal.get("filters"), dict) else {}
    list_count = goal.get("list_count")
    ordering = _goal_ordering(goal)
    deliver_all = bool(
        goal.get("execute_all")
        or filters.get("deliver_all")
        or (goal.get("counts") or {}).get("list") == "all"
        or (
            list_count in (None, "")
            and str(goal.get("path") or "") == "readonly"
        )
        or ordering
    )
    if deliver_all:
        cmd = re.sub(r"(?i)\s*--limit(?:\s+\S+)?", "", cmd).strip()
        if not re.search(r"(?i)(?:^|\s)--all(?:\s|$)", cmd):
            cmd = cmd.rstrip() + " --all"
        return cmd
    if list_count not in (None, ""):
        cmd = re.sub(r"(?i)\s*--all(?:\s|$)", " ", cmd).strip()
        if re.search(r"(?i)--limit\s+\S+", cmd):
            cmd = re.sub(r"(?i)(--limit)\s+\S+", rf"\1 {int(list_count)}", cmd, count=1)
        else:
            cmd = cmd.rstrip() + f" --limit {int(list_count)}"
    return cmd


def absorb_object_list(
    facts: Optional[Dict[str, Any]],
    text: str,
    *,
    command: str = "",
    operation_id: str = "",
    tool_succeeded: Optional[bool] = None,
) -> Dict[str, Any]:
    """把非用例列表写入 object_list，不改写用例列表证据。"""
    out = dict(facts or {})
    obj = command_list_object(command)
    if not obj:
        return out
    parsed = parse_object_list_payload(text or "", object_name=obj, command=command)
    disc = dict(out.get("discovery_evidence") or {})
    prior = dict(disc.get("object_list") or {}) if isinstance(disc.get("object_list"), dict) else {}
    ids = list(parsed.get("ids") or [])
    prior_ids = list(prior.get("ids") or [])
    if (
        prior.get("object") == obj
        and prior.get("operation_id")
        and str(prior.get("operation_id")) == str(operation_id or "")
        and prior.get("ok")
        and len(prior_ids) > len(ids)
    ):
        ids = prior_ids
        parsed["ids"] = ids
        parsed["returned"] = prior.get("returned", len(ids))
        parsed["total"] = prior.get("total", parsed.get("total"))
        parsed["truncated"] = False
    elif prior.get("object") == obj and prior_ids and parsed.get("truncated") and len(ids) < len(prior_ids):
        ids = prior_ids
        parsed["ids"] = ids
        parsed["returned"] = max(int(prior.get("returned") or 0), len(ids))
        if prior.get("total") is not None:
            parsed["total"] = prior.get("total")
    goal = out.get("task_goal") if isinstance(out.get("task_goal"), dict) else {}
    ids = _sort_object_ids(ids, _goal_ordering(goal))
    parsed["ids"] = ids
    ok = bool(tool_succeeded) and bool(parsed)
    record = {
        "object": obj,
        "label": parsed.get("label") or obj,
        "ids": ids[:500],
        "total": parsed.get("total"),
        "returned": parsed.get("returned", len(ids)),
        "truncated": bool(parsed.get("truncated")),
        "operation_id": str(operation_id or prior.get("operation_id") or ""),
        "ok": ok,
        "command": (command or "")[:240],
        "ordering": _goal_ordering(goal),
    }
    if object_list_complete(record, goal):
        record["truncated"] = False
    elif _deliver_all(goal_mapping(goal)) and record.get("total") is not None:
        try:
            if int(record.get("returned") or 0) < int(record.get("total")):
                record["truncated"] = True
        except (TypeError, ValueError):
            pass
    disc["object_list"] = record
    disc["object_list_ok"] = object_list_complete(record, goal)
    out["discovery_evidence"] = disc
    return out


def format_object_list_reply(facts: Optional[Dict[str, Any]]) -> str:
    blob = dict(facts or {})
    goal = blob.get("task_goal") if isinstance(blob.get("task_goal"), dict) else {}
    disc = blob.get("discovery_evidence") if isinstance(blob.get("discovery_evidence"), dict) else {}
    record = disc.get("object_list") if isinstance(disc.get("object_list"), dict) else {}
    spec = spec_for_object(str(record.get("object") or goal_list_object(goal)))
    label = (spec or {}).get("label") or "对象"
    ids = list(record.get("ids") or [])
    fetched = record.get("returned")
    try:
        fetched_n = int(fetched) if fetched is not None else len(ids)
    except (TypeError, ValueError):
        fetched_n = len(ids)
    total = record.get("total")
    try:
        total_n = int(total) if total is not None else fetched_n
    except (TypeError, ValueError):
        total_n = fetched_n
    deliver_all = _deliver_all(goal_mapping(goal))
    need = goal.get("list_count")
    if deliver_all:
        show_n = len(ids)
    elif need not in (None, ""):
        try:
            show_n = int(need)
        except (TypeError, ValueError):
            show_n = len(ids)
    else:
        show_n = len(ids)
    if ids:
        shown_ids = ids[: max(1, show_n)]
        shown = "、".join(str(x) for x in shown_ids)
        extra = "…" if len(ids) > len(shown_ids) else ""
        delivered = len(shown_ids)
        missing = ""
        if deliver_all:
            need_n = total_n or delivered
        elif need not in (None, ""):
            try:
                need_n = min(int(need), total_n) if total_n else int(need)
            except (TypeError, ValueError):
                need_n = delivered
        else:
            need_n = delivered
        if delivered < need_n:
            missing = f"还缺 {need_n - delivered} 条。"
        return (
            f"{label}共 {total_n} 条，已取 {fetched_n} 条，已交付 {delivered} 条。"
            f"{missing}列表：{shown}{extra}。"
        )
    if total_n == 0 and fetched_n == 0:
        return f"未查到{label}。"
    return f"{label}共 {total_n} 条，已取 {fetched_n} 条。"
