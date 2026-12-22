"""执行门禁误判：execute_testcase ≠ 详情读；预览证据后禁 login_ready degraded。"""
from __future__ import annotations

import json
from django.test import SimpleTestCase


class CaseDetailCommandClassifyTests(SimpleTestCase):
    def test_execute_testcase_is_not_detail_read(self):
        from orchestrator_integration.execute_flow_guard import (
            is_case_detail_read_command,
        )

        self.assertFalse(
            is_case_detail_read_command(
                "python ui_automation_tools.py --action execute_testcase "
                "--testcase_id 615 --wait_result"
            )
        )
        self.assertTrue(
            is_case_detail_read_command(
                "python ui_automation_tools.py --action get_testcase "
                "--testcase_id 615"
            )
        )
        self.assertTrue(
            is_case_detail_read_command(
                "python loca_stude_tools.py --action get_testcase_detail "
                "--case_id 584"
            )
        )
        self.assertFalse(
            is_case_detail_read_command(
                "python ui_automation_tools.py --action get_testcases "
                "--module_id 35"
            )
        )
        self.assertFalse(
            is_case_detail_read_command(
                "python ui_automation_tools.py --action get_execution_records "
                "--testcase_id 686 --limit 3"
            )
        )
        self.assertFalse(
            is_case_detail_read_command(
                "python ui_automation_tools.py --action get_testcase_execute_data "
                "--testcase_id 686"
            )
        )

    def test_execute_testcase_fail_does_not_set_detail_read_failed(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        facts = absorb_discovery_into_facts(
            {},
            json.dumps(
                {
                    "cases": [
                        {"id": 615, "name": "常规品多语言"},
                        {"id": 603, "name": "预览"},
                    ]
                }
            ),
            command="--action get_testcases --module_id 35 --project_id 1",
            stage_id="query_cases",
            tool_succeeded=True,
            operation_id="list-ok",
        )
        facts = absorb_discovery_into_facts(
            facts,
            (
                "命令失败 exit_code=1\n"
                '{"status":"error","message":"执行功能需要 websocket-client"}'
            ),
            command=(
                "python ui_automation_tools.py --action execute_testcase "
                "--testcase_id 615 --wait_result --exec_timeout 180"
            ),
            stage_id="query_cases",
            tool_succeeded=False,
            operation_id="exec-ws-miss",
        )
        self.assertFalse(facts.get("detail_read_failed"))
        disc = facts.get("discovery_evidence") or {}
        self.assertFalse(disc.get("detail_read_failures"))

    def test_execution_records_fail_does_not_set_detail_read_failed(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        facts = absorb_discovery_into_facts(
            {},
            json.dumps({"cases": [{"id": 686, "name": "订单用例"}]}),
            command="--action get_testcases --module_id 35 --project_id 2",
            stage_id="query_cases",
            tool_succeeded=True,
            operation_id="list-ok",
        )
        facts = absorb_discovery_into_facts(
            facts,
            (
                "命令失败 exit_code=1: 请求参数有误或处理失败 "
                'fields={"test_case": ["选择一个有效的选项： 该选择不在可用的选项中。"]}\n'
                '{"status":"error","http_status":400,'
                '"params":{"test_case":686},'
                '"errors":{"test_case":["选择一个有效的选项： 该选择不在可用的选项中。"]}}'
            ),
            command=(
                "python ui_automation_tools.py --action get_execution_records "
                "--testcase_id 686 --limit 3"
            ),
            stage_id="query_cases",
            tool_succeeded=False,
            operation_id="records-400",
        )
        self.assertFalse(facts.get("detail_read_failed"))
        disc = facts.get("discovery_evidence") or {}
        self.assertFalse(disc.get("detail_read_failures"))
        self.assertFalse(disc.get("detail_reads"))

    def test_get_testcase_fail_still_sets_detail_read_failed(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        facts = absorb_discovery_into_facts(
            {},
            json.dumps({"cases": [{"id": 686, "name": "订单用例"}]}),
            command="--action get_testcases --module_id 35 --project_id 2",
            stage_id="query_cases",
            tool_succeeded=True,
            operation_id="list-ok",
        )
        facts = absorb_discovery_into_facts(
            facts,
            '命令失败 exit_code=1: {"status":"error","http_status":404}',
            command=(
                "python ui_automation_tools.py --action get_testcase "
                "--testcase_id 686"
            ),
            stage_id="query_cases",
            tool_succeeded=False,
            operation_id="detail-404",
        )
        self.assertTrue(facts.get("detail_read_failed"))
        self.assertEqual(
            (facts.get("detail_read_failed") or {}).get("case_id"),
            686,
        )

    def test_sticky_detail_flag_cleared_on_execute(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        facts = {
            "detail_read_failed": {
                "blocker_code": "detail_read_failed",
                "case_id": 615,
            },
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [615],
                "detail_read_failures": [
                    {
                        "case_id": 615,
                        "command": "execute_testcase --testcase_id 615",
                    }
                ],
            },
        }
        facts = absorb_discovery_into_facts(
            facts,
            '{"status":"error","message":"执行功能需要 websocket-client"}',
            command=(
                "python ui_automation_tools.py --action execute_testcase "
                "--testcase_id 615 --wait_result"
            ),
            stage_id="query_cases",
            tool_succeeded=False,
            operation_id="exec-ws",
        )
        self.assertFalse(facts.get("detail_read_failed"))
        self.assertEqual(
            (facts.get("discovery_evidence") or {}).get("detail_read_failures"),
            [],
        )

    def test_platform_executor_nudge(self):
        from orchestrator_integration.execute_flow_guard import (
            append_platform_executor_nudge,
            looks_like_platform_executor_unavailable,
        )

        self.assertTrue(
            looks_like_platform_executor_unavailable(
                "执行功能需要 websocket-client 模块"
            )
        )
        out = append_platform_executor_nudge("fail")
        self.assertIn("改 playwright", out)

    def test_reject_retry_when_executor_unavailable(self):
        from orchestrator_integration.execute_flow_guard import (
            reject_platform_execute_if_unavailable,
        )

        facts = {
            "platform_executor_unavailable": {
                "reason": "websocket_or_actuator_missing",
                "prefer": "playwright-skill",
            }
        }
        rej = reject_platform_execute_if_unavailable(
            facts,
            command=(
                "python ui_automation_tools.py --action execute_testcase "
                "--testcase_id 615 --wait_result"
            ),
        )
        self.assertIsNotNone(rej)
        self.assertIn("platform_executor_unavailable", rej)
        self.assertIn("playwright", rej.lower())
        # 非平台执行命令不拒
        self.assertIsNone(
            reject_platform_execute_if_unavailable(
                facts,
                command="await page.goto('https://x')",
            )
        )
        # 无粘滞标记不拒（允许首次探测）
        self.assertIsNone(
            reject_platform_execute_if_unavailable(
                {},
                command=(
                    "python ui_automation_tools.py --action execute_testcase "
                    "--testcase_id 615"
                ),
            )
        )


class BrowserAssertionMarksLoginReadyTests(SimpleTestCase):
    def test_assertions_json_marks_login_ready(self):
        from types import SimpleNamespace
        from orchestrator_integration.execution_loop_control import note_tool_outcome

        task = SimpleNamespace(
            pk=1,
            facts={
                "playbook_id": "testcase_execute",
                "session_login_required": True,
                "execute_ledger": {
                    "enabled": True,
                    "current_step": "login_ready",
                    "login_ready": False,
                    "pending_case_ids": [603, 596],
                },
            },
            budget={},
            status="running",
            stage="run_or_browser",
        )
        saved = {}

        def _fake_save(t, facts):
            saved["facts"] = dict(facts)
            t.facts = dict(facts)

        import orchestrator_integration.execution_loop_control as elc

        orig = elc._save_facts
        elc._save_facts = _fake_save
        try:
            note_tool_outcome(
                task,
                skill_name="playwright-skill",
                command="node run.js",
                status="succeeded",
                summary=(
                    'URL: ...#/goods-preview?id=264370 | TITLE: 商品预览\n'
                    '{"assertions":[{"name":"preview_product_id",'
                    '"expected":"264370","actual":"264370","passed":true}]}'
                ),
                error_code="",
                advanced_stage=False,
            )
        finally:
            elc._save_facts = orig

        facts = saved.get("facts") or task.facts
        self.assertTrue((facts.get("execute_ledger") or {}).get("login_ready"))
        self.assertNotIn("session_login_required", facts)
        self.assertTrue(facts.get("browser_assertion_progress_at"))
