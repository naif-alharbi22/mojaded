from billing.audit import A, log_credit_note, log_invoice, snapshot
from billing.models import CreditNote, CreditNoteSequence, Invoice, InvoiceSequence, Payment
from django.utils import timezone
from dateutil.relativedelta import relativedelta
from datetime import timedelta
from django.db import transaction
import base64
from django.utils.translation import gettext_noop
from decimal import ROUND_HALF_UP, Decimal

import segno

from subscriptions.models import SubscriptionStatus

CENT = Decimal("0.01")


def compute_vat(subtotal, rate):
    """Return (tax, total), VAT rounded half-up to 2 places (ZATCA style)."""
    subtotal = Decimal(subtotal).quantize(CENT, rounding=ROUND_HALF_UP)
    tax = (subtotal * Decimal(rate) / Decimal(100)).quantize(CENT, rounding=ROUND_HALF_UP)
    return tax, subtotal + tax


def apply_vat(invoice, subtotal=None):
    """Set subtotal/vat_rate/tax_amount/amount (total) from the org VAT rate."""
    if subtotal is None:
        subtotal = invoice.subtotal
    treatment = getattr(invoice, "vat_treatment", "standard")
    rate = invoice.organization.vat_rate if treatment == "standard" else Decimal("0")
    tax, total = compute_vat(subtotal, rate)
    invoice.subtotal = Decimal(subtotal).quantize(CENT, rounding=ROUND_HALF_UP)
    invoice.vat_rate = rate
    invoice.tax_amount = tax
    invoice.amount = total
    return invoice


def _tlv(tag, value):
    data = value.encode("utf-8")
    if len(data) > 255:
        raise ValueError("TLV value too long")
    return bytes([tag, len(data)]) + data


ZATCA_INVOICE_TYPE_CODE = "388"
ZATCA_CREDIT_NOTE_TYPE_CODE = "381"


def zatca_qr_payload(invoice):
    """ZATCA Phase-1 TLV (seller, VAT no., timestamp, total, VAT), base64.

    Works for any document with ``organization``, ``created_at``, ``amount`` and
    ``tax_amount`` (invoices and credit notes alike).
    """
    org = invoice.organization
    ts = invoice.created_at or timezone.now()
    ts = timezone.localtime(ts) if timezone.is_aware(ts) else ts
    parts = [
        org.seller_name or org.name,
        org.vat_number,
        ts.strftime("%Y-%m-%dT%H:%M:%S"),
        f"{invoice.amount:.2f}",
        f"{invoice.tax_amount:.2f}",
    ]
    raw = b"".join(_tlv(i, v) for i, v in enumerate(parts, start=1))
    return base64.b64encode(raw).decode("ascii")


def decode_zatca_qr(payload):
    raw = base64.b64decode(payload)
    out, i = {}, 0
    while i < len(raw):
        out[raw[i]] = raw[i + 2:i + 2 + raw[i + 1]].decode("utf-8")
        i += 2 + raw[i + 1]
    return out


def zatca_qr_svg(invoice):
    return segno.make(zatca_qr_payload(invoice), error="m").svg_inline(scale=4, border=1)



class PaymentError(Exception):
    pass


class SellerDetailsError(PaymentError):
    """The organization lacks the legal name / VAT number needed to issue a tax invoice."""


def missing_seller_details(org):
    from common.validators import is_valid_saudi_vat
    missing = []
    if not (org.seller_name or "").strip():
        missing.append("seller_name")
    if not is_valid_saudi_vat(org.vat_number):
        missing.append("vat_number")
    return missing


def ensure_seller_ready(org):
    if missing_seller_details(org):
        raise SellerDetailsError(gettext_noop(
            "Add your company legal name and a valid VAT number in Settings before issuing invoices"))

def _service_period(subscription):
    """(start, end inclusive) of the billing period an invoice created now covers."""
    start = subscription.next_billing_date
    cycle = subscription.plan.billing_cycle
    if not start or cycle not in ("monthly", "yearly"):
        return None, None
    step = relativedelta(months=1) if cycle == "monthly" else relativedelta(years=1)
    return start, start + step - timedelta(days=1)


