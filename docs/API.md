# REST API Reference and Conventions

Every API contract is designed around standard HTTP semantics and deterministic data representations. Clients communicate with a uniform interface where resources, errors, authentication lifecycles, and caching rules follow RFC standards rather than framework idiosyncrasies.

Interactive OpenAPI documentation and Swagger UI are accessible at `/api/v1/docs` (with ReDoc at `/redoc` and OpenAPI JSON at `/api/v1/openapi.json`) in non-production environments. When `ENVIRONMENT=production`, all documentation endpoints answer 404 to avoid leaking internal route structures.

The OpenAPI document is written to generate typed clients. Operation ids are the handler names (`get_product`, not `get_product_api_v1_products__product_id__get`; a handler serving both PUT and PATCH gets the method as a suffix, for example `update_product_patch`), so a client generated from the spec names its methods after them; release 5.0.0 renamed 69 operation ids and no route, parameter or payload changed on the wire. The document publishes the closed value sets (enums such as order and payment status, dispute status and problem types) without validating them at runtime, the required fields of every schema, the `guest_cart` cookie (`Set-Cookie`) on the cart routes, the `ETag` header on product and variant responses, `X-Request-ID` on every response, `Retry-After` on 429 and 503, `RateLimit` and `RateLimit-Policy` on 429, and `WWW-Authenticate` on every 401. Where a route describes its own 400, 401 or 503, the description also names the causes every route shares (a body that is not JSON, a bad token, the in-flight limit). HEAD is answered on the health probes (see below) without being listed in the document. `tests/unit/test_openapi_contract.py` checks the operation ids and the promises of the response fields, and `tests/snapshots/openapi.json` pins the whole document (see TESTING.md).

## Versioning

The project's version follows [Semantic Versioning](https://semver.org). The public API it describes is the HTTP contract under `/api/v1`: paths, parameters, request and response bodies, status codes and headers, as the OpenAPI document and this file state them. The `/api/v1` prefix is not the project version and has not changed with its major releases. Settings, deployment files and internal code are not part of that API: a change that an operator must act on can come in a minor release, and is listed under "Upgrade notes" in [CHANGELOG.md](../CHANGELOG.md). Refusing input that the documented contract does not allow, or that carries no value (a name made of spaces), counts as a fix. Refusing a value that the documented contract allowed is a breaking change and comes in a major release: 8.0.0 is one because `POST /api/v1/legal/consent` no longer takes `privacy_policy_accepted: false`.

## Base Path and Endpoint Overview

The API version prefix is mounted at `/api/v1` (configured via `settings.API_V1_STR`). The test suite validates 58 distinct paths comprising 72 endpoint operations across 6 routers plus the health probes.

| Router Tag | Operations | Scope and Primary Responsibilities |
|---|---|---|
| `admin` | 19 | Product catalog management (with a read of one product, deactivated ones included, and its ETag), category creation, payment reconciliation, order review, statistics, listing and refunding flagged payments, and webhook event inspection or replay. |
| `cart` | 6 | Guest and account cart management, item mutations, live pricing checks, and stock validation. |
| `catalog` | 6 | Public read-only product listings, category trees, product detail retrieval, and catalog search by name and description. |
| `legal` | 8 | Consent state tracking, privacy policies, terms of service, cookie disclosures (each document carries a fixed version and effective date, `last_updated`, that change only with its text; the terms state prices in `STORE_CURRENCY`), data export as a zip archive downloaded after login, and account erasure. |
| `orders` | 9 | Order creation, payment intent confirmation, Stripe Checkout sessions, payment history, cancellations, refunds, and Stripe webhook ingress. |
| `users` | 21 | Registration (name optional), login with email normalisation, token refresh, logout, password change and reset, email verification, profile management, and address book CRUD. |
| `health` / probes | 3 | Operational health checks (`/health`), Kubernetes liveness probe (`/livez`), and readiness probe (`/readyz`). |

## Authentication and Token Lifecycle

Authentication implements the OAuth2 password flow using Bearer tokens signed with JSON Web Signatures (RFC 7519).

```mermaid
sequenceDiagram
    autonumber
    actor Client
    participant Auth as POST /api/v1/users/login
    participant Refresh as POST /api/v1/users/refresh
    participant Logout as POST /api/v1/users/logout
    participant Redis as Redis Cache

    Client->>Auth: OAuth2 form: username, password
    Auth->>Client: 200 OK: access_token (15m), refresh_token (7d, family starts: auth_time)
    Client->>Refresh: POST body: {refresh_token}
    alt Family older than REFRESH_SESSION_MAX_DAYS (30d from auth_time)
        Refresh-->>Client: 401 Unauthorized (log in again)
    else Valid and Unused
        Refresh->>Redis: Mark presented refresh jti consumed
        Refresh->>Client: 200 OK: new access_token, new rotated refresh_token (same auth_time)
    else Reused Token (Replay Detected)
        Refresh->>Redis: Revoke entire token family (its access tokens end with it)
        Refresh-->>Client: 401 Unauthorized (family revoked)
    end
    Client->>Logout: POST /api/v1/users/logout (Bearer token + optional refresh_token)
    Logout->>Redis: Revoke the session's family (or all families and bump the watermark), then blacklist the access jti
    Logout-->>Client: 200 OK: {"message": "Logged out successfully"}
```

