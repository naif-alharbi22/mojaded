"""OpenAPI 3.0 description of REST API v1. Static and tenant-agnostic: it holds no
organization data, keys or examples drawn from the database."""
from django.urls import reverse

_STR = {"type": "string"}
_INT = {"type": "integer"}
_BOOL = {"type": "boolean"}
_DEC = {"type": "string", "description": "Decimal amount as a string", "example": "115.00"}
_DATE = {"type": "string", "format": "date"}
_DT = {"type": "string", "format": "date-time"}


def _nullable(schema):
    return {**schema, "nullable": True}


def _obj(props, required=None):
    return {"type": "object", "properties": props, "required": required or list(props)}


SCHEMAS = {
    "Error": _obj({"error": _obj({
        "code": {**_STR, "example": "not_found"}, "detail": _STR,
        "fields": {"type": "object", "additionalProperties": {"type": "array", "items": _STR},
                   "description": "Per-field validation messages (validation_error only)"},
    }, ["code", "detail"])}),
    "Customer": _obj({
        "id": _INT, "name": _STR, "email": _STR, "phone": _STR, "vat_number": _STR,
        "street": _STR, "building_number": _STR, "city": _STR, "postal_code": _STR,
        "country": _STR, "created_at": _DT}),
    "CustomerInput": {"type": "object", "required": ["name"], "properties": {
        "name": _STR, "email": _STR, "phone": _STR, "vat_number": _STR, "street": _STR,
        "building_number": _STR, "city": _STR, "postal_code": _STR, "country": _STR}},
    "Subscription": _obj({
        "id": _INT, "customer_id": _INT, "plan_id": _INT, "plan_name": _STR,
        "billing_cycle": _STR, "amount": _DEC, "status": _nullable(_STR),
        "start_date": _DATE, "next_billing_date": _nullable(_DATE),
        "trial_end": _nullable(_DATE), "cancel_at_period_end": _BOOL,
        "cancelled_at": _nullable(_DT), "cancellation_reason": _STR, "created_at": _DT}),
    "SubscriptionInput": {"type": "object", "required": ["customer_id", "plan_id"], "properties": {
        "customer_id": _INT, "plan_id": _INT,
        "start_date": {**_DATE, "description": "Defaults to today"}}},
    "CancelInput": {"type": "object", "properties": {"reason": {**_STR, "maxLength": 500}}},
    "InvoiceLine": {"type": "object", "properties": {
        "description": _STR, "type": {**_STR, "enum": ["usage"]}, "quantity": {},
        "subtotal": _DEC, "discount": _DEC, "vat_rate": _DEC, "tax": _DEC, "total": _DEC,
        "units_used": _STR, "included_units": _STR, "unit_price": _STR}},
    "Invoice": _obj({
        "id": _INT, "number": _STR, "invoice_type": _STR, "customer_id": _nullable(_INT),
        "subscription_id": _nullable(_INT), "status": _STR, "issue_date": _DATE,
        "due_date": _DATE, "paid_at": _nullable(_DT),
        "lines": {"type": "array", "items": {"$ref": "#/components/schemas/InvoiceLine"}},
        "subtotal": _DEC, "discount_amount": _DEC, "coupon_code": _STR, "vat_rate": _DEC,
        "tax_amount": _DEC, "total": _DEC, "credited_amount": _DEC, "amount_paid": _DEC,
        "balance": _DEC, "created_at": _DT}),
    "CreditNote": _obj({
        "id": _INT, "number": _STR, "invoice_id": _INT, "invoice_number": _STR,
        "reason": _STR, "subtotal": _DEC, "vat_rate": _DEC, "tax_amount": _DEC,
        "total": _DEC, "created_at": _DT}),
    "Payment": _obj({
        "id": _INT, "invoice_id": _INT, "amount": _DEC, "method": _STR, "reference": _STR,
        "is_reversal": _BOOL, "reverses_id": _nullable(_INT), "paid_at": _DT,
        "created_at": _DT}),
    "MeteredItem": _obj({
        "id": _INT, "plan_id": _INT, "name": _STR, "unit_price": _STR,
        "included_units": _STR, "is_active": _BOOL}),
    "UsageRecord": _obj({
        "id": _INT, "subscription_id": _INT, "item_id": _INT, "quantity": _STR,
        "occurred_at": _DT, "idempotency_key": _STR, "invoice_id": _nullable(_INT),
        "created_at": _DT}),
    "UsageInput": {"type": "object", "required": ["subscription_id", "item_id", "quantity"],
                   "properties": {
        "subscription_id": _INT, "item_id": _INT, "quantity": _STR, "occurred_at": _DT,
        "idempotency_key": _STR}},
}


