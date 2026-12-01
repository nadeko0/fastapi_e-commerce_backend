# Test Campaign for Release 7.1.0

This report records the testing campaign for release 7.1.0 of the FastAPI e-commerce backend, run from 28 November to 1 December 2026. It states what was run, what the runs found and what remains unproven. The first full mutation run was on `0f6884d`, the first stand was the laptop run that ended in the fixes in `0f6884d`, the second full mutation run and its stand on `f1bef9c`, the later targeted mutation work and the two-server run on `4efc590`, and the final local gate on `fe021e7`. The figures are those recorded during the campaign. This is a point-in-time record, not a description of later code.

## 1. Summary

The campaign covered seven methods: mutation testing over all of `app/`, a full stand on PostgreSQL 18.6 and Redis 8.8, 25 random-order flake runs, Hypothesis with random seeds, a production deployment following `SETUP.md` with live Stripe test mode, real webhooks, a real early fraud warning and real mail through a sandbox, load tests on one capped server and on two servers, and a separate timing pass of 103 database timing tests, 124 timing tests and five timing-only runs.

The headline numbers:

- Mutation testing produced 12,720 mutants on `f1bef9c`: 10,493 were killed by a failing test, 2,024 survived and 203 ended in mutmut's timeout class. The follow-up passes classified the last 56 survivors from the targeted, lock and rest sets: 24 were equivalent, 11 changed only log or error text, 13 were real gaps now covered by a test, and 8 were lock effects that only PostgreSQL can show, which the new race tests then killed on PostgreSQL.
- The final local gate on `fe021e7` passed 7,114 tests with 82 skipped. The PostgreSQL and Redis stand on `4efc590` passed 7,136 tests with 60 skipped, the live Stripe files passed 128, the real-Redis file passed 28, and the migration-compatibility run passed 2,476 with 57 skipped.
- All 25 full random-order runs at four workers were green, as were the five timing-only runs. The Hypothesis series ran 100 runs of every `@given` test and 20 runs of the stateful machines; it found two test defects and no new application defect.
- The production deployment passed smoke 16/16 on the earlier commit and 12/12 on the later one, recorded a real `radar.early_fraud_warning` end to end, and delivered both account mails through a Mailtrap sandbox. The single-server steady load moved 10,864 requests at 12.1 requests per second and p95 200 ms; the two-server soak moved 74,149 requests at p95 36.2 ms.

Three application bugs were found and fixed:

- The Celery worker and beat did not start in the Docker image because kombu imports `packaging` without declaring it, and the OpenTelemetry packages removed in 7.1 had been installing it. Fixed in `272051c`; CI now starts both services and requires `running restarts=0`.
- A data deletion request answered with the id of the account's last export instead of the deletion request's own id, and both confirmation mails carried the export id. Fixed in `9b9eb47`; guarded by a test in `tests/integration/test_gdpr_scope.py`.
- An IPv6 entry in `BACKEND_CORS_ORIGINS` was double-bracketed (`http://[[::1]]:3000`) and never matched the browser's `Origin` header. Fixed in `74c4a2d`; guarded by a test in `tests/unit/test_config_matrix.py`.

**Verdict.** The 7.1.0 code passed the test suite, the PostgreSQL and Redis stand, the random-order, property and timing runs, a production deployment with live Stripe test mode, and the load scenarios described in this report, after the three application bugs above were found and fixed. The evidence does not establish behaviour beyond the tested versions and configurations: the two-server capacity loads used the mock payment provider, the soak was a single run, most mutants ran on SQLite, and the survivors are classified rather than eliminated.

## 2. Environment

The campaign ran on a laptop and on rented servers, with two servers used for the final two-server load. No public address, account identifier, token or key is reproduced here.

| Host | Type | Cores and memory as recorded | Location | Used for | Cost as recorded |
|---|---|---|---|---|---|
| Laptop | Intel i3-1005G1, WSL2 | 2 cores / 4 threads at 1.2 GHz; 4 CPUs and 8 GB given to WSL2 | Local | First mutation run, first full stand | Not recorded |
| Server 1 | Hetzner Cloud CCX53 | 32 vCPU (16 cores, 2 threads each), 122 GiB, 572 GB SSD | Helsinki, HEL1 | Second half of the first mutation run, first server stand | About EUR 4.5 including idle time |
| Server 2 | Hetzner Cloud CCX53 | 32 vCPU, 128 GB | Helsinki, HEL1 | Second full mutation run, stand, flakes, Hypothesis, single-server load, production smoke | 10 billed hours, about EUR 7.26 net and EUR 8.93 gross |
| Run 3, server A | Hetzner Cloud CPX32 | Core count not recorded | Helsinki, HEL1 | Production stage with live Stripe, two-server load | About 3 hours |
| Run 3, server B | Hetzner Cloud CPX42 | Core count not recorded | Helsinki, HEL1 | Stand, targeted and lock mutation, GDPR pass | About 6.5 hours |

