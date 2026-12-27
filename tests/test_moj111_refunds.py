from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import translation

from activity.models import ActivityLog
from billing import payments, refunds
from billing.models import ImmutableRecordError, Invoice, Payment, Refund
from billing.services import PaymentError, create_credit_note, record_payment
from tests.conftest import make_data, make_member, make_org

D = Decimal
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def cfg(settings):
    settings.MOYASAR_SECRET_KEY = "sk_test_x"
    settings.PAYMENTS_CURRENCY = "SAR"
    settings.PAYMENTS_PROVIDER = "moyasar"


class FakeProvider:
    name = "moyasar"

    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    def refund(self, payment_id, amount, *, expected_total_minor):
        self.calls.append((payment_id, amount, expected_total_minor))
        if self.fail:
            raise payments.PaymentsError("gateway down")
        return payment_id


def setup_paid(org, credit="10.00"):
    *_, inv = make_data(org, "a")
    pay = record_payment(inv, D("10.00"), method="card", reference="pay_1")
    note = create_credit_note(Invoice.objects.get(pk=inv.pk), reason="r", amount=D(credit))
    return inv, pay, note


def test_full_refund_succeeds_and_links(org_a):
    inv, pay, note = setup_paid(org_a)
    before = Invoice.objects.values().get(pk=inv.pk)
    prov = FakeProvider()
    r = refunds.request_refund(note, pay, None, idempotency_key="k1", provider=prov)
    assert r.status == "succeeded" and r.amount == D("10.00")
    assert r.credit_note == note and r.payment == pay
    assert prov.calls == [("pay_1", D("10.00"), 1000)]
    assert Invoice.objects.values().get(pk=inv.pk) == before  # invoice untouched
    assert Payment.objects.filter(invoice=inv).count() == 1


def test_partial_then_cap_on_note(org_a):
    _, pay, note = setup_paid(org_a, credit="6.00")
    prov = FakeProvider()
    refunds.request_refund(note, pay, "4.00", idempotency_key="a", provider=prov)
    with pytest.raises(PaymentError):
        refunds.request_refund(note, pay, "2.01", idempotency_key="b", provider=prov)
    r = refunds.request_refund(note, pay, "2.00", idempotency_key="c", provider=prov)
    assert r.status == "succeeded"
    assert prov.calls[-1][2] == 600
    with pytest.raises(PaymentError):
        refunds.request_refund(note, pay, "0.01", idempotency_key="d", provider=prov)


def test_cap_on_amount_paid(org_a):
    *_, inv = make_data(org_a, "a")
    pay = record_payment(inv, D("3.00"), method="card", reference="pay_1")
    note = create_credit_note(Invoice.objects.get(pk=inv.pk), reason="r", amount=D("8.00"))
    with pytest.raises(PaymentError):
        refunds.request_refund(note, pay, "3.01", idempotency_key="a", provider=FakeProvider())
    assert refunds.request_refund(note, pay, "3.00", idempotency_key="b", provider=FakeProvider()).status == "succeeded"


def test_non_card_payment_rejected(org_a):
    *_, inv = make_data(org_a, "a")
    pay = record_payment(inv, D("10.00"), method="cash", reference="x")
    note = create_credit_note(Invoice.objects.get(pk=inv.pk), reason="r", amount=D("5.00"))
    with pytest.raises(PaymentError):
        refunds.request_refund(note, pay, "1.00", idempotency_key="a", provider=FakeProvider())


def test_idempotent(org_a):
    _, pay, note = setup_paid(org_a)
    prov = FakeProvider()
    r1 = refunds.request_refund(note, pay, "5.00", idempotency_key="same", provider=prov)
    r2 = refunds.request_refund(note, pay, "5.00", idempotency_key="same", provider=prov)
    assert r1.pk == r2.pk and len(prov.calls) == 1 and Refund.objects.count() == 1


def test_failed_recorded_and_retryable_without_exceeding_cap(org_a):
    _, pay, note = setup_paid(org_a, credit="5.00")
    r = refunds.request_refund(note, pay, "5.00", idempotency_key="k", provider=FakeProvider(fail=True))
    assert r.status == "failed" and r.error == "gateway down" and r.attempts == 1
    # a failed refund still reserves nothing: caps are not consumed
    assert refunds.note_refunded(note) == 0
    r = refunds.retry_refund(r, provider=FakeProvider())
    assert r.status == "succeeded" and r.attempts == 2 and Refund.objects.count() == 1
    with pytest.raises(PaymentError):
        refunds.retry_refund(r, provider=FakeProvider())


def test_activity_logged(org_a):
    _, pay, note = setup_paid(org_a)
    refunds.request_refund(note, pay, "4.00", idempotency_key="k", user=org_a.owner_user, provider=FakeProvider())
    logs = ActivityLog.objects.filter(org_id=org_a.id, entity_type="credit_note", entity_id=note.pk)
    assert {a.action for a in logs} >= {"refund_requested", "refund_succeeded"}
    log = logs.get(action="refund_succeeded")
    assert log.user == org_a.owner_user and log.metadata["amount"] == "4.00"
    assert log.metadata["after"]["status"] == "succeeded"