@transaction.atomic
def create_invoice(subscription, user=None):
    ensure_seller_ready(subscription.organization)
    customer = subscription.customer
    invoice = Invoice(
        organization=subscription.organization,
        subscription=subscription,
        vat_treatment=customer.vat_treatment,
        vat_exemption_reason=customer.vat_exemption_reason,
        issue_date=timezone.now().date(),
        due_date=subscription.next_billing_date,
    )
    subtotal = subscription.total_amount
    from subscriptions.services import redeem_coupon_discount
    discount, code = redeem_coupon_discount(subscription, subtotal, user=user)
    if discount > 0:
        subtotal -= discount
        invoice.discount_amount = discount
        invoice.coupon_code = code
    credit = min(subscription.credit_balance or Decimal("0"), subtotal)
    if credit > 0:
        subtotal -= credit
        subscription.credit_balance -= credit
        subscription.save(update_fields=["credit_balance", "updated_at"])
    # Metered usage is added after discount/credit (those apply to the fixed charges).
    from subscriptions.usage import attach_usage, collect_usage
    usage_lines, usage_ids, usage_total = collect_usage(subscription, subscription.next_billing_date)
    if usage_total > 0:
        subtotal += usage_total
        invoice.usage_amount = usage_total
    invoice.service_start, invoice.service_end = _service_period(subscription)
    apply_vat(invoice, subtotal)
    if invoice.amount == 0:  # fully discounted/credited: nothing to collect
        invoice.status, invoice.paid_at = "paid", timezone.now()
    invoice.save()
    attach_usage(invoice, usage_lines, usage_ids)
    record_issued(invoice, user)
    if invoice.status == "paid":
        log_invoice(invoice, A.PAID, user, reason="zero_total")
        _advance_subscription(invoice)
    return invoice


def record_issued(invoice, user=None):
    """Invoices are issued on creation: log both events."""
    log_invoice(invoice, A.CREATED, user, after=snapshot(invoice))
    log_invoice(invoice, A.ISSUED, user)
    from billing.zatca import generate_document
    generate_document(invoice, user)
    from api import webhooks
    webhooks.invoice_issued(invoice)


def record_invoice_sent(invoice, user=None, channel="email"):
    """Call when an invoice is delivered to the customer."""
    return log_invoice(invoice, A.SENT, user, channel=channel)


def mark_invoice_paid(invoice, user=None, *, method="other", reference=""):
    """Settle the whole outstanding balance in one payment (the legacy "mark paid")."""
    if invoice.status == "paid":
        err = PaymentError(gettext_noop("Invoice already paid"))
        log_invoice(invoice, A.FAILED, user, attempted="mark_paid", error=str(err))
        raise err
    fresh = Invoice.objects.get(pk=invoice.pk)
    payment = record_payment(
        fresh, fresh.balance if fresh.balance > 0 else Decimal("0"),
        user=user, method=method, reference=reference,
    )
    fresh = payment.invoice
    invoice.status, invoice.paid_at = fresh.status, fresh.paid_at
    return fresh


def _clean_amount(amount):
    try:
        value = Decimal(str(amount))
    except Exception:
        raise PaymentError(gettext_noop("Invalid amount"))
    if not value.is_finite():
        raise PaymentError(gettext_noop("Invalid amount"))
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def record_payment(invoice, amount, *, user=None, method="bank_transfer", reference="",
                   paid_at=None, note=""):
    """Record a (partial) payment. Over-payment is rejected. Every attempt is logged:
    success inside the transaction, failure outside it (so the log survives the rollback)."""
    try:
        return _record_payment(invoice, amount, user, method, reference, paid_at, note)
    except PaymentError as exc:
        log_invoice(invoice, A.FAILED, user, attempted="payment", error=str(exc),
                    requested_amount=str(amount))
        raise


def _derive_status(invoice, net_paid, today=None):
    """unpaid (pending/overdue) -> partially_paid -> paid, from the payment ledger."""
    due = invoice.remaining_amount
    if net_paid >= due and net_paid > 0:
        return "paid"
    if net_paid > 0:
        return "partially_paid"
    today = today or timezone.localdate()
    return "overdue" if invoice.due_date < today else "pending"


