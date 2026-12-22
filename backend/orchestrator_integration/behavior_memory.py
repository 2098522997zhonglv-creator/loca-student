"""账号行为本地向量记忆：记录工具/纠正/HITL，对话前 prefetch 注入。"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

DENSE_VECTOR_NAME = "dense"
COLLECTION_PREFIX = "user_behavior_"

_SECRET_PATTERNS = [
    (re.compile(r"(?i)(--header\s+)([\"']?)([^\"'\s]+)\2"), r"\1\2[REDACTED]\2"),
    (re.compile(r"(?i)(Authorization:\s*Bearer\s+)\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(Cookie:\s*)\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(api[_-]?key\s*[=:]\s*)\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(LOCA_STUDE_API_KEY\s*[=:]\s*)\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(password\s*[=:]\s*)\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(Bearer\s+)\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(session=)\S+"), r"\1[REDACTED]"),
]

_CORRECTION_HINTS = (
    "不对",
    "不是",
    "错了",
    "应该是",
    "改成",
    "纠正",
    "更正",
    "实际是",
    "正确答案",
    "搞错了",
)

# 商品中心高频暗坑。写进提示与技能正文，不依赖向量检索命中。
PRODUCT_CENTER_PITFALLS = (
    "商品列表默认在「所见所得品」。查常规品必须先切到「常规品」Tab 再搜索。"
    "行内「定制设置」默认不可见，需要先 hover 再点，或用 helpers.openGoodsRow / "
    "helpers.clickTableAction / browser_plan action=goods_row_action。"
    "前台预览入口是该行的「预览」，不要猜首页 URL，也不要去 #/dashboard 扒域名。"
)


PRODUCT_CENTER_PAGE_GUIDE = (
    "stdGoods 编辑页：新增属性组要点「属性组」标题同一行的文字按钮「新增」，"
    "用 helpers.clickButton(page, \"新增\")，不要点属性项行里的加号。"
    "删除属性项、添加属性项是该行右侧的图标（title 或 aria-label 为「删除」「添加」），"
    "describePageForAI 会列出这些 i/svg；用 helpers.clickButton(page, \"删除\")，"
    "不要算 (x, y)，也不要点隐藏 input。"
    "下拉用 helpers.selectOption(page, 表单项文字, 选项文字)，"
    "它会点 .el-select__wrapper 再点可见的 .el-select-dropdown__item，并核对回显。"
    "保存用 helpers.clickButton(page, \"保存\")。写请求和 .el-message、"
    ".el-form-item__error 由工具自动捕获，看返回里的 auto_capture，"
    "不要再手写 MutationObserver 或劫持 fetch/XHR。"
    "goods-preview 预览页：不要傻等 innerText。"
    "定制属性是否生效，看自动捕获里的预览/保存接口 body 是否包含刚保存的属性名和值，"
    "或页面控件回显（下拉已选文字、输入框 value）。canvas 数量只说明画布画出来了。"
)


def product_center_page_guide(query: str) -> str:
    text = (query or "").lower()
    keys = (
        "stdgoods",
        "goods-preview",
        "属性组",
        "属性项",
        "商品中心",
        "定制属性",
        "常规品",
    )
    if not any(key.lower() in text for key in keys):
        return ""
    return "【商品中心测试文档】\n" + PRODUCT_CENTER_PAGE_GUIDE


ACCOUNT_HOST_ISOLATION = (
    "域名和账号必须成对使用，禁止把一个系统的账号填到另一个域名。"
    "uc.netflying.net 与 ps-local-test 后台走用户中心：只用本轮用户给出的后台账号。"
    "登录用 helpers.loginAdminViaUC(page, adminUrl, username, password)："
    "它会点「前往…用户中心…授权登录」，再点「账号登录」，必要时「同意授权」，"
    "提交后把登录接口状态与报错一并返回；无 #username 时立即返回勿空等。"
    "侧栏用 helpers.clickAdminMenuItem。默认钉钉扫码页不要直接 fill('#username')。"
    "callie 前台（主机名含 -web）只用该站自己的访客或前台账号，不要拿去登用户中心。"
    "PHP 老后台 wangXIang2020.php 是另一套登录。登录页出现验证码时截图发给用户并暂停，禁止自行填写验证码提交。用户回验证码后不要刷新页面。"
    "知识库、摘要或行为记忆里出现的其他环境账号，不能覆盖本轮用户明确给出的账号。"
)


def account_host_isolation_for_query(query: str) -> str:
    text = (query or "").lower()
    keys = (
        "uc.netflying",
        "ps-local",
        "callie",
        "wangxiang2020",
        "账号",
        "登录",
        "各系统地址",
    )
    if not any(key in text for key in keys):
        return ""
    return "【各系统地址与账号隔离】\n" + ACCOUNT_HOST_ISOLATION


_KB_SOURCE_RE = re.compile(r"来源:\s*([^)\n]+)")


def shrink_repeated_kb_hits(text: str, seen_sources: list) -> tuple:
    """同一任务里已经展开过的知识库文档，后续只留来源名。"""
    seen = [str(item) for item in (seen_sources or []) if item]
    seen_set = set(seen)
    parts = re.split(r"(?=\[结果\d+\])", text or "")
    kept = []
    skipped = []
    for part in parts:
        chunk = part.strip()
        if not chunk:
            continue
        match = _KB_SOURCE_RE.search(chunk)
        source = match.group(1).strip() if match else ""
        if source and source in seen_set:
            if source not in skipped:
                skipped.append(source)
            continue
        kept.append(chunk)
        if source and source not in seen_set:
            seen.append(source)
            seen_set.add(source)
    if not kept and skipped:
        return (
            "【本任务已加载过这些知识库文档，不再重复展开】"
            + "、".join(skipped[:6]),
            seen,
        )
    return "\n\n".join(kept), seen


def product_center_pitfalls_for_query(query: str) -> str:
    text = query or ""
    keys = ("商品", "常规品", "定制", "预览", "goods", "stdGoods", "goods-preview")
    if not any(key in text for key in keys):
        return ""
    return "# 商品中心操作（固定）\n" + PRODUCT_CENTER_PITFALLS


# 高频只读工具不写入行为库，避免噪声淹没纠错/技能偏好
_SKIP_TOOL_BEHAVIOR = frozenset(
    {
        "knowledge_search",
        "read_skill_content",
    }
)


def should_record_tool_behavior(tool_name: str) -> bool:
    """是否应将本次工具调用写入账号行为库。"""
    name = (tool_name or "").strip()
    if not name:
        return False
    if name in _SKIP_TOOL_BEHAVIOR:
        return False
    # needs_confirmation 未真正落库，不记
    return True


def sanitize_behavior_text(text: str, max_len: int = 800) -> str:
    """脱敏并截断，避免把 Cookie/密钥写入行为库。"""
    if not text:
        return ""
    out = str(text)
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    out = re.sub(r"\s+", " ", out).strip()
    if len(out) > max_len:
        out = out[: max_len - 1] + "…"
    return out


def looks_like_user_correction(message: str) -> bool:
    text = (message or "").strip()
    if len(text) < 2:
        return False
    return any(h in text for h in _CORRECTION_HINTS)


def collection_name_for_user(user_id) -> str:
    return f"{COLLECTION_PREFIX}{user_id}"


def _get_embeddings():
    """复用 KnowledgeGlobalConfig + VectorStoreManager 的嵌入构造逻辑。"""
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
    logger.info("创建账号行为集合: %s dim=%s", collection, vector_size)


class UserBehaviorStore:
    """账号行为：SQLite/ORM 事件表 + Qdrant dense 向量。"""

    def record(
        self,
        user_id: int,
        event_type: str,
        summary_text: str,
        *,
        project_id: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        from .models import UserBehaviorEvent

        summary = sanitize_behavior_text(summary_text)
        if not summary or not user_id:
            return None

        meta = dict(metadata or {})
        vector_id = str(uuid.uuid4())

        try:
            event = UserBehaviorEvent.objects.create(
                user_id=user_id,
                project_id=project_id,
                event_type=event_type,
                summary_text=summary,
                metadata=meta,
                vector_id=vector_id,
            )
        except Exception as e:
            logger.warning("写入 UserBehaviorEvent 失败: %s", e)
            return None

        try:
            embeddings = _get_embeddings()
            vector = embeddings.embed_query(summary)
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
                            "event_type": event_type,
                            "summary_text": summary,
                            "project_id": project_id,
                            "user_id": user_id,
                            "metadata": meta,
                        },
                    )
                ],
            )
            logger.info(
                "账号行为已向量化 user=%s type=%s id=%s",
                user_id,
                event_type,
                vector_id,
            )
            return vector_id
        except Exception as e:
            logger.warning(
                "账号行为向量写入失败（事件已落库） user=%s: %s", user_id, e
            )
            return vector_id

    def search(
        self,
        user_id: int,
        query: str,
        top_k: int = 5,
        project_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        query = (query or "").strip()
        if not user_id or not query:
            return []

        collection = collection_name_for_user(user_id)
        limit = max(1, min(int(top_k or 5), 10))
        results: List[Dict[str, Any]] = []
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
                vector = embeddings.embed_query(query)
                from qdrant_client.models import (
                    FieldCondition,
                    Filter,
                    MatchValue,
                    NamedVector,
                )

                query_filter = None
                if project_id not in (None, "", 0, "0"):
                    query_filter = Filter(
                        must=[
                            FieldCondition(
                                key="project_id",
                                match=MatchValue(value=int(project_id)),
                            )
                        ]
                    )
                hits = client.search(
                    collection_name=collection,
                    query_vector=NamedVector(name=DENSE_VECTOR_NAME, vector=vector),
                    query_filter=query_filter,
                    limit=limit,
                    with_payload=True,
                )
                for hit in hits:
                    payload = hit.payload or {}
                    hit_project = payload.get("project_id")
                    if project_id not in (None, "", 0, "0"):
                        try:
                            if int(hit_project) != int(project_id):
                                continue
                        except (TypeError, ValueError):
                            continue
                    results.append(
                        {
                            "id": str(hit.id),
                            "score": float(hit.score or 0.0),
                            "event_type": payload.get("event_type"),
                            "summary_text": payload.get("summary_text") or "",
                            "metadata": payload.get("metadata") or {},
                            "project_id": hit_project,
                        }
                    )
        except Exception as e:
            logger.warning("账号行为检索失败 user=%s: %s", user_id, e)

        if results:
            return results[:limit]
        return _search_behavior_events(
            user_id, query, top_k=limit, project_id=project_id
        )

    def drop_collection(self, user_id: int) -> None:
        collection = collection_name_for_user(user_id)
        try:
            client = _get_qdrant_client()
            if client.collection_exists(collection):
                client.delete_collection(collection)
                logger.info("已删除账号行为集合: %s", collection)
        except Exception as e:
            logger.warning("删除账号行为集合失败 %s: %s", collection, e)


# 纠错/HITL 在展示与排序时加权，避免被普通 tool_call 淹没
_EVENT_SCORE_BOOST = {
    "user_correction": 1.35,
    "hitl_decision": 1.15,
    "tool_call": 1.0,
}


def rank_behavior_hits(hits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """对检索命中按事件类型加权重排。"""
    if not hits:
        return []
    ranked = []
    for hit in hits:
        et = hit.get("event_type") or "tool_call"
        base = float(hit.get("score") or 0.0)
        boost = float(_EVENT_SCORE_BOOST.get(et, 1.0))
        item = dict(hit)
        item["score"] = base * boost
        item["_boost"] = boost
        ranked.append(item)
    ranked.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
    return ranked


def _search_behavior_events(
    user_id: int,
    query: str,
    top_k: int = 5,
    project_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """向量库不可用时，按用户和项目从事件表回读，避免跨项目串读。"""
    try:
        from .models import UserBehaviorEvent

        qs = UserBehaviorEvent.objects.filter(user_id=user_id).exclude(
            event_type="kb_qa_answer"
        )
        if project_id not in (None, "", 0, "0"):
            qs = qs.filter(project_id=int(project_id))
        tokens = [tok for tok in re.split(r"\s+", query or "") if tok]
        hits = []
        for event in qs.order_by("-created_at")[:40]:
            summary = event.summary_text or ""
            if query not in summary and not any(tok in summary for tok in tokens or [query]):
                continue
            hits.append(
                {
                    "id": str(event.vector_id or event.id),
                    "score": 0.7 if event.event_type == "user_correction" else 0.55,
                    "event_type": event.event_type,
                    "summary_text": summary,
                    "metadata": event.metadata or {},
                    "project_id": event.project_id,
                }
            )
            if len(hits) >= max(1, min(int(top_k or 5), 10)):
                break
        return hits
    except Exception as exc:
        logger.debug("behavior event fallback skipped: %s", exc)
        return []


def prefetch_user_behavior_context(
    user_id: int, query: str, top_k: int = 5, project_id: Optional[int] = None
) -> str:
    """对话前注入的账号偏好摘要；失败返回空串。按项目隔离。"""
    static = product_center_pitfalls_for_query(query)
    if not user_id or not (query or "").strip():
        return static
    try:
        store = UserBehaviorStore()
        # 多取一些再加权截断，提高纠错命中率
        hits = rank_behavior_hits(
            store.search(
                user_id,
                query,
                top_k=max(top_k * 2, 6),
                project_id=project_id,
            )
        )
        hits = hits[: max(1, min(int(top_k or 5), 8))]
        if not hits:
            return static
        lines = [
            "# 账号行为偏好（本地向量）",
            "以下为与本轮问题相关的历史习惯/纠正（纠错已加权优先），事实仍以知识库为准：",
        ]
        for i, hit in enumerate(hits, 1):
            et = hit.get("event_type") or "event"
            score = hit.get("score")
            score_s = f"{score:.3f}" if isinstance(score, float) else "-"
            summary = sanitize_behavior_text(hit.get("summary_text") or "", max_len=240)
            lines.append(f"{i}. [{et} score={score_s}] {summary}")
        logger.info(
            "账号行为预检索命中 user=%s project=%s hits=%s",
            user_id,
            project_id,
            len(hits),
        )
        dynamic = "\n".join(lines)
        return f"{static}\n\n{dynamic}" if static else dynamic
    except Exception as e:
        logger.warning("账号行为预检索异常 user=%s: %s", user_id, e)
        return static


def record_tool_call_behavior(
    user_id: int,
    tool_name: str,
    tool_output: str = "",
    *,
    project_id: Optional[int] = None,
    skill_name: Optional[str] = None,
    command: Optional[str] = None,
) -> None:
    if not should_record_tool_behavior(tool_name):
        return
    out = str(tool_output or "")
    # 写入确认门挡回，未产生真实副作用
    if '"status": "needs_confirmation"' in out or '"status":"needs_confirmation"' in out:
        return
    ok = not out.lstrip().startswith("错误")
    cmd = sanitize_behavior_text(command or "", max_len=300)
    skill = skill_name or ""
    summary = (
        f"工具调用 tool={tool_name}"
        + (f" skill={skill}" if skill else "")
        + (f" cmd={cmd}" if cmd else "")
        + f" result={'ok' if ok else 'fail'}"
    )
    UserBehaviorStore().record(
        user_id,
        "tool_call",
        summary,
        project_id=project_id,
        metadata={
            "tool_name": tool_name,
            "skill_name": skill,
            "ok": ok,
        },
    )


def record_user_correction_behavior(
    user_id: int,
    message: str,
    *,
    project_id: Optional[int] = None,
) -> None:
    if not looks_like_user_correction(message):
        return
    UserBehaviorStore().record(
        user_id,
        "user_correction",
        f"用户纠正: {sanitize_behavior_text(message, max_len=400)}",
        project_id=project_id,
        metadata={},
    )


def record_hitl_decision_behavior(
    user_id: int,
    decision_type: str,
    *,
    project_id: Optional[int] = None,
    tool_names: Optional[List[str]] = None,
) -> None:
    tools = ", ".join(tool_names or []) or "unknown"
    UserBehaviorStore().record(
        user_id,
        "hitl_decision",
        f"HITL 决策 type={decision_type} tools={tools}",
        project_id=project_id,
        metadata={"decision_type": decision_type, "tools": tool_names or []},
    )


def extract_skill_meta_from_tool_message(tool_name: str, content: str) -> Dict[str, str]:
    """从工具输出中尽力解析 skill_name（弱匹配，失败则空）。"""
    meta: Dict[str, str] = {}
    text = content or ""
    m = re.search(r"skill_name[=:]\s*([a-zA-Z0-9_-]+)", text)
    if m:
        meta["skill_name"] = m.group(1)
    if tool_name in ("execute_skill_script", "read_skill_content"):
        # 常见回显格式
        m2 = re.search(r"Skill['\"]?\s*[:=]\s*['\"]?([a-zA-Z0-9_-]+)", text)
        if m2 and "skill_name" not in meta:
            meta["skill_name"] = m2.group(1)
    return meta
