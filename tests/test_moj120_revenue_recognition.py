import csv
import io
from datetime import date, datetime, timezone as dt_tz
from decimal import Decimal
from unittest import mock

import pytest

from activity.models import ActivityLog
from billing.models import Invoice
from billing.services import create_credit_note
from dashboard.revenue_recognition import (
    CSV_HEADER, allocate, build_report, parse_month, service_period,
)
from tests.conftest import make_org

pytestmark = pytest.mark.django_db
D = Decimal


def inv(org, net, start=None, end=None, issue=None, vat="0.00", **kw):
    net = D(net)
    tax = D(vat)
    start = start or date(2026, 1, 1)
    return Invoice.objects.create(
        organization=org, amount=net + tax, subtotal=net, tax_amount=tax,
        issue_date=issue or start, due_date=start, service_start=start,
        service_end=end, invoice_type="manual", **kw)


def credit(invoice, gross, on):
    when = datetime(on.year, on.month, on.day, 12, tzinfo=dt_tz.utc)
    with mock.patch("django.utils.timezone.now", return_value=when):
        return create_credit_note(invoice, reason="t", amount=D(gross))


def rows(org, frm="2026-01", to="2026-12"):
    r = build_report(org, parse_month(frm), parse_month(to), today=date(2026, 6, 1))
    return {x["month"]: x for x in r["rows"]}, r


def test_allocate_remainder_to_last():
    parts = allocate(D("100.00"), [1, 1, 1])
    assert parts == [D("33.33"), D("33.33"), D("33.34")]
    assert sum(parts) == D("100.00")


def test_annual_spreads_evenly_and_reconciles():
    org, _ = make_org("a1")
    inv(org, "1200.00", date(2026, 1, 1), date(2026, 12, 31))
    # 2026 is not a leap year: daily-exact => 365 days
    m, r = rows(org)
    assert m["2026-01"]["recognised"] == D("101.92")  # 1200*31/365
    assert m["2026-02"]["recognised"] == D("92.05")  # 1200*28/365
    assert r["totals"]["recognised"] == D("1200.00")
    assert m["2026-01"]["billed"] == D("1200.00")
    assert m["2026-12"]["closing"] == D("0.00")
    assert m["2026-01"]["closing"] == D("1200.00") - D("101.92")


def test_partial_months_daily_exact():
    org, _ = make_org("a2")
    inv(org, "300.00", date(2026, 1, 16), date(2026, 3, 15))  # 16+28+15 = 59 days
    m, r = rows(org)
    assert m["2026-01"]["recognised"] == D("81.36")   # 300*16/59
    assert m["2026-02"]["recognised"] == D("142.37")  # 300*28/59
    assert m["2026-03"]["recognised"] == D("76.27")   # remainder
    assert r["totals"]["recognised"] == D("300.00")


def test_vat_excluded():
    org, _ = make_org("a3")
    inv(org, "100.00", date(2026, 1, 1), date(2026, 1, 31), vat="15.00")
    m, r = rows(org)
    assert r["totals"]["billed"] == D("100.00")
    assert m["2026-01"]["recognised"] == D("100.00")


def test_credit_note_reverses_unrecognised_part_only():
    org, _ = make_org("a4")
    i = inv(org, "1200.00", date(2026, 1, 1), date(2026, 12, 31))
    before, _ = rows(org)
    credit(i, "600.00", date(2026, 6, 30))
    m, r = rows(org)
    # months up to June are not restated
    for k in ("2026-01", "2026-02", "2026-06"):
        assert m[k]["recognised"] == before[k]["recognised"]
    assert m["2026-06"]["credited"] == D("600.00")
    assert m["2026-12"]["closing"] == D("0.00")
    assert r["totals"]["recognised"] == D("1200.00") - D("600.00")
    # the future months were scaled proportionally (July: 31/184 of the rest)
    assert m["2026-07"]["recognised"] < before["2026-07"]["recognised"]


