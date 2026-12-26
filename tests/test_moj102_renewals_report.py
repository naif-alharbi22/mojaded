import csv
import io
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from accounts.models import Role
from activity.models import ActivityLog
from billing.models import Invoice
from customers.models import Customer
from dashboard.renewals_report import CSV_HEADER, build_renewals
from subscriptions.models import Plan, Subscription, SubscriptionStatus
from tests.conftest import make_member, make_org

pytestmark = pytest.mark.django_db
D = Decimal
TODAY = timezone.localdate()


def sub(org, amount, days, status="active", cust="Acme", **kw):
    c = Customer.objects.get_or_create(organization=org, name=cust)[0]
    p = Plan.objects.create(organization=org, name=f"p{Plan.objects.count()}",
                            amount=D(amount), billing_cycle="monthly")
    st = SubscriptionStatus.objects.get_or_create(name=status, organization=None)[0]
    s = Subscription.objects.create(
        organization=org, customer=c, plan=p, status=st, start_date=date(2026, 1, 1), **kw)
    # save() derives next_billing_date, so pin it directly
    Subscription.objects.filter(pk=s.pk).update(next_billing_date=TODAY + timedelta(days=days))
    s.refresh_from_db()
    return s


def test_window_vat_and_exclusions():
    org, _ = make_org("w1")
    org.vat_rate = D("15")
    org.save()
    sub(org, "100.01", 0)
    sub(org, "50.00", 30)
    sub(org, "10.00", 31)            # outside window
    sub(org, "10.00", -1)            # already due
    sub(org, "10.00", 5, cancel_at_period_end=True)
    sub(org, "10.00", 5, pause_at_period_end=True)
    sub(org, "10.00", 5, status="paused")
    r = build_renewals(org, TODAY)
    assert [x["total"] for x in r["rows"]] == [D("115.01"), D("57.50")]
    assert r["rows"][0]["net"] == D("100.01") and r["rows"][0]["vat"] == D("15.00")
    assert r["renewal_total"] == D("172.51")


def test_matches_invoice_logic():
    from billing.services import create_invoice
    org, _ = make_org("w2")
    org.vat_rate = D("15")
    org.save()
    s = sub(org, "33.33", 3, credit_balance=D("3.33"))
    expected = build_renewals(org, TODAY)["rows"][0]["total"]
    assert create_invoice(s).amount == expected == D("34.50")


def test_zero_rated_customer_no_vat():
    org, _ = make_org("w3")
    org.vat_rate = D("15")
    org.save()
    s = sub(org, "20.00", 2)
    Customer.objects.filter(pk=s.customer_id).update(vat_treatment="zero_rated")
    assert build_renewals(org, TODAY)["rows"][0]["total"] == D("20.00")


def test_at_risk_total_past_due_only_net_of_payments():
    org, _ = make_org("w4")
    pd = sub(org, "10.00", -10, status="past_due")
    ok = sub(org, "10.00", -10)
    Invoice.objects.create(organization=org, subscription=pd, amount=D("40.00"),
                           due_date=TODAY, status="overdue")
    Invoice.objects.create(organization=org, subscription=pd, amount=D("5.50"),
                           due_date=TODAY, status="paid")
    Invoice.objects.create(organization=org, subscription=ok, amount=D("99.00"),
                           due_date=TODAY, status="overdue")
    r = build_renewals(org, TODAY)
    assert r["at_risk_total"] == D("40.00") and r["at_risk_invoices"] == 1


def test_tenant_isolation(client):
    a, owner_a = make_org("iso-a")
    b, _ = make_org("iso-b")
    sub(a, "10.00", 2, cust="A-cust")
    sub(b, "999.00", 2, cust="B-cust")
    pb = sub(b, "1.00", -3, status="past_due")
    Invoice.objects.create(organization=b, subscription=pb, amount=D("777.00"),
                           due_date=TODAY, status="overdue")
    r = build_renewals(a, TODAY)
    assert len(r["rows"]) == 1 and r["at_risk_total"] == 0
    client.force_login(owner_a)
    page = client.get("/reports/renewals/").content.decode()
    csvtxt = client.get("/reports/renewals.csv").content.decode()
    for txt in (page, csvtxt):
        assert "B-cust" not in txt and "999" not in txt and "777" not in txt


def test_csv_decimals_safe_logged(client):
    org, owner = make_org("c1")
    sub(org, "10.5", 4, cust="=HYPERLINK(1)")
    client.force_login(owner)
    resp = client.get("/reports/renewals.csv")
    assert resp["Content-Disposition"].startswith("attachment")
    rows = list(csv.reader(io.StringIO(resp.content.decode().lstrip("\ufeff"))))
    assert rows[0] == CSV_HEADER
    assert rows[1][1] == "'=HYPERLINK(1)" and rows[1][5:] == ["10.50", "1.58", "12.08"]
    assert rows[-2][1] == "TOTAL" and rows[-2][-1] == "12.08"
    assert rows[-1][1] == "AT_RISK_PAST_DUE" and rows[-1][-1] == "0.00"
    assert b"12.08" in client.get("/reports/renewals/").content
    logs = ActivityLog.objects.filter(org_id=org.id, entity_type="report")
    assert {lg.metadata["action"] for lg in logs} == {"export", "view"}


def test_permissions(client):
    org, _ = make_org("pm")
    assert client.get("/reports/renewals/").status_code in (302, 403)
    Role.objects.create(organization=org, name="none", slug="none", permissions=[])
    client.force_login(make_member(org, "none", "np"))
    assert "text/csv" not in client.get("/reports/renewals.csv")["Content-Type"]
    assert b"renewal-total" not in client.get("/reports/renewals/").content
    client.force_login(make_member(org, "viewer", "v1"))
    assert client.get("/reports/renewals/").status_code == 200


@pytest.mark.parametrize("lang,marker", [("en", "Upcoming renewals"), ("ar", "التجديدات القادمة")])
def test_languages(client, lang, marker):
    org, owner = make_org("l" + lang)
    client.force_login(owner)
    client.cookies["django_language"] = lang
    resp = client.get("/reports/renewals/", HTTP_ACCEPT_LANGUAGE=lang)
    assert resp.status_code == 200 and marker in resp.content.decode()
