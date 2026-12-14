"""UI 元素注册：去重 upsert、项目隔离 resolve、会话已生效表、向量旁路。"""
from __future__ import annotations

import json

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
        self.assertIn("vector", out["order"])

    def test_apply_verify_outcome_ok_and_fail(self):
        from unittest.mock import patch
        from orchestrator_integration.ui_element_session import (
            apply_element_verify_outcome,
            list_effective_elements,
        )

        facts = apply_element_verify_outcome(
            {},
            {
                "ok": True,
                "element": {
                    "id": 42,
                    "name": "保存",
                    "locator_type": "text",
                    "locator_value": "保存",
                    "page_id": 3,
                    "project_id": 1,
                },
            },
        )
        rows = list_effective_elements(facts, page_id=3)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["element_id"], 42)

        with patch(
            "ui_automation.element_registry.mark_element_stale", return_value=None
        ):
            facts = apply_element_verify_outcome(
                facts,
                {
                    "ok": False,
                    "element_id": 42,
                    "locator_type": "text",
                    "locator_value": "保存",
                    "page_id": 3,
                },
            )
        self.assertEqual(list_effective_elements(facts, page_id=3), [])


class ElementVectorBypassTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(username="vec_u", password="x")
        self.project = Project.objects.create(name="Vec Proj")
        ProjectMember.objects.create(project=self.project, user=self.user, role="admin")
        self.module = UiModule.objects.create(
            project=self.project, name="M", creator=self.user
        )
        self.page = UiPage.objects.create(
            project=self.project,
            module=self.module,
            name="Goods",
            url="/goods",
            creator=self.user,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_upsert_schedules_vector_sync(self):
        from unittest.mock import patch
        from ui_automation.element_registry import upsert_ui_element

        # TestCase 外层事务不 commit，这里强制 on_commit 回调立刻执行
        with patch(
            "ui_automation.element_registry.transaction.on_commit",
            side_effect=lambda fn: fn(),
        ):
            with patch(
                "ui_automation.element_vectors.upsert_element_vector"
            ) as mocked:
                el, created = upsert_ui_element(
                    self.page,
                    name="定制设置",
                    locator_type="text",
                    locator_value="定制设置",
                    creator=self.user,
                    source="agent",
                    biz_tag="goods_action",
                )
                self.assertTrue(created)
                mocked.assert_called()
                self.assertEqual(mocked.call_args[0][0].id, el.id)

    def test_resolve_merges_vector_hits(self):
        from unittest.mock import patch

        el = UiElement.objects.create(
            page=self.page,
            name="行内预览",
            locator_type="text",
            locator_value="预览",
            description="商品行预览入口",
            biz_tag="preview",
            creator=self.user,
        )
        # 结构化检索用无关词，靠向量旁路命中
        with patch(
            "ui_automation.element_vectors.search_element_vectors",
            return_value=[
                {
                    "id": el.id,
                    "score": 0.91,
                    "page_id": self.page.id,
                    "project_id": self.project.id,
                    "name": el.name,
                    "locator_type": el.locator_type,
                    "locator_value": el.locator_value,
                    "status": "active",
                    "source": "vector",
                }
            ],
        ):
            resp = self.client.get(
                "/api/ui-automation/elements/resolve/",
                {
                    "project_id": self.project.id,
                    "q": "打开预览页看看效果",
                    "include_vector": 1,
                },
            )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        ids = [row["id"] for row in resp.data["data"]]
        self.assertIn(el.id, ids)
        self.assertTrue(any(row.get("match") == "vector" for row in resp.data["vector"]))

    def test_mark_stale_api_and_note_verified(self):
        from unittest.mock import patch

        el = UiElement.objects.create(
            page=self.page,
            name="保存",
            locator_type="text",
            locator_value="保存",
            creator=self.user,
        )
        with patch("ui_automation.element_vectors.upsert_element_vector"):
            with patch("ui_automation.element_vectors.delete_element_vector"):
                stale = self.client.post(
                    f"/api/ui-automation/elements/{el.id}/mark-stale/"
                )
        self.assertEqual(stale.status_code, status.HTTP_200_OK)
        el.refresh_from_db()
        self.assertEqual(el.status, "stale")
        self.assertFalse(stale.data["element_verify_outcome"]["ok"])

        with patch("ui_automation.element_vectors.upsert_element_vector"):
            ok = self.client.post(
                f"/api/ui-automation/elements/{el.id}/note-verified/",
                {"page_url": "/goods"},
                format="json",
            )
        self.assertEqual(ok.status_code, status.HTTP_200_OK)
        el.refresh_from_db()
        self.assertEqual(el.status, "active")
        self.assertTrue(ok.data["element_verify_outcome"]["ok"])


class ExtractElementVerifyOutcomeTests(SimpleTestCase):
    def test_extract_from_json_blob(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            _extract_element_verify_outcome,
        )

        blob = json.dumps(
            {
                "status": "success",
                "element_verify_outcome": {
                    "ok": True,
                    "element_id": 7,
                    "element": {"id": 7, "name": "保存"},
                },
            },
            ensure_ascii=False,
        )
        out = _extract_element_verify_outcome("ok\n" + blob)
        self.assertTrue(out["ok"])
        self.assertEqual(out["element_id"], 7)
