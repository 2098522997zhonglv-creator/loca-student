"""上下文摘要护栏：摘要仅作内部上下文，失败占位不入聊天/任务指令。

LangChain SummarizationMiddleware 在长工具环场景可能：
1. 用 HumanMessage 注入 “Here is a summary…” → 同步后显示为用户气泡
2. trim 失败时用 “Previous conversation was too long to summarize.” 替换历史

本模块用 TaskAwareSummarizationMiddleware：
- 失败摘要跳过压缩，保留原历史
- 成功摘要以 SystemMessage 写入，并附带任务结构化状态
- 已泄漏的 HumanMessage 摘要可识别并剥离展示/指令
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable, Dict, List, Optional

from langchain.agents.middleware import SummarizationMiddleware
from langchain_core.messages import HumanMessage, RemoveMessage, SystemMessage
from langgraph.graph.message import REMOVE_ALL_MESSAGES

logger = logging.getLogger(__name__)

SUMMARY_PREFIX = "Here is a summary of the conversation to date:"
FAILED_SUMMARY_MARKERS = (
    "Previous conversation was too long to summarize.",
    "No previous conversation history.",
)
INTERNAL_SUMMARY_SOURCE = "summarization"

TASK_AWARE_SUMMARY_PROMPT = """你正在压缩企业 Agent 的执行上下文。摘要只供模型内部续跑，不会展示给用户。

必须保留并结构化写出（有则写，无则写「无」）：
1. 任务目标（goal）
2. 当前阶段 / 检查点（stage / checkpoints）
3. 业务进度（completed/expected）与工具预算（used/max）
4. 已取得的证据摘要与缺口（evidence / missing）
5. 已授权 Skill / 待审批工具（auth / grants）
6. 阻塞原因与恢复条件（若有）

不要编造业务成功；不要把工具调用次数当成业务完成。
用简洁中文要点列表，控制在 400 字内。

