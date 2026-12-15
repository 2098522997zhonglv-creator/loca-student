"""会话级「已生效 UI 元素」表：agent 进行中优先于权威库 / 向量召回。"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from django.utils import timezone

logger = logging.getLogger(__name__)

EFFECTIVE_KEY = "effective_ui_elements"

# playwright 成功交互：从脚本提取定位，供执行中自动记入会话/权威库
# 兼容 page / list / dlg / pv 等变量上的 locator 链（含 .filter({hasText})）
# first()/last() 必须带括号，否则会吞掉后续 `.click(` 导致跨语句误匹配
_PAGE_LOCATOR_INTERACT_RE = re.compile(
    r"""(?:page|[A-Za-z_][\w]*)\.locator\(\s*(['"])(?P<sel>(?:(?!\1).)*)\1\s*\)"""
    # filter 体用 [^}]*，避免跨语句吞到下一个 filter().click
    r"""(?:\s*\.\s*(?:first\(\s*\)|last\(\s*\)|nth\(\s*\d+\s*\)|filter\(\s*\{[^}]*\}\s*\)))*"""
    r"""\s*\.\s*(?P<act>click|fill|type|press|check|uncheck|selectOption|setInputFiles)\s*\(""",
    re.IGNORECASE,
)
_PAGE_DIRECT_INTERACT_RE = re.compile(
    r"""page\.(?P<act>fill|click|type|press|check|uncheck)\(\s*(['"])(?P<sel>.*?)\2""",
    re.IGNORECASE | re.DOTALL,
)
_GET_BY_ROLE_RE = re.compile(
    r"""(?:page|[A-Za-z_][\w]*)\.getByRole\(\s*(['"])(?P<role>[^'"]+)\1\s*,\s*\{\s*name\s*:\s*(['"])(?P<name>.*?)\3""",
    re.IGNORECASE | re.DOTALL,
)
_GET_BY_TEXT_RE = re.compile(
    r"""(?:page|[A-Za-z_][\w]*)\.getByText\(\s*(['"])(?P<text>.*?)\1""",
    re.IGNORECASE | re.DOTALL,
)
_HELPER_CLICK_RE = re.compile(
    r"""helpers\.clickButton\(\s*page\s*,\s*(['"])(?P<label>.*?)\1""",
    re.IGNORECASE | re.DOTALL,
)
# filter({ hasText: '搜索' }) / filter({ hasText: /法语/ }) 补名称
_FILTER_HAS_TEXT_RE = re.compile(
    r"""filter\(\s*\{\s*hasText\s*:\s*(?:(['"])(?P<t>[^'"]+)\1|/(?P<re>[^/]+)/)\s*\}""",
    re.IGNORECASE,
)
_HAS_TEXT_NAME_RE = re.compile(
    r""":(?:has-)?text(?:-is)?\(\s*['"]([^'"]+)['"]\s*\)""",
    re.IGNORECASE,
)
_ID_NAME_RE = re.compile(r"""#([A-Za-z_][\w-]*)""")
_NAME_ATTR_RE = re.compile(r"""\[name=['"]([^'"]+)['"]\]""", re.IGNORECASE)


def _bucket(facts: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    raw = facts.get(EFFECTIVE_KEY)
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, List[Dict[str, Any]]] = {}
    for k, rows in raw.items():
        if isinstance(rows, list):
            out[str(k)] = [r for r in rows if isinstance(r, dict)]
    return out


def page_key_from(page_id: Any = None, page_url: str = "") -> str:
    if page_id not in (None, ""):
        return f"page:{page_id}"
    url = (page_url or "").strip()
    if url:
        return f"url:{url[:180]}"
    return "page:unknown"


def remember_effective_element(
    facts: Optional[Dict[str, Any]],
    element: Dict[str, Any],
    *,
    page_id: Any = None,
    page_url: str = "",
) -> Dict[str, Any]:
    """验活成功后写入会话表；同页同定位键覆盖。"""
    out = dict(facts or {})
    buckets = _bucket(out)
    key = page_key_from(page_id=page_id or element.get("page_id"), page_url=page_url)
    rows = list(buckets.get(key) or [])
    loc_key = (
        f"{str(element.get('locator_type') or '').strip().lower()}|"
        f"{str(element.get('locator_value') or '').strip()}"
    )
    name = str(element.get("name") or "").strip()
    kept: List[Dict[str, Any]] = []
    for row in rows:
        row_key = (
            f"{str(row.get('locator_type') or '').strip().lower()}|"
            f"{str(row.get('locator_value') or '').strip()}"
        )
        if row_key == loc_key or (
            name and str(row.get("name") or "").strip() == name and row_key == loc_key
        ):
            continue
        if name and str(row.get("name") or "").strip() == name:
            # 同名不同定位：保留旧行，新行追加（由调用方决定是否替换）
            pass
        kept.append(row)
    entry = {
        "element_id": element.get("id") or element.get("element_id"),
        "name": name,
        "locator_type": element.get("locator_type"),
        "locator_value": element.get("locator_value"),
        "locator_type_2": element.get("locator_type_2"),
        "locator_value_2": element.get("locator_value_2"),
        "page_id": element.get("page_id") or page_id,
        "project_id": element.get("project_id"),
        "source": element.get("source") or "live",
        "role_tag": element.get("role_tag") or "",
        "biz_tag": element.get("biz_tag") or "",
        "verified_at": timezone.now().isoformat(),
        "last_ok": True,
    }
    # 同定位键去重后插到前面
    kept = [
        r
        for r in kept
        if f"{str(r.get('locator_type') or '').strip().lower()}|"
        f"{str(r.get('locator_value') or '').strip()}"
        != loc_key
    ]
    kept.insert(0, entry)
    buckets[key] = kept[:80]
    out[EFFECTIVE_KEY] = buckets
    return out


def forget_effective_element(
    facts: Optional[Dict[str, Any]],
    *,
    element_id: Any = None,
    locator_type: str = "",
    locator_value: str = "",
    page_id: Any = None,
    page_url: str = "",
) -> Dict[str, Any]:
    """验活失败：从会话表剔除对应行。"""
    out = dict(facts or {})
    buckets = _bucket(out)
    loc_key = (
        f"{str(locator_type or '').strip().lower()}|"
        f"{str(locator_value or '').strip()}"
    )
    eid = str(element_id or "").strip()

    def _drop(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        kept: List[Dict[str, Any]] = []
        for row in rows:
            row_eid = str(row.get("element_id") or row.get("id") or "").strip()
            row_key = (
                f"{str(row.get('locator_type') or '').strip().lower()}|"
                f"{str(row.get('locator_value') or '').strip()}"
            )
            if eid and row_eid == eid:
                continue
            if loc_key not in {"|", ""} and row_key == loc_key:
                continue
            kept.append(row)
        return kept

    if page_id not in (None, "") or page_url:
        key = page_key_from(page_id=page_id, page_url=page_url)
        if key in buckets:
            buckets[key] = _drop(buckets.get(key) or [])
    else:
        for key in list(buckets.keys()):
            buckets[key] = _drop(buckets.get(key) or [])
    out[EFFECTIVE_KEY] = buckets
    return out


def clear_effective_elements(
    facts: Optional[Dict[str, Any]], *, page_id: Any = None, page_url: str = ""
) -> Dict[str, Any]:
    out = dict(facts or {})
    buckets = _bucket(out)
    if page_id in (None, "") and not page_url:
        out[EFFECTIVE_KEY] = {}
        return out
    key = page_key_from(page_id=page_id, page_url=page_url)
    buckets.pop(key, None)
    out[EFFECTIVE_KEY] = buckets
    return out


def list_effective_elements(
    facts: Optional[Dict[str, Any]],
    *,
    page_id: Any = None,
    page_url: str = "",
) -> List[Dict[str, Any]]:
    buckets = _bucket(dict(facts or {}))
    if page_id in (None, "") and not page_url:
        rows: List[Dict[str, Any]] = []
        for part in buckets.values():
            rows.extend(part)
        return rows
    key = page_key_from(page_id=page_id, page_url=page_url)
    return list(buckets.get(key) or [])


def apply_element_verify_outcome(
    facts: Optional[Dict[str, Any]],
    outcome: Dict[str, Any],
) -> Dict[str, Any]:
    """统一吸收验活结果：成功入会话表；失败剔会话并标权威 stale。"""
    out = dict(facts or {})
    if not isinstance(outcome, dict):
        return out
    ok = bool(outcome.get("ok"))
    element = outcome.get("element") if isinstance(outcome.get("element"), dict) else {}
    element_id = (
        outcome.get("element_id")
        or element.get("id")
        or element.get("element_id")
    )
    page_id = outcome.get("page_id") or element.get("page_id")
    page_url = str(outcome.get("page_url") or "")
    if ok:
        if not element and element_id:
            element = {
                "id": element_id,
                "element_id": element_id,
                "name": outcome.get("name") or "",
                "locator_type": outcome.get("locator_type") or "",
                "locator_value": outcome.get("locator_value") or "",
                "page_id": page_id,
                "project_id": outcome.get("project_id"),
                "source": "live",
            }
        if element:
            return remember_effective_element(
                out, element, page_id=page_id, page_url=page_url
            )
        return out

    out = forget_effective_element(
        out,
        element_id=element_id,
        locator_type=str(
            outcome.get("locator_type") or element.get("locator_type") or ""
        ),
        locator_value=str(
            outcome.get("locator_value") or element.get("locator_value") or ""
        ),
        page_id=page_id,
        page_url=page_url,
    )
    if element_id:
        try:
            from ui_automation.element_registry import mark_element_stale

            mark_element_stale(int(element_id))
        except Exception:
            pass
    return out


def resolve_from_session_then_db(
    facts: Optional[Dict[str, Any]],
    *,
    project_id: int,
    page_id: Optional[int] = None,
    page_url: str = "",
    name: str = "",
    query: str = "",
    limit: int = 10,
) -> Dict[str, Any]:
    """读取顺序：会话已生效 → 权威库结构化 → 向量旁路。"""
    session_hits = list_effective_elements(
        facts, page_id=page_id, page_url=page_url
    )
    name_l = (name or "").strip().lower()
    query_l = (query or "").strip().lower()
    if name_l or query_l:
        filtered = []
        for row in session_hits:
            blob = " ".join(
                str(row.get(k) or "")
                for k in ("name", "biz_tag", "role_tag", "locator_value")
            ).lower()
            if name_l and name_l not in str(row.get("name") or "").lower():
                if name_l not in blob:
                    continue
            if query_l and query_l not in blob:
                continue
            filtered.append(row)
        session_hits = filtered
    session_hits = session_hits[: max(1, min(int(limit or 10), 50))]
    catalog: List[Dict[str, Any]] = []
    vector_hits: List[Dict[str, Any]] = []
    try:
        from ui_automation.element_registry import resolve_ui_elements_with_vector

        packed = resolve_ui_elements_with_vector(
            project_id=int(project_id),
            page_id=int(page_id) if page_id else None,
            name=name,
            query=query,
            status="active",
            limit=limit,
            include_vector=True,
        )
        catalog = list(packed.get("catalog") or [])
        vector_hits = list(packed.get("vector") or [])
    except Exception:
        try:
            from ui_automation.element_registry import resolve_ui_elements

            catalog = resolve_ui_elements(
                project_id=int(project_id),
                page_id=int(page_id) if page_id else None,
                name=name,
                query=query,
                status="active",
                limit=limit,
            )
        except Exception:
            catalog = []
            vector_hits = []

    def _keys(rows: List[Dict[str, Any]]):
        return {
            (
                str(r.get("element_id") or r.get("id") or ""),
                f"{r.get('locator_type')}|{r.get('locator_value')}",
            )
            for r in rows
        }

    session_keys = _keys(session_hits)
    session_loc_only = {
        ("", f"{r.get('locator_type')}|{r.get('locator_value')}") for r in session_hits
    }

    def _dedupe(rows: List[Dict[str, Any]], prior_keys) -> List[Dict[str, Any]]:
        out_rows = []
        for row in rows:
            k = (
                str(row.get("id") or row.get("element_id") or ""),
                f"{row.get('locator_type')}|{row.get('locator_value')}",
            )
            if k in prior_keys or ("", k[1]) in session_loc_only:
                continue
            out_rows.append(row)
            prior_keys.add(k)
        return out_rows

    prior = set(session_keys)
    db_only = _dedupe(catalog, prior)
    vec_only = _dedupe(vector_hits, prior)
    cap = max(1, min(int(limit or 10), 50))
    return {
        "session": session_hits,
        "catalog": db_only[:cap],
        "vector": vec_only[:cap],
        "order": ["session", "catalog", "vector", "live_snapshot"],
        "note": "会话已生效优先；权威库结构化；Qdrant 向量旁路需 hydrate 后使用",
    }


def _guess_name_from_selector(selector: str, chain: str = "") -> str:
    sel = (selector or "").strip()
    blob = f"{sel}\n{chain or ''}"
    m = _FILTER_HAS_TEXT_RE.search(blob)
    if m:
        return ((m.group("t") or m.group("re") or "").strip())[:64] or "unnamed"
    if not sel:
        return "unnamed"
    m = _HAS_TEXT_NAME_RE.search(sel)
    if m:
        return (m.group(1) or "").strip()[:64] or "unnamed"
    m = _NAME_ATTR_RE.search(sel)
    if m:
        return (m.group(1) or "").strip()[:64] or "unnamed"
    m = _ID_NAME_RE.search(sel)
    if m:
        return (m.group(1) or "").strip()[:64] or "unnamed"
    # 纯短文本
    if len(sel) <= 32 and not re.search(r"[#\.\[\]>=:]", sel):
        return sel[:64]
    return sel[:40]


def _guess_locator_type(selector: str) -> str:
    sel = (selector or "").strip()
    if re.fullmatch(r"#[A-Za-z_][\w-]*", sel):
        return "id"
    if sel.startswith("text=") or sel.startswith("text/"):
        return "text"
    if sel.startswith("role=") or sel.startswith("internal:role"):
        return "role"
    return "css"


def extract_playwright_interacted_elements(command: str = "") -> List[Dict[str, Any]]:
    """从成功执行的 playwright 脚本里提取 click/fill 等交互定位（只读探测不提取）。"""
    cmd = command or ""
    if not cmd.strip():
        return []
    found: List[Tuple[str, str, str]] = []  # type, value, name hint

    for m in _PAGE_LOCATOR_INTERACT_RE.finditer(cmd):
        sel = (m.group("sel") or "").strip()
        if sel:
            chain = m.group(0) or ""
            # filter(hasText) 时把可读名拼进定位值，便于去重与展示
            ft = _FILTER_HAS_TEXT_RE.search(chain)
            loc_val = sel
            if ft:
                label = (ft.group("t") or ft.group("re") or "").strip()
                if label and label not in loc_val:
                    loc_val = f"{sel}:has-text({label})"
            found.append(
                (
                    _guess_locator_type(sel),
                    loc_val,
                    _guess_name_from_selector(sel, chain),
                )
            )
    for m in _PAGE_DIRECT_INTERACT_RE.finditer(cmd):
        sel = (m.group("sel") or "").strip()
        if sel:
            found.append((_guess_locator_type(sel), sel, _guess_name_from_selector(sel)))
    for m in _GET_BY_ROLE_RE.finditer(cmd):
        role = (m.group("role") or "").strip()
        name = (m.group("name") or "").strip()
        if role and name and re.search(
            rf"""getByRole\(\s*['"]{re.escape(role)}['"].{{0,120}}"""
            rf"""name\s*:\s*['"]{re.escape(name)}['"].{{0,80}}"""
            rf"""\.(?:click|fill|type)\s*\(""",
            cmd,
            re.IGNORECASE | re.DOTALL,
        ):
            found.append(("role", f"{role}[name={name}]", name[:64] or role))
    for m in _GET_BY_TEXT_RE.finditer(cmd):
        text = (m.group("text") or "").strip()
        if text:
            # 仅当同脚本里对该文本有 click/fill（避免纯断言 getByText）
            if re.search(
                rf"""getByText\(\s*['"]{re.escape(text)}['"].{{0,80}}\.(?:click|fill|type)\s*\(""",
                cmd,
                re.IGNORECASE | re.DOTALL,
            ):
                found.append(("text", text, text[:64]))
    for m in _HELPER_CLICK_RE.finditer(cmd):
        label = (m.group("label") or "").strip()
        if label:
            found.append(("text", label, label[:64]))

    # 去重保序
    out: List[Dict[str, Any]] = []
    seen = set()
    for loc_type, loc_val, name in found:
        # 跳过明显非元素定位（URL / 路径）
        if re.match(r"(?i)^https?://", loc_val) or "/media/" in loc_val:
            continue
        if len(loc_val) > 400:
            continue
        key = f"{loc_type}|{loc_val}"
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "name": name or "unnamed",
                "locator_type": loc_type,
                "locator_value": loc_val,
                "source": "agent",
                "role_tag": "exec",
            }
        )
    return out[:40]


_AGENT_EXEC_MODULE_NAME = "Agent执行沉淀"
_GOTO_URL_RE = re.compile(
    r"""page\.goto\(\s*(['"])(?P<url>https?://[^'"]+)\1""",
    re.IGNORECASE,
)


def _normalize_page_url_parts(page_url: str = "") -> Tuple[str, str, str, str]:
    """返回 (raw, path, fragment, route_key)。route_key 用于页面命名/去重。"""
    raw = (page_url or "").strip()
    if not raw:
        return "", "", "", ""
    try:
        parsed = urlparse(raw)
        path = (parsed.path or "").rstrip("/")
        fragment = (parsed.fragment or "").split("?")[0].lstrip("#")
    except Exception:
        path, fragment = "", ""
    route = fragment or path or raw
    # SPA: #/goods-list → goods-list
    route_key = route.split("/")[-1] if "/" in route else route
    route_key = (route_key or "page")[:64]
    return raw, path, fragment, route_key


def _remap_spa_hash_route(page_url: str, route: str) -> str:
    """把观测到的 SPA URL 的 hash 路由改成目标 route（如 goods-list）。"""
    raw = (page_url or "").strip()
    route = (route or "").strip().lstrip("#/")
    if not raw or not route:
        return ""
    try:
        parsed = urlparse(raw)
    except Exception:
        return ""
    if not (parsed.scheme and parsed.netloc and parsed.path):
        return ""
    # 保留 path（…/index.html），只换 fragment；SPA 习惯 #/route
    frag = route if route.startswith("/") else f"/{route}"
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}#{frag}"


