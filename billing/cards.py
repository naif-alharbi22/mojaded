"""Card on file and automatic renewal charging (MOJ-109).

Only the provider token and display data (brand, last4, expiry) are stored: card data
goes browser -> provider, never through this server, and nothing sensitive is logged.
A charge goes through ``PaymentAttempt`` + ``record_payment`` like hosted checkout, so
over-payment and status rules are shared, and the provider webhook for the same payment
is a no-op duplicate. Failures feed the existing dunning retries (``billing.retries``).
"""
import logging
import uuid

from django.conf import settings
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_noop

from activity.models import ActivityLog
from activity.services import ActivityLogService
from billing import payments
from billing.audit import log_invoice, snapshot
from billing.models import DunningRetry, Invoice, PaymentAttempt, PaymentMethod
from billing.services import PaymentError, record_payment

logger = logging.getLogger(__name__)
A = ActivityLog.Action
CHARGEABLE = ["pending", "overdue", "partially_paid"]


class CardError(Exception):
    """Message is a translatable source string (gettext_noop)."""


def _log(customer, action, user=None, ip=None, **meta):
    ActivityLogService.log(
        org_id=customer.organization_id, action=action, entity_type=ActivityLog.EntityType.CLIENT,
        entity_id=uuid.UUID(int=customer.pk), user=user, ip_address=ip,
        metadata={"customer_id": customer.pk, "client_name": customer.name,
                  "at": timezone.now().isoformat(), **meta})


def _desc(method):
    return {"method_id": method.pk, "brand": method.brand, "last4": method.last4,
            "exp": f"{method.exp_month:02d}/{method.exp_year}"}


def active_methods(customer):
    return PaymentMethod.objects.filter(
        organization_id=customer.organization_id, customer=customer, removed_at__isnull=True)


def default_method(customer):
    return active_methods(customer).filter(is_default=True).first()


def _retire(method, reason, user, ip, action, **extra):
    method.removed_at, method.removed_reason, method.is_default = timezone.now(), reason, False
    method.save(update_fields=["removed_at", "removed_reason", "is_default"])
    _log(method.customer, action, user, ip, reason=reason, **_desc(method), **extra)


def _forget_at_provider(method, provider):
    try:
        (provider or payments.get_provider()).delete_token(method.token)
    except Exception:  # best effort; the local record is already retired
        logger.warning("Could not delete provider token for method %s", method.pk)


def add_method(customer, token, *, user=None, ip=None, provider=None):
    """Verify ``token`` with the provider and make it the customer's default method.

    Any existing default is replaced (retired with reason ``replaced``).
    """
    token = (token or "").strip()
    if not token or len(token) > 100:
        raise CardError(gettext_noop("The card could not be saved"))
    provider = provider or payments.get_provider()
    try:
        info = provider.fetch_token(token)
    except payments.PaymentsError:
        raise CardError(gettext_noop("The card could not be saved"))
    today = timezone.localdate()
    if (info["exp_year"], info["exp_month"]) < (today.year, today.month) or not 1 <= info["exp_month"] <= 12:
        raise CardError(gettext_noop("This card has expired"))
    old = None
    with transaction.atomic():
        type(customer).objects.select_for_update().get(pk=customer.pk)
        if PaymentMethod.objects.filter(provider=provider.name, token=token).exists():
            raise CardError(gettext_noop("The card could not be saved"))
        old = default_method(customer)
        if old is not None:
            _retire(old, "replaced", user, ip, A.METHOD_REMOVED)
        method = PaymentMethod.objects.create(
            organization_id=customer.organization_id, customer=customer, provider=provider.name,
            token=token, is_default=True, **info)
        _log(customer, A.METHOD_ADDED, user, ip, replaced=old.pk if old else None, **_desc(method))
    if old is not None:
        _forget_at_provider(old, provider)
    return method


def remove_method(customer, method_id, *, user=None, ip=None, provider=None):
    with transaction.atomic():
        method = (PaymentMethod.objects.select_for_update()
                  .filter(organization_id=customer.organization_id, customer=customer,
                          pk=method_id, removed_at__isnull=True).select_related("customer").first())
        if method is None:
            raise CardError(gettext_noop("Payment method not found"))
        _retire(method, "removed", user, ip, A.METHOD_REMOVED)
    _forget_at_provider(method, provider)
    return method


