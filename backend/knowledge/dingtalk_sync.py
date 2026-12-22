"""钉钉知识库同步：增量对齐本地 Document。"""
from __future__ import annotations

import logging
from typing import Any, Dict, Set

from django.utils import timezone

from .dingtalk_client import (
    DingTalkAPIError,
    DingTalkClient,
    parse_dingtalk_modified_time,
)
from .models import DingTalkSyncBinding, Document
from .services import KnowledgeBaseService

logger = logging.getLogger(__name__)


class DingTalkFolderImported(Exception):
    """处理链路中识别到文件夹并已完成子文档同步。"""

    def __init__(self, report: Dict[str, Any]):
        self.report = report or {}
        super().__init__(
            f"folder_imported:{self.report.get('folder_name') or self.report.get('folder_node_id')}"
        )


def archive_document(document: Document) -> None:
    """软归档：删向量并标记 is_archived。"""
    if document.is_archived:
        return
    try:
        service = KnowledgeBaseService(document.knowledge_base)
        service.vector_manager.delete_document(document)
    except Exception as e:
        logger.warning("归档时删除向量失败 doc=%s: %s", document.id, e)
    document.chunks.all().delete()
    document.is_archived = True
    document.save(update_fields=["is_archived"])


def upsert_dingtalk_document(
    *,
    knowledge_base,
    node: Dict[str, Any],
    uploader=None,
    path: str = "",
    process: bool = True,
) -> tuple[Document, str]:
    """
    按 external_id 创建或更新钉钉文档。
    返回 (document, action) action in created|updated|skipped|failed
    """
    node_id = node.get("nodeId")
    if not node_id:
        return None, "failed"  # type: ignore

    title = (node.get("name") or node_id)[:200]
    url = node.get("url") or ""
    workspace_id = node.get("workspaceId") or ""
    modified_at = parse_dingtalk_modified_time(node)

    existing = Document.objects.filter(
        knowledge_base=knowledge_base,
        document_type="dingtalk",
        external_id=node_id,
    ).first()

    if existing:
        changed = False
        if existing.is_archived:
            existing.is_archived = False
            changed = True
        if title and existing.title != title:
            existing.title = title
            changed = True
        if url and existing.url != url:
            existing.url = url
            existing.external_url = url
            changed = True
        if path and existing.external_path != path:
            existing.external_path = path[:500]
            changed = True
        need_reprocess = False
        if modified_at and (
            not existing.external_modified_at
            or modified_at > existing.external_modified_at
        ):
            existing.external_modified_at = modified_at
            need_reprocess = True
            changed = True
        elif not existing.external_modified_at and modified_at:
            existing.external_modified_at = modified_at
            changed = True

        if changed:
            existing.save()
        if need_reprocess or existing.status == "failed":
            existing.status = "pending"
            existing.error_message = ""
            existing.save(update_fields=["status", "error_message"])
            if process:
                _process_now(existing)
            _invalidate_kb_cache_after_document_change(knowledge_base)
            return existing, "updated"
        if changed:
            _invalidate_kb_cache_after_document_change(knowledge_base)
        return existing, "skipped"

    doc = Document.objects.create(
        knowledge_base=knowledge_base,
        title=title,
        document_type="dingtalk",
        url=url or None,
        external_id=node_id,
        external_workspace_id=workspace_id or None,
        external_url=url or None,
        external_path=(path[:500] if path else None),
        external_modified_at=modified_at,
        uploader=uploader,
        status="pending",
    )
    if process:
        _process_now(doc)
    _invalidate_kb_cache_after_document_change(knowledge_base)
    return doc, "created"


def _invalidate_kb_cache_after_document_change(knowledge_base) -> None:
    """钉钉文档更新后让问答缓存失效，下一轮按新版本重查。"""
    try:
        from orchestrator_integration.knowledge_scope import (
            invalidate_stale_kb_qa_cache,
        )

        kb_id = getattr(knowledge_base, "id", knowledge_base)
        invalidate_stale_kb_qa_cache(kb_id)
    except Exception as exc:
        logger.debug("钉钉文档更新后失效问答缓存跳过: %s", exc)


