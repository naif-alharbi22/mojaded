# Mojaded

Subscription & Renewal Management SaaS

## Tech Stack
- Django
- HTMX
- PostgreSQL (later)

## Status
🚧 MVP in progress

## Local development
`DEBUG` defaults to `False` (safe for production). For local development set
`DEBUG=true` in your `.env` (or the shell) before running `manage.py runserver`.
Extra allowed hosts can be added with `ALLOWED_HOSTS=host1,host2`.

## Database & production deployment
- Production reads `DATABASE_URL` (Neon **pooled**, used for requests). Migrations use `DATABASE_URL_UNPOOLED` via `DB_DIRECT=1` (done in `scripts/vercel_build.sh`, set as the Vercel build command in `vercel.json`).
- `DB_HOST`/`DB_*` still work for local/Docker. SQLite is only used with `DEBUG=true`, `ALLOW_SQLITE=true` or under pytest; otherwise startup fails loudly.
- Never print or commit database URLs.

### Post-merge production verification
1. Confirm the Vercel deployment build log shows migrations applied and no "Pending migrations".
2. `bash scripts/smoke.sh https://<production-url>`: `/healthz/` must return 200 with `"vendor": "postgresql"`, plus `/login/` and `/register/` 2xx (also run automatically by `.github/workflows/post-deploy-smoke.yml`).
3. Register a new user and log in; redeploy and confirm the user persists.
4. Open dashboard, customers, subscriptions, invoices; check Vercel runtime logs for database errors.
