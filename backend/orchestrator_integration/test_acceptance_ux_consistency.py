"""验收 UX 一致性：single 检查点口径、写入失败判定、证据门禁对齐业务进度。"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase
from langgraph_integration.models import ChatSession


class AcceptanceUxConsistencyTests(TestCase):
    def _task(self, **kwargs):
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"ux_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"ux-sess-{n}", title="ux"
        )
        defaults = dict(
            session=chat,
            user=user,
            public_task_id=f"ux{n:08d}",
            goal="把商品中心测试文档写入知识库",
            status="running",
            current_stage="single",
            stage_plan=[
                {
                    "stage_id": "single",
                    "goal": "完成本轮用户目标",
                    "acceptance": "完成用户目标且无越权",
                    "completion_checks": ["完成用户目标且无越权"],
                }
            ],
            budget={
                "expected_business_steps": 0,
                "completed_business_steps": 0,
                "used_tool_actions": 5,
                "max_tool_actions": 80,
            },
            facts={
                "task_plan": {
                    "nodes": [
                        {
                            "node_id": "single",
                            "completion_checks": ["完成用户目标且无越权"],
                        }
                    ]
                }
            },
        )
        defaults.update(kwargs)
        return AgentTask.objects.create(**defaults)

    def test_single_plan_does_not_invent_missing_evidence_checkpoint(self):
        from orchestrator_integration.result_evidence_delivery import (
            gate_completion_on_evidence,
            list_acceptance_criteria,
        )
        from orchestrator_integration.task_execution_config import (
            expected_business_steps_from_plan,
        )
        from orchestrator_integration.task_state_closure import public_progress_view

        task = self._task()
        expected = expected_business_steps_from_plan(task.stage_plan)
        criteria = list_acceptance_criteria(task)
        gated = gate_completion_on_evidence(task, {"ok": True, "reasons": []})
        view = public_progress_view(task)
        reasons = "；".join((gated.get("acceptance") or {}).get("reasons") or [])

        self.assertEqual(expected, 0)
        self.assertEqual(criteria, [])
        self.assertEqual(view["business_progress"]["text"], "0/-")
        self.assertNotIn("single:check:0", reasons)
        self.assertNotIn("missing_evidence", reasons)
        # 无业务检查点时，证据门禁不得仅因 single 占位条件翻失败
        self.assertTrue(gated.get("ok"))

    def test_business_persist_stage_still_requires_evidence(self):
        from orchestrator_integration.result_evidence_delivery import (
            list_acceptance_criteria,
        )

        task = self._task(
            current_stage="persist",
            stage_plan=[
                {
                    "stage_id": "persist",
                    "acceptance": "实体 ID 回读成功",
                    "completion_checks": ["实体 ID 回读成功"],
                }
            ],
            budget={
                "expected_business_steps": 1,
                "completed_business_steps": 0,
                "used_tool_actions": 2,
                "max_tool_actions": 80,
            },
            facts={},
        )
        criteria = list_acceptance_criteria(task)
        self.assertEqual(len(criteria), 1)
        self.assertEqual(criteria[0]["stage_id"], "persist")

    def test_fetch_conditions_scaffold_does_not_invent_missing_evidence(self):
        """编排脚手架 fetch_conditions/verify_deliver 不得冒充验收缺口。"""
        from orchestrator_integration.result_evidence_delivery import (
            gate_completion_on_evidence,
            list_acceptance_criteria,
        )

        task = self._task(
            current_stage="verify_deliver",
            stage_plan=[
                {
                    "stage_id": "fetch_conditions",
                    "completion_checks": ["取得入口与环境"],
                },
                {
                    "stage_id": "query_case_list",
                    "completion_checks": [
                        {
                            "criterion_id": "list1",
                            "description": "用例列表可追溯",
                            "required_claim": "observed",
                        }
                    ],
                },
                {
                    "stage_id": "verify_deliver",
                    "completion_checks": ["目标对象与证据齐全"],
                },
            ],
            budget={
                "expected_business_steps": 1,
                "completed_business_steps": 1,
                "used_tool_actions": 11,
                "max_tool_actions": 76,
            },
            facts={
                "task_plan": {
                    "nodes": [
                        {
                            "node_id": "fetch_conditions",
                            "completion_checks": ["取得入口与环境"],
                        },
                        {
                            "node_id": "query_case_list",
                            "completion_checks": [
                                {
                                    "criterion_id": "list1",
                                    "description": "用例列表可追溯",
                                    "required_claim": "observed",
                                }
                            ],
                        },
                        {
                            "node_id": "verify_deliver",
                            "completion_checks": ["目标对象与证据齐全"],
                        },
                    ]
                },
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [603, 602],
                    "list_operation_id": "5efedf04a0a84b41",
                    "detail_reads": [603],
                    "detail_operation_ids": ["cd8e74700bbc48f0"],
                },
                "structured_results": {
                    "checkpoint_all_passed": True,
                    "checkpoint_passed": 1,
                    "checkpoint_total": 1,
                    "checkpoint_missing_evidence": [],
                    "list_query_ok": True,
                    "case_ids": [603],
                    "detail_reads": [603],
                },
                "checkpoint_evidence": {
                    "query_case_list": {
                        "status": "passed",
                        "evidence": {
                            "list_operation_id": "5efedf04a0a84b41",
                            "ids": [603],
                        },
                    }
                },
            },
        )
        from orchestrator_integration.models import AgentStep

        AgentStep.objects.create(
            task=task,
            step_number=1,
            step_id="s-list",
            stage_id="query_case_list",
            status="succeeded",
            tool_name="loca-stude",
            tool_output_summary="get_testcases total=20",
            operation_id="5efedf04a0a84b41",
            structured_result={
                "status": "succeeded",
                "operation_id": "5efedf04a0a84b41",
                "data": {"total": 20, "cases": [{"case_id": 603}]},
            },
            evidence={"operation_id": "5efedf04a0a84b41"},
        )

        criteria = list_acceptance_criteria(task)
        stage_ids = {c["stage_id"] for c in criteria}
        self.assertNotIn("fetch_conditions", stage_ids)
        self.assertNotIn("verify_deliver", stage_ids)
        self.assertIn("query_case_list", stage_ids)
        self.assertFalse(
            any(str(c.get("criterion_id") or "").startswith("fetch_conditions") for c in criteria)
        )

        gated = gate_completion_on_evidence(task, {"ok": True, "reasons": []})
        reasons = "；".join((gated.get("acceptance") or {}).get("reasons") or [])
        self.assertNotIn("fetch_conditions:check:0", reasons)
        self.assertNotIn("claim_insufficient", reasons)
        self.assertTrue(gated.get("ok"), msg=f"reasons={reasons}")

    def test_platform_write_bare_error_word_is_not_write_path_failure(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        # 检索旁白含 error，但未见写入动作 → 不得冒充「写入路径异常」
        acc = evaluate_post_condition(
            post_condition="write",
            tool_results=[
                "knowledge_search: found docs; note: previous error was ignored",
                "read_skill_content: loca-stude SKILL.md loaded",
            ],
            playbook_id="platform_write",
        )
        self.assertTrue(
            acc["ok"],
            msg=f"unexpected block reasons={acc.get('reasons')}",
        )
        self.assertFalse(
            any("写入路径异常" in str(r) for r in (acc.get("reasons") or []))
        )

    def test_platform_write_structured_fail_without_write_attempt_is_soft(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        acc = evaluate_post_condition(
            post_condition="write",
            tool_results=['{"status":"failed","message":"skill inactive"}'],
            playbook_id="platform_write",
        )
        self.assertFalse(acc["ok"])
        reasons = acc.get("reasons") or []
        self.assertTrue(any("未产生可确认的写入草稿" in str(r) for r in reasons))
        self.assertFalse(any("写入路径异常且无确认草稿" in str(r) for r in reasons))

    def test_platform_write_real_write_failure_keeps_hard_reason(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        acc = evaluate_post_condition(
            post_condition="write",
            tool_results=[
                'execute_skill_script --action write_doc {"status":"failed","ok":false}'
            ],
            playbook_id="platform_write",
        )
        self.assertFalse(acc["ok"])
        self.assertTrue(
            any("写入路径异常且无确认草稿" in str(r) for r in (acc.get("reasons") or []))
        )

    def test_platform_write_draft_confirm_still_passes(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        acc = evaluate_post_condition(
            post_condition="write",
            tool_results=[
                '{"status":"needs_confirmation","draft":{"title":"商品中心测试文档"}}'
            ],
            playbook_id="platform_write",
        )
        self.assertTrue(acc["ok"])

    def test_stale_evidence_gate_does_not_contradict_passed_checkpoints(self):
        """检查点已 1/1 通过时，粘滞 evidence_gate 不得再当进度卡标题。"""
        from orchestrator_integration.execution_loop_control import (
            attempt_blocker_recovery,
            evidence_gate_blocker_is_stale,
        )
        from orchestrator_integration.task_state_closure import public_progress_view

        task = self._task(
            status="running",
            current_stage="query_case_list",
            stage_plan=[
                {
                    "stage_id": "query_case_list",
                    "completion_checks": [
                        {
                            "criterion_id": "list1",
                            "description": "用例列表可追溯",
                            "required_claim": "observed",
                        }
                    ],
                }
            ],
            budget={
                "expected_business_steps": 1,
                "completed_business_steps": 1,
                "used_tool_actions": 80,
                "max_tool_actions": 144,
            },
            facts={
                "business_check_status": "passed",
                "unique_blocker": {
                    "blocker_code": "evidence_gate_failed",
                    "wait_kind": "evidence_gate_failed",
                    "reasons": ["证据门禁未通过"],
                },
                "halt_agent_loop": True,
                "completed_stage_ids": ["query_case_list"],
                "discovery_evidence": {
                    "list_query_ok": True,
                    "list_case_ids": [264370],
                    "list_operation_id": "op-list-264370",
                    "screenshot_paths": [
                        {"path": "preview.png", "exists": True, "bytes": 12}
                    ],
                },
                "structured_results": {
                    "list_query_ok": True,
                    "case_ids": [264370],
                    "list_operation_id": "op-list-264370",
                    "checkpoint_all_passed": True,
                    "checkpoint_passed": 1,
                    "checkpoint_total": 1,
                    "checkpoint_expected": ["query_case_list"],
                    "checkpoint_missing_evidence": [],
                    "screenshot_confirmed": 1,
                },
                "checkpoint_evidence": {
                    "query_case_list": {
                        "status": "passed",
                        "evidence": {
                            "list_operation_id": "op-list-264370",
                            "ids": [264370],
                            "operation_id": "op-list-264370",
                        },
                    }
                },
                "task_plan": {
                    "nodes": [
                        {
                            "node_id": "query_case_list",
                            "completion_checks": [
                                {
                                    "criterion_id": "list1",
                                    "description": "用例列表可追溯",
                                    "required_claim": "observed",
                                }
                            ],
                        }
                    ]
                },
            },
        )
        self.assertTrue(evidence_gate_blocker_is_stale(task))
        view = public_progress_view(task)
        self.assertNotEqual(view.get("wait_label"), "证据门禁未通过")
        self.assertNotEqual(view.get("wait_kind"), "evidence_gate_failed")
        self.assertEqual(view.get("label"), "执行中")
        self.assertIn("通过1", str((view.get("evidence_summary") or {}).get("text") or ""))
        self.assertNotIn(
            "未全通过",
            str((view.get("evidence_summary") or {}).get("text") or ""),
        )

        recovered = attempt_blocker_recovery(task)
        task.refresh_from_db()
        self.assertTrue(recovered.get("ok"), recovered)
        self.assertIn(recovered.get("action"), {"cleared_stall", "advanced"})
        self.assertFalse(dict(task.facts or {}).get("unique_blocker"))
        self.assertEqual(task.status, "running")
