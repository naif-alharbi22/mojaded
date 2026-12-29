import json
import time
from decimal import Decimal

import pytest
from django.core.cache import cache
from django.urls import reverse

from activity.models import ActivityLog
from api import keys, webhooks
from api.models import ApiKey, WebhookDelivery, WebhookEndpoint
from billing import services as billing
from billing.models import CreditNote, Invoice
from subscriptions import services as sub_services
from tests.conftest import make_data, make_member


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()


@pytest.fixture
def key_a(org_a):
    return keys.create_key(org_a, "ci", org_a.owner_user)


def get(client, name, raw=None, **params):
    headers = {"HTTP_AUTHORIZATION": f"Bearer {raw}"} if raw else {}
    return client.get(reverse(f"api:{name}"), params, **headers)


# ── auth ────────────────────────────────────────────────────────────────

def test_missing_and_garbage_keys_are_401(client, data_a):
    assert get(client, "invoices").status_code == 401
    assert get(client, "invoices", "mjd_nope_nope").status_code == 401
    assert get(client, "invoices", "garbage").status_code == 401


def test_key_stored_hashed_and_shown_once(key_a, org_a):
    key, raw = key_a
    assert raw not in (key.key_hash, key.prefix) and raw.startswith(key.prefix)
    assert len(key.key_hash) == 64
    assert not any(raw in str(v) for v in ApiKey.objects.values_list("key_hash", "prefix"))


def test_revoked_key_is_401_and_logged(client, key_a, org_a, data_a):
    key, raw = key_a
    assert get(client, "customers", raw).status_code == 200
    keys.revoke_key(key, org_a.owner_user)
    assert get(client, "customers", raw).status_code == 401
    log = ActivityLog.objects.get(entity_type="api_key", action="revoked")
    assert log.org_id.int == org_a.id and log.user == org_a.owner_user
    assert log.metadata["after"] == {"revoked": True}
    assert ActivityLog.objects.filter(entity_type="api_key", action="created").exists()


def test_last_used_tracked(client, key_a, data_a):
    key, raw = key_a
    assert key.last_used_at is None
    get(client, "customers", raw)
    key.refresh_from_db()
    assert key.last_used_at is not None


def test_no_write_methods(client, key_a, data_a):
    _, raw = key_a
    for method in ("post", "put", "patch", "delete"):
        r = getattr(client, method)(reverse("api:invoices"), HTTP_AUTHORIZATION=f"Bearer {raw}")
        assert r.status_code == 405
    assert Invoice.objects.count() == 1


def test_unauthenticated_write_is_401_not_csrf_error(client):
    assert client.post(reverse("api:invoices")).status_code == 401


def test_suspended_org_forbidden(client, key_a, org_a):
    org_a.status = "suspended"
    org_a.save()
    assert get(client, "customers", key_a[1]).status_code == 403


# ── isolation ───────────────────────────────────────────────────────────

def test_key_only_sees_own_org(client, key_a, org_a, org_b, data_a, data_b):
    _, raw = key_a
    for name, ids in (
        ("customers", {data_a[0].pk}), ("subscriptions", {data_a[2].pk}), ("invoices", {data_a[3].pk}),
    ):
        body = get(client, name, raw).json()
        assert {r["id"] for r in body["results"]} == ids, name
    # filtering by another org's ids yields nothing
    assert get(client, "invoices", raw, customer_id=data_b[0].pk).json()["count"] == 0
    assert get(client, "subscriptions", raw, plan_id=data_b[1].pk).json()["count"] == 0


def test_isolation_credit_notes_and_payments(client, key_a, org_a, org_b, data_a, data_b):
    _, raw = key_a
    billing.create_credit_note(data_b[3], reason="x", amount=Decimal("1.00"))
    billing.record_payment(data_b[3], Decimal("2.00"))
    billing.create_credit_note(data_a[3], reason="y", amount=Decimal("1.00"))
    billing.record_payment(data_a[3], Decimal("2.00"))
    assert get(client, "credit_notes", raw).json()["count"] == 1
    assert get(client, "payments", raw).json()["count"] == 1
    assert get(client, "payments", raw, invoice_id=data_b[3].pk).json()["count"] == 0
    assert get(client, "credit_notes", raw, invoice_id=data_b[3].pk).json()["count"] == 0


# ── content / pagination / filters ──────────────────────────────────────

