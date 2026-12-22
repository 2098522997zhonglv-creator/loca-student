"""知识库作用域：项目、权限、UUID 主键、文档版本。"""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


def normalize_kb_id(knowledge_base_id) -> Optional[str]:
    """知识库主键统一成非空字符串。UUID 不得再转成整数。"""
    if knowledge_base_id in (None, "", 0, "0"):
        return None
    text = str(knowledge_base_id).strip()
    return text or None


def normalize_project_id(project_id) -> Optional[int]:
    if project_id in (None, "", 0, "0"):
        return None
    try:
        return int(project_id)
    except (TypeError, ValueError):
        return None


def permission_scope_for(user_id, project_id) -> str:
    """当前用户在该项目上的权限范围，用作缓存键的一部分。"""
    pid = normalize_project_id(project_id)
    if not user_id or not pid:
        return "none"
    try:
        from django.contrib.auth import get_user_model
        from projects.models import Project, ProjectMember

        User = get_user_model()
        if User.objects.filter(pk=user_id, is_superuser=True).exists():
            return "superuser"
        member = (
            ProjectMember.objects.filter(project_id=pid, user_id=user_id)
            .only("role")
            .first()
        )
        if member and member.role:
            return str(member.role)
        if Project.objects.filter(pk=pid, creator_id=user_id).exists():
            return "owner"
    except Exception as exc:
        logger.debug("permission_scope_for skipped: %s", exc)
    return "none"


def knowledge_base_document_version(knowledge_base_id) -> str:
    """按库内文档处理时间、钉钉外部修改时间和归档状态生成版本指纹。"""
    kb_id = normalize_kb_id(knowledge_base_id)
    if not kb_id:
        return "none"
    try:
        from knowledge.models import DingTalkSyncBinding, Document

        rows = list(
            Document.objects.filter(knowledge_base_id=kb_id)
            .order_by("id")
            .values_list(
                "id",
                "status",
                "processed_at",
                "external_modified_at",
                "word_count",
                "is_archived",
                "title",
                "document_type",
            )
        )
        binding = (
            DingTalkSyncBinding.objects.filter(knowledge_base_id=kb_id)
            .values_list("last_synced_at", "last_status")
            .first()
        )
        parts = []
        for row in rows:
            parts.append(
                "|".join("" if item is None else str(item) for item in row)
            )
        if binding:
            parts.append(
                "dingtalk|"
                + "|".join("" if item is None else str(item) for item in binding)
            )
        digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()
        return digest[:16]
    except Exception as exc:
        logger.debug("knowledge_base_document_version skipped: %s", exc)
        return "unknown"


def bind_knowledge_base_to_project(knowledge_base_id, project_id) -> Optional[str]:
    """知识库必须属于当前项目；跨项目 ID 不挂载。"""
    kb_id = normalize_kb_id(knowledge_base_id)
    pid = normalize_project_id(project_id)
    if not kb_id:
        return None
    try:
        from knowledge.models import KnowledgeBase

        kb = KnowledgeBase.objects.filter(id=kb_id).only("id", "project_id").first()
        if kb is None:
            return None
        if pid is not None and int(kb.project_id) != int(pid):
            logger.info(
                "拒绝跨项目知识库 kb=%s kb_project=%s request_project=%s",
                kb_id,
                kb.project_id,
                pid,
            )
            return None
        return str(kb.id)
    except Exception as exc:
        logger.debug("bind_knowledge_base_to_project skipped: %s", exc)
        return None


def resolve_bound_knowledge_base_id(
    knowledge_base_id, project_id, *, auto_mount: bool = True
) -> Optional[str]:
    """先校验请求库属于当前项目；不匹配时再按项目自动挂载。"""
    bound = bind_knowledge_base_to_project(knowledge_base_id, project_id)
    if bound:
        return bound
    if not auto_mount or not project_id:
        return None
    try:
        from knowledge.langgraph_integration import resolve_project_knowledge_base_id

        resolved = resolve_project_knowledge_base_id(project_id)
        return bind_knowledge_base_to_project(resolved, project_id)
    except Exception as exc:
        logger.debug("resolve_bound_knowledge_base_id skipped: %s", exc)
        return None


