"""UI 元素注册：去重 upsert、项目隔离 resolve、会话已生效表。"""
from __future__ import annotations

from django.contrib.auth.models import User
from django.test import TestCase, SimpleTestCase
from rest_framework.test import APIClient
from rest_framework import status

from projects.models import Project, ProjectMember
from ui_automation.models import UiElement, UiModule, UiPage


class ElementRegistryUpsertTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(username="reg_u", password="x")
        self.project = Project.objects.create(name="Reg Proj")
        ProjectMember.objects.create(project=self.project, user=self.user, role="admin")
        self.module = UiModule.objects.create(
            project=self.project, name="M", creator=self.user
        )
        self.page = UiPage.objects.create(
            project=self.project,
            module=self.module,
            name="Login",
            url="/login",
            creator=self.user,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_create_upserts_same_locator(self):
        from ui_automation.element_registry import upsert_ui_element

        a, created1 = upsert_ui_element(
            self.page,
            name="用户名",
            locator_type="css",
            locator_value="#username",
            creator=self.user,
            source="agent",
            biz_tag="login",
        )
        b, created2 = upsert_ui_element(
            self.page,
            name="账号输入框",
            locator_type="css",
            locator_value="#username",
            creator=self.user,
            source="agent",
            description="登录账号",
        )
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(a.id, b.id)
        self.assertEqual(UiElement.objects.filter(page=self.page).count(), 1)
        b.refresh_from_db()
        self.assertEqual(b.name, "账号输入框")
        self.assertEqual(b.description, "登录账号")
        self.assertEqual(b.status, "active")

    def test_batch_upsert_api(self):
        r1 = self.client.post(
            "/api/ui-automation/elements/batch-upsert/",
            {
                "page_id": self.page.id,
                "source": "agent",
                "elements": [
                    {
                        "name": "保存",
                        "locator_type": "text",
                        "locator_value": "保存",
                        "role_tag": "button",
                        "biz_tag": "save",
                    },
                    {
                        "name": "保存按钮",
                        "locator_type": "text",
                        "locator_value": "保存",
                        "role_tag": "button",
                    },
                ],
            },
            format="json",
        )
        self.assertEqual(r1.status_code, status.HTTP_200_OK)
        self.assertEqual(r1.data["created"], 1)
        self.assertEqual(r1.data["updated"], 1)
        self.assertEqual(UiElement.objects.filter(page=self.page).count(), 1)

    def test_resolve_is_project_scoped(self):
        other = Project.objects.create(name="Other")
        mod2 = UiModule.objects.create(project=other, name="M2", creator=self.user)
        page2 = UiPage.objects.create(
            project=other, module=mod2, name="P2", creator=self.user
        )
        UiElement.objects.create(
            page=self.page,
            name="本项目保存",
            locator_type="text",
            locator_value="保存",
            biz_tag="save",
            creator=self.user,
        )
        UiElement.objects.create(
            page=page2,
            name="他项目保存",
            locator_type="text",
            locator_value="保存",
            biz_tag="save",
            creator=self.user,
        )
        resp = self.client.get(
            "/api/ui-automation/elements/resolve/",
            {"project_id": self.project.id, "q": "保存"},
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        names = [row["name"] for row in resp.data["data"]]
        self.assertIn("本项目保存", names)
        self.assertNotIn("他项目保存", names)


class EffectiveUiElementSessionTests(SimpleTestCase):
    def test_session_prefers_verified_rows(self):
        from orchestrator_integration.ui_element_session import (
            remember_effective_element,
            resolve_from_session_then_db,
        )

        facts = {}
        facts = remember_effective_element(
            facts,
            {
                "name": "预览",
                "locator_type": "css",
                "locator_value": ".preview-btn",
                "page_id": 9,
                "project_id": 1,
                "source": "live",
            },
            page_id=9,
        )
        # DB 层在无 Django DB 时可能空；会话层必须命中
        out = resolve_from_session_then_db(
            facts, project_id=1, page_id=9, name="预览", limit=5
        )
        self.assertEqual(len(out["session"]), 1)
        self.assertEqual(out["session"][0]["locator_value"], ".preview-btn")
        self.assertEqual(out["order"][0], "session")
