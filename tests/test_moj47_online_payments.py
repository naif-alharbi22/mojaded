import json
from decimal import Decimal

import pytest
from django.urls import reverse

from activity.models import ActivityLog
from billing import payments
from billing.models import Invoice, Payment, PaymentAttempt, WebhookEvent
from billing.sharing import make_token, KIND_INVOICE
from tests.conftest import make_data

SECRET = "whsec-test"


@pytest.fixture(autouse=True)
def cfg(settings):
    settings.MOYASAR_SECRET_KEY = "sk_test_x"
    settings.MOYASAR_WEBHOOK_SECRET = SECRET
    settings.PAYMENTS_CURRENCY = "SAR"


@pytest.fixture
def fake_checkout(monkeypatch):
    calls = []

    def post(self, path, payload):
        calls.append(payload)
        return {"id": f"inv_{len(calls)}", "url": f"https://pay.example/inv_{len(calls)}"}
    monkeypatch.setattr(payments.MoyasarProvider, "_post", post)
    return calls


def attempt_for(invoice, amount=None):
    return PaymentAttempt.objects.create(
        organization=invoice.organization, invoice=invoice, provider="moyasar",
        provider_ref=f"inv_{invoice.pk}", amount=amount or invoice.balance, currency="SAR")


def hook(client, attempt, *, event_id="evt1", type_="payment_paid", amount=None, currency="SAR",
         secret=SECRET, org_id=None):
    body = {
        "id": event_id, "type": type_, "secret_token": secret,
        "data": {"id": "pay_1", "invoice_id": attempt.provider_ref, "status": "paid",
                 "amount": int((amount if amount is not None else attempt.amount) * 100),
                 "currency": currency,
                 "metadata": {"attempt_id": str(attempt.pk),
                              "org_id": str(org_id or attempt.organization_id)}},
    }
    return client.post(reverse("billing:payment_webhook", args=["moyasar"]),
                       data=json.dumps(body), content_type="application/json")


def logs(invoice, action):
    return ActivityLog.objects.filter(entity_id__isnull=False, action=action,
                                      org_id=invoice.organization.pk).count()


@pytest.mark.django_db
def test_success_records_payment_and_pays_invoice(client, org_a):
    *_, inv = make_data(org_a, "a")
    att = attempt_for(inv)
    r = hook(client, att)
    assert r.status_code == 200 and r.json()["outcome"] == "succeeded"
    inv.refresh_from_db()
    assert inv.status == "paid" and inv.balance == 0
    p = Payment.objects.get(invoice=inv)
    assert p.amount == Decimal("10.00") and p.method == "card"
    att.refresh_from_db()
    assert att.status == "succeeded" and att.payment == p
    assert logs(inv, "payment_succeeded") == 1


@pytest.mark.django_db
def test_partial_then_remaining(client, org_a):
    *_, inv = make_data(org_a, "a")
    att = attempt_for(inv, Decimal("4.00"))
    assert hook(client, att).json()["outcome"] == "succeeded"
    inv.refresh_from_db()
    assert inv.status == "partially_paid" and inv.balance == Decimal("6.00")
    att2 = attempt_for(inv)
    assert hook(client, att2, event_id="evt2").json()["outcome"] == "succeeded"
    inv.refresh_from_db()
    assert inv.status == "paid"


@pytest.mark.django_db
@pytest.mark.parametrize("secret", ["wrong", "", None])
def test_bad_signature_rejected_and_logged(client, org_a, secret, caplog):
    *_, inv = make_data(org_a, "a")
    att = attempt_for(inv)
    with caplog.at_level("WARNING"):
        r = hook(client, att, secret=secret)
    assert r.status_code == 400
    assert not Payment.objects.exists() and not WebhookEvent.objects.exists()
    assert "Invalid moyasar webhook rejected" in caplog.text


@pytest.mark.django_db
def test_unconfigured_secret_rejects_everything(client, org_a, settings):
    settings.MOYASAR_WEBHOOK_SECRET = ""
    *_, inv = make_data(org_a, "a")
    assert hook(client, attempt_for(inv), secret="").status_code == 400


