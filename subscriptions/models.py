from django.db import models
from django.forms import ValidationError
from organizations.models import Organization
from customers.models import Customer
from dateutil.relativedelta import relativedelta
from billing.models import Invoice
from django.utils import timezone
from common.managers import TenantManager, TenantQuerySet
from django.utils.translation import gettext as _


class Plan(models.Model):
    objects = TenantManager()
    BILLING_CYCLE_CHOICES = [
        ("monthly", "Monthly"),
        ("yearly", "Yearly"),
    ]

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="plans"
    )

    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2)

    billing_cycle = models.CharField(
        max_length=10,
        choices=BILLING_CYCLE_CHOICES,
    )
    trial_days = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name

    @property
    def current_price(self):
        """Latest price version (what new subscribers are charged)."""
        return self.price_versions.order_by("-version").first()

    def save(self, *args, **kwargs):
        # Every price change appends an immutable version; existing subscriptions
        # stay pinned to theirs until explicitly migrated.
        super().save(*args, **kwargs)
        latest = self.current_price
        if latest is None or latest.amount != self.amount:
            PlanPrice.objects.create(
                organization_id=self.organization_id, plan=self, amount=self.amount,
                version=(latest.version + 1) if latest else 1,
            )


class PlanPrice(models.Model):
    """One immutable price version of a plan."""
    objects = TenantManager()

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="plan_prices")
    plan = models.ForeignKey(Plan, on_delete=models.CASCADE, related_name="price_versions")
    version = models.PositiveIntegerField()
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["plan", "version"], name="uniq_plan_price_version"),
        ]
        ordering = ["-version"]

    def __str__(self):
        return f"{self.plan_id} v{self.version} {self.amount}"


class SubscriptionStatus(models.Model):
    name = models.CharField(max_length=20)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="subscription_statuses",
    )
    is_default = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "name"], name="uniq_status_name_per_org"
            ),
            # System-wide defaults (organization is NULL) are unique by name too.
            models.UniqueConstraint(
                fields=["name"], condition=models.Q(organization__isnull=True),
                name="uniq_system_status_name",
            ),
        ]

    def __str__(self):
        return self.name

