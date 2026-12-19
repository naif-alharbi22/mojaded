import importlib
from decimal import Decimal

import pytest
from django.apps import apps
from django.db import connection
from django.utils import timezone

from billing.models import CreditNote, Invoice, Payment
from billing.services import create_invoice
from common.testing import make_org, make_subscription

pytestmark = pytest.mark.django_db

mig = importlib.import_module("billing.migrations.0010_backfill_payments")


def _legacy_paid(org_sub):
    inv = create_invoice(org_sub)
    # Simulate a pre-ledger paid invoice (status flipped without a Payment row).
    with connection.cursor() as c:
        c.execute("UPDATE billing_invoice SET status='paid', paid_at=%s WHERE id=%s",
                  [timezone.now(), inv.pk])
    return Invoice.objects.get(pk=inv.pk)


def test_backfill_creates_one_net_payment_per_paid_invoice_and_is_reversible():
    org, _ = make_org()
    inv = _legacy_paid(make_subscription(org))
    assert not Payment.objects.filter(invoice=inv).exists()
    credit = Decimal("10.00")
    CreditNote.objects.create(
        organization=org, invoice=inv, reason="x", subtotal=credit, amount=credit, created_by=None
    )

    mig.backfill(apps, None)
    mig.backfill(apps, None)  # idempotent

    pays = list(Payment.objects.filter(invoice=inv))
    assert len(pays) == 1
    p = pays[0]
    assert p.amount == inv.amount - credit
    assert p.method == "other" and p.reference == "migrated"
    assert p.organization_id == org.pk and p.paid_at == inv.paid_at
    assert Invoice.objects.get(pk=inv.pk).amount_paid == inv.amount - credit

    mig.unbackfill(apps, None)
    assert not Payment.objects.filter(invoice=inv).exists()


def test_backfill_skips_unpaid_invoices():
    org, _ = make_org()
    inv = create_invoice(make_subscription(org))
    mig.backfill(apps, None)
    assert not Payment.objects.filter(invoice=inv).exists()
