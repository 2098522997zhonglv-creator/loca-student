"""浏览器检查点已通过时，query_cases claim_insufficient:executed 不得冒充 missing_evidence。"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase


class QueryClaimCheckpointPassTests(TestCase):
    def _task(self):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask, AgentStep

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"qcp_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"qcp-sess-{n}", title="qcp"
        )
        task = AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id=f"qcp{n:08d}",
            goal="常规品多语言回归",
            status="running",
            current_stage="assert_and_deliver",
            stage_plan=[
                {
                    "stage_id": "query_cases",
                    "completion_checks": ["用例列表已采集"],
                },
                {
                    "stage_id": "assert_and_deliver",
                    "completion_checks": ["浏览器断言通过"],
                },
            ],
            facts={
                "business_check_status": "passed",
                "structured_results": {
                    "checkpoint_all_passed": True,
                    "checkpoint_passed": 1,
                    "checkpoint_total": 1,
                },
                "discovery_evidence": {
                    "list_case_ids": list(range(686, 666, -1)),
                    "list_case_count_parsed": 20,
                    "list_operation_id": "218fd58cc1014d02",
                    "executed_case_ids": [608],
                },
                "task_plan": {
                    "nodes": [
                        {
                            "node_id": "query_cases",
                            "completion_checks": ["用例列表已采集"],
                        },
                        {
                            "node_id": "assert_and_deliver",
                            "completion_checks": ["浏览器断言通过"],
                        },
                    ]
                },
            },
            budget={
                "max_tool_actions": 240,
                "used_tool_actions": 161,
                "expected_business_steps": 1,
                "completed_business_steps": 1,
            },
        )
        # 查询步：成功但无结构化载荷 → 仅 executed（复现现场）
        AgentStep.objects.create(
            task=task,
            step_number=1,
            step_id="query_1",
            stage_id="query_cases",
            status="succeeded",
            tool_name="loca-stude",
            tool_output_summary="get_testcases ok",
            operation_id="op-query-only",
            structured_result={"status": "succeeded"},
            evidence={"operation_id": "op-query-only"},
        )
        AgentStep.objects.create(
            task=task,
            step_number=2,
            step_id="assert_1",
            stage_id="assert_and_deliver",
            status="succeeded",
            tool_name="assert_task_postcondition",
            tool_output_summary="fr_lang_active passed",
            operation_id="op-assert-1",
            structured_result={
                "status": "succeeded",
                "ok": True,
                "output_ref": "shot://preview_fr.png",
            },
            evidence={
                "operation_id": "op-assert-1",
                "output_ref": "shot://preview_fr.png",
                "screenshot_path": "/tmp/preview_fr.png",
            },
        )
        return task

    def test_discovery_facts_upgrade_query_cases_to_observed(self):
        from orchestrator_integration.result_evidence_delivery import (
            CLAIM_OBSERVED,
            bind_criteria_to_evidence,
        )

        task = self._task()
        bindings = bind_criteria_to_evidence(task)
        by_stage = {b["stage_id"]: b for b in bindings}
        self.assertTrue(by_stage["query_cases"]["claim_ok"])
        self.assertEqual(by_stage["query_cases"]["claim_level"], CLAIM_OBSERVED)

    def test_gate_does_not_block_missing_evidence_on_query_claim(self):
        from orchestrator_integration.result_evidence_delivery import (
            gate_completion_on_evidence,
        )

        task = self._task()
        # 覆盖闸门：只执行了 1/20 时仍应是 coverage 而非假 missing_evidence
        gated = gate_completion_on_evidence(task, {"ok": True, "reasons": []})
        acc = gated.get("acceptance") or {}
        reasons = "；".join(acc.get("reasons") or [])
        self.assertNotIn("query_cases:check:0", reasons)
        self.assertNotIn("claim_insufficient:executed", reasons)
        codes = {
            str((b or {}).get("blocker_code") or "")
            for b in (acc.get("blockers") or [])
            if isinstance(b, dict)
        }
        self.assertNotIn("missing_evidence", codes)

    def test_single_case_query_claim_upgraded_allows_complete(self):
        from orchestrator_integration.result_evidence_delivery import (
            gate_completion_on_evidence,
        )

        task = self._task()
        facts = dict(task.facts or {})
        disc = dict(facts.get("discovery_evidence") or {})
        disc["list_case_ids"] = [608]
        disc["list_case_count_parsed"] = 1
        disc["executed_case_ids"] = [608]
        facts["discovery_evidence"] = disc
        task.facts = facts
        type(task).objects.filter(pk=task.pk).update(facts=facts)
        gated = gate_completion_on_evidence(task, {"ok": True, "reasons": []})
        acc = gated.get("acceptance") or {}
        reasons = "；".join(acc.get("reasons") or [])
        self.assertNotIn("claim_insufficient", reasons)
        self.assertNotIn("missing_evidence", reasons)
        self.assertTrue(gated.get("ok"), msg=f"reasons={reasons}")
