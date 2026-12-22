"""只读列表任务在 Skill 已授权后不得被环境探测误标 blocked。"""

from __future__ import annotations

import asyncio
import json
import os
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from langgraph_integration.models import LLMConfig
from orchestrator_integration.agent_loop_view import AgentLoopStreamAPIView
from orchestrator_integration.models import AgentTask
from projects.models import Project
from skills.models import Skill


MSG = "只读查询当前项目「SKU预览文件适配」模块的用例列表和总数，不执行用例。"


class _ReadonlyListFakeChat(BaseChatModel):
    calls: int = 0

    @property
    def _llm_type(self) -> str:
        return "readonly-list-fake"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls += 1
        if self.calls == 1:
            msg = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "read_skill_content",
                        "args": {"skill_name": "loca-stude"},
                        "id": "call_read_loca",
                        "type": "tool_call",
                    }
                ],
            )
        else:
            msg = AIMessage(content="已读取 loca-stude 说明，准备查询用例列表。")
        return ChatResult(generations=[ChatGeneration(message=msg)])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def _skill_md(name: str, body: str) -> str:
    return f"---\nname: {name}\ndescription: {name} demo\n---\n{body}\n"


class ReadonlyListEnvProbeTests(TransactionTestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="rolist", password="x")
        self.project_home = Project.objects.create(
            name="skill-home-rolist", creator=self.user
        )
        self.project_query = Project.objects.create(
            name="skill-query-rolist", creator=self.user
        )
        for name in ("loca-stude", "ui-automation"):
            skill = Skill.objects.create(
                project=self.project_home,
                creator=self.user,
                name=name,
                description=f"{name} desc",
                skill_content=_skill_md(name, f"{name}-home"),
                is_active=True,
            )
            rel = f"skills/{self.project_home.id}/{skill.id}"
            full = os.path.join(settings.MEDIA_ROOT, rel)
            os.makedirs(full, exist_ok=True)
            with open(os.path.join(full, "SKILL.md"), "w", encoding="utf-8") as fh:
                fh.write(_skill_md(name, f"{name}-home"))
            skill.skill_path = rel
            skill.save(update_fields=["skill_path"])
        LLMConfig.objects.create(
            config_name="readonly-list-llm",
            name="fake-model",
            api_url="http://127.0.0.1:9/v1",
            api_key="x",
            is_active=True,
            enable_hitl=False,
            enable_summarization=False,
        )

    def test_granted_readonly_list_reaches_skill_read(self):
        fake = _ReadonlyListFakeChat()

        class Req:
            user = self.user

        async def _run():
            view = AgentLoopStreamAPIView()
            chunks = []
            with patch(
                "orchestrator_integration.agent_loop_view.create_llm_instance",
                return_value=fake,
            ):
                async for chunk in view._create_stream_generator(
                    Req(),
                    MSG,
                    "sess-readonly-list-probe",
                    str(self.project_query.id),
                    self.project_query,
                    knowledge_base_id=None,
                    use_knowledge_base=False,
                ):
                    chunks.append(chunk)
            return chunks

        chunks = asyncio.run(_run())
        events = []
        for raw in chunks:
            text = (
                raw.decode("utf-8")
                if isinstance(raw, (bytes, bytearray))
                else str(raw)
            )
            if text.startswith("data: ") and "[DONE]" not in text:
                try:
                    events.append(json.loads(text[6:]))
                except Exception:
                    continue
        types = [e.get("type") for e in events if isinstance(e, dict)]
        task = (
            AgentTask.objects.filter(session__session_id="sess-readonly-list-probe")
            .order_by("-id")
            .first()
        )
        self.assertIsNotNone(task)
        facts = dict(task.facts or {})
        unique = dict(facts.get("unique_blocker") or {})
        env = dict(facts.get("env_readiness") or {})
        self.assertNotEqual(
            unique.get("blocker_code"),
            "missing_capability",
            msg=str(unique),
        )
        self.assertNotEqual(env.get("ok"), False, msg=str(env))
        self.assertGreaterEqual(fake.calls, 1)
        self.assertIn("step_start", types)
