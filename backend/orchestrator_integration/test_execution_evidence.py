"""结构化执行证据：三处验收读同一份字段，知识库文本不能冒充页面实测。"""

from __future__ import annotations

import json
import os
import tempfile

from django.test import SimpleTestCase


def _browser_result(*, assertions, shot, stdout="", command=""):
    return json.dumps(
        {
            "status": "succeeded",
            "data": {
                "execution_audit": {
                    "tool_call_success": True,
                    "business_check_passed": False,
                    "screenshots": [
                        {"path": shot, "exists": True, "bytes": 12},
                    ],
                    "stdout_excerpt": stdout,
                },
                "raw_text": stdout,
            },
        },
        ensure_ascii=False,
    )


class ExecutionEvidenceContractTests(SimpleTestCase):
    def test_assertions_and_screenshot_pass_every_gate(self):
        from orchestrator_integration.execute_flow_guard import has_execute_run_evidence
        from orchestrator_integration.execution_evidence import (
            acceptance_from_records,
            apply_record_to_facts,
            collect_execution_records,
        )
        from orchestrator_integration.execution_policy import evaluate_post_condition
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        with tempfile.NamedTemporaryFile(suffix=".png") as handle:
            text = _browser_result(
                assertions=[],
                shot=handle.name,
                stdout=json.dumps(
                    {
                        "assertions": [
                            {
                                "name": "group_count",
                                "expected": 5,
                                "actual": 5,
                                "passed": True,
                            }
                        ]
                    }
                ),
                command="python loca_stude_tools.py --case_id 584",
            )
            records = collect_execution_records(
                [text], command="--case_id 584"
            )
            self.assertEqual(records[-1]["status"], "passed")
            self.assertEqual(records[-1]["case_id"], 584)
            self.assertIsNone(records[-1]["ui_testcase_id"])
            self.assertTrue(records[-1]["evidence"][0]["exists"])
            self.assertTrue(has_execute_run_evidence([text]))
            node = orch_node_acceptance("run_or_browser", [text])
            self.assertTrue(node["ok"], msg=node)
            self.assertEqual(node["reason"], "structured_execution")
            deliver = acceptance_from_records("deliver", records)
            self.assertTrue(deliver["ok"])
            verdict = evaluate_post_condition(
                post_condition="exec",
                tool_results=[
                    'get_testcases [{"case_id": 584}]',
                    text,
                ],
                playbook_id="testcase_execute",
            )
            self.assertFalse(
                any("未执行用例" in item for item in verdict["reasons"]),
                msg=verdict,
            )
            facts = apply_record_to_facts({}, records[-1], stage_id="run_or_browser")
            saved = facts["checkpoint_evidence"]["run_or_browser"]
            self.assertEqual(saved["status"], "passed")
            self.assertEqual(saved["assertions"][0]["name"], "group_count")
            self.assertIn("run_or_browser", facts["structured_results"]["checkpoint_passed_ids"])

    def test_vague_assert_ok_does_not_pass_checkpoint(self):
        from orchestrator_integration.execution_evidence import collect_execution_records
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        with tempfile.NamedTemporaryFile(suffix=".png") as handle:
            text = _browser_result(
                assertions=[],
                shot=handle.name,
                stdout="STEP1_ASSERT_OK",
            )
            node = orch_node_acceptance("run_or_browser", [text])
            self.assertFalse(node["ok"], msg=node)
            self.assertEqual(node["reason"], "missing_business_assertions")
            self.assertEqual(collect_execution_records([text])[-1]["status"], "observed")

    def test_knowledge_text_is_not_page_execution(self):
        from orchestrator_integration.execute_flow_guard import has_execute_run_evidence
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        text = json.dumps(
            {
                "status": "succeeded",
                "data": {
                    "reference_content": True,
                    "raw_text": "相似度 96% 来源: 流程\nawait page.goto('https://example.test')",
                },
            }
        )
        self.assertFalse(has_execute_run_evidence([text]))
        node = orch_node_acceptance("deliver", [text])
        self.assertFalse(node["ok"], msg=node)
        self.assertEqual(node["reason"], "knowledge_not_page_evidence")

    def test_wait_for_timeout_is_not_missing_execution_record(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        verdict = evaluate_post_condition(
            post_condition="exec",
            tool_results=[
                "node run.js await page.click('text=保存'); await page.waitForTimeout(4000)",
            ],
            playbook_id="testcase_execute",
        )
        self.assertFalse(
            any("用例执行超时且无执行记录" in item for item in verdict["reasons"]),
            msg=verdict,
        )

    def test_real_timeout_without_record_still_fails(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        verdict = evaluate_post_condition(
            post_condition="exec",
            tool_results=["get_testcases case_id=1\n命令执行超时（120秒）"],
            playbook_id="testcase_execute",
        )
        self.assertTrue(
            any("用例执行超时且无执行记录" in item for item in verdict["reasons"]),
            msg=verdict,
        )

    def test_functional_and_ui_ids_are_corrected_separately(self):
        from orchestrator_integration.execution_evidence import correct_skill_arguments

        functional = correct_skill_arguments(
            "python loca_stude_tools.py --action get_testcase_detail --testcase_id 584",
            "error: unrecognized arguments: --testcase_id",
        )
        self.assertIn("--case_id 584", functional)
        self.assertNotIn("--testcase_id", functional)
        ui = correct_skill_arguments(
            "python ui_automation_tools.py --action execute_testcase --case_id 40",
            "unrecognized arguments: --case_id",
        )
        self.assertIn("--testcase_id 40", ui)
        self.assertNotIn("--case_id", ui)

    def test_failed_assertion_keeps_expected_actual_and_screenshot(self):
        from orchestrator_integration.execution_evidence import (
            apply_record_to_facts,
            collect_execution_records,
        )

        with tempfile.NamedTemporaryFile(suffix=".png") as handle:
            stdout = json.dumps(
                {
                    "assertions": [
                        {
                            "name": "group_visible",
                            "expected": "REGGrp_A",
                            "actual": "",
                            "passed": False,
                        }
                    ]
                }
            )
            text = _browser_result(assertions=[], shot=handle.name, stdout=stdout)
            record = collect_execution_records([text])[-1]
            self.assertEqual(record["status"], "failed")
            facts = apply_record_to_facts({}, record, stage_id="run_or_browser", step_id="s1")
            blocker = facts["unique_blocker"]
            self.assertEqual(blocker["blocker_code"], "assertion_failed")
            self.assertIn("group_visible", blocker["reasons"][0])
            self.assertEqual(blocker["assertions"][0]["expected"], "REGGrp_A")
            self.assertTrue(blocker["evidence"][0]["exists"])

    def test_later_passed_record_clears_sticky_assertion_failed(self):
        """后续用例 status=passed 时清掉早先 assertion_failed unique_blocker。"""
        from orchestrator_integration.execution_evidence import apply_record_to_facts

        sticky = {
            "halt_agent_loop": True,
            "halt_agent_loop_reason": "assertion_failed",
            "unique_blocker": {
                "blocker_code": "assertion_failed",
                "wait_kind": "assertion_failed",
                "assertions": [
                    {
                        "name": "preview_attr_groups_rendered",
                        "passed": False,
                        "expected": ">0",
                        "actual": 0,
                    }
                ],
            },
        }
        passed = {
            "status": "passed",
            "source": "browser",
            "assertions": [
                {
                    "name": "preview_row_product_id",
                    "expected": "264252",
                    "actual": "264252",
                    "passed": True,
                }
            ],
            "evidence": [{"path": "case_607_assert.png", "exists": True}],
        }
        facts = apply_record_to_facts(
            sticky, passed, stage_id="run_or_browser", step_id="s2"
        )
        self.assertNotIn("unique_blocker", facts)
        self.assertFalse(facts.get("halt_agent_loop"))
        self.assertNotIn("halt_agent_loop_reason", facts)

    def test_captcha_screenshot_becomes_resumable_wait(self):
        from orchestrator_integration.execution_evidence import (
            apply_record_to_facts,
            collect_execution_records,
        )
        from orchestrator_integration.resume_execution import format_resume_plan_hint
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        with tempfile.NamedTemporaryFile(suffix=".png") as handle:
            text = _browser_result(
                assertions=[],
                shot=handle.name,
                stdout=(
                    "URL: https://callie-us.example/index/login\n"
                    "验证码图已截图 captcha_now_region.png\n"
                    '{"captcha_required": true, "captcha_fields": [{"name": "captcha"}]}'
                ),
                command="await page.screenshot({path: 'captcha_now_region.png'})",
            )
            record = collect_execution_records(
                [text],
                command="await page.screenshot({path: 'captcha_now_region.png'})",
            )[-1]
            self.assertEqual(record["captcha_mode"], "pause")
            self.assertEqual(record["status"], "waiting_captcha")
            facts = apply_record_to_facts({}, record, stage_id="run_or_browser", step_id="probe")
            self.assertTrue(facts.get("halt_agent_loop"))
            self.assertEqual(facts.get("halt_agent_loop_reason"), "waiting_user_captcha")
            self.assertTrue(facts.get("captcha_wait"))

    def test_login_submit_captcha_pauses_with_screenshot(self):
        from orchestrator_integration.execution_evidence import (
            apply_record_to_facts,
            captcha_pause_event,
            collect_execution_records,
        )
        from orchestrator_integration.resume_execution import format_resume_plan_hint
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        with tempfile.NamedTemporaryFile(suffix=".png") as handle:
            handle.write(b"\x89PNG\r\n\x1a\n" + b"x" * 32)
            handle.flush()
            text = _browser_result(
                assertions=[],
                shot=handle.name,
                stdout=(
                    "请输入验证码\n"
                    "await helpers.loginWithPassword(page, {loginUrl, username, password}); "
                    "await page.click('text=登录')"
                ),
            )
            node = orch_node_acceptance("run_or_browser", [text])
            self.assertFalse(node["ok"])
            self.assertEqual(node["reason"], "waiting_user_captcha")
            record = collect_execution_records([text])[-1]
            facts = apply_record_to_facts({}, record, stage_id="run_or_browser", step_id="login")
            self.assertTrue(facts["captcha_wait"]["screenshot_exists"])
            self.assertTrue(facts["halt_agent_loop"])
            hint = format_resume_plan_hint({"captcha_wait": facts["captcha_wait"]})
            self.assertIn("禁止 page.goto", hint)
            self.assertNotIn("about:blank", hint)
            task = type("T", (), {
                "facts": facts,
                "public_task_id": "4141d884e9b6",
                "session": type("S", (), {"session_id": "regml_1112"})(),
            })()
            event = captcha_pause_event(task)
            self.assertEqual(event["task_id"], "4141d884e9b6")
            self.assertEqual(event["session_id"], "regml_1112")
            self.assertTrue(event["image_data_url"].startswith("data:image/"))
            self.assertTrue(event["attachments"])

    def test_login_without_visible_captcha_does_not_pause(self):
        """只有用户名密码登录框时，不得因旁白/文件名含「验证码」去要用户填码。"""
        from orchestrator_integration.execution_evidence import (
            apply_record_to_facts,
            captcha_disposition,
            collect_execution_records,
        )
        from orchestrator_integration.task_orchestrator.node_runtime import (
            orch_node_acceptance,
        )

        # 纯文本门禁：登录助手 + captcha.png 文件名，无挑战文案
        self.assertEqual(
            captcha_disposition(
                "await helpers.loginWithPassword(page, {username, password}); page.click('登录')",
                "验证码已截图 captcha.png still_on_login",
                [],
                [],
            ),
            "",
        )
        # 结构化否定：页面明确无验证码控件
        self.assertEqual(
            captcha_disposition(
                "await helpers.loginAdminViaUC(page, url, user, pass)",
                '{"authenticated":false,"still_on_login":true,"captcha_required":false,"captcha_fields":[]}',
                [],
                [],
            ),
            "",
        )
        with tempfile.NamedTemporaryFile(suffix=".png") as handle:
            text = json.dumps(
                {
                    "status": "succeeded",
                    "data": {
                        "execution_audit": {
                            "tool_call_success": True,
                            "business_check_passed": False,
                            "screenshots": [
                                {"path": handle.name, "exists": True, "bytes": 12},
                            ],
                            "stdout_excerpt": (
                                "await helpers.loginWithPassword(page, {loginUrl, username, password}); "
                                "await page.click('text=登录')\n"
                                '{"url":"https://x/login","captcha_required":false,'
                                '"captcha_fields":[],"still_on_login":true}'
                            ),
                        },
                        "browser_observation": {
                            "page_url": "https://x/login",
                            "captcha_required": False,
                            "captcha_fields": [],
                            "screenshots": [handle.name],
                        },
                        "raw_text": "验证码旁白也不得触发暂停 captcha.png",
                    },
                },
                ensure_ascii=False,
            )
            record = collect_execution_records([text])[-1]
            self.assertNotEqual(record.get("status"), "waiting_captcha")
            self.assertNotEqual(record.get("captcha_mode"), "pause")
            facts = apply_record_to_facts(
                {}, record, stage_id="run_or_browser", step_id="login"
            )
            self.assertFalse(facts.get("halt_agent_loop"))
            self.assertFalse(facts.get("captcha_wait"))
            node = orch_node_acceptance("run_or_browser", [text])
            self.assertNotEqual(node.get("reason"), "waiting_user_captcha")

    def test_duplicate_write_notice_names_existing_object(self):
        from orchestrator_integration.execution_evidence import duplicate_write_notice

        facts = {
            "write_ledger": [
                {
                    "method": "PUT",
                    "url": "https://example.test/api/attr",
                    "status": 200,
                    "object_hint": "REGGrp_A",
                    "success": True,
                }
            ]
        }
        notice = duplicate_write_notice(
            facts,
            {
                "side_effects": [
                    {
                        "method": "POST",
                        "url": "https://example.test/api/attr",
                        "object_hint": "REGGrp_A",
                        "success": True,
                    }
                ]
            },
        )
        self.assertIn("REGGrp_A", facts["write_ledger"][0]["object_hint"])
        self.assertIn("不要直接再新增", notice)

    def test_put_write_is_a_side_effect(self):
        from orchestrator_integration.execution_evidence import collect_execution_records

        text = json.dumps(
            {
                "data": {
                    "browser_observation": {
                        "page_url": "https://example.test/goods",
                        "screenshots": [],
                        "responses": [
                            {
                                "method": "PUT",
                                "url": "https://example.test/api/attr",
                                "http_status": 200,
                                "success": True,
                                "request_values": ["REGGrp_A"],
                            }
                        ],
                    }
                }
            }
        )
        record = collect_execution_records([text])[-1]
        self.assertEqual(record["side_effects"][0]["method"], "PUT")
        self.assertEqual(record["side_effects"][0]["status"], 200)
        self.assertEqual(record["side_effects"][0]["object_hint"], "REGGrp_A")
        self.assertEqual(record["status"], "observed")