def test_refund_cannot_be_deleted(org_a):
    _, pay, note = setup_paid(org_a)
    r = refunds.request_refund(note, pay, None, idempotency_key="k", provider=FakeProvider())
    with pytest.raises(ImmutableRecordError):
        r.delete()


def test_moyasar_refund_parsing(monkeypatch, settings):
    prov = payments.MoyasarProvider()
    sent = []
    monkeypatch.setattr(payments.MoyasarProvider, "_post",
                        lambda self, path, payload: (sent.append((path, payload)),
                                                     {"id": "pay_1", "status": "refunded", "refunded": 500})[1])
    assert prov.refund("pay_1", D("5.00"), expected_total_minor=500) == "pay_1"
    assert sent == [("/payments/pay_1/refund", {"amount": 500})]
    monkeypatch.setattr(payments.MoyasarProvider, "_post", lambda *a: {"status": "paid", "refunded": 0})
    with pytest.raises(payments.PaymentsError):
        prov.refund("pay_1", D("5.00"), expected_total_minor=500)


# ── views / tenant isolation ──────────────────────────────────────────────
def login(client, user):
    client.force_login(user)


def test_view_flow_and_retry(client, org_a, monkeypatch):
    _, pay, note = setup_paid(org_a)
    monkeypatch.setattr(refunds, "get_provider", lambda: FakeProvider())
    login(client, org_a.owner_user)
    assert client.get(reverse("billing:refund", args=[note.pk])).status_code == 200
    r = client.post(reverse("billing:refund", args=[note.pk]),
                    {"payment": pay.pk, "amount": "3.00", "idempotency_key": "v1"})
    assert r.status_code == 200 and Refund.objects.get().status == "succeeded"
    monkeypatch.setattr(refunds, "get_provider", lambda: FakeProvider(fail=True))
    client.post(reverse("billing:refund", args=[note.pk]),
                {"payment": pay.pk, "amount": "2.00", "idempotency_key": "v2"})
    failed = Refund.objects.get(idempotency_key="v2")
    assert failed.status == "failed"
    monkeypatch.setattr(refunds, "get_provider", lambda: FakeProvider())
    client.post(reverse("billing:retry_refund", args=[failed.pk]))
    failed.refresh_from_db()
    assert failed.status == "succeeded"


def test_view_over_cap_shows_error(client, org_a, monkeypatch):
    _, pay, note = setup_paid(org_a, credit="2.00")
    monkeypatch.setattr(refunds, "get_provider", lambda: FakeProvider())
    login(client, org_a.owner_user)
    r = client.post(reverse("billing:refund", args=[note.pk]),
                    {"payment": pay.pk, "amount": "5.00", "idempotency_key": "x"})
    assert Refund.objects.count() == 0 and b"alert-error" in r.content


def test_tenant_isolation(client, org_a, org_b, monkeypatch):
    _, pay, note = setup_paid(org_a)
    monkeypatch.setattr(refunds, "get_provider", lambda: FakeProvider())
    refund = refunds.request_refund(note, pay, "1.00", idempotency_key="k", provider=FakeProvider(fail=True))
    login(client, org_b.owner_user)
    r = client.get(reverse("billing:refund", args=[note.pk]))
    assert "billing/refund_modal.html" not in [t.name for t in r.templates]
    client.post(reverse("billing:refund", args=[note.pk]), {"payment": pay.pk, "idempotency_key": "z"})
    assert client.post(reverse("billing:retry_refund", args=[refund.pk])).status_code == 404
    refund.refresh_from_db()
    assert refund.status == "failed" and Refund.objects.count() == 1


def test_service_rejects_other_orgs_payment(org_a, org_b):
    _, pay_a, note_a = setup_paid(org_a)
    *_, inv_b = make_data(org_b, "b")
    pay_b = record_payment(inv_b, D("10.00"), method="card", reference="pay_b")
    with pytest.raises(PaymentError):
        refunds.request_refund(note_a, pay_b, "1.00", idempotency_key="k", provider=FakeProvider())


def test_requires_credit_permission(client, org_a, monkeypatch):
    _, pay, note = setup_paid(org_a)
    viewer = make_member(org_a, "viewer", "vw")
    login(client, viewer)
    r = client.post(reverse("billing:refund", args=[note.pk]), {"payment": pay.pk, "idempotency_key": "k"})
    assert "access_denied.html" in [t.name for t in r.templates] and Refund.objects.count() == 0


def test_modal_arabic(client, org_a):
    _, pay, note = setup_paid(org_a)
    login(client, org_a.owner_user)
    with translation.override("ar"):
        r = client.get(reverse("billing:refund", args=[note.pk]), HTTP_ACCEPT_LANGUAGE="ar")
    assert r.status_code == 200
