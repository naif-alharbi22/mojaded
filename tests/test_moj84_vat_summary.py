import csv
import io
from datetime import date, datetime, timezone as dtz
from decimal import Decimal

import pytest

from activity.models import ActivityLog
from billing.models import CreditNote, Invoice
from dashboard.vat_summary import build_vat_summary, resolve_period
from tests.conftest import make_member, make_org

pytestmark = pytest.mark.django_db
D = Decimal


def inv(org, total, tax, rate, day, status="pending"):
    return Invoice.objects.create(organization=org, amount=D(total), tax_amount=D(tax),
                                  vat_rate=D(rate), issue_date=day, due_date=day, status=status)


def cn(org, invoice, sub, tax, rate, when):
    n = CreditNote.objects.create(organization=org, invoice=invoice, subtotal=D(sub),
                                  tax_amount=D(tax), vat_rate=D(rate),
                                  amount=D(sub) + D(tax), reason="x")
    from django.db.models import QuerySet
    QuerySet.update(CreditNote.objects.filter(pk=n.pk), created_at=when)  # bypass immutability guard
    return n


def seed(org):
    a = inv(org, "115.00", "15.00", "15", date(2026, 6, 1))
    inv(org, "230.00", "30.00", "15", date(2026, 6, 30))
    inv(org, "50.00", "0.00", "0", date(2026, 6, 10))
    inv(org, "999.00", "130.00", "15", date(2026, 5, 31))   # before period
    inv(org, "999.00", "130.00", "15", date(2026, 7, 1))    # after period
    cn(org, a, "40.00", "6.00", "15", datetime(2026, 6, 15, 9, tzinfo=dtz.utc))
    cn(org, a, "10.00", "1.50", "15", datetime(2026, 7, 2, 9, tzinfo=dtz.utc))  # own period = July
    return a


def test_totals_mixed_rates_credit_notes_boundaries():
    org, _ = make_org("v1")
    seed(org)
    r = build_vat_summary(org, date(2026, 6, 1), date(2026, 6, 30))
    by = {x["rate"]: x for x in r["rows"]}
    assert set(by) == {D("0.00"), D("15.00")}
    assert by[D("15.00")]["inv_taxable"] == D("300.00") and by[D("15.00")]["inv_vat"] == D("45.00")
    assert by[D("15.00")]["cn_taxable"] == D("40.00") and by[D("15.00")]["cn_vat"] == D("6.00")
    assert by[D("15.00")]["net_vat"] == D("39.00")
    assert by[D("0.00")]["inv_taxable"] == D("50.00") and by[D("0.00")]["net_vat"] == D("0.00")
    t = r["totals"]
    assert t["net_vat"] == D("39.00") == t["inv_vat"] - t["cn_vat"]
    assert all(isinstance(v, D) for v in t.values())
    july = build_vat_summary(org, date(2026, 7, 1), date(2026, 7, 31))["totals"]
    assert july["cn_vat"] == D("1.50") and july["net_vat"] == D("130.00") - D("1.50")


def test_no_float_rounding():
    org, _ = make_org("v2")
    for _i in range(3):
        inv(org, "0.11", "0.01", "15", date(2026, 6, 2))
    assert build_vat_summary(org, date(2026, 6, 1), date(2026, 6, 30))["totals"]["inv_vat"] == D("0.03")


def test_resolve_period():
    assert resolve_period({"period": "month", "value": "2026-02"}) == ("month", date(2026, 2, 1), date(2026, 2, 28))
    assert resolve_period({"period": "quarter", "value": "2026-Q2"}) == ("quarter", date(2026, 4, 1), date(2026, 6, 30))
    assert resolve_period({"period": "custom", "start": "2026-01-05", "end": "2026-02-01"})[0] == "custom"
    k, s, e = resolve_period({"period": "quarter", "value": "bad"}, today=date(2026, 3, 9))
    assert (k, s, e) == ("month", date(2026, 3, 1), date(2026, 3, 31))
    assert resolve_period({"period": "custom", "start": "2026-02-01", "end": "2026-01-01"}, today=date(2026, 3, 9))[1] == date(2026, 3, 1)


def test_tenant_isolation(client):
    a, owner = make_org("va")
    b, _ = make_org("vb")
    inv(a, "115.00", "15.00", "15", date(2026, 6, 1))
    inv(b, "7777.00", "1015.00", "15", date(2026, 6, 1))
    assert build_vat_summary(a, date(2026, 6, 1), date(2026, 6, 30))["totals"]["inv_vat"] == D("15.00")
    client.force_login(owner)
    q = "?period=month&value=2026-06"
    for url in ("/reports/vat/", "/reports/vat.csv"):
        body = client.get(url + q).content
        assert b"7777" not in body and b"1015" not in body and b"6762" not in body


