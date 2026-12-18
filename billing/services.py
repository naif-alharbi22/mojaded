from billing.models import Invoice, InvoiceSequence
from django.utils import timezone
from dateutil.relativedelta import relativedelta
from django.db import transaction
import base64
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
    rate = invoice.organization.vat_rate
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


def zatca_qr_payload(invoice):
    """ZATCA Phase-1 TLV (seller, VAT no., timestamp, total, VAT), base64."""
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

@transaction.atomic
def create_invoice(subscription):
    invoice = Invoice(
        organization=subscription.organization,
        subscription=subscription,
        issue_date=timezone.now().date(),
        due_date=subscription.next_billing_date,
    )
    subtotal = subscription.total_amount
    coupon = subscription.coupon
    if coupon is not None:
        discount = coupon.discount_for(subtotal)
        if discount > 0:
            subtotal -= discount
            invoice.discount_amount = discount
            invoice.coupon_code = coupon.code
    credit = min(subscription.credit_balance or Decimal("0"), subtotal)
    if credit > 0:
        subtotal -= credit
        subscription.credit_balance -= credit
        subscription.save(update_fields=["credit_balance", "updated_at"])
    apply_vat(invoice, subtotal)
    invoice.save()
    return invoice


@transaction.atomic
def mark_invoice_paid(invoice):

    if invoice.status == "paid":
        raise PaymentError("Invoice already paid")
    
    invoice.status = "paid"
    invoice.paid_at = timezone.now()
    invoice.save()

    subscription = invoice.subscription
    # Adjustment/manual invoices (e.g. proration) must not advance the cycle.
    if subscription is None or invoice.invoice_type != "subscription":
        return invoice

    statuses = SubscriptionStatus.objects.filter(name__iexact="active")
    active = (
        statuses.filter(Organization_id=invoice.organization_id).first()
        or statuses.filter(Organization__isnull=True).first()
    )
    if active is not None:
        subscription.status = active

    cycle = subscription.plan.billing_cycle if subscription.plan else subscription.subscription_type
    base = subscription.next_billing_date or timezone.localdate()
    if cycle == "monthly":
        subscription.next_billing_date = base + relativedelta(months=1)
    elif cycle == "yearly":
        subscription.next_billing_date = base + relativedelta(years=1)

    subscription.save()

    return invoice


@transaction.atomic
def next_invoice_number(organization_id):
    """Allocate the next per-organization invoice number under a row lock."""
    InvoiceSequence.objects.get_or_create(organization_id=organization_id)
    seq = InvoiceSequence.objects.select_for_update().get(organization_id=organization_id)
    seq.last_number += 1
    seq.save(update_fields=["last_number"])
    return seq.last_number


@transaction.atomic
def delete_invoice(invoice):
    """Delete an invoice. Paid invoices are financial records and cannot be deleted."""
    if invoice.status == "paid":
        raise PaymentError("Paid invoices cannot be deleted")
    invoice.delete()
