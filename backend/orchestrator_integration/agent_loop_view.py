"""
Agent Loop API 视图 (LangChain v1 重构版)

使用 LangChain v1 的 create_agent + middleware 模式，
替代原有的手动 AgentOrchestrator 循环。

核心变更：
- 使用 create_agent() 统一创建 Agent
- 使用 SummarizationMiddleware 自动处理上下文压缩
- 使用 HumanInTheLoopMiddleware 处理 HITL 审批
- 在流处理层检测工具调用，生成 step_start/step_complete 事件
- 支持 stream 参数控制流式/非流式输出
- SSE 事件格式与旧版保持兼容，前端无需修改
"""

import asyncio
import base64
import json
import logging
import os
import re
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx
from django.http import StreamingHttpResponse, JsonResponse

from loca_stude_django.streaming import sse_response
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication
from asgiref.sync import sync_to_async

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langchain.agents import create_agent
from loca_stude_django.checkpointer import get_async_checkpointer

from .middleware_config import (
    get_middleware_from_config,
    get_user_tool_approvals,
    get_user_friendly_llm_error,
)
from .playwright_instructions import PLAYWRIGHT_SCRIPT_INSTRUCTION
from .stop_signal import should_stop, clear_stop_signal
from .write_confirmation import (
    build_resume_user_message,
    build_write_confirm_interrupt,
    is_write_confirm_interrupt,
    parse_needs_confirmation,
    get_write_confirm_store,
)
from langgraph_integration.models import ChatSession, LLMConfig
from langgraph_integration.views import (
    _extract_requirement_doc_images_for_message,
    create_llm_instance,
    create_sse_data,
    get_effective_system_prompt_async,
    check_project_permission,
    schedule_auto_summarize_session_title,
)
from projects.models import Project
from prompts.models import UserPrompt
from mcp_tools.models import RemoteMCPConfig
from mcp_tools.persistent_client import mcp_session_manager
from file_management.services import validate_file_ids, build_llm_attachment_context, sync_file_references
from file_management.models import FileReference
from requirements.context_limits import (
    MODEL_CONTEXT_LIMITS,
    context_checker,
    get_context_limit_from_llm,
)

logger = logging.getLogger(__name__)

_KB_PRIORITY_HINT = """
# 工具选择（由你按用户意图决定）
可用工具仅限下方「本轮已绑定工具」列出的名字（与 Agent 工具列表一致）；勿假设一定有 execute_skill_script。
禁止把 Skill 名称（如 url-reader、loca-stude、playwright-skill）当成 tool 名直接调用。
若某工具未列出，说明本轮未绑定——不要编造调用结果；禁止要求用户重挂工具或重新下发任务。

## 怎么选
- 业务事实 / 环境地址 / 规则 / 流程 / 接口设计「文档里怎么写」：优先下方「知识库预检索结果」；不足时再调 knowledge_search。预检索已够用时不要重复 knowledge_search。
- 需要副作用时再调 Skill：读网页、浏览器自动化、保存/写入用例与模块等。
  正确路径：read_skill_content(skill_name) → execute_skill_script。带 --action 的平台 Python Skill 优先传 action 和 params，例如 action="get_testcases", params={"module_id": 2, "ordering": "-id"}；不要手写 --ordering -id 或 shell 拼接。url-reader 与浏览器交互仍用 command、script 或 browser_plan。
- 无副作用的纯问答：直接依据预检索回答并标注来源；不必为了「显得在干活」去调 Skill。

## 多工具顺序与组合
- 有依赖时必须按序：先 read_skill_content，再只读 execute（get_/list_），再写入。
- 多条写入：一次 commands + parallel=false；仅互不依赖的只读/执行才可 parallel=true。
- 执行用例（用户已确认执行）：同会话内勿重复 read_skill_content；有 UiTestCase 则一条
  `execute_testcase --testcase_id N --wait_result`；UI 为空则 playwright 按功能步骤实测。
  knowledge_search 仅用于取入口 URL/账号，禁止用知识库代替实测；成功后不要再 get_execution_records；
  未真正执行前禁止 report_task_blocked；同一失败命令无差别重试最多 1 次。

## 自主执行（禁止逼用户写剧本 / 禁止假「下一步」）
- 用户目标含 URL / 加购 / 传图 / 执行用例时：同一轮内连续调用工具直到完成或不可恢复失败。
- 禁止要求用户说「执行」、点名 Skill（browser-use/playwright）、重写逐步指令，或在目标已清晰时二选一确认。
- 知识库已给出域名换算规则 + 分支名时：必须自行推导入口 URL，立刻用 playwright 打开实测；标注「规则推导，待页面验证」。禁止停下来问「是否按推导地址试 / 请补入口地址 / 选路径 A 或 B」。
- 平台 UI 自动化用例为 0、但用户要「执行/验证」时：不得只汇报「无脚本」就结束；同轮改走浏览器按功能用例步骤实测（截图+真实页面结果），除非登录墙且知识库无任何账号线索才可 blocked。
- 工具失败先自愈换策略（如 filechooser 超时改 setInputFiles；加购被 Please upload your photo 拦下 → 立刻改序重试：先填 Size/文本 → 传图成功且预览非占位 → 不关 Live preview → 再 Add To Cart）；持久会话同一轮内继续带同一 session_id。
- 你一旦在脑中/草稿里写出「可直接续跑」的具体改法：必须立刻用工具执行该改法，禁止把改法写成「五、下一步」等用户点头。发现可执行修正 = 继续干活，不是结束本轮。
- 仅当同一失败已换策略用尽（上传/加购各最多 2 次）或控件确认无上传请求（0/1 + upload.svg）仍失败时，才可 report_task_blocked；禁止在还有未试改法时降级汇报。
- 加购尚未成功前：禁止索要白名单邮箱、禁止询问是否提交订单/支付；那些只在加购成功且用户目标确实需要下单时再问。

## 授权边界（加购 / 下单 / 支付）
- 商品定制、加入购物车、进入结算、提交订单、支付是不同动作；未支付 ≠ 未下单。
- 用户只授权加购时：完成上传+加购并交付真实 cart_id/cart_item_id 等字段与来源；不得为拿 order_sn 而提交订单。
- 「不要支付」只禁止支付，不能当作「允许提交订单」；若必须订单号且尚未授权下单，仅询问是否允许「提交订单」这一新增动作，并保留已完成的加购结果。
- 访问 /cart 或结算 URL 不能单独证明业务动作已发生；知识库订单号示例不得当作本次结果。
- 澄清只在会改变目标/授权/必要输入时提出；已授权的上传与加购不得因订单分支歧义而整单暂停；更不得用「缺邮箱」打断尚未成功的加购自愈。

## 写入约定（按钮确认）
- 落库用 loca-stude 的 add_testcase 等；没有 functional_test_case_save。
- 写入（create/add/update/delete/set/upload 等）由服务端拦截：未获同意时返回 needs_confirmation，
  界面弹出「确认写入」按钮。不要要求用户打字「确认」；简要列出待写入内容后结束本轮即可。
- 用户点允许后系统会 resume 并放行（user_confirmed=true）；点拒绝则取消写入。
- 只读查询（get_/list_）、浏览器操作、执行用例不需要确认，应自主连续推进，不要中途停下来问「下一步？」。
- 支付类操作除非用户明确要求，否则不要执行；仅写库/支付可打断用户。
- 写入内容里的系统地址、账号、密码、测试数据必须来自用户或知识库原文；没有就写「待补充：xxx」，
  禁止编造 example.com 地址、示例账号或密码来“补充细节”。
- 「看看 / 生成草稿」只输出内容，不落库。
- 多步骤或中文引号：优先 --steps_file；若仍写内联 --steps，execute_skill_script 会在执行前自动落盘改写，避免 Windows cmd 拆坏 JSON。

## 引用与诚实
- 事实结论必须用文档名标注来源，禁止在回答里输出 [预检索N]、[结果N] 等内部编号；多来源冲突须并列说明，勿擅自二选一。
- 预检索提示索引为空：如实告知重建索引，不要编造。
- 禁止编造「子代理 / functional_test_case_*」。
- 已注入预检索时，总结不得写「未使用知识库」。
- 账号行为偏好仅作习惯参考，事实以知识库为准。
- Skill（含 url-reader）在本机/部署机执行，可访问内网 192.168.*；禁止编造「我是远程服务所以读不了局域网」。
- 工具失败时只复述工具返回的 error/退出码，不要猜测网络拓扑或让用户改贴公开 URL（除非工具明确超时/连接失败）。

## 知识适用性与证据（FR09）
- 区分文档陈述 / 推断 / 本次观察；仅凭 143/dnd 与分支域名不同不能断言功能不支持，优先核对目标商品实际配置。
- 其他商品「所见所得」观察不能替代用户指定 URL/SKU 的验证；替换目标须说明影响。
- 知识库订单号示例不得填充本次结果；交付真实字段名、值与来源。
- 对用户输出使用任务语言：已做事项、证据、剩余步骤与具体阻塞；禁止要求用户重发路由关键词。
""".strip()

_TASK_LANGUAGE_HINT = """
# 会话语言与输出形态（强制）
- 进度说明与最终答复必须与用户消息同语种；用户使用中文时，禁止用英文旁白（如 I'll / Let me / Now I will call）。
- 调用工具前不要向用户输出英文过程独白；需要提示时用一句中文进度（例：「正在检索知识库…」），不要把过程独白当成最终答复。
- 最终答复只在本轮工具结束后给出一次，使用中文结构化说明：进度、证据、剩余步骤或具体阻塞。
- 禁止用「下一步（可直接续跑，无需你重写指令）」代替继续调用工具；那种段落等于把自主抉择推回给用户，一律视为未完成。
- 无本轮业务动作时，进度宜写「已整理的输入」并标明完成数为 0；有真实工具动作再用「已完成事项」。不要为了改标题而停住执行。
- 审批恢复后同样遵守：进度中文、最终答复中文；禁止把工具前英文说明固化成普通回复。
- 具体阻塞只能引用任务卡上的 blocker_code / wait_kind / reasons；禁止编造「运行时预算门控」「budget gate」或「后续调用一律返回已阻塞」等与卡片不符的说法。
- 任务已 blocked 时不要承诺「再发继续就会放行」；未发生的阶段切换与业务进度不得写成已完成。
- 任务启动时冻结的必需 Skill 以外的备用能力（如 url-reader）不得在主路径已可用时主动申请；knowledge_search 成功后不要仅为说明书再 read_skill_content。
- 一旦出现 waiting_skill_authorization 唯一阻塞：立即停止继续调用工具，只处理该阻塞 Skill 的授权，禁止改道申请其它 Skill。
""".strip()


_CITATION_HINT = """
## 引用与冲突约定
- [预检索N]、[结果N] 是内部编号，用户看不到对应内容，回答里禁止出现这类编号。
- 关键事实（地址、账号、规则、接口路径）必须标注来源，用片段的「来源」文档名，格式为「（来源：《文档名》）」。
- 同一段落或列表出自同一文档时只在段末标注一次；不要逐行标注，也不要插在句子中间。
- 若下方出现「来源冲突」提示，必须把不同结论并列写出并标明各自的文档名，不得只保留其中一个。
- 预检索不足时再 knowledge_search；仍无依据则明确说「知识库未找到」，禁止猜测。
""".strip()

_HOST_RE = re.compile(
    r"(?i)\b(?:https?://)?([a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+)\b"
)


def _normalize_kb_search_params(similarity_threshold=None, top_k=None):
    try:
        threshold = float(similarity_threshold) if similarity_threshold is not None else 0.3
    except (TypeError, ValueError):
        threshold = 0.3
    threshold = min(max(threshold, 0.0), 1.0)
    try:
        k = int(top_k) if top_k is not None else 5
    except (TypeError, ValueError):
        k = 5
    k = min(max(k, 1), 20)
    return threshold, k




def _extract_hosts_from_text(text: str) -> set:
    hosts = set()
    for m in _HOST_RE.finditer(text or ""):
        host = (m.group(1) or "").lower().rstrip(".")
        if host.startswith("www."):
            host = host[4:]
        if host.count(".") >= 1 and not host.endswith(
            (".png", ".jpg", ".css", ".js", ".svg")
        ):
            hosts.add(host)
    return hosts


def _build_prefetch_conflict_note(chunks: list) -> str:
    """多高分片段指向不同主机时提示冲突（Callie vs Bomiv 类问题）。"""
    host_to_refs = {}
    for idx, item in chunks:
        content = item.get("content") or ""
        score = float(item.get("similarity_score") or 0.0)
        if score < 0.35:
            continue
        meta = item.get("metadata") or {}
        source = meta.get("source") or meta.get("title") or f"预检索{idx}"
        for host in _extract_hosts_from_text(content):
            refs = host_to_refs.setdefault(host, [])
            if f"《{source}》" not in refs:
                refs.append(f"《{source}》")
    if len(host_to_refs) < 2:
        return ""
    detail = "；".join(
        f"{h}←{','.join(refs)}" for h, refs in sorted(host_to_refs.items())
    )
    return (
        f"## 来源冲突提示\n"
        f"预检索命中多个不同站点/主机（{detail}）。"
        f"回答时必须并列说明并标注来源，禁止只保留其中一个。\n"
    )


def _prefetch_knowledge_context(
    knowledge_base_id,
    query: str,
    similarity_threshold: float = 0.3,
    top_k: int = 5,
    project=None,
) -> str:
    """服务端预检索知识库，避免模型不调工具导致「库里有材料却答得蠢」。"""
    if not knowledge_base_id or not (query or "").strip():
        return ""

    from knowledge.models import KnowledgeBase, Document
    from knowledge.services import KnowledgeBaseService, VectorStoreManager
    from collections import Counter

    try:
        knowledge_base = KnowledgeBase.objects.get(id=knowledge_base_id)
        service = KnowledgeBaseService(knowledge_base)
        results = service.enhanced_search(
            query.strip(),
            top_k=top_k,
            similarity_threshold=similarity_threshold,
            # 预检索跳过 rewrite + rerank，避免首包被 Reranker 超时拖到 15s+
            enable_rewrite=False,
            enable_rerank=False,
        )
        if results:
            parts = []
            scored_chunks = []
            try:
                from orchestrator_integration.knowledge_claims import (
                    annotate_prefetch_chunk,
                    kb_applicability_footer,
                )
            except Exception:
                annotate_prefetch_chunk = None  # type: ignore
                kb_applicability_footer = lambda: ""  # noqa: E731
            from orchestrator_integration.knowledge_scope import format_source_label

            for i, item in enumerate(results[:top_k], 1):
                content = (item.get("content") or "").strip()
                if not content:
                    continue
                score = float(item.get("similarity_score") or 0.0)
                meta = item.get("metadata") or {}
                source = format_source_label(
                    meta, fallback=meta.get("source") or meta.get("title") or "未知来源"
                )
                if annotate_prefetch_chunk:
                    parts.append(
                        annotate_prefetch_chunk(
                            content=content, source=source, score=score, index=i
                        )
                    )
                else:
                    parts.append(
                        f"[预检索{i}] (相似度 {score * 100:.1f}%, 来源: {source})\n{content}"
                    )
                scored_chunks.append((i, item))
            if parts:
                conflict = _build_prefetch_conflict_note(scored_chunks)
                prefetch_text = (
                    "## 知识库预检索结果\n"
                    + "\n\n".join(parts)
                    + "\n\n"
                    + conflict
                    + _CITATION_HINT
                    + kb_applicability_footer()
                    + "\n\n（如需更多资料，请继续调用 knowledge_search）"
                )
                try:
                    from orchestrator_integration.credential_refs import (
                        redact_secrets_for_model,
                    )

                    return redact_secrets_for_model(prefetch_text, project=project)
                except Exception:
                    return prefetch_text

        counts = dict(
            Counter(
                Document.objects.filter(knowledge_base_id=knowledge_base_id).values_list(
                    "status", flat=True
                )
            )
        )
        points = 0
        try:
            vm = VectorStoreManager(knowledge_base)
            points = vm._collection_points_count(vm._get_collection_name())
        except Exception:
            points = -1

        if points < 0:
            from knowledge.health import build_kb_unavailable_message

            return "## 知识库预检索结果\n" + build_kb_unavailable_message()
        if not counts:
            return "## 知识库预检索结果\n当前知识库没有文档，请先上传后再提问。"
        if counts.get("completed", 0) == 0:
            return (
                "## 知识库预检索结果\n"
                f"没有「已完成」文档（状态分布: {counts}）。请先在知识库中处理/重建索引。"
            )
        if points == 0:
            return (
                "## 知识库预检索结果\n"
                "文档存在但向量索引为空（Qdrant 点数=0）。请在知识库详情执行「重建索引」。"
            )
        return (
            "## 知识库预检索结果\n"
            f"未命中足够相似的片段（阈值={similarity_threshold}, top_k={top_k}, 点数={points}）。"
            "可换关键词，或调用 knowledge_search 换查询语句。"
        )
    except Exception as exc:
        from knowledge.health import build_kb_unavailable_message

        logger.warning("知识库预检索失败 kb=%s: %s", knowledge_base_id, exc)
        return "## 知识库预检索结果\n" + build_kb_unavailable_message(exc)


def _build_sse_error_event(exc: Exception) -> Dict[str, Any]:
    friendly_error = get_user_friendly_llm_error(exc)
    if friendly_error:
        event = {
            "type": "error",
            "message": friendly_error["message"],
            "code": friendly_error["status_code"],
            "error_code": friendly_error["error_code"],
            "errors": friendly_error["errors"],
        }
        if friendly_error.get("model"):
            event["model"] = friendly_error["model"]
        if friendly_error.get("reset_time"):
            event["retry_after"] = friendly_error["reset_time"]
        if friendly_error.get("reset_seconds") is not None:
            event["retry_after_seconds"] = friendly_error["reset_seconds"]
        return event

    return {"type": "error", "message": f"执行错误: {str(exc)}", "code": 500}


# ============== 统一响应辅助函数 ==============


def api_success_response(
    message: str, data: Any = None, code: int = 200
) -> JsonResponse:
    """构建统一格式的成功响应"""
    return JsonResponse(
        {
            "status": "success",
            "code": code,
            "message": message,
            "data": data,
            "errors": None,
        },
        json_dumps_params={"ensure_ascii": False},
    )


def api_error_response(
    message: str, code: int = 400, errors: Any = None
) -> JsonResponse:
    """构建统一格式的错误响应"""
    if errors is None:
        errors = {"detail": [message]}
    return JsonResponse(
        {
            "status": "error",
            "code": code,
            "message": message,
            "data": None,
            "errors": errors,
        },
        status=code,
        json_dumps_params={"ensure_ascii": False},
    )


_MARKDOWN_IMAGE_URL_RE = re.compile(
    r"!\[[^\]]*?\]\((?P<url>https?://[^)\s]+)\)", re.IGNORECASE
)
# 停止于空白、引号、以及紧跟的中文/全角，避免 `xxx.html读这个` 粘连
_PLAIN_HTTP_URL_RE = re.compile(
    r'(?P<url>https?://[^\s<>"\'\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]+)',
    re.IGNORECASE,
)
_URL_LEADING_WRAP_CHARS = "([<{\"'“‘（【《「『"
_URL_TRAILING_WRAP_CHARS = ")]}>\"'”’）】》」』.,;!?，。；！？、"
_URL_HARD_STOP_CHARS = "\r\n\t ,;)}]>\"'，。；！？、：”’）】》」』"
_IMAGE_URL_PATH_RE = re.compile(
    r"\.(?:png|jpe?g|gif|webp|bmp|svg|ico)(?:\?|#|$)", re.IGNORECASE
)


def _get_env_int(name: str, default: int, min_value: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return max(min_value, int(raw))
    except ValueError:
        logger.warning(
            "AgentLoopStreamAPI: Invalid int env %s=%s, fallback=%s", name, raw, default
        )
        return default


def _get_env_float(name: str, default: float, min_value: float = 0.1) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return max(min_value, float(raw))
    except ValueError:
        logger.warning(
            "AgentLoopStreamAPI: Invalid float env %s=%s, fallback=%s",
            name,
            raw,
            default,
        )
        return default


def _normalize_uploaded_image_base64_list(
    raw_images: Any, raw_image: Any = None
) -> List[str]:
    """兼容旧 image 字段与新 images 数组，返回去重后的上传图片列表。"""

    normalized: List[str] = []

    def _append(candidate: Any) -> None:
        if not isinstance(candidate, str):
            return
        value = candidate.strip()
        if not value or value in normalized:
            return
        normalized.append(value)

    if isinstance(raw_images, list):
        for item in raw_images:
            _append(item)
    else:
        _append(raw_images)

    _append(raw_image)
    return normalized


_LINKED_IMAGE_URL_ALLOWLIST = {
    host.strip().lower()
    for host in os.getenv("AGENT_LOOP_IMAGE_URL_ALLOWLIST", "*").split(",")
    if host.strip()
}
_MAX_LINKED_IMAGES_PER_REQUEST = _get_env_int(
    "AGENT_LOOP_MAX_LINKED_IMAGES", 3, min_value=1
)
_MAX_LINKED_IMAGE_BYTES = _get_env_int(
    "AGENT_LOOP_MAX_LINKED_IMAGE_BYTES", 5 * 1024 * 1024, min_value=1024
)
_LINKED_IMAGE_FETCH_TIMEOUT = _get_env_float(
    "AGENT_LOOP_LINKED_IMAGE_FETCH_TIMEOUT", 8.0, min_value=1.0
)
_MAX_SAFE_TOOL_MESSAGE_CHARS = _get_env_int(
    "AGENT_LOOP_MAX_SAFE_TOOL_MESSAGE_CHARS", 20000, min_value=1000
)


async def _keep_chat_activity_fresh(session_id: str, interval_seconds: float = 5.0):
    """Refresh the updater marker for the full lifetime of a streaming agent turn."""
    from orchestrator_integration.chat_activity import touch_chat_active

    while True:
        touch_chat_active(session_id=session_id, reason="agent_loop_heartbeat")
        await asyncio.sleep(max(1.0, interval_seconds))


def _extract_linked_image_urls(text: str) -> List[str]:
    """从用户消息中提取图片 URL（支持 Markdown 图片语法和纯 URL）。"""
    if not text:
        return []

    urls: List[str] = []
    seen: set[str] = set()

    def _normalize_url(candidate: str) -> str:
        url = (candidate or "").strip()
        while url and url[0] in _URL_LEADING_WRAP_CHARS:
            url = url[1:]
        hard_stop_indexes = [
            url.find(char) for char in _URL_HARD_STOP_CHARS if char in url
        ]
        if hard_stop_indexes:
            url = url[: min(index for index in hard_stop_indexes if index >= 0)]
        while url and url[-1] in _URL_TRAILING_WRAP_CHARS:
            url = url[:-1]
        # 再剥一层粘连中文（防御：正则未覆盖到的边界）
        url = re.split(r"[\u4e00-\u9fff]", url, maxsplit=1)[0]
        return url.rstrip("/").rstrip(".")

    for pattern in (_MARKDOWN_IMAGE_URL_RE, _PLAIN_HTTP_URL_RE):
        for match in pattern.finditer(text):
            url = _normalize_url(match.group("url") or "")
            if not url or url in seen:
                continue

            try:
                parsed = urlparse(url)
            except ValueError:
                continue
            if parsed.scheme.lower() not in ("http", "https"):
                continue
            if not parsed.netloc:
                continue
            # 仅图片扩展名才进入「拉图」管线，避免把 .html 报告当图片
            path = parsed.path or ""
            if not _IMAGE_URL_PATH_RE.search(path):
                continue

            seen.add(url)
            urls.append(url)

    return urls


def sanitize_prefetch_query(message: str, keep_hosts: bool = True) -> str:
    """预检索 query：整段 URL 换成域名，避免长链接污染向量检索，同时保留「这个地址是什么」的关键词。"""
    text = message or ""
    hosts: List[str] = []

    def _replace(match: re.Match) -> str:
        if keep_hosts:
            try:
                host = (urlparse(match.group("url")).hostname or "").lower()
            except ValueError:
                host = ""
            if host and host not in hosts:
                hosts.append(host)
                return f" {host} "
        return " "

    text = _PLAIN_HTTP_URL_RE.sub(_replace, text)
    return re.sub(r"\s+", " ", text).strip()


def _is_linked_image_url_allowed(url: str) -> bool:
    """校验图片 URL 是否在允许的 host 白名单中（支持 * 全放开）。"""
    if "*" in _LINKED_IMAGE_URL_ALLOWLIST or "all" in _LINKED_IMAGE_URL_ALLOWLIST:
        return True

    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").strip().lower()
    return bool(host and host in _LINKED_IMAGE_URL_ALLOWLIST)


async def _download_linked_image_as_data_url(url: str) -> Optional[str]:
    """下载图片 URL 并转为 data URL，供视觉模型消费。"""
    if not _is_linked_image_url_allowed(url):
        logger.warning(
            "AgentLoopStreamAPI: Skip linked image URL not in allowlist. url=%s, allowlist=%s",
            url,
            sorted(_LINKED_IMAGE_URL_ALLOWLIST),
        )
        return None

    timeout = httpx.Timeout(
        _LINKED_IMAGE_FETCH_TIMEOUT, connect=_LINKED_IMAGE_FETCH_TIMEOUT
    )
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            async with client.stream(
                "GET", url, headers={"Accept": "image/*"}
            ) as response:
                response.raise_for_status()
                content_type = (
                    (response.headers.get("Content-Type") or "")
                    .split(";")[0]
                    .strip()
                    .lower()
                )
                if not content_type.startswith("image/"):
                    logger.warning(
                        "AgentLoopStreamAPI: Skip linked URL with non-image content-type. url=%s, content_type=%s",
                        url,
                        content_type or "unknown",
                    )
                    return None

                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if not chunk:
                        continue
                    if len(data) + len(chunk) > _MAX_LINKED_IMAGE_BYTES:
                        logger.warning(
                            "AgentLoopStreamAPI: Skip linked image over size limit. url=%s, max_bytes=%s",
                            url,
                            _MAX_LINKED_IMAGE_BYTES,
                        )
                        return None
                    data.extend(chunk)

                if not data:
                    logger.warning(
                        "AgentLoopStreamAPI: Skip empty linked image response. url=%s",
                        url,
                    )
                    return None

                encoded = base64.b64encode(bytes(data)).decode("utf-8")
                return f"data:{content_type};base64,{encoded}"
    except Exception as e:
        logger.warning(
            "AgentLoopStreamAPI: Failed to fetch linked image url=%s, error=%s", url, e
        )
        return None


async def _collect_linked_image_data_urls(
    user_message: str,
    linked_urls: Optional[List[str]] = None,
) -> List[str]:
    """从用户消息 URL 中收集可用图片，并转换为 data URL 列表。"""
    if linked_urls is None:
        linked_urls = _extract_linked_image_urls(user_message)
    if not linked_urls:
        return []

    limited_urls = linked_urls[:_MAX_LINKED_IMAGES_PER_REQUEST]
    if len(linked_urls) > len(limited_urls):
        logger.info(
            "AgentLoopStreamAPI: Truncated linked image URLs from %s to %s",
            len(linked_urls),
            len(limited_urls),
        )

    download_tasks = [_download_linked_image_as_data_url(url) for url in limited_urls]
    results = await asyncio.gather(*download_tasks, return_exceptions=True)

    data_urls: List[str] = []
    for url, result in zip(limited_urls, results):
        if isinstance(result, Exception):
            logger.warning(
                "AgentLoopStreamAPI: Linked image download task failed. url=%s, error=%s",
                url,
                result,
            )
            continue
        if result:
            data_urls.append(result)

    return data_urls


async def _prepare_agent_loop_human_message(
    user_message: str,
    *,
    project: Project,
    supports_vision: bool,
    uploaded_images_base64: Optional[List[str]] = None,
) -> tuple[Any, Dict[str, Any], str]:
    """
    规范化 Agent Loop 的用户消息。

    - 将需求文档中的 `docimg://` 占位符替换为可访问的 `/api/.../images/...` URL
    - 当模型支持视觉时，把需求文档图片与普通 HTTP(S) 图片一并转成多模态输入
    - 返回：LangChain HumanMessage content、additional_kwargs、展示用文本
    """
    display_message = (user_message or "").strip()
    uploaded_images_base64 = uploaded_images_base64 or []

    (
        display_message,
        requirement_doc_image_data_urls,
        requirement_document_id,
    ) = await _extract_requirement_doc_images_for_message(display_message, project)

    if requirement_doc_image_data_urls and not supports_vision:
        logger.warning(
            "AgentLoopStreamAPI: Requirement document images detected but current model does not support vision"
        )

    linked_image_data_urls: List[str] = []
    linked_image_urls = _extract_linked_image_urls(display_message)
    if linked_image_urls:
        logger.info(
            "AgentLoopStreamAPI: Extracted %s candidate linked image URLs from message",
            len(linked_image_urls),
        )
        if supports_vision:
            linked_image_data_urls = await _collect_linked_image_data_urls(
                display_message,
                linked_urls=linked_image_urls,
            )
            if linked_image_data_urls:
                logger.info(
                    "AgentLoopStreamAPI: Loaded %s linked images for multimodal input",
                    len(linked_image_data_urls),
                )
        else:
            logger.warning(
                "AgentLoopStreamAPI: Found %s linked image URLs but current model does not support vision",
                len(linked_image_urls),
            )
    elif "http://" in display_message.lower() or "https://" in display_message.lower():
        logger.debug("AgentLoopStreamAPI: 消息中的 URL 均非图片链接，不做多模态拉图")

    multimodal_image_data_urls = requirement_doc_image_data_urls + linked_image_data_urls

    additional_kwargs: Dict[str, Any] = {}
    if requirement_document_id:
        additional_kwargs["requirement_document_id"] = requirement_document_id
        if requirement_doc_image_data_urls:
            additional_kwargs["image_source"] = "requirement_document"

    if supports_vision and (uploaded_images_base64 or multimodal_image_data_urls):
        human_message_content: Any = [{"type": "text", "text": display_message}]
        for data_url in multimodal_image_data_urls:
            human_message_content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": data_url},
                }
            )
        for image_base64 in uploaded_images_base64:
            human_message_content.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/jpeg;base64,{image_base64}"
                    },
                }
            )
    else:
        human_message_content = display_message

    return human_message_content, additional_kwargs, display_message


def process_mcp_tool_output(content: Any, *, tool_name: str = "") -> tuple:
    """
    处理 MCP/检索工具返回内容，统一适配为 ToolResult 文本 + 摘要（FR01.1）。

    Returns:
        tuple: (processed_content, summary)
    """
    from orchestrator_integration.tool_result import adapt_mcp_tool_result

    try:
        tr = adapt_mcp_tool_result(content, tool_name=tool_name or "")
        text = tr.to_tool_text()
        return text, (tr.summary or text)[:200]
    except Exception:
        # 兜底：保持旧行为，避免工具出口中断 SSE
        raw = content
        if isinstance(raw, list) and len(raw) == 1:
            first_item = raw[0]
            if isinstance(first_item, dict) and first_item.get("type") == "text":
                if first_item.get("text") is not None:
                    raw = first_item.get("text")
        if raw is None:
            raw = ""
        elif not isinstance(raw, (str, dict, list, int, float, bool)):
            raw = str(raw)
        if isinstance(raw, str):
            summary = raw[:200]
        else:
            try:
                summary = json.dumps(raw, ensure_ascii=False)[:200]
            except (TypeError, ValueError):
                summary = str(raw)[:200]
        return raw, summary


def _tool_result_sse_events(
    *,
    tool_name: str,
    content: Any,
    step_count: int,
    session_id: str,
    thread_id: str,
    tool_call_id: str = "",
    task=None,
    step=None,
) -> Tuple[List[Dict[str, Any]], bool]:
    """
    生成 tool_result SSE，若输出为 needs_confirmation 则追加写库确认 interrupt。
    返回 (events, write_confirm_emitted)。
    """
    # 先从原始出口解析确认载荷（含完整 pending），再适配给模型看的精简文本
    confirmation = parse_needs_confirmation(content)
    content, summary = process_mcp_tool_output(content, tool_name=tool_name or "")
    import hashlib

    eid_src = tool_call_id or f"{tool_name}|{step_count}|{summary}"
    event_id = "tr-" + hashlib.sha1(eid_src.encode("utf-8")).hexdigest()[:16]
    events: List[Dict[str, Any]] = [
        {
            "type": "tool_result",
            "event_id": event_id,
            "tool_name": tool_name,
            "tool_call_id": tool_call_id,
            "tool_output": content,
            "summary": summary,
            "step": step_count,
        }
    ]
    # 执行循环护栏已落 blocked：同轮立刻推 task_blocked，避免 UI 仍显示「执行中」
    try:
        blob = content if isinstance(content, str) else str(content or "")
        if "loop_guard" in blob or "【执行循环护栏】" in blob:
            import json as _json_lg

            lg = None
            try:
                parsed_lg = _json_lg.loads(blob) if blob.lstrip().startswith("{") else None
                if isinstance(parsed_lg, dict):
                    lg = parsed_lg.get("loop_guard") or (
                        (parsed_lg.get("data") or {}).get("loop_guard")
                        if isinstance(parsed_lg.get("data"), dict)
                        else None
                    )
            except Exception:
                lg = None
            if isinstance(lg, dict) and (
                lg.get("block") or lg.get("blocker_code")
            ):
                events.append(
                    {
                        "type": "task_blocked",
                        "status": "blocked",
                        "acceptance": {
                            "unique_blocker_code": lg.get("blocker_code") or "",
                            "wait_kind": lg.get("wait_kind") or "",
                            "stop_condition": lg.get("stop_condition") or "",
                            "reasons": list(lg.get("reasons") or [])[:6],
                            "recovery": lg.get("recovery") or "",
                            "root_cause": lg.get("root_cause")
                            or lg.get("blocker_code")
                            or "",
                            "tool_call_summary": lg.get("tool_call_summary") or {},
                            "loop_guard": lg.get("loop_guard") or {},
                        },
                        "message_kind": "progress",
                        "payload": {
                            "hint": "执行循环护栏已停止本轮；请按恢复条件处理后「继续」。",
                        },
                    }
                )
    except Exception:
        pass
    if not confirmation:
        # 适配后的文本仍可能带 needs_confirmation（兼容旧路径）
        confirmation = parse_needs_confirmation(content)
    if not confirmation:
        return events, False
    pending = confirmation.get("pending") if isinstance(confirmation.get("pending"), dict) else {}
    pending_cmds = pending.get("commands") if isinstance(pending.get("commands"), list) else []
    logger.info(
        "AgentLoopStreamAPI: Write confirm pending_count=%s session=%s",
        len(pending_cmds)
        if pending_cmds
        else (1 if pending.get("command") else 0),
        session_id,
    )
    events.append(
        build_write_confirm_interrupt(
            session_id=session_id,
            thread_id=thread_id,
            tool_name=tool_name or "execute_skill_script",
            confirmation=confirmation,
            task=task,
            step=step,
        )
    )
    return events, True


def _build_sanitized_messages(messages: List[Any]) -> tuple[List[Any], int]:
    """
    构建合法的消息列表：
    1) 为缺失 ToolMessage 响应的 tool_call 插入占位 ToolMessage
    2) 清理悬空的 ToolMessage（无匹配 tool_call）
    3) 清理有问题的 ToolMessage（content 非字符串 / 过长 / 含 base64）
    返回 (clean_messages, fix_count)
    """
    result: List[Any] = []
    fix_count = 0

    # 当前 pending 的 tool_call IDs 及其工具名
    pending_call_ids: List[str] = []
    pending_call_names: Dict[str, str] = {}

    def _flush_pending() -> None:
        nonlocal fix_count
        for tc_id in pending_call_ids:
            result.append(
                ToolMessage(
                    content="[Tool execution was interrupted]",
                    tool_call_id=tc_id,
                    name=pending_call_names.get(tc_id, "unknown"),
                )
            )
            fix_count += 1
        pending_call_ids.clear()
        pending_call_names.clear()

    def _is_tool_content_problematic(msg: ToolMessage) -> bool:
        content = getattr(msg, "content", None)
        if content is None or not isinstance(content, str):
            return True
        if len(content) > _MAX_SAFE_TOOL_MESSAGE_CHARS:
            return True
        if "data:image/" in content and "base64," in content:
            return True
        return False

    def _stub_oversized_tool_content(content: str) -> str:
        """过大工具结果改为结构化 stub，保留 total/pending_count，避免模型失忆。"""
        text = content if isinstance(content, str) else str(content or "")
        stub: Dict[str, Any] = {
            "status": "truncated_for_context",
            "message": "工具输出过大，已保留关键统计；完整内容见服务端日志/output_ref",
        }
        try:
            data = json.loads(text) if text.lstrip().startswith("{") else None
        except (json.JSONDecodeError, TypeError, ValueError):
            data = None
        if isinstance(data, dict):
            status = str(data.get("status") or "").strip()
            if status:
                stub["status"] = status
            for key in (
                "pending_count",
                "total",
                "case_count",
                "module_count",
                "_full_count",
                "_index_count",
                "summary",
                "message",
            ):
                if data.get(key) is not None:
                    stub[key] = data.get(key)
            nested = data.get("data") if isinstance(data.get("data"), dict) else {}
            for key in ("pending_count", "total", "case_count", "module_count"):
                if stub.get(key) is None and nested.get(key) is not None:
                    stub[key] = nested.get(key)
            evidence = data.get("evidence") if isinstance(data.get("evidence"), dict) else {}
            pending = (
                data.get("pending")
                or nested.get("pending")
                or evidence.get("pending")
            )
            if isinstance(pending, dict):
                cmds = pending.get("commands")
                if isinstance(cmds, list):
                    stub["pending_count"] = stub.get("pending_count") or len(cmds)
            index = data.get("index")
            if isinstance(index, list):
                stub["index_count"] = len(index)
                stub["index_sample"] = index[:5]
        elif "needs_confirmation" in text:
            stub["status"] = "needs_confirmation"
        return json.dumps(stub, ensure_ascii=False)

    for msg in messages:
        # 带 tool_calls 的 AIMessage
        if isinstance(msg, AIMessage) and getattr(msg, "tool_calls", None):
            _flush_pending()
            result.append(msg)

            for tc in msg.tool_calls:
                tc_id = (
                    tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None)
                )
                tc_name = (
                    tc.get("name")
                    if isinstance(tc, dict)
                    else getattr(tc, "name", None)
                )
                if tc_id:
                    tc_id = str(tc_id)
                    pending_call_ids.append(tc_id)
                    pending_call_names[tc_id] = tc_name or "unknown"
            continue

        # ToolMessage 消息
        if isinstance(msg, ToolMessage):
            tc_id = str(getattr(msg, "tool_call_id", "") or "")
            if tc_id in pending_call_ids:
                pending_call_ids.remove(tc_id)
                if _is_tool_content_problematic(msg):
                    raw_content = getattr(msg, "content", None)
                    stub = (
                        _stub_oversized_tool_content(raw_content)
                        if isinstance(raw_content, str)
                        else "[Tool output removed: content was invalid or too large]"
                    )
                    result.append(
                        ToolMessage(
                            content=stub,
                            tool_call_id=tc_id,
                            name=getattr(msg, "name", None)
                            or pending_call_names.get(tc_id, "unknown"),
                        )
                    )
                    fix_count += 1
                else:
                    result.append(msg)
            else:
                # 悬空 ToolMessage，丢弃
                fix_count += 1
            continue

        # 其他消息类型
        _flush_pending()
        result.append(msg)

    _flush_pending()
    return result, fix_count


async def _sanitize_history_before_model_call(
    agent: Any,
    invoke_config: Dict[str, Any],
    log_prefix: str,
) -> Dict[str, Any]:
    """
    统一历史修复入口：读取状态，构建合法消息列表，若有修复则用 REMOVE_ALL + 完整列表覆写。
    """
    try:
        current_state = await agent.aget_state(invoke_config)
    except Exception as e:
        logger.warning("%s: Failed to load state for sanitize: %s", log_prefix, e)
        return {"removed_count": 0, "sanitized": False}

    values = (
        current_state.values
        if hasattr(current_state, "values") and current_state.values
        else {}
    )
    messages = values.get("messages", []) if isinstance(values, dict) else []
    if not messages:
        return {"removed_count": 0, "sanitized": False}

    clean_msgs, fix_count = _build_sanitized_messages(messages)
    if fix_count == 0:
        return {"removed_count": 0, "sanitized": False}

    # 用 REMOVE_ALL + 完整干净列表替换状态
    update_payload = [RemoveMessage(id="__remove_all__"), *clean_msgs]

    available_nodes = list(getattr(agent, "nodes", {}).keys())
    preferred_nodes = [n for n in ("model", "agent", "tools") if n in available_nodes]
    if available_nodes and available_nodes[0] not in preferred_nodes:
        preferred_nodes.append(available_nodes[0])
    preferred_nodes.append(None)

    success = False
    last_error: Optional[Exception] = None
    for as_node in preferred_nodes:
        try:
            if as_node is None:
                await agent.aupdate_state(invoke_config, {"messages": update_payload})
            else:
                await agent.aupdate_state(
                    invoke_config, {"messages": update_payload}, as_node=as_node
                )
            success = True
            logger.info(
                "%s: Sanitized history via REMOVE_ALL, fixed %d issues, %d clean messages (as_node=%s)",
                log_prefix,
                fix_count,
                len(clean_msgs),
                as_node or "auto",
            )
            break
        except Exception as e:
            last_error = e

    if not success:
        logger.error(
            "%s: Failed to sanitize history. fix_count=%d, available_nodes=%s, error=%s",
            log_prefix,
            fix_count,
            available_nodes,
            last_error,
        )
        return {"removed_count": 0, "sanitized": False}

    return {"removed_count": fix_count, "sanitized": True}


async def _persist_corrected_final_message(
    agent: Any,
    invoke_config: Dict[str, Any],
    original_text: str,
    corrected_text: str,
    log_prefix: str,
) -> bool:
    """Persist a server-side correction so a refresh cannot resurrect a bad final answer."""
    if not corrected_text:
        return False
    try:
        state = await agent.aget_state(invoke_config)
        values = state.values if getattr(state, "values", None) else {}
        messages = list(values.get("messages", [])) if isinstance(values, dict) else []
        target_index = None
        if original_text:
            for index in range(len(messages) - 1, -1, -1):
                msg = messages[index]
                if not isinstance(msg, AIMessage) or getattr(msg, "tool_calls", None):
                    continue
                content = msg.content
                if isinstance(content, list):
                    content = "".join(
                        item.get("text", "") if isinstance(item, dict)
                        else (item if isinstance(item, str) else "")
                        for item in content
                    )
                if str(content or "").strip() == original_text:
                    target_index = index
                    break
        if target_index is None and original_text:
            logger.warning("%s: corrected final message not found in checkpoint", log_prefix)
            return False
        if target_index is None:
            # 唯一阻塞停在工具结果之后时，模型没有终答可替换，直接追加中文阻塞说明
            messages.append(AIMessage(content=corrected_text))
            payload = [RemoveMessage(id="__remove_all__"), *messages]
            nodes = list(getattr(agent, "nodes", {}).keys())
            preferred = [node for node in ("model", "agent", "tools") if node in nodes]
            if nodes and nodes[0] not in preferred:
                preferred.append(nodes[0])
            preferred.append(None)
            for as_node in preferred:
                try:
                    if as_node is None:
                        await agent.aupdate_state(invoke_config, {"messages": payload})
                    else:
                        await agent.aupdate_state(
                            invoke_config, {"messages": payload}, as_node=as_node
                        )
                    logger.info(
                        "%s: appended blocked final answer in checkpoint", log_prefix
                    )
                    return True
                except Exception:
                    continue
            logger.warning("%s: corrected final message not found in checkpoint", log_prefix)
            return False

        try:
            replacement = messages[target_index].model_copy(
                update={"content": corrected_text}
            )
        except Exception:
            replacement = AIMessage(content=corrected_text)
        messages[target_index] = replacement
        payload = [RemoveMessage(id="__remove_all__"), *messages]
        nodes = list(getattr(agent, "nodes", {}).keys())
        preferred = [node for node in ("model", "agent", "tools") if node in nodes]
        if nodes and nodes[0] not in preferred:
            preferred.append(nodes[0])
        preferred.append(None)
        for as_node in preferred:
            try:
                if as_node is None:
                    await agent.aupdate_state(invoke_config, {"messages": payload})
                else:
                    await agent.aupdate_state(
                        invoke_config, {"messages": payload}, as_node=as_node
                    )
                logger.info("%s: persisted corrected final answer in checkpoint", log_prefix)
                return True
            except Exception:
                continue
        logger.error("%s: failed to persist corrected final answer", log_prefix)
    except Exception as exc:
        logger.warning("%s: failed to load/persist corrected final answer: %s", log_prefix, exc)
    return False


def calculate_context_tokens(
    messages: List[Any],
    model_name: str = "gpt-4o",
    tools: Optional[list] = None,
    system_prompt: Optional[str] = None,
) -> tuple[int, int, int]:
    """
    计算当前上下文 Token

    优先使用最后一条带 usage_metadata 的消息；
    如果 provider 未返回 usage_metadata，则回退到内容估算 + 真实开销。

    Args:
        messages: 消息列表
        model_name: 模型名称
        tools: 工具对象列表，用于精确计算开销
        system_prompt: 系统提示词，用于精确计算开销
    """
    # 1) 优先使用 usage_metadata（最准确）
    for msg in reversed(messages):
        if hasattr(msg, "usage_metadata") and msg.usage_metadata:
            usage = msg.usage_metadata
            input_tokens = usage.get("input_tokens", 0) or 0
            output_tokens = usage.get("output_tokens", 0) or 0
            total_tokens = usage.get("total_tokens", 0) or (
                input_tokens + output_tokens
            )

            if total_tokens > 0:
                return input_tokens, output_tokens, total_tokens

    # 2) 回退到内容估算 + 真实开销（避免 context_update 始终为 0）
    from orchestrator_integration.middleware_config import _calculate_overhead_tokens

    overhead = _calculate_overhead_tokens(model_name, tools, system_prompt)

    content_tokens = 0
    for msg in messages:
        if hasattr(msg, "content") and msg.content:
            content = msg.content if isinstance(msg.content, str) else str(msg.content)
            content_tokens += context_checker.count_tokens(content, model_name)

    estimated_total = content_tokens + overhead
    return 0, 0, estimated_total


def _is_unreliable_default_detected_limit(
    model_name: str, detected_limit: Optional[int]
) -> bool:
    """
    判断检测上限是否仅来自未知模型的默认回退值（如 128000）。
    该场景下应优先信任用户配置的 context_limit。
    """
    if not isinstance(detected_limit, int) or detected_limit <= 0:
        return False

    default_limit = int(MODEL_CONTEXT_LIMITS.get("default", 128000))
    if detected_limit != default_limit:
        return False

    normalized_name = (model_name or "").lower()
    for model_key in MODEL_CONTEXT_LIMITS.keys():
        if model_key == "default":
            continue
        if model_key in normalized_name:
            return False

    return True


def resolve_runtime_context_limit(
    config_context_limit: Optional[int], llm, model_name: str
) -> int:
    """
    运行时上下文限制（与 middleware_config 保持一致，用户优先）：
    - 用户配置存在时：直接使用 config
    - 无 config 时：profile > 可靠 detected > 默认值
    """
    config_limit = (
        config_context_limit
        if isinstance(config_context_limit, int) and config_context_limit > 0
        else None
    )
    detected_limit = (
        get_context_limit_from_llm(llm, fallback_model_name=model_name)
        if llm is not None
        else None
    )

    profile_limit = None
    if llm is not None:
        profile = getattr(llm, "profile", None)
        if isinstance(profile, dict):
            max_input_tokens = profile.get("max_input_tokens")
            if isinstance(max_input_tokens, int) and max_input_tokens > 0:
                profile_limit = max_input_tokens

    unreliable_detected_limit = _is_unreliable_default_detected_limit(
        model_name, detected_limit
    )

    if config_limit:
        return config_limit

    if profile_limit:
        return profile_limit

    if (
        isinstance(detected_limit, int)
        and detected_limit > 0
        and not unreliable_detected_limit
    ):
        return detected_limit

    return 128000


@method_decorator(csrf_exempt, name="dispatch")
class AgentLoopStreamAPIView(View):
    """
    Agent Loop 聊天 API (LangChain v1 重构版)

    核心特性：
    - 使用 create_agent() 统一创建 Agent
    - SummarizationMiddleware 自动上下文压缩
    - HumanInTheLoopMiddleware 处理 HITL 审批
    - 在流处理层检测工具调用生成步骤事件
    - 支持 stream 参数：
      - stream=true (默认)：返回 SSE 流式响应
      - stream=false：返回普通 JSON 响应
    """

    # 最大步骤数（用于前端显示）
    MAX_STEPS = 500

    def _update_session_token_usage(
        self, session_id: str, input_tokens: int, output_tokens: int,
        cache_read_tokens: int = 0, user_id=None, project_id=None,
        *,
        duration_ms: int = 0,
        usage_already_recorded: bool = False,
    ):
        """更新会话 Token 统计，并扣减 AgentTask 持久化预算（FR07.1/7.2）。"""
        if usage_already_recorded:
            from django.db.models import F
            ChatSession.objects.filter(session_id=session_id).update(request_count=F("request_count") + 1)
            return
        try:
            from django.db.models import F
            from django.utils import timezone

            ChatSession.objects.filter(session_id=session_id).update(
                total_input_tokens=F("total_input_tokens") + input_tokens,
                total_output_tokens=F("total_output_tokens") + output_tokens,
                total_tokens=F("total_tokens") + input_tokens + output_tokens,
                total_cache_read_tokens=F("total_cache_read_tokens") + cache_read_tokens,
                request_count=F("request_count") + 1,
                updated_at=timezone.now(),
            )
        except Exception as e:
            logger.warning(f"Failed to update session token usage: {e}")

        # 写入独立记录（不随会话删除而丢失）
        try:
            from langgraph_integration.models import TokenUsageRecord

            TokenUsageRecord.objects.create(
                user_id=user_id,
                project_id=project_id,
                session_id=session_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=input_tokens + output_tokens,
                cache_read_tokens=cache_read_tokens,
            )
        except Exception as e:
            logger.warning(f"Failed to create TokenUsageRecord: {e}")

        # 持久化任务预算：模型 Token + 本轮耗时
        try:
            from orchestrator_integration.agent_runtime import consume_budget
            from orchestrator_integration.models import AgentTask

            total = int(input_tokens or 0) + int(output_tokens or 0)
            if total <= 0 and duration_ms <= 0:
                return
            chat = ChatSession.objects.filter(session_id=session_id).first()
            if chat is None:
                return
            task = (
                AgentTask.objects.filter(session=chat)
                .exclude(status__in=("completed", "failed", "cancelled"))
                .order_by("-updated_at")
                .first()
            )
            if task is None:
                return
            ok, detail = consume_budget(
                task, tokens=total, duration_ms=max(0, int(duration_ms or 0))
            )
            if not ok:
                logger.warning(
                    "AgentTask token/duration budget exceeded session=%s detail=%s",
                    session_id,
                    detail,
                )
        except Exception as e:
            logger.debug("Failed to consume agent task token budget: %s", e)

    async def authenticate_request(self, request):
        """JWT 认证"""
        auth_header = request.META.get("HTTP_AUTHORIZATION")
        if not auth_header or not auth_header.startswith("Bearer "):
            raise AuthenticationFailed("Authentication credentials were not provided.")

        token = auth_header.split(" ")[1]
        jwt_auth = JWTAuthentication()

        try:
            validated_token = await sync_to_async(jwt_auth.get_validated_token)(token)
            user = await sync_to_async(jwt_auth.get_user)(validated_token)
            return user
        except Exception as e:
            raise AuthenticationFailed(f"Invalid token: {str(e)}")

    async def _subscribe_running_task(self, runtime_task, *, reason: str = "lease_held"):
        """未取得执行权的连接只订阅事件，不写计划、不收尾、不改审批。"""
        from orchestrator_integration.runtime.execution_ownership import (
            OPEN_SUBSCRIBE_STATUSES,
            drain_events_after,
            events_after,
        )

        lease_msg = (
            "任务正由其他执行者处理。本连接只订阅进度，不接管执行。"
        )
        _st_lease = str(getattr(runtime_task, "status", "") or "")
        yield create_sse_data(
            {
                "type": "task_status",
                "error_code": (
                    "task_cancelling" if _st_lease == "cancelling" else reason
                ),
                "task_id": runtime_task.public_task_id or str(runtime_task.id),
                "status": runtime_task.status,
                "message": lease_msg,
                "payload": {
                    "lease_owner": runtime_task.lease_owner,
                    "acquired": False,
                    "subscribe_only": True,
                },
            }
        )
        last_seq = 0
        idle_rounds = 0
        while True:
            def _poll():
                runtime_task.refresh_from_db()
                evs = list(events_after(runtime_task, last_seq))
                return evs, str(runtime_task.status or ""), runtime_task.lease_owner

            try:
                evs, status_now, owner_now = await sync_to_async(
                    _poll, thread_sensitive=False
                )()
            except Exception:
                break
            for ev in evs:
                last_seq = int(ev.get("sequence") or last_seq)
                yield create_sse_data(
                    {
                        "type": "task_event",
                        "task_id": runtime_task.public_task_id
                        or str(runtime_task.id),
                        "event": ev,
                        "status": status_now,
                    }
                )
            if len(evs) >= 100:
                idle_rounds = 0
                continue
            if status_now not in OPEN_SUBSCRIBE_STATUSES:
                def _drain_tail():
                    runtime_task.refresh_from_db()
                    return drain_events_after(runtime_task, last_seq)

                try:
                    tail = await sync_to_async(_drain_tail, thread_sensitive=False)()
                except Exception:
                    tail = []
                if tail:
                    for ev in tail:
                        last_seq = int(ev.get("sequence") or last_seq)
                        yield create_sse_data(
                            {
                                "type": "task_event",
                                "task_id": runtime_task.public_task_id
                                or str(runtime_task.id),
                                "event": ev,
                                "status": status_now,
                            }
                        )
                    idle_rounds = 0
                    continue
                yield create_sse_data(
                    {
                        "type": "complete",
                        "status": status_now,
                        "task_status": status_now,
                        "subscribe_only": True,
                    }
                )
                yield "data: [DONE]\n\n"
                return
            idle_rounds += 1
            if idle_rounds > 450:
                yield create_sse_data(
                    {
                        "type": "complete",
                        "status": "lease_held",
                        "task_status": status_now,
                        "subscribe_only": True,
                        "lease_owner": owner_now,
                    }
                )
                yield "data: [DONE]\n\n"
                return
            await asyncio.sleep(0.8)

    async def _accept_and_subscribe_long_task(
        self,
        request,
        user_message: str,
        session_id: str,
        project_id: str,
        project: Project,
        knowledge_base_id: Optional[int] = None,
        use_knowledge_base: bool = True,
        prompt_id: Optional[int] = None,
        uploaded_images_base64: Optional[List[str]] = None,
        generate_playwright_script: bool = False,
        test_case_id: Optional[int] = None,
        use_pytest: bool = True,
        file_ids: Optional[List[int]] = None,
        similarity_threshold: float = 0.3,
        top_k: int = 5,
        config_overrides: Optional[Dict[str, Any]] = None,
        resume_task_id: str = "",
        after_sequence: int = 0,
        after_event_id: str = "",
    ):
        """聊天入口仅受理并按事件序号订阅；执行由后台执行者领取。"""
        from orchestrator_integration.long_task_executor import dispatch_long_task
        from orchestrator_integration.long_task_runtime import (
            SUBSCRIBE_OPEN_STATUSES,
            accept_long_task,
            chat_sse_after,
        )

        turn = {
            "message": user_message,
            "session_id": session_id,
            "project_id": int(project_id) if str(project_id).isdigit() else project_id,
            "knowledge_base_id": knowledge_base_id,
            "use_knowledge_base": use_knowledge_base,
            "prompt_id": prompt_id,
            "uploaded_images_base64": uploaded_images_base64,
            "generate_playwright_script": generate_playwright_script,
            "test_case_id": test_case_id,
            "use_pytest": use_pytest,
            "file_ids": file_ids or [],
            "similarity_threshold": similarity_threshold,
            "top_k": top_k,
            "config_overrides": config_overrides,
            "resume_task_id": resume_task_id,
            "user_id": getattr(request.user, "id", None),
        }
        task = await sync_to_async(accept_long_task, thread_sensitive=False)(
            user=request.user,
            project=project,
            session_id=session_id,
            message=user_message,
            resume_task_id=resume_task_id,
            turn=turn,
        )
        yield create_sse_data(
            {
                "type": "start",
                "session_id": session_id,
                "project_id": project_id,
                "display_message": user_message,
                "mode": "agent_loop",
                "task_id": getattr(task, "public_task_id", None) or str(task.pk),
                "independent_run": True,
                "subscribe_only": True,
            }
        )
        await sync_to_async(dispatch_long_task, thread_sensitive=False)(task.pk)

        last_seq = int(after_sequence or 0)
        if last_seq <= 0 and after_event_id:
            from orchestrator_integration.agent_runtime import sequence_after_event_id

            last_seq = await sync_to_async(sequence_after_event_id, thread_sensitive=False)(
                task, after_event_id
            )
        idle_rounds = 0
        while True:
            def _poll():
                task.refresh_from_db()
                return (
                    chat_sse_after(task, last_seq),
                    str(task.status or ""),
                    task.lease_owner,
                )

            try:
                events, status_now, owner_now = await sync_to_async(
                    _poll, thread_sensitive=False
                )()
            except Exception:
                break
            for payload in events:
                last_seq = int(payload.get("sequence") or last_seq)
                yield create_sse_data(payload)
            if len(events) >= 200:
                idle_rounds = 0
                continue
            if status_now not in SUBSCRIBE_OPEN_STATUSES:
                from orchestrator_integration.long_task_runtime import drain_chat_sse

                def _drain_rest():
                    task.refresh_from_db()
                    return drain_chat_sse(task, last_seq)

                try:
                    rest = await sync_to_async(_drain_rest, thread_sensitive=False)()
                except Exception:
                    rest = []
                if rest:
                    for payload in rest:
                        last_seq = int(payload.get("sequence") or last_seq)
                        yield create_sse_data(payload)
                    idle_rounds = 0
                    continue
                yield create_sse_data(
                    {
                        "type": "complete",
                        "status": status_now,
                        "task_status": status_now,
                        "task_id": task.public_task_id or str(task.pk),
                        "subscribe_only": True,
                        "sequence": last_seq,
                    }
                )
                yield "data: [DONE]\n\n"
                return
            idle_rounds += 1
            if idle_rounds > 3600:
                yield create_sse_data(
                    {
                        "type": "complete",
                        "status": status_now,
                        "task_status": status_now,
                        "subscribe_only": True,
                        "lease_owner": owner_now,
                        "sequence": last_seq,
                    }
                )
                yield "data: [DONE]\n\n"
                return
            await asyncio.sleep(0.4)

    async def _create_stream_generator(
        self,
        request,
        user_message: str,
        session_id: str,
        project_id: str,
        project: Project,
        knowledge_base_id: Optional[int] = None,
        use_knowledge_base: bool = True,
        prompt_id: Optional[int] = None,
        uploaded_images_base64: Optional[List[str]] = None,
        generate_playwright_script: bool = False,
        test_case_id: Optional[int] = None,
        use_pytest: bool = True,
        file_ids: Optional[List[int]] = None,
        similarity_threshold: float = 0.3,
        top_k: int = 5,
        config_overrides: Optional[Dict[str, Any]] = None,
        resume_task_id: str = "",
        executor_lease_owner: str = "",
    ):
        """
        创建 SSE 流式生成器（LangChain v1 重构版）

        使用 create_agent + astream 模式，替代旧的 AgentOrchestrator 循环。
        通过检测 updates 流中的工具调用来生成 step_start/step_complete 事件。
        """
        thread_id = f"{request.user.id}_{project_id}_{session_id}"
        file_ids = file_ids or []
        resume_task_id = str(resume_task_id or "").strip()
        config_overrides = config_overrides if isinstance(config_overrides, dict) else None
        similarity_threshold, top_k = _normalize_kb_search_params(
            similarity_threshold, top_k
        )
        chat_activity_task = None
        _lease_held_exit = False

        # 尽早推送 start，避免知识库预检索/Rerank 阻塞导致前端长时间无任何 SSE
        yield create_sse_data(
            {
                "type": "start",
                "session_id": session_id,
                "thread_id": thread_id,
                "project_id": project_id,
                "display_message": user_message,
                "mode": "agent_loop",
                "created_at": None,
            }
        )

        chat_activity_task = asyncio.create_task(
            _keep_chat_activity_fresh(session_id)
        )
        try:
            attached_files = await sync_to_async(validate_file_ids)(file_ids, project, request.user)
            llm_attachment_context = await sync_to_async(build_llm_attachment_context)(attached_files)
            if file_ids:
                await sync_to_async(sync_file_references)(file_ids, project, FileReference.REF_LLM_CHAT, session_id, request.user)
        except Exception as exc:
            yield create_sse_data({"type": "error", "message": f"附件校验失败: {exc}"})
            return

        # 1. 获取 LLM 配置
        try:
            active_config = await sync_to_async(LLMConfig.objects.get)(is_active=True)
            logger.info(f"AgentLoopStreamAPI: Using LLM config: {active_config.name}")
            context_limit = active_config.context_limit or 128000
            model_name = active_config.name or "gpt-4o"
        except LLMConfig.DoesNotExist:
            yield create_sse_data(
                {"type": "error", "message": "No active LLM configuration found"}
            )
            return

        # 2. 验证多模态支持
        if uploaded_images_base64 and not active_config.supports_vision:
            yield create_sse_data(
                {
                    "type": "error",
                    "message": f"模型 {active_config.name} 不支持图片输入",
                }
            )
            return

        agent_runtime = None
        user_stopped = False
        interrupt_detected = False
        unique_block_halt = False
        _captcha_announced = False
        try:
            # 3. 初始化 LLM
            llm = await sync_to_async(create_llm_instance)(
                active_config, temperature=0.7
            )
            context_limit = resolve_runtime_context_limit(
                active_config.context_limit, llm, model_name
            )

            # 4. 工具列表先留空；MCP 等意图分区确定需求后再按需加载
            tools: List[Any] = []

            # 5. 添加知识库工具
            _requested_knowledge_base_id = knowledge_base_id
            _kb_auto_mounted = False
            if not knowledge_base_id and project_id:
                from knowledge.langgraph_integration import (
                    resolve_project_knowledge_base_id,
                )

                resolved_kb = await sync_to_async(resolve_project_knowledge_base_id)(
                    project_id
                )
                if resolved_kb:
                    knowledge_base_id = resolved_kb
                    use_knowledge_base = True
                    _kb_auto_mounted = True
            if knowledge_base_id:
                from orchestrator_integration.knowledge_scope import (
                    resolve_bound_knowledge_base_id,
                )

                bound_kb = await sync_to_async(resolve_bound_knowledge_base_id)(
                    knowledge_base_id, project_id, auto_mount=True
                )
                if bound_kb:
                    if str(bound_kb) != str(knowledge_base_id):
                        _kb_auto_mounted = True
                    knowledge_base_id = bound_kb
                else:
                    knowledge_base_id = None
            logger.info(
                "AgentLoopStreamAPI: 检查知识库工具 - knowledge_base_id=%s "
                "use_knowledge_base=%s auto=%s",
                knowledge_base_id,
                use_knowledge_base,
                _kb_auto_mounted,
            )
            if knowledge_base_id and use_knowledge_base:
                try:
                    from knowledge.langgraph_integration import create_knowledge_tool

                    logger.info(
                        "AgentLoopStreamAPI: 正在创建知识库工具 threshold=%s top_k=%s",
                        similarity_threshold,
                        top_k,
                    )
                    kb_tool = await sync_to_async(create_knowledge_tool)(
                        knowledge_base_id=knowledge_base_id,
                        user=request.user,
                        similarity_threshold=similarity_threshold,
                        top_k=top_k,
                    )
                    tools.append(kb_tool)
                    logger.info(
                        f"AgentLoopStreamAPI: ✅ 知识库工具已添加: {kb_tool.name}"
                    )
                except Exception as e:
                    logger.warning(
                        f"AgentLoopStreamAPI: ❌ Knowledge tool creation failed: {e}",
                        exc_info=True,
                    )
            else:
                logger.info(
                    f"AgentLoopStreamAPI: ⚠️ 跳过知识库工具 (knowledge_base_id={knowledge_base_id}, use_knowledge_base={use_knowledge_base})"
                )

            # 先推进度再 import：同步重导入若堵在事件循环上，前端会像「对话停住」
            yield create_sse_data(
                {
                    "type": "status",
                    "message": "正在解析意图并挂载执行工具…",
                }
            )
            try:
                from orchestrator_integration.chat_activity import (
                    runtime_git_head,
                    touch_chat_active,
                )

                touch_chat_active(session_id=session_id or "", reason="post_kb_tools")
                logger.info(
                    "AgentLoopStreamAPI: post_kb → routing session=%s git=%s",
                    session_id,
                    runtime_git_head(),
                )
            except Exception:
                logger.info(
                    "AgentLoopStreamAPI: post_kb → routing session=%s", session_id
                )

            # 6. 意图分区 → 按区挂载 Skill 工具（非 LLM 语义选 skill）
            # 自动挂上的项目库只提供检索工具，不把执行任务改成知识库问答。
            kb_qa_mode = bool(_requested_knowledge_base_id and use_knowledge_base)
            # 必须进线程：builtin_tools/langchain 首次 import 可达数秒～数十秒
            from orchestrator_integration.chat_activity import (
                import_agent_loop_routing_deps,
            )

            _t0 = time.monotonic()
            _deps = await sync_to_async(
                import_agent_loop_routing_deps, thread_sensitive=False
            )()
            logger.info(
                "AgentLoopStreamAPI: routing deps imported in %.2fs session=%s",
                time.monotonic() - _t0,
                session_id,
            )
            get_builtin_tools = _deps["get_builtin_tools"]
            detect_user_write_approval = _deps["detect_user_write_approval"]
            apply_intent_routing = _deps["apply_intent_routing"]
            classify_user_intent = _deps["classify_user_intent"]
            decide_kb_access_policy = _deps["decide_kb_access_policy"]
            ZONE_BROWSER = _deps["ZONE_BROWSER"]
            resolve_skill_zone = _deps["resolve_skill_zone"]
            zone_skills = _deps["zone_skills"]
            TURN_AMBIGUOUS = _deps["TURN_AMBIGUOUS"]
            ambiguous_candidates_payload = _deps["ambiguous_candidates_payload"]
            classify_turn_relation = _deps["classify_turn_relation"]
            executable_open_tasks = _deps["executable_open_tasks"]
            list_open_task_contexts = _deps["list_open_task_contexts"]
            load_open_task_context = _deps["load_open_task_context"]
            routing_text_for_classify = _deps["routing_text_for_classify"]
            should_preserve_execution = _deps["should_preserve_execution"]
            stage_specs_from_prior = _deps["stage_specs_from_prior"]

            # FR08.4/08.5：分类与工具裁剪前加载未完成任务（顺序不得颠倒）
            _prior_task = None
            _open_tasks = []
            try:
                _open_tasks = await sync_to_async(
                    list_open_task_contexts, thread_sensitive=False
                )(
                    session_id=session_id or "",
                    user_id=int(request.user.id),
                    project_id=int(project_id) if project_id else None,
                )
                _prior_task = await sync_to_async(
                    load_open_task_context, thread_sensitive=False
                )(
                    session_id=session_id or "",
                    user_id=int(request.user.id),
                    project_id=int(project_id) if project_id else None,
                    resume_task_id=resume_task_id or "",
                )
            except Exception as prior_err:
                logger.warning(
                    "AgentLoopStreamAPI: load prior task failed: %s", prior_err
                )
                _prior_task = None
            # 消歧只看可执行任务，避免僵尸 QA/空阶段任务把「继续」静默卡死
            _exec_open = executable_open_tasks(_open_tasks)
            try:
                from orchestrator_integration.turn_context import (
                    captcha_resume_target,
                    is_bare_continue_phrase,
                    latest_paused_captcha_task,
                    looks_like_captcha_reply,
                    requested_task_id,
                )

                _named_id = requested_task_id(user_message or "")
                if _named_id and not resume_task_id:
                    from orchestrator_integration.runtime.task_store import TaskStore

                    _binding = await sync_to_async(
                        TaskStore().lookup_resume_target, thread_sensitive=False
                    )(
                        _named_id,
                        session_id=session_id or "",
                        user_id=int(request.user.id),
                    )
                    logger.info(
                        "AgentLoopStreamAPI: requested_task_id=%s resolved_task_id=%s "
                        "ok=%s error=%s session=%s",
                        _binding.get("requested_task_id"),
                        _binding.get("resolved_task_id") or "-",
                        _binding.get("ok"),
                        _binding.get("error") or "-",
                        session_id,
                    )
                    if not _binding.get("ok"):
                        _bind_err_msg = {
                            "task_not_found": "没有找到这个 task_id，未创建新任务。",
                            "task_not_in_session": "这个 task_id 不属于当前会话，未创建新任务。",
                            "task_not_recoverable": "这个任务已结束，不能续跑，未创建新任务。",
                        }.get(
                            str(_binding.get("error") or ""),
                            "无法续跑指定任务，未创建新任务。",
                        )
                        yield create_sse_data(
                            {
                                "type": "task_status",
                                "status": "error",
                                "error_code": str(_binding.get("error") or "resume_rejected"),
                                "message": _bind_err_msg,
                                "requested_task_id": _named_id,
                                "resolved_task_id": "",
                                "message_kind": "final",
                            }
                        )
                        yield create_sse_data(
                            {
                                "type": "stream",
                                "data": _bind_err_msg,
                                "message_kind": "final",
                            }
                        )
                        yield "data: [DONE]\n\n"
                        return
                    resume_task_id = str(_binding.get("resolved_task_id") or _named_id)
                    _named_prior = await sync_to_async(
                        load_open_task_context, thread_sensitive=False
                    )(
                        session_id=session_id or "",
                        user_id=int(request.user.id),
                        project_id=int(project_id) if project_id else None,
                        resume_task_id=resume_task_id,
                    )
                    if _named_prior is not None:
                        _prior_task = _named_prior
                elif not resume_task_id and (
                    is_bare_continue_phrase(user_message or "")
                    or looks_like_captcha_reply(user_message or "")
                ):
                    _captcha_task = captcha_resume_target(_open_tasks)
                    if _captcha_task is None and looks_like_captcha_reply(
                        user_message or ""
                    ):
                        _captcha_task = await sync_to_async(
                            latest_paused_captcha_task, thread_sensitive=False
                        )(
                            session_id=session_id or "",
                            user_id=int(request.user.id),
                        )
                    if _captcha_task is not None:
                        resume_task_id = _captcha_task.public_task_id
                        _prior_task = _captcha_task
                        logger.info(
                            "AgentLoopStreamAPI: requested_task_id=%s "
                            "resolved_task_id=%s ok=True error=- session=%s",
                            "-",
                            resume_task_id,
                            session_id,
                        )
            except Exception as _bind_err:
                logger.debug("continue target bind skipped: %s", _bind_err)
            if not resume_task_id:
                try:
                    from orchestrator_integration.turn_context import (
                        prefer_case_execute_prior,
                    )

                    _prior_task = prefer_case_execute_prior(
                        _prior_task, _open_tasks
                    )
                except Exception:
                    pass
            if (
                not resume_task_id
                and _prior_task is not None
                and not _prior_task.is_executable_stage
                and _exec_open
            ):
                _prior_task = _exec_open[0]
            elif (
                not resume_task_id
                and _prior_task is None
                and len(_exec_open) == 1
            ):
                _prior_task = _exec_open[0]
            # 完整「执行…用例」：丢掉不可执行 prior，避免 turn=continue 绑到 fetch_conditions
            try:
                from orchestrator_integration.task_goal import (
                    parse_task_goal as _parse_turn_goal,
                    task_goal_is_execute as _turn_is_execute,
                )

                _turn_task_goal = _parse_turn_goal(user_message or "")
                if (
                    not resume_task_id
                    and _turn_is_execute(_turn_task_goal)
                    and (
                        _prior_task is None
                        or not getattr(_prior_task, "is_executable_stage", False)
                    )
                ):
                    _prior_task = None
            except Exception:
                _turn_task_goal = None
                pass
            _turn_relation = classify_turn_relation(
                user_message,
                _prior_task,
                open_count=len(_exec_open),
                resume_task_id=resume_task_id or "",
            )
            logger.info(
                "AgentLoopStreamAPI: turn_relation=%s open=%s exec_open=%s "
                "prior=%s resume_task_id=%r msg=%r",
                _turn_relation,
                len(_open_tasks),
                len(_exec_open),
                getattr(_prior_task, "public_task_id", None),
                resume_task_id or "",
                (user_message or "")[:40],
            )
            # RC20：多任务消歧 — 只问一次，不新建/不静默续错任务
            if _turn_relation == TURN_AMBIGUOUS:
                payload = ambiguous_candidates_payload(_exec_open or _open_tasks)
                amb_msg = str(
                    payload.get("message")
                    or "当前会话有多个未完成任务，请指定要继续哪一个（task_id）。"
                )
                # 附候选，便于聊天区直接可见（前端旧版忽略 task_status 时也能看到）
                cand_lines = []
                for c in payload.get("candidates") or []:
                    cand_lines.append(
                        f"- task_id={c.get('task_id')}｜{(c.get('goal') or '')[:80]}"
                    )
                if cand_lines:
                    amb_msg = amb_msg + "\n" + "\n".join(cand_lines)
                logger.warning(
                    "AgentLoopStreamAPI: ambiguous continue session=%s candidates=%s",
                    session_id,
                    [c.get("task_id") for c in (payload.get("candidates") or [])],
                )
                yield create_sse_data(
                    {
                        "type": "task_status",
                        "status": "ambiguous",
                        "error_code": "ambiguous_tasks",
                        "message": amb_msg,
                        "payload": payload,
                        "message_kind": "final",
                    }
                )
                # 写入 stream，避免前端只处理 task_blocked/completed 时「像没触发对话」
                yield create_sse_data(
                    {
                        "type": "stream",
                        "data": amb_msg,
                        "message_kind": "final",
                    }
                )
                yield create_sse_data(
                    {
                        "type": "complete",
                        "status": "ambiguous",
                        "task_status": "ambiguous",
                        "message_kind": "final",
                    }
                )
                yield "data: [DONE]\n\n"
                return
            _preserve_exec = should_preserve_execution(_prior_task, _turn_relation)
            _routing_message = routing_text_for_classify(
                user_message, _prior_task, _turn_relation
            )
            logger.info(
                "AgentLoopStreamAPI: turn_relation=%s preserve_exec=%s prior=%s stage=%s",
                _turn_relation,
                _preserve_exec,
                getattr(_prior_task, "public_task_id", None),
                getattr(_prior_task, "current_stage", None),
            )

            user_write_approved = detect_user_write_approval(user_message)
            logger.info(
                "AgentLoopStreamAPI: 本轮写入授权=%s（按用户原话判定）",
                user_write_approved,
            )
            _prefetch_query_early = sanitize_prefetch_query(user_message)
            _prefetch_for_policy = sanitize_prefetch_query(
                user_message, keep_hosts=False
            )
            from orchestrator_integration.task_goal import (
                select_shared_task_goal,
                task_goal_is_execute,
            )
            from orchestrator_integration.turn_context import is_turn_control_reply

            _prior_goal_facts = (
                dict(getattr(_prior_task, "facts", None) or {})
                if _prior_task is not None
                else {}
            )
            _shared_task_goal, _new_user_requirement = select_shared_task_goal(
                user_message or "",
                prior_facts=_prior_goal_facts,
                prior_goal_text=str(getattr(_prior_task, "goal", "") or ""),
                turn_relation=_turn_relation,
                preserve_exec=bool(_preserve_exec),
                control_reply=is_turn_control_reply(user_message or ""),
            )
            _early_decision = classify_user_intent(
                _routing_message, task_goal=_shared_task_goal
            )
            _early_kb_policy = decide_kb_access_policy(
                _routing_message,
                _early_decision,
                prefetch_query=_prefetch_for_policy,
                task_goal=_shared_task_goal,
            )
            skill_zone = resolve_skill_zone(
                _routing_message,
                _early_decision,
                _early_kb_policy,
                prior_stage=getattr(_prior_task, "current_stage", "") or "",
                prior_auth=getattr(_prior_task, "auth_scope", None) or {},
                turn_relation=_turn_relation,
                task_goal=_shared_task_goal,
            )
            from orchestrator_integration.domain_specialists import run_specialist_prep
            from orchestrator_integration.playbooks import (
                playbook_hint,
                resolve_playbook,
            )
            from orchestrator_integration.task_commission import (
                commission_hint,
                commission_task,
            )
            from orchestrator_integration.telemetry_context import (
                TelemetryContext,
                set_telemetry_context,
            )

            # 剧本前置：先命中高频路径，再立项主/辅授权（未命中才走更宽动态面）
            active_playbook = resolve_playbook(
                _routing_message,
                skill_zone,
                _early_decision,
                _early_kb_policy,
                task_goal=_shared_task_goal,
            )
            # pending 未空：拒新 discovery/KB 剧本，强制续跑执行
            _prior_facts_early = (
                dict(getattr(_prior_task, "facts", None) or {})
                if _prior_task is not None
                else {}
            )
            try:
                from orchestrator_integration.execute_step_ledger import (
                    run_cases_pending_active,
                )

                _prior_pending = bool(
                    _prior_task is not None
                    and (
                        getattr(_prior_task, "has_incomplete_execute_ledger", False)
                        or run_cases_pending_active(_prior_facts_early)
                    )
                )
            except Exception:
                _prior_pending = bool(
                    _prior_task is not None
                    and getattr(_prior_task, "has_incomplete_execute_ledger", False)
                )
            # 领域知识问答 / 需求正文粘贴：不得被 pending 账本强行改回
            # testcase_execute（否则短问答或分析需求会拖成超长浏览器环）。
            from orchestrator_integration.turn_context import (
                is_domain_knowledge_qa as _is_domain_kb_qa,
                is_requirement_paste as _is_req_paste,
            )

            _domain_kb_ask = _is_domain_kb_qa(user_message)
            _req_paste = _is_req_paste(user_message)
            if (
                _prior_pending
                and not _domain_kb_ask
                and not _req_paste
                and not any(
                    k in (user_message or "")
                    for k in ("新任务", "另外问", "换个问题")
                )
            ):
                from orchestrator_integration.turn_context import (
                    TURN_CONTINUE as _TURN_CONTINUE,
                    TURN_NEW as _TURN_NEW,
                )

                _pb_id = (
                    getattr(active_playbook, "playbook_id", None)
                    if active_playbook
                    else ""
                )
                if _pb_id in {
                    "",
                    "kb_qa",
                    "knowledge_qa",
                    "platform_read",
                    "lookup",
                    "ticket_kb_upsert",
                } or (
                    skill_zone.zone_id == "kb_qa" and not skill_zone.allow_execute
                ):
                    _preserve_exec = True
                    if _turn_relation == _TURN_NEW:
                        _turn_relation = _TURN_CONTINUE
                    try:
                        from orchestrator_integration.playbooks import (
                            PLAYBOOK_TESTCASE_EXECUTE,
                            Playbook,
                        )

                        active_playbook = Playbook(
                            PLAYBOOK_TESTCASE_EXECUTE,
                            "用例执行（pending 续跑）",
                            steps=(
                                "禁止重新 get_modules / knowledge_search discovery",
                                "按 execute_ledger pending 队首执行",
                            ),
                            skip=("knowledge_search", "无关 discovery"),
                            preferred_skills=(
                                "ui-automation",
                                "playwright-skill",
                                "loca-stude",
                            ),
                        )
                    except Exception:
                        pass
                    logger.info(
                        "AgentLoopStreamAPI: pending 拒新 discovery playbook=%s → testcase_execute",
                        _pb_id,
                    )
            elif (_domain_kb_ask or _req_paste) and _prior_pending:
                logger.info(
                    "AgentLoopStreamAPI: kb/req 豁免 pending 强绑 domain_kb=%s req_paste=%s preserve_exec=%s",
                    _domain_kb_ask,
                    _req_paste,
                    _preserve_exec,
                )
            task_commission = commission_task(
                message=_routing_message,
                zone=skill_zone,
                playbook=active_playbook,
                decision=_early_decision,
                kb_policy=_early_kb_policy,
            )
            # FR08：尽早生成阶段计划，用于按阶段挂载工具
            from orchestrator_integration.stage_plan import (
                build_stage_plan,
                format_stage_plan_hint,
                infer_auth_scope,
                stage_mount_policy,
            )
            from orchestrator_integration.task_orchestrator import (
                apply_orchestrator_mount,
                build_orchestrator_hint,
                build_task_plan,
                is_task_orchestrator_enabled,
                plan_from_dict,
                sync_plan_to_stage_specs,
            )
            from orchestrator_integration.task_orchestrator.flag import (
                merge_strategy_into_facts,
            )

            _prior_facts = (
                dict(getattr(_prior_task, "facts", None) or {})
                if _prior_task is not None
                else {}
            )
            _orch_enabled = is_task_orchestrator_enabled(
                prior_facts=_prior_facts if _preserve_exec else None
            )
            _orch_mount = None
            _orch_plan = None

            # Pure QA has no executable business plan. Do not let a synthetic
            # single-node plan promote it back into the execution zone.
            _pure_kb_turn = (
                skill_zone.zone_id == "kb_qa"
                and not skill_zone.allow_execute
                and active_playbook is None
                and not _preserve_exec
            )
            if _pure_kb_turn:
                _orch_enabled = False

            if _orch_enabled:
                # 新编排：结构化计划 + 三层选择；禁止旧分区/specialist/阶段二次裁剪
                _auth_scope0 = infer_auth_scope(
                    _routing_message, task_goal=_shared_task_goal
                )
                if _preserve_exec and isinstance(
                    getattr(_prior_task, "auth_scope", None), dict
                ):
                    # 阶段3：继续不静默扩权；新 allow → pending
                    from orchestrator_integration.task_orchestrator.tool_auth_orchestration import (
                        merge_auth_scope_for_continue,
                    )

                    prior_auth = dict(_prior_task.auth_scope or {})
                    _auth_scope0 = merge_auth_scope_for_continue(
                        prior_auth,
                        _auth_scope0,
                        require_l3_for_new_allows=True,
                    )
                    if prior_auth.get("requires_wysiwyg_upload"):
                        _auth_scope0["requires_wysiwyg_upload"] = True
                    for k in ("deliver_identifiers",):
                        merged = list(
                            dict.fromkeys(
                                list(prior_auth.get(k) or [])
                                + list((_auth_scope0.get(k) or []))
                            )
                        )
                        if merged:
                            _auth_scope0[k] = merged
                if _preserve_exec and isinstance(_prior_facts.get("task_plan"), dict):
                    _orch_plan = plan_from_dict(_prior_facts.get("task_plan"))
                    # 与 DB current_stage 对齐，避免 facts 滞后导致挂载停在首节点
                    _db_stage = str(
                        getattr(_prior_task, "current_stage", "") or ""
                    )
                    if _orch_plan is not None and _db_stage:
                        for _n in _orch_plan.nodes:
                            if _n.node_id == _db_stage:
                                _orch_plan.current_node = _db_stage
                                break
                if _orch_plan is None:
                    _orch_plan = build_task_plan(
                        _routing_message,
                        _early_decision,
                        task_id=getattr(task_commission, "task_id", None),
                        prior_facts=_prior_facts if _preserve_exec else None,
                        auth_scope=_auth_scope0,
                        task_goal=_shared_task_goal,
                    )
                _activated_fb = set()
                if _preserve_exec:
                    _activated_fb |= set(
                        _prior_facts.get("activated_fallbacks") or []
                    )
                    _activated_fb |= set(
                        _prior_facts.get("granted_auxiliary") or []
                    )
                    try:
                        _prior_auth = dict(
                            getattr(_prior_task, "auth_scope", None) or {}
                        )
                        _activated_fb |= {
                            str(s).strip()
                            for s in (_prior_auth.get("allowed_skills") or [])
                            if s
                        }
                    except Exception:
                        pass
                    _activated_fb = {s for s in _activated_fb if s}
                _orch_mount = apply_orchestrator_mount(
                    _orch_plan, activated_fallbacks=_activated_fb
                )
                # 计划需要执行时解除 kb_qa 分类禁令；不静默授予整区 Skill。
                # 具体 Skill 仍由一层 allowlist / 扩权获批决定。
                from orchestrator_integration.skill_zones import (
                    promote_zone_for_orchestrated_plan,
                )

                skill_zone = promote_zone_for_orchestrated_plan(
                    skill_zone, _orch_plan
                )
                try:
                    if skill_zone.zone_id != "kb_qa":
                        task_commission.zone_id = skill_zone.zone_id
                except Exception:
                    pass
                _stage_specs = sync_plan_to_stage_specs(_orch_plan)
                _current_stage_id = _orch_plan.current_node or (
                    _stage_specs[0].stage_id if _stage_specs else ""
                )
                _cur_node = _orch_plan.current()
                _stage_mount = {
                    "restrict": True,
                    "skill_names": set(_orch_mount.skill_allowlist),
                    "builtin_tools": set(_orch_mount.builtin_allow),
                    "stage_id": _current_stage_id,
                    "acceptance": (
                        "; ".join(_cur_node.completion_checks or [])
                        if _cur_node
                        else ""
                    ),
                }
                specialist_spec, specialist_hint_text, specialist_allow = (
                    None,
                    "",
                    None,
                )
                mount_execute = (
                    skill_zone.allow_execute or _preserve_exec or not kb_qa_mode
                )
                # 编排一层要求执行通道时，禁止被误判的 kb_qa 区卸掉 execute
                try:
                    from orchestrator_integration.tool_binding_consistency import (
                        orch_requires_execute as _orch_needs_exec,
                    )

                    if _orch_needs_exec(_orch_mount):
                        mount_execute = True
                except Exception:
                    if "execute_skill_script" in set(
                        getattr(_orch_mount, "builtin_allow", None) or set()
                    ):
                        mount_execute = True
                skill_allowlist = set(_orch_mount.skill_allowlist)
                # 全计划 primary_candidates 一并纳入主类（勿只挂当前 fetch 节点）
                _plan_primary: set = set()
                try:
                    for _pn in getattr(_orch_plan, "nodes", None) or []:
                        for _pc in getattr(_pn, "primary_candidates", None) or []:
                            _name = str(_pc or "").strip()
                            if _name and not _name.startswith("mcp:"):
                                _plan_primary.add(_name)
                except Exception:
                    _plan_primary = set()
                _exec_names = {
                    "playwright-skill",
                    "playwright-cli",
                    "browser-use",
                    "ui-automation",
                    "loca-stude",
                    "api-automation",
                    "execute_skill_script",
                    "read_skill_content",
                }
                if _plan_primary & _exec_names:
                    mount_execute = True
                    skill_allowlist |= {
                        s
                        for s in _plan_primary
                        if s
                        not in {
                            "knowledge_search",
                            "request_tool_expansion",
                            "request_executor_heal",
                            "assert_task_postcondition",
                            "report_task_blocked",
                        }
                    }
                if _preserve_exec:
                    skill_allowlist |= set(zone_skills(ZONE_BROWSER))
                elif not skill_zone.allow_execute and kb_qa_mode:
                    # 编排仍需要 skill 白名单时不得清空（否则公布≠可达）
                    if not mount_execute:
                        skill_allowlist = set()
                # 将一层 skill 并入 commission 主类，避免旧 _assert 仍按辅类拒
                try:
                    task_commission.primary_skills = frozenset(
                        set(task_commission.primary_skills or [])
                        | skill_allowlist
                        | {
                            s
                            for s in _plan_primary
                            if s
                            not in {
                                "knowledge_search",
                                "execute_skill_script",
                                "read_skill_content",
                                "request_tool_expansion",
                                "request_executor_heal",
                                "assert_task_postcondition",
                                "report_task_blocked",
                            }
                        }
                    )
                    task_commission.granted_auxiliary = set(
                        task_commission.granted_auxiliary or []
                    ) | set(_activated_fb)
                    if _activated_fb and hasattr(task_commission, "grant_skills"):
                        task_commission.grant_skills(_activated_fb)
                        skill_allowlist = set(skill_allowlist or []) | set(
                            task_commission.effective_allowlist() or []
                        )
                except Exception:
                    pass
                # 执行用例话术：禁止主类为空 / 卸掉 execute（防标题过长未命中旧正则）
                try:
                    if task_goal_is_execute(_shared_task_goal):
                        from orchestrator_integration.skill_zones import (
                            ZONE_EXECUTE as _ZX,
                        )
                        from orchestrator_integration.skill_zones import zone_skills

                        _exec_skills = set(zone_skills(_ZX)) | {
                            "ui-automation",
                            "loca-stude",
                            "playwright-skill",
                            "api-automation",
                        }
                        skill_allowlist = set(skill_allowlist or []) | _exec_skills
                        mount_execute = True
                        task_commission.primary_skills = frozenset(
                            set(task_commission.primary_skills or []) | _exec_skills
                        )
                        if not task_commission.playbook_id:
                            task_commission.playbook_id = "testcase_execute"
                except Exception as _tc_guard_err:
                    logger.debug("testcase execute mount guard skipped: %s", _tc_guard_err)
            else:
                _stage_specs = build_stage_plan(
                    _routing_message,
                    _early_decision,
                    playbook_id=active_playbook.playbook_id if active_playbook else "",
                    task_goal=_shared_task_goal,
                )
                # 补充/继续：沿用持久化阶段，避免 QA 立项覆盖浏览器验收口径
                if _preserve_exec and _prior_task is not None:
                    prior_specs = stage_specs_from_prior(_prior_task)
                    if prior_specs:
                        _stage_specs = prior_specs
                if _pure_kb_turn:
                    _stage_specs = []
                _current_stage_id = (
                    (getattr(_prior_task, "current_stage", "") or "")
                    if _preserve_exec and _prior_task is not None
                    else ""
                ) or (_stage_specs[0].stage_id if _stage_specs else "")
                _stage_mount = stage_mount_policy(_stage_specs, _current_stage_id)
                specialist_spec, specialist_hint_text, specialist_allow = (
                    run_specialist_prep(skill_zone, _routing_message)
                )
                # 知识库与执行解耦：已授权未完成执行任务不得因 kb 开启被卸掉
                mount_execute = (
                    skill_zone.allow_execute or _preserve_exec or not kb_qa_mode
                )
                # 小工具面 = 任务主类（完整授权）；辅类需 Escape Hatch
                skill_allowlist = task_commission.effective_allowlist()
                if skill_allowlist is None and skill_zone.allow_execute:
                    skill_allowlist = skill_zone.effective_allowlist()
                if _preserve_exec:
                    # 服务端有界重挂：恢复浏览器/阶段 Skill，并保留元工具纠正通道
                    restored = set(zone_skills(ZONE_BROWSER))
                    stage_skills = set(_stage_mount.get("skill_names") or [])
                    if stage_skills:
                        restored |= stage_skills
                    if skill_allowlist is None:
                        skill_allowlist = restored
                    else:
                        skill_allowlist = set(skill_allowlist) | restored
                elif not skill_zone.allow_execute and kb_qa_mode:
                    skill_allowlist = set()
                if specialist_allow is not None and skill_allowlist is not None:
                    skill_allowlist = skill_allowlist & specialist_allow
                elif specialist_allow is not None:
                    skill_allowlist = specialist_allow
                # 复合任务：与当前阶段 Skill 能力求交（保留元工具路径）
                if (
                    _stage_mount.get("restrict")
                    and skill_allowlist is not None
                    and not _preserve_exec
                ):
                    stage_skills = set(_stage_mount.get("skill_names") or [])
                    if stage_skills:
                        skill_allowlist = (
                            skill_allowlist & stage_skills or skill_allowlist
                        )
                # 执行用例话术兜底（非编排路径）
                try:
                    if task_goal_is_execute(_shared_task_goal):
                        from orchestrator_integration.skill_zones import (
                            ZONE_EXECUTE as _ZX2,
                        )
                        from orchestrator_integration.skill_zones import zone_skills

                        _exec_skills2 = set(zone_skills(_ZX2)) | {
                            "ui-automation",
                            "loca-stude",
                            "playwright-skill",
                            "api-automation",
                        }
                        skill_allowlist = set(skill_allowlist or []) | _exec_skills2
                        mount_execute = True
                        task_commission.primary_skills = frozenset(
                            set(task_commission.primary_skills or []) | _exec_skills2
                        )
                except Exception:
                    pass

            # 短路 ≠ 禁知识库。仅当剧本/策略显式禁止，或阶段能力未声明 KB 且非浏览器主链时才裁掉。
            stage_needs_kb = False
            try:
                stage_needs_kb = (
                    "knowledge_search" in set(_stage_mount.get("builtin_tools") or [])
                    or str(_current_stage_id or "")
                    in {
                        "kb_research",
                        "research",
                        "browser_interact",
                        "fetch_conditions",
                        "check_executable",
                    }
                    or "knowledge" in set(_stage_mount.get("skill_names") or [])
                    or "knowledge_search"
                    in set(_stage_mount.get("skill_names") or [])
                    or "knowledge_search"
                    in set(_stage_mount.get("builtin_tools") or [])
                )
            except Exception:
                stage_needs_kb = False
            _playbook_bans_kb = bool(
                active_playbook
                and "knowledge_search" in set(getattr(active_playbook, "skip", ()) or ())
            )
            _has_kb_stage = any(
                getattr(s, "stage_id", "") in {"kb_research", "fetch_conditions"}
                for s in (_stage_specs or [])
            )
            # 复合任务进入 browser_interact 后不再强制挂 KB，避免检索与操作交叉空转
            _browser_needs_kb = bool(
                kb_qa_mode
                and task_commission.playbook_id == "browser_act"
                and not _playbook_bans_kb
                and (
                    not _has_kb_stage
                    or str(_current_stage_id or "") in {"", "kb_research", "single"}
                )
            )
            _keep_kb = bool(
                stage_needs_kb or _browser_needs_kb or (
                    _preserve_exec and not _has_kb_stage
                )
            )
            # 保留 KB 工具引用，供后置路由误裁后按阶段重挂
            _kb_tools_snapshot = [
                t for t in tools if getattr(t, "name", "") == "knowledge_search"
            ]
            if (
                tools
                and not _keep_kb
                and (
                    _playbook_bans_kb
                    or (
                        _early_kb_policy is not None
                        and not getattr(
                            _early_kb_policy, "allow_knowledge_search", True
                        )
                    )
                )
            ):
                tools = [
                    t
                    for t in tools
                    if getattr(t, "name", "") != "knowledge_search"
                ]
                logger.info(
                    "AgentLoopStreamAPI: 按剧本/策略移除 knowledge_search "
                    "playbook=%s bans=%s",
                    task_commission.playbook_id,
                    _playbook_bans_kb,
                )
            elif _keep_kb:
                logger.info(
                    "AgentLoopStreamAPI: 保留 knowledge_search "
                    "stage=%s playbook=%s browser_kb=%s",
                    _current_stage_id,
                    task_commission.playbook_id,
                    _browser_needs_kb,
                )

            try:
                from orchestrator_integration.turn_context import (
                    is_case_execute_prior,
                    is_domain_knowledge_qa,
                    looks_like_open_execute_followup,
                )

                if (
                    is_case_execute_prior(_prior_task)
                    and not is_domain_knowledge_qa(user_message or "")
                    and (
                        _preserve_exec
                        or looks_like_open_execute_followup(user_message or "")
                    )
                ):
                    mount_execute = True
            except Exception:
                pass
            builtin_tools = get_builtin_tools(
                user_id=request.user.id,
                project_id=int(project_id),
                test_case_id=test_case_id,
                chat_session_id=session_id,
                user_write_approved=user_write_approved,
                allowed_skill_names=skill_allowlist,
                allow_execute=mount_execute,
                include_meta_tools=mount_execute,
            )
            tools.extend(builtin_tools)
            # FR08：阶段能力是权威；browser_interact 未声明 KB 时必须裁掉，防交叉空转
            if _stage_mount.get("restrict"):
                allowed_builtins = set(_stage_mount.get("builtin_tools") or [])
                if "knowledge_search" not in allowed_builtins:
                    tools = [
                        t
                        for t in tools
                        if getattr(t, "name", "") != "knowledge_search"
                    ]
                    logger.info(
                        "AgentLoopStreamAPI: 阶段 %s 未声明 knowledge_search，已裁掉",
                        _current_stage_id,
                    )
            # run_cases + pending：强制卸 KB，避免检索与队首执行交叉空转
            try:
                from orchestrator_integration.execute_step_ledger import (
                    run_cases_pending_active as _rcp_kb,
                    seed_execute_ledger as _seed_kb,
                )

                _facts_kb = {}
                if _preserve_exec and _prior_task is not None:
                    _facts_kb = dict(getattr(_prior_task, "facts", None) or {})
                elif "runtime_task" in locals() and runtime_task is not None:
                    _facts_kb = dict(getattr(runtime_task, "facts", None) or {})
                _facts_kb = _seed_kb(
                    _facts_kb,
                    playbook_id=str(
                        (_facts_kb or {}).get("playbook_id")
                        or getattr(task_commission, "playbook_id", "")
                        or "testcase_execute"
                    ),
                )
                if _rcp_kb(_facts_kb):
                    tools = [
                        t
                        for t in tools
                        if getattr(t, "name", "") != "knowledge_search"
                    ]
                    _keep_kb = False
                    logger.info(
                        "AgentLoopStreamAPI: run_cases+pending 强制移除 knowledge_search"
                    )
            except Exception as _kb_strip_err:
                logger.debug(
                    "run_cases KB strip skipped: %s", _kb_strip_err
                )
            logger.info(
                "AgentLoopStreamAPI: Added %s builtin tools zone=%s allow_execute=%s "
                "allowlist=%s task=%s short_circuit=%s specialist=%s%s",
                len(builtin_tools),
                skill_zone.zone_id,
                skill_zone.allow_execute,
                sorted(skill_allowlist) if skill_allowlist is not None else None,
                task_commission.task_id,
                task_commission.short_circuit,
                specialist_spec.domain if specialist_spec and specialist_spec.active else None,
                " (与知识库并存)" if kb_qa_mode else "",
            )

            # 6.1 意图路由：按用户话术裁剪工具，减少误调
            # 浏览器主链/阶段需要 KB 时，short_circuit 不得关掉 kb_active
            _intent_kb_active = bool(
                kb_qa_mode
                and (
                    _keep_kb
                    or not task_commission.short_circuit
                )
            )
            _keep_execute_open = bool(_preserve_exec)
            try:
                from orchestrator_integration.turn_context import (
                    is_case_execute_prior,
                    is_domain_knowledge_qa,
                    looks_like_open_execute_followup,
                )

                if (
                    is_case_execute_prior(_prior_task)
                    and not is_domain_knowledge_qa(user_message or "")
                    and (
                        _preserve_exec
                        or looks_like_open_execute_followup(user_message or "")
                    )
                ):
                    _keep_execute_open = True
                    mount_execute = True
            except Exception:
                pass
            try:
                from orchestrator_integration.mcp_load_policy import (
                    demand_needs_mcp_tools,
                    load_mcp_tools_for_demand,
                    remember_mcp_loaded,
                )

                _need_mcp = demand_needs_mcp_tools(
                    message=user_message or "",
                    zone_id=getattr(skill_zone, "zone_id", "") or "",
                    allow_execute=bool(mount_execute),
                    preserve_exec=bool(_preserve_exec or _keep_execute_open),
                    plan=_orch_plan,
                    prior_task=_prior_task,
                )
                if _need_mcp:
                    mcp_tools = await load_mcp_tools_for_demand(
                        needed=True,
                        user_id=request.user.id,
                        project_id=project_id,
                        session_id=session_id,
                    )
                    if mcp_tools:
                        tools.extend(mcp_tools)
                        logger.info(
                            "AgentLoopStreamAPI: Loaded %s MCP tools after demand",
                            len(mcp_tools),
                        )
                        yield create_sse_data(
                            {
                                "type": "info",
                                "message": f"已加载 {len(mcp_tools)} 个工具",
                            }
                        )
                        if "runtime_task" in locals() and runtime_task is not None:
                            await sync_to_async(remember_mcp_loaded)(
                                runtime_task, mcp_tools
                            )
                else:
                    logger.info(
                        "AgentLoopStreamAPI: skip MCP load zone=%s allow_execute=%s",
                        getattr(skill_zone, "zone_id", ""),
                        mount_execute,
                    )
            except Exception as e:
                logger.error(
                    f"AgentLoopStreamAPI: MCP tools loading failed: {e}", exc_info=True
                )
                yield create_sse_data(
                    {"type": "warning", "message": f"MCP 工具加载失败: {str(e)}"}
                )
            intent_decision, tools, intent_hint, kb_policy = apply_intent_routing(
                _routing_message,
                tools,
                kb_active=_intent_kb_active,
                prefetch_query=_prefetch_for_policy,
                skill_zone=skill_zone,
                keep_execute_for_open_task=_keep_execute_open,
                task_goal=_shared_task_goal,
            )
            # 跨轮执行保留：强制确保 execute + 元工具纠正通道存在
            if (_preserve_exec or _keep_execute_open) and mount_execute:
                have = {getattr(t, "name", "") for t in tools}
                for mt in builtin_tools:
                    name = getattr(mt, "name", "")
                    if name in {
                        "execute_skill_script",
                        "request_tool_expansion",
                        "request_executor_heal",
                        "assert_task_postcondition",
                        "report_task_blocked",
                        "read_skill_content",
                    } and name not in have:
                        tools.append(mt)
                        have.add(name)
            # 编排 skip_legacy_intersect：业务步骤前恢复被意图裁剪卸掉的必需工具
            _bind_report = None
            try:
                from orchestrator_integration.tool_binding_consistency import (
                    ensure_orchestrator_tools_bound,
                )

                _bind_report = ensure_orchestrator_tools_bound(
                    tools,
                    orch_mount=None if _pure_kb_turn else _orch_mount,
                    builtin_tool_pool=builtin_tools,
                    require_execute=bool(mount_execute and not _pure_kb_turn),
                )
                tools = list(_bind_report.get("tools") or tools)
                if _bind_report.get("remounted"):
                    logger.info(
                        "AgentLoopStreamAPI: remounted orch-required tools before "
                        "business steps: %s",
                        _bind_report.get("remounted"),
                    )
            except Exception as _bind_err:
                logger.warning(
                    "AgentLoopStreamAPI: tool bind reconcile failed: %s",
                    _bind_err,
                )
            # 阶段允许时才重挂 KB；browser_interact 未声明则不得重挂
            _stage_allows_kb = bool(
                not _stage_mount.get("restrict")
                or "knowledge_search"
                in set(_stage_mount.get("builtin_tools") or [])
            )
            if _keep_kb and kb_qa_mode and _stage_allows_kb:
                have = {getattr(t, "name", "") for t in tools}
                if "knowledge_search" not in have:
                    for kt in _kb_tools_snapshot:
                        tools.append(kt)
                        have.add(getattr(kt, "name", "knowledge_search"))
                    logger.info(
                        "AgentLoopStreamAPI: 强制重挂 knowledge_search（防后置误裁） "
                        "stage=%s playbook=%s",
                        _current_stage_id,
                        task_commission.playbook_id,
                    )
                if kb_policy is not None and not kb_policy.allow_knowledge_search:
                    from dataclasses import replace as _dc_replace

                    kb_policy = _dc_replace(
                        kb_policy,
                        allow_knowledge_search=True,
                        skip_prefetch=False,
                        reason=f"{kb_policy.reason}+task_kb_required",
                    )
            # 短路时强制保留元工具
            if not any(getattr(t, "name", "") == "knowledge_search" for t in tools):
                if not knowledge_base_id:
                    try:
                        from knowledge.langgraph_integration import (
                            unavailable_knowledge_search_tool,
                        )

                        tools.append(unavailable_knowledge_search_tool())
                        logger.info(
                            "AgentLoopStreamAPI: 知识库未配置且未挂载检索，"
                            "已挂载不可用说明，主路径继续"
                        )
                    except Exception as _kb_stub_err:
                        logger.debug("kb unavailable stub skipped: %s", _kb_stub_err)
            if task_commission.short_circuit:
                meta_names = {
                    "request_tool_expansion",
                    "request_executor_heal",
                    "assert_task_postcondition",
                    "report_task_blocked",
                }
                kept_meta = [
                    t for t in builtin_tools if getattr(t, "name", "") in meta_names
                ]
                have = {getattr(t, "name", "") for t in tools}
                for mt in kept_meta:
                    if getattr(mt, "name", "") not in have:
                        tools.append(mt)
            if _orch_mount is not None:
                orch_hint = build_orchestrator_hint(_orch_mount)
                intent_hint = (
                    f"{intent_hint}\n\n{orch_hint}" if intent_hint else orch_hint
                )
            else:
                pb_hint = playbook_hint(active_playbook)
                if pb_hint:
                    intent_hint = (
                        f"{intent_hint}\n\n{pb_hint}" if intent_hint else pb_hint
                    )
                ch = commission_hint(task_commission)
                intent_hint = f"{intent_hint}\n\n{ch}" if intent_hint else ch
                stage_hint = format_stage_plan_hint(_stage_specs, _current_stage_id)
                if stage_hint:
                    intent_hint = (
                        f"{intent_hint}\n\n{stage_hint}" if intent_hint else stage_hint
                    )
            # 阶段2：续跑注入幂等计划（跳过已完成、未知先核对）+ P0 执行账本
            if _preserve_exec and _prior_task is not None:
                try:
                    from orchestrator_integration.resume_execution import (
                        build_resume_plan,
                        format_execution_diagnosis_hint,
                    )
                    from orchestrator_integration.turn_context import (
                        looks_like_execution_diagnosis_ask as _diag_ask,
                    )
                    from orchestrator_integration.execute_step_ledger import (
                        format_execute_ledger_hint,
                        seed_execute_ledger,
                        sync_execute_ledger_from_discovery,
                    )

                    def _resume_hint_from_task():
                        from orchestrator_integration.models import AgentTask

                        row = AgentTask.objects.filter(
                            pk=getattr(_prior_task, "task_pk", None)
                            or getattr(_prior_task, "pk", None)
                        ).first()
                        target = row or _prior_task
                        parts = []
                        facts0 = dict(getattr(target, "facts", None) or {})
                        facts0 = seed_execute_ledger(
                            facts0,
                            playbook_id=str(facts0.get("playbook_id") or "testcase_execute"),
                        )
                        facts0 = sync_execute_ledger_from_discovery(facts0)
                        _led_hint = format_execute_ledger_hint(facts0)
                        if _diag_ask(user_message or ""):
                            dhint = format_execution_diagnosis_hint(target)
                            if dhint:
                                parts.append(dhint)
                            if _led_hint:
                                parts.append(_led_hint)
                        else:
                            if _led_hint:
                                parts.append(_led_hint)
                            plan = build_resume_plan(target)
                            rh = (plan or {}).get("hint") or ""
                            if rh:
                                parts.append(rh)
                        if _diag_ask(user_message or ""):
                            captcha = dict(facts0.get("captcha_wait") or {})
                            if captcha.get("page_url") or captcha.get("screenshot"):
                                parts.append(
                                    "【停驻点】验证码/登录等待仍有效："
                                    f"page={captcha.get('page_url') or ''} "
                                    f"screenshot={captcha.get('screenshot') or ''}。"
                                    "先解释阻塞，不要擅自恢复执行。"
                                )
                        return "\n\n".join(p for p in parts if p)

                    _rhint = await sync_to_async(
                        _resume_hint_from_task, thread_sensitive=False
                    )()
                    if _rhint:
                        intent_hint = (
                            f"{intent_hint}\n\n{_rhint}" if intent_hint else _rhint
                        )
                except Exception as _rplan_err:
                    logger.debug("resume plan hint skipped: %s", _rplan_err)
            elif (
                str(getattr(active_playbook, "playbook_id", "") or "")
                == "testcase_execute"
                or str(getattr(task_commission, "playbook_id", "") or "")
                == "testcase_execute"
            ):
                try:
                    from orchestrator_integration.execute_step_ledger import (
                        format_execute_ledger_hint,
                        seed_execute_ledger,
                    )

                    _seed_facts = seed_execute_ledger(
                        dict(_prior_facts or {}),
                        playbook_id="testcase_execute",
                    )
                    _led = format_execute_ledger_hint(_seed_facts)
                    if _led:
                        intent_hint = (
                            f"{intent_hint}\n\n{_led}" if intent_hint else _led
                        )
                except Exception as _led_err:
                    logger.debug("execute ledger hint skipped: %s", _led_err)
            elif not _preserve_exec:
                try:
                    from orchestrator_integration.target_module_resolution import (
                        format_target_module_hint,
                        resolve_target_module,
                    )

                    def _resolve_target_sync():
                        _chat = (
                            ChatSession.objects.filter(
                                session_id=session_id or "", user_id=int(request.user.id)
                            )
                            .order_by("-updated_at")
                            .first()
                        )
                        return resolve_target_module(
                            user_message or "",
                            session=_chat,
                            project_id=int(project_id) if project_id else None,
                        )

                    _tmod = await sync_to_async(
                        _resolve_target_sync, thread_sensitive=False
                    )()
                    _thint = format_target_module_hint(_tmod)
                    if _thint:
                        logger.info(
                            "AgentLoopStreamAPI: target module pinned module_id=%s source=%s",
                            (_tmod or {}).get("module_id"),
                            (_tmod or {}).get("source"),
                        )
                        intent_hint = (
                            f"{intent_hint}\n\n{_thint}" if intent_hint else _thint
                        )
                except Exception as _tmod_err:
                    logger.debug("target module hint skipped: %s", _tmod_err)
            # 阶段3：工具与授权步骤清单
            try:
                from orchestrator_integration.task_orchestrator.tool_auth_orchestration import (
                    build_step_tool_manifest,
                )

                _tp = None
                if _preserve_exec and isinstance(_prior_facts.get("task_plan"), dict):
                    _tp = _prior_facts.get("task_plan")
                elif "_orch_plan" in locals() and _orch_plan is not None:
                    try:
                        _tp = _orch_plan.to_dict() if hasattr(_orch_plan, "to_dict") else None
                    except Exception:
                        _tp = None
                _manifest = build_step_tool_manifest(
                    stage_plan=[s.to_dict() for s in (_stage_specs or [])]
                    if "_stage_specs" in locals() and _stage_specs
                    else None,
                    task_plan=_tp,
                    auth_scope=_auth_scope0
                    if "_auth_scope0" in locals()
                    else (auth_scope if "auth_scope" in locals() else {}),
                )
                _ahint = (_manifest or {}).get("hint") or ""
                if _ahint:
                    intent_hint = (
                        f"{intent_hint}\n\n{_ahint}" if intent_hint else _ahint
                    )
            except Exception as _auth_hint_err:
                logger.debug("tool auth hint skipped: %s", _auth_hint_err)
            # FR04.5：探测经 finalize 模块统一构造
            try:
                from orchestrator_integration.agent_loop_finalize import (
                    probe_hint_for_message,
                )

                _probe_hint = probe_hint_for_message(user_message)
                if _probe_hint:
                    intent_hint = (
                        f"{intent_hint}\n\n{_probe_hint}"
                        if intent_hint
                        else _probe_hint
                    )
            except Exception as probe_err:
                logger.debug("resource probe skipped: %s", probe_err)
            if specialist_hint_text:
                intent_hint = (
                    f"{intent_hint}\n\n{specialist_hint_text}"
                    if intent_hint
                    else specialist_hint_text
                )
            if _pure_kb_turn:
                mount_execute = False
                tools = [t for t in tools if getattr(t, "name", "") != "execute_skill_script"]
            mounted_names = [getattr(t, "name", str(t)) for t in tools]
            # 公布文案与实际绑定对齐；去掉「未挂载 execute / 请用户重说」等虚报
            try:
                from orchestrator_integration.tool_binding_consistency import (
                    build_bound_tools_advertise_hint,
                    patch_advertise_hint_for_bound_tools,
                )

                intent_hint = patch_advertise_hint_for_bound_tools(
                    intent_hint or "", mounted_names
                )
                _bound_adv = build_bound_tools_advertise_hint(
                    mounted_names, skill_allowlist=skill_allowlist
                )
                intent_hint = (
                    f"{intent_hint}\n\n{_bound_adv}" if intent_hint else _bound_adv
                )
            except Exception as _adv_err:
                logger.debug("bound-tools advertise skipped: %s", _adv_err)
            # 跨轮恢复：任务已持久化的获批 Skill 必须进入 telemetry / commission
            _restored_grants = set()
            if _preserve_exec and _prior_task is not None:
                try:
                    from orchestrator_integration.task_orchestrator.tool_auth_orchestration import (
                        restore_granted_skills_from_task,
                    )

                    _restored_grants = set(
                        restore_granted_skills_from_task(
                            _prior_task, commission=task_commission
                        )
                        or []
                    )
                    if _restored_grants:
                        skill_allowlist = set(skill_allowlist or []) | _restored_grants
                except Exception as _restore_err:
                    logger.debug(
                        "restore granted skills skipped: %s", _restore_err
                    )
            # 执行通道已挂载时，telemetry zone 不得停在 kb_qa（否则越权门硬拦 execute）
            _telem_zone = skill_zone.zone_id
            try:
                from orchestrator_integration.skill_governance import (
                    elevate_zone_for_authorized_execute as _elevate_z,
                )
                from orchestrator_integration.skill_zones import ZONE_KB_QA as _ZKB

                if mount_execute and _telem_zone == _ZKB:
                    _telem_zone = _elevate_z(
                        _telem_zone,
                        authorized_skills=set(skill_allowlist or [])
                        | _restored_grants,
                        mount_execute=True,
                    )
            except Exception:
                pass
            set_telemetry_context(
                TelemetryContext(
                    zone=_telem_zone,
                    playbook=(
                        "task_orchestrator"
                        if _orch_mount is not None
                        else (active_playbook.playbook_id if active_playbook else "")
                    ),
                    tools_mounted=mounted_names,
                    session_id=session_id or "",
                    user_id=request.user.id,
                    specialist_domain=(
                        specialist_spec.domain
                        if specialist_spec and specialist_spec.active
                        else ""
                    ),
                    commission=task_commission,
                    granted_skills=set(skill_allowlist or []) | _restored_grants,
                    short_circuit=task_commission.short_circuit,
                    draft_writes=task_commission.draft_writes,
                    current_stage=_current_stage_id,
                    orchestrator_mount=_orch_mount,
                )
            )
            try:
                from orchestrator_integration.tool_telemetry import record_route_decision

                record_route_decision(
                    zone=skill_zone.zone_id,
                    playbook=active_playbook.playbook_id if active_playbook else "",
                    intents=sorted(intent_decision.intents),
                    kb_policy=kb_policy.reason,
                    tools_mounted=mounted_names,
                    session_id=session_id or "",
                    user_id=request.user.id,
                )
            except Exception:
                pass
            logger.info(
                "AgentLoopStreamAPI: 意图路由 primary=%s intents=%s zone=%s "
                "playbook=%s task=%s short_circuit=%s channel=%s kb_policy=%s tools=%s allowlist=%s",
                intent_decision.primary,
                sorted(intent_decision.intents),
                skill_zone.zone_id,
                active_playbook.playbook_id if active_playbook else None,
                task_commission.task_id,
                task_commission.short_circuit,
                task_commission.channel,
                kb_policy.reason,
                mounted_names,
                sorted(skill_allowlist) if skill_allowlist is not None else None,
            )
            _kb_cache_hit = False
            _should_record_qa_cache = False

            # 7. 获取或创建 ChatSession（使用 get_or_create 避免竞态条件）
            prompt_obj = None
            if prompt_id:
                try:
                    prompt_obj = await sync_to_async(UserPrompt.objects.get)(
                        id=prompt_id, user=request.user, is_active=True
                    )
                except UserPrompt.DoesNotExist:
                    pass

            chat_session, created = await sync_to_async(
                ChatSession.objects.get_or_create, thread_sensitive=False
            )(
                session_id=session_id,
                defaults={
                    "user": request.user,
                    "project": project,
                    "prompt": prompt_obj,
                    "title": f"新对话 - {user_message[:30]}",
                    "resolved_module_key": "llm_chat",
                    "resolved_source": "legacy",
                    "resolved_runtime_mode": "auto",
                },
            )
            if created:
                logger.info(
                    f"AgentLoopStreamAPI: Created new ChatSession: {session_id}"
                )

            # 7.1 FR04/FR08：经 AgentRuntime + RuntimeSession 创建/继续任务
            runtime_task = None
            agent_runtime = None
            runtime_session = None
            try:
                from orchestrator_integration.agent_loop_finalize import RuntimeSession
                from orchestrator_integration.agent_runtime import AgentRuntime
                from orchestrator_integration.stage_plan import infer_auth_scope
                from orchestrator_integration.telemetry_context import (
                    get_telemetry_context,
                    set_telemetry_context,
                )

                stages = [s.to_dict() for s in _stage_specs]
                # 补充轮：授权以持久化为主，本轮仅合并显式新增（create_or_resume 内处理）
                auth_scope = (
                    dict(getattr(_prior_task, "auth_scope", None) or {})
                    if _preserve_exec and _prior_task is not None
                    else infer_auth_scope(
                        user_message, task_goal=_shared_task_goal
                    )
                )
                if _preserve_exec and _prior_task is not None:
                    # 阶段3：补充话术不得静默扩大 allow
                    from orchestrator_integration.task_orchestrator.tool_auth_orchestration import (
                        merge_auth_scope_for_continue,
                    )

                    patch_auth = infer_auth_scope(
                        _routing_message, task_goal=_shared_task_goal
                    )
                    auth_scope = merge_auth_scope_for_continue(
                        auth_scope,
                        patch_auth,
                        require_l3_for_new_allows=True,
                    )
                if _orch_mount is not None:
                    auth_scope.update(_orch_mount.to_auth_scope_patch())
                    # 预计业务节点写入 budget 友好字段（与工具调用次数分离）
                    auth_scope["estimated_nodes"] = _orch_plan.estimated_nodes
                    # 三层步数预设写入 Runtime 配置（抬高执行用例等长路径预算）
                    orch_cfg = _orch_mount.config_overrides()
                    if orch_cfg:
                        merged_ov = dict(config_overrides or {})
                        for k, v in orch_cfg.items():
                            prev = merged_ov.get(k)
                            try:
                                if prev is None:
                                    merged_ov[k] = v
                                else:
                                    merged_ov[k] = max(int(prev), int(v))
                            except (TypeError, ValueError):
                                merged_ov[k] = v
                        config_overrides = merged_ov
                    try:
                        lb = _orch_plan.layer_budget()
                        if lb is not None:
                            task_commission.max_tool_steps = max(
                                int(task_commission.max_tool_steps or 0),
                                int(lb.total_tool_actions()),
                            )
                    except Exception:
                        pass
                agent_runtime = AgentRuntime(
                    lease_owner=str(executor_lease_owner or "")
                )
                logger.info(
                    "AgentLoopStreamAPI: runtime.start begin session=%s turn=%s",
                    session_id,
                    _turn_relation if "_turn_relation" in locals() else "",
                )
                runtime_task = await sync_to_async(
                    agent_runtime.start, thread_sensitive=False
                )(
                    session=chat_session,
                    user=request.user,
                    project_id=int(project_id) if project_id else None,
                    goal=user_message,
                    commission=task_commission,
                    auth_scope=auth_scope,
                    stage_plan=stages,
                    turn_relation=_turn_relation
                    if "_turn_relation" in locals()
                    else "",
                    config_overrides=config_overrides,
                    resume_task_id=resume_task_id,
                )
                if runtime_task is not None and "_shared_task_goal" in locals():
                    try:
                        from orchestrator_integration.task_goal import (
                            persist_task_goal_into_facts,
                            stored_task_goal,
                        )

                        from orchestrator_integration.runtime.execution_ownership import (
                            holds_execution,
                        )

                        if holds_execution(
                            runtime_task, agent_runtime.lease_owner
                        ):
                            _fx_goal = dict(runtime_task.facts or {})
                            if stored_task_goal(_fx_goal) is None or _new_user_requirement:
                                _fx_goal = persist_task_goal_into_facts(
                                    _fx_goal,
                                    _shared_task_goal,
                                    operator=str(getattr(request.user, "id", "") or ""),
                                )
                                if _fx_goal != dict(runtime_task.facts or {}):
                                    runtime_task.facts = _fx_goal
                                    runtime_task.plan_version = int(
                                        _fx_goal.get("plan_version")
                                        or runtime_task.plan_version
                                        or 1
                                    )
                                    await sync_to_async(runtime_task.save)(
                                        update_fields=[
                                            "facts",
                                            "plan_version",
                                            "updated_at",
                                        ]
                                    )
                    except Exception:
                        pass
                if runtime_task is not None and (
                    _preserve_exec if "_preserve_exec" in locals() else False
                ):
                    try:
                        from orchestrator_integration.case_run_facts import (
                            remember_user_addresses,
                        )

                        _fx_addr = remember_user_addresses(
                            dict(runtime_task.facts or {}),
                            user_message or "",
                        )
                        if _fx_addr != dict(runtime_task.facts or {}):
                            runtime_task.facts = _fx_addr
                            await sync_to_async(runtime_task.save)(
                                update_fields=["facts", "updated_at"]
                            )
                    except Exception:
                        pass
                logger.info(
                    "AgentLoopStreamAPI: runtime.start done "
                    "public_task_id=%s task_pk=%s session_id=%s "
                    "resume_task_id=%s status=%s stage=%s ambiguous=%s",
                    getattr(runtime_task, "public_task_id", None),
                    getattr(runtime_task, "pk", None),
                    session_id,
                    resume_task_id or "",
                    getattr(runtime_task, "status", None),
                    getattr(runtime_task, "current_stage", None),
                    bool(
                        (getattr(runtime_task, "task_scope", None) or {}).get(
                            "ambiguous_resume"
                        )
                    ),
                )
                # 他人持租：立刻返回，禁止改写仍在跑的 resume 任务，也禁止 STREAM_END 误收口
                if (
                    runtime_task is not None
                    and agent_runtime is not None
                    and not (
                        getattr(runtime_task, "task_scope", None) or {}
                    ).get("ambiguous_resume")
                ):
                    try:
                        await sync_to_async(
                            runtime_task.refresh_from_db, thread_sensitive=False
                        )()
                    except Exception:
                        pass
                    if str(getattr(runtime_task, "status", "") or "") == "cancelling":
                        try:
                            from orchestrator_integration.agent_runtime import (
                                reopen_cancelling_task_for_resume as _reopen_early,
                            )
                            from orchestrator_integration.runtime.lease_service import (
                                acquire_lease as _acq_early,
                            )

                            def _reopen_and_claim_early():
                                _reopen_early(runtime_task)
                                runtime_task.refresh_from_db()
                                return _acq_early(
                                    runtime_task, agent_runtime.lease_owner
                                )

                            if await sync_to_async(
                                _reopen_and_claim_early, thread_sensitive=False
                            )():
                                await sync_to_async(
                                    runtime_task.refresh_from_db,
                                    thread_sensitive=False,
                                )()
                        except Exception as _reopen_early_err:
                            logger.warning(
                                "AgentLoopStreamAPI: early reopen cancelling "
                                "failed: %s",
                                _reopen_early_err,
                                exc_info=True,
                            )
                    from orchestrator_integration.runtime.lease_service import (
                        foreign_lease_held as _foreign_lease_held,
                    )

                    if _foreign_lease_held(
                        runtime_task, agent_runtime.lease_owner
                    ) or (
                        getattr(runtime_task, "lease_owner", "")
                        != agent_runtime.lease_owner
                    ):
                        lease_msg = (
                            "任务正由其他执行者处理，已返回现有状态。"
                            "请稍后重试，或新开会话再执行用例。"
                        )
                        _st_lease = str(
                            getattr(runtime_task, "status", "") or ""
                        )
                        logger.warning(
                            "AgentLoopStreamAPI: lease_held task=%s owner=%s "
                            "self=%s status=%s",
                            getattr(runtime_task, "public_task_id", None),
                            getattr(runtime_task, "lease_owner", ""),
                            agent_runtime.lease_owner,
                            _st_lease,
                        )
                        _lease_held_exit = True
                        async for _sub_evt in self._subscribe_running_task(
                            runtime_task, reason="lease_held"
                        ):
                            yield _sub_evt
                        return
                # 启动时固化各阶段所需 Skill，供拒权/阶段推进诊断
                if runtime_task is not None:
                    try:
                        from orchestrator_integration.execution_loop_control import (
                            frozen_required_skills,
                            grant_frozen_required_skills,
                            persist_stage_skill_requirements,
                        )

                        await sync_to_async(
                            persist_stage_skill_requirements, thread_sensitive=False
                        )(runtime_task)
                        _frozen = await sync_to_async(
                            frozen_required_skills, thread_sensitive=False
                        )(runtime_task)
                        _granted_primary = await sync_to_async(
                            grant_frozen_required_skills, thread_sensitive=False
                        )(runtime_task, commission=task_commission)
                        if _granted_primary:
                            # 主类不得再显示「(无)」；同步挂载白名单
                            skill_allowlist = set(skill_allowlist or []) | set(
                                _granted_primary
                            )
                            mount_execute = True
                            try:
                                from orchestrator_integration.task_orchestrator.node_runtime import (
                                    apply_remount_to_context,
                                )

                                await sync_to_async(
                                    apply_remount_to_context, thread_sensitive=False
                                )(set(_granted_primary))
                            except Exception as _rem_err:
                                logger.debug(
                                    "grant remount skipped: %s", _rem_err
                                )
                        logger.info(
                            "AgentLoopStreamAPI: frozen_required_skills "
                            "public_task_id=%s task_pk=%s skills=%s granted=%s "
                            "primary=%s",
                            getattr(runtime_task, "public_task_id", None),
                            getattr(runtime_task, "pk", None),
                            _frozen,
                            _granted_primary,
                            sorted(task_commission.primary_skills or []),
                        )
                        _frozen_required_skills_hint = list(
                            _granted_primary or _frozen or []
                        )
                    except Exception as _req_err:
                        logger.debug(
                            "persist_stage_skill_requirements skipped: %s", _req_err
                        )
                # 阶段3：环境就绪检查 — 缺 Skill/执行器则立即 blocked
                if runtime_task is not None and not (
                    getattr(runtime_task, "task_scope", None) or {}
                ).get("ambiguous_resume"):
                    try:
                        from orchestrator_integration.task_orchestrator.env_readiness import (
                            block_task_for_missing_env,
                            probe_required_capabilities,
                            required_primary_skills_for_probe,
                            resolve_available_skill_names,
                        )
                        from orchestrator_integration.task_orchestrator.tool_auth_orchestration import (
                            build_step_tool_manifest,
                        )

                        _task_plan = (
                            (getattr(runtime_task, "facts", None) or {}).get(
                                "task_plan"
                            )
                        )
                        _m3 = build_step_tool_manifest(
                            stage_plan=stages,
                            task_plan=_task_plan
                            if isinstance(_task_plan, dict)
                            else None,
                            auth_scope=auth_scope,
                        )
                        _builtins = {
                            "knowledge_search",
                            "read_skill_content",
                            "execute_skill_script",
                            "request_tool_expansion",
                            "request_executor_heal",
                            "assert_task_postcondition",
                            "report_task_blocked",
                        }
                        # 只硬依赖当前未完成步骤的 primary；fallback 不拦启动
                        _facts0 = dict(getattr(runtime_task, "facts", None) or {})
                        _need_split = required_primary_skills_for_probe(
                            _m3,
                            current_stage=str(
                                getattr(runtime_task, "current_stage", "") or ""
                            ),
                            completed_stage_ids=_facts0.get("completed_stage_ids")
                            or [],
                            task_plan=_task_plan
                            if isinstance(_task_plan, dict)
                            else None,
                        )
                        _need_skills = [
                            n
                            for n in (_need_split.get("primary") or [])
                            if n not in _builtins
                        ]
                        _optional_skills = [
                            n
                            for n in (_need_split.get("optional") or [])
                            if n not in _builtins
                        ]
                        _browser_needed = any(
                            n
                            in {
                                "playwright-skill",
                                "playwright-cli",
                                "browser-use",
                                "ui-automation",
                            }
                            for n in _need_skills
                        )
                        # 业务步骤前：若编排需要执行通道但未绑定，先自动恢复挂载
                        try:
                            from orchestrator_integration.tool_binding_consistency import (
                                ensure_orchestrator_tools_bound as _ensure_bind2,
                                executor_gap_block_payload,
                            )

                            if bool(mount_execute) and not any(
                                getattr(t, "name", "") == "execute_skill_script"
                                for t in (tools or [])
                            ):
                                _pre = _ensure_bind2(
                                    tools,
                                    orch_mount=_orch_mount
                                    if "_orch_mount" in locals()
                                    else None,
                                    builtin_tool_pool=builtin_tools
                                    if "builtin_tools" in locals()
                                    else [],
                                    require_execute=True,
                                )
                                tools = list(_pre.get("tools") or tools)
                                if _pre.get("remounted"):
                                    logger.info(
                                        "AgentLoopStreamAPI: pre-probe remounted %s",
                                        _pre.get("remounted"),
                                    )
                                if not _pre.get("ok"):
                                    _gap = executor_gap_block_payload(
                                        missing=_pre.get("missing") or [
                                            "execute_skill_script"
                                        ],
                                        remounted=_pre.get("remounted") or [],
                                    )
                                    _probe = {
                                        "ok": False,
                                        "missing": [
                                            {
                                                "capability": m,
                                                "kind": "builtin",
                                                "reason": "executor_bind_mismatch",
                                            }
                                            for m in (_gap.get("missing") or [])
                                        ],
                                        "optional_missing": [],
                                        "recovery": [_gap.get("recovery") or ""],
                                        "blocker_code": "executor_bind_mismatch",
                                        "message": _gap.get("message"),
                                    }
                                    _blk = await sync_to_async(
                                        block_task_for_missing_env
                                    )(runtime_task, _probe)
                                    _msg_text = "；".join(
                                        _gap.get("reasons") or [_gap.get("message")]
                                    )
                                    if _gap.get("recovery"):
                                        _msg_text = (
                                            f"{_msg_text}\n恢复：{_gap['recovery']}"
                                        )
                                    yield create_sse_data(
                                        {
                                            "type": "task_blocked",
                                            "task_id": getattr(
                                                runtime_task, "public_task_id", ""
                                            )
                                            or str(getattr(runtime_task, "id", "")),
                                            "status": "blocked",
                                            "acceptance": _blk.get("acceptance"),
                                            "message_kind": "final",
                                        }
                                    )
                                    yield create_sse_data(
                                        {
                                            "type": "stream",
                                            "data": _msg_text,
                                            "message_kind": "final",
                                        }
                                    )
                                    yield create_sse_data(
                                        {
                                            "type": "complete",
                                            "status": "blocked",
                                            "task_status": "blocked",
                                            "message_kind": "final",
                                            "closure": _blk,
                                        }
                                    )
                                    yield "data: [DONE]\n\n"
                                    return
                        except Exception as _pre_bind_err:
                            logger.warning(
                                "AgentLoopStreamAPI: pre-probe remount failed: %s",
                                _pre_bind_err,
                            )
                        _probe_project_id = None
                        try:
                            _probe_project_id = int(project_id) if project_id else None
                        except (TypeError, ValueError):
                            _probe_project_id = getattr(runtime_task, "project_id", None)
                        def _run_env_capability_probe():
                            _avail_local = resolve_available_skill_names(
                                auth_scope=auth_scope,
                                mounted_tool_names=[
                                    getattr(t, "name", "") for t in (tools or [])
                                ],
                                project_id=_probe_project_id,
                                task=runtime_task,
                            )
                            return probe_required_capabilities(
                                required_skills=_need_skills,
                                optional_skills=_optional_skills,
                                mount_execute=bool(mount_execute),
                                executor_mounted=bool(
                                    any(
                                        getattr(t, "name", "")
                                        == "execute_skill_script"
                                        for t in (tools or [])
                                    )
                                ),
                                skill_names_available=sorted(_avail_local),
                                browser_required=_browser_needed,
                                browser_alive=None,  # 未探测时不因浏览器误杀
                                project_id=_probe_project_id,
                                task=runtime_task,
                                auth_scope=auth_scope,
                            )

                        # 探测要读 Skills 表；异步流里直接 ORM 会失败并把平台 Skill 判成缺失。
                        _probe = await sync_to_async(
                            _run_env_capability_probe, thread_sensitive=False
                        )()
                        if not _probe.get("ok"):
                            _blk = await sync_to_async(block_task_for_missing_env)(
                                runtime_task, _probe
                            )
                            _msg = (
                                (_blk.get("acceptance") or {}).get("reasons")
                                or [_probe.get("message")]
                            )
                            _msg_text = "；".join(str(x) for x in _msg if x)
                            _rec = (_blk.get("acceptance") or {}).get("recovery") or ""
                            if _rec:
                                _msg_text = f"{_msg_text}\n恢复：{_rec}"
                            yield create_sse_data(
                                {
                                    "type": "task_blocked",
                                    "task_id": getattr(
                                        runtime_task, "public_task_id", ""
                                    )
                                    or str(getattr(runtime_task, "id", "")),
                                    "status": "blocked",
                                    "acceptance": _blk.get("acceptance"),
                                    "message_kind": "final",
                                }
                            )
                            yield create_sse_data(
                                {
                                    "type": "stream",
                                    "data": _msg_text,
                                    "message_kind": "final",
                                }
                            )
                            yield create_sse_data(
                                {
                                    "type": "complete",
                                    "status": "blocked",
                                    "task_status": "blocked",
                                    "message_kind": "final",
                                    "closure": _blk,
                                }
                            )
                            yield "data: [DONE]\n\n"
                            return
                        # 就绪清单写入 facts
                        try:
                            _facts = dict(getattr(runtime_task, "facts", None) or {})
                            _facts["tool_auth_manifest"] = {
                                "steps": (_m3 or {}).get("steps") or [],
                                "auth_scope_snapshot": (_m3 or {}).get(
                                    "auth_scope_snapshot"
                                )
                                or {},
                            }
                            from orchestrator_integration.task_orchestrator.env_readiness import (
                                apply_env_readiness_unique_gate,
                            )

                            _facts = apply_env_readiness_unique_gate(
                                _facts, _probe
                            )
                            _facts["executor_mounted"] = bool(
                                any(
                                    getattr(t, "name", "")
                                    == "execute_skill_script"
                                    for t in (tools or [])
                                )
                            )
                            runtime_task.facts = _facts
                            await sync_to_async(runtime_task.save)(
                                update_fields=["facts", "updated_at"]
                            )
                        except Exception:
                            pass
                    except Exception as _env_err:
                        logger.warning(
                            "AgentLoopStreamAPI: env readiness check failed: %s",
                            _env_err,
                            exc_info=True,
                        )
                        # 启动探测异常不得继续假「生成中」：立即 blocked + 可见终态
                        try:
                            from orchestrator_integration.task_orchestrator.env_readiness import (
                                block_task_for_missing_env,
                            )

                            _probe_fail = {
                                "ok": False,
                                "blocker_code": "env_readiness_probe_error",
                                "message": (
                                    "启动环境检查失败，任务未开始执行："
                                    f"{type(_env_err).__name__}: {_env_err}"
                                ),
                                "missing": [
                                    {
                                        "capability": "env_readiness",
                                        "kind": "probe",
                                        "reason": "probe_exception",
                                    }
                                ],
                                "recovery": [
                                    "修复环境/配置后发送「继续」；"
                                    "若项目未选中请先选择项目再新建会话。"
                                ],
                            }
                            _blk = await sync_to_async(block_task_for_missing_env)(
                                runtime_task, _probe_fail
                            )
                            _msg_text = str(_probe_fail.get("message") or "")
                            _rec = "；".join(_probe_fail.get("recovery") or [])
                            if _rec:
                                _msg_text = f"{_msg_text}\n恢复：{_rec}"
                            yield create_sse_data(
                                {
                                    "type": "task_blocked",
                                    "task_id": getattr(
                                        runtime_task, "public_task_id", ""
                                    )
                                    or str(getattr(runtime_task, "id", "")),
                                    "status": "blocked",
                                    "acceptance": _blk.get("acceptance"),
                                    "message_kind": "final",
                                }
                            )
                            yield create_sse_data(
                                {
                                    "type": "stream",
                                    "data": _msg_text,
                                    "message_kind": "final",
                                }
                            )
                            yield create_sse_data(
                                {
                                    "type": "complete",
                                    "status": "blocked",
                                    "task_status": "blocked",
                                    "message_kind": "final",
                                    "closure": _blk,
                                }
                            )
                            yield "data: [DONE]\n\n"
                            return
                        except Exception as _blk_err:
                            logger.error(
                                "AgentLoopStreamAPI: failed to block after "
                                "env probe error: %s",
                                _blk_err,
                                exc_info=True,
                            )
                # create_or_resume 仍可能因旧逻辑返回消歧任务：必须可见，禁止静默 lease_held
                if runtime_task is not None and (
                    getattr(runtime_task, "task_scope", None) or {}
                ).get("ambiguous_resume"):
                    from orchestrator_integration.turn_context import (
                        ambiguous_candidates_payload,
                        list_open_task_contexts,
                    )

                    _cands = await sync_to_async(
                        list_open_task_contexts, thread_sensitive=False
                    )(
                        session_id=session_id or "",
                        user_id=int(request.user.id),
                        project_id=int(project_id) if project_id else None,
                    )
                    payload = ambiguous_candidates_payload(_cands)
                    amb_msg = str(
                        payload.get("message")
                        or "当前会话有多个未完成任务，请指定要继续哪一个（task_id）。"
                    )
                    logger.warning(
                        "AgentLoopStreamAPI: runtime ambiguous_resume session=%s open=%s",
                        session_id,
                        len(_cands),
                    )
                    yield create_sse_data(
                        {
                            "type": "task_status",
                            "status": "ambiguous",
                            "error_code": "ambiguous_tasks",
                            "message": amb_msg,
                            "payload": payload,
                            "message_kind": "final",
                        }
                    )
                    yield create_sse_data(
                        {
                            "type": "stream",
                            "data": amb_msg,
                            "message_kind": "final",
                        }
                    )
                    yield create_sse_data(
                        {
                            "type": "complete",
                            "status": "ambiguous",
                            "task_status": "ambiguous",
                            "message_kind": "final",
                        }
                    )
                    yield "data: [DONE]\n\n"
                    return
                # 持久化编排计划与策略版本（在途任务回退依据）
                if runtime_task is not None and _orch_plan is not None:
                    try:

                        def _persist_orch_plan():
                            from orchestrator_integration.runtime.execution_ownership import (
                                cas_update_task,
                                holds_execution,
                            )

                            try:
                                runtime_task.refresh_from_db()
                            except Exception:
                                pass
                            if not holds_execution(
                                runtime_task, agent_runtime.lease_owner
                            ):
                                return
                            facts = merge_strategy_into_facts(
                                dict(runtime_task.facts or {}),
                                enabled=True,
                            )
                            facts["task_plan"] = _orch_plan.to_dict()
                            from orchestrator_integration.task_goal import (
                                persist_task_goal_into_facts,
                            )

                            facts = persist_task_goal_into_facts(
                                facts,
                                _shared_task_goal,
                                operator=str(getattr(request.user, "id", "") or ""),
                            )
                            # 固化剧本 id，供写入验收 / 落库台账收敛使用
                            _pb_id = str(
                                getattr(task_commission, "playbook_id", "")
                                or (
                                    active_playbook.playbook_id
                                    if active_playbook
                                    else ""
                                )
                                or ""
                            ).strip()
                            if _pb_id:
                                facts["playbook_id"] = _pb_id
                            # P0：用例执行硬推进账本（冻结模块 / pending / current_step）
                            try:
                                from orchestrator_integration.execute_step_ledger import (
                                    format_execute_ledger_hint,
                                    seed_execute_ledger,
                                )

                                if _pb_id == "testcase_execute" or _preserve_exec:
                                    facts = seed_execute_ledger(
                                        facts, playbook_id=_pb_id or "testcase_execute"
                                    )
                                    _lh = format_execute_ledger_hint(facts)
                                    if _lh:
                                        facts["execute_ledger_hint"] = _lh
                            except Exception:
                                pass
                            # 并入已有获批，避免覆盖 request_tool_expansion 写入的授权
                            prev_fb = set(facts.get("activated_fallbacks") or [])
                            prev_g = set(facts.get("granted_auxiliary") or [])
                            mount_fb = set(
                                (_orch_mount.activated_fallbacks if _orch_mount else [])
                                or []
                            )
                            facts["activated_fallbacks"] = sorted(
                                prev_fb | prev_g | mount_fb
                            )
                            if prev_g:
                                facts["granted_auxiliary"] = sorted(prev_g)
                            runtime_task.facts = facts
                            existing_stage = str(runtime_task.current_stage or "")
                            plan_node = str(_orch_plan.current_node or "")
                            # 续跑已经停在 run_or_browser / 验证码时，不能被新计划退回 query_cases
                            keep_stage = _turn_relation in {
                                "continue",
                                "supplement",
                                "correct",
                            } and bool(existing_stage)
                            if plan_node and not keep_stage:
                                runtime_task.current_stage = plan_node
                            elif keep_stage and plan_node and plan_node != existing_stage:
                                logger.info(
                                    "AgentLoopStreamAPI: keep stage=%s plan_node=%s task=%s",
                                    existing_stage,
                                    plan_node,
                                    getattr(runtime_task, "public_task_id", ""),
                                )
                            next_plan_version = int(
                                facts.get("plan_version")
                                or getattr(runtime_task, "plan_version", 1)
                                or 1
                            )
                            cas_update_task(
                                runtime_task,
                                holder=agent_runtime.lease_owner,
                                require_holder=True,
                                facts=facts,
                                current_stage=runtime_task.current_stage,
                                plan_version=next_plan_version,
                            )

                        await sync_to_async(_persist_orch_plan)()
                    except Exception as orch_persist_err:
                        logger.warning(
                            "persist orchestrator plan failed: %s", orch_persist_err
                        )
                # R15：未获租约不得构造执行器/派发动作
                if (
                    runtime_task is not None
                    and getattr(runtime_task, "lease_owner", "")
                    != agent_runtime.lease_owner
                ):
                    # Stop 粘滞 cancelling：再尝试强制收口并抢租，避免误报 lease_held
                    if str(getattr(runtime_task, "status", "") or "") == "cancelling":
                        try:
                            from orchestrator_integration.agent_runtime import (
                                reopen_cancelling_task_for_resume as _reopen_cancel,
                            )
                            from orchestrator_integration.runtime.lease_service import (
                                acquire_lease as _acq_lease,
                            )

                            def _reopen_and_claim():
                                _reopen_cancel(runtime_task)
                                runtime_task.refresh_from_db()
                                return _acq_lease(
                                    runtime_task, agent_runtime.lease_owner
                                )

                            _got = await sync_to_async(
                                _reopen_and_claim, thread_sensitive=False
                            )()
                            if _got:
                                await sync_to_async(
                                    runtime_task.refresh_from_db,
                                    thread_sensitive=False,
                                )()
                                logger.info(
                                    "AgentLoopStreamAPI: reopened cancelling "
                                    "task=%s → lease_owner=%s",
                                    getattr(runtime_task, "public_task_id", None),
                                    getattr(runtime_task, "lease_owner", ""),
                                )
                        except Exception as _reopen_lease_err:
                            logger.warning(
                                "AgentLoopStreamAPI: reopen cancelling before "
                                "lease_held failed: %s",
                                _reopen_lease_err,
                                exc_info=True,
                            )
                    if (
                        getattr(runtime_task, "lease_owner", "")
                        == agent_runtime.lease_owner
                    ):
                        pass  # 已接管，继续执行
                    else:
                        lease_msg = (
                            "任务正由其他执行者处理，已返回现有状态。"
                            "请稍后重试，或新开会话再执行用例。"
                        )
                        _st_lease = str(getattr(runtime_task, "status", "") or "")
                        logger.warning(
                            "AgentLoopStreamAPI: lease_held task=%s owner=%s "
                            "self=%s status=%s",
                            getattr(runtime_task, "public_task_id", None),
                            getattr(runtime_task, "lease_owner", ""),
                            agent_runtime.lease_owner,
                            _st_lease,
                        )
                        _lease_held_exit = True
                        async for _sub_evt in self._subscribe_running_task(
                            runtime_task, reason="lease_held"
                        ):
                            yield _sub_evt
                        return
                # 续跑仍 blocked 且未真实推进：直接吐出任务卡事实，禁止再进模型编造「预算门控」
                # 登录验证码截图请求必须进执行环，不能把任务卡当成截图交付
                _keep_shot_ask = False
                try:
                    from orchestrator_integration.turn_context import (
                        looks_like_login_captcha_screenshot_ask,
                    )

                    _keep_shot_ask = looks_like_login_captcha_screenshot_ask(
                        user_message or ""
                    )
                except Exception:
                    _keep_shot_ask = False
                if (
                    runtime_task is not None
                    and str(getattr(runtime_task, "status", "") or "") == "blocked"
                    and not _keep_shot_ask
                ):
                    _facts_keep = dict(getattr(runtime_task, "facts", None) or {})
                    _rec_keep = dict(_facts_keep.get("last_blocker_recovery") or {})
                    if _rec_keep.get("advanced") is not True:
                        from orchestrator_integration.final_response_policy import (
                            factual_blocked_reply_from_task,
                        )
                        from orchestrator_integration.runtime_progress import (
                            progress_event as _progress_event_keep,
                        )

                        _keep_text = factual_blocked_reply_from_task(runtime_task)
                        _keep_acc = dict(
                            getattr(runtime_task, "acceptance", None) or {}
                        )
                        _keep_tid = getattr(
                            runtime_task, "public_task_id", ""
                        ) or str(getattr(runtime_task, "id", ""))
                        logger.warning(
                            "AgentLoopStreamAPI: keep_blocked short-circuit "
                            "session=%s task=%s code=%s",
                            session_id,
                            _keep_tid,
                            (
                                (_facts_keep.get("unique_blocker") or {}).get(
                                    "blocker_code"
                                )
                                or _keep_acc.get("unique_blocker_code")
                                or ""
                            ),
                        )
                        try:
                            yield create_sse_data(
                                await sync_to_async(_progress_event_keep)(
                                    runtime_task.pk
                                )
                            )
                        except Exception:
                            pass
                        yield create_sse_data(
                            {
                                "type": "final_answer",
                                "content": _keep_text,
                                "response_locale": "zh-CN",
                                "message_kind": "final",
                            }
                        )
                        yield create_sse_data(
                            {
                                "type": "task_blocked",
                                "task_id": _keep_tid,
                                "status": "blocked",
                                "acceptance": _keep_acc,
                                "message_kind": "final",
                                "closure": {
                                    "action": "keep_blocked",
                                    "status": "blocked",
                                    "blocker_code": (
                                        (_facts_keep.get("unique_blocker") or {}).get(
                                            "blocker_code"
                                        )
                                        or _keep_acc.get("unique_blocker_code")
                                        or ""
                                    ),
                                },
                            }
                        )
                        yield create_sse_data(
                            {
                                "type": "complete",
                                "status": "blocked",
                                "task_status": "blocked",
                                "message_kind": "final",
                                "acceptance": _keep_acc,
                            }
                        )
                        yield "data: [DONE]\n\n"
                        return
                runtime_session = RuntimeSession(
                    runtime=agent_runtime,
                    commission=task_commission,
                    stage_specs=_stage_specs,
                    auth_scope=auth_scope,
                )
                # create_or_resume_task 已写入 task_started；此处只向客户端推送，避免重复落库
                _eff = {
                    "schema_version": (runtime_task.budget or {}).get(
                        "schema_version", 1
                    ),
                    "config_version": (runtime_task.budget or {}).get(
                        "config_version", 1
                    ),
                    "config_hash": (runtime_task.budget or {}).get("config_hash", ""),
                    "expected_business_steps": (runtime_task.budget or {}).get(
                        "expected_business_steps", 0
                    ),
                    "completed_business_steps": (runtime_task.budget or {}).get(
                        "completed_business_steps", 0
                    ),
                    "max_tool_actions": (runtime_task.budget or {}).get(
                        "max_tool_actions",
                        (runtime_task.budget or {}).get("max_tool_steps"),
                    ),
                    "used_tool_actions": (runtime_task.budget or {}).get(
                        "used_tool_actions",
                        (runtime_task.budget or {}).get("used_tool_steps", 0),
                    ),
                    "response_locale": (runtime_task.budget or {}).get(
                        "response_locale", "auto"
                    ),
                }
                try:
                    from orchestrator_integration.task_state_closure import (
                        public_progress_view as _ppv,
                    )

                    _pv = _ppv(runtime_task)
                    _eff["progress_phase"] = _pv.get("phase") or ""
                    _eff["phase_label"] = _pv.get("phase_label") or ""
                    _eff["wait_kind"] = _pv.get("wait_kind") or ""
                    _eff["wait_label"] = _pv.get("wait_label") or ""
                    _eff["root_cause"] = _pv.get("root_cause") or ""
                    _eff["stop_condition"] = _pv.get("stop_condition") or ""
                    _eff["evidence_summary"] = _pv.get("evidence_summary") or {}
                    _eff["tool_call_summary"] = _pv.get("tool_call_summary") or {}
                    _eff["loop_guard"] = _pv.get("loop_guard") or {}
                    _eff["runtime_git"] = _pv.get("runtime_git") or ""
                    _eff["runtime_instance_id"] = _pv.get("runtime_instance_id") or ""
                    _eff["no_progress_threshold"] = _pv.get("no_progress_threshold") or 0
                    _eff["retry_state"] = _pv.get("retry_state") or ""
                    _eff["tool_execution_status"] = (
                        _pv.get("tool_execution_status") or ""
                    )
                    _eff["business_check_status"] = (
                        _pv.get("business_check_status") or ""
                    )
                    _eff["business_assertions"] = _pv.get("business_assertions") or []
                    _eff["recovery_position"] = _pv.get("recovery_position") or {}
                    _eff["primary_cta"] = _pv.get("primary_cta") or None
                    _eff["case_coverage"] = _pv.get("case_coverage") or None
                    _bp = _pv.get("business_progress") or {}
                    if isinstance(_bp, dict) and _bp.get("source"):
                        _eff["business_progress"] = _bp
                except Exception:
                    pass
                yield create_sse_data(
                    {
                        "type": "task_started",
                        "task_id": runtime_task.public_task_id
                        or str(runtime_task.id),
                        "status": "running",
                        "message_kind": "progress",
                        "response_locale": _eff.get("response_locale") or "auto",
                        "payload": {
                            "stage": runtime_task.current_stage,
                            "stage_plan": stages,
                            "auth_scope": auth_scope,
                            "effective_config": _eff,
                        },
                        "effective_config": _eff,
                    }
                )
                # 回填 runtime_task_id，供工具结果落库 AgentStep
                try:
                    ctx = get_telemetry_context()
                    ctx.runtime_task_id = int(runtime_task.pk)
                    ctx.current_stage = runtime_task.current_stage or _current_stage_id
                    set_telemetry_context(ctx)
                except Exception:
                    pass
            except Exception as rt_err:
                logger.warning(
                    "AgentLoopStreamAPI: runtime task create failed: %s", rt_err
                )

            from orchestrator_integration.browser_test_runtime import contract_for_goal
            _planned_cart_test = bool(contract_for_goal(user_message))

            # 8. 获取系统提示词
            # 执行用例路径已挂 allowlist Skill 工具，不必再把全量 skills 元数据塞进 prompt（易卡住）
            _include_skills = not (
                _planned_cart_test
                or getattr(kb_policy, "reason", "") == "testcase_execute"
                or getattr(skill_zone, "zone_id", "") == "execute"
            )
            logger.info(
                "AgentLoopStreamAPI: loading system prompt include_skills=%s",
                _include_skills,
            )
            effective_prompt, prompt_source = await get_effective_system_prompt_async(
                request.user,
                prompt_id,
                project,
                include_skills=_include_skills,
            )
            logger.info(
                "AgentLoopStreamAPI: system prompt ready source=%s len=%s",
                prompt_source,
                len(effective_prompt or ""),
            )

            if _planned_cart_test:
                from orchestrator_integration.browser_test_runtime import form_execution_hint
                effective_prompt = (effective_prompt or "") + "\n\n" + form_execution_hint(contract_for_goal(user_message))

            if "_frozen_required_skills_hint" in locals() and _frozen_required_skills_hint:
                effective_prompt = (
                    (effective_prompt or "")
                    + "\n\n【本任务冻结的必需 Skill】"
                    + "、".join(_frozen_required_skills_hint)
                    + "。备用能力（如 url-reader）非必需时禁止主动申请；"
                    "knowledge_search / playwright 成功后勿再 read 备用 Skill 说明。"
                    "授权被拒后立即停止工具调用，等待获批后再续跑。"
                    "工具 succeeded ≠ 业务检查点通过；无页面状态/截图等证据不得增加进度。"
                )

            # 8.0 意图驱动工具选择提示（始终注入）+ 本轮意图路由
            # 证据口径仅在执行面注入，避免纯问答被长合规提示压成「只报告不行动」
            from orchestrator_integration.evidence_integrity import (
                EVIDENCE_INTEGRITY_HINT,
                should_inject_evidence_hint,
            )

            _evidence_block = ""
            if should_inject_evidence_hint(
                preserve_exec=_preserve_exec,
                allow_execute=bool(getattr(skill_zone, "allow_execute", False)),
                zone_id=getattr(skill_zone, "zone_id", "") or "",
                allow_actions=(
                    getattr(_prior_task, "auth_scope", None) or {}
                ).get("allow_actions")
                or [],
            ):
                _evidence_block = "\n\n" + EVIDENCE_INTEGRITY_HINT

            # RC11：持久化 locale 注入提示，禁止中文任务英文旁白
            _response_locale = "auto"
            _locale_block = ""
            try:
                from orchestrator_integration.message_locale import (
                    infer_response_locale,
                    locale_hint_for_prompt,
                )

                _explicit_loc = ""
                if isinstance(config_overrides, dict):
                    _explicit_loc = str(
                        config_overrides.get("response_locale") or ""
                    )
                if runtime_task is not None:
                    _response_locale = str(
                        (runtime_task.budget or {}).get("response_locale")
                        or ""
                    ) or infer_response_locale(
                        user_message, explicit=_explicit_loc
                    )
                else:
                    _response_locale = infer_response_locale(
                        user_message, explicit=_explicit_loc
                    )
                _locale_block = "\n\n" + locale_hint_for_prompt(_response_locale)
            except Exception:
                _response_locale = "auto"
                _locale_block = ""

            effective_prompt = (
                (effective_prompt or "").rstrip()
                + "\n\n"
                + _KB_PRIORITY_HINT
                + "\n\n"
                + _TASK_LANGUAGE_HINT
                + _locale_block
                + _evidence_block
                + "\n\n"
                + intent_hint
            ).strip()

            # 8.0a 账号行为偏好预检索（失败静默）
            _prefetch_query = _prefetch_query_early
            # short_circuit 不再跳过预检索；仅策略/剧本显式禁 KB 时跳过
            _skip_prefetch = bool(getattr(kb_policy, "skip_prefetch", False))
            if _keep_kb:
                _skip_prefetch = False
            elif _playbook_bans_kb:
                _skip_prefetch = True
            if _planned_cart_test:
                # Execution still queries the KB once, with a focused tool query.
                # Avoid embedding the full test prompt and then repeating it.
                _skip_prefetch = True
            # A bare continuation is not a useful retrieval query. Reuse the
            # persisted goal while the task is still collecting conditions;
            # later stages already have those conditions and should not rerun
            # generic KB retrieval on words like "继续跑".
            if _preserve_exec and _prior_task is not None:
                try:
                    from orchestrator_integration.turn_context import (
                        is_bare_continue_phrase,
                    )

                    if is_bare_continue_phrase(user_message or ""):
                        _prior_stage = str(
                            getattr(_prior_task, "current_stage", "") or ""
                        )
                        if _prior_stage in {"fetch_conditions", "kb_research"}:
                            _prior_scope = getattr(_prior_task, "task_scope", None) or {}
                            _prefetch_query = sanitize_prefetch_query(
                                str(
                                    _prior_scope.get("raw_goal")
                                    or getattr(_prior_task, "goal", "")
                                    or ""
                                )
                            )
                            _skip_prefetch = False
                        else:
                            _skip_prefetch = True
                        logger.info(
                            "AgentLoopStreamAPI: continuation KB policy stage=%s skip=%s query_len=%s",
                            _prior_stage,
                            _skip_prefetch,
                            len(_prefetch_query or ""),
                        )
                except Exception as _continue_kb_err:
                    logger.warning(
                        "AgentLoopStreamAPI: continuation KB policy fallback: %s",
                        _continue_kb_err,
                    )
            try:
                from orchestrator_integration.behavior_memory import (
                    prefetch_user_behavior_context,
                    record_user_correction_behavior,
                )
                from orchestrator_integration.qa_answer_cache import (
                    invalidate_kb_qa_answers,
                    should_invalidate_for_message,
                )

                await sync_to_async(record_user_correction_behavior)(
                    request.user.id,
                    user_message,
                    project_id=int(project_id) if project_id else None,
                )
                # 纠错：同用户同知识库相近问句缓存失效，并强制本轮查库
                if (
                    knowledge_base_id
                    and use_knowledge_base
                    and should_invalidate_for_message(user_message)
                ):
                    invalidated = await sync_to_async(invalidate_kb_qa_answers)(
                        request.user.id,
                        knowledge_base_id,
                        _prefetch_query or user_message,
                        project_id=int(project_id) if project_id else None,
                    )
                    logger.info(
                        "AgentLoopStreamAPI: 纠错失效 QA 缓存 count=%s",
                        invalidated,
                    )
                if not _skip_prefetch and _prefetch_query:
                    behavior_prefetch = await sync_to_async(
                        prefetch_user_behavior_context
                    )(
                        request.user.id,
                        _prefetch_query,
                        5,
                        int(project_id) if project_id else None,
                    )
                    if behavior_prefetch:
                        effective_prompt = (
                            (effective_prompt or "").rstrip()
                            + "\n\n"
                            + behavior_prefetch
                        ).strip()
                        logger.info(
                            "AgentLoopStreamAPI: 已注入账号行为预检索 context_len=%s",
                            len(behavior_prefetch),
                        )
            except Exception as e:
                logger.warning("AgentLoopStreamAPI: 账号行为记忆跳过: %s", e)

            # 8.0b 启用知识库时：先尝试同用户同库历史答案，再决定是否预检索
            if knowledge_base_id and use_knowledge_base and _skip_prefetch:
                skip_note = {
                    "continue": "本轮为续写指令，已跳过知识库预检索；请基于对话历史继续生成，无需再调 knowledge_search。",
                    "chitchat": "本轮为寒暄/短确认，已跳过知识库；直接简短回复即可。",
                    "meta": "本轮为对上一轮回答的追问，已跳过知识库；请基于对话历史说明，无需 knowledge_search。",
                    "web_only": "本轮以读网页为主且无有效检索词，已跳过知识库预检索。",
                    "write_approval": "本轮为写入确认，已跳过知识库预检索。",
                    "testcase_execute": (
                        "本轮为执行测试用例/自动化：已跳过预检索与精排。"
                        "同会话内勿重复 read_skill_content；有 UiTestCase 则一条 "
                        "execute_testcase --wait_result；UI 为空则 playwright 实测。"
                        "knowledge_search 仅查入口 URL/账号；禁止只查询不执行；"
                        "成功后不要再 get_execution_records；失败无差别重试最多 1 次。"
                    ),
                }.get(kb_policy.reason, "本轮已跳过知识库预检索。")
                if _planned_cart_test:
                    skip_note = "本轮由执行计划通过 knowledge_search 查询必要条件，已跳过重复的全文预检索；仍须查询并理解业务规则后执行。"
                effective_prompt = (
                    (effective_prompt or "").rstrip()
                    + f"\n\n（{skip_note}）"
                ).strip()
                logger.info(
                    "AgentLoopStreamAPI: 跳过知识库预检索 reason=%s msg=%r",
                    kb_policy.reason,
                    (user_message or "")[:20],
                )
            elif (
                knowledge_base_id
                and use_knowledge_base
                and kb_policy.try_answer_cache
                and not kb_policy.force_kb
                and _prefetch_query
            ):
                try:
                    from orchestrator_integration.qa_answer_cache import (
                        format_cached_answer_context,
                        lookup_kb_qa_answer,
                    )

                    cache_hit = await sync_to_async(lookup_kb_qa_answer)(
                        request.user.id,
                        knowledge_base_id,
                        _prefetch_query,
                        project_id=int(project_id) if project_id else None,
                    )
                    if cache_hit:
                        _kb_cache_hit = True
                        cached_ctx = format_cached_answer_context(cache_hit)
                        try:
                            from orchestrator_integration.credential_refs import (
                                redact_secrets_for_model,
                            )

                            cached_ctx = await sync_to_async(redact_secrets_for_model)(
                                cached_ctx, project=project, session_id=session_id
                            )
                        except Exception:
                            pass
                        effective_prompt = (
                            (effective_prompt or "").rstrip()
                            + "\n\n"
                            + cached_ctx
                        ).strip()
                        # 命中缓存后去掉 knowledge_search，避免重复打库
                        tools = [
                            t
                            for t in tools
                            if getattr(t, "name", None) != "knowledge_search"
                        ]
                        logger.info(
                            "AgentLoopStreamAPI: QA 缓存命中，跳过预检索 score=%.3f",
                            float(cache_hit.get("score") or 0),
                        )
                        yield create_sse_data(
                            {
                                "type": "status",
                                "message": "命中历史回答，正在生成…",
                            }
                        )
                except Exception as e:
                    logger.warning("AgentLoopStreamAPI: QA 缓存查找跳过: %s", e)

            if (
                knowledge_base_id
                and use_knowledge_base
                and not _kb_auto_mounted
                and not _skip_prefetch
                and not _kb_cache_hit
                and _prefetch_query
            ):
                yield create_sse_data(
                    {
                        "type": "status",
                        "message": "正在检索知识库…",
                    }
                )
                _retr_t0 = time.monotonic()
                kb_prefetch = await sync_to_async(_prefetch_knowledge_context)(
                    knowledge_base_id,
                    _prefetch_query,
                    similarity_threshold,
                    top_k,
                    project,
                )
                if runtime_task is not None:
                    try:
                        from orchestrator_integration.latency_attribution import (
                            record_latency,
                        )

                        await sync_to_async(record_latency)(
                            runtime_task,
                            retrieval_ms=max(
                                0, int((time.monotonic() - _retr_t0) * 1000)
                            ),
                        )
                    except Exception:
                        logger.debug("record retrieval latency skipped", exc_info=True)
                _should_record_qa_cache = True
                effective_prompt = (
                    (effective_prompt or "").rstrip()
                    + "\n\n"
                    + (kb_prefetch or "")
                ).strip()
                logger.info(
                    "AgentLoopStreamAPI: 已注入知识库预检索 context_len=%s force=%s",
                    len(kb_prefetch or ""),
                    kb_policy.force_kb,
                )
                # 预检索正文 + 销售站 -web 一并写入 facts，供 KB QA 命中判定 / 查前站
                if kb_prefetch and runtime_task is not None:
                    try:
                        def _persist_kb_prefetch():
                            from orchestrator_integration.execution_loop_control import (
                                book_knowledge_excerpt_into_facts,
                            )

                            runtime_task.refresh_from_db(
                                fields=["facts", "goal"]
                            )
                            fx = dict(runtime_task.facts or {})
                            if not fx.get("goal"):
                                fx["goal"] = str(
                                    getattr(runtime_task, "goal", "") or ""
                                )
                            fx = book_knowledge_excerpt_into_facts(
                                fx,
                                kb_prefetch or "",
                                query=str(_prefetch_query or "")[:200],
                                source="kb_prefetch",
                            )
                            runtime_task.facts = fx
                            runtime_task.save(update_fields=["facts"])

                        await sync_to_async(_persist_kb_prefetch)()
                        logger.info(
                            "TASK_PROGRESS phase=kb_prefetch_absorbed "
                            "task=%s ctx_len=%s",
                            getattr(runtime_task, "public_task_id", "")
                            or getattr(runtime_task, "pk", ""),
                            len(kb_prefetch or ""),
                        )
                    except Exception as _kb_abs_err:
                        logger.debug(
                            "kb prefetch absorb skipped: %s", _kb_abs_err
                        )
                yield create_sse_data(
                    {
                        "type": "status",
                        "message": "知识库检索完成，正在生成回答…",
                    }
                )

            if not knowledge_base_id:
                effective_prompt = (
                    (effective_prompt or "").rstrip()
                    + "\n\n【禁止调用 knowledge_search】本轮未挂载知识库。"
                    "不要调用 knowledge_search，也不要把 knowledge_search 传给 "
                    "read_skill_content。环境地址用 get_env_configs；页面操作用浏览器。"
                )
                logger.info("AgentLoopStreamAPI: 未挂载知识库，已在提示中禁止 knowledge_search")

            # 8.1 如果需要生成脚本，追加脚本生成指令
            if generate_playwright_script:
                effective_prompt = (
                    effective_prompt or ""
                ) + PLAYWRIGHT_SCRIPT_INSTRUCTION
                logger.info(f"AgentLoopStreamAPI: 已追加脚本生成指令")

            # 9. 构建用户消息（支持多模态：上传图片 + HTTP(S) 图片 + 需求文档图片）
            user_message_for_llm = user_message
            if llm_attachment_context:
                user_message_for_llm = user_message + "\n\n以下是用户附加文件内容，请作为本轮对话上下文使用:" + llm_attachment_context
            if (
                runtime_task is not None
                and locals().get("_preserve_exec")
            ):
                try:
                    from orchestrator_integration.case_run_facts import (
                        format_case_checkpoint_brief,
                    )

                    _ckpt = format_case_checkpoint_brief(
                        dict(getattr(runtime_task, "facts", None) or {})
                    )
                    if _ckpt:
                        user_message_for_llm = (
                            _ckpt + "\n\n用户本轮补充：\n" + (user_message_for_llm or "")
                        )
                except Exception:
                    pass
            (
                human_message_content,
                human_message_kwargs,
                display_user_message,
            ) = await _prepare_agent_loop_human_message(
                user_message_for_llm,
                project=project,
                supports_vision=active_config.supports_vision,
                uploaded_images_base64=uploaded_images_base64,
            )
            try:
                from orchestrator_integration.credential_refs import (
                    redact_secrets_for_model,
                )

                def _redact_human_content(content):
                    if isinstance(content, str):
                        return redact_secrets_for_model(
                            content,
                            project=project,
                            session_id=session_id,
                            capture_turn_secrets=True,
                        )
                    if isinstance(content, list):
                        redacted_parts = []
                        for part in content:
                            if isinstance(part, dict) and part.get("type") == "text":
                                cloned = dict(part)
                                cloned["text"] = redact_secrets_for_model(
                                    str(part.get("text") or ""),
                                    project=project,
                                    session_id=session_id,
                                    capture_turn_secrets=True,
                                )
                                redacted_parts.append(cloned)
                            else:
                                redacted_parts.append(part)
                        return redacted_parts
                    return content

                human_message_content = await sync_to_async(_redact_human_content)(
                    human_message_content
                )
            except Exception as redact_err:
                logger.debug("human message credential redact skipped: %s", redact_err)
            user_msg = HumanMessage(
                content=human_message_content,
                additional_kwargs=human_message_kwargs,
            )

            # 10. 获取工具名列表用于 HITL
            tool_names = [t.name for t in tools] if tools else None

            # 11. start 已在生成器开头推送；此处仅在有更准确的展示文案时补发一次会话元信息
            if display_user_message and display_user_message != user_message:
                yield create_sse_data(
                    {
                        "type": "start",
                        "session_id": session_id,
                        "thread_id": thread_id,
                        "project_id": project_id,
                        "display_message": display_user_message,
                        "mode": "agent_loop",
                        "created_at": chat_session.created_at.isoformat()
                        if chat_session and chat_session.created_at
                        else None,
                    }
                )

            # 12. 创建 Agent（LangChain v1 统一路径）
            # 新执行用例：独立 checkpoint，避免同会话 500+ 历史把 astream 拖死
            # 续跑/补充/纠正必须回到同一执行检查点，否则模型只看到本轮一句。
            _invoke_thread_id = thread_id
            _keep_exec_thread = bool(
                locals().get("_preserve_exec")
                or getattr(kb_policy, "reason", "") == "testcase_execute"
                or (
                    (_turn_relation if "_turn_relation" in locals() else "")
                    in ("", "none", "new_question")
                    and getattr(skill_zone, "zone_id", "") == "execute"
                )
            )
            if _keep_exec_thread:
                _tid_suffix = (
                    getattr(runtime_task, "public_task_id", None)
                    or getattr(task_commission, "task_id", None)
                    or uuid.uuid4().hex[:8]
                )
                _invoke_thread_id = f"{thread_id}_exec_{_tid_suffix}"
                logger.info(
                    "AgentLoopStreamAPI: use isolated checkpoint thread=%s (base=%s)",
                    _invoke_thread_id,
                    thread_id,
                )
            yield create_sse_data(
                {
                    "type": "status",
                    "message": "正在创建执行 Agent…",
                }
            )
            async with get_async_checkpointer() as checkpointer:
                # 获取中间件（需要同步到异步，因为内部有 ORM 查询）
                middleware = await sync_to_async(
                    get_middleware_from_config, thread_sensitive=False
                )(
                    active_config,
                    llm,
                    user=request.user,
                    session_id=session_id,
                    all_tool_names=tool_names,
                    tools=tools,
                    system_prompt=effective_prompt,
                )

                if agent_runtime and agent_runtime.task is not None:
                    from orchestrator_integration.runtime_progress import RuntimeProgressMiddleware
                    from orchestrator_integration.context_summarization import (
                        bind_summarization_task,
                    )

                    middleware.append(RuntimeProgressMiddleware(agent_runtime.task.pk))
                    bind_summarization_task(middleware, agent_runtime.task.pk)

                agent = create_agent(
                    llm,
                    tools,
                    system_prompt=effective_prompt,
                    checkpointer=checkpointer,
                    middleware=middleware,
                )
                logger.info(
                    f"AgentLoopStreamAPI: Agent created with {len(tools)} tools"
                )
                try:
                    from orchestrator_integration.chat_activity import touch_chat_active

                    touch_chat_active(
                        session_id=session_id or "", reason="agent_created"
                    )
                except Exception:
                    pass

                # 13. 配置调用参数
                from orchestrator_integration.task_execution_config import (
                    graph_recursion_limit_for_budget,
                )

                _tool_budget = (runtime_task.budget or {}).get(
                    "max_tool_actions",
                    (runtime_task.budget or {}).get("max_tool_steps", 30),
                ) if runtime_task is not None else 30
                invoke_config = {
                    "configurable": {"thread_id": _invoke_thread_id},
                    "recursion_limit": graph_recursion_limit_for_budget(
                        _tool_budget
                    ),
                }
                input_messages = {"messages": [user_msg]}

                # 13.1 发送前修复历史消息（配对错误 + 风险工具输出）
                # 独立 exec thread 通常无历史；sanitize 失败不得阻塞开跑
                try:
                    await _sanitize_history_before_model_call(
                        agent=agent,
                        invoke_config=invoke_config,
                        log_prefix="AgentLoopStreamAPI",
                    )
                except Exception as san_err:
                    logger.warning(
                        "AgentLoopStreamAPI: sanitize skipped: %s", san_err
                    )
                _progress_t0 = time.monotonic()
                _step_t0 = _progress_t0
                _step_done_for = 0  # 同一 step 只发一次权威 step_done
                _step_authority: dict[int, str] = {}
                _progress_task_id = (
                    getattr(runtime_task, "public_task_id", "")
                    if runtime_task is not None
                    else ""
                ) or (
                    str(getattr(runtime_task, "pk", "") or "")
                    if runtime_task is not None
                    else ""
                )
                _progress_stage = (
                    str(getattr(runtime_task, "current_stage", "") or "")
                    if runtime_task is not None
                    else ""
                )
                try:
                    from django.conf import settings as _prog_settings

                    _progress_git = str(
                        getattr(_prog_settings, "RUNTIME_GIT_HEAD", "") or ""
                    )
                    _progress_rt = str(
                        getattr(_prog_settings, "RUNTIME_INSTANCE_ID", "") or ""
                    )
                except Exception:
                    _progress_git = ""
                    _progress_rt = ""
                # 任务卡记录执行实例，便于跨重启对照
                if runtime_task is not None:
                    try:

                        def _stamp_runner():
                            runtime_task.refresh_from_db(fields=["facts"])
                            fx = dict(runtime_task.facts or {})
                            prev_rt = str(fx.get("runner_instance_id") or "")
                            fx["runner_instance_id"] = _progress_rt
                            fx["runner_git"] = _progress_git
                            if prev_rt and prev_rt != _progress_rt:
                                fx["runner_instance_switched"] = {
                                    "from": prev_rt,
                                    "to": _progress_rt,
                                    "git": _progress_git,
                                }
                                logger.warning(
                                    "TASK_PROGRESS phase=runner_switch "
                                    "task=%s from=%s to=%s git=%s",
                                    _progress_task_id,
                                    prev_rt,
                                    _progress_rt,
                                    _progress_git,
                                )
                            runtime_task.facts = fx
                            runtime_task.save(update_fields=["facts"])

                        await sync_to_async(_stamp_runner)()
                    except Exception as _stamp_err:
                        logger.debug("runner stamp skipped: %s", _stamp_err)
                logger.info(
                    "AgentLoopStreamAPI: starting astream thread=%s tools=%s",
                    _invoke_thread_id,
                    len(tools),
                )
                logger.info(
                    "TASK_PROGRESS phase=astream_start task=%s stage=%s "
                    "session=%s tools=%s git=%s runtime=%s",
                    _progress_task_id,
                    _progress_stage,
                    session_id,
                    len(tools),
                    _progress_git,
                    _progress_rt,
                )

                # 14. 步骤跟踪状态
                step_count = 0
                current_tool_calls = []
                interrupt_detected = False
                unique_block_halt = False
                user_stopped = False
                deferred_execution_recovered = False
                closure_result = None
                _closure_task = None

                # 15. 流式执行
                stream_modes = ["updates", "messages"]

                try:
                    async for stream_mode, chunk in agent.astream(
                        input_messages, config=invoke_config, stream_mode=stream_modes
                    ):
                        # 检查用户停止信号
                        if should_stop(session_id):
                            user_stopped = True
                            clear_stop_signal(session_id)
                            logger.info(
                                f"AgentLoopStreamAPI: Stop signal received at step {step_count}"
                            )
                            # RC10：停止后尝试收口 cancelling→cancelled，禁止后续终态复活
                            try:
                                if agent_runtime and agent_runtime.task is not None:
                                    from orchestrator_integration.agent_runtime import (
                                        finalize_cancel,
                                    )

                                    cancel_fin = await sync_to_async(finalize_cancel)(
                                        agent_runtime.task
                                    )
                                    if cancel_fin.get("status") == "cancelled":
                                        cancel_event = None
                                        try:
                                            from orchestrator_integration.models import (
                                                TaskEvent,
                                            )

                                            cancel_event = await sync_to_async(
                                                lambda: TaskEvent.objects.filter(
                                                    task_id=agent_runtime.task.pk,
                                                    event_type="task_cancelled",
                                                )
                                                .order_by("-sequence")
                                                .first()
                                            )()
                                        except Exception:
                                            cancel_event = None
                                        cancel_payload = {
                                            "type": "task_completed",
                                            "status": "cancelled",
                                            "task_id": cancel_fin.get("task_id"),
                                            "payload": cancel_fin,
                                        }
                                        if cancel_event is not None:
                                            cancel_payload["event_id"] = cancel_event.event_id
                                            cancel_payload["sequence"] = cancel_event.sequence
                                        yield create_sse_data(cancel_payload)
                            except Exception as cancel_fin_err:
                                logger.debug(
                                    "finalize_cancel after stop failed: %s",
                                    cancel_fin_err,
                                )
                            yield create_sse_data(
                                {
                                    "type": "stopped",
                                    "message": "已停止生成",
                                    "step": step_count,
                                }
                            )
                            break

                        if stream_mode == "updates":
                            # 检查中断事件 (HITL)
                            if isinstance(chunk, dict) and "__interrupt__" in chunk:
                                interrupt_info = chunk["__interrupt__"]
                                logger.info(
                                    f"AgentLoopStreamAPI: HITL interrupt detected: {interrupt_info}"
                                )
                                logger.info(
                                    f"AgentLoopStreamAPI: interrupt_info type: {type(interrupt_info)}"
                                )

                                action_requests = []
                                interrupt_id = None
                                # 处理 tuple、list 或单个 Interrupt 对象
                                if isinstance(interrupt_info, (list, tuple)):
                                    interrupts_list = list(interrupt_info)
                                else:
                                    interrupts_list = [interrupt_info]

                                for intr in interrupts_list:
                                    logger.info(
                                        f"AgentLoopStreamAPI: Processing interrupt: type={type(intr)}, dir={dir(intr)}"
                                    )
                                    logger.info(
                                        f"AgentLoopStreamAPI: interrupt repr: {repr(intr)}"
                                    )

                                    if hasattr(intr, "id"):
                                        interrupt_id = intr.id
                                        logger.info(
                                            f"AgentLoopStreamAPI: interrupt_id from attr: {interrupt_id}"
                                        )
                                    elif isinstance(intr, dict) and "id" in intr:
                                        interrupt_id = intr["id"]
                                        logger.info(
                                            f"AgentLoopStreamAPI: interrupt_id from dict: {interrupt_id}"
                                        )

                                    intr_value = (
                                        getattr(intr, "value", intr)
                                        if hasattr(intr, "value")
                                        else intr
                                    )
                                    logger.info(
                                        f"AgentLoopStreamAPI: intr_value type={type(intr_value)}, value={intr_value}"
                                    )

                                    # 尝试多种方式获取 action_requests
                                    ars = []
                                    if isinstance(intr_value, dict):
                                        ars = intr_value.get("action_requests", [])
                                        logger.info(
                                            f"AgentLoopStreamAPI: action_requests from dict: {ars}"
                                        )
                                    elif hasattr(intr_value, "action_requests"):
                                        ars = intr_value.action_requests
                                        logger.info(
                                            f"AgentLoopStreamAPI: action_requests from attr: {ars}"
                                        )

                                    # 如果还是空的，尝试从 intr 本身获取
                                    if not ars and hasattr(intr, "action_requests"):
                                        ars = intr.action_requests
                                        logger.info(
                                            f"AgentLoopStreamAPI: action_requests from intr attr: {ars}"
                                        )

                                    logger.info(
                                        f"AgentLoopStreamAPI: Found {len(ars)} action_requests: {ars}"
                                    )

                                    for ar in ars:
                                        if isinstance(ar, dict):
                                            action_requests.append(
                                                {
                                                    "name": ar.get(
                                                        "name",
                                                        ar.get(
                                                            "action_name", "unknown"
                                                        ),
                                                    ),
                                                    "args": ar.get(
                                                        "arguments", ar.get("args", {})
                                                    ),
                                                    "description": ar.get(
                                                        "description", ""
                                                    ),
                                                }
                                            )
                                        else:
                                            action_requests.append(
                                                {
                                                    "name": getattr(
                                                        ar, "name", "unknown"
                                                    ),
                                                    "args": getattr(
                                                        ar,
                                                        "arguments",
                                                        getattr(ar, "args", {}),
                                                    ),
                                                    "description": getattr(
                                                        ar, "description", ""
                                                    ),
                                                }
                                            )

                                if action_requests:
                                    # 获取用户工具偏好，为 always_reject 的工具添加 auto_reject 标记
                                    user_approvals = await sync_to_async(
                                        get_user_tool_approvals
                                    )(request.user, session_id)
                                    for ar in action_requests:
                                        tool_name = ar.get("name", "")
                                        if (
                                            user_approvals.get(tool_name)
                                            == "always_reject"
                                        ):
                                            ar["auto_reject"] = True
                                            logger.info(
                                                f"AgentLoopStreamAPI: Tool {tool_name} marked as auto_reject"
                                            )

                                    interrupt_detected = True
                                    # R14：先 park/释放租约，再对客户端发布可操作 interrupt
                                    try:
                                        from orchestrator_integration.agent_runtime import (
                                            park_for_approval,
                                        )

                                        if agent_runtime and agent_runtime.task is not None:
                                            await sync_to_async(park_for_approval)(
                                                agent_runtime.task,
                                                interrupt_id=str(
                                                    interrupt_id or id(interrupt_info)
                                                ),
                                            )
                                    except Exception as park_err:
                                        logger.warning(
                                            "native HITL park_for_approval failed: %s",
                                            park_err,
                                        )
                                    yield create_sse_data(
                                        {
                                            "type": "interrupt",
                                            "interrupt_id": interrupt_id
                                            or str(id(interrupt_info)),
                                            "action_requests": action_requests,
                                            "session_id": session_id,
                                            "thread_id": thread_id,
                                        }
                                    )
                                    logger.info(
                                        f"AgentLoopStreamAPI: Sent interrupt with {len(action_requests)} actions"
                                    )

                            # 检测工具调用开始（用于生成 step_start 事件）
                            elif isinstance(chunk, dict):
                                for node_name, node_output in chunk.items():
                                    if node_name in {"agent", "model"} and isinstance(
                                        node_output, dict
                                    ):
                                        messages = node_output.get("messages", [])
                                        for msg in messages:
                                            if (getattr(msg, "additional_kwargs", None) or {}).get("runtime_report"):
                                                yield create_sse_data({"type": "final_answer", "content": str(msg.content or "")})
                                            if (
                                                hasattr(msg, "tool_calls")
                                                and msg.tool_calls
                                            ):
                                                # 新的工具调用 -> 新步骤开始
                                                step_count += 1
                                                current_tool_calls = msg.tool_calls
                                                tool_names_in_step = [
                                                    tc.get("name", "unknown")
                                                    if isinstance(tc, dict)
                                                    else getattr(tc, "name", "unknown")
                                                    for tc in current_tool_calls
                                                ]
                                                # RC08：工具步进时续租心跳
                                                try:
                                                    if (
                                                        agent_runtime
                                                        and agent_runtime.task
                                                        is not None
                                                    ):
                                                        await sync_to_async(
                                                            agent_runtime.heartbeat
                                                        )()
                                                except Exception as hb_err:
                                                    logger.debug(
                                                        "lease heartbeat failed: %s",
                                                        hb_err,
                                                    )
                                                yield create_sse_data(
                                                    {
                                                        "type": "step_start",
                                                        "step": step_count,
                                                        "max_steps": self.MAX_STEPS,
                                                        "tools": tool_names_in_step,
                                                    }
                                                )
                                                _step_t0 = time.monotonic()
                                                try:
                                                    if (
                                                        agent_runtime
                                                        and agent_runtime.task
                                                        is not None
                                                    ):
                                                        await sync_to_async(
                                                            agent_runtime.task.refresh_from_db
                                                        )(fields=["current_stage"])
                                                        _progress_stage = str(
                                                            getattr(
                                                                agent_runtime.task,
                                                                "current_stage",
                                                                "",
                                                            )
                                                            or ""
                                                        )
                                                        _progress_task_id = (
                                                            getattr(
                                                                agent_runtime.task,
                                                                "public_task_id",
                                                                "",
                                                            )
                                                            or _progress_task_id
                                                        )
                                                except Exception:
                                                    pass
                                                logger.info(
                                                    f"AgentLoopStreamAPI: Step {step_count} started with tools: {tool_names_in_step}"
                                                )
                                                logger.info(
                                                    "TASK_PROGRESS phase=step_start "
                                                    "task=%s stage=%s step=%s tools=%s "
                                                    "wall_s=%.1f git=%s runtime=%s",
                                                    _progress_task_id,
                                                    _progress_stage,
                                                    step_count,
                                                    tool_names_in_step,
                                                    time.monotonic() - _progress_t0,
                                                    _progress_git,
                                                    _progress_rt,
                                                )

                                    elif node_name == "tools" and isinstance(
                                        node_output, dict
                                    ):
                                        # 工具执行完成
                                        tool_messages = node_output.get("messages", [])
                                        for tool_msg in tool_messages:
                                            if hasattr(tool_msg, "content"):
                                                content = tool_msg.content
                                                tool_name = getattr(
                                                    tool_msg, "name", None
                                                ) or getattr(
                                                    tool_msg, "tool_name", "unknown"
                                                )
                                                # 查前站：knowledge_search 命中即时入账 -web 主机
                                                if (
                                                    str(tool_name or "")
                                                    == "knowledge_search"
                                                    and content
                                                    and (
                                                        agent_runtime
                                                        and agent_runtime.task
                                                        is not None
                                                    )
                                                ):
                                                    try:
                                                        def _absorb_kb_tool():
                                                            from orchestrator_integration.execution_loop_control import (
                                                                book_knowledge_excerpt_into_facts,
                                                                evidence_progress_signature,
                                                            )

                                                            t = agent_runtime.task
                                                            t.refresh_from_db(
                                                                fields=["facts"]
                                                            )
                                                            fx = book_knowledge_excerpt_into_facts(
                                                                dict(t.facts or {}),
                                                                str(content)[:6000],
                                                                query=str(
                                                                    tool_name or ""
                                                                ),
                                                                source="knowledge_search_tool",
                                                            )
                                                            hosts = (
                                                                (
                                                                    fx.get(
                                                                        "discovery_evidence"
                                                                    )
                                                                    or {}
                                                                ).get(
                                                                    "storefront_web_hosts"
                                                                )
                                                                or []
                                                            )
                                                            kb_hit_n = len(
                                                                (
                                                                    fx.get(
                                                                        "discovery_evidence"
                                                                    )
                                                                    or {}
                                                                ).get("kb_hits")
                                                                or []
                                                            )
                                                            # -web 或 KB 命中入账 → 证据签名推进
                                                            if hosts or kb_hit_n:
                                                                sig = evidence_progress_signature(
                                                                    fx
                                                                )
                                                                if sig != str(
                                                                    fx.get(
                                                                        "last_evidence_signature"
                                                                    )
                                                                    or ""
                                                                ):
                                                                    fx[
                                                                        "last_evidence_signature"
                                                                    ] = sig
                                                                    from django.utils import (
                                                                        timezone as _tz,
                                                                    )

                                                                    fx[
                                                                        "last_evidence_progress_at"
                                                                    ] = _tz.now().isoformat()
                                                                    fx[
                                                                        "tools_since_evidence_progress"
                                                                    ] = 0
                                                            # 再读一次合并并发工具写入的 knowledge_search_cache
                                                            try:
                                                                t.refresh_from_db(
                                                                    fields=["facts"]
                                                                )
                                                                latest = dict(
                                                                    t.facts or {}
                                                                )
                                                                merged_cache = dict(
                                                                    latest.get(
                                                                        "knowledge_search_cache"
                                                                    )
                                                                    or {}
                                                                )
                                                                merged_cache.update(
                                                                    dict(
                                                                        fx.get(
                                                                            "knowledge_search_cache"
                                                                        )
                                                                        or {}
                                                                    )
                                                                )
                                                                fx[
                                                                    "knowledge_search_cache"
                                                                ] = merged_cache
                                                                disc_latest = dict(
                                                                    latest.get(
                                                                        "discovery_evidence"
                                                                    )
                                                                    or {}
                                                                )
                                                                disc_fx = dict(
                                                                    fx.get(
                                                                        "discovery_evidence"
                                                                    )
                                                                    or {}
                                                                )
                                                                hits = list(
                                                                    disc_latest.get(
                                                                        "kb_hits"
                                                                    )
                                                                    or []
                                                                ) + list(
                                                                    disc_fx.get(
                                                                        "kb_hits"
                                                                    )
                                                                    or []
                                                                )
                                                                if hits:
                                                                    disc_fx[
                                                                        "kb_hits"
                                                                    ] = hits[-10:]
                                                                    fx[
                                                                        "discovery_evidence"
                                                                    ] = {
                                                                        **disc_latest,
                                                                        **disc_fx,
                                                                    }
                                                            except Exception:
                                                                pass
                                                            t.facts = fx
                                                            t.save(
                                                                update_fields=["facts"]
                                                            )
                                                            return len(hosts) + kb_hit_n

                                                        _host_n = await sync_to_async(
                                                            _absorb_kb_tool
                                                        )()
                                                        logger.info(
                                                            "TASK_PROGRESS "
                                                            "phase=kb_tool_absorbed "
                                                            "task=%s stage=%s "
                                                            "hosts=%s excerpt_len=%s",
                                                            _progress_task_id,
                                                            _progress_stage,
                                                            _host_n,
                                                            len(str(content or "")),
                                                        )
                                                    except Exception as _kb_tool_err:
                                                        logger.debug(
                                                            "kb tool absorb skipped: %s",
                                                            _kb_tool_err,
                                                        )

                                                events, write_confirm = (
                                                    _tool_result_sse_events(
                                                        tool_name=tool_name
                                                        or "unknown",
                                                        content=content,
                                                        step_count=step_count,
                                                        session_id=session_id,
                                                        thread_id=thread_id,
                                                        tool_call_id=str(getattr(tool_msg, "tool_call_id", "") or ""),
                                                        task=(
                                                            agent_runtime.task
                                                            if agent_runtime
                                                            else runtime_task
                                                        ),
                                                    )
                                                )
                                                if write_confirm:
                                                    logger.info(
                                                        "AgentLoopStreamAPI: Write confirm interrupt emitted"
                                                    )
                                                    # R12/R14：异步边界落库成功并 park 后再发布 interrupt
                                                    try:
                                                        from orchestrator_integration.agent_runtime import (
                                                            park_for_approval,
                                                        )
                                                        from orchestrator_integration.write_confirmation import (
                                                            _persist_approval_request,
                                                        )

                                                        interrupt_evt = next(
                                                            (
                                                                e
                                                                for e in events
                                                                if e.get("type")
                                                                == "interrupt"
                                                            ),
                                                            {},
                                                        )
                                                        pending = (
                                                            (interrupt_evt.get("action_requests") or [{}])[0]
                                                            .get("args", {})
                                                            .get("pending")
                                                            or {}
                                                        )
                                                        await sync_to_async(
                                                            _persist_approval_request
                                                        )(
                                                            interrupt_id=str(
                                                                interrupt_evt.get(
                                                                    "interrupt_id"
                                                                )
                                                                or ""
                                                            ),
                                                            session_id=session_id,
                                                            tool_name=tool_name
                                                            or "execute_skill_script",
                                                            pending=pending
                                                            if isinstance(pending, dict)
                                                            else {},
                                                            task=(
                                                                agent_runtime.task
                                                                if agent_runtime
                                                                else runtime_task
                                                            ),
                                                            summary=str(
                                                                (
                                                                    interrupt_evt.get(
                                                                        "action_requests"
                                                                    )
                                                                    or [{}]
                                                                )[0]
                                                                .get("args", {})
                                                                .get("summary")
                                                                or ""
                                                            ),
                                                            mode=str(
                                                                (
                                                                    interrupt_evt.get(
                                                                        "action_requests"
                                                                    )
                                                                    or [{}]
                                                                )[0]
                                                                .get("args", {})
                                                                .get("mode")
                                                                or "confirm"
                                                            ),
                                                        )
                                                        if (
                                                            agent_runtime
                                                            and agent_runtime.task
                                                            is not None
                                                        ):
                                                            await sync_to_async(
                                                                park_for_approval
                                                            )(
                                                                agent_runtime.task,
                                                                interrupt_id=str(
                                                                    interrupt_evt.get(
                                                                        "interrupt_id"
                                                                    )
                                                                    or ""
                                                                ),
                                                            )
                                                    except Exception as park_err:
                                                        logger.warning(
                                                            "write confirm persist/park failed: %s",
                                                            park_err,
                                                        )
                                                        # 落库失败则阻断发布审批卡
                                                        events = [
                                                            e
                                                            for e in events
                                                            if e.get("type")
                                                            != "interrupt"
                                                        ]
                                                        events.append(
                                                            {
                                                                "type": "error",
                                                                "error_code": "approval_persist_failed",
                                                                "message": "审批落库失败，已阻断写入确认",
                                                            }
                                                        )
                                                for event in events:
                                                    if event.get("type") == "interrupt":
                                                        interrupt_detected = True
                                                    yield create_sse_data(event)
                                                if agent_runtime and agent_runtime.task is not None:
                                                    from orchestrator_integration.runtime_progress import progress_event
                                                    yield create_sse_data(await sync_to_async(progress_event)(agent_runtime.task.pk))
                                        # 步骤完成：同一 step 只落一次权威耗时（tools 节点可能重复推送）
                                        if step_count > 0 and step_count != _step_done_for:
                                            _step_ms = (
                                                time.monotonic() - _step_t0
                                            ) * 1000.0
                                            _step_done_for = step_count
                                            _tool_names_done = [
                                                tc.get("name", "unknown")
                                                if isinstance(tc, dict)
                                                else getattr(tc, "name", "unknown")
                                                for tc in (current_tool_calls or [])
                                            ]
                                            try:
                                                if (
                                                    agent_runtime
                                                    and agent_runtime.task
                                                    is not None
                                                ):
                                                    await sync_to_async(
                                                        agent_runtime.task.refresh_from_db
                                                    )(fields=["current_stage"])
                                                    _progress_stage = str(
                                                        getattr(
                                                            agent_runtime.task,
                                                            "current_stage",
                                                            "",
                                                        )
                                                        or ""
                                                    )
                                            except Exception:
                                                pass
                                            _auth_event = (
                                                f"step_complete:{_progress_task_id}:{step_count}"
                                            )
                                            _step_authority[step_count] = _auth_event
                                            logger.info(
                                                "TASK_PROGRESS phase=step_done "
                                                "task=%s stage=%s step=%s tools=%s "
                                                "step_ms=%.0f wall_s=%.1f "
                                                "event=%s counted=true "
                                                "git=%s runtime=%s",
                                                _progress_task_id,
                                                _progress_stage,
                                                step_count,
                                                _tool_names_done,
                                                _step_ms,
                                                time.monotonic() - _progress_t0,
                                                _auth_event,
                                                _progress_git,
                                                _progress_rt,
                                            )
                                            yield create_sse_data(
                                                {
                                                    "type": "step_complete",
                                                    "event_id": _auth_event,
                                                    "authoritative": True,
                                                    "counted": True,
                                                    "step": step_count,
                                                    "step_ms": int(_step_ms),
                                                    "tools": _tool_names_done,
                                                    "stage": _progress_stage,
                                                    "git": _progress_git,
                                                    "runtime": _progress_rt,
                                                }
                                            )
                                        elif step_count > 0 and step_count == _step_done_for:
                                            _auth_event = _step_authority.get(
                                                step_count
                                            ) or (
                                                f"step_complete:{_progress_task_id}:{step_count}"
                                            )
                                            logger.info(
                                                "TASK_PROGRESS phase=step_done_linked "
                                                "task=%s step=%s authoritative_event=%s "
                                                "counted=false wall_s=%.1f "
                                                "git=%s runtime=%s",
                                                _progress_task_id,
                                                step_count,
                                                _auth_event,
                                                time.monotonic() - _progress_t0,
                                                _progress_git,
                                                _progress_rt,
                                            )
                                            yield create_sse_data(
                                                {
                                                    "type": "step_complete_ref",
                                                    "step": step_count,
                                                    "authoritative_event": _auth_event,
                                                    "counted": False,
                                                }
                                            )
                                        # 授权/无进展唯一阻塞：立即停 astream，禁止再烧模型轮次
                                        try:
                                            _halt_task = None
                                            if (
                                                agent_runtime
                                                and agent_runtime.task is not None
                                            ):
                                                _halt_task = agent_runtime.task
                                            elif runtime_task is not None:
                                                _halt_task = runtime_task
                                            if _halt_task is not None:
                                                await sync_to_async(
                                                    _halt_task.refresh_from_db
                                                )(
                                                    fields=[
                                                        "status",
                                                        "facts",
                                                        "public_task_id",
                                                        "acceptance",
                                                        "current_stage",
                                                    ]
                                                )
                                                _hf = dict(
                                                    getattr(_halt_task, "facts", None)
                                                    or {}
                                                )
                                                _hcode = str(
                                                    (
                                                        _hf.get("unique_blocker") or {}
                                                    ).get("blocker_code")
                                                    or ""
                                                )
                                                _halt_reason = str(
                                                    _hf.get("halt_agent_loop_reason")
                                                    or _hcode
                                                    or ""
                                                )
                                                # missing_evidence：缺证据同轮续采，勿变 awaiting_approval
                                                # degraded_draft：有预览工作页时同样放行
                                                _halt_flag = bool(
                                                    _hf.get("halt_agent_loop")
                                                )
                                                _skip_gap_continue = False
                                                try:
                                                    from orchestrator_integration.preview_entry import (
                                                        should_skip_astream_halt as _skip_halt,
                                                    )

                                                    if _skip_halt(
                                                        halt_flag=_halt_flag,
                                                        halt_reason=_halt_reason,
                                                        blocker_code=_hcode,
                                                        facts=_hf
                                                        if isinstance(_hf, dict)
                                                        else {},
                                                    ):
                                                        logger.info(
                                                            "AgentLoopStreamAPI: skip halt "
                                                            "for evidence gap "
                                                            "public_task_id=%s reason=%s "
                                                            "code=%s (continue astream)",
                                                            getattr(
                                                                _halt_task,
                                                                "public_task_id",
                                                                "",
                                                            ),
                                                            _halt_reason,
                                                            _hcode,
                                                        )
                                                        _halt_flag = False
                                                        _skip_gap_continue = True
                                                except Exception:
                                                    pass
                                                _status_blocked = (
                                                    str(
                                                        getattr(
                                                            _halt_task, "status", ""
                                                        )
                                                        or ""
                                                    )
                                                    == "blocked"
                                                )
                                                # skip_halt 已判定同轮续采时：勿仅因
                                                # report_task_blocked 把 status 写成 blocked
                                                # 再掐 astream（否则日志「continue」后立刻 stop）
                                                if _skip_gap_continue and _hcode in {
                                                    "degraded_draft",
                                                    "draft_human_handoff",
                                                    "missing_evidence",
                                                    "evidence_gate_failed",
                                                    "module_case_coverage_incomplete",
                                                    "assertion_failed",
                                                    "acceptance_failed",
                                                }:
                                                    _status_blocked = False
                                                if (
                                                    _halt_flag
                                                    or _hcode
                                                    in {
                                                        "waiting_skill_authorization",
                                                        "no_business_progress_threshold",
                                                        "fetch_conditions_stall",
                                                        "identical_failure_cap",
                                                        "no_evidence_progress",
                                                        "same_call_no_evidence",
                                                        "no_progress_wall_clock",
                                                        "orchestrator_advance_failed",
                                                    }
                                                    or _status_blocked
                                                ):
                                                    logger.info(
                                                        "AgentLoopStreamAPI: stop astream "
                                                        "after unique block "
                                                        "public_task_id=%s task_pk=%s "
                                                        "session_id=%s code=%s status=%s",
                                                        getattr(
                                                            _halt_task,
                                                            "public_task_id",
                                                            "",
                                                        ),
                                                        getattr(_halt_task, "pk", None),
                                                        session_id,
                                                        _hcode
                                                        or _hf.get(
                                                            "halt_agent_loop_reason"
                                                        )
                                                        or "blocked",
                                                        getattr(
                                                            _halt_task, "status", ""
                                                        ),
                                                    )
                                                    interrupt_detected = True
                                                    unique_block_halt = True
                                                    _captcha_pause = (
                                                        _hcode == "waiting_user_captcha"
                                                        or str(
                                                            _hf.get(
                                                                "halt_agent_loop_reason"
                                                            )
                                                            or ""
                                                        )
                                                        == "waiting_user_captcha"
                                                    )
                                                    if _captcha_pause:
                                                        unique_block_halt = False
                                                        try:
                                                            from orchestrator_integration.execution_evidence import (
                                                                captcha_pause_event as _cpe,
                                                            )

                                                            _cev = _cpe(_halt_task)
                                                            _captcha_announced = True
                                                            yield create_sse_data(_cev)
                                                            yield create_sse_data(
                                                                {
                                                                    "type": "stream",
                                                                    "data": _cev.get(
                                                                        "message"
                                                                    )
                                                                    or "",
                                                                    "message_kind": "final",
                                                                    "image_data_url": _cev.get(
                                                                        "image_data_url"
                                                                    )
                                                                    or "",
                                                                    "task_id": _cev.get(
                                                                        "task_id"
                                                                    )
                                                                    or "",
                                                                    "session_id": _cev.get(
                                                                        "session_id"
                                                                    )
                                                                    or session_id,
                                                                    "attachments": _cev.get(
                                                                        "attachments"
                                                                    )
                                                                    or [],
                                                                }
                                                            )
                                                        except Exception:
                                                            logger.debug(
                                                                "captcha pause event skipped",
                                                                exc_info=True,
                                                            )
                                                    # 同轮立刻推状态，避免页面卡在「执行中」
                                                    try:
                                                        from orchestrator_integration.runtime_progress import (
                                                            progress_event as _pe_halt,
                                                        )

                                                        yield create_sse_data(
                                                            await sync_to_async(
                                                                _pe_halt
                                                            )(_halt_task.pk)
                                                        )
                                                        _acc_halt = dict(
                                                            getattr(
                                                                _halt_task,
                                                                "acceptance",
                                                                None,
                                                            )
                                                            or {}
                                                        )
                                                        yield create_sse_data(
                                                            {
                                                                "type": "task_blocked",
                                                                "task_id": getattr(
                                                                    _halt_task,
                                                                    "public_task_id",
                                                                    "",
                                                                )
                                                                or str(
                                                                    getattr(
                                                                        _halt_task,
                                                                        "pk",
                                                                        "",
                                                                    )
                                                                ),
                                                                "status": (
                                                                    "paused"
                                                                    if _captcha_pause
                                                                    else "blocked"
                                                                ),
                                                                "code": (
                                                                    "waiting_user_captcha"
                                                                    if _captcha_pause
                                                                    else _hcode
                                                                ),
                                                                "acceptance": _acc_halt,
                                                                "message_kind": "progress",
                                                            }
                                                        )
                                                    except Exception:
                                                        pass
                                        except Exception as _halt_err:
                                            logger.debug(
                                                "auth/progress halt check skipped: %s",
                                                _halt_err,
                                            )

                        elif stream_mode == "messages":
                            # LLM Token 流式输出
                            # messages 模式返回元组 (token, metadata)
                            if isinstance(chunk, tuple) and len(chunk) >= 1:
                                token = chunk[0]
                                meta = (
                                    chunk[1]
                                    if len(chunk) > 1 and isinstance(chunk[1], dict)
                                    else {}
                                )
                                node = (
                                    meta.get("langgraph_node")
                                    or meta.get("checkpoint_ns")
                                    or ""
                                )
                                if node and any(
                                    skip in str(node)
                                    for skip in ("tools", "ToolNode", "summarization")
                                ):
                                    continue
                                if hasattr(token, "content") and token.content:
                                    token_type = type(token).__name__
                                    if "ToolMessage" in token_type:
                                        continue
                                    content = token.content
                                    if isinstance(content, list):
                                        content = "".join(
                                            (
                                                c.get("text", "")
                                                if isinstance(c, dict)
                                                else (c if isinstance(c, str) else "")
                                            )
                                            for c in content
                                        )
                                    if content:
                                        if (
                                            agent_runtime is not None
                                            and agent_runtime.task is not None
                                        ):
                                            try:
                                                from orchestrator_integration.latency_attribution import (
                                                    note_model_first_token,
                                                )

                                                note_model_first_token(
                                                    agent_runtime.task.pk
                                                )
                                            except Exception:
                                                pass
                                        # 有任务委托时：流式正文仅为进度预览，最终交付在验收后发出
                                        _stream_kind = (
                                            "progress"
                                            if (
                                                "task_commission" in locals()
                                                and task_commission is not None
                                            )
                                            else "final"
                                        )
                                        yield create_sse_data(
                                            {
                                                "type": "stream",
                                                "data": content,
                                                "message_kind": _stream_kind,
                                                "response_locale": (
                                                    _response_locale
                                                    if "_response_locale" in locals()
                                                    else "auto"
                                                ),
                                            }
                                        )
                            elif hasattr(chunk, "content") and chunk.content:
                                chunk_type = type(chunk).__name__
                                if "ToolMessage" not in chunk_type:
                                    _stream_kind = (
                                        "progress"
                                        if (
                                            "task_commission" in locals()
                                            and task_commission is not None
                                        )
                                        else "final"
                                    )
                                    yield create_sse_data(
                                        {
                                            "type": "stream",
                                            "data": chunk.content,
                                            "message_kind": _stream_kind,
                                            "response_locale": (
                                                _response_locale
                                                if "_response_locale" in locals()
                                                else "auto"
                                            ),
                                        }
                                    )

                        # 写库确认/HITL 发出后立刻停流，避免模型继续跑并与 resume 抢租约
                        if interrupt_detected:
                            logger.info(
                                "AgentLoopStreamAPI: stop astream after interrupt "
                                "session=%s step=%s",
                                session_id,
                                step_count,
                            )
                            break

                except Exception:
                    # Never fall through to success finalization after a graph
                    # failure. The outer handler persists a blocked closure.
                    raise

                # 16. 处理结束状态
                # 无论是否发生 interrupt，都需要计算和发送 context_update
                all_messages = []
                try:
                    current_state = await agent.aget_state(invoke_config)
                    all_messages = (
                        current_state.values.get("messages", [])
                        if current_state.values
                        else []
                    )

                    # 获取当前上下文 token 使用量（优先 usage_metadata，回退估算）
                    input_tokens, output_tokens, total_tokens = (
                        calculate_context_tokens(
                            all_messages, model_name,
                            tools=tools, system_prompt=effective_prompt,
                        )
                    )

                    yield create_sse_data(
                        {
                            "type": "context_update",
                            "context_token_count": total_tokens,
                            "context_limit": context_limit,
                        }
                    )

                    # 记录 Token 使用量到 ChatSession + TokenUsageRecord
                    if input_tokens > 0 or output_tokens > 0:
                        # 提取缓存命中信息
                        cache_read_tokens = 0
                        for msg in reversed(all_messages):
                            if hasattr(msg, "usage_metadata") and msg.usage_metadata:
                                cache_info = msg.usage_metadata.get("input_token_details", {})
                                cache_read_tokens = cache_info.get("cache_read", 0) or 0
                                logger.info(
                                    "AgentLoopStreamAPI: Token usage - input=%d, output=%d, cache_read=%d, cache_info=%s",
                                    input_tokens, output_tokens, cache_read_tokens, cache_info,
                                )
                                break
                        else:
                            logger.info(
                                f"AgentLoopStreamAPI: Token usage recorded - input={input_tokens}, output={output_tokens}"
                            )

                        await sync_to_async(self._update_session_token_usage)(
                            session_id, input_tokens, output_tokens,
                            cache_read_tokens=cache_read_tokens,
                            user_id=request.user.id,
                            project_id=int(project_id) if project_id else None,
                            usage_already_recorded=bool(agent_runtime and agent_runtime.task),
                        )
                except Exception as e:
                    logger.warning(
                        f"AgentLoopStreamAPI: Failed to calculate token count: {e}"
                    )

                final_ai_text = ""
                for msg in reversed(all_messages or []):
                    if isinstance(msg, AIMessage) and not getattr(msg, "tool_calls", None):
                        content = msg.content
                        if isinstance(content, list):
                            content = "".join(
                                c.get("text", "") if isinstance(c, dict)
                                else (c if isinstance(c, str) else "")
                                for c in content
                            )
                        final_ai_text = str(content or "").strip()
                        if final_ai_text:
                            break

                executor_mounted = any(
                    getattr(t, "name", "") == "execute_skill_script"
                    for t in (tools or [])
                )
                from orchestrator_integration.final_response_policy import (
                    correction_for_executor_deferral,
                    deferred_execution_actually_recovered,
                    requests_user_to_remount_executor,
                    should_attempt_checkpoint_continue,
                    should_attempt_executor_recovery,
                    should_attempt_pending_consume,
                    task_signals_missing_evidence,
                )

                # A model can still emit a stale "please remount the executor" answer
                # even though the executor is present. Do one bounded server-side
                # continuation when the task has unfinished business and tool budget;
                # correcting that answer and blocking the task would strand it here.
                # Phase 1 also continues once when the model early-finals with
                # unfinished checkpoints (e.g. 1/3 done) while budget remains.
                deferred_execution_recovered = False
                checkpoint_continue_attempted = False
                if (
                    not user_stopped
                    and not interrupt_detected
                    and executor_mounted
                    and runtime_task is not None
                ):
                    try:
                        await sync_to_async(runtime_task.refresh_from_db)(
                            fields=["budget", "status", "current_stage", "facts"]
                        )
                    except Exception:
                        pass
                    _retry_budget = dict(runtime_task.budget or {})
                    _retry_used = int(
                        _retry_budget.get("used_tool_actions")
                        or _retry_budget.get("used_tool_steps")
                        or 0
                    )
                    _retry_reserved = int(
                        _retry_budget.get("reserved_tool_actions") or 0
                    )
                    _retry_max = int(
                        _retry_budget.get("max_tool_actions")
                        or _retry_budget.get("max_tool_steps")
                        or 0
                    )
                    _retry_completed = int(
                        _retry_budget.get("completed_business_steps") or 0
                    )
                    _retry_expected = int(
                        _retry_budget.get("expected_business_steps") or 0
                    )
                    _stage_before_continue = str(
                        getattr(runtime_task, "current_stage", "") or ""
                    )
                    _biz_before_continue = _retry_completed
                    _do_remount_continue = should_attempt_executor_recovery(
                        response_text=final_ai_text,
                        executor_mounted=executor_mounted,
                        user_stopped=user_stopped,
                        interrupt_detected=interrupt_detected,
                        used_tool_actions=_retry_used,
                        reserved_tool_actions=_retry_reserved,
                        max_tool_actions=_retry_max,
                        completed_business_steps=_retry_completed,
                        expected_business_steps=_retry_expected,
                    )
                    _missing_evidence_flag = bool(
                        (_retry_expected > 0 and _retry_completed <= 0)
                        or task_signals_missing_evidence(runtime_task)
                    )
                    _do_checkpoint_continue = should_attempt_checkpoint_continue(
                        response_text=final_ai_text,
                        executor_mounted=executor_mounted,
                        user_stopped=user_stopped,
                        interrupt_detected=interrupt_detected,
                        used_tool_actions=_retry_used,
                        reserved_tool_actions=_retry_reserved,
                        max_tool_actions=_retry_max,
                        completed_business_steps=_retry_completed,
                        expected_business_steps=_retry_expected,
                        acceptance_ok=None,
                        missing_evidence=_missing_evidence_flag,
                    )
                    _facts_for_pending = dict(
                        getattr(runtime_task, "facts", None) or {}
                    )
                    _pending_attempts = int(
                        (
                            (_facts_for_pending.get("pending_auto_consume") or {})
                            .get("turn_attempts")
                            or 0
                        )
                    )
                    _do_pending_consume = should_attempt_pending_consume(
                        facts=_facts_for_pending,
                        executor_mounted=executor_mounted,
                        user_stopped=user_stopped,
                        interrupt_detected=interrupt_detected,
                        used_tool_actions=_retry_used,
                        reserved_tool_actions=_retry_reserved,
                        max_tool_actions=_retry_max,
                        already_attempted=_pending_attempts,
                    )
                    if _pure_kb_turn:
                        _do_remount_continue = False
                        _do_checkpoint_continue = False
                        _do_pending_consume = False
                    if (
                        _do_remount_continue
                        or _do_checkpoint_continue
                        or _do_pending_consume
                    ):
                        checkpoint_continue_attempted = bool(
                            _do_checkpoint_continue or _do_pending_consume
                        )
                        _pending_drive_hint = ""
                        _direct_ok = False
                        _direct_case = ""
                        _skip_pending_llm = False
                        if _do_pending_consume:
                            try:
                                from orchestrator_integration.execute_step_ledger import (
                                    bump_pending_auto_consume_attempt,
                                    pending_drive_command_hint,
                                    run_cases_pending_active,
                                    schedule_pending_auto_consume,
                                )
                                from orchestrator_integration.server_direct_execute import (
                                    align_budget_after_server_direct,
                                    try_server_execute_pending_head,
                                )

                                # 无 LLM：平台通道先直调队首一次
                                def _invoke_exec_tool(sk: str, cmd: str) -> str:
                                    for _t in tools or []:
                                        if getattr(_t, "name", "") != "execute_skill_script":
                                            continue
                                        try:
                                            return _t.invoke(
                                                {
                                                    "skill_name": sk,
                                                    "command": cmd,
                                                    "user_confirmed": False,
                                                }
                                            )
                                        except TypeError:
                                            return _t.invoke(
                                                {"skill_name": sk, "command": cmd}
                                            )
                                        except Exception as _inv_err:
                                            return f"status=error message={_inv_err}"
                                    return ""

                                _used_before_direct = int(_retry_used or 0)
                                _direct = await sync_to_async(
                                    try_server_execute_pending_head
                                )(
                                    runtime_task,
                                    invoke_tool=_invoke_exec_tool,
                                )
                                _direct_ok = bool(_direct.get("ok"))
                                _direct_case = str(_direct.get("case_id") or "")
                                if _direct_ok:
                                    logger.info(
                                        "AgentLoopStreamAPI: server_direct_execute ok case=%s",
                                        _direct_case,
                                    )
                                await sync_to_async(runtime_task.refresh_from_db)(
                                    fields=["facts", "budget", "status"]
                                )
                                _facts_for_pending = dict(
                                    getattr(runtime_task, "facts", None) or {}
                                )
                                # 预算与 LLM 续跑对齐（已扣则只刷新；未扣则补扣）
                                _align = dict(_direct.get("budget") or {})
                                if not _align:
                                    _align = await sync_to_async(
                                        align_budget_after_server_direct
                                    )(
                                        runtime_task,
                                        soft_ok=_direct_ok,
                                        used_before=_used_before_direct,
                                    )
                                if _align.get("ok"):
                                    _retry_used = int(
                                        _align.get("used") or _retry_used or 0
                                    )
                                    _retry_reserved = int(
                                        _align.get("reserved")
                                        if _align.get("reserved") is not None
                                        else _retry_reserved
                                    )
                                    if int(_align.get("max") or 0) > 0:
                                        _retry_max = int(_align["max"])
                                _facts_for_pending = schedule_pending_auto_consume(
                                    _facts_for_pending,
                                    reason="server_same_turn_consume",
                                )
                                _facts_for_pending = bump_pending_auto_consume_attempt(
                                    _facts_for_pending
                                )
                                try:
                                    from orchestrator_integration.production_observability import (
                                        apply_anomaly_forced_next,
                                    )

                                    apply_anomaly_forced_next(
                                        runtime_task, alerts=[]
                                    )
                                    _facts_for_pending = dict(
                                        getattr(runtime_task, "facts", None) or {}
                                    ) or _facts_for_pending
                                except Exception:
                                    pass
                                runtime_task.facts = _facts_for_pending
                                await sync_to_async(runtime_task.save)(
                                    update_fields=["facts", "budget", "updated_at"]
                                )
                                _pending_drive_hint = pending_drive_command_hint(
                                    _facts_for_pending
                                )
                                _still_pending = bool(
                                    run_cases_pending_active(_facts_for_pending)
                                )
                                _has_budget_left = bool(
                                    _retry_max > 0
                                    and _retry_used + _retry_reserved < _retry_max
                                )
                                # 直调已成功且无 pending / 无预算：勿再丢 LLM 空转续跑
                                if _direct_ok and (
                                    not _still_pending or not _has_budget_left
                                ):
                                    _skip_pending_llm = True
                                    logger.info(
                                        "AgentLoopStreamAPI: skip pending LLM "
                                        "after direct ok still_pending=%s budget=%s/%s",
                                        _still_pending,
                                        _retry_used,
                                        _retry_max,
                                    )
                            except Exception as _pend_err:
                                logger.debug(
                                    "pending auto-consume schedule skipped: %s",
                                    _pend_err,
                                )
                        _retry_instruction = None
                        if _do_pending_consume and not _skip_pending_llm:
                            if _direct_ok and _direct_case:
                                _retry_reason = (
                                    f"服务端已直调完成 CASE_{_direct_case} 并入账，"
                                    "pending 仍有未跑用例，继续消费新队首"
                                )
                            else:
                                _retry_reason = (
                                    "pending 队列仍有未跑用例，服务端同轮硬消费队首"
                                )
                            _hint_line = (
                                f"下一调用必须：{_pending_drive_hint}。"
                                if _pending_drive_hint
                                else "下一调用必须跑队首 execute_testcase / 显式 CASE_ 绑定。"
                            )
                            _budget_line = (
                                f"当前工具预算 {_retry_used}/{_retry_max}"
                                + (
                                    f"（含预留 {_retry_reserved}）"
                                    if int(_retry_reserved or 0)
                                    else ""
                                )
                                + "；直调已计入实耗，勿重复执行已入账用例。"
                            )
                            _retry_instruction = SystemMessage(
                                id=f"pending-auto-consume-{uuid.uuid4().hex}",
                                content=(
                                    f"服务端检测到 {_retry_reason}。"
                                    "这是一次受控自动续跑：立刻执行队首用例，"
                                    "按固化 helper 流水线（平台 execute_testcase 优先；"
                                    "失败则 Playwright：detail→login→openGoodsRow/步骤→断言截图→入账）。"
                                    "禁止再 discovery / 无绑定 page.goto / knowledge_search。"
                                    f"{_hint_line}"
                                    f"{_budget_line}"
                                    "跳过已完成用例；入账成功后可同批窗口继续下一条。"
                                    "若需验证码/批准/授权，报告具体阻塞并停止烧工具。"
                                    "禁止在 pending 未清空时宣称模块回归完成。"
                                ),
                            )
                        elif _do_checkpoint_continue and not _do_remount_continue:
                            if _retry_expected > 0 and _retry_completed <= 0:
                                _retry_reason = (
                                    "业务进度仍为 0 且预算充足，缺本轮执行证据"
                                )
                            else:
                                _retry_reason = "模型提前终答但业务检查点未齐"
                            _retry_instruction = SystemMessage(
                                id=f"deferred-execution-retry-{uuid.uuid4().hex}",
                                content=(
                                    f"服务端检测到当前任务尚未完成（{_retry_reason}）。"
                                    "这是一次受控续跑：立刻用已绑定工具继续完成原用户目标与未完成检查点；"
                                    "不要要求用户重新挂载、重发、确认，或替你提供截图/执行证据。"
                                    "先核对已有执行记录/当前状态，跳过已完成动作，禁止重复提交或重复写入。"
                                    "按原授权边界执行；缺的是本轮页面/截图/工具结果，须自己调用工具采集。"
                                    "若实际工具调用失败、需要用户授权或预算耗尽，报告具体事实。"
                                    "禁止在业务检查点未齐或无本轮证据时宣称任务完成。"
                                ),
                            )
                        elif _do_remount_continue or _do_checkpoint_continue:
                            _retry_reason = "执行工具已挂载且仍有工具预算"
                            _retry_instruction = SystemMessage(
                                id=f"deferred-execution-retry-{uuid.uuid4().hex}",
                                content=(
                                    f"服务端检测到当前任务尚未完成（{_retry_reason}）。"
                                    "这是一次受控续跑：立刻用已绑定工具继续完成原用户目标与未完成检查点；"
                                    "不要要求用户重新挂载、重发、确认，或替你提供截图/执行证据。"
                                    "先核对已有执行记录/当前状态，跳过已完成动作，禁止重复提交或重复写入。"
                                    "按原授权边界执行；缺的是本轮页面/截图/工具结果，须自己调用工具采集。"
                                    "若实际工具调用失败、需要用户授权或预算耗尽，报告具体事实。"
                                    "禁止在业务检查点未齐或无本轮证据时宣称任务完成。"
                                ),
                            )
                        if _retry_instruction is None:
                            if _do_pending_consume and _skip_pending_llm:
                                try:
                                    if agent_runtime and agent_runtime.task is not None:
                                        from orchestrator_integration.runtime_progress import (
                                            progress_event,
                                        )

                                        yield create_sse_data(
                                            await sync_to_async(progress_event)(
                                                agent_runtime.task.pk
                                            )
                                        )
                                except Exception:
                                    pass
                        else:
                            try:
                                if agent_runtime and agent_runtime.task is not None:
                                    try:
                                        from orchestrator_integration.runtime_progress import (
                                            progress_event,
                                        )

                                        yield create_sse_data(
                                            await sync_to_async(progress_event)(
                                                agent_runtime.task.pk
                                            )
                                        )
                                    except Exception:
                                        pass
                                async for _retry_mode, _retry_chunk in agent.astream(
                                    {"messages": [_retry_instruction]},
                                    config=invoke_config,
                                    stream_mode=["updates"],
                                ):
                                    if should_stop(session_id):
                                        user_stopped = True
                                        clear_stop_signal(session_id)
                                        break
                                    if (
                                        _retry_mode == "updates"
                                        and isinstance(_retry_chunk, dict)
                                        and "__interrupt__" in _retry_chunk
                                    ):
                                        _interrupt_info = _retry_chunk["__interrupt__"]
                                        _interrupts = (
                                            list(_interrupt_info)
                                            if isinstance(_interrupt_info, (list, tuple))
                                            else [_interrupt_info]
                                        )
                                        _action_requests = []
                                        _interrupt_id = None
                                        for _intr in _interrupts:
                                            _interrupt_id = _interrupt_id or getattr(
                                                _intr, "id", None
                                            )
                                            _value = getattr(_intr, "value", _intr)
                                            _requests = (
                                                _value.get("action_requests", [])
                                                if isinstance(_value, dict)
                                                else getattr(_value, "action_requests", [])
                                            )
                                            for _request in _requests or []:
                                                _action_requests.append(
                                                    {
                                                        "name": (
                                                            _request.get("name", "unknown")
                                                            if isinstance(_request, dict)
                                                            else getattr(_request, "name", "unknown")
                                                        ),
                                                        "args": (
                                                            _request.get(
                                                                "arguments",
                                                                _request.get("args", {}),
                                                            )
                                                            if isinstance(_request, dict)
                                                            else getattr(
                                                                _request,
                                                                "arguments",
                                                                getattr(_request, "args", {}),
                                                            )
                                                        ),
                                                        "description": (
                                                            _request.get("description", "")
                                                            if isinstance(_request, dict)
                                                            else getattr(
                                                                _request,
                                                                "description",
                                                                "",
                                                            )
                                                        ),
                                                    }
                                                )
                                        if _action_requests:
                                            interrupt_detected = True
                                            _retry_interrupt_id = str(
                                                _interrupt_id or uuid.uuid4().hex
                                            )
                                            try:
                                                from orchestrator_integration.agent_runtime import (
                                                    park_for_approval,
                                                )

                                                if agent_runtime and agent_runtime.task:
                                                    await sync_to_async(park_for_approval)(
                                                        agent_runtime.task,
                                                        interrupt_id=_retry_interrupt_id,
                                                    )
                                            except Exception as park_err:
                                                logger.warning(
                                                    "deferred recovery approval park failed: %s",
                                                    park_err,
                                                )
                                            yield create_sse_data(
                                                {
                                                    "type": "interrupt",
                                                    "interrupt_id": _retry_interrupt_id,
                                                    "action_requests": _action_requests,
                                                    "session_id": session_id,
                                                    "thread_id": thread_id,
                                                }
                                            )
                                        break
                                if not user_stopped:
                                    current_state = await agent.aget_state(invoke_config)
                                    all_messages = (
                                        current_state.values.get("messages", [])
                                        if current_state.values
                                        else []
                                    )
                                    for _message in reversed(all_messages):
                                        if isinstance(_message, AIMessage) and not getattr(
                                            _message, "tool_calls", None
                                        ):
                                            _content = _message.content
                                            if isinstance(_content, list):
                                                _content = "".join(
                                                    c.get("text", "")
                                                    if isinstance(c, dict)
                                                    else (c if isinstance(c, str) else "")
                                                    for c in _content
                                                )
                                            _candidate = str(_content or "").strip()
                                            if _candidate:
                                                final_ai_text = _candidate
                                                break
                                    try:
                                        await sync_to_async(runtime_task.refresh_from_db)(
                                            fields=[
                                                "budget",
                                                "status",
                                                "current_stage",
                                                "facts",
                                                "public_task_id",
                                            ]
                                        )
                                    except Exception:
                                        pass
                                    _facts_after = dict(
                                        getattr(runtime_task, "facts", None) or {}
                                    )
                                    _budget_after = dict(
                                        getattr(runtime_task, "budget", None) or {}
                                    )
                                    _stage_after_continue = str(
                                        getattr(runtime_task, "current_stage", "") or ""
                                    )
                                    _biz_after_continue = int(
                                        _budget_after.get("completed_business_steps") or 0
                                    )
                                    _pid = str(
                                        getattr(runtime_task, "public_task_id", "") or ""
                                    )
                                    _pk = getattr(runtime_task, "pk", None)
                                    deferred_execution_recovered = (
                                        deferred_execution_actually_recovered(
                                            response_text=final_ai_text,
                                            task_status=str(
                                                getattr(runtime_task, "status", "") or ""
                                            ),
                                            stage_before=_stage_before_continue
                                            if "_stage_before_continue" in locals()
                                            else "",
                                            stage_after=_stage_after_continue,
                                            completed_before=_biz_before_continue
                                            if "_biz_before_continue" in locals()
                                            else 0,
                                            completed_after=_biz_after_continue,
                                            unique_blocker=_facts_after.get(
                                                "unique_blocker"
                                            )
                                            or {},
                                            last_blocker_recovery=_facts_after.get(
                                                "last_blocker_recovery"
                                            )
                                            or {},
                                        )
                                    )
                                    if deferred_execution_recovered:
                                        yield create_sse_data(
                                            {
                                                "type": "final_answer",
                                                "content": final_ai_text,
                                                "response_locale": (
                                                    _response_locale
                                                    if "_response_locale" in locals()
                                                    else "zh-CN"
                                                ),
                                            }
                                        )
                                        logger.info(
                                            "AgentLoopStreamAPI: recovered deferred execution "
                                            "public_task_id=%s task_pk=%s session_id=%s "
                                            "status=%s stage=%s→%s biz=%s→%s",
                                            _pid,
                                            _pk,
                                            session_id,
                                            getattr(runtime_task, "status", ""),
                                            _stage_before_continue
                                            if "_stage_before_continue" in locals()
                                            else "",
                                            _stage_after_continue,
                                            _biz_before_continue
                                            if "_biz_before_continue" in locals()
                                            else 0,
                                            _biz_after_continue,
                                        )
                                    else:
                                        logger.info(
                                            "AgentLoopStreamAPI: deferred execution NOT recovered "
                                            "public_task_id=%s task_pk=%s session_id=%s "
                                            "status=%s stage=%s biz=%s/%s "
                                            "(text_present=%s unique_blocker=%s)",
                                            _pid,
                                            _pk,
                                            session_id,
                                            getattr(runtime_task, "status", ""),
                                            _stage_after_continue,
                                            _biz_after_continue,
                                            int(
                                                _budget_after.get(
                                                    "expected_business_steps"
                                                )
                                                or 0
                                            ),
                                            bool(final_ai_text),
                                            (
                                                (_facts_after.get("unique_blocker") or {})
                                                .get("blocker_code")
                                                or ""
                                            ),
                                        )
                            except Exception as retry_err:
                                logger.warning(
                                    "AgentLoopStreamAPI: deferred execution continuation failed session=%s: %s",
                                    session_id,
                                    retry_err,
                                    exc_info=True,
                                )
                            finally:
                                if not interrupt_detected:
                                    try:
                                        await agent.aupdate_state(
                                            invoke_config,
                                            {"messages": [RemoveMessage(id=_retry_instruction.id)]},
                                        )
                                    except Exception as cleanup_err:
                                        logger.warning(
                                            "AgentLoopStreamAPI: failed to remove internal continuation instruction: %s",
                                            cleanup_err,
                                        )

                # 只读列表：模型若停在 Skill 说明或提前终答，服务端继续查出列表/总数。
                if (
                    not user_stopped
                    and not interrupt_detected
                    and executor_mounted
                    and runtime_task is not None
                ):
                    try:
                        from orchestrator_integration.readonly_list_continue import (
                            format_readonly_history_reply,
                            format_readonly_list_reply,
                            format_readonly_modules_list_reply,
                            format_readonly_modules_reply,
                            format_readonly_query_reply,
                            readonly_detail_unfinished,
                            readonly_list_unfinished,
                            readonly_history_unfinished,
                            readonly_modules_unfinished,
                            try_server_readonly_case_details,
                            try_server_readonly_case_list,
                            try_server_readonly_history,
                            try_server_readonly_modules,
                        )

                        await sync_to_async(runtime_task.refresh_from_db)(
                            fields=["facts", "budget", "status", "current_stage", "auth_scope"]
                        )
                        def _invoke_readonly_list_tool(sk: str, cmd: str) -> str:
                            for _t in tools or []:
                                if getattr(_t, "name", "") != "execute_skill_script":
                                    continue
                                try:
                                    return _t.invoke(
                                        {
                                            "skill_name": sk,
                                            "command": cmd,
                                            "user_confirmed": False,
                                        }
                                    )
                                except TypeError:
                                    return _t.invoke(
                                        {"skill_name": sk, "command": cmd}
                                    )
                                except Exception as _inv_err:
                                    return f"status=error message={_inv_err}"
                            return ""

                        if readonly_history_unfinished(runtime_task):
                            _hist = await sync_to_async(
                                try_server_readonly_history
                            )(
                                runtime_task,
                                invoke_tool=_invoke_readonly_list_tool,
                            )
                            await sync_to_async(runtime_task.refresh_from_db)(
                                fields=[
                                    "facts",
                                    "budget",
                                    "status",
                                    "current_stage",
                                    "public_task_id",
                                ]
                            )
                            if _hist.get("ok"):
                                deferred_execution_recovered = True
                                checkpoint_continue_attempted = True
                                final_ai_text = format_readonly_history_reply(
                                    runtime_task
                                )
                            else:
                                logger.info(
                                    "AgentLoopStreamAPI: server readonly history skipped "
                                    "public_task_id=%s reason=%s",
                                    getattr(runtime_task, "public_task_id", ""),
                                    _hist.get("reason") or "",
                                )
                        if readonly_modules_unfinished(runtime_task):
                            _modules = await sync_to_async(
                                try_server_readonly_modules
                            )(
                                runtime_task,
                                invoke_tool=_invoke_readonly_list_tool,
                            )
                            await sync_to_async(runtime_task.refresh_from_db)(
                                fields=[
                                    "facts",
                                    "budget",
                                    "status",
                                    "current_stage",
                                    "public_task_id",
                                ]
                            )
                            if _modules.get("ok"):
                                deferred_execution_recovered = True
                                checkpoint_continue_attempted = True
                                _goal_now = (
                                    (runtime_task.facts or {}).get("task_goal")
                                    if isinstance(runtime_task.facts, dict)
                                    else {}
                                ) or {}
                                if str(_goal_now.get("readonly_scope") or "") == "modules":
                                    final_ai_text = format_readonly_modules_reply(
                                        runtime_task
                                    )
                                logger.info(
                                    "AgentLoopStreamAPI: server readonly modules ok "
                                    "public_task_id=%s",
                                    getattr(runtime_task, "public_task_id", ""),
                                )
                            else:
                                logger.info(
                                    "AgentLoopStreamAPI: server readonly modules skipped "
                                    "public_task_id=%s reason=%s",
                                    getattr(runtime_task, "public_task_id", ""),
                                    _modules.get("reason") or "",
                                )
                        if readonly_list_unfinished(runtime_task):
                            _listed = await sync_to_async(
                                try_server_readonly_case_list
                            )(
                                runtime_task,
                                invoke_tool=_invoke_readonly_list_tool,
                            )
                            await sync_to_async(runtime_task.refresh_from_db)(
                                fields=[
                                    "facts",
                                    "budget",
                                    "status",
                                    "current_stage",
                                    "public_task_id",
                                ]
                            )
                            if _listed.get("ok"):
                                deferred_execution_recovered = True
                                checkpoint_continue_attempted = True
                                _goal_now = (
                                    (runtime_task.facts or {}).get("task_goal")
                                    if isinstance(runtime_task.facts, dict)
                                    else {}
                                ) or {}
                                _scope_now = str(_goal_now.get("readonly_scope") or "")
                                if _scope_now == "modules_list":
                                    final_ai_text = format_readonly_modules_list_reply(
                                        runtime_task
                                    )
                                elif _scope_now in {"list_detail", "modules_detail", "three_step"}:
                                    final_ai_text = format_readonly_query_reply(
                                        runtime_task
                                    )
                                else:
                                    final_ai_text = format_readonly_list_reply(
                                        runtime_task
                                    )
                                logger.info(
                                    "AgentLoopStreamAPI: server readonly list ok "
                                    "public_task_id=%s module_id=%s",
                                    getattr(runtime_task, "public_task_id", ""),
                                    _listed.get("module_id"),
                                )
                            else:
                                logger.info(
                                    "AgentLoopStreamAPI: server readonly list skipped "
                                    "public_task_id=%s reason=%s",
                                    getattr(runtime_task, "public_task_id", ""),
                                    _listed.get("reason") or "",
                                )
                    except Exception as _ro_list_err:
                        logger.warning(
                            "AgentLoopStreamAPI: server readonly list failed session=%s: %s",
                            session_id,
                            _ro_list_err,
                            exc_info=True,
                        )
                    try:
                        await sync_to_async(runtime_task.refresh_from_db)(
                            fields=["facts", "budget", "status", "current_stage", "auth_scope"]
                        )
                        if readonly_detail_unfinished(runtime_task):
                            _detailed = await sync_to_async(
                                try_server_readonly_case_details
                            )(
                                runtime_task,
                                invoke_tool=_invoke_readonly_list_tool,
                            )
                            if _detailed.get("ok") or _detailed.get("commands"):
                                deferred_execution_recovered = True
                                checkpoint_continue_attempted = True
                                if _detailed.get("ok"):
                                    final_ai_text = format_readonly_query_reply(
                                        runtime_task
                                    )
                                logger.info(
                                    "AgentLoopStreamAPI: server readonly detail continue "
                                    "public_task_id=%s commands=%s",
                                    getattr(runtime_task, "public_task_id", ""),
                                    len(_detailed.get("commands") or []),
                                )
                    except Exception as _ro_detail_err:
                        logger.warning(
                            "AgentLoopStreamAPI: server readonly detail failed session=%s: %s",
                            session_id,
                            _ro_detail_err,
                            exc_info=True,
                        )

                final_response_corrected = False
                _preserve_kb_answer = False
                original_final_ai_text = final_ai_text
                from orchestrator_integration.final_response_policy import (
                    should_correct_executor_deferral,
                    executor_deferral_match,
                )
                if (
                    should_correct_executor_deferral(
                        final_ai_text, pure_knowledge_qa=_pure_kb_turn
                    )
                    and not deferred_execution_recovered
                ):
                    final_response_corrected = True
                    final_ai_text = correction_for_executor_deferral(
                        executor_mounted=executor_mounted
                    )
                    await _persist_corrected_final_message(
                        agent,
                        invoke_config,
                        original_final_ai_text,
                        final_ai_text,
                        "AgentLoopStreamAPI",
                    )
                    # final_answer replaces the provisional streamed text in the UI.
                    yield create_sse_data(
                        {
                            "type": "final_answer",
                            "content": final_ai_text,
                            "response_locale": (
                                _response_locale
                                if "_response_locale" in locals()
                                else "zh-CN"
                            ),
                        }
                    )
                    logger.warning(
                        "AgentLoopStreamAPI: suppressed executor-remount deferral mounted=%s session=%s match=%r",
                        executor_mounted,
                        session_id,
                        executor_deferral_match(original_final_ai_text),
                    )

                # AI 自动总结会话标题
                if chat_session.title.startswith("新对话") and "llm" in locals() and llm:
                    try:
                        scheduled = schedule_auto_summarize_session_title(
                            llm,
                            chat_session,
                            user_message,
                        )
                        if scheduled:
                            logger.info(f"AgentLoopStreamAPI: Scheduled title auto-summarization for session {session_id}")
                    except Exception as summarize_err:
                        logger.error(f"AgentLoopStreamAPI: Failed to auto-summarize title: {summarize_err}", exc_info=True)

                # 同用户同知识库：本轮若实际查库且产出实质回答，写入答案缓存
                if (
                    not user_stopped
                    and not interrupt_detected
                    and knowledge_base_id
                    and use_knowledge_base
                    and _should_record_qa_cache
                    and not _kb_cache_hit
                    and not final_response_corrected
                ):
                    try:
                        from orchestrator_integration.qa_answer_cache import (
                            extract_sources_from_answer,
                            record_kb_qa_answer,
                        )

                        if final_ai_text:
                            await sync_to_async(record_kb_qa_answer)(
                                request.user.id,
                                knowledge_base_id,
                                _prefetch_query or user_message,
                                final_ai_text,
                                project_id=int(project_id) if project_id else None,
                                sources=extract_sources_from_answer(final_ai_text),
                            )
                    except Exception as cache_err:
                        logger.warning(
                            "AgentLoopStreamAPI: 写入 QA 缓存失败: %s", cache_err
                        )

                # FR03.2：强制验收经 finalize 模块（阶段推进 + AgentRuntime.accept）
                acceptance = None
                if (
                    not user_stopped
                    and not interrupt_detected
                    and "task_commission" in locals()
                    and task_commission is not None
                ):
                    try:
                        from orchestrator_integration.agent_loop_finalize import (
                            RuntimeSession,
                            finalize_task_acceptance,
                        )

                        sess = runtime_session
                        if sess is None and "agent_runtime" in locals() and agent_runtime:
                            sess = RuntimeSession(
                                runtime=agent_runtime,
                                commission=task_commission,
                                stage_specs=_stage_specs
                                if "_stage_specs" in locals()
                                else [],
                                auth_scope={},
                            )
                        if sess is not None:
                            sess.commission = task_commission
                            sess.final_response = final_ai_text or original_final_ai_text
                            sess.model_final_raw = original_final_ai_text
                            sess.executor_mounted = executor_mounted
                            sess.pure_knowledge_qa = _pure_kb_turn
                            acceptance, fin_events = await sync_to_async(
                                finalize_task_acceptance
                            )(sess)
                            published_terminal_events = set()
                            for fe in fin_events:
                                if isinstance(fe, dict) and fe.get("type") in {
                                    "task_completed",
                                    "task_blocked",
                                }:
                                    published_terminal_events.add(str(fe.get("type")))
                                    if fe.get("event_id"):
                                        published_terminal_events.add(
                                            str(fe.get("event_id"))
                                        )
                                yield create_sse_data(fe)
                    except Exception as acc_err:
                        logger.warning(
                            "AgentLoopStreamAPI: runtime acceptance failed: %s",
                            acc_err,
                        )

                # 第 1 阶段：流结束强制状态闭环，禁止悬挂 running
                closure_result = None
                _closure_task = None
                try:
                    if agent_runtime and agent_runtime.task is not None:
                        _closure_task = agent_runtime.task
                    elif runtime_task is not None:
                        _closure_task = runtime_task
                except Exception:
                    _closure_task = None
                if _closure_task is not None:
                    try:
                        from orchestrator_integration.task_state_closure import (
                            close_task_after_stream,
                        )
                        from orchestrator_integration.runtime_progress import (
                            progress_event,
                        )

                        _auto_ok = bool(deferred_execution_recovered)
                        _auto_attempted = bool(deferred_execution_recovered) or bool(
                            checkpoint_continue_attempted
                            if "checkpoint_continue_attempted" in locals()
                            else False
                        ) or (
                            bool(executor_mounted)
                            and requests_user_to_remount_executor(
                                original_final_ai_text or ""
                            )
                        )
                        # 把本轮实质终答带入闭环，供 kb_qa 知识命中交付判定
                        _acc_for_close = (
                            dict(acceptance)
                            if isinstance(acceptance, dict)
                            else {}
                        )
                        _reply_for_close = str(
                            original_final_ai_text or final_ai_text or ""
                        ).strip()
                        if _reply_for_close:
                            _acc_for_close.setdefault(
                                "final_report", _reply_for_close[:8000]
                            )
                            _acc_for_close.setdefault(
                                "summary", _reply_for_close[:800]
                            )
                        closure_result = await sync_to_async(close_task_after_stream)(
                            _closure_task,
                            user_stopped=bool(user_stopped),
                            interrupt_detected=bool(interrupt_detected),
                            acceptance=_acc_for_close or acceptance,
                            auto_continue_attempted=_auto_attempted,
                            auto_continue_succeeded=_auto_ok,
                            lease_owner=(
                                str(getattr(agent_runtime, "lease_owner", "") or "")
                                if agent_runtime is not None
                                else ""
                            ),
                        )
                        if closure_result.get("acceptance"):
                            acceptance = closure_result["acceptance"]
                        try:
                            await sync_to_async(_closure_task.refresh_from_db)()
                        except Exception:
                            pass
                        # 已 blocked 但 closure 未带回 acceptance：回填任务卡，避免跳过纠偏
                        if (
                            str((closure_result or {}).get("status") or "")
                            == "blocked"
                            or str(getattr(_closure_task, "status", "") or "")
                            == "blocked"
                        ) and not (
                            isinstance(acceptance, dict) and acceptance
                        ):
                            acceptance = dict(
                                getattr(_closure_task, "acceptance", None) or {}
                            )
                        try:
                            yield create_sse_data(
                                await sync_to_async(progress_event)(_closure_task.pk)
                            )
                        except Exception:
                            pass
                        _c_status = str(closure_result.get("status") or "")
                        _c_tid = getattr(_closure_task, "public_task_id", "") or str(
                            getattr(_closure_task, "id", "")
                        )
                        # 先纠偏终答再推 task_blocked，避免 UI 先固化错误「预算门控」文案
                        if (
                            _c_status == "blocked"
                            and not user_stopped
                            and (not interrupt_detected or unique_block_halt)
                        ):
                            _kept_kb_qa_answer = False
                            try:
                                from orchestrator_integration.execution_loop_control import (
                                    clear_optional_kb_qa_skill_auth_block,
                                    is_dismissible_kb_qa_skill_auth_block,
                                    mark_kb_qa_budget_complete,
                                    should_complete_kb_qa_from_knowledge,
                                    task_has_knowledge_hits,
                                    task_has_live_browser_execution,
                                )

                                _orig_reply = str(
                                    original_final_ai_text or ""
                                ).strip()
                                _blocker_code = str(
                                    (
                                        (
                                            getattr(_closure_task, "facts", None)
                                            or {}
                                        ).get("unique_blocker")
                                        or {}
                                    ).get("blocker_code")
                                    or (
                                        acceptance.get("unique_blocker_code")
                                        if isinstance(acceptance, dict)
                                        else ""
                                    )
                                    or ""
                                )
                                _can_deliver_kb = (
                                    not task_has_live_browser_execution(
                                        _closure_task
                                    )
                                    and bool(_orig_reply)
                                    and (
                                    bool(
                                        (closure_result or {}).get(
                                            "kb_qa_skill_auth_dismissed"
                                        )
                                    )
                                    or bool(
                                        (closure_result or {}).get(
                                            "kb_qa_from_knowledge"
                                        )
                                    )
                                    or is_dismissible_kb_qa_skill_auth_block(
                                        _closure_task
                                    )
                                    or should_complete_kb_qa_from_knowledge(
                                        _closure_task,
                                        response_text=_orig_reply,
                                    )
                                    or (
                                        # 空 blocker + 有命中/长终答：勿用空洞事实阻塞覆盖问答
                                        not _blocker_code
                                        and len(_orig_reply) >= 40
                                        and (
                                            task_has_knowledge_hits(_closure_task)
                                            or str(
                                                (
                                                    getattr(
                                                        _closure_task, "facts", None
                                                    )
                                                    or {}
                                                ).get("zone_id")
                                                or ""
                                            )
                                            == "kb_qa"
                                        )
                                    )
                                )
                                )
                                if _can_deliver_kb:
                                    _dismiss2 = await sync_to_async(
                                        clear_optional_kb_qa_skill_auth_block
                                    )(_closure_task)
                                    await sync_to_async(mark_kb_qa_budget_complete)(
                                        _closure_task
                                    )
                                    final_ai_text = original_final_ai_text
                                    _kept_kb_qa_answer = True
                                    logger.info(
                                        "AgentLoopStreamAPI: keep KB QA answer "
                                        "session=%s dismissed=%s blocker=%s",
                                        session_id,
                                        bool(_dismiss2.get("cleared")),
                                        _blocker_code or "-",
                                    )
                                    try:
                                        closure_result = await sync_to_async(
                                            close_task_after_stream
                                        )(
                                            _closure_task,
                                            user_stopped=False,
                                            interrupt_detected=False,
                                            acceptance={
                                                "ok": True,
                                                "final_report": _orig_reply[
                                                    :8000
                                                ],
                                                "kb_qa_delivered": True,
                                            },
                                            auto_continue_attempted=_auto_attempted,
                                            auto_continue_succeeded=True,
                                            lease_owner=(
                                                str(getattr(agent_runtime, "lease_owner", "") or "")
                                                if agent_runtime is not None
                                                else ""
                                            ),
                                        )
                                        _c_status = str(
                                            (closure_result or {}).get("status")
                                            or ""
                                        )
                                        if closure_result.get("acceptance"):
                                            acceptance = closure_result[
                                                "acceptance"
                                            ]
                                    except Exception:
                                        pass
                            except Exception as _kb_keep_err:
                                logger.debug(
                                    "kb_qa keep-answer path skipped: %s",
                                    _kb_keep_err,
                                )
                            if not _kept_kb_qa_answer:
                                try:
                                    from orchestrator_integration.final_response_policy import (
                                        factual_blocked_reply_from_task,
                                    )

                                    _reply_facts = dict(
                                        getattr(_closure_task, "facts", None) or {}
                                    )
                                    _reply_acc = (
                                        acceptance if isinstance(acceptance, dict) else {}
                                    )
                                    _reply_code = (
                                        (
                                            _reply_facts.get("unique_blocker") or {}
                                        ).get("blocker_code")
                                        or _reply_acc.get("unique_blocker_code")
                                        or _reply_acc.get("root_cause")
                                        or _reply_acc.get("primary_blocker")
                                        or ""
                                    )
                                    if (
                                        _reply_code == "business_steps_incomplete"
                                        and len(str(original_final_ai_text or "").strip()) >= 40
                                    ):
                                        try:
                                            from orchestrator_integration.execution_loop_control import (
                                                resolve_task_zone,
                                            )

                                            _preserve_kb_answer = (
                                                resolve_task_zone(_closure_task)
                                                == "kb_qa"
                                            )
                                        except Exception:
                                            _preserve_kb_answer = (
                                                str(
                                                    _reply_facts.get("zone_id")
                                                    or _reply_facts.get("skill_zone")
                                                    or ""
                                                ).strip()
                                                == "kb_qa"
                                            )

                                    if _preserve_kb_answer:
                                        # A synthetic 0/1 business checkpoint must not
                                        # replace a valid KB answer with a generic block
                                        # message. The task card/event still reports the
                                        # blocked business state separately.
                                        final_ai_text = original_final_ai_text
                                        logger.warning(
                                            "AgentLoopStreamAPI: preserved KB answer; "
                                            "business task remains blocked session=%s code=%s",
                                            session_id,
                                            _reply_code,
                                        )
                                    elif (
                                        not _reply_code
                                        and str(
                                            _reply_facts.get("business_check_status")
                                            or ""
                                        )
                                        == "passed"
                                    ):
                                        logger.warning(
                                            "AgentLoopStreamAPI: skip nameless block "
                                            "reply session=%s business_check=passed",
                                            session_id,
                                        )
                                    elif not final_response_corrected:
                                        final_response_corrected = True
                                        final_ai_text = factual_blocked_reply_from_task(
                                            _closure_task
                                        )
                                        await _persist_corrected_final_message(
                                            agent,
                                            invoke_config,
                                            original_final_ai_text,
                                            final_ai_text,
                                            "AgentLoopStreamAPI",
                                        )
                                        if _closure_task is not None and final_ai_text:
                                            try:
                                                from orchestrator_integration.agent_runtime import (
                                                    commit_user_delivery,
                                                )

                                                await sync_to_async(commit_user_delivery)(
                                                    _closure_task,
                                                    str(final_ai_text)[:8000],
                                                    model_final_raw=str(
                                                        original_final_ai_text or ""
                                                    ),
                                                )
                                                await sync_to_async(
                                                    _closure_task.refresh_from_db
                                                )()
                                            except Exception as _corr_commit_err:
                                                logger.debug(
                                                    "corrected delivery persist skipped: %s",
                                                    _corr_commit_err,
                                                )
                                        yield create_sse_data(
                                            {
                                                "type": "final_answer",
                                                "content": final_ai_text,
                                                "response_locale": (
                                                    _response_locale
                                                    if "_response_locale" in locals()
                                                    else "zh-CN"
                                                ),
                                                "message_kind": "final",
                                            }
                                        )
                                        logger.warning(
                                            "AgentLoopStreamAPI: forced factual block reply "
                                            "session=%s code=%s",
                                            session_id,
                                            _reply_code or "blocked_without_code",
                                        )
                                except Exception as _fact_err:
                                    logger.warning(
                                        "AgentLoopStreamAPI: factual block reply failed: %s",
                                        _fact_err,
                                    )
                        if _c_status in {"blocked", "completed"}:
                            already = set()
                            if "published_terminal_events" in locals():
                                already = set(published_terminal_events or [])
                            event_type = (
                                "task_completed"
                                if _c_status == "completed"
                                else "task_blocked"
                            )
                            persisted_event = None
                            try:
                                from orchestrator_integration.models import TaskEvent

                                if _closure_task is not None:
                                    persisted_event = await sync_to_async(
                                        lambda: TaskEvent.objects.filter(
                                            task_id=_closure_task.pk,
                                            event_type=event_type,
                                        )
                                        .order_by("-sequence")
                                        .first()
                                    )()
                            except Exception:
                                persisted_event = None
                            event_id = str(
                                getattr(persisted_event, "event_id", "") or ""
                            )
                            already_sent = event_type in already or (
                                bool(event_id) and event_id in already
                            )
                            if not already_sent and persisted_event is not None:
                                payload = {
                                    "type": event_type,
                                    "task_id": _c_tid,
                                    "status": _c_status,
                                    "acceptance": acceptance,
                                    "closure": closure_result,
                                    "event_id": persisted_event.event_id,
                                    "sequence": persisted_event.sequence,
                                    "final_response": str(
                                        getattr(_closure_task, "final_response", "")
                                        or ""
                                    ),
                                }
                                yield create_sse_data(payload)
                        elif _c_status == "waiting_approval":
                            yield create_sse_data(
                                {
                                    "type": "task_status",
                                    "task_id": _c_tid,
                                    "status": "waiting_approval",
                                    "closure": closure_result,
                                }
                            )
                    except Exception as closure_err:
                        logger.warning(
                            "AgentLoopStreamAPI: task state closure failed: %s",
                            closure_err,
                            exc_info=True,
                        )
                        # 闭环失败仍强制 blocked，避免对话结束任务卡悬挂
                        try:
                            from orchestrator_integration.task_state_closure import (
                                close_task_after_stream as _close_retry,
                            )

                            if _closure_task is not None:
                                closure_result = await sync_to_async(_close_retry)(
                                    _closure_task,
                                    tool_error=True,
                                    executor_crashed=True,
                                    lease_owner=(
                                        str(getattr(agent_runtime, "lease_owner", "") or "")
                                        if agent_runtime is not None
                                        else ""
                                    ),
                                    acceptance={
                                        "ok": False,
                                        "reasons": [
                                            f"流结束闭环异常: {closure_err}"
                                        ],
                                        "root_cause": "stream_ended_without_terminal",
                                        "recovery": (
                                            "发送「继续」完成剩余检查点；"
                                            "系统将保留原任务进度与授权。"
                                        ),
                                    },
                                )
                                if str(
                                    (closure_result or {}).get("status") or ""
                                ) == "blocked":
                                    yield create_sse_data(
                                        {
                                            "type": "task_blocked",
                                            "task_id": getattr(
                                                _closure_task, "public_task_id", ""
                                            )
                                            or str(
                                                getattr(_closure_task, "id", "")
                                            ),
                                            "status": "blocked",
                                            "closure": closure_result,
                                            "message_kind": "final",
                                        }
                                    )
                        except Exception as _retry_err:
                            logger.error(
                                "AgentLoopStreamAPI: closure retry failed: %s",
                                _retry_err,
                                exc_info=True,
                            )

                # 证据门禁失败 / 未验证交付 / 台账冲突：纠偏终答
                if (
                    not user_stopped
                    and (not interrupt_detected or unique_block_halt)
                    and not final_response_corrected
                ):
                    try:
                        from orchestrator_integration.final_response_policy import (
                            correction_for_ledger_conflict,
                            correction_for_unverified_delivery,
                            detect_final_reply_ledger_conflicts,
                            factual_blocked_reply_from_task,
                            should_correct_ledger_conflict,
                            should_correct_unverified_delivery,
                        )
                        from orchestrator_integration.task_state_closure import (
                            budget_snapshot as _budget_snap_for_corr,
                        )

                        _biz_snap = (
                            _budget_snap_for_corr(_closure_task)
                            if _closure_task is not None
                            else {}
                        )
                        _corr_used = int(_biz_snap.get("used_tool_actions") or 0)
                        _corr_max = int(_biz_snap.get("max_tool_actions") or 0)
                        _corr_budget_left = (
                            _corr_max <= 0 or _corr_used < _corr_max
                        )
                        _acc_dict = (
                            acceptance if isinstance(acceptance, dict) else {}
                        )
                        _facts_corr = (
                            dict(getattr(_closure_task, "facts", None) or {})
                            if _closure_task is not None
                            else {}
                        )
                        _conflicts = detect_final_reply_ledger_conflicts(
                            final_ai_text or "",
                            facts=_facts_corr,
                            budget=_biz_snap,
                        )
                        if _conflicts or should_correct_ledger_conflict(
                            final_ai_text or "",
                            facts=_facts_corr,
                            budget=_biz_snap,
                        ):
                            final_response_corrected = True
                            # 先纠正卡片台账（去掉未确认总数等），再生成纠偏终答
                            try:
                                from orchestrator_integration.execute_flow_guard import (
                                    reconcile_card_facts_for_consistency,
                                )

                                if _closure_task is not None:
                                    _facts_corr = reconcile_card_facts_for_consistency(
                                        _facts_corr
                                    )
                                    _closure_task.facts = _facts_corr
                                    try:
                                        type(_closure_task).objects.filter(
                                            pk=_closure_task.pk
                                        ).update(facts=_facts_corr)
                                    except Exception:
                                        pass
                            except Exception:
                                pass
                            final_ai_text = correction_for_ledger_conflict(
                                conflicts=_conflicts,
                                facts=_facts_corr,
                                budget=_biz_snap,
                                current_stage=str(
                                    getattr(_closure_task, "current_stage", "")
                                    if _closure_task is not None
                                    else ""
                                ),
                            )
                            # 冲突时强制未通过 blocked，避免「等待确认」假象
                            try:
                                from orchestrator_integration.execution_loop_control import (
                                    apply_loop_block as _alb_conflict,
                                )

                                if _closure_task is not None:
                                    _alb_conflict(
                                        _closure_task,
                                        {
                                            "block": True,
                                            "blocker_code": "report_consistency_conflict",
                                            "wait_kind": "report_consistency_conflict",
                                            "reasons": list(_conflicts)[:5]
                                            or ["最终回复与台账冲突"],
                                            "recovery": (
                                                "以纠正后的任务卡与工具台账为准；"
                                                "截断列表/模块可在阻塞态继续补证后发送「继续」。"
                                            ),
                                            "acceptance": {
                                                "ok": False,
                                                "root_cause": (
                                                    "report_consistency_conflict"
                                                ),
                                                "reasons": list(_conflicts)[:5],
                                            },
                                        },
                                    )
                                    acceptance = dict(
                                        getattr(_closure_task, "acceptance", None)
                                        or acceptance
                                        or {}
                                    )
                                    acceptance["ok"] = False
                            except Exception:
                                pass
                            await _persist_corrected_final_message(
                                agent,
                                invoke_config,
                                original_final_ai_text,
                                final_ai_text,
                                "AgentLoopStreamAPI",
                            )
                        elif (
                            _closure_task is not None
                            and str(
                                getattr(_closure_task, "status", "") or ""
                            ) == "blocked"
                            and not _preserve_kb_answer
                        ):
                            final_response_corrected = True
                            final_ai_text = factual_blocked_reply_from_task(
                                _closure_task
                            )
                            await _persist_corrected_final_message(
                                agent,
                                invoke_config,
                                original_final_ai_text,
                                final_ai_text,
                                "AgentLoopStreamAPI",
                            )
                        elif acceptance is not None and should_correct_unverified_delivery(
                            response_text=final_ai_text,
                            acceptance=_acc_dict,
                            completed_business_steps=int(
                                _biz_snap.get("completed_business_steps") or 0
                            ),
                            expected_business_steps=int(
                                _biz_snap.get("expected_business_steps") or 0
                            ),
                        ):
                            final_response_corrected = True
                            final_ai_text = correction_for_unverified_delivery(
                                acceptance=_acc_dict,
                                completed_business_steps=int(
                                    _biz_snap.get("completed_business_steps") or 0
                                ),
                                expected_business_steps=int(
                                    _biz_snap.get("expected_business_steps") or 0
                                ),
                                executor_mounted=bool(executor_mounted),
                                budget_remaining=_corr_budget_left,
                            )
                            await _persist_corrected_final_message(
                                agent,
                                invoke_config,
                                original_final_ai_text,
                                final_ai_text,
                                "AgentLoopStreamAPI",
                            )
                        if final_response_corrected and final_ai_text:
                            if (
                                "_closure_task" in locals()
                                and _closure_task is not None
                            ):
                                try:
                                    from orchestrator_integration.agent_runtime import (
                                        commit_user_delivery,
                                    )

                                    await sync_to_async(commit_user_delivery)(
                                        _closure_task,
                                        str(final_ai_text)[:8000],
                                        model_final_raw=str(
                                            original_final_ai_text or ""
                                        ),
                                    )
                                    await sync_to_async(
                                        _closure_task.refresh_from_db
                                    )()
                                except Exception as _corr_commit_err:
                                    logger.debug(
                                        "corrected delivery persist skipped: %s",
                                        _corr_commit_err,
                                    )
                            yield create_sse_data(
                                {
                                    "type": "final_answer",
                                    "content": final_ai_text,
                                    "response_locale": (
                                        _response_locale
                                        if "_response_locale" in locals()
                                        else "zh-CN"
                                    ),
                                    "message_kind": "final",
                                }
                            )
                            logger.warning(
                                "AgentLoopStreamAPI: corrected final reply "
                                "session=%s",
                                session_id,
                            )
                    except Exception as _ev_corr_err:
                        logger.debug(
                            "unverified delivery correction skipped: %s",
                            _ev_corr_err,
                        )

                # 有任务时：验收/闭环确定后再发权威 final_answer（与任务卡同源）
                # 流式 token 仅为 progress 预览；未验收完成则标阶段性结果
                if (
                    not user_stopped
                    and (not interrupt_detected or unique_block_halt)
                    and not final_response_corrected
                    and "task_commission" in locals()
                    and task_commission is not None
                    and final_ai_text
                ):
                    try:
                        from orchestrator_integration.final_response_policy import (
                            acceptance_delivery_ready,
                            mark_interim_result_reply,
                        )

                        _deliv_status = ""
                        if closure_result and isinstance(closure_result, dict):
                            _deliv_status = str(closure_result.get("status") or "")
                        if not _deliv_status and _closure_task is not None:
                            _deliv_status = str(
                                getattr(_closure_task, "status", "") or ""
                            )
                        _acc_for_deliv = (
                            acceptance if isinstance(acceptance, dict) else {}
                        )
                        _ready = acceptance_delivery_ready(
                            acceptance=_acc_for_deliv,
                            task_status=_deliv_status,
                        )
                        _delivery_text = final_ai_text
                        _delivery_kind = "final"
                        if not _ready:
                            _delivery_text = mark_interim_result_reply(
                                final_ai_text,
                                reason=str(
                                    _acc_for_deliv.get("unique_blocker_code")
                                    or _acc_for_deliv.get("root_cause")
                                    or _deliv_status
                                    or "acceptance_pending"
                                ),
                            )
                            _delivery_kind = "progress"
                            final_ai_text = _delivery_text
                        # 附带结构化摘要，便于任务卡与终答对齐
                        _struct_payload = {}
                        try:
                            if _closure_task is not None:
                                _facts_d = dict(
                                    getattr(_closure_task, "facts", None) or {}
                                )
                                _sr = _facts_d.get("structured_results") or {}
                                if isinstance(_sr, dict) and _sr:
                                    _struct_payload = {
                                        k: _sr.get(k)
                                        for k in (
                                            "total",
                                            "case_count",
                                            "module_count",
                                            "checkpoint_total",
                                            "checkpoint_passed",
                                            "modules_operation_id",
                                            "list_operation_id",
                                            "target_module_id",
                                            "target_module_name",
                                        )
                                        if _sr.get(k) is not None
                                    }
                        except Exception:
                            _struct_payload = {}
                        if _closure_task is not None and _delivery_text:
                            try:
                                raw_model = str(
                                    original_final_ai_text
                                    if "original_final_ai_text" in locals()
                                    else ""
                                )
                                facts_final = dict(
                                    getattr(_closure_task, "facts", None) or {}
                                )
                                if raw_model:
                                    facts_final["model_final_raw"] = raw_model[:8000]
                                from orchestrator_integration.agent_runtime import (
                                    commit_user_delivery,
                                )

                                await sync_to_async(commit_user_delivery)(
                                    _closure_task,
                                    str(_delivery_text)[:8000],
                                    model_final_raw=raw_model,
                                )
                            except Exception as _final_persist_err:
                                logger.debug(
                                    "persist final_response skipped: %s",
                                    _final_persist_err,
                                )
                        yield create_sse_data(
                            {
                                "type": "final_answer",
                                "content": _delivery_text,
                                "response_locale": (
                                    _response_locale
                                    if "_response_locale" in locals()
                                    else "zh-CN"
                                ),
                                "message_kind": _delivery_kind,
                                "delivery_ready": bool(_ready),
                                "task_status": _deliv_status,
                                "acceptance": _acc_for_deliv or None,
                                "structured_results": _struct_payload or None,
                            }
                        )
                    except Exception as _deliv_err:
                        logger.warning(
                            "AgentLoopStreamAPI: post-acceptance delivery failed: %s",
                            _deliv_err,
                        )

                if user_stopped:
                    # RC09/RC10：传输结束 ≠ 业务成功；取消保持 cancelled/cancelling
                    _stop_status = "stopped"
                    try:
                        if agent_runtime and agent_runtime.task is not None:
                            _ts = str(
                                getattr(agent_runtime.task, "status", "") or ""
                            )
                            if _ts in {"cancelled", "cancelling"}:
                                _stop_status = _ts
                    except Exception:
                        pass
                    yield create_sse_data(
                        {
                            "type": "complete",
                            "status": _stop_status,
                            "task_status": _stop_status,
                            "message_kind": "final",
                            "steps": step_count,
                        }
                    )
                elif interrupt_detected and not unique_block_halt:
                    _cap_done = None
                    try:
                        _cap_task = None
                        if agent_runtime and agent_runtime.task is not None:
                            _cap_task = agent_runtime.task
                        elif runtime_task is not None:
                            _cap_task = runtime_task
                        if _cap_task is not None:
                            await sync_to_async(_cap_task.refresh_from_db)()
                            _cap_facts = dict(getattr(_cap_task, "facts", None) or {})
                            if (
                                _cap_facts.get("captcha_wait")
                                or str(
                                    (_cap_facts.get("unique_blocker") or {}).get(
                                        "blocker_code"
                                    )
                                    or ""
                                )
                                == "waiting_user_captcha"
                            ):
                                from orchestrator_integration.execution_evidence import (
                                    captcha_pause_event as _cpe_end,
                                )

                                _cap_done = _cpe_end(_cap_task)
                                if not _captcha_announced:
                                    yield create_sse_data(_cap_done)
                                if not _captcha_announced and _cap_done.get("message"):
                                    yield create_sse_data(
                                        {
                                            "type": "stream",
                                            "data": _cap_done.get("message") or "",
                                            "message_kind": "final",
                                            "image_data_url": _cap_done.get(
                                                "image_data_url"
                                            )
                                            or "",
                                            "task_id": _cap_done.get("task_id") or "",
                                            "session_id": _cap_done.get("session_id")
                                            or session_id,
                                            "attachments": _cap_done.get("attachments")
                                            or [],
                                        }
                                    )
                    except Exception:
                        logger.debug("captcha early return attach skipped", exc_info=True)
                    logger.info(
                        "AgentLoopStreamAPI: Interrupt detected, returning early "
                        "task_id=%s code=%s",
                        (_cap_done or {}).get("task_id") or "",
                        (_cap_done or {}).get("code") or "",
                    )
                    # 审批等待：complete 仍推送，task_status=waiting_approval
                    _wait_status = "waiting_approval"
                    try:
                        if _closure_task is not None:
                            await sync_to_async(_closure_task.refresh_from_db)(
                                fields=["status"]
                            )
                            if str(_closure_task.status or "") == "awaiting_approval":
                                _wait_status = "waiting_approval"
                    except Exception:
                        pass
                    _complete_wait = {
                        "type": "complete",
                        "status": (
                            "paused"
                            if isinstance(_cap_done, dict) and _cap_done
                            else _wait_status
                        ),
                        "task_status": (
                            "paused"
                            if isinstance(_cap_done, dict) and _cap_done
                            else _wait_status
                        ),
                        "message_kind": "final",
                        "steps": step_count,
                    }
                    if isinstance(_cap_done, dict) and _cap_done:
                        _complete_wait.update(
                            {
                                "code": "waiting_user_captcha",
                                "task_id": _cap_done.get("task_id") or "",
                                "session_id": _cap_done.get("session_id") or session_id,
                                "screenshot": _cap_done.get("screenshot") or "",
                                "image_data_url": _cap_done.get("image_data_url") or "",
                                "attachments": _cap_done.get("attachments") or [],
                                "message": _cap_done.get("message") or "",
                            }
                        )
                    yield create_sse_data(_complete_wait)
                else:
                    # RC09：complete 只表示传输结束；业务态取闭环后的持久化状态
                    # 禁止默认 finished：前端忽略 finished 会导致卡仍显示执行中
                    _biz = "blocked"
                    if closure_result and closure_result.get("status"):
                        _biz = str(closure_result["status"])
                    elif acceptance is not None:
                        _biz = "completed" if acceptance.get("ok") else "blocked"
                    try:
                        _live_task = _closure_task
                        if _live_task is None and agent_runtime and agent_runtime.task:
                            _live_task = agent_runtime.task
                        if _live_task is not None:
                            await sync_to_async(_live_task.refresh_from_db)(
                                fields=["status"]
                            )
                            _live = str(getattr(_live_task, "status", "") or "")
                            from orchestrator_integration.task_state_closure import (
                                incomplete_checkpoints,
                                normalize_status,
                            )

                            if _live:
                                _biz = normalize_status(_live)
                            # 库仍 running 但检查点未完成 → 对外 blocked
                            if _biz in {"running", "finished", ""}:
                                _chk = incomplete_checkpoints(_live_task)
                                if _chk.get("incomplete"):
                                    _biz = "blocked"
                    except Exception:
                        pass
                    # 未完成不得显示成功
                    if _biz in {"completed", "finished"} and acceptance is not None:
                        if not acceptance.get("ok"):
                            _biz = "blocked"
                    if _biz == "finished":
                        _biz = "blocked"
                    complete_data = {
                        "type": "complete",
                        "total_steps": step_count,
                        "status": _biz,
                        "task_status": _biz,
                        "message_kind": "final",
                        "response_locale": (
                            _response_locale
                            if "_response_locale" in locals()
                            else "auto"
                        ),
                    }
                    if acceptance is not None:
                        complete_data["acceptance"] = acceptance
                    if closure_result is not None:
                        complete_data["closure"] = {
                            "action": closure_result.get("action"),
                            "status": closure_result.get("status"),
                            "blocker_code": closure_result.get("blocker_code"),
                            "recovery": closure_result.get("recovery"),
                        }
                    try:
                        _end_facts = dict(getattr(runtime_task, "facts", None) or {})
                        complete_data["tool_execution_status"] = str(
                            _end_facts.get("tool_execution_status") or ""
                        )
                        complete_data["business_check_status"] = str(
                            _end_facts.get("business_check_status") or ""
                        )
                        complete_data["business_assertions"] = list(
                            _end_facts.get("business_assertions") or []
                        )[:12]
                        complete_data["recovery_position"] = dict(
                            _end_facts.get("recovery_position") or {}
                        )
                        logger.info(
                            "STREAM_END public_task_id=%s status=%s stage=%s "
                            "tool_execution=%s business_check=%s recovery=%s",
                            getattr(runtime_task, "public_task_id", ""),
                            complete_data.get("task_status") or complete_data.get("status"),
                            getattr(runtime_task, "current_stage", ""),
                            complete_data["tool_execution_status"] or "-",
                            complete_data["business_check_status"] or "-",
                            str(
                                (complete_data["recovery_position"] or {}).get("reason")
                                or (complete_data.get("closure") or {}).get("recovery")
                                or "-"
                            )[:240],
                        )
                    except Exception:
                        pass
                    if generate_playwright_script:
                        complete_data["script_generation"] = {
                            "enabled": True,
                            "message": "脚本管理工具已启用",
                        }
                    yield create_sse_data(complete_data)

                yield "data: [DONE]\n\n"

        except Exception as e:
            friendly_error = get_user_friendly_llm_error(e)
            if friendly_error:
                logger.warning(
                    "AgentLoopStreamAPI: Friendly model error. session_id=%s, error_code=%s, message=%s",
                    session_id,
                    friendly_error.get("error_code"),
                    friendly_error.get("message"),
                )
                yield create_sse_data(_build_sse_error_event(e))
            else:
                logger.error(
                    "AgentLoopStreamAPI: Error. session_id=%s, thread_id=%s, model=%s, "
                    "error_type=%s, error=%s",
                    session_id,
                    thread_id,
                    model_name if "model_name" in locals() else "unknown",
                    type(e).__name__,
                    e,
                    exc_info=True,
                )
                yield create_sse_data(
                    {"type": "error", "message": f"执行错误: {str(e)}"}
                )
            # 异常退出也必须收口任务态，禁止页面停在「生成中 / 0%」
            try:
                from orchestrator_integration.task_state_closure import (
                    close_task_after_stream,
                )

                _err_task = None
                if "agent_runtime" in locals() and agent_runtime is not None:
                    _err_task = getattr(agent_runtime, "task", None)
                if _err_task is None and "runtime_task" in locals():
                    _err_task = runtime_task
                if _err_task is not None:
                    _err_closure = await sync_to_async(close_task_after_stream)(
                        _err_task,
                        tool_error=True,
                        executor_crashed=True,
                        lease_owner=(
                            str(getattr(agent_runtime, "lease_owner", "") or "")
                            if "agent_runtime" in locals() and agent_runtime is not None
                            else ""
                        ),
                        acceptance={
                            "ok": False,
                            "reasons": [f"流式执行异常: {type(e).__name__}: {e}"],
                            "root_cause": getattr(e, "code", "stream_exception"),
                            "recovery": (
                                "发送「继续」保留原任务；若启动条件不满足"
                                "请先选择项目并确认环境就绪。"
                            ),
                        },
                    )
                    _err_status = str(
                        (_err_closure or {}).get("status")
                        or getattr(_err_task, "status", "")
                        or "blocked"
                    )
                    yield create_sse_data(
                        {
                            "type": "task_blocked"
                            if _err_status == "blocked"
                            else "task_status",
                            "task_id": getattr(_err_task, "public_task_id", "")
                            or str(getattr(_err_task, "id", "")),
                            "status": _err_status,
                            "acceptance": (_err_closure or {}).get("acceptance"),
                            "closure": _err_closure,
                            "message_kind": "final",
                        }
                    )
                    yield create_sse_data(
                        {
                            "type": "complete",
                            "status": _err_status,
                            "task_status": _err_status,
                            "message_kind": "final",
                            "closure": _err_closure,
                        }
                    )
                    yield "data: [DONE]\n\n"
            except Exception as _close_err:
                logger.warning(
                    "AgentLoopStreamAPI: exception-path closure failed: %s",
                    _close_err,
                    exc_info=True,
                )
        finally:
            try:
                _hang_task = None
                if "agent_runtime" in locals() and agent_runtime is not None:
                    _hang_task = getattr(agent_runtime, "task", None)
                if _hang_task is None and "runtime_task" in locals():
                    _hang_task = runtime_task
                if _hang_task is not None:
                    from orchestrator_integration.task_state_closure import (
                        close_task_after_stream as _close_hanging,
                    )

                    def _close_if_still_open():
                        _hang_task.refresh_from_db()
                        _self_owner = ""
                        if agent_runtime is not None:
                            _self_owner = str(
                                getattr(agent_runtime, "lease_owner", "") or ""
                            )
                        from orchestrator_integration.runtime.lease_service import (
                            should_skip_hang_close as _skip_hang_close,
                        )

                        # 他人 resume 仍持租：本流 lease_held 早退，不得把 running 收成 waiting_approval
                        if _lease_held_exit or _skip_hang_close(
                            _hang_task, _self_owner
                        ):
                            logger.info(
                                "STREAM_END public_task_id=%s action=lease_held "
                                "status=%s owner=%s self=%s",
                                getattr(_hang_task, "public_task_id", ""),
                                getattr(_hang_task, "status", ""),
                                getattr(_hang_task, "lease_owner", ""),
                                _self_owner,
                            )
                            return {
                                "action": "lease_held",
                                "status": str(
                                    getattr(_hang_task, "status", "") or ""
                                ),
                            }
                        status_now = str(getattr(_hang_task, "status", "") or "")
                        if status_now not in {"running", "queued", "pending"}:
                            logger.info(
                                "STREAM_END public_task_id=%s status=%s stage=%s "
                                "tool_execution=%s business_check=%s recovery=%s",
                                getattr(_hang_task, "public_task_id", ""),
                                status_now,
                                getattr(_hang_task, "current_stage", ""),
                                str((_hang_task.facts or {}).get("tool_execution_status") or "-"),
                                str((_hang_task.facts or {}).get("business_check_status") or "-"),
                                str(
                                    ((_hang_task.facts or {}).get("recovery_position") or {}).get(
                                        "reason"
                                    )
                                    or "-"
                                )[:240],
                            )
                            return {"action": "already_closed", "status": status_now}
                        from orchestrator_integration.runtime.execution_ownership import (
                            may_enter_waiting as _may_wait,
                        )

                        _stopped = bool(user_stopped) if "user_stopped" in locals() else False
                        if _stopped:
                            return _close_hanging(
                                _hang_task,
                                user_stopped=True,
                                lease_owner=_self_owner,
                            )
                        if _may_wait(_hang_task):
                            return _close_hanging(
                                _hang_task,
                                interrupt_detected=True,
                                lease_owner=_self_owner,
                            )
                        return _close_hanging(
                            _hang_task,
                            interrupt_detected=False,
                            stream_disconnected=True,
                            lease_owner=_self_owner,
                        )

                    _hang_closure = await sync_to_async(
                        _close_if_still_open, thread_sensitive=False
                    )()
                    if (_hang_closure or {}).get("action") not in {
                        "already_closed",
                        "lease_held",
                    }:
                        logger.info(
                            "STREAM_END public_task_id=%s action=%s status=%s "
                            "recovery=%s",
                            getattr(_hang_task, "public_task_id", ""),
                            (_hang_closure or {}).get("action"),
                            (_hang_closure or {}).get("status"),
                            str((_hang_closure or {}).get("recovery") or "-")[:240],
                        )
            except Exception as _hang_err:
                logger.warning("STREAM_END close failed: %s", _hang_err)
            if chat_activity_task is not None:
                chat_activity_task.cancel()
                try:
                    await chat_activity_task
                except asyncio.CancelledError:
                    pass
                except Exception as heartbeat_err:
                    logger.debug("chat activity heartbeat cleanup failed: %s", heartbeat_err)
            # RC08：非审批停放态释放租约；已 park / 终态清空均为幂等
            try:
                if agent_runtime is not None and getattr(
                    agent_runtime, "task", None
                ) is not None:
                    st = str(getattr(agent_runtime.task, "status", "") or "")
                    if st != "awaiting_approval":
                        await sync_to_async(agent_runtime.release)()
            except Exception as rel_err:
                logger.debug("stream finally release_lease failed: %s", rel_err)

    async def post(self, request, *args, **kwargs):
        """
        处理聊天请求

        支持 stream 参数：
        - stream=true (默认)：返回 SSE 流式响应
        - stream=false：返回普通 JSON 响应
        """
        # 1. 认证
        try:
            user = await self.authenticate_request(request)
            request.user = user
        except AuthenticationFailed as e:
            return api_error_response(str(e), 401)

        # 2. 解析请求
        try:
            body_data = json.loads(request.body.decode("utf-8"))
        except json.JSONDecodeError as e:
            return api_error_response(f"Invalid JSON: {e}", 400)

        from orchestrator_integration.chat_activity import normalize_user_message
        from orchestrator_integration.context_summarization import (
            is_context_summary_text,
        )

        user_message = normalize_user_message(body_data.get("message"))
        # 压缩失败占位/内部摘要不得当作用户指令或任务目标
        if is_context_summary_text(user_message or ""):
            return api_error_response(
                "内部上下文摘要不能作为用户指令；请重新描述任务目标或发送「继续」。",
                400,
            )
        session_id = body_data.get("session_id")
        project_id = body_data.get("project_id")
        knowledge_base_id = body_data.get("knowledge_base_id")
        use_knowledge_base = body_data.get("use_knowledge_base", True)
        similarity_threshold, top_k = _normalize_kb_search_params(
            body_data.get("similarity_threshold", 0.3),
            body_data.get("top_k", 5),
        )
        prompt_id = body_data.get("prompt_id")
        file_ids = body_data.get("file_ids", [])

        # 调试日志：知识库参数
        logger.info(
            "AgentLoopStreamAPI: knowledge_base_id=%s use_knowledge_base=%s threshold=%s top_k=%s",
            knowledge_base_id,
            use_knowledge_base,
            similarity_threshold,
            top_k,
        )
        uploaded_images_base64 = _normalize_uploaded_image_base64_list(
            body_data.get("images"),
            body_data.get("image"),
        )

        # stream 参数：控制流式/非流式输出（默认 true）
        stream_mode = body_data.get("stream", True)
        if isinstance(stream_mode, str):
            stream_mode = stream_mode.lower() in ("true", "1", "yes")

        # Playwright 脚本生成参数
        generate_playwright_script = body_data.get("generate_playwright_script", False)
        test_case_id = body_data.get("test_case_id")  # 用于关联生成的脚本
        use_pytest = body_data.get("use_pytest", True)  # 生成 pytest 格式还是简单格式
        # D04/RC12：可选任务执行配置覆盖（经服务端策略裁剪）
        raw_overrides = body_data.get("execution_config") or body_data.get(
            "config_overrides"
        )
        config_overrides = (
            raw_overrides if isinstance(raw_overrides, dict) else None
        )
        # RC20：多任务消歧后客户端指定继续哪个任务
        resume_task_id = str(
            body_data.get("task_id")
            or body_data.get("resume_task_id")
            or ""
        ).strip()
        try:
            after_sequence = int(body_data.get("after_sequence") or 0)
        except (TypeError, ValueError):
            after_sequence = 0
        after_event_id = str(
            body_data.get("after_event_id")
            or request.META.get("HTTP_LAST_EVENT_ID")
            or ""
        ).strip()

        # 兜底：如果前端没传 test_case_id，尝试从消息中解析
        # 勿在本函数内再 import re（会遮蔽模块级名）
        if not test_case_id and user_message:
            # 匹配 "执行ID为 11 的测试用例" 或 "测试用例 ID：11" 等模式
            match = re.search(
                r"(?:执行\s*ID\s*为|测试用例\s*(?:ID|id)[：:]\s*|case[_-]?id[：:=]\s*)(\d+)",
                user_message,
            )
            if match:
                test_case_id = int(match.group(1))
                logger.info(
                    f"AgentLoopStreamAPI: Parsed test_case_id from message: {test_case_id}"
                )

        # 3. 参数验证
        if not project_id:
            return api_error_response("project_id is required", 400)

        if not user_message:
            return api_error_response("message is required", 400)

        # 4. 项目权限检查
        project = await sync_to_async(check_project_permission)(
            request.user, project_id
        )
        if not project:
            return api_error_response("Project access denied", 403)

        # 5. 生成 session_id
        if not session_id:
            session_id = uuid.uuid4().hex
            logger.info(f"AgentLoopStreamAPI: Generated new session_id: {session_id}")

        msg_preview = (user_message or "")[:80].replace("\n", " ")
        try:
            from orchestrator_integration.chat_activity import (
                runtime_git_head,
                touch_chat_active,
            )

            _git = runtime_git_head()
            touch_chat_active(session_id=session_id or "", reason="llm_chat_start")
        except Exception:
            _git = "unknown"
        logger.info(
            "LLM_CHAT start git=%s user_id=%s project_id=%s session_id=%s kb_id=%s "
            "stream=%s msg_len=%s preview=%r",
            _git,
            user.id,
            project_id,
            session_id,
            knowledge_base_id,
            stream_mode,
            len(user_message or ""),
            msg_preview,
        )

        # 5.1 清理陈旧停止信号，避免上一次"停止"残留影响本轮首次发送
        # 场景：前端先断开 SSE，再调用 stop API，可能导致信号留存到下一次请求
        if clear_stop_signal(session_id):
            logger.info(
                f"AgentLoopStreamAPI: Cleared stale stop signal for session {session_id}"
            )

        # 6. 根据 stream 参数决定响应方式
        if stream_mode:
            independent = False
            try:
                from langgraph_integration.models import ChatSession
                from orchestrator_integration.long_task_runtime import (
                    should_accept_independently,
                )

                chat_for_route = await sync_to_async(
                    ChatSession.objects.filter(session_id=session_id).first
                )()
                independent = await sync_to_async(should_accept_independently)(
                    user_message,
                    chat_for_route,
                    resume_task_id=resume_task_id,
                )
            except Exception as route_err:
                logger.warning("independent route check failed: %s", route_err)
                independent = False

            if independent:
                async def independent_generator():
                    async for chunk in self._accept_and_subscribe_long_task(
                        request,
                        user_message,
                        session_id,
                        project_id,
                        project,
                        knowledge_base_id,
                        use_knowledge_base,
                        prompt_id,
                        uploaded_images_base64,
                        generate_playwright_script,
                        test_case_id,
                        use_pytest,
                        file_ids,
                        similarity_threshold,
                        top_k,
                        config_overrides,
                        resume_task_id,
                        after_sequence,
                        after_event_id,
                    ):
                        yield chunk

                return sse_response(independent_generator)

            # 流式响应 (SSE)
            async def async_generator():
                async for chunk in self._create_stream_generator(
                    request,
                    user_message,
                    session_id,
                    project_id,
                    project,
                    knowledge_base_id,
                    use_knowledge_base,
                    prompt_id,
                    uploaded_images_base64,
                    generate_playwright_script,
                    test_case_id,
                    use_pytest,
                    file_ids,
                    similarity_threshold,
                    top_k,
                    config_overrides,
                    resume_task_id,
                ):
                    yield chunk

            return sse_response(async_generator)
        else:
            # 非流式响应 (JSON)
            return await self._handle_non_stream_request(
                request,
                user_message,
                session_id,
                project_id,
                project,
                knowledge_base_id,
                use_knowledge_base,
                prompt_id,
                uploaded_images_base64,
                generate_playwright_script,
                test_case_id,
                use_pytest,
                file_ids,
                similarity_threshold,
                top_k,
                config_overrides,
                resume_task_id,
            )

    async def _handle_non_stream_request(
        self,
        request,
        user_message: str,
        session_id: str,
        project_id: str,
        project: Project,
        knowledge_base_id: Optional[int] = None,
        use_knowledge_base: bool = True,
        prompt_id: Optional[int] = None,
        uploaded_images_base64: Optional[List[str]] = None,
        generate_playwright_script: bool = False,
        test_case_id: Optional[int] = None,
        use_pytest: bool = True,
        file_ids: Optional[List[int]] = None,
        similarity_threshold: float = 0.3,
        top_k: int = 5,
        config_overrides: Optional[Dict[str, Any]] = None,
        resume_task_id: str = "",
    ) -> JsonResponse:
        """
        处理非流式请求，收集所有流式事件后返回统一 JSON 响应
        """
        final_content = ""
        final_session_id = session_id
        tool_results = []
        total_steps = 0
        context_token_count = 0
        context_limit = 128000
        error_message = None
        error_status_code = 500
        error_details = None
        interrupt_info = None
        script_generation = None

        try:
            async for chunk in self._create_stream_generator(
                request,
                user_message,
                session_id,
                project_id,
                project,
                knowledge_base_id,
                use_knowledge_base,
                prompt_id,
                uploaded_images_base64,
                generate_playwright_script,
                test_case_id,
                use_pytest,
                file_ids,
                similarity_threshold,
                top_k,
                config_overrides,
                resume_task_id,
            ):
                # 解析 SSE 数据
                if isinstance(chunk, str) and chunk.startswith("data: "):
                    data_str = chunk[6:].strip()
                    if data_str == "[DONE]":
                        continue
                    try:
                        event = json.loads(data_str)
                        event_type = event.get("type")

                        if event_type == "start":
                            final_session_id = event.get("session_id", session_id)
                        elif event_type == "stream":
                            # 累积流式内容
                            final_content += event.get("data", "")
                        elif event_type == "tool_result":
                            tool_results.append(
                                {
                                    "summary": event.get("summary", ""),
                                    "tool_output": event.get("tool_output"),
                                    "tool_name": event.get("tool_name"),
                                    "step": event.get("step", 0),
                                }
                            )
                        elif event_type == "step_complete":
                            total_steps = max(total_steps, event.get("step", 0))
                        elif event_type == "context_update":
                            context_token_count = event.get("context_token_count", 0)
                            context_limit = event.get("context_limit", 128000)
                        elif event_type == "error":
                            error_message = event.get("message", "Unknown error")
                            error_status_code = event.get("code", 500)
                            error_details = event.get("errors")
                        elif event_type == "interrupt":
                            interrupt_info = {
                                "interrupt_id": event.get("interrupt_id"),
                                "action_requests": event.get("action_requests", []),
                            }
                        elif event_type == "complete":
                            if event.get("script_generation"):
                                script_generation = event.get("script_generation")
                    except json.JSONDecodeError:
                        continue

            # 构建响应
            if error_message:
                return api_error_response(
                    error_message, error_status_code, error_details
                )

            response_data = {
                "session_id": final_session_id,
                "content": final_content,
                "total_steps": total_steps,
                "tool_results": tool_results,
                "context_token_count": context_token_count,
                "context_limit": context_limit,
            }

            if interrupt_info:
                response_data["interrupt"] = interrupt_info

            if script_generation:
                response_data["script_generation"] = script_generation

            return api_success_response("Chat completed", response_data)

        except Exception as e:
            logger.error(
                "AgentLoopStreamAPI: Non-stream request error. session_id=%s, project_id=%s, "
                "error_type=%s, error=%s",
                session_id,
                project_id,
                type(e).__name__,
                e,
                exc_info=True,
            )
            friendly_error = get_user_friendly_llm_error(e)
            if friendly_error:
                return api_error_response(
                    friendly_error["message"],
                    friendly_error["status_code"],
                    friendly_error["errors"],
                )
            return api_error_response(f"执行错误: {str(e)}", 500)


@method_decorator(csrf_exempt, name="dispatch")
class AgentLoopStopAPIView(View):
    """
    Agent Loop 停止 API

    用于中断正在执行的 Agent Loop 任务。
    """

    async def authenticate_request(self, request):
        """JWT 认证（复用 AgentLoopStreamAPIView 的逻辑）"""
        auth_header = request.META.get("HTTP_AUTHORIZATION")
        if not auth_header or not auth_header.startswith("Bearer "):
            raise AuthenticationFailed("Authentication credentials were not provided.")

        token = auth_header.split(" ")[1]
        jwt_auth = JWTAuthentication()

        try:
            validated_token = await sync_to_async(jwt_auth.get_validated_token)(token)
            user = await sync_to_async(jwt_auth.get_user)(validated_token)
            return user
        except Exception as e:
            raise AuthenticationFailed(f"Invalid token: {str(e)}")

    async def post(self, request, *args, **kwargs):
        """处理停止请求"""
        from .stop_signal import set_stop_signal

        # 1. 认证
        try:
            user = await self.authenticate_request(request)
            request.user = user
        except AuthenticationFailed as e:
            return api_error_response(str(e), 401)

        # 2. 解析请求
        try:
            body_data = json.loads(request.body.decode("utf-8"))
        except json.JSONDecodeError as e:
            return api_error_response(f"Invalid JSON: {e}", 400)

        session_id = body_data.get("session_id")
        if not session_id:
            return api_error_response("session_id is required", 400)

        # 3. 先校验会话归属（FLOW05 / FR05.1），再设停止信号
        cancel_info = {}
        try:
            from orchestrator_integration.agent_runtime import request_cancel
            from orchestrator_integration.models import AgentTask
            from langgraph_integration.models import ChatSession

            chat = await sync_to_async(
                ChatSession.objects.filter(session_id=session_id).first
            )()
            if chat is None:
                return api_error_response("session not found", 404)
            chat_owner_id = getattr(chat, "user_id", None)
            if chat_owner_id is not None and int(chat_owner_id) != int(user.id):
                return api_error_response(
                    "无权停止该会话",
                    403,
                    {"error_code": ["permission_denied"]},
                )

            task = await sync_to_async(
                lambda: AgentTask.objects.filter(session=chat)
                .exclude(status__in=("completed", "failed", "cancelled"))
                .order_by("-updated_at")
                .first()
            )()
            if task is not None:
                if task.user_id is not None and int(task.user_id) != int(user.id):
                    return api_error_response(
                        "无权停止该任务",
                        403,
                        {"error_code": ["permission_denied"]},
                    )
                cancel_info = await sync_to_async(request_cancel)(task)
        except Exception as stop_err:
            logger.debug("stop task cancel mark failed: %s", stop_err)
            return api_error_response(f"停止失败: {stop_err}", 500)

        success = set_stop_signal(session_id)

        logger.info(
            "LLM_CHAT stop user_id=%s session_id=%s success=%s cancel=%s",
            user.id,
            session_id,
            success,
            cancel_info,
        )

        return api_success_response(
            "已发送停止信号",
            {
                "session_id": session_id,
                "success": success,
                "status": cancel_info.get("status") or "cancelling",
                "task_id": cancel_info.get("task_id"),
            },
        )


@method_decorator(csrf_exempt, name="dispatch")
class AgentTaskSnapshotAPIView(View):
    """任务快照与事件补取（FR10.3）。"""

    async def authenticate_request(self, request):
        auth_header = request.META.get("HTTP_AUTHORIZATION")
        if not auth_header or not auth_header.startswith("Bearer "):
            raise AuthenticationFailed("Authentication credentials were not provided.")
        token = auth_header.split(" ")[1]
        jwt_auth = JWTAuthentication()
        validated_token = await sync_to_async(jwt_auth.get_validated_token)(token)
        return await sync_to_async(jwt_auth.get_user)(validated_token)

    async def get(self, request, *args, **kwargs):
        try:
            user = await self.authenticate_request(request)
        except AuthenticationFailed as e:
            return api_error_response(str(e), 401)

        task_id = request.GET.get("task_id") or ""
        session_id = request.GET.get("session_id") or ""
        after_event_id = request.GET.get("after_event_id") or ""
        try:
            after_sequence = int(request.GET.get("after_sequence") or 0)
        except (TypeError, ValueError):
            after_sequence = 0
        if not task_id and not session_id:
            return api_error_response("task_id or session_id required", 400)

        try:
            from orchestrator_integration.agent_runtime import task_snapshot
            from orchestrator_integration.models import AgentTask, TaskEvent

            def _load():
                from orchestrator_integration.agent_runtime import assert_task_access

                qs = AgentTask.objects.all()
                if task_id:
                    task = qs.filter(public_task_id=task_id).first() or qs.filter(
                        pk=task_id
                    ).first()
                else:
                    from langgraph_integration.models import ChatSession

                    chat = ChatSession.objects.filter(session_id=session_id).first()
                    if chat is not None and getattr(chat, "user_id", None) not in (
                        None,
                        user.id,
                    ):
                        return "forbidden"
                    task = (
                        AgentTask.objects.filter(session=chat)
                        .order_by("-updated_at")
                        .first()
                        if chat
                        else None
                    )
                if task is None:
                    return None
                # 客户端 project_id 仅校验；权限按任务绑定项目成员资格
                client_project = request.GET.get("project_id")
                access = assert_task_access(
                    task,
                    user_id=user.id,
                    project_id=int(client_project) if client_project else None,
                    session_id=session_id or "",
                )
                if not access.get("ok"):
                    return "forbidden"
                # R19：在数据库按游标过滤后再分页
                snap = task_snapshot(
                    task,
                    after_event_id=after_event_id or "",
                    after_sequence=after_sequence,
                    limit=200,
                )
                return snap

            data = await sync_to_async(_load)()
            if data == "forbidden":
                return api_error_response("permission_denied", 403)
            if data is None:
                return api_error_response("task_not_found", 404)
            return api_success_response("ok", data)
        except Exception as e:
            logger.error("AgentTaskSnapshotAPI failed: %s", e, exc_info=True)
            return api_error_response(str(e), 500)


@method_decorator(csrf_exempt, name="dispatch")
class AgentTaskBudgetExpandAPIView(View):
    """RC15：仅扩预算（bump config_version），不改 deny/allow。"""

    async def authenticate_request(self, request):
        auth_header = request.META.get("HTTP_AUTHORIZATION")
        if not auth_header or not auth_header.startswith("Bearer "):
            raise AuthenticationFailed("Authentication credentials were not provided.")
        token = auth_header.split(" ")[1]
        jwt_auth = JWTAuthentication()
        validated_token = await sync_to_async(jwt_auth.get_validated_token)(token)
        return await sync_to_async(jwt_auth.get_user)(validated_token)

    async def post(self, request, *args, **kwargs):
        try:
            user = await self.authenticate_request(request)
        except AuthenticationFailed as e:
            return api_error_response(str(e), 401)
        try:
            import json as _json

            from orchestrator_integration.action_auth import (
                confirm_capability_expand,
                expand_budget_only,
                request_capability_expand,
            )
            from orchestrator_integration.agent_runtime import assert_task_access
            from orchestrator_integration.models import AgentTask

            try:
                body = _json.loads(request.body.decode("utf-8") or "{}")
            except (TypeError, ValueError):
                return api_error_response("invalid_json", 400)
            if not isinstance(body, dict):
                return api_error_response("body_must_be_object", 400)

            task_id = str(body.get("task_id") or "").strip()
            if not task_id:
                return api_error_response("task_id required", 400)
            mode = str(body.get("mode") or "budget").strip()

            def _run():
                task = (
                    AgentTask.objects.filter(public_task_id=task_id).first()
                    or AgentTask.objects.filter(pk=task_id).first()
                )
                if task is None:
                    return None, "not_found"
                access = assert_task_access(task, user_id=user.id)
                if not access.get("ok"):
                    return None, "forbidden"
                if mode == "capability_request":
                    return (
                        request_capability_expand(
                            task,
                            allow_actions=list(body.get("allow_actions") or []),
                            skill_name=str(body.get("skill_name") or ""),
                            reason=str(body.get("reason") or ""),
                        ),
                        "ok",
                    )
                if mode == "capability_confirm":
                    return (
                        confirm_capability_expand(
                            task, approve=bool(body.get("approve"))
                        ),
                        "ok",
                    )
                # default: budget only
                try:
                    delta = int(body.get("add_tool_actions") or 0)
                except (TypeError, ValueError):
                    delta = 0
                return (
                    expand_budget_only(
                        task,
                        add_tool_actions=delta,
                        reason=str(body.get("reason") or ""),
                    ),
                    "ok",
                )

            data, code = await sync_to_async(_run)()
            if code == "not_found":
                return api_error_response("task_not_found", 404)
            if code == "forbidden":
                return api_error_response("permission_denied", 403)
            if not data.get("ok"):
                return api_error_response(
                    data.get("error_code") or "expand_failed",
                    400,
                    errors={"message": [data.get("message") or ""]},
                )
            return api_success_response("ok", data)
        except Exception as e:
            logger.error("AgentTaskBudgetExpandAPI failed: %s", e, exc_info=True)
            return api_error_response(str(e), 500)


@method_decorator(csrf_exempt, name="dispatch")
class AgentTaskConfigAPIView(View):
    """RC12：PATCH 任务配置（expected_version 乐观锁；非法 400；冲突 409）。"""

    async def authenticate_request(self, request):
        auth_header = request.META.get("HTTP_AUTHORIZATION")
        if not auth_header or not auth_header.startswith("Bearer "):
            raise AuthenticationFailed("Authentication credentials were not provided.")
        token = auth_header.split(" ")[1]
        jwt_auth = JWTAuthentication()
        validated_token = await sync_to_async(jwt_auth.get_validated_token)(token)
        return await sync_to_async(jwt_auth.get_user)(validated_token)

    async def patch(self, request, *args, **kwargs):
        try:
            user = await self.authenticate_request(request)
        except AuthenticationFailed as e:
            return api_error_response(str(e), 401)
        try:
            import json as _json

            from orchestrator_integration.agent_runtime import assert_task_access
            from orchestrator_integration.models import AgentTask
            from orchestrator_integration.task_execution_config import apply_task_config

            try:
                body = _json.loads(request.body.decode("utf-8") or "{}")
            except (TypeError, ValueError):
                return api_error_response("invalid_json", 400)
            if not isinstance(body, dict):
                return api_error_response("body_must_be_object", 400)

            task_id = str(body.get("task_id") or "").strip()
            if not task_id:
                return api_error_response("task_id required", 400)
            if "expected_version" not in body:
                return api_error_response("expected_version required", 400)

            def _run():
                task = (
                    AgentTask.objects.filter(public_task_id=task_id).first()
                    or AgentTask.objects.filter(pk=task_id).first()
                )
                if task is None:
                    return None, "not_found"
                access = assert_task_access(task, user_id=user.id)
                if not access.get("ok"):
                    return None, "forbidden"
                return (
                    apply_task_config(
                        task,
                        expected_version=body.get("expected_version"),
                        overrides=body.get("overrides")
                        if isinstance(body.get("overrides"), dict)
                        else {},
                        reason=str(body.get("reason") or ""),
                    ),
                    "ok",
                )

            data, code = await sync_to_async(_run)()
            if code == "not_found":
                return api_error_response("task_not_found", 404)
            if code == "forbidden":
                return api_error_response("permission_denied", 403)
            if not data.get("ok"):
                status = int(data.get("http_status") or 400)
                return api_error_response(
                    data.get("error_code") or "config_update_failed",
                    status,
                    errors={
                        "message": [data.get("message") or ""],
                        "current_version": [str(data.get("current_version") or "")],
                    },
                )
            return api_success_response("ok", data)
        except Exception as e:
            logger.error("AgentTaskConfigAPI failed: %s", e, exc_info=True)
            return api_error_response(str(e), 500)

    async def post(self, request, *args, **kwargs):
        # 兼容客户端用 POST 表达 patch
        return await self.patch(request, *args, **kwargs)


@method_decorator(csrf_exempt, name="dispatch")
class AgentTaskConfigValidateAPIView(View):
    """任务执行配置预检（D04 / 第8.2节）：无副作用，返回 effective_config。"""

    async def authenticate_request(self, request):
        auth_header = request.META.get("HTTP_AUTHORIZATION")
        if not auth_header or not auth_header.startswith("Bearer "):
            raise AuthenticationFailed("Authentication credentials were not provided.")
        token = auth_header.split(" ")[1]
        jwt_auth = JWTAuthentication()
        validated_token = await sync_to_async(jwt_auth.get_validated_token)(token)
        return await sync_to_async(jwt_auth.get_user)(validated_token)

    async def post(self, request, *args, **kwargs):
        try:
            await self.authenticate_request(request)
        except AuthenticationFailed as e:
            return api_error_response(str(e), 401)
        try:
            import json as _json

            from orchestrator_integration.task_execution_config import (
                build_effective_config,
                user_visible_config_summary,
                validate_config_overrides,
            )

            try:
                body = _json.loads(request.body.decode("utf-8") or "{}")
            except (TypeError, ValueError):
                return api_error_response("invalid_json", 400)
            if not isinstance(body, dict):
                return api_error_response("body_must_be_object", 400)

            overrides = body.get("overrides") or {}
            checked = validate_config_overrides(overrides if isinstance(overrides, dict) else {})
            if not checked.get("ok"):
                return api_error_response(
                    checked.get("message") or "invalid_overrides",
                    400,
                    errors={"error_code": [checked.get("error_code") or "invalid"]},
                )

            stage_plan = body.get("stage_plan") or []
            auth_scope = body.get("auth_scope") or {}
            effective = build_effective_config(
                stage_plan=stage_plan if isinstance(stage_plan, list) else [],
                auth_scope=auth_scope if isinstance(auth_scope, dict) else {},
                overrides=checked.get("overrides") or {},
            )
            return api_success_response(
                "ok",
                {
                    "effective_config": effective,
                    "summary": user_visible_config_summary(effective),
                    "policy_caps_applied": True,
                },
            )
        except Exception as e:
            logger.error("AgentTaskConfigValidateAPI failed: %s", e, exc_info=True)
            return api_error_response(str(e), 500)


@method_decorator(csrf_exempt, name="dispatch")
class AgentEvidenceReadAPIView(View):
    """证据授权分页读取（RC16 / FR09.2）。"""

    async def authenticate_request(self, request):
        auth_header = request.META.get("HTTP_AUTHORIZATION")
        if not auth_header or not auth_header.startswith("Bearer "):
            raise AuthenticationFailed("Authentication credentials were not provided.")
        token = auth_header.split(" ")[1]
        jwt_auth = JWTAuthentication()
        validated_token = await sync_to_async(jwt_auth.get_validated_token)(token)
        return await sync_to_async(jwt_auth.get_user)(validated_token)

    async def get(self, request, *args, **kwargs):
        try:
            user = await self.authenticate_request(request)
        except AuthenticationFailed as e:
            return api_error_response(str(e), 401)
        try:
            from orchestrator_integration.evidence_store import read_evidence

            evidence_id_raw = (request.GET.get("evidence_id") or "").strip()
            output_ref = (request.GET.get("output_ref") or "").strip()
            if not evidence_id_raw and not output_ref:
                return api_error_response("evidence_id or output_ref required", 400)
            evidence_id = None
            if evidence_id_raw:
                try:
                    evidence_id = int(evidence_id_raw)
                except (TypeError, ValueError):
                    return api_error_response("invalid_evidence_id", 400)
            try:
                offset = int(request.GET.get("offset") or 0)
            except (TypeError, ValueError):
                offset = 0
            try:
                limit = int(request.GET.get("limit") or 4000)
            except (TypeError, ValueError):
                limit = 4000
            project_raw = (request.GET.get("project_id") or "").strip()
            project_id = int(project_raw) if project_raw.isdigit() else None

            data = await sync_to_async(read_evidence)(
                evidence_id=evidence_id,
                output_ref=output_ref,
                user_id=user.id,
                project_id=project_id,
                offset=offset,
                limit=limit,
            )
            if not data.get("ok"):
                return api_error_response(
                    data.get("error_code") or "evidence_read_failed",
                    int(data.get("status") or 400),
                    errors={"message": [data.get("message") or ""]},
                )
            return api_success_response("ok", data)
        except Exception as e:
            logger.error("AgentEvidenceReadAPI failed: %s", e, exc_info=True)
            return api_error_response(str(e), 500)


@method_decorator(csrf_exempt, name="dispatch")
class AgentQualityMetricsAPIView(View):
    """质量指标看板数据（FR10.4）。"""

    async def authenticate_request(self, request):
        auth_header = request.META.get("HTTP_AUTHORIZATION")
        if not auth_header or not auth_header.startswith("Bearer "):
            raise AuthenticationFailed("Authentication credentials were not provided.")
        token = auth_header.split(" ")[1]
        jwt_auth = JWTAuthentication()
        validated_token = await sync_to_async(jwt_auth.get_validated_token)(token)
        return await sync_to_async(jwt_auth.get_user)(validated_token)

    async def get(self, request, *args, **kwargs):
        try:
            user = await self.authenticate_request(request)
        except AuthenticationFailed as e:
            return api_error_response(str(e), 401)
        try:
            from orchestrator_integration.agent_runtime import quality_metrics

            scope = (request.GET.get("scope") or "user").strip()
            limit = int(request.GET.get("limit") or 200)
            uid = None if scope == "all" and getattr(user, "is_staff", False) else user.id
            data = await sync_to_async(quality_metrics)(user_id=uid, limit=limit)
            return api_success_response("ok", data)
        except Exception as e:
            logger.error("AgentQualityMetricsAPI failed: %s", e, exc_info=True)
            return api_error_response(str(e), 500)


@method_decorator(csrf_exempt, name="dispatch")
class AgentLoopResumeAPIView(View):
    """
    Agent Loop Resume API (SSE 流式版)

    用于恢复被 HITL 中断的 Agent Loop 任务。
    接收用户对工具调用的审批决策，然后通过 SSE 流式返回后续执行结果。

    这样前端可以像处理主流一样处理 resume 后的工具执行和 LLM 响应。
    """

    # 最大步骤数（与主流保持一致）
    MAX_STEPS = 500

    async def authenticate_request(self, request):
        """JWT 认证（复用 AgentLoopStreamAPIView 的逻辑）"""
        auth_header = request.META.get("HTTP_AUTHORIZATION")
        if not auth_header or not auth_header.startswith("Bearer "):
            raise AuthenticationFailed("Authentication credentials were not provided.")

        token = auth_header.split(" ")[1]
        jwt_auth = JWTAuthentication()

        try:
            validated_token = await sync_to_async(jwt_auth.get_validated_token)(token)
            user = await sync_to_async(jwt_auth.get_user)(validated_token)
            return user
        except Exception as e:
            raise AuthenticationFailed(f"Invalid token: {str(e)}")

    async def _create_resume_stream_generator(
        self,
        user,
        session_id: str,
        project_id: str,
        resume_data: dict,
        knowledge_base_id: Optional[str] = None,
        use_knowledge_base: bool = False,
    ):
        """
        创建 Resume SSE 流式生成器

        与主流的 _create_stream_generator 类似，但使用 Command(resume=...) 来恢复执行。
        """
        from langgraph.types import Command

        # 1. 解析 resume 数据
        interrupt_id = list(resume_data.keys())[0] if resume_data else None
        if not interrupt_id:
            yield create_sse_data(
                {"type": "error", "message": "Invalid resume data format"}
            )
            return

        decision_info = resume_data[interrupt_id].get("decisions", [{}])[0]
        decision_type = decision_info.get("type", "reject")
        # 写库确认：用户已精确批准某次 pending，不得被历史浏览器 uncertain 步骤挡死
        write_confirm_resume = is_write_confirm_interrupt(interrupt_id)
        logger.info(
            "AgentLoopResumeAPI: start session=%s interrupt=%s decision=%s write_confirm=%s",
            session_id,
            interrupt_id,
            decision_type,
            write_confirm_resume,
        )
        # 立刻推送，避免 claim/preflight 慢时界面空白
        yield create_sse_data(
            {
                "type": "resume_start",
                "session_id": session_id,
                "decision": decision_type,
                "kind": "write_confirmation" if write_confirm_resume else "hitl",
            }
        )

        # FR04：经 AgentRuntime 认领租约；已被他人持有则返回现有状态（AC08）
        runtime_task = None
        agent_runtime = None
        try:
            from orchestrator_integration.agent_runtime import AgentRuntime
            from orchestrator_integration.models import AgentTask
            from langgraph_integration.models import ChatSession

            chat = await sync_to_async(
                ChatSession.objects.filter(session_id=session_id).first
            )()
            from orchestrator_integration.runtime.execution_ownership import (
                resolve_open_task_for_session,
                task_for_approval,
            )

            bound_task = await sync_to_async(task_for_approval)(interrupt_id)
            if bound_task is not None:
                runtime_task = bound_task
            elif chat:
                runtime_task = await sync_to_async(resolve_open_task_for_session)(
                    chat
                )
                if runtime_task is None:
                    open_n = await sync_to_async(
                        lambda: AgentTask.objects.filter(session=chat)
                        .exclude(status__in=("completed", "failed", "cancelled"))
                        .count()
                    )()
                    if open_n > 1:
                        yield create_sse_data(
                            {
                                "type": "error",
                                "error_code": "ambiguous_tasks",
                                "message": "当前会话有多个未完成任务，审批必须绑定原任务，不能按最近一条恢复。",
                            }
                        )
                        return
            if runtime_task is not None:
                agent_runtime = AgentRuntime(
                    lease_owner=f"resume-{uuid.uuid4().hex[:8]}"
                )
                agent_runtime.task = runtime_task
                access = await sync_to_async(agent_runtime.access_ok)(
                    user_id=user.id,
                    project_id=int(project_id) if project_id else None,
                    session_id=session_id,
                )
                if not access.get("ok"):
                    yield create_sse_data(
                        {
                            "type": "error",
                            "error_code": access.get("error_code"),
                            "message": f"无权恢复任务: {access.get('error_code')}",
                        }
                    )
                    return
                claim = await sync_to_async(agent_runtime.claim)(runtime_task)
                if not claim.get("acquired"):
                    claim_code = str(claim.get("error_code") or "lease_held")
                    yield create_sse_data(
                        {
                            "type": "task_status",
                            "error_code": claim_code,
                            "task_id": claim.get("task_id"),
                            "status": claim.get("status"),
                            "message": (
                                "任务已结束，不能再次认领"
                                if claim_code == "task_terminal"
                                else "任务正由其他执行者处理，已返回现有状态"
                            ),
                            "payload": claim,
                        }
                    )
                    yield create_sse_data(
                        {
                            "type": "complete",
                            "status": claim_code,
                            "task_status": claim.get("status"),
                            "error_code": claim_code,
                        }
                    )
                    return
                preflight = await sync_to_async(agent_runtime.preflight)()
                if preflight.get("must_reconcile") and not write_confirm_resume:
                    logger.warning(
                        "AgentLoopResumeAPI: reconcile unresolved writes task=%s",
                        getattr(runtime_task, "public_task_id", None)
                        or runtime_task.pk,
                    )
                    from orchestrator_integration.action_receipt import (
                        sse_events_for_transition,
                    )
                    from orchestrator_integration.resume_execution import (
                        recover_unresolved_writes,
                    )
                    from orchestrator_integration.runtime.lease_service import (
                        release_lease,
                    )

                    recovery = await sync_to_async(recover_unresolved_writes)(
                        runtime_task,
                        lease_owner=getattr(agent_runtime, "lease_owner", "") or "",
                    )
                    if recovery.get("still_unknown"):
                        try:
                            await sync_to_async(release_lease)(
                                runtime_task,
                                getattr(agent_runtime, "lease_owner", "") or "",
                            )
                        except Exception:
                            pass
                        transition = recovery.get("transition") or {}
                        entry = recovery.get("verification_entry") or preflight.get(
                            "verification_entry"
                        )
                        yield create_sse_data(
                            {
                                "type": "task_blocked",
                                "task_id": runtime_task.public_task_id
                                or str(runtime_task.id),
                                "status": "blocked",
                                "payload": {
                                    "blocker_code": "uncertain_side_effect",
                                    "uncertain_steps": preflight.get("uncertain_steps"),
                                    "hint": recovery.get("hint")
                                    or preflight.get("hint"),
                                    "verification_entry": entry,
                                    "delivery_version": transition.get(
                                        "delivery_version"
                                    ),
                                },
                                "message": recovery.get("hint")
                                or preflight.get("hint")
                                or "存在未核对副作用，禁止盲目重放",
                            }
                        )
                        for evt in sse_events_for_transition(transition):
                            yield create_sse_data(evt)
                        yield create_sse_data(
                            {
                                "type": "complete",
                                "status": "blocked",
                                "error_code": "must_reconcile",
                                "task_status": "blocked",
                            }
                        )
                        return
                    runtime_task.refresh_from_db()
                    preflight = await sync_to_async(agent_runtime.preflight)()
                if preflight.get("must_reconcile") and write_confirm_resume:
                    logger.info(
                        "AgentLoopResumeAPI: skip must_reconcile for write_confirm "
                        "task=%s uncertain=%s",
                        getattr(runtime_task, "public_task_id", None)
                        or runtime_task.pk,
                        len(preflight.get("uncertain_steps") or []),
                    )
        except Exception as lease_err:
            logger.warning("AgentLoopResumeAPI: lease/preflight failed: %s", lease_err)
            if write_confirm_resume:
                try:
                    from orchestrator_integration.runtime.lease_service import (
                        release_lease,
                    )

                    if runtime_task is not None:
                        await sync_to_async(release_lease)(
                            runtime_task,
                            getattr(agent_runtime, "lease_owner", "") or "",
                        )
                except Exception:
                    pass
                yield create_sse_data(
                    {
                        "type": "error",
                        "error_code": "lease_claim_failed",
                        "message": "租约认领失败，未派发已批准写入",
                    }
                )
                yield create_sse_data(
                    {"type": "complete", "status": "blocked"}
                )
                return

        # 写库确认按钮：非 LangGraph HITL checkpoint，走新一轮带批准消息的 astream
        write_confirm_pending = None
        if write_confirm_resume:
            # FR05.4：先消费持久化审批
            consumed: Dict[str, Any] = {"ok": True, "mode": "memory_only"}
            try:
                from orchestrator_integration.models import ApprovalRequest
                from orchestrator_integration.write_confirmation import consume_approval

                approval_row = await sync_to_async(
                    lambda: ApprovalRequest.objects.filter(
                        interrupt_id=interrupt_id
                    ).first()
                )()
                consumed = await sync_to_async(consume_approval)(
                    interrupt_id,
                    user_id=user.id,
                    decision=decision_type,
                    project_id=int(project_id) if project_id else None,
                    session_id=session_id or "",
                    expected_task_id=(
                        getattr(runtime_task, "pk", None)
                        if runtime_task is not None
                        else None
                    ),
                    expected_step_id=(
                        getattr(approval_row, "step_id", None)
                        if approval_row is not None
                        else None
                    ),
                )
                consumed_recovery = False
                if (
                    not consumed.get("ok")
                    and consumed.get("mode") != "memory_only"
                    and consumed.get("error_code")
                ):
                    # 已消费的批准允许按回执恢复核对，不再次改写审批结论
                    if (
                        consumed.get("error_code") == "approval_consumed"
                        and decision_type == "approve"
                    ):
                        consumed_recovery = True
                        try:
                            from orchestrator_integration.models import (
                                ApprovalRequest as _AR,
                            )

                            row = await sync_to_async(
                                lambda: _AR.objects.filter(
                                    interrupt_id=interrupt_id
                                ).first()
                            )()
                            if row is not None:
                                consumed = {
                                    "ok": True,
                                    "status": row.status,
                                    "decision": row.decision or "approve",
                                    "action_args": row.action_args,
                                    "param_fingerprint": row.param_fingerprint,
                                    "task_id": row.task_id,
                                    "step_id": row.step_id,
                                    "recovery": True,
                                }
                        except Exception:
                            consumed_recovery = False
                    if not consumed.get("ok") and not consumed_recovery:
                        consume_code = str(consumed.get("error_code") or "")
                        if consume_code == "approval_expired" and runtime_task is not None:
                            try:
                                from orchestrator_integration.runtime.lease_service import (
                                    block_expired_approval,
                                )

                                expired = await sync_to_async(block_expired_approval)(
                                    runtime_task,
                                    getattr(agent_runtime, "lease_owner", "") or "",
                                    interrupt_id=interrupt_id,
                                )
                            except Exception:
                                expired = {"error_code": "approval_expired"}
                            yield create_sse_data(
                                {
                                    "type": "task_blocked",
                                    "error_code": "approval_expired",
                                    "status": "blocked",
                                    "task_id": getattr(runtime_task, "public_task_id", "")
                                    or str(getattr(runtime_task, "id", "")),
                                    "message": "审批已过期，未派发写入。请重新发起写入确认。",
                                    "payload": expired,
                                }
                            )
                            yield create_sse_data(
                                {
                                    "type": "complete",
                                    "status": "blocked",
                                    "error_code": "approval_expired",
                                    "task_status": "blocked",
                                }
                            )
                            return
                        try:
                            from orchestrator_integration.runtime.lease_service import (
                                release_lease,
                            )

                            if runtime_task is not None:
                                await sync_to_async(release_lease)(
                                    runtime_task,
                                    getattr(agent_runtime, "lease_owner", "") or "",
                                )
                        except Exception:
                            pass
                        yield create_sse_data(
                            {
                                "type": "error",
                                "error_code": consume_code,
                                "message": f"审批无法消费: {consume_code}",
                            }
                        )
                        yield create_sse_data(
                            {
                                "type": "complete",
                                "status": "blocked",
                                "error_code": consume_code or "blocked",
                            }
                        )
                        return
            except Exception as consume_err:
                logger.warning(
                    "AgentLoopResumeAPI: consume_approval failed: %s", consume_err
                )
                try:
                    from orchestrator_integration.runtime.lease_service import (
                        release_lease,
                    )

                    if runtime_task is not None:
                        await sync_to_async(release_lease)(
                            runtime_task,
                            getattr(agent_runtime, "lease_owner", "") or "",
                        )
                except Exception:
                    pass
                yield create_sse_data(
                    {
                        "type": "error",
                        "error_code": "approval_persist_failed",
                        "message": "审批记录写入失败，未派发已批准写入",
                    }
                )
                yield create_sse_data({"type": "complete", "status": "blocked"})
                return

            write_confirm_pending = get_write_confirm_store().pop(interrupt_id)
            if write_confirm_pending is None and consumed.get("ok") and consumed.get(
                "action_args"
            ):
                write_confirm_pending = {
                    "pending": (consumed.get("action_args") or {}).get("pending"),
                    "mode": (consumed.get("action_args") or {}).get("mode"),
                }
            if write_confirm_pending is None:
                yield create_sse_data(
                    {
                        "type": "error",
                        "message": "写入确认已过期或不存在，请重新发起写入任务",
                    }
                )
                return
            logger.info(
                "AgentLoopResumeAPI: Write confirm resume decision=%s interrupt_id=%s",
                decision_type,
                interrupt_id,
            )

        # 获取工具调用数量（前端传递）
        action_count = resume_data[interrupt_id].get("action_count", 1)

        # 构建 resume 值 - HITL middleware 需要 decisions 格式
        # 为每个 pending 工具调用生成相同的决策
        resume_value = {
            "decisions": [{"type": decision_type} for _ in range(action_count)]
        }

        # 关键后立刻落库（在加载 LLM/MCP/checkpointer 之前），避免确认后界面空转却未保存
        server_executed: Optional[Dict[str, Any]] = None
        exec_project_id = int(project_id) if project_id else 0
        try:
            from langgraph_integration.models import ChatSession as _ChatSession

            _chat = await sync_to_async(
                _ChatSession.objects.filter(session_id=session_id)
                .select_related("project")
                .first
            )()
            if _chat is not None and getattr(_chat, "project_id", None):
                exec_project_id = int(_chat.project_id)
        except Exception:
            pass
        if (
            write_confirm_resume
            and decision_type == "approve"
            and isinstance(write_confirm_pending, dict)
        ):
            try:
                from orchestrator_integration.action_receipt import (
                    apply_action_receipts,
                    sse_events_for_transition,
                )
                from orchestrator_integration.models import AgentTask as _AT
                from orchestrator_integration.write_confirmation import (
                    execute_approved_pending,
                )

                pending_body = write_confirm_pending.get("pending")
                if not isinstance(pending_body, dict):
                    pending_body = {}
                approval_task_id = None
                try:
                    approval_task_id = (consumed or {}).get("task_id")
                except Exception:
                    approval_task_id = None
                if approval_task_id:
                    bound = await sync_to_async(
                        lambda: _AT.objects.filter(pk=approval_task_id).first()
                    )()
                    if bound is not None:
                        runtime_task = bound
                        if agent_runtime is not None:
                            agent_runtime.task = bound
                logger.info(
                    "AgentLoopResumeAPI: executing approved pending before agent "
                    "session=%s project=%s cmds=%s",
                    session_id,
                    exec_project_id,
                    len(
                        pending_body.get("commands")
                        if isinstance(pending_body.get("commands"), list)
                        else (
                            [pending_body]
                            if pending_body.get("command")
                            else []
                        )
                    ),
                )
                # 远端动作在事务外执行
                server_executed = await sync_to_async(execute_approved_pending)(
                    pending_body,
                    user_id=int(user.id),
                    project_id=exec_project_id,
                    chat_session_id=session_id or "",
                    task=runtime_task,
                )
                logger.info(
                    "AgentLoopResumeAPI: server executed approved pending ok=%s err=%s",
                    server_executed.get("ok"),
                    server_executed.get("error_code"),
                )
                # L3：写确认批准同步到 task_plan.pending_auth
                try:
                    if runtime_task is not None:
                        from orchestrator_integration.task_orchestrator.gates import (
                            apply_l3_approval_to_task,
                        )
                        from orchestrator_integration.task_orchestrator.node_runtime import (
                            apply_remount_to_context,
                        )

                        pending_cmds = pending_body.get("commands") or []
                        targets = []
                        for c in pending_cmds if isinstance(pending_cmds, list) else []:
                            if isinstance(c, dict):
                                t = c.get("action") or c.get("target") or ""
                                if t:
                                    targets.append(str(t))
                        # 常见：提交订单等写动作
                        if not targets and isinstance(
                            pending_body.get("action"), str
                        ):
                            targets = [pending_body["action"]]
                        l3 = await sync_to_async(apply_l3_approval_to_task)(
                            runtime_task,
                            approve=True,
                            targets=targets or None,
                        )
                        if l3.get("remount_skills"):
                            apply_remount_to_context(l3.get("remount_skills") or [])
                except Exception as l3_err:
                    logger.debug("L3 approval sync skipped: %s", l3_err)
                items = list(server_executed.get("items") or [])
                if runtime_task is None:
                    yield create_sse_data(
                        {
                            "type": "error",
                            "error_code": "task_missing",
                            "message": "确认后找不到对应任务，不能宣称完成",
                        }
                    )
                    yield create_sse_data(
                        {"type": "complete", "status": "blocked"}
                    )
                    return
                # 回执先落库，再推送首次输出
                transition = await sync_to_async(apply_action_receipts)(
                    runtime_task,
                    items,
                    source="approval_resume",
                    finalize=True,
                    persist_steps=True,
                    lease_owner=getattr(agent_runtime, "lease_owner", "") or "",
                    interrupt_id=interrupt_id or "",
                    release_lease_on_exit=True,
                )
                if agent_runtime is not None:
                    agent_runtime.task = runtime_task
                for item in server_executed.get("results") or []:
                    out_text = ""
                    if isinstance(item, dict):
                        out_text = str(
                            item.get("output") or item.get("error") or ""
                        )
                    if out_text:
                        yield create_sse_data(
                            {
                                "type": "tool_result",
                                "tool_name": "execute_skill_script",
                                "tool_output": out_text,
                                "summary": (
                                    "已批准写入回执已核对"
                                    if server_executed.get("ok")
                                    else "已批准写入未全部成功"
                                )[:200],
                                "step": 0,
                                "approval_executed": True,
                            }
                        )
                for evt in sse_events_for_transition(transition):
                    yield create_sse_data(evt)
                return
            except Exception as exec_err:
                logger.exception(
                    "AgentLoopResumeAPI: execute_approved_pending failed: %s",
                    exec_err,
                )
                server_executed = {
                    "ok": False,
                    "error_code": "server_execute_exception",
                    "message": str(exec_err),
                    "results": [],
                    "items": [],
                }
                try:
                    if runtime_task is not None:
                        from orchestrator_integration.action_receipt import (
                            apply_action_receipts,
                            classify_item_receipt,
                            sse_events_for_transition,
                        )

                        failed_item = classify_item_receipt(
                            "",
                            error=str(exec_err),
                        )
                        transition = await sync_to_async(apply_action_receipts)(
                            runtime_task,
                            [failed_item],
                            source="approval_resume",
                            finalize=True,
                            persist_steps=True,
                            lease_owner=getattr(agent_runtime, "lease_owner", "")
                            or "",
                            interrupt_id=interrupt_id or "",
                            release_lease_on_exit=True,
                        )
                        yield create_sse_data(
                            {
                                "type": "error",
                                "error_code": "server_execute_exception",
                                "message": f"确认后写入执行失败: {exec_err}",
                            }
                        )
                        for evt in sse_events_for_transition(transition):
                            yield create_sse_data(evt)
                        return
                except Exception:
                    pass
                yield create_sse_data(
                    {
                        "type": "error",
                        "error_code": "server_execute_exception",
                        "message": f"确认后写入执行失败: {exec_err}",
                    }
                )
                yield create_sse_data({"type": "complete", "status": "failed"})
                return

        try:
            from orchestrator_integration.behavior_memory import (
                record_hitl_decision_behavior,
            )

            await sync_to_async(record_hitl_decision_behavior)(
                user.id,
                decision_type,
                project_id=exec_project_id or (int(project_id) if project_id else None),
            )
        except Exception as e:
            logger.debug("记录 HITL 行为失败: %s", e)

        try:
            async with get_async_checkpointer() as checkpointer:
                # 3. 获取 LLM 配置
                active_config = await sync_to_async(
                    LLMConfig.objects.filter(is_active=True).first
                )()

                if not active_config:
                    yield create_sse_data(
                        {"type": "error", "message": "没有可用的 LLM 配置"}
                    )
                    return

                context_limit = active_config.context_limit or 128000
                model_name = active_config.name or "gpt-4o"
                llm = await sync_to_async(create_llm_instance)(active_config)
                context_limit = resolve_runtime_context_limit(
                    active_config.context_limit, llm, model_name
                )

                # 4. 加载工具。MCP 等确认原任务需求后再按需加载。
                tools = []

                # 加载知识库工具。未指定时按项目挂载唯一/默认库，不因此改成问答模式。
                _resume_requested_kb = knowledge_base_id
                if not knowledge_base_id and project_id:
                    from knowledge.langgraph_integration import (
                        resolve_project_knowledge_base_id,
                    )

                    resolved_kb = await sync_to_async(
                        resolve_project_knowledge_base_id
                    )(project_id)
                    if resolved_kb:
                        knowledge_base_id = resolved_kb
                        use_knowledge_base = True
                if knowledge_base_id:
                    from orchestrator_integration.knowledge_scope import (
                        resolve_bound_knowledge_base_id,
                    )

                    bound_kb = await sync_to_async(resolve_bound_knowledge_base_id)(
                        knowledge_base_id, project_id, auto_mount=True
                    )
                    knowledge_base_id = bound_kb
                if knowledge_base_id and use_knowledge_base:
                    try:
                        from knowledge.langgraph_integration import (
                            create_knowledge_tool,
                        )

                        kb_tool = await sync_to_async(create_knowledge_tool)(
                            knowledge_base_id=knowledge_base_id, user=user
                        )
                        tools.append(kb_tool)
                        logger.info(
                            f"AgentLoopResumeAPI: ✅ 知识库工具已添加: {kb_tool.name}"
                        )
                    except Exception as e:
                        logger.warning(
                            f"AgentLoopResumeAPI: ❌ Knowledge tool creation failed: {e}"
                        )

                # 加载内置工具（与知识库并存，便于确认后落库）
                # P0：按未完成任务原授权闭环重挂，禁止把「放行工具」甩给用户
                kb_qa_mode = bool(_resume_requested_kb and use_knowledge_base)
                resume_probe_hint = ""
                try:
                    from orchestrator_integration.builtin_tools import (
                        get_builtin_tools,
                    )
                    from orchestrator_integration.skill_zones import (
                        ZONE_BROWSER,
                        zone_skills,
                    )
                    from orchestrator_integration.turn_context import BROWSER_ACTIONS

                    # R13：一次批准不得变成整轮全局写入布尔授权；
                    # 精确动作由 resume 注入消息 + user_confirmed 执行。
                    resume_project_id = int(project_id) if project_id else 0
                    if (
                        not resume_project_id
                        and runtime_task is not None
                        and getattr(runtime_task, "project_id", None)
                    ):
                        resume_project_id = int(runtime_task.project_id)

                    resume_allowlist = None
                    resume_auth = {}
                    resume_stage = ""
                    resume_scope = {}
                    if runtime_task is not None:
                        resume_auth = dict(
                            getattr(runtime_task, "auth_scope", None) or {}
                        )
                        resume_stage = str(
                            getattr(runtime_task, "current_stage", "") or ""
                        )
                        resume_scope = dict(
                            getattr(runtime_task, "task_scope", None) or {}
                        )
                        allow_actions = set(resume_auth.get("allow_actions") or [])
                        is_browser = resume_stage == "browser_interact" or bool(
                            allow_actions & BROWSER_ACTIONS
                        )
                        if is_browser or resume_stage in {
                            "browser_interact",
                            "upload",
                            "cart",
                            "execute",
                            "execute_testcase",
                        }:
                            resume_allowlist = set(zone_skills(ZONE_BROWSER))
                        try:
                            from orchestrator_integration.agent_runtime import (
                                format_probe_hint,
                                probe_browser_resources,
                            )

                            _probe = probe_browser_resources(
                                session_id=str(
                                    resume_scope.get("session_id")
                                    or resume_scope.get("browser_session_id")
                                    or ""
                                ),
                                file_path=str(
                                    resume_scope.get("file_path")
                                    or resume_scope.get("upload_path")
                                    or ""
                                ),
                                target_url=str(resume_scope.get("target_url") or ""),
                            )
                            if _probe and (
                                _probe.get("session_ref")
                                or _probe.get("file_ref")
                                or _probe.get("target_url")
                            ):
                                resume_probe_hint = format_probe_hint(_probe)
                        except Exception as probe_err:
                            logger.warning(
                                "AgentLoopResumeAPI: resume probe failed: %s",
                                probe_err,
                            )

                    # 写库确认按钮批准后：本轮工具闭包放行写入（服务端已/将执行 pending；
                    # 若模型补一枪同快照也不再被「本轮拒绝」误伤）
                    resume_write_approved = bool(
                        write_confirm_resume and decision_type == "approve"
                    )
                    builtin_tools = get_builtin_tools(
                        user_id=user.id,
                        project_id=resume_project_id,
                        test_case_id=None,
                        chat_session_id=session_id,
                        user_write_approved=resume_write_approved,
                        allowed_skill_names=resume_allowlist,
                        allow_execute=True,
                        include_meta_tools=True,
                    )
                    tools.extend(builtin_tools)
                    # 确保执行通道存在（即使后续裁剪也不丢）
                    have_names = {getattr(t, "name", "") for t in tools}
                    for mt in list(builtin_tools):
                        name = getattr(mt, "name", "")
                        if name in {
                            "execute_skill_script",
                            "request_tool_expansion",
                            "request_executor_heal",
                            "assert_task_postcondition",
                            "report_task_blocked",
                            "read_skill_content",
                        } and name not in have_names:
                            tools.append(mt)
                            have_names.add(name)
                    logger.info(
                        "AgentLoopResumeAPI: Added %s builtin tools allowlist=%s "
                        "stage=%s%s",
                        len(builtin_tools),
                        sorted(resume_allowlist) if resume_allowlist else None,
                        resume_stage or None,
                        " (与知识库并存)" if kb_qa_mode else "",
                    )
                except Exception as e:
                    logger.warning(
                        f"AgentLoopResumeAPI: Builtin tools loading failed: {e}"
                    )

                try:
                    from orchestrator_integration.mcp_load_policy import (
                        demand_needs_mcp_tools,
                        load_mcp_tools_for_demand,
                        remember_mcp_loaded,
                    )

                    resume_zone = ""
                    resume_allow_execute = True
                    _resume_allowlist = locals().get("resume_allowlist")
                    _resume_stage = str(locals().get("resume_stage") or "")
                    if runtime_task is not None:
                        facts_r = dict(getattr(runtime_task, "facts", None) or {})
                        resume_zone = str(
                            facts_r.get("skill_zone")
                            or facts_r.get("zone_id")
                            or ""
                        )
                        resume_allow_execute = bool(
                            _resume_allowlist
                            or _resume_stage not in {"", "kb_qa", "answer"}
                        )
                    _need_mcp = demand_needs_mcp_tools(
                        message=str(
                            getattr(runtime_task, "goal", "") or ""
                        ),
                        zone_id=resume_zone,
                        allow_execute=resume_allow_execute,
                        resume_task=runtime_task,
                    )
                    if _need_mcp:
                        mcp_tools = await load_mcp_tools_for_demand(
                            needed=True,
                            user_id=user.id,
                            project_id=project_id,
                            session_id=session_id,
                        )
                        if mcp_tools:
                            tools.extend(mcp_tools)
                            logger.info(
                                "AgentLoopResumeAPI: Loaded %s MCP tools after demand",
                                len(mcp_tools),
                            )
                            if runtime_task is not None:
                                await sync_to_async(remember_mcp_loaded)(
                                    runtime_task, mcp_tools
                                )
                except Exception as e:
                    logger.warning(f"AgentLoopResumeAPI: MCP tools loading failed: {e}")

                # 5. 获取工具名列表和中间件配置
                # 尝试从 ChatSession 关联的 prompt 获取系统提示词，用于精确计算 overhead
                resume_system_prompt = None
                try:
                    chat_session = await sync_to_async(
                        ChatSession.objects.filter(session_id=session_id).select_related("prompt").first
                    )()
                    if chat_session and chat_session.prompt and chat_session.prompt.content:
                        resume_system_prompt = chat_session.prompt.content
                except Exception:
                    pass
                from orchestrator_integration.evidence_integrity import (
                    EVIDENCE_INTEGRITY_HINT,
                    RESUME_EXEC_HINT,
                )

                resume_system_prompt = (
                    (resume_system_prompt or "").rstrip()
                    + "\n\n"
                    + _KB_PRIORITY_HINT
                    + "\n\n"
                    + _TASK_LANGUAGE_HINT
                    + "\n\n"
                    + EVIDENCE_INTEGRITY_HINT
                    + "\n\n"
                    + RESUME_EXEC_HINT
                    + (("\n\n" + resume_probe_hint) if resume_probe_hint else "")
                ).strip()

                tool_names = [t.name for t in tools] if tools else []
                middleware = await sync_to_async(get_middleware_from_config)(
                    active_config,
                    llm,
                    user=user,
                    session_id=session_id,
                    all_tool_names=tool_names,
                    tools=tools,
                    system_prompt=resume_system_prompt,
                )

                # 6. 创建 agent
                if agent_runtime and agent_runtime.task is not None:
                    from orchestrator_integration.runtime_progress import RuntimeProgressMiddleware
                    from orchestrator_integration.context_summarization import (
                        bind_summarization_task,
                    )

                    middleware.append(RuntimeProgressMiddleware(agent_runtime.task.pk))
                    bind_summarization_task(middleware, agent_runtime.task.pk)

                agent = create_agent(
                    llm,
                    tools,
                    checkpointer=checkpointer,
                    middleware=middleware,
                )

                # R18：从任务记录补齐 project，复用首次 checkpoint 线程
                resume_pid = project_id
                if (not resume_pid) and runtime_task is not None:
                    resume_pid = getattr(runtime_task, "project_id", None) or ""
                thread_id = (
                    f"{user.id}_{resume_pid}_{session_id}"
                    if resume_pid
                    else session_id
                )
                if runtime_task is not None:
                    try:
                        scope = dict(runtime_task.task_scope or {})
                        if scope.get("checkpoint_ref"):
                            thread_id = str(scope.get("checkpoint_ref"))
                        else:
                            scope["checkpoint_ref"] = thread_id
                            runtime_task.task_scope = scope
                            await sync_to_async(runtime_task.save)(
                                update_fields=["task_scope", "updated_at"]
                            )
                    except Exception:
                        pass
                from orchestrator_integration.task_execution_config import (
                    graph_recursion_limit_for_budget,
                )

                _tool_budget = (runtime_task.budget or {}).get(
                    "max_tool_actions",
                    (runtime_task.budget or {}).get("max_tool_steps", 30),
                ) if runtime_task is not None else 30
                config = {
                    "configurable": {"thread_id": thread_id},
                    "recursion_limit": graph_recursion_limit_for_budget(
                        _tool_budget
                    ),
                }

                # 6.1 恢复执行前，先修复历史消息（配对错误 + 风险工具输出）
                await _sanitize_history_before_model_call(
                    agent=agent,
                    invoke_config=config,
                    log_prefix="AgentLoopResumeAPI",
                )

                # 7. 构建输入：写库确认走新 HumanMessage；否则 Command(resume=...)
                # 批准写入已在进入 checkpointer 前由服务端执行（见上方 early return）
                if write_confirm_resume:
                    resume_input: Any = {
                        "messages": [
                            HumanMessage(
                                content=build_resume_user_message(
                                    decision_type,
                                    write_confirm_pending,
                                    server_executed=server_executed,
                                )
                            )
                        ]
                    }
                else:
                    resume_input = Command(resume=resume_value)

                # 8. 步骤跟踪状态
                step_count = 0
                interrupt_detected = False

                # 9. 流式执行
                try:
                    async for stream_mode, chunk in agent.astream(
                        resume_input,
                        config=config,
                        stream_mode=["updates", "messages"],
                    ):
                        if stream_mode == "updates":
                            # 检查中断事件 (HITL) - resume 后可能又触发新的中断
                            if isinstance(chunk, dict) and "__interrupt__" in chunk:
                                interrupt_info = chunk["__interrupt__"]
                                logger.info(
                                    f"AgentLoopResumeAPI: HITL interrupt detected after resume: {interrupt_info}"
                                )

                                action_requests = []
                                new_interrupt_id = None

                                if isinstance(interrupt_info, (list, tuple)):
                                    interrupts_list = list(interrupt_info)
                                else:
                                    interrupts_list = [interrupt_info]

                                for intr in interrupts_list:
                                    if hasattr(intr, "id"):
                                        new_interrupt_id = intr.id
                                    elif isinstance(intr, dict) and "id" in intr:
                                        new_interrupt_id = intr["id"]

                                    intr_value = (
                                        getattr(intr, "value", intr)
                                        if hasattr(intr, "value")
                                        else intr
                                    )
                                    if isinstance(intr_value, dict):
                                        ars = intr_value.get("action_requests", [])
                                    elif hasattr(intr_value, "action_requests"):
                                        ars = intr_value.action_requests
                                    else:
                                        ars = []

                                    for ar in ars:
                                        if isinstance(ar, dict):
                                            action_requests.append(
                                                {
                                                    "name": ar.get(
                                                        "name",
                                                        ar.get(
                                                            "action_name", "unknown"
                                                        ),
                                                    ),
                                                    "args": ar.get(
                                                        "arguments", ar.get("args", {})
                                                    ),
                                                    "description": ar.get(
                                                        "description", ""
                                                    ),
                                                }
                                            )
                                        else:
                                            action_requests.append(
                                                {
                                                    "name": getattr(
                                                        ar, "name", "unknown"
                                                    ),
                                                    "args": getattr(
                                                        ar,
                                                        "arguments",
                                                        getattr(ar, "args", {}),
                                                    ),
                                                    "description": getattr(
                                                        ar, "description", ""
                                                    ),
                                                }
                                            )

                                if action_requests:
                                    # 获取用户工具偏好，为 always_reject 的工具添加 auto_reject 标记
                                    user_approvals = await sync_to_async(
                                        get_user_tool_approvals
                                    )(user, session_id)
                                    for ar in action_requests:
                                        tool_name = ar.get("name", "")
                                        if (
                                            user_approvals.get(tool_name)
                                            == "always_reject"
                                        ):
                                            ar["auto_reject"] = True
                                            logger.info(
                                                f"AgentLoopResumeAPI: Tool {tool_name} marked as auto_reject"
                                            )

                                    interrupt_detected = True
                                    yield create_sse_data(
                                        {
                                            "type": "interrupt",
                                            "interrupt_id": new_interrupt_id
                                            or str(id(interrupt_info)),
                                            "action_requests": action_requests,
                                            "session_id": session_id,
                                            "thread_id": thread_id,
                                        }
                                    )

                            # 检测工具调用开始
                            elif isinstance(chunk, dict):
                                for node_name, node_output in chunk.items():
                                    if node_name in {"agent", "model"} and isinstance(
                                        node_output, dict
                                    ):
                                        messages = node_output.get("messages", [])
                                        for msg in messages:
                                            if (getattr(msg, "additional_kwargs", None) or {}).get("runtime_report"):
                                                yield create_sse_data({"type": "final_answer", "content": str(msg.content or "")})
                                            if (
                                                hasattr(msg, "tool_calls")
                                                and msg.tool_calls
                                            ):
                                                step_count += 1
                                                tool_names_in_step = [
                                                    tc.get("name", "unknown")
                                                    if isinstance(tc, dict)
                                                    else getattr(tc, "name", "unknown")
                                                    for tc in msg.tool_calls
                                                ]
                                                # RC08：resume 步进续租
                                                try:
                                                    if (
                                                        agent_runtime
                                                        and agent_runtime.task
                                                        is not None
                                                    ):
                                                        await sync_to_async(
                                                            agent_runtime.heartbeat
                                                        )()
                                                except Exception as hb_err:
                                                    logger.debug(
                                                        "resume lease heartbeat failed: %s",
                                                        hb_err,
                                                    )
                                                yield create_sse_data(
                                                    {
                                                        "type": "step_start",
                                                        "step": step_count,
                                                        "max_steps": self.MAX_STEPS,
                                                        "tools": tool_names_in_step,
                                                    }
                                                )

                                    elif node_name == "tools" and isinstance(
                                        node_output, dict
                                    ):
                                        tool_messages = node_output.get("messages", [])
                                        for tool_msg in tool_messages:
                                            if hasattr(tool_msg, "content"):
                                                content = tool_msg.content
                                                tool_name = getattr(
                                                    tool_msg, "name", None
                                                ) or getattr(
                                                    tool_msg, "tool_name", "unknown"
                                                )

                                                events, write_confirm = (
                                                    _tool_result_sse_events(
                                                        tool_name=tool_name
                                                        or "unknown",
                                                        content=content,
                                                        step_count=step_count,
                                                        session_id=session_id,
                                                        thread_id=thread_id,
                                                        tool_call_id=str(getattr(tool_msg, "tool_call_id", "") or ""),
                                                        task=(
                                                            agent_runtime.task
                                                            if agent_runtime
                                                            else runtime_task
                                                        ),
                                                    )
                                                )
                                                for event in events:
                                                    if event.get("type") == "interrupt":
                                                        interrupt_detected = True
                                                    yield create_sse_data(event)
                                                if agent_runtime and agent_runtime.task is not None:
                                                    from orchestrator_integration.runtime_progress import progress_event
                                                    yield create_sse_data(await sync_to_async(progress_event)(agent_runtime.task.pk))
                                                if write_confirm:
                                                    logger.info(
                                                        "AgentLoopResumeAPI: Write confirm interrupt emitted"
                                                    )
                                                    try:
                                                        from orchestrator_integration.agent_runtime import (
                                                            park_for_approval,
                                                        )
                                                        from orchestrator_integration.write_confirmation import (
                                                            _persist_approval_request,
                                                        )

                                                        interrupt_evt = next(
                                                            (
                                                                e
                                                                for e in events
                                                                if e.get("type")
                                                                == "interrupt"
                                                            ),
                                                            {},
                                                        )
                                                        pending = (
                                                            (interrupt_evt.get("action_requests") or [{}])[0]
                                                            .get("args", {})
                                                            .get("pending")
                                                            or {}
                                                        )
                                                        await sync_to_async(
                                                            _persist_approval_request
                                                        )(
                                                            interrupt_id=str(
                                                                interrupt_evt.get(
                                                                    "interrupt_id"
                                                                )
                                                                or ""
                                                            ),
                                                            session_id=session_id,
                                                            tool_name=tool_name
                                                            or "execute_skill_script",
                                                            pending=pending
                                                            if isinstance(pending, dict)
                                                            else {},
                                                            task=(
                                                                agent_runtime.task
                                                                if agent_runtime
                                                                else runtime_task
                                                            ),
                                                            summary=str(
                                                                (
                                                                    interrupt_evt.get(
                                                                        "action_requests"
                                                                    )
                                                                    or [{}]
                                                                )[0]
                                                                .get("args", {})
                                                                .get("summary")
                                                                or ""
                                                            ),
                                                            mode=str(
                                                                (
                                                                    interrupt_evt.get(
                                                                        "action_requests"
                                                                    )
                                                                    or [{}]
                                                                )[0]
                                                                .get("args", {})
                                                                .get("mode")
                                                                or "confirm"
                                                            ),
                                                        )
                                                        if (
                                                            agent_runtime
                                                            and agent_runtime.task
                                                            is not None
                                                        ):
                                                            await sync_to_async(
                                                                park_for_approval
                                                            )(
                                                                agent_runtime.task,
                                                                interrupt_id=str(
                                                                    interrupt_evt.get(
                                                                        "interrupt_id"
                                                                    )
                                                                    or ""
                                                                ),
                                                            )
                                                    except Exception as park_err:
                                                        logger.warning(
                                                            "resume park_for_approval failed: %s",
                                                            park_err,
                                                        )
                                        if step_count > 0:
                                            yield create_sse_data(
                                                {
                                                    "type": "step_complete",
                                                    "step": step_count,
                                                }
                                            )

                        elif stream_mode == "messages":
                            # LLM Token 流式输出
                            # messages 模式返回元组 (token, metadata)
                            if isinstance(chunk, tuple) and len(chunk) >= 1:
                                token = chunk[0]
                                meta = (
                                    chunk[1]
                                    if len(chunk) > 1 and isinstance(chunk[1], dict)
                                    else {}
                                )
                                node = (
                                    meta.get("langgraph_node")
                                    or meta.get("checkpoint_ns")
                                    or ""
                                )
                                if node and any(
                                    skip in str(node)
                                    for skip in ("tools", "ToolNode", "summarization")
                                ):
                                    continue
                                if hasattr(token, "content") and token.content:
                                    token_type = type(token).__name__
                                    if "ToolMessage" in token_type:
                                        continue
                                    content = token.content
                                    if isinstance(content, list):
                                        content = "".join(
                                            (
                                                c.get("text", "")
                                                if isinstance(c, dict)
                                                else (c if isinstance(c, str) else "")
                                            )
                                            for c in content
                                        )
                                    if content:
                                        yield create_sse_data(
                                            {"type": "stream", "data": content}
                                        )
                            elif hasattr(chunk, "content") and chunk.content:
                                chunk_type = type(chunk).__name__
                                if "ToolMessage" not in chunk_type:
                                    yield create_sse_data(
                                        {"type": "stream", "data": chunk.content}
                                    )

                        if interrupt_detected:
                            logger.info(
                                "AgentLoopResumeAPI: stop astream after interrupt "
                                "session=%s",
                                session_id,
                            )
                            break

                except Exception:
                    # Match initial execution: graph failure must not enter
                    # the success/QA finalization path.
                    raise

                # 10. 处理结束状态
                # 无论是否发生 interrupt，都需要计算和发送 context_update
                try:
                    current_state = await agent.aget_state(config)
                    all_messages = (
                        current_state.values.get("messages", [])
                        if current_state.values
                        else []
                    )
                    resume_final_text = ""
                    for msg in reversed(all_messages or []):
                        if isinstance(msg, AIMessage) and not getattr(msg, "tool_calls", None):
                            content = msg.content
                            if isinstance(content, list):
                                content = "".join(
                                    c.get("text", "") if isinstance(c, dict)
                                    else (c if isinstance(c, str) else "")
                                    for c in content
                                )
                            resume_final_text = str(content or "").strip()
                            if resume_final_text:
                                break
                    resume_executor_mounted = any(
                        getattr(t, "name", "") == "execute_skill_script"
                        for t in (tools or [])
                    )
                    resume_original_final_text = resume_final_text
                    from orchestrator_integration.final_response_policy import (
                        correction_for_executor_deferral,
                        requests_user_to_remount_executor,
                    )

                    from orchestrator_integration.execution_loop_control import (
                        should_complete_kb_qa_from_knowledge,
                    )
                    from orchestrator_integration.final_response_policy import (
                        should_correct_executor_deferral,
                    )
                    resume_pure_knowledge_qa = should_complete_kb_qa_from_knowledge(
                        runtime_task, response_text=resume_final_text
                    )
                    if should_correct_executor_deferral(
                        resume_final_text, pure_knowledge_qa=resume_pure_knowledge_qa
                    ):
                        resume_final_text = correction_for_executor_deferral(
                            executor_mounted=resume_executor_mounted
                        )
                        await _persist_corrected_final_message(
                            agent,
                            config,
                            resume_original_final_text,
                            resume_final_text,
                            "AgentLoopResumeAPI",
                        )
                        yield create_sse_data(
                            {
                                "type": "final_answer",
                                "content": resume_final_text,
                                "response_locale": "zh-CN",
                            }
                        )

                    # 获取当前上下文 token 使用量（优先 usage_metadata，回退估算）
                    input_tokens, output_tokens, total_tokens = (
                        calculate_context_tokens(
                            all_messages, model_name,
                            tools=tools, system_prompt=resume_system_prompt,
                        )
                    )

                    yield create_sse_data(
                        {
                            "type": "context_update",
                            "context_token_count": total_tokens,
                            "context_limit": context_limit,
                        }
                    )

                    # 记录 Token 使用量到 ChatSession + TokenUsageRecord
                    if input_tokens > 0 or output_tokens > 0:
                        # 提取缓存命中信息
                        cache_read_tokens = 0
                        for msg in reversed(all_messages):
                            if hasattr(msg, "usage_metadata") and msg.usage_metadata:
                                cache_info = msg.usage_metadata.get("input_token_details", {})
                                cache_read_tokens = cache_info.get("cache_read", 0) or 0
                                break

                        await sync_to_async(
                            AgentLoopStreamAPIView()._update_session_token_usage
                        )(
                            session_id, input_tokens, output_tokens,
                            cache_read_tokens=cache_read_tokens,
                            user_id=user.id,
                            project_id=int(project_id) if project_id else None,
                            usage_already_recorded=bool(agent_runtime and agent_runtime.task),
                        )
                        logger.info(
                            "AgentLoopResumeAPI: Token usage - input=%d, output=%d, cache_read=%d",
                            input_tokens, output_tokens, cache_read_tokens,
                        )
                except Exception as e:
                    logger.warning(
                        f"AgentLoopResumeAPI: Failed to calculate token count: {e}"
                    )

                if interrupt_detected:
                    logger.info(
                        "AgentLoopResumeAPI: New interrupt detected after resume"
                    )
                else:
                    # R16：resume 与首次共用强制最终验收
                    try:
                        if agent_runtime and agent_runtime.task is not None:
                            from orchestrator_integration.agent_loop_finalize import (
                                RuntimeSession,
                                finalize_task_acceptance,
                            )

                            resume_session = RuntimeSession(
                                runtime=agent_runtime,
                                commission=None,
                                stage_specs=[],
                                auth_scope=getattr(
                                    agent_runtime.task, "auth_scope", None
                                )
                                or {},
                                final_response=resume_original_final_text,
                                executor_mounted=resume_executor_mounted,
                                pure_knowledge_qa=resume_pure_knowledge_qa,
                            )
                            # commission 缺失时用任务元数据构造最小收尾
                            class _TmpCommission:
                                pass

                            tmp = _TmpCommission()
                            tmp.post_condition = "resume_finalize"
                            tmp.playbook_id = str(
                                (agent_runtime.task.task_scope or {}).get(
                                    "playbook_id"
                                )
                                or "browser_act"
                            )
                            tmp.last_tool_results = []
                            tmp.task_id = (
                                agent_runtime.task.public_task_id
                                or str(agent_runtime.task.id)
                            )
                            resume_session.commission = tmp
                            acceptance, fin_events = await sync_to_async(
                                finalize_task_acceptance
                            )(resume_session)
                            for fe in fin_events:
                                yield create_sse_data(fe)
                            yield create_sse_data(
                                {
                                    "type": "complete",
                                    "total_steps": step_count,
                                    "decision": decision_type,
                                    "status": (
                                        "completed"
                                        if acceptance.get("ok")
                                        else "blocked"
                                    ),
                                    "acceptance": acceptance,
                                }
                            )
                        else:
                            yield create_sse_data(
                                {
                                    "type": "complete",
                                    "total_steps": step_count,
                                    "decision": decision_type,
                                }
                            )
                    except Exception as fin_err:
                        logger.warning(
                            "AgentLoopResumeAPI: finalize failed: %s", fin_err
                        )
                        yield create_sse_data(
                            {
                                "type": "complete",
                                "total_steps": step_count,
                                "decision": decision_type,
                            }
                        )

                yield "data: [DONE]\n\n"

        except Exception as e:
            friendly_error = get_user_friendly_llm_error(e)
            if friendly_error:
                logger.warning(
                    "AgentLoopResumeAPI: Friendly model error. session_id=%s, error_code=%s, message=%s",
                    session_id,
                    friendly_error.get("error_code"),
                    friendly_error.get("message"),
                )
                yield create_sse_data(_build_sse_error_event(e))
            else:
                logger.exception(
                    "AgentLoopResumeAPI: Error in resume stream for session %s",
                    session_id,
                )
                yield create_sse_data({"type": "error", "message": str(e)})
            # Persist failure before releasing the resumed task's lease.
            try:
                from orchestrator_integration.task_state_closure import close_task_after_stream

                failed_task = getattr(agent_runtime, "task", None) or runtime_task
                if failed_task is not None:
                    failed_closure = await sync_to_async(close_task_after_stream)(
                        failed_task, tool_error=True, executor_crashed=True,
                        lease_owner=(
                            str(getattr(agent_runtime, "lease_owner", "") or "")
                            if agent_runtime is not None
                            else ""
                        ),
                        acceptance={
                            "ok": False,
                            "root_cause": getattr(e, "code", "stream_exception"),
                            "reasons": [f"续跑执行异常: {type(e).__name__}: {e}"],
                        },
                    )
                    failed_status = failed_closure.get("status") or "blocked"
                    yield create_sse_data({
                        "type": "task_blocked" if failed_status == "blocked" else "task_status",
                        "task_id": getattr(failed_task, "public_task_id", ""),
                        "status": failed_status, "closure": failed_closure,
                        "acceptance": failed_closure.get("acceptance"),
                    })
                    yield create_sse_data({
                        "type": "complete", "status": failed_status,
                        "task_status": failed_status, "closure": failed_closure,
                    })
                yield "data: [DONE]\n\n"
            except Exception as closure_error:
                logger.warning("resume exception-path closure failed: %s", closure_error, exc_info=True)
        finally:
            # RC08：resume 结束释放租约（审批停放除外）
            try:
                if agent_runtime is not None and getattr(
                    agent_runtime, "task", None
                ) is not None:
                    st = str(getattr(agent_runtime.task, "status", "") or "")
                    if st != "awaiting_approval":
                        await sync_to_async(agent_runtime.release)()
            except Exception as rel_err:
                logger.debug("resume finally release_lease failed: %s", rel_err)

    async def post(self, request, *args, **kwargs):
        """处理 HITL resume 请求 - 返回 SSE 流式响应"""
        # 1. 认证
        try:
            user = await self.authenticate_request(request)
            request.user = user
        except AuthenticationFailed as e:
            return StreamingHttpResponse(
                iter(
                    [create_sse_data({"type": "error", "message": str(e), "code": 401})]
                ),
                content_type="text/event-stream; charset=utf-8",
                status=401,
            )

        # 2. 解析请求
        try:
            body_data = json.loads(request.body.decode("utf-8"))
        except json.JSONDecodeError as e:
            return StreamingHttpResponse(
                iter(
                    [
                        create_sse_data(
                            {
                                "type": "error",
                                "message": f"Invalid JSON: {e}",
                                "code": 400,
                            }
                        )
                    ]
                ),
                content_type="text/event-stream; charset=utf-8",
                status=400,
            )

        session_id = body_data.get("session_id")
        project_id = body_data.get("project_id")
        resume_data = body_data.get("resume", {})
        # 知识库参数（用于 resume 时重新加载知识库工具）
        knowledge_base_id = body_data.get("knowledge_base_id")
        use_knowledge_base = body_data.get("use_knowledge_base", False)

        if not session_id:
            return StreamingHttpResponse(
                iter(
                    [
                        create_sse_data(
                            {
                                "type": "error",
                                "message": "session_id is required",
                                "code": 400,
                            }
                        )
                    ]
                ),
                content_type="text/event-stream; charset=utf-8",
                status=400,
            )

        if not resume_data:
            return StreamingHttpResponse(
                iter(
                    [
                        create_sse_data(
                            {
                                "type": "error",
                                "message": "resume data is required",
                                "code": 400,
                            }
                        )
                    ]
                ),
                content_type="text/event-stream; charset=utf-8",
                status=400,
            )

        logger.info(
            "LLM_CHAT resume user_id=%s project_id=%s session_id=%s kb_id=%s",
            user.id,
            project_id,
            session_id,
            knowledge_base_id,
        )

        # 3. 返回 SSE 流式响应
        async def async_generator():
            async for chunk in self._create_resume_stream_generator(
                user,
                session_id,
                project_id,
                resume_data,
                knowledge_base_id,
                use_knowledge_base,
            ):
                yield chunk

        return sse_response(async_generator)