def test_credit_excess_over_unrecognised_is_negative_revenue():
    org, _ = make_org("a5")
    i = inv(org, "300.00", date(2026, 1, 1), date(2026, 3, 31))
    credit(i, "300.00", date(2026, 3, 31))  # full credit on the last day
    m, r = rows(org)
    assert m["2026-03"]["recognised"] < 0
    assert r["totals"]["recognised"] == D("0.00")
    assert m["2026-03"]["closing"] == D("0.00")


def test_credit_before_service_start_cancels_future():
    org, _ = make_org("a6")
    i = inv(org, "300.00", date(2026, 3, 1), date(2026, 5, 31), issue=date(2026, 1, 10))
    credit(i, "300.00", date(2026, 2, 1))
    m, r = rows(org)
    assert r["totals"]["recognised"] == D("0.00")
    assert all(x["recognised"] == 0 for x in m.values())
    assert m["2026-12"]["closing"] == D("0.00")


def test_credit_never_exceeds_invoice_and_invoice_not_modified():
    org, _ = make_org("a7")
    i = inv(org, "100.00", date(2026, 1, 1), date(2026, 1, 31))
    credit(i, "100.00", date(2026, 1, 20))
    snap = Invoice.objects.values().get(pk=i.pk)
    m, r = rows(org)
    assert r["totals"]["recognised"] == D("0.00")
    assert r["totals"]["credited"] == D("100.00")
    assert Invoice.objects.values().get(pk=i.pk) == snap


def test_legacy_invoice_without_period_uses_cycle_or_issue_date():
    org, _ = make_org("a8")
    i = Invoice.objects.create(organization=org, amount=D("50.00"), subtotal=D("50.00"),
                               issue_date=date(2026, 2, 5), due_date=date(2026, 2, 5),
                               invoice_type="manual")
    assert service_period(i) == (date(2026, 2, 5), date(2026, 2, 5))
    m, _r = rows(org)
    assert m["2026-02"]["recognised"] == D("50.00")


def test_create_invoice_sets_service_period(org_a, data_a):
    from billing.services import create_invoice
    _c, plan, sub, _i = data_a
    start = sub.next_billing_date
    i = create_invoice(sub)
    assert i.service_start == start and i.service_end > start


def test_parse_month_invalid():
    assert parse_month("x") is None and parse_month(None) is None
    assert parse_month("2026-03") == date(2026, 3, 1)


def test_tenant_isolation_and_export_logged(client):
    a, owner_a = make_org("ta")
    b, _ = make_org("tb")
    inv(a, "100.00", date(2026, 1, 1), date(2026, 1, 31))
    inv(b, "999.00", date(2026, 1, 1), date(2026, 1, 31))
    assert build_report(a, date(2026, 1, 1), date(2026, 1, 1))["totals"]["billed"] == D("100.00")
    client.force_login(owner_a)
    page = client.get("/reports/revenue-recognition/?from=2026-01&to=2026-03")
    assert page.status_code == 200 and b"999" not in page.content
    resp = client.get("/reports/revenue-recognition.csv?from=2026-01&to=2026-03")
    text = resp.content.decode().lstrip("\ufeff")
    assert "999" not in text
    parsed = list(csv.reader(io.StringIO(text)))
    assert parsed[0] == CSV_HEADER and len(parsed) == 4
    log = ActivityLog.objects.get(org_id=a.id, action=ActivityLog.Action.EXPORTED)
    assert log.metadata["report"] == "revenue_recognition"
    assert not ActivityLog.objects.filter(org_id=b.id).exists()


def test_permission_required(client):
    make_org("pp")
    client.logout()
    assert client.get("/reports/revenue-recognition/").status_code in (302, 403)
    assert client.get("/reports/revenue-recognition.csv").status_code in (302, 403)


def test_create_invoice_and_helper_transaction_wrapping():
    """create_invoice must be atomic (gapless numbering); the helper is a plain function."""
    from billing import services
    assert hasattr(services.create_invoice, "__wrapped__")
    assert not hasattr(services._service_period, "__wrapped__")