- **Login (`POST /api/v1/users/login`):** Expects standard application/x-www-form-urlencoded credentials (`username`, `password`). Returns `{access_token, token_type: "bearer", refresh_token, expires_in}`; `expires_in` is the lifetime of the access token in seconds, here and on refresh.
- **Bearer Authorization:** Protected endpoints require the header `Authorization: Bearer <access_token>`.
- **Refresh Token Rotation & Reuse Detection:** `POST /api/v1/users/refresh` exchanges a single-use refresh token for a fresh token pair. If an already-rotated token is presented again, the server detects token theft and revokes the entire token family (`family` claim), terminating the compromised session chain: its refresh tokens and every access token issued in it (`sid` claim). Two refreshes with the same token at the same time count as such a replay, so a client with several tabs or threads should share one refresh request between them. A family lasts at most `REFRESH_SESSION_MAX_DAYS` (30 by default) from its login, however often it is rotated: each rotated token expires after `REFRESH_TOKEN_EXPIRE_DAYS` (7) or at the family's end, whichever is first, and a refresh after the end is refused with the same 401 as an expired token, so the client logs in again.
- **Logout (`POST /api/v1/users/logout`):** Requires Bearer authentication. When a `refresh_token` is provided in the body, its family is marked revoked first, then the session of the access token (normally the same one, and ended even when the refresh token sent is expired or malformed), and the access token's `jti` is blacklisted last with its TTL rounded up. Every access token of those sessions stops working, not only the one sent. When called without a body, all refresh families are revoked and the user's revocation watermark in Redis is updated, immediately invalidating all tokens issued for that account across all devices. If Redis is unreachable during logout, the request fails closed with HTTP 503 (`Retry-After: 5`) and can be repeated with the same access token. An empty `refresh_token` is a 422.
- **Password Reset (`POST /api/v1/users/password/reset/confirm`):** Setting a new password records a watermark, commits the change, sets a second watermark to evict in-flight logins and token rotations, and ends all refresh families for the account. A deactivated account is sent no reset link.
- **Password Change (`POST /api/v1/users/me/password`):** Takes `current_password` and `new_password` while logged in. A wrong current password is a 401 and counts as a failed login. The change signs the account out on every device, the calling one included, so the client logs in again. After a reset or a change the account's address is told by email.

## Response Shapes

API responses avoid arbitrary wrappers:
- **Single Resources:** Returned directly at the top level (e.g. `GET /api/v1/products/1` returns the product JSON directly, without `{"data": ...}` or `{"success": true}`).
- **Page Objects:** Paginated lists return an object with exact pagination metadata:
  ```json
  {
    "items": [...],
    "total": 142,
    "page": 1,
    "size": 20,
    "has_more": true
  }
  ```
- **Confirmation Responses:** Operations with no returned resource body return `{"message": "..."}`.
- **Order Shipping Address:** An order's `shipping_address` is the copy taken when the order was placed; editing, deleting or re-defaulting the address book entry does not change it. In the copy, `is_default` is always `false` and `created_at` and `updated_at` are the order's `created_at`. `ship_to_name` and `ship_to_phone` are the customer's name and phone at that moment; they are `null` once the account is erased and the order no longer has to be delivered, and on orders that a release before 8.0.0 placed after the migration.
- **Request Tracking:** Every HTTP response carries the `X-Request-ID` header for log tracing: a well-formed incoming value is kept, otherwise one is generated (a UUID4 in hex form). A browser client may send it: CORS allows the request header.

## Error Handling (RFC 9457 Problem Details)

All error responses use the standard `application/problem+json` media type (RFC 9457). Every problem payload includes:
- `type`: Stable URI identifying the problem class, or `"about:blank"` when the status code fully describes the condition.
- `title`: Short, human-readable summary of the problem type (constant for a given `type`).
- `status`: HTTP status code matching the response header.
- `detail`: Occurrence-specific description for debugging (omitted on internal 500 errors to avoid leaking implementation details).
- `instance`: Percent-encoded request URI path (query parameters stripped to protect tokens and privacy).
- Extension members: `request_id` (matching `X-Request-ID`), `errors` (on 422 errors, listing sanitized `{type, loc, msg, ctx}` entries without echoing user input), and `retry_after` (on 429 and 503 responses, matching `Retry-After`).

### Problem Types Reference

The complete catalog of typed problems declared in `app/core/errors.py`:

| Problem Type Identifier (URI suffix) | HTTP Status | Trigger Condition and Semantics |
|---|---|---|
| `validation-error` | 422 | Schema validation failure, forbidden unknown field, out-of-bounds parameter, or unparseable Unicode. |
| `malformed-request` | 400 | Request body cannot be parsed as JSON syntax or cannot be decoded as UTF-8 text. |
| `unsupported-media-type` | 415 | Request payload submitted with unsupported `Content-Type`. Carries `Accept: application/json`. |
| `body-too-large` | 413 | Request body exceeds configured `MAX_REQUEST_BODY_BYTES` (default 1 MiB). |
| `rate-limited` | 429 | Rate limit budget exhausted. Carries `Retry-After` seconds and draft RateLimit headers. Also the answer of the daily limits on failed payments (`/pay`) and on orders that ended unpaid (`POST /orders`), whose `Retry-After` can be hours. |
| `service-overloaded` | 503 | Worker reached `MAX_IN_FLIGHT_REQUESTS` capacity. Sheds request with `Retry-After: 1`. |
| `idempotency-key-missing` | 400 | Mutating order, payment, or refund route missing mandatory `Idempotency-Key` header (or key length not 8 to 255 chars). |
| `idempotency-key-reused` | 422 | Stored `Idempotency-Key` reused with a differing request body or parameter payload. |
| `idempotency-key-in-use` | 409 | Identical `Idempotency-Key` currently undergoing active processing by a concurrent worker. |
| `payment-attempt-unresolved` | 409 | An unresolved (`unknown`) payment attempt or an unresolved refund attempt is older than 23 hours and can no longer be retried at the provider; check the order or payment refunds after reconciliation. |
| `payment-declined` | 422 | Payment provider refused the transaction. The answer to a decline is always "Your card was declined."; the reason (insufficient funds, wrong CVC) is only logged. |
| `insufficient-stock` | 409 | Requested quantity exceeds available inventory during cart operations or order placement. The cart add and update routes' 409 response carries `available` (units in stock) and `requested` (the requested line total). |
| `account-inactive` | 403 | The token is valid but the account is deactivated. (An unverified email blocks `POST /orders` with a plain 403, type `about:blank`.) |

