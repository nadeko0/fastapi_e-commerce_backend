# Security Policy and Architecture

Securing a transactional e-commerce platform demands defense in depth across authentication lifecycles, data validation, database concurrency, and dependency supply chains. Rather than trusting edge components implicitly, every internal service enforces strict boundary controls, sanitizes inputs, and fails closed when security dependencies degrade.

## Reporting a Vulnerability

If you find a vulnerability, please report it privately through GitHub's **Report a vulnerability** button on the repository's Security tab, not in a public issue or pull request. There is no security e-mail address.

A useful report includes:
- what the vulnerability is and what an attacker could do with it;
- how to reproduce it (an HTTP request or `curl` command is ideal);
- the affected endpoint, component or configuration, and the version you tested (please test the latest release; earlier lines differ substantially).

This is a personal project, so there is no response-time commitment.

## Authentication and Token Architecture

Authentication implements JSON Web Tokens (PyJWT) with hardened cryptographic configurations:

### Token Claims and Verification

Tokens require explicit claims on decode via PyJWT `require` options. PyJWT validates expiration only when `exp` is present, so omitting claim validation would allow unsigned or stripped tokens to persist indefinitely.

| Token Type | Lifetime | Required Claims (`options={"require": ...}`) | Revocation Mechanism |
|---|---|---|---|
| Access Token | 15 minutes | `["exp", "sub", "type", "jti"]` | Carries the session it was issued in (`sid`, the refresh token family) and ends with it: at logout, at refresh token reuse, at a password change or reset. Also blacklisted in Redis by unique `jti` upon logout (TTL rounded up). A token issued before 8.0.0 has no `sid` and ends by its `jti` alone. |
| Refresh Token | 7 days, and never past the family's maximum age (30 days) | `["exp", "sub"]` (`type`, `jti`, `family` checked during rotation) | Consumed atomically; family revocation on reuse; refused once the family is `REFRESH_SESSION_MAX_DAYS` old. |
| Password Reset | 60 minutes | `["exp", "sub", "type", "pwd"]` | Bound to password fingerprint (`pwd`); single-use; evicts in-flight sessions and ends all families. |
| Email Verification | 48 hours | `["exp", "sub", "type"]` | None: it works until it expires (EMAIL_VERIFICATION_TOKEN_EXPIRE_HOURS), and using it again changes nothing. |

### Absolute Session Lifetime

Every refresh rotates the token and the new one lives `REFRESH_TOKEN_EXPIRE_DAYS` (7), so without a cap a session refreshed at least weekly, a stolen one included, would never end. A login's refresh token carries the login time as `auth_time` (the OpenID Connect claim), each rotated token copies it, and no token of the family expires later than `auth_time` + `REFRESH_SESSION_MAX_DAYS` (30 by default, at least `REFRESH_TOKEN_EXPIRE_DAYS`). A refresh after that is refused with the same 401 as an expired token, and the user logs in again. The Redis entries of the token and its family expire with the token. A refresh token issued before `auth_time` existed counts from its own `iat`, the latest its family can have started, so its family ends at most `REFRESH_SESSION_MAX_DAYS` after it; a token with neither claim is refused.

The signature algorithm is strictly constrained by a Pydantic literal to `HS256`, `HS384`, or `HS512` (`settings.JWT_ALGORITHM`). Algorithms such as `none` or asymmetric confusion attacks are rejected at schema validation time.

### Fail-Closed Token Revocation

When a client presents an access token, `get_current_user` checks whether its `jti` exists in the Redis blacklist, whether its session (`sid`) has been revoked, and whether its issue timestamp (`iat`) precedes the user's global revocation watermark. If Redis is unreachable, token verification immediately fails closed with HTTP 503 Service Unavailable (`Retry-After: 30`) rather than returning 401 Unauthorized or accepting the token. A 401 response would indicate bad credentials and cause clients to discard their tokens, whereas 503 correctly reflects temporary infrastructure degradation.

### Password Hashing and Concurrency Controls

