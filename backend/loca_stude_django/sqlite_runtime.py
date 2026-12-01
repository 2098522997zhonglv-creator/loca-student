"""SQLite 并发加固：WAL + busy_timeout，缓解 Daphne/多请求下 database is locked。"""

from __future__ import annotations

import logging

from django.db.backends.signals import connection_created

logger = logging.getLogger(__name__)
_CONFIGURED = False


def _configure_sqlite(sender, connection, **kwargs):  # noqa: ARG001
    if getattr(connection, "vendor", "") != "sqlite":
        return
    try:
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA busy_timeout=30000;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA temp_store=MEMORY;")
    except Exception as exc:  # pragma: no cover - 启动期兜底
        logger.warning("SQLite pragma 配置失败: %s", exc)


def enable_sqlite_concurrency_pragmas() -> None:
    """在 AppConfig.ready 中调用一次；重复调用安全。"""
    global _CONFIGURED
    if _CONFIGURED:
        return
    connection_created.connect(_configure_sqlite)
    _CONFIGURED = True
