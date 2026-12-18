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


_NON_STOREFRONT_FIRST = frozenset(
    {"mc", "sale", "admin", "backend", "cms", "api", "ops", "manage"}
)
# 协议/占位词：禁止拼成 https-*-web / site-*-web / custom-*-web 假候选
_INVALID_SITE_TOKENS = frozenset(
    {
        "http",
        "https",
        "www",
        "site",
        "sites",
        "branch",
        "url",
        "urls",
        "web",
        "local",
        "bomiv",
        "com",
        "host",
        "hosts",
        "domain",
        "example",
        "test1",
        "placeholder",
        # 泛化/占位销售站缩写：不是真实前台品牌站
        "custom",
        "feature",
        "demo",
        "sample",
        "temp",
        "tmp",
        "default",
        "test",
        "dev",
        "staging",
    }
)
_PREFERRED_SALES_SITES = (
    "foreverygift",
    "doldols",
    "insgifts",
    "getnamenecklace",
    "bycute",
    "bekomme",
)


def is_non_storefront_host(host: str = "") -> bool:
    """mc-/sale- 等是商品中心/运营域，不是销售站 -web 前台。"""
    head = (host or "").lower().split(".")[0]
    if not head:
        return False
    if head.endswith("-web"):
        head = head[: -len("-web")]
    first = head.split("-")[0]
    return first in _NON_STOREFRONT_FIRST


def is_valid_sales_site_token(site: str = "") -> bool:
    """销售站缩写：拒绝 http/https/site 等协议或占位词。"""
    low = (site or "").lower().strip()
    if not low or low in _NON_STOREFRONT_FIRST or low in _INVALID_SITE_TOKENS:
        return False
    if low.startswith(("http", "www")):
        return False
    if not re.fullmatch(r"[a-z][a-z0-9_-]{1,40}", low):
        return False
    return True


def normalize_bomiv_host(host: str = "") -> str:
    """裸主机规范化：小写；分支段里的 `_` 视为 `-`（test_svg_cut → test-svg-cut）。"""
    hl = (host or "").lower().strip()
    if not hl:
        return ""
    if hl.startswith("https://"):
        hl = hl[len("https://") :]
    elif hl.startswith("http://"):
        hl = hl[len("http://") :]
    hl = hl.split("/")[0].split("?")[0]
    # 仅替换主机名中的下划线，保持可读
    return hl.replace("_", "-")


def is_plausible_sales_web_host(host: str = "", branch: str = "") -> bool:
    """销售站 -web 主机须有足够结构；已知分支时优先要求主机含该分支核。"""
    hl = normalize_bomiv_host(host)
    if not hl or is_non_storefront_host(hl):
        return False
    # nf-custom / ks-web 是接口主机，不能因为名字像 *-web 就当成订单前台
    if "nf-custom-" in hl or hl.split(".")[0].endswith("-ks-web") or "-ks-web" in hl.split(".")[0]:
        return False
    name = hl.split(".")[0]
    if name.endswith("-web"):
        name = name[: -len("-web")]
    parts = [p for p in name.split("-") if p]
    # 拒绝 test1-web / foo-web / https-*-web 这类臆造域
    if len(parts) < 3:
        return False
    if parts[0] in _INVALID_SITE_TOKENS or parts[0] in _NON_STOREFRONT_FIRST:
        return False
    if branch:
        b = normalize_bomiv_host(branch)
        core = re.sub(r"^(mc|sale)-", "", b)
        if b and b not in hl and core and core not in hl:
            return False
    return True


def extract_storefront_web_hosts(text: str = "") -> list:
    """从文本提取销售站 -web 主机（排除 mc-/sale-/https- 臆造域）。"""
    bag = text or ""
    found = re.findall(
        r"(?i)(?:https?://)?([a-z0-9._-]+-web\.local\.bomiv\.com)\b", bag
    )
    out: list = []
    seen = set()
    for h in found:
        hl = normalize_bomiv_host(h)
        if (
            not hl
            or hl in seen
            or is_non_storefront_host(hl)
            or not is_plausible_sales_web_host(hl, "")
        ):
            continue
        seen.add(hl)
        out.append(hl)
    return out


