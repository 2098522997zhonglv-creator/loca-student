"""统一 ToolResult 协议（FR01）。

Skill / MCP / 检索出口逐步适配；模型侧收到 JSON 文本，完整日志可另存 output_ref。
"""
from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

_EXIT_CODE_RE = re.compile(r"退出码[：:\s]*(-?\d+)|exit(?:\s*code)?[：:=\s]*(-?\d+)", re.I)
_TIMEOUT_RE = re.compile(r"timeout|timed out|超时", re.I)
_PROCESS_TIMEOUT_RE = re.compile(
    r"命令执行超时|execution_deadline|persistent process is not running|"
    r"process exited|结果未知",
    re.I,
)
_FINISHED_BROWSER_OBS_RE = re.compile(
    r"CASE[_-]?\d+[_-]?RESULT\b|\"browser_plan\"\s*:",
    re.I,
)


def _timeout_after_finished_observation(raw: str) -> bool:
    """结果行内已捕获的超时仍算观察；结果行之后另起的未捕获超时保持未知。"""
    lines = (raw or "").splitlines()
    last_obs = -1
    for idx, line in enumerate(lines):
        if _FINISHED_BROWSER_OBS_RE.search(line):
            last_obs = idx
    if last_obs < 0:
        return False
    tail = "\n".join(lines[last_obs + 1 :])
    if not tail.strip():
        return False
    return bool(
        _TIMEOUT_RE.search(tail)
        and re.search(r"TimeoutError|错误|uncaught|Timeout", tail, re.I)
    )


_FILECHOOSER_RE = re.compile(r"filechooser|waiting for event\s*[\"']filechooser", re.I)
_SET_INPUT_RE = re.compile(r"setInputFiles|input\[type\s*=\s*[\"']file[\"']\]", re.I)


@dataclass
class ToolResult:
    status: str  # succeeded | failed | unknown | needs_confirmation | skipped | cancelled
    operation_id: str
    data: Dict[str, Any] = field(default_factory=dict)
    error_code: str = ""
    retryable: bool = False
    evidence: Dict[str, Any] = field(default_factory=dict)
    duration_ms: float = 0.0
    exit_code: Optional[int] = None
    output_ref: str = ""
    execution_method: str = ""  # native_dialog | filechooser | set_input | api_upload | ""
    resource_type: str = ""  # cart_id | cart_item_id | checkout_id | order_id | order_sn | ""
    resource_id: str = ""
    source_url: str = ""
    observed_at: str = ""
    summary: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_tool_text(self) -> str:
        """给模型看的结构化文本：状态可计算，摘要可读。"""
        payload = self.to_dict()
        # 避免超大 stdout 塞进 data
        data = payload.get("data")
        if isinstance(data, dict):
            payload["data"] = dict(data)
            raw = payload["data"].get("raw_text")
            if isinstance(raw, str) and len(raw) > 1800:
                payload["data"]["raw_text"] = (
                    raw[:1200] + f"\n…[截断 {len(raw) - 1400} 字符]…\n" + raw[-200:]
                )
                if not payload.get("output_ref"):
                    payload["output_ref"] = f"inline:{self.operation_id}"
            obs = payload["data"].get("browser_observation")
            if isinstance(obs, dict):
                obs = dict(obs)
                responses = obs.get("responses")
                if isinstance(responses, list) and len(responses) > 6:
                    obs["responses_omitted"] = len(responses) - 6
                    obs["responses"] = responses[-6:]
                values = obs.get("input_values")
                if isinstance(values, list) and len(values) > 8:
                    obs["input_values"] = values[:8]
                payload["data"]["browser_observation"] = obs
        return json.dumps(payload, ensure_ascii=False, indent=2)


def format_auto_capture(observation: Dict[str, Any]) -> str:
    """把非 GET 写请求、预览接口和 Element Plus 提示收成短文本。"""
    if not isinstance(observation, dict):
        return ""
    lines: List[str] = []
    for row in list(observation.get("responses") or [])[-6:]:
        if not isinstance(row, dict):
            continue
        if not row.get("write") and row.get("action") not in {"preview", "write"}:
            continue
        lines.append(
            " ".join(
                part
                for part in (
                    str(row.get("method") or ""),
                    str(row.get("http_status") or ""),
                    str(row.get("url") or ""),
                    str(row.get("message") or row.get("body_excerpt") or ""),
                )
                if part
            )[:240]
        )
    for msg in list(observation.get("ui_messages") or [])[:4]:
        lines.append(f"toast: {str(msg)[:160]}")
    for err in list(observation.get("form_errors") or [])[:4]:
        lines.append(f"form_error: {str(err)[:160]}")
    return "\n".join(lines)


def new_operation_id() -> str:
    return uuid.uuid4().hex[:16]


def infer_execution_method(text: str) -> str:
    blob = text or ""
    if _FILECHOOSER_RE.search(blob) and "timeout" in blob.lower():
        return "filechooser_failed"
    if _FILECHOOSER_RE.search(blob):
        return "filechooser"
    if _SET_INPUT_RE.search(blob):
        return "set_input"
    if re.search(r"原生|native.*(file|dialog)|真实文件选择", blob, re.I):
        return "native_dialog"
    return ""


