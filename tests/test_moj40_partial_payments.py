from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from activity.models import ActivityLog
from billing.models import ImmutableRecordError, Invoice, Payment
from billing.services import (
    PaymentError, apply_vat, create_credit_note, mark_invoice_paid, record_payment, reverse_payment,
)
from dashboard.metrics import compute_overdue_ar
from tests.conftest import make_member

D = Decimal
pytestmark = pytest.mark.django_db


def make_inv(org, subtotal="100.00", due=None, rate=None):
    inv = Invoice(organization=org, due_date=due or date(2030, 1, 1))
    apply_vat(inv, D(subtotal))
    inv.save()
    return inv


def logs(org, action):
    return ActivityLog.objects.filter(org_id=org.id, action=action)


def test_partial_then_exact_status_flow(org_a):
    inv = make_inv(org_a)  # no VAT configured -> total 100.00 (or with VAT)
    total = inv.amount
    p1 = record_payment(inv, D("40.00"), user=org_a.owner_user, reference="TX1")
    inv.refresh_from_db()
    assert inv.status == "partially_paid" and inv.amount_paid == D("40.00")
    assert inv.balance == total - D("40.00") and inv.paid_at is None
    assert p1.created_by == org_a.owner_user and p1.organization == org_a
    record_payment(inv, total - D("40.00"))
    inv.refresh_from_db()
    assert inv.status == "paid" and inv.balance == 0 and inv.paid_at is not None


def test_overpayment_rejected_and_logged(org_a):
    inv = make_inv(org_a)
    with pytest.raises(PaymentError):
        record_payment(inv, inv.amount + D("0.01"), user=org_a.owner_user)
    inv.refresh_from_db()
    assert inv.status == "pending" and not inv.payments.exists()
    f = logs(org_a, "failed").get()
    assert f.user == org_a.owner_user and f.entity_id.int == inv.pk
    assert f.metadata["attempted"] == "payment" and "exceeds" in f.metadata["error"]


def test_cumulative_never_exceeds_total(org_a):
    inv = make_inv(org_a)
    record_payment(inv, inv.amount - D("1.00"))
    with pytest.raises(PaymentError):
        record_payment(inv, D("1.01"))
    record_payment(inv, D("1.00"))
    assert inv.amount_paid == inv.amount
    with pytest.raises(PaymentError):
        record_payment(inv, D("0.01"))  # already paid


@pytest.mark.parametrize("bad", ["0", "-5", "abc", "NaN", "Infinity"])
def test_invalid_amounts(org_a, bad):
    inv = make_inv(org_a)
    with pytest.raises(PaymentError):
        record_payment(inv, bad)
    assert logs(org_a, "failed").count() == 1


def test_rounding_half_up(org_a):
    inv = make_inv(org_a, "10.00")
    p = record_payment(inv, "3.335")
    assert p.amount == D("3.34")
    inv.refresh_from_db()
    assert inv.amount_paid == D("3.34")
    # three thirds of an odd total settle exactly
    inv2 = make_inv(org_a, "10.00")
    for amt in ("3.33", "3.33", None):
        record_payment(inv2, amt if amt else inv2.balance)
    inv2.refresh_from_db()
    assert inv2.status == "paid" and inv2.balance == 0


def test_activity_log_before_after(org_a):
    inv = make_inv(org_a)
    record_payment(inv, D("25.00"), user=org_a.owner_user, method="cash")
    e = logs(org_a, "payment_recorded").get()
    assert e.user == org_a.owner_user and e.org_id.int == org_a.id and e.created_at
    assert e.metadata["before"]["status"] == "pending"
    assert e.metadata["after"]["status"] == "partially_paid"
    assert e.metadata["before"]["amount_paid"] == "0.00"
    assert e.metadata["after"]["amount_paid"] == "25.00"
    assert e.metadata["payment_amount"] == "25.00" and e.metadata["method"] == "cash"
    assert not logs(org_a, "paid").exists()
    record_payment(inv, inv.balance)
    assert logs(org_a, "paid").count() == 1 and logs(org_a, "payment_recorded").count() == 2


def test_reversal_corrects_and_ledger_immutable(org_a):
    inv = make_inv(org_a)
    p = record_payment(inv, inv.amount)
    inv.refresh_from_db()
    assert inv.status == "paid"
    rev = reverse_payment(p, user=org_a.owner_user, reason="wrong account")
    inv.refresh_from_db()
    assert rev.amount == -p.amount and rev.reverses == p
    assert inv.status == "pending" and inv.paid_at is None and inv.amount_paid == 0
    assert logs(org_a, "payment_reversed").get().metadata["before"]["status"] == "paid"
    with pytest.raises(PaymentError):
        reverse_payment(p, reason="again")
    with pytest.raises(PaymentError):
        reverse_payment(rev, reason="x")
    with pytest.raises(PaymentError):
        reverse_payment(record_payment(inv, D("1.00")), reason="")
    # partial reversal -> partially_paid; ledger rows cannot be changed or deleted
    p2 = record_payment(inv, D("10.00"))
    p2.amount = D("1.00")
    with pytest.raises(ImmutableRecordError):
        p2.save()
    with pytest.raises(ImmutableRecordError):
        p2.delete()
    with pytest.raises(ImmutableRecordError):
        Payment.objects.all().delete()
    with pytest.raises(ImmutableRecordError):
        Payment.objects.all().update(amount=1)


