"""会话级「已生效 UI 元素」表：agent 进行中优先于权威库 / 向量召回。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from django.utils import timezone

EFFECTIVE_KEY = "effective_ui_elements"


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