@transaction.atomic
def _record_payment(invoice, amount, user, method, reference, paid_at, note):
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.status in ("cancelled", "credited"):
        raise PaymentError(gettext_noop("Cancelled or credited invoices cannot be paid"))
    if invoice.status == "paid":
        raise PaymentError(gettext_noop("Invoice already paid"))
    amount = _clean_amount(amount)
    if amount <= 0:
        raise PaymentError(gettext_noop("Payment amount must be positive"))
    if method not in dict(Payment.METHOD_CHOICES):
        raise PaymentError(gettext_noop("Invalid payment method"))
    balance = invoice.balance
    if amount > balance:
        raise PaymentError(gettext_noop("Payment exceeds the outstanding balance"))

    before = snapshot(invoice)
    payment = Payment.objects.create(
        organization=invoice.organization, invoice=invoice, amount=amount, method=method,
        reference=(reference or "").strip()[:100], note=(note or "")[:255],
        paid_at=paid_at or timezone.now(), created_by=user,
    )
    was_paid = invoice.status == "paid"
    invoice.status = _derive_status(invoice, invoice.amount_paid)
    if invoice.status == "paid":
        invoice.paid_at = payment.paid_at
    invoice.save()
    log_invoice(invoice, A.PAYMENT_RECORDED, user, before=before, after=snapshot(invoice),
                payment_id=payment.pk, payment_amount=str(amount), method=method,
                reference=payment.reference)
    if invoice.status == "paid" and not was_paid:
        log_invoice(invoice, A.PAID, user, before=before, after=snapshot(invoice))
        _advance_subscription(invoice)
        from api import webhooks
        webhooks.invoice_paid(invoice)
    payment.invoice = invoice
    return payment


def reverse_payment(payment, *, user=None, reason=""):
    """Correct a wrong payment with a negative entry; the original is untouched."""
    try:
        return _reverse_payment(payment, user, reason)
    except PaymentError as exc:
        log_invoice(payment.invoice, A.FAILED, user, attempted="payment_reversal",
                    error=str(exc), payment_id=payment.pk)
        raise


@transaction.atomic
def _reverse_payment(payment, user, reason):
    invoice = Invoice.objects.select_for_update().get(pk=payment.invoice_id)
    original = Payment.objects.select_for_update().get(pk=payment.pk)
    if original.is_reversal:
        raise PaymentError(gettext_noop("A reversal cannot be reversed"))
    if Payment.objects.filter(reverses=original).exists():
        raise PaymentError(gettext_noop("Payment already reversed"))
    reason = (reason or "").strip()
    if not reason:
        raise PaymentError(gettext_noop("A reason is required"))

    before = snapshot(invoice)
    reversal = Payment.objects.create(
        organization=invoice.organization, invoice=invoice, amount=-original.amount,
        method=original.method, reference=original.reference, reverses=original,
        note=reason[:255], created_by=user,
    )
    if invoice.status not in ("cancelled", "credited"):
        invoice.status = _derive_status(invoice, invoice.amount_paid)
        if invoice.status != "paid":
            invoice.paid_at = None
        invoice.save()
    log_invoice(invoice, A.PAYMENT_REVERSED, user, before=before, after=snapshot(invoice),
                payment_id=original.pk, reversal_id=reversal.pk,
                payment_amount=str(-original.amount), reason=reason)
    return reversal


def _advance_subscription(invoice):
    subscription = invoice.subscription
    # Adjustment/manual invoices (e.g. proration) must not advance the cycle.
    if subscription is None or invoice.invoice_type != "subscription":
        return
    # Paying an old invoice must not reactivate or advance a paused subscription.
    if subscription.status_id and subscription.status.name.lower() == "paused":
        return

    statuses = SubscriptionStatus.objects.filter(name__iexact="active")
    active = (
        statuses.filter(organization_id=invoice.organization_id).first()
        or statuses.filter(organization__isnull=True).first()
    )
    if active is not None:
        subscription.status = active

    cycle = subscription.plan.billing_cycle
    base = subscription.next_billing_date or timezone.localdate()
    if cycle == "monthly":
        subscription.next_billing_date = base + relativedelta(months=1)
    elif cycle == "yearly":
        subscription.next_billing_date = base + relativedelta(years=1)

    subscription.save()
    from api import webhooks
    webhooks.subscription_renewed(subscription)


@transaction.atomic
def next_invoice_number(organization_id):
    """Allocate the next per-organization invoice number under a row lock."""
    InvoiceSequence.objects.get_or_create(organization_id=organization_id)
    seq = InvoiceSequence.objects.select_for_update().get(organization_id=organization_id)
    seq.last_number += 1
    seq.save(update_fields=["last_number"])
    return seq.last_number