def guess_page_url_from_command(command: str = "", page_url: str = "") -> str:
    """按脚本意图选工作页 URL：goods-list 操作不要落到 goods-preview 观测页上。"""
    cmd = command or ""
    observed = (page_url or "").strip()
    goto_urls = [m.group("url") for m in _GOTO_URL_RE.finditer(cmd)]
    targets_list = bool(re.search(r"goods-list", cmd, re.I)) and not bool(
        re.search(r"goods-preview\?id=", cmd, re.I)
    )
    targets_preview = bool(re.search(r"goods-preview", cmd, re.I))
    if targets_list:
        for u in reversed(goto_urls):
            if "goods-list" in u:
                return u
        if "goods-list" in observed:
            return observed
        remapped = _remap_spa_hash_route(observed, "goods-list")
        if remapped:
            return remapped
        m = re.search(r"(https?://[^\s\"']+#/goods-list[^\s\"']*)", cmd)
        if m:
            return m.group(1).strip()
        return observed or (goto_urls[-1] if goto_urls else "")
    if targets_preview:
        for u in reversed(goto_urls):
            if "goods-preview" in u:
                return u
        if "goods-preview" in observed:
            return observed
        return observed or (goto_urls[-1] if goto_urls else "")
    if observed:
        return observed
    return (goto_urls[-1] if goto_urls else "").strip()


