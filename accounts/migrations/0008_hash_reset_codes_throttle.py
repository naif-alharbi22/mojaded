import django.utils.timezone
from django.db import migrations, models


def invalidate_existing(apps, schema_editor):
    apps.get_model("accounts", "PasswordResetCode").objects.update(used=True)


class Migration(migrations.Migration):
    dependencies = [("accounts", "0007_seed_system_roles")]

    operations = [
        migrations.RunPython(invalidate_existing, migrations.RunPython.noop),
        migrations.RemoveIndex(
            model_name="passwordresetcode",
            name="accounts_pa_user_id_fd9403_idx",
        ),
        migrations.RemoveField(model_name="passwordresetcode", name="code"),
        migrations.AddField(
            model_name="passwordresetcode",
            name="code_hash",
            field=models.CharField(default="", max_length=64),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="passwordresetcode",
            name="attempts",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.CreateModel(
            name="AuthThrottle",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("key", models.CharField(max_length=128, unique=True)),
                ("count", models.PositiveIntegerField(default=0)),
                ("window_start", models.DateTimeField(default=django.utils.timezone.now)),
            ],
        ),
    ]
