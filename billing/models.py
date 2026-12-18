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

    # `amount` is the invoice grand total (VAT included); the dashboard sums it.
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    subtotal = models.DecimalField(max_digits=10, decimal_places=2, default=0)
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

    @property
    def total(self):
        return self.amount

    @property
    def display_number(self):
        return f"INV-{self.pk:06d}"

    def mark_as_paid(self):
        self.status = "paid"
        self.paid_at = timezone.now()
        self.save()

        subscription = self.subscription
        subscription.status = "active"

        if subscription.plan.billing_cycle == "monthly":
            subscription.next_billing_date += relativedelta(months=1)
        elif subscription.plan.billing_cycle == "yearly":
            subscription.next_billing_date += relativedelta(years=1)

        subscription.save()
