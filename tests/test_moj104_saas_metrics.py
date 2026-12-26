import csv
import io
from datetime import date, datetime, timezone as dtz
from decimal import Decimal

import pytest
from django.utils import timezone

from accounts.models import Role
from activity.models import ActivityLog
from billing.models import CreditNote, Invoice
from customers.models import Customer
from dashboard.saas_metrics import CSV_HEADER, build_saas_metrics
from subscriptions.models import Plan, Subscription, SubscriptionStatus
from tests.conftest import make_member, make_org

pytestmark = pytest.mark.django_db
D = Decimal
TODAY = date(2026, 6, 15)


def sub(org, amount, start, cycle="monthly", status="active", cancelled=None,
        trial_end=None, cust="Acme", duration=1):
    c = Customer.objects.get_or_create(organization=org, name=cust)[0]
    p = Plan.objects.create(organization=org, name=f"p{Plan.objects.count()}",
                            amount=D(amount), billing_cycle=cycle)
    st = SubscriptionStatus.objects.get_or_create(name=status, organization=None)[0]
    s = Subscription.objects.create(organization=org, customer=c, plan=p, status=st,
                                    start_date=start, trial_end=trial_end,
                                    duration_months=duration)
    if cancelled:
        Subscription.objects.filter(pk=s.pk).update(
            cancelled_at=datetime(*cancelled, 12, 0, tzinfo=dtz.utc))
    return s


def fixtures(org):
    sub(org, "100", date(2026, 1, 1))                                    # A monthly
    sub(org, "1200", date(2026, 5, 10), cycle="yearly")                  # B yearly = 100/mo
    sub(org, "50", date(2026, 1, 1), status="cancelled", cancelled=(2026, 5, 20))  # C
    sub(org, "30", date(2026, 6, 1), trial_end=date(2026, 6, 20))        # D still in trial
    sub(org, "40", date(2026, 6, 1), trial_end=date(2026, 6, 10))        # E trial converted


def test_hand_computed_months():
    org, _ = make_org("h1")
    fixtures(org)
    r = build_saas_metrics(org, months=3, today=TODAY)
    apr, may, jun = r["months"]
    assert (apr["month"], apr["mrr"], apr["active"], apr["new_mrr"], apr["churned_mrr"]) == (
        "2026-04", D("150.00"), 2, D("0.00"), D("0.00"))
    assert apr["nrr"] == D("100.00") and apr["logo_churn"] == D("0.00")
    assert (may["mrr"], may["arr"], may["active"]) == (D("200.00"), D("2400.00"), 2)
    assert (may["new_mrr"], may["churned_mrr"]) == (D("100.00"), D("50.00"))
    assert (may["new_count"], may["churned_count"]) == (1, 1)
    assert may["logo_churn"] == D("50.00") and may["nrr"] == D("66.67")
    assert may["arpa"] == D("100.00")
    assert (jun["mrr"], jun["arr"], jun["active"]) == (D("240.00"), D("2880.00"), 3)
    assert jun["new_mrr"] == D("40.00") and jun["churned_mrr"] == D("0.00")
    assert jun["nrr"] == D("100.00") and jun["arpa"] == D("80.00")
    assert r["current"] is jun and r["currency"] == "SAR"


def test_non_active_status_excluded_now_and_empty_org():
    org, _ = make_org("h2")
    sub(org, "10", date(2026, 1, 1), status="paused")
    sub(org, "10", date(2026, 1, 1), status="expired")
    cur = build_saas_metrics(org, months=2, today=TODAY)["current"]
    assert cur["mrr"] == 0 and cur["active"] == 0 and cur["arpa"] == 0
    # they billed at the start of the month, so leaving "active" now counts as churn
    assert cur["logo_churn"] == D("100.00") and cur["nrr"] == D("0.00")
    empty, _ = make_org("h2b")
    cur = build_saas_metrics(empty, months=1, today=TODAY)["current"]
    assert cur["nrr"] is None and cur["logo_churn"] is None


def test_multi_month_duration_normalised():
    org, _ = make_org("h3")
    sub(org, "300", date(2026, 1, 1), duration=3)
    assert build_saas_metrics(org, months=1, today=TODAY)["current"]["mrr"] == D("100.00")


def test_net_revenue_excludes_vat_and_nets_credit_notes():
    org, _ = make_org("h4")
    today = timezone.localdate()
    inv = Invoice.objects.create(organization=org, amount=D("115.00"), tax_amount=D("15.00"),
                                 issue_date=today, due_date=today, status="credited")
    Invoice.objects.create(organization=org, amount=D("23.00"), tax_amount=D("3.00"),
                           issue_date=today, due_date=today)
    CreditNote.objects.create(organization=org, invoice=inv, number=1, reason="x",
                              subtotal=D("50.00"), tax_amount=D("7.50"), amount=D("57.50"))
    cur = build_saas_metrics(org, months=1, today=today)["current"]
    assert cur["net_revenue"] == D("70.00")  # 100 + 20 - 50
    inv.refresh_from_db()
    assert inv.amount == D("115.00") and inv.status == "credited"


def test_tenant_isolation_and_csv(client):
    a, owner = make_org("iso-a")
    b, _ = make_org("iso-b")
    sub(a, "10", date(2026, 1, 1), cust="A")
    sub(b, "999", date(2026, 1, 1), cust="B")
    assert build_saas_metrics(a, months=1, today=TODAY)["current"]["mrr"] == D("10.00")
    client.force_login(owner)
    resp = client.get("/reports/saas-metrics.csv")
    assert resp["Content-Disposition"].startswith("attachment")
    rows = list(csv.reader(io.StringIO(resp.content.decode().lstrip("\ufeff"))))
    assert rows[0] == CSV_HEADER and len(rows) == 13
    assert rows[-1][0] == "SAR" and rows[-1][2] == "10.00" and rows[-1][3] == "120.00"
    page = client.get("/reports/saas-metrics/").content.decode()
    assert "999" not in page and 'data-testid="mrr"' in page
    assert ActivityLog.objects.filter(org_id=a.id, metadata__report="saas_metrics").count() == 1


def test_permissions(client):
    org, _ = make_org("pm")
    assert client.get("/reports/saas-metrics/").status_code in (302, 403)
    Role.objects.create(organization=org, name="none", slug="none", permissions=[])
    client.force_login(make_member(org, "none", "np"))
    assert b'data-testid="mrr"' not in client.get("/reports/saas-metrics/").content
    assert "text/csv" not in client.get("/reports/saas-metrics.csv")["Content-Type"]
    client.force_login(make_member(org, "viewer", "v1"))
    assert client.get("/reports/saas-metrics/").status_code == 200


@pytest.mark.parametrize("lang,marker", [("en", "Net revenue retention"), ("ar", "صافي الاحتفاظ بالإيرادات")])
def test_languages(client, lang, marker):
    org, owner = make_org("l" + lang)
    client.force_login(owner)
    client.cookies["django_language"] = lang
    resp = client.get("/reports/saas-metrics/", HTTP_ACCEPT_LANGUAGE=lang)
    assert resp.status_code == 200 and marker in resp.content.decode()
