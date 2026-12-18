"""验证码暂停、预览进度、登录离开登录页、预览强制步适用条件。"""
from __future__ import annotations

import json
import tempfile

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase


def _browser_result(*, shot, stdout="", observation=None):
    data = {
        "execution_audit": {
            "tool_call_success": True,
            "business_check_passed": False,
            "screenshots": [
                {"path": shot, "exists": True, "bytes": 12},
            ],
            "stdout_excerpt": stdout,
        },
        "raw_text": stdout,
    }
    if observation:
        data["browser_observation"] = observation
    return json.dumps({"status": "succeeded", "data": data}, ensure_ascii=False)


class CaptchaPauseDispositionTests(SimpleTestCase):
    def test_login_page_captcha_image_pauses_for_user(self):
        from orchestrator_integration.execution_evidence import (
            apply_record_to_facts,
            captcha_disposition,
            collect_execution_records,
        )

        self.assertEqual(
            captcha_disposition(
                "await page.screenshot({path: 'captcha_now_region.png'})",
                "https://callie-us.example/index/login\n"
                "captcha_now_region.png screenshot_exists\n"
                '{"captcha_required": true, "captcha_images": 1}',
                [{"path": "captcha_now_region.png", "exists": True}],
                [],
            ),
            "pause",
        )
        with tempfile.NamedTemporaryFile(suffix=".png") as handle:
            handle.write(b"\x89PNG\r\n\x1a\n" + b"x" * 32)
            handle.flush()
            text = _browser_result(
                shot=handle.name,
                stdout="URL: https://callie-us.example/index/login\n验证码栏存在",
                observation={
                    "page_url": "https://callie-us.example/index/login",
                    "captcha_required": True,
                    "captcha_fields": [{"name": "captcha"}],
                    "captcha_images": 1,
                    "screenshots": [handle.name],
                },
            )
            record = collect_execution_records(
                [text],
                command="await page.screenshot({path: 'captcha_now_region.png'})",
            )[-1]
            self.assertEqual(record["status"], "waiting_captcha")
            facts = apply_record_to_facts(
                {}, record, stage_id="run_or_browser", step_id="login"
            )
            self.assertTrue(facts.get("halt_agent_loop"))
            self.assertEqual(
                facts.get("halt_agent_loop_reason"), "waiting_user_captcha"
            )
            self.assertTrue((facts.get("captcha_wait") or {}).get("screenshot_exists"))

    def test_captcha_error_response_pauses(self):
        from orchestrator_integration.execution_evidence import captcha_disposition

        self.assertEqual(
            captcha_disposition(
                "await page.fill('#captcha', '1111'); await page.click('text=登录')",
                "POST login message captcha错误\n"
                "URL: https://callie-us.example/index/login",
                [],
                [],
            ),
            "pause",
        )
        self.assertEqual(
            captcha_disposition(
                "await helpers.loginAdminViaUC(page, url, user, pass)",
                '{"login_body":"captcha错误","still_on_login":true}',
                [],
                [],
            ),
            "pause",
        )

    def test_self_written_captcha_fill_does_not_bypass_pause(self):
        from orchestrator_integration.execution_evidence import (
            apply_record_to_facts,
            captcha_disposition,
            collect_execution_records,
        )

        command = (
            "await page.fill('input[name=captcha]', '1111');\n"
            "await page.click('button[type=submit]')"
        )
        self.assertEqual(
            captcha_disposition(
                command,
                "URL: https://callie-us.example/index/login\n"
                "captcha field present\nstill_on_login",
                [],
                [{"name": "login_ok", "passed": False}],
            ),
            "pause",
        )
        with tempfile.NamedTemporaryFile(suffix=".png") as handle:
            handle.write(b"\x89PNG\r\n\x1a\n" + b"x" * 32)
            handle.flush()
            text = _browser_result(
                shot=handle.name,
                stdout=(
                    "URL: https://callie-us.example/index/login\n"
                    "POST login returned message captcha错误"
                ),
                observation={
                    "page_url": "https://callie-us.example/index/login",
                    "screenshots": [handle.name],
                },
            )
            record = collect_execution_records([text], command=command)[-1]
            self.assertEqual(record["captcha_mode"], "pause")
            facts = apply_record_to_facts(
                {}, record, stage_id="run_or_browser", step_id="login"
            )
            self.assertTrue(facts.get("halt_agent_loop"))
            self.assertTrue(facts.get("captcha_wait"))


