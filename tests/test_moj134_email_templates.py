import uuid
from datetime import timedelta

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from activity.models import ActivityLog
from billing import emailing, retries
from billing.dunning import run_dunning
from billing.models import EmailTemplate
from billing.services import create_credit_note

from .conftest import make_data, make_member

pytestmark = pytest.mark.django_db
URL = "setting:email_templates"


def _customer(org, tag="a", lang="en", name=None):
    customer, _p, _s, inv = make_data(org, tag)
    customer.email, customer.language = "cust@example.com", lang
    if name:
        customer.name = name
    customer.save()
    return customer, inv


def _tpl(org, key, lang, subject, body):
    return EmailTemplate.objects.create(organization=org, key=key, language=lang, subject=subject, body=body)


def _logs(org):
    return ActivityLog.objects.filter(org_id=uuid.UUID(int=org.id), metadata__setting="email_templates")


# ---- rendering -----------------------------------------------------------

def test_renders_en_and_ar_by_customer_language(org_a):
    _tpl(org_a, "receipt", "en", "EN {{ invoice_number }}", "Hi {{ customer_name }} from {{ brand_name }}")
    _tpl(org_a, "receipt", "ar", "AR {{ invoice_number }}", "مرحبا {{ customer_name }}")
    vals = {"customer_name": "Sam", "invoice_number": "I-1"}
    en = emailing.render_custom(org_a, "receipt", "en", vals)
    ar = emailing.render_custom(org_a, "receipt", "ar", vals)
    assert en[0] == "EN I-1" and "Hi Sam from org-a" in en[1] and 'dir="ltr"' in en[2]
    assert ar[0] == "AR I-1" and 'dir="rtl"' in ar[2] and "direction:rtl" in ar[2]


def test_no_template_injection():
    evil = "{{ customer_name }} {% load x %} {{ 7*7 }}"
    for text in (evil, "{{ invoice.organization.owner.password }}", "{{ unknown }}", "{{ a"):
        with pytest.raises(emailing.TemplateError):
            emailing.validate("receipt", "s", text)


def test_values_escaped_and_never_reexpanded(org_a):
    _tpl(org_a, "receipt", "en", "S {{ customer_name }}", "Hi {{ customer_name }} <b>x</b>")
    name = '<script>alert(1)</script>{{ link }}\r\nBcc: x@evil.com'
    subject, text, html = emailing.render_custom(org_a, "receipt", "en", {"customer_name": name, "link": "SECRET"})
    assert "<script>" not in html and "&lt;script&gt;" in html and "&lt;b&gt;x&lt;/b&gt;" in html
    assert "SECRET" not in text and "SECRET" not in html  # no second expansion
    assert "\n" not in subject and "\r" not in subject


# ---- fallback ------------------------------------------------------------

def test_defaults_used_when_none_configured(org_a):
    customer, inv = _customer(org_a)
    assert emailing.render_custom(org_a, "receipt", "en", {}) is None
    inv.due_date = timezone.localdate()
    inv.save()
    run_dunning(inv.due_date)
    assert len(mail.outbox) == 1 and inv.display_number in mail.outbox[0].subject
    for key in emailing.KEYS:
        for lang in emailing.LANGS:
            s, b = emailing.DEFAULTS[key][lang]
            emailing.validate(key, s, b)  # shipped defaults satisfy their own allowlist


# ---- integration with the senders ----------------------------------------

def test_custom_dunning_and_branding(org_a):
    org_a.email_brand_name, org_a.email_reply_to = "Acme Care", "help@acme.test"
    org_a.logo_url = "https://cdn.test/logo.png"
    org_a.save()
    customer, inv = _customer(org_a, lang="ar", name="علي")
    _tpl(org_a, "renewal_reminder", "ar", "تذكير {{ invoice_number }}", "{{ customer_name }} {{ timing }} {{ amount }}")
    before = (inv.amount, inv.status, inv.number)
    run_dunning(inv.due_date)
    msg = mail.outbox[0]
    assert msg.subject == f"تذكير {inv.display_number}" and "علي" in msg.body
    assert msg.reply_to == ["help@acme.test"] and msg.from_email.startswith("Acme Care")
    html = msg.alternatives[0][0]
    assert 'dir="rtl"' in html and "https://cdn.test/logo.png" in html
    inv.refresh_from_db()
    assert (inv.amount, inv.status, inv.number) == before


def test_custom_payment_failed(org_a):
    customer, inv = _customer(org_a)
    _tpl(org_a, "payment_failed", "en", "Failed {{ invoice_number }}", "Pay {{ pay_url }} bal {{ balance }}")
    retry = type("R", (), {"attempt_no": 1})()
    attempt = type("A", (), {"checkout_url": "https://pay.test/x"})()
    assert retries._notify(inv, retry, attempt)
    assert mail.outbox[0].subject == f"Failed {inv.display_number}" and "https://pay.test/x" in mail.outbox[0].body


