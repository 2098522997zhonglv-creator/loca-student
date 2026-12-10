"""platform_write：落库成功计入业务验收，禁止成功文案被失败条覆盖。"""

from __future__ import annotations

import os
import tempfile
import unittest
from types import SimpleNamespace


class PlatformWriteAcceptTests(unittest.TestCase):
    def test_reconcile_clears_list_truncation_checkpoint(self):
        from orchestrator_integration.execute_flow_guard import (
            reconcile_platform_write_progress,
        )

        facts = {
            "playbook_id": "platform_write",
            "platform_write_ops": [
                {
                    "command": "add_testcase",
                    "summary": "保存成功",
                    "operation_id": "op-write-1",
                }
            ]
            * 9,
            "single_step_checkpoint": "query_case_list",
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [str(i) for i in range(20)],
                "list_operation_id": "list-op",
                "list_echo_truncated": True,
            },
            "checkpoint_evidence": {
                "query_case_list": {"status": "pending", "evidence": {}},
            },
            "task_plan": {
                "nodes": [
                    {"node_id": "query_case_list"},
                    {"node_id": "kb_rules"},
                ]
            },
        }
        out = reconcile_platform_write_progress(facts)
        self.assertEqual(out.get("single_step_checkpoint"), "platform_write")
        self.assertTrue(out.get("platform_write_complete"))
        struct = out.get("structured_results") or {}
        self.assertEqual(struct.get("checkpoint_total"), 1)
        self.assertEqual(struct.get("checkpoint_passed"), 1)
        self.assertTrue(struct.get("checkpoint_all_passed"))
        self.assertEqual(struct.get("checkpoint_missing_evidence"), [])
        ck = (out.get("checkpoint_evidence") or {}).get("platform_write") or {}
        self.assertEqual(ck.get("status"), "passed")

    def test_incomplete_checkpoints_complete_after_writes(self):
        from orchestrator_integration.task_state_closure import incomplete_checkpoints

        task = SimpleNamespace(
            budget={
                "completed_business_steps": 0,
                "expected_business_steps": 1,
                "used_tool_actions": 20,
                "max_tool_actions": 20,
            },
            stage_plan=[{"stage_id": "single"}],
            facts={
                "playbook_id": "platform_write",
                "platform_write_ops": [
                    {
                        "command": "add_testcase",
                        "summary": '{"message":"保存成功"}',
                        "operation_id": f"op-{i}",
                    }
                    for i in range(9)
                ],
                "single_step_checkpoint": "query_case_list",
                "discovery_evidence": {
                    "list_echo_truncated": True,
                    "list_query_ok": True,
                    "list_case_ids": ["1"],
                    "list_operation_id": "x",
                },
                "checkpoint_evidence": {
                    "query_case_list": {"status": "pending", "evidence": {}},
                },
            },
            status="running",
        )
        chk = incomplete_checkpoints(task)
        self.assertFalse(chk["incomplete"], chk)
        self.assertEqual(chk.get("checkpoint_passed"), 1)
        self.assertEqual(chk.get("checkpoint_total"), 1)
        self.assertTrue(chk.get("checkpoint_all_passed"))

    def test_postcondition_save_success_not_weak_rejected(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        tool_blob = (
            '进度\n已完成（本轮确认写入, 9/9 成功）\n'
            '{"message":"保存成功","testcase":{"id":668}}\n'
            '{"status":"succeeded","ok":true}\n'
        )
        acc = evaluate_post_condition(
            post_condition="write",
            tool_results=[tool_blob],
            playbook_id="platform_write",
            facts={
                "platform_write_ops": [
                    {
                        "command": "add_testcase",
                        "summary": "保存成功",
                        "operation_id": "batch-1",
                    }
                ]
                * 9,
                "platform_write_complete": True,
                "structured_results": {
                    "checkpoint_all_passed": True,
                    "checkpoint_passed": 1,
                    "checkpoint_total": 1,
                },
            },
        )
        self.assertTrue(acc["ok"], acc.get("reasons"))
        self.assertTrue(acc.get("platform_write_ok"))

    def test_missing_steps_file_guard(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            materialize_inline_json_flags,
            missing_steps_file_refs,
            steps_file_guard_error,
        )

        with tempfile.TemporaryDirectory() as tmp:
            phantom = (
                'python loca_stude_tools.py --action add_testcase '
                '--steps_file steps_chk_e01.json'
            )
            self.assertEqual(
                missing_steps_file_refs(phantom, tmp),
                ["steps_chk_e01.json"],
            )
            err = steps_file_guard_error(phantom, tmp)
            self.assertIn("不存在的 steps_file", err)
            self.assertIn("内联", err)

            inline = (
                "python x.py --action add_testcase "
                "--steps '[{\"step_number\":1,\"description\":\"a\","
                "\"expected_result\":\"b\"}]'"
            )
            rewritten = materialize_inline_json_flags(inline, tmp)
            self.assertIn("--steps_file", rewritten)
            self.assertFalse(missing_steps_file_refs(rewritten, tmp))
            self.assertEqual(steps_file_guard_error(rewritten, tmp), "")

    def test_platform_write_budget_scales_with_batch(self):
        from orchestrator_integration.task_orchestrator.budget_presets import (
            PLAN_KIND_PLATFORM,
            build_layer_budget_preset,
            count_platform_write_batch,
        )

        self.assertEqual(
            count_platform_write_batch("缺 30 条；其中 9 条确认写入，另外30条也统一写入"),
            30,
        )
        bp = build_layer_budget_preset(
            plan_kind=PLAN_KIND_PLATFORM,
            message="缺 30 条；另外30条也统一写入",
        )
        # 40 + 29*1 + 24 + 16 = 109
        self.assertGreaterEqual(bp.total_tool_actions(), 80)


if __name__ == "__main__":
    unittest.main()