class Subscription(models.Model):
    objects = TenantManager()

    
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="subscriptions"
    )

    customer = models.ForeignKey(
        Customer,
        on_delete=models.CASCADE,
        related_name="subscriptions"
    )
    # The plan is the single source of the billing cycle and the price.
    plan = models.ForeignKey(
        Plan,
        on_delete=models.PROTECT,
        related_name="subscriptions",
    )
    # Price version the subscriber is billed at (grandfathering).
    price_version = models.ForeignKey(
        "subscriptions.PlanPrice", null=True, blank=True, on_delete=models.PROTECT,
        related_name="subscriptions",
    )
    # Downgrade requested (e.g. from the customer portal), applied at the next renewal.
    pending_plan = models.ForeignKey(
        Plan, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )

    updated_at = models.DateTimeField(auto_now=True)

    start_date = models.DateField()
    next_billing_date = models.DateField(null=True, blank=True)

    status = models.ForeignKey(
        SubscriptionStatus,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    duration_months = models.PositiveIntegerField(default=1)


    created_at = models.DateTimeField(auto_now_add=True)

    note = models.TextField(blank=True, null=True)

    cancel_at_period_end = models.BooleanField(default=False)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancellation_reason = models.TextField(blank=True, default="")
    # Proration credit carried forward and applied to the next renewal invoice.
    credit_balance = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    trial_end = models.DateField(null=True, blank=True)
    # Pause: ``paused_at`` is the day billing stopped; ``resume_date`` the optional
    # automatic resume day; ``pause_at_period_end`` schedules the pause for the
    # next billing date.
    paused_at = models.DateField(null=True, blank=True)
    resume_date = models.DateField(null=True, blank=True)
    pause_at_period_end = models.BooleanField(default=False)
    # Part of the unused-time credit already issued as a credit note when pausing.
    pause_credited = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    coupon = models.ForeignKey(
        "subscriptions.Coupon", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="subscriptions",
    )
    # Invoices already discounted by the attached coupon (drives once/repeating).
    coupon_cycles_used = models.PositiveIntegerField(default=0)

    _SCHEDULE_FIELDS = ("start_date", "duration_months", "plan_id")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._schedule_snapshot = self._schedule_values()

    @property
    def subscription_type(self):
        return self.plan.billing_cycle if self.plan_id else "monthly"

    @property
    def amount(self):
        if not self.plan_id:
            return 0
        pv = self.price_version
        if pv is not None and pv.plan_id == self.plan_id:
            return pv.amount
        return self.plan.amount

    @property
    def end_date(self):
        """Real end of the subscription, or None while it is still running."""
        if self.cancelled_at:
            return timezone.localtime(self.cancelled_at).date()
        if self.cancel_at_period_end:
            return self.next_billing_date
        return None

    @property
    def status_badge_class(self):
        name = (self.status.name if self.status_id else "").strip().lower()
        return {
            "active": "badge-success",
            "trial": "badge-info",
            "pending": "badge-warning",
            "past_due": "badge-error",
            "cancelled": "badge-ghost",
            "expired": "badge-ghost",
            "paused": "badge-warning",
        }.get(name.replace(" ", "_"), "badge-ghost")

    def _schedule_values(self):
        return tuple(self.__dict__.get(f) for f in self._SCHEDULE_FIELDS)

    def save(self, *args, **kwargs):
        # Recompute only when the schedule inputs changed (or no date yet), so a
        # renewal that advances next_billing_date is not overwritten on save.
        schedule_changed = (
            self._state.adding
            or self.next_billing_date is None
            or self._schedule_values() != self._schedule_snapshot
        )
        if self.start_date and schedule_changed:

            duration = self.duration_months or 1

            if self.subscription_type == "monthly":
                self.next_billing_date = self.start_date + relativedelta(
                    months=duration
                )

            elif self.subscription_type == "yearly":
                self.next_billing_date = self.start_date + relativedelta(
                    years=duration
                )

        if self.plan_id and (
            self.price_version_id is None
            or self.price_version.plan_id != self.plan_id
        ):
            self.price_version = self.plan.current_price
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = {*kwargs["update_fields"], "price_version"}

        super().save(*args, **kwargs)
        self._schedule_snapshot = self._schedule_values()

    def clean(self):
        if self.duration_months <= 0:
            raise ValidationError("Duration must be greater than zero.")


    
    
    class Meta:
        indexes = [
            models.Index(fields=["organization", "status"]),
            models.Index(fields=["next_billing_date"]),
        ]



    @property
    def total_amount(self):
        total = self.amount or 0

        for sub_addon in self.subscription_addons.all():
            if sub_addon.addon.billing_type == "one_time":
                if not sub_addon.is_consumed:
                    total += sub_addon.amount
            else:
                total += sub_addon.amount

        return total



class AddOn(models.Model):
    objects = TenantManager()

    BILLING_TYPE_CHOICES = [
        ("monthly", "Monthly"),
        ("yearly", "Yearly"),
        ("one_time", "One Time"),
    ]

    organization = models.ForeignKey(
        "organizations.Organization",
        on_delete=models.CASCADE,
        related_name="addons"
    )

    name = models.CharField(max_length=255)
    amount = models.DecimalField(max_digits=10, decimal_places=2)

    billing_type = models.CharField(
        max_length=20,
        choices=BILLING_TYPE_CHOICES,
        default="monthly",
    )

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class SubscriptionAddOn(models.Model):
    subscription = models.ForeignKey(
        "Subscription",
        on_delete=models.CASCADE,
        related_name="subscription_addons"
    )

    addon = models.ForeignKey(
        AddOn,
        on_delete=models.CASCADE
    )

    amount = models.DecimalField(max_digits=10, decimal_places=2)

    is_consumed = models.BooleanField(default=False) 

    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.amount:
            self.amount = self.addon.amount
        super().save(*args, **kwargs)


class CouponDeleteError(Exception):
    """Coupons are deactivated, never deleted (they are referenced by invoices)."""


class CouponQuerySet(TenantQuerySet):
    def delete(self):
        raise CouponDeleteError("Coupons cannot be deleted; deactivate them instead")


class Coupon(models.Model):
    objects = models.Manager.from_queryset(CouponQuerySet)()

    PERCENT = "percent"
    FIXED = "fixed"
    TYPE_CHOICES = [(PERCENT, "Percent"), (FIXED, "Fixed amount")]

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="coupons"
    )
    code = models.CharField(max_length=50)
    discount_type = models.CharField(max_length=10, choices=TYPE_CHOICES, default=PERCENT)
    value = models.DecimalField(max_digits=10, decimal_places=2)
    valid_from = models.DateField(null=True, blank=True)
    valid_until = models.DateField(null=True, blank=True)
    max_redemptions = models.PositiveIntegerField(null=True, blank=True)
    times_redeemed = models.PositiveIntegerField(default=0)
    ONCE, REPEATING, FOREVER = "once", "repeating", "forever"
    DURATION_CHOICES = [(ONCE, "Once"), (REPEATING, "Repeating"), (FOREVER, "Forever")]
    duration = models.CharField(max_length=10, choices=DURATION_CHOICES, default=ONCE)
    duration_cycles = models.PositiveIntegerField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["organization", "code"], name="uniq_coupon_code_per_org")
        ]

    def save(self, *args, **kwargs):
        self.code = (self.code or "").strip().upper()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.code

    def delete(self, *args, **kwargs):
        raise CouponDeleteError("Coupons cannot be deleted; deactivate them instead")

    @property
    def max_cycles(self):
        """Number of invoices the discount applies to (None = unlimited)."""
        if self.duration == self.FOREVER:
            return None
        return 1 if self.duration == self.ONCE else (self.duration_cycles or 1)

    def covers_cycle(self, cycles_used):
        return self.max_cycles is None or cycles_used < self.max_cycles

    def discount_for(self, subtotal):
        """Discount on ``subtotal``; never more than the subtotal itself."""
        from decimal import ROUND_HALF_UP, Decimal
        subtotal = Decimal(subtotal)
        if self.discount_type == self.PERCENT:
            amount = subtotal * self.value / Decimal(100)
        else:
            amount = self.value
        amount = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return max(min(amount, subtotal), Decimal("0"))