def _process_now(document: Document) -> None:
    """向量化文档。嵌入式 Qdrant 在 Celery worker 中无法与 Web 共享目录锁，改为标记待 Web 重建。"""
    import sys

    from .services import VectorStoreManager

    argv = " ".join(sys.argv).lower()
    in_worker = "celery" in argv and "worker" in argv
    if VectorStoreManager.using_embedded_qdrant() and in_worker:
        # 保留 completed，便于 Web 检索时按「集合空/分块不一致」自动重建
        document.status = "completed"
        document.error_message = "deferred_embedded_qdrant_reindex"
        document.save(update_fields=["status", "error_message"])
        logger.warning(
            "嵌入式 Qdrant：Celery worker 跳过向量写入，等待 Web 检索重建 doc_id=%s",
            document.id,
        )
        return

    service = KnowledgeBaseService(document.knowledge_base)
    service.process_document(document)


def sync_binding(binding_id: str, uploader=None) -> Dict[str, Any]:
    """执行一次绑定同步，返回报告字典。"""
    binding = DingTalkSyncBinding.objects.select_related("knowledge_base").get(
        id=binding_id
    )
    report: Dict[str, Any] = {
        "created": 0,
        "updated": 0,
        "skipped": 0,
        "failed": 0,
        "archived": 0,
        "ignored": 0,
        "errors": [],
    }

    binding.last_status = "running"
    binding.last_error = ""
    binding.save(update_fields=["last_status", "last_error", "updated_at"])

    try:
        client = DingTalkClient()
        client.ensure_enabled()

        root_node_id = (binding.root_node_id or "").strip()
        if not root_node_id:
            ws = client.get_workspace(binding.workspace_id)
            root_node_id = ws.get("rootNodeId") or ws.get("root_node_id") or ""
            if not binding.workspace_name:
                binding.workspace_name = (
                    ws.get("name") or ws.get("workspaceName") or ""
                )[:200]
            if not root_node_id:
                raise DingTalkAPIError(
                    f"知识库 {binding.workspace_id} 缺少 rootNodeId，请在绑定中填写 root_node_id"
                )

        seen_ids: Set[str] = set()
        for node in client.walk_nodes(root_node_id):
            node_type = (node.get("type") or "").upper()
            category = (node.get("category") or "").upper()
            node_id = node.get("nodeId")
            if not node_id:
                continue
            if node_type == "FOLDER":
                continue
            if category and category != "ALIDOC":
                report["ignored"] += 1
                continue
            if node_type == "FILE" and category and category != "ALIDOC":
                report["ignored"] += 1
                continue
            # 无 category 时：FILE 也尝试当 ALIDOC（部分接口缺字段）
            if node_type == "FILE" and not category:
                pass
            elif node_type and node_type != "FILE":
                report["ignored"] += 1
                continue

            seen_ids.add(node_id)
            try:
                _, action = upsert_dingtalk_document(
                    knowledge_base=binding.knowledge_base,
                    node=node,
                    uploader=uploader,
                    path=node.get("_path") or "",
                    process=True,
                )
                if action in report:
                    report[action] += 1
                else:
                    report["failed"] += 1
            except Exception as e:
                report["failed"] += 1
                msg = f"{node.get('name') or node_id}: {e}"
                report["errors"].append(msg[:300])
                logger.exception("同步节点失败: %s", msg)

        # 软归档：本绑定 workspace 下本地有、远端没有
        local_qs = Document.objects.filter(
            knowledge_base=binding.knowledge_base,
            document_type="dingtalk",
            is_archived=False,
        )
        if binding.workspace_id:
            local_qs = local_qs.filter(external_workspace_id=binding.workspace_id)
        for doc in local_qs:
            if doc.external_id and doc.external_id not in seen_ids:
                try:
                    archive_document(doc)
                    report["archived"] += 1
                    _invalidate_kb_cache_after_document_change(binding.knowledge_base)
                except Exception as e:
                    report["failed"] += 1
                    report["errors"].append(f"归档 {doc.title}: {e}"[:300])

        binding.last_status = "success"
        binding.last_synced_at = timezone.now()
        binding.last_error = ""
        binding.last_report = report
        binding.save(
            update_fields=[
                "last_status",
                "last_synced_at",
                "last_error",
                "last_report",
                "workspace_name",
                "updated_at",
            ]
        )
        return report

    except Exception as e:
        logger.exception("钉钉同步失败 binding=%s", binding_id)
        binding.last_status = "failed"
        binding.last_error = str(e)[:1000]
        binding.last_report = report
        binding.last_synced_at = timezone.now()
        binding.save(
            update_fields=[
                "last_status",
                "last_error",
                "last_report",
                "last_synced_at",
                "updated_at",
            ]
        )
        raise