def _ref(name):
    return {"$ref": f"#/components/schemas/{name}"}


def _page(name):
    return _obj({"count": _INT, "page_size": _INT,
                 "results": {"type": "array", "items": _ref(name)},
                 "next_cursor": _nullable(_STR), "next": _nullable(_STR)})


for _n in ("Customer", "Subscription", "Invoice", "CreditNote", "Payment", "MeteredItem",
           "UsageRecord"):
    SCHEMAS[f"{_n}Page"] = _page(_n)

_RATE_HEADERS = {
    "X-RateLimit-Limit": {"description": "Requests allowed per minute", "schema": _INT},
    "X-RateLimit-Remaining": {"description": "Requests left in the window", "schema": _INT},
    "X-RateLimit-Reset": {"description": "Seconds until the window resets", "schema": _INT},
}

_ERR_DESC = {
    "400": "Invalid request (invalid_json, validation_error, invalid_request, invalid_cursor, ...)",
    "401": "Missing, invalid or revoked API key (unauthorized)",
    "403": "organization_inactive, or insufficient_scope for a read-only key on a write",
    "404": "not_found",
    "409": "idempotency_conflict or invalid_state",
    "429": "rate_limited; see the Retry-After header",
}


def _errors(*codes):
    return {c: {"description": _ERR_DESC[c],
                "content": {"application/json": {"schema": _ref("Error")}}} for c in codes}


def _ok(schema, status="200", description="Success", headers=None):
    return {status: {"description": description, "headers": {**_RATE_HEADERS, **(headers or {})},
                     "content": {"application/json": {"schema": schema}}}}


def _params(*names):
    defs = {
        "cursor": {"name": "cursor", "in": "query", "schema": _STR,
                   "description": "Opaque cursor from next_cursor"},
        "page_size": {"name": "page_size", "in": "query",
                      "schema": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25}},
    }
    out = [defs["cursor"], defs["page_size"]]
    for n in names:
        kind = _DATE if n in ("issue_date", "due_date") else (
            _STR if n in ("email", "q", "status") else _INT)
        if n == "billed":
            kind = {**_STR, "enum": ["true", "false"]}
        out.append({"name": n, "in": "query", "schema": kind})
    return out


def _list_op(tag, summary, schema, filters=()):
    return {"tags": [tag], "summary": summary, "x-scope": "read",
            "security": [{"BearerAuth": []}], "parameters": _params(*filters),
            "responses": {**_ok(_ref(schema)), **_errors("400", "401", "403", "429")}}


def _get_op(tag, summary, schema):
    return {"tags": [tag], "summary": summary, "x-scope": "read",
            "security": [{"BearerAuth": []}],
            "parameters": [{"name": "id", "in": "path", "required": True, "schema": _INT}],
            "responses": {**_ok(_ref(schema)), **_errors("401", "403", "404", "429")}}


_IDEM = {"name": "Idempotency-Key", "in": "header", "required": False,
         "schema": {"type": "string", "maxLength": 255},
         "description": "Makes retries safe: the same key and body replays the stored "
                        "response (Idempotency-Replayed: true); a different body returns 409."}


