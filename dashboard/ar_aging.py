"""Accounts-receivable aging report.

Open invoices (pending / partially paid / overdue) are bucketed by whole days
past their due date. The amount is the outstanding balance, i.e. invoice total
minus credit notes minus net payments (``Invoice.balance``). Invoices that are
paid, cancelled or credited, or whose balance is zero, are excluded. The
report only reads; it never mutates invoices. One table per currency.
"""
from collections import OrderedDict
from datetime import date
from decimal import Decimal

from django.conf import settings
from django.utils import timezone

from billing.models import Invoice

from .reports import _q, write_csv

OPEN_STATUSES = ("pending", "partially_paid", "overdue")
BUCKETS = ("current", "1_30", "31_60", "61_90", "90_plus")
CSV_HEADER = ["currency", "customer", *BUCKETS, "total"]
ZERO = Decimal("0.00")


def bucket_for(days_past_due):
    if days_past_due <= 0:
        return "current"
    if days_past_due <= 30:
        return "1_30"
    if days_past_due <= 60:
        return "31_60"
    if days_past_due <= 90:
        return "61_90"
    return "90_plus"


def currency_of(invoice):
    # Invoices carry no currency field yet (single-currency platform).
    return settings.PAYMENTS_CURRENCY


def parse_as_of(raw):
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def _blank():
    return {b: ZERO for b in BUCKETS}


def build_ar_aging(org, as_of=None):
    as_of = as_of or timezone.localdate()
    invoices = (
        Invoice.objects.filter(organization=org, status__in=OPEN_STATUSES)
        .select_related("subscription__customer")
        .order_by("due_date", "id")
    )
    tables = OrderedDict()
    for inv in invoices:
        balance = inv.balance
        if balance <= 0:
            continue
        cur = currency_of(inv)
        t = tables.setdefault(cur, {"currency": cur, "rows": OrderedDict(), "totals": _blank()})
        cust = inv.subscription.customer if inv.subscription_id and inv.subscription.customer_id else None
        key = cust.id if cust else None
        row = t["rows"].setdefault(
            key, {"customer": cust.name if cust else "", "buckets": _blank(), "total": ZERO})
        b = bucket_for((as_of - inv.due_date).days)
        amt = _q(balance)
        row["buckets"][b] += amt
        row["total"] += amt
        t["totals"][b] += amt
    out = []
    for cur in sorted(tables):
        t = tables[cur]
        rows = sorted(t["rows"].values(), key=lambda r: (r["customer"].lower(), r["customer"]))
        out.append({
            "currency": cur, "rows": rows, "totals": t["totals"],
            "total": sum(t["totals"].values(), ZERO),
        })
    return {"as_of": as_of, "buckets": BUCKETS, "tables": out}


def csv_rows(report):
    for t in report["tables"]:
        for r in t["rows"]:
            yield [t["currency"], r["customer"], *[r["buckets"][b] for b in BUCKETS], r["total"]]
        yield [t["currency"], "TOTAL", *[t["totals"][b] for b in BUCKETS], t["total"]]


def write_ar_csv(response, report):
    return write_csv(response, CSV_HEADER, csv_rows(report))
