"""PDPL data-subject requests (MOJ-113): customer data export and anonymisation.

Issued invoices, credit notes and payments are fiscal records (ZATCA retention): they are
never deleted or edited. Anonymisation only touches the customer's non-fiscal PII; the buyer
name needed by issued documents is kept in ``Customer.legal_name``.
"""
import csv
import io
import json
import uuid
from datetime import date, datetime
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_noop

from activity.models import ActivityLog
from activity.services import ActivityLogService
from billing.models import (CreditNote, Invoice, InvoiceUsageLine, Payment, PaymentMethod,
                            PortalAccess, Refund)
from subscriptions.models import Subscription, UsageRecord

A = ActivityLog.Action
OPEN_INVOICE_STATUSES = ("pending", "partially_paid", "overdue")
# Personal fields replaced on anonymisation (name/email/phone are required by the task).
PII_FIELDS = ("name", "email", "phone")
# Contact/address fields cleared when no issued invoice depends on the buyer identity.
ADDRESS_FIELDS = ("street", "building_number", "city", "postal_code")
SECRET_FIELDS = {"token"}


class PrivacyError(Exception):
    """Raised with a translatable message when a request cannot be honoured."""


def can_manage_privacy(user):
    """Admin-only: the organisation owner or a member with the system ``admin`` role."""
    if not user or not user.is_authenticated or not user.organization_id:
        return False
    if user.organization.owner_id == user.id:
        return True
    return bool(user.role_id and user.role.slug == "admin")


def _mask(value):
    value = value or ""
    return value[:1] + "***" if value else ""


def _plain(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def _row(obj, exclude=()):
    return {f.attname: _plain(getattr(obj, f.attname)) for f in obj._meta.concrete_fields
            if f.name not in SECRET_FIELDS and f.name not in exclude}


def _scoped(customer):
    org = customer.organization_id
    return {
        "subs": Subscription.objects.filter(organization_id=org, customer=customer),
        "invoices": Invoice.objects.filter(organization_id=org, subscription__customer=customer),
    }


def retention_info(customer):
    """What stops full erasure, explained for the UI/API."""
    s = _scoped(customer)
    open_invoices = s["invoices"].filter(status__in=OPEN_INVOICE_STATUSES)
    return {
        "invoice_count": s["invoices"].count(),
        "open_invoice_count": open_invoices.count(),
        "blocked": open_invoices.exists(),
        "fiscal_retention": s["invoices"].exists(),
    }


def build_export(customer):
    """Every record held about one customer, tenant-scoped; payment tokens are never included."""
    org = customer.organization_id
    s = _scoped(customer)
    invoice_ids = list(s["invoices"].values_list("id", flat=True))
    return {
        "exported_at": timezone.now().isoformat(),
        "customer": _row(customer),
        "subscriptions": [_row(x) for x in s["subs"].order_by("id")],
        "invoices": [_row(x) for x in s["invoices"].order_by("id")],
        "invoice_usage_lines": [_row(x) for x in InvoiceUsageLine.objects.filter(
            invoice_id__in=invoice_ids).order_by("id")],
        "credit_notes": [_row(x) for x in CreditNote.objects.filter(
            organization_id=org, invoice_id__in=invoice_ids).order_by("id")],
        "payments": [_row(x) for x in Payment.objects.filter(
            organization_id=org, invoice_id__in=invoice_ids).order_by("id")],
        "refunds": [_row(x) for x in Refund.objects.filter(
            organization_id=org, credit_note__invoice_id__in=invoice_ids).order_by("id")],
        "usage_records": [_row(x) for x in UsageRecord.objects.filter(
            organization_id=org, subscription__customer=customer).order_by("id")],
        "payment_methods": [_row(x) for x in PaymentMethod.objects.filter(
            organization_id=org, customer=customer).order_by("id")],
        "portal_access": [_row(x) for x in PortalAccess.objects.filter(
            organization_id=org, customer=customer)],
        "activity_log": [_row(x, exclude=("user",)) for x in ActivityLog.objects.filter(
            org_id=org, entity_type=ActivityLog.EntityType.CLIENT,
            entity_id=uuid.UUID(int=customer.pk)).order_by("created_at")],
    }


def export_json(data):
    return json.dumps(data, ensure_ascii=False, indent=2)


def export_csv(data):
    """Flat CSV: one row per record with the section name in the first column."""
    sections = [(k, v) for k, v in data.items() if isinstance(v, list)]
    sections.insert(0, ("customer", [data["customer"]]))
    cols = []
    for _, rows in sections:
        for r in rows:
            for k in r:
                if k not in cols:
                    cols.append(k)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["section", *cols])
    for name, rows in sections:
        for r in rows:
            vals = [json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
                    for v in (r.get(c, "") for c in cols)]
            # Neutralise spreadsheet formula injection.
            vals = [("'" + v) if isinstance(v, str) and v[:1] in "=+-@" and v else v for v in vals]
            w.writerow([name, *vals])
    return out.getvalue()


