"""MOJ-74: list tables collapse to stacked cards below md; settings tables are wrapped."""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LISTS = [
    "templates/billing/index.html",
    "templates/customers/index.html",
    "templates/plans/index.html",
    "templates/subscription/index.html",
    "templates/setting/_users_table.html",
    "templates/setting/_statuses_table.html",
]


@pytest.mark.parametrize("path", LISTS)
def test_list_template_has_card_markup(path):
    html = (ROOT / path).read_text()
    assert "<table" in html and "table-cards" in html  # md+ table, cards below md
    rows = re.findall(r"<td[^>]*>|<th[^>]*>", html.split("<tbody", 1)[1])
    labelled = [r for r in rows if "data-label" in r]
    assert labelled, "cells need data-label for the card layout"
    assert "data-primary" in html and "data-actions" in html


@pytest.mark.parametrize("path", LISTS)
def test_tables_are_wrapped_or_card_mode(path):
    html = (ROOT / path).read_text()
    assert "overflow-x-auto" in html or "rounded-box" in html


def test_css_defines_cards_and_touch_targets():
    css = (ROOT / "static/css/input.css").read_text()
    block = css.split("Responsive tables", 1)[1]
    assert "max-width: 767.98px" in block
    assert "min-height: 44px" in block and "min-width: 44px" in block
    assert "thead { display: none; }" in block
    assert "table-cards" in (ROOT / "static/css/output.css").read_text()
