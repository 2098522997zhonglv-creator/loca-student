# -*- coding: utf-8 -*-
"""UiElement 列表：?page=<UiPage.id> 不得与分页页码冲突导致 404。"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from projects.models import Project
from ui_automation.models import UiElement, UiModule, UiPage


class ElementListPageFilterTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="el-page", password="x")
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        self.project = Project.objects.create(name="el-proj")
        self.module = UiModule.objects.create(
            project=self.project, name="m", creator=self.user
        )
        # 造出 id>=2 的页面，复现「page=页面id 被当成页码」404
        for i in range(25):
            UiPage.objects.create(
                project=self.project,
                module=self.module,
                name=f"pad-{i}",
                creator=self.user,
            )
        self.page = UiPage.objects.create(
            project=self.project,
            module=self.module,
            name="target-page",
            creator=self.user,
        )
        self.assertGreaterEqual(self.page.id, 2)
        UiElement.objects.create(
            page=self.page,
            name="btn",
            locator_type="css",
            locator_value="#ok",
            creator=self.user,
        )

    def test_filter_by_page_id_not_pagination_404(self):
        resp = self.client.get(
            "/api/ui-automation/elements/", {"page": self.page.id}
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data.get("count"), 1)
        results = resp.data.get("results") or []
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].get("name"), "btn")

    def test_page_num_still_paginates(self):
        resp = self.client.get(
            "/api/ui-automation/elements/",
            {"page": self.page.id, "page_num": 1},
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data.get("count"), 1)