def _is_importable_alidoc_node(node: Dict[str, Any]) -> bool:
    """与目录绑定同步一致：只导入钉钉富文本文档。"""
    node_type = (node.get("type") or "").upper()
    category = (node.get("category") or "").upper()
    if not node.get("nodeId"):
        return False
    if node_type == "FOLDER":
        return False
    if category and category != "ALIDOC":
        return False
    if node_type and node_type != "FILE":
        return False
    extension = (node.get("extension") or "").lower().lstrip(".")
    if extension in {
        "axsheet",
        "xlsx",
        "xls",
        "csv",
        "mindmap",
        "whiteboard",
        "able",
        "flippage",
        "ppt",
        "pptx",
        "pdf",
        "doc",
        "docx",
    }:
        return False
    return True


def import_folder_from_node(
    *,
    knowledge_base,
    folder_node: Dict[str, Any],
    uploader=None,
) -> Dict[str, Any]:
    """把文件夹下的钉钉富文本文档全部 upsert 进知识库。"""
    client = DingTalkClient()
    folder_id = folder_node.get("nodeId")
    folder_name = folder_node.get("name") or folder_id or "文件夹"
    if not folder_id:
        raise DingTalkAPIError("文件夹缺少 nodeId")

    # 若之前误把文件夹本身建成了 Document，清掉这条无效记录
    bogus = Document.objects.filter(
        knowledge_base=knowledge_base,
        document_type="dingtalk",
        external_id=folder_id,
    ).first()
    if bogus:
        try:
            archive_document(bogus)
        except Exception as e:
            logger.warning("归档误导入的文件夹文档失败 doc=%s: %s", bogus.id, e)

    report: Dict[str, Any] = {
        "kind": "folder_sync",
        "folder_name": folder_name,
        "folder_node_id": folder_id,
        "created": 0,
        "updated": 0,
        "skipped": 0,
        "failed": 0,
        "ignored": 0,
        "errors": [],
        "documents": [],
    }
    for node in client.walk_nodes(folder_id, path_prefix=folder_name):
        if not _is_importable_alidoc_node(node):
            if (node.get("type") or "").upper() != "FOLDER":
                report["ignored"] += 1
            continue
        try:
            doc, action = upsert_dingtalk_document(
                knowledge_base=knowledge_base,
                node=node,
                uploader=uploader,
                path=node.get("_path") or "",
                process=True,
            )
            if action in ("created", "updated", "skipped"):
                report[action] += 1
            else:
                report["failed"] += 1
            if doc is not None:
                report["documents"].append(
                    {"id": str(doc.id), "title": doc.title, "action": action}
                )
            # 批量拉正文时给钉钉一点间隔，降低 temporary failure
            if action in ("created", "updated"):
                import time

                time.sleep(0.4)
        except Exception as e:
            report["failed"] += 1
            msg = f"{node.get('name') or node.get('nodeId')}: {e}"
            report["errors"].append(msg[:300])
            logger.exception("文件夹导入节点失败: %s", msg)

    imported = report["created"] + report["updated"] + report["skipped"]
    if imported == 0 and report["failed"] == 0:
        raise DingTalkAPIError(
            f"文件夹「{folder_name}」下没有可导入的钉钉富文本文档"
            f"（已忽略 {report['ignored']} 个非文档节点）。"
            "表格/脑图请导出后上传，或贴单篇 .adoc 文档链接。"
        )
    logger.info(
        "钉钉文件夹导入 kb=%s folder=%s created=%s updated=%s skipped=%s failed=%s ignored=%s",
        knowledge_base.id,
        folder_id,
        report["created"],
        report["updated"],
        report["skipped"],
        report["failed"],
        report["ignored"],
    )
    return report


def import_from_url(knowledge_base, url: str, title: str = "", uploader=None):
    """贴链接导入：单篇文档返回 Document；文件夹返回同步报告 dict。"""
    client = DingTalkClient()
    client.ensure_enabled()
    node = client.get_node_by_url(url)
    if title:
        node = dict(node)
        node["name"] = title
    if not node.get("url"):
        node = dict(node)
        node["url"] = url

    if (node.get("type") or "").upper() == "FOLDER":
        return import_folder_from_node(
            knowledge_base=knowledge_base,
            folder_node=node,
            uploader=uploader,
        )

    unsupported = DingTalkClient.describe_unsupported_content(node, url)
    if unsupported:
        raise DingTalkAPIError(unsupported)
    doc, action = upsert_dingtalk_document(
        knowledge_base=knowledge_base,
        node=node,
        uploader=uploader,
        path="",
        process=True,
    )
    if doc is None:
        raise DingTalkAPIError("无法从链接创建文档")
    logger.info("钉钉贴链接导入 kb=%s action=%s doc=%s", knowledge_base.id, action, doc.id)
    return doc
