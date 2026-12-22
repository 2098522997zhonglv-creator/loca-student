"""
LangGraph与知识库集成模块
提供RAG功能的LangGraph节点和状态管理
"""
import time
from typing import List, Dict, Any, TypedDict, Annotated
from langchain_core.documents import Document as LangChainDocument
from langchain_core.messages import HumanMessage, AIMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import StateGraph, END, START
from langgraph.graph.message import add_messages
from .models import KnowledgeBase
from .services import KnowledgeBaseService
import logging

logger = logging.getLogger(__name__)


class RAGState(TypedDict):
    """RAG状态定义"""
    messages: Annotated[List, add_messages]
    question: str
    knowledge_base_id: str
    context: List[Dict[str, Any]]
    answer: str
    retrieval_time: float
    generation_time: float
    total_time: float
    # 新增字段
    project_id: str
    user_id: str
    thread_id: str
    use_knowledge_base: bool
    similarity_threshold: float
    top_k: int


class KnowledgeRAGService:
    """知识库RAG服务"""

    def __init__(self, llm: ChatOpenAI):
        self.llm = llm
        self.graph = self._build_rag_graph()

    def _build_rag_graph(self) -> StateGraph:
        """构建RAG图"""
        graph_builder = StateGraph(RAGState)

        # 添加节点
        graph_builder.add_node("retrieve", self._retrieve_node)
        graph_builder.add_node("generate", self._generate_node)

        # 设置边
        graph_builder.add_edge(START, "retrieve")
        graph_builder.add_edge("retrieve", "generate")
        graph_builder.add_edge("generate", END)

        return graph_builder.compile()

    def _retrieve_node(self, state: RAGState) -> Dict[str, Any]:
        """检索节点"""
        start_time = time.time()

        try:
            # 检查是否需要使用知识库
            if not state.get("use_knowledge_base", True):
                logger.info("跳过知识库检索")
                return {
                    "context": [],
                    "retrieval_time": time.time() - start_time
                }

            # 获取知识库
            knowledge_base_id = state.get("knowledge_base_id")
            if not knowledge_base_id:
                logger.warning("未提供知识库ID")
                return {
                    "context": [],
                    "retrieval_time": time.time() - start_time
                }

            knowledge_base = KnowledgeBase.objects.get(id=knowledge_base_id)
            service = KnowledgeBaseService(knowledge_base)

            # 获取检索参数
            top_k = state.get("top_k", 5)
            similarity_threshold = state.get("similarity_threshold", 0.3)

            # 统一检索增强（含 Query Rewrite）
            search_results = service.enhanced_search(
                state["question"], top_k=top_k, similarity_threshold=similarity_threshold
            )

            retrieval_time = time.time() - start_time

            logger.info(f"检索完成: 找到 {len(search_results)} 个相关片段，耗时 {retrieval_time:.3f}s")

            return {
                "context": search_results,
                "retrieval_time": retrieval_time
            }

        except Exception as e:
            logger.error(f"检索失败: {e}")
            return {
                "context": [],
                "retrieval_time": time.time() - start_time
            }

    def _generate_node(self, state: RAGState) -> Dict[str, Any]:
        """生成节点"""
        start_time = time.time()

        try:
            # 构建上下文
            context_sources = state.get("context", [])
            context_text = ""

            if context_sources:
                # 构建详细的上下文信息
                context_parts = []
                for i, result in enumerate(context_sources[:5], 1):
                    content = result.get("content", "")
                    score = result.get("similarity_score", 0.0)
                    metadata = result.get("metadata", {})
                    source = metadata.get("source", "未知来源")

                    context_parts.append(f"[来源{i}: {source} (相似度: {score:.2f})]\n{content}")

                context_text = "\n\n".join(context_parts)

            # 构建提示
            if context_text:
                system_prompt = """你是一个智能助手，请基于提供的上下文信息回答用户的问题。

请遵循以下原则：
1. 优先使用上下文信息中的内容回答问题
2. 如果上下文信息不足以完整回答问题，请明确说明
3. 保持回答准确、简洁且有帮助
4. 可以适当引用来源信息
5. 如果问题与上下文完全无关，请说明并提供一般性建议

上下文信息：
{context}"""

                messages = [
                    SystemMessage(content=system_prompt.format(context=context_text)),
                    HumanMessage(content=state["question"])
                ]

                logger.info(f"使用知识库上下文生成回答，上下文长度: {len(context_text)}")
            else:
                system_prompt = """你是一个智能助手，请回答用户的问题。
由于没有找到相关的知识库信息，请基于你的一般知识回答，并明确说明这不是基于特定文档的回答。"""

                messages = [
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=state["question"])
                ]

                logger.info("未找到相关上下文，使用一般知识回答")

            # 生成回答
            response = self.llm.invoke(messages)
            generation_time = time.time() - start_time

            logger.info(f"回答生成完成，耗时 {generation_time:.3f}s")

            return {
                "answer": response.content,
                "generation_time": generation_time,
                "messages": [AIMessage(content=response.content)]
            }

        except Exception as e:
            logger.error(f"生成回答失败: {e}")
            error_message = "抱歉，生成回答时出现错误。请稍后重试。"
            return {
                "answer": error_message,
                "generation_time": time.time() - start_time,
                "messages": [AIMessage(content=error_message)]
            }

    def query(self, question: str, knowledge_base_id: str = None, user=None,
              project_id: str = None, thread_id: str = None,
              use_knowledge_base: bool = True, similarity_threshold: float = 0.3,
              top_k: int = 5) -> Dict[str, Any]:
        """执行RAG查询"""
        start_time = time.time()

        initial_state = {
            "messages": [HumanMessage(content=question)],
            "question": question,
            "knowledge_base_id": knowledge_base_id or "",
            "context": [],
            "answer": "",
            "retrieval_time": 0.0,
            "generation_time": 0.0,
            "total_time": 0.0,
            # 新增参数
            "project_id": project_id or "",
            "user_id": str(user.id) if user else "",
            "thread_id": thread_id or "",
            "use_knowledge_base": use_knowledge_base,
            "similarity_threshold": similarity_threshold,
            "top_k": top_k
        }

        try:
            logger.info(f"开始RAG查询: {question[:50]}...")
            logger.info(f"知识库ID: {knowledge_base_id}, 使用知识库: {use_knowledge_base}")

            # 执行图
            final_state = self.graph.invoke(initial_state)

            # 计算总时间
            total_time = time.time() - start_time
            final_state["total_time"] = total_time

            logger.info(f"RAG查询完成，总耗时: {total_time:.3f}s")

            # 记录查询日志
            if user and knowledge_base_id:
                self._log_query(final_state, user)

            return final_state

        except Exception as e:
            logger.error(f"RAG查询失败: {e}")
            error_response = {
                "question": question,
                "answer": "抱歉，查询过程中出现错误。",
                "context": [],
                "retrieval_time": 0.0,
                "generation_time": 0.0,
                "total_time": time.time() - start_time
            }
            return error_response

    def _log_query(self, state: RAGState, user):
        """记录查询日志"""
        try:
            from .models import QueryLog

            knowledge_base = KnowledgeBase.objects.get(id=state["knowledge_base_id"])

            QueryLog.objects.create(
                knowledge_base=knowledge_base,
                user=user,
                query=state["question"],
                response=state["answer"],
                retrieved_chunks=[{
                    'content': result['content'][:200] + '...' if len(result['content']) > 200 else result['content'],
                    'metadata': result.get('metadata', {}),
                    'score': result.get('similarity_score', 0.0)
                } for result in state["context"]],
                similarity_scores=[result.get('similarity_score', 0.0) for result in state["context"]],
                retrieval_time=state["retrieval_time"],
                generation_time=state["generation_time"],
                total_time=state["total_time"]
            )
        except Exception as e:
            logger.error(f"记录查询日志失败: {e}")