The first CCX53 was priced at EUR 0.7267 per hour excluding VAT; the second at EUR 0.7259 per hour net. The two CCX53 records give 122 GiB and 128 GB of memory; the later record is 128 GB. No EUR total was recorded for the two servers of run 3, only the hours above.

Software on the stands: Python 3.13.18, mutmut 3.8.1, uv 0.13.10 and Docker 29.1.3. The database and cache were the images CI pins by digest: PostgreSQL 18.6-alpine and Redis 8.8-alpine. The first server stand bound both to loopback only, Redis with a password; the later stands used host networking for the suite.

The commits named in this report:

| Commit | Role in the campaign |
|---|---|
| `0f6884d` | First full mutation run, first full stand; three test defects found on the stand were fixed here |
| `f1bef9c` | Second full mutation run, stand, flake series, Hypothesis |
| `272051c` | Celery `packaging` fix; the production deploy and single-server load were re-run on it |
| `4efc590` | Run 3: targeted mutation, PostgreSQL lock pass, GDPR pass, race proofs, stand, production stage, two-server load |
| `ee4a0ff` | Two Hypothesis test defects fixed |
| `765a134` | Six gap tests for the fresh-process survivors |
| `4575816`, `fe021e7` | Lock and survivor tests, small fixes; final gate |

The first application fixes listed in the summary are in `9b9eb47` (GDPR request id) and `74c4a2d` (IPv6 CORS origin). The first full mutation run started on `0f6884d`; the second full run used `f1bef9c`, after those fixes and the gap tests.

## 3. Methods

### 3.1 Mutation testing over all of `app/`

**What it checks.** Mutation testing changes the application source in small ways, one change per mutant, and runs the tests that the tool mapped to the changed function. A mutant is killed when a test fails. A survivor is a change the tests do not notice, which may be an equivalent change, a gap in the tests, or code the tool cannot reach.

**How it was run.** The tool was mutmut 3.8.1 with `source_paths=["app"]`, forkserver isolation, `timeout_constant=15` and `timeout_multiplier=25`. The pytest arguments were `-p no:cacheprovider -p no:xdist`, `-m "not timing_sensitive and not real_redis"`, and one deselect: `tests/integration/test_payment_time.py::test_the_payment_chain_reads_no_local_time` scans the source text of payment modules and cannot pass in mutmut's copy, where every mutant is present at once. The deselect applies to the mutation run only. Stats were collected first, then mutants ran on 30 workers at 0.88 mutants per second.

The first full run produced 12,317 mutants. It started on the laptop and moved to the first CCX53 when the heavy modules were left; the laptop had done 10,412 mutants in about 30 hours, and the remaining work was estimated at 25 to 40 hours more. The run finished on the server on 30 November. Its result, after diagnosis, was 9,756 killed, 2,385 survived, 166 start-up crashes, 6 real timeouts and 4 mutants with no tests. A sweep with the OpenAPI snapshot test, which mutmut had not mapped to the OpenAPI survivor functions, killed another 285, taking the recorded strict score from 80.4% to 82.7%. The 2,100 survivors of that run are the starting point for the triage in this section.

The second full run was a fresh run over the whole of `app/` on `f1bef9c`, with the tests added by the gap work. It produced 12,720 mutants:

| Verdict | Count |
|---|---|
| Killed by a failing test | 10,493 |
| Survived | 2,024 |
| Timeout, as mutmut reports it | 203 |
| Total | 12,720 |

The timeout class is not a count of test gaps. In mutmut 3.8.1 it mixes a real wall-clock timeout (the runner reached its limit) with a test run that raised before or around the tests (exit 255 within seconds, recorded as a timeout). The first run measured both parts after diagnosis: 166 start-up crashes and 6 real timeouts. The second run's 203 were not split by cause in the recorded result, so they are reported here as one class.

