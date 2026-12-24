# Architecture and System Design

Architecture is the art of deciding which trade-offs you would prefer to defend at 3 a.m. This document describes the structural boundaries, data flows, and design principles of the FastAPI e-commerce backend.

## System Overview and Boundaries

The platform is a headless, production-ready e-commerce backend exposing a uniform REST API. The codebase intentionally contains no frontend user interface; customer web shops and administrative tools integrate externally via JSON endpoints over TLS. The core system boundary comprises an asynchronous FastAPI web application running on Uvicorn, backed by PostgreSQL 18 for relational ACID persistence and Redis 8.12 for caching, rate limiting, and task queues. Asynchronous background jobs, scheduled maintenance, and webhook ingestion run through Celery workers and a Celery beat daemon. External third-party boundaries are confined to Stripe (for card payments, payment intents, checkout sessions, refunds, and webhooks) and an SMTP relay (for transactional customer and administrative email notifications).

## Component and Container Architecture

Incoming client requests pass through a reverse proxy terminating TLS before reaching the FastAPI ASGI application stack. Middlewares execute in the reverse order of their registration in `app/main.py` (Starlette wraps each middleware around the previous stack, executing the outermost layer first):

```mermaid
flowchart TD
    Client["Client (Browser / Native)"] --> Proxy["Reverse Proxy, not part of docker-compose.yml (TLS Termination)"]
    Proxy --> M1

    subgraph ASGI ["FastAPI Application Pipeline"]
        direction TB
        subgraph Middlewares ["Middleware Stack (Execution Order)"]
            direction TB
            M1["1. SecurityHeadersMiddleware (HSTS, CSP, CORP, COOP)"]
            --> M2["2. RequestContextMiddleware (X-Request-ID, Traceparent)"]
            --> M3["3. AccessLogMiddleware (one JSON access line per request)"]
            --> M4["4. CORSMiddleware (Origins, Allowed Headers, Exposed Headers)"]
            --> M5["5. InFlightLimitMiddleware (only when MAX_IN_FLIGHT_REQUESTS is set)"]
            --> M6["6. ForwardedClientMiddleware (TRUSTED_PROXIES Client Extraction)"]
            --> M7["7. BodySizeLimitMiddleware (MAX_REQUEST_BODY_BYTES, 413)"]
            --> M8["8. RateLimitFieldsMiddleware (RateLimit fields on every counted response)"]
            --> M9["9. HeadMiddleware (RFC 9110 9.3.2 GET Execution)"]
        end
        Middlewares --> Dependencies["Global Dependencies (rate_limit, reject_unusable_text, check_patch_media_type)"]
        Dependencies --> Routers["API Routers (app/api/v1: orders, cart, catalog, users, admin, legal)"]
        Routers --> Services["Domain Services (app/services: orders, payments, webhooks, email)"]
    end

    Services --> DB[(PostgreSQL 18)]
    Services --> Cache[(Redis 8.12)]
    Services --> StripeExt[Stripe API]

    subgraph AsyncWorkers ["Background Processing Stack"]
        direction TB
        Beat["Celery Beat (Periodic Cron Scheduler)"] -->|Publishes Scheduled Jobs| Cache
        Worker["Celery Worker (Task Consumer)"] -->|Pulls Queued Jobs| Cache
        Worker --> DB
        Worker --> StripeExt
        Worker --> SMTPExt[SMTP Server]
    end
```

### Deployment View

The same image runs in two arrangements. `docker-compose.yml` is for a developer machine and the CI smoke test; it builds the images. [`deploy/compose.prod.yml`](../deploy/compose.prod.yml) is the demo on a VPS at `https://api.nadeko.dev`; it pulls `ghcr.io/nadeko0/fastapi-ecommerce-backend` by release tag and runs the api, the Celery worker, Celery beat, PostgreSQL and Redis as their own Compose project behind the host's Caddy, on networks it does not share with the host's other services. The release flow, the isolation and the rollback are in [DEPLOYMENT.md](DEPLOYMENT.md).

## Order and Payment Flow

Order placement and payment execution enforce strict transactional boundaries and prevent double-charging through unique idempotency keys and asynchronous webhook reconciliation:

```mermaid
sequenceDiagram
    autonumber
    actor Customer
    actor Admin
    participant API as FastAPI Router
    participant DB as PostgreSQL
    participant Redis as Redis Broker
    participant Worker as Celery Worker
    participant Stripe as Stripe API
    participant SMTP as SMTP Server

    Customer->>API: POST /api/v1/orders (Idempotency-Key, shipping_address_id)
    API->>DB: Lock the user's row, then stock rows, FOR NO KEY UPDATE, and insert order (status: new, payment: pending)
    DB-->>API: Commit successful
    API-->>Customer: 201 Created (OrderResponse, Location: /api/v1/orders/{id})

    Customer->>API: POST /api/v1/orders/{id}/pay (Idempotency-Key, amount, currency, confirmation_token or payment_method_token)
    API->>DB: Commit Payment row (placeholder intent id, status: processing)
    API->>Stripe: Close the order's earlier open attempts, then create & confirm PaymentIntent (confirm=true, one idempotency key, order_id and payment_id in the metadata), no transaction open
    Stripe-->>API: PaymentIntent (status: succeeded, requires_action or processing)
    API->>DB: On succeeded mark the payment paid and confirm the order
    API-->>Customer: 200 OK (PaymentResponse)

    Note over Stripe,API: Asynchronous Webhook Notification (settles requires_action and processing attempts, a no-op for one already settled)
    Stripe->>API: POST /api/v1/orders/webhooks/stripe (payment_intent.succeeded)
    API->>DB: Verify signature, INSERT INTO webhook_events (status: received)
    DB-->>API: Event persisted
    API->>Redis: Enqueue process_stripe_event(event_id)
    API-->>Stripe: 200 OK (status: received)

    Worker->>Redis: Consume task (acks_late=True)
    Worker->>DB: SELECT FOR UPDATE order, transition to confirmed, record ledger
    Worker->>DB: UPDATE webhook_events SET status = 'processed'
    Worker->>SMTP: Send confirmation email (after commit)

    opt Refund Flow
        Admin->>API: POST /api/v1/orders/{id}/refund (Idempotency-Key, optional amount)
        API->>Stripe: Create Refund (payment_intent, amount)
        Stripe-->>API: Refund confirmed
        API->>DB: Record PaymentRefund ledger entry (source: admin), update order payment status
        API-->>Admin: 200 OK (RefundResponse)
    end
```

## Webhook Durability Flow

Webhooks represent critical financial state updates and cannot rely solely on the availability of in-memory brokers. Every event is persisted to PostgreSQL before acknowledging receipt to Stripe:

```mermaid
flowchart TD
    Ingress["POST /orders/webhooks/stripe"] --> Verify["Verify Stripe-Signature HMAC"]
    Verify --> Store["INSERT INTO webhook_events (status: 'received')"]
    Store --> Enqueue["Enqueue process_stripe_event to Redis"]
    Enqueue --> Ack["Return HTTP 200 OK to Stripe"]

    Enqueue --> Worker["Celery Worker claims the event (FOR UPDATE SKIP LOCKED)"]
    Worker --> Apply{"Apply event to order & payment ledger"}

    Apply -->|Success| Processed["UPDATE status = 'processed'"]
    Apply -->|Transient Error / Overtaken Attempt| Retry{"Attempts <= STRIPE_EVENT_MAX_RETRIES?"}

    Retry -->|Yes| Retrying["UPDATE status = 'retrying', schedule Celery backoff"]
    Retrying --> Worker
    Retry -->|No| Failed["UPDATE status = 'failed' (Terminal State)"]

    Sweeper["Celery Beat: sweep_stripe_events (Every minute)"] -->|Find received marked Not enqueued, or received/retrying untouched for STRIPE_EVENT_SWEEP_AFTER_MINUTES| Enqueue
    Admin["Admin Replay: POST /admin/webhook-events/{id}/replay"] -->|Reset attempts = 0, status = 'received'| Enqueue
```

## Order Status State Machine

Order statuses transition deterministically according to `ORDER_STATUS_TRANSITIONS` defined in `app/services/orders.py`. Under the business rules, forward transitions into fulfilled states require verified card payment (`PAID_ONLY_STATUSES`):