def _notify(invoice, template, **ctx):
    customer = invoice.subscription.customer
    if not customer.email:
        return False
    lang = customer.language if customer.language in ("ar", "en") else ""
    ctx.update(invoice=invoice, organization=invoice.organization, customer=customer, lang=lang,
               balance=invoice.balance)
    try:
        subject = render_to_string(f"emails/{template}_subject.txt", ctx).strip().replace("\n", " ")
        send_mail(subject, render_to_string(f"emails/{template}.txt", ctx),
                  settings.DEFAULT_FROM_EMAIL, [customer.email])
    except Exception:  # SMTP failure must never lose the charge record
        logger.exception("Card notice failed for invoice %s", invoice.pk)
        return False
    return True


def _expire(method, invoice):
    """Retire a lapsed default method and tell the customer to add a new one."""
    _retire(method, "expired", None, None, A.METHOD_EXPIRED, invoice_number=invoice.display_number)
    return _notify(invoice, "card_expired")


def _callback():
    return settings.SITE_URL + reverse("billing:payment_webhook", args=["moyasar"])


def _settle_paid(attempt, payment_id, provider_name, note):
    """Record a confirmed provider payment once. Returns ``paid`` | ``failed``."""
    try:
        with transaction.atomic():
            attempt = PaymentAttempt.objects.select_for_update().get(pk=attempt.pk)
            if attempt.status == "succeeded":
                return "paid"
            payment = record_payment(
                attempt.invoice, attempt.amount, method="card",
                reference=(payment_id or attempt.provider_ref)[:100], note=note)
            attempt.status, attempt.payment, attempt.error = "succeeded", payment, ""
            attempt.save(update_fields=["status", "payment", "error", "updated_at"])
            log_invoice(payment.invoice, A.PAYMENT_SUCCEEDED, None, attempt_id=attempt.pk,
                        provider=provider_name, payment_id=payment.pk, amount=str(attempt.amount),
                        currency=attempt.currency, auto=True, after=snapshot(payment.invoice))
    except PaymentError as exc:
        payments._fail(PaymentAttempt.objects.get(pk=attempt.pk), str(exc), via="auto_charge")
        return "failed"
    return "paid"


def reconcile_pending_charges(invoice, provider):
    """Resolve earlier card charges still ``initiated`` at the provider (MOJ-115).

    Returns ``(outcome, attempt)`` — ``paid``/``pending`` mean the caller must NOT
    start another charge; ``None`` means nothing blocks a new one. Provider errors
    are treated as still pending (never risk a double charge).
    """
    pending = PaymentAttempt.objects.filter(
        organization_id=invoice.organization_id, invoice=invoice, status="initiated",
        provider=provider.name, checkout_url="").exclude(provider_ref="")
    for attempt in pending.select_related("invoice", "organization"):
        try:
            result = provider.fetch_payment(attempt)
        except (payments.PaymentsError, AttributeError):
            return "pending", attempt
        if result.status == "paid":
            if _settle_paid(attempt, result.payment_id, provider.name,
                            f"{provider.name} automatic card charge (reconciled)") == "paid":
                log_invoice(invoice, A.RETRY_ATTEMPTED, None, kind="reconcile", result="paid",
                            attempt_id=attempt.pk)
                return "paid", attempt
        elif result.status == "failed":
            payments._fail(attempt, result.message or "card declined", via="reconcile")
        else:
            return "pending", attempt
    return None


