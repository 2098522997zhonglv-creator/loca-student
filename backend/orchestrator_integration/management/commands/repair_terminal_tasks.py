"""一次性回填终态任务终答，并把同轮重复终态事件标成 superseded。"""

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "回填历史终态任务的终答、terminal_delivery 和重复终态事件"

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit",
            type=int,
            default=500,
            help="最多处理条数（默认 500）",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="只统计需要对账的终态任务，不写库",
        )

    def handle(self, *args, **options):
        from orchestrator_integration.models import AgentTask
        from orchestrator_integration.terminal_reconcile import (
            TERMINAL_STATUSES,
            check_terminal_consistency,
            repair_terminal_task,
        )

        limit = int(options.get("limit") or 500)
        dry_run = bool(options.get("dry_run"))
        qs = AgentTask.objects.filter(status__in=TERMINAL_STATUSES).order_by("id")[:limit]
        checked = 0
        repaired = 0
        remaining = []
        for task in qs:
            checked += 1
            if dry_run:
                facts = dict(task.facts or {})
                delivery = (
                    facts.get("terminal_delivery")
                    if isinstance(facts.get("terminal_delivery"), dict)
                    else {}
                )
                reasons = []
                if not str(task.final_response or delivery.get("final_response") or "").strip():
                    reasons.append("empty_final_response")
                if reasons:
                    remaining.append(
                        {
                            "task_id": task.public_task_id or str(task.id),
                            "reasons": reasons,
                        }
                    )
                continue
            repair = repair_terminal_task(task)
            if repair.get("repaired"):
                repaired += 1
            task.refresh_from_db()
            result = check_terminal_consistency(task)
            if not result.get("ok"):
                remaining.append(
                    {
                        "task_id": task.public_task_id or str(task.id),
                        "reasons": result.get("reasons") or [],
                    }
                )
        self.stdout.write(
            self.style.SUCCESS(
                f"checked={checked} repaired={repaired} remaining={len(remaining)} dry_run={dry_run}"
            )
        )
        for row in remaining[:50]:
            self.stdout.write(f"  - {row['task_id']}: {','.join(row['reasons'])}")
