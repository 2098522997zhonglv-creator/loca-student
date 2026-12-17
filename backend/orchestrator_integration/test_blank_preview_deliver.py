"""预览空页证据催交付，勿再 assert_task_postcondition 期望成功。"""
from django.test import SimpleTestCase


class BlankPreviewDeliverTests(SimpleTestCase):
    def test_blank_std_txt_gets_deliver_notice(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            _blank_preview_deliver_notice,
        )

        audit = {
            "stdout_excerpt": (
                "[PERSISTENT_SESSION] session_id=ml_reg_1112\n"
                "STD_BTNS []\n"
                'STD_TXT ""\n'
                '{"browser_observation":{"page_url":'
                '"https://ps.example/#/goods-preview?id=1&pageType=std_goods"}}'
            ),
            "screenshots": [
                {
                    "path": "18_std_goods_DE.png",
                    "exists": True,
                    "bytes": 4253,
                }
            ],
            "business_check_status": "pending",
        }
        note = _blank_preview_deliver_notice(
            audit,
            command="// 检查 std_goods 预览页\nconst p1 = pages().find(...std_goods)",
        )
        self.assertIn("为空", note)
        self.assertIn("blank_preview_empty", note)
        self.assertIn("report_task_blocked", note)
        self.assertIn("assert_task_postcondition", note)

    def test_non_empty_body_no_notice(self):
        from orchestrator_integration.builtin_tools.skill_tools import (
            _blank_preview_deliver_notice,
        )

        audit = {
            "stdout_excerpt": 'STD_BTNS ["加入购物车"]\nSTD_TXT "商品预览 标题"',
            "business_check_status": "pending",
        }
        self.assertEqual(
            _blank_preview_deliver_notice(
                audit, command="pageType=std_goods"
            ),
            "",
        )

    def test_postcondition_blank_preview_blocker(self):
        from orchestrator_integration.execution_policy import evaluate_post_condition

        verdict = evaluate_post_condition(
            post_condition="multilang preview",
            tool_results=[
                "SCRIPT_AUDIT skill=playwright-skill tool_call_success=True "
                "business_check_passed=None business_check_reason=exploring_no_assertion "
                "business_check_status=pending\n"
                "STD_BTNS []\n"
                'STD_TXT ""\n'
                "page_url=...#/goods-preview?id=264503&pageType=std_goods&lang=DE"
            ],
            playbook_id="task_orchestrator",
            facts={"business_check_status": "pending"},
        )
        self.assertFalse(verdict.get("ok"))
        codes = {
            str((b or {}).get("blocker_code") or "")
            for b in (verdict.get("blockers") or [])
            if isinstance(b, dict)
        }
        self.assertIn("blank_preview_empty", codes)
        self.assertTrue(
            any("空白" in str(r) for r in (verdict.get("reasons") or []))
        )
        self.assertIn("blank_preview_empty", str(verdict.get("recovery") or ""))
