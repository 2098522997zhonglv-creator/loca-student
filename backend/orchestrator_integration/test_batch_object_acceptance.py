"""第 5 项：批量任务按对象验收，统一进度与报告。"""

from __future__ import annotations

import json

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from langgraph_integration.models import ChatSession
from orchestrator_integration.execute_flow_guard import (
    absorb_discovery_into_facts,
    detail_read_cap,
    next_detail_batch,
    plan_query_targets,
    required_detail_count_from_goal,
    sync_structured_results,
)
from orchestrator_integration.models import AgentStep, AgentTask
from orchestrator_integration.result_evidence_delivery import (
    bind_criteria_to_evidence,
    build_delivery_report,
)
from orchestrator_integration.task_goal import parse_task_goal


THREE_STEP = "全面真实只读验收：查模块、查模块2用例列表、读取前三条用例详情；不要跑用例"
THREE_NODES = [
    {"node_id": "query_modules"},
    {"node_id": "query_case_list"},
    {"node_id": "query_case_detail"},
]


def _base_facts(goal: str, nodes=None, **extra):
    facts = {
        "readonly_verify": True,
        "goal": goal,
        "task_plan": {"nodes": list(nodes or THREE_NODES)},
        "query_context": {"module_id": 2, "project_id": 1},
    }
    facts.update(extra)
    return facts


def _progress(facts):
    struct = facts.get("structured_results") or {}
    return int(struct.get("checkpoint_passed") or 0), int(
        struct.get("checkpoint_total") or 0
    )


def _absorb_modules(facts):
    return absorb_discovery_into_facts(
        facts,
        json.dumps({"modules": [{"id": 2, "name": "m2"}], "total": 1}),
        command="--action get_modules --project_id 1",
        tool_succeeded=True,
        operation_id="op-modules",
    )


def _absorb_list(facts, case_ids, op_id="op-list"):
    payload = {
        "cases": [{"case_id": cid, "module_id": 2} for cid in case_ids],
        "total": len(case_ids),
    }
    return absorb_discovery_into_facts(
        facts,
        json.dumps(payload),
        command="--action get_testcases --project_id 1 --module_id 2",
        tool_succeeded=True,
        operation_id=op_id,
    )


def _detail_payload(cid, *, expected=True, steps=True):
    payload = {
        "case_id": cid,
        "module_id": 2,
        "project_id": 1,
        "name": f"case-{cid}",
    }
    if steps:
        payload["steps"] = [{"n": 1, "action": "打开"}]
    if expected:
        payload["expected_result"] = "可见"
    return payload


def _absorb_detail(facts, cid, op_id, **kwargs):
    return absorb_discovery_into_facts(
        facts,
        json.dumps(_detail_payload(cid, **kwargs)),
        command=f"--action get_testcase_detail --case_id {cid}",
        tool_succeeded=True,
        operation_id=op_id,
    )


class PlanTargetParseTests(SimpleTestCase):
    def test_detail_cap_and_count_share_plan_target(self):
        self.assertEqual(parse_task_goal("核验 4 条详情").detail_count, 4)
        self.assertEqual(required_detail_count_from_goal("核验 4 条详情"), 4)
        self.assertEqual(required_detail_count_from_goal("核对前四条详情"), 4)
        facts = _base_facts("核验 4 条详情", [{"node_id": "query_case_detail"}])
        self.assertEqual(plan_query_targets(facts)["required_detail_count"], 4)
        self.assertEqual(detail_read_cap(facts, 1), 4)
        self.assertEqual(plan_query_targets(facts)["batch_size"], 3)

    def test_list_twenty_and_detail_three_stay_separate(self):
        msg = "列前 20 条，读前 3 条详情"
        self.assertEqual(required_detail_count_from_goal(msg), 3)
        targets = plan_query_targets(goal=msg)
        self.assertEqual(targets["list_count"], 20)
        self.assertEqual(targets["required_detail_count"], 3)


