from django.apps import AppConfig


class OperationLogsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "operation_logs"
    verbose_name = "操作日志管理"

    def ready(self):
        # Daphne + SQLite 并发写：启用 WAL / busy_timeout，降低 OperationLog 锁库噪声
        try:
            from loca_stude_django.sqlite_runtime import (
                enable_sqlite_concurrency_pragmas,
            )

            enable_sqlite_concurrency_pragmas()
        except Exception:
            pass
