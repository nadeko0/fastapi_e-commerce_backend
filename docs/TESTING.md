# Testing Strategy and Test Suite

Software that processes money cannot rely on good intentions or manual smoke testing. The testing strategy follows a rigorous pyramid: thousands of deterministic unit tests at the base, real database and service integration in the middle, property and contract fuzzing to explore edge cases, and mutation testing to prove that the tests actually catch bugs.

## Test Pyramid

```mermaid
flowchart TD
    E2E["E2E Tests (Stripe Test Mode, Stripe CLI, 54 live Stripe cases)"] --> Fuzz["Contract & Fuzz (Schemathesis, Hypothesis State Machines)"]
    Fuzz --> Integration["Integration Tests (PostgreSQL 18, SQLite WAL, Real Redis, 3,394 cases)"]
    Integration --> Unit["Unit Tests (Deterministic Mocks, Invariants, 3,068 cases)"]
```

1. **Unit Tests:** Fast, isolated tests covering models, services, schema serialization, and money calculations. All external I/O (Stripe, Redis, SMTP) is mocked deterministically.
2. **Integration Tests:** Executed across SQLite (local development) and PostgreSQL 18, the version Compose deploys (CI). Tests verify row locking in payment paths, database CHECK constraints, lower(email) unique indexes, and Alembic migrations.
3. **Property and State-Machine Tests:** Hypothesis generates pseudo-random inputs to find boundary bugs. Stateful tests (`PaymentChain`) exercise arbitrary sequences of orders, payments, cancellations, and refunds. One property test discovered that normalizing the German letter "ß" expands "0ß" into two characters ("0SS"), quietly invalidating ISO country code length invariants.
4. **Contract and Fuzz Testing:** Schemathesis was run against the 4.0.0 OpenAPI document (54 paths), outside this suite. It uncovered unhandled 500 errors on NUL bytes (`\x00`) and lone surrogates, prompting global input sanitization.
5. **E2E Tests (Stripe Test Mode):** Black-box tests driven against real Stripe test-mode endpoints (`api.stripe.com`) with webhook forwarding via the Stripe CLI.
6. **Mutation Testing:** Automated fault injection with `mutmut 3.8.1` over all of `app/`, run on release 7.1.0. The fresh run produced 12,720 mutants: 10,493 killed by a failing test, 2,024 survived, 203 in mutmut's timeout category. The strict score is 10,493 / (10,493 + 2,024) = 83.8%; counting the timeouts as detected gives (10,493 + 203) / 12,720 = 84.1%. The 203 timeouts are mutmut's own category, not test gaps: in the first run it split into 166 runs that crashed while the app was built (exit 255 in seconds) and 6 that hit the wall limit, such as `tasks.clear_expired_idempotency_keys` at 426.7 s of a 426.5 s limit; mutmut counts both as killed in its own score, so they are reported separately from the strict score. Of the 2,024 survivors, 672 had not been seen in the earlier run and were almost all import-time code (`app.main`, `app.core.openapi`) that mutmut's forkserver builds before it sets `MUTANT_UNDER_TEST`; a check in fresh processes killed 587 of them, left 80 and timed out 5, which brings the strict score to (10,493 + 587) / (10,493 + 587 + 1,437) = 88.5%. The PostgreSQL lock pass then re-ran the lock-sensitive survivors on a real server: 90 strict mutants gave 66 killed, 24 survived, 0 timeout; 68 rest mutants gave 49 killed, 19 survived; the GDPR pass gave 2 killed and 11 survived out of 13; the race tests killed all 8 survivors that needed PostgreSQL proof, in two rounds. The read of every one of the 2,100 first-run survivors put about 455 in real test gaps (the gap tests written for them killed 118 of the 121 tabulated GAP/EDGE survivors; the second run killed 544 of the 2,100 in all), about 520 as equivalent mutants, about 1,000 as log-text changes or the Stripe test double, about 75 as exact boundaries and about 40 as PostgreSQL-only behaviours; `_inputs/survivors-report.md` records the final targeted and lock set as 56 distinct mutants: 13 test gaps, 11 log-text-only, 24 equivalent and 8 PostgreSQL-only; the new tests and the race run kill the 13 gaps and the 8 PostgreSQL-only mutants, leaving the 11 log-text-only and 24 equivalent ones. What was not killed is therefore not hidden: the groups are equivalent mutants, log-text-only changes, exact boundaries and PostgreSQL-only behaviours (the last now killed on PostgreSQL), and the gap tests cover the named test gaps. Writing the gap tests from the survivors found two real defects, the GDPR deletion request id and IPv6 CORS origins; the production smoke test found a third, a missing `packaging` dependency that stopped the Celery worker and beat in the image. All three are fixed in 7.1.0. Mutation testing runs by hand, not in CI; the 7.1 run took about 2 h 20 min on the 30-worker server, after about 30 h on the laptop for 10,412 mutants.