class EmptyAndSingleQuantityTests(SimpleTestCase):
    def test_successful_empty_quantity_query_is_one_of_one(self):
        facts = _base_facts(
            "查询模块2下有多少用例",
            [{"node_id": "query_case_list"}],
        )
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps({"cases": [], "total": 0}),
            command="--action get_testcases --project_id 1 --module_id 2",
            tool_succeeded=True,
            operation_id="op-empty-0",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertTrue(disc.get("list_query_ok"))
        self.assertTrue(disc.get("list_empty_confirmed"))
        self.assertEqual(disc.get("list_operation_id"), "op-empty-0")
        self.assertEqual((disc.get("empty_queries") or {}).get("list_cases", {}).get("kind"), "confirmed_zero")
        self.assertEqual(_progress(facts), (1, 1))
        self.assertEqual((facts.get("structured_results") or {}).get("case_count"), 0)

    def test_single_record_quantity_query_is_one_of_one(self):
        facts = _base_facts(
            "查询模块2下有多少用例",
            [{"node_id": "query_case_list"}],
        )
        facts = _absorb_list(facts, [80], "op-one")
        self.assertEqual(_progress(facts), (1, 1))

    def test_detail_target_empty_reports_no_matching_objects(self):
        facts = _base_facts("读取首条用例详情", [{"node_id": "query_case_detail"}])
        facts = absorb_discovery_into_facts(
            facts,
            json.dumps({"cases": [], "total": 0}),
            command="--action get_testcases --project_id 1 --module_id 2",
            tool_succeeded=True,
            operation_id="op-empty-detail",
        )
        self.assertTrue(facts.get("no_matching_objects"))
        self.assertEqual(
            (facts.get("no_matching_objects") or {}).get("label"),
            "详情目标无匹配对象",
        )
        self.assertNotEqual(_progress(facts), (1, 1))


class DetailCapAndPaginationTests(SimpleTestCase):
    def test_explicit_four_details_are_not_blocked_at_three(self):
        facts = _base_facts(
            "核验 4 条详情",
            [{"node_id": "query_case_list"}, {"node_id": "query_case_detail"}],
        )
        facts = _absorb_list(facts, [1, 2, 3, 4], "op-list-4")
        self.assertEqual(detail_read_cap(facts, 4), 4)
        for cid in (1, 2, 3, 4):
            facts = _absorb_detail(facts, cid, f"op-d-{cid}")
            self.assertFalse(facts.get("detail_read_limit"), cid)
        reads = (facts.get("discovery_evidence") or {}).get("detail_reads") or []
        self.assertEqual(reads, [1, 2, 3, 4])
        self.assertTrue((facts.get("structured_results") or {}).get("detail_fields_ok"))

    def test_twenty_list_pagination_and_cursor_batches(self):
        ids = list(range(1, 21))
        facts = _base_facts(
            "列前 20 条，读前 20 条详情",
            [{"node_id": "query_case_list"}, {"node_id": "query_case_detail"}],
        )
        facts = _absorb_list(facts, ids, "op-list-20")
        disc = facts.get("discovery_evidence") or {}
        self.assertEqual(disc.get("list_case_ids"), ids)
        self.assertEqual(detail_read_cap(facts, 20), 20)
        batch = next_detail_batch(facts)
        self.assertEqual(batch["batch_size"], 3)
        self.assertEqual(batch["next_ids"], [1, 2, 3])
        self.assertTrue(batch["has_more"])
        for cid in ids[:3]:
            facts = _absorb_detail(facts, cid, f"op-d-{cid}")
        batch2 = next_detail_batch(facts)
        self.assertEqual(batch2["next_ids"], [4, 5, 6])
        self.assertEqual((facts.get("discovery_evidence") or {}).get("detail_cursor"), 3)
        for cid in ids[3:]:
            facts = _absorb_detail(facts, cid, f"op-d-{cid}")
            self.assertFalse(facts.get("detail_read_limit"), cid)
        self.assertEqual(
            len((facts.get("discovery_evidence") or {}).get("detail_reads") or []),
            20,
        )


