# FastAPI E-commerce Backend

[![CI](https://github.com/nadeko0/fastapi_e-commerce_backend/actions/workflows/ci.yml/badge.svg)](https://github.com/nadeko0/fastapi_e-commerce_backend/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/nadeko0/fastapi_e-commerce_backend?sort=semver)](https://github.com/nadeko0/fastapi_e-commerce_backend/releases)
![Python](https://img.shields.io/badge/python-3.13-3776AB)
![FastAPI](https://img.shields.io/badge/FastAPI-0.168-009688)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-18-4169E1)
![Redis](https://img.shields.io/badge/Redis-8.12-DC382D)
[![License: MIT](https://img.shields.io/badge/license-MIT-informational)](LICENSE)

![tests](https://img.shields.io/badge/tests-7%2C626%20cases-brightgreen)
![coverage](https://img.shields.io/badge/coverage%20(7.1.0)-99.4%25-brightgreen)
![payment layer](https://img.shields.io/badge/payment%20layer-100%25%20lines%20%2B%20branches-brightgreen)
![mutation score](https://img.shields.io/badge/mutation%20score%20(7.1.0%2C%20all%20of%20app%2F)-83.8%25-brightgreen)

A backend for an online shop: catalog, carts, orders, Stripe payments, refunds and disputes, an admin API and GDPR tooling. It is a **foundation to build a store on**, not a demo: the catalog is product-neutral, and there is deliberately no frontend.

What makes it worth a look is less the feature list than how it was checked. The test suite runs 7,626 cases from 3,303 test functions on SQLite and PostgreSQL, including 54 live Stripe cases. The 4.0 line went through a full release campaign: fuzzing from the OpenAPI schema, end-to-end runs against Stripe's test mode, load and soak tests, chaos experiments (pull the plug on Redis, freeze PostgreSQL, kill a worker mid-payment), a DAST scan, mutation testing and a deployment on a real server. Release 7.1 was checked with a fresh mutation run over all of `app/`, a stand on PostgreSQL 18.6 and Redis 8.8 with live Stripe test mode and migration compatibility, 25 random-order runs at CI's 4 workers, Hypothesis with random seeds (100 runs of every `@given` test and 20 stateful runs), a production deployment smoke test, and a two-server load and soak run. Defects found were fixed or are listed in docs/LIMITATIONS.md, and the reports are in this repository.

## ✨ Features

- **Accounts:** registration (name optional) with email verification and normalised email, JWT access tokens with rotating refresh tokens (reuse revokes the whole family; a session ends after `REFRESH_SESSION_MAX_DAYS`, 30 by default, however often it is refreshed), logout that ends the whole session (its access tokens included), password change and reset that sign out every device, admin role, login lockout, a limit on mails per address, a password policy after NIST 800-63B-4 (8-character minimum).
- **Catalog:** nested categories, products with variants (bought through a variant when active, SKU, attributes, own price and stock; the product page lists them and the lists carry `has_variants`), search, sorting, ETag and conditional requests, JSON Merge Patch for edits.
- **Carts and orders:** guest carts that merge on login, stock reserved under FOR NO KEY UPDATE row locks, order total limit, caps on unpaid orders, on the stock they hold and on orders left unpaid per day, immutable line and shipping snapshots with the recipient's name and phone, an order state machine, automatic expiry of unpaid orders that closes their open payments at Stripe first.
- **Payments:** Stripe PaymentIntents and Checkout Sessions, 3-D Secure, refunds and disputes (a dispute shows as `dispute_status` on the order; a lost one only flags it, stock is corrected by hand in the admin API). Stripe Radar early fraud warnings are recorded per payment for admin review; they change nothing automatically. Admin payment queue and refunds for flagged attempts. Webhooks are stored first and processed by Celery with retries, and a daily reconciliation checks the books against Stripe. One open payment attempt per order, a daily limit on failed card payments per user, and an Idempotency-Key on every money-moving request.
- **API hygiene:** problem details (RFC 9457) for every error, correct status codes (201 + Location, 409 for conflicts, 503 with Retry-After), strict input, money as decimal strings, RateLimit headers, request ids and the W3C `traceparent` trace id in every log line. The OpenAPI document is a typed contract for generated clients: short operationIds, required fields, response headers (ETag, Set-Cookie of the guest cart, X-Request-ID, Retry-After on 429), checked by `tests/unit/test_openapi_contract.py`.
- **Privacy:** GDPR export built in the background as a zip archive and downloaded after login, erasure with active order and dispute protections (a deletion request cancels the account's unpaid orders; paid orders are kept), consent records, retention jobs (deactivated accounts, accounts that never confirmed their email, old Stripe event payloads). What is not covered is listed in [docs/LIMITATIONS.md](docs/LIMITATIONS.md).

## 🧭 Architecture

```mermaid
flowchart LR
    Client([Client]) --> Proxy[Reverse proxy / TLS]
    Proxy --> API

    subgraph App[FastAPI application]
        API[Routers<br/>users · catalog · cart · orders · admin · legal] --> Services[Services<br/>orders · payment · stripe events · reconciliation · GDPR]
    end

    Services --> DB[(PostgreSQL)]
    Services --> Redis[(Redis<br/>carts · cache · rate limits · token state)]
    Services --> Stripe([Stripe])
    Stripe -. webhooks .-> API
    Redis --> Worker[Celery worker and beat<br/>webhooks · e-mails · expiry · reconciliation]
    Worker --> DB
    Worker --> Stripe
```

The full picture, the payment flow, the order state machine and the reasoning behind the main design choices are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## 🚀 Quick start

```bash
git clone https://github.com/nadeko0/fastapi_e-commerce_backend.git
cd fastapi_e-commerce_backend
cp .env.example .env          # set ENVIRONMENT, POSTGRES_SERVER=db, REDIS_HOST=redis, passwords and secrets; see SETUP.md
docker compose up -d --build
docker compose --profile migrate run --rm migrate
```

The API listens on `http://localhost:8000`, with interactive docs at `/api/v1/docs` outside production. Payments use a built-in mock provider until you add Stripe test keys. Running without Docker, creating the first admin and wiring Stripe webhooks are covered in [SETUP.md](SETUP.md).

```bash
uv sync
uv run pytest tests/ -n 2 -m "not timing_sensitive"   # the fast local run
```

## Try the demo API

The demo runs at `https://api.nadeko.dev` with `ENVIRONMENT=production`, where the interactive `/api/v1/docs` page is switched off on purpose (see [SECURITY.md](SECURITY.md)). The API contract is in the repository instead: [open `openapi.json` in Swagger UI](https://petstore.swagger.io/?url=https://raw.githubusercontent.com/nadeko0/fastapi_e-commerce_backend/main/tests/snapshots/openapi.json). That view is for reading only: the file declares no server, so "Try it out" there would call GitHub, not the demo. Use curl for live calls. The catalog endpoints are public and need no login:

```bash
API=https://api.nadeko.dev/api/v1
curl -s "$API/products?page=1&size=3&sort_by=price_asc"   # a page of products, cheapest first
curl -s "$API/products/search?query=desk"                 # search by name and description
curl -s "$API/products/1"                                 # one product, with its variants
curl -s "$API/categories/tree"                            # the category tree
curl -s https://api.nadeko.dev/readyz                     # database and Redis checks
```

Pipe the output through `jq` for readable JSON. Ordering and the rest of the API need an account; the conventions are in [docs/API.md](docs/API.md). How the demo is deployed is in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md); what it deliberately does not do (one shared host, test-mode payments, no real mail, downtime during a failed release) is in [docs/LIMITATIONS.md](docs/LIMITATIONS.md).

## 📚 Documentation

| Document | What you will find |
|---|---|
| [SETUP.md](SETUP.md) | Local development, Docker Compose, first admin, Stripe for development |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Components, flows, state machine, design decisions |
| [docs/API.md](docs/API.md) | Conventions: errors, status codes, idempotency, money, pagination, caching |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Production configuration, proxies, probes, logging, Celery, backups, time zones |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | The demo deployment: release tag to a running container, health check, automatic rollback, how to stop it |
| [docs/TESTING.md](docs/TESTING.md) | Test strategy, how to run the suites, CI and coverage gates, mutation results |
| [docs/PERFORMANCE.md](docs/PERFORMANCE.md) | Load and soak results, overload behaviour, tuning |
| [docs/RESILIENCE.md](docs/RESILIENCE.md) | What happens when Redis, PostgreSQL or a worker fails |
| [SECURITY.md](SECURITY.md) | Reporting a vulnerability, the security design, scan results |
| [docs/LIMITATIONS.md](docs/LIMITATIONS.md) | What it deliberately does not do, and known limitations |
| [CHANGELOG.md](CHANGELOG.md) | Every release from 1.0.0 to today |
| [docs/reports/](docs/reports/README.md) | The test reports: each stage, its numbers and the fixes |
| [docs/HOW-THIS-WAS-BUILT.md](docs/HOW-THIS-WAS-BUILT.md) | Who did what, where the decisions came from, what went wrong |

## 📊 At a glance

Each row says which release it was measured on; the test count is the number of cases pytest collects on the current code.

| | |
|---|---|
| Tests | 7,626 cases from 3,303 test functions on SQLite and PostgreSQL, 54 live Stripe cases |
| Coverage | 99.4 % overall (measured on 7.1.0), lines and branches combined; 100 % on the payment-layer files, the mock provider excluded (enforced in CI) |
| Mutation testing | 83.8 % strict score on 7.1.0: 10,493 of 12,720 mutants killed by a failing test, 2,024 survived, 203 in mutmut's timeout category; formula 10,493 / (10,493 + 2,024). The fresh-process check of 672 new survivors killed 587 (80 survived, 5 timed out), which brings the score to 88.5 %: 11,080 / (11,080 + 1,437). The survivor triage is in [docs/TESTING.md](docs/TESTING.md): about 455 test gaps, about 520 equivalent mutants, about 1,000 log-text or Stripe-double changes, about 75 exact boundaries and about 40 PostgreSQL-only behaviours, with the PostgreSQL-only ones killed by the lock pass |
| CI | 4 jobs: lint (Ruff with its security rules, mypy, pip-audit, gitleaks, zizmor, ShellCheck, Hadolint, a check of the production Compose file), tests with coverage gates, integration on PostgreSQL 18.7 and Redis 8.12.2 (with migration round-trips and the previous release on the new migrations), image build with a Trivy scan. A weekly workflow scans the lock file and the released and deployed images |
| Load (two-server run, measured on 7.1.0) | Stage 1 production smoke: 1,290 requests, p95 254.9 ms; its 10-user real-Stripe part: 1,263 requests, 2.11 req/s, p50/p95/p99 13.5/164.7/530.5 ms. Stage 2 capacity: steady 11,068 requests, p95 36.5 ms; overload 47,578 requests, p95 36.5 ms; 120-user soak 74,149 requests in the checks (74,443 in the summary), 24.81 req/s, p50/p95/p99 10.7/37.5/279.3 ms. Every stage: 0 5xx, no unprocessed webhook, stock exact |
| Chaos (measured on 4.0.x) | Redis or PostgreSQL down: 503 with Retry-After, recovery on its own, no webhook lost or applied twice |
| Security (measured on 4.0.3) | ZAP and a manual OWASP API Top 10 review: no open high or medium issues |
| Load and chaos audit (measured on 6.0.0, two 2-vCPU servers) | 1,062,668 logged requests: no HTTP 500, no deadlock, no stored webhook lost or applied twice; stock and money balanced in every auditor run; one defect (`dispute_status`) and the latency findings fixed in 6.1.0, see [the report](docs/reports/load-chaos-audit-2026-11.md) |

Details and the conditions behind each number: [docs/reports/final-test-campaign.md](docs/reports/final-test-campaign.md).

## 🧱 Tech stack

Python 3.13 · FastAPI 0.168 and Starlette · Pydantic 2 · SQLAlchemy 2 (async) and Alembic · PostgreSQL 18 · Redis 8.12 (what CI tests and Compose runs; redis-py 8.2) · Celery 5.7 · Stripe (SDK 17) · PyJWT and bcrypt · uv · pytest and Hypothesis in the suite; Schemathesis, mutmut and Locust for the release campaign · Docker · GitHub Actions.

## 📌 About this project

A learning and portfolio project, built with the help of AI coding agents (Claude, Gemini) under human review. The commit history and the reports show how the work was planned, checked and corrected, mistakes included; [docs/HOW-THIS-WAS-BUILT.md](docs/HOW-THIS-WAS-BUILT.md) tells the story in my own words.

## License

[MIT](LICENSE)
