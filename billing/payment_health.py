"""Payment-health banner state for the customer portal (MOJ-127).

One pure service the view calls: warning for a default card expiring within 30 days,
danger for 7 days / already expired / a failed payment on an open invoice. Every query
is scoped to the customer's organization. Only brand/last4/expiry are exposed.
"""
from billing.card_expiry import due_threshold, expiry_date
from billing.cards import CHARGEABLE, default_method
from billing.models import PaymentAttempt
from django.utils import timezone


def _failed_attempt(customer):
    """Latest attempt on an open invoice of this customer, if it failed (a later success clears it)."""
    attempt = (PaymentAttempt.objects.filter(
        organization_id=customer.organization_id, invoice__subscription__customer=customer,
        invoice__organization_id=customer.organization_id, invoice__status__in=CHARGEABLE)
        .select_related("invoice").order_by("-id").first())
    if attempt and attempt.status == "failed" and attempt.invoice.balance > 0:
        return attempt
    return None


def payment_health(customer, today=None):
    """Return ``{level, reason, key, days_left, card}`` or ``None`` when nothing needs attention.

    ``key`` changes with each new failure / threshold so a dismissal only hides that event.
    """
    today = today or timezone.localdate()
    failed = _failed_attempt(customer)
    card = default_method(customer)
    days_left = (expiry_date(card) - today).days if card else None
    if failed is not None:
        return {"level": "danger", "reason": "failed", "card": card, "days_left": days_left,
                "key": f"failed-{failed.pk}"}
    if card is None:
        return None
    if days_left < 0:
        return {"level": "danger", "reason": "expired", "card": card, "days_left": days_left,
                "key": f"expired-{card.pk}"}
    threshold = due_threshold(card, today)
    if threshold is None:
        return None
    return {"level": "danger" if threshold == 7 else "warning", "reason": "expiring", "card": card,
            "days_left": days_left, "key": f"expiring-{card.pk}-{threshold}"}
