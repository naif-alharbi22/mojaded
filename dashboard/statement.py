"""Customer statement of account.

A chronological ledger of one customer's invoices (+), credit notes (-) and
payments (-, reversals +) with opening, running and closing balance. Read-only:
nothing is ever created, edited or deleted. All queries are scoped to the
organization. Money is Decimal rounded to 2dp.

Credits and payments are clamped per invoice so an invoice never goes below
zero in the statement (an over-payment or over-credit contributes only up to
the invoice's outstanding amount). Entries before the range start are rolled
into the opening balance; entries after the range end are ignored.
"""
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.utils import timezone

from billing.models import CreditNote, Invoice, Payment

from .reports import _q, write_csv

ZERO = Decimal("0.00")
CSV_HEADER = ["date", "type", "reference", "description", "debit", "credit", "balance"]
KIND_ORDER = {"invoice": 0, "credit_note": 1, "payment": 2}


def parse_date(raw):
    try:
        return date.fromisoformat((raw or "").strip())
    except ValueError:
        return None


def resolve_range(date_from, date_to, today=None):
    """Default to the last 90 days; swap a reversed range."""
    today = today or timezone.localdate()
    end = date_to or today
    start = date_from or (end - timedelta(days=90))
    if start > end:
        start, end = end, start
    return start, end


def _local_date(dt):
    return timezone.localtime(dt).date() if timezone.is_aware(dt) else dt.date()


def _events(org, customer):
    invoices = list(
        Invoice.objects.filter(organization=org, subscription__customer=customer)
        .order_by("issue_date", "id")
    )
    ids = [i.id for i in invoices]
    ev = []
    for i in invoices:
        ev.append((i.issue_date, KIND_ORDER["invoice"], i.id, "invoice", i, None))
    for cn in CreditNote.objects.filter(organization=org, invoice_id__in=ids):
        ev.append((_local_date(cn.created_at), KIND_ORDER["credit_note"], cn.id,
                   "credit_note", cn.invoice, cn))
    for p in Payment.objects.filter(organization=org, invoice_id__in=ids):
        ev.append((_local_date(p.paid_at), KIND_ORDER["payment"], p.id, "payment", p.invoice, p))
    ev.sort(key=lambda e: (e[0], e[1], e[2]))
    return ev


def build_statement(org, customer, date_from=None, date_to=None, today=None):
    if customer.organization_id != org.id:
        raise ValueError("customer does not belong to organization")
    start, end = resolve_range(date_from, date_to, today)
    outstanding = {}       # invoice id -> amount still owed in the ledger
    paid_applied = {}      # invoice id -> payments applied (bounds reversals)
    balance = ZERO
    opening = ZERO
    rows = []
    for d, _order, _id, kind, inv, obj in _events(org, customer):
        if d > end:
            break
        debit = credit = ZERO
        if kind == "invoice":
            debit = _q(inv.amount)
            outstanding[inv.id] = debit
            ref, desc = inv.display_number, ""
        elif kind == "credit_note":
            credit = min(_q(obj.amount), outstanding.get(inv.id, ZERO))
            outstanding[inv.id] -= credit
            ref, desc = f"CN-{obj.number:06d}", inv.display_number
        else:
            amt = _q(obj.amount)
            if amt > 0:
                credit = min(amt, outstanding.get(inv.id, ZERO))
                paid_applied[inv.id] = paid_applied.get(inv.id, ZERO) + credit
                outstanding[inv.id] -= credit
            else:  # reversal puts back only what was applied
                back = min(-amt, paid_applied.get(inv.id, ZERO))
                paid_applied[inv.id] -= back
                outstanding[inv.id] += back
                debit = back
            ref, desc = obj.reference or f"PAY-{obj.id}", inv.display_number
        balance += debit - credit
        if d < start:
            opening = balance
            continue
        rows.append({"date": d, "type": kind, "reference": ref, "description": desc,
                     "debit": debit, "credit": credit, "balance": balance})
    return {
        "customer": customer, "date_from": start, "date_to": end,
        "currency": settings.PAYMENTS_CURRENCY, "opening_balance": opening,
        "rows": rows, "total_debit": sum((r["debit"] for r in rows), ZERO),
        "total_credit": sum((r["credit"] for r in rows), ZERO),
        "closing_balance": balance,
    }


def csv_rows(st):
    yield [st["date_from"].isoformat(), "opening_balance", "", "", "", "", st["opening_balance"]]
    for r in st["rows"]:
        yield [r["date"].isoformat(), r["type"], r["reference"], r["description"],
               r["debit"], r["credit"], r["balance"]]
    yield [st["date_to"].isoformat(), "closing_balance", "", "",
           st["total_debit"], st["total_credit"], st["closing_balance"]]


def write_statement_csv(response, st):
    return write_csv(response, CSV_HEADER, csv_rows(st))
