from decimal import Decimal

from django.db import migrations
from django.db.models import Sum

MARKER = "migrated"


def backfill(apps, schema_editor):
    Invoice = apps.get_model("billing", "Invoice")
    Payment = apps.get_model("billing", "Payment")
    for inv in Invoice.objects.filter(status="paid").iterator():
        if Payment.objects.filter(invoice_id=inv.pk).exists():
            continue
        credited = inv.credit_notes.aggregate(t=Sum("amount"))["t"] or Decimal("0")
        net = inv.amount - credited
        if net <= 0:
            continue
        Payment.objects.create(
            organization_id=inv.organization_id,
            invoice_id=inv.pk,
            amount=net,
            method="other",
            reference=MARKER,
            paid_at=inv.paid_at or inv.created_at,
        )


def unbackfill(apps, schema_editor):
    Payment = apps.get_model("billing", "Payment")
    Payment._base_manager.filter(reference=MARKER, method="other", reverses__isnull=True).delete()


class Migration(migrations.Migration):
    dependencies = [("billing", "0009_partial_payments")]
    operations = [migrations.RunPython(backfill, unbackfill)]