class LangGraphKnowledgeIntegration:
    """LangGraph对话系统的知识库集成"""

    def __init__(self, llm: ChatOpenAI):
        self.llm = llm
        self.rag_service = ConversationalRAGService(llm)

    def create_knowledge_enhanced_agent(self, project_id: str, knowledge_base_id: str = None):
        """创建知识库增强的对话代理"""
        from langgraph.graph import StateGraph, END, START
        from typing import TypedDict, Annotated, List
        from langchain_core.messages import AnyMessage
        from langgraph.graph.message import add_messages

        class AgentState(TypedDict):
            messages: Annotated[List[AnyMessage], add_messages]
            project_id: str
            knowledge_base_id: str
            use_knowledge_base: bool

        def should_use_knowledge_base(state: AgentState) -> str:
            """判断是否需要使用知识库"""
            if not state.get("use_knowledge_base", True):
                return "chat_only"

            if not state.get("knowledge_base_id"):
                return "chat_only"

            # 获取最新的用户消息
            user_messages = [msg for msg in state["messages"]
                           if hasattr(msg, 'type') and msg.type == 'human']

            if not user_messages:
                return "chat_only"

            latest_message = user_messages[-1].content

            # 简单的关键词检测，判断是否需要知识库
            knowledge_keywords = [
                "什么是", "如何", "怎么", "为什么", "解释", "定义",
                "原理", "方法", "步骤", "流程", "文档", "资料"
            ]

            if any(keyword in latest_message for keyword in knowledge_keywords):
                return "rag_chat"
            else:
                return "chat_only"

        def rag_chat_node(state: AgentState) -> AgentState:
            """RAG增强的对话节点"""
            try:
                # 获取最新的用户消息
                user_messages = [msg for msg in state["messages"]
                               if hasattr(msg, 'type') and msg.type == 'human']

                if not user_messages:
                    return state

                latest_message = user_messages[-1].content

                # 执行RAG查询
                rag_result = self.rag_service.query(
                    question=latest_message,
                    knowledge_base_id=state.get("knowledge_base_id"),
                    use_knowledge_base=True,
                    similarity_threshold=0.6,
                    top_k=3
                )

                # 更新消息
                new_messages = rag_result.get("messages", [])
                return {
                    "messages": new_messages
                }

            except Exception as e:
                logger.error(f"RAG对话节点失败: {e}")
                # 降级到普通对话
                return chat_only_node(state)

        def chat_only_node(state: AgentState) -> AgentState:
            """纯对话节点"""
            try:
                response = self.llm.invoke(state["messages"])
                return {
                    "messages": [response]
                }
            except Exception as e:
                logger.error(f"对话节点失败: {e}")
                from langchain_core.messages import AIMessage
                error_msg = AIMessage(content="抱歉，我遇到了一些问题，请稍后重试。")
                return {
                    "messages": [error_msg]
                }

        # 构建图
        graph_builder = StateGraph(AgentState)

        # 添加节点
        graph_builder.add_node("rag_chat", rag_chat_node)
        graph_builder.add_node("chat_only", chat_only_node)

        # 设置条件边
        graph_builder.add_conditional_edges(
            START,
            should_use_knowledge_base,
            {
                "rag_chat": "rag_chat",
                "chat_only": "chat_only"
            }
        )

        # 设置结束边
        graph_builder.add_edge("rag_chat", END)
        graph_builder.add_edge("chat_only", END)

        return graph_builder.compile()

    def get_project_knowledge_bases(self, project_id: str) -> List[Dict[str, Any]]:
        """获取项目的知识库列表"""
        try:
            from projects.models import Project
            project = Project.objects.get(id=project_id)
            knowledge_bases = project.knowledge_bases.filter(is_active=True)

            return [{
                "id": str(kb.id),
                "name": kb.name,
                "description": kb.description,
                "document_count": kb.documents.filter(status='completed').count(),
                "created_at": kb.created_at.isoformat()
            } for kb in knowledge_bases]

        except Exception as e:
            logger.error(f"获取项目知识库失败: {e}")
            return []