_ID_FIELD_RE = re.compile(
    r"(cart_id|cart_item_id|checkout_id|order_id|order_sn)\s*[:=]\s*"
    r"(?!unknown\b|null\b|none\b|n/?a\b|undefined\b)([A-Za-z0-9][A-Za-z0-9_-]{2,})",
    re.I,
)
_ID_KEYS = (
    "cart_id",
    "cart_item_id",
    "checkout_id",
    "order_id",
    "order_sn",
    "case_id",
    "testcase_id",
    "execution_id",
)
_BUSINESS_REJECT_RE = re.compile(
    r"余额不足|库存不足|权限不足|无权限|不存在|状态不允许|业务校验|"
    r"business[_ ]?error|rejected by policy|permission denied|"
    r"validation failed|invalid payload",
    re.I,
)
# 发现类查询：裸「不存在」常出现在用例名/步骤描述，不能单独当业务拒绝
_DISCOVERY_HARD_REJECT_RE = re.compile(
    r"余额不足|库存不足|权限不足|无权限|状态不允许|业务校验|"
    r"business[_ ]?error|rejected by policy|permission denied|"
    r"validation failed|invalid payload|"
    r"业务拒绝，不得记为成功|业务失败，不得记为成功",
    re.I,
)
# 探路脚本里的「不存在」不是业务拒绝；余额不足、权限不足才是。
_HARD_BUSINESS_REJECT_RE = _DISCOVERY_HARD_REJECT_RE
# 「已存在」仅在缺少明确成功字段时作为拒绝兜底（R02）
_EXISTS_REJECT_RE = re.compile(r"已存在|already exists", re.I)
_DISCOVERY_ACTION_RE = re.compile(
    r"(?i)(?:--action\s+)?(?:"
    r"get_modules|get_testcases|list_testcases|get_testcase_detail|"
    r"get_case_detail|get_testcase(?:\s|$)|get_env)"
)
_PLATFORM_WRITE_ACTION_RE = re.compile(
    r"(?i)(?:--action\s+)?(?:"
    r"add_testcase|update_testcase|edit_testcase|delete_testcase|"
    r"batch_delete_testcases|add_module|update_module|delete_module|"
    r"upload_screenshot|add_screenshots|upload_screenshots"
    r")\b"
)
_DISCOVERY_PAYLOAD_RE = re.compile(
    r"(?i)\"(?:total|count|total_count)\"\s*:\s*\d+"
    r"|\"(?:case_id|testcase_id|module_id)\"\s*:\s*\d+"
    r"|\"(?:modules|testcases|cases|list)\"\s*:\s*\["
    r"|共\s*\d+\s*(?:条用例|个模块|条|个)"
    r"|返回\s*\d+\s*(?:条|个)"
)
# loca-stude 写入成功常只有 message=保存成功 + testcase/module.id，无 success/status
_WRITE_SUCCESS_PAYLOAD_RE = re.compile(
    r"(?is)\"message\"\s*:\s*\"[^\"]*(?:保存成功|创建成功|编辑成功|更新成功|上传成功|"
    r"删除成功)[^\"]*\""
    r".{0,400}?"
    r"(?:\"(?:testcase|module|data)\"\s*:\s*\{[^}]{0,200}?\"id\"\s*:\s*\d+"
    r"|\"id\"\s*:\s*\d+)"
)
_SOURCE_URL_RE = re.compile(
    r"(?:source_url|product_url|url)\s*[:=]\s*['\"]?(https?://\S+|/[^\s'\"]+)",
    re.I,
)


def _try_parse_json_blob(text: str) -> Optional[Dict[str, Any]]:
    raw = (text or "").strip()
    if not raw:
        return None
    candidates = [raw]
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        candidates.append(raw[start : end + 1])
    for cand in candidates:
        try:
            data = json.loads(cand)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return None


def json_documents(text: str) -> List[Dict[str, Any]]:
    """Decode successive JSON values in labelled stdout, without greedy braces."""
    decoder = json.JSONDecoder()
    raw, offset, documents = text or "", 0, []
    while offset < len(raw):
        match = re.search(r"[\[{]", raw[offset:])
        if not match:
            break
        start = offset + match.start()
        try:
            value, consumed = decoder.raw_decode(raw[start:])
        except ValueError:
            offset = start + 1
            continue
        if isinstance(value, dict):
            documents.append(value)
        elif isinstance(value, list):
            documents.extend(x for x in value[:40] if isinstance(x, dict))
        offset = start + consumed
        documents = documents[-80:]
    return documents


def canonical_tool_result(value: Any) -> Optional[Dict[str, Any]]:
    """Preserve an existing envelope, including legacy trailing runtime notices."""
    notices = ""
    if isinstance(value, str):
        raw = value.lstrip()
        if not raw.startswith("{"):
            return None
        try:
            value, end = json.JSONDecoder().raw_decode(raw)
        except ValueError:
            return None
        notices = raw[end:].strip()
        if notices and not notices.startswith(("[核对/重试]", "[stage_advanced]", "[execution_ref]", "[cross_tool_id]")):
            return None
    if not isinstance(value, dict) or not isinstance(value.get("data"), dict):
        return None
    if not value.get("operation_id") or value.get("status") not in {
        "succeeded", "failed", "unknown", "needs_confirmation", "skipped", "cancelled"
    }:
        return None
    result = dict(value)
    result["data"] = dict(value["data"])
    if notices:
        result["data"]["runtime_notices"] = list(result["data"].get("runtime_notices") or []) + [notices]
    return result


