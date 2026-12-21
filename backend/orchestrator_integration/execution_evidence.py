"""结构化执行证据：浏览器、用例执行器和验收共用同一份结果。

脚本没抛错、知识库检索命中、笼统的 STEP*_ASSERT_OK，都不能单独当成页面实测通过。
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence

_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_VAGUE_ASSERTION = re.compile(r"^STEP\d+_ASSERT_OK$", re.I)
_UNRECOGNIZED_RE = re.compile(
    r"(?i)unrecognized arguments:\s*(.+)"
)
_ARG_ALIAS = {
    "loca_stude_tools.py": {"--testcase_id": "--case_id"},
    "ui_automation_tools.py": {"--case_id": "--testcase_id"},
}
_FUNC_CASE_RE = re.compile(r"(?i)--case_id\s+(\d+)")
_UI_CASE_RE = re.compile(r"(?i)--testcase_id\s+(\d+)")
# 明确挑战：可见控件结构化信号，或登录响应/页面真实提示文案
_CAPTCHA_CHALLENGE_RE = re.compile(
    r"请输入验证码|请填写验证码|验证码错误|验证码不正确|验证码已过期|"
    r"captcha错误|captcha\s*error|"
    r"captcha\s*required|invalid\s*captcha|enter\s+(?:the\s+)?captcha|"
    r'"captcha_required"\s*:\s*true|'
    r'"captcha_fields"\s*:\s*\[\s*\{|'
    r'"captcha_images"\s*:\s*[1-9]',
    re.I,
)
_CAPTCHA_ABSENT_RE = re.compile(
    r'"captcha_required"\s*:\s*false|'
    r'"captcha_fields"\s*:\s*\[\s*\]',
    re.I,
)
_CAPTCHA_IMAGE_RE = re.compile(
    r"/captcha|captcha_now_region|captcha_crop|login_captcha|login_try_captcha|"
    r"captcha[_-]?image|验证码图",
    re.I,
)
_LOGIN_PAGE_RE = re.compile(
    r"/login(?:/|$|\?|#)|#/login|/index/login|still_on_login|"
    r"index\.php\?s=/captcha",
    re.I,
)
_LOGIN_OK_RE = re.compile(
    r"登录成功|login_ok|\"authenticated\"\s*:\s*true",
    re.I,
)
_CAPTCHA_FILL_RE = re.compile(
    r"(?:captcha|验证码).{0,40}\.fill\(|\.fill\([^)]*(?:captcha|验证码)",
    re.I,
)


def _evidence_blob(evidence: Sequence[Dict[str, Any]]) -> str:
    bits = []
    for row in evidence or []:
        if isinstance(row, dict):
            bits.append(str(row.get("path") or ""))
            if row.get("exists"):
                bits.append("screenshot_exists")
        else:
            bits.append(str(row or ""))
    return " ".join(bits)


def _captcha_screenshot_present(
    text: str, evidence: Sequence[Dict[str, Any]]
) -> bool:
    """只有落盘截图才算看见验证码图。脚本注释或计划文件名不算。"""
    del text
    for row in evidence or []:
        if not isinstance(row, dict):
            name = os.path.basename(str(row or "")).lower()
            exists = True
        else:
            name = os.path.basename(str(row.get("path") or "")).lower()
            exists = bool(row.get("exists"))
        if exists and ("captcha" in name or "验证码" in name):
            return True
    return False


def _on_login_page(text: str) -> bool:
    return bool(_LOGIN_PAGE_RE.search(text or ""))


def _login_succeeded_without_captcha(text: str) -> bool:
    if not _LOGIN_OK_RE.search(text or ""):
        return False
    if _CAPTCHA_CHALLENGE_RE.search(text or ""):
        return False
    if re.search(r"still_on_login\"?\s*:\s*true", text or "", re.I):
        return False
    if _on_login_page(text) and not re.search(
        r"panelboard|product/manage|goods-list", text or "", re.I
    ):
        return False
    return True


def captcha_disposition(
    command: str,
    blob: str,
    evidence: Sequence[Dict[str, Any]],
    assertions: Sequence[Dict[str, Any]],
    *,
    explicit_status: str = "",
) -> str:
    """登录页已出现验证码控件或验证码图时暂停，把截图交给用户。

    暂停条件（任一）：
    - 显式 status=waiting_captcha
    - 结构化 captcha_required=true / 非空 captcha_fields / 已落盘验证码图
    - 登录页验证码截图已落盘
    - 页面或登录响应出现「请输入验证码」「captcha错误」等挑战文案
    - 自写脚本填写验证码后仍停在登录页

    页面明确无验证码控件，或仅旁白含「验证码」且未见控件/图 → 不暂停。
    业务页已丢、只剩 about:blank 时，也不得把脚本里的验证码字样当成挑战。
    """
    status = str(explicit_status or "")
    if status in {"waiting_captcha", "waiting_user_captcha"}:
        return "pause"
    command_text = command or ""
    page_text = "\n".join([blob or "", _evidence_blob(evidence)])
    text = "\n".join([command_text, page_text])
    # 登录助手已探测：页面无验证码控件 → 一律不因旁白误暂停
    if _CAPTCHA_ABSENT_RE.search(text):
        return ""
    if _login_succeeded_without_captcha(text):
        return ""
    # 挑战文案和验证码图只认页面输出与落盘截图，不认脚本注释
    has_challenge = bool(_CAPTCHA_CHALLENGE_RE.search(page_text))
    visible = has_challenge or _captcha_screenshot_present(page_text, evidence)
    filled = bool(_CAPTCHA_FILL_RE.search(command_text))
    on_login = _on_login_page(page_text)
    session_lost = bool(
        re.search(r"page_session_lost|about:blank", page_text, re.I)
    ) and not on_login
    if session_lost and not has_challenge and not visible:
        return ""
    if visible and (on_login or has_challenge or filled or not assertions):
        return "pause"
    if filled and on_login:
        return "pause"
    if assertions:
        return ""
    return ""


def preview_screenshot_progress(entry: Optional[Dict[str, Any]]) -> bool:
    """当前用例已打开预览页并留下落盘截图时，计入执行进度。"""
    row = entry if isinstance(entry, dict) else {}
    evidence = row.get("evidence") or []
    has_shot = False
    if isinstance(evidence, list):
        has_shot = any(
            isinstance(item, dict) and item.get("exists") for item in evidence
        )
    elif isinstance(evidence, dict):
        has_shot = bool(
            evidence.get("exists")
            or evidence.get("file_path")
            or evidence.get("screenshot_confirmed")
        )
    if not has_shot:
        return False
    blob = "\n".join(
        [
            str(row.get("page_url") or ""),
            str(row.get("page_title") or ""),
            str(row.get("operation") or ""),
        ]
    )
    try:
        from orchestrator_integration.preview_entry import looks_like_preview_page

        return looks_like_preview_page(
            blob,
            url=str(row.get("page_url") or ""),
            title=str(row.get("page_title") or ""),
        )
    except Exception:
        return bool(
            re.search(
                r"goods-preview\?id=|/product/index/tkid/|(?:商品)?预览",
                blob,
                re.I,
            )
        )


def screenshot_data_url(path: str, *, max_bytes: int = 1_200_000) -> str:
    """把已落盘的验证码截图收成 data URL，供暂停消息直接展示。"""
    import base64

    raw_path = str(path or "").strip().strip("'\"")
    if not raw_path or not os.path.isfile(raw_path):
        return ""
    try:
        size = os.path.getsize(raw_path)
    except OSError:
        return ""
    if size <= 0 or size > max_bytes:
        return ""
    ext = os.path.splitext(raw_path)[1].lower()
    mime = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }.get(ext, "image/png")
    try:
        with open(raw_path, "rb") as handle:
            payload = base64.b64encode(handle.read()).decode("ascii")
    except OSError:
        return ""
    return f"data:{mime};base64,{payload}"


def captcha_pause_event(task) -> Dict[str, Any]:
    """中断返回体：task_id、会话和截图一起带出，避免静默结束。"""
    facts = dict(getattr(task, "facts", None) or {})
    wait = dict(facts.get("captcha_wait") or {})
    shot = str(wait.get("screenshot") or "")
    if not shot:
        for row in facts.get("execution_evidence") or []:
            if not isinstance(row, dict):
                continue
            for item in row.get("evidence") or []:
                if isinstance(item, dict) and item.get("exists") and item.get("path"):
                    shot = str(item.get("path"))
    image = screenshot_data_url(shot)
    session_id = ""
    try:
        session_id = str(
            getattr(getattr(task, "session", None), "session_id", "") or ""
        )
    except Exception:
        session_id = ""
    task_id = str(getattr(task, "public_task_id", "") or "")
    name = os.path.basename(shot) if shot else ""
    message = (
        f"登录需要验证码。task_id={task_id}"
        + (f"，session_id={session_id}" if session_id else "")
        + "。请直接回复验证码，会在当前已打开的页面上填写并登录，不会刷新页面。"
    )
    event = {
        "type": "captcha_required",
        "status": "paused",
        "code": "waiting_user_captcha",
        "task_id": task_id,
        "session_id": session_id,
        "page_url": wait.get("page_url") or "",
        "browser_session_id": wait.get("browser_session_id") or "",
        "screenshot": shot,
        "screenshot_name": name,
        "message": message,
        "message_kind": "final",
        "attachments": [],
    }
    if image:
        event["image_data_url"] = image
        event["attachments"] = [
            {
                "name": name or "captcha.png",
                "path": shot,
                "url": image,
                "mimeType": image.split(";", 1)[0].replace("data:", "") or "image/png",
            }
        ]
    return event


def _string_payloads(obj: Any) -> Iterable[str]:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in {"raw_text", "stdout_excerpt", "stdout"} and isinstance(value, str):
                yield value
            else:
                yield from _string_payloads(value)
    elif isinstance(obj, list):
        for item in obj[:20]:
            yield from _string_payloads(item)


def _loads_objects(text: str, *, limit: int = 40) -> List[Dict[str, Any]]:
    raw = text or ""
    if len(raw) > 200_000:
        raw = raw[:200_000]
    found: List[Dict[str, Any]] = []
    decoder = json.JSONDecoder()
    index = 0
    while index < len(raw) and len(found) < limit:
        start = raw.find("{", index)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(raw[start:])
        except json.JSONDecodeError:
            index = start + 1
            continue
        if isinstance(obj, dict):
            found.append(obj)
        index = start + max(end, 1)
    return found


def _walk(obj: Any) -> Iterable[Dict[str, Any]]:
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from _walk(value)
    elif isinstance(obj, list):
        for item in obj[:30]:
            yield from _walk(item)


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "passed", "pass", "ok"}


def _specific_assertions(items: Any) -> List[Dict[str, Any]]:
    if not isinstance(items, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in items[:20]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("id") or "").strip()
        if not name or _VAGUE_ASSERTION.match(name):
            if "expected" not in item and "actual" not in item:
                continue
        passed = item.get("passed")
        if passed is None and "ok" in item:
            passed = item.get("ok")
        if passed is None:
            status = str(item.get("status") or item.get("result") or "").lower()
            passed = status in {"passed", "pass", "ok", "true", "success"}
        out.append(
            {
                "name": name or "assertion",
                "expected": item.get("expected"),
                "actual": item.get("actual"),
                "passed": bool(_truthy(passed)),
            }
        )
    return out


def _shot(path: str, exists: Optional[bool] = None, size: Optional[int] = None) -> Dict[str, Any]:
    text = str(path or "").strip()
    if not text:
        return {}
    file_exists = bool(exists) if exists is not None else os.path.isfile(text)
    byte_size = int(size or 0)
    if file_exists and not byte_size:
        try:
            byte_size = os.path.getsize(text)
        except OSError:
            file_exists = False
    return {"type": "screenshot", "path": text, "exists": file_exists, "bytes": byte_size}


def _side_effect(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    method = str(row.get("method") or "").upper()
    if method not in _WRITE_METHODS:
        return None
    status = row.get("http_status", row.get("status"))
    try:
        status_n = int(status)
    except (TypeError, ValueError):
        status_n = 0
    hint = ""
    values = row.get("request_values") or []
    if isinstance(values, list):
        for value in values:
            text = str(value or "").strip()
            if text and "password" not in text.lower():
                hint = text[:80]
                break
    return {
        "method": method,
        "url": str(row.get("url") or "")[:300],
        "status": status_n,
        "object_hint": hint,
        "success": bool(row.get("success") is True or (200 <= status_n < 300 and row.get("success") is not False)),
    }


def _operation_name(command: str, explicit: str = "") -> str:
    if explicit:
        return explicit[:80]
    text = command or ""
    if re.search(r"属性组|attribute|stdGoods|保存", text, re.I):
        return "product_editor.save"
    if re.search(r"execute_testcase|run_testcase", text, re.I):
        return "ui.execute_testcase"
    if re.search(r"验证码|captcha", text, re.I):
        return "login.captcha"
    return "browser.step"


def _source_of(blob: Dict[str, Any], raw: str) -> str:
    if blob.get("reference_content") is True or blob.get("skill_name") == "knowledge_search":
        return "knowledge"
    if "knowledge_search" in raw and "browser_observation" not in raw and "execution_audit" not in raw:
        if re.search(r"相似度|来源:", raw):
            return "knowledge"
    if any(k in blob for k in ("execution_audit", "browser_observation", "runtime_execution")):
        return "browser"
    if re.search(r"execute_testcase|run_testcase|execution_id|record_id", raw, re.I):
        return "executor"
    return ""


def record_from_blob(blob: Dict[str, Any], *, raw: str = "", command: str = "") -> Dict[str, Any]:
    """把一份工具 JSON 收成统一执行记录。没有执行语义时返回空字典。"""
    nested = blob.get("data") if isinstance(blob.get("data"), dict) else {}
    audit = blob.get("execution_audit") or nested.get("execution_audit") or {}
    if not isinstance(audit, dict):
        audit = {}
    observation = blob.get("browser_observation") or nested.get("browser_observation") or {}
    if not isinstance(observation, dict):
        observation = {}
    explicit = blob.get("execution_evidence") if isinstance(blob.get("execution_evidence"), dict) else {}
    assertions = _specific_assertions(
        explicit.get("assertions")
        or blob.get("assertions")
        or nested.get("assertions")
        or audit.get("assertions")
    )
    evidence: List[Dict[str, Any]] = []
    for row in (explicit.get("evidence") or audit.get("screenshots") or [])[:8]:
        if isinstance(row, dict):
            shot = _shot(str(row.get("path") or ""), row.get("exists"), row.get("bytes"))
        else:
            shot = _shot(str(row))
        if shot:
            evidence.append(shot)
    for path in (observation.get("screenshots") or [])[:8]:
        shot = _shot(str(path))
        if shot and shot["path"] not in {item["path"] for item in evidence}:
            evidence.append(shot)
    effects: List[Dict[str, Any]] = []
    for row in (explicit.get("side_effects") or [])[:12]:
        if isinstance(row, dict):
            effect = _side_effect(row)
            if effect:
                effects.append(effect)
    for row in (observation.get("responses") or [])[:20]:
        if isinstance(row, dict):
            effect = _side_effect(row)
            if effect:
                effects.append(effect)
    source = str(explicit.get("source") or _source_of(blob, raw) or "")
    if not source and (assertions or evidence or effects or observation):
        source = "browser"
    if source == "knowledge" and not assertions and not observation:
        return {
            "task_id": str(blob.get("task_id") or ""),
            "case_id": None,
            "ui_testcase_id": None,
            "operation": "",
            "status": "",
            "source": "knowledge",
            "assertions": [],
            "evidence": [],
            "side_effects": [],
            "page_url": "",
        }
    if source not in {"browser", "executor", "knowledge"}:
        return {}
    page_url = str(
        explicit.get("page_url")
        or observation.get("page_url")
        or ""
    )[:400]
    if not page_url:
        url_match = re.search(
            r"https?://[^\s\"'\\]+",
            "\n".join(
                [
                    str(audit.get("stdout_excerpt") or ""),
                    str(nested.get("raw_text") or blob.get("raw_text") or raw or ""),
                ]
            ),
        )
        if url_match:
            page_url = url_match.group(0).rstrip(").,，」'\"")[:400]
    case_match = _FUNC_CASE_RE.search(command or raw)
    ui_match = _UI_CASE_RE.search(command or raw)
    case_id = explicit.get("case_id")
    if case_id in (None, "") and case_match:
        case_id = int(case_match.group(1))
    ui_id = explicit.get("ui_testcase_id")
    if ui_id in (None, "") and ui_match:
        ui_id = int(ui_match.group(1))
    runtime = blob.get("runtime_execution") or nested.get("runtime_execution") or {}
    runtime_failed = isinstance(runtime, dict) and str(runtime.get("status") or "") == "failed"
    # 把页面探测到的验证码控件/结构化字段并入门禁，禁止只靠截图文件名
    captcha_obs = ""
    if observation.get("captcha_required") is True:
        captcha_obs = json.dumps(
            {
                "captcha_required": True,
                "captcha_fields": observation.get("captcha_fields") or [{"id": "observed"}],
            },
            ensure_ascii=False,
        )
    elif observation.get("captcha_required") is False or (
        isinstance(observation.get("captcha_fields"), list)
        and observation.get("captcha_fields") == []
        and "captcha_required" in observation
    ):
        captcha_obs = '{"captcha_required": false, "captcha_fields": []}'
    elif int(observation.get("captcha_images") or 0) > 0:
        captcha_obs = json.dumps(
            {
                "captcha_required": True,
                "captcha_images": int(observation.get("captcha_images") or 0),
            },
            ensure_ascii=False,
        )
    page_title = str(
        explicit.get("page_title")
        or observation.get("title")
        or observation.get("page_title")
        or ""
    )[:120]
    if not page_title:
        title_match = re.search(
            r"(?:^|\n)\s*TITLE\s*:\s*(.+?)(?:\s*$|\n)|"
            r"\"(?:title|page_title)\"\s*:\s*\"([^\"]{1,120})\"",
            "\n".join(
                [
                    str(audit.get("stdout_excerpt") or ""),
                    str(nested.get("raw_text") or blob.get("raw_text") or ""),
                ]
            ),
        )
        if title_match:
            page_title = next(
                (g for g in title_match.groups() if g),
                "",
            ).strip()[:120]
    captcha_blob = "\n".join(
        [
            page_url,
            page_title,
            str(audit.get("stdout_excerpt") or ""),
            str(nested.get("raw_text") or blob.get("raw_text") or "")[:1200],
            captcha_obs,
            " ".join(str(item.get("path") or "") for item in evidence),
        ]
    )
    captcha_mode = captcha_disposition(
        command or "",
        captcha_blob,
        evidence,
        assertions,
        explicit_status=str(explicit.get("status") or ""),
    )
    if captcha_mode == "pause":
        status = "waiting_captcha"
    elif runtime_failed or any(not item["passed"] for item in assertions):
        status = "failed" if assertions or runtime_failed else "observed"
        if runtime_failed and not assertions:
            status = "failed"
    elif assertions and all(item["passed"] for item in assertions) and (
        any(item.get("exists") for item in evidence) or effects or source == "executor"
    ):
        status = "passed"
    elif source in {"browser", "executor"} and (evidence or observation or effects or audit):
        status = "observed"
    else:
        status = ""
    if not status and source == "knowledge":
        return {
            "task_id": str(blob.get("task_id") or explicit.get("task_id") or ""),
            "case_id": case_id,
            "ui_testcase_id": ui_id,
            "operation": "",
            "status": "",
            "source": "knowledge",
            "assertions": [],
            "evidence": [],
            "side_effects": [],
            "page_url": page_url,
        }
    if not status and assertions:
        status = "failed" if any(not item["passed"] for item in assertions) else "observed"
        source = source or "browser"
    if not status:
        return {}
    return {
        "task_id": str(blob.get("task_id") or explicit.get("task_id") or ""),
        "case_id": case_id,
        "ui_testcase_id": ui_id,
        "operation": _operation_name(command, str(explicit.get("operation") or "")),
        "status": status,
        "source": "browser" if source == "knowledge" else source,
        "assertions": assertions,
        "evidence": evidence[:8],
        "side_effects": effects[:12],
        "page_url": page_url,
        "page_title": page_title,
        "captcha_mode": captcha_mode,
    }


def collect_execution_records(
    tool_results: Optional[Sequence[Any]] = None,
    *,
    command: str = "",
) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    for item in tool_results or []:
        text = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        blobs = _loads_objects(text)
        try:
            outer = json.loads(text)
        except json.JSONDecodeError:
            outer = None
        if isinstance(outer, dict):
            blobs.insert(0, outer)
            for extra in _string_payloads(outer):
                blobs.extend(_loads_objects(extra))
        found: List[Dict[str, Any]] = []
        for blob in blobs:
            for node in _walk(blob):
                record = record_from_blob(node, raw=text, command=command)
                if record:
                    found.append(record)
        if not found:
            record = record_from_blob({}, raw=text, command=command)
            if record:
                found.append(record)
        merged = _merge_tool_records(found)
        if merged:
            records.append(merged)
    return records


def _merge_tool_records(found: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """同一工具输出里，断言、截图和写请求合成一条记录。"""
    if not found:
        return {}
    pages = [row for row in found if row.get("source") in {"browser", "executor"}]
    if not pages:
        return found[-1]
    base = dict(pages[-1])
    assertions: List[Dict[str, Any]] = []
    evidence: List[Dict[str, Any]] = []
    effects: List[Dict[str, Any]] = []
    for row in pages:
        for item in row.get("assertions") or []:
            if item not in assertions:
                assertions.append(item)
        for item in row.get("evidence") or []:
            if item not in evidence:
                evidence.append(item)
        for item in row.get("side_effects") or []:
            if item not in effects:
                effects.append(item)
        if row.get("page_url") and not base.get("page_url"):
            base["page_url"] = row.get("page_url")
        if row.get("page_title") and not base.get("page_title"):
            base["page_title"] = row.get("page_title")
        if row.get("case_id") not in (None, "") and base.get("case_id") in (None, ""):
            base["case_id"] = row.get("case_id")
        if row.get("ui_testcase_id") not in (None, "") and base.get("ui_testcase_id") in (None, ""):
            base["ui_testcase_id"] = row.get("ui_testcase_id")
    base["assertions"] = assertions
    base["evidence"] = evidence[:8]
    base["side_effects"] = effects[:12]
    if any(row.get("status") == "waiting_captcha" for row in pages) and not assertions:
        base["status"] = "waiting_captcha"
    elif any(not item.get("passed") for item in assertions):
        base["status"] = "failed"
    elif assertions and all(item.get("passed") for item in assertions) and (
        any(item.get("exists") for item in evidence) or effects or base.get("source") == "executor"
    ):
        base["status"] = "passed"
    elif base.get("status") not in {"failed", "waiting_captcha"}:
        base["status"] = "observed" if (evidence or effects) else base.get("status") or "observed"
    return base


def page_records(records: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        row
        for row in records
        if row.get("source") in {"browser", "executor"} and row.get("status")
    ]


def acceptance_from_records(
    stage_id: str, records: Sequence[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """阶段验收只读结构化字段。没有执行记录时返回 None，交给原有分支。"""
    sid = stage_id or ""
    run_stages = {"run_or_browser", "execute", "execute_testcase", "deliver"}
    if sid not in run_stages:
        return None
    pages = page_records(records)
    knowledge = [row for row in records if row.get("source") == "knowledge"]
    if sid == "deliver" and knowledge and not pages:
        return {
            "ok": False,
            "reason": "knowledge_not_page_evidence",
            "stage_id": sid,
            "execution_evidence": knowledge[-1],
        }
    if not pages:
        return None
    latest = pages[-1]
    if latest.get("status") == "waiting_captcha":
        return {
            "ok": False,
            "reason": "waiting_user_captcha",
            "stage_id": sid,
            "execution_evidence": latest,
        }
    if latest.get("status") == "passed":
        return {
            "ok": True,
            "reason": "structured_execution",
            "stage_id": sid,
            "execution_evidence": latest,
            "ids": {
                "case_id": latest.get("case_id"),
                "ui_testcase_id": latest.get("ui_testcase_id"),
            },
        }
    if latest.get("status") == "failed":
        failed = [row for row in (latest.get("assertions") or []) if not row.get("passed")]
        return {
            "ok": False,
            "reason": "assertion_failed",
            "stage_id": sid,
            "execution_evidence": latest,
            "failed_assertions": failed,
        }
    if latest.get("status") == "observed":
        return {
            "ok": False,
            "reason": "missing_business_assertions",
            "stage_id": sid,
            "execution_evidence": latest,
        }
    return None


def apply_record_to_facts(
    facts: Dict[str, Any],
    record: Dict[str, Any],
    *,
    stage_id: str = "",
    step_id: str = "",
) -> Dict[str, Any]:
    """同一份记录写入执行账本、当前阶段检查点和写操作台账。"""
    if not record or not record.get("status"):
        return facts
    facts = dict(facts or {})
    ledger = [
        row
        for row in (facts.get("execution_evidence") or [])
        if isinstance(row, dict)
    ]
    stored = dict(record)
    stored["stage_id"] = stage_id or ""
    stored["step_id"] = step_id or ""
    ledger.append(stored)
    facts["execution_evidence"] = ledger[-20:]
    stage = stage_id or "run_or_browser"
    checkpoints = dict(facts.get("checkpoint_evidence") or {})
    checkpoints[stage] = {
        "status": record.get("status"),
        "operation": record.get("operation"),
        "case_id": record.get("case_id"),
        "ui_testcase_id": record.get("ui_testcase_id"),
        "assertions": record.get("assertions") or [],
        "evidence": record.get("evidence") or [],
        "side_effects": record.get("side_effects") or [],
        "page_url": record.get("page_url") or "",
        "page_title": record.get("page_title") or "",
    }
    preview_progress = preview_screenshot_progress(checkpoints[stage])
    if preview_progress and record.get("status") in {"observed", "passed"}:
        checkpoints[stage]["status"] = "passed"
        checkpoints[stage]["progress"] = "preview_screenshot"
        facts["preview_page_progress"] = {
            "page_url": record.get("page_url") or "",
            "page_title": record.get("page_title") or "",
            "case_id": record.get("case_id"),
        }
    facts["checkpoint_evidence"] = checkpoints
    if record.get("status") == "passed" or preview_progress:
        struct = dict(facts.get("structured_results") or {})
        passed_ids = [
            str(x) for x in (struct.get("checkpoint_passed_ids") or []) if str(x) != stage
        ]
        passed_ids.append(stage)
        struct["checkpoint_passed_ids"] = passed_ids
        missing = [
            str(x)
            for x in (struct.get("checkpoint_missing_evidence") or [])
            if str(x) != stage
        ]
        struct["checkpoint_missing_evidence"] = missing
        facts["structured_results"] = struct
        # 后续用例已断言通过：清掉早先失败/缺证据粘滞，避免任务结束仍 sticky block
        _ub = (
            facts.get("unique_blocker")
            if isinstance(facts.get("unique_blocker"), dict)
            else {}
        )
        _sticky = {
            "assertion_failed",
            "missing_evidence",
            "evidence_gate_failed",
            "acceptance_failed",
        }
        if str(_ub.get("blocker_code") or "") in _sticky:
            facts.pop("unique_blocker", None)
            if str(facts.get("halt_agent_loop_reason") or "") in _sticky:
                facts["halt_agent_loop"] = False
                facts.pop("halt_agent_loop_reason", None)
    writes = [
        row
        for row in (facts.get("write_ledger") or [])
        if isinstance(row, dict)
    ]
    for effect in record.get("side_effects") or []:
        if not isinstance(effect, dict):
            continue
        writes.append(
            {
                "method": effect.get("method"),
                "url": effect.get("url"),
                "status": effect.get("status"),
                "object_hint": effect.get("object_hint") or "",
                "step_id": step_id,
                "success": bool(effect.get("success")),
            }
        )
    facts["write_ledger"] = writes[-40:]
    if record.get("status") == "failed":
        failed = [row for row in (record.get("assertions") or []) if not row.get("passed")]
        if failed:
            try:
                from orchestrator_integration.case_run_facts import (
                    module_has_remaining_cases,
                    record_case_assertion_failure,
                )

                facts = record_case_assertion_failure(
                    facts,
                    command="case_id=" + str(record.get("case_id") or step_id or ""),
                    assertions=failed,
                )
                if module_has_remaining_cases(facts):
                    failed = []
            except Exception:
                pass
        if failed:
            facts["unique_blocker"] = {
                "blocker_code": "assertion_failed",
                "wait_kind": "assertion_failed",
                "role": "root_cause",
                "reasons": [
                    f"{row.get('name')}: 期望 {row.get('expected')} 实际 {row.get('actual')}"
                    for row in failed[:5]
                ],
                "recovery": "沿用当前浏览器会话，只重试失败断言；先核对截图和写请求是否已经生效。",
                "assertions": failed[:5],
                "evidence": record.get("evidence") or [],
            }
    if record.get("captcha_mode") == "defer":
        deferred = [
            row
            for row in (facts.get("captcha_deferred") or [])
            if isinstance(row, dict)
        ]
        shot = next(
            (row for row in (record.get("evidence") or []) if row.get("path")),
            {},
        )
        deferred.append(
            {
                "page_url": record.get("page_url") or "",
                "screenshot": shot.get("path") or "",
                "stage_id": stage,
            }
        )
        facts["captcha_deferred"] = deferred[-8:]
        facts["captcha_deferred_notice"] = (
            "登录页出现验证码。请把已落盘截图发给用户，等待验证码后再继续。"
            "禁止自行填写验证码并提交。"
        )
        return facts
    if record.get("status") == "waiting_captcha":
        shot = next(
            (row for row in (record.get("evidence") or []) if row.get("exists")),
            {},
        )
        facts["captcha_wait"] = {
            "page_url": record.get("page_url") or "",
            "step_id": step_id,
            "stage_id": stage,
            "screenshot": shot.get("path") or "",
            "screenshot_exists": bool(shot.get("exists")),
            "resume_submitted": False,
        }
        facts["unique_blocker"] = {
            "blocker_code": "waiting_user_captcha",
            "wait_kind": "waiting_user_captcha",
            "role": "root_cause",
            "reasons": ["登录页需要验证码，截图已核对落盘"],
            "recovery": (
                "把验证码发给当前任务后，从这一登录步继续填写并提交。"
                "不要重新登录，也不要重做前面的页面操作。"
            ),
            "page_url": record.get("page_url") or "",
            "screenshot": shot.get("path") or "",
        }
        facts["halt_agent_loop"] = True
        facts["halt_agent_loop_reason"] = "waiting_user_captcha"
    return facts


def duplicate_write_notice(facts: Dict[str, Any], record: Dict[str, Any]) -> str:
    """同一对象已经写成功时，提示先读取再决定复用、更新或新建。"""
    prior = [
        row
        for row in (facts.get("write_ledger") or [])
        if isinstance(row, dict) and row.get("success")
    ]
    current = [
        row
        for row in (record.get("side_effects") or [])
        if isinstance(row, dict)
    ]
    for effect in current:
        hint = str(effect.get("object_hint") or "")
        url = str(effect.get("url") or "")
        for old in prior:
            same_hint = hint and hint == str(old.get("object_hint") or "")
            same_url = url and url == str(old.get("url") or "")
            if same_hint or (same_url and not hint):
                return (
                    "该对象已有成功写入"
                    f"（{old.get('method')} {old.get('url')}）。"
                    "下一步先读取现有记录，再决定复用、更新或新建，不要直接再新增一条。"
                )
    return ""


def correct_skill_arguments(command: str, output: str) -> str:
    """argparse 报了未知参数时，按脚本真实参数改一次。无法对应则返回空串。"""
    match = _UNRECOGNIZED_RE.search(output or "")
    if not match:
        return ""
    script = next((name for name in _ARG_ALIAS if name in (command or "")), "")
    if not script:
        return ""
    bad = match.group(1)
    updated = command
    changed = False
    for source, target in _ARG_ALIAS[script].items():
        if source not in bad:
            continue
        pattern = re.compile(rf"(?<![\w-]){re.escape(source)}(?![\w-])")
        replaced, count = pattern.subn(target, updated)
        if count:
            updated = replaced
            changed = True
    if not changed or updated == command:
        return ""
    return updated