def test_invoice_shape(client, key_a, data_a):
    inv = data_a[3]
    billing.record_payment(inv, Decimal("4.00"))
    row = get(client, "invoices", key_a[1]).json()["results"][0]
    assert row["number"] == inv.display_number and row["status"] == "partially_paid"
    assert row["total"] == "10.00" and row["amount_paid"] == "4.00" and row["balance"] == "6.00"
    assert row["lines"][0]["description"] == data_a[1].name


def test_pagination_bounded(client, key_a, org_a, data_a):
    for i in range(130):
        data_a[0].__class__.objects.create(organization=org_a, name=f"c{i}")
    _, raw = key_a
    body = get(client, "customers", raw, page_size=100000).json()
    assert body["page_size"] == 100 and len(body["results"]) == 100 and body["count"] == 131
    assert body["next"] and body["next_cursor"]
    p2 = get(client, "customers", raw, cursor=body["next_cursor"], page_size=100).json()
    assert len(p2["results"]) == 31 and p2["next"] is None and p2["next_cursor"] is None
    seen = [r["id"] for r in body["results"]] + [r["id"] for r in p2["results"]]
    assert len(set(seen)) == 131
    assert get(client, "customers", raw, cursor="!!").status_code == 400
    assert get(client, "customers", raw, page_size=0).json()["page_size"] == 1
    assert get(client, "customers", raw, page_size="abc").json()["page_size"] == 25


def test_filters(client, key_a, org_a, data_a):
    _, raw = key_a
    assert get(client, "invoices", raw, status="pending").json()["count"] == 1
    assert get(client, "invoices", raw, status="paid").json()["count"] == 0
    assert get(client, "invoices", raw, customer_id=data_a[0].pk).json()["count"] == 1
    assert get(client, "invoices", raw, customer_id="x").json()["count"] == 0
    assert get(client, "invoices", raw, due_date_from="2026-03-01").json()["count"] == 0
    assert get(client, "invoices", raw, due_date_to="2026-03-01").json()["count"] == 1
    assert get(client, "customers", raw, q="cust-a").json()["count"] == 1


