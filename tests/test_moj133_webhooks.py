import uuid
from datetime import date

import pytest
from django.urls import reverse

from activity.models import ActivityLog
from api import webhooks
from api.models import WebhookDelivery, WebhookEndpoint
from billing import payments
from billing.models import PaymentAttempt
from billing.services import mark_invoice_paid
from subscriptions import services as sub_services
from tests.conftest import make_member

pytestmark = pytest.mark.django_db


@pytest.fixture
def hook(settings, org_a, monkeypatch):
    settings.WEBHOOK_ALLOW_PRIVATE_TARGETS = True
    monkeypatch.setattr(webhooks, "_post", lambda *a, **k: 200)
    return webhooks.create_endpoint(org_a, "https://example.com/h", [], org_a.owner_user)


def _events(org):
    return set(WebhookDelivery.objects.filter(organization=org).values_list("event", flat=True))


def test_subscription_created_event(hook, org_a, data_a):
    customer, plan, _, _ = data_a
    sub_services.create_subscription(organization=org_a, customer=customer, plan=plan,
                                     start_date=date(2026, 3, 1))
    assert "subscription.created" in _events(org_a)


def test_renewed_and_paid_events_and_invoice_untouched(hook, org_a, data_a, monkeypatch):
    invoice = data_a[3]
    amount = invoice.amount
    mark_invoice_paid(invoice, org_a.owner_user)
    assert {"invoice.paid", "subscription.renewed"} <= _events(org_a)
    invoice.refresh_from_db()
    assert invoice.amount == amount and invoice.status == "paid"
    # a failing receiver never alters the invoice
    WebhookDelivery.objects.update(next_attempt_at=invoice.created_at)
    monkeypatch.setattr(webhooks, "_post", lambda *a, **k: 500)
    webhooks.deliver_due()
    invoice.refresh_from_db()
    assert invoice.amount == amount and invoice.status == "paid"


def test_payment_failed_event(hook, org_a, data_a):
    att = PaymentAttempt.objects.create(
        organization=org_a, invoice=data_a[3], provider="x", amount=data_a[3].amount, currency="SAR")
    payments._fail(att, "card declined")
    d = WebhookDelivery.objects.get(event="payment.failed")
    assert d.payload["data"]["payment_attempt"]["error"] == "card declined"


def test_events_only_for_owning_org(hook, org_a, org_b, data_a, data_b):
    mark_invoice_paid(data_b[3], org_b.owner_user)
    assert WebhookDelivery.objects.count() == 0


def test_update_and_delete_logged(hook, org_a):
    secret = hook.secret
    webhooks.update_endpoint(hook, "https://example.com/new", ["invoice.paid"], True, org_a.owner_user)
    hook.refresh_from_db()
    assert hook.url.endswith("/new") and hook.events == ["invoice.paid"] and hook.secret == secret
    log = ActivityLog.objects.get(entity_type="webhook_endpoint", action="updated")
    assert log.metadata["before"]["url"].endswith("/h")
    pk = hook.pk
    webhooks.delete_endpoint(hook, org_a.owner_user)
    assert not WebhookEndpoint.objects.filter(pk=pk).exists()
    assert ActivityLog.objects.filter(entity_type="webhook_endpoint", action="deleted",
                                      entity_id=uuid.UUID(int=pk)).exists()


def test_update_rejects_ssrf(settings, hook):
    settings.WEBHOOK_ALLOW_PRIVATE_TARGETS = False
    with pytest.raises(webhooks.WebhookConfigError):
        webhooks.update_endpoint(hook, "https://127.0.0.1/x", [], True)


@pytest.mark.parametrize("slug,allowed", [("admin", True), ("manager", False),
                                          ("accountant", False), ("viewer", False)])
def test_role_permission(settings, org_a, client, slug, allowed):
    settings.WEBHOOK_ALLOW_PRIVATE_TARGETS = True
    client.force_login(make_member(org_a, slug, "u-" + slug))
    r = client.post(reverse("api_webhook_create"), {"url": "https://example.com/z", "events": ["invoice.paid"]})
    assert (r.status_code == 200) is allowed
    assert WebhookEndpoint.objects.filter(organization=org_a).exists() is allowed


def test_owner_views_edit_delete_and_cross_tenant(settings, org_a, org_b, owner_client, hook):
    settings.WEBHOOK_ALLOW_PRIVATE_TARGETS = True
    other = webhooks.create_endpoint(org_b, "https://example.com/b", [])
    r = owner_client.post(reverse("api_webhook_update", args=[hook.pk]),
                          {"url": "https://example.com/edited", "events": ["invoice.issued"], "is_active": "on"})
    assert r.status_code == 302
    hook.refresh_from_db()
    assert hook.events == ["invoice.issued"]
    assert owner_client.post(reverse("api_webhook_update", args=[other.pk]), {"url": "https://x.com"}).status_code == 404
    assert owner_client.post(reverse("api_webhook_delete", args=[other.pk])).status_code == 404
    assert owner_client.post(reverse("api_webhook_delete", args=[hook.pk])).status_code == 302
    assert WebhookEndpoint.objects.filter(pk=other.pk).exists()


def test_secret_shown_once(settings, org_a, owner_client):
    settings.WEBHOOK_ALLOW_PRIVATE_TARGETS = True
    r = owner_client.post(reverse("api_webhook_create"), {"url": "https://example.com/s"})
    secret = WebhookEndpoint.objects.get().secret
    assert secret.encode() in r.content
    assert secret.encode() not in owner_client.get(reverse("api_settings")).content


def test_update_validation_error_reopens_edit_panel(settings, owner_client, hook):
    settings.WEBHOOK_ALLOW_PRIVATE_TARGETS = False
    r = owner_client.post(reverse("api_webhook_update", args=[hook.pk]), {"url": "https://127.0.0.1/x"})
    assert r.status_code == 200
    html = r.content.decode()
    assert 'role="alert"' in html
    assert "open" in html.split("<details", 1)[1].split(">", 1)[0]
