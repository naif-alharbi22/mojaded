from datetime import timedelta
from unittest import mock

import pytest
from django.core import mail, signing
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from activity.models import ActivityLog
from billing import sharing
from billing.models import Invoice
from billing.services import create_credit_note

from .conftest import make_data, make_member

pytestmark = pytest.mark.django_db


def _data(org, tag, email="cust@example.com"):
    customer, _plan, _sub, inv = make_data(org, tag)
    customer.email = email
    customer.save()
    return inv


def _logs(org, action):
    return ActivityLog.objects.filter(org_id=org.id, action=action)


def _snapshot(inv):
    inv.refresh_from_db()
    return (inv.number, inv.amount, inv.subtotal, inv.tax_amount, inv.status)


def test_send_invoice_emails_and_logs(owner_client, org_a):
    inv = _data(org_a, "a")
    before = _snapshot(inv)
    r = owner_client.post(reverse("billing:send_invoice", args=[inv.id]))
    assert r.status_code == 200
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["cust@example.com"]
    assert inv.display_number in mail.outbox[0].subject
    entry = _logs(org_a, "sent").get()
    assert entry.user == org_a.owner_user and entry.entity_id.int == inv.id
    assert entry.metadata["state_before"] == entry.metadata["state_after"]
    assert entry.metadata["recipient"] == "cust@example.com"
    assert _snapshot(inv) == before  # immutable
    owner_client.post(reverse("billing:send_invoice", args=[inv.id]))  # resend
    assert len(mail.outbox) == 2 and _logs(org_a, "sent").count() == 2


def test_send_credit_note(owner_client, org_a):
    inv = _data(org_a, "a")
    note = create_credit_note(inv, reason="x", user=org_a.owner_user)
    r = owner_client.post(reverse("billing:send_credit_note", args=[note.id]))
    assert r.status_code == 200 and len(mail.outbox) == 1
    assert note.display_number in mail.outbox[0].subject
    assert _logs(org_a, "sent").filter(entity_type="credit_note").count() == 1


def test_cross_tenant_send_denied(owner_client, org_a, org_b):
    inv_b = _data(org_b, "b")
    note_b = create_credit_note(_data(org_b, "b2"), reason="x")
    assert owner_client.post(reverse("billing:send_invoice", args=[inv_b.id])).status_code in (200, 403, 404)
    assert owner_client.post(reverse("billing:send_credit_note", args=[note_b.id])).status_code in (200, 403, 404)
    assert mail.outbox == []
    assert not ActivityLog.objects.filter(action__in=["sent", "failed"]).exists()


def test_send_requires_edit_permission(client, org_a):
    inv = _data(org_a, "a")
    client.force_login(make_member(org_a, "viewer", "vw"))
    client.post(reverse("billing:send_invoice", args=[inv.id]))
    assert mail.outbox == []


def test_get_not_allowed(owner_client, org_a):
    inv = _data(org_a, "a")
    assert owner_client.get(reverse("billing:send_invoice", args=[inv.id])).status_code == 405


def test_failure_logged(owner_client, org_a):
    inv = _data(org_a, "a")
    with mock.patch("billing.sharing.send_mail", side_effect=OSError("smtp down")):
        owner_client.post(reverse("billing:send_invoice", args=[inv.id]))
    f = _logs(org_a, "failed").get()
    assert "smtp down" in f.metadata["error"] and f.user == org_a.owner_user
    assert not _logs(org_a, "sent").exists()


def test_no_email_logged_as_failure(owner_client, org_a):
    inv = _data(org_a, "a", email="")
    owner_client.post(reverse("billing:send_invoice", args=[inv.id]))
    assert mail.outbox == [] and _logs(org_a, "failed").count() == 1


def test_signed_link_opens_without_login(owner_client, org_a):
    inv = _data(org_a, "a")
    owner_client.post(reverse("billing:send_invoice", args=[inv.id]))
    link = [ln for ln in mail.outbox[0].body.splitlines() if "/billing/share/" in ln][0].strip()
    anon = Client()
    r = anon.get(link.replace("http://testserver", ""))
    assert r.status_code == 200 and inv.display_number in r.content.decode()
    assert "no-store" in r["Cache-Control"]


def test_link_cannot_open_other_invoice(client, org_a, org_b):
    inv_a, inv_b = _data(org_a, "a"), _data(org_b, "b")
    token = sharing.make_token(sharing.KIND_INVOICE, inv_a)
    body = client.get(reverse("billing:shared_document", args=[token])).content.decode()
    assert inv_a.display_number in body
    # token naming A's id but B's org is rejected; B's invoice is never reachable
    forged = signing.dumps({"k": "inv", "i": inv_a.id, "o": org_b.id}, salt=sharing.SALT)
    assert client.get(reverse("billing:shared_document", args=[forged])).status_code == 404
    # kind confusion: invoice pk used as credit note pk
    forged = signing.dumps({"k": "cn", "i": inv_b.id, "o": org_b.id}, salt=sharing.SALT)
    assert client.get(reverse("billing:shared_document", args=[forged])).status_code == 404


def test_tampered_and_foreign_salt_rejected(client, org_a):
    inv = _data(org_a, "a")
    token = sharing.make_token(sharing.KIND_INVOICE, inv)
    bad = token[:-2] + ("AA" if token[-2:] != "AA" else "BB")
    assert client.get(reverse("billing:shared_document", args=[bad])).status_code == 404
    other = signing.dumps({"k": "inv", "i": inv.id, "o": org_a.id}, salt="other")
    assert client.get(reverse("billing:shared_document", args=[other])).status_code == 404


def test_link_expires(client, org_a, settings):
    inv = _data(org_a, "a")
    token = sharing.make_token(sharing.KIND_INVOICE, inv)
    url = reverse("billing:shared_document", args=[token])
    assert client.get(url).status_code == 200
    future = timezone.now() + timedelta(days=31)
    with mock.patch("time.time", return_value=future.timestamp()):
        assert client.get(url).status_code == 404
    settings.INVOICE_LINK_MAX_AGE_DAYS = 60
    with mock.patch("time.time", return_value=future.timestamp()):
        assert client.get(url).status_code == 200


@pytest.mark.parametrize("lang,needle", [("ar", "مرحبًا"), ("en", "Hello")])
def test_email_language(owner_client, org_a, lang, needle):
    inv = _data(org_a, "a")
    owner_client.post(reverse("billing:send_invoice", args=[inv.id]), {"language": lang})
    assert needle in mail.outbox[0].body
    if lang == "ar":
        assert "Hello" not in mail.outbox[0].body
    assert _logs(org_a, "sent").get().metadata["language"] == lang
