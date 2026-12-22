from django.db import migrations, models


def resequence_duplicate_events(apps, schema_editor):
    TaskEvent = apps.get_model("orchestrator_integration", "TaskEvent")
    task_ids = (
        TaskEvent.objects.order_by("task_id")
        .values_list("task_id", flat=True)
        .distinct()
    )
    for task_id in task_ids:
        rows = list(
            TaskEvent.objects.filter(task_id=task_id).order_by("sequence", "id")
        )
        sequences = [row.sequence for row in rows]
        if sequences == list(range(1, len(rows) + 1)):
            continue
        for row in rows:
            TaskEvent.objects.filter(pk=row.pk).update(sequence=-int(row.pk))
        for index, row in enumerate(rows, start=1):
            TaskEvent.objects.filter(pk=row.pk).update(sequence=index)


class Migration(migrations.Migration):

    dependencies = [
        ("orchestrator_integration", "0012_agent_runtime_fr04_fr10"),
    ]

    operations = [
        migrations.RunPython(resequence_duplicate_events, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="taskevent",
            constraint=models.UniqueConstraint(
                fields=("task", "sequence"),
                name="uniq_task_event_sequence",
            ),
        ),
    ]
