"""指定详情全链路：只读查询单条用例详情，不得改查模块或列表。"""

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
from orchestrator_integration.execution_policy import evaluate_post_condition
from orchestrator_integration.models import AgentStep, AgentTask, TaskEvent
from orchestrator_integration.task_state_closure import public_progress_view
from projects.models import Project, ProjectMember
from skills.models import Skill
from testcases.models import TestCase, TestCaseModule, TestCaseStep

SESSION_ID = "sess-readonly-detail-probe"


class _ReadonlyDetailFakeChat(BaseChatModel):
    """先读 Skill 说明，随后直接终答，复现提前结束。"""

    calls: int = 0

    @property
    def _llm_type(self) -> str:
        return "readonly-detail-fake"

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
                        "id": "call_read_loca_detail",
                        "type": "tool_call",
                    }
                ],
            )
        else:
            msg = AIMessage(content="已读取 loca-stude 说明，准备查询用例详情。")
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
class ReadonlyDetailEnvProbeTests(LiveServerTestCase):
    def setUp(self):
        _ensure_python_on_path()
        User = get_user_model()
        self.user = User.objects.create_superuser(
            username="rodetail",
            password="x",
            email="rodetail@example.com",
        )
        self.project_home = Project.objects.create(
            name="skill-home-rodetail", creator=self.user
        )
        self.project_query = Project.objects.create(
            name="skill-query-rodetail", creator=self.user
        )
        ProjectMember.objects.create(
            project=self.project_query, user=self.user, role="owner"
        )
        ProjectMember.objects.create(
            project=self.project_home, user=self.user, role="owner"
        )
        APIKey.objects.create(
            user=self.user, name="readonly-detail-key", key="readonly-detail-test-key"
        )
        self.module = TestCaseModule.objects.create(
            project=self.project_query,
            name="指定详情模块",
            creator=self.user,
        )
        self.case = TestCase.objects.create(
            project=self.project_query,
            module=self.module,
            name="指定详情用例",
            creator=self.user,
            precondition="已登录",
        )
        TestCaseStep.objects.create(
            test_case=self.case,
            step_number=1,
            description="打开详情页",
            expected_result="展示步骤和预期结果",
            creator=self.user,
        )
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
            config_name="readonly-detail-llm",
            name="fake-model",
            api_url="http://127.0.0.1:9/v1",
            api_key="x",
            is_active=True,
            enable_hitl=False,
            enable_summarization=False,
        )
        self.msg = (
            f"只读查询当前项目用例 {self.case.id} 的详情，列出它的步骤和预期结果。"
            "不要查询模块或用例列表，不要执行用例，不要写入。"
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
                    self.msg,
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

    def test_specified_detail_loop_completes_without_list(self):
        fake = _ReadonlyDetailFakeChat()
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
        commands = []
        step_tools = []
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
        step_blobs = []
        for step in AgentStep.objects.filter(task=task).order_by("step_number"):
            step_blobs.append(str(step.tool_input or ""))
            step_blobs.append(str(step.tool_output_summary or ""))
        joined_steps = "\n".join(step_blobs + commands)
        self.assertEqual(
            str(task.status or ""),
            "completed",
            msg=(
                f"status={task.status} unique={facts.get('unique_blocker')} "
                f"disc={disc} steps={joined_steps[:1200]} finals={finals[:2]}"
            ),
        )
        self.assertTrue(complete_statuses, msg=complete_statuses)
        self.assertEqual(complete_statuses[-1], "completed", msg=complete_statuses)
        detail_ids = {str(x) for x in (disc.get("detail_reads") or [])}
        self.assertIn(str(self.case.id), detail_ids, msg=disc)
        self.assertIn("get_testcase_detail", joined_steps)
        self.assertNotIn("get_modules", joined_steps)
        self.assertNotIn("get_testcases", joined_steps)
        verdict = evaluate_post_condition(
            post_condition="只读查询有真实工具结果",
            tool_results=[joined_steps or "get_testcase_detail"],
            playbook_id="platform_read",
            facts=facts,
        )
        self.assertTrue(verdict.get("ok"), verdict)
        self.assertTrue(verdict.get("platform_read_ok"), verdict)
        view = public_progress_view(task)
        progress = (view.get("business_progress") or {}).get("text") or ""
        self.assertTrue(progress.endswith("/1") or progress in {"1/1", ""}, progress)
        sse_final = ""
        for event in events:
            if isinstance(event, dict) and event.get("type") == "final_answer":
                sse_final = str(event.get("content") or "")
        snap_text = str(task.final_response or "")
        delivery = (
            (facts.get("terminal_delivery") or {}).get("final_response")
            if isinstance(facts.get("terminal_delivery"), dict)
            else ""
        )
        live_events = [
            ev
            for ev in TaskEvent.objects.filter(
                task=task, event_type__in=("task_completed", "task_blocked")
            )
            if not (isinstance(ev.payload, dict) and ev.payload.get("superseded"))
        ]
        self.assertEqual(len(live_events), 1, live_events)
        event_text = str((live_events[0].payload or {}).get("final_response") or "")
        self.assertTrue(sse_final)
        self.assertEqual(sse_final, snap_text)
        self.assertEqual(snap_text, str(delivery or snap_text))
        self.assertEqual(snap_text, event_text or snap_text)
