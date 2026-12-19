import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("subscriptions", "0009_backfill_subscription_plans")]

    operations = [
        migrations.AlterField(
            model_name="subscription", name="plan",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="subscriptions", to="subscriptions.plan"),
        ),
        migrations.RemoveField(model_name="subscription", name="amount"),
        migrations.RemoveField(model_name="subscription", name="subscription_type"),
    ]
