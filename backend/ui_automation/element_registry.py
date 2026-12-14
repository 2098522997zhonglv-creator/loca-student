"""UI 元素注册：定位去重 upsert、按页/项目解析（向量旁路二期）。

权威仍是 UiElement 表；同 page + 主定位键命中则更新，避免批量写入重复行。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from django.db import transaction

from ui_automation.models import UiElement, UiPage

_WS_RE = re.compile(r"\s+")


def normalize_locator_key(locator_type: str = "", locator_value: str = "") -> str:
    kind = (locator_type or "").strip().lower()
    value = _WS_RE.sub(" ", (locator_value or "").strip())
    return f"{kind}|{value}"


def _page_project_id(page: UiPage) -> int:
    return int(getattr(page, "project_id", None) or 0)


def serialize_element(el: UiElement) -> Dict[str, Any]:
    project_id = None
    try:
        project_id = int(el.page.project_id)  # type: ignore[attr-defined]
    except Exception:
        try:
            project_id = _page_project_id(
                UiPage.objects.only("project_id").get(pk=el.page_id)
            )
        except Exception:
            project_id = None
    return {
        "id": el.id,
        "page_id": el.page_id,
        "project_id": project_id,
        "name": el.name,
        "locator_type": el.locator_type,
        "locator_value": el.locator_value,
        "locator_index": el.locator_index,
        "locator_type_2": el.locator_type_2,
        "locator_value_2": el.locator_value_2,
        "locator_index_2": el.locator_index_2,
        "locator_type_3": el.locator_type_3,
        "locator_value_3": el.locator_value_3,
        "locator_index_3": el.locator_index_3,
        "wait_time": el.wait_time,
        "is_iframe": el.is_iframe,
        "iframe_locator": el.iframe_locator,
        "description": el.description,
        "status": getattr(el, "status", "active") or "active",
        "source": getattr(el, "source", "manual") or "manual",
        "role_tag": getattr(el, "role_tag", "") or "",
        "biz_tag": getattr(el, "biz_tag", "") or "",
    }


@transaction.atomic
def upsert_ui_element(
    page: UiPage,
    *,
    name: str,
    locator_type: str,
    locator_value: str,
    creator=None,
    source: str = "manual",
    status: str = "active",
    role_tag: str = "",
    biz_tag: str = "",
    description: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Tuple[UiElement, bool]:
    """同页主定位键去重：命中则更新，否则创建。返回 (element, created)。"""
    extra = dict(extra or {})
    key = normalize_locator_key(locator_type, locator_value)
    if not key or key == "|":
        raise ValueError("locator_type/locator_value 不能为空")
    name = (name or "").strip() or "unnamed"
    qs = UiElement.objects.select_for_update().filter(page=page)
    existing: Optional[UiElement] = None
    for row in qs:
        if normalize_locator_key(row.locator_type, row.locator_value) == key:
            existing = row
            break
    fields = {
        "name": name[:64],
        "locator_type": (locator_type or "xpath")[:20],
        "locator_value": locator_value,
        "status": status if status in {"active", "stale"} else "active",
        "source": source if source in {"manual", "agent", "import"} else "manual",
        "role_tag": (role_tag or "")[:32],
        "biz_tag": (biz_tag or "")[:64],
    }
    if description is not None:
        fields["description"] = description
    for k in (
        "locator_index",
        "locator_type_2",
        "locator_value_2",
        "locator_index_2",
        "locator_type_3",
        "locator_value_3",
        "locator_index_3",
        "wait_time",
        "is_iframe",
        "iframe_locator",
    ):
        if k in extra and extra[k] is not None:
            fields[k] = extra[k]
    if existing is None:
        el = UiElement.objects.create(page=page, creator=creator, **fields)
        return el, True
    for k, v in fields.items():
        setattr(existing, k, v)
    if creator and not existing.creator_id:
        existing.creator = creator
    existing.save()
    return existing, False


def batch_upsert_ui_elements(
    page: UiPage,
    elements: List[Dict[str, Any]],
    *,
    creator=None,
    default_source: str = "agent",
) -> Dict[str, Any]:
    created = 0
    updated = 0
    rows: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    for raw in elements or []:
        if not isinstance(raw, dict):
            errors.append({"error": "element_not_object", "raw": str(raw)[:120]})
            continue
        try:
            el, was_created = upsert_ui_element(
                page,
                name=str(raw.get("name") or ""),
                locator_type=str(raw.get("locator_type") or "xpath"),
                locator_value=str(raw.get("locator_value") or ""),
                creator=creator,
                source=str(raw.get("source") or default_source),
                status=str(raw.get("status") or "active"),
                role_tag=str(raw.get("role_tag") or ""),
                biz_tag=str(raw.get("biz_tag") or ""),
                description=raw.get("description"),
                extra=raw,
            )
            if was_created:
                created += 1
            else:
                updated += 1
            rows.append(serialize_element(el))
        except Exception as exc:
            errors.append(
                {
                    "name": raw.get("name"),
                    "error": str(exc)[:200],
                }
            )
    return {
        "created": created,
        "updated": updated,
        "total": created + updated,
        "data": rows,
        "errors": errors,
    }


def resolve_ui_elements(
    *,
    project_id: int,
    page_id: Optional[int] = None,
    name: str = "",
    query: str = "",
    status: str = "active",
    limit: int = 20,
) -> List[Dict[str, Any]]:
    """结构化解析：项目隔离 + 可选页过滤 + 名称/描述检索（非向量）。"""
    qs = UiElement.objects.select_related("page").filter(page__project_id=int(project_id))
    if page_id:
        qs = qs.filter(page_id=int(page_id))
    if status:
        qs = qs.filter(status=status)
    name = (name or "").strip()
    query = (query or "").strip()
    if name:
        qs = qs.filter(name__icontains=name)
    if query:
        from django.db.models import Q

        qs = qs.filter(
            Q(name__icontains=query)
            | Q(description__icontains=query)
            | Q(biz_tag__icontains=query)
            | Q(role_tag__icontains=query)
            | Q(locator_value__icontains=query)
        )
    qs = qs.order_by("-updated_at", "-id")[: max(1, min(int(limit or 20), 100))]
    return [serialize_element(el) for el in qs]


def mark_element_stale(element_id: int) -> Optional[Dict[str, Any]]:
    el = UiElement.objects.filter(pk=element_id).select_related("page").first()
    if not el:
        return None
    el.status = "stale"
    el.save(update_fields=["status", "updated_at"])
    return serialize_element(el)
