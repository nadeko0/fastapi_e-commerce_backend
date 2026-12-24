# System Resilience and Fault Recovery

In a transactional e-commerce platform, network blips and process restarts are inevitable. Resilience means failures degrade gracefully, clients receive accurate HTTP status codes and retry advice, and financial transactions are never dropped or double-charged.

## Dependency Failure Matrix (measured on v4.0.1)

Resilience was verified during Stage T8 chaos engineering experiments under a sustained background load of 200 virtual users. The matrix has not been re-run since; the 7.1.0 stand and production smoke covered the normal deployment, not fault injection, and the code changes that affect recovery since then are named where they apply.

| Dependency Failure | Client Impact & Status | Health Probes | Measured Recovery | Data Integrity Guarantees |
|---|---|---|---|---|
| **Redis Down** (stopped) | Authenticated requests and login return 503 (`Retry-After: 30`). Cart reads and mutations return 503 (`Retry-After: 5`). Public catalog reads succeed (200 OK). Rate limiter fails open. | `/livez`: 200 OK<br>`/readyz`: 503 (first client errors at 5.8 s) | 26.24 s to `/readyz` 200; 69.01 s to full throughput | Webhooks persist to database; broker failure logs a single warning; sweeper queues tasks upon broker recovery. |
| **Redis Frozen** (paused) | Identical to Redis down: 503 with `Retry-After: 30` on auth/token checks, 503 on cart writes. | `/livez`: 200 OK<br>`/readyz`: 503 (first client errors at 2.0 s) | 1.20 s to `/readyz` 200; 19.00 s to full throughput | No corrupted Redis state; in-flight limit sheds stalled connections. |
| **PostgreSQL Down** (stopped) | All database routes return 503 Service Unavailable (`Retry-After: 5`), and Stripe webhooks receive 503 so Stripe retries. This is the behaviour since the 4.0.2 fix: the chaos run on 4.0.1 saw 500s, and it was not repeated after the fix. | `/livez`: 200 OK<br>`/readyz`: 503 (first client errors at 4.3 s) | 8.30 s to `/readyz` 200; 20.00 s to full throughput | Connection pool self-heals using `pool_pre_ping`. Zero lost webhooks. |
| **PostgreSQL Frozen** (paused) | In-flight limiter sheds backlog with 503 (`Retry-After: 1`). Existing in-flight requests wait until socket timeout. | `/livez`: 200 OK<br>`/readyz`: 503 (first client errors at 1.6 s) | 0.70 s to `/readyz` 200; 10.00 s to full throughput | Not measured separately: PostgreSQL's WAL is what guards half-written transactions. |
| **Celery Worker Killed** (SIGKILL mid-burst) | API response unaffected (100% 200 OK). | `/livez`: 200 OK<br>`/readyz`: 200 OK | 6.00 s to drain queue after worker restart | Tasks configured with `acks_late=True` and `reject_on_worker_lost=True`. 50/50 events processed, 0 duplicates. |
| **Celery Beat Stopped** (3 minutes) | API response unaffected (100% 200 OK). Periodic cleanup tasks delayed. | `/livez`: 200 OK<br>`/readyz`: 200 OK | Immediate upon process restart | Beat resumes its schedule on restart. The schedule file lives in the container's `/tmp`, so it is lost when the container is re-created. |
| **Database Latency** (+200 ms via Toxiproxy) | p95 latency rises; in-flight limiter sheds 26 requests via 503 to prevent pool starvation; remaining 4092 succeed. | `/livez`: 200 OK<br>`/readyz`: 200 OK | Immediate upon removing latency proxy | Zero database deadlocks or connection leaks; pool checkout timeout enforces boundary. |

**Redis socket timeouts.** A load and chaos run on 6.0.0 (November 2026) froze Redis for 75 s while the catalog was under load. The clients then had no socket timeout of their own, so redis-py's default of 5 s per command applied: catalog requests took 15 s at the median (up to 34 s), and requests waiting on Redis kept their database transactions open. Both Redis clients now give up after `REDIS_SOCKET_TIMEOUT` and `REDIS_SOCKET_CONNECT_TIMEOUT` (1 s each by default). The frozen-Redis case has not been measured again since that change.

