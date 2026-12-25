"""Invoice / credit-note CSV export for accountants. Read-only, org-scoped.

Amounts are exported as stored ``Decimal`` values (2 dp, never float). Credit
notes are negative and reference the original invoice number. Invoices are
selected by ``issue_date``; credit notes by the local date of ``created_at``.
"""
from datetime import date
from decimal import Decimal

import csv

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.utils import timezone

from billing.models import CreditNote, Invoice
from .reports import csv_safe

HEADER = ["number", "type", "date", "customer", "customer_vat_number", "net", "vat",
          "total", "currency", "status", "linked_invoice", "zatca_status"]
TYPES = ("invoice", "credit_note")
INVOICE_STATUSES = [s for s, _ in Invoice.STATUS_CHOICES]


def _date(raw):
    try:
        return date.fromisoformat((raw or "").strip())
    except ValueError:
        return None


def parse_filters(params):
    start, end = _date(params.get("start")), _date(params.get("end"))
    valid = not (start and end and start > end)
    if not valid:
        start = end = None
    doc_type = params.get("type", "")
    status = params.get("status", "")
    return {"start": start, "end": end, "type": doc_type if doc_type in TYPES else "",
            "status": status if status in INVOICE_STATUSES else "", "valid": valid}


def _customer(subscription):
    c = subscription.customer if subscription else None
    return (c.name, c.vat_number) if c else ("", "")


def _zatca(doc):
    try:
        sub = doc.zatca_document.submission
    except ObjectDoesNotExist:  # no ZATCA document / submission yet
        return ""
    return sub.status


def iter_rows(org, f):
    """Yield CSV rows (lists). Invoices first, then credit notes, by date/number."""
    if f["type"] != "credit_note":
        qs = Invoice.objects.filter(organization=org).select_related(
            "subscription__customer", "zatca_document__submission")
        if f["start"]:
            qs = qs.filter(issue_date__gte=f["start"])
        if f["end"]:
            qs = qs.filter(issue_date__lte=f["end"])
        if f["status"]:
            qs = qs.filter(status=f["status"])
        for i in qs.order_by("issue_date", "number", "id"):
            name, vat = _customer(i.subscription)
            yield [i.display_number, "invoice", i.issue_date, name, vat,
                   i.amount - i.tax_amount, i.tax_amount, i.amount,
                   settings.PAYMENTS_CURRENCY, i.status, "", _zatca(i)]
    if f["type"] != "invoice":
        qs = CreditNote.objects.filter(organization=org).select_related(
            "invoice__subscription__customer", "zatca_document__submission")
        if f["start"]:
            qs = qs.filter(created_at__date__gte=f["start"])
        if f["end"]:
            qs = qs.filter(created_at__date__lte=f["end"])
        if f["status"]:
            qs = qs.filter(invoice__status=f["status"])
        for n in qs.order_by("created_at", "number", "id"):
            name, vat = _customer(n.invoice.subscription)
            yield [n.display_number, "credit_note", timezone.localtime(n.created_at).date(),
                   name, vat, -n.subtotal, -n.tax_amount, -n.amount,
                   settings.PAYMENTS_CURRENCY, n.invoice.status, n.invoice.display_number,
                   _zatca(n)]




def _cell(v):
    # Decimals are numbers (credit notes are negative): never prefix them.
    if isinstance(v, Decimal):
        return format(v, "f")
    return csv_safe(v)


def write_csv(response, f, org):
    response.write("\ufeff")  # BOM so Excel reads UTF-8 (Arabic)
    w = csv.writer(response)
    w.writerow(HEADER)
    n = 0
    for row in iter_rows(org, f):
        w.writerow([_cell(v) for v in row])
        n += 1
    return n
