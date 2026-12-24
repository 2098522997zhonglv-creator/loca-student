#!/usr/bin/env python3
"""第3节现场复验：登录快照、Chrome 截图、Postgres 并发、告警、短时长 soak。

不调用真实云端模型。正式模型密钥不在本脚本读取范围。
"""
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

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND = REPO_ROOT / "backend"
sys.path.insert(0, str(BACKEND))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "loca_stude_django.settings")
os.environ.setdefault("DJANGO_DEBUG", "True")


def _setup_django():
    import django

    django.setup()


def _find_chrome() -> str:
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


def _stop_browser(proc) -> None:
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


def _chrome_shot(dest: Path) -> dict:
    chrome = _find_chrome()
    if not chrome:
        return {"ok": False, "reason": "chrome_missing"}
    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [
            chrome,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            f"--user-data-dir={dest.parent / 'chrome-profile'}",
            f"--screenshot={dest}",
            "--window-size=800,600",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.time() + 20
    while time.time() < deadline and not (dest.is_file() and dest.stat().st_size > 100):
        time.sleep(0.2)
    _stop_browser(proc)
    ok = dest.is_file() and dest.stat().st_size > 100 and dest.read_bytes()[:4] == b"\x89PNG"
    return {
        "ok": ok,
        "path": str(dest),
        "bytes": dest.stat().st_size if dest.is_file() else 0,
        "returncode": proc.returncode,
    }


def run_chrome_and_absorb() -> dict:
    from orchestrator_integration.execute_flow_guard import absorb_discovery_into_facts

    with tempfile.TemporaryDirectory() as td:
        shot = Path(td) / "live-chrome.png"
        captured = _chrome_shot(shot)
        facts = absorb_discovery_into_facts(
            {},
            f"[SCREENSHOT_DIR] {td}\nSCREENSHOT: live-chrome.png\n",
            skill_name="playwright-skill",
            command="await page.screenshot({ path: 'live-chrome.png' })",
            tool_succeeded=True,
        )
        shots = (facts.get("discovery_evidence") or {}).get("screenshot_paths") or []
        confirmed = [s for s in shots if isinstance(s, dict) and s.get("exists")]
        return {
            "ok": bool(captured.get("ok") and confirmed),
            "chrome": captured,
            "confirmed": confirmed[:2],
        }


def run_postgres_concurrency() -> dict:
    if (os.environ.get("DATABASE_TYPE") or "").strip().lower() not in {
        "postgres",
        "postgresql",
    }:
        return {"ok": False, "skipped": True, "reason": "DATABASE_TYPE is not postgres"}

    from django.contrib.auth import get_user_model
    from django.core.management import call_command
    from django.db import connections
    from langgraph_integration.models import ChatSession
    from orchestrator_integration.agent_runtime import append_event
    from orchestrator_integration.models import AgentTask, TaskEvent
    from orchestrator_integration.runtime.lease_service import try_claim_execution
    from projects.models import Project

    call_command("migrate", verbosity=0, interactive=False)
    User = get_user_model()
    user, _ = User.objects.get_or_create(username="s3-pg", defaults={"password": "x"})
    if not user.has_usable_password():
        user.set_password("x")
        user.save()
    project = Project.objects.create(name=f"s3-pg-{int(time.time())}", creator=user)
    session = ChatSession.objects.create(
        user=user,
        project=project,
        session_id=f"sess-s3-pg-{int(time.time() * 1000)}",
        title="pg",
    )
    task = AgentTask.objects.create(
        session=session,
        user=user,
        project=project,
        public_task_id=f"s3pg{int(time.time()) % 10**8:08d}",
        goal="postgres concurrency",
        status="queued",
        facts={},
    )
    winners = []
    errors = []
    barrier = threading.Barrier(8)

    def _claim(n: int) -> None:
        try:
            barrier.wait(timeout=10)
            result = try_claim_execution(task, f"pg-worker-{n}")
            if result.get("acquired"):
                winners.append(n)
        except Exception as exc:
            errors.append(str(exc))
        finally:
            connections.close_all()

    threads = [threading.Thread(target=_claim, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    event_errors = []
    barrier2 = threading.Barrier(6)

    def _write(n: int) -> None:
        try:
            barrier2.wait(timeout=10)
            for i in range(10):
                append_event(task, "step_result", status="running", payload={"n": n, "i": i})
        except Exception as exc:
            event_errors.append(str(exc))
        finally:
            connections.close_all()

    writers = [threading.Thread(target=_write, args=(n,)) for n in range(6)]
    for thread in writers:
        thread.start()
    for thread in writers:
        thread.join(timeout=60)

    seqs = list(
        TaskEvent.objects.filter(task=task).order_by("sequence").values_list("sequence", flat=True)
    )
    ok = (
        not errors
        and not event_errors
        and len(winners) == 1
        and len(seqs) == len(set(seqs))
        and seqs == list(range(1, len(seqs) + 1))
    )
    return {
        "ok": ok,
        "winners": winners,
        "claim_errors": errors,
        "event_errors": event_errors,
        "event_count": len(seqs),
        "engine": "postgresql",
    }


def run_alert_and_soak() -> dict:
    from django.contrib.auth import get_user_model
    from django.utils import timezone
    from langgraph_integration.models import ChatSession
    from orchestrator_integration.agent_runtime import append_event, task_snapshot
    from orchestrator_integration.models import AgentTask, TaskEvent
    from orchestrator_integration.production_observability import (
        detect_anomalies,
        emit_anomaly_alerts,
        reclaim_stale_tasks,
    )
    from projects.models import Project

    User = get_user_model()
    user, _ = User.objects.get_or_create(username="s3-live", defaults={})
    if not user.has_usable_password():
        user.set_password("live-pass")
        user.save()
    project = Project.objects.create(name=f"s3-live-{int(time.time())}", creator=user)
    session = ChatSession.objects.create(
        user=user,
        project=project,
        session_id=f"sess-s3-live-{int(time.time() * 1000)}",
        title="live",
    )
    hanging = AgentTask.objects.create(
        session=session,
        user=user,
        project=project,
        public_task_id=f"s3hg{int(time.time()) % 10**8:08d}",
        goal="hanging alert drill",
        status="running",
        lease_expires_at=timezone.now() - timedelta(seconds=30),
        facts={},
    )
    AgentTask.objects.filter(pk=hanging.pk).update(
        updated_at=timezone.now() - timedelta(seconds=2000)
    )
    detected = detect_anomalies(hanging_older_than_seconds=900)
    emitted = emit_anomaly_alerts(hanging_older_than_seconds=900)
    codes = [a.get("code") for a in (detected.get("alerts") or [])]
    reclaimed = reclaim_stale_tasks(older_than_seconds=900, emit_alerts=True)
    hanging.refresh_from_db()

    soak_task = AgentTask.objects.create(
        session=session,
        user=user,
        project=project,
        public_task_id=f"s3sk{int(time.time()) % 10**8:08d}",
        goal="soak",
        status="running",
        facts={},
    )
    started = time.monotonic()
    last_seq = 0
    for i in range(120):
        append_event(soak_task, "heartbeat", status="running", payload={"i": i})
        snap = task_snapshot(soak_task, after_sequence=last_seq, limit=50)
        events = snap.get("events") or []
        if events:
            last_seq = max(last_seq, max(int(e.get("sequence") or 0) for e in events))
    elapsed = time.monotonic() - started
    stored = TaskEvent.objects.filter(task=soak_task).count()
    return {
        "ok": (
            "hanging_tasks" in codes
            and len(emitted.get("alerts") or []) >= 1
            and hanging.status == "blocked"
            and stored >= 120
        ),
        "alert_codes": codes,
        "reclaimed": reclaimed.get("reclaimed"),
        "hanging_status": hanging.status,
        "soak_events": stored,
        "soak_seconds": round(elapsed, 3),
    }


def main() -> int:
    _setup_django()
    report = {
        "chrome_screenshot": run_chrome_and_absorb(),
        "postgres_concurrency": run_postgres_concurrency(),
        "alert_soak": run_alert_and_soak(),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    checks = [report["chrome_screenshot"].get("ok"), report["alert_soak"].get("ok")]
    pg = report["postgres_concurrency"]
    if not pg.get("skipped"):
        checks.append(pg.get("ok"))
    return 0 if all(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