def _log(customer, action, user, ip, **meta):
    return ActivityLogService.log(
        org_id=customer.organization_id, action=action,
        entity_type=ActivityLog.EntityType.CLIENT, entity_id=uuid.UUID(int=customer.pk),
        user=user, ip_address=ip,
        metadata={"customer_id": customer.pk, "pdpl": True, **meta})


def export_customer(customer, *, user, ip=None):
    if not can_manage_privacy(user) or user.organization_id != customer.organization_id:
        raise PrivacyError(gettext_noop("Only administrators can export customer data"))
    data = build_export(customer)
    _log(customer, A.EXPORTED, user, ip, request="pdpl_export",
         records={k: len(v) for k, v in data.items() if isinstance(v, list)})
    return data


@transaction.atomic
def anonymise_customer(customer, *, user, ip=None, provider=None):
    """Replace non-fiscal PII, cancel subscriptions, retire cards. Issued documents stay intact."""
    from billing import cards, portal
    from subscriptions.services import cancel_subscription, _is_cancelled

    if not can_manage_privacy(user) or user.organization_id != customer.organization_id:
        raise PrivacyError(gettext_noop("Only administrators can anonymise customers"))
    customer = type(customer).objects.select_for_update().get(
        pk=customer.pk, organization_id=customer.organization_id)
    if customer.anonymised_at:
        raise PrivacyError(gettext_noop("This customer is already anonymised"))
    info = retention_info(customer)
    if info["blocked"]:
        raise PrivacyError(gettext_noop(
            "This customer has unpaid invoices. Settle or credit them before anonymising."))

    before = {"name": _mask(customer.name), "email": _mask(customer.email),
              "phone": _mask(customer.phone)}
    subs = list(Subscription.objects.filter(
        organization_id=customer.organization_id, customer=customer).select_related("status"))
    cancelled = []
    for sub in subs:
        if not _is_cancelled(sub):
            cancel_subscription(sub, reason="PDPL erasure", user=user)
            cancelled.append(sub.pk)
        if sub.note:
            Subscription.objects.filter(pk=sub.pk).update(note="")
    for method in PaymentMethod.objects.filter(
            organization_id=customer.organization_id, customer=customer, removed_at__isnull=True):
        cards.remove_method(customer, method.pk, user=user, ip=ip, provider=provider)
    portal.revoke_link(customer, user, ip)

    retained = info["fiscal_retention"]
    if retained:
        customer.legal_name = customer.legal_name or customer.name
    customer.name = f"Anonymised customer #{customer.pk}"
    customer.email = None
    customer.phone = None
    update = ["name", "email", "phone", "legal_name", "anonymised_at"]
    if not retained:
        # No issued document depends on the buyer identity: erase it fully.
        for f in ADDRESS_FIELDS + ("vat_number",):
            setattr(customer, f, "")
        update += list(ADDRESS_FIELDS) + ["vat_number"]
    customer.anonymised_at = timezone.now()
    customer.save(update_fields=update)

    _log(customer, A.UPDATED, user, ip, request="pdpl_anonymise",
         state_before=before,
         state_after={"name": customer.name, "email": "", "phone": ""},
         cancelled_subscriptions=cancelled,
         retained_for_fiscal_records=retained,
         retained_fields=(["legal_name", "vat_number", *ADDRESS_FIELDS] if retained else []))
    return customer