class MeteredItem(models.Model):
    """A usage-priced line on a plan: ``(used - included_units) x unit_price`` per period."""
    objects = TenantManager()

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="metered_items")
    plan = models.ForeignKey(Plan, on_delete=models.CASCADE, related_name="metered_items")
    name = models.CharField(max_length=100)
    unit_price = models.DecimalField(max_digits=12, decimal_places=4)
    included_units = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["plan", "name"], name="uniq_metered_item_per_plan"),
            models.CheckConstraint(condition=models.Q(unit_price__gte=0), name="metered_price_nonneg"),
            models.CheckConstraint(condition=models.Q(included_units__gte=0), name="metered_included_nonneg"),
        ]

    def __str__(self):
        return self.name


class UsageImmutableError(Exception):
    """Usage that was invoiced (or any usage) is never altered or deleted."""


class UsageRecord(models.Model):
    """One reported quantity of usage. Append-only; ``invoice`` is set once billed."""
    objects = TenantManager()

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="usage_records")
    subscription = models.ForeignKey(
        Subscription, on_delete=models.CASCADE, related_name="usage_records")
    item = models.ForeignKey(MeteredItem, on_delete=models.PROTECT, related_name="usage_records")
    quantity = models.DecimalField(max_digits=14, decimal_places=3)
    occurred_at = models.DateTimeField(default=timezone.now)
    idempotency_key = models.CharField(max_length=100)
    source = models.CharField(max_length=10, default="ui")
    created_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    invoice = models.ForeignKey(
        Invoice, null=True, blank=True, on_delete=models.PROTECT, related_name="usage_records")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"], name="uniq_usage_key_per_org"),
            models.CheckConstraint(condition=models.Q(quantity__gt=0), name="usage_quantity_positive"),
        ]
        indexes = [models.Index(fields=["subscription", "invoice", "occurred_at"])]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise UsageImmutableError("Usage records cannot be modified")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise UsageImmutableError("Usage records cannot be deleted")
