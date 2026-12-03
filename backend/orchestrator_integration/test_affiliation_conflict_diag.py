"""父子模块口径、模块总数/采样数、只读截图不阻塞。"""

from __future__ import annotations

from django.test import SimpleTestCase


class ParentDescendantNotHardConflictTests(SimpleTestCase):
    def test_parent_list_child_detail_is_soft_not_conflict(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            detect_affiliation_conflict,
        )

        facts = {
            "readonly_verify": True,
            "query_context": {"module_id": 2, "project_id": 1},
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [80, 81],
                "list_operation_id": "050fd25dfb6f4ebf",
                "first_case_id": 80,
            },
        }
        detail = (
            '{"case_id":80,"module_id":33,"project_id":1,'
            '"name":"MC站点专员","steps":[{"n":1}],'
            '"expected_result":"按权限过滤"}'
        )
        conflict = detect_affiliation_conflict(
            facts,
            detail,
            command="--action get_testcase_detail --project_id 1 --case_id 80",
        )
        self.assertTrue(conflict and conflict.get("soft"))
        self.assertFalse(conflict.get("conflicts"))

        facts2 = absorb_discovery_into_facts(
            facts,
            detail,
            skill_name="loca-stude",
            command="--action get_testcase_detail --project_id 1 --case_id 80",
            tool_succeeded=True,
            operation_id="d69150527ba343f2",
        )
        self.assertFalse(facts2.get("data_conflict"))
        disc = facts2.get("discovery_evidence") or {}
        self.assertTrue(disc.get("scope_includes_descendants"))
        self.assertIn(80, disc.get("detail_reads") or [])
        self.assertIn("d69150527ba343f2", disc.get("detail_operation_ids") or [])
        aff = disc.get("detail_affiliation") or {}
        self.assertEqual(aff.get("module_id"), 33)
        self.assertEqual(aff.get("query_module_id"), 2)

    def test_list_declaration_mismatch_is_hard_conflict(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        facts = {
            "readonly_verify": True,
            "query_context": {
                "module_id": 2,
                "project_id": 1,
                "case_module_map": {"80": 2},
            },
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [80],
                "list_operation_id": "list-op",
            },
        }
        facts2 = absorb_discovery_into_facts(
            facts,
            '{"case_id":80,"module_id":33,"project_id":1,"steps":[],"expected_result":"x"}',
            command="--action get_testcase_detail --case_id 80",
            tool_succeeded=True,
            operation_id="detail-op",
        )
        self.assertFalse(facts2.get("data_conflict"))
        skipped = (facts2.get("discovery_evidence") or {}).get("skipped_cases") or []
        self.assertTrue(skipped)
        self.assertEqual(skipped[-1].get("case_id"), 80)
        # 成功列表不得被改写成失败，任务也不因单条冲突熔断
        disc = facts2.get("discovery_evidence") or {}
        self.assertTrue(disc.get("list_query_ok"))
        self.assertFalse(disc.get("list_query_failed"))

    def test_descendant_module_is_not_data_conflict(self):
        from unittest.mock import MagicMock, patch

        from orchestrator_integration.execute_flow_guard import (
            detect_affiliation_conflict,
        )

        root = MagicMock()
        root.pk = 35
        root.get_all_descendant_ids.return_value = [35, 39]
        child = MagicMock()
        child.pk = 39
        child.parent = root

        def _filter(pk=None):
            qs = MagicMock()
            if pk == 35:
                qs.first.return_value = root
                qs.select_related.return_value.first.return_value = root
            else:
                qs.first.return_value = child
                qs.select_related.return_value.first.return_value = child
            return qs

        facts = {
            "query_context": {
                "module_id": 35,
                "project_id": 1,
                "case_module_map": {"596": 35},
            },
            "discovery_evidence": {
                "list_query_ok": True,
                "list_case_ids": [596, 584, 613],
            },
        }
        with patch(
            "testcases.models.TestCaseModule.objects"
        ) as objects:
            objects.filter.side_effect = _filter
            conflict = detect_affiliation_conflict(
                facts,
                '{"case_id":596,"module_id":39,"project_id":1}',
                command="--action get_testcase_detail --case_id 596",
            )
        self.assertTrue(conflict.get("soft"), conflict)
        self.assertFalse(conflict.get("conflicts"))


class ModuleTotalVsSampledTests(SimpleTestCase):
    def test_module_total_from_payload_not_sampled_ids(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
            summarize_discovery_evidence,
        )

        # total=20 但正文只列出 5 个 module_id
        blob = (
            '{"total":20,"modules":['
            + ",".join(
                f'{{"module_id":{i},"name":"m{i}"}}' for i in range(1, 6)
            )
            + "]}"
        )
        facts = absorb_discovery_into_facts(
            {"readonly_verify": True},
            blob,
            command="--action get_modules --project_id 1",
            tool_succeeded=True,
            operation_id="70176628714349c2",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertEqual(disc.get("module_list_total"), 20)
        self.assertEqual(disc.get("module_list_sampled"), 5)
        struct = facts.get("structured_results") or {}
        self.assertEqual(struct.get("module_count"), 20)
        summary = summarize_discovery_evidence(facts)
        self.assertIn("模块共 20 个", summary["text"])
        self.assertIn("已采样展示 5", summary["text"])


class ReadonlyScreenshotNotBlockingTests(SimpleTestCase):
    def test_readonly_summary_hides_unconfirmed_screenshots(self):
        from orchestrator_integration.execute_flow_guard import (
            summarize_discovery_evidence,
        )

        facts = {
            "readonly_verify": True,
            "discovery_evidence": {
                "module_list_total": 20,
                "module_list_count": 20,
                "modules_operation_id": "m-op",
                "list_query_ok": True,
                "list_case_ids": [80],
                "list_operation_id": "l-op",
                "screenshot_paths": [
                    {"path": "a.png", "exists": False},
                    {"path": "b.png", "exists": False},
                    {"path": "c.png", "exists": False},
                    {"path": "d.png", "exists": False},
                ],
            },
        }
        text = summarize_discovery_evidence(facts)["text"]
        self.assertNotIn("截图引用", text)
        self.assertIn("模块共 20", text)