def qa_cache_scope(
    *,
    user_id,
    knowledge_base_id,
    project_id=None,
    permission_scope: Optional[str] = None,
    document_version: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    kb_id = normalize_kb_id(knowledge_base_id)
    if not user_id or not kb_id:
        return None
    pid = normalize_project_id(project_id)
    scope = permission_scope or permission_scope_for(user_id, pid)
    version = document_version or knowledge_base_document_version(kb_id)
    return {
        "user_id": int(user_id),
        "project_id": pid,
        "permission_scope": str(scope or "none"),
        "knowledge_base_id": kb_id,
        "document_version": str(version or "unknown"),
    }


def scope_matches(payload: Optional[Dict[str, Any]], scope: Dict[str, Any]) -> bool:
    data = payload or {}
    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    merged = {**meta, **data}
    if str(merged.get("knowledge_base_id") or "") != str(scope["knowledge_base_id"]):
        return False
    if str(merged.get("permission_scope") or "") != str(scope["permission_scope"]):
        return False
    if str(merged.get("document_version") or "") != str(scope["document_version"]):
        return False
    left = merged.get("project_id")
    right = scope.get("project_id")
    if left in (None, "", 0, "0") and right in (None, "", 0, "0"):
        return True
    try:
        return int(left) == int(right)
    except (TypeError, ValueError):
        return str(left or "") == str(right or "")


def enrich_document_source_metadata(metadata: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """补齐来源类型和文档版本，供预检索与 knowledge_search 标注。"""
    meta = dict(metadata or {})
    doc_id = meta.get("document_id")
    if not doc_id:
        return meta
    try:
        from knowledge.models import Document

        doc = (
            Document.objects.filter(id=doc_id)
            .only(
                "id",
                "title",
                "document_type",
                "processed_at",
                "external_modified_at",
                "external_id",
                "external_url",
            )
            .first()
        )
        if doc is None:
            return meta
        meta.setdefault("source", doc.title)
        meta.setdefault("title", doc.title)
        meta["document_type"] = doc.document_type
        if doc.external_id:
            meta["external_id"] = doc.external_id
        version = doc.external_modified_at or doc.processed_at
        if version is not None:
            meta["document_version"] = version.isoformat()
        if doc.document_type == "dingtalk":
            meta["source_kind"] = "dingtalk"
    except Exception as exc:
        logger.debug("enrich_document_source_metadata skipped: %s", exc)
    return meta


def format_source_label(metadata: Optional[Dict[str, Any]], fallback: str = "") -> str:
    meta = enrich_document_source_metadata(metadata)
    source = str(meta.get("source") or meta.get("title") or fallback or "未知来源")
    version = str(meta.get("document_version") or "")
    if meta.get("document_type") == "dingtalk" or meta.get("source_kind") == "dingtalk":
        label = f"钉钉文档《{source}》"
    else:
        label = f"《{source}》" if source and not source.startswith("《") else source
    if version:
        label += f"（版本 {version}）"
    return label


def invalidate_stale_kb_qa_cache(knowledge_base_id) -> int:
    """文档版本变化后，失效该库上版本不一致的问答缓存。"""
    kb_id = normalize_kb_id(knowledge_base_id)
    if not kb_id:
        return 0
    try:
        from orchestrator_integration.qa_answer_cache import (
            invalidate_kb_qa_answers_for_kb,
        )

        return int(invalidate_kb_qa_answers_for_kb(kb_id) or 0)
    except Exception as exc:
        logger.debug("invalidate_stale_kb_qa_cache skipped: %s", exc)
        return 0
