from datetime import date, timedelta

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from activity.models import ActivityLog
from billing import cards, payments, portal
from billing.models import DunningRetry, Payment, PaymentAttempt, PaymentMethod
from billing.retries import run_payment_retries
from billing.services import create_invoice
from common.testing import active_status, make_subscription

pytestmark = pytest.mark.django_db
TOKEN_INFO = {"brand": "visa", "last4": "1111", "exp_month": 12, "exp_year": timezone.localdate().year + 2}


class FakeProvider:
    name = "moyasar"

    def __init__(self, charge="paid", info=None):
        self.charge, self.info, self.charges, self.deleted = charge, info or dict(TOKEN_INFO), [], []

    def fetch_token(self, token):
        if token == "bad":
            raise payments.PaymentsError("nope")
        return dict(self.info)

    def delete_token(self, token):
        self.deleted.append(token)

    def charge_token(self, attempt, token, *, description, callback_url):
        self.charges.append((attempt.pk, token, attempt.amount))
        if self.charge == "error":
            raise payments.PaymentsError("provider request failed")
        return payments.ChargeResult(self.charge, "pay_1", "declined" if self.charge == "failed" else "")

    def create_checkout(self, attempt, **kw):
        return "chk_1", "https://pay.example/chk_1"


@pytest.fixture(autouse=True)
def cfg(settings):
    settings.PAYMENTS_CURRENCY = "SAR"
    settings.SITE_URL = "https://app.example"
    settings.MOYASAR_SECRET_KEY = "sk_test_x"


def _inv(org, email="c@example.com"):
    sub = make_subscription(org, status=active_status())
    sub.customer.email = email
    sub.customer.save()
    return create_invoice(sub)


def _cust(inv):
    return inv.subscription.customer


def test_add_method_stores_display_data_only(org_a):
    c = _cust(_inv(org_a))
    m = cards.add_method(c, "tok_1", provider=FakeProvider())
    assert (m.brand, m.last4, m.is_default) == ("visa", "1111", True)
    names = {f.name for f in PaymentMethod._meta.get_fields()}
    assert not names & {"number", "pan", "cvv", "cvc", "card_number"}
    log = ActivityLog.objects.get(action="method_added")
    assert log.org_id.int == org_a.pk and log.metadata["last4"] == "1111"
    assert "tok_1" not in str(log.metadata)


def test_replace_retires_old_and_single_default(org_a):
    c = _cust(_inv(org_a))
    prov = FakeProvider()
    a = cards.add_method(c, "tok_a", provider=prov)
    b = cards.add_method(c, "tok_b", provider=prov)
    a.refresh_from_db()
    assert a.removed_at and a.removed_reason == "replaced" and not a.is_default
    assert cards.default_method(c) == b and prov.deleted == ["tok_a"]
    assert ActivityLog.objects.filter(action="method_removed").count() == 1


def test_reject_invalid_expired_and_duplicate_token(org_a):
    c = _cust(_inv(org_a))
    with pytest.raises(cards.CardError):
        cards.add_method(c, "bad", provider=FakeProvider())
    with pytest.raises(cards.CardError):
        cards.add_method(c, "", provider=FakeProvider())
    with pytest.raises(cards.CardError):
        cards.add_method(c, "t", provider=FakeProvider(info={**TOKEN_INFO, "exp_year": 2020}))
    cards.add_method(c, "tok_1", provider=FakeProvider())
    with pytest.raises(cards.CardError):
        cards.add_method(c, "tok_1", provider=FakeProvider())


def test_remove_method_logged_and_soft(org_a):
    c = _cust(_inv(org_a))
    m = cards.add_method(c, "tok_1", provider=FakeProvider())
    cards.remove_method(c, m.pk, provider=FakeProvider())
    assert cards.default_method(c) is None
    assert PaymentMethod.objects.filter(pk=m.pk).exists()
    assert ActivityLog.objects.filter(action="method_removed", metadata__reason="removed").exists()
    with pytest.raises(cards.CardError):
        cards.remove_method(c, m.pk, provider=FakeProvider())


