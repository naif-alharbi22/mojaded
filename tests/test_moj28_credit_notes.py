from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse

from activity.models import ActivityLog
from billing.models import CreditNote, ImmutableRecordError, Invoice
from billing.renewals import run_renewals
from billing.services import (
    CreditNoteError, PaymentError, apply_vat, cancel_invoice, create_credit_note, create_invoice,
    mark_invoice_paid, record_invoice_sent,
)
from common.testing import active_status, make_subscription
from tests.conftest import make_member, make_org

D = Decimal


def vat_invoice(org, subtotal="100.00", **kw):
    inv = Invoice(organization=org, due_date=date(2026, 3, 1), **kw)
    apply_vat(inv, D(subtotal))
    inv.save()
    return inv


def logs(org, action=None, entity=None):
    qs = ActivityLog.objects.filter(org_id=org.id)
    if action:
        qs = qs.filter(action=action)
    if entity:
        qs = qs.filter(entity_type=entity)
    return qs


pytestmark = pytest.mark.django_db


# ── no deletion ───────────────────────────────────────────────────────────
def test_invoice_delete_blocked(org_a):
    inv = vat_invoice(org_a)
    with pytest.raises(ImmutableRecordError):
        inv.delete()
    with pytest.raises(ImmutableRecordError):
        Invoice.objects.all().delete()
    with pytest.raises(ImmutableRecordError):
        Invoice.objects.filter(pk=inv.pk).update(status="paid")
    assert Invoice.objects.filter(pk=inv.pk).exists()


def test_credit_note_delete_blocked(org_a):
    note = create_credit_note(vat_invoice(org_a), reason="r")
    with pytest.raises(ImmutableRecordError):
        note.delete()
    with pytest.raises(ImmutableRecordError):
        CreditNote.objects.all().delete()
    note.reason = "changed"
    with pytest.raises(ImmutableRecordError):
        note.save()


def test_organization_with_invoices_cannot_be_deleted(org_a):
    from django.db.models import ProtectedError
    vat_invoice(org_a)
    with pytest.raises(ProtectedError):
        org_a.delete()


def test_no_delete_route_and_old_url_gone(owner_client, data_a):
    inv = data_a[3]
    with pytest.raises(Exception):
        reverse("billing:delete_invoice", args=[inv.id])
    assert owner_client.delete(f"/billing/delete/{inv.id}/").status_code in (404, 405)
    assert Invoice.objects.filter(pk=inv.pk).exists()


# ── credit notes ──────────────────────────────────────────────────────────
def test_full_credit_cancels_unpaid_and_vat_reconciles(org_a, org_b):
    inv = vat_invoice(org_a, "100.00")  # 115.00
    note = create_credit_note(inv, reason="mistake")
    inv.refresh_from_db()
    assert inv.status == "cancelled"
    assert (note.subtotal, note.tax_amount, note.amount) == (D("100.00"), D("15.00"), D("115.00"))
    assert note.display_number == "CN-000001"
    with pytest.raises(CreditNoteError):
        create_credit_note(inv, reason="again")


def test_partial_credits_cap_and_exact_totals(org_a):
    inv = vat_invoice(org_a, "33.33")  # tax 5.00 (4.9995 -> 5.00) total 38.33
    n1 = create_credit_note(inv, reason="p1", amount=D("10.00"))
    n2 = create_credit_note(inv, reason="p2", amount=D("10.01"))
    inv.refresh_from_db()
    assert inv.status == "pending"
    with pytest.raises(CreditNoteError):
        create_credit_note(inv, reason="too much", amount=inv.remaining_amount + D("0.01"))
    n3 = create_credit_note(inv, reason="rest")
    inv.refresh_from_db()
    assert inv.status == "cancelled"
    assert sum(n.amount for n in (n1, n2, n3)) == inv.amount
    assert sum(n.tax_amount for n in (n1, n2, n3)) == inv.tax_amount
    assert sum(n.subtotal for n in (n1, n2, n3)) == inv.subtotal
    assert [n.number for n in (n1, n2, n3)] == [1, 2, 3]


def test_paid_invoice_full_credit_is_credited_and_not_payable(org_a):
    inv = vat_invoice(org_a)
    mark_invoice_paid(inv)
    create_credit_note(inv, reason="refund")
    inv.refresh_from_db()
    assert inv.status == "credited"
    with pytest.raises(PaymentError):
        mark_invoice_paid(inv)


def test_cancelled_invoice_cannot_be_paid(org_a):
    inv = vat_invoice(org_a)
    cancel_invoice(inv, reason="x")
    with pytest.raises(PaymentError):
        mark_invoice_paid(inv)
    assert Invoice.objects.get(pk=inv.pk).status == "cancelled"


def test_cancel_paid_rejected(org_a):
    inv = vat_invoice(org_a)
    mark_invoice_paid(inv)
    with pytest.raises(CreditNoteError):
        cancel_invoice(inv, reason="x")


@pytest.mark.parametrize("amount,reason", [(D("0"), "r"), (D("-1"), "r"), (D("5"), "  ")])
def test_invalid_credit_rejected(org_a, amount, reason):
    inv = vat_invoice(org_a)
    with pytest.raises(CreditNoteError):
        create_credit_note(inv, reason=reason, amount=amount)
    assert not CreditNote.objects.exists()


def test_numbering_per_org_independent(org_a, org_b):
    create_credit_note(vat_invoice(org_a), reason="a")
    assert create_credit_note(vat_invoice(org_b), reason="b").number == 1