def test_custom_send_invoice_and_credit_note_do_not_alter_documents(owner_client, org_a):
    customer, inv = _customer(org_a)
    _tpl(org_a, "receipt", "en", "R {{ invoice_number }}", "link {{ link }}")
    _tpl(org_a, "credit_note_issued", "en", "CN {{ credit_note_number }}", "{{ amount }}")
    note = create_credit_note(inv, reason="x", user=org_a.owner_user)
    inv.refresh_from_db()
    snap = (inv.number, inv.amount, inv.status)
    owner_client.post(reverse("billing:send_invoice", args=[inv.id]), {"language": "en"})
    owner_client.post(reverse("billing:send_credit_note", args=[note.id]), {"language": "en"})
    assert [m.subject for m in mail.outbox] == [f"R {inv.display_number}", f"CN {note.display_number}"]
    inv.refresh_from_db()
    assert (inv.number, inv.amount, inv.status) == snap


# ---- settings UI: permission, validation, activity log, isolation --------

def test_owner_saves_template_and_it_is_logged(owner_client, org_a):
    r = owner_client.post(reverse(URL), {"action": "save", "key": "receipt", "language": "en",
                                         "subject": "Hi {{ brand_name }}", "body": "Total {{ amount }}"})
    assert r.status_code == 200 and "Template saved" in r.content.decode()
    assert EmailTemplate.objects.get(organization=org_a).subject == "Hi {{ brand_name }}"
    entry = _logs(org_a).get()
    assert entry.user == org_a.owner_user and entry.metadata["template"] == "receipt"
    owner_client.post(reverse(URL), {"action": "reset", "key": "receipt", "language": "en"})
    assert not EmailTemplate.objects.filter(organization=org_a).exists() and _logs(org_a).count() == 2


def test_save_rejects_bad_placeholder(owner_client, org_a):
    r = owner_client.post(reverse(URL), {"action": "save", "key": "receipt", "language": "en",
                                         "subject": "x", "body": "{{ request.user.password }}"})
    assert r.status_code == 200 and "placeholder" in r.content.decode()
    assert not EmailTemplate.objects.exists() and not _logs(org_a).exists()


def test_preview_escapes_and_test_send(owner_client, org_a):
    r = owner_client.post(reverse(URL), {"action": "preview", "key": "receipt", "language": "ar",
                                         "subject": "s", "body": "<img src=x onerror=1> {{ customer_name }}"})
    html = r.content.decode()
    assert "<img src=x" not in html and "&lt;img" in html and 'dir="rtl"' in html
    assert not EmailTemplate.objects.exists()
    owner_client.post(reverse(URL), {"action": "test", "key": "receipt", "language": "en",
                                     "subject": "s {{ invoice_number }}", "body": "b"})
    assert mail.outbox[-1].to == [org_a.owner_user.email] and mail.outbox[-1].subject.startswith("[Test]")


def test_branding_saved_logged_and_validated(owner_client, org_a):
    owner_client.post(reverse(URL), {"action": "branding", "email_brand_name": " Acme  Co ",
                                     "email_reply_to": "bad"})
    org_a.refresh_from_db()
    assert org_a.email_brand_name == ""
    owner_client.post(reverse(URL), {"action": "branding", "email_brand_name": " Acme  Co ",
                                     "email_reply_to": "r@acme.test"})
    org_a.refresh_from_db()
    assert (org_a.email_brand_name, org_a.email_reply_to) == ("Acme Co", "r@acme.test")
    assert _logs(org_a).count() == 1


@pytest.mark.parametrize("slug", ["viewer", "manager", "accountant"])
def test_non_admin_forbidden(org_a, client, slug):
    client.force_login(make_member(org_a, slug, "u-" + slug))
    assert client.get(reverse(URL)).status_code == 403
    assert client.post(reverse(URL), {"action": "save", "key": "receipt", "language": "en",
                                      "subject": "s", "body": "b"}).status_code == 403
    assert not EmailTemplate.objects.exists()


def test_tenant_isolation(owner_client, org_a, org_b):
    _tpl(org_b, "receipt", "en", "B-SECRET", "b-body")
    r = owner_client.get(reverse(URL), {"key": "receipt", "language": "en"})
    assert "B-SECRET" not in r.content.decode()
    owner_client.post(reverse(URL), {"action": "save", "key": "receipt", "language": "en",
                                     "subject": "A", "body": "a"})
    assert EmailTemplate.objects.get(organization=org_b).subject == "B-SECRET"
    _customer(org_a)
    assert emailing.render_custom(org_a, "receipt", "en", {})[0] == "A"
    assert emailing.render_custom(org_b, "receipt", "en", {})[0] == "B-SECRET"
