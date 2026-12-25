import re
from pathlib import Path

import pytest
from django.template.loader import render_to_string
from django.utils import translation

ROOT = Path(__file__).resolve().parent.parent

STRINGS = [
    "Failed-payment retries",
    "Retry schedule (days after due date)",
    "Example: 1,3,5,7",
    "Grace period after last retry (days)",
    "If still unpaid",
    "Mark subscription unpaid",
    "Cancel subscription",
    "Retry payment now",
    "Start a new online payment attempt and email the customer the pay link.",
    "Payment retry started and customer notified",
    "Retry could not start a payment attempt",
    "This invoice has no outstanding balance to retry",
    "A payment attempt was started a moment ago",
    "Grace period must be between 0 and 60 days.",
    "Choose unpaid or cancelled.",
    "At most 10 retries.",
]


@pytest.mark.parametrize("msg", STRINGS)
def test_dunning_strings_translated_to_arabic(msg):
    with translation.override("ar"):
        out = translation.gettext(msg)
    assert out != msg
    assert re.search(r"[\u0600-\u06FF]", out)


def test_dunning_form_renders_arabic():
    from setting.forms import DunningSettingsForm  # noqa: F401
    with translation.override("ar"):
        html = render_to_string("setting/_dunning_form.html", {"dunning_form": DunningSettingsForm()})
    for en in ("Failed-payment retries", "Retry schedule", "If still unpaid",
               "Mark subscription unpaid", "Cancel subscription", "Grace period"):
        assert en not in html