# ── views: permission & tenant isolation ──────────────────────────────────
def test_credit_view_flow(owner_client, org_a):
    inv = vat_invoice(org_a)
    url = reverse("billing:credit_note", args=[inv.id])
    assert owner_client.get(url).status_code == 200
    r = owner_client.post(url, {"reason": "oops", "amount": "50.00"})
    assert r.status_code == 200
    note = CreditNote.objects.get()
    assert note.amount == D("50.00") and note.created_by == org_a.owner_user
    # over the cap: form error, no new note
    owner_client.post(url, {"reason": "oops", "amount": "999"})
    assert CreditNote.objects.count() == 1


def test_credit_view_cross_tenant(owner_client, org_b):
    inv = vat_invoice(org_b)
    owner_client.post(reverse("billing:credit_note", args=[inv.id]), {"reason": "x"})
    assert not CreditNote.objects.exists()
    assert Invoice.objects.get(pk=inv.pk).status == "pending"


def test_credit_view_requires_permission(client, org_a):
    inv = vat_invoice(org_a)
    client.force_login(make_member(org_a, "manager", "mgr"))
    client.post(reverse("billing:credit_note", args=[inv.id]), {"reason": "x"})
    assert not CreditNote.objects.exists()


def test_credit_note_org_must_match_invoice(org_a, org_b):
    inv = vat_invoice(org_a)
    with pytest.raises(ValueError):
        CreditNote.objects.create(organization=org_b, invoice=inv, reason="x",
                                  subtotal=1, tax_amount=0, amount=1)


# ── activity logging per action ───────────────────────────────────────────
def test_log_create_and_issue_via_view(owner_client, org_a):
    sub = make_subscription(org_a)
    owner_client.post(reverse("billing:new_invoices"), {
        "subscription": sub.id, "invoice_type": "manual", "subtotal": "100.00",
        "issue_date": "2026-01-01", "due_date": "2026-01-10", "status": "paid",
    })
    inv = Invoice.objects.get()
    assert inv.status == "pending"  # status cannot be forced from the form
    created = logs(org_a, "created", "invoice").get()
    assert created.user == org_a.owner_user and created.org_id.int == org_a.id
    assert created.entity_id.int == inv.id and created.metadata["after"]["amount"] == "115.00"
    assert logs(org_a, "issued", "invoice").count() == 1


def test_log_renewal_issue_and_overdue_status_change(org_a):
    sub = make_subscription(org_a, status=active_status())
    run_renewals(sub.next_billing_date)
    assert logs(org_a, "issued", "invoice").count() == 1
    assert logs(org_a, "created", "invoice").get().user is None
    from datetime import timedelta
    run_renewals(sub.next_billing_date + timedelta(days=30))
    ch = logs(org_a, "status_changed", "invoice").get()
    assert ch.metadata["before"]["status"] == "pending" and ch.metadata["after"]["status"] == "overdue"


def test_log_payment_with_before_after(org_a):
    inv = vat_invoice(org_a)
    mark_invoice_paid(inv, user=org_a.owner_user)
    e = logs(org_a, "paid", "invoice").get()
    assert e.user == org_a.owner_user
    assert (e.metadata["before"]["status"], e.metadata["after"]["status"]) == ("pending", "paid")


def test_log_failed_payment_survives_rollback(org_a):
    inv = vat_invoice(org_a)
    mark_invoice_paid(inv)
    with pytest.raises(PaymentError):
        mark_invoice_paid(inv, user=org_a.owner_user)
    f = logs(org_a, "failed", "invoice").get()
    assert f.metadata["attempted"] == "mark_paid"


def test_log_credit_note_and_failed_attempt(org_a):
    inv = vat_invoice(org_a)
    note = create_credit_note(inv, reason="why", amount=D("20"), user=org_a.owner_user)
    cn = logs(org_a, "credited", "credit_note").get()
    assert cn.entity_id.int == note.id and cn.metadata["reason"] == "why"
    ci = logs(org_a, "credited", "invoice").get()
    assert ci.metadata["before"]["status"] == "pending" and ci.metadata["credit_amount"] == "20.00"
    with pytest.raises(CreditNoteError):
        create_credit_note(inv, reason="x", amount=D("9999"), user=org_a.owner_user)
    assert logs(org_a, "failed", "invoice").get().metadata["attempted"] == "credit_note"


def test_log_cancel_status_before_after(org_a):
    inv = vat_invoice(org_a)
    cancel_invoice(inv, reason="dup", user=org_a.owner_user)
    ci = logs(org_a, "credited", "invoice").get()
    assert ci.metadata["after"]["status"] == "cancelled"


def test_log_sent(org_a):
    inv = vat_invoice(org_a)
    record_invoice_sent(inv, user=org_a.owner_user, channel="email")
    assert logs(org_a, "sent", "invoice").get().metadata["channel"] == "email"


def test_log_proration_invoice_issue(org_a):
    from subscriptions.models import Plan
    from subscriptions.services import change_plan
    sub = make_subscription(org_a, status=active_status())
    sub.next_billing_date = date(2026, 2, 15)
    sub.save()
    big = Plan.objects.create(organization=org_a, name="big", amount=100, billing_cycle="monthly")
    inv, net = change_plan(sub, big, today=date(2026, 1, 20))
    assert inv is not None and logs(org_a, "issued", "invoice").count() == 1




def test_credited_renewal_period_is_not_rebilled(org_a):
    sub = make_subscription(org_a, status=active_status())
    due = sub.next_billing_date
    run_renewals(due)
    inv = Invoice.objects.get(subscription=sub)
    cancel_invoice(inv, reason="test", user=org_a.owner_user)
    assert Invoice.objects.get(pk=inv.pk).status == "cancelled"
    result = run_renewals(due)
    assert result["invoices_created"] == 0
    assert Invoice.objects.filter(subscription=sub).count() == 1
