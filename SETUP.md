# Setup and Local Development

Getting a transactional e-commerce backend running locally should be predictable: clone the repository, synchronize pinned dependencies, configure environment variables, and run migrations.

## Prerequisites

- **Python 3.13** (what CI and the image use; newer versions are not tested)
- **uv** for dependency management, 0.13.17 is the version CI pins ([installation guide](https://docs.astral.sh/uv/getting-started/installation/))
- **Docker Engine** and **Docker Compose** (the `docker compose` plugin); last run with Docker Engine 29 (November 2026), older versions are not tested
- **Git**
- Optional: **Stripe CLI** for local webhook forwarding

## Local Development Setup

### 1. Synchronize Dependencies

This project manages virtual environments and dependencies with `uv`:

```bash
uv sync
```

This creates `.venv` and installs the exact dependency versions locked in `uv.lock`. Execute subsequent commands using `uv run <command>`, or activate the environment directly via `.venv\Scripts\activate` (Windows) or `source .venv/bin/activate` (Linux/macOS).

### 2. Configure Environment Variables

Copy the template configuration to create a local `.env`:

```bash
cp .env.example .env
```

The application uses Pydantic Settings (`app/core/config.py`). The following settings have no default and **must** be defined in `.env`; the two exceptions, `EMAIL_PROVIDER` and `SMTP_TLS_VERIFY`, have defaults but are listed because local work usually changes them:

| Setting Name | Purpose | Example Value for Local Development |
|---|---|---|
| `ENVIRONMENT` | Runtime mode: `development`, `test`, `staging`, or `production` | `development` |
| `JWT_SECRET_KEY` | HMAC secret for signing access and refresh tokens | Random 64-character hex string (`openssl rand -hex 32`) |
| `POSTGRES_SERVER` | PostgreSQL server hostname or IP | `localhost` (or `db` inside Docker Compose) |
| `POSTGRES_USER` | PostgreSQL superuser and schema owner | `postgres` |
| `POSTGRES_PASSWORD` | PostgreSQL superuser password | Local database password |
| `POSTGRES_DB` | PostgreSQL database name | `ecommerce` |
| `APP_DB_USER`, `APP_DB_PASSWORD` | Application's restricted database role, required by Docker Compose | See `.env.example` |
| `REDIS_HOST` | Redis server hostname or IP | `localhost` (or `redis` inside Docker Compose) |
| `REDIS_PASSWORD` | Redis password. Optional for the application in development, but Docker Compose refuses to start without it, and `staging` and `production` require at least 16 bytes | See `.env.example` |
| `EMAIL_PROVIDER` | `smtp` (default) sends mail; `logging` only logs and is refused in `staging` and `production` | `logging` for local work without a mail server |
| `SMTP_HOST` | Mail transfer agent hostname. The connection is upgraded with STARTTLS (port 587; port 465 is not supported) and the server certificate is verified against the system CAs. For a relay with a private CA, set `SSL_CERT_FILE` (or `SSL_CERT_DIR`) in the environment of the api and worker processes | `localhost` |
| `SMTP_TLS_VERIFY` | `true` (default) verifies the SMTP server certificate and host name; `false` skips the check for a local mail catcher with a self-signed certificate and is refused in `staging` and `production` | `false` with Mailpit |
| `SMTP_USER` | Mail authentication username | Local username or placeholder |
| `SMTP_PASSWORD` | Mail authentication password | Local password or placeholder |
| `EMAILS_FROM_EMAIL` | Sender address on transactional emails | `noreply@example.com` |
| `EMAILS_FROM_NAME` | Sender display name | `Store Support` |

Token lifetimes have defaults and are listed in `.env.example`:

| Setting Name | Purpose | Default |
|---|---|---|
| `ACCESS_TOKEN_EXPIRE_MINUTES` | Lifetime of an access token (1 to 60) | `15` |
| `REFRESH_TOKEN_EXPIRE_DAYS` | Lifetime of one refresh token; each refresh hands out a new one (1 to 30) | `7` |
| `REFRESH_SESSION_MAX_DAYS` | Longest a login's session lasts, however often it is refreshed; after it `POST /api/v1/users/refresh` answers 401 and the user logs in again. At least `REFRESH_TOKEN_EXPIRE_DAYS` and at most 90 | `30` |
| `PASSWORD_RESET_TOKEN_EXPIRE_MINUTES` | Lifetime of a password-reset link (at least 1) | `60` |

#### Environment Modes (`ENVIRONMENT`)

The `ENVIRONMENT` variable dictates security constraints and runtime behavior:
- `development`: Changes three defaults: `DEBUG` is on (which also turns on uvicorn's auto-reload, watching `app/` only), `WORKERS` is 1 and `DB_POOL_SIZE` is 5. A value you set is kept. In `staging` and `production`, `DEBUG=True` is ignored with a warning. Interactive OpenAPI documentation is enabled at `/api/v1/docs` and `/redoc`. Deployment secret strength checks are skipped.
- `test`: For a non-production environment without the development overrides (pytest itself runs as `development` unless `ENVIRONMENT` is already set). Allows `LOG_LEVEL=DEBUG`, skips production secret checks, and maintains interactive documentation.
- `staging` and `production`: Enforces strict production deployment gates in `Settings.check_deployment_settings`. Forbids `LOG_LEVEL=DEBUG`, requires `BCRYPT_ROUNDS >= 12`, enforces `PAYMENT_PROVIDER=stripe`, `EMAIL_PROVIDER=smtp` and `SMTP_TLS_VERIFY=true`, mandates non-placeholder secrets meeting minimum length requirements, and requires `FRONTEND_URL` to start with `https://`. In `production`, interactive documentation (`/api/v1/docs`, `/redoc`, and `/api/v1/openapi.json`) is disabled (returns 404).

### 3. Running Services Locally

Supported servers: PostgreSQL 18 (what CI tests and `docker-compose.yml` runs; 16 and 17 were tested until 6.2.0) and Redis 8.12 (what CI tests and `docker-compose.yml` runs). The redis-py 8.2 client supports Redis 7.2 and later, but versions before 8.12 are not tested here.

Start local PostgreSQL and Redis servers, then run database migrations:

```bash
uv run alembic upgrade head
```

Run the application components in separate terminal windows:

```bash
# 1. FastAPI application (uvicorn)
uv run python main.py
# (On Windows, main.py explicitly selects SelectorEventLoop for psycopg async compatibility)

# 2. Celery background worker
uv run celery -A app.tasks worker --loglevel=info

# 3. Celery beat periodic scheduler
uv run celery -A app.tasks beat --loglevel=info
```

The API will be available at `http://localhost:8000` (docs at `http://localhost:8000/api/v1/docs`).

## Docker Compose Setup

Docker Compose provides a complete, isolated environment matching production topology. `docker-compose.yml` is the file for this machine and for the CI smoke test; the demo on a VPS uses another one, [`deploy/compose.prod.yml`](deploy/compose.prod.yml), which pulls a released image by tag instead of building it. That deployment, with its release flow and rollback, is in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

### 1. Compose Configuration and Roles

`docker-compose.yml` does not set the service host names. In `.env`, set `POSTGRES_SERVER=db` and `REDIS_HOST=redis` before `docker compose up`; the `localhost` values are for running on the host. `REDIS_PASSWORD` is strictly required (`:?` expansion prevents starting unauthenticated).

The `db` and `redis` services are built locally from `docker/postgres/Dockerfile` and `docker/redis/Dockerfile`: the official PostgreSQL 18 and Redis 8.12 Alpine images (pinned by digest) with `apk upgrade` applied, so `docker compose up --build` is the way to start them. A PostgreSQL data volume created by a 5.x stack (PostgreSQL 15) is refused by the 18 image; the dump-and-restore procedure is in "PostgreSQL Major Upgrades" in [docs/OPERATIONS.md](docs/OPERATIONS.md#postgresql-major-upgrades-postgresql-15-to-18).

PostgreSQL implements role separation via `docker/postgres/initdb/10-app-role.sh`:
- `POSTGRES_USER`: Superuser and schema owner. Owns the tables and executes schema migrations.
- `APP_DB_USER`: Unprivileged runtime role used by the `api`, `celery-worker`, and `celery-beat` services. It possesses DML rights (SELECT, INSERT, UPDATE, DELETE) and sequence usage, but zero DDL rights (cannot CREATE, ALTER, or DROP tables).

### 2. Build and Start the Stack

```bash
# Start background infrastructure (db, redis) and runtime services (api, celery-worker, celery-beat)
docker compose up --build -d

# Check service health
docker compose ps

# View logs
docker compose logs -f api
```

### 3. Run Database Migrations

Because the `api` container runs under the unprivileged `APP_DB_USER` role, it cannot modify database schemas. Migrations must be executed via the dedicated `migrate` profile as the schema owner:

```bash
docker compose --profile migrate run --rm migrate
```

`api`, `celery-worker`, `celery-beat` and `migrate` run one image, `ecommerce-app:local`, which `up` does not rebuild for the `migrate` profile. After updating the code, run `docker compose up -d --build` before this command, so that the migrations come from the same code as the application.

> [!WARNING]
> Never attempt to run `docker compose exec api alembic upgrade head`. The runtime application role has no DDL permissions, and Alembic will fail with a PostgreSQL permission denied error.

Published host ports:
- API: `http://localhost:8000` (port controlled by `DOCKER_API_PORT`, bind address by `DOCKER_API_BIND`, default `127.0.0.1`: this machine only; to reach it from another one, a phone on the same network for example, set `0.0.0.0` together with your own secrets in `.env`; the container binds to internal 8000)
- PostgreSQL: `127.0.0.1:5432` (loopback only, controlled by `DOCKER_POSTGRES_PORT`)
- Redis: `127.0.0.1:6379` (loopback only, controlled by `DOCKER_REDIS_PORT`)

## Creating the First Administrator

There is no command-line tool to create an administrator. To create one:

1. Register a standard user account through the API (`POST /api/v1/users/register`) or interactive documentation:
   ```bash
   curl -X POST http://localhost:8000/api/v1/users/register \
     -H "Content-Type: application/json" \
     -d '{"email": "admin@example.com", "password": "SuperSecretPassword123!", "privacy_policy_accepted": true}'
   ```
2. Promote the user to the `admin` role (and mark the e-mail verified) as the database owner. The variables are expanded inside the `db` container, which has them from `.env`:
   ```bash
   docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
   UPDATE users SET role = 'admin', is_email_verified = true
   WHERE lower(email) = lower('admin@example.com');
   SQL
   ```

For a local non-Docker PostgreSQL database, execute the same query via `psql -U postgres -d ecommerce`.

## Payment Configuration

### Mock Provider

For offline testing without a Stripe account, keep the default setting:

```env
PAYMENT_PROVIDER=mock
```

The mock provider simulates successful transactions, test-card declines, and refund lifecycles entirely in-memory without making external network calls.

### Real Stripe Development

To integrate with Stripe test mode:

1. In `.env`, set `PAYMENT_PROVIDER=stripe` and provide your test keys:
   ```env
   PAYMENT_PROVIDER=stripe
   STRIPE_SECRET_KEY=<your-stripe-secret-key>
   ```
2. Forward incoming Stripe webhooks to your local API instance using the Stripe CLI:
   ```bash
   stripe listen --forward-to http://localhost:8000/api/v1/orders/webhooks/stripe
   ```
   To receive only the 18 event types the API handles, add `--events`:
   ```bash
   stripe listen \
     --events payment_intent.succeeded,payment_intent.payment_failed,payment_intent.canceled,checkout.session.completed,checkout.session.async_payment_succeeded,checkout.session.async_payment_failed,checkout.session.expired,refund.created,refund.updated,refund.failed,charge.refunded,charge.dispute.created,charge.dispute.updated,charge.dispute.closed,charge.dispute.funds_withdrawn,charge.dispute.funds_reinstated,radar.early_fraud_warning.created,radar.early_fraud_warning.updated \
     --forward-to http://localhost:8000/api/v1/orders/webhooks/stripe
   ```
   `stripe listen` sends events in your account's default API version, and with `--latest` in Stripe's latest version. Payment and refund events in both `2024-11-20.acacia` and `2026-10-28.endive` were tested and processed alike; which version to give a production endpoint is in [OPERATIONS.md](docs/OPERATIONS.md#going-live-with-stripe).
3. Copy the webhook signing secret printed by the Stripe CLI into `.env`:
   ```env
   STRIPE_WEBHOOK_SECRET=<your-webhook-signing-secret>
   ```
4. Restart the API and Celery worker so they read the updated secrets.

Standard Stripe test payment tokens (send these `ctoken_card_*` confirmation tokens or `pm_card_*` payment method ids to the API, never raw card numbers):
- `ctoken_card_visa` / `pm_card_visa`: Generates an immediately successful charge (`PaymentStatus.PAID`).
- `ctoken_card_visa_chargeDeclined` / `pm_card_visa_chargeDeclined`: Simulates a declined card (`card_declined / generic_decline`).
- `ctoken_card_authenticationRequired` / `pm_card_authenticationRequired`: Simulates a 3D Secure challenge (`PaymentStatus.REQUIRES_ACTION` with `client_secret` and `next_action`).
- `ctoken_card_createDispute` / `pm_card_createDispute`: Triggers a chargeback dispute webhook (`charge.dispute.created`), placing the associated order on hold for administrative review.

Note: `ctoken_card_*` tokens are provided by the in-process `mock` provider to mirror Stripe's `pm_card_*` test cards. Against real Stripe test mode (`PAYMENT_PROVIDER=stripe`), generate `ctoken_...` tokens via `stripe.createConfirmationToken()` in Stripe.js or Stripe's `POST /v1/test_helpers/confirmation_tokens` endpoint.

## Running Tests

The test suite includes 7,626 automated test cases covering unit logic, PostgreSQL concurrency, property-based invariants, and Stripe test-mode workflows.

To run the full suite locally:

```bash
uv run pytest
```

Tests run in random order by default (via `pytest-randomly`) and print their seed at the end of the run (`random order seed: rerun with --randomly-seed=N`). Network access is blocked by default; a test database on another host needs `--allow-hosts`.

To run type checking:

```bash
uv run mypy
```

See [docs/TESTING.md](docs/TESTING.md) for details on testing against real PostgreSQL engines, and running property tests with Hypothesis. The 4.0 campaign's mutation, fuzz and load runs are described in docs/reports; the 7.1 figures are in [docs/TESTING.md](docs/TESTING.md) and [docs/PERFORMANCE.md](docs/PERFORMANCE.md).

See also: [docs/OPERATIONS.md](docs/OPERATIONS.md), [docs/TESTING.md](docs/TESTING.md), [docs/LIMITATIONS.md](docs/LIMITATIONS.md).
