"""Read-only invoice audit trail: querying, filtering and rendering helpers.

Never mutates ActivityLog rows. Every query is scoped to the organization.
"""
import uuid
from datetime import date, datetime, time, timedelta

from django.db.models import Q
from django.utils import timezone

from .models import ActivityLog

INVOICE_ENTITIES = (ActivityLog.EntityType.INVOICE, ActivityLog.EntityType.CREDIT_NOTE)
A = ActivityLog.Action
# Actions that can appear on an invoice / credit note trail.
INVOICE_ACTIONS = [
    A.CREATED, A.UPDATED, A.ISSUED, A.SENT, A.PAID, A.STATUS_CHANGED, A.CREDITED,
    A.CANCELLED, A.PAYMENT_RECORDED, A.PAYMENT_REVERSED, A.FAILED, A.REMINDER_SENT,
    A.REMINDER_FAILED, A.XML_GENERATED, A.PAYMENT_INITIATED, A.PAYMENT_SUCCEEDED,
    A.PAYMENT_FAILED, A.ZATCA_SUBMITTED, A.PORTAL_VIEWED, A.PORTAL_REVOKED, A.RETRY_ATTEMPTED,
    A.RETRY_ATTEMPTED,
]
_SKIP = {"before", "after", "invoice_number", "client_name"}
_MAX = 200


def _parse_date(value):
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError:
        return None


def parse_filters(params):
    """Sanitise GET params; invalid values are ignored rather than raising."""
    action = (params.get("action") or "").strip()
    if action not in {str(a.value) for a in INVOICE_ACTIONS}:
        action = ""
    actor = (params.get("actor") or "").strip()
    return {
        "date_from": _parse_date(params.get("date_from")),
        "date_to": _parse_date(params.get("date_to")),
        "action": action,
        "invoice": (params.get("invoice") or "").strip()[:64],
        "actor": int(actor) if actor.isdigit() and len(actor) < 10 else None,
    }


def _day_start(d):
    return timezone.make_aware(datetime.combine(d, time.min))  # current (org) timezone


def audit_queryset(org, filters):
    qs = ActivityLog.objects.filter(org_id=org.pk, entity_type__in=INVOICE_ENTITIES)
    if filters.get("date_from"):
        qs = qs.filter(created_at__gte=_day_start(filters["date_from"]))
    if filters.get("date_to"):
        qs = qs.filter(created_at__lt=_day_start(filters["date_to"] + timedelta(days=1)))
    if filters.get("action"):
        qs = qs.filter(action=filters["action"])
    if filters.get("invoice"):
        qs = qs.filter(metadata__invoice_number__icontains=filters["invoice"])
    if filters.get("actor"):
        qs = qs.filter(user_id=filters["actor"], user__organization_id=org.pk)
    return qs.select_related("user").order_by("-created_at", "-id")


def invoice_trail(org, invoice):
    """Entries for one invoice (plus its credit notes), newest first."""
    return ActivityLog.objects.filter(org_id=org.pk).filter(
        Q(entity_type=ActivityLog.EntityType.INVOICE, entity_id=uuid.UUID(int=invoice.pk))
        | Q(entity_type=ActivityLog.EntityType.CREDIT_NOTE, metadata__invoice_id=invoice.pk)
    ).select_related("user").order_by("-created_at", "-id")


def actor_name(log):
    u = log.user
    if not u:
        return ""
    return u.get_full_name() or u.get_username()


def _s(v):
    text = "" if v is None else str(v)
    return text if len(text) <= _MAX else text[:_MAX] + "…"


def change_rows(meta):
    """[(field, before, after)] strings for the before/after summary (escaped by the template)."""
    meta = meta if isinstance(meta, dict) else {}
    before, after = meta.get("before"), meta.get("after")
    if before is None and after is None:
        return []
    if isinstance(before, dict) or isinstance(after, dict):
        b = before if isinstance(before, dict) else {}
        a = after if isinstance(after, dict) else {}
        return [(_s(k), _s(b.get(k)), _s(a.get(k)))
                for k in sorted(set(b) | set(a), key=str) if b.get(k) != a.get(k)]
    return [("", _s(before), _s(after))]


def detail_text(meta):
    meta = meta if isinstance(meta, dict) else {}
    return "; ".join(f"{k}: {_s(v)}" for k, v in meta.items() if k not in _SKIP and v not in (None, ""))


def invoice_number(log):
    meta = log.metadata if isinstance(log.metadata, dict) else {}
    return _s(meta.get("invoice_number"))


def decorate(logs):
    """Attach display helpers to each log (read-only view-model)."""
    out = []
    for log in logs:
        log.changes = change_rows(log.metadata)
        log.details = detail_text(log.metadata)
        log.invoice_number = invoice_number(log)
        log.actor_name = actor_name(log)
        out.append(log)
    return out


CSV_HEADER = ["Timestamp", "Invoice", "Action", "Actor", "Before", "After", "Details"]


def csv_rows(logs):
    for log in logs:
        ch = change_rows(log.metadata)
        yield [
            timezone.localtime(log.created_at).isoformat(timespec="seconds"),
            invoice_number(log), log.get_action_display(), actor_name(log),
            "; ".join(f"{f}={b}" if f else b for f, b, _ in ch),
            "; ".join(f"{f}={a}" if f else a for f, _, a in ch),
            detail_text(log.metadata),
        ]
