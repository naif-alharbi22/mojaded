from django.db import models
from common.validators import validate_saudi_vat
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from django.core.validators import MaxValueValidator, MinValueValidator

def validate_timezone_name(value):
    import zoneinfo
    try:
        zoneinfo.ZoneInfo(value)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        raise ValidationError(_("Unknown time zone"))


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
    timezone = models.CharField(
        max_length=64, default="Asia/Riyadh",
        validators=[validate_timezone_name],
    )
    vat_number = models.CharField(
        max_length=15, blank=True,
        validators=[validate_saudi_vat],
    )
    seller_name_ar = models.CharField(max_length=255, blank=True)
    commercial_registration = models.CharField(max_length=20, blank=True)
    address = models.CharField(max_length=500, blank=True)
    phone = models.CharField(max_length=30, blank=True)
    email = models.EmailField(blank=True)
    logo_url = models.URLField(max_length=500, blank=True)
    # Customer-email branding (MOJ-134): sender display name and reply-to.
    email_brand_name = models.CharField(max_length=100, blank=True)
    email_reply_to = models.EmailField(blank=True)

    require_2fa_for_admins = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name