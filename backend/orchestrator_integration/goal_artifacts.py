"""目标业务产物：工具成功 ≠ 业务进展。

对「按 URL key / 分支查商品前台地址」类目标：
只有匹配到目标商品并得到非后台前台 URL，才算业务产物进展。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

_LOOKUP_GOAL_RE = re.compile(
    r"(前[台站](?:地址|链接|url)|商品前台|商品前站|storefront|pdp[_\s-]?url|"
    r"url[_\s-]?key|商品.?url.?key|根据.{0,12}url.?key|"
    r"找到该商品的前[台站]|前[台站]访问地址)",
    re.I,
)
_BRANCH_HOST_RE = re.compile(
    r"(?i)\b((?:[a-z0-9-]+-)?(?:test|dev|staging)[-a-z0-9]*\d*)\.(?:local\.)?bomiv\.com\b"
)
_WEB_RULE_RE = re.compile(
    r"(?i)(-web\.local\.bomiv\.com|前台(?:销售)?站|销售站域名|域名规则)"
)
_ADMIN_URL_RE = re.compile(
    r"(?i)(/_?site_?admin\w*|/admin\b|/backend\b|/manage\b|/cms\b|/dashboard\b|"
    r"/edit\b|product/edit|goods/edit|/goods/goods\.php|magento.?admin|wp-admin)",
)
_URL_KEY_RE = re.compile(
    r"(?i)(?:url[_\s-]?key|商品[_\s-]?key|key)\s*[=:：]\s*([A-Za-z0-9_\-./]+)"
)
_URL_KEY_BARE_RE = re.compile(
    r"(?i)url[_\s-]?key\s*[「\"']?([A-Za-z0-9_\-./]{3,})",
)
# 「长 slug 这是 mc 站点的 urlkey」口语标定
_URL_KEY_SPOKEN_RE = re.compile(
    r"(?i)([A-Za-z0-9][A-Za-z0-9_\-]{8,})\s*(?:这是|即为|就是).{0,24}url[_\s-]?key"
)


def is_product_frontend_lookup_goal(goal: str = "", facts: Optional[Dict[str, Any]] = None) -> bool:
    text = str(goal or "")
    facts = dict(facts or {})
    if not text:
        text = str(facts.get("goal") or "")
    plan = facts.get("task_plan") if isinstance(facts.get("task_plan"), dict) else {}
    if plan.get("goal"):
        text = f"{text}\n{plan.get('goal')}"
    deliverables = plan.get("deliverables") or facts.get("deliverables") or []
    if isinstance(deliverables, (list, tuple)):
        text = f"{text}\n" + "\n".join(str(x) for x in deliverables)
    return bool(_LOOKUP_GOAL_RE.search(text or ""))


def extract_target_url_key(goal: str = "", facts: Optional[Dict[str, Any]] = None) -> str:
    text = str(goal or "")
    facts = dict(facts or {})
    if facts.get("goal"):
        text = f"{text}\n{facts.get('goal')}"
    ids = facts.get("execution_ids") if isinstance(facts.get("execution_ids"), dict) else {}
    for key in ("url_key", "target_url_key", "product_url_key"):
        if ids.get(key):
            return str(ids.get(key)).strip()
        if facts.get(key):
            return str(facts.get(key)).strip()
    m = (
        _URL_KEY_RE.search(text or "")
        or _URL_KEY_BARE_RE.search(text or "")
        or _URL_KEY_SPOKEN_RE.search(text or "")
    )
    return (m.group(1).strip() if m else "")


def is_admin_url(url: str = "") -> bool:
    return bool(url and _ADMIN_URL_RE.search(url))


def extract_branch_token(goal: str = "", facts: Optional[Dict[str, Any]] = None) -> str:
    """从目标/facts 提取分支主机片段，如 mc-test-svg-cut-1110。"""
    text = str(goal or "")
    facts = dict(facts or {})
    if facts.get("goal"):
        text = f"{text}\n{facts.get('goal')}"
    disc = facts.get("discovery_evidence") if isinstance(facts.get("discovery_evidence"), dict) else {}
    blob = "\n".join(
        [
            text,
            str(facts.get("entry_url") or ""),
            str(facts.get("env_base_url") or ""),
            str(disc.get("last_page_url") or ""),
            " ".join(str(u) for u in (disc.get("urls") or [])[:8]),
        ]
    )
    m = _BRANCH_HOST_RE.search(blob)
    if not m:
        return ""
    host = m.group(1)
    # 去掉站点前缀销售名，保留 test-svg-cut-1110 一类分支核
    parts = host.split("-")
    for i, p in enumerate(parts):
        if p in {"test", "dev", "staging"} or re.match(r"test\d*$", p):
            return "-".join(parts[i:])
        if "test" in p and any(ch.isdigit() for ch in host):
            return "-".join(parts[i:])
    return host


def propose_storefront_candidate(
    goal: str = "", facts: Optional[Dict[str, Any]] = None
) -> str:
    """按已见 -web 主机 / 分支规则 + url_key 拼一个可核验候选（非后台）。"""
    facts = dict(facts or {})
    key = extract_target_url_key(goal, facts)
    if not key:
        return ""
    existing = pick_frontend_url({}, facts)
    if existing and key.lower() in existing.lower():
        return existing
    disc = facts.get("discovery_evidence") if isinstance(facts.get("discovery_evidence"), dict) else {}
    bag = "\n".join(
        [
            str(goal or ""),
            str(facts.get("goal") or ""),
            str(facts.get("entry_url") or ""),
            str(disc.get("last_page_url") or ""),
            " ".join(str(u) for u in (disc.get("urls") or [])[:20]),
            str(disc.get("frontend_url") or ""),
        ]
    )
    # 优先复用知识库/历史中的前台 -web 主机
    web_hosts = re.findall(
        r"(?i)https?://([a-z0-9.-]+-web\.local\.bomiv\.com)", bag
    )
    if web_hosts:
        return f"https://{web_hosts[0]}/{key}"
    # 从 MC 分支主机推导：mc-test-svg-cut-1110.local.bomiv.com
    # → 保留完整前缀拼 -web（站点名未知时仍给出单候选，禁止枚举）
    m = re.search(
        r"(?i)\b([a-z0-9-]+(?:test|dev|staging)[-a-z0-9]*)\.local\.bomiv\.com\b",
        bag,
    )
    if m:
        base = m.group(1)
        if base.endswith("-web"):
            return f"https://{base}.local.bomiv.com/{key}"
        return f"https://{base}-web.local.bomiv.com/{key}"
    branch = extract_branch_token(goal, facts)
    if branch:
        return f"https://{branch}-web.local.bomiv.com/{key}"
    return ""


def command_has_justified_storefront_goto(
    command: str = "", *, goal: str = "", facts: Optional[Dict[str, Any]] = None
) -> bool:
    """命令是否打开「含目标 url_key 的非后台」候选页（允许核验）。"""
    key = extract_target_url_key(goal, facts).lower()
    if not key:
        return False
    urls = re.findall(r"https?://[^\s'\"\\)]+", command or "")
    for u in urls:
        if is_admin_url(u):
            continue
        if key in u.lower():
            return True
    return False


def command_targets_admin(command: str = "") -> bool:
    cmd = command or ""
    if re.search(
        r"(?i)_site_admin|/admin\b|goods/goods\.php|left\.php|后台|登录页",
        cmd,
    ):
        return True
    for u in re.findall(r"https?://[^\s'\"\\)]+", cmd):
        if is_admin_url(u):
            return True
    return False


def pick_frontend_url(ids: Optional[Dict[str, Any]] = None, facts: Optional[Dict[str, Any]] = None) -> str:
    ids = dict(ids or {})
    facts = dict(facts or {})
    disc = facts.get("discovery_evidence") if isinstance(facts.get("discovery_evidence"), dict) else {}
    candidates = [
        ids.get("frontend_url"),
        ids.get("pdp_url"),
        ids.get("product_url"),
        facts.get("frontend_url"),
        facts.get("pdp_url"),
        facts.get("product_url"),
        disc.get("frontend_url"),
        disc.get("product_url"),
    ]
    for raw in candidates:
        url = str(raw or "").strip()
        if url.startswith("http") and not is_admin_url(url):
            return url
    return ""


def pick_matched_product(
    ids: Optional[Dict[str, Any]] = None, facts: Optional[Dict[str, Any]] = None
) -> Dict[str, str]:
    ids = dict(ids or {})
    facts = dict(facts or {})
    out = {
        "product_id": str(
            ids.get("matched_product_id")
            or ids.get("product_id")
            or facts.get("matched_product_id")
            or ""
        ).strip(),
        "url_key": str(
            ids.get("matched_url_key")
            or ids.get("url_key")
            or facts.get("matched_url_key")
            or ""
        ).strip(),
        "name": str(ids.get("product_name") or facts.get("product_name") or "").strip(),
    }
    return {k: v for k, v in out.items() if v}


def url_key_matches(target_key: str, *, url: str = "", matched: Optional[Dict[str, str]] = None) -> bool:
    key = (target_key or "").strip().lower()
    if not key:
        return True
    matched = dict(matched or {})
    blob = " ".join(
        [
            url or "",
            matched.get("url_key") or "",
            matched.get("product_id") or "",
            matched.get("name") or "",
        ]
    ).lower()
    return key in blob


def evaluate_lookup_artifacts(
    *,
    goal: str = "",
    facts: Optional[Dict[str, Any]] = None,
    ids: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """返回业务产物视图：工具 ok 不进入本结构的 completed。"""
    facts = dict(facts or {})
    ids = dict(ids or {})
    lookup = is_product_frontend_lookup_goal(goal, facts)
    target_key = extract_target_url_key(goal, facts)
    frontend_url = pick_frontend_url(ids, facts)
    matched = pick_matched_product(ids, facts)
    matched_ok = bool(matched) and url_key_matches(
        target_key, url=frontend_url, matched=matched
    )
    frontend_ok = bool(frontend_url) and not is_admin_url(frontend_url)
    if lookup and target_key and frontend_ok and not matched_ok:
        # 有前台 URL 但无法证明与目标 url_key 相关 → 不算完成
        frontend_ok = frontend_ok and (target_key.lower() in frontend_url.lower())
        matched_ok = frontend_ok
    complete = (not lookup) or (frontend_ok and (matched_ok or not target_key))
    return {
        "lookup_goal": lookup,
        "target_url_key": target_key,
        "matched_product": matched,
        "frontend_url": frontend_url,
        "frontend_ok": frontend_ok,
        "matched_ok": matched_ok or (frontend_ok and not target_key),
        "complete": complete,
        "status": (
            "complete"
            if complete and lookup
            else ("partial" if (frontend_url or matched) else "missing")
        ),
    }


def lookup_node_gate(
    stage_id: str,
    *,
    goal: str = "",
    facts: Optional[Dict[str, Any]] = None,
    ids: Optional[Dict[str, Any]] = None,
    blob: str = "",
) -> Optional[Tuple[bool, str]]:
    """对 lookup 目标返回 (ok, reason)；非 lookup 返回 None。"""
    arts = evaluate_lookup_artifacts(goal=goal, facts=facts, ids=ids)
    if not arts.get("lookup_goal"):
        return None
    sid = str(stage_id or "")
    if sid == "fetch_conditions":
        # 最短路径：先拿域名/环境/定位规则，禁止「任意 https」冒充完成
        has_env = bool(
            (ids or {}).get("entry_url")
            or (ids or {}).get("env_base_url")
            or (facts or {}).get("entry_url")
            or (facts or {}).get("env_base_url")
            or re.search(r"(?i)entry_url|env_base_url|域名规则|前台域名", blob or "")
        )
        if has_env or arts.get("frontend_ok"):
            return True, "fetch_conditions_lookup_ok"
        return False, "fetch_conditions_lookup_incomplete"
    if sid in {"check_executable", "deliver", "verify_deliver"}:
        if arts.get("complete"):
            return True, "lookup_frontend_url_ok"
        if arts.get("frontend_url") and is_admin_url(str(arts.get("frontend_url"))):
            return False, "admin_url_not_storefront"
        return False, "lookup_frontend_url_incomplete"
    return None


def explore_action_identity(*, skill_name: str = "", command: str = "") -> str:
    """浏览器探索动作桶：相同页面/搜索意图归并，避免脚本微差重置 streak。"""
    cmd = command or ""
    low = cmd.lower()
    skill = (skill_name or "").strip().lower()
    browserish = skill in {
        "playwright-skill",
        "playwright-cli",
        "browser-use",
        "execute_skill_script",
    } or bool(
        re.search(r"page\.(goto|click|fill|locator)|get_by_|iframe|query_selector", cmd, re.I)
    )
    if not browserish:
        return ""
    if re.search(r"(?i)product/.*/edit|goods/.*/edit|商品编辑|/catalog/.*/edit", cmd):
        klass = "admin_product_edit"
    elif re.search(r"(?i)商品列表|catalog|product.?list|goods.?list|商店|store.?list", cmd):
        klass = "admin_catalog_browse"
    elif re.search(r"(?i)iframe|侧边栏|菜单|nav\.|menu", cmd):
        klass = "admin_menu_nav"
    elif re.search(r"(?i)page\.goto|location\.href", cmd):
        klass = "navigate"
    elif re.search(r"(?i)fill\(|type\(|press_sequentially|搜索", cmd):
        klass = "search_input"
    else:
        klass = "explore"
    paths = []
    for raw in re.findall(r"https?://[^\s'\"\\)]+", cmd)[:4]:
        try:
            parsed = urlparse(raw)
            segs = [s for s in (parsed.path or "").split("/") if s][:3]
            segs = [re.sub(r"^\d+$", "<id>", s) for s in segs]
            paths.append(f"{parsed.netloc}/{'/'.join(segs)}")
        except Exception:
            continue
    # 搜索词桶（去掉易变空白）
    q = ""
    mq = re.search(r"(?i)(?:search|keyword|q|url_key)\s*[=:]\s*['\"]?([^'\"\s]{2,60})", cmd)
    if mq:
        q = mq.group(1)[:40]
    return f"{klass}|{q}|{'|'.join(paths[:2])}"


def shortest_path_hint_for_goal(goal: str = "", facts: Optional[Dict[str, Any]] = None) -> str:
    if not is_product_frontend_lookup_goal(goal, facts):
        return ""
    key = extract_target_url_key(goal, facts) or "(目标 url_key)"
    return (
        "# 最短路径（查询商品前台地址）\n"
        f"1. 从知识库/环境配置提取前台域名规则与商品定位方式（url_key={key}）。\n"
        "2. 优先按规则直接拼出可匿名访问的前台 URL 并打开核对（TITLE/最终 URL）；"
        "仅当规则不足时，才在后台用该 url_key 精确搜索。\n"
        "3. 后台搜索优先 `goto(...?url_key=...)` 或短超时提交；"
        "禁止长时间 waitForNavigation 挂死；每次脚本须 console.log FINAL_URL/TITLE/ROWS。\n"
        "4. 交付物=匹配商品 + 非后台前台 URL；打开 /_site_admin 或 goods.php / 脚本 ok=True 都不算完成。\n"
        "5. 相同页面或相同搜索无新证据时停止重复探索，改为说明缺什么证据。"
    )
