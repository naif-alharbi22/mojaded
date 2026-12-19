from datetime import date

import pytest

from billing.models import Invoice
from billing.services import PaymentError, create_invoice, mark_invoice_paid
from common.testing import active_status, make_org, make_subscription
from subscriptions.models import SubscriptionStatus

pytestmark = pytest.mark.django_db


def test_mark_paid_sets_status_fk_and_advances_date_monthly():
    org, _ = make_org()
    active = active_status()
    sub = make_subscription(org)
    assert sub.next_billing_date == date(2026, 2, 15)
    invoice = create_invoice(sub)

    mark_invoice_paid(invoice)

    sub.refresh_from_db()
    invoice.refresh_from_db()
    assert invoice.status == "paid" and invoice.paid_at
    assert sub.status == active
    assert sub.next_billing_date == date(2026, 3, 15)  # not recomputed from start_date


def test_mark_paid_yearly_advances_one_year():
    org, _ = make_org()
    sub = make_subscription(org, cycle="yearly")
    mark_invoice_paid(create_invoice(sub))
    sub.refresh_from_db()
    assert sub.next_billing_date == date(2028, 1, 15)


def test_mark_paid_twice_rejected():
    org, _ = make_org()
    invoice = create_invoice(make_subscription(org))
    mark_invoice_paid(invoice)
    with pytest.raises(PaymentError):
        mark_invoice_paid(invoice)


def test_mark_paid_without_active_status_row_does_not_crash():
    org, _ = make_org()
    invoice = create_invoice(make_subscription(org))
    SubscriptionStatus.objects.all().delete()
    mark_invoice_paid(invoice)
    assert Invoice.objects.get(pk=invoice.pk).status == "paid"


def test_model_mark_as_paid_delegates_to_service():
    org, _ = make_org()
    sub = make_subscription(org)
    create_invoice(sub).mark_as_paid()
    sub.refresh_from_db()
    assert sub.next_billing_date == date(2026, 3, 15)
