from decimal import Decimal

from django.db import models
from django.utils.translation import gettext_lazy as _
from django.utils import timezone
from dateutil.relativedelta import relativedelta
from common.managers import TenantManager, TenantQuerySet


class ImmutableRecordError(Exception):
    """Raised on any attempt to delete an invoice or credit note."""


class ProtectedQuerySet(TenantQuerySet):
    def delete(self):
        raise ImmutableRecordError("Invoices and credit notes can never be deleted")

    def update(self, **kwargs):
        # Bulk updates bypass save() and the audit trail; use the services instead.
        raise ImmutableRecordError("Use billing services to change invoices/credit notes")


class ProtectedManager(models.Manager.from_queryset(ProtectedQuerySet)):
    pass



class Invoice(models.Model):
    objects = ProtectedManager()
    STATUS_CHOICES = [
        ("pending", _("Pending")),
        ("partially_paid", _("Partially paid")),
        ("paid", _("Paid")),
        ("overdue", _("Overdue")),
        ("cancelled", _("Cancelled")),  # unpaid invoice fully credited
        ("credited", _("Credited")),    # paid invoice fully credited
    ]
    INVOICE_TYPE = [
    ("subscription", "Subscription"),
    ("manual", "Manual"),
    ("adjustment", "Adjustment"),
]

    organization = models.ForeignKey(
        "organizations.Organization",
        on_delete=models.PROTECT,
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
    # Part of ``subtotal`` that is metered usage (see InvoiceUsageLine).
    usage_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    coupon_code = models.CharField(max_length=50, blank=True, default="")
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    tax_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    vat_treatment = models.CharField(
        max_length=12, default="standard",
        choices=[("standard", "Standard rate"), ("zero_rated", "Zero-rated"), ("exempt", "Exempt")],
    )
    vat_exemption_reason = models.CharField(max_length=255, blank=True, default="")

    issue_date = models.DateField(default=timezone.now)
    due_date = models.DateField()
    # Service period covered by the invoice (inclusive), used by the revenue
    # recognition report. Null on legacy rows: the report then derives it.
    service_start = models.DateField(null=True, blank=True)
    service_end = models.DateField(null=True, blank=True)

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

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("Invoices can never be deleted; issue a credit note instead")

    @property
    def fixed_charges(self):
        """Plan/add-on charges before discount (usage lines are listed separately)."""
        return self.subtotal + self.discount_amount - self.usage_amount

    @property
    def credited_amount(self):
        from django.db.models import Sum
        if not self.pk:
            return Decimal("0.00")
        return self.credit_notes.aggregate(t=Sum("amount"))["t"] or Decimal("0.00")

    @property
    def remaining_amount(self):
        return self.amount - self.credited_amount

    @property
    def amount_paid(self):
        """Net payments received (payments minus reversals), derived from the ledger."""
        from django.db.models import Sum
        if not self.pk:
            return Decimal("0.00")
        total = self.payments.aggregate(t=Sum("amount"))["t"] or Decimal("0")
        return Decimal(total).quantize(Decimal("0.01"))

    @property
    def balance(self):
        """Still owed: total - credit notes - net payments, never below zero."""
        return max(self.remaining_amount - self.amount_paid, Decimal("0.00"))

    @property
    def total(self):
        return self.amount

    @property
    def display_number(self):
        return f"INV-{self.number or self.pk:06d}"

    def mark_as_paid(self):
        from billing.services import mark_invoice_paid
        return mark_invoice_paid(self)


class InvoiceUsageLine(models.Model):
    """Metered-usage line of an invoice: (used - included) x unit price, frozen at issue."""
    objects = TenantManager()

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.CASCADE, related_name="+")
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="usage_lines")
    item_name = models.CharField(max_length=100)
    units_used = models.DecimalField(max_digits=14, decimal_places=3)
    included_units = models.DecimalField(max_digits=14, decimal_places=3)
    billable_units = models.DecimalField(max_digits=14, decimal_places=3)
    unit_price = models.DecimalField(max_digits=12, decimal_places=4)
    subtotal = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        ordering = ["id"]

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("Invoice lines can never be deleted")


