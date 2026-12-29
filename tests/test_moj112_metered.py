import json
from datetime import date, datetime
from decimal import Decimal

import pytest
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from activity.models import ActivityLog
from api import keys
from billing import services as billing
from billing.models import Invoice
from subscriptions import usage
from subscriptions.models import MeteredItem, Subscription, UsageImmutableError, UsageRecord
from subscriptions.models import SubscriptionStatus
from billing.renewals import run_renewals
from tests.conftest import make_data, make_member


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()


def aware(y, m, d, h=12):
    return timezone.make_aware(datetime(y, m, d, h))


@pytest.fixture
def setup(org_a, data_a):
    customer, plan, sub, _inv = data_a
    active, _ = SubscriptionStatus.objects.get_or_create(name="active", organization=None)
    sub.status = active
    sub.save()
    item = usage.save_metered_item(plan, name="API calls", unit_price="0.015",
                                   included_units="100", user=org_a.owner_user)
    return org_a, sub, item


def rec(sub, item, qty, key, when=None):
    return usage.record_usage(sub, item, qty, idempotency_key=key, occurred_at=when)[0]


def test_idempotent_record(setup):
    org, sub, item = setup
    r1, c1 = usage.record_usage(sub, item, "5", idempotency_key="k1")
    r2, c2 = usage.record_usage(sub, item, "5", idempotency_key="k1")
    assert c1 and not c2 and r1.pk == r2.pk
    assert UsageRecord.objects.count() == 1
    with pytest.raises(usage.IdempotencyConflict):
        usage.record_usage(sub, item, "6", idempotency_key="k1")


@pytest.mark.parametrize("bad", ["0", "-1", "abc", "", "NaN", "Infinity", None])
def test_rejects_bad_quantity(setup, bad):
    org, sub, item = setup
    with pytest.raises(usage.UsageError):
        usage.record_usage(sub, item, bad, idempotency_key="k")


def test_records_are_immutable(setup):
    org, sub, item = setup
    r = rec(sub, item, 1, "k")
    with pytest.raises(UsageImmutableError):
        r.delete()
    r.quantity = 2
    with pytest.raises(UsageImmutableError):
        r.save()


def test_invoice_usage_line_vat_and_rounding(setup):
    org, sub, item = setup
    rec(sub, item, "60.5", "a", aware(2026, 1, 10))
    rec(sub, item, "100.7", "b", aware(2026, 1, 20))  # used 161.2, included 100
    inv = billing.create_invoice(sub)
    line = inv.usage_lines.get()
    assert line.billable_units == Decimal("61.200")
    assert line.subtotal == Decimal("0.92")  # 61.2 x 0.015 = 0.918
    assert inv.usage_amount == Decimal("0.92")
    assert inv.subtotal == Decimal("10.92")  # plan 10.00 + usage
    assert inv.tax_amount == Decimal("1.64")  # 15% of 10.92 = 1.638
    assert inv.amount == Decimal("12.56")
    assert set(UsageRecord.objects.values_list("invoice_id", flat=True)) == {inv.pk}


def test_half_up_rounding_on_line(setup):
    org, sub, item = setup
    item2 = usage.save_metered_item(sub.plan, name="x", unit_price="0.005", included_units="0")
    rec(sub, item2, "1", "r", aware(2026, 1, 5))
    inv = billing.create_invoice(sub)
    assert inv.usage_lines.get().subtotal == Decimal("0.01")  # 0.005 -> half up


def test_within_included_no_line_but_consumed(setup):
    org, sub, item = setup
    r = rec(sub, item, "40", "a", aware(2026, 1, 10))
    inv = billing.create_invoice(sub)
    assert inv.usage_lines.count() == 0 and inv.usage_amount == 0
    r.refresh_from_db()
    assert r.invoice_id == inv.pk  # allowance resets each period


def test_period_boundary_and_after_invoicing(setup):
    org, sub, item = setup
    # sub.next_billing_date == 2026-02-01
    before = rec(sub, item, "150", "before", aware(2026, 1, 31, 23))
    after = rec(sub, item, "30", "after", aware(2026, 2, 1, 0))  # start of billing day -> next period
    inv = billing.create_invoice(sub)
    before.refresh_from_db(), after.refresh_from_db()
    assert before.invoice_id == inv.pk and after.invoice_id is None
    assert inv.usage_lines.get().billable_units == Decimal("50.000")
    # usage recorded after invoicing is not added to the issued invoice...
    late = rec(sub, item, "500", "late", aware(2026, 2, 5))
    inv.refresh_from_db()
    assert inv.usage_amount == Decimal("0.75") and late.invoice_id is None
    # ...and is billed on the next invoice together with the carried record
    sub.next_billing_date = date(2026, 3, 1)
    sub.save()
    inv2 = billing.create_invoice(sub)
    assert inv2.usage_lines.get().units_used == Decimal("530.000")
    assert inv2.pk != inv.pk


