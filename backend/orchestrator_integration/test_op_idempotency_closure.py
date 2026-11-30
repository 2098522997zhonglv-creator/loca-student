"""操作级幂等 / 三段检查点 / 任务卡与报告同口径 / 截图落盘。"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from django.test import SimpleTestCase


class ClassifyReadonlyOperationTests(SimpleTestCase):
    def test_list_detail_screenshot_are_distinct(self):
        from orchestrator_integration.execute_flow_guard import (
            classify_readonly_operation,
        )

        self.assertEqual(
            classify_readonly_operation(
                "--action get_testcases --module_id 35"
            ),
            "list_cases",
        )
        self.assertEqual(
            classify_readonly_operation(
                "--action get_testcase_detail --case_id 584"
            ),
            "detail_case",
        )
        self.assertEqual(
            classify_readonly_operation("page.screenshot({path: '/tmp/a.png'})"),
            "screenshot",
        )
        self.assertEqual(
            classify_readonly_operation("--action get_ui_pages --module_id 35"),
            "ui_coverage",
        )


class SummarizeExcludesEmptyWhenCasesPresent(SimpleTestCase):
    def test_cases_and_empty_query_are_exclusive(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
        )

        facts = absorb_discovery_into_facts(
            {},
            json.dumps(
                {
                    "cases": [
                        {"case_id": 584, "module_id": 35},
                        {"case_id": 585, "module_id": 35},
                    ]
                }
            ),
            command="--action get_testcases --module_id 35",
            stage_id="query_cases",
        )
        # UI 空查询不得抹掉列表用例口径
        facts = absorb_discovery_into_facts(
            facts,
            "本次查询未发现记录",
            command="--action get_ui_pages --module_id 35",
            stage_id="verify_ui_coverage",
        )
        summary = summarize_discovery_evidence(facts)
        self.assertIn("用例", summary["text"])
        self.assertNotIn("本次查询未发现记录", summary["text"].split("UI：")[0])
        self.assertGreaterEqual(summary.get("case_count") or 0, 2)
        self.assertEqual(summary.get("detail_read_count"), 0)
        self.assertIn("详情尚未抽样核验", summary["text"])


class ScreenshotUnconfirmedNotCounted(SimpleTestCase):
    def test_refs_without_exists_are_not_confirmed(self):
        from orchestrator_integration.execute_flow_guard import (
            summarize_discovery_evidence,
        )

        facts = {
            "discovery_evidence": {
                "screenshot_paths": [
                    {"path": "/tmp/nope1.png", "exists": False},
                    {"path": "/tmp/nope2.png", "exists": False},
                ],
                "has_discovery": True,
            },
            "structured_results": {
                "screenshot_confirmed": 0,
                "screenshot_unconfirmed_refs": 2,
            },
        }
        summary = summarize_discovery_evidence(facts)
        self.assertEqual(summary.get("screenshot_confirmed"), 0)
        self.assertIn("不计本轮证据", summary["text"])
        self.assertNotIn("截图落盘确认", summary["text"])


class ReadonlyThreeCheckpointPlanTests(SimpleTestCase):
    def test_readonly_builds_three_verifiable_nodes(self):
        from orchestrator_integration.intent_router import IntentDecision
        from orchestrator_integration.stage_plan import infer_auth_scope
        from orchestrator_integration.task_orchestrator.plan import build_task_plan

        text = (
            "只读验收：禁止运行用例、禁止打开浏览器登录。"
            "1) 查知识库操作规则；2) 列表+详情核对模块35用例；"
            "3) 核验 UI 覆盖证据。"
        )
        scope = infer_auth_scope(text)
        plan = build_task_plan(
            text,
            IntentDecision(intents=set(), primary="qa", reason="test"),
            auth_scope=scope,
        )
        ids = [n.node_id for n in plan.nodes]
        self.assertEqual(ids[:3], ["kb_rules", "query_cases", "verify_ui_coverage"])
        self.assertEqual(plan.estimated_nodes, 3)
        self.assertNotIn("run_or_browser", ids)


class QueryCasesRequiresDetailReads(SimpleTestCase):
    def test_list_alone_does_not_pass_readonly_query_cases(self):
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        facts = {
            "authorization_scope": {"readonly_verify": True},
            "discovery_evidence": {
                "case_ids": [584, 585],
                "detail_reads": [],
                "has_discovery": True,
            },
            "case_ref": {"case_id": 584, "source_type": "ui_testcase"},
        }
        v = orch_node_acceptance(
            "query_cases",
            ['{"status":"success","case_id":584}'],
            facts=facts,
        )
        self.assertFalse(v.get("ok"), msg=v)
        self.assertEqual(v.get("reason"), "readonly_detail_required")

    def test_list_plus_detail_passes(self):
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        facts = {
            "authorization_scope": {"readonly_verify": True},
            "discovery_evidence": {
                "case_ids": [584],
                "detail_reads": [584],
                "has_discovery": True,
            },
            "case_ref": {"case_id": 584, "source_type": "ui_testcase"},
        }
        v = orch_node_acceptance(
            "query_cases",
            ['{"status":"success","case_id":584,"module_id":35}'],
            facts=facts,
        )
        self.assertTrue(v.get("ok"), msg=v)
        self.assertEqual(v.get("reason"), "readonly_list_and_detail")


class VerifyUiCoverageNeedsClaim(SimpleTestCase):
    def test_case_ids_alone_do_not_pass_ui_coverage(self):
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        facts = {
            "discovery_evidence": {
                "case_ids": [584],
                "has_discovery": True,
            }
        }
        v = orch_node_acceptance(
            "verify_ui_coverage",
            ['{"status":"success"}'],
            facts=facts,
        )
        self.assertFalse(v.get("ok"), msg=v)
        self.assertEqual(v.get("reason"), "ui_coverage_incomplete")

    def test_ui_empty_query_passes(self):
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        facts = {
            "discovery_evidence": {
                "empty_queries": {
                    "ui_coverage": {
                        "kind": "query_no_records",
                        "label": "本次查询未发现记录",
                    }
                },
                "coverage_claim": "query_no_records",
            }
        }
        v = orch_node_acceptance(
            "verify_ui_coverage",
            ['{"status":"success"}'],
            facts=facts,
        )
        self.assertTrue(v.get("ok"), msg=v)


class ResumeHintOpLevelTests(SimpleTestCase):
    def test_hint_distinguishes_list_and_detail(self):
        from orchestrator_integration.resume_execution import format_resume_plan_hint

        hint = format_resume_plan_hint(
            {
                "completed_steps": [{"operation_id": "s1"}],
                "remaining_stages": ["query_cases", "verify_ui_coverage"],
            }
        )
        self.assertIn("列表查询", hint)
        self.assertIn("详情查询", hint)
        self.assertIn("禁止结束执行器", hint)


class ClosureToolsAllowedWhenBlocked(SimpleTestCase):
    def test_report_task_blocked_not_rejected_when_blocked(self):
        """blocked 状态下仍允许闭环工具名进入白名单分支。"""
        # 纯逻辑：白名单集合与状态组合
        closure = {"report_task_blocked", "assert_task_postcondition"}
        status = "blocked"
        name = "report_task_blocked"
        allow = name in closure and status in {"blocked", "cancelling"}
        self.assertTrue(allow)


class PublicProgressUsesStructuredResults(SimpleTestCase):
    def test_progress_view_exposes_structured_results(self):
        from orchestrator_integration.task_state_closure import public_progress_view

        task = MagicMock()
        task.pk = 99
        task.public_task_id = "t-99"
        task.status = "running"
        task.acceptance = {}
        task.current_stage = "query_cases"
        task.stage_plan = [
            {"stage_id": "kb_rules"},
            {"stage_id": "query_cases"},
            {"stage_id": "verify_ui_coverage"},
        ]
        task.budget = {
            "completed_business_steps": 1,
            "expected_business_steps": 3,
            "used_tool_actions": 5,
            "max_tool_actions": 100,
        }
        task.facts = {
            "discovery_evidence": {
                "case_ids": [584, 585],
                "detail_reads": [],
                "screenshot_paths": [{"path": "/x.png", "exists": False}],
                "has_discovery": True,
            },
            "structured_results": {
                "case_count": 2,
                "case_ids": [584, 585],
                "detail_read_count": 0,
                "screenshot_confirmed": 0,
                "screenshot_unconfirmed_refs": 1,
            },
            "checkpoint_evidence": {
                "kb_rules": {"status": "passed"},
                "query_cases": {"status": "pending"},
            },
        }
        view = public_progress_view(task)
        self.assertEqual(view.get("structured_results", {}).get("case_count"), 2)
        ev = view.get("evidence_summary") or {}
        self.assertIn("用例 2 条", ev.get("text") or "")
        self.assertNotIn("未发现记录", ev.get("text") or "")
        self.assertIn("不计本轮证据", ev.get("text") or "")
        ck = ev.get("checkpoint_evidence") or {}
        passed = sum(
            1 for v in ck.values() if isinstance(v, dict) and v.get("status") == "passed"
        )
        self.assertEqual(passed, 1)
        self.assertIn("未完成", ev.get("text") or "")