- **Direct Bcrypt Calls:** Passwords are hashed and verified directly with `bcrypt`, eliminating the unmaintained `passlib` shim.
- **Threadpool Offloading:** Bcrypt operations are CPU-bound and block execution for 200 to 300 ms at `BCRYPT_ROUNDS=12`. Route handlers run verification via `run_in_threadpool`, bounded by an event-loop semaphore (`settings.BCRYPT_MAX_CONCURRENCY` or `(os.cpu_count() or 1) * 4`), preventing unbounded concurrent logins from exhausting the threadpool. A request that finds no free slot within `BCRYPT_WAIT_TIMEOUT_SECONDS` (10 s) is answered 503 with `Retry-After` instead of queueing without limit.
- **The 72-Byte Rule:** Bcrypt considers only the first 72 bytes of an input string and raises a `ValueError` on longer inputs since bcrypt 5.0.0. Passwords longer than 72 bytes are rejected with 422 upon registration and password change. During login verification, passwords exceeding 72 bytes execute one dummy check of the first 72 bytes before returning False, ensuring constant execution time without leaking length limits.
- **Rehash at Login:** A hash made with fewer rounds than the current `BCRYPT_ROUNDS` is replaced at the next successful login, so a raised cost reaches existing accounts.
- **Password Change:** `POST /api/v1/users/me/password` asks for the current password and signs the account out on every device. After a change or a reset the account's address is told by email.
- **Timing Attack Mitigation:** Authentication verifies against a precomputed dummy hash (`DUMMY_PASSWORD_HASH`) at full cost factor `settings.BCRYPT_ROUNDS` when an account does not exist, preventing timing-based email enumeration.

### NIST SP 800-63B-4 Password Policy

Password validation follows NIST SP 800-63B-4 Section 3.1.1.2, except for the minimum length:
- Minimum password length is 8 characters by project decision; NIST SP 800-63B-4 asks 15 characters for single-factor authentication.
- No arbitrary composition rules (no mandatory special characters, digits, or mixed casing).
- Unicode characters are accepted; passwords undergo Unicode NFC normalization before hashing and verification.
- Passwords are checked against the SecLists 10,000 most common passwords blocklist.
- Context-specific passwords containing the user's email username or the service name are rejected with descriptive messages.

### Dual-Tier Login Lockout

Failed login attempts are counted atomically in Redis using Lua scripts, under the canonical form of the email address, the one the account is looked up by, so another spelling of the address does not start a new count:
- **Per-(Email, IP) Limit:** Configured via `settings.RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL_AND_ADDRESS` (default 10 per 15 minutes). An attacker guessing passwords from a single IP is locked out at that IP only, leaving the legitimate account owner unaffected from other networks.
- **Global Per-Email Backstop:** Configured via `settings.RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL` (default 100 per hour). Prevents distributed brute-force attacks across botnets. It does not apply at an address the account was logged in from, or its password reset from, within `REFRESH_SESSION_MAX_DAYS`, so an attacker cannot lock the owner out of their usual network; the per-(email, IP) limit still applies there.
- **Fail-Closed Boundary:** If Redis is down, login attempts return HTTP 503 (`Retry-After: 30`) to prevent unlimited password guessing during cache outages.
- **Re-authentication Lockout:** The password checks of `POST /api/v1/legal/data-request` (account deletion) and `POST /api/v1/users/me/password` fall under `RATE_LIMIT_AUTH` and count against the per-email failed-login limits to block password oracle attacks.

### Unconfirmed Addresses and Mail Flooding

- **Mails per Address:** At most 3 mails of a kind (registration, verification, password reset) go to one address in 15 minutes, whoever asks for them.
- **Unconfirmed Accounts:** Anyone can register an address that is not theirs. An account whose email is not confirmed within 30 days of registration and that has no order is deleted, so the address does not stay taken.

## Authorization and Access Boundaries

Access boundaries are enforced strictly at the database query layer:

| Resource Scope | Dependency | Enforcement Mechanism | Failure Response |
|---|---|---|---|
| Orders & Payments | `CurrentUser` | Explicit query filtering: `where(Order.user_id == current_user.id)` | 404 Not Found (or 403) |
| Addresses | `CurrentUser` | Scoped to authenticated user ID on reads and mutations | 404 Not Found |
| Admin Operations | `get_current_admin_user` | Requires authenticated user with `role == UserRole.ADMIN` | 401 (anonymous), 403 (client) |
| Active Account Gate | `get_current_active_user` | Checks `current_user.is_active` | 403 `account-inactive` |

