"""Shared validators."""
import re

from django.core.exceptions import ValidationError
from django.utils.deconstruct import deconstructible
from django.utils.translation import gettext_lazy as _

VAT_RE = re.compile(r"3[0-9]{13}3")


def is_valid_saudi_vat(value):
    """ZATCA VAT registration number: exactly 15 ASCII digits, first and last are 3."""
    return bool(VAT_RE.fullmatch(value or ""))


@deconstructible
class SaudiVATValidator:
    message = _("VAT number must be 15 digits starting and ending with 3")
    code = "invalid_vat_number"

    def __call__(self, value):
        if value and not is_valid_saudi_vat(value):
            raise ValidationError(self.message, code=self.code)

    def __eq__(self, other):
        return isinstance(other, SaudiVATValidator)


validate_saudi_vat = SaudiVATValidator()