## Continuous Integration Pipeline

GitHub Actions runs 4 jobs on ubuntu-latest, on pushes and pull requests to `main`. A new push to a pull request cancels its older run; runs on `main` always finish.

```mermaid
flowchart TD
    subgraph Parallel Checks
        lint["lint (Ruff, mypy, module length, pip-audit, gitleaks, zizmor, ShellCheck, Hadolint, production Compose file)"]
        test["test (SQLite and fakeredis, coverage gates)"]
        integration["integration (PostgreSQL 18, Redis 8.12, previous release on new migrations)"]
    end
    lint --> docker_build["docker-build (app, postgres and redis images: build, Trivy scan and Compose smoke test)"]
    test --> docker_build
    integration --> docker_build
```

- **lint:** Runs Ruff across `app` and `tests` (the pycodestyle, Pyflakes, isort and warning rules plus pyupgrade, bugbear, async, naive-datetime, FastAPI, simplify, logging, return, pytest, print and security (Bandit's rules, `S`, in `app` only) rule sets; the full list is in `pyproject.toml`), and static type checking with `mypy` over `app` (`warn_return_any`, `warn_unreachable`, `disallow_any_generics` and extra error codes everywhere; fully annotated definitions in the payment layer and `app/tasks.py`). It also fails when a module under `app/` has more than 800 lines (the aim is 500), and Ruff limits a function in `app/` to complexity 15, 15 branches and 60 statements (C901, PLR0912, PLR0915; the tests are exempt). It also checks that `deploy/compose.prod.yml` is valid, runs ShellCheck on the shell scripts, Hadolint on the Dockerfiles, zizmor on the workflows and gitleaks on the whole history. Last, `pip-audit` checks the packages pinned in `uv.lock` (all groups, by hash) against the PyPI Advisory Database. Naive local time (`datetime.now()` without a zone, `date.today()`) is caught by Ruff's DTZ rules in the code itself, so no job runs the suite under other time zones (until 6.2.0 a 7-zone matrix did).
- **test:** Executes the primary suite in parallel on SQLite, runs timing-sensitive tests sequentially, and enforces the coverage gates.
- **integration:** Runs on the PostgreSQL 18 and Redis 8.12 images Compose deploys: the whole suite on PostgreSQL (including schema round-trip tests across every revision, `tests/integration/test_postgres_migration_roundtrip.py`), the timing-sensitive database tests alone, the `real_redis` parity tests, and last the newest tagged release's database tests of orders, payments, checkout, carts, refunds, users and addresses on the current migrations (`.github/scripts/migration_compat.sh`; that release's tests about the migrations themselves are left out, and it ends at once when `migrations/` is unchanged since the tag).
- **docker-build:** Builds the production app image and the `docker/postgres` and `docker/redis` images that Compose builds, scans all three with Trivy, and starts the `docker-compose.yml` stack (`db`, `redis`, `migrate`, `api`) to verify `/livez` and `/readyz`. It needs the three jobs above.

The `lint` job also runs `deploy/test_ecommerce_deploy.sh`, the tests of the demo's deploy command (127 checks at 7.1.1). They run the real script: the rejection cases as sshd would run it, and the roll-out, rollback and compose-check cases by sourcing it and calling its `main`, with stand-ins for `docker` and `curl` that log their calls. They need `bash` and `flock`, which the Ubuntu runner has. [`deploy.yml`](../.github/workflows/deploy.yml) is a separate workflow that runs only on a `vX.Y.Z` tag; it re-checks that `lint`, `test`, `integration` and `docker-build` are green on the tagged commit (see [DEPLOYMENT.md](DEPLOYMENT.md)).

Secrets are caught before they are committed, not after the push: the `gitleaks` hook of `.pre-commit-config.yaml` (see Pre-commit Hooks below). `.gitleaks.toml` allowlists one placeholder: the JWT-shaped example of the `Token` response in `app/schemas/user.py` and the OpenAPI snapshot, only when the file and the exact placeholder value both match, so a real token in those files is still reported.

## Test Markers and Isolation

Configuration in `pyproject.toml` and `tests/conftest.py` ensures hermetic, reproducible execution:

- `timing_sensitive`: Tests asserting elapsed wall-clock time or event-loop latency. Deselected during parallel runs (`-m "not timing_sensitive"`) to prevent CPU contention flakes, then executed sequentially.
- `db_sensitive`: Tests dependent on PostgreSQL features (row locks, constraints, migrations). Selected automatically by filename pattern in `tests/conftest.py`.
- `real_redis`: Tests executed against a live Redis instance when `REAL_REDIS_URL` is set.

### Conftest Hermetic Behaviour

- **Redis:** `fakeredis` backs `RedisService` and async clients on a shared `FakeServer`. `REDIS_PORT=1` is set in the test environment so unmocked network calls fail immediately.
- **Payments and Email:** `PAYMENT_PROVIDER=mock` and `EMAIL_PROVIDER=logging` prevent external network traffic. The mock compares only the amount and currency when an idempotency key is reused, where Stripe compares every parameter; the API cannot reach that difference, because the application compares the whole request under its own `Idempotency-Key` first, so the mock is left simpler.
- **Password Hashing:** `BCRYPT_ROUNDS=4` minimizes CPU time during mass user creation.
- **Database Isolation:** For SQLite, each worker uses a dedicated file database in WAL mode (`PRAGMA journal_mode=WAL`, `synchronous=OFF`). For PostgreSQL, each test session creates a unique database (`ecom_pgtests_<epoch>_<hex>`), runs `alembic upgrade head`, and drops the database on exit. The throwaway databases of the migration tests are named the same way. Test startup removes stale temporary databases older than one day left by aborted runs on both SQLite (`ecommerce-tests-*`) and PostgreSQL (`ecom_pgtests_*`).
- **Random Test Order:** `pytest-randomly` is enabled by default to run tests in randomized order. Each run prints its seed in the header (`Using --randomly-seed=N`) and, because `-q` hides the header, again at the end (`random order seed: rerun with --randomly-seed=N`). Reproduce an exact execution order with `pytest --randomly-seed=N`, or disable randomization with `-p no:randomly`.
- **Network Blocking:** `pytest-socket` in addopts blocks outbound socket calls (`--allow-hosts=127.0.0.1,::1,localhost --allow-unix-socket`). It intercepts Python's `socket.connect` (blocking unmocked HTTP and SMTP clients). It does not intercept libpq (PostgreSQL's C client) or DNS lookups. Running against a `TEST_DATABASE_URL` on another host requires adding that host to `--allow-hosts`. Live Stripe integration tests are explicitly marked with `enable_socket`.
- **Specialized Test Suites:** The suite includes regression suites in `tests/torture_suite`, `tests/strict_domain_audit`, and `tests/audit_verification`. Setting `TORTURE_FULL=1` enables exhaustive property and concurrency exploration.
- **Table Cleanup:** An engine hook (`Engine.before_cursor_execute`) tracks dirty tables during each test. The autouse fixture `_reset_database` issues fast SQL deletes and sequence resets only for modified tables before each test.

