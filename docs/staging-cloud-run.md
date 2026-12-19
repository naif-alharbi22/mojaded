# Staging environment proposal (Cloud Run)

Goal: a production-like environment to verify every merge before it reaches production.

- **Service**: Cloud Run service `mujaddid-staging`, built from the repo `Dockerfile` (gunicorn, `$PORT`), deployed automatically from `main` by a GitHub Actions workflow; production is promoted from the same image by tag.
- **Database**: a separate Neon branch (or Cloud SQL Postgres) for staging. Never share data or credentials with production.
- **Config**: env vars/Secret Manager: `SECRET_KEY`, `ALLOWED_HOSTS`, `DATABASE_URL`, `SENTRY_DSN`, `SENTRY_ENVIRONMENT=staging`, `LOG_LEVEL`.
- **Logs**: JSON on stdout is ingested by Cloud Logging as structured logs.
- **Gate**: `scripts/smoke.sh <staging-url>` must pass before promotion.
- **Cost**: min instances 0; scales to zero. Needs the board to approve a GCP project/billing account (not set up by engineering).
