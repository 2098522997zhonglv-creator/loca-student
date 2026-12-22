"""第三批：发布依据。核对仓库发布路径、验收版本记录和健康检查。不连线上。"""
from __future__ import annotations

import json
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings

from langgraph_integration.models import ChatSession, LLMConfig
from orchestrator_integration.agent_runtime import (
    apply_acceptance,
    quality_metrics,
    runtime_deploy_info,
    task_snapshot,
)
from orchestrator_integration.models import AgentTask
from orchestrator_integration.release_evidence import (
    collect_release_evidence,
    stamp_acceptance_release,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class ReleasePathRepoTests(TestCase):
    def test_deploy_workflow_runs_regression_and_does_not_ssh(self):
        text = (REPO_ROOT / ".github" / "workflows" / "deploy.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("scripts/run_release_regression.py", text)
        self.assertNotIn("appleboy/ssh-action", text)
        self.assertNotIn("pm2 restart", text)
        self.assertNotIn("app.js", text)
        self.assertNotIn("SSH_PRIVATE_KEY", text)
        self.assertNotIn("SERVER_HOST", text)

    def test_windows_update_runs_regression_before_stopping_healthy_service(self):
        update = (
            REPO_ROOT / "scripts" / "windows" / "Update-And-Restart.ps1"
        ).read_text(encoding="utf-8")
        common = (REPO_ROOT / "scripts" / "windows" / "_common.ps1").read_text(
            encoding="utf-8"
        )
        self.assertIn("Invoke-ReleaseRegression", update)
        self.assertIn("Wait-ServiceReady", update)
        regression_at = update.find("Invoke-ReleaseRegression")
        stop_at = update.find("Stop-KnowledgeCenter")
        self.assertGreater(regression_at, 0)
        self.assertGreater(stop_at, regression_at)
        self.assertIn("keeping current services", update)
        self.assertIn('"-m", "daphne"', common)
        self.assertIn("loca_stude_django.asgi:application", common)
        self.assertNotIn("pm2", common)
        self.assertNotIn("app.js", common)

    def test_start_scripts_record_their_environment(self):
        docs = (REPO_ROOT / "docs" / "RELEASE.md").read_text(encoding="utf-8")
        self.assertIn("Start-KnowledgeCenter", docs)
        self.assertIn("daphne", docs)
        self.assertIn("start_backend.sh", docs)
        self.assertIn("runserver", docs)
        self.assertIn("GitHub Actions", docs)
        linux = (REPO_ROOT / "scripts" / "start_backend.sh").read_text(encoding="utf-8")
        win_dev = (REPO_ROOT / "scripts" / "start_backend.ps1").read_text(
            encoding="utf-8"
        )
        self.assertIn("runserver", linux)
        self.assertIn("runserver", win_dev)
        actuator = (REPO_ROOT / "loca_stude_Actuator" / "start.bat").read_text(
            encoding="utf-8"
        )
        self.assertIn("main.py", actuator)


@override_settings(ALLOWED_HOSTS=["*", "testserver"])
class ReleaseEvidenceRecordTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="rel-user", password="x")
        self.chat = ChatSession.objects.create(
            user=self.user, session_id="sess-rel", title="rel"
        )
        LLMConfig.objects.create(
            config_name="rel-llm",
            provider="openai_compatible",
            name="qwen-test",
            api_url="http://127.0.0.1:9/v1",
            api_key="should-not-appear",
            is_active=True,
        )

    def _task(self, public_id: str = "t-rel") -> AgentTask:
        return AgentTask.objects.create(
            user=self.user,
            session=self.chat,
            public_task_id=public_id,
            goal="查看需求 V2.13 内容",
            status="running",
            facts={"strategy_version": "task_orchestrator_v1"},
        )

    def test_collect_records_required_versions_without_secrets(self):
        evidence = collect_release_evidence()
        for key in (
            "frontend_build_id",
            "backend_commit",
            "executor_version",
            "model_version",
            "strategy_version",
        ):
            self.assertTrue(str(evidence.get(key) or "").strip(), key)
        dumped = json.dumps(evidence, ensure_ascii=False)
        self.assertNotIn("should-not-appear", dumped)
        self.assertNotIn("api_key", dumped)
        self.assertEqual(evidence.get("model_version"), "openai_compatible:qwen-test")
        self.assertEqual(evidence.get("executor_version"), "1.0.0")

    def test_acceptance_and_snapshot_keep_release_record(self):
        task = self._task()
        apply_acceptance(task, {"ok": True, "reasons": []})
        task.refresh_from_db()
        release = (task.acceptance or {}).get("release") or {}
        self.assertIn(task.status, {"completed", "blocked"})
        self.assertTrue(release.get("backend_commit"))
        self.assertTrue(release.get("strategy_version"))
        self.assertTrue(release.get("frontend_build_id"))
        self.assertTrue(release.get("executor_version"))
        self.assertTrue(release.get("model_version"))
        snap = task_snapshot(task)
        self.assertIn("release", snap)
        self.assertEqual(
            snap["release"].get("backend_commit"), release.get("backend_commit")
        )
        deploy = runtime_deploy_info()
        self.assertIn("frontend_build_id", deploy)
        self.assertIn("backend_commit", deploy)
        self.assertIn("executor_version", deploy)
        self.assertIn("model_version", deploy)
        self.assertIn("strategy_version", deploy)
        metrics = quality_metrics(user_id=self.user.id, limit=10)
        self.assertEqual(
            metrics["deploy"].get("strategy_version"), deploy.get("strategy_version")
        )

    def test_stamp_does_not_change_acceptance_ok(self):
        task = self._task("t-rel-stamp")
        stamped = stamp_acceptance_release(task, {"ok": False, "reasons": ["keep"]})
        self.assertFalse(stamped.get("ok"))
        self.assertEqual(stamped.get("reasons"), ["keep"])
        self.assertIn("release", stamped)

    def test_health_endpoint_is_public_and_secret_free(self):
        client = Client()
        resp = client.get("/api/health/")
        self.assertEqual(resp.status_code, 200)
        body = json.loads(resp.content.decode("utf-8"))
        self.assertEqual(body.get("status"), "ok")
        for key in (
            "frontend_build_id",
            "backend_commit",
            "executor_version",
            "model_version",
            "strategy_version",
        ):
            self.assertTrue(str(body.get(key) or "").strip(), key)
        dumped = json.dumps(body, ensure_ascii=False)
        self.assertNotIn("should-not-appear", dumped)
        self.assertNotIn("api_key", dumped)
