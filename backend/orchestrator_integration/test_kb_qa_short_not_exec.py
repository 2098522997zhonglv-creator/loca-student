"""中途领域知识问答不得被 pending 账本强绑成长浏览器环。"""
from __future__ import annotations

from django.test import SimpleTestCase

from orchestrator_integration.turn_context import (
    TURN_CONTINUE,
    TURN_NEW,
    TURN_SUPPLEMENT,
    PriorTaskContext,
    classify_turn_relation,
    is_domain_knowledge_qa,
    should_preserve_execution,
)


class DomainKnowledgeQaRoutingTests(SimpleTestCase):
    def _exec_prior(self, **kwargs):
        base = dict(
            task_pk=271,
            public_task_id="c0a34b8a17fd",
            goal="验证商品264370是否翻译与翻译标识联动",
            current_stage="run_or_browser",
            status="running",
            stage_plan=[{"stage_id": "run_or_browser"}],
            has_incomplete_execute_ledger=True,
        )
        base.update(kwargs)
        return PriorTaskContext(**base)

    def test_short_domain_qa_is_new_not_supplement(self):
        prior = self._exec_prior()
        for msg in (
            "是否翻译是什么意思",
            "翻译标识必填吗？",
            "这个字段怎么用",
            "166站点地址是什么",
            "166站点地址是什么？",
            "测试环境地址是什么",
        ):
            with self.subTest(msg=msg):
                self.assertTrue(is_domain_knowledge_qa(msg), msg)
                rel = classify_turn_relation(msg, prior, open_count=1)
                self.assertEqual(rel, TURN_NEW, msg)
                self.assertFalse(should_preserve_execution(prior, rel), msg)

    def test_task_meta_qa_still_continues(self):
        prior = self._exec_prior()
        msg = "当前进度卡住了到底是什么意思"
        self.assertFalse(is_domain_knowledge_qa(msg))
        rel = classify_turn_relation(msg, prior, open_count=1)
        self.assertEqual(rel, TURN_CONTINUE)
        self.assertTrue(should_preserve_execution(prior, rel))

    def test_site_supplement_still_preserves(self):
        prior = self._exec_prior()
        for msg in ("美站", "后台用测试环境，站点选美站。"):
            with self.subTest(msg=msg):
                self.assertFalse(is_domain_knowledge_qa(msg), msg)
                rel = classify_turn_relation(msg, prior, open_count=1)
                self.assertEqual(rel, TURN_SUPPLEMENT, msg)
                self.assertTrue(should_preserve_execution(prior, rel), msg)

    def test_diagnosis_why_not_run_not_domain_kb(self):
        msg = "为什么其余用例没有运行 给我具体原因"
        self.assertFalse(is_domain_knowledge_qa(msg))
        prior = self._exec_prior(waiting_captcha=True, status="blocked")
        rel = classify_turn_relation(msg, prior, open_count=1)
        self.assertEqual(rel, TURN_CONTINUE)
