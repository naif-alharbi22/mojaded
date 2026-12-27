"""Usage-based (metered) billing: items, idempotent usage ingestion and invoice lines.

Period rule: usage billed on the renewal invoice due on day D is every unbilled record
whose ``occurred_at`` is before the start of day D. Anything recorded after an invoice
was issued is unbilled and therefore lands on the next period's invoice.
"""
from datetime import datetime, time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext_noop

from activity.models import ActivityLog
from activity.services import ActivityLogService
from subscriptions.models import MeteredItem, Subscription, UsageRecord

CENT = Decimal("0.01")
MAX_QUANTITY = Decimal("999999999")


class UsageError(Exception):
    pass


class IdempotencyConflict(UsageError):
    pass


def _dec(value, message, *, allow_zero=False):
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        raise UsageError(message)
    if not d.is_finite() or d < 0 or (d == 0 and not allow_zero):
        raise UsageError(message)
    return d


def item_snapshot(item):
    return {"name": item.name, "unit_price": str(item.unit_price),
            "included_units": str(item.included_units), "is_active": item.is_active,
            "plan": item.plan.name}


def _log_item(item, user, action, **meta):
    return ActivityLogService.log(
        org_id=item.organization_id, action=action,
        entity_type=ActivityLog.EntityType.METERED_ITEM, entity_id=item.pk, user=user,
        metadata=meta)


@transaction.atomic
def save_metered_item(plan, *, name, unit_price, included_units=0, is_active=True,
                      item=None, user=None):
    name = (name or "").strip()
    if not name or len(name) > 100:
        raise UsageError(gettext_noop("A metered item name is required (max 100 characters)"))
    price = _dec(unit_price, gettext_noop("Invalid unit price"), allow_zero=True)
    included = _dec(included_units, gettext_noop("Invalid included units"), allow_zero=True)
    if price >= Decimal("100000000") or included > MAX_QUANTITY:
        raise UsageError(gettext_noop("Invalid unit price"))
    price = price.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    included = included.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    clash = MeteredItem.objects.for_org(plan.organization).filter(plan=plan, name__iexact=name)
    if item is not None:
        clash = clash.exclude(pk=item.pk)
    if clash.exists():
        raise UsageError(gettext_noop("This plan already has a metered item with that name"))
    if item is None:
        item = MeteredItem.objects.create(
            organization=plan.organization, plan=plan, name=name, unit_price=price,
            included_units=included, is_active=is_active)
        _log_item(item, user, ActivityLog.Action.CREATED, after=item_snapshot(item))
        return item
    before = item_snapshot(item)
    item.name, item.unit_price = name, price
    item.included_units, item.is_active = included, is_active
    item.save()
    _log_item(item, user, ActivityLog.Action.UPDATED, before=before, after=item_snapshot(item))
    return item


def _same_payload(rec, subscription, item, quantity, occurred_at):
    return (rec.subscription_id == subscription.pk and rec.item_id == item.pk
            and rec.quantity == quantity
            and (occurred_at is None or rec.occurred_at == occurred_at))