**Follow-ups.** The second run and the triage produced these results:

| Follow-up | Result |
|---|---|
| First-run survivors rechecked (2,100) | 544 killed by the new tests; 1,553 were the same mutant still alive; 121 were parsed as GAP or EDGE, of which 118 were killed (part of the 544) and 3 stayed alive (part of the 1,553) |
| Survivors not seen in the first run (672) | Almost all import-time code; a fresh-process check killed 587, left 80 alive and timed out on 5 |
| The 85 new survivors that were read | Log text and header case (MSG or EQ), a probe without a timeout (EDGE), and 6 real test gaps, all closed; 10 of 14 targets were then killed, the other 4 were EQ |
| Targeted mutmut on `4efc590` | 178 killed, 17 survived; the target was the new code from the last fixes and tests |
| PostgreSQL lock pass (158) | Strict pass of 90: 66 killed, 24 survived; the 66 kills were rechecked alone, with 0 false. Rest pass of 68: 49 killed, 19 survived |
| GDPR pass on PostgreSQL | 2 killed, 11 survived; the control with no mutant passed 93 tests |
| Race tests on PostgreSQL (8) | Killed in two rounds; each mutant failed exactly its own test |

The snapshot sweep killed 285 mutants by running the OpenAPI snapshot test against all 2,385 survivors of the first run; the other document-level tests (contract, responses, API docs) were run against the remaining 2,100 and killed none more. The 6 real gaps closed from the 85 new survivors were the health endpoint's missing `Retry-After` on 200 and its `5` on 503, the application version, the in-flight limiter being installed when set, the CORS preflight for `If-Match` and `If-None-Match`, and the login 429 audit event carrying the limit. The four remaining targets were EQ: FastAPI registers `/docs` and `/redoc` only when an `openapi_url` is set, and `Content-Type` is a CORS-safelisted header.

The 56 distinct mutants classified by the last triage come from the targeted list (17), the strict lock survivors (24) and the rest (19), with four fraud-warning limit mutants listed in two of the files. Their categories are:

- **Equivalent, 24.** The change cannot alter observable behaviour, for example `limit(None)` or `limit(2)` on a unique key whose result is read with `.first()`, or `select(None)` that still emits a `SELECT NULL ... FOR NO KEY UPDATE` on the same row.
- **Log or error text only, 11.** Only the text or the argument of a log line changes; the audit event and the stored data do not.
- **Real test gap, 13.** Observable behaviour had no test. Each now has one, with a kill proof on the mutant and a pass on the original.
- **PostgreSQL-only lock effect, 8.** SQLite cannot show the lock. The race tests killed all 8 on a real PostgreSQL server, in two rounds.

The wider read of the first run's 2,100 survivors put about 455 in real test gaps, about 520 in equivalent changes, about 1,000 in texts or the Stripe test double, about 75 at exact boundaries and about 40 in PostgreSQL-only behaviour. The gap tests then killed 544 of that set. No application bug was found by reading the survivors. The GDPR bug came from writing the tests for a gap; the IPv6 CORS bug came from an "unkillable" mutant that turned out to be correct only because the original code was wrong.

**Limits.** Under mutmut's forkserver the application is built before `MUTANT_UNDER_TEST` is set, so a mutant in import-time code is never active in the mapped run. The fresh-process check covers the 672 new survivors, not the whole run. The OpenAPI snapshot test was not mapped to the OpenAPI functions, which is why the separate sweep was needed. Six `celery_context.register` survivors were killed when their own test file was run by hand, so the survivor count is a little high outside OpenAPI too. Most mutants ran on SQLite; the lock pass covered the mutants that touch locks, not every survivor. Finally, 2,359 timeouts and 1,716 kills from the first laptop run were treated as untrusted after `/tmp` filled and were rechecked on the server; the first run's figures above are the result after that recheck.

### 3.2 PostgreSQL stand

**What it checks.** The stand runs the suite against a real PostgreSQL server and a real Redis, rather than the SQLite and in-process substitutes used by the fast suite. It also runs the live Stripe test files, the real-Redis semantics tests, the timing tests and the previous release's migrations against the current schema.