```mermaid
stateDiagram-v2
    [*] --> NEW: Placed from cart (POST /orders)

    NEW --> CONFIRMED: Payment succeeded, in /pay or via Stripe webhook (Paid only)
    NEW --> CANCELLED: Customer cancels unpaid order or expiry task restocks

    CONFIRMED --> PROCESSING: Admin moves to fulfillment packaging (Paid only)
    CONFIRMED --> CANCELLED: Admin cancels (restocks inventory)

    PROCESSING --> SENT: Admin dispatches shipment (Paid only)
    PROCESSING --> CANCELLED: Admin cancels (restocks inventory)

    SENT --> DELIVERED: Admin records delivery (Paid only)
    SENT --> CANCELLED: Admin cancels (no restock, the goods are on their way)

    DELIVERED --> [*]
    CANCELLED --> [*]
```

## Code Layout

The project follows a modular layered architecture separating transport, domain logic, persistence, and automated verification:

| Directory | Primary Architectural Scope and Responsibilities |
|---|---|
| `app/api/v1` | HTTP transport controllers, route endpoints, dependency injection, and OpenAPI operation schemas across 6 domain modules. |
| `app/core` | Application lifecycle, settings, database engines, security primitives, and custom middlewares. |
| `app/services` | Domain business logic (orders, restock, payment adapters, Stripe webhook handling, reconciliation, and Redis clients). |
| `app/templates` | Jinja2 HTML email templates (`app/templates/email/`) rendered with autoescaping. |
| `app/models` | Declarative SQLAlchemy 2.0 database models defining relational tables, foreign key constraints, and indices. |
| `app/schemas` | Pydantic v2 schemas for strict input parsing (`RequestBody`), response serialization, and RFC 9457 error details. |
| `migrations` | Alembic migration scripts supporting sequential forward upgrades, schema rollbacks, and offline SQL generation. |
| `tests` | Automated test suite covering unit tests, integration suites, property tests (Hypothesis) and an OpenAPI snapshot test. Chaos, fuzzing and load runs were done outside this suite and are described in docs/reports, with the 7.1 load and stand results in [PERFORMANCE.md](PERFORMANCE.md) and [TESTING.md](TESTING.md). |

## Key Architectural Decisions

Because computers excel at arithmetic until asked to add 0.1 and 0.2, and time zones are best left to other people, every technical design decision balances developer ergonomics against strict financial consistency.

### 1. Asynchronous Routes on AsyncSession with Synchronous Celery Code
- **Decision:** HTTP endpoints use `async def` with SQLAlchemy `AsyncSession` and `AsyncRedisService`. Core domain logic (stock locking, payment settlement) is authored as synchronous functions and invoked from routes via `db.run_sync()`, while Celery workers invoke them directly.
- **Alternatives:** Maintaining duplicated async and sync domain services; running async Celery workers; executing all HTTP routes synchronously in Starlette's threadpool.
- **Reason:** Synchronous database operations in async routes block the event loop (see reports/load-testing-3x.md). Dual implementations cause business logic divergence. Reusing synchronous domain functions via `run_sync` provides a single authoritative codebase across HTTP and worker tiers.
- **Consequence:** Async routes must await queries and declare eager loading (`selectinload`/`joinedload`) upfront to prevent `MissingGreenlet` exceptions during serialization.

### 2. UTC Everywhere (`timestamptz`, RFC 3339 `Z`)
- **Decision:** All database timestamp columns use `TIMESTAMP WITH TIME ZONE` (`timestamptz`). Application datetimes are timezone-aware UTC via `app.core.clock.utc_now()`. Wire representations require trailing `Z` suffixes, and date filters reject naive inputs (`AwareDatetime`).
- **Alternatives:** Storing naive UTC datetimes; relying on PostgreSQL `timestamp without time zone`; storing raw Unix epoch integers.
- **Reason:** Naive datetimes produce subtle bugs across daylight saving time (DST) shifts and server migrations. PostgreSQL documentation warns explicitly against `timestamp without time zone`. Wire timestamps ending in `Z` eliminate client-side timezone ambiguity.
- **Consequence:** Clients submitting naive date strings receive HTTP 422. SQLite test harnesses require custom `TypeDecorator` mappings to enforce consistent UTC semantics.