- **Cart Session Isolation:** Guest shopping carts are anchored to server-generated 256-bit cryptographically secure identifiers stored in `__Host-` prefixed cookies with `HttpOnly`, `SameSite=Lax`, and `Secure` attributes (with `GUEST_CART_COOKIE_SECURE=false`, for plain-HTTP local development, the cookie has neither the prefix nor `Secure`). Upon customer login, guest cart lines are safely merged into the authenticated cart.

## Input Validation and Injection Defense

- **Forbidden Unknown Fields:** Request bodies extend `RequestBody` with Pydantic `extra="forbid"`, rejecting unexpected keys with 422 `extra_forbidden`.
- **Strict Types and Lengths:** Boolean fields take only `true` and `false`, dates only ISO 8601. Tokens and free text have maximum lengths.
- **Text Filtering:** An application-wide dependency rejects NUL bytes (`\x00`) and lone Unicode surrogates (`\ud800` through `\udfff`) with 422 across JSON bodies, query strings, URL paths, and form inputs before values reach PostgreSQL drivers or log formatters.
- **SQL Injection Defense:** All database queries utilize SQLAlchemy 2.0 parameterized expressions and ORM mapping exclusively. Raw string concatenation in queries is prohibited. Catalog search parameters escape SQL wildcard characters (`%`, `_`) to ensure literal matching.
- **Cross-Site Scripting (XSS):** The API serves raw JSON data with proper MIME types. Outbound transactional HTML emails are rendered from Jinja2 templates (`app/templates/email/`) with autoescaping on, so product titles, customer names and every other value are escaped by default; no template marks a value as safe.
- **Monetary Precision:** Prices and order totals are represented as exact decimal strings with ASCII digits only (never floating-point numbers) with ISO 4217 currency checks. Order totals are capped at 21,474,836.47 to match payment column limits. Datetimes enforce explicit UTC timezone offsets (`UTCDatetime`).
- **Free-Form JSON and Depth Limits:** Free-form JSON payloads enforce a maximum nesting depth of 64 levels and reject non-finite numbers (NaN, Infinity) with 422. Price filter parameters are bounded.
- **Conditionals and Content Types:** `If-Match` accepts `*` only alone; malformed headers match nothing. An admin update that sets `stock_quantity` requires `If-Match` with the current ETag (428 without it or with `*`), so a stale form cannot overwrite stock moved by orders. `PATCH` with any `+json` media type other than `application/merge-patch+json` is rejected with 415.

## HTTP Security Headers and CORS Policy

The ASGI middleware stack injects OWASP Secure Headers on every response (including error envelopes):

| Header | Configured Value | Purpose and Scope |
|---|---|---|
| `Strict-Transport-Security` | `max-age=31536000; includeSubDomains` | Enforces browser TLS encryption for 1 year. |
| `X-Content-Type-Options` | `nosniff` | Prevents browser MIME-type sniffing. |
| `X-Frame-Options` | `DENY` | Prevents clickjacking and framing attacks. |
| `Referrer-Policy` | `no-referrer` | Eliminates referrer leakage across outbound links. |
| `Cross-Origin-Resource-Policy` | `same-origin` | Blocks cross-origin no-cors resource embedding. |
| `Cross-Origin-Opener-Policy` | `same-origin` | Isolates browsing context from external tabs. |
| `Permissions-Policy` | `accelerometer=(), autoplay=(), camera=(), cross-origin-isolated=(), display-capture=(), encrypted-media=(), fullscreen=(), geolocation=(), gyroscope=(), keyboard-map=(), magnetometer=(), microphone=(), midi=(), payment=(), picture-in-picture=(), publickey-credentials-get=(), screen-wake-lock=(), sync-xhr=(self), usb=(), web-share=(), xr-spatial-tracking=(), clipboard-read=(), clipboard-write=(), gamepad=(), hid=(), idle-detection=(), interest-cohort=(), serial=(), unload=(), local-fonts=(self), bluetooth=(), compute-pressure=()` | Disables unneeded client-side hardware and browser APIs per OWASP Secure Headers Project. |
| `Cache-Control` | `no-store` | Enforced on `/users`, `/orders`, `/cart`, `/admin`, and authenticated calls. |