def _post_op(tag, summary, body, response, status="201", params=()):
    return {"tags": [tag], "summary": summary, "x-scope": "write",
            "security": [{"BearerAuth": []}], "parameters": [*params, _IDEM],
            "requestBody": {"required": True, "content": {"application/json": {
                "schema": _ref(body)}}},
            "responses": {**_ok(_ref(response), status, "Created" if status == "201" else "OK"),
                          **_errors("400", "401", "403", "404", "409", "429")}}


_ID = {"name": "id", "in": "path", "required": True, "schema": _INT}

# route name -> {http method: operation}. Every named route in api.urls must appear here
# (enforced by tests/test_moj142_openapi.py).
OPERATIONS = {
    "customers": {
        "get": _list_op("Customers", "List customers", "CustomerPage", ("email", "q")),
        "post": _post_op("Customers", "Create a customer", "CustomerInput", "Customer")},
    "customer_detail": {"get": _get_op("Customers", "Retrieve a customer", "Customer")},
    "subscriptions": {
        "get": _list_op("Subscriptions", "List subscriptions", "SubscriptionPage",
                        ("customer_id", "plan_id", "status")),
        "post": _post_op("Subscriptions", "Create a subscription", "SubscriptionInput",
                         "Subscription")},
    "subscription_detail": {
        "get": _get_op("Subscriptions", "Retrieve a subscription", "Subscription")},
    "subscription_cancel": {
        "post": _post_op("Subscriptions", "Cancel a subscription at the end of the period",
                         "CancelInput", "Subscription", "200", (_ID,))},
    "invoices": {"get": _list_op("Invoices", "List invoices", "InvoicePage", (
        "status", "customer_id", "subscription_id", "issue_date", "due_date"))},
    "invoice_detail": {"get": _get_op("Invoices", "Retrieve an invoice", "Invoice")},
    "credit_notes": {"get": _list_op("Credit notes", "List credit notes", "CreditNotePage",
                                     ("invoice_id",))},
    "credit_note_detail": {"get": _get_op("Credit notes", "Retrieve a credit note", "CreditNote")},
    "metered_items": {"get": _list_op("Usage", "List metered items", "MeteredItemPage",
                                      ("plan_id",))},
    "usage": {
        "get": _list_op("Usage", "List usage records", "UsageRecordPage",
                        ("subscription_id", "item_id", "billed")),
        "post": _post_op("Usage", "Record usage (200 on idempotent replay, 201 on create)",
                         "UsageInput", "UsageRecord")},
    "payments": {"get": _list_op("Payments", "List payments", "PaymentPage", ("invoice_id",))},
    "payment_detail": {"get": _get_op("Payments", "Retrieve a payment", "Payment")},
}

SCOPES = [
    ("read", "GET", "Read-only access to every endpoint."),
    ("write", "GET, POST", "Read access plus the POST endpoints marked x-scope: write."),
]


def build_schema():
    paths = {}
    for name, ops in OPERATIONS.items():
        path = reverse(f"api:{name}", args=[0] if name.endswith(("_detail", "_cancel")) else [])
        path = path.replace("/0/", "/{id}/") if "/0/" in path else path
        paths[path] = ops
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "Mujaddid REST API", "version": "1",
            "description": "Customer API for subscriptions, invoices, payments and usage. "
                           "Authenticate with `Authorization: Bearer <key>`. Keys are scoped "
                           "to one organization and are `read` or `write`. Every response "
                           "carries X-RateLimit-* headers; money values are decimal strings."},
        "servers": [{"url": "/"}],
        "tags": [{"name": t} for t in (
            "Customers", "Subscriptions", "Invoices", "Credit notes", "Payments", "Usage")],
        "paths": paths,
        "components": {
            "securitySchemes": {"BearerAuth": {"type": "http", "scheme": "bearer"}},
            "schemas": SCHEMAS},
    }
