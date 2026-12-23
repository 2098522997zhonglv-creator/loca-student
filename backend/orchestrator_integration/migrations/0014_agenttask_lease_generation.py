from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("orchestrator_integration", "0013_task_event_unique_sequence"),
    ]

    operations = [
        migrations.AddField(
            model_name="agenttask",
            name="lease_generation",
            field=models.IntegerField(default=0, verbose_name="执行租约代次"),
        ),
    ]
