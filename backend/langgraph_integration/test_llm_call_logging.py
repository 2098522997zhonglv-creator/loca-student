"""网关 LLM 调用日志：host 解析与回调耗时字段。"""

from __future__ import annotations

import uuid
from unittest import TestCase

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, LLMResult


class LlmCallLoggingTests(TestCase):
    def test_gateway_host(self):
        from langgraph_integration.llm_call_logging import gateway_host

        self.assertEqual(
            gateway_host("http://ai-unify.netflying.net:4000/v1"),
            "ai-unify.netflying.net:4000",
        )
        self.assertEqual(gateway_host(""), "")

    def test_callback_logs_start_and_end(self):
        from langgraph_integration.llm_call_logging import GatewayLLMCallLogger

        handler = GatewayLLMCallLogger(
            model="qwen3.8-flash",
            base_url="http://ai-unify.netflying.net:4000/v1",
            provider="openai_compatible",
        )
        run_id = uuid.uuid4()
        handler.on_chat_model_start(
            {"kwargs": {"model": "qwen3.8-flash"}},
            [
                [
                    SystemMessage(content="sys"),
                    HumanMessage(content="hello gateway"),
                ]
            ],
            run_id=run_id,
        )
        self.assertIn(str(run_id), handler._started)
        result = LLMResult(
            generations=[
                [
                    ChatGeneration(
                        message=AIMessage(
                            content="ok",
                            usage_metadata={
                                "input_tokens": 11,
                                "output_tokens": 2,
                                "total_tokens": 13,
                            },
                        )
                    )
                ]
            ]
        )
        handler.on_llm_end(result, run_id=run_id)
        self.assertNotIn(str(run_id), handler._started)

    def test_attach_idempotent(self):
        from langgraph_integration.llm_call_logging import (
            GatewayLLMCallLogger,
            attach_gateway_llm_logger,
        )

        class _Fake:
            callbacks = []

        llm = _Fake()
        llm = attach_gateway_llm_logger(
            llm, model="m", base_url="http://h/v1", provider="openai_compatible"
        )
        llm = attach_gateway_llm_logger(
            llm, model="m", base_url="http://h/v1", provider="openai_compatible"
        )
        self.assertEqual(
            sum(isinstance(c, GatewayLLMCallLogger) for c in llm.callbacks), 1
        )
