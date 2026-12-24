"""第3节独立复验：登录快照、刷新终答、截图落盘、并发、隔离、长上下文、告警、长稳。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from langchain_core.messages import AIMessage, HumanMessage
from rest_framework_simplejwt.tokens import RefreshToken

from langgraph_integration.models import ChatSession
from orchestrator_integration.agent_loop_view import AgentTaskSnapshotAPIView
from orchestrator_integration.agent_runtime import append_event, task_snapshot
from orchestrator_integration.execute_flow_guard import (
    absorb_discovery_into_facts,
    resolve_screenshot_disk_entry,
)
from orchestrator_integration.models import AgentTask, TaskEvent
from orchestrator_integration.runtime.lease_service import try_claim_execution
from projects.models import Project, ProjectMember


FINAL_TEXT = "已列出模块 2 条，终答与任务卡一致。"
GOAL = "查询当前项目模块列表"


def find_chrome_binary() -> str:
    for name in (
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "chrome",
        "chrome.exe",
        "msedge",
        "msedge.exe",
    ):
        found = shutil.which(name)
        if found:
            return found
    if sys.platform == "win32":
        for candidate in (
            os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
            os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        ):
            if candidate and os.path.isfile(candidate):
                return candidate
    return ""


def stop_browser_process(proc) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt" or not hasattr(os, "killpg"):
        proc.terminate()
    else:
        try:
            os.killpg(proc.pid, 15)
        except OSError:
            proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except Exception:
            pass


def _token(user) -> str:
    return str(RefreshToken.for_user(user).access_token)


def _snapshot_get(*, user=None, token: str = "", **params):
    from django.test import RequestFactory

    factory = RequestFactory()
    headers = {}
    if token:
        headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    elif user is not None:
        headers["HTTP_AUTHORIZATION"] = f"Bearer {_token(user)}"
    req = factory.get("/api/orchestrator/agent-loop/task/", params, **headers)
    return async_to_sync(AgentTaskSnapshotAPIView.as_view())(req)


@override_settings(ALLOWED_HOSTS=["*", "testserver"])
class Section3LoginSnapshotRefreshTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="s3-owner", password="pass-owner")
        self.other = User.objects.create_user(username="s3-other", password="pass-other")
        self.project = Project.objects.create(name="s3-home", creator=self.user)
        self.other_project = Project.objects.create(name="s3-other-proj", creator=self.other)
        ProjectMember.objects.create(project=self.project, user=self.user, role="owner")
        ProjectMember.objects.create(
            project=self.other_project, user=self.other, role="owner"
        )
        self.session = ChatSession.objects.create(
            user=self.user,
            project=self.project,
            session_id="sess-s3-refresh",
            title="s3-refresh",
        )
        self.task = AgentTask.objects.create(
            session=self.session,
            user=self.user,
            project=self.project,
            public_task_id="s3refresh0001",
            goal=GOAL,
            status="completed",
            current_stage="verify_deliver",
            stage_plan=[
                {"stage_id": "query_modules", "goal": "查模块"},
                {"stage_id": "verify_deliver", "goal": "交付"},
            ],
            budget={
                "expected_business_steps": 1,
                "completed_business_steps": 1,
                "max_tool_actions": 8,
                "used_tool_actions": 2,
            },
            acceptance={"ok": True, "passed": True},
            facts={"last_final_report": FINAL_TEXT},
            final_response=FINAL_TEXT,
            completed_at=timezone.now(),
        )
        append_event(
            self.task,
            "task_completed",
            status="completed",
            payload={"final_response": FINAL_TEXT},
        )

    def test_login_token_then_snapshot_has_card_and_final(self):
        from django.test import Client

        client = Client()
        denied = client.get(
            "/api/orchestrator/agent-loop/task/",
            {"session_id": self.session.session_id},
        )
        self.assertEqual(denied.status_code, 401)

        login = client.post(
            "/api/token/",
            data=json.dumps({"username": "s3-owner", "password": "pass-owner"}),
            content_type="application/json",
        )
        self.assertEqual(login.status_code, 200, login.content)
        body = json.loads(login.content.decode("utf-8"))
        access = (body.get("data") or body).get("access") or body.get("access")
        self.assertTrue(access, body)

        resp = _snapshot_get(token=access, session_id=self.session.session_id)
        self.assertEqual(resp.status_code, 200, resp.content)
        payload = json.loads(resp.content.decode("utf-8"))
        data = payload.get("data") or payload
        self.assertEqual(data.get("status"), "completed")
        self.assertEqual(data.get("final_response"), FINAL_TEXT)
        self.assertEqual(data.get("final_report"), FINAL_TEXT)
        view = data.get("progress_view") or {}
        self.assertTrue(view, data)
        self.assertEqual(data.get("task_id"), self.task.public_task_id)

        again = _snapshot_get(token=access, task_id=self.task.public_task_id)
        self.assertEqual(again.status_code, 200)
        refreshed = json.loads(again.content.decode("utf-8")).get("data") or {}
        self.assertEqual(refreshed.get("final_response"), FINAL_TEXT)
        self.assertEqual(
            (refreshed.get("progress_view") or {}).get("phase"),
            (view.get("phase")),
        )

    def test_cross_project_isolation_on_snapshot(self):
        owner = _snapshot_get(user=self.user, session_id=self.session.session_id)
        self.assertEqual(owner.status_code, 200)

        stranger = _snapshot_get(user=self.other, session_id=self.session.session_id)
        self.assertEqual(stranger.status_code, 403)

        mismatch = _snapshot_get(
            user=self.user,
            session_id=self.session.session_id,
            project_id=str(self.other_project.id),
        )
        self.assertEqual(mismatch.status_code, 403)

        other_task_session = ChatSession.objects.create(
            user=self.other,
            project=self.other_project,
            session_id="sess-s3-other",
            title="other",
        )
        AgentTask.objects.create(
            session=other_task_session,
            user=self.other,
            project=self.other_project,
            public_task_id="s3other0001",
            goal="别人的任务",
            status="completed",
            final_response="不可见",
        )
        leaked = _snapshot_get(user=self.user, task_id="s3other0001")
        self.assertEqual(leaked.status_code, 403)


class Section3ScreenshotDiskTests(TestCase):
    def test_relative_png_resolves_under_screenshot_dir(self):
        with tempfile.TemporaryDirectory() as td:
            shot = Path(td) / "reconcile-1.png"
            shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"chrome-bytes")
            missing = resolve_screenshot_disk_entry("reconcile-1.png", "")
            self.assertFalse(missing["exists"])
            found = resolve_screenshot_disk_entry(
                "reconcile-1.png", f"[SCREENSHOT_DIR] {td}\n"
            )
            self.assertTrue(found["exists"], found)
            self.assertGreater(found["bytes"], 0)
            self.assertTrue(os.path.isfile(found["resolved_path"]))

            facts = absorb_discovery_into_facts(
                {},
                f"[SCREENSHOT_DIR] {td}\nSCREENSHOT: reconcile-1.png\n",
                skill_name="playwright-skill",
                command="await page.screenshot({ path: 'reconcile-1.png' })",
                tool_succeeded=True,
            )
            shots = (facts.get("discovery_evidence") or {}).get("screenshot_paths") or []
            self.assertTrue(
                any(s.get("exists") for s in shots if isinstance(s, dict)),
                shots,
            )

    def test_directory_marker_is_not_screenshot_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            facts = absorb_discovery_into_facts(
                {},
                f"[SCREENSHOT_DIR] {td}\npage ready\n",
                skill_name="playwright-skill",
                command="page.title()",
                tool_succeeded=True,
            )
            shots = (facts.get("discovery_evidence") or {}).get("screenshot_paths") or []
            self.assertFalse(
                any(s.get("exists") for s in shots if isinstance(s, dict)),
                shots,
            )

    def test_real_chrome_writes_png_and_absorb_confirms(self):
        chrome = find_chrome_binary()
        if not chrome:
            self.skipTest("chrome not installed")
        with tempfile.TemporaryDirectory() as td:
            shot = Path(td) / "chrome-live.png"
            proc = subprocess.Popen(
                [
                    chrome,
                    "--headless=new",
                    "--disable-gpu",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    f"--user-data-dir={td}/chrome-profile",
                    f"--screenshot={shot}",
                    "--window-size=800,600",
                    "about:blank",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            deadline = time.time() + 20
            while time.time() < deadline and not (
                shot.is_file() and shot.stat().st_size > 100
            ):
                time.sleep(0.2)
            stop_browser_process(proc)
            self.assertTrue(shot.is_file(), "chrome did not write screenshot")
            self.assertGreater(shot.stat().st_size, 100)
            header = shot.read_bytes()[:8]
            self.assertEqual(header[:4], b"\x89PNG")
            facts = absorb_discovery_into_facts(
                {},
                f"[SCREENSHOT_DIR] {td}\nSCREENSHOT: chrome-live.png\n",
                skill_name="playwright-skill",
                command="await page.screenshot({ path: 'chrome-live.png' })",
                tool_succeeded=True,
            )
            shots = (facts.get("discovery_evidence") or {}).get("screenshot_paths") or []
            confirmed = [s for s in shots if isinstance(s, dict) and s.get("exists")]
            self.assertTrue(confirmed, shots)
            self.assertTrue(os.path.isfile(confirmed[0].get("resolved_path") or ""))


class Section3ConcurrencyAlertSoakTests(TransactionTestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="s3-conc", password="x")
        self.project = Project.objects.create(name="s3-conc", creator=self.user)
        self.session = ChatSession.objects.create(
            user=self.user,
            project=self.project,
            session_id="sess-s3-conc",
            title="s3-conc",
        )
        self.task = AgentTask.objects.create(
            session=self.session,
            user=self.user,
            project=self.project,
            public_task_id="s3conc0001",
            goal=GOAL,
            status="queued",
            current_stage="query_modules",
            stage_plan=[{"stage_id": "query_modules"}],
            budget={"expected_business_steps": 1, "completed_business_steps": 0},
            facts={},
        )

    def test_only_one_concurrent_executor_acquires_lease(self):
        winners = []
        errors = []
        barrier = threading.Barrier(8)

        def _claim(n: int) -> None:
            try:
                barrier.wait(timeout=10)
                result = try_claim_execution(self.task, f"worker-{n}")
                if result.get("acquired"):
                    winners.append(n)
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=_claim, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse(errors, errors)
        self.assertEqual(len(winners), 1, winners)
        self.task.refresh_from_db()
        self.assertTrue(str(self.task.lease_owner).startswith("worker-"))
        held = try_claim_execution(self.task, "worker-late")
        self.assertFalse(held.get("acquired"))
        self.assertEqual(held.get("error_code"), "lease_held")

    def test_concurrent_events_keep_unique_sequences(self):
        errors = []
        barrier = threading.Barrier(6)

        def _write(n: int) -> None:
            try:
                barrier.wait(timeout=10)
                for i in range(12):
                    append_event(
                        self.task,
                        "step_result",
                        status="running",
                        payload={"worker": n, "i": i},
                    )
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=_write, args=(n,)) for n in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertFalse(errors, errors)
        seqs = list(
            TaskEvent.objects.filter(task=self.task)
            .order_by("sequence")
            .values_list("sequence", flat=True)
        )
        self.assertEqual(len(seqs), len(set(seqs)))
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))

    def test_alert_drill_detects_hanging_and_reclaims(self):
        from orchestrator_integration.production_observability import (
            detect_anomalies,
            emit_anomaly_alerts,
            find_hanging_tasks,
            reclaim_stale_tasks,
        )

        self.task.status = "running"
        self.task.lease_expires_at = timezone.now() - timedelta(seconds=60)
        self.task.save(update_fields=["status", "lease_expires_at", "updated_at"])
        AgentTask.objects.filter(pk=self.task.pk).update(
            updated_at=timezone.now() - timedelta(seconds=2000)
        )
        hanging = find_hanging_tasks(older_than_seconds=900)
        self.assertTrue(
            any(h.get("task_id") == self.task.public_task_id for h in hanging),
            hanging,
        )
        detected = detect_anomalies(hanging_older_than_seconds=900)
        codes = {a.get("code") for a in (detected.get("alerts") or [])}
        self.assertIn("hanging_tasks", codes)
        emitted = emit_anomaly_alerts(hanging_older_than_seconds=900)
        self.assertGreaterEqual(len(emitted.get("alerts") or []), 1)
        reclaimed = reclaim_stale_tasks(older_than_seconds=900, emit_alerts=True)
        self.task.refresh_from_db()
        self.assertGreaterEqual(reclaimed.get("reclaimed", 0), 1)
        self.assertEqual(self.task.status, "blocked")

    def test_bounded_soak_snapshot_and_events_stay_consistent(self):
        started = time.monotonic()
        last_seq = 0
        for i in range(80):
            append_event(
                self.task,
                "heartbeat",
                status="running",
                payload={"i": i},
            )
            snap = task_snapshot(self.task, after_sequence=last_seq, limit=50)
            events = snap.get("events") or []
            if events:
                seqs = [int(e.get("sequence") or 0) for e in events]
                self.assertEqual(seqs, sorted(seqs))
                last_seq = max(last_seq, max(seqs))
            self.assertEqual(snap.get("task_id"), self.task.public_task_id)
        stored = TaskEvent.objects.filter(task=self.task).count()
        self.assertGreaterEqual(stored, 80)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 30, f"soak too slow: {elapsed:.2f}s")


class Section3LongContextTests(TestCase):
    def test_long_history_summarizes_and_keeps_goal(self):
        from orchestrator_integration.context_summarization import (
            TaskAwareSummarizationMiddleware,
            is_leaked_summary_user_message,
        )

        User = get_user_model()
        user = User.objects.create_user(username="s3-ctx", password="x")
        session = ChatSession.objects.create(
            user=user, session_id="sess-s3-ctx", title="ctx"
        )
        task = AgentTask.objects.create(
            session=session,
            user=user,
            public_task_id="s3ctx0001",
            goal="常规品功能回归：核对加购与结算",
            status="running",
            current_stage="run_or_browser",
            stage_plan=[{"stage_id": "run_or_browser"}],
            budget={
                "expected_business_steps": 3,
                "completed_business_steps": 1,
                "max_tool_actions": 40,
                "used_tool_actions": 18,
            },
            facts={},
        )
        from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

        model = GenericFakeChatModel(
            messages=iter([AIMessage(content="结构化摘要：目标仍为常规品功能回归")])
        )
        mw = TaskAwareSummarizationMiddleware(
            model=model,
            trigger=("tokens", 50),
            keep=("messages", 2),
            token_counter=lambda msgs: sum(len(str(getattr(m, "content", ""))) for m in msgs),
        )
        mw.bind_task(task.pk)
        messages = [HumanMessage(content="开始常规品功能回归")]
        for i in range(24):
            messages.append(AIMessage(content=f"步骤{i} " + ("上下文填充" * 40)))
            messages.append(HumanMessage(content=f"继续核对对象 {i} " + ("证据" * 20)))
        for i, msg in enumerate(messages):
            msg.id = f"ctx-{i}"
        total = mw.token_counter(messages)
        self.assertGreater(total, 50)
        out = mw.before_model({"messages": messages}, None)
        self.assertIsNotNone(out)
        rebuilt = list((out or {}).get("messages") or [])
        texts = [str(getattr(m, "content", "")) for m in rebuilt]
        joined = "\n".join(texts)
        self.assertIn("常规品功能回归", joined)
        self.assertTrue(any("任务状态快照" in t or "内部上下文摘要" in t for t in texts))
        self.assertFalse(
            any(is_leaked_summary_user_message(m) for m in rebuilt),
            texts[:3],
        )
        self.assertLess(len(rebuilt), len(messages) + 2)
