"""发布依据：每次验收记录前端构建号、后端运行提交、执行者版本、模型和策略版本。

只读取本机文件、当前进程冻结值和库内配置，不写入密码、验证码、密钥或部署凭据。
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_ACTUATOR_VERSION_RE = re.compile(
    r"""VERSION\s*=\s*['"]([^'"]+)['"]"""
)
_SECRET_KEY_RE = re.compile(
    r"(password|passwd|secret|token|api[_-]?key|credential|captcha|验证码|密钥|密码)",
    re.IGNORECASE,
)


def _project_root() -> Path:
    try:
        from django.conf import settings

        return Path(getattr(settings, "PROJECT_ROOT", Path(settings.BASE_DIR).parent))
    except Exception:
        return Path(__file__).resolve().parents[2]


def _safe_text(value: Any, *, fallback: str = "unknown") -> str:
    text = str(value or "").strip()
    return text or fallback


def _read_first_line(path: Path) -> str:
    try:
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
    except Exception:
        return ""


def _git_rev(full: bool) -> str:
    root = _project_root()
    args = ["git", "rev-parse", "HEAD"] if full else ["git", "rev-parse", "--short", "HEAD"]
    try:
        out = subprocess.check_output(
            args,
            cwd=str(root),
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        return out.decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


def frontend_build_id() -> str:
    """前端构建号：优先 dist/build-id.json，其次环境变量。"""
    env = (os.environ.get("LOCA_FRONTEND_BUILD_ID") or "").strip()
    if env:
        return env
    try:
        from django.conf import settings

        dist = Path(getattr(settings, "FRONTEND_DIST", _project_root() / "frontend" / "dist"))
    except Exception:
        dist = _project_root() / "frontend" / "dist"
    payload_path = dist / "build-id.json"
    try:
        if payload_path.is_file():
            payload = json.loads(payload_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                build_id = str(payload.get("build_id") or "").strip()
                if build_id:
                    return build_id
    except Exception as exc:
        logger.debug("frontend build-id unreadable: %s", exc)
    index = dist / "index.html"
    if index.is_file():
        return "dist-present"
    return "missing"


def backend_running_commit() -> str:
    """后端运行提交：进程冻结值 / 运行标记 / 完整 git SHA。"""
    env = (os.environ.get("LOCA_STUDE_GIT_SHA") or "").strip()
    if env:
        return env
    try:
        from django.conf import settings

        frozen = str(getattr(settings, "RUNTIME_GIT_HEAD", "") or "").strip()
        data_dir = Path(getattr(settings, "DATA_DIR", _project_root() / "data"))
        running = _read_first_line(data_dir / "logs" / "running.commit")
        if running:
            return running
        full = _git_rev(full=True)
        if full:
            return full
        if frozen and frozen != "unknown":
            return frozen
    except Exception:
        full = _git_rev(full=True)
        if full:
            return full
    return "unknown"


def bundled_executor_version() -> str:
    path = _project_root() / "loca_stude_Actuator" / "websocket_client.py"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        match = _ACTUATOR_VERSION_RE.search(text)
        if match:
            return match.group(1).strip()
    except Exception as exc:
        logger.debug("bundled executor version unreadable: %s", exc)
    return "unknown"


def connected_executor_versions() -> list[str]:
    versions: list[str] = []
    try:
        from ui_automation.actuator_registry import _list_raw_actuators

        for item in _list_raw_actuators():
            ver = str((item or {}).get("version") or "").strip()
            if ver and ver not in versions:
                versions.append(ver)
    except Exception as exc:
        logger.debug("connected executor versions skipped: %s", exc)
    return versions


def executor_version() -> str:
    connected = connected_executor_versions()
    if connected:
        return ",".join(connected)
    return bundled_executor_version()


def model_version() -> str:
    """当前激活模型名。不返回 API 地址、密钥或口令。"""
    try:
        from langgraph_integration.models import LLMConfig

        cfg = LLMConfig.objects.filter(is_active=True).only("name", "provider").first()
        if cfg is None:
            return "unset"
        name = str(getattr(cfg, "name", "") or "").strip()
        provider = str(getattr(cfg, "provider", "") or "").strip()
        if name and provider:
            return f"{provider}:{name}"
        return name or provider or "unset"
    except Exception as exc:
        logger.debug("model version skipped: %s", exc)
        return "unknown"


def strategy_version(task: Any = None) -> str:
    if task is not None:
        facts = getattr(task, "facts", None)
        if isinstance(facts, dict):
            recorded = str(facts.get("strategy_version") or "").strip()
            if recorded:
                return recorded
        auth = getattr(task, "auth_scope", None)
        if isinstance(auth, dict):
            recorded = str(auth.get("strategy_version") or "").strip()
            if recorded:
                return recorded
    try:
        from orchestrator_integration.task_orchestrator.flag import (
            STRATEGY_VERSION,
            is_task_orchestrator_enabled,
            strategy_version_for_new_task,
        )

        return strategy_version_for_new_task(is_task_orchestrator_enabled())
    except Exception:
        try:
            from orchestrator_integration.task_orchestrator.flag import STRATEGY_VERSION

            return STRATEGY_VERSION
        except Exception:
            return "unknown"


def collect_release_evidence(task: Any = None) -> Dict[str, Any]:
    """每次验收可回读的发布依据。字段不含凭据。"""
    short_sha = ""
    try:
        from django.conf import settings

        short_sha = str(getattr(settings, "RUNTIME_GIT_HEAD", "") or "").strip()
    except Exception:
        short_sha = ""
    if not short_sha or short_sha == "unknown":
        short_sha = _git_rev(full=False) or "unknown"
    evidence = {
        "frontend_build_id": frontend_build_id(),
        "backend_commit": backend_running_commit(),
        "git_sha": short_sha,
        "executor_version": executor_version(),
        "executor_source": "connected" if connected_executor_versions() else "bundled",
        "model_version": model_version(),
        "strategy_version": strategy_version(task),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    return sanitize_release_evidence(evidence)


def sanitize_release_evidence(payload: Dict[str, Any]) -> Dict[str, Any]:
    clean: Dict[str, Any] = {}
    for key, value in (payload or {}).items():
        if _SECRET_KEY_RE.search(str(key)):
            continue
        if isinstance(value, str) and _SECRET_KEY_RE.search(value) and len(value) > 24:
            clean[key] = "redacted"
            continue
        clean[key] = value
    return clean


def stamp_acceptance_release(task: Any, acceptance: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """把发布依据写入验收结论。不改变 ok / 阻塞判定。"""
    out = dict(acceptance or {})
    try:
        out["release"] = collect_release_evidence(task)
    except Exception as exc:
        logger.debug("stamp release evidence skipped: %s", exc)
        out.setdefault(
            "release",
            {
                "frontend_build_id": "unknown",
                "backend_commit": "unknown",
                "executor_version": "unknown",
                "model_version": "unknown",
                "strategy_version": "unknown",
            },
        )
    return out


def health_payload() -> Dict[str, Any]:
    evidence = collect_release_evidence()
    return {
        "status": "ok",
        "service": "loca-student",
        **evidence,
    }