class PerObjectFieldTests(SimpleTestCase):
    def _three(self, missing_cid=None, order=(1, 2, 3)):
        facts = _base_facts(THREE_STEP)
        facts = _absorb_modules(facts)
        facts = _absorb_list(facts, [1, 2, 3])
        for cid in order:
            facts = _absorb_detail(
                facts,
                cid,
                f"op-d-{cid}",
                expected=(cid != missing_cid),
            )
        return facts

    def test_first_or_last_missing_expected_same_conclusion(self):
        first = self._three(missing_cid=1)
        last = self._three(missing_cid=3)
        self.assertEqual(_progress(first), (2, 3))
        self.assertEqual(_progress(last), (2, 3))
        self.assertFalse((first.get("structured_results") or {}).get("detail_fields_ok"))
        self.assertFalse((last.get("structured_results") or {}).get("detail_fields_ok"))
        first_ids = {
            str(x)
            for x in ((first.get("structured_results") or {}).get("detail_fields") or {}).get(
                "incomplete_ids"
            )
            or []
        }
        last_ids = {
            str(x)
            for x in ((last.get("structured_results") or {}).get("detail_fields") or {}).get(
                "incomplete_ids"
            )
            or []
        }
        self.assertEqual(first_ids, {"1"})
        self.assertEqual(last_ids, {"3"})

    def test_reordered_receipts_keep_same_conclusion(self):
        forward = self._three(missing_cid=1, order=(1, 2, 3))
        reverse = self._three(missing_cid=1, order=(3, 2, 1))
        self.assertEqual(_progress(forward), _progress(reverse))
        self.assertEqual(
            (forward.get("structured_results") or {}).get("detail_fields_ok"),
            (reverse.get("structured_results") or {}).get("detail_fields_ok"),
        )

    def test_filling_the_missing_object_advances(self):
        facts = self._three(missing_cid=1)
        self.assertEqual(_progress(facts), (2, 3))
        facts = _absorb_detail(facts, 1, "op-d-1-fix", expected=True)
        self.assertEqual(_progress(facts), (3, 3))
        records = (facts.get("discovery_evidence") or {}).get("detail_records") or {}
        self.assertTrue((records.get("1") or {}).get("complete"))
        self.assertEqual((records.get("1") or {}).get("operation_id"), "op-d-1-fix")
        self.assertEqual((records.get("1") or {}).get("affiliation", {}).get("module_id"), 2)

    def test_unread_details_stay_two_of_three(self):
        facts = _base_facts(THREE_STEP)
        facts = _absorb_modules(facts)
        facts = _absorb_list(facts, [1, 2, 3])
        self.assertEqual(_progress(facts), (2, 3))
        facts = _absorb_detail(facts, 1, "op-d-1")
        facts = _absorb_detail(facts, 2, "op-d-2")
        facts = _absorb_detail(facts, 3, "op-d-3")
        self.assertEqual(_progress(facts), (3, 3))


