#!/usr/bin/env bash
# Vercel build: collect static files and apply migrations on Neon using the
# direct (unpooled) connection. Credentials come from Vercel env vars only.
set -euo pipefail
python manage.py collectstatic --noinput
if [ "${VERCEL_ENV:-}" = "production" ] || [ "${VERCEL_ENV:-}" = "preview" ]; then
  : "${DATABASE_URL_UNPOOLED:?DATABASE_URL_UNPOOLED must be set}"
  DB_DIRECT=1 python manage.py migrate --noinput
  DB_DIRECT=1 python manage.py showmigrations | grep -q '\[ \]' && { echo "Pending migrations remain"; exit 1; } || true
fi