def test_rate_limit_per_key(client, key_a, org_a, settings, data_a):
    settings.API_RATE_LIMIT_PER_MINUTE = 3
    _, raw = key_a
    codes = [get(client, "customers", raw).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    assert get(client, "customers", raw).has_header("Retry-After")
    # another key is not affected
    _, other = keys.create_key(org_a, "other")
    assert get(client, "customers", other).status_code == 200


# ── management UI ───────────────────────────────────────────────────────

def test_manage_requires_permission(client, org_a):
    client.force_login(make_member(org_a, "viewer", "v1"))
    client.post(reverse("api_key_create"), {"name": "x"})
    assert not ApiKey.objects.exists()


def test_owner_creates_and_revokes_key_via_ui(owner_client, org_a):
    r = owner_client.post(reverse("api_key_create"), {"name": "ui"})
    assert r.status_code == 200 and b"mjd_" in r.content
    key = ApiKey.objects.get()
    assert key.organization == org_a
    # the page after creation does not reveal it again
    assert key.prefix.encode() in owner_client.get(reverse("api_settings")).content
    owner_client.post(reverse("api_key_revoke", args=[key.pk]))
    key.refresh_from_db()
    assert key.revoked_at is not None


def test_cannot_revoke_other_orgs_key(owner_client, org_b):
    key, _ = keys.create_key(org_b, "theirs")
    assert owner_client.post(reverse("api_key_revoke", args=[key.pk])).status_code == 404
    key.refresh_from_db()
    assert key.revoked_at is None


def test_settings_page_lists_only_own_org(owner_client, org_a, org_b):
    keys.create_key(org_a, "mine")
    keys.create_key(org_b, "theirs-secret-name")
    page = owner_client.get(reverse("api_settings")).content.decode()
    assert "mine" in page and "theirs-secret-name" not in page


# ── webhooks ────────────────────────────────────────────────────────────

@pytest.fixture
def hook_env(settings, monkeypatch):
    settings.WEBHOOK_ALLOW_PRIVATE_TARGETS = True
    calls = []
    state = {"status": 200}

    def post(url, body, headers):
        calls.append((url, body, headers))
        s = state["status"]
        if isinstance(s, Exception):
            raise s
        return s
    monkeypatch.setattr(webhooks, "_post", post)
    return calls, state


@pytest.fixture
def endpoint(org_a):
    return webhooks.create_endpoint(org_a, "https://example.com/hook", [], org_a.owner_user)


def test_signature_verifiable(endpoint, hook_env, org_a, data_a):
    calls, _ = hook_env
    [delivery] = webhooks.emit(org_a.id, "invoice.issued", {"x": 1})
    webhooks.attempt(delivery)
    url, body, headers = calls[0]
    assert webhooks.verify(endpoint.secret, headers["X-Mujaddid-Signature"], body)
    assert not webhooks.verify("wrong", headers["X-Mujaddid-Signature"], body)
    assert not webhooks.verify(endpoint.secret, headers["X-Mujaddid-Signature"], body + b" ")
    old = webhooks.sign(endpoint.secret, int(time.time()) - 3600, body)
    assert not webhooks.verify(endpoint.secret, old, body)
    assert json.loads(body)["event"] == "invoice.issued"
    assert headers["X-Mujaddid-Event"] == "invoice.issued"
    delivery.refresh_from_db()
    assert delivery.status == "succeeded" and delivery.attempts == 1


def test_retry_on_5xx_with_backoff_then_success(endpoint, hook_env, org_a, data_a):
    calls, state = hook_env
    state["status"] = 503
    [d] = webhooks.emit(org_a.id, "invoice.paid", {})
    t0 = time.time()
    webhooks.attempt(d)
    d.refresh_from_db()
    assert d.status == "pending" and d.attempts == 1 and d.response_status == 503
    assert 50 < d.next_attempt_at.timestamp() - t0 < 70
    # not due yet -> the sweeper skips it
    assert webhooks.deliver_due()["attempted"] == 0
    WebhookDelivery.objects.filter(pk=d.pk).update(next_attempt_at=d.created_at)
    state["status"] = 200
    assert webhooks.deliver_due() == {"attempted": 1, "succeeded": 1, "failed": 0}
    d.refresh_from_db()
    assert d.status == "succeeded" and d.attempts == 2 and len(calls) == 2


def test_gives_up_after_max_attempts(endpoint, hook_env, org_a, data_a):
    _, state = hook_env
    state["status"] = 500
    [d] = webhooks.emit(org_a.id, "invoice.paid", {})
    for _ in range(webhooks.MAX_ATTEMPTS + 2):
        WebhookDelivery.objects.filter(pk=d.pk).update(next_attempt_at=d.created_at)
        webhooks.deliver_due()
    d.refresh_from_db()
    assert d.status == "failed" and d.attempts == webhooks.MAX_ATTEMPTS


def test_4xx_is_permanent_and_network_error_retried(endpoint, hook_env, org_a, data_a):
    _, state = hook_env
    state["status"] = 410
    [d] = webhooks.emit(org_a.id, "invoice.paid", {})
    webhooks.attempt(d)
    d.refresh_from_db()
    assert d.status == "failed" and d.attempts == 1
    state["status"] = TimeoutError("boom")
    [d2] = webhooks.emit(org_a.id, "invoice.paid", {})
    webhooks.attempt(d2)
    d2.refresh_from_db()
    assert d2.status == "pending" and "TimeoutError" in d2.last_error


def test_event_subscription_filter(org_a, hook_env, data_a):
    webhooks.create_endpoint(org_a, "https://example.com/a", ["invoice.paid"])
    assert webhooks.emit(org_a.id, "invoice.issued", {}) == []
    assert len(webhooks.emit(org_a.id, "invoice.paid", {})) == 1


def test_webhook_isolation(org_a, org_b, hook_env, data_a):
    webhooks.create_endpoint(org_b, "https://example.com/b", [])
    assert webhooks.emit(org_a.id, "invoice.issued", {}) == []


def test_delivery_attempts_logged(endpoint, hook_env, org_a, data_a):
    _, state = hook_env
    state["status"] = 500
    [d] = webhooks.emit(org_a.id, "invoice.paid", {})
    webhooks.attempt(d)
    state["status"] = 200
    webhooks.attempt(d)
    logs = ActivityLog.objects.filter(entity_type="webhook_delivery", org_id=org_a.id)
    assert {l.action for l in logs} == {"failed", "delivered"}
    assert ActivityLog.objects.filter(entity_type="webhook_endpoint", action="created").exists()


def test_ssrf_guard(settings, org_a):
    settings.WEBHOOK_ALLOW_PRIVATE_TARGETS = False
    for url in ("http://example.com/x", "https://127.0.0.1/x", "https://169.254.169.254/x",
                "https://10.0.0.5/x", "ftp://example.com", "not a url"):
        with pytest.raises(webhooks.WebhookConfigError):
            webhooks.create_endpoint(org_a, url, [])


def test_secret_not_leaked_after_creation(owner_client, org_a, settings):
    settings.WEBHOOK_ALLOW_PRIVATE_TARGETS = True
    r = owner_client.post(reverse("api_webhook_create"), {"url": "https://example.com/h",
                                                          "events": ["invoice.paid"]})
    ep = WebhookEndpoint.objects.get()
    assert ep.secret.encode() in r.content
    assert ep.secret.encode() not in owner_client.get(reverse("api_settings")).content


# ── event wiring ────────────────────────────────────────────────────────

def events(org):
    return list(WebhookDelivery.objects.filter(organization=org).values_list("event", flat=True))


def test_business_events_emit_webhooks(endpoint, hook_env, org_a, data_a):
    customer, plan, sub, invoice = data_a
    billing.record_issued(invoice, org_a.owner_user)
    billing.record_payment(invoice, Decimal("10.00"))
    note = billing.create_credit_note(invoice, reason="r", amount=Decimal("1.00"))
    sub_services.cancel_subscription(sub, reason="bye", user=org_a.owner_user)
    got = events(org_a)
    assert {"invoice.issued", "invoice.paid", "credit_note.issued", "subscription.cancelled"} <= set(got)
    paid = WebhookDelivery.objects.get(event="invoice.paid").payload
    assert paid["data"]["invoice"]["id"] == invoice.pk and paid["organization_id"] == org_a.id
    cn = WebhookDelivery.objects.get(event="credit_note.issued").payload
    assert cn["data"]["credit_note"]["number"] == note.display_number


def test_scheduled_cancel_emits_only_when_finalized(endpoint, hook_env, org_a, data_a):
    sub = data_a[2]
    sub_services.cancel_subscription(sub, at_period_end=True)
    assert "subscription.cancelled" not in events(org_a)
    sub_services.finalize_scheduled_cancellation(sub)
    assert "subscription.cancelled" in events(org_a)


def test_first_attempt_runs_after_commit(endpoint, hook_env, org_a, data_a,
                                         django_capture_on_commit_callbacks):
    calls, _ = hook_env
    with django_capture_on_commit_callbacks(execute=True):
        webhooks.emit(org_a.id, "invoice.issued", {})
    assert len(calls) == 1


def test_webhook_failure_never_breaks_business_op(endpoint, org_a, data_a, monkeypatch,
                                                  django_capture_on_commit_callbacks):
    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(webhooks, "_post", boom)
    with django_capture_on_commit_callbacks(execute=True):
        webhooks.emit(org_a.id, "invoice.issued", {})
    assert WebhookDelivery.objects.get().status == "pending"


def test_no_invoice_mutation_surface(client, key_a, data_a):
    """Issued invoices are never edited or deleted through the API."""
    _, raw = key_a
    before = Invoice.objects.values()[0]
    for method in ("post", "put", "patch", "delete"):
        getattr(client, method)(reverse("api:invoices"), HTTP_AUTHORIZATION=f"Bearer {raw}")
    assert Invoice.objects.values()[0] == before and CreditNote.objects.count() == 0


def test_run_webhooks_endpoint_requires_token(client, monkeypatch, endpoint, hook_env, org_a, data_a):
    assert client.get(reverse("run_webhooks")).status_code == 404
    monkeypatch.setenv("RENEWAL_JOB_TOKEN", "tok")
    assert client.get(reverse("run_webhooks")).status_code == 403
    r = client.get(reverse("run_webhooks"), HTTP_AUTHORIZATION="Bearer tok")
    assert r.status_code == 200 and r.json()["attempted"] == 0


# ── MOJ-138: scopes, detail endpoints, failed-auth log ──────────────────

def detail(client, name, pk, raw=None):
    headers = {"HTTP_AUTHORIZATION": f"Bearer {raw}"} if raw else {}
    return client.get(reverse(f"api:{name}", args=[pk]), **headers)


def test_detail_endpoints_and_cross_tenant_404(client, key_a, org_a, org_b, data_a, data_b):
    _, raw = key_a
    billing.create_credit_note(data_b[3], reason="x", amount=Decimal("1.00"))
    billing.record_payment(data_b[3], Decimal("2.00"))
    billing.create_credit_note(data_a[3], reason="y", amount=Decimal("1.00"))
    billing.record_payment(data_a[3], Decimal("2.00"))
    from billing.models import CreditNote, Payment
    mine = {"customer_detail": data_a[0].pk, "subscription_detail": data_a[2].pk,
            "invoice_detail": data_a[3].pk, "credit_note_detail": CreditNote.objects.get(
                invoice=data_a[3]).pk, "payment_detail": Payment.objects.get(invoice=data_a[3]).pk}
    theirs = {"customer_detail": data_b[0].pk, "subscription_detail": data_b[2].pk,
              "invoice_detail": data_b[3].pk, "credit_note_detail": CreditNote.objects.get(
                  invoice=data_b[3]).pk, "payment_detail": Payment.objects.get(invoice=data_b[3]).pk}
    for name, pk in mine.items():
        r = detail(client, name, pk, raw)
        assert r.status_code == 200 and r.json()["id"] == pk, name
    for name, pk in theirs.items():
        assert detail(client, name, pk, raw).status_code == 404, name
    assert detail(client, "invoice_detail", data_a[3].pk).status_code == 401


def test_scope_default_read_cannot_write(client, org_a, data_a):
    key, raw = keys.create_key(org_a, "ro", org_a.owner_user)
    assert key.scope == "read"
    r = client.post(reverse("api:usage"), "{}", content_type="application/json",
                    HTTP_AUTHORIZATION=f"Bearer {raw}")
    assert r.status_code == 403 and r.json()["error"]["code"] == "insufficient_scope"
    assert get(client, "usage", raw).status_code == 200


def test_write_scope_passes_scope_check_but_never_mutates_invoices(client, org_a, data_a):
    _, raw = keys.create_key(org_a, "rw", org_a.owner_user, scope="write")
    r = client.post(reverse("api:usage"), "{}", content_type="application/json",
                    HTTP_AUTHORIZATION=f"Bearer {raw}")
    assert r.status_code == 400  # past the scope gate, rejected on content
    for name in ("invoices", "credit_notes", "payments"):
        for method in ("post", "put", "patch", "delete"):
            assert getattr(client, method)(reverse(f"api:{name}"), HTTP_AUTHORIZATION=f"Bearer {raw}").status_code == 405
    for method in ("post", "put", "patch", "delete"):
        r = getattr(client, method)(reverse("api:invoice_detail", args=[data_a[3].pk]),
                                    HTTP_AUTHORIZATION=f"Bearer {raw}")
        assert r.status_code == 405
    assert Invoice.objects.count() == 1


def test_invalid_scope_rejected(org_a):
    with pytest.raises(ValueError):
        keys.create_key(org_a, "x", org_a.owner_user, scope="admin")


def test_failed_auth_with_known_prefix_logged_once(client, key_a, org_a, data_a):
    key, raw = key_a
    bad = raw[:-3] + "xyz"
    for _ in range(3):
        assert get(client, "customers", bad).status_code == 401
    logs = ActivityLog.objects.filter(entity_type="api_key", action="failed")
    assert logs.count() == 1  # throttled
    log = logs.get()
    assert log.org_id.int == org_a.id and log.entity_id.int == key.pk
    assert log.metadata["reason"] == "bad_secret" and log.created_at
    assert raw not in str(log.metadata) and bad not in str(log.metadata)
    keys.revoke_key(key, org_a.owner_user)
    assert get(client, "customers", raw).status_code == 401
    assert ActivityLog.objects.filter(action="failed", metadata__reason="revoked").count() == 1


def test_unknown_key_401_no_log(client, data_a):
    assert get(client, "customers", "mjd_deadbeef_whatever").status_code == 401
    assert not ActivityLog.objects.filter(action="failed").exists()


def test_rate_limit_429(client, key_a, data_a, settings):
    settings.API_RATE_LIMIT_PER_MINUTE = 2
    _, raw = key_a
    assert get(client, "customers", raw).status_code == 200
    assert get(client, "customers", raw).status_code == 200
    r = get(client, "customers", raw)
    assert r.status_code == 429 and r["Retry-After"]


def test_ui_creates_scoped_key_and_logs(owner_client, org_a):
    owner_client.post(reverse("api_key_create"), {"name": "rw", "scope": "write"})
    key = ApiKey.objects.for_org(org_a).get(name="rw")
    assert key.scope == "write"
    assert ActivityLog.objects.filter(entity_type="api_key", action="created",
                                      metadata__scope="write").exists()
    owner_client.post(reverse("api_key_create"), {"name": "bad", "scope": "root"})
    assert not ApiKey.objects.for_org(org_a).filter(name="bad").exists()