class ConversationalRAGService(KnowledgeRAGService):
    """对话式RAG服务，支持多轮对话"""

    def _build_rag_graph(self) -> StateGraph:
        """构建对话式RAG图"""
        graph_builder = StateGraph(RAGState)

        # 添加节点
        graph_builder.add_node("analyze_query", self._analyze_query_node)
        graph_builder.add_node("retrieve", self._retrieve_node)
        graph_builder.add_node("generate", self._conversational_generate_node)

        # 设置边
        graph_builder.add_edge(START, "analyze_query")
        graph_builder.add_edge("analyze_query", "retrieve")
        graph_builder.add_edge("retrieve", "generate")
        graph_builder.add_edge("generate", END)

        return graph_builder.compile()

    def _analyze_query_node(self, state: RAGState) -> Dict[str, Any]:
        """查询分析节点，处理对话历史"""
        try:
            # 获取最新的用户消息
            user_messages = [msg for msg in state["messages"] if isinstance(msg, HumanMessage)]
            if user_messages:
                latest_question = user_messages[-1].content
                return {"question": latest_question}
            else:
                return {"question": state.get("question", "")}
        except Exception as e:
            logger.error(f"查询分析失败: {e}")
            return {"question": state.get("question", "")}

    def _conversational_generate_node(self, state: RAGState) -> Dict[str, Any]:
        """对话式生成节点，考虑对话历史"""
        start_time = time.time()

        try:
            # 构建上下文
            context_text = "\n\n".join([
                result["content"] for result in state["context"][:3]
            ])

            # 构建对话历史
            conversation_history = []
            for msg in state["messages"][:-1]:  # 排除最新的用户消息
                if isinstance(msg, (HumanMessage, AIMessage)):
                    conversation_history.append(msg)

            # 构建提示
            if context_text:
                system_prompt = """你是一个智能助手，请基于提供的上下文信息和对话历史回答用户的问题。
请保持回答准确、简洁且有帮助。如果上下文中没有相关信息，请明确说明。

上下文信息：
{context}"""

                messages = [SystemMessage(content=system_prompt.format(context=context_text))]
                messages.extend(conversation_history)
                messages.append(HumanMessage(content=state["question"]))
            else:
                system_prompt = "你是一个智能助手，请基于对话历史回答用户的问题。如果没有足够的信息，请说明。"
                messages = [SystemMessage(content=system_prompt)]
                messages.extend(conversation_history)
                messages.append(HumanMessage(content=state["question"]))

            # 生成回答
            response = self.llm.invoke(messages)
            generation_time = time.time() - start_time

            return {
                "answer": response.content,
                "generation_time": generation_time,
                "messages": state["messages"] + [AIMessage(content=response.content)]
            }

        except Exception as e:
            logger.error(f"对话式生成回答失败: {e}")
            error_message = "抱歉，生成回答时出现错误。"
            return {
                "answer": error_message,
                "generation_time": time.time() - start_time,
                "messages": state["messages"] + [AIMessage(content=error_message)]
            }


