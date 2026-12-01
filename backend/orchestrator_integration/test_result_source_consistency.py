"""结果同源：模块总数不被截断；列表失败不因详情入账而 1/1；只读不报写入草稿。"""

from __future__ import annotations

import json

from django.test import SimpleTestCase


class ModuleCountNotTruncatedTests(SimpleTestCase):
    def test_compact_preserves_module_total(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            _enrich_discovery_structured_data,
            compact_skill_tool_output,
        )

        modules = [
            {
                "module_id": i,
                "module_name": f"模块名称很长用于撑满压缩阈值-{i:02d}-" + ("x" * 80),
            }
            for i in range(1, 26)
        ]
        raw = json.dumps(modules, ensure_ascii=False, indent=2)
        self.assertGreater(len(raw), 2500)
        enriched = _enrich_discovery_structured_data(raw)
        self.assertEqual(enriched.get("total"), 25)
        self.assertEqual(len(enriched.get("modules") or []), 25)
        compact = compact_skill_tool_output(raw)
        data = json.loads(compact)
        self.assertEqual(int(data.get("total")), 25)
        self.assertTrue(data.get("_compacted"))
        self.assertLessEqual(len(data.get("modules") or []), 8)

    def test_absorb_full_modules_keeps_total_20(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
        )

        modules = [
            {"module_id": i, "module_name": f"m{i}"} for i in range(1, 21)
        ]
        facts = absorb_discovery_into_facts(
            {
                "readonly_verify": True,
                "goal": "查询当前项目模块",
                "task_plan": {"nodes": [{"node_id": "query_modules"}]},
            },
            json.dumps(modules, ensure_ascii=False),
            skill_name="loca-stude",
            command="--action get_modules --project_id 1",
            stage_id="query_modules",
            tool_succeeded=True,
            operation_id="bedbbaa480764ec6",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertEqual(int(disc.get("module_list_total") or 0), 20)
        self.assertFalse(disc.get("modules_echo_truncated"))
        struct = facts.get("structured_results") or {}
        self.assertEqual(int(struct.get("module_count") or 0), 20)
        summary = summarize_discovery_evidence(facts)
        text = str((summary or {}).get("text") or summary or "")
        self.assertIn("20", text)
        self.assertNotRegex(text, r"模块共\s*5\s*个")

    def test_compact_preview_absorb_uses_authoritative_total(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        payload = {
            "modules": [
                {"module_id": i, "module_name": f"m{i}"} for i in range(1, 6)
            ],
            "total": 20,
            "_compacted": True,
            "_preview_count": 5,
            "_full_count": 20,
            "module_count": 20,
        }
        facts = absorb_discovery_into_facts(
            {
                "readonly_verify": True,
                "goal": "查询当前项目模块",
                "task_plan": {"nodes": [{"node_id": "query_modules"}]},
            },
            json.dumps(payload, ensure_ascii=False),
            skill_name="loca-stude",
            command="--action get_modules --project_id 1",
            stage_id="query_modules",
            tool_succeeded=True,
            operation_id="op-mod-20",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertEqual(int(disc.get("module_list_total") or 0), 20)
        self.assertFalse(disc.get("modules_echo_truncated"))


class ListDetailScopeAndAcceptanceTests(SimpleTestCase):
    def test_module_filter_list_plus_detail_is_two_checkpoints(self):
        from orchestrator_integration.intent_router import IntentDecision
        from orchestrator_integration.task_orchestrator.plan import (
            build_task_plan,
            classify_readonly_query_scope,
            infer_auth_scope,
        )

        msg = "查询模块 2 的用例列表并核对前三条详情"
        self.assertEqual(classify_readonly_query_scope(msg), "list_detail")
        plan = build_task_plan(
            msg,
            IntentDecision(intents=set(), primary="qa", reason="t"),
            auth_scope=infer_auth_scope(msg),
        )
        self.assertEqual(
            [n.node_id for n in plan.nodes],
            ["query_case_list", "query_case_detail"],
        )

    def test_required_detail_count_three(self):
        from orchestrator_integration.execute_flow_guard import (
            required_detail_count_from_goal,
            sync_structured_results,
        )

        self.assertEqual(
            required_detail_count_from_goal("核对前三条详情"), 3
        )
        facts = {
            "goal": "查询模块2用例列表并核对前三条详情",
            "readonly_verify": True,
            "task_plan": {
                "nodes": [
                    {"node_id": "query_case_list"},
                    {"node_id": "query_case_detail"},
                ]
            },
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [80, 79, 78, 77, 40],
                "list_operation_id": "list-op",
                "detail_reads": [80],
                "detail_operation_ids": ["d1"],
                "detail_fields": {"complete": True, "has_steps": True, "has_expected": True},
            },
        }
        out = sync_structured_results(facts)
        struct = out.get("structured_results") or {}
        self.assertEqual(int(struct.get("required_detail_count") or 0), 3)
        self.assertFalse(struct.get("checkpoint_all_passed"))
        self.assertIn("query_case_detail", struct.get("checkpoint_missing_evidence") or [])

    def test_list_failed_not_passed_by_detail(self):
        from orchestrator_integration.execute_flow_guard import (
            sync_structured_results,
            update_checkpoint_evidence,
        )

        facts = {
            "goal": "查询模块2用例列表并核对前三条详情",
            "readonly_verify": True,
            "task_plan": {
                "nodes": [
                    {"node_id": "query_case_list"},
                    {"node_id": "query_case_detail"},
                ]
            },
            "discovery_evidence": {
                "list_query_failed": True,
                "list_query_ok": False,
                "detail_reads": [78],
                "detail_operation_ids": ["670716b3574043f6"],
                "detail_fields": {"complete": True},
            },
            "checkpoint_evidence": {
                "query_case_list": {
                    "status": "failed",
                    "reason": "list_query_failed",
                    "evidence": {},
                }
            },
        }
        # 试图用详情成功把列表改成 passed —— 应被拒绝
        facts = update_checkpoint_evidence(
            facts,
            stage_id="query_case_list",
            status="passed",
            evidence={"operation_id": "fake"},
            reason="detail_side_effect",
        )
        self.assertEqual(
            (facts.get("checkpoint_evidence") or {})
            .get("query_case_list", {})
            .get("status"),
            "failed",
        )
        out = sync_structured_results(facts)
        struct = out.get("structured_results") or {}
        self.assertFalse(struct.get("checkpoint_all_passed"))
        self.assertIn("query_case_list", struct.get("checkpoint_missing_evidence") or [])
        # 期望两检查点，不得塌成 1/1
        self.assertEqual(int(struct.get("checkpoint_total") or 0), 2)
        self.assertLess(
            int(struct.get("checkpoint_passed") or 0),
            int(struct.get("checkpoint_total") or 0),
        )


class ReadonlyNotWriteDraftTests(SimpleTestCase):
    def test_platform_write_misroute_uses_readonly_reasons(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        facts = {
            "readonly_verify": True,
            "goal": "查询模块2用例列表",
            "task_plan": {
                "nodes": [
                    {"node_id": "query_case_list"},
                    {"node_id": "query_case_detail"},
                ]
            },
            "discovery_evidence": {
                "list_query_failed": True,
                "list_query_ok": False,
            },
            "structured_results": {
                "checkpoint_all_passed": False,
                "checkpoint_expected": ["query_case_list", "query_case_detail"],
                "list_query_failed": True,
            },
        }
        verdict = evaluate_post_condition(
            post_condition="x",
            tool_results=['{"status":"failed","error":"x"}'],
            playbook_id="platform_write",
            auth_scope={"readonly_verify": True},
            facts=facts,
        )
        reasons = "；".join(str(r) for r in (verdict.get("reasons") or []))
        self.assertNotIn("写入草稿", reasons)
        self.assertNotIn("写入路径", reasons)
        self.assertTrue(
            "只读验收" in reasons or verdict.get("ok") is False,
            verdict,
        )