**How it was run.** A fresh clone was checked out at the commit under test, with the PostgreSQL 18.6 and Redis 8.8 images pinned by digest. The first server stand bound both services to loopback only; after that run failed on connection drops, the two services were moved to the host network, which removed the Docker userland proxy from the path, and the later runs used that setup. The full suite ran at 16 workers on the first server stand and at the stand script's worker count on the later runs. The live Stripe files ran at `-n 4` with `STRIPE_LIVE_SLOW=1` against the Stripe test account. The real-Redis file ran against the stand's Redis. Migration compatibility ran the previous release's code on the current migrations with `PYTEST_XDIST_AUTO_NUM_WORKERS=4`, the worker count a four-core GitHub runner gives to `-n auto`.

**Result.** On `4efc590`, the later run: 7,136 passed and 60 skipped for the full suite, 128 passed for the live Stripe files, 28 passed for real Redis, and 2,476 passed with 57 skipped for migration compatibility. The earlier run on `f1bef9c` passed 7,104 with 60 skipped for the suite, 128 live Stripe, 28 real Redis and 2,476 migration tests. The final local gate on `fe021e7`, which is not a stand run, passed 7,114 with 82 skipped.

The first server stand, before the network change, recorded 6,740 passed, 91 failed and 19 errors at `-n 16`; 582 "database unavailable" records fell in an 11-second window, the app answered 503 problem+json, and PostgreSQL logged no "too many clients". The cause was the Docker proxy leg and the ephemeral port range with NullPool engines, not the application. With host networking the same suite passed 6,850 with 60 skipped.

**Limits.** One PostgreSQL server and one Redis on one host; no second API replica. Live Stripe means test mode, not real money. The stand's first run shows that at 16 workers the Docker proxy can exhaust ports; the host-network workaround is part of the method, not something the application provides.

### 3.3 Random-order flake runs

**What it checks.** Running the suite in many random orders exposes tests that depend on state left by an earlier test, on a particular worker, or on a particular seed.

**How it was run.** Fifteen random orders on PostgreSQL plus Redis and ten on SQLite, all at four workers, the worker count CI uses. Five further runs ran only the timing-sensitive tests. The failing test from the laptop series, a response round-trip case for `WebhookEventListResponse`, was watched for in every run.

**Result.** All 25 full runs were green, 15 on PostgreSQL and 10 on SQLite; all five timing-only runs were green, 124 passed each. The `WebhookEventListResponse` round-trip test did not fail in any of the 25 runs. An earlier 16-worker series had two failures, both in Hypothesis tests that saw a 503 from PostgreSQL with "too many clients already", because 16 workers shared the image's default `max_connections=100`; the app answered correctly and the later four-worker series had none.

**Limits.** Twenty-five orders are a sample, not every permutation, and they ran on one stand. The four-worker series was on `f1bef9c`; the later test additions were checked by the final gate, not by a new 25-run series. A flake that needs a particular seed or a loaded machine may not appear in 25 runs.

### 3.4 Hypothesis random seeds

**What it checks.** The property-based tests generate their own inputs. CI uses the `ci` profile, 200 examples per test with `derandomize`, so it tries the same inputs every run. Running the same tests with random seeds searches inputs that CI never tries, including the stateful machines that drive multi-step sequences.

**How it was run.** The existing `explore` profile, which is the `ci` budget with random seeds and no code change, was run in a loop: 100 runs of every `@given` test, and 20 runs of the stateful machines at the campaign budgets. The stateful set included the payment machine.

**Result.** Two failures, both test defects, no application defect. One generated email had a local part that happened to sit inside the fixed password used by the test, so the real password policy rejected a registration the test expected to succeed. The other was the cart stateful model: it dropped lines beyond `CART_MAX_LINES` and expected no guest cookie, while the API keeps the extra lines in the guest cart under its cookie. Both were fixed in `ee4a0ff`. The failing seeds were rerun locally after the fix: 76 passed for the `@given` case and 11 passed for the stateful case.

**Limits.** Random seeds explore more inputs but do not prove the absence of a failure, and a seed is not a guaranteed replay when the worker count changes. The stateful runs used the campaign budgets, not unbounded runs. The full 100-plus-20 matrix was not rerun on a server after the fixes; only the failing seeds were rerun locally.

### 3.5 Production deployment by `SETUP.md`

**What it checks.** The deployment path a reader follows in `SETUP.md` is exercised with `ENVIRONMENT=production`, the shipped compose stack, real Stripe test-mode keys and a real Stripe CLI tunnel to the deployed webhook endpoint. It covers the startup checks, the admin bootstrap, login, catalog, order creation, payment, refunds, Checkout Sessions, webhook processing, the early fraud warning path and the account mail.