def _match_ui_page_for_url(project_id: int, page_url: str = ""):
    """按项目 + URL 片段匹配已有 UiPage。"""
    if not project_id or not (page_url or "").strip():
        return None
    try:
        from ui_automation.models import UiPage
    except Exception:
        return None
    raw, path, fragment, route_key = _normalize_page_url_parts(page_url)
    needles = [n for n in (fragment, path, route_key, raw) if n and len(n) >= 2]
    if not needles:
        return None
    qs = (
        UiPage.objects.filter(project_id=int(project_id))
        .exclude(url__isnull=True)
        .exclude(url="")
        .order_by("-id")[:120]
    )
    for page in qs:
        purl = str(page.url or "")
        pname = str(page.name or "")
        for n in needles:
            if n and (n in purl or n == pname or n in pname):
                return page
            if purl and purl in raw:
                return page
    return None


def _ensure_agent_exec_module(project_id: int):
    from ui_automation.models import UiModule

    mod = (
        UiModule.objects.filter(
            project_id=int(project_id), name=_AGENT_EXEC_MODULE_NAME, parent__isnull=True
        )
        .order_by("id")
        .first()
    )
    if mod is not None:
        return mod
    return UiModule.objects.create(
        project_id=int(project_id),
        name=_AGENT_EXEC_MODULE_NAME,
        parent=None,
        level=1,
    )