class Payment(models.Model):
    """Append-only payment ledger row. A wrong payment is corrected by a reversing entry
    (negative amount, ``reverses`` -> the original); rows are never edited or deleted.
    Money is in the invoice's currency (the platform is single-currency)."""
    objects = ProtectedManager()

    METHOD_CHOICES = [
        ("bank_transfer", "Bank transfer"),
        ("cash", "Cash"),
        ("card", "Card"),
        ("cheque", "Cheque"),
        ("other", "Other"),
    ]

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.PROTECT, related_name="payments"
    )
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="payments")
    # Positive for a payment, negative for a reversal.
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    method = models.CharField(max_length=20, choices=METHOD_CHOICES, default="bank_transfer")
    reference = models.CharField(max_length=100, blank=True, default="")
    reverses = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="reversal"
    )
    note = models.CharField(max_length=255, blank=True, default="")
    paid_at = models.DateTimeField(default=timezone.now)
    created_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-paid_at", "-id"]
        constraints = [
            models.CheckConstraint(condition=~models.Q(amount=0), name="payment_amount_nonzero"),
        ]

    @property
    def is_reversal(self):
        return self.reverses_id is not None

    def save(self, *args, **kwargs):
        if self.pk:
            raise ImmutableRecordError("Payments are immutable; post a reversing entry")
        if self.invoice_id and self.organization_id != self.invoice.organization_id:
            raise ValueError("Payment must belong to the invoice's organization")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("Payments can never be deleted; post a reversing entry")


class InvoiceSequence(models.Model):
    """Per-organization invoice counter (gap-free apart from rolled-back writes)."""
    organization = models.OneToOneField(
        "organizations.Organization",
        on_delete=models.CASCADE,
        related_name="invoice_sequence",
    )
    last_number = models.PositiveIntegerField(default=0)


class CreditNote(models.Model):
    """Immutable accounting document reducing an invoice (full or partial)."""
    objects = ProtectedManager()

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.PROTECT, related_name="credit_notes"
    )
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="credit_notes")
    number = models.PositiveIntegerField(editable=False)
    reason = models.TextField()
    # `amount` is the gross credit (VAT included); subtotal + tax_amount == amount.
    subtotal = models.DecimalField(max_digits=10, decimal_places=2)
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    tax_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    created_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "number"], name="uniq_credit_note_number_per_org"
            ),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="credit_note_amount_positive"),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ImmutableRecordError("Credit notes are immutable")
        if self.invoice_id and self.organization_id != self.invoice.organization_id:
            raise ValueError("Credit note must belong to the invoice's organization")
        if self.number is None:
            from billing.services import next_credit_note_number
            self.number = next_credit_note_number(self.organization_id)
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("Credit notes can never be deleted")

    @property
    def display_number(self):
        return f"CN-{self.number:06d}"


