"""VAT summary report by period.

Output VAT comes from invoices by ``issue_date``; credit notes are subtracted
in the period of their own issue date (``created_at`` local date). Both are
grouped by VAT rate. Invoices carry no draft/void state: an invoice only
becomes ``cancelled``/``credited`` through a credit note, so every invoice is
reported and the credit note offsets it in its own period. Read-only.
"""
import calendar
from collections import OrderedDict
from datetime import date
from decimal import Decimal

from django.conf import settings
from django.utils import timezone

from billing.models import CreditNote, Invoice

from .reports import write_csv

ZERO = Decimal("0.00")
CSV_HEADER = ["currency", "vat_rate", "invoice_taxable", "invoice_vat",
              "credit_note_taxable", "credit_note_vat", "net_taxable", "net_vat"]


def _q(v):
    return Decimal(v).quantize(Decimal("0.01"))


def _date(raw):
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def resolve_period(params, today=None):
    """Return (kind, start, end) inclusive. Falls back to the current month."""
    return resolve_period_checked(params, today)[:3]


def resolve_period_checked(params, today=None):
    """Like resolve_period but returns (kind, start, end, valid).

    ``valid`` is False only when the caller supplied a period that could not
    be parsed and the current month was used instead.
    """
    today = today or timezone.localdate()
    kind = params.get("period", "month")
    value = params.get("value", "")
    try:
        if kind == "quarter":
            if not value and params.get("year") and params.get("quarter"):
                value = "%s-Q%s" % (params["year"], params["quarter"])
            y, q = value.split("-Q")
            y, q = int(y), int(q)
            if not 1 <= q <= 4 or not 1 <= y <= 9998:
                raise ValueError
            m = 3 * (q - 1) + 1
            return "quarter", date(y, m, 1), date(y, m + 2, calendar.monthrange(y, m + 2)[1]), True
        if kind == "custom":
            s, e = _date(params.get("start")), _date(params.get("end"))
            if s and e and s <= e:
                return "custom", s, e, True
            raise ValueError
        if kind == "month" and value:
            y, m = (int(x) for x in value.split("-"))
            return "month", date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1]), True
    except (ValueError, TypeError):
        pass
    supplied = "period" in params and not (kind == "month" and not value)
    return "month", today.replace(day=1), today.replace(
        day=calendar.monthrange(today.year, today.month)[1]), not supplied


def _blank():
    return {"inv_taxable": ZERO, "inv_vat": ZERO, "cn_taxable": ZERO, "cn_vat": ZERO}


def build_vat_summary(org, start, end):
    rows = OrderedDict()
    totals = _blank()

    def add(rate, key_t, key_v, taxable, vat):
        r = rows.setdefault(_q(rate), _blank())
        r[key_t] += taxable
        r[key_v] += vat
        totals[key_t] += taxable
        totals[key_v] += vat

    invoices = Invoice.objects.filter(
        organization=org, issue_date__gte=start, issue_date__lte=end
    ).values_list("vat_rate", "amount", "tax_amount")
    for rate, amount, tax in invoices:
        add(rate, "inv_taxable", "inv_vat", _q(amount - tax), _q(tax))
    # credit notes: created_at is a datetime; compare on the local date
    for rate, sub, tax in CreditNote.objects.filter(
        organization=org, created_at__date__gte=start, created_at__date__lte=end
    ).values_list("vat_rate", "subtotal", "tax_amount"):
        add(rate, "cn_taxable", "cn_vat", _q(sub), _q(tax))

    def finish(d):
        d["net_taxable"] = d["inv_taxable"] - d["cn_taxable"]
        d["net_vat"] = d["inv_vat"] - d["cn_vat"]
        return d

    out = [dict(rate=r, **finish(v)) for r, v in sorted(rows.items())]
    return {"start": start, "end": end, "currency": settings.PAYMENTS_CURRENCY,
            "rows": out, "totals": finish(totals)}


def csv_rows(report):
    cur = report["currency"]
    keys = ["inv_taxable", "inv_vat", "cn_taxable", "cn_vat", "net_taxable", "net_vat"]
    for r in report["rows"]:
        yield [cur, r["rate"], *[r[k] for k in keys]]
    yield [cur, "TOTAL", *[report["totals"][k] for k in keys]]


def write_vat_csv(response, report):
    return write_csv(response, CSV_HEADER, csv_rows(report))