def resolve_project_knowledge_base_id(project_id):
    """未指定知识库时，按项目挂载唯一启用库，或名称中含「默认」的那一个。

    多个启用库且没有唯一默认名时不猜测，调用方应禁止 knowledge_search。
    """
    if project_id in (None, "", 0, "0"):
        return None
    try:
        pid = int(project_id)
    except (TypeError, ValueError):
        return None
    from knowledge.models import KnowledgeBase

    rows = list(
        KnowledgeBase.objects.filter(project_id=pid, is_active=True)
        .order_by("created_at")
        .only("id", "name")[:12]
    )
    if not rows:
        logger.info("项目 %s 没有启用的知识库，不挂载 knowledge_search", pid)
        return None
    named = [row for row in rows if "默认" in (row.name or "")]
    if len(named) == 1:
        chosen = named[0]
        reason = "named_default"
    elif len(rows) == 1:
        chosen = rows[0]
        reason = "only_active"
    else:
        logger.info(
            "项目 %s 有 %s 个启用知识库且无唯一默认名，禁止自动挂载",
            pid,
            len(rows),
        )
        return None
    logger.info(
        "自动挂载项目知识库 project=%s id=%s name=%s reason=%s",
        pid,
        chosen.id,
        chosen.name,
        reason,
    )
    return str(chosen.id)