@transaction.atomic
def next_credit_note_number(organization_id):
    CreditNoteSequence.objects.get_or_create(organization_id=organization_id)
    seq = CreditNoteSequence.objects.select_for_update().get(organization_id=organization_id)
    seq.last_number += 1
    seq.save(update_fields=["last_number"])
    return seq.last_number


@transaction.atomic
def change_invoice_status(invoice, new_status, user=None):
    """System status moves (e.g. pending -> overdue), logged with before/after."""
    before = snapshot(invoice)
    invoice.status = new_status
    invoice.save(update_fields=["status"])
    log_invoice(invoice, A.STATUS_CHANGED, user, before=before, after=snapshot(invoice))


class CreditNoteError(PaymentError):
    pass


def create_credit_note(invoice, *, reason, amount=None, user=None):
    """Credit `amount` (gross, VAT included) of an invoice; None = the full remainder.

    Total credited can never exceed the invoiced amount. A full credit marks an unpaid
    invoice ``cancelled`` and a paid one ``credited``. Failures are logged.
    """
    try:
        return _create_credit_note(invoice, reason=reason, amount=amount, user=user)
    except CreditNoteError as exc:
        log_invoice(invoice, A.FAILED, user, attempted="credit_note", error=str(exc),
                    requested_amount=None if amount is None else str(amount))
        raise


@transaction.atomic
def _create_credit_note(invoice, *, reason, amount, user):
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    reason = (reason or "").strip()
    if not reason:
        raise CreditNoteError("A reason is required")
    remaining = invoice.remaining_amount
    if remaining <= 0:
        raise CreditNoteError("Invoice is already fully credited")
    if amount is None:
        amount = remaining
    try:
        amount = Decimal(amount).quantize(CENT, rounding=ROUND_HALF_UP)
    except Exception:
        raise CreditNoteError("Invalid amount")
    if amount <= 0:
        raise CreditNoteError("Credit amount must be positive")
    if amount > remaining:
        raise CreditNoteError("Credit exceeds the remaining invoiced amount")

    credited_tax = sum((n.tax_amount for n in invoice.credit_notes.all()), Decimal("0"))
    remaining_tax = invoice.tax_amount - credited_tax
    if amount == remaining:
        tax = remaining_tax  # final credit absorbs rounding so totals reconcile exactly
    elif invoice.amount:
        tax = (amount * invoice.tax_amount / invoice.amount).quantize(CENT, rounding=ROUND_HALF_UP)
        tax = min(tax, remaining_tax)
    else:
        tax = Decimal("0.00")

    before = snapshot(invoice)
    note = CreditNote.objects.create(
        organization=invoice.organization, invoice=invoice, reason=reason,
        subtotal=amount - tax, vat_rate=invoice.vat_rate, tax_amount=tax, amount=amount,
        created_by=user,
    )
    if amount == remaining:
        invoice.status = (
            "credited" if invoice.status in ("paid", "partially_paid") or invoice.amount_paid > 0
            else "cancelled"
        )
        invoice.save(update_fields=["status"])
    elif invoice.status in ("partially_paid", "pending", "overdue") and invoice.amount_paid > 0:
        # A partial credit can bring the remaining total down to what was already paid.
        derived = _derive_status(invoice, invoice.amount_paid)
        if derived == "paid":
            invoice.status, invoice.paid_at = "paid", timezone.now()
            invoice.save(update_fields=["status", "paid_at"])
            _advance_subscription(invoice)
            from api import webhooks
            webhooks.invoice_paid(invoice)
    log_credit_note(note, user)
    from billing.zatca import generate_document
    generate_document(note, user)
    from api import webhooks
    webhooks.credit_note_issued(note)
    log_invoice(invoice, A.CREDITED, user, before=before, after=snapshot(invoice),
                credit_note=note.display_number, credit_amount=str(amount))
    return note


def cancel_invoice(invoice, *, reason, user=None):
    """Cancelling an unpaid invoice = credit note for the full remaining amount."""
    if invoice.status in ("paid", "partially_paid"):
        err = CreditNoteError("Paid invoices cannot be cancelled; issue a credit note")
        log_invoice(invoice, A.FAILED, user, attempted="cancel", error=str(err))
        raise err
    return create_credit_note(invoice, reason=reason, user=user)
