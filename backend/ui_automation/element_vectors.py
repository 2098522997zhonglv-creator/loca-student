"""UI 元素 Qdrant 旁路：按项目分 collection，写入权威表后异步可同步。

检索必须带 project_id；向量只负责候选，定位真身仍读 UiElement。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

DENSE_VECTOR_NAME = "dense"
COLLECTION_PREFIX = "ui_elements_p"


def collection_name_for_project(project_id: int) -> str:
    return f"{COLLECTION_PREFIX}{int(project_id)}"


def _get_embeddings():
    from knowledge.services import VectorStoreManager

    dummy = VectorStoreManager.__new__(VectorStoreManager)
    dummy.global_config = VectorStoreManager._get_global_config()
    return dummy._get_embeddings_instance()


def _get_qdrant_client():
    from knowledge.services import VectorStoreManager

    return VectorStoreManager._new_qdrant_client()


def _ensure_collection(client, collection: str, vector_size: int) -> None:
    from qdrant_client.models import Distance, VectorParams

    try:
        exists = bool(client.collection_exists(collection))
    except Exception:
        try:
            client.get_collection(collection)
            exists = True
        except Exception:
            exists = False
    if exists:
        return
    client.create_collection(
        collection_name=collection,
        vectors_config={
            DENSE_VECTOR_NAME: VectorParams(size=vector_size, distance=Distance.COSINE)
        },
    )
    logger.info("创建 UI 元素向量集合: %s dim=%s", collection, vector_size)


def element_embed_text(el) -> str:
    page_name = ""
    try:
        page_name = str(getattr(el.page, "name", "") or "")
    except Exception:
        page_name = ""
    parts = [
        page_name,
        str(getattr(el, "name", "") or ""),
        str(getattr(el, "description", "") or ""),
        str(getattr(el, "role_tag", "") or ""),
        str(getattr(el, "biz_tag", "") or ""),
        f"{getattr(el, 'locator_type', '')}:{getattr(el, 'locator_value', '')}",
    ]
    return " ".join(p for p in parts if p).strip()


def upsert_element_vector(el) -> bool:
    """权威行同步到向量库；失败只打日志，不挡写入。"""
    try:
        project_id = int(el.page.project_id)
    except Exception:
        try:
            from ui_automation.models import UiPage

            project_id = int(
                UiPage.objects.only("project_id").get(pk=el.page_id).project_id
            )
        except Exception as exc:
            logger.warning("元素向量跳过：无 project_id element=%s err=%s", el.id, exc)
            return False
    if project_id <= 0 or not el.id:
        return False
    if str(getattr(el, "status", "active") or "active") == "stale":
        return delete_element_vector(project_id, int(el.id))

    text = element_embed_text(el)
    if not text:
        return False
    try:
        embeddings = _get_embeddings()
        vector = embeddings.embed_query(text)
        client = _get_qdrant_client()
        collection = collection_name_for_project(project_id)
        _ensure_collection(client, collection, len(vector))
        from qdrant_client.models import PointStruct

        client.upsert(
            collection_name=collection,
            points=[
                PointStruct(
                    id=int(el.id),
                    vector={DENSE_VECTOR_NAME: vector},
                    payload={
                        "element_id": int(el.id),
                        "project_id": project_id,
                        "page_id": int(el.page_id),
                        "name": str(el.name or ""),
                        "status": str(getattr(el, "status", "active") or "active"),
                        "source": str(getattr(el, "source", "") or ""),
                        "role_tag": str(getattr(el, "role_tag", "") or ""),
                        "biz_tag": str(getattr(el, "biz_tag", "") or ""),
                        "locator_type": str(el.locator_type or ""),
                        "locator_value": str(el.locator_value or "")[:500],
                        "text": text[:1000],
                    },
                )
            ],
        )
        return True
    except Exception as exc:
        logger.warning(
            "UI 元素向量写入失败 element=%s project=%s: %s",
            getattr(el, "id", None),
            project_id,
            exc,
        )
        return False


def delete_element_vector(project_id: int, element_id: int) -> bool:
    if not project_id or not element_id:
        return False
    collection = collection_name_for_project(int(project_id))
    try:
        client = _get_qdrant_client()
        try:
            if not client.collection_exists(collection):
                return True
        except Exception:
            try:
                client.get_collection(collection)
            except Exception:
                return True
        client.delete(
            collection_name=collection,
            points_selector=[int(element_id)],
        )
        return True
    except Exception as exc:
        logger.warning(
            "UI 元素向量删除失败 element=%s project=%s: %s",
            element_id,
            project_id,
            exc,
        )
        return False


def search_element_vectors(
    project_id: int,
    query: str,
    *,
    page_id: Optional[int] = None,
    top_k: int = 8,
) -> List[Dict[str, Any]]:
    query = (query or "").strip()
    if not project_id or not query:
        return []
    collection = collection_name_for_project(int(project_id))
    try:
        client = _get_qdrant_client()
        try:
            if not client.collection_exists(collection):
                return []
        except Exception:
            try:
                client.get_collection(collection)
            except Exception:
                return []

        embeddings = _get_embeddings()
        vector = embeddings.embed_query(query)
        from qdrant_client.models import (
            FieldCondition,
            Filter,
            MatchValue,
            NamedVector,
        )

        must = [
            FieldCondition(key="project_id", match=MatchValue(value=int(project_id))),
            FieldCondition(key="status", match=MatchValue(value="active")),
        ]
        if page_id:
            must.append(
                FieldCondition(key="page_id", match=MatchValue(value=int(page_id)))
            )
        hits = client.search(
            collection_name=collection,
            query_vector=NamedVector(name=DENSE_VECTOR_NAME, vector=vector),
            query_filter=Filter(must=must),
            limit=max(1, min(int(top_k or 8), 20)),
            with_payload=True,
        )
        out: List[Dict[str, Any]] = []
        for hit in hits:
            payload = hit.payload or {}
            out.append(
                {
                    "id": int(payload.get("element_id") or hit.id or 0),
                    "score": float(hit.score or 0.0),
                    "page_id": payload.get("page_id"),
                    "project_id": payload.get("project_id"),
                    "name": payload.get("name") or "",
                    "locator_type": payload.get("locator_type") or "",
                    "locator_value": payload.get("locator_value") or "",
                    "role_tag": payload.get("role_tag") or "",
                    "biz_tag": payload.get("biz_tag") or "",
                    "status": payload.get("status") or "active",
                    "source": "vector",
                }
            )
        return out
    except Exception as exc:
        logger.warning("UI 元素向量检索失败 project=%s: %s", project_id, exc)
        return []


def reindex_project_elements(project_id: int, *, limit: int = 5000) -> Dict[str, int]:
    from ui_automation.models import UiElement

    qs = (
        UiElement.objects.select_related("page")
        .filter(page__project_id=int(project_id), status="active")
        .order_by("id")[: max(1, min(int(limit or 5000), 20000))]
    )
    ok = 0
    fail = 0
    for el in qs:
        if upsert_element_vector(el):
            ok += 1
        else:
            fail += 1
    return {"ok": ok, "fail": fail, "total": ok + fail}
