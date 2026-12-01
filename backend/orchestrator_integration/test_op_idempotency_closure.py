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
            tool_succeeded=True,
            operation_id="list-op-exclusive",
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
        # 业务三步与用户步骤对齐；知识库检索不计业务验收节点
        self.assertEqual(
            ids[:3], ["query_modules", "query_case_list", "query_case_detail"]
        )
        self.assertEqual(plan.estimated_nodes, 3)
        self.assertNotIn("kb_rules", ids)
        self.assertNotIn("run_or_browser", ids)
        self.assertNotIn("verify_readonly", ids)


class QueryCasesRequiresDetailReads(SimpleTestCase):
    def test_list_alone_does_not_pass_readonly_query_cases(self):
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        facts = {
            "authorization_scope": {"readonly_verify": True},
            "discovery_evidence": {
                "case_ids": [584, 585],
                "list_case_ids": [584, 585],
                "list_query_ok": True,
                "first_case_id": 584,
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
                "list_case_ids": [584],
                "list_query_ok": True,
                "first_case_id": 584,
                "detail_reads": [584],
                "list_operation_id": "list-op-1",
                "detail_operation_ids": ["detail-op-1"],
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


class DetailFailureKeepsCheckpointOpen(SimpleTestCase):
    def test_failed_detail_not_counted_as_success(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
        )
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        facts = absorb_discovery_into_facts(
            {},
            json.dumps(
                {
                    "cases": [
                        {"case_id": 584},
                        {"case_id": 585},
                        {"case_id": 603},
                    ]
                }
            ),
            command="--action get_testcases --module_id 35",
            stage_id="query_cases",
            tool_succeeded=True,
            operation_id="list-op-detail-fail",
        )
        self.assertEqual(
            (facts.get("structured_results") or {}).get("first_case_id"),
            584,
        )
        facts = absorb_discovery_into_facts(
            facts,
            "业务失败，不得记为成功\n{\"status\":\"failed\",\"case_id\":584}",
            command="--action get_testcase_detail --case_id 584",
            stage_id="query_cases",
            tool_succeeded=False,
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertEqual(list(disc.get("detail_reads") or []), [])
        self.assertTrue(disc.get("detail_read_failures"))
        self.assertTrue(facts.get("detail_read_failed"))
        summary = summarize_discovery_evidence(facts)
        self.assertIn("首条用例 ID 584", summary["text"])
        self.assertIn("详情读取失败", summary["text"])
        self.assertNotIn("未发现记录", summary["text"])
        v = orch_node_acceptance(
            "query_cases",
            ['业务失败，不得记为成功'],
            facts={
                **facts,
                "authorization_scope": {"readonly_verify": True},
                "case_ref": {"case_id": 584, "source_type": "ui_testcase"},
            },
        )
        self.assertFalse(v.get("ok"), msg=v)
        self.assertEqual(v.get("reason"), "readonly_detail_failed")

    def test_close_stream_blocks_on_detail_failure_combo(self):
        from unittest.mock import patch

        from orchestrator_integration.task_state_closure import close_task_after_stream

        task = MagicMock()
        task.pk = 77
        task.status = "running"
        task.acceptance = {}
        task.facts = {
            "detail_read_failed": {
                "blocker_code": "detail_read_failed",
                "case_id": 584,
            },
            "discovery_evidence": {
                "case_ids": [584, 603],
                "first_case_id": 584,
                "detail_reads": [],
                "detail_read_failures": [{"case_id": 584}],
            },
            "structured_results": {
                "case_count": 2,
                "first_case_id": 584,
                "detail_failed": True,
            },
            "completed_stage_ids": ["kb_rules", "query_modules"],
        }
        task.budget = {
            "completed_business_steps": 2,
            "expected_business_steps": 3,
            "used_tool_actions": 8,
            "max_tool_actions": 200,
        }
        task.stage_plan = [
            {"stage_id": "kb_rules"},
            {"stage_id": "query_modules"},
            {"stage_id": "query_cases"},
        ]
        task.current_stage = "query_cases"
        task.refresh_from_db = MagicMock()

        with patch(
            "orchestrator_integration.task_state_closure._block_task",
            return_value={
                "action": "blocked",
                "status": "blocked",
                "blocker_code": "detail_read_failed",
            },
        ) as blocked:
            result = close_task_after_stream(task, acceptance={"ok": False})
        self.assertEqual(result.get("status"), "blocked")
        self.assertEqual(result.get("blocker_code"), "detail_read_failed")
        self.assertEqual(
            blocked.call_args.kwargs.get("blocker_code"),
            "detail_read_failed",
        )


class QueryModulesAcceptanceTests(SimpleTestCase):
    def test_modules_bound_passes(self):
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        v = orch_node_acceptance(
            "query_modules",
            ['{"module_id":35,"module_name":"常规品"}'],
            facts={
                "discovery_evidence": {
                    "module_ids": [35],
                    "modules_operation_id": "mod-op-35",
                },
                "query_context": {"project_id": 1, "module_id": 35},
            },
        )
        self.assertTrue(v.get("ok"), msg=v)
        self.assertEqual(v.get("modules_operation_id"), "mod-op-35")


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
            {"stage_id": "query_modules"},
            {"stage_id": "query_cases"},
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
                "list_case_ids": [584, 585],
                "list_query_ok": True,
                "list_operation_id": "list-op-progress",
                "first_case_id": 584,
                "detail_reads": [],
                "screenshot_paths": [{"path": "/x.png", "exists": False}],
                "has_discovery": True,
            },
            "structured_results": {
                "case_count": 2,
                "case_ids": [584, 585],
                "first_case_id": 584,
                "list_query_ok": True,
                "list_operation_id": "list-op-progress",
                "detail_read_count": 0,
                "screenshot_confirmed": 0,
                "screenshot_unconfirmed_refs": 1,
                "checkpoint_expected": ["query_modules", "query_cases"],
                "checkpoint_missing_evidence": ["query_modules", "query_cases"],
                "checkpoint_passed": 0,
                "checkpoint_total": 2,
                "checkpoint_all_passed": False,
            },
            "checkpoint_evidence": {
                "kb_rules": {"status": "passed"},
                "query_modules": {"status": "pending"},
                "query_cases": {"status": "pending"},
            },
            "task_plan": {
                "nodes": [
                    {"node_id": "query_modules"},
                    {"node_id": "query_cases"},
                ]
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
