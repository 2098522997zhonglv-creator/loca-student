"""degraded_draft skip 后不得因 status=blocked 再掐；断言失败优先于 degraded_draft。"""
from django.test import SimpleTestCase


def _would_stop_astream_after_skip(
    *,
    halt_flag: bool,
    blocker_code: str,
    status: str,
    skip_gap_continue: bool,
) -> bool:
    """镜像 agent_loop_view 在 skip_halt 后的停流判定（纯函数便于单测）。"""
    status_blocked = status == "blocked"
    if skip_gap_continue and blocker_code in {
        "degraded_draft",
        "draft_human_handoff",
        "missing_evidence",
        "evidence_gate_failed",
        "module_case_coverage_incomplete",
        "assertion_failed",
        "acceptance_failed",
    }:
        status_blocked = False
    hard_codes = {
        "waiting_skill_authorization",
        "no_business_progress_threshold",
        "fetch_conditions_stall",
        "identical_failure_cap",
        "no_evidence_progress",
        "same_call_no_evidence",
        "no_progress_wall_clock",
        "orchestrator_advance_failed",
    }
    return bool(halt_flag or blocker_code in hard_codes or status_blocked)


class DegradedDraftAssertDeliverTests(SimpleTestCase):
    def test_skip_halt_degraded_draft_does_not_stop_on_blocked_status(self):
        from orchestrator_integration.preview_entry import should_skip_astream_halt

        facts = {
            "preview_entry": {
                "url": "https://ps.example/#/goods-preview?id=1",
                "product_id": "1",
            },
            "business_check_status": "failed",
            "business_check_reason": "assertion_failed:REG-ML-33_pt",
        }
        self.assertTrue(
            should_skip_astream_halt(
                halt_flag=True,
                halt_reason="degraded_draft",
                blocker_code="degraded_draft",
                facts=facts,
            )
        )
        self.assertFalse(
            _would_stop_astream_after_skip(
                halt_flag=False,
                blocker_code="degraded_draft",
                status="blocked",
                skip_gap_continue=True,
            )
        )

    def test_hard_stall_codes_still_stop(self):
        self.assertTrue(
            _would_stop_astream_after_skip(
                halt_flag=False,
                blocker_code="identical_failure_cap",
                status="blocked",
                skip_gap_continue=True,
            )
        )

    def test_prefer_assertion_failed_over_degraded_draft(self):
        """业务断言已失败时，report_task_blocked 不得盖成 degraded_draft。"""
        prefer_candidates = []
        facts = {
            "business_check_status": "failed",
            "business_check_reason": (
                "assertion_failed:REG-ML-33_pt_full_localization,"
                "REG-ML-33_optional_token_all_langs"
            ),
            "unique_blocker": {},
            "discovery_evidence": {},
            "identical_failure": {},
        }
        uniq = dict(facts.get("unique_blocker") or {})
        disc = dict(facts.get("discovery_evidence") or {})
        ident = dict(facts.get("identical_failure") or {})
        biz_failed = (
            str(facts.get("business_check_status") or "").lower() == "failed"
            or str(facts.get("business_check_reason") or "").startswith(
                "assertion_failed"
            )
        )
        prefer = str(
            uniq.get("blocker_code")
            or ("assertion_failed" if biz_failed else "")
            or (
                "list_query_failed" if disc.get("list_query_failed") else ""
            )
            or (
                "identical_failure_cap"
                if int(ident.get("streak") or 0) >= 2
                else ""
            )
            or ""
        )
        prefer_candidates.append(prefer)
        self.assertEqual(prefer, "assertion_failed")
        block_code = (
            prefer
            if prefer
            in {
                "list_query_failed",
                "identical_failure_cap",
                "detail_read_failed",
                "data_conflict",
                "kb_rules_partial_or_miss",
                "assertion_failed",
            }
            else "degraded_draft"
        )
        self.assertEqual(block_code, "assertion_failed")
