"""商品预览入口：从商品行的预览动作取地址，失败后不再猜测路径。"""
from __future__ import annotations

import re
from typing import Any, Dict, List

_PREVIEW_ABS_RE = re.compile(
    r"(https?://[^\s\"'\\]*goods-preview\?id=(\d+)[^\s\"'\\]*)",
    re.I,
)
_PREVIEW_HASH_RE = re.compile(
    r"((?:https?://[^\s\"'\\]*)?#/goods-preview\?id=(\d+)[^\s\"'\\]*)",
    re.I,
)
_GOTO_RE = re.compile(r"page\.goto\(\s*['\"]([^'\"]+)['\"]", re.I)
_FAILED_ENTRY_RE = re.compile(
    r"404|not found|retryable=no",
    re.I,
)
_ADMIN_LIST_RE = re.compile(r"goods-list|admin/index\.html", re.I)
_WORK_URL_RE = re.compile(
    r"(?:FINAL_URL|ACT_URL|page_url)\s*[:\"']+\s*(https?://[^\s\"'\\]+)",
    re.I,
)


def extract_preview_entry(text: str) -> Dict[str, str]:
    blob = text or ""
    match = _PREVIEW_ABS_RE.search(blob) or _PREVIEW_HASH_RE.search(blob)
    if not match:
        return {}
    return {
        "product_id": str(match.group(2)),
        "url": str(match.group(1)),
        "source": "row_preview",
    }


def _allowed_goto(url: str, facts: Dict[str, Any]) -> bool:
    entry = facts.get("preview_entry") if isinstance(facts.get("preview_entry"), dict) else {}
    product_id = str((entry or {}).get("product_id") or "")
    if product_id and "goods-preview" in url and f"id={product_id}" in url:
        return True
    if _ADMIN_LIST_RE.search(url or ""):
        return True
    return False


def navigation_refusal(facts: Dict[str, Any], command: str) -> str:
    """已有预览入口或上一次入口失败时，拒绝再 page.goto 到别的地址。"""
    gotos = _GOTO_RE.findall(command or "")
    if not gotos:
        return ""
    facts = facts or {}
    entry = facts.get("preview_entry") if isinstance(facts.get("preview_entry"), dict) else {}
    blocked = facts.get("navigation_guess_blocked")
    if not entry and not blocked:
        return ""
    rejected = [url for url in gotos if not _allowed_goto(url, facts)]
    if not rejected:
        return ""
    if entry:
        return (
            "page_not_found: 已有商品 "
            + str(entry.get("product_id") or "")
            + " 的预览入口 "
            + str(entry.get("url") or "")
            + "。不要再猜测其他地址。下一脚本只打开该预览，或回到商品行点击「预览」。"
            "retryable=no"
        )
    return (
        "page_not_found: 上一个入口已失败。不要再猜测前台域名或路径。"
        "回到商品列表，在商品行上点击「预览」。retryable=no"
    )


def absorb_navigation_facts(
    facts: Dict[str, Any],
    command: str,
    output: str,
    *,
    stage: str = "",
) -> Dict[str, Any]:
    facts = dict(facts or {})
    blob = f"{command or ''}\n{output or ''}"
    entry = extract_preview_entry(blob)
    if entry:
        facts["preview_entry"] = entry
        facts.pop("navigation_guess_blocked", None)
        facts["recovery_position"] = {
            "stage": stage,
            "page_url": entry.get("url") or "",
            "product_id": entry.get("product_id") or "",
            "reason": "",
        }
        return facts
    work = _WORK_URL_RE.search(blob)
    if work and re.search(r"stdGoods|goods-preview|/custom/", work.group(1), re.I):
        url = work.group(1)
        product = re.search(r"[?&]id=(\d+)", url)
        facts["active_page"] = {
            "url": url,
            "product_id": product.group(1) if product else "",
            "source": "opened_tab",
        }
        facts["recovery_position"] = {
            "stage": stage,
            "page_url": url,
            "product_id": product.group(1) if product else "",
            "reason": "",
        }
    if _GOTO_RE.search(command or "") and _FAILED_ENTRY_RE.search(output or ""):
        facts["navigation_guess_blocked"] = {
            "reason": "entry_not_found",
            "recovery": "回到商品列表，在商品行上点击「预览」。不要再猜测前台域名或路径。",
        }
        facts["recovery_position"] = {
            "stage": stage,
            "page_url": "",
            "product_id": str((facts.get("preview_entry") or {}).get("product_id") or ""),
            "reason": "entry_not_found",
        }
    return facts


def active_page_notice(output: str) -> str:
    match = _WORK_URL_RE.search(output or "")
    if not match or not re.search(r"stdGoods|goods-preview|/custom/", match.group(1), re.I):
        return ""
    return (
        "工作页已打开："
        + match.group(1)
        + "。下一脚本沿用这个标签页里的 page，不要回到商品列表重新找入口。"
    )


def navigation_notice(output: str) -> str:
    if not _FAILED_ENTRY_RE.search(output or ""):
        return ""
    if "goods-preview?id=" in (output or ""):
        return ""
    return (
        "入口失败且 retryable=no。不要再猜测前台 URL。"
        "回到商品列表，在已找到的商品行上点击「预览」。"
    )


def remember_check_status(
    facts: Dict[str, Any],
    *,
    tool_status: str,
    business_passed: bool,
    assertions: List[Dict[str, Any]],
    stage: str = "",
) -> Dict[str, Any]:
    facts = dict(facts or {})
    status = str(tool_status or "")
    if status == "succeeded":
        tool_label = "succeeded"
    elif status == "unknown":
        tool_label = "unknown"
    else:
        tool_label = "failed"
    judged_failed = [
        row
        for row in assertions
        if row.get("expected") not in (None, "") and not row.get("passed")
    ]
    facts["tool_execution_status"] = tool_label
    if business_passed:
        facts["business_check_status"] = "passed"
    elif judged_failed:
        facts["business_check_status"] = "failed"
    elif facts.get("business_check_status") != "passed":
        facts["business_check_status"] = "pending"
    facts["business_assertions"] = list(assertions or [])[:12]
    position = dict(facts.get("recovery_position") or {})
    if stage:
        position["stage"] = stage
    if tool_label == "unknown":
        position["reason"] = "tool_unknown"
    elif judged_failed:
        position["reason"] = "business_check_failed"
    elif position.get("reason") in {"business_check_failed", "tool_unknown"} and business_passed:
        position["reason"] = ""
    if position:
        facts["recovery_position"] = position
    return facts