_PLACEHOLDER_ID_VALUES = frozenset(
    {
        "unknown",
        "null",
        "none",
        "n/a",
        "undefined",
        "observed_cart_action",
        "observed_cart",
        "placeholder",
        "static_preview",
        "preview",
        "tbd",
        "todo",
        "sample",
        "demo",
        "example",
    }
)


def _walk_collect_ids(obj: Any, found: Dict[str, str], depth: int = 0) -> None:
    if depth > 6 or obj is None:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = str(k).lower()
            if key in _ID_KEYS and v not in (None, ""):
                val = str(v).strip()
                if val.lower() not in _PLACEHOLDER_ID_VALUES:
                    found[key] = val
            elif key == "data" and isinstance(v, dict):
                _walk_collect_ids(v, found, depth + 1)
            else:
                _walk_collect_ids(v, found, depth + 1)
    elif isinstance(obj, list):
        for item in obj[:50]:
            _walk_collect_ids(item, found, depth + 1)


def _browser_response_counts(row: Any) -> bool:
    """2xx 且业务码 0/200 的旁路请求不是整段脚本的业务拒绝。"""
    if not isinstance(row, dict) or row.get("success") is None:
        return False
    if row.get("success") is not False:
        return True
    code = str(row.get("error_code") or "").strip().lower()
    try:
        http_ok = 200 <= int(row.get("http_status")) < 300
    except (TypeError, ValueError):
        http_ok = False
    if http_ok and code in {"0", "200", "ok", "success"}:
        return False
    return True


def _structured_business_status(payload: Dict[str, Any]) -> Optional[str]:
    """尊重明确业务字段；返回 failed/succeeded/cancelled/skipped/unknown 或 None。"""
    if not isinstance(payload, dict):
        return None
    # ToolResult 嵌套
    nested = payload.get("data") if isinstance(payload.get("data"), dict) else None
    for node in (payload, nested):
        if not isinstance(node, dict):
            continue
        if "success" in node:
            return "succeeded" if bool(node.get("success")) else "failed"
        # 纯观察对象（如 CASE_612_DLG {"ok":false,heads:[]}）不得抬升为整脚本业务失败；
        # 仅当伴随 status/error/message 等业务字段时才认 ok。
        if "ok" in node and isinstance(node.get("ok"), bool):
            biz_keys = {
                "success",
                "status",
                "execution_status",
                "error",
                "error_code",
                "error_message",
                "message",
                "code",
                "reason",
                "root_cause",
            }
            node_keys = set(node.keys())
            nested_keys = set(nested.keys()) if isinstance(nested, dict) else set()
            if biz_keys & (node_keys | nested_keys):
                return "succeeded" if node.get("ok") else "failed"
        status = str(node.get("status") or "").strip().lower()
        exec_status = str(node.get("execution_status") or "").strip().lower()
        err_code = str(
            node.get("error_code") or node.get("reason") or node.get("root_cause") or ""
        ).strip().lower()
        if status in {
            "failed",
            "error",
            "rejected",
            "business_rejected",
        }:
            return "failed"
        # 内层 blocked / action_denied 不得被外层当成 succeeded
        if (
            status in {"blocked"}
            or exec_status in {"blocked"}
            or err_code
            in {
                "action_denied",
                "action_not_allowed",
                "waiting_skill_authorization",
                "browser_oneshot_login_blocked",
            }
        ):
            return "blocked"
        if status in {"succeeded", "success", "ok", "completed"}:
            return "succeeded"
        if status in {"cancelled", "canceled"}:
            return "cancelled"
        if status in {"skipped"}:
            return "skipped"
        if status in {"unknown"}:
            return "unknown"
        if status == "needs_confirmation":
            return "needs_confirmation"
        code = node.get("code")
        if code is not None and str(code).isdigit() and int(code) >= 400:
            return "failed"
        err = node.get("error")
        if err not in (None, "", False, {}):
            # 有明确 error 且无 success:true → 失败
            if node.get("success") is not True and node.get("ok") is not True:
                return "failed"
        # loca-stude：{"message":"保存成功","testcase":{"id":659,"name":"…无权限…"}}
        # 用例名可含「无权限」等词，必须先认结构化成功，避免文本启发式误杀
        msg = str(node.get("message") or "").strip()
        if msg and ("成功" in msg) and not re.search(
            r"失败|拒绝|错误|不足|不允许", msg
        ):
            for key in ("testcase", "module", "data", "screenshot"):
                ent = node.get(key)
                if isinstance(ent, dict) and ent.get("id") not in (None, ""):
                    return "succeeded"
            if node.get("id") not in (None, ""):
                return "succeeded"
    return None


