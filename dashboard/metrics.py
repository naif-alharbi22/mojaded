"""Dashboard KPIs: MRR, 30-day logo churn and overdue receivables.

Business rules live here; the view only renders the result.
"""
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import DecimalField, F, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from billing.models import CreditNote, Invoice, Payment
from subscriptions.models import Subscription

TWO = Decimal("0.01")
CHURN_WINDOW_DAYS = 30
UNPAID_STATUSES = ("pending", "overdue", "partially_paid")
# Months covered by one billing period of each cycle.
_CYCLE_MONTHS = {
    "weekly": Decimal(12) / Decimal(52),
    "monthly": Decimal(1),
    "quarterly": Decimal(3),
    "yearly": Decimal(12),
}


def _q(value):
    return Decimal(value).quantize(TWO, rounding=ROUND_HALF_UP)


def normalise_monthly(amount, cycle, duration=1):
    """``amount`` billed every ``duration`` periods of ``cycle`` -> per month."""
    months = _CYCLE_MONTHS.get((cycle or "monthly").lower(), Decimal(1)) * (duration or 1)
    return Decimal(amount or 0) / months


def compute_mrr(org):
    rows = Subscription.objects.for_org(org).filter(
        status__name__iexact="active"
    ).annotate(price=Coalesce("price_version__amount", "plan__amount")
    ).values_list("price", "plan__billing_cycle", "duration_months")
    return _q(sum((normalise_monthly(a, c, d) for a, c, d in rows), Decimal("0")))


def compute_logo_churn(org, now=None):
    """Customers lost in the last 30 days / customers active at window start.

    A customer is "lost" when one of their subscriptions was cancelled in the
    window and they hold no live (uncancelled) subscription afterwards.
    Returns (lost_count, base_count, percent or None).
    """
    now = now or timezone.now()
    start = now - timedelta(days=CHURN_WINDOW_DAYS)
    rows = list(Subscription.objects.for_org(org).values_list(
        "customer_id", "created_at", "cancelled_at"))
    base = {c for c, created, cancelled in rows
            if created < start and (cancelled is None or cancelled >= start)}
    live = {c for c, _created, cancelled in rows if cancelled is None}
    lost = {c for c, _created, cancelled in rows
            if cancelled is not None and start <= cancelled <= now
            and c in base and c not in live}
    pct = _q(Decimal(len(lost)) * 100 / len(base)) if base else None
    return len(lost), len(base), pct


def compute_overdue_ar(org, today=None):
    """Past-due invoices' outstanding balance (total - credit notes - payments), never below zero."""
    today = today or timezone.localdate()
    credited = CreditNote.objects.filter(invoice=OuterRef("pk")).order_by().values(
        "invoice").annotate(t=Sum("amount")).values("t")
    paid = Payment.objects.filter(invoice=OuterRef("pk")).order_by().values(
        "invoice").annotate(t=Sum("amount")).values("t")
    zero = Value(Decimal("0"))
    qs = Invoice.objects.for_org(org).filter(
        status__in=UNPAID_STATUSES, due_date__lt=today,
    ).annotate(
        net=Greatest(
            F("amount")
            - Coalesce(Subquery(credited, output_field=DecimalField()), zero)
            - Coalesce(Subquery(paid, output_field=DecimalField()), zero),
            Value(Decimal("0")), output_field=DecimalField(),
        )
    )
    total = qs.aggregate(t=Sum("net"))["t"] or Decimal("0")
    return _q(total)


def dashboard_metrics(org):
    lost, base, pct = compute_logo_churn(org)
    return {
        "mrr": compute_mrr(org),
        "churn_lost": lost, "churn_base": base, "churn_pct": pct,
        "overdue_ar": compute_overdue_ar(org),
    }
