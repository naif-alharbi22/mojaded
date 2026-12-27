import csv
import io
from datetime import date
from decimal import Decimal

import pytest
from django.utils import timezone

from activity.models import ActivityLog
from billing.models import CreditNote, Invoice, Payment
from customers.models import Customer
from dashboard.statement import build_statement
from subscriptions.models import Plan, Subscription, SubscriptionStatus
from tests.conftest import make_org

pytestmark = pytest.mark.django_db
D = Decimal
TODAY = date(2026, 12, 27)


def cust(org, name="Acme"):
    return Customer.objects.get_or_create(organization=org, name=name)[0]


def inv(org, c, amount, day, status="pending"):
    p = Plan.objects.create(organization=org, name=f"p{Plan.objects.count()}",
                            amount=D(amount), billing_cycle="monthly")
    st = SubscriptionStatus.objects.get_or_create(name="active")[0]
    s = Subscription.objects.create(organization=org, customer=c, plan=p, status=st,
                                    start_date=date(2026, 1, 1))
    return Invoice.objects.create(organization=org, subscription=s, amount=D(amount),
                                  issue_date=day, due_date=day, status=status)


def pay(i, amount, day, ref=""):
    return Payment.objects.create(
        organization=i.organization, invoice=i, amount=D(amount), reference=ref,
        paid_at=timezone.make_aware(timezone.datetime(day.year, day.month, day.day, 12)))


def cn(i, amount, day):
    from unittest import mock
    n = CreditNote.objects.filter(organization=i.organization).count() + 1
    when = timezone.make_aware(timezone.datetime(day.year, day.month, day.day, 12))
    with mock.patch("django.utils.timezone.now", return_value=when):
        return CreditNote.objects.create(
            organization=i.organization, invoice=i, number=n, reason="r",
            subtotal=D(amount), amount=D(amount))


def test_running_balance_partial_payment_and_credit():
    org, _ = make_org("s1")
    c = cust(org)
    i1 = inv(org, c, "100.00", date(2026, 3, 1))
    i2 = inv(org, c, "50.50", date(2026, 3, 10))
    pay(i1, "30.00", date(2026, 3, 5))
    cn(i2, "10.25", date(2026, 3, 12))
    st = build_statement(org, c, date(2026, 1, 1), date(2026, 12, 31), TODAY)
    assert [r["balance"] for r in st["rows"]] == [
        D("100.00"), D("70.00"), D("120.50"), D("110.25")]
    assert st["opening_balance"] == D("0.00")
    assert st["closing_balance"] == D("110.25")
    assert st["closing_balance"] == sum(i.balance for i in Invoice.objects.filter(organization=org))


def test_opening_balance_mid_history():
    org, _ = make_org("s2")
    c = cust(org)
    i1 = inv(org, c, "100.00", date(2026, 1, 5))
    pay(i1, "40.00", date(2026, 2, 1))
    inv(org, c, "25.00", date(2026, 4, 1))
    st = build_statement(org, c, date(2026, 3, 1), date(2026, 12, 31), TODAY)
    assert st["opening_balance"] == D("60.00")
    assert [r["balance"] for r in st["rows"]] == [D("85.00")]
    # events after the range end are excluded
    st = build_statement(org, c, date(2026, 3, 1), date(2026, 3, 31), TODAY)
    assert st["rows"] == [] and st["closing_balance"] == D("60.00")


def test_never_below_zero_per_invoice():
    org, _ = make_org("s3")
    c = cust(org)
    i1 = inv(org, c, "100.00", date(2026, 3, 1))
    i2 = inv(org, c, "50.00", date(2026, 3, 2))
    cn(i1, "100.00", date(2026, 3, 3))
    pay(i1, "40.00", date(2026, 3, 4))      # over-payment on a fully credited invoice
    pay(i2, "80.00", date(2026, 3, 5))      # over-payment
    st = build_statement(org, c, date(2026, 1, 1), date(2026, 12, 31), TODAY)
    assert st["closing_balance"] == D("0.00")
    assert min(r["balance"] for r in st["rows"]) >= 0
    assert [r["credit"] for r in st["rows"]][-2:] == [D("0.00"), D("50.00")]


def test_reversal_restores_balance():
    org, _ = make_org("s4")
    c = cust(org)
    i1 = inv(org, c, "100.00", date(2026, 3, 1))
    p = pay(i1, "100.00", date(2026, 3, 2))
    Payment.objects.create(organization=org, invoice=i1, amount=D("-100.00"), reverses=p,
                           paid_at=timezone.now())
    st = build_statement(org, c, date(2026, 1, 1), date(2026, 12, 31), date.today())
    assert st["closing_balance"] == i1.balance == D("100.00")


def test_tenant_isolation_and_csv_and_log(client):
    org, owner = make_org("s5")
    other, _ = make_org("s6")
    c = cust(org)
    i1 = inv(org, c, "100.00", date(2026, 3, 1))
    pay(i1, "30.00", date(2026, 3, 5), ref="REF-1")
    oc = cust(other, "Other")
    client.force_login(owner)
    assert client.get(f"/reports/statement/{oc.id}/").status_code == 404
    assert client.get(f"/reports/statement/{oc.id}.csv").status_code == 404
    q = "?date_from=2026-01-01&date_to=2026-12-31"
    page = client.get(f"/reports/statement/{c.id}/{q}")
    assert page.status_code == 200 and b"70.00" in page.content
    resp = client.get(f"/reports/statement/{c.id}.csv{q}")
    assert resp.status_code == 200 and "text/csv" in resp["Content-Type"]
    rows = list(csv.reader(io.StringIO(resp.content.decode("utf-8-sig"))))
    assert rows[0][0] == "date"
    assert rows[1][1] == "opening_balance"
    assert [r[6] for r in rows[1:]] == ["0.00", "100.00", "70.00", "70.00"]
    assert any("REF-1" in r for r in rows)
    log = ActivityLog.objects.filter(org_id=org.id, entity_id=c.id).order_by("created_at")
    assert [l.metadata["action"] for l in log] == ["view", "export"]
    assert log[0].user_id == owner.id
    assert log[1].metadata["date_from"] == "2026-01-01"
    assert not ActivityLog.objects.filter(org_id=other.id, entity_id=oc.id).exists()


def test_requires_login(client):
    org, _ = make_org("s7")
    c = cust(org)
    assert client.get(f"/reports/statement/{c.id}/").status_code in (302, 403)
    assert client.get(f"/reports/statement/{c.id}.csv").status_code in (302, 403)
