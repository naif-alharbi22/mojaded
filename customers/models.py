from django.core.validators import RegexValidator
from django.db import models
from organizations.models import Organization
from common.managers import TenantManager

class Customer(models.Model):
    objects = TenantManager()
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="customers"
    )

    name = models.CharField(max_length=255)
    email = models.EmailField(blank=True, null=True)
    phone = models.CharField(max_length=20, blank=True, null=True)

    # Buyer identity for ZATCA standard (B2B) invoices.
    vat_number = models.CharField(
        max_length=15, blank=True, default="",
        validators=[RegexValidator(r"^3\d{13}3$", "VAT number must be 15 digits starting and ending with 3")],
    )
    VAT_STANDARD, VAT_ZERO, VAT_EXEMPT = "standard", "zero_rated", "exempt"
    VAT_TREATMENTS = [(VAT_STANDARD, "Standard rate"), (VAT_ZERO, "Zero-rated"), (VAT_EXEMPT, "Exempt")]
    vat_treatment = models.CharField(max_length=12, choices=VAT_TREATMENTS, default=VAT_STANDARD)
    vat_exemption_reason = models.CharField(max_length=255, blank=True, default="")
    street = models.CharField(max_length=255, blank=True, default="")
    building_number = models.CharField(max_length=10, blank=True, default="")
    city = models.CharField(max_length=100, blank=True, default="")
    postal_code = models.CharField(max_length=10, blank=True, default="")
    country = models.CharField(max_length=2, blank=True, default="SA")

    LANGUAGES = [("", "Default (bilingual)"), ("ar", "Arabic"), ("en", "English")]
    language = models.CharField(max_length=2, choices=LANGUAGES, blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name