class CreditNoteSequence(models.Model):
    """Per-organization credit note counter (own gapless sequence)."""
    organization = models.OneToOneField(
        "organizations.Organization", on_delete=models.CASCADE, related_name="credit_note_sequence",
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


class DunningSettings(models.Model):
    """Per-organization dunning configuration (one row per tenant)."""
    DEFAULT_SCHEDULE = "-3,1,7,14"
    MAX_OFFSET = 365

    objects = TenantManager()
    organization = models.OneToOneField(
        "organizations.Organization", on_delete=models.CASCADE, related_name="dunning_settings",
    )
    enabled = models.BooleanField(default=True)
    # Comma-separated day offsets from the due date (negative = before).
    schedule = models.CharField(max_length=100, default=DEFAULT_SCHEDULE)
    max_attempts = models.PositiveSmallIntegerField(default=4)

    # Failed-payment retries (MOJ-96): days after the due date on which a fresh
    # payment attempt is started and the customer is notified.
    DEFAULT_RETRY_SCHEDULE = "1,3,5,7"
    FINAL_UNPAID, FINAL_CANCELLED = "unpaid", "cancelled"
    FINAL_CHOICES = [(FINAL_UNPAID, "Unpaid"), (FINAL_CANCELLED, "Cancelled")]
    retry_enabled = models.BooleanField(default=True)
    retry_schedule = models.CharField(max_length=100, default=DEFAULT_RETRY_SCHEDULE)
    grace_days = models.PositiveSmallIntegerField(default=2)
    final_action = models.CharField(max_length=10, choices=FINAL_CHOICES, default=FINAL_UNPAID)

    def retry_offsets(self):
        offsets = self.parse_schedule(self.retry_schedule)
        if any(o < 1 for o in offsets):
            raise ValueError("retry offsets must be >= 1")
        return offsets

    @staticmethod
    def parse_schedule(raw):
        """Parse "-3,1,7" into a sorted unique list of ints; ValueError if invalid."""
        parts = [p.strip() for p in str(raw).split(",") if p.strip()]
        if not parts:
            raise ValueError("empty")
        offsets = sorted({int(p) for p in parts})
        if any(abs(o) > DunningSettings.MAX_OFFSET for o in offsets):
            raise ValueError("range")
        return offsets

    def offsets(self):
        return self.parse_schedule(self.schedule)


class EmailTemplate(models.Model):
    """Tenant-edited customer email (one per organization, key and language).

    Bodies use ``{{ variable }}`` placeholders from a fixed allowlist
    (see ``billing.emailing``); no template engine is ever run on them.
    """
    objects = TenantManager()

    KEYS = ["renewal_reminder", "payment_failed", "receipt", "credit_note_issued"]
    LANGUAGES = [("ar", "Arabic"), ("en", "English")]
    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.CASCADE, related_name="email_templates")
    key = models.CharField(max_length=30)
    language = models.CharField(max_length=2, choices=LANGUAGES)
    subject = models.CharField(max_length=200)
    body = models.TextField(max_length=5000)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["organization", "key", "language"], name="uniq_email_template")]


class DunningRetry(models.Model):
    """One failed-payment retry slot for an invoice (unique per scheduled slot => idempotent)."""
    objects = TenantManager()

    SCHEDULED, MANUAL, AUTO = "scheduled", "manual", "auto"
    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.PROTECT, related_name="dunning_retries")
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="dunning_retries")
    kind = models.CharField(max_length=10, default=SCHEDULED)
    attempt_no = models.PositiveSmallIntegerField(default=0)
    outcome = models.CharField(max_length=20, default="started")  # started | failed
    payment_attempt = models.ForeignKey(
        "PaymentAttempt", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    notified = models.BooleanField(default=False)
    error = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]
        constraints = [models.UniqueConstraint(
            fields=["invoice", "attempt_no"], condition=models.Q(kind="scheduled"),
            name="uniq_scheduled_retry_per_invoice_slot"),
            models.UniqueConstraint(
                fields=["invoice"], condition=models.Q(kind="auto"),
                name="uniq_auto_charge_per_invoice")]

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("Dunning retries are part of the audit trail")


class ZatcaSequence(models.Model):
    """Per-organization ZATCA chain head: last ICV and last document hash (PIH source)."""
    organization = models.OneToOneField(
        "organizations.Organization", on_delete=models.CASCADE, related_name="zatca_sequence",
    )
    last_icv = models.PositiveIntegerField(default=0)
    last_hash = models.CharField(max_length=128, blank=True, default="")