def extract_typed_identifiers(text: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """从工具输出提取类型化业务标识（忽略 unknown/null/占位观察值）；优先 JSON。"""
    found: Dict[str, str] = {}
    if payload is not None:
        _walk_collect_ids(payload, found)
    for m in _ID_FIELD_RE.finditer(text or ""):
        val = str(m.group(2) or "").strip()
        if val.lower() in _PLACEHOLDER_ID_VALUES:
            continue
        found.setdefault(m.group(1).lower(), val)
    return {
        k: v
        for k, v in found.items()
        if str(v).strip().lower() not in _PLACEHOLDER_ID_VALUES
    }


def extract_source_url(text: str, payload: Optional[Dict[str, Any]] = None) -> str:
    if isinstance(payload, dict):
        for key in ("source_url", "product_url", "url"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            data = payload.get("data")
            if isinstance(data, dict):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    m = _SOURCE_URL_RE.search(text or "")
    return m.group(1).rstrip(".,)") if m else ""


_ACTION_RE = re.compile(r"(?i)--action\s+(\S+)")
_PARAM_RE = re.compile(
    r"(?i)--(project_id|module_id|case_id|testcase_id|env_id)\s+(\S+)"
)


def command_action_param_summary(command: str = "") -> Dict[str, str]:
    """脱敏后的动作与关键参数摘要，供拒绝诊断与台账。"""
    cmd = command or ""
    action_m = _ACTION_RE.search(cmd)
    action = (action_m.group(1) if action_m else "").strip()
    params = {k: v for k, v in _PARAM_RE.findall(cmd)}
    param_bit = ",".join(f"{k}={v}" for k, v in sorted(params.items()))
    return {
        "action": action,
        "params": param_bit,
        "command_preview": " ".join(cmd.split())[:160],
    }


def is_discovery_command(command: str = "", skill_name: str = "") -> bool:
    blob = f"{command or ''}\n{skill_name or ''}"
    return bool(_DISCOVERY_ACTION_RE.search(blob))


def is_platform_write_command(command: str = "", skill_name: str = "") -> bool:
    blob = f"{command or ''}\n{skill_name or ''}"
    return bool(_PLATFORM_WRITE_ACTION_RE.search(blob))


def looks_like_discovery_success_payload(text: str = "", command: str = "") -> bool:
    """列表/详情有效载荷：不得被「不存在」等启发式误杀。"""
    raw = text or ""
    if not raw.strip():
        return False
    if not is_discovery_command(command) and not _DISCOVERY_PAYLOAD_RE.search(raw):
        return False
    return bool(_DISCOVERY_PAYLOAD_RE.search(raw))


def looks_like_platform_write_success_payload(
    text: str = "", command: str = ""
) -> bool:
    """平台写入成功载荷：不得被用例名/步骤里的「无权限」等启发式误杀。"""
    raw = text or ""
    if not raw.strip():
        return False
    if not is_platform_write_command(command) and not _WRITE_SUCCESS_PAYLOAD_RE.search(
        raw
    ):
        return False
    return bool(_WRITE_SUCCESS_PAYLOAD_RE.search(raw))


def format_business_reject_summary(
    *,
    command: str = "",
    err_msg: str = "",
    operation_id: str = "",
    retryable: bool = False,
    raw_excerpt: str = "",
) -> str:
    """业务拒绝可读摘要：含 action/参数/原始错误/op_id/retryable。"""
    meta = command_action_param_summary(command)
    bits = ["业务拒绝，不得记为成功"]
    if meta.get("action"):
        bits.append(f"action={meta['action']}")
    if meta.get("params"):
        bits.append(f"params={meta['params']}")
    err = (err_msg or "").strip()
    if not err and raw_excerpt:
        err = " ".join(raw_excerpt.split())[:160]
    if err and err not in {"业务拒绝，不得记为成功", "业务失败，不得记为成功"}:
        bits.append(f"error={err[:160]}")
    if operation_id:
        bits.append(f"operation_id={operation_id}")
    bits.append(f"retryable={'yes' if retryable else 'no'}")
    return "；".join(bits)[:500]


def classify_skill_output(
    *,
    text: str,
    exit_code: Optional[int] = None,
    duration_ms: float = 0.0,
    skill_name: str = "",
    command: str = "",
) -> ToolResult:
    """从 skill 文本出口推断 ToolResult（适配器）。"""
    raw = (text or "").strip()
    op_id = new_operation_id()
    observed = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    _cmd_meta = command_action_param_summary(command)
    if re.search(
        r"(?is)(?:param_validation_failed|工具参数校验失败|"
        r"validation error for|Input should be a valid|"
        r"Error invoking tool)",
        raw,
    ):
        return ToolResult(
            status="failed",
            operation_id=op_id,
            data={"raw_text": raw, "execution_status": "failed"},
            error_code="param_validation_failed",
            retryable=True,
            evidence={"skill_name": skill_name, "command": command},
            duration_ms=duration_ms,
            exit_code=exit_code,
            summary=("工具参数校验失败：" + raw)[:300],
            observed_at=observed,
        )
    reference_text = skill_name in {"read_skill_content", "knowledge_search"} and not raw.startswith(("{", "错误:", "错误：", "Error", "Traceback", "TimeoutError"))
    if reference_text and exit_code in (None, 0):
        # Retrieved procedures contain conditions such as “ID 不存在”, failure
        # examples and historical IDs. They are reference data, never evidence
        # that this search executed or rejected a business operation.
        return ToolResult(status="succeeded", operation_id=op_id,
            data={"raw_text": raw, "execution_status": "succeeded", "reference_content": True},
            evidence={"skill_name": skill_name}, exit_code=exit_code, duration_ms=duration_ms,
            summary=raw[:280] + ("…" if len(raw) > 280 else ""), observed_at=observed)
    documents = [] if reference_text else json_documents(raw)
    parsed = None if reference_text else (_try_parse_json_blob(raw) or (documents[-1] if documents else None))

    # needs_confirmation JSON：模型侧只留 pending 摘要，完整 pending 放 evidence 供确认门解析
    if parsed and (
        parsed.get("status") == "needs_confirmation"
        or "needs_confirmation" in raw
    ):
        if parsed.get("status") == "needs_confirmation":
            pending = parsed.get("pending") if isinstance(parsed.get("pending"), dict) else {}
            commands = pending.get("commands") if isinstance(pending.get("commands"), list) else []
            pending_ref = str(parsed.get("pending_ref") or pending.get("pending_ref") or "")
            if pending_ref and not commands:
                try:
                    from orchestrator_integration.write_confirmation import (
                        take_stashed_pending,
                    )

                    stashed = take_stashed_pending(pending_ref)
                    if isinstance(stashed, dict):
                        pending = stashed
                        commands = (
                            pending.get("commands")
                            if isinstance(pending.get("commands"), list)
                            else []
                        )
                except Exception:
                    pass
            pending_count = int(
                parsed.get("pending_count")
                or (len(commands) if commands else (1 if pending.get("command") else 0))
            )
            preview_cmds = list(parsed.get("pending_preview") or [])
            if not preview_cmds:
                for item in commands[:3]:
                    if not isinstance(item, dict):
                        continue
                    cmd = str(item.get("command") or "")
                    preview_cmds.append(
                        {
                            "skill_name": item.get("skill_name"),
                            "command": (cmd[:160] + "…") if len(cmd) > 160 else cmd,
                        }
                    )
            slim_data = {
                "status": "needs_confirmation",
                "mode": parsed.get("mode") or "confirm",
                "message": parsed.get("message") or "需要写入确认",
                "pending_ref": pending_ref,
                "pending_count": pending_count,
                "pending_preview": preview_cmds,
                "executed_readonly_count": len(parsed.get("executed_readonly") or [])
                if isinstance(parsed.get("executed_readonly"), list)
                else 0,
            }
            return ToolResult(
                status="needs_confirmation",
                operation_id=op_id,
                data=slim_data,
                error_code="needs_confirmation",
                retryable=False,
                evidence={
                    "pending": pending,
                    "pending_ref": pending_ref,
                    "pending_count": pending_count,
                },
                duration_ms=duration_ms,
                summary=str(parsed.get("message") or "需要写入确认")[:500],
                observed_at=observed,
            )

    code = exit_code
    if code is None:
        m = _EXIT_CODE_RE.search(raw)
        if m:
            try:
                code = int(m.group(1) or m.group(2))
            except (TypeError, ValueError):
                code = None

    method = infer_execution_method(raw)
    ids = extract_typed_identifiers(raw, parsed)
    source_url = extract_source_url(raw, parsed)
    primary_type = next((k for k in _ID_KEYS if k in ids), next(iter(ids), ""))
    primary_id = ids.get(primary_type, "") if primary_type else ""
    evidence: Dict[str, Any] = {
        "skill_name": skill_name or "",
        "command_preview": (command or "")[:240],
    }
    if method:
        evidence["execution_method"] = method
    if ids:
        evidence["identifiers"] = ids
    if source_url:
        evidence["source_url"] = source_url

    structured_data: Dict[str, Any] = {"raw_text": raw}
    if parsed:
        structured_data.update(parsed)
        # 展平 data.* 便于 ${created.case_id} 引用（R24）
        nested = parsed.get("data")
        if isinstance(nested, dict):
            for k, v in nested.items():
                structured_data.setdefault(k, v)
    if ids:
        structured_data["identifiers"] = ids
    business_documents = [d for d in documents if _structured_business_status(d) is not None]
    if business_documents:
        structured_data["business_observations"] = business_documents
    browser_observations = [d["browser_observation"] for d in documents if isinstance(d.get("browser_observation"), dict)]
    if browser_observations:
        structured_data["browser_observation"] = browser_observations[-1]
        structured_data["auto_capture"] = format_auto_capture(browser_observations[-1])
        business_documents.extend(
            r
            for r in browser_observations[-1].get("responses", [])
            if _browser_response_counts(r)
        )
    structured_data["execution_status"] = "failed" if code not in (None, 0) else "succeeded"
    execution = next((d["runtime_execution"] for d in reversed(documents) if isinstance(d.get("runtime_execution"), dict)), None)
    if execution:
        structured_data["runtime_execution"] = execution
        structured_data["execution_status"] = execution.get("status")
        if execution.get("status") == "failed":
            return ToolResult(status="failed", operation_id=op_id, data=structured_data,
                error_code="browser_script_error", retryable=False, evidence=evidence,
                duration_ms=duration_ms, exit_code=code, observed_at=observed,
                summary=str(execution.get("error") or "浏览器脚本执行失败")[:500])
    for document in reversed(documents):
        if isinstance(document.get("browser_plan"), dict):
            structured_data["browser_plan"] = document["browser_plan"]
            break
    browser_plan = structured_data.get("browser_plan")
    if (
        isinstance(browser_plan, dict)
        and str(browser_plan.get("status") or "").strip().lower() == "needs_relocate"
    ):
        return ToolResult(
            status="unknown",
            operation_id=op_id,
            data=structured_data,
            error_code="needs_relocate",
            retryable=True,
            evidence=evidence,
            duration_ms=duration_ms,
            exit_code=code,
            execution_method=method,
            summary=str(
                browser_plan.get("message") or "目标页面未确认，需要重新定位"
            )[:500],
            observed_at=observed,
        )

    def _with_meta(tr: ToolResult) -> ToolResult:
        if primary_type:
            tr.resource_type = primary_type
            tr.resource_id = primary_id
        if source_url:
            tr.source_url = source_url
        if method:
            tr.execution_method = method
        return tr

    if code is not None and code != 0:
        # 优先带上结构化 message（如「没有可用的执行器」），供通道切换/护栏识别
        detail = ""
        if isinstance(parsed, dict):
            detail = str(
                parsed.get("message")
                or parsed.get("error")
                or parsed.get("detail")
                or ""
            ).strip()
        if not detail and isinstance(execution, dict):
            detail = str(execution.get("error") or "").strip()
        base_sum = f"命令失败 exit_code={code}"
        summary = f"{base_sum}: {detail}" if detail else base_sum
        return _with_meta(
            ToolResult(
                status="failed",
                operation_id=op_id,
                data=structured_data,
                error_code="nonzero_exit",
                retryable=False,
                evidence=evidence,
                duration_ms=duration_ms,
                exit_code=code,
                execution_method=method,
                summary=summary[:500],
                observed_at=observed,
            )
        )

    # R01：先尊重结构化业务字段，再走文本启发式
    statuses = [_structured_business_status(d) for d in business_documents]
    if "blocked" in statuses:
        structured_status = "blocked"
    elif "failed" in statuses:
        structured_status = "failed"
    else:
        structured_status = _structured_business_status(parsed) if parsed else None
    if structured_status:
        structured_data["business_status"] = structured_status
        structured_data["execution_status"] = structured_status
    if structured_status == "blocked":
        err_code = ""
        err_msg = ""
        if isinstance(parsed, dict):
            nested = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
            err_code = str(
                parsed.get("error_code")
                or parsed.get("reason")
                or nested.get("error_code")
                or ""
            )
            err_msg = str(
                parsed.get("summary")
                or parsed.get("message")
                or nested.get("message")
                or err_code
                or "动作未授权/已阻塞"
            )
        return _with_meta(
            ToolResult(
                status="blocked",
                operation_id=op_id,
                data=structured_data,
                error_code=err_code or "action_denied",
                retryable=False,
                evidence=evidence,
                duration_ms=duration_ms,
                exit_code=code,
                execution_method=method,
                summary=err_msg[:500],
                observed_at=observed,
            )
        )
    if structured_status == "failed":
        parsed = next((d for d in reversed(business_documents) if _structured_business_status(d) == "failed"), parsed)
    if structured_status == "failed":
        err_msg = ""
        if parsed:
            nested = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
            err_msg = str(
                parsed.get("message")
                or parsed.get("error")
                or nested.get("message")
                or nested.get("error")
                or parsed.get("error_code")
                or nested.get("error_code")
                or ""
            )
            if parsed.get("url") and parsed.get("http_status") is not None:
                err_msg = (
                    f"{parsed.get('method') or ''} {parsed.get('url')} "
                    f"http={parsed.get('http_status')} {err_msg}"
                ).strip()
        structured_data["reject_diagnostics"] = {
            **_cmd_meta,
            "error_message": (err_msg or "")[:240],
            "operation_id": op_id,
            "retryable": False,
            "error_code": "business_rejected",
        }
        return _with_meta(
            ToolResult(
                status="failed",
                operation_id=op_id,
                data=structured_data,
                error_code="business_rejected",
                retryable=False,
                evidence={
                    **(evidence or {}),
                    "action": _cmd_meta.get("action") or "",
                    "params": _cmd_meta.get("params") or "",
                },
                duration_ms=duration_ms,
                exit_code=code,
                execution_method=method,
                summary=format_business_reject_summary(
                    command=command,
                    err_msg=err_msg,
                    operation_id=op_id,
                    retryable=False,
                    raw_excerpt=raw[:200],
                ),
                observed_at=observed,
            )
        )
    if structured_status in {"cancelled", "skipped", "unknown", "needs_confirmation"}:
        return _with_meta(
            ToolResult(
                status=structured_status,
                operation_id=op_id,
                data=structured_data,
                evidence=evidence,
                duration_ms=duration_ms,
                exit_code=code,
                execution_method=method,
                summary=structured_status,
                observed_at=observed,
            )
        )

    # Skill 说明/知识库原文中的 timeout 示例不能作为本次调用超时的证据。
    # 脚本已打印 CASE_*_RESULT 或 browser_plan 时，捕获到的 locator Timeout
    # 只是观察结果，不能把整次调用抬成 timeout_unknown。
    timeout_hit = bool(
        not reference_text
        and _TIMEOUT_RE.search(raw)
        and ("错误" in raw or "Timeout" in raw or "timeout" in raw.lower())
    )
    process_timeout = bool(_PROCESS_TIMEOUT_RE.search(raw))
    finished_observation = bool(_FINISHED_BROWSER_OBS_RE.search(raw))
    timeout_after_observation = _timeout_after_finished_observation(raw)
    if timeout_hit and (
        process_timeout or not finished_observation or timeout_after_observation
    ):
        return _with_meta(
            ToolResult(
                status="unknown",
                operation_id=op_id,
                data=structured_data,
                error_code="timeout_unknown",
                retryable=True,
                evidence=evidence,
                duration_ms=duration_ms,
                exit_code=code,
                execution_method=method,
                summary="超时，执行结果未知，禁止推断未执行",
                observed_at=observed,
            )
        )

    if raw.startswith("错误:") or raw.startswith("错误："):
        return _with_meta(
            ToolResult(
                status="failed",
                operation_id=op_id,
                data=structured_data,
                error_code="execute_error",
                retryable=False,
                evidence=evidence,
                duration_ms=duration_ms,
                exit_code=code,
                execution_method=method,
                summary=raw[:300],
                observed_at=observed,
            )
        )

    # 发现类有效载荷优先于文本启发式：避免用例名含「不存在」被误判
    if (
        structured_status != "failed"
        and looks_like_discovery_success_payload(raw, command)
    ):
        structured_data["discovery_payload"] = True
        return _with_meta(
            ToolResult(
                status="succeeded",
                operation_id=op_id,
                data=structured_data,
                evidence=evidence,
                duration_ms=duration_ms,
                exit_code=0 if code is None else code,
                execution_method=method,
                summary=(raw[:280] + ("…" if len(raw) > 280 else "")),
                observed_at=observed,
            )
        )

    # 平台写入成功优先于文本启发式：避免用例名/步骤含「无权限」「不执行」被误判
    if (
        structured_status != "failed"
        and looks_like_platform_write_success_payload(raw, command)
    ):
        structured_data["platform_write_payload"] = True
        return _with_meta(
            ToolResult(
                status="succeeded",
                operation_id=op_id,
                data=structured_data,
                evidence=evidence,
                duration_ms=duration_ms,
                exit_code=0 if code is None else code,
                execution_method=method,
                summary=(raw[:280] + ("…" if len(raw) > 280 else "")),
                observed_at=observed,
            )
        )

    # R02：明确 success 时不把「已存在」当失败；文本拒绝仅作兜底
    if structured_status != "succeeded":
        reject_hit = False
        browser_probe = "playwright" in (skill_name or "").lower()
        has_assertion_payload = '"assertions"' in raw or "'assertions'" in raw
        if is_discovery_command(command):
            reject_hit = bool(_DISCOVERY_HARD_REJECT_RE.search(raw))
        elif is_platform_write_command(command):
            # 只扫 message/error，禁止扫 testcase.name（常见「无权限」「不执行」）
            errish_parts: List[str] = []
            if isinstance(parsed, dict):
                for key in (
                    "message",
                    "error",
                    "error_message",
                    "detail",
                    "reason",
                    "root_cause",
                ):
                    val = parsed.get(key)
                    if val not in (None, "", False, {}):
                        errish_parts.append(str(val))
            errish = " ".join(errish_parts) if errish_parts else ""
            if errish and re.search(r"成功", errish) and not re.search(
                r"失败|拒绝|错误", errish
            ):
                reject_hit = False
            else:
                reject_hit = bool(
                    errish and _DISCOVERY_HARD_REJECT_RE.search(errish)
                )
        else:
            reject_hit = bool(
                _BUSINESS_REJECT_RE.search(raw) or _EXISTS_REJECT_RE.search(raw)
            )
        probe_wrote = bool(
            re.search(r"fill\s*\(|type\s*\(|submit|setInputFiles", command or "", re.I)
        )
        hard_reject = bool(_HARD_BUSINESS_REJECT_RE.search(raw))
        if browser_probe and not has_assertion_payload and not hard_reject and not probe_wrote:
            reject_hit = False
        # 固化流水线终态（CASE_*_DONE/BLOCKED）：断言 FAIL / 前置 unmet 是用例结果，
        # 不得因观察 JSON 或「存在/不存在」文案把整脚本抬成 business_rejected。
        if (
            browser_probe
            and not hard_reject
            and re.search(r"(?i)CASE[_-]?\d+[_-](?:DONE|BLOCKED)\b", raw)
        ):
            reject_hit = False
        if reject_hit:
            structured_data["reject_diagnostics"] = {
                **_cmd_meta,
                "error_message": "文本启发式业务拒绝",
                "operation_id": op_id,
                "retryable": False,
                "error_code": "business_rejected",
                "error_class": "business_rejected",
            }
            return _with_meta(
                ToolResult(
                    status="failed",
                    operation_id=op_id,
                    data=structured_data,
                    error_code="business_rejected",
                    retryable=False,
                    evidence={
                        **(evidence or {}),
                        "action": _cmd_meta.get("action") or "",
                        "params": _cmd_meta.get("params") or "",
                    },
                    duration_ms=duration_ms,
                    exit_code=code,
                    execution_method=method,
                    summary=format_business_reject_summary(
                        command=command,
                        err_msg="文本启发式业务拒绝",
                        operation_id=op_id,
                        retryable=False,
                        raw_excerpt=raw[:200],
                    ),
                    observed_at=observed,
                )
            )

    return _with_meta(
        ToolResult(
            status="succeeded",
            operation_id=op_id,
            data=structured_data,
            evidence=evidence,
            duration_ms=duration_ms,
            exit_code=0 if code is None else code,
            execution_method=method,
            summary=(raw[:280] + ("…" if len(raw) > 280 else "")),
            observed_at=observed,
        )
    )


def adapt_mcp_tool_result(
    content: Any,
    *,
    tool_name: str = "",
    duration_ms: float = 0.0,
) -> ToolResult:
    """将 MCP / 检索工具原始出口适配为统一 ToolResult（FR01.1）。

    覆盖：
    - MCP content 列表（[{type:text,text:...}]）
    - 已是 ToolResult dict
    - JSON / 纯文本业务结果
    """
    raw: Any = content
    if isinstance(raw, list):
        texts: List[str] = []
        for item in raw:
            if isinstance(item, dict) and item.get("type") == "text":
                texts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                texts.append(item)
            else:
                try:
                    texts.append(json.dumps(item, ensure_ascii=False))
                except (TypeError, ValueError):
                    texts.append(str(item))
        raw = "\n".join(texts) if texts else json.dumps(raw, ensure_ascii=False)

    canonical = canonical_tool_result(raw)
    if canonical is not None:
        raw = canonical

    if isinstance(raw, dict) and raw.get("status") in {
        "succeeded",
        "failed",
        "unknown",
        "needs_confirmation",
        "skipped",
        "cancelled",
    }:
        # 已是 ToolResult 形态
        return ToolResult(
            status=str(raw.get("status")),
            operation_id=str(raw.get("operation_id") or new_operation_id()),
            data=dict(raw.get("data") or {}),
            error_code=str(raw.get("error_code") or ""),
            retryable=bool(raw.get("retryable", False)),
            evidence=dict(raw.get("evidence") or {}),
            duration_ms=float(raw.get("duration_ms") or duration_ms or 0.0),
            exit_code=raw.get("exit_code"),
            output_ref=str(raw.get("output_ref") or ""),
            execution_method=str(raw.get("execution_method") or ""),
            resource_type=str(raw.get("resource_type") or ""),
            resource_id=str(raw.get("resource_id") or ""),
            source_url=str(raw.get("source_url") or ""),
            observed_at=str(raw.get("observed_at") or ""),
            summary=str(raw.get("summary") or "")[:500],
        )

    if isinstance(raw, (dict, list, int, float, bool)):
        text = json.dumps(raw, ensure_ascii=False)
    else:
        text = str(raw or "")

    result = classify_skill_output(
        text=text,
        duration_ms=duration_ms,
        skill_name=tool_name or "mcp",
        command=f"mcp:{tool_name}",
    )
    result.evidence = dict(result.evidence or {})
    result.evidence["adapter"] = "mcp"
    result.evidence["tool_name"] = tool_name or ""
    return result


_PRIMARY_QUERY_RANK = {
    "loca-stude": 0,
    "loca_stude": 0,
    "api-automation": 1,
    "ui-automation": 2,
}
_QUERY_ACTIONS = {
    "get_testcases",
    "list_testcases",
    "get_modules",
    "get_testcase",
    "get_testcase_detail",
}


def annotate_parallel_queries(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """同一查询动作只认一个主来源。备用接口失败单独记下参数和错误。"""
    import re

    groups: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        cmd = str(row.get("command") or "")
        found = re.search(r"(?i)--action\s+(\S+)", cmd)
        action = found.group(1) if found else ""
        if action not in _QUERY_ACTIONS:
            continue
        groups.setdefault(action, []).append(row)

    def _rank(skill: Any) -> int:
        return _PRIMARY_QUERY_RANK.get(str(skill or "").strip(), 9)

    def _describe(row: Dict[str, Any], action: str, role: str) -> Dict[str, Any]:
        text = str(row.get("result") or row.get("error") or "")
        http = re.search(r"\b([45]\d\d)\b", text)
        meta = command_action_param_summary(str(row.get("command") or ""))
        return {
            "role": role,
            "skill": row.get("skill_name") or "",
            "action": action,
            "status": str(row.get("status") or ""),
            "params": meta.get("params") or "",
            "http_status": int(http.group(1)) if http else None,
            "error": " ".join(text.split())[:300],
        }

    primary = None
    backups: List[Dict[str, Any]] = []
    for action, items in groups.items():
        ranked = sorted(items, key=lambda item: _rank(item.get("skill_name")))
        if not ranked:
            continue
        chosen = ranked[0]
        primary = _describe(chosen, action, "primary")
        for other in ranked[1:]:
            status = str(other.get("status") or "").lower()
            if status in {"failed", "error", "unknown", "blocked"} or other.get("error"):
                backups.append(_describe(other, action, "backup"))
    primary_ok = str((primary or {}).get("status") or "").lower() in {
        "succeeded",
        "success",
        "ok",
    }
    return {
        "primary_query": primary,
        "backup_failures": backups,
        "continue_on_primary": bool(primary_ok),
    }


def summarize_batch_statuses(results: List[ToolResult]) -> Dict[str, Any]:
    counts = {
        "succeeded": 0,
        "failed": 0,
        "unknown": 0,
        "skipped": 0,
        "cancelled": 0,
        "needs_confirmation": 0,
    }
    for r in results:
        if r.status in counts:
            counts[r.status] += 1
        elif r.status == "succeeded":
            counts["succeeded"] += 1
    # 含 skipped/failed/unknown/cancelled/待确认 均不得报整批成功
    batch_ok = (
        counts["failed"] == 0
        and counts["unknown"] == 0
        and counts["skipped"] == 0
        and counts["cancelled"] == 0
        and counts["needs_confirmation"] == 0
        and counts["succeeded"] == len(results)
        and len(results) > 0
    )
    return {
        "ok": batch_ok,
        "counts": counts,
        "total": len(results),
        "message": (
            "整批成功"
            if batch_ok
            else "批次含失败/未知/跳过/待确认，不得报告整批成功"
        ),
    }
