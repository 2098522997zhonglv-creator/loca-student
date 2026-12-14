from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("ui_automation", "0021_remove_uienvironmentconfig_browser_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="uielement",
            name="status",
            field=models.CharField(
                choices=[("active", "有效"), ("stale", "失效")],
                db_index=True,
                default="active",
                max_length=16,
                verbose_name="状态",
            ),
        ),
        migrations.AddField(
            model_name="uielement",
            name="source",
            field=models.CharField(
                choices=[
                    ("manual", "人工"),
                    ("agent", "Agent"),
                    ("import", "导入"),
                ],
                db_index=True,
                default="manual",
                max_length=16,
                verbose_name="来源",
            ),
        ),
        migrations.AddField(
            model_name="uielement",
            name="role_tag",
            field=models.CharField(
                blank=True, default="", max_length=32, verbose_name="角色分类"
            ),
        ),
        migrations.AddField(
            model_name="uielement",
            name="biz_tag",
            field=models.CharField(
                blank=True, default="", max_length=64, verbose_name="业务标签"
            ),
        ),
    ]
