import pytest

from core.dbconfig import DatabaseConfigError, build_databases, parse_database_url

URL = "postgresql://user:p%40ss@ep-x-pooler.eu.neon.tech/neondb?sslmode=require"


def test_parse_url():
    c = parse_database_url(URL)
    assert (c["USER"], c["PASSWORD"], c["NAME"], c["HOST"], c["PORT"]) == (
        "user", "p@ss", "neondb", "ep-x-pooler.eu.neon.tech", "5432")


def test_database_url_pooled_settings():
    db = build_databases({"DATABASE_URL": URL}, "/b", testing=False)["default"]
    assert db["ENGINE"].endswith("postgresql")
    assert db["OPTIONS"]["sslmode"] == "require"
    assert db["CONN_MAX_AGE"] == 0
    assert db["DISABLE_SERVER_SIDE_CURSORS"] is True


def test_ssl_defaults_to_require():
    db = build_databases({"DATABASE_URL": "postgres://u:p@h.example/db"}, "/b", testing=False)["default"]
    assert db["OPTIONS"]["sslmode"] == "require"
    assert db["DISABLE_SERVER_SIDE_CURSORS"] is False


def test_direct_uses_unpooled():
    env = {"DATABASE_URL": URL, "DATABASE_URL_UNPOOLED": "postgresql://u:p@ep-x.eu.neon.tech/neondb",
           "DB_DIRECT": "1"}
    db = build_databases(env, "/b", testing=False)["default"]
    assert db["HOST"] == "ep-x.eu.neon.tech"
    assert db["DISABLE_SERVER_SIDE_CURSORS"] is False


def test_bad_url_rejected():
    with pytest.raises(DatabaseConfigError):
        build_databases({"DATABASE_URL": "mysql://u:p@h/db"}, "/b", testing=False)


def test_sqlite_refused_in_production():
    with pytest.raises(DatabaseConfigError) as e:
        build_databases({}, "/b", debug=False, testing=False)
    assert "DATABASE_URL" in str(e.value)


def test_sqlite_allowed_debug_or_optin():
    assert build_databases({}, "/b", debug=True, testing=False)["default"]["ENGINE"].endswith("sqlite3")
    assert build_databases({"ALLOW_SQLITE": "true"}, "/b", testing=False)["default"]["ENGINE"].endswith("sqlite3")


def test_db_host_still_works():
    db = build_databases({"DB_HOST": "db", "DB_PASSWORD": "pw"}, "/b", testing=False)["default"]
    assert db["HOST"] == "db" and db["ENGINE"].endswith("postgresql")


def test_db_host_requires_password():
    with pytest.raises(DatabaseConfigError):
        build_databases({"DB_HOST": "db"}, "/b", testing=False)


@pytest.mark.django_db
def test_healthz_ok_and_public(client, monkeypatch):
    monkeypatch.setenv("ALLOW_SQLITE", "true")
    r = client.get("/healthz/")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert "vendor" in r.json()


@pytest.mark.django_db
def test_healthz_503_when_not_postgres_in_production(client, monkeypatch):
    monkeypatch.delenv("ALLOW_SQLITE", raising=False)
    from django.db import connection
    if connection.vendor == "postgresql":
        pytest.skip("running on PostgreSQL")
    assert client.get("/healthz/").status_code == 503
