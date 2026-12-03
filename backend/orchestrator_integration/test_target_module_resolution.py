"""目标模块锁定：「该模块」承接上一任务；探索性多模块列表不误报 query_target_drift。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase


def _cases_blob(module_id, case_ids):
    return json.dumps(
        {
            "total": len(case_ids),
            "cases": [{"case_id": c, "module_id": module_id} for c in case_ids],
        }
    )


def _list(facts, module_id, case_ids, op_id):
    from orchestrator_integration.execute_flow_guard import absorb_discovery_into_facts

    return absorb_discovery_into_facts(
        facts,
        _cases_blob(module_id, case_ids),
        command=f"python loca_stude_tools.py --action get_testcases --project_id 1 --module_id {module_id}",
        tool_succeeded=True,
        operation_id=op_id,
        stage_id="query_cases",
    )


class ExploratoryListDriftTests(SimpleTestCase):
    def setUp(self):
        p = patch("testcases.models.TestCaseModule.objects")
        self.addCleanup(p.stop)
        mgr = p.start()
        mgr.filter.return_value.first.return_value = None

    def test_parallel_module_enumeration_not_blocked(self):
        facts = {}
        facts = _list(facts, 2, [], "op-2")
        self.assertEqual((facts.get("query_context") or {}).get("frozen_module_source"), "auto")
        facts = _list(facts, 33, [501, 502], "op-33")
        self.assertFalse(facts.get("data_conflict"))
        disc = facts.get("discovery_evidence") or {}
        self.assertFalse(disc.get("query_target_drift"))
        self.assertEqual((facts.get("query_context") or {}).get("module_id"), 33)
        self.assertEqual(disc.get("list_module_id"), 33)
        self.assertEqual(disc.get("list_case_ids"), [501, 502])
        self.assertIn(2, disc.get("explored_module_ids") or [])

    def test_empty_exploration_keeps_module_with_cases(self):
        facts = _list({}, 35, [701, 702], "op-35")
        facts = _list(facts, 30, [], "op-30")
        self.assertFalse(facts.get("data_conflict"))
        self.assertEqual((facts.get("query_context") or {}).get("module_id"), 35)
        self.assertEqual((facts.get("discovery_evidence") or {}).get("list_case_ids"), [701, 702])

    def test_pinned_module_ignores_off_target_lists(self):
        from orchestrator_integration.target_module_resolution import seed_pinned_module

        facts = seed_pinned_module({}, {"module_id": 35, "project_id": 1, "source": "prior_task"})
        for mid, ids, op in ((2, [11], "op-2"), (35, [701, 702], "op-35"), (33, [501], "op-33")):
            facts = _list(facts, mid, ids, op)
            self.assertFalse(facts.get("data_conflict"))
        disc = facts.get("discovery_evidence") or {}
        self.assertEqual(disc.get("list_case_ids"), [701, 702])
        self.assertEqual(disc.get("list_module_id"), 35)
        self.assertEqual(disc.get("list_operation_id"), "op-35")
        self.assertEqual(
            [q["module_id"] for q in disc.get("off_target_queries") or []], [2, 33]
        )
        self.assertEqual((facts.get("query_context") or {}).get("frozen_module_source"), "pinned")

    def test_drift_after_detail_still_blocks(self):
        facts = _list({}, 2, [11], "op-2")
        disc = dict(facts.get("discovery_evidence") or {})
        disc["detail_operation_ids"] = ["d-1"]
        facts["discovery_evidence"] = disc
        disc["list_query_ok"] = False
        facts = _list(facts, 33, [501], "op-33")
        self.assertEqual(
            (facts.get("data_conflict") or {}).get("blocker_code"), "query_target_drift"
        )


class ExecuteDetailReadCapTests(SimpleTestCase):
    def setUp(self):
        p = patch("testcases.models.TestCaseModule.objects")
        self.addCleanup(p.stop)
        p.start().filter.return_value.first.return_value = None

    def _detail(self, facts, cid):
        from orchestrator_integration.execute_flow_guard import absorb_discovery_into_facts

        return absorb_discovery_into_facts(
            facts,
            json.dumps({"case_id": cid, "module_id": 33, "name": f"c{cid}", "steps": [{"step": 1}]}),
            command=f"python loca_stude_tools.py --action get_testcase_detail --project_id 1 --case_id {cid}",
            tool_succeeded=True,
            operation_id=f"d-{cid}",
            stage_id="query_cases",
        )

    def test_execute_reads_all_listed_details(self):
        ids = list(range(573, 579))
        facts = _list({}, 33, ids, "op-33")
        for cid in ids:
            facts = self._detail(facts, cid)
            self.assertFalse(facts.get("detail_read_limit"), cid)
        self.assertEqual(
            len((facts.get("discovery_evidence") or {}).get("detail_reads") or []), 6
        )

    def test_readonly_keeps_three(self):
        ids = list(range(573, 579))
        facts = _list({"readonly_verify": True}, 33, ids, "op-33")
        for cid in ids[:4]:
            facts = self._detail(facts, cid)
        self.assertTrue(facts.get("detail_read_limit"))

    def test_unlisted_case_still_capped(self):
        from orchestrator_integration.execute_flow_guard import detail_read_cap

        facts = _list({}, 33, list(range(573, 579)), "op-33")
        self.assertEqual(detail_read_cap(facts, 573), 6)
        self.assertEqual(detail_read_cap(facts, 999), 3)


class CaseExecutionBrowserOneshotTests(SimpleTestCase):
    def _task(self, facts, auth=None):
        from unittest.mock import MagicMock

        task = MagicMock()
        task.pk = 188
        task.current_stage = "run_or_browser"
        task.auth_scope = auth or {}
        task.facts = facts
        return task

    def _facts(self, **extra):
        return {
            "query_outcome": "browser_fallback",
            "discovery_evidence": {"list_query_ok": True, "list_case_ids": [584, 585]},
            **extra,
        }

    def test_execute_with_cases_not_capped_by_readonly_fallback(self):
        from orchestrator_integration.execution_loop_control import (
            ensure_browser_oneshot_plan,
            note_browser_oneshot_attempt,
        )

        task = self._task(self._facts(browser_oneshot={"active": True, "attempts": 3, "max_attempts": 4}))
        self.assertEqual(ensure_browser_oneshot_plan(task).get("active"), True)
        for _ in range(6):
            out = note_browser_oneshot_attempt(
                task, skill_name="playwright-skill", command="await page.fill('#password','x')"
            )
            self.assertFalse(out.get("block"), out)
        self.assertFalse(task.facts["browser_oneshot"]["active"])

        fresh = self._task(self._facts())
        self.assertEqual(ensure_browser_oneshot_plan(fresh), {})

    def test_readonly_still_capped(self):
        from orchestrator_integration.execution_loop_control import (
            ensure_browser_oneshot_plan,
            note_browser_oneshot_attempt,
        )

        task = self._task(self._facts(readonly_verify=True), auth={"allow_actions": ["navigate"]})
        ensure_browser_oneshot_plan(task)
        outs = [
            note_browser_oneshot_attempt(task, skill_name="playwright-skill", command="page.goto(x)")
            for _ in range(4)
        ]
        self.assertEqual(outs[-1].get("blocker_code"), "no_business_progress_threshold")

    def test_reject_summary_names_request(self):
        from orchestrator_integration.tool_result import classify_skill_output

        obs = {
            "browser_observation": {
                "responses": [
                    {
                        "url": "https://sso.example/api/login",
                        "method": "POST",
                        "http_status": 200,
                        "success": False,
                        "error_code": "40101",
                        "message": "登录失败",
                    }
                ]
            }
        }
        tr = classify_skill_output(
            text="AFTER_LOGIN_URL: x\n" + json.dumps(obs),
            exit_code=0,
            skill_name="playwright-skill",
            command="await page.click('登录')",
        )
        self.assertEqual(tr.error_code, "business_rejected")
        self.assertIn("https://sso.example/api/login", tr.summary)
        ok_obs = {
            "browser_observation": {
                "responses": [
                    {
                        "url": "https://login.dingtalk.com/oauth2/login_with_qr",
                        "method": "POST",
                        "http_status": 200,
                        "success": False,
                        "error_code": "200",
                        "message": "",
                    }
                ]
            }
        }
        ok = classify_skill_output(
            text="URL_AFTER>>> http://uc.example/login\n" + json.dumps(ok_obs),
            exit_code=0,
            skill_name="playwright-skill",
            command="await page.click('授权登录')",
        )
        self.assertNotEqual(ok.error_code, "business_rejected")
        self.assertEqual(ok.status, "succeeded")


class FunctionalListSurvivesUiQueryTests(SimpleTestCase):
    def setUp(self):
        p = patch("testcases.models.TestCaseModule.objects")
        self.addCleanup(p.stop)
        p.start().filter.return_value.first.return_value = None

    def test_ui_automation_failure_keeps_functional_list(self):
        from orchestrator_integration.execute_flow_guard import absorb_discovery_into_facts

        facts = _list({}, 35, [584, 585, 586], "op-ok")
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps({"status": "error", "message": "请求参数有误或处理失败"}),
            command="python ui_automation_tools.py --action get_testcases --project_id 1 --module_id 35",
            skill_name="ui-automation",
            tool_succeeded=False,
            operation_id="op-ui-fail",
            stage_id="query_cases",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertTrue(disc.get("list_query_ok"))
        self.assertFalse(disc.get("list_query_failed"))
        self.assertEqual(disc.get("list_case_ids"), [584, 585, 586])
        self.assertEqual(disc.get("list_operation_id"), "op-ok")
        self.assertNotEqual(
            (facts.get("checkpoint_evidence") or {}).get("query_cases", {}).get("status"),
            "failed",
        )

    def test_first_list_failure_still_fails_checkpoint(self):
        from orchestrator_integration.execute_flow_guard import absorb_discovery_into_facts

        facts = absorb_discovery_into_facts(
            {},
            "业务拒绝，不得记为成功",
            command="python loca_stude_tools.py --action get_testcases --project_id 1 --module_id 35",
            tool_succeeded=False,
            operation_id="op-fail",
            stage_id="query_cases",
        )
        self.assertTrue((facts.get("discovery_evidence") or {}).get("list_query_failed"))


class DetailRereadDuringExecuteTests(SimpleTestCase):
    def test_failed_reread_does_not_block_browser_stage(self):
        from orchestrator_integration.execute_flow_guard import absorb_discovery_into_facts

        facts = {
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [584],
                "list_operation_id": "op-list",
                "detail_reads": [584],
                "detail_operation_ids": ["d-ok"],
            }
        }
        out = absorb_discovery_into_facts(
            facts,
            "命令失败 exit_code=1\nprojects/None/testcases/584/",
            command="python loca_stude_tools.py --action get_testcase_detail --case_id 584",
            tool_succeeded=False,
            operation_id="d-fail",
            stage_id="run_or_browser",
        )
        self.assertFalse(out.get("detail_read_failed"))
        self.assertEqual(
            (out.get("discovery_evidence") or {}).get("detail_reads"), [584]
        )

    def test_first_detail_failure_still_blocks_query_stage(self):
        from orchestrator_integration.execute_flow_guard import absorb_discovery_into_facts

        out = absorb_discovery_into_facts(
            {"discovery_evidence": {"list_query_ok": True, "list_case_ids": [584]}},
            "业务拒绝，不得记为成功",
            command="--action get_testcase_detail --project_id 1 --case_id 584",
            tool_succeeded=False,
            operation_id="d-fail",
            stage_id="query_cases",
        )
        self.assertEqual(
            (out.get("detail_read_failed") or {}).get("blocker_code"),
            "detail_read_failed",
        )

    def test_param_error_allows_two_retries_before_detail_block(self):
        from orchestrator_integration.execute_flow_guard import absorb_discovery_into_facts

        command = "python loca_stude_tools.py --action get_testcase_detail --case_id 584"
        blob = "error: the following arguments are required: --project_id"
        facts = {"discovery_evidence": {"list_query_ok": True, "list_case_ids": [584]}}
        for _ in range(2):
            facts = absorb_discovery_into_facts(
                facts,
                blob,
                command=command,
                tool_succeeded=False,
                operation_id="d-param",
                stage_id="query_cases",
            )
            self.assertFalse(facts.get("detail_read_failed"))
            self.assertFalse(
                (facts.get("discovery_evidence") or {}).get("detail_read_failures")
            )
        facts = absorb_discovery_into_facts(
            facts,
            blob,
            command=command,
            tool_succeeded=False,
            operation_id="d-param-3",
            stage_id="query_cases",
        )
        self.assertEqual(
            (facts.get("detail_read_failed") or {}).get("blocker_code"),
            "detail_read_failed",
        )
        self.assertEqual(
            len((facts.get("discovery_evidence") or {}).get("detail_param_errors") or []),
            3,
        )

    def test_limit_alias_and_project_id_env(self):
        import importlib.util
        from pathlib import Path

        path = (
            Path(__file__).resolve().parents[2]
            / "bundled_skills"
            / "loca_stude_skills"
            / "loca_stude_tools.py"
        )
        spec = importlib.util.spec_from_file_location("loca_stude_tools_params", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.resolve_project_id(None), None)
        with patch.dict("os.environ", {"LOCA_STUDE_PROJECT_ID": "35"}, clear=False):
            self.assertEqual(mod.resolve_project_id(None), 35)
        self.assertEqual(mod.resolve_project_id("7"), 7)
        text = path.read_text(encoding="utf-8")
        self.assertIn('"--page_size"', text)
        self.assertIn('"--limit"', text)

    def test_non_numeric_project_pk_is_validation_error(self):
        from rest_framework.exceptions import ValidationError

        from testcases.views import coerce_project_pk

        self.assertIsNone(coerce_project_pk(None))
        self.assertEqual(coerce_project_pk("1"), 1)
        with self.assertRaises(ValidationError):
            coerce_project_pk("None")


class CaseExecStepIdentityTests(SimpleTestCase):
    def test_form_steps_are_different_calls(self):
        from orchestrator_integration.execution_loop_control import (
            call_identity_fingerprint,
        )

        add = call_identity_fingerprint(
            skill_name="playwright-skill",
            command=(
                "const r = await page.evaluate(() => { "
                "el.innerText === '新增'; return 'CLICKED'; }); "
                "setter.call(inp, 'REGAttrGroup1112');"
            ),
        )
        pick = call_identity_fingerprint(
            skill_name="playwright-skill",
            command=(
                "const o = Array.from(document.querySelectorAll("
                "'.el-select-dropdown__item')).find(e => e.innerText.trim() === '单行文字');"
            ),
        )
        inspect = call_identity_fingerprint(
            skill_name="playwright-skill",
            command=(
                "const info = await page.evaluate(() => "
                "document.querySelectorAll('.el-form-item'));"
            ),
        )
        self.assertNotEqual(add, pick)
        self.assertNotEqual(pick, inspect)

    def test_identical_browser_step_still_blocks(self):
        from orchestrator_integration.execution_loop_control import (
            SAME_CALL_NO_EVIDENCE_LIMIT,
            evaluate_no_evidence_progress_watchdog,
        )

        facts = {"readonly_verify": True}
        cmd = "await page.click('text=搜索'); // same step"
        out = {}
        for _ in range(SAME_CALL_NO_EVIDENCE_LIMIT):
            out = evaluate_no_evidence_progress_watchdog(
                facts,
                skill_name="playwright-skill",
                command=cmd,
                category="business",
            )
            facts = out["facts"]
        self.assertTrue(out.get("block"), out)
        self.assertEqual(out.get("wait_kind"), "same_call_no_evidence")

    def test_comment_and_screenshot_name_do_not_reset_identity(self):
        from orchestrator_integration.execution_loop_control import (
            call_identity_fingerprint,
        )

        a = call_identity_fingerprint(
            skill_name="playwright-skill",
            command=(
                "await page.click('text=搜索'); // v1\n"
                "await page.screenshot({ path: dir + '/a.png' });"
            ),
        )
        b = call_identity_fingerprint(
            skill_name="playwright-skill",
            command=(
                "await page.click('text=搜索'); // retry\n"
                "await page.screenshot({ path: dir + '/b.png' });"
            ),
        )
        self.assertEqual(a, b)

    def test_case_execution_same_page_survives_short_wall(self):
        from datetime import timedelta

        from django.utils import timezone

        from orchestrator_integration.execution_loop_control import (
            CASE_EXEC_NO_PROGRESS_WALL_SECONDS,
            evaluate_no_evidence_progress_watchdog,
        )

        facts = {
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [584],
            },
            "last_evidence_signature": "fixed-sig",
            "last_evidence_progress_at": (
                timezone.now() - timedelta(seconds=120)
            ).isoformat(),
            "tools_since_evidence_progress": 2,
            "same_call_no_evidence": {
                "fingerprint": "other",
                "streak": 1,
                "evidence_signature": "fixed-sig",
            },
        }
        # 签名函数会按事实重算；先用真实签名钉住，模拟同页无新 URL。
        from orchestrator_integration.execution_loop_control import (
            evidence_progress_signature,
        )

        sig = evidence_progress_signature(facts)
        facts["last_evidence_signature"] = sig
        facts["same_call_no_evidence"]["evidence_signature"] = sig
        out = evaluate_no_evidence_progress_watchdog(
            facts,
            skill_name="playwright-skill",
            command="await page.click('text=保存')",
            category="business",
        )
        self.assertFalse(out.get("block"), out)
        self.assertGreater(CASE_EXEC_NO_PROGRESS_WALL_SECONDS, 120)


class CaseExecutionStageBudgetTests(SimpleTestCase):
    def _task(self, facts):
        from unittest.mock import MagicMock

        task = MagicMock()
        task.pk = 188
        task.current_stage = "run_or_browser"
        task.auth_scope = {}
        task.budget = {"completed_business_steps": 0, "used_tool_actions": 0}
        task.facts = facts
        return task

    def test_browser_steps_with_new_pages_are_not_stalled(self):
        from orchestrator_integration.execution_loop_control import note_tool_outcome

        task = self._task(
            {
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [584],
                    "list_operation_id": "op-ok",
                }
            }
        )
        for i in range(10):
            disc = dict(task.facts.get("discovery_evidence") or {})
            disc["page_observations"] = [{"url": f"https://h/{j}"} for j in range(i + 1)]
            disc["last_page_url"] = f"https://h/{i}"
            task.facts = {**dict(task.facts), "discovery_evidence": disc}
            out = note_tool_outcome(
                task,
                skill_name="playwright-skill",
                command=f"await page.goto('https://h/{i}')",
                status="succeeded",
            )
            self.assertFalse(out.get("block"), out)


class ResolveTargetModuleTests(SimpleTestCase):
    def test_anaphora_and_explicit_refs(self):
        from orchestrator_integration.target_module_resolution import (
            explicit_module_ref,
            has_module_anaphora,
            module_id_from_step_inputs,
        )

        msg = "执行该模块用例：分支test-product-produce-1112 商品中心账号/密码：tester/tester"
        self.assertTrue(has_module_anaphora(msg))
        self.assertEqual(explicit_module_ref(msg), {})
        self.assertEqual(explicit_module_ref("执行模块35的用例"), {"module_id": 35})
        self.assertEqual(
            explicit_module_ref("用例保存到“常规品多语言回归”这个模块里"),
            {"module_name": "常规品多语言回归"},
        )
        self.assertEqual(
            module_id_from_step_inputs(
                [
                    {"command": "--action get_testcases --project_id 1 --module_id 2"},
                    {"command": "--action batch_create_testcases --module_id 35"},
                    {"command": "--action get_testcases --project_id 1 --module_id 33"},
                ]
            ),
            35,
        )

    def test_resolves_prior_task_module_by_name(self):
        from orchestrator_integration import target_module_resolution as tmr

        prior = SimpleNamespace(
            public_task_id="t-save",
            project_id=1,
            goal="把这12条用例保存到“常规品多语言回归”这个模块里",
            facts={},
        )
        mod = SimpleNamespace(pk=35, name="常规品多语言回归", project_id=1)
        with patch.object(tmr, "_recent_session_tasks", return_value=[prior]), patch.object(
            tmr, "_lookup_module_by_name", side_effect=lambda n, p: mod if n == mod.name else None
        ):
            res = tmr.resolve_target_module(
                "执行该模块用例：分支test-product-produce-1112", session=object(), project_id=1
            )
        self.assertEqual(res["module_id"], 35)
        self.assertEqual(res["source"], "prior_task")
        hint = tmr.format_target_module_hint(res)
        self.assertIn("module_id=35", hint)
        self.assertIn("常规品多语言回归", hint)
        facts = tmr.seed_pinned_module({}, res)
        self.assertEqual(facts["query_context"]["frozen_module_id"], 35)

    def test_failed_execute_task_query_steps_not_target(self):
        from orchestrator_integration import target_module_resolution as tmr

        self.assertIsNone(
            tmr.module_id_from_step_inputs(
                [
                    {"command": "--action get_testcases --project_id 1 --module_id 2"},
                    {"command": "--action get_testcases --project_id 1 --module_id 33"},
                ]
            )
        )
        self.assertIsNone(
            tmr.module_id_from_facts(
                {
                    "query_context": {"module_id": 33, "frozen_module_id": 33},
                    "target_module_resolution": {"module_id": 33, "source": "prior_task"},
                }
            )
        )
        failed_exec = SimpleNamespace(
            public_task_id="t-exec", project_id=1, goal="执行该模块用例", facts={}
        )
        saver = SimpleNamespace(
            public_task_id="t-save",
            project_id=1,
            goal="用例保存到“常规品多语言回归”这个模块里",
            facts={},
        )
        mod = SimpleNamespace(pk=35, name="常规品多语言回归", project_id=1)
        with patch.object(
            tmr, "_recent_session_tasks", return_value=[failed_exec, saver]
        ), patch.object(
            tmr, "_lookup_module_by_name", side_effect=lambda n, p: mod if n == mod.name else None
        ), patch(
            "orchestrator_integration.models.AgentStep.objects"
        ) as steps:
            steps.filter.return_value.order_by.return_value.values_list.return_value = [
                {"command": "--action get_testcases --project_id 1 --module_id 33"}
            ]
            res = tmr.resolve_target_module("执行该模块用例", session=object(), project_id=1)
        self.assertEqual(res["module_id"], 35)

    def test_no_anaphora_no_pin(self):
        from orchestrator_integration import target_module_resolution as tmr

        with patch.object(tmr, "_recent_session_tasks") as recent:
            self.assertIsNone(
                tmr.resolve_target_module("执行全部用例", session=object(), project_id=1)
            )
            recent.assert_not_called()

    def test_inherited_module_is_plan_input_and_conflict_is_not_pinned(self):
        from orchestrator_integration import target_module_resolution as tmr

        prior = SimpleNamespace(
            public_task_id="t-prior",
            project_id=1,
            goal="把用例保存到“常规品多语言回归”这个模块里",
            facts={},
        )
        mod = SimpleNamespace(pk=35, name="常规品多语言回归", project_id=1)
        with patch.object(tmr, "_recent_session_tasks", return_value=[prior]), patch.object(
            tmr, "_lookup_module_by_name", side_effect=lambda n, p: mod if n == mod.name else None
        ):
            inherited = tmr.resolve_target_module(
                "执行该模块用例", session=object(), project_id=1
            )
        facts = tmr.seed_pinned_module({}, inherited)
        self.assertEqual(facts["plan_inputs"]["target_module"]["module_id"], 35)
        self.assertTrue(facts["plan_inputs"]["target_module"]["inherited"])
        self.assertEqual(facts["plan_inputs"]["target_module"]["source"], "prior_task")
        conflict = tmr.resolve_target_module(
            "执行该模块用例，模块 35 和模块 40 都要", session=object(), project_id=1
        )
        self.assertTrue(conflict["needs_confirmation"])
        held = tmr.seed_pinned_module({}, conflict)
        self.assertNotIn("frozen_module_id", held.get("query_context") or {})
        self.assertIn("多个模块", held["plan_inputs"]["target_module"]["conflict"])

    def test_backup_query_failure_does_not_replace_primary(self):
        from orchestrator_integration.tool_result import annotate_parallel_queries

        note = annotate_parallel_queries(
            [
                {
                    "skill_name": "loca-stude",
                    "command": "--action get_testcases --project_id 1 --module_id 35",
                    "status": "succeeded",
                    "result": '[{"case_id": 584}]',
                },
                {
                    "skill_name": "ui-automation",
                    "command": "--action get_testcases --project_id 1 --module_id 35",
                    "status": "failed",
                    "result": '{"status":"error","http_status":400,"message":"bad module"}',
                },
            ]
        )
        self.assertEqual(note["primary_query"]["skill"], "loca-stude")
        self.assertTrue(note["continue_on_primary"])
        self.assertEqual(note["backup_failures"][0]["http_status"], 400)
        self.assertIn("module_id=35", note["backup_failures"][0]["params"])
