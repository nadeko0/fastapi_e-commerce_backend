# Known Limitations and Deliberate Non-Goals

Every engineering design is a series of deliberate tradeoffs. This document outlines conscious design boundaries, known architectural limitations identified during verification campaigns, and notes on potential alternatives (because every system has trade-offs, and admitting them early prevents awkward surprises later).

## Product Limitations

- **Multi-Factor Authentication (MFA / TOTP / WebAuthn):**
  - *Why not:* MFA requires a dedicated authentication lifecycle, secret vaulting, and account recovery UX. NIST SP 800-63B-4 asks 15 characters for single-factor authentication without MFA, but the project maintains an 8-character minimum password length by deliberate project decision.
  - *Where to start:* Implement RFC 6238 TOTP as a mandatory second factor for administrative roles, followed by WebAuthn passkeys for customers.
- **Multi-Currency Store Operations:**
  - *Why not:* Supporting multiple store currencies introduces foreign exchange volatility, conversion rounding rules, cross-currency refund tracking, and complex accounting reports. The store operates in a single currency (`STORE_CURRENCY`), while orders record their currency at placement. Store analytics sum totals assuming `STORE_CURRENCY`; changing store currency mixes historical totals.
  - *Where to start:* Add exchange rate snapshot tables and compute sales analytics per presentment currency.
- **Full-Text Catalog Search:**
  - *Why not:* The catalog size is adequately served by case-insensitive substring matching (`lower(column) LIKE`, via SQLAlchemy `icontains`) on name and description, served by trigram indexes (`pg_trgm`) since 8.0.0. There is no stemming, ranking or tolerance for typing errors, and a query shorter than three characters still reads the whole table.
  - *Where to start:* Add PostgreSQL `tsvector` columns, or integrate an external search engine.
- **Administrative UI and GraphQL:**
  - *Why not:* This repository provides a backend REST API; an administrative dashboard is a frontend concern. REST with OpenAPI, ETag validation, and JSON merge-patch covers all client integration needs.
- **Data Retention for Inactive Live Accounts:**
  - *Why not:* GDPR storage limitations (`USER_DATA_RETENTION_DAYS`) currently apply only to deactivated accounts (`is_active=False`), and to accounts whose email was never confirmed and that have no order, which are deleted after 30 days. Deleting other live accounts without clear policy definitions or explicit warning notices risks deleting active customers.
  - *Where to start:* Establish formal retention terms and implement pre-erasure notification emails.

## Platform and Operations Limitations

- **Container Image Signing and Provenance:**
  - *Why not:* Since 7.1.1 the release workflow ([`deploy.yml`](../.github/workflows/deploy.yml), described in [DEPLOYMENT.md](DEPLOYMENT.md)) pushes the image to GHCR, but it does not sign it and sets `provenance: false`; CI no longer produces an SBOM. The image carries OCI labels only, so nothing in the registry proves which workflow built it.
  - *Where to start:* Add keyless Sigstore signing and build provenance to the `build` job of `deploy.yml`, and make the deploy command on the server verify the signature before it starts the image.
- **The Demo Deployment Is Small and Shared (see [DEPLOYMENT.md](DEPLOYMENT.md)):**
  - *Why not:* `https://api.nadeko.dev` is a demo on one VPS that also runs other services: one instance of every container, no staging environment, no backups of its database (it holds test data only), payments in Stripe **test mode**, and mail sent to a stub address, so no email ever arrives. A release needs a manual approval in the `production` environment.
  - *Where to start:* A second host or a staging project for the same compose file, a database backup job, and a real SMTP provider, if the demo ever has to hold data that matters.