**How it was run.** The production compose stack was deployed on the second server with `ENVIRONMENT=production` and the Stripe test keys, first at `f1bef9c` and then at `272051c` after the Celery fix. The Stripe CLI forwarded the test-mode webhook events. A smoke script exercised health, the docs being off, the `SETUP.md` admin, login, catalog, order, payment with a test card and a Checkout Session. Run 3 repeated the production stage on `4efc590` with 10 simulated users for 10 minutes, real Stripe payments and refunds, and a Mailtrap sandbox for mail. The early fraud warning was triggered with the `made_with_stolen_card` test card.

**Result.** Smoke passed 16 of 16 on the earlier deployment and 12 of 12 on the later one. On `4efc590` the production stage recorded 1,290 requests at p95 254.9 ms with no 5xx other than 503, and its post-run checks passed: stock exact, no paid order without a succeeded payment, no order with two succeeded payments, every stored webhook processed, no traceback, no restart, no PostgreSQL session idle in a transaction. A real `radar.early_fraud_warning` arrived end to end, was stored for the payment, left the order paid, and appeared under the admin filter. Both account mails, "order received, awaiting payment" and "payment received, order confirmed", were delivered to the Mailtrap sandbox from the production stack after the mail check was given a pause to stay under the sandbox's rate limit. No secret was found in the collected logs.

