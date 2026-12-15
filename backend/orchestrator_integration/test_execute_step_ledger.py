"""P0：执行账本硬推进 / 禁回退 discovery / pending 续跑。"""
from __future__ import annotations

from django.test import SimpleTestCase

from orchestrator_integration.execute_step_ledger import (
    STEP_LIST_CASES,
    STEP_LIST_MODULES,
    STEP_LOGIN_READY,
    STEP_RUN_CASES,
    assert_execute_step_allowed,
    format_execute_ledger_hint,
    mark_case_completed,
    seed_execute_ledger,
    sync_execute_ledger_from_discovery,
)


class ExecuteStepLedgerTests(SimpleTestCase):
    def test_seed_starts_at_list_modules_without_freeze(self):
        facts = seed_execute_ledger({}, playbook_id="testcase_execute")
        led = facts["execute_ledger"]
        self.assertTrue(led["enabled"])
        self.assertEqual(led["current_step"], STEP_LIST_MODULES)

    def test_seed_with_frozen_module_starts_list_cases(self):
        facts = {
            "query_context": {"frozen_module_id": 14, "module_id": 14},
        }
        facts = seed_execute_ledger(facts, playbook_id="testcase_execute")
        self.assertEqual(facts["execute_ledger"]["current_step"], STEP_LIST_CASES)
        self.assertEqual(facts["execute_ledger"]["frozen_module_id"], 14)

    def test_reject_get_testcases_without_module_id(self):
        facts = seed_execute_ledger(
            {"query_context": {"frozen_module_id": 14}},
            playbook_id="testcase_execute",
        )
        rej = assert_execute_step_allowed(
            facts,
            "python loca_stude_tools.py --action get_testcases",
            skill_name="loca-stude",
        )
        self.assertIsNotNone(rej)
        self.assertEqual(rej["reason"], "execute_step_module_id_required")

    def test_reject_get_modules_after_list_frozen(self):
        facts = {
            "playbook_id": "testcase_execute",
            "query_context": {"frozen_module_id": 14},
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [101, 102, 103],
                "list_module_id": 14,
            },
        }
        facts = seed_execute_ledger(facts, playbook_id="testcase_execute")
        facts = sync_execute_ledger_from_discovery(facts)
        self.assertIn(
            facts["execute_ledger"]["current_step"],
            {STEP_LOGIN_READY, STEP_RUN_CASES},
        )
        rej = assert_execute_step_allowed(
            facts,
            "python loca_stude_tools.py --action get_modules",
            skill_name="loca-stude",
        )
        self.assertIsNotNone(rej)
        self.assertEqual(rej["reason"], "execute_step_no_rediscovery")

    def test_reject_noise_discovery_on_run_step(self):
        facts = seed_execute_ledger(
            {
                "query_context": {"frozen_module_id": 14},
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [101, 102],
                },
            },
            playbook_id="testcase_execute",
        )
        facts = sync_execute_ledger_from_discovery(facts)
        facts["execute_ledger"]["current_step"] = STEP_RUN_CASES
        facts["execute_ledger"]["login_ready"] = True
        rej = assert_execute_step_allowed(
            facts,
            "python ui_automation_tools.py --action get_execution_records",
            skill_name="ui-automation",
        )
        self.assertIsNotNone(rej)
        self.assertEqual(rej["reason"], "execute_step_no_noise_discovery")

    def test_captcha_keeps_login_ready_and_blocks_execute(self):
        facts = seed_execute_ledger(
            {
                "query_context": {"frozen_module_id": 14},
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [101, 102],
                },
                "captcha_wait": {
                    "page_url": "https://example.com/login",
                    "screenshot": "a.png",
                    "resume_submitted": False,
                },
                "unique_blocker": {"blocker_code": "waiting_user_captcha"},
            },
            playbook_id="testcase_execute",
        )
        facts = sync_execute_ledger_from_discovery(facts)
        self.assertEqual(facts["execute_ledger"]["current_step"], STEP_LOGIN_READY)
        rej = assert_execute_step_allowed(
            facts,
            "python ui_automation_tools.py --action execute_testcase --testcase_id 101",
            skill_name="ui-automation",
        )
        self.assertIsNotNone(rej)
        self.assertEqual(rej["reason"], "execute_step_login_not_ready")

    def test_mark_completed_advances_pending(self):
        facts = seed_execute_ledger(
            {
                "query_context": {"frozen_module_id": 14},
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [101, 102],
                },
            },
            playbook_id="testcase_execute",
        )
        facts = sync_execute_ledger_from_discovery(facts)
        facts["execute_ledger"]["login_ready"] = True
        facts["captcha_wait"] = {}
        facts = sync_execute_ledger_from_discovery(facts)
        facts = mark_case_completed(facts, 101, login_ready=True)
        pending = [str(x) for x in facts["execute_ledger"]["pending_case_ids"]]
        self.assertNotIn("101", pending)
        self.assertIn("101", facts["execute_ledger"]["completed_case_ids"])

    def test_hint_mentions_hard_advance(self):
        facts = seed_execute_ledger(
            {"query_context": {"frozen_module_id": 5}},
            playbook_id="testcase_execute",
        )
        hint = format_execute_ledger_hint(facts)
        self.assertIn("硬推进", hint)
        self.assertIn("frozen_module_id=5", hint)

    def test_allow_get_modules_on_first_step(self):
        facts = seed_execute_ledger({}, playbook_id="testcase_execute")
        rej = assert_execute_step_allowed(
            facts,
            "python loca_stude_tools.py --action get_modules",
            skill_name="loca-stude",
        )
        self.assertIsNone(rej)

    def test_allow_get_testcases_with_frozen_module(self):
        facts = seed_execute_ledger(
            {"query_context": {"frozen_module_id": 14}},
            playbook_id="testcase_execute",
        )
        rej = assert_execute_step_allowed(
            facts,
            "python loca_stude_tools.py --action get_testcases --module_id 14",
            skill_name="loca-stude",
        )
        self.assertIsNone(rej)

    def _run_cases_facts(self):
        facts = seed_execute_ledger(
            {
                "query_context": {"frozen_module_id": 14},
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [101, 102, 103],
                    "list_module_id": 14,
                },
            },
            playbook_id="testcase_execute",
        )
        facts = sync_execute_ledger_from_discovery(facts)
        facts["execute_ledger"]["current_step"] = STEP_RUN_CASES
        facts["execute_ledger"]["login_ready"] = True
        facts["captcha_wait"] = {}
        facts.pop("session_login_required", None)
        return sync_execute_ledger_from_discovery(facts)

    def test_pending_queue_rejects_skip_ahead(self):
        facts = self._run_cases_facts()
        self.assertEqual(facts["execute_ledger"]["next_case_id"], "101")
        # 批窗口内（101–103）允许；窗外禁止
        ok_window = assert_execute_step_allowed(
            facts,
            "python ui_automation_tools.py --action execute_testcase --testcase_id 103",
            skill_name="ui-automation",
        )
        self.assertIsNone(ok_window)
        rej = assert_execute_step_allowed(
            facts,
            "python ui_automation_tools.py --action execute_testcase --testcase_id 199",
            skill_name="ui-automation",
        )
        self.assertIsNotNone(rej)
        self.assertEqual(rej["reason"], "execute_step_pending_batch_window")
        ok = assert_execute_step_allowed(
            facts,
            "python ui_automation_tools.py --action execute_testcase --testcase_id 101 --wait_result",
            skill_name="ui-automation",
        )
        self.assertIsNone(ok)

    def test_pending_queue_rejects_long_explore(self):
        facts = self._run_cases_facts()
        rej = assert_execute_step_allowed(
            facts,
            "await page.goto('https://nf-custom-test-product-produce.example/')",
            skill_name="playwright-skill",
        )
        self.assertIsNotNone(rej)
        self.assertEqual(rej["reason"], "execute_step_no_long_explore")
        # pending 队首详情：放行（浏览器实测取步骤）
        detail_ok = assert_execute_step_allowed(
            facts,
            "python loca_stude_tools.py --action get_testcase_detail --testcase_id 101",
            skill_name="loca-stude",
        )
        self.assertIsNone(detail_ok)
        # pending 非队首详情：拒（禁止批量扫）
        detail_skip = assert_execute_step_allowed(
            facts,
            "python loca_stude_tools.py --action get_testcase_detail --testcase_id 102",
            skill_name="loca-stude",
        )
        self.assertIsNotNone(detail_skip)
        self.assertEqual(detail_skip["reason"], "execute_step_detail_head_only")
        # 队首已读详情后再读：拒，硬绑执行
        facts["discovery_evidence"]["detail_reads"] = [101]
        detail_again = assert_execute_step_allowed(
            facts,
            "python loca_stude_tools.py --action get_testcase_detail --testcase_id 101",
            skill_name="loca-stude",
        )
        self.assertIsNotNone(detail_again)
        self.assertEqual(detail_again["reason"], "execute_step_detail_already_read")
        # 非 pending 详情仍拒
        detail_other = assert_execute_step_allowed(
            facts,
            "python loca_stude_tools.py --action get_testcase_detail --testcase_id 999",
            skill_name="loca-stude",
        )
        self.assertIsNotNone(detail_other)
        self.assertEqual(detail_other["reason"], "execute_step_no_noise_discovery")
        # 冻结后禁止再刷列表
        list_rej = assert_execute_step_allowed(
            facts,
            "python ui_automation_tools.py --action get_testcases --module_id 14",
            skill_name="ui-automation",
        )
        self.assertIsNotNone(list_rej)
        self.assertEqual(list_rej["reason"], "execute_step_list_frozen")

    def test_pending_queue_drive_hint_and_resume(self):
        from orchestrator_integration.execute_step_ledger import (
            apply_pending_queue_on_resume,
            format_pending_queue_drive,
        )

        facts = self._run_cases_facts()
        drive = format_pending_queue_drive(facts)
        self.assertIn("testcase_id=101", drive)
        self.assertIn("禁止跳号", drive)
        hint = format_execute_ledger_hint(facts)
        self.assertIn("execute_testcase --testcase_id 101", hint)
        facts["resume_plan"] = {"hint": "已清除无进展粘滞"}
        out = apply_pending_queue_on_resume(facts)
        self.assertTrue(out["resume_plan"]["pending_queue_drive"])
        self.assertIn("101", out["resume_plan"]["hint"])
        self.assertEqual(
            (out.get("forced_next_action") or {}).get("action"),
            "execute_head",
        )
