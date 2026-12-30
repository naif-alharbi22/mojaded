"""Bulk CSV import of customers (MOJ-143).

Business rules live here; the view only handles upload/preview/confirm/download.
Valid rows are created in a single transaction. Invalid and duplicate rows are skipped and
reported per row (line, field, message), so a bad row can never corrupt or half-save a record.
"""
import csv
import io
import uuid
from dataclasses import dataclass, field

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils.translation import gettext as _

from activity.models import ActivityLog
from activity.services import ActivityLogService
from common.validators import validate_saudi_vat
from customers.models import Customer

MAX_BYTES = 1024 * 1024  # 1 MB
MAX_ROWS = 1000
COLUMNS = ("name", "email", "phone", "vat_number", "language")
ALIASES = {"vat": "vat_number", "vat_no": "vat_number", "lang": "language", "mobile": "phone"}
LANGUAGES = {"", "ar", "en"}


class ImportFileError(Exception):
    """File-level problem (size, encoding, headers, row limit). Message is translated."""


@dataclass
class RowError:
    line: int
    field: str
    message: str


@dataclass
class ImportPlan:
    valid: list = field(default_factory=list)       # cleaned dicts ready to create
    errors: list = field(default_factory=list)      # RowError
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
    headers = [(h or "").strip().lower() for h in (reader.fieldnames or [])]
    headers = [ALIASES.get(h, h) for h in headers]
    if "name" not in headers:
        raise ImportFileError(_("The file must have a header row with at least a “name” column."))
    reader.fieldnames = headers
    rows = []
    for row in reader:
        if len(rows) >= MAX_ROWS:
            raise ImportFileError(_("Too many rows (maximum %(n)d per import).") % {"n": MAX_ROWS})
        rows.append({k: (v or "").strip() for k, v in row.items() if k in COLUMNS})
    if not rows:
        raise ImportFileError(_("The file has no data rows."))
    return rows


def build_plan(organization, raw: bytes) -> ImportPlan:
    """Validate everything without writing (dry run)."""
    rows = _read(raw)
    plan = ImportPlan(total=len(rows))
    seen = set(
        e.lower() for e in
        Customer.objects.for_org(organization).exclude(email__isnull=True).exclude(email="")
        .values_list("email", flat=True)
    )
    for idx, row in enumerate(rows):
        line = idx + 2  # header is line 1
        errs = []
        name, email = row.get("name", ""), row.get("email", "")
        phone, vat = row.get("phone", ""), row.get("vat_number", "")
        lang = row.get("language", "").lower()
        if not name:
            errs.append(RowError(line, "name", _("Name is required")))
        elif len(name) > 255:
            errs.append(RowError(line, "name", _("Name is too long (255 characters maximum)")))
        if email:
            try:
                validate_email(email)
            except ValidationError:
                errs.append(RowError(line, "email", _("Enter a valid email address")))
        if len(phone) > 20:
            errs.append(RowError(line, "phone", _("Phone number is too long (20 characters maximum)")))
        if vat:
            try:
                validate_saudi_vat(vat)
            except ValidationError as exc:
                errs.append(RowError(line, "vat_number", exc.messages[0]))
        if lang not in LANGUAGES:
            errs.append(RowError(line, "language", _("Language must be ar, en or empty")))
        if errs:
            plan.invalid_rows += 1
            plan.errors.extend(errs)
            continue
        if email:
            if email.lower() in seen:
                plan.duplicates += 1
                plan.errors.append(RowError(line, "email", _("Duplicate email: a customer with this email already exists")))
                continue
            seen.add(email.lower())
        plan.valid.append({"name": name, "email": email or None, "phone": phone or None,
                           "vat_number": vat, "language": lang})
    return plan


def apply_plan(organization, raw: bytes, user=None, ip=None, filename=""):
    """Re-validate against current data, create valid rows atomically, log the import."""
    plan = build_plan(organization, raw)
    with transaction.atomic():
        Customer.objects.bulk_create(
            [Customer(organization=organization, **data) for data in plan.valid]
        )
        ActivityLogService.log(
            org_id=organization.id,
            action=ActivityLog.Action.CREATED,
            entity_type=ActivityLog.EntityType.CLIENT,
            entity_id=uuid.uuid4(),
            user=user, ip_address=ip,
            metadata={"import": True, "filename": filename[:100], "actor": getattr(user, "username", ""),
                      "imported": len(plan.valid), **plan.counts},
        )
    return plan


def _safe(value):
    """Neutralise spreadsheet formula injection in the downloadable report."""
    value = str(value)
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def error_report_csv(plan: ImportPlan) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["line", "field", "error"])
    for e in plan.errors:
        w.writerow([e.line, e.field, _safe(e.message)])
    return "\ufeff" + out.getvalue()


def template_csv() -> str:
    return "\ufeff" + ",".join(COLUMNS) + "\nAcme Co,billing@acme.example,0551234567,300000000000003,en\n"
