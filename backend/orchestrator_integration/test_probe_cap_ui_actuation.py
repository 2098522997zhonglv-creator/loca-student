"""UI 点填不得记探针；业务成功清零探针 streak，避免中段 dump 误杀。"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from orchestrator_integration.execute_step_ledger import (
    STEP_RUN_CASES,
    seed_execute_ledger,
    sync_execute_ledger_from_discovery,
)
from orchestrator_integration.execution_loop_control import (
    PROBE_WITHOUT_CASE_COMPLETION_CAP,
    classify_tool_call,
    note_tool_outcome,
    reject_tools_over_case_cap,
)


class ClassifyUiActuationTests(SimpleTestCase):
    def test_click_fill_are_business_not_probe(self):
        self.assertEqual(
            classify_tool_call(
                skill_name="playwright-skill",
                command='await ed.locator(\'button:has-text("保存")\').last().click();',
            ),
            "business",
        )
        self.assertEqual(
            classify_tool_call(
                skill_name="playwright-skill",
                command="await page.fill('#name', 'REGML38'); await page.click('text=保存');",
            ),
            "business",
        )

    def test_bare_goto_and_dump_still_probe(self):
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
                command=(
                    "const all = await ed.evaluate(() => "
                    "[...document.querySelectorAll('button')].map(e => e.innerText));"
                    "console.log(JSON.stringify(all));"
                ),
            ),
            "probe",
        )


class ProbeCapUiActuationDbTests(TestCase):
    def _pending_task(self, **extra_facts):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"pua_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"pua-sess-{n}", title="pua"
        )
        facts = {
            "playbook_id": "testcase_execute",
            "query_context": {"frozen_module_id": 35},
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [682, 683],
                "list_module_id": 35,
            },
            "discovery_cases_progress_cleared": True,
            "tools_since_business_progress": 3,
            "probe_without_case_completion": 5,
            "tools_on_current_case": 8,
        }
        facts.update(extra_facts)
        facts = seed_execute_ledger(facts, playbook_id="testcase_execute")
        facts = sync_execute_ledger_from_discovery(facts)
        facts["execute_ledger"]["current_step"] = STEP_RUN_CASES
        facts["execute_ledger"]["login_ready"] = True
        facts["execute_ledger"]["pending_case_ids"] = [682, 683]
        facts["captcha_wait"] = {}
        facts["discovery_cases_progress_cleared"] = True
        facts["probe_without_case_completion"] = int(
            extra_facts.get("probe_without_case_completion", 5)
        )
        facts["tools_on_current_case"] = int(extra_facts.get("tools_on_current_case", 8))
        return AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id=f"pua{n:08d}",
            goal="执行常规品多语言用例",
            status="running",
            current_stage="run_or_browser",
            facts=facts,
            budget={
                "max_tool_actions": 200,
                "used_tool_actions": 40,
                "expected_business_steps": 3,
                "completed_business_steps": 0,
            },
        )

    def test_save_click_clears_probe_streak_and_does_not_block(self):
        task = self._pending_task(probe_without_case_completion=5)
        out = note_tool_outcome(
            task,
            skill_name="playwright-skill",
            command=(
                'await ed.locator(\'button:has-text("保存")\').last().click();\n'
                "console.log('MSG', JSON.stringify(['新增属性组成功']));"
            ),
            status="succeeded",
            summary='MSG ["新增属性组成功","新增属性组成功"]\nFILL ok',
            operation_id="save1",
        )
        self.assertFalse(out.get("block"), out)
        task.refresh_from_db()
        facts = dict(task.facts or {})
        self.assertEqual(int(facts.get("probe_without_case_completion", -1)), 0)

    def test_dump_after_save_does_not_hit_cap_immediately(self):
        task = self._pending_task(probe_without_case_completion=5)
        note_tool_outcome(
            task,
            skill_name="playwright-skill",
            command='await page.locator("button:has-text(\\"保存\\")").click();',
            status="succeeded",
            summary='MSG ["新增属性组成功"]',
            operation_id="save2",
        )
        task.refresh_from_db()
        # 保存后 dump：探针从 0 起算，不应立刻顶帽
        out = note_tool_outcome(
            task,
            skill_name="playwright-skill",
            command=(
                "const all = await ed.evaluate(() => "
                "[...document.querySelectorAll('button')].map(e => e.innerText));"
                "console.log(JSON.stringify(all));"
            ),
            status="succeeded",
            summary='[{"tag":"BUTTON","t":"导入导出"}]',
            operation_id="dump1",
        )
        self.assertFalse(out.get("block"), out)
        task.refresh_from_db()
        self.assertEqual(
            int((task.facts or {}).get("probe_without_case_completion") or 0), 1
        )

    def test_six_pure_probes_still_block(self):
        task = self._pending_task(probe_without_case_completion=0)
        last = None
        for i in range(PROBE_WITHOUT_CASE_COMPLETION_CAP):
            last = note_tool_outcome(
                task,
                skill_name="playwright-skill",
                command=(
                    f"const t{i} = await ed.evaluate(() => document.body.innerText);"
                    f"console.log('DUMP', t{i});"
                ),
                status="succeeded",
                summary=f"DUMP {i}",
                operation_id=f"dump{i}",
            )
            task.refresh_from_db()
        self.assertTrue(last.get("block"), last)
        self.assertEqual(last.get("blocker_code"), "probe_without_case_completion")

    def test_reject_tools_click_not_soft_probe_cap(self):
        facts = {
            "playbook_id": "testcase_execute",
            "probe_without_case_completion": PROBE_WITHOUT_CASE_COMPLETION_CAP,
            "tools_on_current_case": 3,
        }
        facts = seed_execute_ledger(facts, playbook_id="testcase_execute")
        facts = sync_execute_ledger_from_discovery(
            {
                **facts,
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [682],
                },
            }
        )
        facts["execute_ledger"]["current_step"] = STEP_RUN_CASES
        facts["execute_ledger"]["login_ready"] = True
        facts["execute_ledger"]["pending_case_ids"] = [682]
        facts["probe_without_case_completion"] = PROBE_WITHOUT_CASE_COMPLETION_CAP
        # 已达探针帽时：纯 goto 仍拒；click 属 business 不拒探针帽
        rej = reject_tools_over_case_cap(
            facts,
            skill_name="playwright-skill",
            command="await page.goto('https://admin.example/')",
        )
        self.assertIsNotNone(rej)
        self.assertEqual(rej["reason"], "probe_without_case_completion")
        ok = reject_tools_over_case_cap(
            facts,
            skill_name="playwright-skill",
            command='await page.locator("button:has-text(\\"保存\\")").click();',
        )
        self.assertIsNone(ok)
