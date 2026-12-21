"""上下文摘要：失败占位不替换；摘要不进用户气泡；压缩保留任务状态。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage


class ContextSummarizationAcceptance(TestCase):
    RESULTS = []

    @classmethod
    def tearDownClass(cls):
        print("\n===== 上下文摘要护栏验收 =====")
        for row in cls.RESULTS:
            print(json.dumps(row, ensure_ascii=False))
        print("===== END =====\n")
        super().tearDownClass()

    def _record(self, case_id: str, ok: bool, detail: str):
        self.RESULTS.append({"case": case_id, "ok": ok, "detail": detail})
        self.assertTrue(ok, msg=f"{case_id}: {detail}")

    def _task(self):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"sum_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"sum-sess-{n}", title="sum"
        )
        return AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id=f"sum{n:08d}",
            goal="常规品功能回归",
            status="running",
            current_stage="fetch_conditions",
            stage_plan=[
                {"stage_id": "fetch_conditions"},
                {"stage_id": "check_executable"},
                {"stage_id": "verify_deliver"},
            ],
            auth_scope={"granted_skills": ["playwright-skill"]},
            facts={},
            budget={
                "max_tool_actions": 104,
                "used_tool_actions": 84,
                "expected_business_steps": 3,
                "completed_business_steps": 0,
            },
        )

    def _fake_mw(self, **kwargs):
        from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
        from orchestrator_integration.context_summarization import (
            TaskAwareSummarizationMiddleware,
        )

        model = GenericFakeChatModel(
            messages=iter([AIMessage(content="结构化摘要：目标仍为常规回归")])
        )
        defaults = dict(
            model=model,
            trigger=("tokens", 1000000),
            keep=("messages", 4),
            token_counter=lambda m: 1,
        )
        defaults.update(kwargs)
        return TaskAwareSummarizationMiddleware(**defaults)

    def test_v1_failed_placeholder_does_not_replace_history(self):
        """trim 失败时不得用英文占位替换历史。"""
        mw = self._fake_mw()
        messages = [
            HumanMessage(content="请做常规功能回归"),
            AIMessage(content="", tool_calls=[{"name": "t", "args": {}, "id": "1"}]),
            ToolMessage(content="x" * 200, tool_call_id="1"),
            AIMessage(content="继续"),
        ]
        for i, m in enumerate(messages):
            m.id = f"m{i}"
        mw._should_summarize = lambda *_a, **_k: True  # type: ignore
        mw._determine_cutoff_index = lambda _m: 3  # type: ignore
        mw._create_summary = lambda _m: "Previous conversation was too long to summarize."  # type: ignore
        out = mw.before_model({"messages": messages}, None)
        self._record(
            "SUM-V1-no-placeholder-replace",
            out is None,
            f"out={out}",
        )

    def test_v1b_empty_summary_does_not_replace_history(self):
        """空文本仍判失败，不替换历史。"""
        mw = self._fake_mw()
        messages = [
            HumanMessage(content="请做常规功能回归"),
            AIMessage(content="", tool_calls=[{"name": "t", "args": {}, "id": "1"}]),
            ToolMessage(content="x" * 200, tool_call_id="1"),
            AIMessage(content="继续"),
        ]
        for i, m in enumerate(messages):
            m.id = f"e{i}"
        mw._should_summarize = lambda *_a, **_k: True  # type: ignore
        mw._determine_cutoff_index = lambda _m: 3  # type: ignore
        mw._create_summary = lambda _m: "   "  # type: ignore

        async def _empty(_messages):
            return ""

        mw._acreate_summary = _empty  # type: ignore
        sync_out = mw.before_model({"messages": messages}, None)
        async_out = async_to_sync(mw.abefore_model)({"messages": messages}, None)
        self._record(
            "SUM-V1b-empty-no-replace",
            sync_out is None and async_out is None,
            f"sync={sync_out} async={async_out}",
        )

    def test_v2_summary_is_system_not_human(self):
        """成功摘要必须是 SystemMessage，且带任务状态快照。"""
        from orchestrator_integration.context_summarization import (
            is_leaked_summary_user_message,
        )

        task = self._task()
        mw = self._fake_mw()
        mw.bind_task(task.pk)
        built = mw._build_new_messages("已检索入口规则，待可执行性检查。")
        msg = built[0]
        self._record(
            "SUM-V2-system-with-state",
            isinstance(msg, SystemMessage)
            and not isinstance(msg, HumanMessage)
            and "内部上下文摘要" in str(msg.content)
            and "任务状态快照" in str(msg.content)
            and "常规品功能回归" in str(msg.content)
            and "84" in str(msg.content)
            and not is_leaked_summary_user_message(msg),
            f"type={type(msg).__name__} content_head={str(msg.content)[:120]}",
        )

    def test_v3_leaked_human_summary_detected(self):
        """英文摘要 HumanMessage 可识别，不得当作用户指令。"""
        from orchestrator_integration.context_summarization import (
            is_context_summary_text,
            is_leaked_summary_user_message,
        )

        leaked = HumanMessage(
            content=(
                "Here is a summary of the conversation to date:\n\n"
                "Previous conversation was too long to summarize."
            )
        )
        normal = HumanMessage(content="继续常规品回归")
        self._record(
            "SUM-V3-detect-leak",
            is_leaked_summary_user_message(leaked)
            and is_context_summary_text(str(leaked.content))
            and not is_leaked_summary_user_message(normal)
            and not is_context_summary_text(str(normal.content)),
            f"leaked={is_leaked_summary_user_message(leaked)} "
            f"normal={is_leaked_summary_user_message(normal)}",
        )

    def test_v4_budget_no_progress_blocks(self):
        """业务 0 + 工具已很高：即使无 facts 埋点也要阻塞。"""
        from orchestrator_integration.execution_loop_control import (
            NO_PROGRESS_TOOL_THRESHOLD,
            apply_loop_block,
            effective_tools_without_business_progress,
        )

        task = self._task()
        metric = effective_tools_without_business_progress(task)
        decision = {
            "block": True,
            "blocker_code": "no_business_progress_threshold",
            "reasons": [f"工具 {metric} 次无业务进展"],
            "recovery": "取得检查点证据后再继续",
        }
        apply_loop_block(task, decision)
        task.refresh_from_db()
        self._record(
            "SUM-V4-budget-no-progress",
            metric >= NO_PROGRESS_TOOL_THRESHOLD
            and metric >= 84
            and task.status == "blocked",
            f"metric={metric} status={task.status}",
        )

    def test_v5_summary_request_disables_thinking(self):
        """摘要请求关闭思考，并把输出额度留给摘要正文。"""
        from langchain_openai import ChatOpenAI
        from orchestrator_integration.middleware_config import (
            SUMMARIZATION_EXTRA_BODY,
            SUMMARIZATION_MAX_TOKENS,
            get_summarization_middleware,
        )

        captured = {}

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                captured["body"] = json.loads(self.rfile.read(length).decode())
                chunk = {
                    "id": "chatcmpl-sum",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": "摘要正文"},
                            "finish_reason": None,
                        }
                    ],
                }
                done = {
                    "id": "chatcmpl-sum",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {"index": 0, "delta": {}, "finish_reason": "stop"}
                    ],
                    "usage": {
                        "prompt_tokens": 3,
                        "completion_tokens": 4,
                        "total_tokens": 7,
                    },
                }
                payload = (
                    f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                    f"data: {json.dumps(done, ensure_ascii=False)}\n\n"
                    "data: [DONE]\n\n"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                return

        httpd = HTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            llm = ChatOpenAI(
                model="qwen3.8-flash",
                api_key="x",
                base_url=f"http://127.0.0.1:{httpd.server_address[1]}/v1",
                streaming=True,
                stream_usage=False,
                max_retries=0,
                timeout=10,
            )
            mw = get_summarization_middleware(
                model=llm,
                trigger_tokens=1000,
                model_name="qwen3.8-flash",
            )
            bound_kwargs = getattr(mw.model, "kwargs", {}) or {}
            response = mw.model.invoke([HumanMessage(content="压缩这段执行上下文")])
            body = captured.get("body") or {}
            llm.invoke([HumanMessage(content="普通对话")])
            normal_body = captured.get("body") or {}
        finally:
            httpd.shutdown()
            httpd.server_close()

        self._record(
            "SUM-V5-disable-thinking",
            bound_kwargs.get("max_tokens") == SUMMARIZATION_MAX_TOKENS
            and bound_kwargs.get("extra_body") == SUMMARIZATION_EXTRA_BODY
            and body.get("enable_thinking") is False
            and body.get("max_completion_tokens") == SUMMARIZATION_MAX_TOKENS
            and "extra_body" not in body
            and (response.text or "").strip() == "摘要正文"
            and "enable_thinking" not in normal_body,
            (
                f"kwargs={bound_kwargs} summary_body="
                f"{ {k: body.get(k) for k in ('enable_thinking', 'max_completion_tokens', 'max_tokens', 'extra_body')} } "
                f"normal_has_flag={'enable_thinking' in normal_body} text={response.text!r}"
            ),
        )