def test_auto_charge_success_records_payment_once(org_a):
    inv = _inv(org_a)
    cards.add_method(_cust(inv), "tok_1", provider=FakeProvider())
    prov = FakeProvider()
    today = inv.due_date
    assert cards.run_auto_charges(today, provider=prov)["charged"] == 1
    inv.refresh_from_db()
    assert inv.status == "paid" and Payment.objects.filter(invoice=inv).count() == 1
    assert Payment.objects.get(invoice=inv).method == "card"
    # re-run: no second charge
    assert cards.run_auto_charges(today, provider=prov)["charged"] == 0
    assert len(prov.charges) == 1 and PaymentAttempt.objects.filter(invoice=inv).count() == 1
    assert ActivityLog.objects.filter(action="payment_succeeded", metadata__auto=True).exists()
    # late webhook for the same payment cannot double-record
    assert DunningRetry.objects.filter(invoice=inv, kind="auto", outcome="paid").count() == 1


def test_auto_charge_failure_notifies_and_feeds_dunning(org_a):
    inv = _inv(org_a)
    cards.add_method(_cust(inv), "tok_1", provider=FakeProvider())
    prov = FakeProvider(charge="failed")
    cards.run_auto_charges(inv.due_date, provider=prov)
    inv.refresh_from_db()
    assert inv.status == "pending" and not Payment.objects.filter(invoice=inv).exists()
    assert PaymentAttempt.objects.get(invoice=inv).status == "failed"
    assert len(mail.outbox) == 1 and "c@example.com" in mail.outbox[0].to
    assert ActivityLog.objects.filter(action="payment_failed").exists()
    # dunning retry slot 1 (due+1): card is tried again, and on success no pay-link mail
    prov2 = FakeProvider(charge="paid")
    counts = run_payment_retries(inv.due_date + timedelta(days=1), provider=prov2)
    assert counts["retries"] == 1
    inv.refresh_from_db()
    assert inv.status == "paid" and len(prov2.charges) == 1
    assert len(mail.outbox) == 1


def test_dunning_falls_back_to_pay_link_when_card_fails(org_a):
    inv = _inv(org_a)
    cards.add_method(_cust(inv), "tok_1", provider=FakeProvider())
    prov = FakeProvider(charge="failed")
    run_payment_retries(inv.due_date + timedelta(days=1), provider=prov)
    r = DunningRetry.objects.get(invoice=inv, kind="scheduled")
    assert r.payment_attempt.checkout_url == "https://pay.example/chk_1"
    assert r.notified


def test_provider_error_marks_failed_without_payment(org_a):
    inv = _inv(org_a)
    cards.add_method(_cust(inv), "tok_1", provider=FakeProvider())
    cards.run_auto_charges(inv.due_date, provider=FakeProvider(charge="error"))
    assert PaymentAttempt.objects.get(invoice=inv).status == "failed"
    assert not Payment.objects.filter(invoice=inv).exists()


def test_pending_charge_waits_for_webhook(org_a):
    inv = _inv(org_a)
    cards.add_method(_cust(inv), "tok_1", provider=FakeProvider())
    assert cards.run_auto_charges(inv.due_date, provider=FakeProvider(charge="pending"))["pending"] == 1
    assert PaymentAttempt.objects.get(invoice=inv).status == "initiated"


def test_expired_method_retired_and_customer_notified(org_a):
    inv = _inv(org_a)
    m = cards.add_method(_cust(inv), "tok_1", provider=FakeProvider())
    PaymentMethod.objects.filter(pk=m.pk).update(exp_year=2020)
    prov = FakeProvider()
    cards.run_auto_charges(inv.due_date, provider=prov)
    m.refresh_from_db()
    assert m.removed_reason == "expired" and not prov.charges
    assert len(mail.outbox) == 1
    assert ActivityLog.objects.filter(action="method_expired").exists()
    inv.refresh_from_db()
    assert inv.status == "pending"


def test_removed_method_not_charged(org_a):
    inv = _inv(org_a)
    m = cards.add_method(_cust(inv), "tok_1", provider=FakeProvider())
    cards.remove_method(_cust(inv), m.pk, provider=FakeProvider())
    prov = FakeProvider()
    cards.run_auto_charges(inv.due_date, provider=prov)
    assert not prov.charges and not DunningRetry.objects.filter(kind="auto").exists()