## Failed Release Rollout (measured on v7.1.1)

The matrix above covers faults of a running system. A release that does not start is a different fault. The demo's deploy command ([DEPLOYMENT.md](DEPLOYMENT.md#rollback)) checks that the new version becomes healthy and, if it does not, starts the previous tag again.

| Fault | Behaviour | Measured |
|---|---|---|
| A release whose api exits at start (a local image of v7.1.1 with `CMD ["false"]`) | The migration runs first and changes nothing; the api is recreated in place and never becomes healthy; the command logs `deploy of vNEW FAILED`, starts the previous tag, passes the health check and exits 1 | `/readyz` answered 502 for about 10 s (5 probes, 2 s apart) and the script took 21 s; `state/current_tag` stayed `v7.1.1`. Before `init: true` was applied the same drill took 5 min 44 s: the rollback waited 330 s for the failed release's worker to stop, because a worker stopped in its first seconds ignored SIGTERM (cause in [DEPLOYMENT.md](DEPLOYMENT.md#rollback)) |
| A release that needs a setting missing from `.env` | Same path, expected from the settings validation at start | Not run; the procedure is the "Drill" in [DEPLOYMENT.md](DEPLOYMENT.md#rollback) |

The downtime exists because there is no second copy of the api beside the one being replaced; most of the measured time is a worker that ignores SIGTERM in its first seconds (cause and local measurements in [DEPLOYMENT.md](DEPLOYMENT.md#rollback), options in [LIMITATIONS.md](LIMITATIONS.md)).

## Webhook Durability Architecture

Stripe webhook processing uses a persistent inbox (each event is stored before it is processed) with database-backed idempotency:

```mermaid
sequenceDiagram
    autonumber
    actor Stripe
    participant API as FastAPI Webhook Route
    participant DB as PostgreSQL
    participant Redis as Redis Broker
    participant Worker as Celery Worker

    Stripe->>API: POST /orders/webhooks/stripe (Event JSON + HMAC Signature)
    Note over API: Verify signature via Stripe SDK helper
    alt Database Available
        API->>DB: INSERT INTO webhook_events (event_id, status='received')
        alt Duplicate Event ID
            DB-->>API: IntegrityError (Unique Index Collision)
            API-->>Stripe: 200 OK (status: already_processed)
        else Fresh Event Stored
            DB-->>API: Commit OK
            API->>Redis: enqueue_event(event_id)
            alt Broker Available
                Redis-->>API: Enqueued OK
            else Broker Down
                Note over API: Log single-line warning<br/>Sweeper task will re-queue
            end
            API-->>Stripe: 200 OK (status: received)
        end
    else Database Down
        API-->>Stripe: 503 Service Unavailable (Retry-After: 5)
        Note over Stripe: Stripe schedules exponential delivery retry
    end

    opt Background Sweeper (Runs every minute)
        Worker->>DB: Query events marked Not enqueued, or stuck in 'received'/'retrying' > STRIPE_EVENT_SWEEP_AFTER_MINUTES
        Worker->>Redis: Re-publish unacknowledged event IDs
    end

    Worker->>Redis: Fetch task (acks_late=True)
    Worker->>DB: SELECT FOR UPDATE order row, transition status, write payment ledger
    Worker->>DB: UPDATE webhook_events SET status='processed'
    Worker->>Redis: Acknowledge task completion
```

### Guarantees
- **Storage First:** Webhooks are committed to PostgreSQL before returning an acknowledgment to Stripe.
- **Worker Crash Safety:** Celery tasks run with `acks_late=True` and `reject_on_worker_lost=True`. If a pool process dies the task is requeued at once; if the whole worker is killed, the broker redelivers after `visibility_timeout` (1 hour).
- **Autonomous Recovery (Sweeper):** The `sweep_stripe_events` Celery beat task (every minute) publishes the events the webhook route could not publish (marked `Not enqueued` in `last_error`) on its next run, and any other event still `received` or `retrying` after `STRIPE_EVENT_SWEEP_AFTER_MINUTES` (20, past the longest backoff). Through 6.1.0 every event waited the 20 minutes: in the November 2026 audit (run on 6.0.0), webhooks stored during a 75 s Redis freeze reached their orders about 21 minutes later.
- **Event Retries and Dead-Lettering:** Events that cannot be applied yet (an event overtaking its payment attempt, an event for an order with an attempt that has not learnt its PaymentIntent id, however old, a refund event for an unknown PaymentIntent while any attempt still waits for its id, or a `charge.dispute.*` event whose `payment_intent` is not found locally) or fail during processing are retried with exponential backoff (`STRIPE_EVENT_RETRY_BASE_SECONDS` doubling up to `STRIPE_EVENT_RETRY_MAX_SECONDS`) for up to `STRIPE_EVENT_MAX_RETRIES` attempts before moving to `failed` (with an `ERROR` log naming the dispute and payment intent ids for unmatched disputes) for admin replay.
- **Idempotency:** Replaying identical event payloads returns `200 already_processed` with zero ledger duplicate entries.

## Fail-Closed Token Semantics: Why 503 and Not 401

When Redis is unavailable, the application cannot inspect the token blacklist or verify revocation state:

- **Fail-Closed Rule:** The request must be refused. Allowing an unverified token to proceed would permit access to accounts that have been logged out or revoked (finding F-11 of the 3.0.0 security review).
- **Why 503 and not 401:** Returning 401 during a Redis blip was an efficient way to panic client applications into deleting stored tokens and logging users out prematurely.
  - **RFC 9110 §15.5.2 (401 Unauthorized):** Indicates that the request "lacks valid authentication credentials" and invites the client to retry with new credentials.
  - **RFC 6750 §3.1 (invalid_token):** Reserved for tokens that are expired, revoked, malformed, or invalid.
  - **RFC 9110 §15.6.4 (503 Service Unavailable):** Applies when the server is "currently unable to handle the request due to a temporary overload or scheduled maintenance, which will likely be alleviated after some delay".
  - The client presented a valid, unexpired token. The server cannot verify revocation status due to an infrastructure outage. Therefore, the API returns HTTP 503 problem details (`type: "about:blank"`, `title: "Service Unavailable"`) with `Retry-After: 30` and the `retry_after` member, instructing the client to retry without discarding session credentials.

## Database Error Mapping (503 vs 500)

Shipped in release v4.0.2 (fix X9) following chaos experiment E3:

- **The Problem:** In earlier releases, database connection loss caused `get_async_db` to catch `SQLAlchemyError` and return a generic HTTP 500 Internal Server Error without a `Retry-After` header.
- **The 4.0.2 Rule:** `is_database_unavailable_error()` in `app/core/database.py` inspects the exception chain for transient reachability issues:
  - Connection refused (`ConnectionRefusedError`, `OperationalError`)
  - Connection dropped or reset (`ConnectionResetError`, `DisconnectionError`)
  - Pool checkout exhaustion (`SATimeoutError`)
  - Stale invalidated connections (`DBAPIError.connection_invalidated`)
  - A row lock not obtained within `lock_timeout` (5 s), or a deadlock lost to another request (since 8.0.0)
- **Outcome:** These failures return HTTP 503 with problem details and `Retry-After: 5`. Genuine application bugs or unhandled constraint violations (including `QueryCanceled` from `statement_timeout`) remain HTTP 500 without leaking query contents or parameters.

See also: [reports/T8-chaos.md](reports/T8-chaos.md), [reports/fixes-4.0.x.md](reports/fixes-4.0.x.md), [TESTING.md](TESTING.md), [PERFORMANCE.md](PERFORMANCE.md).