def test_renewal_run_includes_usage(setup):
    org, sub, item = setup
    rec(sub, item, "200", "a", aware(2026, 1, 15))
    sub.next_billing_date = date(2026, 3, 1)  # the fixture already has a Feb invoice
    sub.save()
    run_renewals(today=date(2026, 3, 1))
    inv = Invoice.objects.get(subscription=sub, due_date=date(2026, 3, 1))
    assert inv.usage_lines.get().subtotal == Decimal("1.50")


def test_credit_note_still_works_with_usage(setup):
    org, sub, item = setup
    rec(sub, item, "200", "a", aware(2026, 1, 15))
    inv = billing.create_invoice(sub)
    note = billing.create_credit_note(inv, reason="reversal")
    assert note.amount == inv.amount
    inv.refresh_from_db()
    assert inv.usage_lines.count() == 1  # invoice untouched


def test_activity_log(setup):
    org, sub, item = setup
    rec(sub, item, "200", "a", aware(2026, 1, 15))
    logs = ActivityLog.objects.filter(org_id=org.pk)
    item_log = logs.get(entity_type="metered_item", action="created")
    assert item_log.user == org.owner_user and item_log.metadata["after"]["name"] == "API calls"
    u = logs.get(entity_type="usage_record")
    assert u.metadata["quantity"] == "200.000" and u.metadata["idempotency_key"] == "a"
    inv = billing.create_invoice(sub)
    created = logs.get(entity_type="invoice", action="created", entity_id=_uuid(inv.pk))
    assert created.metadata["after"]["usage_amount"] == "1.50"
    usage.save_metered_item(sub.plan, item=item, name="API calls", unit_price="0.02",
                            included_units="100", user=org.owner_user)
    upd = logs.get(entity_type="metered_item", action="updated")
    assert upd.metadata["before"]["unit_price"] == "0.0150"
    assert upd.metadata["after"]["unit_price"] == "0.0200"


def _uuid(pk):
    import uuid
    return uuid.UUID(int=pk)


def test_tenant_isolation_service(setup, org_b, data_b):
    org, sub, item = setup
    _c, plan_b, sub_b, _i = data_b
    item_b = usage.save_metered_item(plan_b, name="API calls", unit_price="1")
    with pytest.raises(usage.UsageError):
        usage.record_usage(sub, item_b, 1, idempotency_key="x")
    rec(sub, item, 1, "same-key")
    # same key in another tenant is independent
    r, created = usage.record_usage(sub_b, item_b, 1, idempotency_key="same-key")
    assert created and r.organization_id == org_b.pk
    assert not UsageRecord.objects.for_org(org).filter(subscription=sub_b).exists()


# ── API ────────────────────────────────────────────────────────────────

def post(client, raw, body, **extra):
    return client.post(reverse("api:usage"), json.dumps(body), content_type="application/json",
                       HTTP_AUTHORIZATION=f"Bearer {raw}", **extra)


def test_api_post_idempotent(client, setup):
    org, sub, item = setup
    _k, raw = keys.create_key(org, "ci", org.owner_user, scope="write")
    body = {"subscription_id": sub.pk, "item_id": item.pk, "quantity": "7",
            "idempotency_key": "abc"}
    r1 = post(client, raw, body)
    r2 = post(client, raw, body)
    assert (r1.status_code, r2.status_code) == (201, 200)
    assert r2.json()["replayed"] is True and r1.json()["id"] == r2.json()["id"]
    assert post(client, raw, {**body, "quantity": "8"}).status_code == 409
    # header form
    body2 = {k: v for k, v in body.items() if k != "idempotency_key"}
    assert post(client, raw, body2, HTTP_IDEMPOTENCY_KEY="hdr").status_code == 201
    assert post(client, raw, body2).status_code == 400  # no key
    assert post(client, raw, {**body, "idempotency_key": "q", "quantity": "-1"}).status_code == 400
    listing = client.get(reverse("api:usage"), HTTP_AUTHORIZATION=f"Bearer {raw}").json()
    assert listing["count"] == 2


