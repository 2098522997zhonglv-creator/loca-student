"""只读列表：授权后须查出列表或总数；停在 Skill 说明后 blocked 不得当作通过。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import LiveServerTestCase, override_settings
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from api_keys.models import APIKey
from langgraph_integration.models import LLMConfig
from orchestrator_integration.agent_loop_view import AgentLoopStreamAPIView
from orchestrator_integration.models import AgentTask
from projects.models import Project, ProjectMember
from skills.models import Skill
from testcases.models import TestCase, TestCaseModule


MSG = "只读查询当前项目「SKU预览文件适配」模块的用例列表和总数，不执行用例。"
SESSION_ID = "sess-readonly-list-probe"


class _ReadonlyListFakeChat(BaseChatModel):
    """先读 Skill 说明，随后直接终答，复现提前结束。"""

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


def _ensure_python_on_path() -> None:
    if shutil.which("python"):
        return
    bindir = tempfile.mkdtemp(prefix="loca-python-")
    target = os.path.join(bindir, "python.exe" if os.name == "nt" else "python")
    try:
        os.symlink(sys.executable, target)
    except OSError:
        shutil.copy2(sys.executable, target)
    os.environ["PATH"] = bindir + os.pathsep + os.environ.get("PATH", "")


@override_settings(ALLOWED_HOSTS=["*"])
class ReadonlyListEnvProbeTests(LiveServerTestCase):
    def setUp(self):
        _ensure_python_on_path()
        User = get_user_model()
        self.user = User.objects.create_superuser(
            username="rolist",
            password="x",
            email="rolist@example.com",
        )
        self.project_home = Project.objects.create(
            name="skill-home-rolist", creator=self.user
        )
        self.project_query = Project.objects.create(
            name="skill-query-rolist", creator=self.user
        )
        ProjectMember.objects.create(
            project=self.project_query, user=self.user, role="owner"
        )
        ProjectMember.objects.create(
            project=self.project_home, user=self.user, role="owner"
        )
        APIKey.objects.create(
            user=self.user, name="readonly-list-key", key="readonly-list-test-key"
        )
        self.module = TestCaseModule.objects.create(
            project=self.project_query,
            name="SKU预览文件适配",
            creator=self.user,
        )
        self.cases = [
            TestCase.objects.create(
                project=self.project_query,
                module=self.module,
                name=f"sku-case-{i}",
                creator=self.user,
            )
            for i in range(2)
        ]
        bundled = os.path.join(
            settings.PROJECT_ROOT, "bundled_skills", "loca_stude_skills"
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
            if name == "loca-stude" and os.path.isdir(bundled):
                for fn in os.listdir(bundled):
                    src = os.path.join(bundled, fn)
                    if os.path.isfile(src):
                        shutil.copy2(src, os.path.join(full, fn))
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

    def _run_stream(self, fake):
        class Req:
            user = self.user

        async def _run():
            view = AgentLoopStreamAPIView()
            chunks = []
            with patch(
                "orchestrator_integration.agent_loop_view.create_llm_instance",
                return_value=fake,
            ), override_settings(
                LOCA_STUDE_BACKEND_URL=self.live_server_url,
            ):
                async for chunk in view._create_stream_generator(
                    Req(),
                    MSG,
                    SESSION_ID,
                    str(self.project_query.id),
                    self.project_query,
                    knowledge_base_id=None,
                    use_knowledge_base=False,
                ):
                    chunks.append(chunk)
            return chunks

        return asyncio.run(_run())

    def _events(self, chunks):
        events = []
        for raw in chunks:
            text = (
                raw.decode("utf-8")
                if isinstance(raw, (bytes, bytearray))
                else str(raw)
            )
            data_line = ""
            for line in text.splitlines():
                if line.startswith("data: ") and "[DONE]" not in line:
                    data_line = line[6:]
            if not data_line:
                continue
            try:
                events.append(json.loads(data_line))
            except Exception:
                continue
        return events

    def test_granted_readonly_list_reaches_skill_read(self):
        fake = _ReadonlyListFakeChat()
        chunks = self._run_stream(fake)
        events = self._events(chunks)
        types = [e.get("type") for e in events if isinstance(e, dict)]
        task = (
            AgentTask.objects.filter(session__session_id=SESSION_ID)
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

    def test_readonly_list_continues_after_skill_read(self):
        fake = _ReadonlyListFakeChat()
        chunks = self._run_stream(fake)
        events = self._events(chunks)
        task = (
            AgentTask.objects.filter(session__session_id=SESSION_ID)
            .order_by("-id")
            .first()
        )
        self.assertIsNotNone(task)
        facts = dict(task.facts or {})
        disc = dict(facts.get("discovery_evidence") or {})
        step_tools = []
        commands = []
        finals = []
        complete_statuses = []
        for event in events:
            if not isinstance(event, dict):
                continue
            if event.get("type") == "step_start":
                step_tools.extend(event.get("tools") or [])
            if event.get("type") == "tool_result":
                commands.append(str(event.get("content") or event.get("result") or ""))
            if event.get("type") in {"final_answer", "complete"}:
                finals.append(str(event.get("content") or ""))
            if event.get("type") == "complete":
                complete_statuses.append(
                    str(event.get("task_status") or event.get("status") or "")
                )
        self.assertIn("read_skill_content", step_tools)
        self.assertEqual(
            str(task.status or ""),
            "completed",
            msg=f"status={task.status} unique={facts.get('unique_blocker')} disc={disc}",
        )
        self.assertTrue(complete_statuses, msg=complete_statuses)
        self.assertEqual(
            complete_statuses[-1],
            "completed",
            msg=f"complete={complete_statuses} finals={finals[:3]}",
        )
        self.assertTrue(
            disc.get("list_query_ok"),
            msg=f"list evidence missing: {disc}",
        )
        listed_ids = {int(x) for x in (disc.get("list_case_ids") or [])}
        self.assertEqual(listed_ids, {c.id for c in self.cases})
        count = disc.get("list_case_count_parsed")
        if count is None:
            count = disc.get("list_case_count_platform")
        self.assertEqual(int(count), 2)
        joined = "\n".join(finals + [str(task.final_response or "")])
        self.assertTrue(
            "2" in joined or listed_ids,
            msg=joined[:800],
        )
        self.assertFalse(
            any("execute_testcase" in item for item in commands),
            msg=commands,
        )
        self.assertNotIn(
            "execute_testcase",
            " ".join(step_tools),
        )
        from orchestrator_integration.models import TaskEvent

        completed_sse = [
            event
            for event in events
            if isinstance(event, dict) and event.get("type") == "task_completed"
        ]
        self.assertEqual(len(completed_sse), 1, completed_sse)
        self.assertTrue(completed_sse[0].get("event_id"), completed_sse[0])
        self.assertEqual(
            TaskEvent.objects.filter(task=task, event_type="task_completed").count(),
            1,
        )
        self.assertEqual(
            completed_sse[0].get("event_id"),
            TaskEvent.objects.get(task=task, event_type="task_completed").event_id,
        )
