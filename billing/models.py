from django.db import models
from django.utils import timezone
from dateutil.relativedelta import relativedelta
from common.managers import TenantManager



class Invoice(models.Model):
    objects = TenantManager()
    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("paid", "Paid"),
        ("overdue", "Overdue"),
        ("cancelled", "Cancelled"),
    ]
    INVOICE_TYPE = [
    ("subscription", "Subscription"),
    ("manual", "Manual"),
    ("adjustment", "Adjustment"),
]

    organization = models.ForeignKey(
        "organizations.Organization",
        on_delete=models.CASCADE,
        related_name="invoices"
    )
    invoice_type = models.CharField(
        max_length=20,
        choices=INVOICE_TYPE,
        default="subscription"
    )


    subscription = models.ForeignKey(
        "subscriptions.Subscription",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="invoices"
    )

    number = models.PositiveIntegerField(null=True, blank=True, editable=False)

    # `amount` is the invoice grand total (VAT included); the dashboard sums it.
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    subtotal = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    discount_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    coupon_code = models.CharField(max_length=50, blank=True, default="")
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    tax_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    issue_date = models.DateField(default=timezone.now)
    due_date = models.DateField()

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="pending"
    )

    paid_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "number"], name="uniq_invoice_number_per_org"
            )
        ]

    def save(self, *args, **kwargs):
        if self.number is None:
            from billing.services import next_invoice_number
            self.number = next_invoice_number(self.organization_id)
        super().save(*args, **kwargs)

    @property
    def total(self):
        return self.amount

    @property
    def display_number(self):
        return f"INV-{self.number or self.pk:06d}"

    def mark_as_paid(self):
        from billing.services import mark_invoice_paid
        return mark_invoice_paid(self)


class InvoiceSequence(models.Model):
    """Per-organization invoice counter (gap-free apart from rolled-back writes)."""
    organization = models.OneToOneField(
        "organizations.Organization",
        on_delete=models.CASCADE,
        related_name="invoice_sequence",
    )
    last_number = models.PositiveIntegerField(default=0)


class InvoiceReminder(models.Model):
    """One row per dunning reminder sent; the unique key makes sends idempotent."""
    objects = TenantManager()
    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.CASCADE,
        related_name="invoice_reminders",
    )
    invoice = models.ForeignKey(
        Invoice, on_delete=models.CASCADE, related_name="reminders"
    )
    # Days relative to the due date (negative = before, 0 = on, positive = after).
    offset_days = models.IntegerField()
    recipient = models.EmailField()
    sent_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["invoice", "offset_days"], name="uniq_reminder_per_stage"
            )
        ]
