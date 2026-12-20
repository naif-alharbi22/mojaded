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
    street = models.CharField(max_length=255, blank=True, default="")
    building_number = models.CharField(max_length=10, blank=True, default="")
    city = models.CharField(max_length=100, blank=True, default="")
    postal_code = models.CharField(max_length=10, blank=True, default="")
    country = models.CharField(max_length=2, blank=True, default="SA")

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name
