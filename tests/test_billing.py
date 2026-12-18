from datetime import date
from decimal import Decimal

import pytest

from billing.models import Invoice
from billing.services import PaymentError, create_invoice, mark_invoice_paid


KNOWN_BUG = pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason="mark_invoice_paid assigns str to Subscription.status FK (MOJ-4); "
           "remove this marker when the fix lands",
)


@KNOWN_BUG
def test_mark_paid_sets_status_and_advances_monthly(data_a):
    _, _, sub, invoice = data_a
    mark_invoice_paid(invoice)
    invoice.refresh_from_db()
    sub.refresh_from_db()
    assert invoice.status == "paid"
    assert invoice.paid_at is not None
    assert sub.next_billing_date == date(2026, 3, 1)


@KNOWN_BUG
def test_mark_paid_advances_yearly(data_a):
    _, plan, sub, invoice = data_a
    plan.billing_cycle = "yearly"
    plan.save()
    mark_invoice_paid(invoice)
    sub.refresh_from_db()
    assert sub.next_billing_date == date(2027, 2, 1)


@KNOWN_BUG
def test_mark_paid_twice_rejected(data_a):
    invoice = data_a[3]
    mark_invoice_paid(invoice)
    with pytest.raises(PaymentError):
        mark_invoice_paid(invoice)


def test_invoice_amount_is_decimal(data_a):
    invoice = Invoice.objects.get(id=data_a[3].id)
    assert isinstance(invoice.amount, Decimal)


def test_create_invoice_uses_subscription_org(data_a, org_a):
    sub = data_a[2]
    inv = create_invoice(sub)
    assert inv.organization_id == org_a.id
    assert inv.subscription_id == sub.id
