"""Bulk CSV import of subscriptions + tenant data export (MOJ-145).

Reuses the MOJ-143 pattern (dry-run plan, atomic apply, per-row error report). Import never
creates or alters invoices, and does not backdate any invoice generation: the subscription is
stored exactly as given (start date, status, next billing date).
All lookups are scoped to the organization, so other tenants' plans/customers are unknown.
"""
import csv
import io
from dataclasses import dataclass, field
from datetime import date

from django.db import transaction
from django.utils.translation import gettext as _

from activity.models import ActivityLog
from activity.services import ActivityLogService
from customers.importer import ImportFileError, MAX_BYTES, MAX_ROWS, RowError, _safe  # noqa: F401
from customers.models import Customer
from subscriptions import services
from subscriptions.models import Plan, Subscription

COLUMNS = ("customer_email", "plan_code", "start_date", "status", "next_billing_date")
ALIASES = {"email": "customer_email", "customer": "customer_email", "plan": "plan_code",
           "plan_name": "plan_code", "start": "start_date", "next_billing": "next_billing_date"}
STATUSES = ("active", "trial", "pending", "past_due", "paused", "cancelled", "expired")
DEAD = {"cancelled", "expired"}


@dataclass
class ImportPlan:
    valid: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    duplicates: int = 0
    invalid_rows: int = 0
    total: int = 0

    @property
    def counts(self):
        return {"total": self.total, "valid": len(self.valid),
                "invalid": self.invalid_rows, "duplicates": self.duplicates}


def _read(raw: bytes):
    if len(raw) > MAX_BYTES:
        raise ImportFileError(_("The file is too large (maximum 1 MB)."))
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ImportFileError(_("The file must be UTF-8 encoded CSV."))
    reader = csv.DictReader(io.StringIO(text))
    headers = [ALIASES.get(h, h) for h in ((h or "").strip().lower() for h in (reader.fieldnames or []))]
    if "customer_email" not in headers or "plan_code" not in headers or "start_date" not in headers:
        raise ImportFileError(_("The file must have a header row with the columns customer_email, plan_code and start_date."))
    reader.fieldnames = headers
    rows = []
    for row in reader:
        if len(rows) >= MAX_ROWS:
            raise ImportFileError(_("Too many rows (maximum %(n)d per import).") % {"n": MAX_ROWS})
        rows.append({k: (v or "").strip() for k, v in row.items() if k in COLUMNS})
    if not rows:
        raise ImportFileError(_("The file has no data rows."))
    return rows


def _date(value):
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def build_plan(organization, raw: bytes) -> ImportPlan:
    """Validate everything without writing (dry run)."""
    rows = _read(raw)
    plan = ImportPlan(total=len(rows))
    customers = {}
    for c in Customer.objects.for_org(organization).exclude(email__isnull=True).exclude(email=""):
        customers.setdefault(c.email.lower(), []).append(c)
    plans_by_name, plans_by_id = {}, {}
    for p in Plan.objects.for_org(organization):
        plans_by_name.setdefault(p.name.lower(), []).append(p)
        plans_by_id[str(p.id)] = p
    live = set()  # (customer_id, plan_id) with a live subscription
    for cid, pid, sname in (Subscription.objects.for_org(organization)
                            .values_list("customer_id", "plan_id", "status__name")):
        if (sname or "").lower() not in DEAD:
            live.add((cid, pid))
    for idx, row in enumerate(rows):
        line = idx + 2
        errs = []
        cust = plan_obj = None
        email, code = row.get("customer_email", ""), row.get("plan_code", "")
        matches = customers.get(email.lower(), []) if email else []
        if not email:
            errs.append(RowError(line, "customer_email", _("Customer email is required")))
        elif len(matches) != 1:
            msg = _("Unknown customer: no customer with this email") if not matches else \
                _("Ambiguous customer: several customers share this email")
            errs.append(RowError(line, "customer_email", msg))
        else:
            cust = matches[0]
        if not code:
            errs.append(RowError(line, "plan_code", _("Plan is required")))
        else:
            named = plans_by_name.get(code.lower(), [])
            if len(named) > 1:
                errs.append(RowError(line, "plan_code", _("Ambiguous plan: several plans share this name")))
            elif named:
                plan_obj = named[0]
            elif code in plans_by_id:
                plan_obj = plans_by_id[code]
            else:
                errs.append(RowError(line, "plan_code", _("Unknown plan")))
        start = _date(row.get("start_date", ""))
        if start is None:
            errs.append(RowError(line, "start_date", _("Invalid date: use YYYY-MM-DD")))
        status = (row.get("status") or "active").lower().replace(" ", "_")
        if status not in STATUSES:
            errs.append(RowError(line, "status", _("Unknown status")))
        nb_raw = row.get("next_billing_date", "")
        nb = _date(nb_raw) if nb_raw else None
        if nb_raw and nb is None:
            errs.append(RowError(line, "next_billing_date", _("Invalid date: use YYYY-MM-DD")))
        elif nb and start and nb < start:
            errs.append(RowError(line, "next_billing_date", _("Next billing date cannot be before the start date")))
        if errs:
            plan.invalid_rows += 1
            plan.errors.extend(errs)
            continue
        if status not in DEAD:
            key = (cust.id, plan_obj.id)
            if key in live:
                plan.duplicates += 1
                plan.errors.append(RowError(line, "customer_email",
                                            _("Duplicate: this customer already has an active subscription to this plan")))
                continue
            live.add(key)
        plan.valid.append({"customer": cust, "plan": plan_obj, "start_date": start,
                           "status": status, "next_billing_date": nb})
    return plan