class PreviewForceApplicabilityTests(SimpleTestCase):
    def test_login_page_does_not_block_case_read_skills(self):
        from orchestrator_integration.preview_entry import (
            preview_force_skill_refusal,
        )

        facts = {
            "forced_next_action": {"action": "click_row_preview"},
            "discovery_evidence": {
                "last_page_url": "https://callie-us.example/index/login",
            },
        }
        self.assertEqual(
            preview_force_skill_refusal(
                facts,
                "loca-stude",
                "python loca_stude_tools.py --action get_testcase_detail --case_id 612",
            ),
            "",
        )
        self.assertEqual(
            preview_force_skill_refusal(
                facts,
                "ui-automation",
                "python ui_automation_tools.py --action get_ui_cases",
            ),
            "",
        )

    def test_preview_open_still_refuses_bypass_skills(self):
        from orchestrator_integration.preview_entry import (
            absorb_navigation_facts,
            preview_force_skill_refusal,
        )

        facts = absorb_navigation_facts(
            {},
            "await page.click('预览')",
            "https://ps.example/public/custom/aggre/index.html"
            "#/goods-preview?id=264404&pageType=std_goods",
            stage="run_or_browser",
        )
        refusal = preview_force_skill_refusal(
            facts,
            "api-automation",
            "python api_automation_tools.py --action quick_debug_interface",
        )
        self.assertTrue(refusal)
        self.assertIn("禁止改用", refusal)

    def test_callie_preview_url_is_recognized(self):
        from orchestrator_integration.preview_entry import (
            absorb_navigation_facts,
            extract_preview_entry,
        )

        entry = extract_preview_entry(
            "URL: https://callie-us.example/product/index/tkid/abc123\n"
            "order_sn 80\nTITLE: 预览"
        )
        self.assertIn("/product/index/tkid/", entry.get("url") or "")
        self.assertEqual(entry.get("product_id"), "80")
        facts = absorb_navigation_facts(
            {},
            "await page.getByRole('button', {name: '预览'}).click()",
            "iframe product/manage?addtabs=1 first row buttons 预览 来源 id 80\n"
            "URL: https://callie-us.example/product/index/tkid/abc123\n"
            "TITLE: 预览",
            stage="run_or_browser",
        )
        self.assertIn("/product/index/tkid/", facts["preview_entry"]["url"])
        self.assertTrue((facts.get("observed_iframe_rows") or {}).get("has_preview"))


