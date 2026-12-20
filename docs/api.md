# Mujaddid REST API v1 (read-only) and webhooks

Keys: Settings → API & webhooks (needs `settings.edit`). The key is shown once and stored as a SHA-256 digest.
Send `Authorization: Bearer mjd_xxxxxxxx_...`. A key only sees its own organization. Only `GET`/`HEAD` exist (others: 405).

Endpoints (`/api/v1/`): `customers/`, `subscriptions/`, `invoices/`, `credit-notes/`, `payments/`.
Pagination: `?page=1&page_size=25` (max 100); response `{count, page, page_size, results, next, previous}`.
Filters: customers `email`, `q`; subscriptions `customer_id`, `plan_id`, `status`; invoices `status`, `customer_id`,
`subscription_id`, `issue_date_from/_to`, `due_date_from/_to`; credit-notes/payments `invoice_id`.
Rate limit: `API_RATE_LIMIT_PER_MINUTE` (default 120) per key → 429 + `Retry-After`.

Webhooks: events `invoice.issued`, `invoice.paid`, `credit_note.issued`, `subscription.cancelled`.
Body `{"event","organization_id","created_at","data"}`, headers `X-Mujaddid-Event`, `X-Mujaddid-Delivery`,
`X-Mujaddid-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>` (reject if `t` is > 5 min old).
2xx = delivered. 5xx/429/network errors retry after 1m, 5m, 30m, 2h, 12h (6 attempts total); other 4xx fail permanently.
Targets must be https and public (set `WEBHOOK_ALLOW_PRIVATE_TARGETS` only for development).
First attempt runs right after the originating transaction commits; retries are driven by
`manage.py deliver_webhooks` or `GET /internal/run-webhooks/` (Bearer `RENEWAL_JOB_TOKEN`) from the scheduler.
