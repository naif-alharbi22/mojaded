"""Activity-log helpers for invoices and credit notes."""
from activity.models import ActivityLog
from activity.services import ActivityLogService

A = ActivityLog.Action


def _customer(invoice):
    sub = getattr(invoice, "subscription", None)
    return sub.customer.name if sub else None


def snapshot(invoice):
    return {
        "status": invoice.status,
        "amount": str(invoice.amount),
        "subtotal": str(invoice.subtotal),
        "discount_amount": str(invoice.discount_amount),
        "usage_amount": str(invoice.usage_amount),
        "coupon_code": invoice.coupon_code,
        "tax_amount": str(invoice.tax_amount),
        "due_date": str(invoice.due_date),
        "amount_paid": str(invoice.amount_paid),
        "balance": str(invoice.balance),
    }


def log_invoice(invoice, action, user=None, *, before=None, after=None, **extra):
    """Record one invoice action: actor, organization, object, before/after, timestamp (auto)."""
    meta = {
        "invoice_number": invoice.display_number,
        "client_name": _customer(invoice),
        **extra,
    }
    if before is not None:
        meta["before"] = before
    if after is not None:
        meta["after"] = after
    return ActivityLogService.log(
        org_id=invoice.organization_id, action=action,
        entity_type=ActivityLog.EntityType.INVOICE, entity_id=invoice.pk,
        user=user, metadata=meta,
    )


def log_credit_note(note, user=None, **extra):
    return ActivityLogService.log(
        org_id=note.organization_id, action=A.CREDITED,
        entity_type=ActivityLog.EntityType.CREDIT_NOTE, entity_id=note.pk, user=user,
        metadata={
            "credit_note_number": note.display_number,
            "invoice_number": note.invoice.display_number,
            "invoice_id": note.invoice_id,
            "client_name": _customer(note.invoice),
            "amount": str(note.amount), "subtotal": str(note.subtotal),
            "tax_amount": str(note.tax_amount), "reason": note.reason, **extra,
        },
    )
