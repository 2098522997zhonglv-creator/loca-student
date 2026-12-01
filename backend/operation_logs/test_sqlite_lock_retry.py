"""操作日志：SQLite locked 时重试且不阻断响应。"""

from __future__ import annotations

from unittest.mock import patch

from django.db import OperationalError
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase


class OperationLogSqliteLockRetryTests(SimpleTestCase):
    def test_locked_then_success_does_not_raise(self):
        from operation_logs.middleware import OperationLogMiddleware

        mw = OperationLogMiddleware(get_response=lambda r: HttpResponse("ok"))
        request = RequestFactory().get("/api/accounts/users/2/permissions/")
        request.start_time = 0
        response = HttpResponse("ok")

        with patch(
            "operation_logs.middleware.should_log_request", return_value=True
        ), patch.object(
            mw,
            "_save_log",
            side_effect=[OperationalError("database is locked"), None],
        ) as save, patch(
            "operation_logs.middleware.close_old_connections"
        ), patch(
            "operation_logs.middleware.time.sleep"
        ):
            out = mw.process_response(request, response)

        self.assertIs(out, response)
        self.assertEqual(save.call_count, 2)

    def test_persistent_lock_returns_response_and_warns(self):
        from operation_logs.middleware import OperationLogMiddleware

        mw = OperationLogMiddleware(get_response=lambda r: HttpResponse("ok"))
        request = RequestFactory().get("/api/projects/")
        request.start_time = 0
        response = HttpResponse("ok")

        with patch(
            "operation_logs.middleware.should_log_request", return_value=True
        ), patch.object(
            mw,
            "_save_log",
            side_effect=OperationalError("database is locked"),
        ), patch(
            "operation_logs.middleware.close_old_connections"
        ), patch(
            "operation_logs.middleware.time.sleep"
        ), patch(
            "operation_logs.middleware.logger.warning"
        ) as warn:
            out = mw.process_response(request, response)

        self.assertIs(out, response)
        self.assertTrue(warn.called)
        self.assertIn("SQLite 忙", str(warn.call_args))

    def test_enable_pragmas_idempotent(self):
        from loca_stude_django.sqlite_runtime import (
            enable_sqlite_concurrency_pragmas,
        )

        enable_sqlite_concurrency_pragmas()
        enable_sqlite_concurrency_pragmas()