def merge_kb_storefront_into_facts(
    facts: Optional[Dict[str, Any]], text: str = ""
) -> Dict[str, Any]:
    """把知识库/预检索文本中的销售站 -web 主机写入 facts，供候选拼装。"""
    out = dict(facts or {})
    blob = str(text or "")
    if not blob.strip():
        return out
    hosts = extract_storefront_web_hosts(blob)
    if not hosts:
        # 仍保留片段，便于人工排查
        prev = str(out.get("kb_context") or "")
        if blob[:400] and blob[:400] not in prev:
            out["kb_context"] = (prev + "\n" + blob[:1200]).strip()[-4000:]
        return out
    disc = dict(out.get("discovery_evidence") or {})
    known = [
        normalize_bomiv_host(h)
        for h in (disc.get("storefront_web_hosts") or [])
        if is_plausible_sales_web_host(normalize_bomiv_host(h), "")
    ]
    seen = {str(h).lower() for h in known}
    for h in hosts:
        hl = normalize_bomiv_host(h)
        if hl and hl not in seen and is_plausible_sales_web_host(hl, ""):
            known.append(hl)
            seen.add(hl)
    disc["storefront_web_hosts"] = known[-20:]
    urls = list(disc.get("urls") or [])
    for h in hosts:
        u = f"https://{h}/"
        if u not in urls:
            urls.append(u)
    disc["urls"] = urls[-40:]
    out["discovery_evidence"] = disc
    # 结构化候选：有 url_key 时直接拼一个有依据的前台 URL，供后续单次验证
    try:
        cand = propose_storefront_candidate(
            str(out.get("goal") or ""), out
        )
        if cand:
            disc["proposed_storefront_url"] = cand
            out["discovery_evidence"] = disc
            if not str(out.get("proposed_storefront_url") or "").strip():
                out["proposed_storefront_url"] = cand
    except Exception:
        pass
    prev = str(out.get("kb_context") or "")
    host_line = " ".join(hosts)
    if host_line not in prev:
        out["kb_context"] = (prev + "\n" + host_line + "\n" + blob[:800]).strip()[-4000:]
    return out


def _branch_core(branch: str = "") -> str:
    b = (branch or "").lower().strip()
    return re.sub(r"^(mc|sale)-", "", b)


def extract_js_string_array(command: str, var_names: tuple = ()) -> list:
    """提取 ``const sites = ['a','b']`` 一类站点名数组。"""
    cmd = command or ""
    names = var_names or (
        "sites",
        "hosts",
        "keys",
        "web_signs",
        "websigns",
        "site_list",
        "candidates",
    )
    out: list = []
    seen = set()
    for vn in names:
        for m in re.finditer(
            rf"(?is)(?:const|let|var)?\s*{re.escape(vn)}\s*=\s*\[([^\]]*)\]",
            cmd,
        ):
            for lit in re.findall(r"['\"]([A-Za-z0-9_-]{2,40})['\"]", m.group(1)):
                low = lit.lower()
                if low in seen or low in {"web", "http", "https", "local", "bomiv"}:
                    continue
                seen.add(low)
                out.append(low)
    return out


def extract_js_branch_literal(command: str = "", goal: str = "", facts: Optional[Dict[str, Any]] = None) -> str:
    cmd = command or ""
    m = re.search(
        r"(?i)(?:const|let|var)?\s*branch\s*=\s*['\"]([A-Za-z0-9_-]+)['\"]",
        cmd,
    )
    if m:
        return _branch_core(m.group(1))
    return _branch_core(extract_branch_token(goal, facts))


def expand_template_storefront_hosts(command: str = "", goal: str = "", facts: Optional[Dict[str, Any]] = None) -> list:
    """把 ``sites + branch`` 模板拼成虚拟销售站 -web 主机列表。"""
    cmd = command or ""
    sites = extract_js_string_array(cmd)
    branch = extract_js_branch_literal(cmd, goal, facts)
    if not sites or not branch:
        return []
    # 仅当脚本确有「站点 + 分支 + -web」拼装意图
    if not re.search(
        r"(?i)(-web\.local\.bomiv\.com|\$\{[^}]*\}[^;\n]{0,40}-web)",
        cmd,
    ):
        return []
    out = []
    for s in sites:
        if s in {"mc", "sale", "admin"} or s.startswith("mc-") or s.startswith("sale-"):
            continue
        host = f"{s}-{branch}-web.local.bomiv.com"
        if is_plausible_sales_web_host(host, branch):
            out.append(host)
    return out


def _is_concrete_bomiv_host(host: str = "") -> bool:
    hl = normalize_bomiv_host(host)
    if not hl or any(ch in hl for ch in "${}`"):
        return False
    if hl in {"web.local.bomiv.com", "local.bomiv.com"}:
        return False
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.local\.bomiv\.com", hl))


