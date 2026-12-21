import pathlib
import re

from django.template.loader import render_to_string

TEMPLATES = pathlib.Path(__file__).resolve().parent.parent / "templates"
MODALS = sorted(p for p in TEMPLATES.rglob("*.html") if "<dialog" in p.read_text())


def test_modal_templates_found():
    assert len(MODALS) >= 14


def test_every_dialog_is_labelled_and_modal():
    for p in MODALS:
        s = p.read_text()
        tag = re.search(r"<dialog[^>]*>", s).group(0)
        assert 'role="dialog"' in tag, p
        assert 'aria-modal="true"' in tag, p
        m = re.search(r'aria-labelledby="([^"]+)"', tag)
        assert m, p
        assert f'id="{m.group(1)}"' in s, p


def test_icon_close_buttons_have_accessible_name():
    for p in MODALS:
        for btn in re.findall(r'<button[^>]*onclick="closeModal[^>]*>(?=\s*<i data-lucide="x")', p.read_text()):
            assert "aria-label" in btn, p


def test_toast_has_live_semantics():
    html = render_to_string("components/toast.html", {"message": "Saved", "type": "success"})
    assert 'role="status"' in html
    err = render_to_string("components/toast.html", {"message": "Bad", "type": "error"})
    assert 'role="alert"' in err


def test_base_has_toast_live_region_and_focus_ring():
    s = (TEMPLATES / "base.html").read_text()
    assert 'id="toast-container"' in s and 'aria-live="polite"' in s
    assert ":focus-visible" in s
    assert "muted: '#7fa392'" in s
