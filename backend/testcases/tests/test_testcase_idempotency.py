"""用例创建接口按 Idempotency-Key 去重。"""

from django.contrib.auth.models import User
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from projects.models import Project
from testcases.models import TestCase as TestCaseModel
from testcases.models import TestCaseModule


class TestCaseIdempotencyApiTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            username="idemp-user",
            password="password",
            email="idemp@example.com",
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        self.project = Project.objects.create(
            name="Idemp Project",
            description="idempotency",
            creator=self.user,
        )
        self.module = TestCaseModule.objects.create(
            project=self.project,
            name="Idemp Module",
            creator=self.user,
        )
        self.url = f"/api/projects/{self.project.id}/testcases/"
        self.payload = {
            "name": "idempotent case",
            "level": "P1",
            "module_id": self.module.id,
            "steps": [
                {
                    "step_number": 1,
                    "description": "open",
                    "expected_result": "ok",
                }
            ],
        }

    def test_same_idempotency_key_returns_original_row(self):
        first = self.client.post(
            self.url,
            self.payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY="case-write-1",
        )
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        second = self.client.post(
            self.url,
            {**self.payload, "name": "should not create another"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="case-write-1",
        )
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(second.data["id"], first.data["id"])
        self.assertEqual(
            TestCaseModel.objects.filter(project=self.project).count(),
            1,
        )
        row = TestCaseModel.objects.get(pk=first.data["id"])
        self.assertEqual(row.idempotency_key, "case-write-1")
        self.assertEqual(row.name, "idempotent case")
