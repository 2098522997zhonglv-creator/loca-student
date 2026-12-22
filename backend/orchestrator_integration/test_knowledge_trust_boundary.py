"""第三批：知识可信度和项目边界。只用隔离库，不测线上数据。"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TransactionTestCase
from django.utils import timezone

from knowledge.models import Document, KnowledgeBase
from langgraph_integration.views import (
    _format_project_credentials,
    _inject_project_context,
)
from orchestrator_integration.behavior_memory import (
    UserBehaviorStore,
    prefetch_user_behavior_context,
)
from orchestrator_integration.credential_refs import (
    format_project_credentials_for_prompt,
    project_credential_ref,
    redact_secrets_for_model,
    resolve_credential_refs,
    turn_secret_ref,
)
from orchestrator_integration.knowledge_scope import (
    bind_knowledge_base_to_project,
    format_source_label,
    knowledge_base_document_version,
    permission_scope_for,
)
from orchestrator_integration.models import UserBehaviorEvent
from orchestrator_integration.qa_answer_cache import (
    invalidate_kb_qa_answers,
    lookup_kb_qa_answer,
    record_kb_qa_answer,
)
from orchestrator_integration.turn_context import looks_like_captcha_reply
from projects.models import Project, ProjectCredential, ProjectMember


PLACEHOLDER_SECRET = "iso-placeholder-secret"
PLACEHOLDER_CAPTCHA = "A9K2"
QUESTION = "素材库的文件排序方式是什么"
ANSWER = "素材库按更新时间倒序排列，来源见《排序说明》。这是一条足够长的缓存回答。"


def _fail_vector(*_args, **_kwargs):
    raise RuntimeError("isolation test: vector backend unused")


class KnowledgeTrustBoundaryTests(TransactionTestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="kb-bound", password="x")
        self.other = user_model.objects.create_user(username="kb-other", password="x")
        self.project_a = Project.objects.create(name="kb-bound-a", creator=self.user)
        self.project_b = Project.objects.create(name="kb-bound-b", creator=self.user)
        ProjectMember.objects.create(
            project=self.project_a, user=self.user, role="member"
        )
        ProjectMember.objects.create(
            project=self.project_b, user=self.user, role="admin"
        )
        self.kb_a = KnowledgeBase.objects.create(
            name="项目默认库", project=self.project_a, creator=self.user
        )
        self.kb_b = KnowledgeBase.objects.create(
            name="项目默认库", project=self.project_b, creator=self.user
        )
        self.doc_a = Document.objects.create(
            knowledge_base=self.kb_a,
            title="排序说明",
            document_type="dingtalk",
            content="按更新时间排序",
            status="completed",
            processed_at=timezone.now(),
            external_id="node-a",
            external_modified_at=timezone.now(),
            uploader=self.user,
        )

    def test_uuid_kb_id_is_not_coerced_to_int(self):
        from orchestrator_integration.qa_answer_cache import _kb_id_int
        from orchestrator_integration.knowledge_scope import normalize_kb_id

        kb_id = str(self.kb_a.id)
        self.assertIsNone(_kb_id_int(kb_id))
        self.assertEqual(normalize_kb_id(kb_id), kb_id)
        self.assertEqual(
            bind_knowledge_base_to_project(kb_id, self.project_a.id), kb_id
        )

    def test_cache_read_write_invalidate_use_uuid_and_scope(self):
        kb_id = str(self.kb_a.id)
        with patch(
            "orchestrator_integration.qa_answer_cache._get_embeddings",
            side_effect=_fail_vector,
        ), patch(
            "orchestrator_integration.qa_answer_cache._get_qdrant_client",
            side_effect=_fail_vector,
        ):
            written = record_kb_qa_answer(
                self.user.id,
                kb_id,
                QUESTION,
                ANSWER,
                project_id=self.project_a.id,
                sources=["排序说明"],
            )
            self.assertTrue(written)
            hit = lookup_kb_qa_answer(
                self.user.id,
                kb_id,
                QUESTION,
                project_id=self.project_a.id,
            )
            self.assertIsNotNone(hit)
            self.assertEqual(hit["knowledge_base_id"], kb_id)
            self.assertEqual(hit["project_id"], self.project_a.id)
            self.assertEqual(
                hit["permission_scope"],
                permission_scope_for(self.user.id, self.project_a.id),
            )
            self.assertEqual(
                hit["document_version"],
                knowledge_base_document_version(kb_id),
            )

            other_project = lookup_kb_qa_answer(
                self.user.id,
                kb_id,
                QUESTION,
                project_id=self.project_b.id,
            )
            self.assertIsNone(other_project)

            other_kb = lookup_kb_qa_answer(
                self.user.id,
                str(self.kb_b.id),
                QUESTION,
                project_id=self.project_b.id,
            )
            self.assertIsNone(other_kb)

            member_scope = permission_scope_for(self.user.id, self.project_a.id)
            ProjectMember.objects.filter(
                project=self.project_a, user=self.user
            ).update(role="admin")
            role_changed = lookup_kb_qa_answer(
                self.user.id,
                kb_id,
                QUESTION,
                project_id=self.project_a.id,
            )
            self.assertIsNone(role_changed)
            ProjectMember.objects.filter(
                project=self.project_a, user=self.user
            ).update(role="member")
            self.assertEqual(
                permission_scope_for(self.user.id, self.project_a.id), member_scope
            )

            restored = lookup_kb_qa_answer(
                self.user.id,
                kb_id,
                QUESTION,
                project_id=self.project_a.id,
            )
            self.assertIsNotNone(restored)

            invalidated = invalidate_kb_qa_answers(
                self.user.id,
                kb_id,
                QUESTION,
                project_id=self.project_a.id,
            )
            self.assertGreaterEqual(invalidated, 1)
            self.assertIsNone(
                lookup_kb_qa_answer(
                    self.user.id,
                    kb_id,
                    QUESTION,
                    project_id=self.project_a.id,
                )
            )

    def test_document_update_requires_requery_and_keeps_source(self):
        kb_id = str(self.kb_a.id)
        with patch(
            "orchestrator_integration.qa_answer_cache._get_embeddings",
            side_effect=_fail_vector,
        ), patch(
            "orchestrator_integration.qa_answer_cache._get_qdrant_client",
            side_effect=_fail_vector,
        ):
            record_kb_qa_answer(
                self.user.id,
                kb_id,
                QUESTION,
                ANSWER,
                project_id=self.project_a.id,
                sources=["排序说明"],
                source_labels=["钉钉文档《排序说明》"],
            )
            self.assertIsNotNone(
                lookup_kb_qa_answer(
                    self.user.id, kb_id, QUESTION, project_id=self.project_a.id
                )
            )
            old_version = knowledge_base_document_version(kb_id)
            self.doc_a.external_modified_at = timezone.now() + timedelta(minutes=5)
            self.doc_a.processed_at = timezone.now() + timedelta(minutes=5)
            self.doc_a.content = "改为按名称排序"
            self.doc_a.save()
            new_version = knowledge_base_document_version(kb_id)
            self.assertNotEqual(old_version, new_version)
            self.assertIsNone(
                lookup_kb_qa_answer(
                    self.user.id, kb_id, QUESTION, project_id=self.project_a.id
                )
            )

        label = format_source_label(
            {"document_id": str(self.doc_a.id), "source": self.doc_a.title}
        )
        self.assertIn("钉钉文档", label)
        self.assertIn("排序说明", label)
        self.assertIn("版本", label)

        from knowledge.dingtalk_sync import upsert_dingtalk_document

        later = timezone.now() + timedelta(hours=1)
        with patch(
            "knowledge.dingtalk_sync.parse_dingtalk_modified_time",
            return_value=later,
        ), patch("knowledge.dingtalk_sync._process_now"):
            _doc, action = upsert_dingtalk_document(
                knowledge_base=self.kb_a,
                node={
                    "nodeId": "node-a",
                    "name": "排序说明",
                    "url": "https://alidocs.example.test/node-a",
                    "workspaceId": "ws-a",
                },
                uploader=self.user,
                process=True,
            )
        self.assertEqual(action, "updated")
        self.doc_a.refresh_from_db()
        self.assertEqual(self.doc_a.content, "改为按名称排序")

    def test_cross_project_kb_is_not_bound(self):
        self.assertIsNone(
            bind_knowledge_base_to_project(str(self.kb_b.id), self.project_a.id)
        )
        self.assertEqual(
            bind_knowledge_base_to_project(str(self.kb_a.id), self.project_a.id),
            str(self.kb_a.id),
        )

    def test_behavior_search_is_split_by_project(self):
        store = UserBehaviorStore()
        with patch(
            "orchestrator_integration.behavior_memory._get_embeddings",
            side_effect=_fail_vector,
        ), patch(
            "orchestrator_integration.behavior_memory._get_qdrant_client",
            side_effect=_fail_vector,
        ):
            store.record(
                self.user.id,
                "user_correction",
                "用户纠正: 项目A入口是 a.example.test",
                project_id=self.project_a.id,
            )
            store.record(
                self.user.id,
                "user_correction",
                "用户纠正: 项目B入口是 b.example.test",
                project_id=self.project_b.id,
            )
            hits_a = store.search(
                self.user.id, "入口", top_k=5, project_id=self.project_a.id
            )
            hits_b = store.search(
                self.user.id, "入口", top_k=5, project_id=self.project_b.id
            )
        summaries_a = " ".join(item.get("summary_text") or "" for item in hits_a)
        summaries_b = " ".join(item.get("summary_text") or "" for item in hits_b)
        self.assertIn("a.example.test", summaries_a)
        self.assertNotIn("b.example.test", summaries_a)
        self.assertIn("b.example.test", summaries_b)
        self.assertNotIn("a.example.test", summaries_b)

        with patch(
            "orchestrator_integration.behavior_memory._get_embeddings",
            side_effect=_fail_vector,
        ), patch(
            "orchestrator_integration.behavior_memory._get_qdrant_client",
            side_effect=_fail_vector,
        ):
            ctx_a = prefetch_user_behavior_context(
                self.user.id, "入口", top_k=5, project_id=self.project_a.id
            )
        self.assertIn("a.example.test", ctx_a)
        self.assertNotIn("b.example.test", ctx_a)
        self.assertEqual(
            UserBehaviorEvent.objects.filter(user=self.user).count(), 2
        )

    def test_credentials_stay_out_of_model_context(self):
        cred = ProjectCredential.objects.create(
            project=self.project_a,
            system_url="https://iso.example.test",
            username="iso-user",
            password=PLACEHOLDER_SECRET,
            user_role="admin",
        )
        prompt_text = format_project_credentials_for_prompt(self.project_a)
        self.assertNotIn(PLACEHOLDER_SECRET, prompt_text)
        self.assertIn(project_credential_ref(cred.id, "password"), prompt_text)

        from asgiref.sync import async_to_sync

        injected = async_to_sync(_inject_project_context)(
            "系统提示\n{credentials_info}", self.project_a
        )
        self.assertNotIn(PLACEHOLDER_SECRET, injected)
        self.assertIn("密码引用:", injected)

        formatted = async_to_sync(_format_project_credentials)(self.project_a)
        self.assertNotIn(PLACEHOLDER_SECRET, formatted)

        model_user = redact_secrets_for_model(
            f"请登录，密码: {PLACEHOLDER_SECRET}",
            project=self.project_a,
            session_id="sess-cred",
            capture_turn_secrets=True,
        )
        self.assertNotIn(PLACEHOLDER_SECRET, model_user)

        self.assertTrue(looks_like_captcha_reply(PLACEHOLDER_CAPTCHA))
        model_captcha = redact_secrets_for_model(
            PLACEHOLDER_CAPTCHA,
            project=self.project_a,
            session_id="sess-cred",
            capture_turn_secrets=True,
        )
        self.assertNotIn(PLACEHOLDER_CAPTCHA, model_captcha)
        self.assertIn(turn_secret_ref("captcha"), model_captcha)

        script = (
            "await helpers.loginAdminViaUC(page, url, user, "
            f"'{project_credential_ref(cred.id, 'password')}');"
            f" await page.fill('#captcha', '{turn_secret_ref('captcha')}');"
        )
        self.assertNotIn(PLACEHOLDER_SECRET, script)
        resolved = resolve_credential_refs(
            script, project_id=self.project_a.id, session_id="sess-cred"
        )
        self.assertIn(PLACEHOLDER_SECRET, resolved)
        self.assertIn(PLACEHOLDER_CAPTCHA, resolved)

        other = resolve_credential_refs(
            project_credential_ref(cred.id, "password"),
            project_id=self.project_b.id,
            session_id="sess-cred",
        )
        self.assertNotIn(PLACEHOLDER_SECRET, other)
