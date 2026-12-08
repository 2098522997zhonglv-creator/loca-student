"""Real LangChain graph regressions for malformed provider tool responses."""
import unittest
from langchain.agents import create_agent
from langchain.agents.middleware import ToolRetryMiddleware
from langchain.agents.middleware.types import ModelResponse
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from orchestrator_integration.model_tool_protocol import (
    ModelToolProtocolError, ModelToolProtocolMiddleware, validate_model_tool_calls,
)


class ToolModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


class ModelToolProtocolTests(unittest.IsolatedAsyncioTestCase):
    def graph(self, responses):
        self.executions = []

        @tool
        def knowledge_search(query: str) -> str:
            """Read the fixture document."""
            self.executions.append(query)
            return "来源：素材库需求。文件按修改时间倒序。"

        return create_agent(
            ToolModel(responses=responses), tools=[knowledge_search],
            middleware=[ModelToolProtocolMiddleware(), ToolRetryMiddleware(max_retries=1)],
        )

    @staticmethod
    def valid():
        return AIMessage(content="", tool_calls=[{
            "name": "knowledge_search", "id": "kb-read-1", "args": {"query": "文件排序"},
        }])

    async def test_empty_name_and_null_id_recovered_before_tool_dispatch(self):
        graph = self.graph([
            AIMessage(content="", tool_calls=[{"name": "", "id": None, "args": {}}]),
            self.valid(), AIMessage(content="文件按修改时间倒序。"),
        ])
        result = await graph.ainvoke({"messages": [HumanMessage(content="文件怎么排序？")]})
        self.assertEqual(self.executions, ["文件排序"])
        self.assertEqual(result["messages"][-1].content, "文件按修改时间倒序。")
        results = [m for m in result["messages"] if isinstance(m, ToolMessage)]
        self.assertEqual([m.tool_call_id for m in results], ["kb-read-1"])
        calls = [c for m in result["messages"] for c in getattr(m, "tool_calls", [])]
        self.assertEqual(len(calls), 1)  # malformed AI response was not checkpointed

    async def test_repeated_malformed_response_raises_without_executing(self):
        graph = self.graph([AIMessage(content="", tool_calls=[{
            "name": "knowledge_search", "id": None, "args": {"query": "x"},
        }])])
        with self.assertLogs("orchestrator_integration.model_tool_protocol", "WARNING") as logs:
            with self.assertRaises(ModelToolProtocolError):
                await graph.ainvoke({"messages": [HumanMessage(content="排序？")]})
        self.assertEqual(self.executions, [])
        self.assertEqual(len(logs.output), 2)  # model-only retry is bounded

    async def test_mixed_batch_does_not_partially_execute_before_validation(self):
        graph = self.graph([
            AIMessage(content="", tool_calls=[*self.valid().tool_calls, {
                "name": "", "id": None, "args": {},
            }]), self.valid(), AIMessage(content="已查询。"),
        ])
        await graph.ainvoke({"messages": [HumanMessage(content="查询")]})
        self.assertEqual(self.executions, ["文件排序"])

    async def test_invalid_response_can_regenerate_direct_answer(self):
        graph = self.graph([
            AIMessage(content="", tool_calls=[{"name": "", "id": None, "args": {}}]),
            AIMessage(content="根据预检索，文件按修改时间倒序。"),
        ])
        result = await graph.ainvoke({"messages": [HumanMessage(content="排序？")]})
        self.assertEqual(self.executions, [])
        self.assertIn("修改时间", result["messages"][-1].content)

    def test_sync_graph_uses_same_protocol_validation(self):
        graph = self.graph([
            AIMessage(content="", tool_calls=[{"name": "", "id": None, "args": {}}]),
            self.valid(), AIMessage(content="已查询。"),
        ])
        result = graph.invoke({"messages": [HumanMessage(content="排序？")]})
        self.assertEqual(self.executions, ["文件排序"])
        self.assertEqual(result["messages"][-1].content, "已查询。")

    def test_duplicate_ids_and_unknown_tool_rejected(self):
        for calls in [self.valid().tool_calls * 2, [{"name": "other_tool", "args": {}, "id": "1"}]]:
            with self.subTest(calls=calls), self.assertRaises(ModelToolProtocolError):
                validate_model_tool_calls(ModelResponse(result=[AIMessage(content="", tool_calls=calls)]),
                                          [{"name": "knowledge_search"}])

    def test_invalid_json_args_rejected(self):
        message = AIMessage(content="", invalid_tool_calls=[{
            "name": "knowledge_search", "args": "{bad", "id": "1", "error": "invalid json",
        }])
        with self.assertRaises(ModelToolProtocolError):
            validate_model_tool_calls(ModelResponse(result=[message]), [{"name": "knowledge_search"}])

    async def test_astream_does_not_publish_empty_tool_call_update(self):
        graph = self.graph([
            AIMessage(content="", tool_calls=[{"name": "", "id": None, "args": {}}]),
            self.valid(), AIMessage(content="文件按修改时间倒序。"),
        ])
        dispatched = []
        async for mode, update in graph.astream(
            {"messages": [HumanMessage(content="素材库的文件排序方式是什么")]},
            stream_mode=["updates", "messages"],
        ):
            if mode != "updates":
                continue
            for node in update.values():
                if isinstance(node, dict):
                    for msg in node.get("messages") or []:
                        dispatched.extend(getattr(msg, "tool_calls", []) or [])
        self.assertEqual(self.executions, ["文件排序"])
        self.assertTrue(dispatched)
        self.assertTrue(all(c["name"] and c["id"] for c in dispatched))

    async def test_standard_middleware_factories_include_protocol_validation(self):
        from orchestrator_integration.middleware_config import (
            get_standard_middleware, get_standard_middleware_async,
        )
        options = dict(enable_model_retry=False, enable_tool_retry=False,
                       enable_summarization=False, enable_hitl=False)
        for stack in [get_standard_middleware(**options),
                      await get_standard_middleware_async(**options)]:
            self.assertIsInstance(stack[0], ModelToolProtocolMiddleware)

    async def test_default_retry_stack_does_not_multiply_protocol_retries(self):
        from orchestrator_integration.middleware_config import get_standard_middleware
        graph = self.graph([AIMessage(content="", tool_calls=[{
            "name": "", "id": None, "args": {},
        }])])
        # Use the application's actual stack, including ModelRetry/ToolRetry.
        from langchain_core.tools import tool

        @tool
        def knowledge_search(query: str) -> str:
            """Read the fixture document."""
            self.fail("Malformed calls must not reach a tool")

        graph = create_agent(ToolModel(responses=[AIMessage(content="", tool_calls=[{
            "name": "", "id": None, "args": {},
        }])]), tools=[knowledge_search], middleware=get_standard_middleware(
            enable_summarization=False, enable_hitl=False))
        with self.assertLogs("orchestrator_integration.model_tool_protocol", "WARNING") as logs:
            with self.assertRaises(ModelToolProtocolError):
                await graph.ainvoke({"messages": [HumanMessage(content="文件怎么排序？")]})
        self.assertEqual(len(logs.output), 2)