## HTTP Status Codes

The API strictly adheres to RFC 9110 status code semantics:
- **201 Created + Location:** Returned by POST endpoints that instantiate persistent resources (`POST /api/v1/orders`, `POST /api/v1/users/addresses`, `POST /api/v1/admin/products`, `POST /api/v1/admin/products/{product_id}/variants`, `POST /api/v1/admin/categories`). The `Location` header points to the newly created resource path; CORS exposes it to browser clients.
- **202 Accepted:** Returned by `POST /api/v1/users/register`. The server accepts the registration request asynchronously regardless of whether the email is already registered, completely preventing account enumeration.
- **204 No Content:** Deleting an address (`DELETE /api/v1/users/addresses/{id}`) or a product (`DELETE /api/v1/admin/products/{id}`). Contains no body. `DELETE /api/v1/cart` and `DELETE /api/v1/cart/items/{product_id}` return 200 with the updated cart.
- **400 vs 409 vs 422:**
  - `400 Bad Request`: Syntactically invalid payloads (non-JSON body, unreadable text), missing or invalid `Idempotency-Key` format, or invalid Stripe signature HMAC.
  - `409 Conflict`: Request conflicts with current resource or inventory state (`insufficient-stock`, `idempotency-key-in-use`, `payment-attempt-unresolved`, an invalid order status transition, cancelling an order that is paid or no longer new (or, with `Retry-After: 60`, one whose payment attempt is still in progress or could not be closed at Stripe), replaying a webhook event that has not failed). Also returned for ordering a variant-enabled product without selecting a variant, exceeding `MAX_PENDING_ORDERS_PER_USER` or `MAX_UNPAID_UNITS_PER_PRODUCT`, ordering a cart that another request has already ordered, a payment attempt sent while an earlier one of the order may still go through (`Retry-After: 5`, nothing is charged), a new payment attempt (`/pay` or `/checkout-session` with a new `Idempotency-Key`) on an order placed more than `UNPAID_ORDER_EXPIRE_MINUTES` ago (a retry with the key of an earlier attempt is still served), retrying an admin refund on a settled payment (also the loser of two concurrent refunds of a flagged payment, whose whole amount the other one took: `detail` "This payment has already been fully refunded"), attempting to refund a disputed payment, when `/pay` cannot apply a payment success, when the last active administrator requests erasure, when a new or changed address equals another active address of the user, when the user already has 50 active addresses, or when another request made a different address the default at the same time.
  - `422 Unprocessable Content`: Syntactically well-formed JSON violating domain constraints (unknown properties, negative prices, order total exceeding 21,474,836.47 or below Stripe's minimum charge for the store currency (0.50 USD, 0.50 EUR, 0.30 GBP and others; `MINIMUM_CHARGE` in `app/core/currencies.py`), non-finite numbers, JSON depth exceeding 64, failed regex, `idempotency-key-reused`, or declined cards).
- **401 vs 403:**
  - `401 Unauthorized`: Missing, invalid, expired, or revoked Bearer token, or invalid login credentials. Includes `WWW-Authenticate: Bearer` challenge.
  - `403 Forbidden`: Authenticated identity lacks permission (non-admin accessing `/admin`), or account is inactive (`account-inactive`).
- **413 Content Too Large:** Payload exceeds size ceiling.
- **415 Unsupported Media Type:** Sent with `Accept` header specifying accepted types (`application/json`, or `application/merge-patch+json, application/json` for PATCH). A PATCH request submitting a `+json` media type other than merge-patch returns 415.
- **429 Too Many Requests:** Rate limit exhausted. Response includes `Retry-After: <seconds>` and IETF draft `RateLimit` / `RateLimit-Policy` headers.
- **503 Service Unavailable:** Overload shedding (`Retry-After: 1`), Redis outage during token/login checks (`Retry-After: 30`), Redis outage while the mails to an address cannot be counted (registration, password reset request, verification resend; `Retry-After: 30`), Redis outage during cart reads or mutations, logout, password reset or password change (`Retry-After: 5`), adding to a cart while Redis has used 80% of its memory (`Retry-After: 5`), a payment provider timeout (`Retry-After: 5`), database unavailability, or a row that another request holds for more than 5 seconds (`Retry-After: 5`).

## Idempotency Controls (`Idempotency-Key`)

Financial and mutating order endpoints enforce the IETF draft `Idempotency-Key` specification (`draft-ietf-httpapi-idempotency-key-header`):

- **Enforced Routes:** `POST /api/v1/orders`, `POST /api/v1/orders/{order_id}/pay`, `POST /api/v1/orders/{order_id}/checkout-session`, `POST /api/v1/orders/{order_id}/refund`, and `POST /api/v1/admin/payments/{payment_id}/refund`.
- **Format Requirements:** A string of 8 to 255 characters (a UUID is a good choice), compared exactly as sent: it is not parsed as the draft's quoted string, so quotes around it are part of the key. Missing or out-of-range headers immediately receive 400 `idempotency-key-missing`.
- **Payload Fingerprinting:** On `POST /orders`, `/pay` and `/checkout-session`, a canonical SHA-256 fingerprint is generated from validated payload fields. Replaying the identical key with different payload parameters triggers 422 `idempotency-key-reused`. The two refund routes record `(payment_id, idempotency_key)` and the sent `amount` (`refund_attempts`) before calling Stripe: reusing a key with a different amount on `POST /orders/{id}/refund` triggers 409 `idempotency-key-in-use` without calling Stripe, retries resend the stored amount, and Stripe compares parameters on its side too (answering 409 `idempotency-key-in-use` on conflict). `/pay` and `/checkout-session` answer the same 409 when Stripe reports such a key conflict. A payment key whose request died before the provider answered (its attempt left "processing") is answered 409 with `Retry-After` for `PAYMENT_ATTEMPT_STALE_AFTER_MINUTES`; after that, on `/pay`, `/checkout-session`, `/refund`, and `/admin/payments/{payment_id}/refund`, an unresolved attempt is retried at Stripe with the same provider key for up to 23 hours from the attempt's creation (past 23 hours, retries answer 409 `payment-attempt-unresolved` without `Retry-After`).
- **Cancelling an order:** the customer's cancellation (`POST /orders/{id}/cancel`) closes the order's open payment attempts at Stripe first (a Checkout Session is expired, a PaymentIntent cancelled) and only then cancels the order and returns the stock. When an attempt was sent less than `PAYMENT_ATTEMPT_STALE_AFTER_MINUTES` ago (an open Checkout Session does not count), its outcome is unknown or Stripe does not confirm that it is closed, the answer is 409 with `Retry-After: 60` and nothing changes. An admin's cancellation (`PUT /orders/{id}/status`) does not depend on Stripe: it closes the attempts after the commit, and a payment that still goes through is flagged for manual review. It returns the stock, except that of an order already `sent`.
- **Placing an order:** two `POST /orders` of one account run one after the other (a lock on the user's row), and one state of the cart gives one order: a second request with another key gets 409, while the same key gets the first order. If the cart could not be emptied after the order (a Redis failure), a new order is possible once the cart is changed or the first order is cancelled.
- **Concurrent In-Flight Locks:** If a request arrives while an identical key is already being processed, the server yields 409 `idempotency-key-in-use`.
- **Retention and TTL:**
  - Order creation keys are retained in PostgreSQL for `IDEMPOTENCY_KEY_TTL_HOURS` (default 24 hours). Periodic Celery cleanup tasks clear expired keys to allow reuse while preserving order history.
  - Payment-attempt keys are kept on the attempt row so settled outcomes replay indefinitely; forwarded to Stripe as `{kind}-order-{order_id}:{key}` (or `{kind}-order-{order_id}:sha256:{sha256(key)}` when `{kind}-order-{order_id}:{key}:confirm` would exceed Stripe's 255-character limit). Refund attempts are kept in `refund_attempts` with the sent amount and `refund_id` once known. Retries of an unresolved payment or refund attempt are sent to Stripe only within 23 hours of creation (a margin under Stripe's 24-hour key retention).

## Strict Input Validation

The API enforces strict data hygiene on all inputs:
- **Unknown Field Rejection:** All request models inherit `RequestBody` with Pydantic `extra="forbid"`. Submitting unrecognized JSON keys yields 422 with type `extra_forbidden`.
- **Monetary Precision:** Monetary amounts are accepted and returned as exact decimal strings with ASCII digits only (e.g. `"19.99"`), never floating-point numbers. Currencies are validated against ISO 4217 uppercase alpha-3 codes (`settings.STORE_CURRENCY`, e.g. `"USD"`). Order totals are capped at 21,474,836.47 to match payment column limits.
- **Booleans and Dates:** A boolean field takes only `true` or `false` (`"true"`, `"yes"` and `1` are 422). `start_date` and `end_date` of `GET /api/v1/admin/orders` take an ISO 8601 date and time with a UTC offset, not a Unix timestamp.
- **Blank Text:** Spaces around street, city, state, country, full name, category name and product name and description are dropped before the length limits are checked, so a value made of spaces is 422. A postal code needs at least one letter or digit. `payment_method_token`, `confirmation_token` and the replayed webhook `event_id` are at most 255 characters.
- **Token and Text Lengths:** `refresh_token` and the `token` of a mailed link are at most 8192 characters, the `reason` of a data request at most 1000.
- **Privacy Policy and Consent:** `POST /legal/consent` needs `marketing_consent`; `privacy_policy_accepted` is optional and can only be `true` (`false` is 422). It records that the policy version in force was acknowledged, once per version. Registration needs `privacy_policy_accepted: true`; `gdpr_consent` is not needed any more, accepted and ignored.
- **Phone Numbers:** An account's phone number may contain spaces, hyphens, dots and brackets, which are removed; it must start with `+`.
- **Free-Form JSON Constraints:** Free-form JSON payloads enforce a maximum nesting depth of 64 levels and reject non-finite numbers (NaN, Infinity) with 422. Price filter parameters are bounded.
- **Timezone Awareness:** Timestamps must be ISO 8601 strings with explicit UTC offsets (`UTCDatetime`). Database records are stored in UTC.
- **Character Sanitization:** NUL bytes (`\x00`) and lone Unicode surrogates (`\ud800` through `\udfff`) are rejected with 422 across request bodies, URL paths, query parameters, and form fields before touching PostgreSQL.

## Pagination and Sorting

Collection endpoints consume standardized query parameters:
- `page`: Page index (1-based integer, default 1, bounded to 32-bit signed integer).
- `size`: Items per page (default 20, minimum 1, maximum 100).
- `GET /api/v1/products` filters: `in_stock=true` lists a product that has an active variant only when an active variant has stock (the product's own stock is ignored then), and a product without an active variant when its own stock is above zero; `in_stock=false` does not filter. `characteristics` is a JSON object of name to value, e.g. `{"color": "red", "waterproof": true}`; strings, numbers and booleans match the stored value (5 also matches 5.0), and any other value is 422. `min_price` and `max_price` find a product with active variants when one variant's price is in the range (a variant without its own price has the product's), and `price_asc` and `price_desc` sort it by its lowest variant price; the `price` in the list is still the product's own.
- `sort_by`, `sort_order`: on the account lists, categories, admin payments, webhook events and discrepancies, `sort_by` is a field name and `sort_order` is `asc` (default when `sort_by` is given) or `desc`; without `sort_by`, or with an unknown field, each list keeps its own default order (newest first for orders, payments and webhook events; by id for addresses and categories; oldest detected first for discrepancies). `GET /api/v1/products` takes one combined `sort_by` (`name_asc`, `name_desc`, `price_asc`, `price_desc`, `created_at_asc`, `created_at_desc`), and any other value is 422. `GET /api/v1/admin/orders` also takes one combined `sort_by`, `<field>_asc` or `<field>_desc` with the field one of `id`, `created_at`, `updated_at`, `total_amount`, `status`, `payment_status` (`sort_order` is ignored there); any other value is 422, and without it the list is newest first.

## Limits and Rules a Client Must Handle

Each operation in the OpenAPI document lists every status it can answer and the rule behind it (the description of the response, or the paragraph of the operation); the defaults below are those of `app/core/config.py`.

| Area | Rule (setting, default) | Outcome |
|---|---|---|
| Rate limits | `RATE_LIMIT_DEFAULT` 300/minute; `RATE_LIMIT_SEARCH` 60/minute (`GET /products/search`, and `GET /products` with `search_query`, on one count); `RATE_LIMIT_CHECKOUT` 10/minute per user (`POST /orders`, `/pay`, `/checkout-session`); `RATE_LIMIT_AUTH` 20/minute per client address (register, login, password change, reset and token check, email verification and its resend, `POST /legal/data-request`); `RATE_LIMIT_GUEST_CART` 100/hour per address (new guest carts); `RATE_LIMIT_CONSENT` 10/hour per user | 429 with `Retry-After` |
| Failed logins | `RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL_AND_ADDRESS` 10 per 15 minutes, `RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL` 100/hour, which does not apply at an address the account was logged in from (or its password reset from) within `REFRESH_SESSION_MAX_DAYS`; counted for the canonical form of the email; also counted for the password check of a deletion request and of a password change | 429 with `Retry-After`, even for the right password; 503 (`Retry-After: 30`) while Redis cannot count them |
| Mails to one address | At most 3 of a kind (registration, verification, password reset) in 15 minutes, whoever asks | Registration and reset answer as usual and send nothing; the verification resend is 429 with `Retry-After`; 503 (`Retry-After: 30`) while Redis cannot count them |
| Unconfirmed accounts | An account whose email is not confirmed within 30 days of registration is deleted, unless it has an order | The address can be registered again |
| Cart | At most `CART_MAX_LINES` (100) different lines, `GUEST_CART_MAX_LINES` (20) for a guest; a line's quantity cannot exceed the stock; a product with variants needs `variant_id`; an account cart lives `REDIS_CART_TTL_DAYS` (30), a guest cart `REDIS_GUEST_CART_TTL_DAYS` (7) | 409 (`insufficient-stock` for stock); 503 with `Retry-After: 5` when the cart store is down, or when something is added while it has used 80% of its memory |
| Placing an order | Verified email, full name and phone; an active address of the user; `MAX_PENDING_ORDERS_PER_USER` (10) unpaid orders at most; `MAX_UNPAID_UNITS_PER_PRODUCT` (20) units of one product, all variants together, in unpaid orders at most; fewer than `MAX_LAPSED_ORDERS_PER_DAY` (10) orders placed within 24 hours that were cancelled unpaid, by the expiry or by the user; total between `MINIMUM_CHARGE` of the store currency (0.50 USD) and 21,474,836.47, and above zero in any currency | 403, 400, 404, 409, 422 as listed on `POST /orders`; 429 with `Retry-After` for the lapsed orders |
| Failed payments | A user with `MAX_FAILED_PAYMENTS_PER_DAY` (10) failed `/pay` attempts within 24 hours, on any order, cannot start another; the hosted Checkout page is not counted | 429 with `Retry-After` |
| Addresses | At most 50 active addresses for a user; no two active addresses of a user with the same street, city, state, postal code and country (on create and on update); at most one default: the first address, one sent with `is_default: true` (the previous default is unset), or, when the default is deleted, the newest remaining one; `is_default: false` on the default leaves the user without one; of two requests that change the default at the same time, the later is refused | 409 |
| Unpaid orders | Cancelled, and their stock returned, `UNPAID_ORDER_EXPIRE_MINUTES` (30) after they were placed, an open Checkout Session or an unfinished 3D Secure step included (it is closed at Stripe once it is `PAYMENT_ATTEMPT_STALE_AFTER_MINUTES` old); a new payment attempt after that is 409 | 409 |
| Payment attempts | One open attempt per order; another is 409 for up to `PAYMENT_ATTEMPT_STALE_AFTER_MINUTES` (5) after the attempt was last sent. After that the earlier attempts are closed at Stripe before the new one is sent; when one of them is paid, is being paid or cannot be checked, the answer is 409 and nothing is charged. A Checkout Session expires `CHECKOUT_SESSION_EXPIRE_MINUTES` (60) after the attempt (the response's `expires_at`), or earlier when its order is cancelled or expires | 409 (`Retry-After` where the attempt is still being processed, 5 where an earlier one could not be closed, 60 on the cancel) |
| Passwords | A password being set (`POST /users/register`, `POST /users/me/password`, `POST /users/password/reset/confirm`): at least 8 characters and at most **72 bytes** in UTF-8, counted on its NFC form; one non-ASCII character takes 2 to 4 bytes, so 72 characters is the limit only for ASCII text. Not a commonly used password and not one derived from the account's email. The `description` of the field in the OpenAPI document says the same; `maxLength` is not set, because it counts characters. Login never rejects a password for its length | 422 with the rule in the error when setting one; a login with a longer password is a wrong password (401) |
| Tokens in emails | Verification link `EMAIL_VERIFICATION_TOKEN_EXPIRE_HOURS` (48); reset link `PASSWORD_RESET_TOKEN_EXPIRE_MINUTES` (60) and single use | 400 |
| Data requests | `request_type` is `export` or `deletion`, anything else is 422; the mails of both are sent after the response; an export is built in the background as a zip archive and downloaded with `GET /legal/data-export/{request_id}` by the account that asked, for `GDPR_EXPORT_EXPIRY_HOURS` (24); while one is being built or can be downloaded, a new export request answers its id; a download while it is built is 409 (`Retry-After: 60`), a failed, expired or unknown one is 404, and when the export cannot be queued the request is 503 (`Retry-After: 30`); a deletion deactivates the account at once, cancels its new, unpaid orders (stock returned, open payment attempts closed at the provider; paid orders are kept) and anonymises it after `DATA_DELETION_GRACE_PERIOD_DAYS` (1); it also deletes the account's export archives at once, without recovery (a ready one can no longer be downloaded, one being built is discarded); the only active administrator cannot be erased | 409, 404, 503 |
| Stock edits | An admin `PUT` or `PATCH` that sets `stock_quantity` (product or variant) needs `If-Match` with the current ETag | 428 without it or with `*`; 412 when the stock changed since the ETag was read (refetch, then retry) |
| Admin statistics | `GET /admin/stats` is cached 5 minutes. `total_revenue` leaves out refunds and lost disputes; `average_order_value` and the revenue of a product are at the prices ordered | stale by up to 5 minutes |
| Payment reconciliation | A run (daily, or queued by `POST /admin/reconciliation/run`) compares at most `RECONCILIATION_MAX_PAYMENTS` (200) payments of the last `RECONCILIATION_WINDOW_DAYS` (7) days, those compared longest ago (or never) first, so the rest of the window comes round on the next runs; with `order_id` it compares that order's payments whatever their age, under the same cap, and answers the result | `truncated: true` in the result: more payments than the cap, the rest wait for a later run |

## Caching and Conditional Requests (ETag)

Entity tags provide strong cache validation (SHA-256 digest of response model JSON):
- **Read Validation (`If-None-Match`):** Supported by `GET /api/v1/products/{product_id}` and `GET /api/v1/admin/products/{product_id}/variants/{variant_id}`. If the client holds a matching tag, the server responds with 304 Not Modified without a response body. A product's ETag covers what its response shows, so it changes with a variant's creation or update, and with stock moved by an order, a cancellation or the expiry task. `GET /products/{id}` returns `has_variants` and the active `variants` (id, sku, attributes, price, currency, stock_quantity); `GET /products` and `GET /products/search` carry `has_variants` on each item. For a product with variants the `price` and `stock_quantity` of the parent are not the purchasable values: adding it to the cart without a `variant_id` is answered 409, and each variant carries its own price and stock. The admin `PUT` and `PATCH` of a product check `If-Match` against the same tag as the detail `GET` (a product with variants is hashed together with them), so the tag read from `GET /products/{id}` is the one to send back.
- **Optimistic Concurrency (`If-Match`):** Supported by `PUT` and `PATCH` endpoints for products and variants. If the submitted `If-Match` tag does not match the current database state, the mutation is refused with 412 Precondition Failed, returning the latest ETag (the `PUT` and the `PATCH` both list the 412 and its `ETag` header in the document). The header matches `*` only alone; a malformed field matches nothing and returns 412. A body that sets `stock_quantity` requires `If-Match` with the current ETag (from `GET /admin/products/{id}`, which also shows deactivated products, or `GET /admin/products/{id}/variants/{variant_id}`): without it, or with `*`, the answer is 428 Precondition Required and nothing changes. Orders, cancellations and the expiry task move the stock, so a value from a form read earlier would undo the sales made since. Other fields can still be updated without `If-Match`.

## JSON Merge Patch (RFC 7396)

Partial updates on `PATCH /api/v1/users/me`, `PATCH /api/v1/users/addresses/{id}`, `PATCH /api/v1/admin/products/{id}`, and `PATCH /api/v1/admin/products/{id}/variants/{id}` implement RFC 7396 semantics:
- Request headers must declare `Content-Type: application/merge-patch+json` or `application/json`. Submitting any other `+json` media type returns 415.
- Properties included in the patch replace stored values.
- Merging is one level deep: an object value (`characteristics`, `attributes`) replaces the stored one whole; send the complete object. This is a deliberate difference from RFC 7396's recursive merge.
- Explicit `null` clears nullable fields (attempting to set a required, non-nullable field to `null` yields 422).
- Properties omitted from the payload remain completely unmodified.
- `PATCH /api/v1/users/me` records timestamped consent audit entries when marketing consent changes. Consent changes (these and `POST /api/v1/legal/consent`) are limited per user by `RATE_LIMIT_CONSENT` (default `10/hour`), answering 429 over the limit; the stored `user_agent` is truncated to 512 characters.

## HEAD Method Semantics

Per RFC 9110 sections 9.1 and 9.3.2, every GET endpoint transparently supports `HEAD` via `HeadMiddleware`. The server executes identical routing, authentication, dependencies, rate limits, and ETag checks, returning matching headers (including accurate `Content-Length`) while stripping the body bytes. The `Allow` response header on 405 Method Not Allowed errors includes `HEAD` whenever `GET` is supported.

## Rate Limiting Headers

Rate limits are evaluated atomically per route template using Redis Lua scripts:
- Keyed by user ID for authenticated requests, or client IP address (evaluating `settings.TRUSTED_PROXIES` from right to left, and grouping IPv6 traffic into `/64` subnets).
- Every counted response, whatever its status (2xx, 4xx such as 401, 404 and 422, and 429), includes draft IETF RateLimit headers:
  - `RateLimit-Policy: "<policy_name>";q=<quota>;w=<window_seconds>` (e.g. `"default";q=300;w=60`)
  - `RateLimit: "<policy_name>";r=<remaining>;t=<seconds_to_replenish>`
- Exceeded limits trigger HTTP 429 with `Retry-After` matching the remaining window seconds.
- A login refused for too many failed attempts (429) names the failed-login policy that refused it, `login_failures_per_email_and_address` or `login_failures_per_email`, instead of the route's `auth` policy.

## Frontend Contract for E-mail Links

Verification and password-reset workflows follow the OWASP Forgot Password Cheat Sheet:
- The backend dispatches emails with URLs pointing to the configured `FRONTEND_URL`:
  - Email verification: `https://<frontend>/verify-email?token=<url_encoded_token>`
  - Password reset: `https://<frontend>/reset-password?token=<url_encoded_token>`
- **Security Requirement:** Frontend web applications hosting these paths must serve `Referrer-Policy: no-referrer` to prevent query tokens from leaking across outbound links or third-party asset requests.
- The frontend extracts the token from the query string and submits it in the JSON body of `POST /api/v1/users/verify-email` or `POST /api/v1/users/password/reset/confirm`. The backend exposes no GET route accepting credential tokens.

## Stripe Webhook and Checkout Flow

Webhooks go through an inbox: an event is stored in the database before it is acknowledged, then processed by a worker and retried. While the application is down Stripe repeats the delivery, for up to three days; an event lost beyond that is found only by the reconciliation.

```mermaid
sequenceDiagram
    autonumber
    actor Customer
    participant API as FastAPI Backend
    participant DB as PostgreSQL
    participant Worker as Celery Worker
    actor Stripe as Stripe Gateway

    Customer->>API: POST /orders (Idempotency-Key: k1)
    API->>DB: Deduct inventory & persist Order (status: new)
    API-->>Customer: 201 Created (Location: /orders/42)
    Customer->>API: POST /orders/42/pay (Idempotency-Key: k2, amount, confirmation_token or payment_method_token)
    API->>Stripe: Create & confirm PaymentIntent (pay-order-42:k2, confirm=true)
    Stripe-->>API: Status: requires_action, processing or succeeded
    API-->>Customer: 200 OK: Payment details (client_secret while the attempt is open)
    Stripe->>API: POST /orders/webhooks/stripe (HMAC Signature)
    Note over API: Verify signature & store event
    API->>DB: INSERT INTO webhook_events (event_id)
    API->>Worker: Enqueue process_stripe_event
    API-->>Stripe: 200 OK: {"status": "received"}
    Worker->>DB: Mark the payment paid, confirm the Order & insert ledger record
```

The webhook endpoint (`POST /api/v1/orders/webhooks/stripe`) operates without Bearer authentication. It verifies payload authenticity via the `Stripe-Signature` header and HMAC-SHA256 secret. A missing or wrong signature is 400, and so is a verified event of the other Stripe mode (a test event when `STRIPE_SECRET_KEY` is a live key, or the reverse). Valid events are inserted into the `webhook_events` database table. Duplicate event deliveries are acknowledged with 200 OK (`{"status": "already_processed"}`). An asynchronous Celery task executes state reconciliation and updates the payment ledger. Each stored delivery writes one log line, `Stripe event <id> (<type>) stored`, carrying the request id.

The handled event types are `payment_intent.succeeded`, `payment_intent.payment_failed`, `payment_intent.canceled`, `checkout.session.completed`, `checkout.session.async_payment_succeeded`, `checkout.session.async_payment_failed`, `checkout.session.expired`, `refund.created`, `refund.updated`, `refund.failed`, `charge.refunded` the five `charge.dispute.*` events (`created`, `updated`, `closed`, `funds_withdrawn`, `funds_reinstated`) and the two `radar.early_fraud_warning.*` events (`created`, `updated`), which are recorded for admin review.

### Paying with a PaymentIntent

`POST /orders/{id}/pay` takes `amount` (the order total), an optional `currency` (the order's) and **either** `confirmation_token` (`ctoken_...`, from `stripe.createConfirmationToken()`, recommended) **or** `payment_method_token` (`pm_...`, legacy PaymentMethod id from Stripe.js or Elements). New attempts create and confirm the PaymentIntent in a single Stripe request (`confirm=true`) using the attempt's provider idempotency key; unresolved attempts created before 7.1.0 that already hold an unconfirmed PaymentIntent id still complete via `:confirm` on retry. The order is the one in the path and every charge goes through Stripe, so the body names neither: sending both tokens or neither, or sending `order_id` or `payment_method`, is a 422.

The PaymentIntent carries `order_id` and `payment_id` in its metadata, so its webhook events find the attempt even when Stripe's answer to `/pay` was lost, and the order is paid (or the charge is flagged when the order was cancelled or paid by another attempt). `client_secret` is set only while the attempt can still be completed in the browser: it is `null` once the attempt is paid, or has failed and is closed at Stripe. A declined PaymentIntent, or one whose 3D Secure step failed, is cancelled at Stripe, so its `client_secret` takes no other card; the customer tries again with a new `Idempotency-Key`. Repeating the key of a charge that did not pay the order (it was flagged for a refund) answers the original 409.

### Checkout payments

`POST /orders/{id}/checkout-session` puts `order_id` and `payment_id` in the metadata of the session, and the live provider copies it onto the session's PaymentIntent. A `payment_intent.succeeded` event therefore finds its attempt even before `checkout.session.completed` has stored the PaymentIntent id, and alone settles the order; `checkout.session.completed` arriving afterwards changes nothing (the same holds in the other order). Both ids in the metadata must agree with one attempt that still holds the placeholder id, so the metadata alone is not trusted. A `payment_intent.payment_failed` for a Checkout attempt (a decline on the hosted page) is only logged: the customer can retry on the same open session, so the attempt and the order stay untouched until the session itself completes or expires. The hosted page takes cards only, as `/pay` does, whatever other payment methods are enabled in the Stripe Dashboard.

### Refunds

`POST /orders/{id}/refund` records its refund with source `admin` even when the refund webhook is processed first (the webhook records it as `provider`, and the admin call corrects it; a webhook never changes the source of an existing row). Both `POST /orders/{id}/refund` and `POST /admin/payments/{payment_id}/refund` record each attempt in `refund_attempts` before calling Stripe so retries with the same `Idempotency-Key` resend the amount sent first (409 `idempotency-key-in-use` if the key is reused with a different amount) and unresolved attempts cannot be retried past 23 hours (409 `payment-attempt-unresolved`). `POST /orders/{id}/refund` repeated with the key of a refund that is already recorded answers that refund, at any time and also after a full refund, without calling Stripe. Error text from Stripe is not passed to clients on `/pay`, `/checkout-session`, `/refund` and `POST /admin/payments/{payment_id}/refund`: the response carries a fixed message (for an amount above what is left, the refundable amount of the payment taken from our own records) and the provider's text goes to the log.

### Disputes

Orders carry `dispute_status`, the status of the latest dispute on any of their payments, `null` when there is none. It appears in `GET /orders/{id}`, in the order history and in `GET /admin/orders`. `GET /admin/orders?has_dispute=true` lists the orders whose dispute is open or lost, `false` those without one. One log line is written when a dispute is first seen and each time its status changes. A lost dispute only flags the order (its `payment_status` becomes `refunded`): it is not cancelled and its stock is not returned. The manager corrects stock by hand with `PUT` or `PATCH /admin/products/{id}` (`stock_quantity`) or `/admin/products/{id}/variants/{variant_id}`.

A dispute's `status` may also be `appeal_needs_response` or `appeal_under_review` (a chargeback being appealed); both count as open. `GET /orders/{order_id}/payments` (admin) shows each dispute's `evidence`, what the last `charge.dispute.*` event reported: `due_by`, `has_evidence`, `past_due`, `submission_count` and `submission_method` (`manual`, `smart_disputes`, `not_submitted`; Stripe may add values). It is `null` until an event carried it. Evidence itself is submitted in the Stripe Dashboard.

### Early fraud warnings

Stripe Radar's `radar.early_fraud_warning.created` and `.updated` events are stored per payment, by warning id. `GET /orders/{order_id}/payments` lists them under each payment's `fraud_warnings` (`id`, `fraud_type`, `actionable`, `reported_at`), and `GET /admin/payments` returns `has_fraud_warning` and accepts `has_fraud_warning=true|false`. A warning changes nothing by itself: the order, its payment status and its refunds stay as they are, and no refund is issued automatically. An admin reviews the warning in the Stripe Dashboard and decides.

See also: [SECURITY.md](../SECURITY.md), [ARCHITECTURE.md](ARCHITECTURE.md), [PERFORMANCE.md](PERFORMANCE.md), [RESILIENCE.md](RESILIENCE.md), [reports/T3-schemathesis.md](reports/T3-schemathesis.md).