对话摘录：
{messages}
"""


def _message_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)
    return str(content)


def is_context_summary_text(text: str = "") -> bool:
    """识别摘要/失败占位文本（含已泄漏的英文气泡）。"""
    blob = (text or "").strip()
    if not blob:
        return False
    if SUMMARY_PREFIX in blob:
        return True
    if "summary of the conversation to date" in blob.lower():
        return True
    for marker in FAILED_SUMMARY_MARKERS:
        if marker in blob:
            return True
    if blob.startswith("[内部上下文摘要]") or blob.startswith("[任务状态快照]"):
        return True
    return False


def is_internal_summary_message(msg: Any) -> bool:
    """判断消息是否为摘要中间件产物或已泄漏的摘要 HumanMessage。"""
    kwargs = getattr(msg, "additional_kwargs", None) or {}
    if kwargs.get("lc_source") == INTERNAL_SUMMARY_SOURCE:
        return True
    if kwargs.get("internal_context_summary") is True:
        return True
    meta = kwargs.get("metadata") if isinstance(kwargs.get("metadata"), dict) else {}
    if meta.get("lc_source") == INTERNAL_SUMMARY_SOURCE:
        return True
    return is_context_summary_text(_message_text(getattr(msg, "content", "")))


def is_leaked_summary_user_message(msg: Any) -> bool:
    """HumanMessage 形态的摘要泄漏：不应展示为用户，也不应作为用户指令。"""
    if not isinstance(msg, HumanMessage):
        return False
    return is_internal_summary_message(msg)


def build_task_state_snapshot(task) -> str:
    """压缩时保留的结构化任务状态（目标/检查点/进度/证据/授权）。"""
    if task is None:
        return ""
    try:
        from orchestrator_integration.task_state_closure import (
            incomplete_checkpoints,
            public_progress_view,
        )
    except Exception:
        public_progress_view = None  # type: ignore
        incomplete_checkpoints = None  # type: ignore

    budget = dict(getattr(task, "budget", None) or {})
    auth = dict(getattr(task, "auth_scope", None) or {})
    facts = dict(getattr(task, "facts", None) or {})
    lines = [
        "[任务状态快照]",
        f"goal: {str(getattr(task, 'goal', '') or '')[:240]}",
        f"status: {getattr(task, 'status', '')}",
        f"stage: {getattr(task, 'current_stage', '')}",
        (
            f"budget: tools={budget.get('used_tool_actions', 0)}/"
            f"{budget.get('max_tool_actions', '?')} "
            f"business={budget.get('completed_business_steps', 0)}/"
            f"{budget.get('expected_business_steps', '?')}"
        ),
    ]
    if public_progress_view:
        try:
            view = public_progress_view(task)
            lines.append(
                f"phase: {view.get('phase')} label={view.get('phase_label')}"
            )
            biz = view.get("business_progress") or {}
            lines.append(
                f"business_progress: {biz.get('text') or biz}"
            )
        except Exception:
            pass
    if incomplete_checkpoints:
        try:
            chk = incomplete_checkpoints(task)
            if chk.get("incomplete"):
                lines.append(
                    "missing_evidence: "
                    + "; ".join((chk.get("reasons") or [])[:5])
                )
        except Exception:
            pass
    grants = auth.get("granted_skills") or auth.get("effective_allowlist") or []
    if grants:
        lines.append(f"granted_skills: {list(grants)[:12]}")
    awaiting = auth.get("awaiting_approval") or facts.get("awaiting_tool_approval")
    if awaiting:
        lines.append(f"awaiting_approval: {awaiting}")
    blockers = facts.get("blockers") or facts.get("last_blocker")
    if blockers:
        lines.append(f"blockers: {str(blockers)[:240]}")
    return "\n".join(lines)


class TaskAwareSummarizationMiddleware(SummarizationMiddleware):
    """失败占位不替换历史；摘要用 SystemMessage；可绑定任务状态快照。"""

    def __init__(self, *args, task_pk: Optional[int] = None, **kwargs):
        prompt = kwargs.pop("summary_prompt", None) or TASK_AWARE_SUMMARY_PROMPT
        super().__init__(*args, summary_prompt=prompt, **kwargs)
        self._task_pk = task_pk

    def bind_task(self, task_pk: Optional[int]) -> None:
        self._task_pk = task_pk

    def _record_summary_latency(self, started: float) -> None:
        task = self._load_task()
        if task is None:
            return
        try:
            from orchestrator_integration.latency_attribution import record_latency

            record_latency(
                task,
                summary_ms=max(0, int((time.monotonic() - started) * 1000)),
            )
        except Exception:
            logger.debug("record summary latency skipped", exc_info=True)

    def _load_task(self):
        if not self._task_pk:
            return None
        try:
            from orchestrator_integration.models import AgentTask

            return AgentTask.objects.filter(pk=self._task_pk).first()
        except Exception:
            return None

    def _is_failed_summary(self, summary: str) -> bool:
        text = (summary or "").strip()
        if not text:
            return True
        for marker in FAILED_SUMMARY_MARKERS:
            if marker in text:
                return True
        if text.startswith("Error generating summary:"):
            return True
        return False

    def _trim_messages_for_summary(self, messages: list) -> list:
        trimmed = super()._trim_messages_for_summary(messages)
        if trimmed:
            return trimmed
        # LangChain bug：长工具环无 HumanMessage 落在 trim 窗口 → 空列表。
        # 重试时去掉 start_on="human"，仅用于生成摘要文本。
        try:
            from langchain_core.messages.utils import trim_messages

            if self.trim_tokens_to_summarize is None:
                return list(messages)
            return list(
                trim_messages(
                    messages,
                    max_tokens=self.trim_tokens_to_summarize,
                    token_counter=self.token_counter,
                    strategy="last",
                    allow_partial=True,
                    include_system=True,
                )
            )
        except Exception:
            return list(messages[-20:]) if messages else []

    def _build_new_messages(self, summary: str) -> list:  # type: ignore[override]
        task_snap = build_task_state_snapshot(self._load_task())
        body = (summary or "").strip()
        content_parts = ["[内部上下文摘要]", body]
        if task_snap:
            content_parts.extend(["", task_snap])
        content = "\n".join(content_parts)
        return [
            SystemMessage(
                content=content,
                additional_kwargs={
                    "lc_source": INTERNAL_SUMMARY_SOURCE,
                    "internal_context_summary": True,
                    "metadata": {
                        "lc_source": INTERNAL_SUMMARY_SOURCE,
                        "hide_from_chat": True,
                    },
                },
            )
        ]

    def _sanitize_leaked_summaries(self, messages: list) -> Optional[Dict[str, Any]]:
        """把已泄漏的摘要 HumanMessage 改成 SystemMessage，避免当作用户指令。"""
        changed = False
        rebuilt: List[Any] = []
        for msg in messages:
            if is_leaked_summary_user_message(msg):
                changed = True
                text = _message_text(getattr(msg, "content", ""))
                rebuilt.append(
                    SystemMessage(
                        content=(
                            text
                            if text.startswith("[内部上下文摘要]")
                            else f"[内部上下文摘要]\n{text}"
                        ),
                        id=getattr(msg, "id", None),
                        additional_kwargs={
                            "lc_source": INTERNAL_SUMMARY_SOURCE,
                            "internal_context_summary": True,
                            "metadata": {
                                "lc_source": INTERNAL_SUMMARY_SOURCE,
                                "hide_from_chat": True,
                                "sanitized_from_human": True,
                            },
                        },
                    )
                )
            else:
                rebuilt.append(msg)
        if not changed:
            return None
        return {
            "messages": [
                RemoveMessage(id=REMOVE_ALL_MESSAGES),
                *rebuilt,
            ]
        }

    def before_model(self, state, runtime):  # type: ignore[override]
        messages = state["messages"]
        self._ensure_message_ids(messages)

        sanitized = self._sanitize_leaked_summaries(messages)
        if sanitized is not None:
            # 先清洗泄漏，本轮暂不叠加压缩，避免一次替换过多
            return sanitized

        total_tokens = self.token_counter(messages)
        if not self._should_summarize(messages, total_tokens):
            return None

        cutoff_index = self._determine_cutoff_index(messages)
        if cutoff_index <= 0:
            return None

        messages_to_summarize, preserved_messages = self._partition_messages(
            messages, cutoff_index
        )
        started = time.monotonic()
        summary = self._create_summary(messages_to_summarize)
        self._record_summary_latency(started)
        if self._is_failed_summary(summary):
            logger.warning(
                "TaskAwareSummarization: skip replace on failed summary placeholder"
            )
            return None

        new_messages = self._build_new_messages(summary)
        return {
            "messages": [
                RemoveMessage(id=REMOVE_ALL_MESSAGES),
                *new_messages,
                *preserved_messages,
            ]
        }

    async def abefore_model(self, state, runtime):  # type: ignore[override]
        messages = state["messages"]
        self._ensure_message_ids(messages)

        sanitized = self._sanitize_leaked_summaries(messages)
        if sanitized is not None:
            return sanitized

        total_tokens = self.token_counter(messages)
        if not self._should_summarize(messages, total_tokens):
            return None

        cutoff_index = self._determine_cutoff_index(messages)
        if cutoff_index <= 0:
            return None

        messages_to_summarize, preserved_messages = self._partition_messages(
            messages, cutoff_index
        )
        started = time.monotonic()
        summary = await self._acreate_summary(messages_to_summarize)
        self._record_summary_latency(started)
        if self._is_failed_summary(summary):
            logger.warning(
                "TaskAwareSummarization: skip replace on failed summary placeholder (async)"
            )
            return None

        new_messages = self._build_new_messages(summary)
        return {
            "messages": [
                RemoveMessage(id=REMOVE_ALL_MESSAGES),
                *new_messages,
                *preserved_messages,
            ]
        }


def bind_summarization_task(middleware_list: List[Any], task_pk: Optional[int]) -> None:
    """在创建 agent 后把任务主键绑到摘要中间件。"""
    if not task_pk:
        return
    for mw in middleware_list or []:
        bind = getattr(mw, "bind_task", None)
        if callable(bind):
            try:
                bind(task_pk)
            except Exception:
                logger.debug("bind_summarization_task failed", exc_info=True)
