import csv
import io
from datetime import date, timedelta
from decimal import Decimal

import pytest

from activity.models import ActivityLog
from billing.models import CreditNote, Invoice, Payment
from customers.models import Customer
from dashboard.ar_aging import bucket_for, build_ar_aging
from subscriptions.models import Plan, Subscription, SubscriptionStatus
from tests.conftest import make_member, make_org

pytestmark = pytest.mark.django_db
AS_OF = date(2026, 6, 30)


def inv(org, amount, days_over, cust="Acme", status="pending"):
    c = Customer.objects.get_or_create(organization=org, name=cust)[0]
    p = Plan.objects.create(organization=org, name=f"p{Plan.objects.count()}",
                            amount=amount, billing_cycle="monthly")
    st = SubscriptionStatus.objects.get_or_create(name="active")[0]
    s = Subscription.objects.create(organization=org, customer=c, plan=p, status=st,
                                    start_date=date(2026, 1, 1))
    return Invoice.objects.create(organization=org, subscription=s, amount=Decimal(amount),
                                  due_date=AS_OF - timedelta(days=days_over), status=status)


@pytest.mark.parametrize("days,b", [
    (-5, "current"), (0, "current"), (1, "1_30"), (30, "1_30"), (31, "31_60"),
    (60, "31_60"), (61, "61_90"), (90, "61_90"), (91, "90_plus"),
])
def test_bucket_edges(days, b):
    assert bucket_for(days) == b


def test_buckets_totals_and_exclusions():
    org, _ = make_org("agg")
    inv(org, "100.00", 0)
    inv(org, "200.00", 30)
    inv(org, "300.00", 31, status="overdue")
    inv(org, "400.00", 91, cust="Beta")
    inv(org, "999.00", 10, status="paid")
    inv(org, "999.00", 10, status="cancelled")
    inv(org, "999.00", 10, status="credited")
    r = build_ar_aging(org, AS_OF)
    t = r["tables"][0]
    assert t["totals"]["current"] == Decimal("100.00")
    assert t["totals"]["1_30"] == Decimal("200.00")
    assert t["totals"]["31_60"] == Decimal("300.00")
    assert t["totals"]["90_plus"] == Decimal("400.00")
    assert t["total"] == sum(t["totals"].values()) == Decimal("1000.00")
    assert [x["customer"] for x in t["rows"]] == ["Acme", "Beta"]
    assert all(isinstance(x["total"], Decimal) for x in t["rows"])


def test_netting_credit_and_payment():
    org, _ = make_org("net")
    a = inv(org, "100.00", 5)
    CreditNote.objects.create(organization=org, invoice=a, amount=Decimal("30.00"),
                              subtotal=Decimal("30.00"), reason="x")
    b = inv(org, "100.00", 5, status="partially_paid")
    Payment.objects.create(organization=org, invoice=b, amount=Decimal("40.00"))
    c = inv(org, "100.00", 5)  # fully credited but still flagged pending: zero balance
    CreditNote.objects.create(organization=org, invoice=c, amount=Decimal("100.00"),
                              subtotal=Decimal("100.00"), reason="x")
    t = build_ar_aging(org, AS_OF)["tables"][0]
    assert t["total"] == Decimal("130.00")


def test_multi_currency_separate_tables(monkeypatch):
    org, _ = make_org("mc")
    inv(org, "10.00", 1)
    inv(org, "20.00", 1)
    ids = list(Invoice.objects.values_list("id", flat=True))
    monkeypatch.setattr("dashboard.ar_aging.currency_of",
                        lambda i: "USD" if i.id == ids[0] else "SAR")
    tables = build_ar_aging(org, AS_OF)["tables"]
    assert {t["currency"]: t["total"] for t in tables} == {"SAR": Decimal("20.00"), "USD": Decimal("10.00")}


def test_tenant_isolation(client):
    a, owner = make_org("isoa")
    b, _ = make_org("isob")
    inv(a, "10.00", 1)
    inv(b, "7777.00", 1, cust="OtherOrgCust")
    assert build_ar_aging(a, AS_OF)["tables"][0]["total"] == Decimal("10.00")
    client.force_login(owner)
    for url in ("/reports/ar-aging/", "/reports/ar-aging.csv"):
        body = client.get(url).content
        assert b"7777" not in body and b"OtherOrgCust" not in body


def test_csv_matches_page_safe_and_logged(client):
    org, owner = make_org("csv")
    inv(org, "50.00", 10, cust="=HYPERLINK(1)")
    client.force_login(owner)
    resp = client.get("/reports/ar-aging.csv?as_of=2026-06-30")
    rows = list(csv.reader(io.StringIO(resp.content.decode().lstrip("\ufeff"))))
    assert rows[0][:3] == ["currency", "customer", "current"]
    assert rows[1][1] == "'=HYPERLINK(1)" and rows[1][3] == "50.00" and rows[-1][1] == "TOTAL"
    assert b"50.00" in client.get("/reports/ar-aging/?as_of=2026-06-30").content
    logs = ActivityLog.objects.filter(org_id=org.id, entity_type="report")
    assert {lg.metadata["action"] for lg in logs} == {"export", "view"}
    lg = logs.first()
    assert lg.user_id == owner.id and lg.metadata["filters"] == {"as_of": "2026-06-30"}


def test_permissions(client):
    from accounts.models import Role
    org, owner = make_org("perm")
    assert client.get("/reports/ar-aging/").status_code in (302, 403)
    assert client.get("/reports/ar-aging.csv").status_code in (302, 403)
    Role.objects.create(organization=org, name="none", slug="none", permissions=[])
    user = make_member(org, "none", "noperm")
    client.force_login(user)
    assert b"Revenue" not in client.get("/reports/ar-aging/").content and b"ar-table" not in client.get("/reports/ar-aging/").content
    assert "text/csv" not in client.get("/reports/ar-aging.csv")["Content-Type"]
    assert not ActivityLog.objects.filter(org_id=org.id, entity_type="report").exists()
    client.force_login(make_member(org, "viewer", "v1"))
    assert client.get("/reports/ar-aging/").status_code == 200


@pytest.mark.parametrize("lang,marker", [("en", "Accounts receivable aging"), ("ar", "أعمار الذمم المدينة")])
def test_languages(client, lang, marker):
    org, owner = make_org("l" + lang)
    client.force_login(owner)
    client.cookies["django_language"] = lang
    resp = client.get("/reports/ar-aging/", HTTP_ACCEPT_LANGUAGE=lang)
    assert resp.status_code == 200 and marker in resp.content.decode()
