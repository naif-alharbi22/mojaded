import csv
import io
from datetime import date, datetime, timezone as dtz
from decimal import Decimal

import pytest

from activity.models import ActivityLog
from billing.models import Invoice
from tests.conftest import make_member, make_org

pytestmark = pytest.mark.django_db
A = ActivityLog.Action


def mk_inv(org):
    return Invoice.objects.create(organization=org, amount=Decimal("10"), tax_amount=Decimal("1"),
                                  due_date=date(2026, 1, 1))


def log(org, inv, action=A.CREATED, user=None, when=None, **meta):
    meta.setdefault("invoice_number", inv.display_number)
    entry = ActivityLog.objects.create(org_id=org.pk, entity_type="invoice", entity_id=_u(inv.pk),
                                       action=action, user=user, metadata=meta)
    if when:
        ActivityLog.objects.filter(pk=entry.pk).update(created_at=when)
    return entry


def _u(pk):
    import uuid
    return uuid.UUID(int=pk)


def rows(resp):
    return list(csv.reader(io.StringIO(resp.content.decode("utf-8-sig"))))


@pytest.fixture
def env(client):
    org, owner = make_org("aud")
    client.force_login(owner)
    return org, owner, client


def test_roles_403(client):
    org, owner = make_org("rl")
    for slug in ("viewer", "manager"):
        u = make_member(org, slug, slug)
        client.force_login(u)
        assert client.get("/reports/audit/").status_code == 403
        assert client.get("/reports/audit.csv").status_code == 403
    client.force_login(make_member(org, "admin", "adm"))
    assert client.get("/reports/audit/").status_code == 200
    client.logout()
    assert client.get("/reports/audit/").status_code in (302, 403)


def test_tenant_isolation(env):
    org, owner, client = env
    other, oo = make_org("oth")
    i1, i2 = mk_inv(org), mk_inv(other)
    log(org, i1, user=owner, marker="mine")
    log(other, i2, user=oo, marker="theirs")
    body = client.get("/reports/audit/").content.decode()
    assert "mine" in body and "theirs" not in body
    csv_body = client.get("/reports/audit.csv").content.decode()
    assert "mine" in csv_body and "theirs" not in csv_body
    d = client.get(f"/billing/{i2.pk}/")
    assert d.status_code == 404


def test_filters_combine(env):
    org, owner, client = env
    other_user = make_member(org, "admin", "bob")
    i1, i2 = mk_inv(org), mk_inv(org)
    log(org, i1, A.CREATED, owner, datetime(2026, 3, 1, 12, tzinfo=dtz.utc))
    log(org, i1, A.SENT, owner, datetime(2026, 3, 5, 12, tzinfo=dtz.utc))
    log(org, i2, A.SENT, other_user, datetime(2026, 3, 5, 13, tzinfo=dtz.utc))
    log(org, i2, A.PAID, other_user, datetime(2026, 4, 1, 12, tzinfo=dtz.utc))

    def q(**p):
        return rows(client.get("/reports/audit.csv", p))[1:]
    assert len(q()) == 4
    assert len(q(action="sent")) == 2
    assert len(q(date_from="2026-03-05", date_to="2026-03-05")) == 2
    assert len(q(date_from="2026-03-02")) == 3
    assert len(q(date_to="2026-03-04")) == 1
    assert len(q(invoice=i2.display_number)) == 2
    assert len(q(actor=other_user.pk)) == 2
    assert len(q(action="sent", actor=other_user.pk, invoice=i2.display_number)) == 1
    assert len(q(action="sent", actor=other_user.pk, date_to="2026-03-01")) == 0
    assert len(q(action="bogus", date_from="garbage", actor="x")) == 4  # invalid ignored


def test_csv_matches_view_and_injection(env):
    org, owner, client = env
    owner.first_name = "=HYPERLINK(1)"
    owner.save()
    i = mk_inv(org)
    log(org, i, A.UPDATED, owner, before="=1+1", after="@x", reason="-2+3")
    out = rows(client.get("/reports/audit.csv"))
    assert len(out) == 2
    r = out[1]
    assert r[3].startswith("'=") and r[4] == "'=1+1" and r[5] == "'@x" and "'" not in r[0]
    assert r[6] == "reason: -2+3"
    assert ActivityLog.objects.filter(entity_type="report", action=A.EXPORTED,
                                      metadata__report="invoice_audit").exists()


def test_escaping_and_timezone(env):
    org, owner, client = env
    org.timezone = "Asia/Riyadh"
    org.save()
    i = mk_inv(org)
    log(org, i, A.UPDATED, owner, when=datetime(2026, 3, 1, 22, 30, tzinfo=dtz.utc),
        before={"note": "<script>alert(1)</script>"}, after={"note": "ok"})
    body = client.get("/reports/audit/").content.decode()
    assert "<script>alert(1)</script>" not in body and "&lt;script&gt;" in body
    assert "2026-03-02 01:30" in body
    assert "2026-03-02T01:30:00+03:00" in client.get("/reports/audit.csv").content.decode()


def test_pagination(env):
    org, owner, client = env
    i = mk_inv(org)
    for _ in range(30):
        log(org, i, A.SENT, owner)
    p1 = client.get("/reports/audit/", {"action": "sent"}).content.decode()
    assert "page=2" in p1 and "action=sent" in p1
    p2 = client.get("/reports/audit/", {"action": "sent", "page": 2}).content.decode()
    assert p2.count("<bdi dir=\"ltr\">") == 5


def test_invoice_detail_activity(env):
    org, owner, client = env
    i = mk_inv(org)
    log(org, i, A.UPDATED, owner, before={"status": "draft"}, after={"status": "pending"})
    other, oo = make_org("oth2")
    log(other, i, A.SENT, oo)  # same entity id in another org must not leak
    body = client.get(f"/billing/{i.pk}/").content.decode()
    assert "status:" in body and "draft" in body and "pending" in body
    assert "Sent" not in body.split("table-invoice-activity")[1]


@pytest.mark.parametrize("lang,marker", [("en", "Invoice audit trail"), ("ar", "سجل تدقيق الفواتير")])
def test_languages(env, lang, marker):
    org, owner, client = env
    resp = client.get("/reports/audit/", HTTP_ACCEPT_LANGUAGE=lang)
    assert marker in resp.content.decode()