class DeliveryBindingTests(TestCase):
    def _task(self, facts):
        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"boa_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"boa-sess-{n}", title="boa"
        )
        return AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id=f"boa{n:08d}",
            goal=facts.get("goal") or THREE_STEP,
            status="running",
            current_stage="query_case_detail",
            facts=facts,
            stage_plan=[
                {
                    "stage_id": n["node_id"],
                    "completion_checks": [
                        {
                            "criterion_id": f"{n['node_id']}:0",
                            "description": n["node_id"],
                            "required_claim": "observed",
                        }
                    ],
                }
                for n in THREE_NODES
            ],
        )

    def _step(self, task, number, *, stage, op, command, tool="loca-stude", summary=""):
        AgentStep.objects.create(
            task=task,
            step_number=number,
            step_id=f"s{number}",
            stage_id=stage,
            status="succeeded",
            tool_name=tool,
            tool_input={"command": command},
            tool_output_summary=summary or command,
            operation_id=op,
            structured_result={"status": "succeeded", "operation_id": op},
            evidence={"operation_id": op, "output_ref": f"op://{op}", "claim_level": "observed"},
        )

    def test_report_does_not_reuse_list_op_for_detail(self):
        facts = _base_facts(THREE_STEP)
        facts = _absorb_modules(facts)
        facts = _absorb_list(facts, [1, 2, 3], "op2")
        facts = sync_structured_results(facts)
        task = self._task(facts)
        self._step(
            task,
            1,
            stage="query_modules",
            op="op-modules",
            command="--action get_modules --project_id 1",
        )
        self._step(
            task,
            2,
            stage="query_case_list",
            op="op2",
            command="--action get_testcases --project_id 1 --module_id 2",
        )
        binds = {b["stage_id"]: b for b in bind_criteria_to_evidence(task)}
        self.assertEqual(binds["query_case_list"].get("operation_id"), "op2")
        self.assertFalse(binds["query_case_detail"].get("claim_ok"))
        self.assertNotEqual(binds["query_case_detail"].get("operation_id"), "op2")
        report = build_delivery_report(task)
        self.assertEqual(report.get("checkpoint_passed"), 2)
        self.assertEqual(report.get("checkpoint_total"), 3)
        self.assertEqual(
            report.get("checkpoint_passed"),
            (task.facts.get("structured_results") or {}).get("checkpoint_passed"),
        )
        self.assertFalse(report.get("ok"))

    def test_unrelated_skill_call_does_not_change_two_of_three(self):
        facts = _base_facts(THREE_STEP)
        facts = _absorb_modules(facts)
        facts = _absorb_list(facts, [1, 2, 3], "op2")
        facts = sync_structured_results(facts)
        task = self._task(facts)
        self._step(
            task,
            1,
            stage="",
            op="op-modules",
            command="--action get_modules --project_id 1",
        )
        self._step(
            task,
            2,
            stage="",
            op="op2",
            command="--action get_testcases --project_id 1 --module_id 2",
        )
        before = build_delivery_report(task)
        self._step(
            task,
            3,
            stage="",
            op="op-skill",
            command="read skill handbook",
            tool="read_skill_content",
            summary="Skill 说明",
        )
        after = build_delivery_report(task)
        self.assertEqual(before.get("checkpoint_passed"), 2)
        self.assertEqual(after.get("checkpoint_passed"), 2)
        self.assertEqual(after.get("checkpoint_total"), 3)
        binds = {b["stage_id"]: b for b in bind_criteria_to_evidence(task)}
        self.assertNotEqual(binds["query_case_list"].get("operation_id"), "op-skill")
        self.assertFalse(binds["query_case_detail"].get("claim_ok"))

    def test_reordered_steps_keep_bindings(self):
        facts = _base_facts(THREE_STEP)
        facts = _absorb_modules(facts)
        facts = _absorb_list(facts, [1, 2, 3], "op2")
        facts = sync_structured_results(facts)
        task = self._task(facts)
        self._step(
            task,
            1,
            stage="query_case_list",
            op="op2",
            command="--action get_testcases --project_id 1 --module_id 2",
        )
        self._step(
            task,
            2,
            stage="query_modules",
            op="op-modules",
            command="--action get_modules --project_id 1",
        )
        binds = {b["stage_id"]: b for b in bind_criteria_to_evidence(task)}
        self.assertEqual(binds["query_modules"].get("operation_id"), "op-modules")
        self.assertEqual(binds["query_case_list"].get("operation_id"), "op2")
        report = build_delivery_report(task)
        self.assertEqual(report.get("checkpoint_passed"), 2)
        self.assertEqual(report.get("checkpoint_total"), 3)
