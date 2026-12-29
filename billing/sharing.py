"""Emailing invoices / credit notes with a signed, expiring, read-only link.

Sending never mutates the document (both models are immutable); every attempt
is recorded in the activity log.
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.core import signing
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone, translation

from activity.models import ActivityLog
from activity.services import ActivityLogService
from billing import emailing
from billing.models import CreditNote, Invoice

logger = logging.getLogger(__name__)

SALT = "billing.share.v1"
KIND_INVOICE = "inv"
KIND_CREDIT_NOTE = "cn"
LANGUAGES = ("ar", "en")


class ShareError(Exception):
    """The document cannot be sent (no recipient, bad state)."""


def link_max_age_days():
    return int(getattr(settings, "INVOICE_LINK_MAX_AGE_DAYS", 30))


def make_token(kind, obj):
    return signing.dumps({"k": kind, "i": obj.pk, "o": obj.organization_id}, salt=SALT, compress=True)


def resolve_token(token):
    """Return ``(kind, document)`` for a valid token or ``None`` (tamper/expired/missing).

    The organization embedded in the signed payload must match the document's
    own organization, so a token only ever opens the one document it names.
    """
    try:
        data = signing.loads(token, salt=SALT, max_age=timedelta(days=link_max_age_days()).total_seconds())
        kind, pk, org_id = data["k"], int(data["i"]), int(data["o"])
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        return None
    if kind == KIND_INVOICE:
        model = Invoice
    elif kind == KIND_CREDIT_NOTE:
        model = CreditNote
    else:
        return None
    qs = model.objects.filter(pk=pk, organization_id=org_id)
    if kind == KIND_INVOICE:
        qs = qs.select_related("organization", "subscription__customer")
    else:
        qs = qs.select_related("organization", "invoice__subscription__customer")
    doc = qs.first()
    return (kind, doc) if doc else None


def _parts(document):
    if isinstance(document, CreditNote):
        invoice = document.invoice
        return KIND_CREDIT_NOTE, CreditNote, ActivityLog.EntityType.CREDIT_NOTE, invoice
    return KIND_INVOICE, Invoice, ActivityLog.EntityType.INVOICE, document


def send_document(document, user, base_url, language=None, ip=None):
    """Email ``document`` (Invoice or CreditNote) to the customer's billing email.

    Returns the recipient on success. Raises :class:`ShareError` when there is
    nothing to send to, and re-raises nothing for SMTP failures: those are
    logged (action ``failed``) and reported as ``ShareError`` too.
    """
    kind, _model, entity_type, invoice = _parts(document)
    language = language if language in LANGUAGES else "ar"
    customer = invoice.subscription.customer if invoice.subscription_id else None
    recipient = (getattr(customer, "email", "") or "").strip()
    number = document.display_number
    meta = {
        "document_number": number,
        "recipient": recipient,
        "language": language,
        "state_before": getattr(document, "status", None) or "issued",
        "at": timezone.now().isoformat(),
    }
    meta["state_after"] = meta["state_before"]  # sending never changes the document

    def log(action, **extra):
        ActivityLogService.log(
            org_id=document.organization_id, action=action, entity_type=entity_type,
            entity_id=document.pk, user=user, ip_address=ip, metadata={**meta, **extra},
        )

    if not recipient:
        log(ActivityLog.Action.FAILED, error="no billing email")
        raise ShareError("no billing email")

    path = reverse("billing:shared_document", args=[make_token(kind, document)])
    ctx = {
        "document": document, "invoice": invoice, "organization": document.organization,
        "customer": customer, "link": base_url.rstrip("/") + path,
        "is_credit_note": kind == KIND_CREDIT_NOTE, "days": link_max_age_days(),
    }
    try:
        custom = emailing.render_custom(document.organization, "credit_note_issued" if ctx["is_credit_note"] else "receipt", language, {
            "customer_name": customer.name, "invoice_number": invoice.display_number,
            "credit_note_number": number, "amount": document.amount, "link": ctx["link"],
            "link_days": ctx["days"]})
        if custom:
            subject, body, html_body = custom
        else:
            html_body = None
            with translation.override(language):
                subject = render_to_string("emails/shared_document_subject.txt", ctx).strip().replace("\n", " ")
                body = render_to_string("emails/shared_document.txt", ctx)
        emailing.deliver(document.organization, subject, body, [recipient], html_body)
    except Exception as exc:
        logger.exception("Sending %s failed", number)
        log(ActivityLog.Action.FAILED, error=str(exc)[:500])
        raise ShareError("send failed") from exc
    log(ActivityLog.Action.SENT)
    return recipient
