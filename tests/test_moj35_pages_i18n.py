import re

import pytest

from tests.conftest import make_data, make_org

AR = re.compile(r"[\u0600-\u06FF]")
# Pages and fragments in scope (url name or path)
PUBLIC = ["/login/", "/register/"]
AUTH = [
    "/dashboard/", "/subscriptions/", "/customers/", "/settings/",
    "/subscriptions/new-subscriptions/", "/customers/new-customer/",
    "/settings/users/new/", "/settings/roles/new/", "/settings/statuses/new/",
    "/settings/users/", "/settings/roles/", "/settings/statuses/",
]


@pytest.fixture
def owner_client(client, db):
    org, owner = make_org("i18n35")
    make_data(org, "i18n35")
    client.force_login(owner)
    return client


def _get(client, url, lang):
    return client.get(url, HTTP_ACCEPT_LANGUAGE=lang, **{}).content.decode()


def _visible(html):
    html = re.sub(r"<(script|style)\b.*?</\1>", "", html, flags=re.S)
    # the language switcher intentionally shows each language in its own script
    return html.replace("العربيّة", "")


@pytest.mark.parametrize("url", PUBLIC)
def test_public_pages_english_has_no_arabic(client, db, url):
    client.cookies.load({"django_language": "en"})
    html = client.get(url).content.decode()
    assert 'dir="ltr"' in html
    assert not AR.search(_visible(html))


@pytest.mark.parametrize("url", AUTH)
def test_auth_pages_english_has_no_arabic(owner_client, url):
    owner_client.cookies.load({"django_language": "en"})
    r = owner_client.get(url)
    assert r.status_code == 200
    html = r.content.decode()
    assert not AR.search(_visible(html)), AR.findall(_visible(html))[:10]
    assert not AR.search(html.replace("العربيّة", ""))  # scripts and attributes too


@pytest.mark.parametrize("url", PUBLIC)
def test_public_pages_arabic_default_renders(client, db, url):
    html = client.get(url).content.decode()
    assert 'dir="rtl"' in html and AR.search(html)


@pytest.mark.parametrize("url", AUTH)
def test_pages_arabic_default_renders(owner_client, url):
    r = owner_client.get(url)
    assert r.status_code == 200
    assert AR.search(r.content.decode())


def test_arabic_text_unchanged_on_login(client, db):
    html = client.get("/login/").content.decode()
    for s in ["تسجيل الدخول إلى حسابك", "اسم المستخدم", "كلمة المرور", "نسيت كلمة المرور؟", "إنشاء حساب جديد"]:
        assert s in html


def test_english_messages_from_views(owner_client):
    owner_client.cookies.load({"django_language": "en"})
    r = owner_client.post("/customers/new-customer/", {"name": "A B", "email": "a@b.co", "phone": "0500000000"})
    assert not AR.search(r.content.decode()) and not AR.search(str(r.headers))