class PreviewAndLoginProgressTests(TestCase):
    def _task(self):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"cpp_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"cpp-sess-{n}", title="cpp"
        )
        return AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id=f"cpp{n:08d}",
            goal="执行常规品多语言回归模块订单相关用例",
            status="running",
            current_stage="run_or_browser",
            stage_plan=[
                {"stage_id": "query_cases"},
                {"stage_id": "run_or_browser"},
            ],
            facts={
                "playbook_id": "testcase_execute",
                "tools_since_business_progress": 11,
                "tools_since_stage_progress": 11,
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [612, 606],
                    "list_operation_id": "op-list",
                },
                "task_plan": {
                    "nodes": [
                        {"node_id": "query_cases"},
                        {"node_id": "run_or_browser"},
                    ]
                },
            },
            budget={
                "max_tool_actions": 200,
                "used_tool_actions": 20,
                "expected_business_steps": 1,
                "completed_business_steps": 0,
            },
        )

    def test_callie_preview_screenshot_resets_no_progress(self):
        from orchestrator_integration.execution_evidence import (
            apply_record_to_facts,
            collect_execution_records,
        )
        from orchestrator_integration.execute_flow_guard import (
            sync_structured_results,
        )
        from orchestrator_integration.execution_loop_control import note_tool_outcome

        task = self._task()
        with tempfile.NamedTemporaryFile(suffix=".png") as handle:
            handle.write(b"\x89PNG\r\n\x1a\n" + b"x" * 32)
            handle.flush()
            stdout = (
                "URL: https://callie-us.example/product/index/tkid/abc123\n"
                "TITLE: 预览\n"
                "order_sn 80\n"
                f"screenshot {handle.name}"
            )
            text = _browser_result(shot=handle.name, stdout=stdout)
            record = collect_execution_records(
                [text],
                command="await page.screenshot({path: 'preview_evidence_685.png'})",
            )[-1]
            facts = apply_record_to_facts(
                dict(task.facts or {}),
                record,
                stage_id="run_or_browser",
                step_id="preview",
            )
            facts = sync_structured_results(facts)
            self.assertEqual(
                (facts.get("checkpoint_evidence") or {})
                .get("run_or_browser", {})
                .get("status"),
                "passed",
            )
            self.assertGreaterEqual(
                int((facts.get("structured_results") or {}).get("checkpoint_passed") or 0),
                1,
            )
            task.facts = facts
            task.save(update_fields=["facts", "updated_at"])
            note_tool_outcome(
                task,
                skill_name="playwright-skill",
                command="await page.screenshot({path: 'preview_evidence_685.png'})",
                status="succeeded",
                summary=stdout,
            )
        task.refresh_from_db()
        facts = dict(task.facts or {})
        self.assertEqual(int(facts.get("tools_since_business_progress", -1)), 0)

    def test_script_login_leaving_login_counts_as_progress(self):
        from orchestrator_integration.execution_loop_control import (
            _case_coverage_or_login_progressed,
            note_tool_outcome,
        )
        from orchestrator_integration.execute_step_ledger import (
            absorb_command_into_ledger,
            seed_execute_ledger,
        )

        command = (
            "await page.fill('input[name=username]', user);\n"
            "await page.fill('input[name=password]', pass);\n"
            "await page.fill('input[name=captcha]', code);\n"
            "await page.click('button[type=submit]')"
        )
        summary = (
            "PAGE_COUNT=1 URL: https://callie-us.example/wangXIang2020.php/"
            "panelboard?ref=addtabs"
        )
        self.assertTrue(
            _case_coverage_or_login_progressed(
                {},
                skill_name="playwright-skill",
                command=command,
                status="succeeded",
                summary=summary,
            )
        )
        facts = seed_execute_ledger(
            {
                "query_context": {"frozen_module_id": 42},
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [612],
                },
            },
            playbook_id="testcase_execute",
        )
        facts = absorb_command_into_ledger(
            facts,
            command=command,
            skill_name="playwright-skill",
            tool_succeeded=True,
            page_url=(
                "https://callie-us.example/wangXIang2020.php/"
                "panelboard?ref=addtabs"
            ),
            summary=summary,
        )
        self.assertTrue(facts["execute_ledger"]["login_ready"])

        task = self._task()
        note_tool_outcome(
            task,
            skill_name="playwright-skill",
            command=command,
            status="succeeded",
            summary=summary,
        )
        task.refresh_from_db()
        self.assertEqual(
            int((task.facts or {}).get("tools_since_business_progress", -1)),
            0,
        )

    def test_stalled_goods_row_is_not_completed_progress(self):
        from orchestrator_integration.execution_loop_control import (
            _case_coverage_or_login_progressed,
        )

        self.assertFalse(
            _case_coverage_or_login_progressed(
                {},
                skill_name="playwright-skill",
                command=(
                    "await helpers.openGoodsRow(page, "
                    "{tab: '常规品', keyword: '80', button: '预览'})"
                ),
                status="succeeded",
                summary=(
                    "URL: https://callie-us.example/wangXIang2020.php/"
                    "panelboard?ref=addtabs\nROWS=0"
                ),
            )
        )
        self.assertFalse(
            _case_coverage_or_login_progressed(
                {},
                skill_name="playwright-skill",
                command=(
                    "await helpers.openGoodsRow(page, "
                    "{tab: '常规品', keyword: '80', button: '预览'})"
                ),
                status="succeeded",
                summary=(
                    "URL: https://callie-us.example/wangXIang2020.php/"
                    "product/manage?ref=addtabs\nROWS=0"
                ),
            )
        )