def ensure_ui_page_for_url(project_id: int, page_url: str = "", *, create: bool = True):
    """匹配或创建 UiPage，保证元素能落到 UI 自动化权威库。"""
    if not project_id:
        return None, False
    page_url = (page_url or "").strip()
    existing = _match_ui_page_for_url(int(project_id), page_url) if page_url else None
    if existing is not None:
        return existing, False
    if not create or not page_url:
        return None, False
    try:
        from ui_automation.models import UiPage
    except Exception:
        return None, False
    _raw, _path, _fragment, route_key = _normalize_page_url_parts(page_url)
    name = (route_key or "agent-page")[:64]
    # 同名已存在则复用并补 URL
    same_name = (
        UiPage.objects.filter(project_id=int(project_id), name=name)
        .order_by("-id")
        .first()
    )
    if same_name is not None:
        if page_url and not (same_name.url or "").strip():
            same_name.url = page_url[:2000]
            same_name.save(update_fields=["url", "updated_at"])
        return same_name, False
    module = _ensure_agent_exec_module(int(project_id))
    page = UiPage.objects.create(
        project_id=int(project_id),
        module=module,
        name=name,
        url=page_url[:2000],
        description="agent 执行自动沉淀页面",
    )
    return page, True


def absorb_playwright_executed_elements(
    facts: Optional[Dict[str, Any]],
    *,
    command: str = "",
    page_url: str = "",
    project_id: Any = None,
    tool_succeeded: bool = True,
    persist_db: bool = True,
) -> Dict[str, Any]:
    """用例/浏览器执行成功后：交互元素写入会话，并 upsert 到 UI 自动化 UiElement。"""
    out = dict(facts or {})
    if not tool_succeeded:
        logger.info(
            "exec_ui_element_absorb skipped reason=tool_not_succeeded "
            "command_len=%s",
            len(command or ""),
        )
        return out
    elements = extract_playwright_interacted_elements(command)
    if not elements:
        logger.info(
            "exec_ui_element_absorb skipped reason=no_interacted_elements "
            "command_len=%s page_url=%s",
            len(command or ""),
            (page_url or "")[:120],
        )
        return out

    pid = project_id
    if pid in (None, ""):
        pid = (
            (out.get("plan_input") or {}).get("project_id")
            if isinstance(out.get("plan_input"), dict)
            else None
        ) or out.get("project_id")
    try:
        pid_int = int(pid) if pid not in (None, "") else None
    except (TypeError, ValueError):
        pid_int = None

    resolved_url = guess_page_url_from_command(command, page_url)
    page = None
    page_created = False
    if persist_db and pid_int:
        page, page_created = ensure_ui_page_for_url(
            pid_int, resolved_url, create=True
        )

    remembered = 0
    persisted = 0
    for el in elements:
        payload = {
            **el,
            "page_id": getattr(page, "id", None) if page is not None else None,
            "project_id": pid_int,
            "source": "agent",
        }
        if page is not None and persist_db:
            try:
                from ui_automation.element_registry import upsert_ui_element

                row, _created = upsert_ui_element(
                    page,
                    name=str(el.get("name") or "unnamed"),
                    locator_type=str(el.get("locator_type") or "css"),
                    locator_value=str(el.get("locator_value") or ""),
                    source="agent",
                    status="active",
                    role_tag=str(el.get("role_tag") or "exec"),
                    description=f"agent-exec@{timezone.now().isoformat()}",
                )
                payload["id"] = row.id
                payload["element_id"] = row.id
                payload["page_id"] = page.id
                persisted += 1
            except Exception as exc:
                logger.warning("exec element upsert failed: %s", exc)
        out = remember_effective_element(
            out,
            payload,
            page_id=payload.get("page_id"),
            page_url=resolved_url,
        )
        remembered += 1

    meta = dict(out.get("exec_ui_element_absorb") or {})
    meta.update(
        {
            "at": timezone.now().isoformat(),
            "remembered": remembered,
            "persisted": persisted,
            "page_url": (resolved_url or "")[:240],
            "page_id": getattr(page, "id", None) if page is not None else None,
            "page_created": bool(page_created),
            "project_id": pid_int,
        }
    )
    out["exec_ui_element_absorb"] = meta
    if remembered:
        _names = [
            str(el.get("name") or el.get("locator_value") or "")[:48]
            for el in elements[:8]
        ]
        logger.info(
            "exec_ui_element_absorb remembered=%s persisted=%s page_id=%s "
            "page_created=%s project_id=%s page_url=%s names=%s",
            remembered,
            persisted,
            meta.get("page_id"),
            page_created,
            pid_int,
            (resolved_url or "")[:120],
            _names,
        )
    return out
