from datetime import timedelta
from unittest import mock

import pytest
from django.core import mail

from activity.models import ActivityLog
from billing.dunning import run_dunning
from billing.models import CreditNote, InvoiceReminder
from billing.services import create_invoice
from common.testing import active_status, make_subscription

pytestmark = pytest.mark.django_db


def _invoice(org, email="c@example.com"):
    sub = make_subscription(org, status=active_status())
    sub.customer.email = email
    sub.customer.save()
    return create_invoice(sub)


def test_default_schedule_boundaries_and_no_duplicates(org_a):
    inv = _invoice(org_a)
    d = inv.due_date
    expected = {-4: 0, -3: 1, -2: 0, 0: 1, 2: 0, 3: 1, 6: 0, 7: 1, 20: 0}
    for delta, n in expected.items():
        assert run_dunning(d + timedelta(days=delta))["reminders_sent"] == n, delta
        assert run_dunning(d + timedelta(days=delta))["reminders_sent"] == 0, delta
    assert sorted(InvoiceReminder.objects.values_list("offset_days", flat=True)) == [-3, 0, 3, 7]


def test_fully_credit_noted_invoice_skipped_even_if_status_pending(org_a):
    inv = _invoice(org_a)
    CreditNote.objects.create(
        organization=org_a, invoice=inv, reason="x", subtotal=inv.amount, tax_amount=0, amount=inv.amount
    )
    assert run_dunning(inv.due_date)["reminders_sent"] == 0
    assert mail.outbox == []


def test_partially_credited_invoice_still_reminded(org_a):
    inv = _invoice(org_a)
    CreditNote.objects.create(
        organization=org_a, invoice=inv, reason="x", subtotal=1, tax_amount=0, amount=1
    )
    assert run_dunning(inv.due_date)["reminders_sent"] == 1


def test_failure_logged_and_retried(org_a):
    inv = _invoice(org_a)
    with mock.patch("billing.dunning.send_mail", side_effect=OSError("smtp down")):
        assert run_dunning(inv.due_date)["reminders_sent"] == 0
    fail = ActivityLog.objects.get(action="reminder_failed")
    assert fail.org_id.int == org_a.id and fail.entity_id.int == inv.id
    assert "smtp down" in fail.metadata["error"] and fail.created_at
    assert not InvoiceReminder.objects.exists()
    assert run_dunning(inv.due_date)["reminders_sent"] == 1


def test_send_log_has_org_object_and_tenant_isolation(org_a, org_b):
    ia = _invoice(org_a, "a@x.com")
    ib = _invoice(org_b, "b@x.com")
    run_dunning(ia.due_date, organization=org_a)
    assert [m.to for m in mail.outbox] == [["a@x.com"]]
    log = ActivityLog.objects.get(action="reminder_sent")
    assert log.org_id.int == org_a.id and log.entity_id.int == ia.id
    assert not InvoiceReminder.objects.filter(invoice=ib).exists()
