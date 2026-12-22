"""问答答案缓存：按项目、权限范围、知识库 UUID、文档版本区分。"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Dict, List, Optional

from orchestrator_integration.behavior_memory import (
    DENSE_VECTOR_NAME,
    _ensure_collection,
    _get_embeddings,
    _get_qdrant_client,
    collection_name_for_user,
    looks_like_user_correction,
    sanitize_behavior_text,
)
from orchestrator_integration.knowledge_scope import (
    normalize_kb_id,
    qa_cache_scope,
    scope_matches,
)

logger = logging.getLogger(__name__)

EVENT_TYPE = "kb_qa_answer"
HIT_THRESHOLD = 0.82
INVALIDATE_THRESHOLD = 0.72
ANSWER_MAX_LEN = 1200
QUESTION_MAX_LEN = 400


def _kb_id_int(knowledge_base_id) -> Optional[int]:
    """兼容旧调用。UUID 主键不能转整数，返回 None 表示应改走字符串键。"""
    text = normalize_kb_id(knowledge_base_id)
    if not text:
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def _qa_filter(scope: Dict[str, Any], *, active_only: bool = True):
    from qdrant_client.models import FieldCondition, Filter, MatchValue

    must = [
        FieldCondition(key="event_type", match=MatchValue(value=EVENT_TYPE)),
        FieldCondition(
            key="knowledge_base_id",
            match=MatchValue(value=str(scope["knowledge_base_id"])),
        ),
        FieldCondition(
            key="permission_scope",
            match=MatchValue(value=str(scope["permission_scope"])),
        ),
        FieldCondition(
            key="document_version",
            match=MatchValue(value=str(scope["document_version"])),
        ),
    ]
    if scope.get("project_id") is not None:
        must.append(
            FieldCondition(
                key="project_id", match=MatchValue(value=int(scope["project_id"]))
            )
        )
    if active_only:
        must.append(FieldCondition(key="active", match=MatchValue(value=True)))
    return Filter(must=must)


def _event_scope_qs(scope: Dict[str, Any], *, active_only: bool = True):
    from .models import UserBehaviorEvent

    qs = UserBehaviorEvent.objects.filter(
        user_id=scope["user_id"], event_type=EVENT_TYPE
    )
    if scope.get("project_id") is not None:
        qs = qs.filter(project_id=scope["project_id"])
    events = []
    for event in qs.order_by("-created_at")[:80]:
        meta = dict(event.metadata or {})
        if active_only and meta.get("active") is False:
            continue
        if not scope_matches(meta, scope):
            continue
        events.append(event)
    return events


def _hit_from_event(event, question: str, score: float = 1.0) -> Optional[Dict[str, Any]]:
    meta = dict(event.metadata or {})
    answer = sanitize_behavior_text(meta.get("answer") or "", max_len=ANSWER_MAX_LEN)
    if not answer:
        return None
    return {
        "id": str(event.vector_id or event.id),
        "score": float(score),
        "question": event.summary_text or question,
        "answer": answer,
        "sources": meta.get("sources") or [],
        "knowledge_base_id": meta.get("knowledge_base_id"),
        "project_id": event.project_id,
        "permission_scope": meta.get("permission_scope"),
        "document_version": meta.get("document_version"),
        "source_labels": meta.get("source_labels") or [],
    }


def lookup_kb_qa_answer(
    user_id: int,
    knowledge_base_id,
    question: str,
    *,
    threshold: float = HIT_THRESHOLD,
    project_id: Optional[int] = None,
    permission_scope: Optional[str] = None,
    document_version: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """按问句检索同项目、同权限、同知识库、同文档版本的有效历史答案。"""
    scope = qa_cache_scope(
        user_id=user_id,
        knowledge_base_id=knowledge_base_id,
        project_id=project_id,
        permission_scope=permission_scope,
        document_version=document_version,
    )
    q = sanitize_behavior_text(question or "", max_len=QUESTION_MAX_LEN)
    if not scope or len(q) < 2:
        return None

    collection = collection_name_for_user(user_id)
    try:
        client = _get_qdrant_client()
        collection_ready = False
        try:
            collection_ready = bool(client.collection_exists(collection))
        except Exception:
            try:
                client.get_collection(collection)
                collection_ready = True
            except Exception:
                collection_ready = False

        if collection_ready:
            embeddings = _get_embeddings()
            vector = embeddings.embed_query(q)
            from qdrant_client.models import NamedVector

            hits = client.search(
                collection_name=collection,
                query_vector=NamedVector(name=DENSE_VECTOR_NAME, vector=vector),
                query_filter=_qa_filter(scope, active_only=True),
                limit=3,
                with_payload=True,
            )
            if hits:
                best = hits[0]
                score = float(best.score or 0.0)
                payload = best.payload or {}
                if score >= float(threshold) and scope_matches(payload, scope):
                    answer = sanitize_behavior_text(
                        payload.get("answer") or "", max_len=ANSWER_MAX_LEN
                    )
                    if answer:
                        result = {
                            "id": str(best.id),
                            "score": score,
                            "question": payload.get("summary_text") or q,
                            "answer": answer,
                            "sources": payload.get("sources") or [],
                            "knowledge_base_id": scope["knowledge_base_id"],
                            "project_id": scope.get("project_id"),
                            "permission_scope": scope.get("permission_scope"),
                            "document_version": scope.get("document_version"),
                            "source_labels": payload.get("source_labels") or [],
                        }
                        logger.info(
                            "QA 缓存命中 user=%s kb=%s project=%s version=%s score=%.3f",
                            user_id,
                            scope["knowledge_base_id"],
                            scope.get("project_id"),
                            scope.get("document_version"),
                            score,
                        )
                        return result
    except Exception as e:
        logger.warning(
            "QA 缓存向量检索失败 user=%s kb=%s: %s", user_id, knowledge_base_id, e
        )

    for event in _event_scope_qs(scope, active_only=True):
        if sanitize_behavior_text(event.summary_text or "", max_len=QUESTION_MAX_LEN) == q:
            hit = _hit_from_event(event, q, score=1.0)
            if hit:
                logger.info(
                    "QA 缓存事件命中 user=%s kb=%s project=%s version=%s",
                    user_id,
                    scope["knowledge_base_id"],
                    scope.get("project_id"),
                    scope.get("document_version"),
                )
                return hit
    return None


def format_cached_answer_context(hit: Dict[str, Any]) -> str:
    """注入 system prompt 的历史答案块。"""
    if not hit:
        return ""
    answer = hit.get("answer") or ""
    sources = hit.get("source_labels") or hit.get("sources") or []
    score = hit.get("score")
    score_s = f"{score:.3f}" if isinstance(score, float) else "-"
    src_line = ""
    if sources:
        names = "、".join(str(s) for s in sources[:5] if s)
        if names:
            src_line = f"\n- 历史来源文档: {names}"
    version = hit.get("document_version") or ""
    version_line = f"\n- 文档版本: {version}" if version else ""
    return (
        "## 历史已答（同项目同权限同知识库同文档版本缓存）\n"
        f"- 相似度: {score_s}{version_line}\n"
        f"- 请优先沿用下方结论回答，并保留来源标注；不要再调 knowledge_search，"
        f"除非用户明确要求换答案/再查库，或文档版本已变化。{src_line}\n\n"
        f"{answer}"
    )


def record_kb_qa_answer(
    user_id: int,
    knowledge_base_id,
    question: str,
    answer: str,
    *,
    project_id: Optional[int] = None,
    sources: Optional[List[str]] = None,
    permission_scope: Optional[str] = None,
    document_version: Optional[str] = None,
    source_labels: Optional[List[str]] = None,
) -> Optional[str]:
    """写入一条有效问答缓存（向量按问句嵌入）。"""
    scope = qa_cache_scope(
        user_id=user_id,
        knowledge_base_id=knowledge_base_id,
        project_id=project_id,
        permission_scope=permission_scope,
        document_version=document_version,
    )
    q = sanitize_behavior_text(question or "", max_len=QUESTION_MAX_LEN)
    a = sanitize_behavior_text(answer or "", max_len=ANSWER_MAX_LEN)
    if not scope or len(q) < 2 or len(a) < 20:
        return None

    if len(a) < 40 and "来源" not in a and "《" not in a:
        return None

    from .models import UserBehaviorEvent

    vector_id = str(uuid.uuid4())
    srcs = [str(s) for s in (sources or []) if s][:8]
    labels = [str(s) for s in (source_labels or srcs) if s][:8]
    meta = {
        "knowledge_base_id": scope["knowledge_base_id"],
        "project_id": scope.get("project_id"),
        "permission_scope": scope["permission_scope"],
        "document_version": scope["document_version"],
        "active": True,
        "sources": srcs,
        "source_labels": labels,
        "answer_len": len(a),
        "answer": a[:500],
    }

    try:
        event = UserBehaviorEvent.objects.create(
            user_id=user_id,
            project_id=scope.get("project_id"),
            event_type=EVENT_TYPE,
            summary_text=q,
            metadata=meta,
            vector_id=vector_id,
        )
    except Exception as e:
        logger.warning("写入 QA 缓存事件失败: %s", e)
        return None

    try:
        embeddings = _get_embeddings()
        vector = embeddings.embed_query(q)
        client = _get_qdrant_client()
        collection = collection_name_for_user(user_id)
        _ensure_collection(client, collection, len(vector))

        from qdrant_client.models import PointStruct

        client.upsert(
            collection_name=collection,
            points=[
                PointStruct(
                    id=vector_id,
                    vector={DENSE_VECTOR_NAME: vector},
                    payload={
                        "event_id": event.id,
                        "event_type": EVENT_TYPE,
                        "summary_text": q,
                        "answer": a,
                        "sources": srcs,
                        "source_labels": labels,
                        "knowledge_base_id": scope["knowledge_base_id"],
                        "project_id": scope.get("project_id"),
                        "permission_scope": scope["permission_scope"],
                        "document_version": scope["document_version"],
                        "active": True,
                        "user_id": user_id,
                        "metadata": meta,
                    },
                )
            ],
        )
        logger.info(
            "QA 缓存已写入 user=%s kb=%s project=%s version=%s id=%s",
            user_id,
            scope["knowledge_base_id"],
            scope.get("project_id"),
            scope.get("document_version"),
            vector_id,
        )
        return vector_id
    except Exception as e:
        logger.warning("QA 缓存向量写入失败（事件已落库） user=%s: %s", user_id, e)
        return vector_id


def _deactivate_event(event) -> None:
    meta = dict(event.metadata or {})
    meta["active"] = False
    event.metadata = meta
    event.save(update_fields=["metadata"])


def _deactivate_qdrant_hit(client, collection: str, hit) -> None:
    from qdrant_client.models import PointStruct

    payload = dict(hit.payload or {})
    payload["active"] = False
    meta = dict(payload.get("metadata") or {})
    meta["active"] = False
    payload["metadata"] = meta
    points = client.retrieve(
        collection_name=collection,
        ids=[hit.id],
        with_vectors=True,
    )
    if not points:
        return
    pt = points[0]
    vec = pt.vector
    client.upsert(
        collection_name=collection,
        points=[
            PointStruct(
                id=hit.id,
                vector=vec if isinstance(vec, dict) else {DENSE_VECTOR_NAME: vec},
                payload=payload,
            )
        ],
    )
    event_id = payload.get("event_id")
    if event_id:
        try:
            from .models import UserBehaviorEvent

            ev = UserBehaviorEvent.objects.filter(id=event_id).first()
            if ev:
                _deactivate_event(ev)
        except Exception:
            pass


def invalidate_kb_qa_answers(
    user_id: int,
    knowledge_base_id,
    query: str,
    *,
    threshold: float = INVALIDATE_THRESHOLD,
    project_id: Optional[int] = None,
    permission_scope: Optional[str] = None,
    document_version: Optional[str] = None,
) -> int:
    """纠错时：将同范围相近问句的缓存标为失效。返回失效条数。"""
    scope = qa_cache_scope(
        user_id=user_id,
        knowledge_base_id=knowledge_base_id,
        project_id=project_id,
        permission_scope=permission_scope,
        document_version=document_version,
    )
    q = sanitize_behavior_text(query or "", max_len=QUESTION_MAX_LEN)
    if not scope or len(q) < 2:
        return 0

    inactivated = 0
    collection = collection_name_for_user(user_id)
    try:
        client = _get_qdrant_client()
        collection_ready = False
        try:
            collection_ready = bool(client.collection_exists(collection))
        except Exception:
            collection_ready = False
        if collection_ready:
            embeddings = _get_embeddings()
            vector = embeddings.embed_query(q)
            from qdrant_client.models import NamedVector

            hits = client.search(
                collection_name=collection,
                query_vector=NamedVector(name=DENSE_VECTOR_NAME, vector=vector),
                query_filter=_qa_filter(scope, active_only=True),
                limit=8,
                with_payload=True,
            )
            for hit in hits:
                score = float(hit.score or 0.0)
                if score < float(threshold):
                    continue
                if not scope_matches(hit.payload or {}, scope):
                    continue
                _deactivate_qdrant_hit(client, collection, hit)
                inactivated += 1
    except Exception as e:
        logger.warning("QA 缓存向量失效失败 user=%s: %s", user_id, e)

    seen_ids = set()
    for event in _event_scope_qs(scope, active_only=True):
        summary = sanitize_behavior_text(
            event.summary_text or "", max_len=QUESTION_MAX_LEN
        )
        if summary == q or (q in summary) or (summary in q):
            if event.id in seen_ids:
                continue
            _deactivate_event(event)
            seen_ids.add(event.id)
            inactivated += 1

    if inactivated:
        logger.info(
            "QA 缓存纠错失效 user=%s kb=%s project=%s count=%s",
            user_id,
            scope["knowledge_base_id"],
            scope.get("project_id"),
            inactivated,
        )
    return inactivated


def invalidate_kb_qa_answers_for_kb(knowledge_base_id) -> int:
    """文档版本变化后，失效该知识库上版本已过期的缓存。"""
    from orchestrator_integration.knowledge_scope import knowledge_base_document_version
    from .models import UserBehaviorEvent

    kb_id = normalize_kb_id(knowledge_base_id)
    if not kb_id:
        return 0
    current = knowledge_base_document_version(kb_id)
    inactivated = 0
    events = UserBehaviorEvent.objects.filter(event_type=EVENT_TYPE).order_by(
        "-created_at"
    )[:400]
    for event in events:
        meta = dict(event.metadata or {})
        if meta.get("active") is False:
            continue
        if str(meta.get("knowledge_base_id") or "") != kb_id:
            continue
        if str(meta.get("document_version") or "") == str(current):
            continue
        _deactivate_event(event)
        inactivated += 1
        try:
            client = _get_qdrant_client()
            collection = collection_name_for_user(event.user_id)
            if event.vector_id and client.collection_exists(collection):
                points = client.retrieve(
                    collection_name=collection,
                    ids=[event.vector_id],
                    with_payload=True,
                    with_vectors=True,
                )
                if points:
                    class _Hit:
                        id = points[0].id
                        payload = points[0].payload

                    _deactivate_qdrant_hit(client, collection, _Hit())
        except Exception:
            pass
    if inactivated:
        logger.info(
            "QA 缓存因文档版本变化失效 kb=%s version=%s count=%s",
            kb_id,
            current,
            inactivated,
        )
    return inactivated


def should_invalidate_for_message(message: str) -> bool:
    return looks_like_user_correction(message)


def extract_sources_from_answer(answer: str) -> List[str]:
    """从回答文本弱提取《文档名》来源。"""
    import re

    if not answer:
        return []
    return list(dict.fromkeys(re.findall(r"《([^》]{1,80})》", answer)))[:8]
