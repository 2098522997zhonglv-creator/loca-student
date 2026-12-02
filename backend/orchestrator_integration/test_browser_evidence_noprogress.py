"""浏览器只读 FINAL_URL/TITLE/ROWS 入账，避免无证据进展墙钟误杀。"""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone


class BrowserPageEvidenceAbsorbTests(SimpleTestCase):
    def test_final_url_title_rows_advance_signature(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )
        from orchestrator_integration.execution_loop_control import (
            evidence_progress_signature,
        )
        from orchestrator_integration.goal_artifacts import is_admin_url

        blob1 = (
            "FINAL_URL: https://mc-test-svg-cut-1110.local.bomiv.com/"
            "_site_admin666abcd/index.php\n"
            "TITLE: MC Admin Login\n"
        )
        facts = absorb_discovery_into_facts(
            {"goal": "查前台地址", "readonly_verify": True},
            blob1,
            skill_name="playwright-skill",
            command="await page.goto('https://mc-test...'); console.log('FINAL_URL')",
            tool_succeeded=True,
            operation_id="nav-1",
        )
        disc = facts.get("discovery_evidence") or {}
        self.assertTrue(disc.get("page_observations"))
        self.assertIn("_site_admin", disc.get("last_page_url") or "")
        # 后台不得写入 entry_url
        self.assertTrue(is_admin_url(disc.get("last_page_url") or ""))
        self.assertFalse(str(facts.get("entry_url") or ""))

        sig1 = evidence_progress_signature(facts)

        blob2 = (
            "FINAL_URL: https://mc-test-svg-cut-1110.local.bomiv.com/"
            "_site_admin666abcd/goods/goods.php\n"
            "TITLE: Goods List\n"
            "ROWS: 12\n"
        )
        facts2 = absorb_discovery_into_facts(
            facts,
            blob2,
            skill_name="playwright-skill",
            command="await page.goto('.../goods/goods.php')",
            tool_succeeded=True,
            operation_id="nav-2",
        )
        sig2 = evidence_progress_signature(facts2)
        self.assertNotEqual(sig1, sig2)
        self.assertEqual((facts2.get("discovery_evidence") or {}).get("last_page_rows"), 12)

    def test_spoken_url_key_and_admin_detection(self):
        from orchestrator_integration.goal_artifacts import (
            extract_target_url_key,
            is_admin_url,
            is_product_frontend_lookup_goal,
        )

        goal = (
            "Personalized-Oil-Painting-Style-Photo-Rechargeable-Dimmable-"
            "Touch-Control-LED-Night-Light-with-Name-and-Year-Engagement-"
            "Wedding-Gift-for-Couple 这是mc站点的urlkey 给我对应 "
            "mc-test-svg-cut-1110.local.bomiv.com 这个分支的这个商品的前站地址"
        )
        self.assertTrue(is_product_frontend_lookup_goal(goal))
        key = extract_target_url_key(goal)
        self.assertTrue(key.startswith("Personalized-Oil-Painting"))
        self.assertTrue(
            is_admin_url(
                "https://mc-test-svg-cut-1110.local.bomiv.com/_site_admin666abcd/goods/goods.php"
            )
        )
        self.assertFalse(
            is_admin_url(
                "https://mc-test-svg-cut-1110-web.local.bomiv.com/"
                "Personalized-Oil-Painting-Style-Photo"
            )
        )


class BrowserEvidenceResetsWatchdogTests(TestCase):
    def test_page_evidence_prevents_wall_clock_block(self):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )
        from orchestrator_integration.execution_loop_control import (
            NO_PROGRESS_WALL_SECONDS,
            evidence_progress_signature,
            note_tool_outcome,
        )
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        user = User.objects.create_user(username="br_ev_1", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id="br-ev-sess", title="br"
        )
        task = AgentTask.objects.create(
            session=chat,
            user=user,
            public_task_id="brev0001",
            goal="查询商品前台地址",
            status="running",
            current_stage="fetch_conditions",
            facts={"readonly_verify": True, "goal": "查询商品前台地址"},
            budget={
                "max_tool_actions": 80,
                "used_tool_actions": 3,
                "expected_business_steps": 2,
                "completed_business_steps": 0,
            },
        )
        # 基线
        note_tool_outcome(
            task,
            skill_name="playwright-skill",
            command="await page.goto('https://x.example/_site_admin/login')",
            status="succeeded",
            summary="FINAL_URL: https://x.example/_site_admin/login\nTITLE: Login",
            operation_id="b0",
        )
        task.refresh_from_db()
        facts = absorb_discovery_into_facts(
            dict(task.facts or {}),
            "FINAL_URL: https://x.example/_site_admin/login\nTITLE: Login",
            skill_name="playwright-skill",
            command="await page.goto('https://x.example/_site_admin/login')",
            tool_succeeded=True,
            operation_id="b0",
        )
        facts["last_evidence_signature"] = evidence_progress_signature(facts)
        facts["last_evidence_progress_at"] = (
            timezone.now() - timedelta(seconds=NO_PROGRESS_WALL_SECONDS + 5)
        ).isoformat()
        facts["tools_since_evidence_progress"] = 1
        task.facts = facts
        task.save(update_fields=["facts"])

        # 新页态入账后再 note → 签名变化，不得墙钟阻塞
        facts2 = absorb_discovery_into_facts(
            dict(task.facts or {}),
            "FINAL_URL: https://x.example/_site_admin/goods/goods.php\n"
            "TITLE: Goods\nROWS: 5\n",
            skill_name="playwright-skill",
            command="await page.goto('https://x.example/_site_admin/goods/goods.php')",
            tool_succeeded=True,
            operation_id="b1",
        )
        task.facts = facts2
        task.save(update_fields=["facts"])
        out = note_tool_outcome(
            task,
            skill_name="playwright-skill",
            command="await page.goto('https://x.example/_site_admin/goods/goods.php')",
            status="succeeded",
            summary="FINAL_URL goods ROWS:5",
            operation_id="b1",
        )
        self.assertFalse(out.get("block"), out)
