"""Regression for KB answers incorrectly blocked by executor wording."""
import unittest
from orchestrator_integration.final_response_policy import (
    should_correct_executor_deferral, executor_deferral_match,
)

class ExecutorDeferralScopeTests(unittest.TestCase):
    def test_kb_answer_with_followup_wording_is_preserved(self):
        self.assertFalse(should_correct_executor_deferral(
            "文件按名称排序。请回复继续，我可以补充说明。", pure_knowledge_qa=True))

    def test_kb_answer_does_not_require_an_executor(self):
        self.assertFalse(should_correct_executor_deferral(
            "请先重新挂载执行工具后继续。", pure_knowledge_qa=True))

    def test_execution_task_still_detects_remount_deferral(self):
        self.assertTrue(should_correct_executor_deferral(
            "请先重新挂载执行工具后继续。", pure_knowledge_qa=False))

    def test_normal_execution_report_is_not_rewritten(self):
        self.assertFalse(should_correct_executor_deferral("已执行上传，计数为1/1，预览已刷新。"))

    def test_diagnostic_returns_matched_fragment(self):
        self.assertIn("重新挂载", executor_deferral_match("请先重新挂载执行工具后继续。"))
        self.assertEqual(executor_deferral_match("正常回答"), "")
