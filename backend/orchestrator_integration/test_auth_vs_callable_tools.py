"""第 6 项：已授权与可以调用分别有依据。"""

from __future__ import annotations

import os
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models.query import QuerySet
from django.test import TestCase

from langgraph_integration.models import ChatSession
from orchestrator_integration.builtin_tools.skill_tools import get_skill_tools
from orchestrator_integration.models import AgentTask
from orchestrator_integration.project_tool_record import (
    lookup_project_skill,
    parse_skill_capability_contract,
    resolve_project_tool_record,
    resume_after_authorization,
)
from orchestrator_integration.task_orchestrator.env_readiness import (
    probe_required_capabilities,
    required_primary_skills_for_probe,
    resolve_available_skill_names,
)
from orchestrator_integration.task_orchestrator.tool_auth_orchestration import (
    persist_granted_skills,
    restore_granted_skills_from_task,
)
from orchestrator_integration.telemetry_context import (
    TelemetryContext,
    set_telemetry_context,
)
from projects.models import Project
from skills.models import Skill


TEST_SKILL = "__uninstalled_test_skill_xyz__"
SAME_NAME = "same-named-skill"


def _skill_md(name: str, body: str = "demo", **extra) -> str:
    lines = ["---", f"name: {name}", f"description: {name} demo"]
    for key, value in extra.items():
        if isinstance(value, (list, tuple)):
            lines.append(f"{key}:")
            for item in value:
                lines.append(f"  - {item}")
        else:
            lines.append(f"{key}: {value}")
    lines.extend(["---", body, ""])
    return "\n".join(lines)


class AuthVsCallableToolTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="authcall", password="x")
        self.project_a = Project.objects.create(name="proj-a-auth", creator=self.user)
        self.project_b = Project.objects.create(name="proj-b-auth", creator=self.user)
        self.session = ChatSession.objects.create(
            user=self.user,
            session_id="sess-auth-call",
            title="auth-call",
            project=self.project_a,
        )

    def _task(self, project, **kwargs):
        n = AgentTask.objects.count()
        defaults = dict(
            session=self.session,
            user=self.user,
            project=project,
            public_task_id=f"ac{n:08d}",
            goal="执行当前步骤",
            status="blocked",
            current_stage="run_or_browser",
            auth_scope={"allow_actions": [], "deny_actions": [], "allowed_skills": []},
            facts={"blocked_step": "run_or_browser"},
        )
        defaults.update(kwargs)
        return AgentTask.objects.create(**defaults)

    def _install(self, project, name, *, active=True, content=None):
        skill = Skill.objects.create(
            project=project,
            creator=self.user,
            name=name,
            description=f"{name} desc",
            skill_content=content
            or _skill_md(
                name,
                capability=name,
                inputs=["query"],
                outputs="rows",
                risk="read",
                evidence_type="tool_output",
            ),
            is_active=active,
        )
        rel = f"skills/{project.id}/{skill.id}"
        full = os.path.join(settings.MEDIA_ROOT, rel)
        os.makedirs(full, exist_ok=True)
        skill.skill_path = rel
        skill.save(update_fields=["skill_path"])
        return skill

    def test_auth_list_does_not_make_uninstalled_skill_ready(self):
        task = self._task(self.project_a)
        before = resolve_available_skill_names(
            auth_scope=task.auth_scope,
            project_id=self.project_a.id,
            task=task,
        )
        probe_before = probe_required_capabilities(
            required_skills=[TEST_SKILL],
            mount_execute=True,
            executor_mounted=True,
            skill_names_available=sorted(before),
            project_id=self.project_a.id,
            task=task,
            auth_scope=task.auth_scope,
        )
        self.assertNotIn(TEST_SKILL, before)
        self.assertFalse(probe_before.get("ok"))

        task.auth_scope = {
            "allow_actions": [],
            "deny_actions": [],
            "allowed_skills": [TEST_SKILL],
        }
        task.save(update_fields=["auth_scope"])
        after = resolve_available_skill_names(
            auth_scope=task.auth_scope,
            project_id=self.project_a.id,
            task=task,
        )
        probe_after = probe_required_capabilities(
            required_skills=[TEST_SKILL],
            mount_execute=True,
            executor_mounted=True,
            skill_names_available=sorted(after),
            project_id=self.project_a.id,
            task=task,
            auth_scope=task.auth_scope,
        )
        rec = resolve_project_tool_record(
            TEST_SKILL,
            project_id=self.project_a.id,
            task=task,
            executor_mounted=True,
        )
        self.assertNotIn(TEST_SKILL, after)
        self.assertFalse(probe_after.get("ok"))
        self.assertTrue(rec["authorized"])
        self.assertFalse(rec["installed_enabled"])
        self.assertFalse(rec["callable"])
        self.assertTrue(rec["candidate"])

    def test_persist_failure_does_not_succeed_or_write_memory_grant(self):
        task = self._task(self.project_a, status="running")
        with patch.object(QuerySet, "update", side_effect=RuntimeError("forced persist failure")):
            result = persist_granted_skills(task, {TEST_SKILL})
        task.refresh_from_db()
        self.assertFalse(result.get("ok"))
        self.assertNotIn(TEST_SKILL, (task.auth_scope or {}).get("allowed_skills") or [])
        self.assertNotIn(TEST_SKILL, (task.facts or {}).get("granted_auxiliary") or [])
        self.assertFalse(result.get("retry_blocked_step"))

    def test_same_name_skills_are_resolved_per_project(self):
        skill_a = self._install(self.project_a, SAME_NAME, content=_skill_md(SAME_NAME, "from-a"))
        skill_b = self._install(self.project_b, SAME_NAME, content=_skill_md(SAME_NAME, "from-b"))
        picked_a = lookup_project_skill(SAME_NAME, self.project_a.id)
        picked_b = lookup_project_skill(SAME_NAME, self.project_b.id)
        self.assertEqual(picked_a.id, skill_a.id)
        self.assertEqual(picked_b.id, skill_b.id)
        self.assertIn("from-a", picked_a.skill_content)
        self.assertIn("from-b", picked_b.skill_content)

        rec_a = resolve_project_tool_record(
            SAME_NAME,
            project_id=self.project_a.id,
            authorized_names={SAME_NAME},
            executor_mounted=True,
        )
        rec_b = resolve_project_tool_record(
            SAME_NAME,
            project_id=self.project_b.id,
            authorized_names={SAME_NAME},
            executor_mounted=True,
        )
        self.assertEqual(rec_a["skill_id"], skill_a.id)
        self.assertEqual(rec_b["skill_id"], skill_b.id)
        self.assertTrue(rec_a["callable"])
        self.assertTrue(rec_b["callable"])

    def test_disabled_skill_is_installed_but_not_enabled_or_callable(self):
        self._install(self.project_a, SAME_NAME, active=False)
        task = self._task(
            self.project_a,
            auth_scope={"allowed_skills": [SAME_NAME]},
        )
        rec = resolve_project_tool_record(
            SAME_NAME,
            project_id=self.project_a.id,
            task=task,
            executor_mounted=True,
        )
        available = resolve_available_skill_names(
            project_id=self.project_a.id, task=task, auth_scope=task.auth_scope
        )
        self.assertTrue(rec["authorized"])
        self.assertTrue(rec["installed"])
        self.assertFalse(rec["enabled"])
        self.assertFalse(rec["installed_enabled"])
        self.assertFalse(rec["callable"])
        self.assertNotIn(SAME_NAME, available)

        tools = {
            t.name: t
            for t in get_skill_tools(
                user_id=self.user.id,
                project_id=self.project_a.id,
                allowed_skill_names={SAME_NAME},
            )
        }
        set_telemetry_context(
            TelemetryContext(
                runtime_task_id=task.pk,
                granted_skills={SAME_NAME},
            )
        )
        try:
            text = tools["read_skill_content"].invoke({"skill_name": SAME_NAME})
        finally:
            set_telemetry_context(None)
        self.assertIn("未启用", text)

    def test_same_session_switch_project_reresolves_tools(self):
        self._install(self.project_a, SAME_NAME, content=_skill_md(SAME_NAME, "project-a-body"))
        task = self._task(
            self.project_a,
            auth_scope={"allowed_skills": [SAME_NAME]},
        )
        rec_a = resolve_project_tool_record(
            SAME_NAME, project_id=self.project_a.id, task=task, executor_mounted=True
        )
        self.assertTrue(rec_a["installed_enabled"])
        self.assertEqual(rec_a["skill_project_id"], self.project_a.id)

        self.session.project = self.project_b
        self.session.save(update_fields=["project"])
        rec_b = resolve_project_tool_record(
            SAME_NAME,
            project_id=self.project_b.id,
            task=task,
            authorized_names={SAME_NAME},
            executor_mounted=True,
        )
        self.assertFalse(rec_b["installed"])
        self.assertFalse(rec_b["callable"])
        self.assertIsNone(lookup_project_skill(SAME_NAME, self.project_b.id))

        tools_b = {
            t.name: t
            for t in get_skill_tools(
                user_id=self.user.id,
                project_id=self.project_b.id,
                allowed_skill_names={SAME_NAME},
            )
        }
        set_telemetry_context(
            TelemetryContext(runtime_task_id=task.pk, granted_skills={SAME_NAME})
        )
        try:
            text = tools_b["read_skill_content"].invoke({"skill_name": SAME_NAME})
        finally:
            set_telemetry_context(None)
        self.assertIn("未找到", text)
        self.assertNotIn("project-a-body", text)

    def test_approval_restart_resumes_original_step_without_resend(self):
        self._install(self.project_a, SAME_NAME)
        task = self._task(
            self.project_a,
            status="blocked",
            current_stage="run_or_browser",
            facts={"blocked_step": "run_or_browser"},
        )
        persisted = persist_granted_skills(task, {SAME_NAME})
        self.assertTrue(persisted.get("ok"))
        task.refresh_from_db()
        self.assertIn(SAME_NAME, (task.auth_scope or {}).get("allowed_skills") or [])

        # 模拟进程重启：丢掉内存授权，只从数据库恢复
        set_telemetry_context(TelemetryContext(runtime_task_id=task.pk, granted_skills=set()))
        try:
            restored = restore_granted_skills_from_task(task)
        finally:
            set_telemetry_context(None)
        self.assertIn(SAME_NAME, restored)
        resume = resume_after_authorization(
            task,
            skill_name=SAME_NAME,
            project_id=self.project_a.id,
            executor_mounted=True,
        )
        self.assertTrue(resume.get("callable"))
        self.assertTrue(resume.get("retry_current_action"))
        self.assertEqual(resume.get("resume_from_step"), "run_or_browser")
        self.assertFalse(resume.get("require_user_resend"))
        self.assertEqual(task.current_stage, "run_or_browser")
        self.assertEqual(task.goal, "执行当前步骤")

    def test_authorized_but_unusable_does_not_notify_retry(self):
        task = self._task(self.project_a, status="running")
        persisted = persist_granted_skills(task, {TEST_SKILL})
        self.assertTrue(persisted.get("ok"))
        self.assertFalse(persisted.get("retry_blocked_step"))
        rec = resolve_project_tool_record(
            TEST_SKILL, project_id=self.project_a.id, task=task, executor_mounted=True
        )
        self.assertTrue(rec["authorized"])
        self.assertFalse(rec["callable"])
        resume = resume_after_authorization(
            task, skill_name=TEST_SKILL, project_id=self.project_a.id
        )
        self.assertFalse(resume.get("retry_current_action"))
        self.assertFalse(resume.get("require_user_resend"))
        self.assertEqual(resume.get("resume_from_step"), "run_or_browser")

    def test_fallback_gap_does_not_block_ready_primary(self):
        self._install(self.project_a, "loca-stude")
        split = required_primary_skills_for_probe(
            {"steps": [{"step_id": "run_or_browser", "tools": ["loca-stude", "playwright-cli"]}]},
            current_stage="run_or_browser",
            task_plan={
                "nodes": [
                    {
                        "node_id": "run_or_browser",
                        "primary_candidates": ["loca-stude"],
                        "fallback_candidates": ["playwright-cli", "url-reader"],
                    }
                ]
            },
        )
        available = resolve_available_skill_names(project_id=self.project_a.id)
        probe = probe_required_capabilities(
            required_skills=split["primary"],
            optional_skills=split["optional"],
            mount_execute=True,
            executor_mounted=True,
            skill_names_available=sorted(available | {"loca-stude"}),
            project_id=self.project_a.id,
        )
        self.assertEqual(split["primary"], ["loca-stude"])
        self.assertTrue(probe.get("ok"))
        missing_caps = {m.get("capability") for m in (probe.get("missing") or [])}
        self.assertNotIn("playwright-cli", missing_caps)
        self.assertNotIn("url-reader", missing_caps)

    def test_new_skill_integrates_via_capability_contract(self):
        content = _skill_md(
            "invoice-reader",
            capability="invoice.read",
            inputs=["invoice_id"],
            outputs="invoice_fields",
            risk="read",
            evidence_type="structured_record",
        )
        contract = parse_skill_capability_contract(
            skill_name="invoice-reader", skill_content=content
        )
        self.assertEqual(contract["capability"], "invoice.read")
        self.assertEqual(contract["inputs"], ["invoice_id"])
        self.assertEqual(contract["outputs"], "invoice_fields")
        self.assertEqual(contract["risk"], "read")
        self.assertEqual(contract["evidence_type"], "structured_record")
        self.assertTrue(contract["complete"])

        skill = self._install(self.project_a, "invoice-reader", content=content)
        rec = resolve_project_tool_record(
            "invoice-reader",
            project_id=self.project_a.id,
            authorized_names={"invoice-reader"},
            executor_mounted=True,
            skill_content=skill.skill_content,
        )
        self.assertTrue(rec["contract_ok"])
        self.assertEqual(rec["contract"]["capability"], "invoice.read")
        self.assertTrue(rec["callable"])
