"""Pre-expiry card reminders (MOJ-123).

Finds default, non-removed cards of customers with an *active* subscription whose
expiry month ends within 30 / 7 days and emails the customer once per threshold with a
signed portal link to update the card. Only brand/last4/expiry are ever used: no token
or card data goes into the email or the activity log.
"""
import calendar
import logging
import uuid
from datetime import date

from django.conf import settings
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from activity.models import ActivityLog
from activity.services import ActivityLogService
from billing import portal
from billing.models import CardExpiryReminder, PaymentMethod, PortalAccess
from subscriptions.models import Subscription

logger = logging.getLogger(__name__)
THRESHOLDS = (7, 30)  # ascending


def expiry_date(method):
    """Last day of the card's expiry month."""
    return date(method.exp_year, method.exp_month, calendar.monthrange(method.exp_year, method.exp_month)[1])


def due_threshold(method, today):
    """Smallest threshold already reached for an unexpired card, else None."""
    days = (expiry_date(method) - today).days
    if days < 0:
        return None
    return next((t for t in THRESHOLDS if days <= t), None)


def _log(method, action, threshold, recipient, **extra):
    c = method.customer
    ActivityLogService.log(
        org_id=method.organization_id, action=action, entity_type=ActivityLog.EntityType.CLIENT,
        entity_id=uuid.UUID(int=c.pk),
        metadata={"customer_id": c.pk, "client_name": c.name, "kind": "card_expiry",
                  "method_id": method.pk, "brand": method.brand, "last4": method.last4,
                  "exp": f"{method.exp_month:02d}/{method.exp_year}", "threshold_days": threshold,
                  "recipient": recipient, "at": timezone.now().isoformat(), **extra})


def _portal_url(customer):
    access, _ = PortalAccess.objects.get_or_create(
        customer=customer, defaults={"organization_id": customer.organization_id})
    if access.revoked_at or access.organization_id != customer.organization_id:
        return None  # the owner revoked portal access: never silently re-enable
    return settings.SITE_URL + reverse("billing:portal_home", args=[portal.make_token(access)])


def _send(method, email, threshold, url, days_left):
    customer = method.customer
    lang = customer.language if customer.language in ("ar", "en") else ""
    ctx = {"customer": customer, "organization": method.organization, "method": method,
           "lang": lang, "days": threshold, "days_left": days_left, "url": url,
           "expires": expiry_date(method)}
    subject = render_to_string("emails/card_expiring_subject.txt", ctx).strip().replace("\n", " ")
    send_mail(subject, render_to_string("emails/card_expiring.txt", ctx), settings.DEFAULT_FROM_EMAIL, [email])


def run_card_expiry_reminders(today=None, organization=None):
    today = today or timezone.localdate()
    sent = skipped = failed = 0
    active_customers = Subscription.objects.filter(status__name__iexact="active")
    if organization is not None:
        active_customers = active_customers.filter(organization=organization)
    methods = (PaymentMethod.objects.filter(
        removed_at__isnull=True, is_default=True,
        customer__in=active_customers.values("customer_id"))
        .select_related("customer", "organization").order_by("id"))
    if organization is not None:
        methods = methods.filter(organization=organization)
    for method in methods:
        customer = method.customer
        if customer.organization_id != method.organization_id:
            skipped += 1
            continue
        threshold = due_threshold(method, today)
        email = customer.email
        if threshold is None or not email:
            skipped += 1
            continue
        if CardExpiryReminder.objects.filter(
                payment_method=method, threshold_days__lte=threshold).exists():
            skipped += 1  # this (or a closer) threshold was already sent
            continue
        try:
            url = _portal_url(customer)
            if url is None:
                raise RuntimeError("portal access revoked")
            with transaction.atomic():
                CardExpiryReminder.objects.create(
                    organization_id=method.organization_id, payment_method=method,
                    threshold_days=threshold, recipient=email)
                _send(method, email, threshold, url, (expiry_date(method) - today).days)
            _log(method, ActivityLog.Action.REMINDER_SENT, threshold, email)
            sent += 1
        except IntegrityError:
            skipped += 1
        except Exception as exc:
            logger.exception("Card expiry reminder failed for method %s", method.pk)
            _log(method, ActivityLog.Action.REMINDER_FAILED, threshold, email, error=str(exc)[:200])
            failed += 1
    return {"sent": sent, "skipped": skipped, "failed": failed}
