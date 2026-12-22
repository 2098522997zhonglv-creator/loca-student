"""领取独立长任务，并回收过期租约。"""

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "回收过期独立长任务，并按检查点领取排队任务"

    def add_arguments(self, parser):
        parser.add_argument(
            "--once",
            action="store_true",
            help="只跑一轮回收与领取后退出",
        )
        parser.add_argument(
            "--interval",
            type=int,
            default=15,
            help="循环间隔秒数（默认 15）",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=10,
            help="每轮最多处理条数（默认 10）",
        )

    def handle(self, *args, **options):
        import time

        from orchestrator_integration.long_task_executor import run_long_task_tick

        once = bool(options.get("once"))
        interval = max(5, int(options.get("interval") or 15))
        limit = max(1, int(options.get("limit") or 10))
        while True:
            result = run_long_task_tick(limit=limit)
            independent = result.get("independent") or {}
            self.stdout.write(
                self.style.SUCCESS(
                    "requeued={requeued} blocked={blocked} claimed={claimed} "
                    "stale_reclaimed={stale}".format(
                        requeued=len(independent.get("requeued") or []),
                        blocked=len(independent.get("blocked") or []),
                        claimed=len(result.get("claimed") or []),
                        stale=(result.get("stale") or {}).get("reclaimed"),
                    )
                )
            )
            if once:
                return
            time.sleep(interval)
