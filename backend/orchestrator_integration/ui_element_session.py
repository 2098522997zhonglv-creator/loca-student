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
    """读取顺序：会话已生效 → 权威库结构化检索。"""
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
    db_hits: List[Dict[str, Any]] = []
    try:
        from ui_automation.element_registry import resolve_ui_elements

        db_hits = resolve_ui_elements(
            project_id=int(project_id),
            page_id=int(page_id) if page_id else None,
            name=name,
            query=query,
            status="active",
            limit=limit,
        )
    except Exception:
        db_hits = []
    # 会话优先：去掉与会话同 element_id / 同定位的库重复
    session_keys = {
        (
            str(r.get("element_id") or r.get("id") or ""),
            f"{r.get('locator_type')}|{r.get('locator_value')}",
        )
        for r in session_hits
    }
    db_only = []
    for row in db_hits:
        k = (
            str(row.get("id") or ""),
            f"{row.get('locator_type')}|{row.get('locator_value')}",
        )
        if k in session_keys or ("", k[1]) in {
            ("", f"{r.get('locator_type')}|{r.get('locator_value')}")
            for r in session_hits
        }:
            continue
        db_only.append(row)
    return {
        "session": session_hits,
        "catalog": db_only[: max(1, min(int(limit or 10), 50))],
        "order": ["session", "catalog", "live_snapshot"],
        "note": "向量召回为二期；当前结构化检索 + 会话已生效表",
    }
