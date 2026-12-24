"""商品预览入口：从商品行的预览动作取地址，失败后不再猜测路径。"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

_PREVIEW_ABS_RE = re.compile(
    r"(https?://[^\s\"'\\]*goods-preview\?id=(\d+)[^\s\"'\\]*)",
    re.I,
)
_PREVIEW_HASH_RE = re.compile(
    r"((?:https?://[^\s\"'\\]*)?#/goods-preview\?id=(\d+)[^\s\"'\\]*)",
    re.I,
)
_CALLIE_PREVIEW_RE = re.compile(
    r"(https?://[^\s\"'\\]*/product/index/tkid/[^\s\"'\\]*)",
    re.I,
)
_PREVIEW_TITLE_RE = re.compile(
    r"(?:^|\n)\s*TITLE\s*:\s*((?:商品)?预览)\s*$|"
    r"\"(?:title|page_title)\"\s*:\s*\"((?:商品)?预览)\"",
    re.I | re.M,
)
_PRODUCT_LIST_RE = re.compile(
    r"goods-list|admin/index\.html|product/manage",
    re.I,
)
_LOGIN_PAGE_URL_RE = re.compile(
    r"/login(?:/|$|\?|#)|#/login|/index/login",
    re.I,
)
_GOTO_RE = re.compile(r"page\.goto\(\s*['\"]([^'\"]+)['\"]", re.I)
_REQUEST_URL_RE = re.compile(
    r"page\.request\.(?:get|post|fetch|head)\(\s*['\"]([^'\"]+)['\"]",
    re.I,
)
# 入口失败：404 外亦认 403/502，避免误把网关错误当可继续猜域名
_FAILED_ENTRY_RE = re.compile(
    r"404|403|502|not found|forbidden|bad gateway|retryable=no|url_guess_forbidden",
    re.I,
)
_ADMIN_LIST_RE = re.compile(r"goods-list|admin/index\.html|product/manage", re.I)
_WORK_URL_RE = re.compile(
    r"(?:FINAL_URL|ACT_URL|page_url)\s*[:\"']+\s*(https?://[^\s\"'\\]+)",
    re.I,
)
# 商品中心后台主机：ps-local-test1.a.callie.cc 根路径是后台入口，不是前台猜测
_ADMIN_SITE_HOST_RE = re.compile(
    r"(?:^|://)(ps-[^/\s\"']+)",
    re.I,
)
# 臆造前台域名/路径：未走商品行「预览」时禁止 page.goto / page.request
# ps-* 商品中心后台不得因 callie.cc 且路径里没有 admin 就被当成前台
_STOREFRONT_GUESS_RE = re.compile(
    r"product-produce|custom-test-product|nf-custom|"
    r"(?:^|://)(?!ps-)[^/\s]*callie\.cc(?![^\s]*admin)|"
    r"/products?/|"
    r"storefront|shop\.example",
    re.I,
)
_ROW_PREVIEW_ACTION_RE = re.compile(
    r"goods_row_action|openGoodsRow|clickTableAction|"
    r"button\s*[:=]\s*['\"]?预览['\"]?",
    re.I,
)
_LOGIN_OR_ADMIN_RE = re.compile(
    r"loginWithPassword|loginAdminViaUC|/login|goods-list|admin/index\.html|"
    r"session_login|helpers\.login",
    re.I,
)
# 仅匹配真正的前台导航/探测；不要把 admin 脚本里的 evaluate(fetch('…nf-custom…')) 当成探店
_STOREFRONT_EXPLORE_RE = re.compile(
    r"page\.goto\s*\(|page\.request\.|PRODUCT_LINKS|"
    r"LANG\s*=\s*['\"]",
    re.I,
)

FORCED_ACTION_CLICK_ROW_PREVIEW = "click_row_preview"
FORCED_ACTION_ASSERT_PREVIEW = "assert_on_preview"
_PREVIEW_NAV_ACTIONS = frozenset(
    {FORCED_ACTION_CLICK_ROW_PREVIEW, FORCED_ACTION_ASSERT_PREVIEW}
)


def _preview_nav_locked(facts: Optional[Dict[str, Any]]) -> bool:
    """只有预览强制步或已记录的入口失败才锁导航。

    跑用例队首的 forced_next_action=execute_head 不是预览封锁。
    把它当成封锁时，已登录站点后台里的 page.goto 会被拒，
    并被改写成「回到商品列表点预览」。
    """
    blob = facts if isinstance(facts, dict) else {}
    if blob.get("navigation_guess_blocked"):
        return True
    forced = blob.get("forced_next_action")
    if not isinstance(forced, dict):
        return False
    return str(forced.get("action") or "") in _PREVIEW_NAV_ACTIONS


# 仅匹配前台控制台/宿主：callie-us-test… / callie-us.example；
# 勿匹配站点名 Callie-Us、key=callie_us（后台站点字段探测会误拒）
_STOREFRONT_CONSOLE_RE = re.compile(
    r"callie-us-[a-z0-9]|callie-us\.|panelboard|/index/login",
    re.I,
)
_PAGE_SESSION_LOST_RE = re.compile(
    r"page_session_lost|pages\s*=\s*about:blank|"
    r"PAGE_COUNT\s*[:=]\s*1\s*\n\s*about:blank|"
    r"open_tabs\s*=\s*about:blank|"
    r"bringToFront\s*目标页为\s*null",
    re.I,
)


def extract_preview_entry(text: str) -> Dict[str, str]:
    blob = text or ""
    match = _PREVIEW_ABS_RE.search(blob) or _PREVIEW_HASH_RE.search(blob)
    if match:
        return {
            "product_id": str(match.group(2)),
            "url": str(match.group(1)),
            "source": "row_preview",
        }
    callie = _CALLIE_PREVIEW_RE.search(blob)
    if not callie:
        return {}
    product = (
        re.search(r"(?:order_sn|product_id|[?&]id)\s*[=:：]?\s*(\d+)", blob, re.I)
        or re.search(r"来源\s*id\s*(\d+)", blob, re.I)
    )
    return {
        "product_id": product.group(1) if product else "",
        "url": str(callie.group(1)),
        "source": "row_preview",
    }


def looks_like_preview_page(
    text: str = "", *, url: str = "", title: str = ""
) -> bool:
    blob = "\n".join([text or "", url or "", title or ""])
    if extract_preview_entry(blob):
        return True
    if _CALLIE_PREVIEW_RE.search(blob) or "goods-preview?id=" in blob.lower():
        return True
    title_text = (title or "").strip()
    if title_text in {"预览", "商品预览"}:
        return True
    return bool(_PREVIEW_TITLE_RE.search(blob))


def current_page_url(facts: Optional[Dict[str, Any]]) -> str:
    fx = facts if isinstance(facts, dict) else {}
    active = fx.get("active_page") if isinstance(fx.get("active_page"), dict) else {}
    recovery = (
        fx.get("recovery_position")
        if isinstance(fx.get("recovery_position"), dict)
        else {}
    )
    disc = (
        fx.get("discovery_evidence")
        if isinstance(fx.get("discovery_evidence"), dict)
        else {}
    )
    for value in (
        (active or {}).get("url"),
        (recovery or {}).get("page_url"),
        disc.get("last_page_url"),
        fx.get("last_page_url"),
        fx.get("working_page_url"),
        ((fx.get("preview_entry") or {}) if isinstance(fx.get("preview_entry"), dict) else {}).get("url"),
    ):
        text = str(value or "").strip()
        if text:
            return text
    return ""


def preview_force_not_yet_on_list(facts: Optional[Dict[str, Any]]) -> bool:
    """登录页或尚未进入商品列表时，预览强制步还不适用。"""
    fx = facts if isinstance(facts, dict) else {}
    url = current_page_url(fx)
    if url:
        if _LOGIN_PAGE_URL_RE.search(url):
            return True
        if looks_like_preview_page(url=url):
            return False
        if _PRODUCT_LIST_RE.search(url):
            return False
        return True
    entry = fx.get("preview_entry") if isinstance(fx.get("preview_entry"), dict) else {}
    if (entry or {}).get("url"):
        return False
    disc = (
        fx.get("discovery_evidence")
        if isinstance(fx.get("discovery_evidence"), dict)
        else {}
    )
    last = str((disc or {}).get("last_page_url") or "")
    if last and _PRODUCT_LIST_RE.search(last):
        return False
    return True


def is_row_preview_action(command: str) -> bool:
    return bool(_ROW_PREVIEW_ACTION_RE.search(command or ""))


def build_forced_click_preview(product_id: str = "") -> Dict[str, Any]:
    pid = str(product_id or "").strip() or "<商品ID>"
    hint = (
        f'helpers.openGoodsRow(page, {{tab: "常规品", keyword: "{pid}", button: "预览"}})'
        " 或 browser_plan action=goods_row_action（tab=常规品，keyword=商品ID，button=预览）"
    )
    return {
        "action": FORCED_ACTION_CLICK_ROW_PREVIEW,
        "product_id": "" if pid == "<商品ID>" else pid,
        "url_guess_forbidden": True,
        "task_retryable": True,
        "command_hint": hint,
        "message": (
            "运行时强制下一步：下一调用必须点商品行「预览」（task_retryable=yes）。"
            "禁止再 page.goto / page.request.get 猜测前台 URL（url_guess_forbidden=yes）。"
            f"请执行：{hint}。"
        ),
    }


def build_forced_assert_preview(entry: Dict[str, str]) -> Dict[str, Any]:
    pid = str((entry or {}).get("product_id") or "").strip() or "<商品ID>"
    url = str((entry or {}).get("url") or "").strip()
    # 示例不得用可解析且 passed=true 的 assertions JSON（会污染 SCRIPT_AUDIT）
    hint = (
        "context.pages() 中 bringToFront 含 goods-preview?id="
        + pid
        + " 的标签页，读取预览态并 assert："
        "console 输出 assertions 数组（name=preview_product_id，"
        "expected/actual 填实测商品 ID，passed 按结果）；"
        "禁止照抄提示里的示例对象。"
    )
    return {
        "action": FORCED_ACTION_ASSERT_PREVIEW,
        "product_id": "" if pid == "<商品ID>" else pid,
        "url": url,
        "url_guess_forbidden": True,
        "task_retryable": True,
        "command_hint": hint,
        "message": (
            "预览页已打开"
            + (f"（{url}）" if url else f"（id={pid}）")
            + "。当前若只做预览断言，下一脚本留在该 goods-preview 标签；"
            "用例需要订单、购物车或后台订单证据时，可以打开已入账前台或用户给出的后台订单地址；"
            "禁止把 missing_evidence 当成停机理由（task_retryable=yes）。"
            f"请执行：{hint}。"
        ),
    }


_BACKEND_AFTER_LOGIN_RE = re.compile(r"panelboard|product/manage", re.I)
_CAPTCHA_ABSENT_ON_PAGE_RE = re.compile(
    r"没有验证码|无验证码|no captcha(?: images)?|"
    r"captcha_images\"?\s*:\s*0|"
    r"\"captcha_required\"\s*:\s*false",
    re.I,
)
_CAPTCHA_STILL_ON_PAGE_RE = re.compile(
    r"请输入验证码|请填写验证码|验证码错误|验证码不正确|"
    r"captcha错误|captcha\s*error|"
    r"\"captcha_required\"\s*:\s*true|"
    r"\"captcha_images\"\s*:\s*[1-9]|"
    r"/captcha|captcha_crop|login_captcha|captcha_now_region",
    re.I,
)


def _left_login_backend_without_captcha(blob: str) -> bool:
    """已离开登录页，停在 panelboard / product/manage，且页面没有验证码。"""
    text = blob or ""
    if _LOGIN_PAGE_URL_RE.search(text):
        return False
    if not _BACKEND_AFTER_LOGIN_RE.search(text):
        return False
    if _CAPTCHA_ABSENT_ON_PAGE_RE.search(text):
        return True
    if _CAPTCHA_STILL_ON_PAGE_RE.search(text):
        return False
    return True


def _clear_stale_entry_halts(facts: Dict[str, Any]) -> Dict[str, Any]:
    """预览已打开或前台已过登录时，清掉会误停 astream 的粘滞阻塞。"""
    out = dict(facts or {})
    out.pop("captcha_wait", None)
    ub = out.get("unique_blocker") if isinstance(out.get("unique_blocker"), dict) else {}
    code = str((ub or {}).get("blocker_code") or "")
    if code in {
        "waiting_user_captcha",
        "missing_evidence",
        "evidence_gate_failed",
    }:
        out.pop("unique_blocker", None)
    if str(out.get("halt_agent_loop_reason") or "") in {
        "waiting_user_captcha",
        "missing_evidence",
        "evidence_gate_failed",
    } or code in {
        "waiting_user_captcha",
        "missing_evidence",
        "evidence_gate_failed",
    }:
        out["halt_agent_loop"] = False
        out.pop("halt_agent_loop_reason", None)
    return out


def should_skip_astream_halt(
    *,
    halt_flag: bool,
    halt_reason: str = "",
    blocker_code: str = "",
    facts: Optional[Dict[str, Any]] = None,
) -> bool:
    """缺证据不得掐断 astream；degraded_draft 仅在有预览工作页时放行。

    返回 True 表示应清掉本次 halt，让 agent 同轮续采，避免「继续」一步变 awaiting_approval。
    """
    if not halt_flag:
        return False
    reason = str(halt_reason or "")
    code = str(blocker_code or "")
    evidence_gap = {
        "missing_evidence",
        "evidence_gate_failed",
        "module_case_coverage_incomplete",
    }
    if reason in evidence_gap or code in evidence_gap:
        return True
    fx = facts if isinstance(facts, dict) else {}
    # 上轮 acceptance_failed 粘滞：本轮已有 browser 断言通过 → 勿一步后硬停 awaiting_approval
    if reason == "acceptance_failed" or code == "acceptance_failed":
        if str(fx.get("business_check_status") or "").strip().lower() == "passed":
            return True
        if str(fx.get("tool_execution_status") or "") == "succeeded" and (
            fx.get("business_assertions")
            or str(fx.get("business_check_reason") or "") == "assertions_passed"
        ):
            return True
    # sticky assertion_failed：无真实失败断言 / 已切 playwright / 无执行器 → 勿硬停
    if reason == "assertion_failed" or code == "assertion_failed":
        try:
            from orchestrator_integration.case_run_facts import (
                module_has_remaining_cases,
            )

            if module_has_remaining_cases(fx):
                return True
        except Exception:
            pass
        if fx.get("platform_executor_unavailable"):
            return True
        if str((fx.get("executor_channel") or "")).lower() == "playwright":
            return True
        ub = fx.get("unique_blocker") if isinstance(fx.get("unique_blocker"), dict) else {}
        assertions = ub.get("assertions") if isinstance(ub, dict) else None
        if not assertions:
            # 无断言列表：多为误分类粘滞（如「没有可用的执行器」）
            return True
    draftish = {"degraded_draft", "draft_human_handoff"}
    if reason not in draftish and code not in draftish:
        return False
    pe = fx.get("preview_entry")
    forced = fx.get("forced_next_action")
    has_preview = (isinstance(pe, dict) and pe.get("url")) or (
        isinstance(forced, dict)
        and str(forced.get("action") or "")
        in {"assert_on_preview", "click_row_preview"}
    )
    return bool(has_preview)


def _preview_entry_host(facts: Dict[str, Any]) -> str:
    entry = facts.get("preview_entry") if isinstance(facts.get("preview_entry"), dict) else {}
    url = str((entry or {}).get("url") or "").strip()
    if not url:
        return ""
    try:
        from urllib.parse import urlparse

        return (urlparse(url).netloc or "").lower()
    except Exception:
        return ""


def _looks_like_storefront_guess(text: str) -> bool:
    """前台猜测：ps-* 商品中心后台主机即使分支名含 product-produce 也不算。"""
    blob = text or ""
    if not blob:
        return False
    if _ADMIN_SITE_HOST_RE.search(blob) and not re.search(
        r"(?:^|://)(?!ps-)[^/\s]*callie\.cc|nf-custom|storefront|shop\.example",
        blob,
        re.I,
    ):
        return False
    return bool(_STOREFRONT_GUESS_RE.search(blob))


def _is_goods_center_admin_url(url: str) -> bool:
    """商品中心后台：ps-* 根路径或 /public/admin|custom，不是销售站前台。"""
    text = url or ""
    if not _ADMIN_SITE_HOST_RE.search(text):
        return False
    try:
        from urllib.parse import urlparse

        parsed = urlparse(text if "://" in text else "https://" + text)
        path = parsed.path or "/"
    except Exception:
        path = "/"
    if path in {"", "/"}:
        return True
    return bool(re.search(r"/public/(?:admin|custom)(?:/|$)", path, re.I))


def _allowed_goto(url: str, facts: Dict[str, Any]) -> bool:
    entry = facts.get("preview_entry") if isinstance(facts.get("preview_entry"), dict) else {}
    product_id = str((entry or {}).get("product_id") or "")
    text = url or ""
    if product_id and "goods-preview" in text and f"id={product_id}" in text:
        return True
    if _ADMIN_LIST_RE.search(text):
        return True
    if _is_goods_center_admin_url(text):
        return True
    # 已知预览入口同主机：允许根路径 / public/admin / public/custom，禁止臆造异域前台
    entry_host = _preview_entry_host(facts)
    if entry_host and not _STOREFRONT_CONSOLE_RE.search(text):
        try:
            from urllib.parse import urlparse

            parsed = urlparse(text)
            host = (parsed.netloc or "").lower()
            path = parsed.path or "/"
        except Exception:
            host, path = "", "/"
        if host and host == entry_host:
            if path in {"", "/"}:
                return True
            if re.search(r"/public/(?:admin|custom)/", path, re.I):
                return True
    return False


def _extract_probe_urls(command: str) -> List[str]:
    urls = list(_GOTO_RE.findall(command or ""))
    urls.extend(_REQUEST_URL_RE.findall(command or ""))
    return list(dict.fromkeys(urls))


def _is_forbidden_preview_probe(url: str, facts: Dict[str, Any]) -> bool:
    """预览步白名单：商品列表 / 已知 goods-preview / 同域安全路径；封锁中禁异域猜探。"""
    if _allowed_goto(url, facts):
        return False
    if _preview_nav_locked(facts):
        return True
    if "goods-preview" in (url or ""):
        entry = facts.get("preview_entry") if isinstance(facts.get("preview_entry"), dict) else {}
        if not entry:
            return bool(_looks_like_storefront_guess(url or ""))
        return True
    return bool(_looks_like_storefront_guess(url or ""))


def _is_login_or_admin_script(command: str) -> bool:
    return bool(_LOGIN_OR_ADMIN_RE.search(command or ""))


def _looks_like_storefront_explore(
    command: str, facts: Optional[Dict[str, Any]] = None
) -> bool:
    """是否像在乱探前台：需有 goto/request/PRODUCT_LINKS，且不是纯后台列表操作。"""
    cmd = command or ""
    if not _STOREFRONT_EXPLORE_RE.search(cmd):
        return False
    probes = _extract_probe_urls(cmd)
    # 探测 URL 全部落在已知入口同域白名单 → 不是异域猜探
    if probes and facts is not None:
        if all(not _is_forbidden_preview_probe(u, facts) for u in probes):
            if not _STOREFRONT_CONSOLE_RE.search(cmd):
                return False
    # 商品列表 / admin 操作（多语言弹窗、业务 API）不算前台探索
    if _ADMIN_LIST_RE.search(cmd) and not _STOREFRONT_CONSOLE_RE.search(cmd):
        if not probes:
            return False
        # 仅当脚本还 goto/request 了非白名单前台 URL 时才算探索
        return any(
            _looks_like_storefront_guess(u or "") and not _ADMIN_LIST_RE.search(u or "")
            for u in probes
        )
    return True


def _is_admin_or_list_work(command: str) -> bool:
    """后台商品列表 / 登录 admin，可与预览标签并存。"""
    cmd = command or ""
    if _STOREFRONT_CONSOLE_RE.search(cmd):
        return False
    return bool(_LOGIN_OR_ADMIN_RE.search(cmd) or _ADMIN_LIST_RE.search(cmd))


def _refusal_message(facts: Dict[str, Any]) -> str:
    forced = (
        facts.get("forced_next_action")
        if isinstance(facts.get("forced_next_action"), dict)
        else {}
    )
    hint = str((forced or {}).get("command_hint") or "").strip()
    if not hint:
        hint = build_forced_click_preview(
            str((facts.get("preview_entry") or {}).get("product_id") or "")
        )["command_hint"]
    entry = facts.get("preview_entry") if isinstance(facts.get("preview_entry"), dict) else {}
    prefix = ""
    if entry:
        prefix = (
            "page_not_found: 已有商品 "
            + str(entry.get("product_id") or "")
            + " 的预览入口 "
            + str(entry.get("url") or "")
            + "。"
        )
    else:
        prefix = "page_not_found: 上一个入口已失败。"
    return (
        prefix
        + "禁止再猜测前台域名或路径（url_guess_forbidden=yes），"
        + "含 page.goto 与 page.request.get/API 探测。"
        + "这不是整任务不可重试（task_retryable=yes）。"
        + "下一调用必须回到商品列表点击「预览」："
        + hint
        + "。"
    )


def _downgrade_assert_preview_to_row_click(facts: Dict[str, Any]) -> Dict[str, Any]:
    """预览标签已丢：assert_on_preview → click_row_preview，须重新点行预览。"""
    out = dict(facts or {})
    forced = (
        out.get("forced_next_action")
        if isinstance(out.get("forced_next_action"), dict)
        else {}
    )
    if str((forced or {}).get("action") or "") != FORCED_ACTION_ASSERT_PREVIEW:
        return out
    product_id = str(
        (forced or {}).get("product_id")
        or ((out.get("preview_entry") or {}).get("product_id") if isinstance(out.get("preview_entry"), dict) else "")
        or ((out.get("recovery_position") or {}).get("product_id") if isinstance(out.get("recovery_position"), dict) else "")
        or ""
    )
    new_forced = build_forced_click_preview(product_id)
    out["forced_next_action"] = new_forced
    out["navigation_guess_blocked"] = {
        "reason": "preview_tab_lost",
        "recovery": new_forced["message"],
        "url_guess_forbidden": True,
        "task_retryable": True,
    }
    rp = dict(out.get("recovery_position") or {})
    rp["reason"] = "preview_tab_lost"
    rp["forced_action"] = FORCED_ACTION_CLICK_ROW_PREVIEW
    rp["page_url"] = ""
    if product_id:
        rp["product_id"] = product_id
    out["recovery_position"] = rp
    return out


def preview_force_skill_refusal(
    facts: Optional[Dict[str, Any]],
    skill_name: Optional[str],
    command: str = "",
) -> str:
    """预览强制步未完成时：禁止改用 api-automation / playwright-cli 等绕开门禁。

    历史卡点：navigation_refusal 只拦 playwright-skill 持久会话；模型改走
    playwright-cli / api-automation 后仍会弹「确认写入」并中断，偏离 goods-preview 断言。
    """
    facts = facts if isinstance(facts, dict) else {}
    forced = (
        facts.get("forced_next_action")
        if isinstance(facts.get("forced_next_action"), dict)
        else {}
    )
    entry = (
        facts.get("preview_entry")
        if isinstance(facts.get("preview_entry"), dict)
        else {}
    )
    action = str((forced or {}).get("action") or "")
    if action not in {
        FORCED_ACTION_ASSERT_PREVIEW,
        FORCED_ACTION_CLICK_ROW_PREVIEW,
    }:
        return ""
    if preview_force_not_yet_on_list(facts):
        return ""
    name = (skill_name or "").strip().lower()
    if name in {"", "playwright-skill"}:
        # 浏览器主路径：细粒度仍由 navigation_refusal 处理
        if name == "playwright-skill":
            return navigation_refusal(facts, command or "")
        return ""
    msg = str((forced or {}).get("message") or "").strip()
    if not msg and entry:
        msg = str(build_forced_assert_preview(entry).get("message") or "")
    if not msg:
        msg = (
            "预览强制步未完成：下一调用必须用 playwright-skill "
            "在 goods-preview 断言或点行「预览」。"
        )
    return (
        f"page_not_found: {msg} "
        f"禁止改用 skill={name}（含 playwright-cli / api-automation / 前台探测）；"
        "请立即用 playwright-skill 执行上述强制步，勿弹写入确认。"
    )


def navigation_refusal(facts: Dict[str, Any], command: str) -> str:
    """强制点预览期间：拒绝非法 page.goto / page.request 与前台探索脚本。"""
    facts = facts or {}
    cmd = command or ""
    try:
        from orchestrator_integration.case_run_facts import (
            command_opens_allowed_order_page,
            ensure_verified_addresses,
            order_navigation_refusal,
        )

        facts = ensure_verified_addresses(facts)
        order_refusal = order_navigation_refusal(facts, cmd)
        if order_refusal:
            return order_refusal
        if command_opens_allowed_order_page(facts, cmd):
            return ""
    except Exception:
        pass
    forced = (
        facts.get("forced_next_action")
        if isinstance(facts.get("forced_next_action"), dict)
        else {}
    )
    entry = facts.get("preview_entry") if isinstance(facts.get("preview_entry"), dict) else {}
    blocked = _preview_nav_locked(facts)
    probes = _extract_probe_urls(cmd)
    rejected = [url for url in probes if _is_forbidden_preview_probe(url, facts)]

    # 会话丢失 / 预览标签已丢：允许补登、点行预览、重开 goods-preview
    if str((forced or {}).get("action") or "") in {
        FORCED_ACTION_ASSERT_PREVIEW,
        FORCED_ACTION_CLICK_ROW_PREVIEW,
    }:
        if is_row_preview_action(cmd) or _is_login_or_admin_script(cmd):
            if not rejected and not _STOREFRONT_CONSOLE_RE.search(cmd):
                return ""
        if "goods-preview" in cmd and not rejected:
            return ""

    # 预览已打开：纯预览断言不得改去无关前台；订单核对地址已在上方放行
    if entry and _STOREFRONT_CONSOLE_RE.search(cmd) and "goods-preview" not in cmd:
        allowed = []
        try:
            from orchestrator_integration.case_run_facts import allowed_order_urls

            allowed = allowed_order_urls(facts)
        except Exception:
            allowed = []
        allow_bit = ("可改用：" + "、".join(allowed) + "。") if allowed else (
            "若本用例要核对订单，先入账已验证前台或用户给出的后台订单地址。"
        )
        return (
            "page_not_found: 当前缺的是预览页证据，这条地址不是本步的预览页。"
            + allow_bit
            + "不要打开无关前台。"
        )

    if is_row_preview_action(cmd):
        return _refusal_message(facts) if rejected else ""

    if str((forced or {}).get("action") or "") == FORCED_ACTION_ASSERT_PREVIEW:
        if "goods-preview" in cmd or "assertions" in cmd.lower():
            return ""
        # 预览标签已开：仍允许后台 goods-list / admin 继续（多语言等）；只拦前台控制台与非法探测
        if _STOREFRONT_CONSOLE_RE.search(cmd):
            return "page_not_found: " + str(forced.get("message") or "")
        if _is_admin_or_list_work(cmd) and not rejected:
            return ""
        if rejected or _looks_like_storefront_explore(cmd, facts):
            return "page_not_found: " + str(forced.get("message") or "")
        return ""

    if _is_login_or_admin_script(cmd) and not rejected:
        # 预览已开时，前台 login 脚本不算合法 admin
        if entry and _STOREFRONT_CONSOLE_RE.search(cmd):
            return "page_not_found: " + build_forced_assert_preview(entry)["message"]
        return ""

    if rejected:
        return _refusal_message(facts)

    if blocked and _looks_like_storefront_explore(cmd, facts):
        if str((forced or {}).get("action") or "") == FORCED_ACTION_ASSERT_PREVIEW:
            return "page_not_found: " + str(forced.get("message") or "")
        return _refusal_message(facts)

    return ""


def absorb_navigation_facts(
    facts: Dict[str, Any],
    command: str,
    output: str,
    *,
    stage: str = "",
) -> Dict[str, Any]:
    facts = dict(facts or {})
    try:
        from orchestrator_integration.case_run_facts import remember_navigation_outcome

        facts = remember_navigation_outcome(facts, command or "", output or "")
    except Exception:
        pass
    blob = f"{command or ''}\n{output or ''}"
    iframe_row = re.search(
        r"iframe[^\n]{0,80}product/manage[^\n]{0,200}预览|"
        r"product/manage[^\n]{0,120}iframe[^\n]{0,200}预览|"
        r"iframe[^\n]{0,200}预览",
        blob,
        re.I,
    )
    if iframe_row:
        facts["observed_iframe_rows"] = {
            "frame": "product/manage",
            "has_preview": True,
            "snippet": iframe_row.group(0)[:240],
        }
    # 预览标签已丢（blank / bringToFront null）：降级为再点行预览，禁止粘滞「预览页已打开」
    tab_lost_downgraded = False
    if _PAGE_SESSION_LOST_RE.search(output or ""):
        # 仅认 open_tabs/行首 URL 上的存活预览标签；忽略「预览页已打开（url）」提示复述
        live_preview = bool(
            re.search(
                r"(?:open_tabs|pages\s*=)[^\n]*(?:goods-preview\?id=|/product/index/tkid/)",
                output or "",
                re.I,
            )
            or re.search(
                r"(?m)^(?:https?://\S*)?#?/?(?:[^\s]*?)(?:goods-preview\?id=|/product/index/tkid/)",
                output or "",
                re.I,
            )
        )
        if not live_preview:
            facts = _downgrade_assert_preview_to_row_click(facts)
            tab_lost_downgraded = True
    # 失败提示里常复述旧 goods-preview URL；标签已丢时不得据此重新 sticky assert
    entry = None if tab_lost_downgraded else extract_preview_entry(blob)
    if entry:
        facts["preview_entry"] = entry
        facts.pop("navigation_guess_blocked", None)
        facts["forced_next_action"] = build_forced_assert_preview(entry)
        facts["active_page"] = {
            "url": entry.get("url") or "",
            "product_id": entry.get("product_id") or "",
            "source": "goods_preview_tab",
        }
        facts["recovery_position"] = {
            "stage": stage,
            "page_url": entry.get("url") or "",
            "product_id": entry.get("product_id") or "",
            "reason": "",
            "forced_action": FORCED_ACTION_ASSERT_PREVIEW,
        }
        # 已离开登录页并进入后台/预览时，才清 captcha 与 missing_evidence 误停
        if (
            re.search(
                r"panelboard|product/manage|/product/index/tkid/|"
                r"hasForm\"?\s*:\s*false|控制台 hot",
                blob,
                re.I,
            )
            and not _LOGIN_PAGE_URL_RE.search(blob)
        ) or _left_login_backend_without_captcha(blob):
            facts = _clear_stale_entry_halts(facts)
        return facts
    work = _WORK_URL_RE.search(blob)
    if work and re.search(
        r"stdGoods|goods-preview|/custom/|/product/index/tkid/",
        work.group(1),
        re.I,
    ):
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
    probe_urls = _extract_probe_urls(command or "")
    probed = bool(probe_urls)
    storefrontish = bool(
        any(_looks_like_storefront_guess(u) for u in probe_urls)
        or (not probe_urls and _looks_like_storefront_guess(command or ""))
    )
    already_blocked = bool(
        facts.get("navigation_guess_blocked") or facts.get("forced_next_action")
    )
    # goto/request 失败：前台猜测、已封锁、或非白名单 URL → 设 forced
    should_block = bool(
        probed
        and _FAILED_ENTRY_RE.search(output or "")
        and (
            storefrontish
            or already_blocked
            or any(not _allowed_goto(u, facts) for u in probe_urls)
        )
    )
    if should_block:
        product_id = str((facts.get("preview_entry") or {}).get("product_id") or "")
        if not product_id:
            m_id = re.search(r"[?&]id=(\d+)", command or "") or re.search(
                r"[?&]id=(\d+)", output or ""
            )
            if m_id:
                product_id = m_id.group(1)
        forced = build_forced_click_preview(product_id)
        facts["navigation_guess_blocked"] = {
            "reason": "entry_not_found",
            "recovery": forced["message"],
            "url_guess_forbidden": True,
            "task_retryable": True,
        }
        facts["forced_next_action"] = forced
        facts["recovery_position"] = {
            "stage": stage,
            "page_url": "",
            "product_id": product_id,
            "reason": "entry_not_found",
            "forced_action": FORCED_ACTION_CLICK_ROW_PREVIEW,
        }
    # 已在商品管理或 panelboard、且没有验证码时，不必先抽出预览页再清验证码等待
    if _left_login_backend_without_captcha(blob):
        facts = _clear_stale_entry_halts(facts)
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


def navigation_notice(output: str, facts: Optional[Dict[str, Any]] = None) -> str:
    if not _FAILED_ENTRY_RE.search(output or ""):
        return ""
    if "goods-preview?id=" in (output or "") or "/product/index/tkid/" in (output or ""):
        return ""
    product_id = ""
    if isinstance(facts, dict):
        product_id = str(
            ((facts.get("forced_next_action") or {}).get("product_id"))
            or ((facts.get("preview_entry") or {}).get("product_id"))
            or ((facts.get("recovery_position") or {}).get("product_id"))
            or ""
        )
    forced = build_forced_click_preview(product_id)
    return (
        "入口探测失败：禁止再猜测前台 URL（url_guess_forbidden=yes），"
        "含 page.goto 与 page.request.get。"
        "这不是整任务不可重试（task_retryable=yes）。"
        "下一调用必须回到商品列表，在已找到的商品行上点击「预览」："
        + str(forced["command_hint"])
        + "。禁止臆造域名探测。"
    )


def forced_preview_next_notice(facts: Optional[Dict[str, Any]]) -> str:
    """blocked 后由运行时强制下一步文案（写入 runtime_notices / resume hint）。"""
    facts = facts or {}
    forced = facts.get("forced_next_action")
    if not isinstance(forced, dict):
        return ""
    if str(forced.get("action") or "") not in {
        FORCED_ACTION_CLICK_ROW_PREVIEW,
        FORCED_ACTION_ASSERT_PREVIEW,
    }:
        return ""
    return str(forced.get("message") or "").strip()


def apply_forced_preview_on_resume(facts: Dict[str, Any]) -> Dict[str, Any]:
    """续跑时保留 forced_next，并把强制点预览写入 resume_plan.hint。"""
    out = dict(facts or {})
    note = forced_preview_next_notice(out)
    if not note:
        return out
    # 续跑清粘滞不得清掉入口封锁
    if not out.get("navigation_guess_blocked"):
        forced = out.get("forced_next_action")
        if isinstance(forced, dict):
            out["navigation_guess_blocked"] = {
                "reason": "entry_not_found",
                "recovery": note,
                "url_guess_forbidden": True,
                "task_retryable": True,
            }
    rp = dict(out.get("resume_plan") or {})
    prior_hint = str(rp.get("hint") or "").strip()
    if note not in prior_hint:
        rp["hint"] = (note + (" " + prior_hint if prior_hint else "")).strip()
    rp["forced_next_action"] = dict(out.get("forced_next_action") or {})
    rp["url_guess_forbidden"] = True
    out["resume_plan"] = rp
    return out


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
    try:
        from orchestrator_integration.case_run_facts import (
            drop_wrong_system_product_miss,
        )

        assertions = drop_wrong_system_product_miss(facts, assertions)
    except Exception:
        assertions = list(assertions or [])
    judged_failed = [
        row
        for row in assertions
        if row.get("expected") not in (None, "") and not row.get("passed")
    ]
    facts["tool_execution_status"] = tool_label
    if business_passed:
        facts["business_check_status"] = "passed"
        # 同轮后续断言已通过：清掉早先失败/缺证据粘滞，避免 STREAM_END 仍 forced block
        _ub = (
            facts.get("unique_blocker")
            if isinstance(facts.get("unique_blocker"), dict)
            else {}
        )
        _sticky = {
            "assertion_failed",
            "missing_evidence",
            "evidence_gate_failed",
            # 上轮终验失败粘滞：本步已 assertions_passed，不得再掐 astream
            "acceptance_failed",
        }
        if str(_ub.get("blocker_code") or "") in _sticky:
            facts.pop("unique_blocker", None)
            if str(facts.get("halt_agent_loop_reason") or "") in _sticky:
                facts["halt_agent_loop"] = False
                facts.pop("halt_agent_loop_reason", None)
    elif judged_failed:
        facts["business_check_status"] = "failed"
    else:
        # 探索/无显式断言：允许从 sticky passed 降回 pending，避免 STREAM_END 假通过
        facts["business_check_status"] = "pending"
    facts["business_assertions"] = list(assertions or [])[:12]
    # 预览断言已通过：清掉 sticky assert_on_preview，避免后续后台操作被误拒
    preview_ok = any(
        str(row.get("name") or "") == "preview_product_id" and row.get("passed")
        for row in (assertions or [])
    )
    forced = facts.get("forced_next_action")
    if (
        preview_ok
        and isinstance(forced, dict)
        and str(forced.get("action") or "") == FORCED_ACTION_ASSERT_PREVIEW
    ):
        facts.pop("forced_next_action", None)
        rp = dict(facts.get("recovery_position") or {})
        if str(rp.get("forced_action") or "") == FORCED_ACTION_ASSERT_PREVIEW:
            rp["forced_action"] = ""
            rp["reason"] = ""
            facts["recovery_position"] = rp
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