- **Content Security Policy (CSP):** API endpoints enforce `default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`. Interactive documentation routes (`/api/v1/docs`, `/redoc`) apply a CDN-scoped policy outside production (`base-uri 'self'; form-action 'self'`); documentation endpoints are disabled entirely in production (`ENVIRONMENT=production`).
- **No `Server` Header:** `main.py` starts uvicorn with `server_header=False`, so responses do not name the server software.
- **Deprecated Headers Omitted:** `X-XSS-Protection` is deliberately omitted; modern browsers deprecate it, and its heuristic audit mode can introduce client-side security vulnerabilities.
- **CORS Policy:** Origins are strictly restricted to `settings.BACKEND_CORS_ORIGINS`. Because credentials are enabled (`allow_credentials=True`), a wildcard `*` is refused at startup by settings validation.

## Concurrency, Rate Limiting, and Overload Protection

- **Request Body Limits:** `BodySizeLimitMiddleware` terminates requests exceeding `settings.MAX_REQUEST_BODY_BYTES` (default 1 MiB) with HTTP 413 `body-too-large`.
- **In-Flight Concurrency Caps:** `InFlightLimitMiddleware` caps active requests per Uvicorn worker to `settings.MAX_IN_FLIGHT_REQUESTS` (no limit by default; `.env.example` and the benchmarks set 15), shedding excess traffic with HTTP 503 `service-overloaded` (`Retry-After: 1`). A request is counted from its start until its response has been sent; background tasks that run afterwards are not counted.
- **Safe Worker Capacity Formula:** Keep `MAX_IN_FLIGHT_REQUESTS` at or below `DB_POOL_SIZE + DB_MAX_OVERFLOW` (15 by default); a request uses one session for its auth dependency and its route.
- **Limits Against Abuse of the Shop:** One user can hold at most `MAX_UNPAID_UNITS_PER_PRODUCT` (20) units of a product in unpaid orders and let at most `MAX_LAPSED_ORDERS_PER_DAY` (10) orders end unpaid in 24 hours, so stock cannot be kept off sale for free. After `MAX_FAILED_PAYMENTS_PER_DAY` (10) failed card payments in 24 hours a further one is refused, and a decline does not say why the card was refused, which would help someone testing stolen cards. A guest cart holds at most 20 lines, and nothing is added to carts once Redis has used 80% of its memory, so that carts cannot stop logins.
- **Rate Limits:** Evaluated via atomic Redis Lua scripts per route template and caller. Keyed by authenticated user ID, or client IP accounting for `TRUSTED_PROXIES` (addresses and networks only, evaluated right-to-left) and `/64` IPv6 subnet grouping. Responses carry draft IETF `RateLimit` and `RateLimit-Policy` headers.
- **Fail-Open vs. Fail-Closed Boundaries:** General rate limiting and per-route limits (auth routes included) fail open on Redis outages to maintain store availability; the failed-login counter, the count of mails to one address and token revocation checks fail closed (503, Retry-After: 30).

## Secrets Handling and Deployment Configuration