def test_cross_tenant_isolation(org_a, org_b):
    inv_a, inv_b = _inv(org_a), _inv(org_b)
    cards.add_method(_cust(inv_a), "tok_a", provider=FakeProvider())
    ca, cb = _cust(inv_a), _cust(inv_b)
    assert cards.default_method(cb) is None
    ma = cards.default_method(ca)
    with pytest.raises(cards.CardError):
        cards.remove_method(cb, ma.pk, provider=FakeProvider())
    prov = FakeProvider()
    cards.run_auto_charges(inv_b.due_date, organization=org_b, provider=prov)
    assert not prov.charges
    assert PaymentMethod.objects.filter(organization=org_b).count() == 0


def test_portal_add_remove_and_isolation(client, org_a, org_b, monkeypatch):
    inv_a, inv_b = _inv(org_a), _inv(org_b)
    prov = FakeProvider()
    monkeypatch.setattr(payments, "get_provider", lambda: prov)
    ta = portal.issue_link(_cust(inv_a), None)
    tb = portal.issue_link(_cust(inv_b), None)
    r = client.post(reverse("billing:portal_method_add", args=[ta]), {"token": "tok_1"})
    assert r.status_code == 302 and r.url.endswith("?card=saved")
    page = client.get(reverse("billing:portal_home", args=[ta])).content.decode()
    assert "1111" in page
    mid = cards.default_method(_cust(inv_a)).pk
    # org B's portal link cannot remove org A's card
    client.post(reverse("billing:portal_method_remove", args=[tb, mid]))
    assert cards.default_method(_cust(inv_a)) is not None
    r = client.post(reverse("billing:portal_method_remove", args=[ta, mid]))
    assert r.url.endswith("?card=removed") and cards.default_method(_cust(inv_a)) is None
    r = client.post(reverse("billing:portal_method_add", args=[ta]), {"token": "bad"})
    assert r.url.endswith("?card=error")


@pytest.mark.parametrize("lang", ["ar", "en"])
def test_portal_bilingual(client, settings, org_a, lang, monkeypatch):
    settings.MOYASAR_PUBLISHABLE_KEY = "pk_test_x"
    inv = _inv(org_a)
    t = portal.issue_link(_cust(inv), None)
    html = client.get(reverse("billing:portal_home", args=[t]), HTTP_ACCEPT_LANGUAGE=lang).content.decode()
    assert 'id="card-form"' in html and 'name="number"' not in html and 'name="cvc"' not in html


def test_renewal_job_command_runs_auto_charges(monkeypatch):
    from django.core.management import call_command
    called = []
    monkeypatch.setattr("subscriptions.management.commands.renewal_job.run_renewals", lambda: {})
    monkeypatch.setattr("subscriptions.management.commands.renewal_job.run_auto_charges",
                        lambda: called.append(1) or {"charged": 0})
    call_command("renewal_job")
    assert called == [1]


def test_moyasar_charge_token_maps_response(org_a, monkeypatch):
    inv = _inv(org_a)
    att = PaymentAttempt.objects.create(organization=org_a, invoice=inv, provider="moyasar",
                                        amount=inv.balance, currency="SAR")
    seen = {}

    def post(self, path, payload):
        seen.update(payload)
        return {"id": "p1", "status": "paid", "amount": payments.to_minor(att.amount), "currency": "SAR"}
    monkeypatch.setattr(payments.MoyasarProvider, "_post", post)
    prov = payments.MoyasarProvider()
    r = prov.charge_token(att, "tok_1", description="x", callback_url="u")
    assert r.status == "paid" and seen["source"]["token"] == "tok_1" and seen["given_id"]
    assert prov.charge_token(att, "tok_1", description="x", callback_url="u").payment_id == "p1"
    monkeypatch.setattr(payments.MoyasarProvider, "_post",
                        lambda s, p, d: {"id": "p1", "status": "paid", "amount": 1, "currency": "SAR"})
    assert prov.charge_token(att, "tok_1", description="x", callback_url="u").status == "failed"
