from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("testcases", "0022_alter_testcasestep_expected_result"),
    ]

    operations = [
        migrations.AddField(
            model_name="testcase",
            name="idempotency_key",
            field=models.CharField(
                blank=True,
                help_text="写入请求携带的 Idempotency-Key，重复提交返回原记录",
                max_length=128,
                null=True,
                unique=True,
                verbose_name="幂等键",
            ),
        ),
    ]
