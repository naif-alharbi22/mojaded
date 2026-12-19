from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from billing.models import CreditNote, Invoice
from customers.models import Customer
from dashboard.metrics import (
    compute_logo_churn, compute_mrr, compute_overdue_ar, normalise_monthly)
from subscriptions.models import Plan, Subscription, SubscriptionStatus
from tests.conftest import make_org

pytestmark = pytest.mark.django_db
TODAY = date(2026, 6, 15)


def sub(org, amount, cycle="monthly", status="active", duration=1, cust=None, cancelled=None):
    c = cust or Customer.objects.create(organization=org, name="C")
    p = Plan.objects.create(organization=org, name=f"p{Plan.objects.count()}",
                            amount=amount, billing_cycle=cycle)
    s = Subscription.objects.create(
        organization=org, customer=c, plan=p, duration_months=duration,
        start_date=date(2026, 1, 1),
        status=SubscriptionStatus.objects.get_or_create(name=status)[0])
    if cancelled:
        s.cancelled_at = cancelled
        s.save()
    return s


def inv(org, amount, status="pending", due=TODAY - timedelta(days=5), credit=None):
    i = Invoice.objects.create(organization=org, amount=Decimal(amount), due_date=due, status=status)
    if credit:
        CreditNote.objects.create(organization=org, invoice=i, number=Invoice.objects.count(),
                                  reason="r", subtotal=credit, amount=credit)
    return i


def test_normalise_cycles():
    assert normalise_monthly(100, "monthly") == Decimal(100)
    assert normalise_monthly(300, "quarterly") == Decimal(100)
    assert normalise_monthly(1200, "yearly") == Decimal(100)
    assert round(normalise_monthly(10, "weekly"), 2) == Decimal("43.33")
    assert normalise_monthly(600, "monthly", 6) == Decimal(100)


def test_mrr_excludes_inactive():
    org, _ = make_org("mm1")
    sub(org, "100.00")
    sub(org, "1200.00", cycle="yearly")
    sub(org, "999", status="cancelled")
    sub(org, "999", status="paused")
    assert compute_mrr(org) == Decimal("200.00")


def test_overdue_ar_net_of_credits_never_negative():
    org, _ = make_org("mm2")
    inv(org, "100.00")
    inv(org, "100.00", status="overdue", credit="30.00")
    inv(org, "50.00", credit="50.00")           # fully credited -> 0
    inv(org, "100.00", status="paid")           # excluded
    inv(org, "100.00", due=TODAY)               # not past due
    inv(org, "100.00", status="cancelled")      # excluded
    assert compute_overdue_ar(org, TODAY) == Decimal("170.00")
    assert compute_overdue_ar(make_org("mm2b")[0], TODAY) == Decimal("0.00")


def test_overdue_ar_over_credited_clamped():
    org, _ = make_org("mm3")
    i = inv(org, "10.00")
    CreditNote.objects.create(organization=org, invoice=i, number=1, reason="r",
                              subtotal=15, amount=15)
    assert compute_overdue_ar(org, TODAY) == Decimal("0.00")


def test_logo_churn():
    org, _ = make_org("mm4")
    now = timezone.now()
    old = now - timedelta(days=90)
    cs = [Customer.objects.create(organization=org, name=f"c{i}") for i in range(4)]
    for c in cs:
        s = sub(org, "10", cust=c)
        Subscription.objects.filter(pk=s.pk).update(created_at=old)
    Subscription.objects.filter(customer=cs[0]).update(cancelled_at=now - timedelta(days=5))
    Subscription.objects.filter(customer=cs[1]).update(cancelled_at=now - timedelta(days=60))
    lost, base, pct = compute_logo_churn(org, now)
    assert (lost, base) == (1, 3)  # c1 churned before the window -> not in base
    assert pct == Decimal("33.33")
    assert compute_logo_churn(make_org("mm4b")[0], now) == (0, 0, None)


def test_tenant_isolation_and_query_count():
    a, _ = make_org("mm5a")
    b, _ = make_org("mm5b")
    sub(b, "500")
    inv(b, "500")
    assert compute_mrr(a) == 0 and compute_overdue_ar(a, TODAY) == 0
    for _ in range(5):
        sub(a, "10")
        inv(a, "10", credit="1.00")
    with CaptureQueriesContext(connection) as ctx:
        compute_mrr(a); compute_logo_churn(a); compute_overdue_ar(a, TODAY)
    assert len(ctx) <= 3


def test_dashboard_renders_ar_en(client):
    org, owner = make_org("mm6")
    sub(org, "120.00")
    client.force_login(owner)
    en = client.get("/dashboard/", HTTP_ACCEPT_LANGUAGE="en").content.decode()
    assert "Overdue receivables" in en and "120.00" in en
    ar = client.get("/dashboard/", HTTP_ACCEPT_LANGUAGE="ar").content.decode()
    assert "المستحقات المتأخرة" in ar and "Overdue receivables" not in ar