def test_reversal_of_partial_returns_overdue_when_past_due(org_a):
    inv = make_inv(org_a, due=date(2020, 1, 1))
    p = record_payment(inv, D("5.00"))
    reverse_payment(p, reason="oops")
    inv.refresh_from_db()
    assert inv.status == "overdue"


def test_cancelled_invoice_rejects_payment(org_a):
    inv = make_inv(org_a)
    create_credit_note(inv, reason="void")
    with pytest.raises(PaymentError):
        record_payment(inv, D("1.00"))


def test_credit_note_interplay(org_a):
    inv = make_inv(org_a, "100.00")
    total = inv.amount
    record_payment(inv, D("30.00"))
    create_credit_note(inv, reason="discount", amount=total - D("30.00"))
    inv.refresh_from_db()
    assert inv.status == "paid" and inv.balance == 0
    inv2 = make_inv(org_a)
    record_payment(inv2, D("10.00"))
    create_credit_note(inv2, reason="all")
    inv2.refresh_from_db()
    assert inv2.status == "credited"


def test_mark_paid_settles_balance(org_a):
    inv = make_inv(org_a)
    record_payment(inv, D("10.00"))
    mark_invoice_paid(inv, user=org_a.owner_user)
    inv.refresh_from_db()
    assert inv.status == "paid" and inv.amount_paid == inv.amount
    with pytest.raises(PaymentError):
        mark_invoice_paid(inv)


def test_dashboard_ar_uses_balance(org_a):
    today = date(2026, 6, 1)
    inv = make_inv(org_a, "100.00", due=today - timedelta(days=3))
    total = inv.amount
    assert compute_overdue_ar(org_a, today) == total
    record_payment(inv, D("40.00"))
    assert compute_overdue_ar(org_a, today) == total - D("40.00")
    record_payment(inv, inv.balance)
    assert compute_overdue_ar(org_a, today) == 0


# ── views / tenancy ───────────────────────────────────────────────────────
def test_payment_view_flow(owner_client, org_a):
    inv = make_inv(org_a)
    url = reverse("billing:payments", args=[inv.id])
    assert owner_client.get(url).status_code == 200
    r = owner_client.post(url, {"amount": "20.00", "method": "cash", "reference": "R1",
                                "paid_at": "2026-05-01"})
    assert r.status_code == 200
    p = Payment.objects.get()
    assert p.amount == D("20.00") and abs(p.paid_at.date() - date(2026, 5, 1)) <= timedelta(days=1)
    owner_client.post(url, {"amount": "99999", "method": "cash"})
    assert Payment.objects.count() == 1
    owner_client.post(url, {"amount": "0", "method": "cash"})
    assert Payment.objects.count() == 1 and logs(org_a, "failed").count() == 2
    r = owner_client.post(reverse("billing:reverse_payment", args=[p.id]), HTTP_HX_PROMPT="typo")
    assert Payment.objects.count() == 2
    inv.refresh_from_db()
    assert inv.status == "pending"


def test_cross_tenant_404(owner_client, org_a, org_b):
    inv = make_inv(org_b)
    p = record_payment(inv, D("5.00"))
    assert owner_client.get(reverse("billing:payments", args=[inv.id])).status_code == 404
    assert owner_client.post(reverse("billing:payments", args=[inv.id]),
                             {"amount": "5", "method": "cash"}).status_code == 404
    assert owner_client.post(reverse("billing:reverse_payment", args=[p.id])).status_code == 404
    assert Payment.objects.count() == 1


def test_payment_requires_permission(client, org_a):
    inv = make_inv(org_a)
    client.force_login(make_member(org_a, "viewer", "vw"))
    client.post(reverse("billing:payments", args=[inv.id]), {"amount": "5", "method": "cash"})
    assert not Payment.objects.exists()


@pytest.mark.parametrize("lang,needle", [("en", "Partially paid"), ("ar", "مدفوعة جزئيًا")])
def test_list_shows_paid_and_balance(owner_client, org_a, lang, needle):
    inv = make_inv(org_a)
    record_payment(inv, D("10.00"))
    r = owner_client.get("/billing/", HTTP_ACCEPT_LANGUAGE=lang)
    html = r.content.decode()
    assert needle in html
    assert lang == "ar" or str(inv.balance) in html
    r = owner_client.get(reverse("billing:payments", args=[inv.id]), HTTP_ACCEPT_LANGUAGE=lang)
    assert ("Record payment" if lang == "en" else "تسجيل دفعة") in r.content.decode()
