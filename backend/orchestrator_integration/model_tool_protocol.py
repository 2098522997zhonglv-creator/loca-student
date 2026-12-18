"""Validate complete model tool calls before LangGraph dispatches any tool."""
from __future__ import annotations

import logging
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, SystemMessage

logger = logging.getLogger(__name__)


class ModelToolProtocolError(RuntimeError):
    code = "model_tool_protocol_invalid"


def _mounted_tool_names(tools) -> set:
    names = set()
    for tool in tools or []:
        if isinstance(tool, dict):
            name = tool.get("name") or (tool.get("function") or {}).get("name")
        else:
            name = getattr(tool, "name", "")
        if name:
            names.add(name)
    return names


def rewrite_unmounted_tool_calls(response, tools):
    """未挂载工具名改成一次明确说明，避免协议错误直接结束任务。

    空名称、重复 ID、非法参数仍交给 validate 拒绝。
    """
    names = _mounted_tool_names(tools)
    available = "、".join(sorted(names)) if names else "（无）"
    changed = False
    new_result = []
    for message in getattr(response, "result", None) or []:
        if not isinstance(message, AIMessage) or not (message.tool_calls or []):
            new_result.append(message)
            continue
        kept = []
        unknown = []
        for call in message.tool_calls:
            name = call.get("name")
            if isinstance(name, str) and name.strip() and name not in names:
                unknown.append(name)
            else:
                kept.append(call)
        if not unknown:
            new_result.append(message)
            continue
        changed = True
        notice = (
            "本轮不能调用未挂载的工具："
            + "、".join(unknown)
            + "。当前可用工具："
            + available
            + "。请改用可用工具，或直接根据已有资料回答。"
        )
        if kept:
            new_result.append(message.model_copy(update={"tool_calls": kept, "content": notice}))
        else:
            new_result.append(AIMessage(content=notice))
    if not changed:
        return response
    try:
        return response.__class__(result=new_result)
    except Exception:
        response.result = new_result
        return response


def validate_model_tool_calls(response, tools):
    names = _mounted_tool_names(tools)
    ids = set()
    for message in response.result:
        if not isinstance(message, AIMessage):
            continue
        if message.invalid_tool_calls:
            raise ModelToolProtocolError("模型工具参数解析失败")
        calls = message.tool_calls or []
        if message.response_metadata.get("finish_reason") == "tool_calls" and not calls:
            raise ModelToolProtocolError("模型声明调用工具但未提供调用内容")
        for call in calls:
            name, call_id = call.get("name"), call.get("id")
            if not isinstance(name, str) or not name.strip():
                raise ModelToolProtocolError("模型工具调用缺少名称")
            if name not in names:
                raise ModelToolProtocolError("模型返回了未挂载的工具名称")
            if not isinstance(call_id, str) or not call_id.strip():
                raise ModelToolProtocolError("模型工具调用缺少字符串 ID")
            if call_id in ids:
                raise ModelToolProtocolError("模型工具调用 ID 重复")
            if not isinstance(call.get("args"), dict):
                raise ModelToolProtocolError("模型工具参数必须为对象")
            ids.add(call_id)


class ModelToolProtocolMiddleware(AgentMiddleware):
    """Regenerate a malformed model response once, before executing its batch.

    Only a model response is retried. Tool actions and their side effects are
    never retried here. Exhaustion propagates to the stream failure closure.
    """
    @staticmethod
    def _retry_request(request):
        instruction = (
            "上次响应的工具调用格式无效，尚未执行任何工具。请重新生成响应："
            "若需要工具，只能选择当前已提供的工具，名称不能为空，"
            "每个调用必须具有唯一的非空字符串 ID，arguments 必须为合法 JSON 对象。"
            "若已有足够资料，请直接回答，不要构造空工具调用。"
        )
        return request.override(messages=[*request.messages, SystemMessage(content=instruction)])

    def wrap_model_call(self, request, handler):
        for attempt in range(2):
            response = handler(request)
            response = rewrite_unmounted_tool_calls(response, request.tools)
            try:
                validate_model_tool_calls(response, request.tools)
                return response
            except ModelToolProtocolError as error:
                logger.warning("MODEL_TOOL_PROTOCOL attempt=%s/2 reason=%s", attempt + 1, error)
                if attempt:
                    raise
                request = self._retry_request(request)

    async def awrap_model_call(self, request, handler):
        for attempt in range(2):
            response = await handler(request)
            response = rewrite_unmounted_tool_calls(response, request.tools)
            try:
                validate_model_tool_calls(response, request.tools)
                return response
            except ModelToolProtocolError as error:
                logger.warning("MODEL_TOOL_PROTOCOL attempt=%s/2 reason=%s", attempt + 1, error)
                if attempt:
                    raise
                request = self._retry_request(request)
