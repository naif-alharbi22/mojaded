"""Customer self-service portal: one signed, expiring, revocable, read-only link per customer.

Reuses the MOJ-43 signing approach (own salt). The token names the customer and
organization; every query is scoped to both. Revoking bumps the link ``epoch``.
"""
import uuid
from datetime import timedelta
from decimal import Decimal

from django.core import signing
from django.db import transaction
from django.utils import timezone

from activity.models import ActivityLog
from accounts.throttle import is_blocked, record_failure
from activity.services import ActivityLogService
from billing.models import CreditNote, Invoice, Payment, PortalAccess
from billing.sharing import link_max_age_days

SALT = "billing.portal.v1"
RATE_LIMIT = 60  # requests per window per IP
RATE_WINDOW = 60  # seconds


def make_token(access):
    return signing.dumps(
        {"c": access.customer_id, "o": access.organization_id, "e": access.epoch}, salt=SALT, compress=True)


def resolve_token(token):
    """Return ``(access, customer)`` for a valid, unrevoked token, else ``None``."""
    try:
        data = signing.loads(token, salt=SALT, max_age=timedelta(days=link_max_age_days()).total_seconds())
        cid, oid, epoch = int(data["c"]), int(data["o"]), int(data["e"])
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        return None
    access = (PortalAccess.objects.filter(customer_id=cid, organization_id=oid, epoch=epoch, revoked_at__isnull=True)
              .select_related("customer", "organization").first())
    if access is None or access.customer.organization_id != oid:
        return None
    return access, access.customer


def rate_limited(ip):
    """Count this request against the per-IP window (DB-backed, shared across instances)."""
    key = f"portal:{ip}"
    record_failure(key, RATE_WINDOW)
    return is_blocked(key, RATE_LIMIT + 1, RATE_WINDOW)


def issue_link(customer, user, ip=None):
    """Create (or re-enable) the portal link for ``customer``; returns the token."""
    with transaction.atomic():
        access, _ = PortalAccess.objects.select_for_update().get_or_create(
            customer=customer, defaults={"organization_id": customer.organization_id})
        before = {"revoked": access.revoked_at is not None, "epoch": access.epoch}
        if access.revoked_at:
            access.revoked_at = None
            access.save(update_fields=["revoked_at", "updated_at"])
        _log(customer, ActivityLog.Action.SENT, user, ip, before=before,
             after={"revoked": False, "epoch": access.epoch})
    return make_token(access)


def revoke_link(customer, user, ip=None):
    with transaction.atomic():
        access = PortalAccess.objects.select_for_update().filter(
            customer=customer, organization_id=customer.organization_id).first()
        if access is None or access.revoked_at:
            return False
        before = {"revoked": False, "epoch": access.epoch}
        access.epoch += 1
        access.revoked_at = timezone.now()
        access.save(update_fields=["epoch", "revoked_at", "updated_at"])
        _log(customer, ActivityLog.Action.PORTAL_REVOKED, user, ip, before=before,
             after={"revoked": True, "epoch": access.epoch})
    return True


def log_view(customer, ip, path):
    _log(customer, ActivityLog.Action.PORTAL_VIEWED, None, ip, path=path)


def _log(customer, action, user, ip, before=None, after=None, **extra):
    meta = {"customer_id": customer.pk, "customer_name": customer.name, "at": timezone.now().isoformat(),
            "portal": True, **extra}
    if before is not None:
        meta["state_before"], meta["state_after"] = before, after
    ActivityLogService.log(
        org_id=customer.organization_id, action=action, entity_type=ActivityLog.EntityType.CLIENT,
        entity_id=uuid.UUID(int=customer.pk), user=user, ip_address=ip, metadata=meta)


def portal_data(customer):
    org_id = customer.organization_id
    invoices = list(Invoice.objects.filter(
        organization_id=org_id, subscription__customer=customer).select_related("subscription__customer").order_by("-issue_date", "-id"))
    notes = list(CreditNote.objects.filter(
        organization_id=org_id, invoice__subscription__customer=customer).select_related("invoice").order_by("-created_at"))
    payments = list(Payment.objects.filter(
        organization_id=org_id, invoice__subscription__customer=customer).select_related("invoice").order_by("-paid_at"))
    balance = sum((i.balance for i in invoices if i.status != "cancelled"), Decimal("0.00"))
    return {"invoices": invoices, "credit_notes": notes, "payments": payments, "balance": balance}


def plan_change_options(customer, token):
    """Changeable subscriptions of this customer with every other plan of the org and a price preview."""
    from django.urls import reverse
    from subscriptions.models import Plan, Subscription
    from subscriptions.services import preview_plan_change
    plans = list(Plan.objects.filter(organization_id=customer.organization_id).order_by("amount", "id"))
    subs = (Subscription.objects.filter(organization_id=customer.organization_id, customer=customer,
                                        next_billing_date__isnull=False, cancelled_at__isnull=True,
                                        cancel_at_period_end=False)
            .exclude(status__name__iexact="cancelled").exclude(status__name__iexact="paused")
            .select_related("plan", "pending_plan", "customer", "organization").order_by("id"))
    out = []
    for sub in subs:
        options = [{"plan": p, **preview_plan_change(sub, p)} for p in plans if p.pk != sub.plan_id]
        out.append({"sub": sub, "options": options,
                    "url": reverse("billing:portal_change_plan", args=[token, sub.pk])})
    return out


def pause_options(customer, token):
    """Pause/resume controls for the customer's own active or paused subscriptions."""
    from django.urls import reverse
    from subscriptions.models import Subscription
    subs = (Subscription.objects.filter(organization_id=customer.organization_id, customer=customer,
                                        cancelled_at__isnull=True, cancel_at_period_end=False)
            .filter(status__name__iregex=r"^(active|paused)$")
            .select_related("plan", "status").order_by("id"))
    return [{"sub": s, "paused": s.status.name.lower() == "paused",
             "pause_url": reverse("billing:portal_pause", args=[token, s.pk]),
             "resume_url": reverse("billing:portal_resume", args=[token, s.pk])} for s in subs]