### 3. Money as Decimal and Decimal Strings on the Wire
- **Decision:** Prices, cart and order amounts are stored as `Numeric(10, 2)` and payment and refund amounts as integer cents, handled in Python strictly as `decimal.Decimal` (input is limited to two fraction digits, so it is never rounded), and serialized or deserialized across HTTP boundaries as formatted decimal strings (e.g. `"19.99"`). Raw JSON numbers like `19.99` are rejected.
- **Alternatives:** IEEE 754 binary floating-point numbers; raw integer cents across all API schemas; loose string-or-float coercion.
- **Reason:** Binary floating-point arithmetic introduces precision loss (`0.1 + 0.2 = 0.30000000000000004`) that causes ledger imbalance. String serialization preserves exact decimal representations across disparate client programming languages.
- **Consequence:** Requests passing numeric JSON literals for monetary fields receive HTTP 422. Schema validation uses custom `BeforeValidator` annotations (`Money`, `NonNegativeMoney`, `PositiveMoney`).

### 4. No Response Envelope (AIP-131 Resource Root)
- **Decision:** Successful responses return resource representations directly at the JSON root. List endpoints return page objects (`items`, `total`, `page`, `size`, `has_more`). Global wrapper envelopes (`{success, data, error}`) were removed in v4.0.0.
- **Alternatives:** Wrapping responses in `{data: ...}`; adopting the JSend specification; returning bare JSON arrays for list endpoints.
- **Reason:** Envelopes duplicate standard HTTP protocol semantics (HTTP status codes indicate success; `X-Request-ID` supplies tracing). Google Cloud AIP-131, Microsoft REST Guidelines, and Stripe API standards recommend returning the resource directly. Page objects prevent bare array vulnerabilities and allow backward-compatible metadata expansion (Zalando Guidelines #110 and #248).
- **Consequence:** Client SDKs parse standard HTTP headers and domain models directly without unpacking boilerplate outer objects.

### 5. RFC 9457 Problem Details (`application/problem+json`)
- **Decision:** All HTTP errors (4xx and 5xx) return the standard `application/problem+json` media type containing `type`, `title`, `status`, `detail`, `instance`, and `request_id`. Validation failures include an `errors` array omitting reflected input values.
- **Alternatives:** Custom error dictionaries; plain text responses on HTTP 500; default unformatted FastAPI validation handlers.
- **Reason:** Pre-4.0.0 architectures suffered from inconsistent error envelopes. RFC 9457 establishes machine-readable error contracts. Stable URI identifiers (`ProblemType`) allow programmatic error branching without string parsing. Omitting raw user input prevents accidental reflection of passwords or secrets.
- **Consequence:** Centralized exception handlers rewrite all exceptions and translate OpenAPI schema responses to `application/problem+json`.

### 6. Idempotency-Key with Request Fingerprints
- **Decision:** Mutation endpoints (`POST /orders`, `POST /orders/{id}/pay`, `/checkout-session`, `/refund`, `POST /admin/payments/{payment_id}/refund`) require an `Idempotency-Key` header. Orders and payment attempts are stored with a SHA-256 fingerprint of the operation and the validated request fields next to the key (order keys are unique per user and expire after `IDEMPOTENCY_KEY_TTL_HOURS`; payment keys are unique per order and do not expire (an attempt whose outcome is still unknown is retried at the provider only for 23 hours, Stripe's idempotency window being at least 24)). A refund attempt is recorded in `refund_attempts` with its key and the amount sent, before Stripe is called, so a retry sends the same amount; the key is also forwarded to Stripe, which rejects one reused with different parameters (409 `idempotency-key-in-use`).
- **Alternatives:** Key-only storage without body fingerprinting; client-supplied database nonces; volatile in-memory idempotency caches.
- **Reason:** Network retries or double-submissions must never duplicate payments or inventory decrements. Payload fingerprinting prevents reuse of identical keys with mutated request bodies (returning HTTP 422 `idempotency-key-reused`).
- **Consequence:** A request whose key belongs to an attempt still in flight receives HTTP 409 `idempotency-key-in-use`, with `Retry-After: 5` while that attempt is being processed.

### 7. Store-Then-Process Webhooks with Reconciliation
- **Decision:** Incoming Stripe webhooks are verified via HMAC signature and persisted to `webhook_events` (`status: received`) before returning HTTP 200 to Stripe. Processing runs asynchronously in Celery (`process_stripe_event`). A daily scheduled job reconciles local payments against the Stripe API, taking those compared longest ago first (`payments.reconciled_at`) so that above `RECONCILIATION_MAX_PAYMENTS` the older ones come round on later runs.
- **Alternatives:** Synchronous webhook execution inside the route handler; transient Redis queue ingestion without database persistence; relying entirely on external provider retries.
- **Reason:** Webhook routes must respond within seconds to avoid provider timeouts. Synchronous execution risks event loop stalls. An event stored in PostgreSQL survives broker downtime. Daily reconciliation detects drift from unhandled edge events or administrative portal adjustments.
- **Consequence:** Financial confirmation is eventually consistent. Webhook processing must handle race conditions where an event arrives before the API finishes recording the payment attempt. An attempt, of `/pay` or Checkout, is found by `order_id` and `payment_id` in the PaymentIntent metadata, so `payment_intent.succeeded` alone settles it, also when the answer to `/pay` was lost, and `checkout.session.completed` is then a no-op. A decline on the hosted page is only logged, because the session stays open for a retry. A lost dispute only flags the order (`dispute_status`, payment status `refunded`): it neither cancels it nor restocks, and the manager corrects stock by hand in the admin API.

### 8. Fail-Closed Token Revocation in Redis Answering HTTP 503
- **Decision:** When Redis is unreachable, token blacklist verification cannot complete. The API refuses authenticated requests with HTTP 503 Service Unavailable (`Retry-After: 30`) rather than HTTP 401 Unauthorized or failing open.
- **Alternatives:** Failing open (trusting the unexpired JWT signature); returning HTTP 401 Unauthorized; returning generic HTTP 500 errors.
- **Reason:** Failing open permits revoked or logged-out tokens to execute actions (security review finding F-11). Returning 401 misleads client applications into purging stored credentials and logging users out during transient cache hiccups (RFC 9110 §15.5.2 vs §15.6.4).
- **Consequence:** Redis outages temporarily degrade authenticated operations while preserving client sessions and public catalog access.

### 9. In-Flight Concurrency Limiting (`InFlightLimitMiddleware`)
- **Decision:** `InFlightLimitMiddleware` enforces `MAX_IN_FLIGHT_REQUESTS` per worker process. Surging requests receive an immediate HTTP 503 with `Retry-After: 1` before invoking route handlers or acquiring database connections.
- **Alternatives:** Unbounded Uvicorn socket queues; expanding connection pool sizes indefinitely; relying solely on reverse proxy rate limits.
- **Reason:** Requests beyond the database connection pool's capacity wait for a connection, up to `DB_POOL_TIMEOUT` (30 s). On the 3.x synchronous data access that wait blocked the event loop and stopped the whole process (see reports/load-testing-3x.md). Load shedding maintains low latency and high availability for admitted requests. A request is counted until its response has been sent; its background tasks are not counted.
- **Consequence:** Traffic spikes shed cleanly with standard retry guidance without destabilizing the application or exhausting database memory.

### 10. Strict Input Parsing (`extra = "forbid"`)
- **Decision:** All 27 request body models inherit from `RequestBody` with `model_config = ConfigDict(extra="forbid")`. Any undeclared field in request payloads triggers an HTTP 422 validation failure with error type `extra_forbidden`.
- **Alternatives:** Permissive parsing (`extra="ignore"`); ad-hoc manual validation in service layers; applying strict configuration to response models.
- **Reason:** Silently ignoring misspelled fields (e.g. `"pirce": 10.00`) causes clients to assume values were accepted when they were ignored. Strict rejection also prevents mass-assignment vulnerabilities (such as injecting `role: "admin"`). Response models remain permissive to preserve backward compatibility.
- **Consequence:** Client requests must strictly conform to documented schemas. Input and output schemas must be decoupled where request and response structures differ.

### 11. Hermetic Local Tests with Multi-Service CI Validation
- **Decision:** Local and unit tests run hermetically without external dependencies (mocked Stripe, isolated SQLite/Redis with `REDIS_PORT=1`). CI validates integration against the real services Compose deploys (PostgreSQL 18 and Redis 8.12, one job). Live Stripe and chaos runs were manual campaign stages (T4, T8).
- **Alternatives:** Executing all tests solely against SQLite in CI; mocking database engines universally; relying on shared remote staging environments.
- **Reason:** SQLite ignores foreign keys by default and does not support PostgreSQL row-level locks (`SELECT ... FOR UPDATE`). Real-service CI jobs found defects that SQLite did not, including deadlocks and pool recovery behavior. Hermetic local defaults prevent test contamination of developer services.
- **Consequence:** Rapid local development feedback combined with real-service CI validation (one workflow, 4 jobs). Other PostgreSQL majors and process time zones are not run: an application is deployed in one configuration, and naive local time is rejected by Ruff's DTZ rules in the code (until 6.2.0 CI also ran PostgreSQL 16 and 17 and a 7-zone matrix).

### 12. Dependency Pinning and Age Rule
- **Decision:** Every dependency must be at least one week old when it is pinned: Python packages (`exclude-newer` in `pyproject.toml`), base container image digests, GitHub Actions, pre-commit hooks and security tooling. Updates are made by hand (`uv lock --upgrade`, then a review of each changelog), not by a bot: there is no Dependabot configuration after 6.2.0. One week for Python packages since 6.2.0: over November 2025 to November 2026 every yanked release of a locked package was replaced within 4 days, and no release later found to be bad was found within 14 days, so the second week caught nothing and delayed 30 security fixes. One week for images and actions too after 6.2.0: of ten well-known supply-chain compromises (W. Woodruff, "We should all be using dependency cooldowns", 2025), eight were removed within a week and a 14-day wait would have added one more (Kong, about 10 days), and one rule is simpler to apply by hand than two. Packages are locked to exact hashes (`uv.lock`, Docker image SHA digests). Urgent zero-day security updates require an explicit, documented security exception.
- **Alternatives:** Floating version ranges; immediate adoption of latest releases; pinning versions without cryptographic digest verification.
- **Reason:** Protects against supply chain attacks, poisoned dependencies, and newly published zero-day regressions by providing a buffer for community review and vulnerability disclosure. Digest pinning guarantees reproducible, immutable container builds.
- **Consequence:** Upgrades require systematic dependency audits and recorded vulnerability justifications (such as `govulncheck` reachability proofs and the exception that pinned Redis to the patched 7.4.11 digest in v4.0.1).

## See Also

- [API Reference and Conventions](API.md): Base paths, endpoint catalog, authentication lifecycle, and problem details.
- [Resilience and Fault Recovery](RESILIENCE.md): Chaos test matrix, fail-closed semantics, and database reachability mapping.
- [Operations and Runbooks](OPERATIONS.md): Deployment configuration, health probes, monitoring, and administrative procedures.
- [Demo Deployment](DEPLOYMENT.md): Release tag to a running container, the compose file of the demo host, health check, rollback.
- [Testing Strategy and Test Matrix](TESTING.md): Unit, integration, property-based, and mutation testing methodologies.
- [Performance and Capacity](PERFORMANCE.md): Benchmark results, concurrency tuning, and load shedding characteristics.
- [Known Limitations and Compromises](LIMITATIONS.md): Deliberate design boundaries and trade-offs.
- [v4.0.0 Architecture Redesign Report](reports/release-4.0.0.md): Comprehensive log of the v4.0.0 architectural transition.

See also: [API.md](API.md), [RESILIENCE.md](RESILIENCE.md), [OPERATIONS.md](OPERATIONS.md), [DEPLOYMENT.md](DEPLOYMENT.md), [TESTING.md](TESTING.md), [PERFORMANCE.md](PERFORMANCE.md), [LIMITATIONS.md](LIMITATIONS.md), [reports/release-4.0.0.md](reports/release-4.0.0.md).