def test_api_cross_tenant(client, setup, org_b, data_b):
    org, sub, item = setup
    _c, plan_b, sub_b, _i = data_b
    usage.save_metered_item(plan_b, name="m", unit_price="1")
    _k, raw_b = keys.create_key(org_b, "b", org_b.owner_user, scope="write")
    resp = post(client, raw_b, {"subscription_id": sub.pk, "item_id": item.pk,
                                "quantity": "1", "idempotency_key": "z"})
    assert resp.status_code == 404
    _k, raw_a = keys.create_key(org, "a", org.owner_user, scope="write")
    post(client, raw_a, {"subscription_id": sub.pk, "item_id": item.pk,
                         "quantity": "1", "idempotency_key": "z2"})
    assert client.get(reverse("api:usage"), HTTP_AUTHORIZATION=f"Bearer {raw_b}").json()["count"] == 0
    assert client.get(reverse("api:metered_items"),
                      HTTP_AUTHORIZATION=f"Bearer {raw_b}").json()["count"] == 1


def test_api_other_endpoints_still_read_only(client, setup):
    org, *_ = setup
    _k, raw = keys.create_key(org, "a", org.owner_user, scope="write")
    resp = client.post(reverse("api:invoices"), "{}", content_type="application/json",
                       HTTP_AUTHORIZATION=f"Bearer {raw}")
    assert resp.status_code == 405


def test_api_invoice_exposes_usage_line(client, setup):
    org, sub, item = setup
    rec(sub, item, "200", "a", aware(2026, 1, 15))
    billing.create_invoice(sub)
    _k, raw = keys.create_key(org, "a", org.owner_user, scope="write")
    row = client.get(reverse("api:invoices"), {"subscription_id": sub.pk},
                     HTTP_AUTHORIZATION=f"Bearer {raw}").json()["results"][0]
    usage_lines = [ln for ln in row["lines"] if ln.get("type") == "usage"]
    assert usage_lines and usage_lines[0]["subtotal"] == "1.50"


# ── UI (AR/EN) ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("lang,word", [("en", "Metered items"), ("ar", "عناصر القياس")])
def test_metered_modal_i18n(owner_client, setup, lang, word):
    org, sub, item = setup
    owner_client.cookies["django_language"] = lang
    resp = owner_client.get(reverse("subscriptions:metered_items", args=[sub.plan_id]),
                            HTTP_ACCEPT_LANGUAGE=lang)
    assert resp.status_code == 200 and word in resp.content.decode()


def test_ui_add_item_and_record_usage(owner_client, setup):
    org, sub, item = setup
    resp = owner_client.post(reverse("subscriptions:metered_items", args=[sub.plan_id]),
                             {"name": "Seats", "unit_price": "2", "included_units": "1"})
    assert resp.status_code == 200
    assert MeteredItem.objects.filter(plan=sub.plan, name="Seats").exists()
    resp = owner_client.post(reverse("subscriptions:usage", args=[sub.pk]),
                             {"item": item.pk, "quantity": "3", "idempotency_key": "ui-1"})
    assert resp.status_code == 200
    owner_client.post(reverse("subscriptions:usage", args=[sub.pk]),
                      {"item": item.pk, "quantity": "3", "idempotency_key": "ui-1"})
    assert UsageRecord.objects.filter(subscription=sub).count() == 1  # double submit safe
    page = owner_client.get(reverse("subscriptions:usage", args=[sub.pk]))
    assert page.status_code == 200 and "API calls" in page.content.decode()


def test_ui_cross_tenant_and_permissions(client, setup, org_b, viewer_client):
    org, sub, item = setup
    client.force_login(org_b.owner_user)
    denied = client.get(reverse("subscriptions:usage", args=[sub.pk]))
    assert "API calls" not in denied.content.decode()
    r = client.post(reverse("subscriptions:metered_items", args=[sub.plan_id]),
                    {"name": "x", "unit_price": "1"})
    assert not MeteredItem.objects.filter(name="x").exists()
    assert r.status_code in (200, 403, 404)
    client.force_login(make_member(org, "viewer", "v2"))
    client.post(reverse("subscriptions:usage", args=[sub.pk]),
                {"item": item.pk, "quantity": "1", "idempotency_key": "v"})
    assert not UsageRecord.objects.exists()


def test_invoice_detail_shows_usage(owner_client, setup):
    org, sub, item = setup
    rec(sub, item, "200", "a", aware(2026, 1, 15))
    inv = billing.create_invoice(sub)
    page = owner_client.get(reverse("billing:invoice_detail", args=[inv.pk])).content.decode()
    assert "API calls" in page and "1.50" in page