@transaction.atomic
def record_usage(subscription, item, quantity, *, idempotency_key, occurred_at=None,
                 user=None, source="ui"):
    """Record usage once per ``idempotency_key`` (per organization).

    Returns ``(record, created)``. Replaying a key with the same payload returns the
    original record; reusing it with a different payload raises IdempotencyConflict.
    """
    org = subscription.organization
    key = (idempotency_key or "").strip()
    if not key or len(key) > 100:
        raise UsageError(gettext_noop("An idempotency key (max 100 characters) is required"))
    qty = _dec(quantity, gettext_noop("Quantity must be a positive number"))
    if qty > MAX_QUANTITY:
        raise UsageError(gettext_noop("Quantity must be a positive number"))
    qty = qty.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    if qty <= 0:
        raise UsageError(gettext_noop("Quantity must be a positive number"))
    if item.organization_id != org.pk or item.plan_id != subscription.plan_id:
        raise UsageError(gettext_noop("This metered item does not belong to the subscription's plan"))
    if not item.is_active:
        raise UsageError(gettext_noop("This metered item is inactive"))
    if subscription.status_id and subscription.status.name.lower() == "paused":
        raise UsageError(gettext_noop("Usage cannot be recorded while the subscription is paused"))
    if occurred_at is not None and timezone.is_naive(occurred_at):
        occurred_at = timezone.make_aware(occurred_at)

    existing = UsageRecord.objects.for_org(org).filter(idempotency_key=key).first()
    if existing is not None:
        if _same_payload(existing, subscription, item, qty, occurred_at):
            return existing, False
        raise IdempotencyConflict(gettext_noop("Idempotency key already used with different data"))

    # Serialize with renewals, which lock the same subscription row.
    Subscription.objects.select_for_update().get(pk=subscription.pk)
    try:
        with transaction.atomic():
            rec = UsageRecord.objects.create(
                organization=org, subscription=subscription, item=item, quantity=qty,
                occurred_at=occurred_at or timezone.now(), idempotency_key=key,
                source=source, created_by=user)
    except IntegrityError:  # concurrent request with the same key won the race
        existing = UsageRecord.objects.for_org(org).get(idempotency_key=key)
        if _same_payload(existing, subscription, item, qty, occurred_at):
            return existing, False
        raise IdempotencyConflict(gettext_noop("Idempotency key already used with different data"))
    ActivityLogService.log(
        org_id=org.pk, action=ActivityLog.Action.CREATED,
        entity_type=ActivityLog.EntityType.USAGE_RECORD, entity_id=rec.pk, user=user,
        metadata={"subscription_id": subscription.pk, "item": item.name,
                  "client_name": subscription.customer.name, "quantity": str(qty),
                  "occurred_at": rec.occurred_at.isoformat(), "source": source,
                  "idempotency_key": key})
    return rec, True


def usage_cutoff(period_end_date):
    """Start of the billing day: usage at/after it belongs to the next period."""
    return timezone.make_aware(datetime.combine(period_end_date, time.min))


def collect_usage(subscription, period_end_date):
    """Unbilled usage for the period ending ``period_end_date``.

    Returns ``(lines, record_ids, total)`` where each line is a dict with the item,
    units used/included/billable, unit price and the rounded line subtotal.
    """
    records = list(
        UsageRecord.objects.for_org(subscription.organization)
        .select_for_update()
        .filter(subscription=subscription, invoice__isnull=True,
                occurred_at__lt=usage_cutoff(period_end_date))
        .select_related("item").order_by("id"))
    per_item = {}
    for r in records:
        per_item[r.item] = per_item.get(r.item, Decimal("0")) + r.quantity
    lines, total = [], Decimal("0.00")
    for item, used in per_item.items():
        billable = max(used - item.included_units, Decimal("0"))
        if billable <= 0:
            continue
        amount = (billable * item.unit_price).quantize(CENT, rounding=ROUND_HALF_UP)
        lines.append({"item": item, "units_used": used, "included_units": item.included_units,
                      "billable_units": billable, "unit_price": item.unit_price,
                      "subtotal": amount})
        total += amount
    return lines, [r.pk for r in records], total


def attach_usage(invoice, lines, record_ids):
    """Freeze the usage lines on the issued invoice and mark the records as billed."""
    from billing.models import InvoiceUsageLine
    for ln in lines:
        InvoiceUsageLine.objects.create(
            organization=invoice.organization, invoice=invoice, item_name=ln["item"].name,
            units_used=ln["units_used"], included_units=ln["included_units"],
            billable_units=ln["billable_units"], unit_price=ln["unit_price"],
            subtotal=ln["subtotal"])
    if record_ids:
        UsageRecord.objects.filter(pk__in=record_ids).update(invoice=invoice)
