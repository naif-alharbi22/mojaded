"""Failed-payment recovery (MOJ-96): scheduled retries, grace period, final action.

Payments are collected through hosted checkout, so a "retry" starts a fresh
``PaymentAttempt`` for the invoice's *outstanding balance* and emails the customer
the pay link. Money only lands via ``record_payment`` (webhook), which refuses
over-payment and restores ``active`` on full payment. Invoices are never edited
or deleted here; write-off is a credit note, done by a human.
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_noop

from activity.models import ActivityLog
from activity.services import ActivityLogService
from billing import cards, emailing, payments
from billing.audit import log_invoice
from billing.models import DunningRetry, DunningSettings, Invoice, PaymentAttempt
from subscriptions.models import SubscriptionStatus

logger = logging.getLogger(__name__)
A = ActivityLog.Action
OPEN = ["pending", "overdue", "partially_paid"]
RECOVERABLE = ("active", "past_due")
DEFAULT_RETRY = [1, 3, 5, 7]
MANUAL_REUSE_MINUTES = 10


class RetryError(Exception):
    pass


def retry_policy(organization):
    """(enabled, offsets, grace_days, final_action) — org row or defaults."""
    row = DunningSettings.objects.filter(organization=organization).first()
    if row is None:
        return True, list(DEFAULT_RETRY), 2, DunningSettings.FINAL_UNPAID
    try:
        offsets = row.retry_offsets()
    except ValueError:
        offsets = list(DEFAULT_RETRY)
    return row.retry_enabled, offsets, row.grace_days, row.final_action


def due_slot(invoice, today, offsets):
    """1-based number of the latest slot reached (no catch-up bursts); 0 if none."""
    return sum(1 for o in offsets if invoice.due_date + timedelta(days=o) <= today)


def _status(name, org):
    qs = SubscriptionStatus.objects.filter(name__iexact=name)
    return (qs.filter(organization_id=org.pk).first() or qs.filter(organization__isnull=True).first()
            or SubscriptionStatus.objects.get_or_create(name=name, organization=None)[0])


def _sub_log(sub, before, after, reason, invoice):
    ActivityLogService.log(
        org_id=sub.organization_id, action=A.STATUS_CHANGED,
        entity_type=ActivityLog.EntityType.SUBSCRIPTION, entity_id=sub.pk,
        metadata={"before": before, "after": after, "reason": reason,
                  "invoice_number": invoice.display_number, "at": timezone.now().isoformat()})


def _move_subscription(invoice, to_name, reason, only_from=RECOVERABLE):
    """Idempotent, locked status transition. Returns True if it changed."""
    with transaction.atomic():
        sub = type(invoice.subscription).objects.select_for_update(of=("self",)).select_related(
            "status", "organization").get(pk=invoice.subscription_id)
        before = sub.status.name.lower() if sub.status_id else ""
        if before not in only_from or before == to_name:
            return False
        sub.status = _status(to_name, sub.organization)
        update = ["status", "updated_at"]
        if to_name == "cancelled":
            sub.cancelled_at, sub.cancellation_reason = timezone.now(), "Failed payment (dunning)"
            update += ["cancelled_at", "cancellation_reason"]
        sub.save(update_fields=update)
        _sub_log(sub, before, to_name, reason, invoice)
        invoice.subscription = sub
    if to_name == "cancelled":
        from api import webhooks
        webhooks.subscription_cancelled(sub)
    return True


def _notify(invoice, retry, attempt, error=""):
    customer = invoice.subscription.customer
    email = customer.email
    if not email:
        return False
    lang = customer.language if customer.language in ("ar", "en") else ""
    ctx = {"invoice": invoice, "organization": invoice.organization, "customer": customer,
           "lang": lang, "attempt_no": retry.attempt_no, "pay_url": attempt.checkout_url if attempt else "",
           "balance": invoice.balance}
    custom = emailing.render_custom(invoice.organization, "payment_failed", lang, {
        "customer_name": customer.name, "invoice_number": invoice.display_number,
        "balance": invoice.balance, "pay_url": ctx["pay_url"]})
    if custom:
        emailing.deliver(invoice.organization, custom[0], custom[1], [email], custom[2])
        return True
    subject = render_to_string("emails/payment_retry_subject.txt", ctx).strip().replace("\n", " ")
    body = render_to_string("emails/payment_retry.txt", ctx)
    emailing.deliver(invoice.organization, subject, body, [email])
    return True


def _urls():
    base = settings.SITE_URL
    return base + "/", base + reverse("billing:payment_webhook", args=["moyasar"])


def _attempt(invoice, kind, attempt_no, user=None, provider=None):
    """Create the retry row (uniqueness = idempotency), start checkout, notify, log.

    Raises IntegrityError if the scheduled slot was already taken (caller skips).
    """
    with transaction.atomic():
        retry = DunningRetry.objects.create(
            organization=invoice.organization, invoice=invoice, kind=kind, attempt_no=attempt_no)
    attempt, error = None, ""
    # Card on file first (MOJ-109): a successful charge needs no pay-link email.
    outcome, charged = cards.charge_default_method(invoice, provider=provider)
    if outcome in ("paid", "pending"):
        retry.payment_attempt = charged
        retry.outcome = "paid" if outcome == "paid" else "started"
        retry.notified = True  # nothing to tell the customer yet
        retry.save(update_fields=["outcome", "payment_attempt", "notified"])
        log_invoice(invoice, A.RETRY_ATTEMPTED, user, kind=kind, attempt_no=attempt_no,
                    result=retry.outcome, error="", notified=False, card=True,
                    attempt_id=charged.pk)
        return retry
    try:
        return_url, callback = _urls()
        attempt = payments.initiate_payment(
            invoice, return_url=return_url, callback_url=callback, provider=provider)
        retry.payment_attempt = attempt
    except payments.PaymentsError as exc:
        error = str(exc)[:255]
        retry.outcome, retry.error = "failed", error
    sent_error = ""
    try:
        retry.notified = _notify(invoice, retry, attempt, error)
    except Exception as exc:  # SMTP failure must not lose the attempt record
        logger.exception("Retry notice failed for invoice %s", invoice.pk)
        sent_error = str(exc)[:200]
    retry.save(update_fields=["outcome", "error", "payment_attempt", "notified"])
    log_invoice(invoice, A.RETRY_ATTEMPTED, user, kind=kind, attempt_no=attempt_no,
                result=retry.outcome, error=error, notified=retry.notified,
                notify_error=sent_error, attempt_id=attempt.pk if attempt else None)
    return retry


def run_payment_retries(today=None, organization=None, provider=None):
    """Idempotent pass: start due retries, move statuses, apply the final action."""
    today = today or timezone.localdate()
    counts = {"retries": 0, "skipped": 0, "past_due": 0, "unpaid": 0, "cancelled": 0}
    invoices = Invoice.objects.filter(
        status__in=OPEN, subscription__isnull=False, invoice_type="subscription",
        due_date__lt=today,
    ).select_related("organization", "subscription__customer", "subscription__status").order_by("id")
    if organization is not None:
        invoices = invoices.filter(organization=organization)
    cache = {}
    for invoice in invoices:
        sub_status = invoice.subscription.status.name.lower() if invoice.subscription.status_id else ""
        if sub_status not in RECOVERABLE:
            counts["skipped"] += 1
            continue
        policy = cache.setdefault(invoice.organization_id, retry_policy(invoice.organization))
        enabled, offsets, grace, final = policy
        if not enabled:
            counts["skipped"] += 1
            continue
        slot = due_slot(invoice, today, offsets)
        if slot == 0:
            counts["skipped"] += 1
            continue
        if not DunningRetry.objects.filter(invoice=invoice, kind="scheduled", attempt_no=slot).exists():
            try:
                _attempt(invoice, DunningRetry.SCHEDULED, slot, provider=provider)
                counts["retries"] += 1
            except IntegrityError:
                counts["skipped"] += 1
        if _move_subscription(invoice, "past_due", "payment_retry_failed", only_from=("active",)):
            counts["past_due"] += 1
        if today >= invoice.due_date + timedelta(days=offsets[-1] + grace):
            # Re-read: the invoice may have been paid while this pass ran.
            fresh = Invoice.objects.get(pk=invoice.pk)
            if fresh.status in OPEN and fresh.balance > 0:
                target = "cancelled" if final == DunningSettings.FINAL_CANCELLED else "unpaid"
                if _move_subscription(invoice, target, "dunning_exhausted"):
                    counts[target] += 1
    return counts


def retry_now(invoice, user, provider=None):
    """Manual 'retry now'. Reuses a very recent open checkout instead of creating a second."""
    invoice = Invoice.objects.select_related(
        "organization", "subscription__customer", "subscription__status").get(pk=invoice.pk)
    if invoice.status not in OPEN or invoice.balance <= 0 or invoice.subscription_id is None:
        raise RetryError(gettext_noop("This invoice has no outstanding balance to retry"))
    recent = PaymentAttempt.objects.filter(
        invoice=invoice, status="initiated", amount=invoice.balance,
        created_at__gte=timezone.now() - timedelta(minutes=MANUAL_REUSE_MINUTES)).first()
    if recent is not None:
        raise RetryError(gettext_noop("A payment attempt was started a moment ago"))
    last = DunningRetry.objects.filter(invoice=invoice, kind="manual").first()
    n = (last.attempt_no if last else 0) + 1
    try:
        return _attempt(invoice, DunningRetry.MANUAL, n, user=user, provider=provider)
    except IntegrityError:
        raise RetryError(gettext_noop("A payment attempt was started a moment ago"))
