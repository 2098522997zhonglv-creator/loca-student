"""平台预置 Skill 在非安装项目上仍须进入运行时注册表。"""

from __future__ import annotations

import asyncio
import os

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase

from orchestrator_integration.builtin_tools.skill_tools import get_skill_tools
from orchestrator_integration.project_tool_record import (
    installed_enabled_skill_names,
    list_visible_project_skill_names,
    lookup_project_skill,
)
from orchestrator_integration.task_orchestrator.env_readiness import (
    probe_required_capabilities,
    resolve_available_skill_names,
)
from orchestrator_integration.task_goal import parse_task_goal
from orchestrator_integration.task_orchestrator.plan import (
    build_readonly_query_nodes,
    classify_readonly_query_scope,
)
from projects.models import Project
from skills.models import Skill


PLATFORM_SKILL = "loca-stude"
CUSTOM_SKILL = "same-named-skill"


def _skill_md(name: str, body: str) -> str:
    return f"---\nname: {name}\ndescription: {name} demo\n---\n{body}\n"


class ProjectSkillRuntimeRegistryTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="skillreg", password="x")
        self.project_a = Project.objects.create(name="skill-home", creator=self.user)
        self.project_b = Project.objects.create(name="skill-other", creator=self.user)

    def _install(self, project, name, *, active=True, content=None):
        skill = Skill.objects.create(
            project=project,
            creator=self.user,
            name=name,
            description=f"{name} desc",
            skill_content=content or _skill_md(name, f"{name}-body"),
            is_active=active,
        )
        rel = f"skills/{project.id}/{skill.id}"
        full = os.path.join(settings.MEDIA_ROOT, rel)
        os.makedirs(full, exist_ok=True)
        skill.skill_path = rel
        skill.save(update_fields=["skill_path"])
        return skill

    def test_readonly_list_goal_stays_on_query_case_list(self):
        msg = "只读查询当前项目「SKU预览文件适配」模块的用例列表和总数，不执行用例。"
        goal = parse_task_goal(msg)
        self.assertEqual(goal.path, "readonly")
        self.assertEqual(goal.readonly_scope, "list")
        self.assertTrue(goal.do_not_execute)
        self.assertEqual(classify_readonly_query_scope(msg), "list")
        self.assertEqual(
            [node.node_id for node in build_readonly_query_nodes(goal.readonly_scope)],
            ["query_case_list"],
        )

    def test_platform_skill_installed_on_first_project_is_visible_elsewhere(self):
        installed = self._install(
            self.project_a,
            PLATFORM_SKILL,
            content=_skill_md(PLATFORM_SKILL, "platform-home-copy"),
        )
        found = lookup_project_skill(PLATFORM_SKILL, self.project_b.id)
        self.assertIsNotNone(found)
        self.assertEqual(found.id, installed.id)
        visible = list_visible_project_skill_names(self.project_b.id)
        self.assertIn(PLATFORM_SKILL, visible)

        tools = {
            t.name: t
            for t in get_skill_tools(
                user_id=self.user.id,
                project_id=self.project_b.id,
                allowed_skill_names={PLATFORM_SKILL, "ui-automation"},
            )
        }
        text = tools["read_skill_content"].invoke({"skill_name": PLATFORM_SKILL})
        self.assertIn("platform-home-copy", text)
        self.assertNotIn("未找到", text)
        self.assertNotIn("可用的 Skills: []", text)

        ui_text = tools["read_skill_content"].invoke({"skill_name": "ui-automation"})
        self.assertNotIn("可用的 Skills: []", ui_text)
        self.assertNotIn("未找到名为 'ui-automation'", ui_text)

    def test_custom_skill_does_not_leak_across_projects(self):
        self._install(
            self.project_a,
            CUSTOM_SKILL,
            content=_skill_md(CUSTOM_SKILL, "custom-a-only"),
        )
        self.assertIsNone(lookup_project_skill(CUSTOM_SKILL, self.project_b.id))
        self.assertNotIn(
            CUSTOM_SKILL, list_visible_project_skill_names(self.project_b.id)
        )
        tools = {
            t.name: t
            for t in get_skill_tools(
                user_id=self.user.id,
                project_id=self.project_b.id,
                allowed_skill_names={CUSTOM_SKILL},
            )
        }
        text = tools["read_skill_content"].invoke({"skill_name": CUSTOM_SKILL})
        self.assertIn("未找到", text)
        self.assertNotIn("custom-a-only", text)

    def test_local_inactive_override_hides_platform_skill(self):
        self._install(
            self.project_a,
            PLATFORM_SKILL,
            content=_skill_md(PLATFORM_SKILL, "platform-home-copy"),
        )
        local = self._install(
            self.project_b,
            PLATFORM_SKILL,
            active=False,
            content=_skill_md(PLATFORM_SKILL, "local-disabled"),
        )
        found = lookup_project_skill(PLATFORM_SKILL, self.project_b.id)
        self.assertEqual(found.id, local.id)
        self.assertFalse(found.is_active)
        self.assertNotIn(
            PLATFORM_SKILL, list_visible_project_skill_names(self.project_b.id)
        )
        tools = {
            t.name: t
            for t in get_skill_tools(
                user_id=self.user.id,
                project_id=self.project_b.id,
                allowed_skill_names={PLATFORM_SKILL},
            )
        }
        text = tools["read_skill_content"].invoke({"skill_name": PLATFORM_SKILL})
        self.assertIn("未启用", text)

    def test_bundled_platform_skill_loads_when_registry_has_no_rows(self):
        self.assertFalse(Skill.objects.filter(name=PLATFORM_SKILL).exists())
        found = lookup_project_skill(PLATFORM_SKILL, self.project_b.id)
        self.assertIsNotNone(found)
        self.assertIn("loca-stude", found.skill_content)
        self.assertTrue(os.path.isdir(found.get_full_path()))
        visible = list_visible_project_skill_names(self.project_b.id)
        self.assertIn(PLATFORM_SKILL, visible)
        self.assertIn("ui-automation", visible)

        tools = {
            t.name: t
            for t in get_skill_tools(
                user_id=self.user.id,
                project_id=self.project_b.id,
                allowed_skill_names={PLATFORM_SKILL},
            )
        }
        text = tools["read_skill_content"].invoke({"skill_name": PLATFORM_SKILL})
        self.assertIn("loca_stude", text.lower().replace("-", "_"))
        self.assertNotIn("未找到", text)

    def test_async_env_probe_keeps_platform_skills_visible(self):
        """直播异步流里环境探测不得把已授权的平台 Skill 判成缺失。"""
        self._install(
            self.project_a,
            PLATFORM_SKILL,
            content=_skill_md(PLATFORM_SKILL, "platform-home-copy"),
        )
        self._install(
            self.project_a,
            "ui-automation",
            content=_skill_md("ui-automation", "ui-home-copy"),
        )

        async def _probe_from_async_stream():
            visible = list_visible_project_skill_names(self.project_b.id)
            installed = installed_enabled_skill_names(project_id=self.project_b.id)
            available = resolve_available_skill_names(
                project_id=self.project_b.id,
                mounted_tool_names=[
                    "execute_skill_script",
                    "read_skill_content",
                ],
            )
            found = lookup_project_skill(PLATFORM_SKILL, self.project_b.id)
            probe = probe_required_capabilities(
                required_skills=[PLATFORM_SKILL, "ui-automation"],
                mount_execute=True,
                executor_mounted=True,
                skill_names_available=sorted(available),
                project_id=self.project_b.id,
            )
            return visible, installed, available, found, probe

        visible, installed, available, found, probe = asyncio.run(
            _probe_from_async_stream()
        )
        self.assertIn(PLATFORM_SKILL, visible)
        self.assertIn("ui-automation", visible)
        self.assertIn(PLATFORM_SKILL, installed)
        self.assertIn(PLATFORM_SKILL, available)
        self.assertIsNotNone(found)
        self.assertTrue(probe.get("ok"), probe)
