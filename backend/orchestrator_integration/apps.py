from django.apps import AppConfig


class OrchestratorIntegrationConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "orchestrator_integration"

    def ready(self):
        import os
        import sys

        argv = " ".join(sys.argv).lower()
        if any(token in argv for token in ("test", "migrate", "makemigrations", "collectstatic")):
            return
        if os.environ.get("LONG_TASK_SCHEDULER", "true").strip().lower() in {
            "0",
            "false",
            "no",
            "off",
        }:
            return
        serverish = any(token in argv for token in ("runserver", "daphne", "uvicorn"))
        commandish = "run_long_task_executor" in argv
        if not serverish and not commandish:
            return
        try:
            interval = float(os.environ.get("LONG_TASK_TICK_SECONDS", "15") or 15)
        except (TypeError, ValueError):
            interval = 15.0
        from orchestrator_integration.long_task_executor import start_inprocess_scheduler

        start_inprocess_scheduler(interval_seconds=interval)
