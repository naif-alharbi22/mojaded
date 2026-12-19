from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse

from billing.models import Invoice
from billing.renewals import run_renewals
from billing.services import PaymentError, delete_invoice
from common.testing import active_status, make_subscription
from subscriptions.models import SubscriptionStatus


def test_invoice_numbers_sequential_per_org(data_a, data_b, org_a):
    assert data_a[3].number == 1 and data_b[3].number == 1
    inv = Invoice.objects.create(
        organization=org_a, amount=Decimal("5"), due_date=date(2026, 3, 1)
    )
    assert inv.number == 2


def test_number_not_reused_after_delete(data_a, org_a):
    data_a[3].delete()
    inv = Invoice.objects.create(
        organization=org_a, amount=Decimal("5"), due_date=date(2026, 3, 1)
    )
    assert inv.number == 2


def test_renewal_creates_invoice_once(org_a):
    sub = make_subscription(org_a, status=active_status())
    today = sub.next_billing_date
    assert run_renewals(today)["invoices_created"] == 1
    assert run_renewals(today)["invoices_created"] == 0
    inv = Invoice.objects.get(subscription=sub)
    assert inv.organization_id == org_a.id and inv.due_date == today


def test_renewal_skips_not_due_and_inactive(org_a):
    sub = make_subscription(org_a, status=active_status())
    assert run_renewals(sub.next_billing_date - timedelta(days=1))["invoices_created"] == 0
    sub.status = SubscriptionStatus.objects.get_or_create(name="cancelled")[0]
    sub.save()
    assert run_renewals(sub.next_billing_date)["invoices_created"] == 0


def test_overdue_marks_invoice_and_subscription(org_a):
    sub = make_subscription(org_a, status=active_status())
    due = sub.next_billing_date
    run_renewals(due)
    res = run_renewals(due + timedelta(days=8))
    assert res["invoices_overdue"] == 1
    assert Invoice.objects.get(subscription=sub).status == "overdue"
    sub.refresh_from_db()
    assert sub.status.name == "past_due"


def test_within_grace_not_overdue(org_a):
    sub = make_subscription(org_a, status=active_status())
    run_renewals(sub.next_billing_date)
    assert run_renewals(sub.next_billing_date + timedelta(days=3))["invoices_overdue"] == 0


def test_delete_paid_rejected(data_a):
    inv = data_a[3]
    inv.status = "paid"
    inv.save()
    with pytest.raises(PaymentError):
        delete_invoice(inv)


def test_delete_view_and_cross_tenant(owner_client, data_a, data_b):
    other = data_b[3]
    owner_client.delete(reverse("billing:delete_invoice", args=[other.id]))
    assert Invoice.objects.filter(id=other.id).exists()
    r = owner_client.delete(reverse("billing:delete_invoice", args=[data_a[3].id]))
    assert r.status_code == 200
    assert not Invoice.objects.filter(id=data_a[3].id).exists()


def test_delete_requires_permission(viewer_client, data_a):
    viewer_client.delete(reverse("billing:delete_invoice", args=[data_a[3].id]))
    assert Invoice.objects.filter(id=data_a[3].id).exists()


def test_mark_paid_view_and_cross_tenant(owner_client, data_a, data_b):
    owner_client.post(reverse("billing:mark_paid", args=[data_b[3].id]))
    assert Invoice.objects.get(id=data_b[3].id).status == "pending"
    owner_client.post(reverse("billing:mark_paid", args=[data_a[3].id]))
    assert Invoice.objects.get(id=data_a[3].id).status == "paid"


def test_endpoint_requires_token(client, monkeypatch, org_a):
    url = reverse("run_renewals")
    monkeypatch.delenv("RENEWAL_JOB_TOKEN", raising=False)
    assert client.post(url).status_code == 404
    monkeypatch.setenv("RENEWAL_JOB_TOKEN", "s3cret")
    assert client.post(url).status_code == 403
    assert client.post(url, HTTP_AUTHORIZATION="Bearer wrong").status_code == 403
    assert client.get(url, HTTP_AUTHORIZATION="Bearer s3cret").status_code == 405
    r = client.post(url, HTTP_AUTHORIZATION="Bearer s3cret")
    assert r.status_code == 200 and "invoices_created" in r.json()
