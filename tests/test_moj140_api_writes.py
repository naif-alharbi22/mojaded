import json

import pytest
from django.core.cache import cache
from django.urls import reverse

from activity.models import ActivityLog
from api import keys
from api.models import IdempotencyRecord
from billing.models import Invoice
from customers.models import Customer
from subscriptions.models import Subscription


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()


@pytest.fixture
def rw(org_a):
    return keys.create_key(org_a, "rw", org_a.owner_user, scope="write")


def post(client, name, raw, body=None, args=(), idem=None, **extra):
    headers = {"HTTP_AUTHORIZATION": f"Bearer {raw}", **extra}
    if idem:
        headers["HTTP_IDEMPOTENCY_KEY"] = idem
    return client.post(reverse(f"api:{name}", args=args), json.dumps(body or {}),
                       content_type="application/json", **headers)


def test_read_only_key_gets_403_on_every_write(client, org_a, data_a):
    _, raw = keys.create_key(org_a, "ro", org_a.owner_user)
    for name, args in (("customers", ()), ("subscriptions", ()),
                       ("subscription_cancel", (data_a[2].pk,))):
        r = post(client, name, raw, {"name": "x"}, args)
        assert r.status_code == 403 and r.json()["error"]["code"] == "insufficient_scope"
    assert Customer.objects.for_org(org_a).count() == 1


def test_create_customer_logs_actor(client, rw, org_a):
    key, raw = rw
    r = post(client, "customers", raw, {"name": "Acme", "email": "a@x.com"})
    assert r.status_code == 201
    c = Customer.objects.for_org(org_a).get(name="Acme")
    log = ActivityLog.objects.get(entity_type="client", action="created")
    assert log.org_id.int == org_a.id and log.metadata["actor"]["id"] == key.pk
    assert log.metadata["before"] is None and log.metadata["after"]["id"] == c.pk
    assert post(client, "customers", raw, {"email": "bad"}).status_code == 400


def test_create_subscription_money_and_tenant_isolation(client, rw, org_a, data_a, data_b):
    _, raw = rw
    r = post(client, "subscriptions", raw,
             {"customer_id": data_a[0].pk, "plan_id": data_a[1].pk, "start_date": "2026-03-01"})
    assert r.status_code == 201
    body = r.json()
    assert body["amount"] == "10.00" and body["plan_id"] == data_a[1].pk
    assert Subscription.objects.get(pk=body["id"]).organization_id == org_a.id
    assert ActivityLog.objects.filter(entity_type="subscription", action="created",
                                      metadata__source="api").exists()
    # other tenant's customer / plan are invisible
    assert post(client, "subscriptions", raw, {"customer_id": data_b[0].pk,
                                               "plan_id": data_a[1].pk}).status_code == 404
    assert post(client, "subscriptions", raw, {"customer_id": data_a[0].pk,
                                               "plan_id": data_b[1].pk}).status_code == 404
    assert post(client, "subscriptions", raw, {"customer_id": "x"}).status_code == 400


def test_cancel_at_period_end_and_isolation(client, rw, org_a, data_a, data_b):
    _, raw = rw
    r = post(client, "subscription_cancel", raw, {"reason": "moving"}, (data_a[2].pk,))
    assert r.status_code == 200 and r.json()["cancel_at_period_end"] is True
    assert r.json()["status"] != "cancelled"
    log = ActivityLog.objects.get(metadata__source="api", action="cancelled")
    assert log.metadata["before"]["cancel_at_period_end"] is False
    assert log.metadata["after"]["cancel_at_period_end"] is True
    assert post(client, "subscription_cancel", raw, {}, (data_b[2].pk,)).status_code == 404
    assert client.get(reverse("api:subscription_cancel", args=[data_a[2].pk]),
                      HTTP_AUTHORIZATION=f"Bearer {raw}").status_code == 405


def test_idempotent_replay_creates_one_object(client, rw, org_a):
    _, raw = rw
    r1 = post(client, "customers", raw, {"name": "Once"}, idem="k1")
    r2 = post(client, "customers", raw, {"name": "Once"}, idem="k1")
    assert r1.status_code == r2.status_code == 201 and r1.json() == r2.json()
    assert r2["Idempotency-Replayed"] == "true"
    assert Customer.objects.for_org(org_a).filter(name="Once").count() == 1
    assert ActivityLog.objects.filter(entity_type="client", action="created").count() == 1


def test_idempotency_conflict_on_different_body(client, rw, org_a):
    _, raw = rw
    post(client, "customers", raw, {"name": "A"}, idem="k2")
    r = post(client, "customers", raw, {"name": "B"}, idem="k2")
    assert r.status_code == 409 and r.json()["error"]["code"] == "idempotency_conflict"
    assert not Customer.objects.for_org(org_a).filter(name="B").exists()


def test_idempotency_key_is_per_organization(client, rw, org_a, org_b):
    _, raw_b = keys.create_key(org_b, "rwb", org_b.owner_user, scope="write")
    _, raw = rw
    post(client, "customers", raw, {"name": "A"}, idem="shared")
    assert post(client, "customers", raw_b, {"name": "B"}, idem="shared").status_code == 201
    assert IdempotencyRecord.objects.count() == 2


def test_failed_request_not_stored_so_it_can_be_retried(client, rw):
    _, raw = rw
    assert post(client, "customers", raw, {"email": "bad"}, idem="k3").status_code == 400
    assert post(client, "customers", raw, {"name": "Fixed"}, idem="k3").status_code == 201


def test_rate_limit_headers_and_activity_log(client, rw, org_a, settings, data_a):
    settings.API_RATE_LIMIT_PER_MINUTE = 2
    key, raw = rw
    h = {"HTTP_AUTHORIZATION": f"Bearer {raw}"}
    r = client.get(reverse("api:customers"), **h)
    assert (r["X-RateLimit-Limit"], r["X-RateLimit-Remaining"]) == ("2", "1")
    assert int(r["X-RateLimit-Reset"]) > 0
    client.get(reverse("api:customers"), **h)
    r = client.get(reverse("api:customers"), **h)
    assert r.status_code == 429 and r["Retry-After"] and r["X-RateLimit-Remaining"] == "0"
    client.get(reverse("api:customers"), **h)
    logs = ActivityLog.objects.filter(metadata__reason="rate_limited")
    assert logs.count() == 2
    assert logs[0].org_id.int == org_a.id and logs[0].metadata["actor"]["id"] == key.pk
    # the limit is per key
    _, other = keys.create_key(org_a, "other")
    assert client.get(reverse("api:customers"), HTTP_AUTHORIZATION=f"Bearer {other}").status_code == 200


def test_invoices_stay_immutable_and_unaffected(client, rw, data_a):
    _, raw = rw
    before = Invoice.objects.count()
    for method in ("post", "put", "patch", "delete"):
        r = getattr(client, method)(reverse("api:invoice_detail", args=[data_a[3].pk]),
                                    HTTP_AUTHORIZATION=f"Bearer {raw}")
        assert r.status_code == 405
    assert Invoice.objects.count() == before


def test_docs_page_documents_writes(owner_client):
    page = owner_client.get(reverse("api_settings")).content.decode()
    assert "Idempotency-Key" in page and "X-RateLimit-Limit" in page