- **Secret Handling:** All credentials (`JWT_SECRET_KEY`, `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `SMTP_PASSWORD`) are typed as Pydantic `SecretStr` to prevent leakage in debug logs or exception traces.
- **Deployment Guards:** In staging and production environments, startup validators verify that secrets meet minimum byte lengths (JWT secret >= 32/48/64 bytes, webhook secret >= 32 bytes, PostgreSQL and Redis passwords >= 16 bytes), reject placeholder defaults, require `PAYMENT_PROVIDER=stripe`, enforce HTTPS for `FRONTEND_URL`, and fail startup if `LOG_LEVEL=DEBUG`.
- **Release and Deployment Path (the demo):** a `vX.Y.Z` tag starts [`deploy.yml`](.github/workflows/deploy.yml), which checks that the commit is on `main` with green CI before it builds the image, scans it with Trivy and pushes it. The deploy job runs only after a reviewer approves it in the `production` environment (tags only), and the SSH key is a secret of that environment. On the server the key is bound to one forced command that accepts nothing but `vMAJOR.MINOR.PATCH <sha256 of compose.prod.yml>`; the deploy user has no password and its key cannot open a shell. The user is in the `docker` group, which is root-equivalent on that host, so the forced command is the control that matters, and it is tested without a server by `deploy/test_ecommerce_deploy.sh`. The demo containers run on their own Docker networks with read-only root filesystems, drop all capabilities (PostgreSQL and Redis keep the few their entrypoints need) and do not mount the Docker socket; the demo uses a Stripe **test** key and a stub mail host. Details: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md); what is left open: [docs/LIMITATIONS.md](docs/LIMITATIONS.md).
- **Local Compose Stack:** `docker-compose.yml` publishes the API on `127.0.0.1` by default, because `development` does not check the secrets and those of `.env.example` are public. The application containers drop all capabilities, and no container may gain new privileges. The database container receives only its own variables, not the whole `.env`.
- **Webhook Mode:** A signed Stripe event of the other mode (test or live) than `STRIPE_SECRET_KEY` is refused with 400, so a test payment cannot pass for a real one.
- **Payment Secrets:** A PaymentIntent's `client_secret` is deleted once the attempt is paid, and a declined PaymentIntent is cancelled at Stripe, so its secret takes no other card.
- **Stripe Credentials in Live Mode:** Use a restricted API key limited to the three resources the code calls, and rotate the key and the webhook signing secret as described in [docs/OPERATIONS.md](docs/OPERATIONS.md#going-live-with-stripe).

## GDPR Privacy Controls

- **Article 17 Erasure and Anonymization:** Deletion requests via `POST /api/v1/legal/data-request` require the account's current password in the `password` field. Erasure is accepted for all accounts except the last active administrator (409). The account is deactivated at once, and its new, unpaid orders are cancelled and restocked with it, their open payment attempts closed at the provider (a deactivated owner could otherwise still pay an order they can no longer see); paid orders are kept. The account's export archives are deleted at once and cannot be recovered; a build still running for it keeps nothing. Account PII is anonymised after the grace period. An order's shipping snapshot (the recipient's name and phone and the address) is kept until the order is finished and no dispute is open, at most 30 days for an unfinished order unless a dispute is open (the project's reading of Art. 17(3), not legal advice). Deletion completion emails are sent only to non-anonymised addresses. Webhook events about an erased customer are redacted when processed, and the payload of any applied event is emptied after 120 days. Purge jobs compute one bcrypt hash per account batch.
- **Article 15 and 20 Portability:** A data export request is built by a Celery worker into a zip archive (account, addresses, orders with their lines, payments, refunds as JSON), read from the database in batches. The mail to the account's verified address only says it is ready and links to the site: the archive is served by `GET /api/v1/legal/data-export/{request_id}` to the logged-in account that asked, with `Cache-Control: no-store`, for `GDPR_EXPORT_EXPIRY_HOURS` (24), then deleted. One export per account is built at a time; a repeated request answers the same id.
- **Not Covered:** Restriction of processing (Art. 18), records of processing (Art. 30), breach notification procedure (Art. 33 and 34), crypto-shredding of backups and signed-link export delivery are not implemented; see [docs/LIMITATIONS.md](docs/LIMITATIONS.md#gdpr-scope).
- **Consent Tracking:** Granular user consent state is recorded and audited across terms of service, privacy policies, and marketing preferences. Profile updates via `PATCH /api/v1/users/me` record timestamped consent history entries. Entries are never trimmed, so their growth is bounded at the source: the stored `user_agent` is cut to 512 characters, and consent changes are limited per user by `RATE_LIMIT_CONSENT` (`10/hour`, shared by `POST /api/v1/legal/consent` and consent changes through `PATCH`/`PUT /api/v1/users/me`).

## Supply Chain Security and CI Gates

- **Lockfile Enforcement:** Dependencies are managed via `uv.lock` with deterministic package hashes across production and dev dependency groups.
- **Version Bounds in `pyproject.toml`:** The runtime dependency list has no version specifiers on purpose, with one floor, `uvicorn>=0.55` (the application relies on a fix in that release). The pin is `uv.lock`, produced under the one-week age rule below and updated by hand, so a bound would be a second and weaker statement of what runs. Every install and image build uses the lock.
- **Dependency Updates:** By hand, not by a bot (no Dependabot configuration after 6.2.0): `uv lock --upgrade` within the age rule below, a review of each changelog, then the full checks. Base images, actions and pre-commit hooks are bumped the same way, pinned by digest or commit SHA. A new major or minor of the Python base image, a PostgreSQL major, and a Redis major or minor are adopted deliberately, with a test run.
- **CI Vulnerability Scanning:** Every push to main and every pull request runs pip-audit 2.10.1, itself installed by hash (`.github/scripts/pip_audit.sh`), against the PyPI Advisory Database on the packages pinned in `uv.lock`. A weekly workflow (`.github/workflows/scheduled-scan.yml`, also run by hand) does the same and scans with Trivy the latest released application image, which fails the run on a fixable CRITICAL or HIGH finding, and the PostgreSQL and Redis images of `deploy/compose.prod.yml`, whose findings are warnings.
- **Other CI Gates:** The `lint` job checks that `deploy/compose.prod.yml` is valid and runs ShellCheck on the shell scripts, Hadolint on the Dockerfiles, zizmor on the workflows and gitleaks on the whole history.
- **Static Security Analysis (SAST) and CodeQL:** Ruff's `S` rules (Bandit's checks, ported into Ruff) run over `app/` in the CI `lint` job; the rules Bandit rates low (assert, password-like names) are off, as with the medium-severity Bandit run they replaced after 6.2.0. One accepted finding, the container bind address in `app/core/config.py`, is marked in place with its reason (`# noqa: S104`). CodeQL runs through GitHub's default code scanning setup and reports to the Security tab. CodeQL alert 8 flagged the regular expression that validated `If-Match` and `If-None-Match` headers as polynomial ReDoS (`py/polynomial-redos`, rated High). Timing the expression showed linear growth (95 ms for 3.4 MB of input, far exceeding any header limit), so it was not exploitable, but the parser in `app/core/etag.py` was rewritten anyway: it finds the quoted tags with a simple pattern and checks the text between them in one pass, so the expression that validated the whole header is gone.
- **Secret Scanning:** `gitleaks v8.30.1` scans each commit's staged changes before it is made (the pre-commit hook in `.pre-commit-config.yaml`, run by `prek`) using `.gitleaks.toml` rules, so a key is stopped before it reaches the history. CI scans the whole history with the same rules, and GitHub's secret scanning covers what is pushed.
- **Container Vulnerability Gating (Trivy):** The CI pipeline scans the app image and the PostgreSQL and Redis images that Compose builds with Trivy v0.77.0, gating builds on zero fixable CRITICAL or HIGH vulnerabilities. The app image applies Debian security updates at build time (`apt-get upgrade` in the runtime stage), so a fix published after the official Python image was built is not waited for. The PostgreSQL and Redis services are built the same way (`docker/postgres/Dockerfile`, `docker/redis/Dockerfile`: the official image plus `apk upgrade`), and CI scans the built images. Every image `docker-compose.yml` builds (the application, PostgreSQL and Redis) is built with `no_cache: true`: the updates are a `RUN` layer, which Docker's build cache would otherwise reuse with the packages of the first build (Docker docs, "Build cache invalidation"), so each `docker compose up --build` applies the current updates; the app's Python packages come from uv's cache mount, which is kept outside the layer cache.
- **The Gosu Decision:** The official `postgres:15-alpine` image (used before 6.0.0) and the `postgres:18.7-alpine` image (the base of the Compose database now) bundle `/usr/local/bin/gosu` built with Go 1.24.6, which scanners report for standard-library CVEs (30 waived). Binary call-graph inspection with `govulncheck v1.9.0` found that none of the waived findings is called, and reports nothing for the 18.7 binary. Waivers were documented in `.trivyignore.yaml` strictly scoped to that binary path.
- **The Age Rule:** Every dependency must be at least one week old when it is pinned: Python packages (`exclude-newer` in `pyproject.toml`), external tools, base images, GitHub Actions and pre-commit hooks (by immutable digest or commit SHA). The rule protects against supply-chain poisoning; the reasoning is in `docs/ARCHITECTURE.md`. A documented exemption process allows immediate pinning for critical security patches, which was utilized to pin the patched Redis 7.4.11 digest under `redis:7-alpine` for CVE-2026-84782 (release 4.0.1; the stack has since moved to Redis 8.12).
- **SHA Pinning:** All GitHub Actions workflows, `ci.yml` and `deploy.yml` included, pin actions by full 40-character commit SHAs. `deploy.yml` also gives each job only the token permissions it uses (the deploy job none) and logs in to GHCR with `docker login` instead of a third-party action.

## Verification and Security Testing Results

Security controls were validated across independent testing stages prior to release:

| Verification Mode | Scope and Methodology | Key Findings and Remediations | Status |
|---|---|---|---|
| **Pre-3.0 Security Review** | White-box code audit and black-box probing across OWASP Top 10 (2021). | Remediated 43 specific findings (F-01 to F-43), including payment row locking (`SELECT FOR UPDATE`), case-insensitive email indexes, and single-use reset tokens. | PASS |
| **Stage T1: Supply Chain** | Gitleaks commit history audit, pip-audit dependency graphs, and Trivy container inspection. | Uninstalled bundled pip from Python base image; validated gosu reachability with govulncheck; granted security exemption for Redis CVE-2026-84782. | PASS |
| **Stage T3: Contract Fuzzing** | Schemathesis 4.30.1 property-based fuzzing across 54 paths of the 4.0.0 document (30,000+ examples). | Identified PostgreSQL crashes on NUL bytes (`\x00`) and surrogate Unicode tokens; implemented unified text sanitization, an application-wide dependency, in v4.0.1. | PASS |
| **Stage T6: DAST & OWASP Top 10** | OWASP ZAP 2.17.0 passive/active scans and 231 manual OWASP API Top 10 (2023) probes, repeated on v4.0.3 (229 probes, same verdict). | Fixed empty images validation in product creation; enforced mandatory access token `jti` claims; 100% pass across all 10 API security categories. | PASS |

### OWASP API Security Top 10 (2023) Coverage

All manual probes in the 10 API security categories passed in Stage T6 (231 on 4.0.1, 229 on 4.0.3; not repeated on 4.1.0):
1. **API1 (BOLA):** Cross-tenant resource access rejected with 404 or 403.
2. **API2 (Broken Authentication):** Forged JWT signatures, `alg=none`, expired timestamps, and reused refresh tokens rejected.
3. **API3 (Property Level Authorization):** Mass assignment rejected via `extra="forbid"`; sensitive fields omitted from response models.
4. **API4 (Resource Consumption):** Pagination bounded (`size <= 100`), in-flight requests capped, and atomic rate limits active.
5. **API5 (BFLA):** Administrative management endpoints return 401 for anonymous callers and 403 for customer roles.
6. **API6 (Business Flows):** Concurrency tests on inventory races prevent overselling; idempotency keys prevent duplicate payments.
7. **API7 (SSRF):** Malicious callback URL variants in checkout and webhook parameters rejected with 422.
8. **API8 (Security Misconfiguration):** HSTS, framing, and CSP headers present; CORS strictly enforced; TRACE method disabled.
9. **API9 (Improper Inventory Management):** Legacy API paths return 404; production environment disables OpenAPI/docs endpoints (the demo at `api.nadeko.dev` runs in production, so `/api/v1/docs`, `/redoc` and `openapi.json` answer 404 there; the contract is published as `tests/snapshots/openapi.json` and linked from the [README](README.md#try-the-demo-api)).
10. **API10 (Unsafe Consumption of APIs):** Stripe webhooks verify HMAC signatures and reject timestamps older than 300 seconds.

See also: [docs/API.md](docs/API.md), [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/RESILIENCE.md](docs/RESILIENCE.md), [docs/reports/T1-supply-chain.md](docs/reports/T1-supply-chain.md), [docs/reports/T6-dast-owasp.md](docs/reports/T6-dast-owasp.md), [docs/reports/security-review-3.0.md](docs/reports/security-review-3.0.md).