@pytest.mark.django_db
def test_malformed_body_400(client):
    r = client.post(reverse("billing:payment_webhook", args=["moyasar"]),
                    data="not json", content_type="application/json")
    assert r.status_code == 400


@pytest.mark.django_db
def test_replay_does_not_duplicate(client, org_a):
    *_, inv = make_data(org_a, "a")
    att = attempt_for(inv, Decimal("4.00"))
    hook(client, att)
    r = hook(client, att)
    assert r.status_code == 200 and r.json()["outcome"] == "duplicate"
    assert Payment.objects.filter(invoice=inv).count() == 1
    assert WebhookEvent.objects.count() == 1


@pytest.mark.django_db
def test_second_event_for_same_attempt_does_not_double_pay(client, org_a):
    *_, inv = make_data(org_a, "a")
    att = attempt_for(inv, Decimal("4.00"))
    hook(client, att, event_id="e1")
    r = hook(client, att, event_id="e2")
    assert r.json()["outcome"] == "duplicate"
    assert Payment.objects.filter(invoice=inv).count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("kw", [{"amount": Decimal("9.99")}, {"currency": "USD"}])
def test_amount_or_currency_mismatch_rejected(client, org_a, kw):
    *_, inv = make_data(org_a, "a")
    att = attempt_for(inv)
    r = hook(client, att, **kw)
    assert r.status_code == 400 and r.json()["outcome"] == "rejected"
    assert not Payment.objects.exists()
    inv.refresh_from_db(); att.refresh_from_db()
    assert inv.status == "pending" and att.status == "failed"
    assert logs(inv, "payment_failed") == 1


@pytest.mark.django_db
def test_overpayment_impossible_when_balance_dropped(client, org_a):
    from billing.services import record_payment
    *_, inv = make_data(org_a, "a")
    att = attempt_for(inv)  # 10.00
    record_payment(inv, Decimal("6.00"))  # paid manually meanwhile
    r = hook(client, att)
    assert r.status_code == 400
    assert Payment.objects.filter(invoice=inv).count() == 1
    inv.refresh_from_db()
    assert inv.amount_paid == Decimal("6.00") and inv.balance == Decimal("4.00")
    assert logs(inv, "payment_failed") == 1


@pytest.mark.django_db
def test_failed_event_logged(client, org_a):
    *_, inv = make_data(org_a, "a")
    att = attempt_for(inv)
    r = hook(client, att, type_="payment_failed")
    assert r.json()["outcome"] == "failed"
    att.refresh_from_db()
    assert att.status == "failed" and not Payment.objects.exists()
    assert logs(inv, "payment_failed") == 1


@pytest.mark.django_db
def test_cross_tenant_event_cannot_touch_other_org(client, org_a, org_b):
    *_, inv_a = make_data(org_a, "a")
    att = attempt_for(inv_a)
    r = hook(client, att, org_id=org_b.pk)
    assert r.status_code == 400
    assert not Payment.objects.exists()
    inv_a.refresh_from_db()
    assert inv_a.status == "pending"


@pytest.mark.django_db
def test_unknown_attempt_rejected(client, org_a):
    *_, inv = make_data(org_a, "a")
    att = attempt_for(inv)
    att.pk = 99999
    assert hook(client, att).status_code == 400


@pytest.mark.django_db
def test_webhook_get_not_allowed(client):
    assert client.get(reverse("billing:payment_webhook", args=["moyasar"])).status_code == 405
    assert client.post(reverse("billing:payment_webhook", args=["nope"])).status_code == 404


@pytest.mark.django_db
def test_pay_now_creates_checkout_and_logs(client, org_a, fake_checkout):
    *_, inv = make_data(org_a, "a")
    r = client.post(reverse("billing:shared_pay", args=[make_token(KIND_INVOICE, inv)]))
    assert r.status_code == 302 and r["Location"] == "https://pay.example/inv_1"
    att = PaymentAttempt.objects.get()
    assert att.amount == Decimal("10.00") and att.organization == org_a
    assert fake_checkout[0]["amount"] == 1000 and fake_checkout[0]["currency"] == "SAR"
    assert fake_checkout[0]["metadata"]["attempt_id"] == str(att.pk)
    assert logs(inv, "payment_initiated") == 1


