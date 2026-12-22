"""pending 批跑 / 禁探针探针冒充进展 / 续跑 execute_head。"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from orchestrator_integration.execute_step_ledger import (
    FORCED_ACTION_EXECUTE_HEAD,
    STEP_RUN_CASES,
    apply_pending_queue_on_resume,
    assert_execute_step_allowed,
    command_binds_pending_batch,
    explicit_case_bound_in_command,
    seed_execute_ledger,
    sync_execute_ledger_from_discovery,
)
from orchestrator_integration.execution_loop_control import (
    classify_tool_call,
)


class PendingProbeStallTests(SimpleTestCase):
    def _run_cases_facts(self):
        facts = {
            "playbook_id": "testcase_execute",
            "query_context": {"frozen_module_id": 14, "module_id": 14},
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [101, 102, 103, 104, 105, 106],
                "list_module_id": 14,
            },
        }
        facts = seed_execute_ledger(facts, playbook_id="testcase_execute")
        facts = sync_execute_ledger_from_discovery(facts)
        facts["execute_ledger"]["current_step"] = STEP_RUN_CASES
        facts["execute_ledger"]["login_ready"] = True
        facts["captcha_wait"] = {}
        facts.pop("session_login_required", None)
        return sync_execute_ledger_from_discovery(facts)

    def test_substring_case_id_does_not_bypass_long_explore(self):
        facts = self._run_cases_facts()
        # URL / 注释里碰巧出现 101，但无显式绑定
        rej = assert_execute_step_allowed(
            facts,
            "await page.goto('https://example.com/item/101/detail')",
            skill_name="playwright-skill",
        )
        self.assertIsNotNone(rej)
        self.assertEqual(rej["reason"], "execute_step_no_long_explore")

    def test_comment_case_bind_does_not_allow_link_scan(self):
        facts = self._run_cases_facts()
        scan = (
            "// @testcase_id: 101\n"
            "// @case_bind: 101\n"
            "const links = await page.evaluate(() => "
            "[...document.querySelectorAll('a')].map(a => a.href));\n"
            "console.log(JSON.stringify(links));"
        )
        rej = assert_execute_step_allowed(
            facts,
            scan,
            skill_name="playwright-skill",
        )
        self.assertIsNotNone(rej)
        self.assertEqual(rej["reason"], "execute_step_probe_dump")
        self.assertEqual(rej["next_case_id"], "101")
        self.assertEqual(
            classify_tool_call(skill_name="playwright-skill", command=scan),
            "probe",
        )

    def test_bound_click_still_allowed_on_run_cases(self):
        facts = self._run_cases_facts()
        ok = assert_execute_step_allowed(
            facts,
            "// CASE_101\nawait page.getByText('订单管理').click();",
            skill_name="playwright-skill",
        )
        self.assertIsNone(ok)

    def test_explicit_bind_allows_goto(self):
        facts = self._run_cases_facts()
        ok = assert_execute_step_allowed(
            facts,
            "// CASE_101\nawait page.goto('https://admin.example/goods')",
            skill_name="playwright-skill",
        )
        self.assertIsNone(ok)
        self.assertTrue(explicit_case_bound_in_command("CASE_101 run", "101"))
        self.assertTrue(
            command_binds_pending_batch(
                "CASE_101 and CASE_102",
                [101, 102, 103],
                require_head=True,
            )
        )

    def test_knowledge_search_skill_rejected_on_run_cases(self):
        facts = self._run_cases_facts()
        rej = assert_execute_step_allowed(
            facts,
            "销售站域名",
            skill_name="knowledge_search",
        )
        self.assertIsNotNone(rej)
        self.assertEqual(rej["reason"], "execute_step_no_kb_on_run_cases")

    def test_resume_sets_forced_execute_head(self):
        facts = self._run_cases_facts()
        out = apply_pending_queue_on_resume(facts)
        forced = out.get("forced_next_action") or {}
        self.assertEqual(forced.get("action"), FORCED_ACTION_EXECUTE_HEAD)
        self.assertEqual(forced.get("next_case_id"), "101")
        self.assertTrue(out["resume_plan"].get("pending_queue_drive"))

    def test_forced_head_rejects_unbound_probe(self):
        facts = self._run_cases_facts()
        facts = apply_pending_queue_on_resume(facts)
        rej = assert_execute_step_allowed(
            facts,
            "await page.goto('https://nf-custom.example/')",
            skill_name="playwright-skill",
        )
        self.assertIsNotNone(rej)
        self.assertIn(
            rej["reason"],
            {"execute_step_no_long_explore", "execute_step_forced_head"},
        )

    def test_classify_bare_goto_as_probe(self):
        self.assertEqual(
            classify_tool_call(
                skill_name="playwright-skill",
                command="await page.goto('https://x.example/')",
            ),
            "probe",
        )
        self.assertEqual(
            classify_tool_call(
                skill_name="playwright-skill",
                command="// CASE_101\nawait page.goto('https://x.example/')",
            ),
            "business",
        )
        self.assertEqual(
            classify_tool_call(
                skill_name="ui-automation",
                command="execute_testcase --testcase_id 101",
            ),
            "business",
        )

    def test_batch_window_requires_head(self):
        # 只绑 102/103、不绑队首 101 → 不算批跑放行
        self.assertFalse(
            command_binds_pending_batch(
                "CASE_102 CASE_103",
                [101, 102, 103],
                require_head=True,
            )
        )
        self.assertTrue(
            command_binds_pending_batch(
                "CASE_101 CASE_102 CASE_103",
                [101, 102, 103],
                require_head=True,
            )
        )


class PendingProbeStallDbTests(TestCase):
    def _task(self, facts):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"pps_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"pps-sess-{n}", title="pps"
        )
        return AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id=f"pps{n:08d}",
            goal="模块用例执行",
            status="running",
            current_stage="run_or_browser",
            stage_plan=[{"stage_id": "run_or_browser"}],
            auth_scope={},
            facts=facts,
            budget={
                "max_tool_actions": 96,
                "used_tool_actions": 10,
                "expected_business_steps": 6,
                "completed_business_steps": 0,
            },
        )

    def test_probe_goto_does_not_clear_stall_when_pending(self):
        from orchestrator_integration.execution_loop_control import note_tool_outcome

        facts = {
            "playbook_id": "testcase_execute",
            "query_context": {"frozen_module_id": 14},
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [101, 102, 103],
                "list_module_id": 14,
                "last_page_url": "https://a.example/old",
                "page_observations": [{"url": "https://a.example/old"}],
            },
            "tools_since_business_progress": 5,
            "tools_since_stage_progress": 5,
            "discovery_cases_progress_cleared": True,
            "last_evidence_signature": "deadbeefdeadbeefdeadbeef",
            "last_evidence_progress_at": "2020-01-01T00:00:00+00:00",
        }
        facts = seed_execute_ledger(facts, playbook_id="testcase_execute")
        facts = sync_execute_ledger_from_discovery(facts)
        facts["execute_ledger"]["current_step"] = STEP_RUN_CASES
        facts["execute_ledger"]["login_ready"] = True
        facts["captcha_wait"] = {}
        # seed 后再钉一次，避免 sync 覆盖
        facts["tools_since_business_progress"] = 5
        facts["tools_since_stage_progress"] = 5
        facts["discovery_cases_progress_cleared"] = True
        task = self._task(facts)
        note_tool_outcome(
            task,
            skill_name="playwright-skill",
            command="await page.goto('https://a.example/new')",
            status="succeeded",
            summary="FINAL_URL: https://a.example/new TITLE: x",
        )
        task.refresh_from_db()
        since = int((task.facts or {}).get("tools_since_business_progress") or 0)
        # 探针成功不得把计数清回 0，应继续累加
        self.assertGreaterEqual(since, 5)

    def test_execute_testcase_clears_stall_when_pending(self):
        from orchestrator_integration.execution_loop_control import note_tool_outcome

        facts = {
            "playbook_id": "testcase_execute",
            "query_context": {"frozen_module_id": 14},
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [101, 102],
                "list_module_id": 14,
                "executed_case_ids": [],
            },
            "tools_since_business_progress": 7,
            "tools_since_stage_progress": 7,
            "discovery_cases_progress_cleared": True,
            "last_evidence_signature": "cafecafecafecafecafecafe",
            "last_evidence_progress_at": "2020-01-01T00:00:00+00:00",
        }
        facts = seed_execute_ledger(facts, playbook_id="testcase_execute")
        facts = sync_execute_ledger_from_discovery(facts)
        facts["execute_ledger"]["current_step"] = STEP_RUN_CASES
        facts["execute_ledger"]["login_ready"] = True
        facts["captcha_wait"] = {}
        facts["tools_since_business_progress"] = 7
        facts["discovery_cases_progress_cleared"] = True
        task = self._task(facts)
        note_tool_outcome(
            task,
            skill_name="ui-automation",
            command=(
                "python ui_automation_tools.py --action execute_testcase "
                "--testcase_id 101 --wait_result"
            ),
            status="succeeded",
            summary="execution finished case_id=101 passed",
        )
        task.refresh_from_db()
        since = int((task.facts or {}).get("tools_since_business_progress") or 0)
        self.assertEqual(since, 0)