class ZatcaDocument(models.Model):
    """Immutable UBL 2.1 XML record for one invoice or credit note."""
    objects = ProtectedManager()

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.PROTECT, related_name="zatca_documents"
    )
    invoice = models.OneToOneField(
        Invoice, null=True, blank=True, on_delete=models.PROTECT, related_name="zatca_document"
    )
    credit_note = models.OneToOneField(
        CreditNote, null=True, blank=True, on_delete=models.PROTECT, related_name="zatca_document"
    )
    uuid = models.UUIDField(editable=False)
    icv = models.PositiveIntegerField()
    pih = models.CharField(max_length=128)
    document_hash = models.CharField(max_length=128)
    is_standard = models.BooleanField(default=False)
    xml = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["icv"]
        constraints = [
            models.UniqueConstraint(fields=["organization", "icv"], name="uniq_zatca_icv_per_org"),
            models.CheckConstraint(
                condition=(models.Q(invoice__isnull=False, credit_note__isnull=True)
                           | models.Q(invoice__isnull=True, credit_note__isnull=False)),
                name="zatca_doc_exactly_one_source",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ImmutableRecordError("ZATCA documents are immutable")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("ZATCA documents can never be deleted")


class ZatcaSubmission(models.Model):
    """ZATCA reporting/clearance status for one ZatcaDocument.

    Mutable on purpose and kept apart from the immutable invoice, credit note and
    ZatcaDocument rows: a failed or rejected submission never touches them.
    """
    PENDING, REPORTED, CLEARED, REJECTED = "pending", "reported", "cleared", "rejected"
    STATUS_CHOICES = [
        (PENDING, _("Pending")),
        (REPORTED, _("Reported")),
        (CLEARED, _("Cleared")),
        (REJECTED, _("Rejected")),
    ]
    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.PROTECT, related_name="zatca_submissions"
    )
    document = models.OneToOneField(ZatcaDocument, on_delete=models.PROTECT, related_name="submission")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING, db_index=True)
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    messages = models.JSONField(default=list, blank=True)
    http_status = models.PositiveIntegerField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = TenantManager()

    class Meta:
        ordering = ["created_at"]

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("ZATCA submissions can never be deleted")


class PaymentAttempt(models.Model):
    """One online payment attempt (hosted checkout) against an invoice.

    Mutable by design (status moves initiated -> succeeded/failed); the money
    itself only ever lands in the immutable ``Payment`` ledger.
    """
    objects = TenantManager()

    STATUS_CHOICES = [("initiated", "Initiated"), ("succeeded", "Succeeded"), ("failed", "Failed")]

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.PROTECT, related_name="payment_attempts"
    )
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="payment_attempts")
    provider = models.CharField(max_length=20)
    provider_ref = models.CharField(max_length=100, blank=True, default="")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="initiated")
    checkout_url = models.URLField(max_length=500, blank=True, default="")
    payment = models.OneToOneField(
        Payment, null=True, blank=True, on_delete=models.PROTECT, related_name="attempt"
    )
    error = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-id"]

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("Payment attempts are part of the audit trail")


class WebhookEvent(models.Model):
    """Provider webhook event ids already handled; the unique key makes replays no-ops."""
    objects = TenantManager()

    provider = models.CharField(max_length=20)
    event_id = models.CharField(max_length=100)
    event_type = models.CharField(max_length=50, blank=True, default="")
    organization = models.ForeignKey(
        "organizations.Organization", null=True, blank=True, on_delete=models.PROTECT,
        related_name="webhook_events",
    )
    outcome = models.CharField(max_length=20, blank=True, default="")
    received_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["provider", "event_id"], name="uniq_webhook_event"),
        ]


class PortalAccess(models.Model):
    """Per-customer portal link state. The signed token carries ``epoch``; revoking bumps it."""
    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.CASCADE, related_name="portal_accesses")
    customer = models.OneToOneField(
        "customers.Customer", on_delete=models.CASCADE, related_name="portal_access")
    epoch = models.PositiveIntegerField(default=1)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class PaymentMethod(models.Model):
    """A customer's stored card, as a provider token plus display data only (MOJ-109).

    Never holds a PAN/CVV: the browser sends card data straight to the provider, which
    returns the token. Rows are never deleted; removal sets ``removed_at`` (audit trail).
    """
    objects = TenantManager()

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.PROTECT, related_name="payment_methods")
    customer = models.ForeignKey(
        "customers.Customer", on_delete=models.PROTECT, related_name="payment_methods")
    provider = models.CharField(max_length=20)
    token = models.CharField(max_length=100)
    brand = models.CharField(max_length=20, blank=True, default="")
    last4 = models.CharField(max_length=4)
    exp_month = models.PositiveSmallIntegerField()
    exp_year = models.PositiveSmallIntegerField()
    is_default = models.BooleanField(default=False)
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_reason = models.CharField(max_length=20, blank=True, default="")  # removed | replaced | expired
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["customer"], condition=models.Q(is_default=True, removed_at__isnull=True),
                name="uniq_default_method_per_customer"),
        ]

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("Payment methods are part of the audit trail")

    def is_expired(self, today=None):
        today = today or timezone.localdate()
        return (self.exp_year, self.exp_month) < (today.year, today.month)

    @property
    def active(self):
        return self.removed_at is None