def unavailable_knowledge_search_tool():
    """未配置知识库、且不在冻结授权内时的占位工具。

    模型仍可能点选 knowledge_search。此处直接说明知识库不可用，
    并要求改走已授权的 loca-stude / api-automation / ui-automation。
    """
    from langchain_core.tools import tool

    @tool
    def knowledge_search(query: str) -> str:
        """知识库未配置或未授权时的说明。不要用它代替用例查询或浏览器执行。"""
        _ = query
        return (
            "【禁止调用 knowledge_search】本轮未挂载知识库。"
            "不要再调用 knowledge_search，也不要把 knowledge_search 传给 read_skill_content。"
            "环境地址用 get_env_configs；页面操作用浏览器；用例查询用已授权的主路径。"
            "不要因知识库缺失而阻塞执行，也不要为此申请扩权。"
        )

    knowledge_search.name = "knowledge_search"
    return knowledge_search


def create_knowledge_tool(
    knowledge_base_id: str,
    user,
    similarity_threshold: float = 0.3,
    top_k: int = 5,
):
    """创建知识库工具，用于Agent调用"""
    from langchain_core.tools import tool

    # 兜底：避免前端传 0 / None 导致检索异常
    try:
        similarity_threshold = float(similarity_threshold)
    except (TypeError, ValueError):
        similarity_threshold = 0.3
    try:
        top_k = max(1, min(int(top_k), 20))
    except (TypeError, ValueError):
        top_k = 5

    @tool
    def knowledge_search(query: str) -> str:
        """
        搜索当前会话绑定的知识库，获取需求/业务文档相关片段。
        回答项目内业务、接口、流程、规则类问题时必须优先使用本工具。

        Args:
            query: 搜索查询字符串（尽量包含功能名、模块名等关键词）

        Returns:
            str: 搜索结果，包含相关文档内容
        """
        try:
            logger.info(
                "知识库工具被调用: kb=%s threshold=%s top_k=%s query=%s",
                knowledge_base_id,
                similarity_threshold,
                top_k,
                (query or "")[:50],
            )

            # 同任务复用已确认检索：无新信息时不重复查
            try:
                import hashlib

                from orchestrator_integration.telemetry_context import (
                    get_telemetry_context,
                )

                ctx = get_telemetry_context()
                tid = getattr(ctx, "runtime_task_id", None)
                if tid:
                    from orchestrator_integration.models import AgentTask
                    from orchestrator_integration.knowledge_scope import (
                        knowledge_base_document_version,
                    )

                    task = AgentTask.objects.filter(pk=tid).first()
                    if task is not None:
                        doc_version = knowledge_base_document_version(knowledge_base_id)
                        qkey = hashlib.sha1(
                            f"{knowledge_base_id}|{doc_version}|{(query or '').strip().lower()}".encode(
                                "utf-8"
                            )
                        ).hexdigest()[:16]
                        facts = dict(task.facts or {})
                        # 查前站：已入账销售站 -web 后停止继续烧 knowledge_search
                        try:
                            from orchestrator_integration.goal_artifacts import (
                                extract_branch_token,
                                is_plausible_sales_web_host,
                                is_product_frontend_lookup_goal,
                                propose_storefront_candidate,
                                sales_site_rank_key,
                            )

                            goal_txt = str(
                                facts.get("goal")
                                or getattr(task, "goal", "")
                                or ""
                            )
                            if is_product_frontend_lookup_goal(goal_txt, facts):
                                disc = (
                                    facts.get("discovery_evidence")
                                    if isinstance(
                                        facts.get("discovery_evidence"), dict
                                    )
                                    else {}
                                )
                                branch = extract_branch_token(goal_txt, facts)
                                hosts = [
                                    str(h)
                                    for h in (
                                        disc.get("storefront_web_hosts") or []
                                    )
                                ]
                                plausible = sorted(
                                    [
                                        h
                                        for h in hosts
                                        if is_plausible_sales_web_host(h, branch)
                                        or is_plausible_sales_web_host(h, "")
                                    ],
                                    key=sales_site_rank_key,
                                )
                                kb_n = int(
                                    facts.get("lookup_kb_search_count") or 0
                                )
                                cand = propose_storefront_candidate(
                                    goal_txt, facts
                                )
                                # 已有候选/前台 URL，或已检索过：同一步内禁止重复 knowledge_search
                                already_ready = bool(
                                    cand
                                    or facts.get("lookup_candidate_ready")
                                    or facts.get("frontend_url")
                                    or (
                                        isinstance(disc, dict)
                                        and disc.get("frontend_url")
                                    )
                                )
                                # 仅有 custom-/https- 假主机时不跳过，继续检索品牌站
                                if (plausible and kb_n >= 1) or (
                                    already_ready and (plausible or kb_n >= 1)
                                ):
                                    logger.info(
                                        "知识库跳过(查前站已有-web) kb=%s hosts=%s "
                                        "kb_n=%s cand=%s",
                                        knowledge_base_id,
                                        len(plausible),
                                        kb_n,
                                        (cand or "")[:80],
                                    )
                                    host_ex = (
                                        plausible[0]
                                        if plausible
                                        else "(candidate)"
                                    )
                                    return (
                                        "【查前站已入账销售站 -web，停止继续 "
                                        "knowledge_search】\n"
                                        f"已见主机示例：{host_ex}\n"
                                        + (
                                            f"请单次 page.goto 打开：{cand}\n"
                                            if cand
                                            else "请拼单个 site-branch-web + url_key 打开。\n"
                                        )
                                        + "timeout≤25000 + domcontentloaded；"
                                        "console.log HTTP/FINAL_URL/TITLE/H1/SCREENSHOT；"
                                        "禁止 sites[] / cands[] for 循环；"
                                        "同一步勿重复 knowledge_search。"
                                    )
                        except Exception as _lookup_cap_err:
                            logger.debug(
                                "lookup kb cap skipped: %s", _lookup_cap_err
                            )
                        cache = dict(facts.get("knowledge_search_cache") or {})
                        hit = cache.get(qkey)
                        if isinstance(hit, dict) and (
                            hit.get("text") or hit.get("empty")
                        ):
                            logger.info(
                                "知识库缓存命中 kb=%s qkey=%s empty=%s",
                                knowledge_base_id,
                                qkey,
                                bool(hit.get("empty")),
                            )
                            prefix = "【复用本任务已确认检索，未重复查询】\n"
                            cached_text = str(hit.get("text") or "")
                            if hit.get("empty"):
                                return prefix + (
                                    cached_text or "上次同条件检索无新命中，已跳过重复查询。"
                                )
                            from orchestrator_integration.behavior_memory import (
                                shrink_repeated_kb_hits,
                            )

                            shrunk, sources = shrink_repeated_kb_hits(
                                cached_text,
                                list(facts.get("kb_sources_loaded") or []),
                            )
                            if sources != list(facts.get("kb_sources_loaded") or []):
                                facts["kb_sources_loaded"] = sources[-24:]
                                AgentTask.objects.filter(pk=task.pk).update(
                                    facts=facts
                                )
                            return prefix + shrunk
            except Exception as cache_err:
                logger.debug("knowledge_search cache lookup skipped: %s", cache_err)

            # 获取知识库
            knowledge_base = KnowledgeBase.objects.get(id=knowledge_base_id)
            service = KnowledgeBaseService(knowledge_base)

            # 工具侧关闭 rewrite/rerank：预检索已检索；显式再搜时优先低延迟，避免 Reranker 卡死对话
            search_results = service.enhanced_search(
                query,
                top_k=top_k,
                similarity_threshold=similarity_threshold,
                enable_rewrite=False,
                enable_rerank=False,
            )

            if not search_results:
                from collections import Counter
                from .models import Document
                from .services import VectorStoreManager

                counts = dict(
                    Counter(
                        Document.objects.filter(
                            knowledge_base_id=knowledge_base_id
                        ).values_list("status", flat=True)
                    )
                )
                points = 0
                try:
                    vm = VectorStoreManager(knowledge_base)
                    points = vm._collection_points_count(vm._get_collection_name())
                except Exception:
                    points = -1

                logger.warning(
                    "知识库工具无命中 kb_id=%s doc_status=%s points=%s",
                    knowledge_base_id,
                    counts,
                    points,
                )
                if points < 0:
                    from .health import build_kb_unavailable_message

                    empty_msg = build_kb_unavailable_message()
                elif not counts:
                    empty_msg = "当前知识库没有文档，请先上传或同步文档后再查询。"
                elif counts.get("completed", 0) == 0:
                    empty_msg = (
                        f"当前知识库没有「已完成」的文档（状态分布: {counts}）。"
                        "请到知识库详情中重新处理文档，或执行重建索引。"
                    )
                elif points == 0:
                    empty_msg = (
                        "知识库文档已存在，但向量索引为空（Qdrant 点数=0）。"
                        "请在知识库详情执行「重建索引」后再提问。"
                    )
                else:
                    empty_msg = (
                        f"未检索到与「{query}」足够相似的片段"
                        f"（阈值={similarity_threshold}, top_k={top_k}, 向量点数={points}）。"
                        "可尝试换关键词，或降低相似度阈值后重试；若刚同步文档请先重建索引。"
                    )
                try:
                    from orchestrator_integration.behavior_memory import (
                        product_center_page_guide,
                    )

                    guide = product_center_page_guide(query)
                    if guide and guide not in empty_msg:
                        empty_msg = guide + "\n\n" + empty_msg
                except Exception:
                    pass
                # 负缓存：同条件空结果不重复烧检索
                try:
                    import hashlib
                    from django.utils import timezone as _tz

                    from orchestrator_integration.models import AgentTask
                    from orchestrator_integration.telemetry_context import (
                        get_telemetry_context,
                    )

                    ctx = get_telemetry_context()
                    tid = getattr(ctx, "runtime_task_id", None)
                    if tid:
                        task = AgentTask.objects.filter(pk=tid).first()
                        if task is not None:
                            from orchestrator_integration.knowledge_scope import (
                                knowledge_base_document_version,
                            )

                            doc_version = knowledge_base_document_version(
                                knowledge_base_id
                            )
                            qkey = hashlib.sha1(
                                f"{knowledge_base_id}|{doc_version}|{(query or '').strip().lower()}".encode(
                                    "utf-8"
                                )
                            ).hexdigest()[:16]
                            facts = dict(task.facts or {})
                            cache = dict(facts.get("knowledge_search_cache") or {})
                            cache[qkey] = {
                                "query": (query or "")[:200],
                                "text": empty_msg[:2000],
                                "empty": True,
                                "document_version": doc_version,
                                "updated_at": _tz.now().isoformat(),
                            }
                            facts["knowledge_search_cache"] = cache
                            AgentTask.objects.filter(pk=task.pk).update(facts=facts)
                except Exception:
                    pass
                return empty_msg

            # 格式化结果（返回全部 top_k，避免材料多却只看见 3 条）
            formatted_results = []
            from orchestrator_integration.knowledge_scope import format_source_label

            for i, result in enumerate(search_results[:top_k], 1):
                content = result.get("content", "")
                score = result.get("similarity_score", 0.0)
                metadata = result.get("metadata", {}) or {}
                source = format_source_label(
                    metadata, fallback=metadata.get("source", "未知来源")
                )

                # 将相似度转换为百分比显示
                similarity_percentage = score * 100
                formatted_results.append(
                    f"[结果{i}] (相似度: {similarity_percentage:.1f}%, 来源: {source})\n{content}"
                )

            result_text = "\n\n".join(formatted_results)
            try:
                from orchestrator_integration.behavior_memory import (
                    account_host_isolation_for_query,
                    product_center_page_guide,
                    shrink_repeated_kb_hits,
                )

                guide = product_center_page_guide(query)
                accounts = account_host_isolation_for_query(query)
                prefix_bits = [bit for bit in (guide, accounts) if bit]
                if prefix_bits:
                    prefix_text = "\n\n".join(prefix_bits)
                    if prefix_text not in result_text:
                        result_text = prefix_text + "\n\n" + result_text
                from orchestrator_integration.models import AgentTask as _ATKb
                from orchestrator_integration.telemetry_context import (
                    get_telemetry_context as _gtc_kb,
                )

                _tid = getattr(_gtc_kb(), "runtime_task_id", None)
                if _tid:
                    _task_kb = _ATKb.objects.filter(pk=_tid).first()
                    if _task_kb is not None:
                        _facts_kb = dict(_task_kb.facts or {})
                        result_text, _sources = shrink_repeated_kb_hits(
                            result_text,
                            list(_facts_kb.get("kb_sources_loaded") or []),
                        )
                        _facts_kb["kb_sources_loaded"] = _sources[-24:]
                        _ATKb.objects.filter(pk=_task_kb.pk).update(facts=_facts_kb)
            except Exception:
                pass
            logger.info(f"知识库工具返回 {len(search_results)} 个结果")
            try:
                from orchestrator_integration.credential_refs import (
                    redact_secrets_for_model,
                )

                kb_project = getattr(knowledge_base, "project", None)
                result_text = redact_secrets_for_model(
                    result_text, project=kb_project
                )
            except Exception:
                pass

            try:
                import hashlib
                from django.utils import timezone as _tz

                from orchestrator_integration.telemetry_context import (
                    get_telemetry_context,
                )

                ctx = get_telemetry_context()
                tid = getattr(ctx, "runtime_task_id", None)
                if tid and result_text:
                    from orchestrator_integration.models import AgentTask
                    from orchestrator_integration.knowledge_scope import (
                        knowledge_base_document_version,
                    )

                    task = AgentTask.objects.filter(pk=tid).first()
                    if task is not None:
                        doc_version = knowledge_base_document_version(knowledge_base_id)
                        qkey = hashlib.sha1(
                            f"{knowledge_base_id}|{doc_version}|{(query or '').strip().lower()}".encode(
                                "utf-8"
                            )
                        ).hexdigest()[:16]
                        facts = dict(task.facts or {})
                        cache = dict(facts.get("knowledge_search_cache") or {})
                        cache[qkey] = {
                            "query": (query or "")[:200],
                            "text": result_text[:8000],
                            "updated_at": _tz.now().isoformat(),
                        }
                        # 控制缓存体积
                        if len(cache) > 20:
                            for k in list(cache.keys())[: len(cache) - 20]:
                                cache.pop(k, None)
                        facts["knowledge_search_cache"] = cache
                        facts["lookup_kb_search_count"] = int(
                            facts.get("lookup_kb_search_count") or 0
                        ) + 1
                        # 入口 URL 入账（供检查点证据）
                        try:
                            from orchestrator_integration.execute_flow_guard import (
                                absorb_discovery_into_facts,
                            )

                            facts = absorb_discovery_into_facts(
                                facts,
                                result_text,
                                skill_name="knowledge_search",
                                command=f"knowledge_search:{query}",
                                stage_id=str(
                                    getattr(task, "current_stage", "") or ""
                                ),
                            )
                        except Exception:
                            pass
                        AgentTask.objects.filter(pk=task.pk).update(facts=facts)
            except Exception as cache_write_err:
                logger.debug(
                    "knowledge_search cache write skipped: %s", cache_write_err
                )

            return result_text

        except Exception as e:
            from .health import build_kb_unavailable_message, is_connection_error

            logger.error(f"知识库工具调用失败: {e}")
            if is_connection_error(e):
                return build_kb_unavailable_message(e)
            err = str(e)
            # Collection 不存在：清理缓存并给出可操作提示
            if "does not exist" in err or "not found" in err.lower() or "Collection" in err:
                from .services import VectorStoreManager
                VectorStoreManager.clear_cache(knowledge_base_id)
                return (
                    "知识库向量索引暂不可用（集合缺失或未重建）。"
                    "请在知识库中重新处理文档，或执行重建索引。"
                )
            return build_kb_unavailable_message(e)

    # 设置工具的名称和描述
    knowledge_search.name = "knowledge_search"
    knowledge_search.description = (
        "搜索当前绑定知识库中的需求/业务文档。"
        "用户询问功能规则、接口、流程、环境地址、原型说明、测试点等项目资料时优先使用；"
        "若系统已注入足够的预检索结果则可直接作答，无需重复调用。"
        "不要用平台 Skill/get_projects 代替知识库检索来回答文档事实。"
    )

    return knowledge_search
