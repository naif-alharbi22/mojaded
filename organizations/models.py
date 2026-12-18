from django.db import models
from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator

class Organization(models.Model):
    STATUS_CHOICES = [
        ("active", "Active"),
        ("trial", "Trial"),
        ("suspended", "Suspended"),
    ]

    name = models.CharField(max_length=255)
    slug = models.SlugField(unique=True)

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="owned_organizations"
    )

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="trial",
    )

    vat_rate = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("15.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
    )
    seller_name = models.CharField(max_length=255, blank=True)
    vat_number = models.CharField(
        max_length=15, blank=True,
        validators=[RegexValidator(r"^\d{15}$", "VAT number must be 15 digits")],
    )

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name