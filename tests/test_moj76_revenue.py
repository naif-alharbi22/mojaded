import csv
import io
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from activity.models import ActivityLog
from billing.models import CreditNote, Invoice
from customers.models import Customer
from dashboard.revenue import build_revenue_report
from subscriptions.models import Plan, Subscription, SubscriptionStatus
from tests.conftest import make_org

pytestmark = pytest.mark.django_db


def sub(org, amount, cycle="monthly", status="active", cust="C", duration=1, trial_end=None):
    c = Customer.objects.create(organization=org, name=cust)
    p = Plan.objects.create(organization=org, name=f"p{Plan.objects.count()}",
                            amount=amount, billing_cycle=cycle)
    st = SubscriptionStatus.objects.get_or_create(name=status)[0]
    return Subscription.objects.create(
        organization=org, customer=c, plan=p, duration_months=duration,
        start_date=date(2026, 1, 1), status=st, trial_end=trial_end)


@pytest.mark.parametrize("cycle,amount,expected", [
    ("monthly", "100.00", "100.00"),
    ("yearly", "1200.00", "100.00"),
    ("quarterly", "300.00", "100.00"),
    ("weekly", "10.00", "43.33"),
])
def test_mrr_each_interval(cycle, amount, expected):
    org, _ = make_org("iv" + cycle)
    sub(org, amount, cycle=cycle)
    assert build_revenue_report(org)["mrr"] == Decimal(expected)


def test_exclusions_and_arpa():
    org, _ = make_org("ex")
    sub(org, "100.00")
    sub(org, "300.00")
    for s in ("cancelled", "expired", "trial", "paused"):
        sub(org, "999.00", status=s)
    sub(org, "999.00", trial_end=timezone.localdate() + timedelta(days=5))
    r = build_revenue_report(org)
    assert r["mrr"] == Decimal("400.00") and r["arpa"] == Decimal("200.00")
    assert r["active_count"] == 2
    assert isinstance(r["mrr"], Decimal)


def test_empty_org():
    org, _ = make_org("empty")
    r = build_revenue_report(org)
    assert r["mrr"] == Decimal("0.00") and r["arpa"] == Decimal("0.00")
    assert r["logo_churn"] is None


def test_credit_notes_and_vat_do_not_change_mrr():
    org, _ = make_org("cn")
    s = sub(org, "100.00")
    before = build_revenue_report(org)["mrr"]
    inv = Invoice.objects.create(organization=org, subscription=s, amount=Decimal("115"),
                                 due_date=date(2026, 2, 1))
    CreditNote.objects.create(organization=org, invoice=inv, amount=Decimal("50"), subtotal=Decimal("43.48"), tax_amount=Decimal("6.52"))
    assert build_revenue_report(org)["mrr"] == before == Decimal("100.00")


def test_new_and_churned_per_month():
    org, _ = make_org("ch")
    a, b = sub(org, "10"), sub(org, "10")
    start = timezone.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    Subscription.objects.filter(pk__in=[a.pk, b.pk]).update(created_at=start - timedelta(days=40))
    Subscription.objects.filter(pk=a.pk).update(cancelled_at=start + timedelta(hours=2))
    sub(org, "10")
    cur = build_revenue_report(org)["months"][-1]
    assert cur["new"] == 1 and cur["churned"] == 1
    assert cur["logo_churn"] == Decimal("50.00")


def test_isolation_page_and_csv(client):
    a, owner = make_org("isoa")
    b, _ = make_org("isob")
    sub(a, "10")
    sub(b, "5000")
    assert build_revenue_report(a)["mrr"] == Decimal("10.00")
    client.force_login(owner)
    assert b"5000" not in client.get("/reports/revenue/").content
    assert b"5000" not in client.get("/reports/revenue.csv").content


def test_csv_matches_page_and_logs(client):
    org, owner = make_org("csvx")
    sub(org, "1200.00", cycle="yearly")
    client.force_login(owner)
    resp = client.get("/reports/revenue.csv")
    assert resp["Content-Type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(resp.content.decode().lstrip("\ufeff"))))
    assert rows[0][0] == "month" and len(rows) == 13
    assert rows[-1][1] == "100.00" and rows[-1][3] == "100.00"
    assert b"100.00" in client.get("/reports/revenue/").content
    log = ActivityLog.objects.get(org_id=org.id, action="exported", entity_type="report")
    assert log.user_id == owner.id


@pytest.mark.parametrize("lang,marker", [("en", "Revenue metrics"), ("ar", "مؤشرات الإيرادات")])
def test_view_smoke_languages(client, lang, marker):
    org, owner = make_org("l" + lang)
    sub(org, "10")
    client.force_login(owner)
    client.cookies["django_language"] = lang
    resp = client.get("/reports/revenue/", HTTP_ACCEPT_LANGUAGE=lang)
    assert resp.status_code == 200 and marker in resp.content.decode()
