"""Gateway refunds linked to credit notes.

Rules: total refunded (pending + succeeded) per credit note <= the credit note amount, and per
payment <= what that payment received. The invoice, credit note and payment ledger are never
modified; the Refund row is the record. Failed refunds stay on the same row and can be retried.
"""
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils.translation import gettext_noop

from activity.models import ActivityLog
from billing.models import CreditNote, Payment, Refund
from billing.payments import PaymentsError, get_provider, to_minor
from billing.services import PaymentError, _clean_amount

A = ActivityLog.Action
LIVE = ("pending", "succeeded")


def refundable_payments(credit_note):
    """Card payments of the credited invoice that came through the gateway."""
    return Payment.objects.filter(
        organization_id=credit_note.organization_id, invoice_id=credit_note.invoice_id,
        method="card", amount__gt=0, reversal__isnull=True,
    ).exclude(reference="").order_by("id")


def note_refunded(credit_note):
    return Refund.objects.filter(credit_note=credit_note, status__in=LIVE).aggregate(
        t=Sum("amount"))["t"] or Decimal("0.00")


def payment_refunded(payment):
    return Refund.objects.filter(payment=payment, status__in=LIVE).aggregate(
        t=Sum("amount"))["t"] or Decimal("0.00")


def max_refundable(credit_note, payment):
    return max(min(credit_note.amount - note_refunded(credit_note),
                   payment.amount - payment_refunded(payment)), Decimal("0.00"))


def _log(refund, action, user, **extra):
    from activity.services import ActivityLogService
    note = refund.credit_note
    return ActivityLogService.log(
        org_id=refund.organization_id, action=action,
        entity_type=ActivityLog.EntityType.CREDIT_NOTE, entity_id=note.pk, user=user,
        metadata={"credit_note_number": note.display_number, "invoice_number": note.invoice.display_number,
                  "invoice_id": note.invoice_id, "refund_id": refund.pk, "payment_id": refund.payment_id,
                  "amount": str(refund.amount), "currency": refund.currency, "provider": refund.provider,
                  "after": {"status": refund.status, "attempts": refund.attempts, "error": refund.error},
                  **extra},
    )


def request_refund(credit_note, payment, amount, *, idempotency_key, user=None, provider=None):
    """Create (or return the existing) refund for this key and submit it to the gateway."""
    if not idempotency_key:
        raise PaymentError(gettext_noop("Missing idempotency key"))
    with transaction.atomic():
        note = CreditNote.objects.select_for_update().get(pk=credit_note.pk)
        existing = Refund.objects.filter(organization_id=note.organization_id,
                                         idempotency_key=idempotency_key).first()
        if existing is not None:
            if existing.credit_note_id != note.pk:
                raise PaymentError(gettext_noop("Idempotency key already used"))
            return existing
        payment = Payment.objects.select_for_update(of=("self",)).filter(
            pk=payment.pk, organization_id=note.organization_id, invoice_id=note.invoice_id,
            method="card", amount__gt=0, reversal__isnull=True).exclude(reference="").first()
        if payment is None:
            raise PaymentError(gettext_noop("This payment cannot be refunded online"))
        amount = _clean_amount(amount if amount not in (None, "") else max_refundable(note, payment))
        if amount <= 0:
            raise PaymentError(gettext_noop("Refund amount must be positive"))
        if amount > max_refundable(note, payment):
            raise PaymentError(gettext_noop("Refund exceeds the credited or paid amount"))
        refund = Refund.objects.create(
            organization_id=note.organization_id, credit_note=note, payment=payment,
            provider=settings.PAYMENTS_PROVIDER, amount=amount, currency=settings.PAYMENTS_CURRENCY,
            idempotency_key=idempotency_key, created_by=user,
        )
        _log(refund, A.REFUND_REQUESTED, user)
    return submit_refund(refund, user=user, provider=provider)


def retry_refund(refund, *, user=None, provider=None):
    """Retry a failed refund in place (same row, so it can never exceed the caps twice)."""
    with transaction.atomic():
        refund = Refund.objects.select_for_update(of=("self",)).select_related("credit_note__invoice").get(pk=refund.pk)
        if refund.status != "failed":
            raise PaymentError(gettext_noop("Only failed refunds can be retried"))
        refund.status, refund.error = "pending", ""
        refund.save(update_fields=["status", "error", "updated_at"])
    return submit_refund(refund, user=user, provider=provider)


def submit_refund(refund, *, user=None, provider=None):
    with transaction.atomic():
        refund = Refund.objects.select_for_update(of=("self",)).select_related(
            "credit_note__invoice__subscription__customer", "payment").get(pk=refund.pk)
        if refund.status != "pending":
            return refund
        refund.attempts += 1
        refund.save(update_fields=["attempts", "updated_at"])
        done = Refund.objects.filter(payment=refund.payment, status="succeeded").aggregate(
            t=Sum("amount"))["t"] or Decimal("0.00")
        expected = to_minor(done + refund.amount)
    try:
        provider = provider or get_provider()
        ref = provider.refund(refund.payment.reference, refund.amount, expected_total_minor=expected)
    except PaymentsError as exc:
        refund.status, refund.error = "failed", str(exc)[:255]
        refund.save(update_fields=["status", "error", "updated_at"])
        _log(refund, A.REFUND_FAILED, user)
        return refund
    refund.status, refund.provider_ref, refund.error = "succeeded", ref[:100], ""
    refund.save(update_fields=["status", "provider_ref", "error", "updated_at"])
    _log(refund, A.REFUND_SUCCEEDED, user)
    return refund