## Execution Commands

### Fast Local Execution
Run the full test suite in parallel using pytest-xdist, followed by timing tests:
```bash
uv run pytest tests/ -q -n 2 --dist worksteal -m "not timing_sensitive"
uv run pytest tests/ -q -m timing_sensitive
```

### PostgreSQL Integration Suite
Execute tests against a live PostgreSQL server (requires `CREATEDB` privilege):
```bash
TEST_DATABASE_URL=postgresql+psycopg://ci:ci@localhost:5432/ci uv run pytest tests/ -m "not timing_sensitive" -q -n 2 --dist worksteal
TEST_DATABASE_URL=postgresql+psycopg://ci:ci@localhost:5432/ci uv run pytest tests/ -m "db_sensitive and timing_sensitive" -q
```

### Real Redis Parity Suite
Validate Redis Lua scripts, token TTLs, and concurrency against a real server:
```bash
REAL_REDIS_URL=redis://localhost:6379/0 uv run pytest tests/ -m real_redis -q
```

### Live Stripe Integration Tests
Live tests make real network calls to `api.stripe.com` in Stripe test mode. They are skipped unless the `STRIPE_SECRET_KEY` environment variable contains a valid test key (not a placeholder) or `.env.test` is provided:
```bash
STRIPE_SECRET_KEY=<your Stripe test secret key> uv run pytest tests/integration/test_payment_live_stripe.py tests/integration/test_checkout_session_live_stripe.py tests/integration/test_payment_live_journey.py tests/integration/test_reconciliation_live_stripe.py
```

