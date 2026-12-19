import csv
import io
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from billing.models import Invoice
from customers.models import Customer
from dashboard.reports import build_report, csv_safe
from subscriptions.models import Plan, Subscription, SubscriptionStatus
from tests.conftest import make_member, make_org

pytestmark = pytest.mark.django_db


def st(name):
    return SubscriptionStatus.objects.get_or_create(name=name)[0]


def sub(org, amount, cycle="monthly", status="active", plan="P", cust="C", duration=1):
    c = Customer.objects.create(organization=org, name=cust)
    p = Plan.objects.get_or_create(
        organization=org, name=plan,
        defaults={"amount": amount, "billing_cycle": cycle})[0]
    return Subscription.objects.create(
        organization=org, customer=c, plan=p, amount=Decimal(amount),
        subscription_type=cycle, duration_months=duration,
        start_date=date(2026, 1, 1), status=st(status))


def test_mrr_arr_normalises_yearly_and_fixtures():
    org, _ = make_org("m1")
    sub(org, "100.00")                      # 100/mo
    sub(org, "1200.00", cycle="yearly")     # 100/mo
    sub(org, "600.00", cycle="monthly", duration=6)  # 100/mo
    sub(org, "999.00", status="cancelled")  # excluded
    r = build_report(org)
    assert r["mrr"] == Decimal("300.00")
    assert r["arr"] == Decimal("3600.00")
    assert r["active_count"] == 3


def test_revenue_by_plan():
    org, _ = make_org("m2")
    sub(org, "100.00", plan="Basic")
    sub(org, "100.00", plan="Basic")
    sub(org, "2400.00", cycle="yearly", plan="Pro")
    rows = {r["plan"]: r for r in build_report(org)["revenue_by_plan"]}
    assert rows["Basic"]["mrr"] == Decimal("200.00") and rows["Basic"]["count"] == 2
    assert rows["Pro"]["mrr"] == Decimal("200.00") and rows["Pro"]["arr"] == Decimal("2400.00")


def test_churn_rate_by_month():
    org, _ = make_org("m3")
    now = timezone.now()
    this_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    old = this_start - timedelta(days=45)
    a = sub(org, "10")
    b = sub(org, "10")
    c = sub(org, "10")
    d = sub(org, "10")
    Subscription.objects.filter(pk__in=[a.pk, b.pk, c.pk, d.pk]).update(created_at=old)
    Subscription.objects.filter(pk=a.pk).update(
        status=st("cancelled"), cancelled_at=this_start + timedelta(hours=1))
    e = sub(org, "10")  # new this month
    r = build_report(org, today=timezone.localdate())
    cur = r["monthly"][-1]
    assert cur["start_active"] == 4 and cur["churned"] == 1 and cur["new"] == 1
    assert cur["churn_rate"] == Decimal("25.00")
    assert r["churned_count"] == 1 and r["new_count"] == 1 and e


def test_tenant_isolation_report_and_csv(client):
    a, owner_a = make_org("ta")
    b, _ = make_org("tb")
    sub(a, "10", cust="mine")
    sub(b, "500", cust="theirs")
    client.force_login(owner_a)
    assert build_report(a)["mrr"] == Decimal("10.00")
    body = client.get("/reports/subscriptions.csv").content.decode()
    assert "mine" in body and "theirs" not in body
    assert client.get("/reports/").status_code == 200


def test_invoice_csv_scoped(client):
    a, owner_a = make_org("ia")
    b, _ = make_org("ib")
    sa, sb = sub(a, "10", cust="ca"), sub(b, "10", cust="cb")
    for s, o in ((sa, a), (sb, b)):
        Invoice.objects.create(organization=o, subscription=s, amount=Decimal("10"),
                               due_date=date(2026, 2, 1))
    client.force_login(owner_a)
    resp = client.get("/reports/invoices.csv")
    assert resp["Content-Type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(resp.content.decode().lstrip("\ufeff"))))
    assert len(rows) == 2 and rows[1][1] == "ca"


def test_csv_escaping(client):
    org, owner = make_org("esc")
    sub(org, "10", cust='=HYPERLINK("x"),"quoted", comma\nnewline')
    sub(org, "10", cust="+cmd")
    client.force_login(owner)
    text = client.get("/reports/subscriptions.csv").content.decode().lstrip("\ufeff")
    rows = list(csv.reader(io.StringIO(text)))
    names = [r[1] for r in rows[1:]]
    assert '\'=HYPERLINK("x"),"quoted", comma\nnewline' in names
    assert "'+cmd" in names
    assert csv_safe("plain") == "plain" and csv_safe(None) == ""


def test_requires_permission_and_login(client):
    org, owner = make_org("perm")
    assert client.get("/reports/").status_code in (302, 401, 403)
    from accounts.models import Role
    role = Role.objects.create(organization=org, name="r", slug="r", permissions=[])
    from accounts.models import User
    u = User.objects.create_user(username="np", password="x", organization=org, role=role)
    client.force_login(u)
    for url in ("/reports/subscriptions.csv", "/reports/invoices.csv"):
        r = client.get(url)
        assert not r["Content-Type"].startswith("text/csv")
        assert "attachment" not in r.get("Content-Disposition", "")
    assert "report" not in (client.get("/reports/").context or {})
