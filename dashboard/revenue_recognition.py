"""Deferred revenue and revenue recognition report (ASC 606 / IFRS 15 style).

Read-only: nothing here writes to an invoice or credit note.

Rules
* Amounts are net of VAT (``amount - tax_amount``) in the organization's single
  billing currency (``settings.PAYMENTS_CURRENCY``).
* An invoice is recognised straight-line over its service period
  (``Invoice.service_start``..``service_end``, inclusive). Each month receives
  ``net x service days in month / service days`` rounded to cents; the last month
  takes the remainder so the schedule always sums to the invoice net exactly.
  Legacy invoices without a period fall back to the subscription cycle starting
  at the due date; manual invoices with no period are recognised on the issue date.
* A credit note (net of VAT, capped so credits never exceed the invoice) first
  reverses the *unrecognised* part of the schedule (service days after the credit
  date), proportionally across the remaining months. Any excess over the unrecognised
  amount is reversed as negative revenue in the credit note's month. Earlier months
  are never restated.
* Billed = invoice net in the issue month; credited = credit-note net in the credit
  month. ``closing deferred = opening + billed - credited - recognised``.
"""
import calendar
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.utils import timezone

from billing.models import CreditNote, Invoice

from .reports import write_csv

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
MAX_MONTHS = 60
CSV_HEADER = ["currency", "month", "opening_deferred", "billed", "credited",
              "recognised", "closing_deferred"]


def _q(v):
    return Decimal(v).quantize(CENT, rounding=ROUND_HALF_UP)


def _first(d):
    return d.replace(day=1)


def _month_end(d):
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def allocate(total, weights):
    """Split ``total`` across ``weights``; the last non-zero weight gets the remainder."""
    total = _q(total)
    wsum = sum(weights)
    out = [ZERO] * len(weights)
    if not wsum or total == 0:
        return out
    last = max(i for i, w in enumerate(weights) if w)
    running = ZERO
    for i, w in enumerate(weights):
        if i == last:
            out[i] = total - running
        elif w:
            out[i] = _q(total * w / wsum)
            running += out[i]
    return out


def invoice_net(inv):
    return _q(inv.amount - inv.tax_amount)


def service_period(inv):
    """(start, end) inclusive; a single day when the invoice has no service period."""
    start, end = inv.service_start, inv.service_end
    if start and end and end >= start:
        return start, end
    issue = inv.issue_date
    issue = issue.date() if hasattr(issue, "date") else issue
    sub = inv.subscription
    if inv.invoice_type == "subscription" and sub is not None and sub.plan_id:
        cycle = sub.plan.billing_cycle
        step = {"monthly": relativedelta(months=1),
                "yearly": relativedelta(years=1)}.get(cycle)
        if step is not None:
            start = inv.due_date
            return start, start + step - timedelta(days=1)
    return issue, issue


def _month_days(start, end):
    """[(first-of-month, service days in that month)] for start..end inclusive."""
    out, cur = [], _first(start)
    while cur <= end:
        lo, hi = max(start, cur), min(end, _month_end(cur))
        out.append((cur, (hi - lo).days + 1))
        cur += relativedelta(months=1)
    return out


def invoice_schedule(inv):
    """({month: recognised amount}, {month: service days}) for one invoice."""
    start, end = service_period(inv)
    md = _month_days(start, end)
    amounts = allocate(invoice_net(inv), [d for _, d in md])
    return ({m: a for (m, _), a in zip(md, amounts)}, {m: d for m, d in md}, start, end)


def _apply_credit(sched, days, start, end, credit_date, net):
    """Reverse ``net`` on ``sched`` per the module rules; returns the excess (negative revenue)."""
    cm = _first(credit_date)
    fut = {}
    for m, amt in sched.items():
        svc = days[m]
        if m > cm:
            fut_days = svc
        elif m == cm:
            lo = max(start, credit_date + timedelta(days=1))
            hi = min(end, _month_end(m))
            fut_days = max((hi - lo).days + 1, 0)
        else:
            fut_days = 0
        fut[m] = _q(amt * fut_days / svc) if svc else ZERO
    months = sorted(fut)
    avail = sum(fut.values())
    take = min(net, avail)
    cuts = allocate(take, [fut[m] for m in months])
    done = ZERO
    for m, cut in zip(months, cuts):
        cut = min(cut, fut[m])
        sched[m] -= cut
        done += cut
    return net - done


def build_schedules(org, end_month):
    """Per-month recognised/billed/credited dicts for every invoice issued up to ``end_month``."""
    horizon = _month_end(end_month)
    invoices = (Invoice.objects.filter(organization=org, issue_date__lte=horizon)
                .select_related("subscription__plan").order_by("issue_date", "id"))
    notes = {}
    for cn in (CreditNote.objects.filter(organization=org).order_by("created_at", "id")):
        notes.setdefault(cn.invoice_id, []).append(cn)
    rec, billed, credited = {}, {}, {}

    def add(d, m, v):
        d[m] = d.get(m, ZERO) + v

    for inv in invoices:
        net = invoice_net(inv)
        issue = inv.issue_date.date() if hasattr(inv.issue_date, "date") else inv.issue_date
        add(billed, _first(issue), net)
        sched, days, start, end = invoice_schedule(inv)
        remaining = net
        for cn in notes.get(inv.id, []):
            cnet = min(_q(cn.amount - cn.tax_amount), remaining)  # never exceed the invoice
            if cnet <= 0:
                continue
            remaining -= cnet
            cdate = timezone.localtime(cn.created_at).date()
            excess = _apply_credit(sched, days, start, end, cdate, cnet)
            add(credited, _first(cdate), cnet)
            if excess:
                add(sched, _first(cdate), -excess)
        for m, v in sched.items():
            add(rec, m, v)
    return rec, billed, credited


def parse_month(value):
    try:
        y, m = str(value).split("-")
        return date(int(y), int(m), 1)
    except (ValueError, TypeError):
        return None


def build_report(org, start=None, end=None, today=None):
    today = today or timezone.localdate()
    cur = _first(today)
    start = start or cur - relativedelta(months=5)
    end = end or cur + relativedelta(months=12)
    if end < start:
        start, end = end, start
    if (end.year - start.year) * 12 + end.month - start.month + 1 > MAX_MONTHS:
        end = start + relativedelta(months=MAX_MONTHS - 1)
    rec, billed, credited = build_schedules(org, end)
    keys = [k for d in (rec, billed, credited) for k in d]
    first = min(keys + [start])
    deferred, m, rows = ZERO, first, []
    totals = {"billed": ZERO, "credited": ZERO, "recognised": ZERO}
    while m <= end:
        b, c, r = billed.get(m, ZERO), credited.get(m, ZERO), rec.get(m, ZERO)
        opening = deferred
        deferred = opening + b - c - r
        if m >= start:
            rows.append({"month": m.strftime("%Y-%m"), "opening": opening, "billed": b,
                         "credited": c, "recognised": r, "closing": deferred})
            totals["billed"] += b
            totals["credited"] += c
            totals["recognised"] += r
        m += relativedelta(months=1)
    return {"currency": settings.PAYMENTS_CURRENCY, "start": start, "end": end,
            "rows": rows, "totals": totals}


def csv_rows(report):
    cur = report["currency"]
    for r in report["rows"]:
        yield [cur, r["month"], r["opening"], r["billed"], r["credited"],
               r["recognised"], r["closing"]]


def write_csv_report(response, report):
    return write_csv(response, CSV_HEADER, csv_rows(report))