### Hypothesis Profiles
Select property testing budgets using `HYPOTHESIS_PROFILE`:
- `dev`: 100 examples, 200 ms deadline (default).
- `ci`: 200 examples, derandomized, deadlines disabled, `print_blob=True`.
- `explore`: 200 examples with randomized seeds to uncover novel failure modes. A failing example is saved in `.hypothesis/examples` (as under `dev`) and replayed first by the next run until it passes:
```bash
HYPOTHESIS_PROFILE=explore uv run pytest tests/integration/test_payment_state_machine.py
```

### OpenAPI Contract Snapshot
`tests/unit/test_openapi_contract.py` (31 tests) checks what the OpenAPI document promises beyond its shape: the operation ids, the values of free-text response fields, the response fields that are always present, the 429 response and the admin marker. The snapshot test, which pins the shape (including the cookie and response headers), prevents accidental API contract drift against `tests/snapshots/openapi.json`:
```bash
# Verify schema matches snapshot:
uv run pytest tests/unit/test_openapi_snapshot.py

# Update snapshot after intended schema changes:
UPDATE_OPENAPI_SNAPSHOT=1 uv run pytest tests/unit/test_openapi_snapshot.py
```

### Coverage and Payment Layer Gate
CI enforces an overall 85% coverage gate and a strict 100% line and branch gate on the financial core:
```bash
# Measure combined coverage:
uv run pytest tests/ -q -n auto --dist worksteal -m "not timing_sensitive" --cov=app --cov-report= --cov-fail-under=0
uv run pytest tests/ -q -m timing_sensitive --cov=app --cov-append --cov-report=term-missing --cov-report=xml

# Enforce 100% payment layer gate:
uv run coverage report --fail-under=100 \
  --include="app/api/v1/orders/*.py,app/api/v1/admin/payments.py,app/services/orders.py,app/services/payment/*.py,app/schemas/order.py,app/models/order.py,app/models/order_items.py,app/models/payment.py,app/models/payment_ledger.py,app/tasks.py,app/services/email/messages.py,app/services/email/templates.py,app/services/stripe_events.py,app/services/stripe_event_redaction.py,app/services/reconciliation.py,app/models/payment_discrepancy.py,app/schemas/webhook_event.py" \
  --omit="app/services/payment/stripe_provider.py"
```

### Type Checking
Run static type verification with mypy across `app/` (the tests are not type-checked: Ruff covers them, and their fixtures and Hypothesis strategies would need annotations that prove little):
```bash
uv run mypy
```

### Local Benchmarks
Run performance benchmarks for hot execution paths:
```bash
uv run pytest tests/benchmarks --benchmark-enable --benchmark-only
```

They run by hand, not in CI: compare two commits on the same machine, as runners of one kind differ in CPU model.

### Pre-commit Hooks
`.pre-commit-config.yaml` runs with `prek` (a dev dependency) before each commit: gitleaks on the staged changes, zizmor on the workflow, Ruff, a check that `uv.lock` matches `pyproject.toml`, and generic file checks (YAML and TOML syntax, large files, trailing whitespace, final newline). Install it once per clone:
```bash
uv run prek install
uv run prek run --all-files   # on demand
```

## Verified Metrics for Release v7.1.0

Verification results on release v7.1.0; a row measured on an earlier release says which:

