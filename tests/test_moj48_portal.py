from datetime import timedelta
from decimal import Decimal
from unittest import mock

import pytest
from django.core import mail
from django.test import override_settings
from django.urls import reverse
from django.utils import translation

from accounts.models import AuthThrottle
from activity.models import ActivityLog
from billing import portal
from billing.models import Invoice, PortalAccess
from billing.services import create_credit_note, record_payment

from .conftest import make_data

pytestmark = pytest.mark.django_db


def _token(customer, user=None):
    return portal.issue_link(customer, user)


def _first(html_bytes):
    return html_bytes.decode()


def test_portal_shows_only_that_customers_documents(client, org_a):
    c1, _p, _s, inv1 = make_data(org_a, "one")
    c2, _p2, _s2, inv2 = make_data(org_a, "two")
    note = create_credit_note(inv1, reason="r", user=org_a.owner_user, amount=Decimal("3.00")) \
        if "amount" in create_credit_note.__code__.co_varnames else create_credit_note(inv1, reason="r", user=org_a.owner_user)
    r = client.get(reverse("billing:portal_home", args=[_token(c1)]))
    assert r.status_code == 200
    body = r.content.decode()
    assert inv1.display_number in body and note.display_number in body
    assert "cust-two" not in body
    assert reverse("billing:portal_invoice", args=["x", inv2.pk]).split("/invoice/")[1] not in body or inv2.pk == inv1.pk
    assert r["Cache-Control"] == "private, no-store"


def test_cross_customer_and_cross_org_documents_404(client, org_a, org_b):
    c1, *_r, inv1 = make_data(org_a, "one")
    _c2, *_r2, inv2 = make_data(org_a, "two")
    _cb, *_rb, invb = make_data(org_b, "b")
    t = _token(c1)
    assert client.get(reverse("billing:portal_invoice", args=[t, inv1.pk])).status_code == 200
    assert client.get(reverse("billing:portal_invoice", args=[t, inv2.pk])).status_code == 404
    assert client.get(reverse("billing:portal_invoice", args=[t, invb.pk])).status_code == 404
    note2 = create_credit_note(inv2, reason="r", user=org_a.owner_user)
    assert client.get(reverse("billing:portal_credit_note", args=[t, note2.pk])).status_code == 404
    assert client.post(reverse("billing:portal_pay", args=[t, inv2.pk])).status_code == 404


def test_tampered_expired_garbage_tokens_404(client, org_a):
    c1, *_ = make_data(org_a, "one")
    t = _token(c1)
    assert client.get(reverse("billing:portal_home", args=[t + "x"])).status_code == 404
    assert client.get(reverse("billing:portal_home", args=["garbage"])).status_code == 404
    from billing import sharing
    inv_token = sharing.make_token("inv", Invoice.objects.filter(organization=org_a).first())
    assert client.get(reverse("billing:portal_home", args=[inv_token])).status_code == 404  # wrong salt
    with mock.patch("django.core.signing.time.time", return_value=__import__("time").time() + 31 * 86400):
        assert client.get(reverse("billing:portal_home", args=[t])).status_code == 404


def test_revoke_then_resend(owner_client, client, org_a):
    c1, *_ = make_data(org_a, "one")
    c1.email = "c@example.com"; c1.save()
    r = owner_client.post(reverse("billing:portal_send", args=[c1.pk]))
    assert r.status_code == 200 and len(mail.outbox) == 1
    link = [ln for ln in mail.outbox[0].body.splitlines() if "/billing/portal/" in ln][0]
    assert client.get(link).status_code == 200
    owner_client.post(reverse("billing:portal_revoke", args=[c1.pk]))
    assert client.get(link).status_code == 404
    entry = ActivityLog.objects.get(org_id=org_a.id, action="portal_revoked")
    assert entry.user == org_a.owner_user and entry.metadata["state_after"]["revoked"] is True
    owner_client.post(reverse("billing:portal_send", args=[c1.pk]))
    new_link = [ln for ln in mail.outbox[-1].body.splitlines() if "/billing/portal/" in ln][0]
    assert client.get(link).status_code == 404  # old link stays dead
    assert client.get(new_link).status_code == 200
    assert ActivityLog.objects.filter(org_id=org_a.id, action="sent").count() == 2


def test_send_revoke_permission_and_tenant(org_a, org_b):
    from django.test import Client
    from .conftest import make_member
    cb, *_ = make_data(org_b, "b")
    cb.email = "b@example.com"; cb.save()
    ca, *_ = make_data(org_a, "a")
    ca.email = "a@example.com"; ca.save()
    owner = Client(); owner.force_login(org_a.owner_user)
    viewer = Client(); viewer.force_login(make_member(org_a, "viewer", "viewer-a"))
    anon = Client()
    for url in ("portal_send", "portal_revoke"):
        owner.post(reverse(f"billing:{url}", args=[cb.pk]))  # other org's customer
        viewer.post(reverse(f"billing:{url}", args=[ca.pk]))  # no billing.edit
        assert anon.post(reverse(f"billing:{url}", args=[ca.pk])).status_code == 302
    assert len(mail.outbox) == 0 and not PortalAccess.objects.exists()
    assert not ActivityLog.objects.filter(action__in=("sent", "portal_revoked")).exists()


def test_access_is_logged_with_customer_org_ip(client, org_a):
    c1, *_ = make_data(org_a, "one")
    t = _token(c1)
    client.get(reverse("billing:portal_home", args=[t]), REMOTE_ADDR="203.0.113.9")
    e = ActivityLog.objects.get(org_id=org_a.id, action="portal_viewed")
    assert e.ip_address == "203.0.113.9" and e.metadata["customer_id"] == c1.pk
    assert e.entity_type == "client"
    # failed access logs nothing
    client.get(reverse("billing:portal_home", args=["bad"]))
    assert ActivityLog.objects.filter(action="portal_viewed").count() == 1


def test_rate_limited(client, org_a, monkeypatch):
    c1, *_ = make_data(org_a, "one")
    t = _token(c1)
    monkeypatch.setattr(portal, "RATE_LIMIT", 3)
    codes = [client.get(reverse("billing:portal_home", args=[t])).status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[-1] == 429
    assert client.get(reverse("billing:portal_home", args=["bad"])).status_code == 429  # also for bad tokens


def test_balance_and_payments_shown(client, org_a):
    c1, _p, _s, inv = make_data(org_a, "one")
    record_payment(inv, Decimal("4.00"), user=org_a.owner_user)
    body = client.get(reverse("billing:portal_home", args=[_token(c1)])).content.decode()
    assert "6.00" in body and "4.00" in body


@pytest.mark.parametrize("lang,direction", [("ar", "rtl"), ("en", "ltr")])
def test_i18n_render(client, org_a, lang, direction):
    c1, *_ = make_data(org_a, "one")
    client.cookies["django_language"] = lang
    body = client.get(reverse("billing:portal_home", args=[_token(c1)])).content.decode()
    assert f'dir="{direction}"' in body
    assert ("الرصيد المستحق" in body) if lang == "ar" else ("Outstanding balance" in body)
