"""编排侧 Celery 任务：回收与领取独立长任务。"""

from celery import shared_task


@shared_task(name="orchestrator.reclaim_and_claim_long_tasks", ignore_result=True)
def reclaim_and_claim_long_tasks():
    from orchestrator_integration.long_task_executor import run_long_task_tick

    return run_long_task_tick()
