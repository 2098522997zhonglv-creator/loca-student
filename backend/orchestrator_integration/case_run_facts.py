"""模块用例执行中的地址、失败用例和队列事实。"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)
_ORDER_PATH_RE = re.compile(
    r"(?i)(/my-order|/user/order|/order(?:/|$|\?)|/cart|/checkout|order/manage)"
)
_ORDER_NEED_RE = re.compile(r"订单|购物车|加购|结账|报文|待支付|order", re.I)
_CASE_ID_RE = re.compile(
    r"(?i)(?:--case_id|--testcase_id|CASE[_-]?|case_id[\"'\s:=]+)(\d+)"
)
_API_HOST_RE = re.compile(r"(?i)(?:^|\.)nf-custom-|[-.]ks-web\.")
_ADMIN_ORDER_RE = re.compile(r"(?i)wangXIang[^/\s]*/order/manage|/order/manage")
_PRODUCT_ADMIN_RE = re.compile(
    r"(?i)https?://ps-local-test-[^/\s\"']+/public/admin(?:/index\.html)?"
)
_WEB_PRODUCT_ADMIN_RE = re.compile(
    r"(?i)https?://callie-us-[^/\s\"']*-web\.[^/\s\"'#]+/public/admin(?:/index\.html)?(?:#[^\s\"']*)?"
)
_PRODUCT_CENTER_ID_RE = re.compile(
    r"(?:"
    r"商品(?:中心)?(?:商品)?(?:\s*(?:ID|id|号))?"
    r"|product(?:[_\s-]?id)?"
    r"|goods-preview\?id="
    r"|[?&](?:id|q|search)="
    r")\s*[=:：]?\s*(\d{5,})",
    re.I,
)
_CALLIE_PRODUCT_MANAGE_RE = re.compile(
    r"(?i)(?:https?://[^\s\"']+)?/?(?:wangXIang[^/\s\"']*/)?product/manage(?:\?[^\s\"']*)?"
)
_WRONG_SYSTEM_MISS_RE = re.compile(
    r"(?i)exists_in_branch|BLOCKED_PRECONDITION|前置|hitCount\s*0|"
    r"没有找到匹配|total\s*0|product_\d+_exists"
)


def _host(url: str) -> str:
    try:
        return (urlparse(url).netloc or "").lower()
    except Exception:
        return ""


def is_api_storefront_host(host_or_url: str) -> bool:
    text = host_or_url or ""
    host = _host(text) if "://" in text else text.lower()
    return bool(_API_HOST_RE.search(host))


def is_order_evidence_url(url: str) -> bool:
    text = url or ""
    if not text:
        return False
    if _ADMIN_ORDER_RE.search(text):
        return True
    return bool(_ORDER_PATH_RE.search(text))


def extract_urls(text: str) -> List[str]:
    return [m.group(0).rstrip(").,，」'\"") for m in _URL_RE.finditer(text or "")]


def case_id_from_text(text: str) -> str:
    match = _CASE_ID_RE.search(text or "")
    return match.group(1) if match else ""


def remember_product_admin_url(
    facts: Optional[Dict[str, Any]], text: str
) -> Dict[str, Any]:
    """用例或任务里的商品中心地址若是 ps-local-test …/public/admin，记下来给后台入口用。"""
    out = dict(facts or {})
    blob = "\n".join(
        [
            text or "",
            str(out.get("goal") or ""),
            str(out.get("current_case_detail") or ""),
        ]
    )
    for url in extract_urls(blob):
        if _PRODUCT_ADMIN_RE.search(url):
            out["admin_url"] = url.split("#")[0]
            break
    return remember_product_center_ids(out, blob)


def remember_product_center_ids(
    facts: Optional[Dict[str, Any]], text: str
) -> Dict[str, Any]:
    """记下用例或任务里的商品中心商品号，供列表和预览查询使用。"""
    out = dict(facts or {})
    blob = "\n".join(
        [
            text or "",
            str(out.get("goal") or ""),
            str(out.get("current_case_detail") or ""),
        ]
    )
    ids = [
        str(x).strip()
        for x in (out.get("product_center_ids") or [])
        if str(x).strip()
    ]
    for match in _PRODUCT_CENTER_ID_RE.finditer(blob):
        pid = str(match.group(1) or "").strip()
        if pid and pid not in ids:
            ids.append(pid)
    if ids:
        out["product_center_ids"] = ids[:20]
    return out


def remember_order_need(facts: Optional[Dict[str, Any]], text: str = "") -> Dict[str, Any]:
    """用户任务或用例写明订单相关时，记下订单需求。"""
    out = dict(facts or {})
    blob = "\n".join(
        [
            text or "",
            str(out.get("goal") or ""),
            str(out.get("current_case_detail") or ""),
        ]
    )
    if out.get("case_needs_order_evidence") or _ORDER_NEED_RE.search(blob):
        out["case_needs_order_evidence"] = True
    return remember_product_admin_url(out, blob)


def use_recorded_product_admin(
    command: str, facts: Optional[Dict[str, Any]]
) -> str:
    """脚本若打开 -web 主机的 /public/admin，改用已记下的商品中心地址。"""
    blob = remember_product_admin_url(facts, command or "")
    admin = str(blob.get("admin_url") or "").strip()
    if not admin or not _PRODUCT_ADMIN_RE.search(admin):
        return command or ""
    base = admin.split("#")[0]

    def _replace(match) -> str:
        original = match.group(0)
        hash_part = original[original.index("#"):] if "#" in original else ""
        if not hash_part and "#" in admin:
            hash_part = admin[admin.index("#"):]
        return base + hash_part

    rewritten = _WEB_PRODUCT_ADMIN_RE.sub(_replace, command or "")
    return rewrite_product_center_lookup(rewritten, blob)


def rewrite_product_center_lookup(
    command: str, facts: Optional[Dict[str, Any]]
) -> str:
    """商品中心商品号若出现在 callie product/manage 查询里，改回已记录的商品中心列表。"""
    blob = remember_product_center_ids(facts, command or "")
    admin = str(blob.get("admin_url") or "").strip()
    ids = [
        str(x).strip()
        for x in (blob.get("product_center_ids") or [])
        if str(x).strip()
    ]
    text = command or ""
    if not admin or not _PRODUCT_ADMIN_RE.search(admin) or not ids:
        return text
    if not _CALLIE_PRODUCT_MANAGE_RE.search(text):
        return text
    if not any(pid in text for pid in ids):
        return text
    target = admin.split("#")[0] + "#/goods-list"
    return _CALLIE_PRODUCT_MANAGE_RE.sub(target, text)


def drop_wrong_system_product_miss(
    facts: Optional[Dict[str, Any]],
    assertions: Optional[List[Dict[str, Any]]],
    *,
    command: str = "",
    output: str = "",
) -> List[Dict[str, Any]]:
    """callie 列表未命中商品中心商品号时，不把该断言留成前置缺失。"""
    rows = [row for row in (assertions or []) if isinstance(row, dict)]
    blob_facts = remember_product_center_ids(facts, "")
    ids = {
        str(x).strip()
        for x in (blob_facts.get("product_center_ids") or [])
        if str(x).strip()
    }
    evidence = "\n".join(
        [
            command or "",
            output or "",
            str(blob_facts.get("last_case_evidence") or ""),
            str((blob_facts.get("active_page") or {}).get("url") or ""),
        ]
    )
    on_callie_list = bool(_CALLIE_PRODUCT_MANAGE_RE.search(evidence))
    if blob_facts.get("product_center_lookup_on_callie"):
        on_callie_list = True
    if not ids or not on_callie_list:
        return rows
    kept: List[Dict[str, Any]] = []
    for row in rows:
        text = " ".join(
            str(row.get(key) or "")
            for key in ("name", "expected", "actual", "reason")
        )
        miss = (not row.get("passed")) and bool(
            _WRONG_SYSTEM_MISS_RE.search(text) or any(pid in text for pid in ids)
        )
        if miss and any(pid in text or pid in evidence for pid in ids):
            continue
        kept.append(row)
    return kept


def remember_user_addresses(facts: Optional[Dict[str, Any]], text: str) -> Dict[str, Any]:
    out = dict(facts or {})
    for url in extract_urls(text or ""):
        if _ADMIN_ORDER_RE.search(url) or "wangXIang" in url:
            out["user_admin_order_url"] = url
        elif is_order_evidence_url(url) and not is_api_storefront_host(url):
            out["verified_frontend_url"] = url
            out["verified_frontend_source"] = "user"
    return remember_order_need(out, text)


def remember_case_detail(
    facts: Optional[Dict[str, Any]], command: str, output: str
) -> Dict[str, Any]:
    out = dict(facts or {})
    blob = f"{command or ''}\n{output or ''}"
    if not re.search(r"(?i)get_testcase_detail|get_case_detail", command or ""):
        return out
    cid = case_id_from_text(blob)
    if cid:
        out["current_case_id"] = cid
    out["current_case_detail"] = (output or "")[:4000]
    return remember_order_need(out, blob)


def ensure_verified_addresses(facts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """前台只接受环境/发现里已验证、且不是接口主机的地址。"""
    out = dict(facts or {})
    if str(out.get("verified_frontend_url") or "").strip():
        if is_api_storefront_host(str(out.get("verified_frontend_url"))):
            out.pop("verified_frontend_url", None)
        else:
            return out
    try:
        from orchestrator_integration.goal_artifacts import pick_frontend_url

        picked = str(pick_frontend_url({}, out) or "").strip()
    except Exception:
        picked = ""
    if picked and not is_api_storefront_host(picked):
        out["verified_frontend_url"] = picked.split("?")[0]
        out.setdefault("verified_frontend_source", "env_or_discovery")
    return out


def remember_navigation_outcome(
    facts: Optional[Dict[str, Any]], command: str, output: str
) -> Dict[str, Any]:
    out = ensure_verified_addresses(remember_case_detail(facts, command, output))
    blob = f"{command or ''}\n{output or ''}"
    out = remember_product_admin_url(out, blob)
    urls = extract_urls(blob)
    failed = "404" in (output or "") or "Not Found" in (output or "")
    hosts = [
        str(x)
        for x in (out.get("failed_order_hosts") or [])
        if str(x).strip()
    ]
    if failed:
        for url in urls:
            if is_order_evidence_url(url) or is_api_storefront_host(url):
                host = _host(url)
                if host and host not in hosts:
                    hosts.append(host)
                out["last_failed_order_url"] = url
        if hosts:
            out["failed_order_hosts"] = hosts[-12:]
    # 预览跳转后的非接口地址，可作为已验证前台
    for url in urls:
        host = _host(url)
        if (
            host
            and not is_api_storefront_host(host)
            and "goods-preview" not in url
            and "/public/" not in url
            and re.search(r"(?i)callie\.cc|storefront|/my-order", url)
            and "404" not in (output or "")
        ):
            out.setdefault("verified_frontend_url", url.split("?")[0])
            out.setdefault("verified_frontend_source", "preview_or_page")
    ids = [
        str(x).strip()
        for x in (out.get("product_center_ids") or [])
        if str(x).strip()
    ]
    if (
        ids
        and _CALLIE_PRODUCT_MANAGE_RE.search(blob)
        and any(pid in blob for pid in ids)
        and re.search(
            r"hitCount\s*[:=]?\s*0|没有找到匹配|\"total\"\s*:\s*0|total\s*0",
            blob,
            re.I,
        )
    ):
        out["product_center_lookup_on_callie"] = True
        out["last_case_evidence"] = blob[:400]
    return out


def allowed_order_urls(facts: Optional[Dict[str, Any]]) -> List[str]:
    blob = dict(facts or {})
    urls: List[str] = []
    for key in ("verified_frontend_url", "user_admin_order_url"):
        value = str(blob.get(key) or "").strip()
        if value and value not in urls:
            urls.append(value)
    return urls


def case_needs_order_evidence(facts: Optional[Dict[str, Any]]) -> bool:
    blob = dict(facts or {})
    if blob.get("case_needs_order_evidence"):
        return True
    detail = str(blob.get("current_case_detail") or "")
    goal = str(blob.get("goal") or "")
    return bool(_ORDER_NEED_RE.search(detail) or _ORDER_NEED_RE.search(goal))


def order_navigation_refusal(facts: Optional[Dict[str, Any]], command: str) -> str:
    """订单核对导航：拒绝未验证接口主机和已 404 的订单入口。"""
    blob = dict(facts or {})
    urls = extract_urls(command or "")
    if not urls:
        return ""
    failed = {str(x).lower() for x in (blob.get("failed_order_hosts") or [])}
    allowed = allowed_order_urls(blob)
    allowed_hosts = {_host(u) for u in allowed if _host(u)}
    for url in urls:
        host = _host(url)
        if not host:
            continue
        orderish = is_order_evidence_url(url) or bool(
            re.search(r"(?i)page\.goto|page\.request", command or "")
        )
        if not orderish and not is_api_storefront_host(host):
            continue
        if host in failed and (is_order_evidence_url(url) or is_api_storefront_host(host)):
            hint = "、".join(allowed) if allowed else "已验证前台或用户给出的后台订单地址"
            return (
                "order_host_failed: 该主机的订单入口已经 404，不能再作为订单入口。"
                f"请改用：{hint}。"
            )
        gotoish = bool(re.search(r"(?i)page\.(?:goto|request)", command or ""))
        if is_api_storefront_host(host) and gotoish and "/dpi/" not in url:
            if host not in allowed_hosts:
                hint = "、".join(allowed) if allowed else "环境配置、预览跳转后的前台，或用户给出的地址"
                return (
                    "unverified_order_host: nf-custom 接口主机不是订单前台，导航前已拒绝。"
                    f"请改用已验证前台：{hint}。"
                )
    return ""


def command_opens_allowed_order_page(
    facts: Optional[Dict[str, Any]], command: str
) -> bool:
    blob = ensure_verified_addresses(facts)
    urls = extract_urls(command or "")
    if not urls:
        return False
    if not any(is_order_evidence_url(url) for url in urls):
        return False
    allowed_hosts = {_host(u) for u in allowed_order_urls(blob)}
    user_admin = str(blob.get("user_admin_order_url") or "")
    for url in urls:
        if not is_order_evidence_url(url):
            continue
        host = _host(url)
        if host in {str(x).lower() for x in (blob.get("failed_order_hosts") or [])}:
            return False
        if is_api_storefront_host(host):
            return False
        if user_admin and (_host(user_admin) == host or url.startswith(user_admin.split("?")[0])):
            return True
        if host in allowed_hosts:
            return True
        # 用例需要订单证据时，允许该分支 callie-us 订单页；具体主机仍不能是接口主机
        if case_needs_order_evidence(blob) and re.search(r"(?i)callie-us-", host):
            return True
    return False


def module_has_remaining_cases(facts: Optional[Dict[str, Any]]) -> bool:
    blob = dict(facts or {})
    try:
        from orchestrator_integration.execute_flow_guard import (
            assess_module_case_coverage,
        )

        cov = assess_module_case_coverage(blob)
        if int(cov.get("listed") or 0) >= 2 and int(cov.get("remaining") or 0) > 0:
            return True
    except Exception:
        pass
    ledger = blob.get("execute_ledger") if isinstance(blob.get("execute_ledger"), dict) else {}
    pending = list((ledger or {}).get("pending_case_ids") or [])
    return len(pending) > 1


def record_case_assertion_failure(
    facts: Optional[Dict[str, Any]],
    *,
    command: str = "",
    assertions: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    out = dict(facts or {})
    cid = case_id_from_text(command) or str(out.get("current_case_id") or "")
    assertions = drop_wrong_system_product_miss(
        out, list(assertions or []), command=command
    )
    failed = [
        row
        for row in (assertions or [])
        if isinstance(row, dict) and not row.get("passed")
    ]
    results = [
        row for row in (out.get("case_results") or []) if isinstance(row, dict)
    ]
    if cid:
        results = [row for row in results if str(row.get("case_id")) != str(cid)]
        results.append(
            {
                "case_id": str(cid),
                "status": "failed",
                "assertions": failed[:6],
            }
        )
        out["case_results"] = results[-40:]
        try:
            from orchestrator_integration.execute_step_ledger import mark_case_completed

            out = mark_case_completed(out, cid)
        except Exception:
            pass
    if module_has_remaining_cases(out):
        blocker = out.get("unique_blocker") if isinstance(out.get("unique_blocker"), dict) else {}
        if str((blocker or {}).get("blocker_code") or "") == "assertion_failed":
            out.pop("unique_blocker", None)
        if str(out.get("halt_agent_loop_reason") or "") == "assertion_failed":
            out["halt_agent_loop"] = False
            out.pop("halt_agent_loop_reason", None)
        out["business_check_status"] = "failed"
        out["continue_after_case_failure"] = True
    return out


def module_should_continue_after_case_failure(facts: Optional[Dict[str, Any]]) -> bool:
    """模块还有未跑用例，或列表用例尚未全部有结论时，单条失败不能停整张任务。"""
    blob = dict(facts or {})
    if module_has_remaining_cases(blob):
        return True
    try:
        from orchestrator_integration.execute_flow_guard import (
            assess_module_case_coverage,
        )

        cov = assess_module_case_coverage(blob)
        if int(cov.get("listed") or 0) >= 2 and not cov.get("complete"):
            return True
    except Exception:
        pass
    return False


def format_case_checkpoint_brief(facts: Optional[Dict[str, Any]]) -> str:
    """续跑时给模型的当前用例检查点，不含整段会话历史。"""
    blob = ensure_verified_addresses(facts)
    hint = format_case_queue_hint(blob)
    lines = ["【执行检查点】"]
    goal = str(blob.get("goal") or "").strip()
    if goal:
        lines.append(f"- 目标={goal[:240]}")
    if hint:
        lines.append(hint)
    evidence = blob.get("last_case_evidence") or blob.get("last_refusal") or ""
    if evidence:
        lines.append("- 最近证据=" + str(evidence)[:240])
    lines.append("- 只根据本检查点继续当前用例，不要重新猜测前台主机")
    return "\n".join(lines)


def format_case_queue_hint(facts: Optional[Dict[str, Any]]) -> str:
    blob = ensure_verified_addresses(facts)
    ledger = blob.get("execute_ledger") if isinstance(blob.get("execute_ledger"), dict) else {}
    pending = list((ledger or {}).get("pending_case_ids") or [])
    current = str(blob.get("current_case_id") or (pending[0] if pending else "") or "")
    if not current and not pending:
        return ""
    lines = ["【当前用例队列】"]
    if current:
        lines.append(f"- 当前用例={current}")
    if pending:
        lines.append("- 待跑=" + ",".join(str(x) for x in pending[:8]))
    frontend = str(blob.get("verified_frontend_url") or "").strip()
    admin = str(blob.get("user_admin_order_url") or "").strip()
    if frontend:
        lines.append(f"- 已验证前台={frontend}")
    else:
        lines.append("- 已验证前台=尚未入账；禁止改用 nf-custom 接口主机当订单前台")
    if admin:
        lines.append(f"- 允许的后台订单地址={admin}")
    product_admin = str(blob.get("admin_url") or "").strip()
    product_ids = [
        str(x).strip()
        for x in (blob.get("product_center_ids") or [])
        if str(x).strip()
    ]
    if product_admin:
        lines.append(
            "- 商品中心后台="
            + product_admin.split("#")[0]
            + "#/goods-list"
        )
    if product_ids:
        lines.append(
            "- 商品中心商品号="
            + ",".join(product_ids[:8])
            + "；在商品中心列表或预览里查，不要用这套号去 callie product/manage 搜索"
        )
    failed = [str(x) for x in (blob.get("failed_order_hosts") or []) if str(x).strip()]
    if failed:
        lines.append("- 已 404 的订单主机=" + ",".join(failed[-6:]) + "；不要再打开")
    if case_needs_order_evidence(blob):
        lines.append("- 本用例需要订单或购物车证据，可打开已验证前台订单页或用户给出的后台订单地址")
    results = [row for row in (blob.get("case_results") or []) if isinstance(row, dict)]
    if results:
        bits = [
            f"{row.get('case_id')}={row.get('status')}"
            for row in results[-8:]
        ]
        lines.append("- 已有结论=" + "，".join(bits))
    lines.append("- 只提交当前用例的操作和断言，不要重新猜测前台主机")
    return "\n".join(lines)


def format_module_case_reply(facts: Optional[Dict[str, Any]]) -> str:
    blob = dict(facts or {})
    cid = str(blob.get("current_case_id") or "").strip()
    url = str(
        blob.get("last_failed_order_url")
        or blob.get("last_refused_url")
        or blob.get("verified_frontend_url")
        or ""
    ).strip()
    refused = str(blob.get("last_refusal") or "").strip()
    results = [row for row in (blob.get("case_results") or []) if isinstance(row, dict)]
    assertions = []
    if results:
        last = results[-1]
        cid = cid or str(last.get("case_id") or "")
        for row in last.get("assertions") or []:
            if isinstance(row, dict) and row.get("name"):
                assertions.append(str(row.get("name")))
    if not assertions:
        for row in blob.get("business_assertions") or []:
            if isinstance(row, dict) and row.get("passed") is False and row.get("name"):
                assertions.append(str(row.get("name")))
    ledger = blob.get("execute_ledger") if isinstance(blob.get("execute_ledger"), dict) else {}
    pending = list((ledger or {}).get("pending_case_ids") or [])
    parts = []
    if cid:
        parts.append(f"用例 {cid}")
    if url:
        outcome = "返回 404" if blob.get("last_failed_order_url") else "已记录"
        parts.append(f"实际访问 {url}，{outcome}")
    if refused:
        parts.append(f"门禁拒绝：{refused[:180]}")
    if assertions:
        parts.append("失败断言：" + "、".join(assertions[:6]))
    if pending:
        parts.append("下一条用例还会继续：" + "、".join(str(x) for x in pending[:6]))
    elif results:
        summary = "，".join(
            f"{row.get('case_id')}{'通过' if row.get('status') == 'passed' else '失败'}"
            for row in results
        )
        parts.append("用例结论：" + summary)
    return "。".join(parts) + ("。" if parts else "")