| Metric | Measured Value | Standard / Target |
|---|---|---|
| SQLite Test Suite | 7,063 passed, 133 skipped without their services (+ 124 timing), random order (`uv run pytest tests/ -q -n 4 -m "not timing_sensitive" -p no:cacheprovider`) | 0 failures |
| PostgreSQL Test Suite | 7,136 passed, 60 skipped on PostgreSQL 18.6 and Redis 8.8 in the stand (165.02 s); 28 Redis-semantics tests on the real Redis server | Full migration and constraint parity |
| Stand flake runs | 25 full random-order runs at 4 workers (15 on PostgreSQL and Redis, 10 on SQLite), all green; 5 timing-sensitive runs green | 0 failures |
| Hypothesis `explore` profile with random seeds | 100 runs of every `@given` test and 20 runs of the stateful machines at campaign budgets (including T33's `PaymentWorld`): two failures, both defects in the tests, fixed in `ee4a0ff` (a generated email inside the fixed password; `CartWorld` dropped lines beyond the cap that the API keeps under the guest cookie) | No falsifying example in the code after the fixes |
| Migration Round Trip | v7.0.0 code on the 7.1.0 migrations: 2,476 passed, 57 skipped, exit 0 at 4 workers | Previous release keeps working on the new schema |
| Live Stripe Test Suite | 128 passed with `STRIPE_LIVE_SLOW=1` against the real Stripe test account | api.stripe.com sandbox |
| Production deployment smoke | 16 of 16: health, docs 404, SETUP administrator, login, catalog, order, pay with `pm_card_visa` to paid, Checkout Session; no secret in any log | Production Compose stack per SETUP.md |
| Payment Layer Coverage | 100.0% line and branch on the listed payment-layer files (the mock provider file is excluded) | Zero uncovered branches in financial path |
| Overall Coverage (lines and branches combined) | 99.4% (99.39% in the coverage report; source: `app`) | Fail-under gate set to 85% |
| Mutation Score (mutmut 3.8.1, v7.1.0) | 83.8% strict score: 10,493 killed / (10,493 killed + 2,024 survived) of 12,720 mutants; 203 timeouts counted separately, at 84.1% as (10,493 + 203) / 12,720. After the fresh-process check of 672 new survivors added 587 kills: 11,080 / (11,080 + 1,437) = 88.5%. The PostgreSQL lock pass and the survivor triage are in item 6 above | 56 distinct survivors triaged: 13 test gaps closed, 11 log-text-only, 24 equivalent, 8 PostgreSQL-only (all 8 killed by the race tests) |
| Load and soak (two-server run) | Stage 1 production: 1,290 requests, p95 254.9 ms; 10-user real Stripe: 1,263 requests, 2.11 req/s, p50/p95/p99 13.5/164.7/530.5 ms. Stage 2: steady 11,068 requests, p95 36.5 ms; overload 47,578 requests, p95 36.5 ms; 120-user soak 74,149 requests in the checks, 24.81 req/s, p50/p95/p99 10.7/37.5/279.3 ms. Every stage: 0 5xx, no unprocessed webhook, stock exact | See [PERFORMANCE.md](PERFORMANCE.md) |
| Rollback drill on the live demo (v7.1.1, 2026-12-09) | The real `ecommerce-deploy` as the `deploy` user, on a local image of v7.1.1 with `CMD ["false"]`, with `docker pull` and the image-digest line replaced by a stand-in: exit 1, log `deploy of v9.9.9 FAILED` then `rolled back to v7.1.1`, containers healthy on the old images afterwards. `/readyz` answered 502 for about 10 s in between (5 of 15 probes, 2 s apart); before `init: true` was applied it was 5 min 44 s (166 probes) | Automatic rollback; the downtime is a known limit, see [DEPLOYMENT.md](DEPLOYMENT.md#rollback) and [LIMITATIONS.md](LIMITATIONS.md) |
| CI Execution Time | 4 jobs; per-job timeouts of 10, 20, 30 and 30 minutes | Fully automated GitHub Actions workflow |

## Campaign Reports

Detailed test methodologies, logs, and remediation records live in the reports directory:
- [Final Test Campaign Overview](reports/final-test-campaign.md): Exit criteria, process, and results.
- [Stage T1: Supply Chain & Static Security](reports/T1-supply-chain.md): Trivy, gitleaks, pip-audit.
- [Stage T2: Test Polygon Environment](reports/T2-test-environment.md): Staging setup and core isolation.
- [Stage T3: Contract and Fuzz Testing](reports/T3-schemathesis.md): Schemathesis contract validation.
- [Stage T4: End-to-End Black-Box Verification](reports/T4-e2e.md): Stripe CLI and webhook flows.
- [Stage T5: Migrations and Disaster Recovery](reports/T5-migrations-backup.md): Schema diffs and backup restore.
- [Stage T6: Dynamic Security Testing](reports/T6-dast-owasp.md): OWASP ZAP and vulnerability remediation.
- [Stage T7: Load and Soak Testing](reports/T7-load.md): Locust load benchmarks and resource trends.
- [Stage T8: Chaos and Resilience](reports/T8-chaos.md): Fault injection and autonomous recovery.
- [Stage T9: Live Server Verification](reports/T9-live-server.md): Shared VPS deployment over SSH tunnel.
- [Stage T10: Mutation Testing](reports/T10-mutation.md): Fault injection with mutmut 3.8.0.
- [Daylight Saving Time Verification](reports/daylight-saving-time.md): Clock shift simulations across timezones.
- [Remediated Defects (fixes-4.0.x)](reports/fixes-4.0.x.md): Root cause analysis and commits for fixes X1 to X10.

See also: [PERFORMANCE.md](PERFORMANCE.md), [RESILIENCE.md](RESILIENCE.md), [ARCHITECTURE.md](ARCHITECTURE.md), [API.md](API.md).