def apply_plan(organization, raw: bytes, user=None, ip=None, filename=""):
    """Re-validate, create valid rows atomically (no invoices), log import and each subscription."""
    plan = build_plan(organization, raw)
    with transaction.atomic():
        for data in plan.valid:
            sub = Subscription.objects.create(
                organization=organization, customer=data["customer"], plan=data["plan"],
                start_date=data["start_date"], status=services._status(data["status"], organization))
            if data["next_billing_date"]:
                Subscription.objects.filter(pk=sub.pk).update(next_billing_date=data["next_billing_date"])
            ActivityLogService.log(
                org_id=organization.id, action=ActivityLog.Action.CREATED,
                entity_type=ActivityLog.EntityType.SUBSCRIPTION, entity_id=sub.id,
                user=user, ip_address=ip,
                metadata={"import": True, "client_name": data["customer"].name,
                          "plan": data["plan"].name, "status": data["status"]})
        ActivityLogService.log(
            org_id=organization.id, action=ActivityLog.Action.CREATED,
            entity_type=ActivityLog.EntityType.SUBSCRIPTION, entity_id=organization.id,
            user=user, ip_address=ip,
            metadata={"import_summary": True, "filename": filename[:100],
                      "actor": getattr(user, "username", ""), "imported": len(plan.valid), **plan.counts})
    return plan


def error_report_csv(plan: ImportPlan) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["line", "field", "error"])
    for e in plan.errors:
        w.writerow([e.line, e.field, _safe(e.message)])
    return "\ufeff" + out.getvalue()


def template_csv() -> str:
    return ("\ufeff" + ",".join(COLUMNS) +
            "\nbilling@acme.example,Pro Monthly,2026-01-15,active,2027-02-15\n")


def export_customers_csv(organization) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["name", "email", "phone", "vat_number", "language"])
    for c in Customer.objects.for_org(organization).order_by("id"):
        w.writerow([_safe(c.name), _safe(c.email or ""), _safe(c.phone or ""),
                    c.vat_number or "", c.language or ""])
    return "\ufeff" + out.getvalue()


def export_subscriptions_csv(organization) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(list(COLUMNS))
    qs = (Subscription.objects.for_org(organization).select_related("customer", "plan", "status")
          .order_by("id"))
    for s in qs:
        w.writerow([_safe(s.customer.email or ""), _safe(s.plan.name), s.start_date.isoformat(),
                    (s.status.name if s.status_id else "").lower().replace(" ", "_"),
                    s.next_billing_date.isoformat() if s.next_billing_date else ""])
    return "\ufeff" + out.getvalue()