**Limits.** One host, one API replica, Stripe test mode rather than real money, and a mail sandbox rather than a real mailbox. The capacity stages in 3.6.2 used the mock provider, so live Stripe was exercised only at 10 users. Mail delivery has no retry; see Dedicated Email Queue and Retries in [docs/LIMITATIONS.md](../LIMITATIONS.md#platform-and-operations-limitations). The Mailtrap sandbox itself returned `550 5.7.0 Too many emails per second` on one attempt; the successful delivery came after the pause, which is a property of the sandbox.

### 3.6 Load tests

#### 3.6.1 Single server in the 4.1.1 shape

**What it checks.** The single-server run repeats the shape of the earlier 4.1.1 baseline: a steady load of 60 users for 15 minutes, then overload steps of 50, 100, 200 and back to 50 users, with the stack capped so that it matches the earlier environment. Each stage checks stock and money invariants after the load.

**How it was run.** The second CCX53 ran the compose stack with CPU ceilings: api 0.5 CPU and 2 workers, db 0.22, celery-worker 0.15. The steady run lasted 15 minutes at 60 users; the overload steps were 50, 100, 200 and 50 users. The scenario is the 4.1.1 one, with the corrections listed under Limits.

**Result.** The 7.1.0 steady run moved 10,864 requests at 12.1 requests per second, with p50/p95/p99 of 16/200/2,600 ms and 44 shed 503. The 4.1.1 baseline in the same shape measured 12.0 requests per second at 83/688/2,002 ms with 65 shed 503, over 10,708 requests. The overload steps:

| Step | Users | Requests per second | p50 / p95 / p99 ms | Shed 503 |
|---|---|---|---|---|
| 1 | 50 | 10.2 | 14 / 140 / 624 | 0 |
| 2 | 100 | 19.3 | 100 / 1,435 / 4,082 | 6 |
| 3 | 200 | 33.0 | 697 / 3,100 / 7,397 | 1,583, plus 7 with no response |
| 4 | 50 | 10.9 | 14 / 137 / 732 | 0 |

After both runs: stock exact, no paid order without a succeeded payment, no order with two succeeded payments, every webhook processed, 0 tracebacks, 0 5xx other than 503, 0 restarts, and no PostgreSQL session idle in a transaction. The 112 responses with 429 and the 35 with 428 were not application defects: the per-address rate limits added after 4.1.1 are not lifted by the scenario, and every simulated user shares one address; the admin PUT and PATCH in the scenario send no `If-Match`, so the API answered 428 as designed.

**Limits.** The caps make this a small machine, and the comparison with 4.1.1 is a comparison of two versions on the same shape, not of two code bases under identical dependencies. The 4.1.1 shape used the mock payment provider, and the single-server load repeats that shape; it does not measure Stripe latency or Stripe errors. The scenario still sent the pre-6.0.0 `/pay` body on its first attempt, which was corrected in the scenario, and it called the removed `GET /legal/{page}`, which is expected to answer 404. The 429 and 428 counts are scenario artifacts rather than app findings.

#### 3.6.2 Two servers: steady, overload to 600 users, soak

**What it checks.** The final load ran the deployed stack on one server while a second server ran the stand and the mutation work, with a production stage using live Stripe and then capacity stages using the mock provider. It checks the same stock and money invariants after each stage and looks for 5xx responses, tracebacks, restarts, unprocessed webhooks and idle-in-transaction sessions.

**How it was run.** Two Hetzner servers in Helsinki: a CPX32 for the production stage and the load target, and a CPX42 for the stand, the targeted mutation work and the lock and GDPR passes. The load was driven from the campaign machine. The production stage used live Stripe test mode at 10 users for 10 minutes. The capacity stages then ran a steady load, an overload that stepped to 600 users, and a soak at 120 users. The client summary and the post-run capacity check report slightly different request counts for the same stage; the post-run check is quoted here because it runs later.

**Result.** The production stage moved 1,290 requests at p95 254.9 ms. The capacity stages:

| Stage | Load | Requests | p95 ms |
|---|---|---|---|
| Steady | Not recorded | 11,068 | 36.5 |
| Overload | To 600 users | 47,578 | 36.5 |
| Soak | 120 users | 74,149 | 36.2 |

The client summary recorded 1,263 requests for the stage 1 B part and 74,443 for the soak, against the post-run check's 1,290 and 74,149. The later check is the figure quoted. Every stage's post-run checks passed: stock exact, no paid order without a succeeded payment, no double payment, every stored webhook processed, 0 tracebacks, 0 5xx other than 503, 0 restarts and no PostgreSQL session idle in a transaction. The soak's client summary counted 1,638 failed requests; the post-run check recorded 0 script failures and no 5xx other than 503.

**Limits.** The capacity stages used the mock payment provider, so they do not measure Stripe latency or Stripe failures. The production stage with live Stripe ran at 10 users, not at the capacity levels. The load ran against one API replica and a soak of one run. The client summaries' failures in the capacity stages are not itemised by status; the post-run checks recorded 0 script failures and no 5xx other than 503.

### 3.7 Timing

**What it checks.** The timing-sensitive tests assert that operations finish within a wall-clock bound. They are separated from the rest because a loaded machine or a parallel worker can make them fail without an application defect.

**How it was run.** The timing-sensitive database tests ran on the PostgreSQL stand, then the timing tests ran alone with `-m timing_sensitive`, and then five timing-only runs repeated the set. The fast suite and the CI gate exclude this marker, so the timing pass is always separate.

**Result.** The database timing tests passed 103; the timing tests passed 124; the five timing-only runs passed 124 each. All were green.

**Limits.** The bounds are the repository's own thresholds, not a production service-level objective. The timing runs were on `f1bef9c` and on one stand; they were not repeated on the later two-server load. A timing result on an idle stand does not measure behaviour under the load in section 3.6.

## 4. Findings

### 4.1 Application bugs

Three application bugs were found and fixed. All three are in the `Fixed` section of the [Unreleased changelog](../../CHANGELOG.md).

| Bug | How it was found | Fix | Guard |
|---|---|---|---|
| Celery worker and beat did not start in the image | The production compose deploy following `SETUP.md` crash-looped both services; the image restarted them 9 times. kombu's Redis transport imports `packaging` without declaring it, and the OpenTelemetry packages removed in 7.1 had been installing it; the API was not affected | `272051c` declares `packaging` as a direct dependency | CI's compose smoke starts `celery-worker` and `celery-beat` and fails unless both are `running` with `restarts=0` ([workflow](../../.github/workflows/ci.yml)) |
| A data deletion request answered with an export id | The gap tests for the GDPR mutants showed the deletion response and both confirmation mails carrying the last export's id. In `app/services/gdpr.py`, the `request_id` of the deletion at line 253 was overwritten by the loop variable of `for request_id in export_ids` at line 309 | `9b9eb47` renames the loop variable to `export_id` | `tests/integration/test_gdpr_scope.py::test_an_account_with_earlier_exports_gets_the_id_of_its_deletion_request` failed before the fix and passes after; 44 GDPR tests pass |
| An IPv6 CORS origin was double-bracketed | A survivor triage job could not write a test to kill three `_to_origin` mutants and showed that the mutants were correct: with pydantic 2.14, `AnyHttpUrl.host` already returns `[::1]`, so the code's own bracketing produced `http://[[::1]]:3000`. An IPv6 entry in `BACKEND_CORS_ORIGINS` never matched a browser's `Origin` | `74c4a2d` uses `host = url.host` | `tests/unit/test_config_matrix.py::test_cors_origins_are_normalized_to_the_origin_form`; 181 config tests pass |

The first bug was outside the test suite until the deployment path was exercised, and the compose smoke is its guard: the fault exists only in the built image, so a test run from the source tree would not see it. The second came from writing tests for a mutation gap, not from a failing test. The third shows the limit of treating every survivor as a test gap: an unkillable mutant can mean the original code is wrong.

### 4.2 Test defects

- **Two Hypothesis test defects, fixed in `ee4a0ff`.** A generated email had a local part inside the fixed password, so the real password policy rejected a registration the test expected to pass. The cart stateful model dropped lines beyond `CART_MAX_LINES` and expected no guest cookie, while the API keeps the lines in the guest cart under its cookie. The failing seeds passed after the fix: 76 passed for the `@given` case and 11 for the stateful case.
- **A race test returned a 500 because of the test, not the application.** The test removed its SQLAlchemy `after_cursor_execute` listener before joining the request threads, while the first request was suspended inside that listener; SQLAlchemy then raised `RuntimeError: deque mutated during iteration` and `process_data_export` turned it into its generic 500. The lock itself worked: the second request waited and answered 200. The test now removes the listener after the joins.
- **An expiry lock test never reached the second lock.** The held order had no payment attempt, so the second `SELECT ... FOR UPDATE` inside the `if attempts:` branch was never executed and two `skip_locked` mutants survived. The test now gives the held order an abandoned payment attempt and synchronizes the hand-off; the mutants are killed.

### 4.3 Script and environment problems, as lessons

- A launcher written through a shell had `$1` and `$(git log)` expanded when the file was created, so the first start used old code. Launcher scripts are written as files and refuse a second run.
- WSL's `/tmp` is a 3.9 GB tmpfs. Leftover `ecommerce-tests-*` directories filled it, and 2,359 mutants timed out while 1,716 kills fell in the suspect window. `TMPDIR` moved to disk and a cleanup loop removed directories older than 60 minutes. Results from a resource-exhausted run are not results.
- mutmut's timeout class mixes real timeouts with test runs that crash while the app is built. A short exit 255 is not a timeout; the two causes were split before reading the score.
- Under forkserver the app is built before `MUTANT_UNDER_TEST` is set, so import-time mutants never run in the mapped test. The 672 new survivors needed a fresh-process check.
- At 16 workers, the Docker userland proxy and NullPool engines exhausted the ephemeral port range; the first stand failed 91 tests and 19 errors. Host networking fixed it, and the same suite passed 6,850. The stand, not the app, was the problem.
- PostgreSQL's default `max_connections=100` is enough for CI's four workers but not for 16; two flake failures came from "too many clients". The later flake series ran at four workers.
- `migration_compat.sh` at `-n auto` on the 32-vCPU server started 32 workers and recorded 2,791 "too many clients" lines and 369 failures; with `PYTEST_XDIST_AUTO_NUM_WORKERS=4` it passed 2,476 with 57 skipped. The script itself was not changed.
- A CRLF in `pgpass.sh` made bash fail at line 9, and a CRLF in the Stripe env file made `stripe listen` fail with "invalid header field value for Authorization". Both were fixed by writing LF and stripping CR. Stand scripts and env files must be LF.
- The Mailtrap sandbox returned `550 5.7.0 Too many emails per second`; the mail check now waits between sends. A sandbox has its own limits.
- The load scenario still sent the pre-6.0.0 `/pay` body and called the removed `GET /legal/{page}`. Its 112 responses with 429 and 35 with 428 were scenario artifacts, not app defects; the scenario should be checked against the current OpenAPI before its failures are read.
- A server was left idle because the working machine had no API token to delete it, and the idle time was paid. A project-scoped token on the working machine let the later runs delete their own server after the results were collected.

## 5. What is not proven or not covered

**Survivors.** The mutation work ends with classified survivors, not with zero survivors. The last 56 mutants from the targeted, lock and rest sets are accounted for: 24 equivalent, 11 log text only, 13 gaps now covered by a test, and 8 killed on PostgreSQL by the race tests. The wider read of the 2,100 first-run survivors put about 455 in real test gaps, about 520 equivalent, about 1,000 in texts or the Stripe test double, about 75 at exact boundaries and about 40 in PostgreSQL-only behaviour; 544 of the 2,100 were then killed by the new gap tests. The journal does not give a single final category count for all 2,024 survivors of the last full run, because the triage was done in stages.

The 203 timeouts are one mutmut class, not 203 test gaps. The first run's class split into 166 start-up crashes and 6 real timeouts after diagnosis; the second run was not split by cause. Six `celery_context.register` survivors were killed when their test file was run by hand, so mutmut's mapping missed them and the survivor count is a little high outside OpenAPI too. The fresh-process check covered the 672 new survivors, not all 12,720 mutants.

**What the environment could not show.** Most mutants ran on SQLite; the PostgreSQL pass covered the lock-related mutants, not every survivor. The stand was one PostgreSQL server and one Redis on one host, with no second API replica. The two-server capacity load used the mock payment provider; live Stripe ran only at 10 users in the production stage. The early fraud warning was a real Stripe test-mode event, not a live charge, and the mail went to a sandbox, not a real mailbox. The export archives were tested on one host only; see Export Archives on More Than One Host in [docs/LIMITATIONS.md](../LIMITATIONS.md#gdpr-scope).

**Mail.** Mail delivery has no retry; the campaign's Mailtrap rate-limit failure was resolved by waiting and rerunning the check, not by application retry. See Dedicated Email Queue and Retries in [docs/LIMITATIONS.md](../LIMITATIONS.md#platform-and-operations-limitations).

**Soak and memory.** The soak was a single run at 120 users, not the four to six hours that [docs/LIMITATIONS.md](../LIMITATIONS.md#testing-and-verification-limitations) records as needed to establish a permanent memory plateau. The campaign did not measure a plateau beyond that one run.

**Unreproduced flake.** A `test_response_round_trip.py` case for `WebhookEventListResponse` failed once on the laptop series and did not fail in any of the 25 full random-order runs. No cause was established, and no fix is claimed for it.

**Test-mode limits.** The campaign made no real charge and sent no real mail. It did not exercise a second API replica, a multi-host export archive, a real mailbox provider or a production traffic pattern. The figures describe the tested versions and configurations, not every deployment.

## 6. How to rerun

Run the fast suite with `uv run pytest tests/ -q -n 4 -m "not timing_sensitive" -p no:cacheprovider`, and run the timing tests alone with `uv run pytest tests/ -q -m timing_sensitive`; run `uv run ruff check app tests` and `uv run mypy` first. For the stand, start the PostgreSQL 18.6 and Redis 8.8 images the CI pins, point `TEST_DATABASE_URL` at the PostgreSQL server, run the full suite on both services, run the live Stripe files with test-mode keys and `STRIPE_LIVE_SLOW=1`, run the real-Redis file, and run the previous release's migrations against the current schema at four workers. For mutation testing, run mutmut 3.8.1 over `source_paths=["app"]` with forkserver isolation, the same pytest marker exclusions and the one deselect for the payment source-scan test; re-run every survivor in a fresh process, run the lock-related mutants with `-m db_sensitive` on PostgreSQL, and prove each new test by killing its mutant before adding it. For flakes, run 15 random orders on PostgreSQL and 10 on SQLite at four workers, plus five timing-only runs. For Hypothesis, set `HYPOTHESIS_PROFILE=explore` and loop over seeds for 100 runs of every `@given` test and 20 runs of the stateful machines. For the production path, follow [SETUP.md](../../SETUP.md) with `ENVIRONMENT=production`, real Stripe test keys and a Stripe CLI tunnel, and for the load, use one capped server for 60 users for 15 minutes and the 50/100/200/50 steps, then two servers for a steady stage, an overload to 600 users and a soak at 120 users. The load and campaign scripts are kept with the campaign evidence and are not part of this repository; the method above is what they implement.

---

See also: [docs/LIMITATIONS.md](../LIMITATIONS.md), [docs/TESTING.md](../TESTING.md), [SETUP.md](../../SETUP.md), [CHANGELOG.md](../../CHANGELOG.md), [T10: Mutation Testing](T10-mutation.md).