@pytest.mark.django_db
def test_pay_now_uses_remaining_balance(client, org_a, fake_checkout):
    from billing.services import record_payment
    *_, inv = make_data(org_a, "a")
    record_payment(inv, Decimal("3.00"))
    client.post(reverse("billing:shared_pay", args=[make_token(KIND_INVOICE, inv)]))
    assert PaymentAttempt.objects.get().amount == Decimal("7.00")


@pytest.mark.django_db
def test_paid_invoice_has_no_pay_button_and_cannot_start(client, org_a, fake_checkout):
    *_, inv = make_data(org_a, "a")
    token = make_token(KIND_INVOICE, inv)
    page = client.get(reverse("billing:shared_document", args=[token]))
    assert reverse("billing:shared_pay", args=[token]) in page.content.decode()
    inv.mark_as_paid()
    page = client.get(reverse("billing:shared_document", args=[token]))
    assert reverse("billing:shared_pay", args=[token]) not in page.content.decode()
    r = client.post(reverse("billing:shared_pay", args=[token]))
    assert r.status_code == 302 and "pay=error" in r["Location"]
    assert not PaymentAttempt.objects.exists() and not fake_checkout


@pytest.mark.django_db
def test_provider_failure_is_logged(client, org_a, monkeypatch):
    def boom(self, path, payload):
        raise payments.PaymentsError("provider request failed")
    monkeypatch.setattr(payments.MoyasarProvider, "_post", boom)
    *_, inv = make_data(org_a, "a")
    r = client.post(reverse("billing:shared_pay", args=[make_token(KIND_INVOICE, inv)]))
    assert "pay=error" in r["Location"]
    assert PaymentAttempt.objects.get().status == "failed"
    assert logs(inv, "payment_failed") == 1


@pytest.mark.django_db
def test_no_pay_button_without_provider_key(client, org_a, settings):
    settings.MOYASAR_SECRET_KEY = ""
    *_, inv = make_data(org_a, "a")
    token = make_token(KIND_INVOICE, inv)
    assert reverse("billing:shared_pay", args=[token]) not in client.get(
        reverse("billing:shared_document", args=[token])).content.decode()


@pytest.mark.django_db
def test_pay_with_bad_token_404(client):
    assert client.post(reverse("billing:shared_pay", args=["garbage"])).status_code == 404


@pytest.mark.django_db
def test_pay_button_shows_currency(client, org_a):
    *_, inv = make_data(org_a, "a")
    page = client.get(reverse("billing:shared_document", args=[make_token(KIND_INVOICE, inv)]))
    assert f"{inv.balance} SAR" in page.content.decode()


@pytest.mark.django_db
def test_confirming_note_only_when_returned_and_unpaid(client, org_a):
    *_, inv = make_data(org_a, "a")
    url = reverse("billing:shared_document", args=[make_token(KIND_INVOICE, inv)])
    assert "being confirmed" not in client.get(url).content.decode()
    assert "being confirmed" in client.get(url + "?pay=return").content.decode()
    inv.mark_as_paid()
    assert "being confirmed" not in client.get(url + "?pay=return").content.decode()


@pytest.mark.django_db
def test_return_url_marks_return_and_error_banner_styled(client, org_a, fake_checkout):
    *_, inv = make_data(org_a, "a")
    token = make_token(KIND_INVOICE, inv)
    client.post(reverse("billing:shared_pay", args=[token]))
    assert fake_checkout[0]["success_url"].endswith("?pay=return")
    html = client.get(reverse("billing:shared_document", args=[token]) + "?pay=error").content.decode()
    assert 'role="alert"' in html and "background:#fef2f2" in html and "border:1px solid #fecaca" in html