def command_enumerates_storefronts(
    command: str = "", *, goal: str = "", facts: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """是否多销售站枚举（含 sites[] for 循环 + 模板主机）。"""
    cmd = command or ""
    hosts = set()
    for h in re.findall(
        r"(?i)\b([a-z0-9][a-z0-9._-]*-web\.local\.bomiv\.com)\b", cmd
    ):
        hl = normalize_bomiv_host(h)
        if not _is_concrete_bomiv_host(hl) or is_non_storefront_host(hl):
            continue
        if not hl.endswith("-web.local.bomiv.com"):
            continue
        hosts.add(hl)
    for u in re.findall(r"https?://[^\s'\"\\)`]+", cmd):
        try:
            net = normalize_bomiv_host(urlparse(u).netloc or "")
            if (
                _is_concrete_bomiv_host(net)
                and net.endswith("-web.local.bomiv.com")
                and not is_non_storefront_host(net)
            ):
                hosts.add(net)
        except Exception:
            continue
    expanded = expand_template_storefront_hosts(cmd, goal, facts)
    for h in expanded:
        hn = normalize_bomiv_host(h)
        if _is_concrete_bomiv_host(hn):
            hosts.add(hn)
    # 裸主机数组：['foreverygift-...-web.local.bomiv.com', ...]（可无 https://）
    site_tokens = extract_js_string_array(cmd)
    site_n = len([s for s in site_tokens if is_valid_sales_site_token(s)])
    for vn in ("cands", "candidates", "urls", "targets", "hosts"):
        for m in re.finditer(
            rf"(?is)(?:const|let|var)?\s*{vn}\s*=\s*\[([^\]]*)\]", cmd
        ):
            body = m.group(1)
            for u in re.findall(r"https?://[^\s'\"\\)`]+", body):
                try:
                    net = normalize_bomiv_host(urlparse(u).netloc or "")
                    if _is_concrete_bomiv_host(net) and not is_non_storefront_host(
                        net
                    ):
                        hosts.add(net)
                except Exception:
                    continue
            for lit in re.findall(
                r"['\"]([A-Za-z0-9._-]{8,120}\.local\.bomiv\.com)['\"]", body
            ):
                net = normalize_bomiv_host(lit)
                if (
                    _is_concrete_bomiv_host(net)
                    and net.endswith("-web.local.bomiv.com")
                    and not is_non_storefront_host(net)
                ):
                    hosts.add(net)
    _NAV_RE = (
        r"(?:page\.goto|location\.href\s*=|"
        r"(?:page|context)\.request\.get|request\.get\s*\()"
    )
    for_loop = bool(
        re.search(rf"(?is)for\s*\([^)]+\)\s*\{{[^}}]{{0,1200}}{_NAV_RE}", cmd)
    ) or bool(
        re.search(rf"(?is)\.forEach\s*\([^)]{{0,200}}{_NAV_RE}", cmd)
    )
    multi_sites = site_n >= 2 and (
        for_loop
        or bool(re.search(r"(?i)-web\.local\.bomiv\.com", cmd))
    )
    # 多个完整 -web URL（含每条都带 url_key）一律视为枚举
    web_host_n = len(
        [h for h in hosts if str(h).endswith("-web.local.bomiv.com")]
    )
    count = max(len(hosts), web_host_n, site_n if multi_sites else 0)
    return {
        "enumerating": bool(count >= 2 or multi_sites or web_host_n >= 2),
        "host_count": int(count),
        "hosts": sorted(hosts)[:12],
        "sites": [s for s in site_tokens if is_valid_sales_site_token(s)][:12],
        "expanded": [normalize_bomiv_host(h) for h in expanded][:12],
    }


def count_enumerated_hosts(command: str = "") -> int:
    """统计脚本中出现的独立 bomiv 主机（含数组字面量/拼接，不只完整 https URL）。"""
    info = command_enumerates_storefronts(command)
    if info.get("host_count"):
        return int(info["host_count"])
    cmd = command or ""
    hosts = {
        h.lower()
        for h in re.findall(
            r"(?i)\b([a-z0-9][a-z0-9.-]*\.local\.bomiv\.com)\b", cmd
        )
        if h.lower() != "web.local.bomiv.com"
    }
    for u in re.findall(r"https?://[^\s'\"\\)]+", cmd):
        try:
            net = (urlparse(u).netloc or "").lower()
            if net and net != "web.local.bomiv.com":
                hosts.add(net)
        except Exception:
            continue
    return len(hosts)


def _reconstruct_concat_storefront_urls(command: str, key: str) -> list:
    """从 JS 拼接还原「销售站 -web + url_key」候选 URL。"""
    cmd = command or ""
    key_l = (key or "").lower()
    if not key_l:
        return []
    out: list = []
    # 'https://host/' + 'slug' 或 'https://host/' + var
    for m in re.finditer(
        r"(?i)['\"](https?://[a-z0-9.-]+-web\.local\.bomiv\.com)/?['\"]\s*\+\s*"
        r"(?:['\"]([^'\"]+)['\"]|(\w+))",
        cmd,
    ):
        base = m.group(1).rstrip("/")
        lit = (m.group(2) or "").strip()
        var = (m.group(3) or "").strip()
        if lit and key_l in lit.lower():
            out.append(f"{base}/{lit}")
            continue
        if not var:
            continue
        assigned = re.search(
            rf"(?i)(?:const|let|var)?\s*{re.escape(var)}\s*=\s*['\"]"
            rf"([^'\"]+)['\"]",
            cmd,
        )
        if assigned and key_l in assigned.group(1).lower():
            out.append(f"{base}/{assigned.group(1).strip()}")
        elif var.lower() in {"key", "urlkey", "url_key", "slug", "urlkeyslug"} and (
            key_l in cmd.lower()
        ):
            out.append(f"{base}/{key}")
    # `https://host/${var}`
    for m in re.finditer(
        r"(?i)`(https?://[a-z0-9.-]+-web\.local\.bomiv\.com)/?\$\{(\w+)\}`",
        cmd,
    ):
        base = m.group(1).rstrip("/")
        var = m.group(2)
        assigned = re.search(
            rf"(?i)(?:const|let|var)?\s*{re.escape(var)}\s*=\s*['\"]"
            rf"([^'\"]+)['\"]",
            cmd,
        )
        if assigned and key_l in assigned.group(1).lower():
            out.append(f"{base}/{assigned.group(1).strip()}")
        elif key_l in cmd.lower():
            out.append(f"{base}/{key}")
    # host 裸串 + key 变量：'foreverygift-...-web.local.bomiv.com/' + key
    for m in re.finditer(
        r"(?i)['\"]([a-z0-9.-]+-web\.local\.bomiv\.com)/?['\"]\s*\+\s*(\w+)",
        cmd,
    ):
        host = m.group(1).lower()
        var = m.group(2)
        if is_non_storefront_host(host):
            continue
        assigned = re.search(
            rf"(?i)(?:const|let|var)?\s*{re.escape(var)}\s*=\s*['\"]"
            rf"([^'\"]+)['\"]",
            cmd,
        )
        if assigned and key_l in assigned.group(1).lower():
            out.append(f"https://{host}/{assigned.group(1).strip()}")
        elif var.lower() in {"key", "urlkey", "url_key", "slug"} and key_l in cmd.lower():
            out.append(f"https://{host}/{key}")
    return out


def extract_sales_site_names(text: str = "") -> list:
    """从文本提取销售站缩写（排除 mc/sale/admin/http/https）。"""
    bag = text or ""
    out: list = []
    seen = set()
    # WEB_SIGN / 站点列表常见写法
    for lit in re.findall(
        r"(?i)(?:WEB_SIGN|站点(?:缩写|标识)?|销售站)\s*[=:：]\s*['\"]?([A-Za-z0-9_-]{2,40})",
        bag,
    ):
        low = lit.lower()
        if low in seen or not is_valid_sales_site_token(low):
            continue
        seen.add(low)
        out.append(low)
    for lit in re.findall(
        r"(?i)\b([a-z][a-z0-9]{2,24})-(?:test|dev|staging)[-a-z0-9_]*-web\.local\.bomiv\.com\b",
        bag,
    ):
        low = lit.lower()
        if low in seen or not is_valid_sales_site_token(low):
            continue
        seen.add(low)
        out.append(low)
    # 口语里点名的站点（与分支并列出现时）
    pref = "|".join(_PREFERRED_SALES_SITES)
    for lit in re.findall(rf"(?i)\b({pref})\b", bag):
        low = lit.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(low)
    return out


def sales_site_rank_key(host: str = "") -> tuple:
    """优选真实品牌站；custom/https 等已在 plausibility 淘汰。"""
    hl = normalize_bomiv_host(host)
    head = hl.split(".")[0]
    if head.endswith("-web"):
        head = head[: -len("-web")]
    first = head.split("-")[0] if head else ""
    try:
        pref_i = _PREFERRED_SALES_SITES.index(first)
    except ValueError:
        pref_i = len(_PREFERRED_SALES_SITES)
    return (pref_i, hl)


def propose_storefront_candidate(
    goal: str = "",
    facts: Optional[Dict[str, Any]] = None,
    *,
    command: str = "",
) -> str:
    """按已见销售站 -web 主机 + url_key 拼候选；禁止把 mc-/sale- 臆造成 -web。

    若脚本是 sites[] 枚举，recovery 取数组首站 + 分支拼单次候选。
    """
    facts = dict(facts or {})
    key = extract_target_url_key(goal, facts)
    if not key:
        return ""
    existing = pick_frontend_url({}, facts)
    if existing and key.lower() in existing.lower() and not is_admin_url(existing):
        try:
            host = normalize_bomiv_host(urlparse(existing).netloc or "")
            if is_plausible_sales_web_host(host, ""):
                return existing
        except Exception:
            pass
    disc = facts.get("discovery_evidence") if isinstance(facts.get("discovery_evidence"), dict) else {}
    bag = "\n".join(
        [
            str(goal or ""),
            str(facts.get("goal") or ""),
            str(facts.get("entry_url") or ""),
            str(disc.get("last_page_url") or ""),
            " ".join(str(u) for u in (disc.get("urls") or [])[:20]),
            " ".join(str(h) for h in (disc.get("storefront_web_hosts") or [])[:20]),
            str(disc.get("frontend_url") or ""),
            str(facts.get("kb_context") or "")[:2000],
            str(command or "")[:1500],
        ]
    )
    branch = extract_branch_token(goal, facts)
    branch_core = _branch_core(branch) or extract_js_branch_literal(command, goal, facts)
    web_hosts = extract_storefront_web_hosts(bag)
    # discovery 里已入账的主机优先纳入（可能尚未出现在 bag 原文）
    for h in disc.get("storefront_web_hosts") or []:
        hl = normalize_bomiv_host(str(h))
        if hl and hl not in web_hosts:
            web_hosts.append(hl)
    ranked = [h for h in web_hosts if is_plausible_sales_web_host(h, branch_core)]
    if not ranked:
        # 分支未知时仍要过滤过短主机；分支已知但无命中时不要回退到 test1-web
        ranked = [h for h in web_hosts if is_plausible_sales_web_host(h, "")]
        if branch_core:
            ranked = [
                h
                for h in ranked
                if branch_core in h.lower()
            ]
    if ranked:
        ranked = sorted(ranked, key=sales_site_rank_key)
        return f"https://{ranked[0]}/{key}"
    # 脚本/知识库已给出站点缩写 + 分支：拼「单站」候选（禁止 mc-/sale-/https）
    sites = [
        s
        for s in (
            extract_js_string_array(command) or extract_sales_site_names(bag) or []
        )
        if is_valid_sales_site_token(s)
    ]
    # 优选品牌站缩写
    sites = sorted(
        sites,
        key=lambda s: (
            _PREFERRED_SALES_SITES.index(s)
            if s in _PREFERRED_SALES_SITES
            else len(_PREFERRED_SALES_SITES)
        ),
    )
    if sites and branch_core:
        host = f"{sites[0]}-{branch_core}-web.local.bomiv.com"
        if is_plausible_sales_web_host(host, branch_core):
            return f"https://{host}/{key}"
    # 仅当已见「销售站名-分支-web」形态才拼；绝不把 mc-test-... 改成 mc-test-...-web
    m = re.search(
        r"(?i)\b([a-z0-9_-]+(?:test|dev|staging)[-a-z0-9_]*-web)\.local\.bomiv\.com\b",
        bag,
    )
    if m:
        host = normalize_bomiv_host(m.group(1) + ".local.bomiv.com")
        if is_plausible_sales_web_host(host, branch_core):
            return f"https://{host}/{key}"
    return ""


def _lookup_storefront_url_ok(url: str = "") -> bool:
    """查前站目标 URL：非后台，且 bomiv -web 必须是可信销售站（拒 custom-/https-）。"""
    u = str(url or "").strip()
    if not u.startswith("http") or is_admin_url(u):
        return False
    host = normalize_bomiv_host(urlparse(u).netloc or "")
    if not host or is_non_storefront_host(host):
        return False
    if host.endswith("-web.local.bomiv.com"):
        return is_plausible_sales_web_host(host, "")
    return True


def command_targets_implausible_storefront(command: str = "") -> list:
    """脚本中出现的假销售站 -web 主机（custom-/https-/test1- 等）。"""
    cmd = command or ""
    bad: list = []
    seen = set()
    for raw in re.findall(
        r"(?i)\b([a-z0-9._-]+-web\.local\.bomiv\.com)\b", cmd
    ):
        hl = normalize_bomiv_host(raw)
        if not hl or hl in seen:
            continue
        seen.add(hl)
        if not is_plausible_sales_web_host(hl, ""):
            bad.append(hl)
    for u in re.findall(r"https?://[^\s'\"\\)`]+", cmd):
        try:
            hl = normalize_bomiv_host(urlparse(u).netloc or "")
        except Exception:
            continue
        if (
            hl
            and hl not in seen
            and hl.endswith("-web.local.bomiv.com")
            and not is_plausible_sales_web_host(hl, "")
        ):
            seen.add(hl)
            bad.append(hl)
    return bad[:8]


def command_has_justified_storefront_goto(
    command: str = "", *, goal: str = "", facts: Optional[Dict[str, Any]] = None
) -> bool:
    """命令是否打开「含目标 url_key 的非后台」候选页（允许核验）。

    支持完整 URL、``'https://site-branch-web.../' + key`` 拼接，
    以及「单站」模板 ``https://${site}-${branch}-web.../${key}``（多站 for 循环不算）。
    custom-/https- 等假 -web 即便带 url_key 也不算有依据。
    """
    key = extract_target_url_key(goal, facts).lower()
    if not key:
        return False
    cmd = command or ""
    enum = command_enumerates_storefronts(cmd, goal=goal, facts=facts)
    if enum.get("enumerating"):
        return False
    urls = re.findall(r"https?://[^\s'\"\\)]+", cmd)
    for u in urls:
        if key in u.lower() and _lookup_storefront_url_ok(u):
            return True
    for u in _reconstruct_concat_storefront_urls(cmd, key):
        if key in u.lower() and _lookup_storefront_url_ok(u):
            return True
    # 单站模板：sites 仅 1 个或站点字面量 + branch + key + goto
    expanded = enum.get("expanded") or expand_template_storefront_hosts(
        cmd, goal, facts
    )
    if (
        len(expanded) == 1
        and key in cmd.lower()
        and re.search(
            r"(?i)page\.goto\s*\(|location\.href\s*=|"
            r"(?:page|context)\.request\.get|request\.get\s*\(",
            cmd,
        )
        and is_plausible_sales_web_host(expanded[0], "")
    ):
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
        if not url.startswith("http") or is_admin_url(url):
            continue
        try:
            host = normalize_bomiv_host(urlparse(url).netloc or "")
        except Exception:
            host = ""
        # 非 bomiv 前台仍可保留；bomiv -web 必须是可信销售站
        if host.endswith("-web.local.bomiv.com") and not is_plausible_sales_web_host(
            host, ""
        ):
            continue
        if is_non_storefront_host(host):
            continue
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


def lookup_page_verification(facts: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """查前站页面核验证据：HTTP/TITLE/H1/截图；候选 URL ≠ 已核验。"""
    facts = dict(facts or {})
    disc = (
        facts.get("discovery_evidence")
        if isinstance(facts.get("discovery_evidence"), dict)
        else {}
    )
    verify = (
        disc.get("lookup_verify")
        if isinstance(disc.get("lookup_verify"), dict)
        else {}
    )
    if not verify and isinstance(facts.get("lookup_verify"), dict):
        verify = dict(facts.get("lookup_verify") or {})
    http_raw = verify.get("http_status")
    try:
        http_status = int(http_raw) if http_raw not in (None, "") else None
    except (TypeError, ValueError):
        http_status = None
    title = str(verify.get("title") or "").strip()
    h1 = str(verify.get("h1") or "").strip()
    final_url = str(
        verify.get("final_url")
        or disc.get("frontend_url")
        or facts.get("frontend_url")
        or ""
    ).strip()
    shots = list(verify.get("screenshot_paths") or disc.get("screenshot_paths") or [])
    shot_ok = any(
        (isinstance(s, dict) and (s.get("exists") or s.get("path")))
        or (isinstance(s, str) and s.strip())
        for s in shots
    )
    http_ok = http_status is not None and 200 <= http_status < 400
    text_ok = bool(title or h1)
    # 至少：HTTP 成功，或（标题/H1 + 最终 URL），最好有截图
    verified = bool(
        facts.get("lookup_page_verified")
        or disc.get("lookup_page_verified")
        or (http_ok and (text_ok or shot_ok or bool(final_url)))
        or (text_ok and bool(final_url) and shot_ok)
    )
    return {
        "verified": verified,
        "http_status": http_status,
        "title": title,
        "h1": h1,
        "final_url": final_url,
        "has_screenshot": shot_ok,
        "lookup_verify": verify,
    }


def evaluate_lookup_artifacts(
    *,
    goal: str = "",
    facts: Optional[Dict[str, Any]] = None,
    ids: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """返回业务产物视图：工具 ok 不进入本结构的 completed。

    complete = 前台 URL 已匹配目标 url_key 且页面已核验（HTTP/TITLE/H1/截图）。
    candidate_ready = 仅有可信前台 URL（可引导核验，不得单独标任务 completed）。
    """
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
    candidate_ready = bool(
        lookup and frontend_ok and (matched_ok or not target_key)
    )
    page = lookup_page_verification(facts)
    page_verified = bool(page.get("verified")) if lookup else True
    complete = (not lookup) or (candidate_ready and page_verified)
    return {
        "lookup_goal": lookup,
        "target_url_key": target_key,
        "matched_product": matched,
        "frontend_url": frontend_url,
        "frontend_ok": frontend_ok,
        "matched_ok": matched_ok or (frontend_ok and not target_key),
        "candidate_ready": candidate_ready,
        "page_verified": page_verified,
        "lookup_verify": page.get("lookup_verify") or {},
        "complete": complete,
        "status": (
            "complete"
            if complete and lookup
            else (
                "candidate_ready"
                if candidate_ready
                else ("partial" if (frontend_url or matched) else "missing")
            )
        ),
    }


def force_complete_lookup_delivery(task, frontend_url: str = "") -> Dict[str, Any]:
    """查前站强制收口：必须有页面核验证据，并同步业务检查点账本。

    仅有候选 URL、无 HTTP/TITLE/H1/截图 → 标记 candidate_ready，禁止 completed（防 biz=0/1）。
    """
    if task is None:
        return {"ok": False, "reason": "no_task"}
    facts = dict(getattr(task, "facts", None) or {})
    goal = str(facts.get("goal") or getattr(task, "goal", "") or "")
    url = str(frontend_url or "").strip()
    if not url.startswith("http"):
        arts0 = evaluate_lookup_artifacts(goal=goal, facts=facts)
        url = str(arts0.get("frontend_url") or "").strip()
    if not url.startswith("http"):
        return {"ok": False, "reason": "no_frontend_url"}
    key = extract_target_url_key(goal, facts)
    disc = dict(facts.get("discovery_evidence") or {})
    disc["frontend_url"] = url
    disc["proposed_storefront_url"] = url
    facts["discovery_evidence"] = disc
    facts["frontend_url"] = url
    facts["product_url"] = url
    facts["proposed_storefront_url"] = url
    facts["lookup_candidate_ready"] = True
    facts["lookup_phase"] = "verify_candidate"
    if key:
        facts["matched_url_key"] = key

    arts = evaluate_lookup_artifacts(goal=goal, facts=facts)
    page = lookup_page_verification(facts)
    if not arts.get("page_verified"):
        facts["business_artifacts"] = {
            "frontend_url": url,
            "target_url_key": key,
            "matched_product": {"url_key": key} if key else {},
            "status": "candidate_ready",
            "note": "候选前台 URL 已具备，须核验 HTTP/TITLE/H1/截图后才能 completed",
        }
        try:
            type(task).objects.filter(pk=task.pk).update(facts=facts)
            task.facts = facts
        except Exception:
            task.facts = facts
        return {
            "ok": False,
            "reason": "lookup_unverified",
            "candidate_ready": True,
            "frontend_url": url,
            "target_url_key": key,
            "lookup_verify": page.get("lookup_verify") or {},
            "message": (
                f"前台候选已入账：{url}。请单次 goto 该 URL（timeout≤25000，"
                "domcontentloaded），console.log HTTP/TITLE/H1/SCREENSHOT 后再交付；"
                "禁止再枚举主机/首页；未核验不得 completed。"
            ),
            "recovery": (
                f"const u={url!r}; const r=await page.goto(u,"
                "{waitUntil:'domcontentloaded',timeout:25000});"
                "console.log('HTTP:',r&&r.status());"
                "console.log('FINAL_URL:',page.url());"
                "console.log('TITLE:',await page.title());"
            ),
        }

    facts["business_artifacts"] = {
        "frontend_url": url,
        "target_url_key": key,
        "matched_product": {"url_key": key} if key else {},
        "status": "complete",
        "note": "lookup force deliver：前台 URL 已核验，禁止再 degraded_draft",
    }
    facts.pop("unique_blocker", None)
    facts.pop("halt_agent_loop", None)
    facts.pop("halt_agent_loop_reason", None)
    facts["lookup_force_delivered"] = True
    facts["lookup_page_verified"] = True
    facts["lookup_phase"] = "delivered"
    facts["last_final_report"] = (
        f"前台地址：{url}"
        + (f"（url_key={key}）" if key else "")
    )[:4000]

    # 同步业务检查点账本，避免 status=completed 而 UI 仍 biz=0/1
    try:
        from orchestrator_integration.execute_flow_guard import (
            sync_structured_results,
            update_checkpoint_evidence,
        )

        for sid in ("verify_deliver", "deliver", "check_executable", "fetch_conditions"):
            facts = update_checkpoint_evidence(
                facts,
                stage_id=sid,
                status="passed",
                evidence={
                    "frontend_url": url,
                    "target_url_key": key,
                    "lookup_verify": page.get("lookup_verify") or {},
                    "summary": f"lookup verified: {url}",
                },
                reason="lookup_force_deliver",
            )
        facts = sync_structured_results(facts, op_kind="lookup_force_deliver")
    except Exception:
        pass

    budget = dict(getattr(task, "budget", None) or {})
    expected = int(budget.get("expected_business_steps") or 0)
    if expected <= 0:
        # 查前站业务步以 verify_deliver 为准，至少 1
        expected = 1
        budget["expected_business_steps"] = expected
    budget["completed_business_steps"] = expected
    completed_ids = set(facts.get("completed_stage_ids") or [])
    for st in list(getattr(task, "stage_plan", None) or []):
        sid = str((st or {}).get("stage_id") or "").strip()
        if sid:
            completed_ids.add(sid)
    completed_ids.add("verify_deliver")
    if completed_ids:
        facts["completed_stage_ids"] = sorted(completed_ids)
    # 结构化展示与 budget 对齐
    struct = dict(facts.get("structured_results") or {})
    struct["checkpoint_passed"] = max(
        int(struct.get("checkpoint_passed") or 0), expected
    )
    struct["checkpoint_total"] = max(
        int(struct.get("checkpoint_total") or 0), expected
    )
    struct["checkpoint_all_passed"] = True
    facts["structured_results"] = struct
    try:
        from django.utils import timezone as _tz

        type(task).objects.filter(pk=task.pk).update(
            status="completed",
            facts=facts,
            budget=budget,
            acceptance={
                "ok": True,
                "root_cause": "",
                "lookup_force_delivered": True,
                "lookup_page_verified": True,
                "frontend_url": url,
            },
            updated_at=_tz.now(),
        )
        task.status = "completed"
        task.facts = facts
        task.budget = budget
    except Exception as exc:
        return {"ok": False, "reason": f"persist_failed:{exc}", "frontend_url": url}
    return {
        "ok": True,
        "status": "completed",
        "frontend_url": url,
        "target_url_key": key,
        "message": f"查前站已交付：{url}",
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
    candidate = propose_storefront_candidate(goal, facts)
    arts = evaluate_lookup_artifacts(goal=goal, facts=facts)
    if arts.get("complete"):
        url = arts.get("frontend_url") or candidate
        return (
            "# 最短路径（查询商品前台地址）— 已核验，立即交付\n"
            f"前台地址已核验：`{url}`。禁止再 knowledge_search / 枚举主机 / 开首页；"
            "直接向用户交付该 URL 并结束。"
        )
    if arts.get("candidate_ready") or candidate:
        url = arts.get("frontend_url") or candidate
        return (
            "# 最短路径（查询商品前台地址）— 候选已入账，只做核验\n"
            f"1. 禁止再 knowledge_search / 多主机枚举 / 打开站点首页。\n"
            f"2. 仅单次打开：`{url}`；timeout≤25000，waitUntil=domcontentloaded。\n"
            "3. 必须 console.log：HTTP / FINAL_URL / TITLE / H1 / SCREENSHOT 路径。\n"
            "4. 核验成功后交付该 URL；断言 ok 但无上述证据不算完成；biz 未齐禁止 completed。\n"
            f"url_key={key}。"
        )
    cand_line = (
        "2. 知识库检索「销售站 / -web.local.bomiv.com / 站点归属」一次即可，"
        "得到一个 `{{site}}-{{branch}}-web.local.bomiv.com` 后拼 "
        f"`https://{{site}}-{{branch}}-web.../{key}` 单次打开核验。\n"
    )
    return (
        "# 最短路径（查询商品前台地址）\n"
        f"1. 从知识库提取销售站 -web 域名（禁止把 mc-/sale- 主机臆造成 -web）。"
        f"url_key={key}。\n"
        f"{cand_line}"
        "3. 禁止：/_site_admin、goods.php、left.php、sites=[] for 循环枚举多主机、login、test1-web。\n"
        "4. 只允许单次 page.goto（timeout≤25000, domcontentloaded）打开一个 "
        "`{{site}}-{{branch}}-web.local.bomiv.com/{{url_key}}`。\n"
        "5. 交付物=含目标 url_key 的非后台前台 URL + HTTP/TITLE/H1/截图证据；"
        "脚本 ok=True / 仅有候选 URL / 打开后台都不算 completed。\n"
        "6. 无新证据时停止重复 knowledge_search；同一步勿并行两次 knowledge_search。"
    )