def charge_default_method(invoice, *, provider=None):
    """Try to collect the invoice balance from the customer's default card.

    Returns ``(outcome, attempt)``; outcome is ``paid`` | ``failed`` | ``pending`` |
    ``no_method`` (none usable, e.g. missing/expired/removed). Never raises for
    provider/card problems. Safe to repeat: a second call on a paid invoice is a no-op
    (``no_method``/not chargeable), and the provider call carries an idempotency key.
    """
    invoice = Invoice.objects.select_related("organization", "subscription__customer").get(pk=invoice.pk)
    if invoice.subscription_id is None or invoice.status not in CHARGEABLE or invoice.balance <= 0:
        return "no_method", None
    customer = invoice.subscription.customer
    try:
        provider = provider or payments.get_provider()
    except payments.PaymentsError:
        return "no_method", None
    blocked = reconcile_pending_charges(invoice, provider)
    if blocked is not None:
        return blocked
    method = default_method(customer)
    if method is None:
        return "no_method", None
    if method.is_expired():
        _expire(method, invoice)
        return "no_method", None
    invoice = Invoice.objects.select_related("organization", "subscription__customer").get(pk=invoice.pk)
    if invoice.status not in CHARGEABLE or invoice.balance <= 0:
        return "no_method", None
    with transaction.atomic():
        invoice = Invoice.objects.select_for_update(of=("self",)).get(pk=invoice.pk)
        if invoice.status not in CHARGEABLE or invoice.balance <= 0:
            return "no_method", None
        attempt = PaymentAttempt.objects.create(
            organization=invoice.organization, invoice=invoice, provider=provider.name,
            amount=invoice.balance, currency=settings.PAYMENTS_CURRENCY)
    log_invoice(invoice, A.PAYMENT_INITIATED, None, attempt_id=attempt.pk, provider=provider.name,
                amount=str(attempt.amount), currency=attempt.currency, auto=True, **_desc(method))
    try:
        result = provider.charge_token(attempt, method.token, description=invoice.display_number,
                                       callback_url=_callback())
    except payments.PaymentsError as exc:
        payments._fail(attempt, str(exc), via="auto_charge")
        return "failed", attempt
    attempt.provider_ref = result.payment_id[:100]
    attempt.save(update_fields=["provider_ref", "updated_at"])
    if result.status == "failed":
        payments._fail(attempt, result.message or "card declined", via="auto_charge")
        return "failed", attempt
    if result.status == "pending":
        return "pending", attempt  # resolved by the provider webhook (metadata.attempt_id)
    outcome = _settle_paid(attempt, result.payment_id, provider.name,
                           f"{provider.name} automatic card charge")
    return outcome, PaymentAttempt.objects.get(pk=attempt.pk)


def auto_charge_invoice(invoice, *, provider=None):
    """First automatic charge of a renewal invoice; exactly one per invoice (DB-enforced)."""
    try:
        with transaction.atomic():
            retry = DunningRetry.objects.create(
                organization=invoice.organization, invoice=invoice, kind=DunningRetry.AUTO)
    except IntegrityError:
        return None  # already charged on a previous run
    outcome, attempt = charge_default_method(invoice, provider=provider)
    retry.outcome = {"paid": "paid", "failed": "failed", "pending": "started"}.get(outcome, "skipped")
    retry.payment_attempt = attempt
    retry.error = (attempt.error if attempt else "")[:255]
    if outcome == "failed":
        fresh = Invoice.objects.select_related("organization", "subscription__customer").get(pk=invoice.pk)
        retry.notified = _notify(fresh, "card_failed", reason=retry.error)
    retry.save(update_fields=["outcome", "payment_attempt", "error", "notified"])
    log_invoice(invoice, A.RETRY_ATTEMPTED, None, kind="auto", result=retry.outcome,
                error=retry.error, notified=retry.notified,
                attempt_id=attempt.pk if attempt else None)
    return retry


def run_auto_charges(today=None, organization=None, provider=None):
    """Idempotent pass: charge each due, unpaid subscription invoice once on the default card."""
    today = today or timezone.localdate()
    counts = {"charged": 0, "failed": 0, "pending": 0, "skipped": 0}
    invoices = Invoice.objects.filter(
        status="pending", subscription__isnull=False, invoice_type="subscription",
        due_date__lte=today,
    ).exclude(dunning_retries__kind=DunningRetry.AUTO).select_related(
        "organization", "subscription__customer").order_by("id")
    if organization is not None:
        invoices = invoices.filter(organization=organization)
    for invoice in invoices:
        if default_method(invoice.subscription.customer) is None:
            counts["skipped"] += 1
            continue
        try:
            retry = auto_charge_invoice(invoice, provider=provider)
        except Exception:
            logger.exception("Auto charge failed for invoice %s", invoice.pk)
            counts["failed"] += 1
            continue
        if retry is None or retry.outcome == "skipped":
            counts["skipped"] += 1
        else:
            counts[{"paid": "charged", "failed": "failed"}.get(retry.outcome, "pending")] += 1
    return counts
