import csv
import io
from datetime import date, datetime, timezone as dtz
from decimal import Decimal

import pytest
from django.db.models import QuerySet
from django.urls import reverse

from activity.models import ActivityLog
from billing.models import CreditNote, Invoice
from customers.models import Customer
from dashboard.doc_export import HEADER
from subscriptions.models import Subscription
from tests.conftest import make_data, make_member, make_org

pytestmark = pytest.mark.django_db
D = Decimal
URL = "reports:export_documents"


def inv(org, total, tax, day, status="pending", **kw):
    return Invoice.objects.create(organization=org, amount=D(total), tax_amount=D(tax),
                                  vat_rate=D("15"), issue_date=day, due_date=day,
                                  status=status, **kw)


def cn(org, invoice, sub, tax, when):
    n = CreditNote.objects.create(organization=org, invoice=invoice, subtotal=D(sub),
                                  tax_amount=D(tax), vat_rate=D("15"),
                                  amount=D(sub) + D(tax), reason="x")
    QuerySet.update(CreditNote.objects.filter(pk=n.pk), created_at=when)
    return n


def fetch(client, **params):
    r = client.get(reverse(URL), params)
    assert r.status_code == 200
    text = r.content.decode("utf-8").lstrip("\ufeff")
    return r, list(csv.DictReader(io.StringIO(text)))


@pytest.fixture
def setup(client):
    org, owner = make_org("x1")
    client.force_login(owner)
    a = inv(org, "115.01", "15.01", date(2026, 6, 1))
    b = inv(org, "230.00", "30.00", date(2026, 6, 30), status="paid")
    inv(org, "10.00", "0.00", date(2026, 7, 1))
    cn(org, a, "40.00", "6.00", datetime(2026, 6, 15, 9, tzinfo=dtz.utc))
    return org, owner, a, b


def test_totals_and_credit_note_sign(client, setup):
    r, rows = fetch(client, start="2026-06-01", end="2026-06-30")
    assert list(rows[0].keys()) == HEADER
    assert r["Content-Disposition"].startswith("attachment")
    by = {x["number"]: x for x in rows}
    i = by[setup[2].display_number]
    assert (i["net"], i["vat"], i["total"]) == ("100.00", "15.01", "115.01")
    c = [x for x in rows if x["type"] == "credit_note"][0]
    assert (c["net"], c["vat"], c["total"]) == ("-40.00", "-6.00", "-46.00")
    assert c["linked_invoice"] == setup[2].display_number
    assert len(rows) == 3  # July invoice excluded


def test_filters(client, setup):
    _, rows = fetch(client, type="invoice")
    assert {x["type"] for x in rows} == {"invoice"} and len(rows) == 3
    _, rows = fetch(client, type="credit_note")
    assert len(rows) == 1
    _, rows = fetch(client, type="invoice", status="paid")
    assert [x["number"] for x in rows] == [setup[3].display_number]


def test_empty_range_header_only(client, setup):
    r, rows = fetch(client, start="2020-01-01", end="2020-01-31")
    assert rows == []
    assert r.content.decode().lstrip("\ufeff").strip() == ",".join(HEADER)


def test_formula_injection_escaped(client, setup):
    org = setup[0]
    customer, _, sub, _ = make_data(org, "inj")
    Customer.objects.filter(pk=customer.pk).update(name='=HYPERLINK("x")', vat_number="+1")
    inv(org, "5.00", "0.00", date(2026, 8, 1), subscription=sub)
    _, rows = fetch(client, start="2026-08-01", end="2026-08-31", type="invoice")
    assert rows[0]["customer"] == "'=HYPERLINK(\"x\")"
    assert rows[0]["customer_vat_number"] == "'+1"


def test_tenant_isolation(client, setup):
    other, _ = make_org("x2")
    o = inv(other, "99.00", "9.00", date(2026, 6, 5))
    cn(other, o, "10.00", "1.50", datetime(2026, 6, 15, tzinfo=dtz.utc))
    _, rows = fetch(client)
    assert len(rows) == 4
    assert all(x["total"] not in ("99.00", "-11.50") for x in rows)


def test_activity_log(client, setup):
    org, owner = setup[:2]
    fetch(client, start="2026-06-01", end="2026-06-30", type="invoice")
    log = ActivityLog.objects.filter(org_id=org.pk, action="exported").latest("id")
    assert log.user_id == owner.pk
    m = log.metadata
    assert m["report"] == "invoice_credit_note_export" and m["rows"] == 2
    assert m["filters"] == {"start": "2026-06-01", "end": "2026-06-30",
                            "type": "invoice", "status": ""}


def test_read_only(client, setup):
    before = list(Invoice.objects.values_list("pk", "amount", "status"))
    fetch(client)
    assert list(Invoice.objects.values_list("pk", "amount", "status")) == before


def test_permissions_and_page(client, setup):
    from accounts.models import Role
    org = setup[0]
    assert client.get(reverse("reports:doc_export")).status_code == 200
    client.logout()
    assert client.get(reverse(URL)).status_code in (302, 401, 403)
    member = make_member(org, "viewer", "noperm")
    member.role = Role.objects.create(organization=org, name="none", slug="none", permissions=[])
    member.save()
    client.force_login(member)
    r = client.get(reverse(URL))
    assert r["Content-Type"].startswith("text/html") and "Content-Disposition" not in r
    assert HEADER[0] not in r.content.decode()[:50]
    r = client.get(reverse("reports:doc_export"))
    assert "export_documents" not in r.content.decode() and 'type="date"' not in r.content.decode()
    assert not ActivityLog.objects.filter(action="exported").exists()