- **A Failed Release Takes the Demo Down Until the Rollback Finishes:**
  - *Why not:* The deploy command recreates the api container in place; there is no second copy running beside it. In the rollback drill on the live server (a release whose api exits at start) `/readyz` answered 502 for about 10 s before the previous version was healthy again (the whole script took 21 s). The first drill, before `init: true` was applied, took 5 min 44 s: the rollback waited 330 s (the worker's `stop_grace_period`) for the failed release's worker to stop, because a worker stopped within about 2 s of its start ignored SIGTERM. Both measurements, the cause and the log are in [DEPLOYMENT.md](DEPLOYMENT.md#rollback). The ten seconds hold only for a release whose api exits at start. An api that starts but never becomes healthy is waited for up to the 180 s `--wait-timeout` in `deploy/ecommerce-deploy` before the rollback begins, so the downtime is then at least 3 minutes (derived from the script, not measured).
  - *Where to start:* The `init: true` part is done. To remove the remaining ten seconds, start the new api under a second name and switch Caddy only when it is healthy; that changes `deploy/ecommerce-deploy` and its tests.
- **Containers on the Demo Host Can Reach the Provider's Metadata Address:**
  - *Why not:* Checked while preparing the host: from inside a container, `169.254.169.254` (the cloud provider's metadata service) answers. The demo's own isolation (see [DEPLOYMENT.md](DEPLOYMENT.md#isolation)) does not block it, and whether a rule in Docker's `DOCKER-USER` chain should has not been decided.
  - *Where to start:* Drop traffic to `169.254.169.254` from the demo's networks in `DOCKER-USER`, then check that the worker still reaches Stripe and that the other services on the host are unaffected.
- **Celery Beat Holds Every Secret:**
  - *Why not:* Beat only publishes task messages, but the settings are validated as a whole when the process starts, so its container receives the same `.env` as the api and the worker, the Stripe and SMTP credentials included.
  - *Where to start:* Split the settings by service, or give beat an entry point that needs only the broker's address.
- **Audit Events Have No Store of Their Own:**
  - *Why not:* `app.audit` lines go to stdout with the rest of the log, so they live as long as the container log does, and whoever controls the host can remove them.
  - *Where to start:* Ship the `app.audit` logger to a separate, append-only store.
- **Kubernetes and Helm Manifests:**
  - *Why not:* The application is Twelve-Factor compliant (environment configuration, `/livez` and `/readyz` probes, graceful SIGTERM shutdown, stdout logging), but deployment manifests belong in infrastructure repositories.
  - *Where to start:* Author Helm charts defining PodDisruptionBudgets, resource quotas, and horizontal pod autoscalers.
- **Prometheus Metrics (`/metrics`):**
  - *Why not:* Structured JSON logs with request and trace ids, and the slow statement log of PostgreSQL, fulfill current observability requirements; scrapeable Prometheus metrics are a subsequent enhancement.
  - *Where to start:* Add `prometheus-fastapi-instrumentator` to export request duration histograms.
- **PostgreSQL Image Gosu Vulnerability (Campaign Finding):**
  - *Why not:* The `postgres:18.7-alpine` base image (built on in `docker/postgres/Dockerfile`) includes `gosu` built with Go 1.24.6, which scanners report for standard-library CVEs. `govulncheck` finds no call to the vulnerable code in that binary, so the findings are waived in `.trivyignore.yaml`, for that path only.
  - *Where to start:* Rebase once Docker Library updates the official image, or build a custom PostgreSQL base image executing directly as the `postgres` user.
- **Base Image Versions (Python 3.13, PostgreSQL 18, Redis 8.12):**
  - *Why not:* Every base image is pinned by digest, and a major or minor version is adopted by hand, with a test run, never by a bot (see `SECURITY.md`). Python stays on 3.13 on purpose. Redis is pinned at 8.12; PostgreSQL 18 is the newest psycopg 3.3 supports, and the only major CI tests (16 and 17 were tested until 6.2.0).
  - *Where to start:* To move Redis, change the pins in `docker/postgres/Dockerfile`, `docker/redis/Dockerfile` and `.github/workflows/ci.yml` and the expected tags in `tests/unit/test_docker_compose.py` together. A PostgreSQL major upgrade follows "PostgreSQL Major Upgrades" in `docs/OPERATIONS.md`.
- **Database Owner Role Is the Superuser:**
  - *Why not:* The API and the Celery worker connect as `APP_DB_USER`, a role that can read and write rows and nothing else (no superuser, no DDL, no new databases or roles). Migrations run through the `migrate` profile service as `POSTGRES_USER`, which is the superuser the PostgreSQL image creates and the owner of the schema. That superuser is not used by the running application and the port is published on loopback only, but it is still the account that owns the data.
  - *Where to start:* Create a second, non-superuser owner role in `docker/postgres/initdb/`, give it `CREATE` on the schema, and run the `migrate` service as that role. Until then, keep the `migrate` service run on demand only and use a long random `POSTGRES_PASSWORD` (the application refuses to start outside development with a shorter one).
- **Dedicated Email Queue and Retries:**
  - *Why not:* Emails are sent after commit without retries: from API routes in-process via BackgroundTasks, and from webhook processing, the expiry task and the export build inside the Celery task that ran them. The order received mail (sent when the order is created) and the payment received mail (sent when a payment succeeds) are among the in-process ones. A crash after commit loses the email, and an SMTP error loses it too: the provider logs one ERROR line and returns False, and nothing retries the send. Closing a payment attempt at Stripe, which also happens after the commit, is made up for by the expiry task.
  - *Where to start:* Route email tasks to a dedicated Celery queue with exponential backoff and dead-letter handling.
- **One SMTP Connection per Email:**
  - *Why not:* `SmtpEmailProvider.send` opens an SMTP connection, performs STARTTLS and logs in for every message. The batch loops in `app/tasks.py` (deletion completion mails and expired-order cancellation mails) call it once per recipient, so a batch of N mails costs N connections and N logins instead of one.
  - *Where to start:* Add a provider method that sends a list of messages over one connection, with STARTTLS and login done once, and use it in the two batch loops; a fake SMTP server that counts connections makes the test.
- **Bcrypt Concurrency Is Per Worker:**
  - *Why not:* `BCRYPT_MAX_CONCURRENCY` bounds password hashes with a semaphore in each API worker process (one per event loop). It does not coordinate across `WORKERS`, API instances or Celery workers, so the total concurrency is the sum of the per-process limits and can exceed what the host's CPUs can run.
  - *Where to start:* Set `BCRYPT_MAX_CONCURRENCY` to about CPU count divided by `WORKERS`, as the comment on the setting describes, and size the host from the resulting bcrypt cost. A cross-process limit would need a shared counter.
- **Bcrypt Queue Depth Is Not in Readiness:**
  - *Why not:* A request waits at most `BCRYPT_WAIT_TIMEOUT_SECONDS` for a hashing slot and is then answered 503 with `Retry-After: 5`, but `/readyz` checks only PostgreSQL and Redis. A worker with every bcrypt slot busy and requests queueing keeps answering ready, and there is no queue-depth counter to export.
  - *Where to start:* Count the waiting requests and add the count to `/readyz` or to a monitor, and alert on the "No bcrypt slot" WARNING and the 503 rate.
- **Celery's Synchronous Redis Pool Fails Fast When Full:**
  - *Why not:* Celery tasks use the synchronous `RedisService`, whose pool is a plain `redis.ConnectionPool` with `max_connections=REDIS_POOL_SIZE` and no wait timeout. When every connection is in use, redis-py raises `MaxConnectionsError` at once instead of waiting. `REDIS_SOCKET_TIMEOUT` and `REDIS_SOCKET_CONNECT_TIMEOUT` bound a command or a connection attempt, so a slow Redis fails rather than hanging. The async client used by the API waits `REDIS_POOL_TIMEOUT` for a connection.
  - *Where to start:* If a task should wait for a free connection, use a `BlockingConnectionPool` with `timeout=REDIS_POOL_TIMEOUT` for the synchronous service; otherwise size `REDIS_POOL_SIZE` for the worker's task concurrency and retry the task. Celery tasks are synchronous, so the async client cannot be used there.
- **Inline Scripts and Styles on the Documentation Pages:**
  - *Why not:* The interactive documentation pages (`/api/v1/docs`, `/redoc`) are served outside production only and keep `script-src 'unsafe-inline'` and `style-src 'unsafe-inline'` for Swagger UI and ReDoc from cdn.jsdelivr.net. The API's own responses use `default-src 'none'`, `base-uri 'none'` and `form-action 'none'`. The weaker policy is a deliberate exception for the docs, and production serves no docs at all.
  - *Where to start:* Keep the documentation endpoints disabled in production as they are. To publish them, serve the assets from a pinned local bundle and remove `'unsafe-inline'` from the policy.
- **Logging Is Configured Only by the Lifespan:**
  - *Why not:* `setup_logging()` runs in the application's lifespan (`app/main.py`), not at import, so a server started with uvicorn's `--lifespan off` serves requests with Python's default logging and without the JSON access and audit formatting. The shipped `main.py` does not set that flag; passing it is an operator choice.
  - *Where to start:* Do not start the API with `--lifespan off`. If a deployment needs it, call `setup_logging()` from the process entry point before `uvicorn.run`.

## API Contract Boundaries

- **Concurrent Refresh-Token Reuse Window (Campaign Finding):**
  - *Why not:* The auth service enforces strict token family revocation. Two concurrent requests using the same refresh token (e.g. multi-tab browser races) trigger theft detection and revoke the entire token family.
  - *Where to start:* Introduce a brief grace period (e.g. 5 seconds) during which a reused refresh token returns the newly issued pair instead of revoking the family.
- **Email Address in Verification and Reset Links:**
  - *Why not:* The email verification and password reset tokens carry the account's email address in their `sub` claim, and the mails put the token in the query string (`?token=...`). A JWT payload is readable without the key, so the address appears in browser history and in proxy or frontend logs that record query strings. The reset token also carries a password fingerprint, so the exposed identity is the address, not the password hash. The links are short lived (60 minutes for a reset, which also works once only, 48 hours for verification).
  - *Where to start:* Put the user id in `sub` and look the account up by id, as access tokens do. Links already sent stay valid until they expire; a password change also ends a reset link issued against the old hash.
- **Delayed Payment Methods Returning 409 Until Webhook (Campaign Finding):**
  - *Why not:* Retrying `POST /orders/{id}/pay` with the same `Idempotency-Key` while an asynchronous payment method is pending returns HTTP 409 with `Retry-After` until resolved by a webhook. Differentiating "request currently in progress" from "payment pending at provider" requires an additional database state column.
  - *Where to start:* Add a `provider_pending` state and migration to distinguish in-flight requests from provider processing.
- **Payments Are Cards Only:**
  - *Why not:* The PaymentIntent behind `/pay` and the hosted Checkout Session are both created for cards only, so other methods enabled on the Stripe account are not offered. A method that settles days later would hold stock for an order that expires after `UNPAID_ORDER_EXPIRE_MINUTES`.
  - *Where to start:* Decide how long an order may wait for a delayed method, then add the methods to the Checkout Session, and to `/pay` with the matching client-side confirmation.
- **Checkout Fulfilment Uses the Event Snapshot:**
  - *Why not:* `checkout.session.completed` and `checkout.session.async_payment_succeeded` are applied from the signed webhook payload; the Session is not fetched from Stripe again before the order is marked paid. The event's `amount_total` and currency are checked against the order. If Stripe changes the object after the event, the change reaches the order only through a later event, or shows as a discrepancy in reconciliation.
  - *Where to start:* Re-read the Session from Stripe before applying the success, or keep the signed snapshot and use reconciliation to catch a mismatch.
- **No Landing-Page Fulfilment:**
  - *Why not:* The Checkout Session route returns the hosted URL and never marks the order paid; the outcome arrives only by webhook. If the webhook is lost or delayed, the customer returns to the frontend with an unpaid order until the event is replayed by an operator.
  - *Where to start:* Keep the webhook as the only fulfilment path and use the event sweeper and admin replay for lost events. A landing-page read-back would need an extra Stripe call and its own idempotency guard.
- **A Failed `/pay` Attempt Is Final:**
  - *Why not:* A declined or otherwise unpaid card answers 422 and marks the attempt failed. Repeating the same `Idempotency-Key` replays that failure, and a new attempt needs a new key within the order's payment window; after the window a new order is required.
  - *Where to start:* Create one key per attempt. A client that wants to retry starts a new attempt with a new key and does not reuse the failed one.
- **Provider-Enforced Over-Refunds (Campaign Finding):**
  - *Why not:* The API delegates balance checking for refunds exceeding the remaining amount to Stripe (which returns HTTP 400). Pre-validating with an internal HTTP 409 requires checking remaining refundable balance before calling Stripe while excluding valid idempotent replays (`refund_attempts` tracks each attempt's key, sent amount, and `refund_id` for the 23-hour retry cutoff and parameter parity, while over-refund validation on new keys remains delegated to Stripe).
  - *Where to start:* Check the remaining refundable amount locally whenever no matching `RefundAttempt` exists yet, answering 409 when the requested amount exceeds it.
- **Pagination and Country Validation:**
  - *Why not:* Offset pagination (`page` / `size`) is simple but scales poorly on deep sets; country fields accept any string of 2 to 100 characters (a two-letter value is upper-cased, anything else title-cased) without checking it against ISO 3166-1.
  - *Where to start:* Adopt keyset/cursor pagination using opaque tokens, and enforce strict ISO country validation.
- **Single-Level JSON Merge Patch:**
  - *Why not:* Partial resource updates implement RFC 7396 semantics one level deep. Nested object values (`characteristics`, `attributes`) replace the stored object as a whole rather than merging keys recursively. This is a deliberate design difference from RFC 7396.
  - *Where to start:* Implement recursive dictionary merging for nested JSON attributes.
- **Admin Flagged Payment Refund Retry (409):**
  - *Why not:* Retrying `POST /api/v1/admin/payments/{payment_id}/refund` after a successful refund returns HTTP 409 without calling the payment provider because nothing of the charge is left to refund. The payment keeps its manual-review flag (it marks the charge that did not pay the order); the API reports `requires_manual_review=false` once the charge is fully refunded.
  - *Where to start:* Persist a dedicated refund idempotency record to permit idempotent replays of admin refund operations.
- **Live Product Image References:**
  - *Why not:* Orders snapshot product names, variant SKUs, and variant attributes at checkout time, but line item image URLs are read dynamically from current catalog records. Modifying or deleting product images changes or clears displayed thumbnails on past order views.
  - *Where to start:* Snapshot image URLs onto order line item records at checkout.
- **A Cart Mutation Can Be Stored Before Pricing Fails:**
  - *Why not:* `POST /cart/items` and `PUT /cart/items/{product_id}` write the cart to Redis first and then load the catalog to price it. If the database fails during that read, the response is a 5xx although the cart was already changed, so the client cannot tell whether the change was applied; a repeated `POST /cart/items` adds the quantity again.
  - *Where to start:* Price from the stored snapshot without a database call, or treat a 5xx from a cart mutation as "possibly applied" and read `GET /cart` before retrying.

## Accepted Findings of the 2026-11-10 Audit

A full code review found these. Each was judged low impact and is accepted as it is.

- **Stale Product Detail in the Cache:**
  - *Why not:* A reader can load a product row, a writer can commit and delete the cache key, and the reader then stores the old row under that key. `GET /products/{id}` serves it until the entry expires, at most 5 minutes later (`PRODUCT_CACHE_TTL` in `app/services/redis_codec.py`). The cached category tree has the same race and the same lifetime. This is display only: carts and checkout price from the database.
  - *Where to start:* Store a version (for example `updated_at`) with the entry and refuse to overwrite a newer one, or shorten the TTL.
- **In-Flight Limit Counts Requests Still Sending Their Body:**
  - *Why not:* `InFlightLimitMiddleware` counts a request from its start until its response has been sent, which includes receiving the body, so `MAX_IN_FLIGHT_REQUESTS` slow uploads can hold every slot of a worker and the rest get 503. A reverse proxy that buffers request bodies (the nginx default) hands the application only complete requests, so it is not reachable there; Compose has no proxy, so a deployment without one is exposed.
  - *Where to start:* Run behind a buffering proxy, or count a request only from the moment its body has been read.
- **Token `iat` and the Password-Change Watermark Use Different Clocks:**
  - *Why not:* An access token is revoked after a password change when its `iat` is older than the user's watermark in Redis. The `iat` is written by the host that issued the token and the watermark by the host that handled the change, so with hosts whose clocks differ by more than the time between a login and the change, a token issued before the change can look newer and live on until it expires (`ACCESS_TOKEN_EXPIRE_MINUTES`, 15). Refresh tokens are revoked by family, not by clock, and so are the access tokens of a session that has ended (`sid`); a password change ends every session of the account, so what is left is a token issued before 8.0.0, which has no `sid`, and a login that runs at the same moment as the change.
  - *Where to start:* Keep every host on NTP, or take both timestamps from the Redis server's clock.
- **Downgrade of Revision `821e97899aca` Can Fail:**
  - *Why not:* The downgrade recreates the B-tree index on product `(name, description)`. A description long enough to exceed the index's row size limit makes it fail. Upgrades are not affected, and a downgrade is preceded by a backup anyway (see `docs/OPERATIONS.md`).
  - *Where to start:* Do not recreate that index in the downgrade, or index `md5(description)`.
- **A Misspelled Setting Name Is Not Detected:**
  - *Why not:* Settings are read from the environment by field name only (pydantic-settings), and docker-compose.yml passes the same `.env` to the containers as environment variables, so `JWT_SECRT_KEY=...` is simply never read and the setting keeps its default or fails as missing. `extra="forbid"` would not help: it applies only to a dotenv file the application reads itself, and the shared `.env` also holds docker-compose-only variables. The names have no common prefix that would let the application reject unknown ones. `tests/unit/test_settings_inventory.py` checks that `.env.example` names only settings and docker-compose.yml variables, and that every setting is read by the code.
  - *Where to start:* A common prefix (`APP_`) on every setting, with a startup check that rejects unknown `APP_` variables. It renames every variable, so it is a breaking change for every deployment.
- **The Whole User Row on Every Authenticated Request:**
  - *Why not:* `get_current_user` loads the full `users` row with each authenticated request, although a route usually needs only a few of its columns. It is one primary-key query per request.
  - *Where to start:* Load only the needed columns, or cache them briefly with the revocation checks.
- **Celery Worker Concurrency Is Not Pinned:**
  - *Why not:* The worker command has no `--concurrency`, so Celery starts one prefork child per CPU of the host. Each child builds its own database pool (`DB_POOL_SIZE` plus `DB_MAX_OVERFLOW`, opened lazily), so the number of connections the worker can use depends on the host, and the `max_connections=200` of Compose is sized for the default four-worker stack.
  - *Where to start:* Set `--concurrency` in the worker command and count it in the `max_connections` formula in `docs/OPERATIONS.md`.
- **Rotating Log File with Several Processes:**
  - *Why not:* With `LOG_FILE` set, every API worker process opens the same `RotatingFileHandler`; processes rotating one file can lose or interleave records (a limitation the Python logging cookbook documents). By default `LOG_FILE` is unset and logs go to stdout only, which is how Compose runs.
  - *Where to start:* Leave `LOG_FILE` unset and collect stdout, or log to a file per process.

## GDPR Scope

Implemented: access and portability (Art. 15 and 20, `POST /legal/data-request` with `export`, a zip archive downloaded after login), erasure (Art. 17) with order and dispute protections, consent records, and retention of deactivated accounts. Not implemented:

- **Consent Status of Accounts Registered with a Null Consent:**
  - *Why not:* Before 8.0.0 a registration with `marketing_consent: null` stored that null in the consent history, and `GET /legal/consent-status` answers 500 for such an account. New registrations record a refusal instead; the stored entries were not changed.
  - *Where to start:* Find the accounts by the null in `users.consent_history` and correct the entry by hand, or read a null as a refusal.
- **Restriction of Processing (Art. 18):**
  - *Why not:* There is no "freeze but do not delete" account state. It would need a new user state handled in every query path (orders, cart, admin), and it is rarely used in a small shop.
  - *Where to start:* Add an account flag that blocks logins and processing jobs while keeping the data, and handle requests manually until then.
- **Records of Processing (Art. 30):**
  - *Why not:* A record of processing activities is a document kept by whoever operates the shop (what is processed, why, for how long, who receives it), not application behaviour.
  - *Where to start:* Write it for the deployment, using the data model and `docs/OPERATIONS.md` as inputs.
- **Breach Procedure (Art. 33 and 34):**
  - *Why not:* Detecting a breach, assessing the risk and notifying the supervisory authority and users within 72 hours is an incident-response process of the operator, not something to encode as an endpoint.
  - *Where to start:* Write the procedure for the deployment; the structured logs with request ids are the main evidence source.
- **Crypto-Shredding of Backups:**
  - *Why not:* Erasure scrubs the live database, but a database backup taken before it still holds the data until that backup is deleted. Per-user encryption keys, destroyed on erasure, would make old backups unreadable, but they need a key-management service and a migration of every personal-data column.
  - *Where to start:* Keep backups for a short, documented time so that erased data ages out, and say so in the privacy policy; then evaluate field-level encryption with a KMS.
- **Export Archives on More Than One Host:**
  - *Why not:* The worker writes export archives to `GDPR_EXPORT_DIR`, a Docker volume the `api` service mounts too, so both must run on one host. Several hosts need storage they all reach, which the project does not have.
  - *Where to start:* Write the archive to object storage (S3 or compatible) and have the download route stream it from there; the request record and the route stay as they are.
- **Legal Document Templates Are Not Legal Advice:**
  - *Why not:* The built-in [`privacy-policy.md`](../app/legal/privacy-policy.md), [`terms-of-service.md`](../app/legal/terms-of-service.md), and `cookie-policy.md` under `app/legal/` are starting templates, not legal advice or complete shop disclosures. Before opening a live shop, a lawyer must review them and add what cannot be generated generically by the backend: the official model withdrawal form and the online withdrawal function/button disclosures required by Directive (EU) 2023/2673, the harmonised legal-guarantee notice, the seller's phone number and national registration/consumer disclosures, and the competent supervisory authority.
  - *Where to start:* Point `LEGAL_DOCS_DIR` to lawyer-reviewed Markdown files and update each document's front-matter `version` and `effective` date.

## Payment Reconciliation and Rate Limiting

- **Reconciliation Starts from Local Rows:**
  - *Why not:* The daily reconciliation takes payments recorded in the database and compares each with Stripe. A charge that exists at Stripe but has no local payment row (for example one created by hand in the Dashboard, or by another integration on the same account) is never discovered. A `/pay` attempt that never got an answer from Stripe is reported without a comparison, because there is no id to ask about; when Stripe never received it, the discrepancy stays open until it is closed by hand in the database (no route does it).
  - *Where to start:* List recent PaymentIntents from Stripe and report those without a local row as a new discrepancy kind.
- **Reconciliation Does Not List Disputes from Stripe:**
  - *Why not:* Reconciliation reads the disputes stored on local payment rows and flags a local open dispute past its `evidence_due_by` date. It never lists disputes at Stripe, so a dispute that never produced a local row (for example an event that was lost and not replayed) stays invisible, and its deadline can pass unseen.
  - *Where to start:* List disputes for the reconciliation window at Stripe, which needs the "Disputes: Read" permission on the restricted key (the permission list in `docs/OPERATIONS.md` does not grant it), and compare them with `payment_disputes`.
- **Fixed-Window Rate Limit Residuals:**
  - *Why not:* The limiter counts in fixed windows, so a caller can spend one window's budget at its end and the next one's at its start: up to twice the limit within a short span. When Redis cannot be reached the limiter lets every request through (fail open; only the failed-login count and the count of mails to one mailbox fail closed), so there is no ceiling during an outage.
  - *Where to start:* Smooth bursts with `limit_req` at the proxy; for the outage case, a per-process in-memory fallback limit.
- **Per-User Rate-Limit Buckets Multiply One Address's Budget:**
  - *Why not:* A request with a valid access token is counted per user id, and only the auth routes are always counted per client address. N accounts used from one address get N times `RATE_LIMIT_DEFAULT` (and the other authenticated limits) from that address. Account creation is itself limited per address by `RATE_LIMIT_AUTH`; an account can log in before its email is confirmed, which only placing an order requires.
  - *Where to start:* Add an address-wide counter shared by every account behind it, or keep the per-user buckets and rely on the auth-route limits.
- **Login Lockout Uses a Fixed Window:**
  - *Why not:* Failed logins are counted in fixed windows: `RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL_AND_ADDRESS` (10 per 15 minutes) and `RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL` (100 per hour). A window expires all at once, the lock does not grow with repeated failures and there is no exponential backoff. A guesser can start again when the window ends, and the count does not carry into the next window. The per-email count locks the account at every address it was not logged in from within `REFRESH_SESSION_MAX_DAYS`, so an attacker with many addresses can still keep an owner out who logs in from a new network.
  - *Where to start:* Keep a per-email failure history with a growing delay or a sliding window if the fixed window is too permissive, while keeping the per-address and per-email counts.

## Testing and Verification Limitations

- **Extended Soak Test Duration (Campaign Finding T7):**
  - *Why not:* The 1-hour load soak showed API memory growth of 6.4 MiB (~1%) with a decelerating rate consistent with Python allocator warmup. Confirming a permanent RSS plateau requires a 4 to 6 hour continuous soak on isolated hardware.
  - *Where to start:* Execute a 6-hour Locust load benchmark on a dedicated machine.
- **CI Trivy Database Caching (Campaign Finding T1):**
  - *Why not:* Continuous integration downloads the full Trivy vulnerability database once per run (the three image scans share it through a Docker volume), risking registry rate limits during heavy CI usage.
  - *Where to start:* Cache the Trivy cache directory across workflow runs in GitHub Actions.

See also: [ARCHITECTURE.md](ARCHITECTURE.md), [OPERATIONS.md](OPERATIONS.md), [PERFORMANCE.md](PERFORMANCE.md), [RESILIENCE.md](RESILIENCE.md), [reports/final-test-campaign.md](reports/final-test-campaign.md).
