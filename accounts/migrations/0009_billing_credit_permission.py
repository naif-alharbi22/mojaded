from django.db import migrations


def swap(apps, schema_editor):
    Role = apps.get_model("accounts", "Role")
    for role in Role.objects.all():
        perms = list(role.permissions or [])
        if "billing.delete" not in perms:
            continue
        perms.remove("billing.delete")
        if "billing.credit" not in perms:
            perms.append("billing.credit")
        role.permissions = perms
        role.save(update_fields=["permissions"])


class Migration(migrations.Migration):
    dependencies = [("accounts", "0008_hash_reset_codes_throttle")]
    operations = [migrations.RunPython(swap, migrations.RunPython.noop)]
