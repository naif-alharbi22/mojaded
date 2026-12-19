from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("organizations", "0003_alter_organization_id"),
        ("subscriptions", "0007_trials_coupons"),
    ]

    operations = [
        migrations.RenameField(
            model_name="subscriptionstatus", old_name="Organization", new_name="organization",
        ),
        migrations.AlterField(
            model_name="subscriptionstatus", name="name",
            field=models.CharField(max_length=20),
        ),
        migrations.AddConstraint(
            model_name="subscriptionstatus",
            constraint=models.UniqueConstraint(
                fields=("organization", "name"), name="uniq_status_name_per_org"),
        ),
        migrations.AddConstraint(
            model_name="subscriptionstatus",
            constraint=models.UniqueConstraint(
                fields=("name",), condition=models.Q(("organization__isnull", True)),
                name="uniq_system_status_name"),
        ),
    ]
