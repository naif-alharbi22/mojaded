"""Database configuration resolved from the environment.

Pure function so it can be unit-tested without importing settings.
Never logs or echoes credentials.
"""
import sys
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit


class DatabaseConfigError(RuntimeError):
    pass


def _truthy(value):
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _missing(name):
    raise DatabaseConfigError(f"{name} is required when DB_HOST is set.")


def parse_database_url(url):
    parts = urlsplit(url)
    if parts.scheme not in {"postgres", "postgresql"}:
        raise DatabaseConfigError("DATABASE_URL must use the postgres:// or postgresql:// scheme.")
    if not parts.hostname or not parts.path.strip("/"):
        raise DatabaseConfigError("DATABASE_URL must include a host and a database name.")
    query = {k: v[-1] for k, v in parse_qs(parts.query).items()}
    return {
        "NAME": unquote(parts.path.lstrip("/")),
        "USER": unquote(parts.username or ""),
        "PASSWORD": unquote(parts.password or ""),
        "HOST": parts.hostname,
        "PORT": str(parts.port or 5432),
        "sslmode": query.get("sslmode"),
    }


def build_databases(env, base_dir, debug=False, testing=None):
    """Return the Django DATABASES dict for the given environment mapping."""
    if testing is None:
        testing = "pytest" in sys.modules
    direct = _truthy(env.get("DB_DIRECT"))  # migrations: bypass the pooler
    url = (direct and env.get("DATABASE_URL_UNPOOLED")) or env.get("DATABASE_URL")

    if url:
        c = parse_database_url(url)
        # Neon pooler (pgbouncer, transaction mode) hostnames contain "-pooler".
        pooled = "-pooler" in c["HOST"] and not direct
        db = {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": c["NAME"], "USER": c["USER"], "PASSWORD": c["PASSWORD"],
            "HOST": c["HOST"], "PORT": c["PORT"],
            # Serverless: do not hold connections open between invocations.
            "CONN_MAX_AGE": int(env.get("DB_CONN_MAX_AGE", 0)),
            "OPTIONS": {"sslmode": c["sslmode"] or env.get("DB_SSLMODE", "require")},
            "DISABLE_SERVER_SIDE_CURSORS": pooled,
        }
        return {"default": db}

    if env.get("DB_HOST"):
        return {"default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": env.get("DB_NAME", "postgres"),
            "USER": env.get("DB_USER", "postgres"),
            "PASSWORD": env.get("DB_PASSWORD") or _missing("DB_PASSWORD"),
            "HOST": env["DB_HOST"],
            "PORT": env.get("DB_PORT", "5432"),
            "CONN_MAX_AGE": int(env.get("DB_CONN_MAX_AGE", 60)),
            "OPTIONS": {"sslmode": env.get("DB_SSLMODE", "prefer")},
        }}

    if debug or testing or _truthy(env.get("ALLOW_SQLITE")):
        return {"default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": Path(base_dir) / "db.sqlite3",
        }}

    raise DatabaseConfigError(
        "No database configured. Set DATABASE_URL (or DB_HOST). SQLite is only "
        "allowed with DEBUG=true or ALLOW_SQLITE=true."
    )