def test_csv_matches_page_and_logged(client):
    org, owner = make_org("vc")
    seed(org)
    client.force_login(owner)
    q = "?period=month&value=2026-06"
    rows = list(csv.reader(io.StringIO(client.get("/reports/vat.csv" + q).content.decode().lstrip("\ufeff"))))
    assert rows[0][0] == "currency" and rows[-1][1] == "TOTAL" and rows[-1][-1] == "39.00"
    assert rows[1][1] == "0.00" and rows[2][1] == "15.00"
    page = client.get("/reports/vat/" + q).content.decode()
    assert "39.00" in page and 'data-testid="net-vat"' in page
    logs = ActivityLog.objects.filter(org_id=org.id, entity_type="report")
    assert {lg.metadata["action"] for lg in logs} == {"export", "view"}
    lg = logs.filter(metadata__action="export").first()
    assert lg.user_id == owner.id and lg.metadata["report"] == "vat_summary"
    assert lg.metadata["filters"]["start"] == "2026-06-01"


def test_read_only(client):
    org, owner = make_org("vro")
    seed(org)
    before = (Invoice.objects.count(), CreditNote.objects.count())
    client.force_login(owner)
    client.get("/reports/vat/?period=month&value=2026-06")
    assert (Invoice.objects.count(), CreditNote.objects.count()) == before


def test_permissions(client):
    from accounts.models import Role
    org, owner = make_org("vperm")
    assert client.get("/reports/vat/").status_code in (302, 403)
    assert client.get("/reports/vat.csv").status_code in (302, 403)
    Role.objects.create(organization=org, name="none", slug="none", permissions=[])
    client.force_login(make_member(org, "none", "noperm"))
    assert b"vat-table" not in client.get("/reports/vat/").content
    assert "text/csv" not in client.get("/reports/vat.csv")["Content-Type"]
    assert not ActivityLog.objects.filter(org_id=org.id, entity_type="report").exists()
    client.force_login(make_member(org, "viewer", "v1"))
    assert client.get("/reports/vat/").status_code == 200


@pytest.mark.parametrize("lang,marker", [("en", "Net VAT payable"), ("ar", "صافي الضريبة المستحقة")])
def test_languages(client, lang, marker):
    org, owner = make_org("vl" + lang)
    client.force_login(owner)
    client.cookies["django_language"] = lang
    resp = client.get("/reports/vat/", HTTP_ACCEPT_LANGUAGE=lang)
    assert resp.status_code == 200 and marker in resp.content.decode()


def test_invalid_period_notice(client):
    org, owner = make_org("vinv")
    client.force_login(owner)
    bad = client.get("/reports/vat/?period=quarter&value=2026-Q9", HTTP_ACCEPT_LANGUAGE="en").content.decode()
    assert 'role="status"' in bad and "Invalid period" in bad
    bad_custom = client.get("/reports/vat/?period=custom&start=2026-02-01&end=2026-01-01", HTTP_ACCEPT_LANGUAGE="en").content.decode()
    assert 'role="status"' in bad_custom
    for ok in ("/reports/vat/", "/reports/vat/?period=month&value=2026-06",
               "/reports/vat/?period=quarter&year=2026&quarter=2"):
        assert "Invalid period" not in client.get(ok, HTTP_ACCEPT_LANGUAGE="en").content.decode()


def test_quarter_selects_and_period_fields(client):
    org, owner = make_org("vq")
    client.force_login(owner)
    html = client.get("/reports/vat/?period=quarter&year=2026&quarter=2").content.decode()
    assert 'type="month"' in html and 'name="quarter"' in html and 'data-period-fields="custom"' in html
    assert resolve_period({"period": "quarter", "year": "2026", "quarter": "2"})[1:] == (date(2026, 4, 1), date(2026, 6, 30))


def test_print_view_matches_totals_logged_isolated_and_empty(client):
    org, owner = make_org("vp")
    other, _ = make_org("vq")
    seed(org)
    inv(other, "7777.00", "1015.00", "15", date(2026, 6, 1))
    client.force_login(owner)
    q = "?period=month&value=2026-06"
    r = client.get("/reports/vat/print/" + q)
    body = r.content.decode()
    assert r.status_code == 200 and "39.00" in body and "7777" not in body
    assert "window.print()" in body
    lg = ActivityLog.objects.get(org_id=org.id, metadata__action="print")
    assert lg.user_id == owner.id and lg.metadata["filters"]["start"] == "2026-06-01"
    empty = client.get("/reports/vat/print/?period=month&value=2030-01")
    assert empty.status_code == 200 and "0.00" in empty.content.decode()
    client.logout()
    assert client.get("/reports/vat/print/" + q).status_code in (302, 403)