class CardExpiryReminder(models.Model):
    """One row per pre-expiry reminder sent for a stored card; the unique key dedupes (MOJ-123)."""
    objects = TenantManager()
    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.CASCADE, related_name="card_expiry_reminders")
    payment_method = models.ForeignKey(
        PaymentMethod, on_delete=models.CASCADE, related_name="expiry_reminders")
    threshold_days = models.PositiveSmallIntegerField()
    recipient = models.EmailField()
    sent_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["payment_method", "threshold_days"], name="uniq_card_expiry_reminder_per_threshold")
        ]


class ZatcaCredential(models.Model):
    """Per-organization ZATCA onboarding state and encrypted credentials (MOJ-110).

    Private key and CSID secrets are stored encrypted (see billing.zatca_onboarding)
    and are never rendered, logged or returned after being saved.
    """
    SANDBOX, PRODUCTION = "sandbox", "production"
    ENV_CHOICES = [(SANDBOX, _("Sandbox")), (PRODUCTION, _("Production"))]
    NEW, CSR_READY, COMPLIANCE, ACTIVE = "new", "csr_ready", "compliance", "active"
    STATUS_CHOICES = [
        (NEW, _("Not started")), (CSR_READY, _("CSR generated")),
        (COMPLIANCE, _("Compliance CSID issued")), (ACTIVE, _("Production CSID active")),
    ]
    organization = models.OneToOneField(
        "organizations.Organization", on_delete=models.CASCADE, related_name="zatca_credential"
    )
    environment = models.CharField(max_length=12, choices=ENV_CHOICES, default=SANDBOX)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=NEW)
    private_key_enc = models.TextField(blank=True, default="")
    csr_pem = models.TextField(blank=True, default="")
    compliance_csid = models.TextField(blank=True, default="")
    compliance_secret_enc = models.TextField(blank=True, default="")
    compliance_request_id = models.CharField(max_length=64, blank=True, default="")
    compliance_checked_at = models.DateTimeField(null=True, blank=True)
    production_csid = models.TextField(blank=True, default="")
    production_secret_enc = models.TextField(blank=True, default="")
    expires_at = models.DateTimeField(null=True, blank=True)
    onboarded_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantManager()

    def __str__(self):
        return f"ZATCA credential ({self.organization_id}, {self.environment}, {self.status})"


class Refund(models.Model):
    """Gateway refund of (part of) a card payment, driven by a credit note.

    Mutable only in its status/provider fields (pending -> succeeded/failed; failed rows are
    retried in place). The invoice, credit note and payment ledger are never touched.
    ``idempotency_key`` makes a repeated submit return the same row instead of a second refund.
    """
    objects = TenantManager()

    STATUS_CHOICES = [("pending", "Pending"), ("succeeded", "Succeeded"), ("failed", "Failed")]

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.PROTECT, related_name="refunds"
    )
    credit_note = models.ForeignKey(CreditNote, on_delete=models.PROTECT, related_name="refunds")
    payment = models.ForeignKey(Payment, on_delete=models.PROTECT, related_name="refunds")
    provider = models.CharField(max_length=20)
    provider_ref = models.CharField(max_length=100, blank=True, default="")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    error = models.CharField(max_length=255, blank=True, default="")
    attempts = models.PositiveSmallIntegerField(default=0)
    idempotency_key = models.CharField(max_length=64)
    created_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-id"]
        constraints = [
            models.UniqueConstraint(fields=["organization", "idempotency_key"], name="uniq_refund_idem_per_org"),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="refund_amount_positive"),
        ]

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("Refunds are part of the audit trail")
