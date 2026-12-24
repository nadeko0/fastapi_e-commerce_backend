# Demo deployment (CD)

A release tag that points at a green commit of `main` is built into an image, pushed to GHCR and rolled out to a small VPS, where it is the live demo at `https://api.nadeko.dev`. If the rolled-out version does not become healthy, the server goes back to the previous one by itself.

This is a **demo on a shared host**, not a production design: one server, one instance of everything, payments in Stripe **test mode**, no real mail. The point is that every step from `git tag` to a running container is automatic, checked and reversible, and that the demo cannot hurt the other services on the same machine.

Files: [`.github/workflows/deploy.yml`](../.github/workflows/deploy.yml) (the pipeline), [`deploy/compose.prod.yml`](../deploy/compose.prod.yml) (the stack), [`deploy/ecommerce-deploy`](../deploy/ecommerce-deploy) (the only command the deploy key can run), [`deploy/test_ecommerce_deploy.sh`](../deploy/test_ecommerce_deploy.sh) (its tests, run by CI), [`deploy/Caddyfile.api-block`](../deploy/Caddyfile.api-block) (the reverse-proxy route).

## The flow

```mermaid
flowchart TD
    A[git push to main] --> B[CI: lint, test, integration, docker-build]
    B -->|green| C[git tag vX.Y.Z on that commit]
    C --> D[deploy.yml: verify]
    D -->|tag = pyproject version, commit is on main, CI green on it| E[build: image to GHCR, sha256 of compose.prod.yml]
    E --> F{{Approve in the production environment}}
    F --> G[deploy: ssh with the deploy key]
    G --> H[server: forced command ecommerce-deploy]
    H --> I{compose.prod.yml on the server = the release's?}
    I -->|no| X1[exit 4, nothing changed]
    I -->|yes| J[docker pull, then alembic upgrade head]
    J -->|migration fails| X2[exit 1, running containers untouched]
    J --> K[up api, worker, beat]
    K --> L{GET /readyz through Caddy}
    L -->|ok| M[state/current_tag = vX.Y.Z, job green]
    L -->|fails| N[roll back to the previous tag, same checks]
    N -->|healthy| X3[exit 1, job red, previous version serving]
    N -->|fails| X4[exit 3, manual action needed]
```

Each arrow is a step you can explain:

| Step | What it guarantees |
|---|---|
| `verify` | The tag is the version in `pyproject.toml`; the commit is reachable from `main`; `lint`, `test`, `integration` and `docker-build` of [`ci.yml`](../.github/workflows/ci.yml) are green **on that commit** (it waits up to 40 minutes for a CI run still in progress). |
| `build` | The image is built from the tagged commit only. Its sha256 of `deploy/compose.prod.yml` is passed on to the deploy job. |
| Approval | The `production` environment requires a reviewer and accepts only tags `v*.*.*`. Its secrets exist only for the `deploy` job. |
| `deploy` | One SSH call. The key is bound on the server to a single command, so the text sent is data, not a shell command. |
| Compose check | The deploy updates the **image only**. `compose.prod.yml` and `.env` on the server are copies changed by hand; the hash tells the server which compose file this release was written for. A mismatch stops everything before anything is touched. |
| Migration | `alembic upgrade head` runs as the schema owner in a one-off container, **before** the new code starts. CI's `migration_compat.sh` checks that the previous release runs on the new schema, so a rollback of the image is safe. The schema itself is not rolled back. |
| Health check | `GET /readyz` through Caddy and TLS on the server itself (20 tries, 3 s apart), then once more from the GitHub runner. |

## Where things live

| What | Where |
|---|---|
| Image | `ghcr.io/nadeko0/fastapi-ecommerce-backend:vX.Y.Z` (package visibility: public, so the server pulls without a credential) |
| Stack on the server | `/opt/ecommerce-demo/`: `compose.prod.yml`, `initdb/`, `.env` (mode 640, never in git), `state/current_tag`, `state/deploy.lock` |
| The command | `/usr/local/bin/ecommerce-deploy` (owned by root; the deploy user cannot change it) |
| Deploy user | `deploy` on the server: no password, in the `docker` group, one key whose `authorized_keys` line is `restrict,command="/usr/local/bin/ecommerce-deploy" ssh-ed25519 ...` |
| Secrets and variables | GitHub, repository, Settings, Environments, `production`: secret `DEPLOY_SSH_KEY`; variables `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_KNOWN_HOSTS` (the server's host key, so the runner checks it is talking to the right machine) |
| Compose project | `ecommerce-demo`, with its own volumes and networks, all named `ecommerce-demo-*`; nothing shared with the other projects on the host |

### Isolation

```
internet
   |
 Caddy ---- proxy network ---- vaultwarden, navidrome      (not the demo)
   |
 ecommerce-edge (Caddy and the api only)
   |
  api ----- ecommerce-demo-data (internal: no route out) ----- postgres, redis
                                      |
                              celery-worker, celery-beat ---- ecommerce-demo-egress (Stripe, SMTP)
```

- The api is **not** on the `proxy` network, so a compromised api cannot reach the other services.
- Postgres and Redis publish no port and have no route to the internet.
- No container mounts `docker.sock`, none is privileged, the application containers run with `cap_drop: ALL` and `no-new-privileges`; `db` and `redis` drop all capabilities except those their entrypoints need.
- Every container has a read-only root filesystem: it can write to its volumes and tmpfs mounts only. The api keeps 10 log files of 10 MB (the audit events are in them), the others 3.
- Every container has `mem_limit`, `cpus` and `pids_limit`. The numbers come from a local load run on 2 vCPUs (peaks: api 168, worker 181, beat 95, db 62, redis 9 MiB; the working notes of that run are not in this repository) and from the first minutes on the server, where the api was resident at 247 MiB, so its limit was raised from 320 to 384 MiB. The worker's limit was raised from 256 to 320 MiB because 253 MiB were in use on an idle stack (each healthcheck starts a second Celery process; it runs every 60 s). A measurement after a day is still to be made ([Watching it](#watching-it)):

| Container | Memory | CPUs |
|---|---|---|
| api (2 workers) | 384 MiB | 0.75 |
| celery-worker (concurrency 1) | 320 MiB | 0.5 |
| celery-beat | 160 MiB | 0.1 |
| db | 256 MiB | 0.4 |
| redis (maxmemory 64 MiB) | 96 MiB | 0.1 |
| migrate (one-off) | 192 MiB | 0.5 |

### Settings that differ from `.env.example`

`ENVIRONMENT=production`, `DEBUG=False`, `WORKERS=2`, `PAYMENT_PROVIDER=stripe` with a **test-mode** key (`sk_test_...`; the application refuses `mock` in production), `EMAIL_PROVIDER=smtp` with `SMTP_HOST=smtp.invalid` (mail is not sent; confirmation links never arrive, so demo accounts are created by hand), `TRUSTED_PROXIES=10.213.0.0/24` (the `ecommerce-edge` network, so rate limits count visitors and not Caddy), `RATE_LIMIT_ENABLED=true`, every secret random. The application validates all of this at start and refuses to run with a placeholder or a short secret.

## One-time setup

Server (as root), once:

```bash
# 1. The network shared by Caddy and the api, with a fixed subnet (it goes into TRUSTED_PROXIES).
docker network create --subnet 10.213.0.0/24 ecommerce-edge

# 2. The deploy user and its one command.
useradd --create-home --shell /bin/bash --groups docker deploy
install -d -m 755 /opt/ecommerce-demo /opt/ecommerce-demo/initdb
install -d -o deploy -g deploy -m 755 /opt/ecommerce-demo/state
install -m 755 deploy/ecommerce-deploy /usr/local/bin/ecommerce-deploy
install -d -o deploy -g deploy -m 700 /home/deploy/.ssh
printf 'restrict,command="/usr/local/bin/ecommerce-deploy" %s\n' "$(cat deploy_key.pub)" \
  > /home/deploy/.ssh/authorized_keys
chown deploy:deploy /home/deploy/.ssh/authorized_keys && chmod 600 /home/deploy/.ssh/authorized_keys

# 3. The stack's files. The .env is made from .env.example with the overrides above
#    and random secrets (openssl rand -hex 32); chown root:deploy, chmod 640.
install -m 644 deploy/compose.prod.yml /opt/ecommerce-demo/compose.prod.yml
install -m 755 docker/postgres/initdb/10-app-role.sh /opt/ecommerce-demo/initdb/10-app-role.sh
```

Caddy: add the network to the Caddy service (`networks: [proxy, ecommerce-edge]`, and `ecommerce-edge` as an `external: true` network), recreate Caddy once, append [`deploy/Caddyfile.api-block`](../deploy/Caddyfile.api-block) to the Caddyfile, run `caddy validate`, then `caddy reload` (a reload, not a restart). Back up the Caddyfile and the Caddy compose file first. The DNS `A` record for `api.nadeko.dev` must resolve to the server **before** the reload, or the certificate request fails.

GitHub: create the `production` environment (required reviewer, deployment tags `v*.*.*`), its secret and variables, a ruleset that restricts who can create `v*` tags and protects `main`, and make the GHCR package public after its first push.

## Releasing

1. Bump the version in `pyproject.toml` and write the `CHANGELOG.md` entry, merge to `main`, wait for CI.
2. `git tag vX.Y.Z <commit on main> && git push origin vX.Y.Z`.
3. The `build` job scans the image with Trivy and pushes it only without a fixable HIGH or CRITICAL finding. A weekly workflow (`scheduled-scan.yml`) scans the latest released image and the PostgreSQL and Redis images of `compose.prod.yml`. Open the run in the Actions tab; when `deploy` asks, check the diff of `.env.example` and `deploy/compose.prod.yml` against the previous tag (see the next two sections), then Approve.
4. Watch the log. It ends with `deployed vX.Y.Z`, or with the reason it did not.

Exit codes of the deploy step: `0` deployed; `1` failed and the previous version is serving (or the migration failed and nothing was started); `2` the command was refused (not `vX.Y.Z <sha256>`); `3` the rollback also failed, manual action needed; `4` `compose.prod.yml` on the server differs from the release's, nothing was changed.

## `compose.prod.yml` changed

The deploy log says `compose.prod.yml on the server is not the one of this release` and exits 4. Nothing was pulled or restarted. As root on the server (or from your machine with `ssh`), install the file of that tag and run the deploy job again ("Re-run failed jobs" on the same run; it asks for approval again):

```bash
git show vX.Y.Z:deploy/compose.prod.yml | ssh root@SERVER 'cat > /opt/ecommerce-demo/compose.prod.yml.new'
ssh root@SERVER 'cd /opt/ecommerce-demo \
  && IMAGE_TAG=vX.Y.Z docker compose -f compose.prod.yml.new config -q \
  && sha256sum compose.prod.yml.new \
  && mv compose.prod.yml.new compose.prod.yml'
```

`config -q` rejects a broken file before it replaces the working one. The first 12 characters of the printed hash must equal the ones in the deploy log (`release expects sha256 ...`); if they do not, the file you sent is not the one of that tag. A new required `${VARIABLE:?}` in the file also needs the variable in `.env` (next section).

## `.env` changed

`.env` is never deployed: it holds secrets, and only the server has them. A release that needs a new setting needs you to add it first:

```bash
git diff vOLD vNEW -- .env.example     # new or changed settings
ssh root@SERVER 'nano /opt/ecommerce-demo/.env'   # keep chown root:deploy, chmod 640
```

If you forget, the new containers refuse to start (the settings are validated at start), the health check fails, and the old version is put back. The next section is that case as an exercise.

## Rollback

### Automatic

Described in the flow above. The log says `deploy of vX.Y.Z FAILED`, `rolling back to vPREVIOUS`, `rolled back to vPREVIOUS; vX.Y.Z is not live`, and the job is red.

### Drill: a release that needs a new required setting

Use it once to see the rollback work, and again after changing the deploy script. It needs a release that adds a setting with no default (the application then refuses to start without it). Between two real releases, find one with `git diff vOLD vNEW -- .env.example app/core/config.py`.

1. **Do not** add the new setting to the server's `.env`.
2. Tag the new release, approve the deploy.
3. Expected log, in order: `deploying vNEW (running now: vOLD)`, the image digest, the migration, a failure of `up --wait` or of the health check (measured: about 4 s when the api exits at start; see "Measured run" below), `deploy of vNEW FAILED`, `rolling back to vOLD`, `health check passed`, `rolled back to vOLD; vNEW is not live`. The job is red.
4. Check the demo is back on the old version (it was not serving during the attempt, see "Measured run"):
   ```bash
   curl -fsS https://api.nadeko.dev/readyz
   ssh root@SERVER 'cat /opt/ecommerce-demo/state/current_tag; docker ps --filter name=ecommerce-demo --format "{{.Names}} {{.Image}} {{.Status}}"'
   ```
   The tag is `vOLD`, the images are `vOLD`, nothing restarts in a loop.
5. Add the setting to `.env` and re-run the deploy job. It now ends with `deployed vNEW`.

**Measured run (2026-12-09, v7.1.1 live).** The real `ecommerce-deploy`, run as the `deploy` user with the argument `v9.9.9 <sha256>`, on a local image `FROM` v7.1.1 with `CMD ["false"]` (the api has no `command:` in the compose file, so it fails at start; migrate, worker and beat have their own). Two stand-ins, both printed as `[drill]` lines in the log: `docker pull` skipped (the image is not in the registry) and the `image digest` line replaced (a local image has no digest, and `set -e` would stop the script). Result: exit code 1, log `deploying v9.9.9 (running now: v7.1.1)`, `container ecommerce-demo-api-1 is unhealthy`, `deploy of v9.9.9 FAILED`, `rolling back to v7.1.1`, `health check passed (attempt 1)`, `rolled back to v7.1.1; v9.9.9 is not live`. `state/current_tag` stayed `v7.1.1`, the five containers ended on the old images and healthy.

What the log does not say: the api is recreated in place (no second copy runs beside it), so while the new version fails to start and until the rollback is healthy, `https://api.nadeko.dev/readyz` answers 502. A probe every 2 seconds saw 166 of them, from 21:05:22 to 21:11:06 (5 min 44 s). The failed roll-out itself fails in about 4 s: the api exits at start and `up --wait` returns an error, so the 180 s `--wait-timeout` is not what takes the time. The 5.5 minutes were spent in the rollback, which first has to stop the worker of the failed release. That worker had been started a second earlier, and a worker stopped within its first 2 seconds does not react to SIGTERM (a process that is PID 1 in its container gets no default action for the signal, and Celery installs its own handler only after it has started up), so `docker stop` waited out the worker's `stop_grace_period: 330s` and killed it (exit code 137). The failed api was created at 21:05:26 and the rolled-back one started at 21:10:57, 331 s later; it was healthy at 21:11:08. Reproduced locally (WSL, the real `compose.prod.yml` and image): a worker stopped 0, 1 or 2 s after its start took the whole timeout in 6 of 6 tries, at 3 s and at 25 s it took 3 s, and with `init: true` (a small init process as PID 1) the stop took 1 s. The fix is `init: true` on the application services in `deploy/compose.prod.yml` (a small init process as PID 1 that passes SIGTERM on); it changes the file's sha256, so the server's copy was replaced by the hash procedure before the second run.

**The same run after `init: true` (2026-12-09, v7.1.1 live, compose sha256 `d7cc0eeb...`).** Same method and the same two `[drill]` stand-ins. Exit code 1, the same log lines, `state/current_tag` stayed `v7.1.1`, the five containers ended healthy on the old images. The script ran 21 s from start to exit. A probe every 2 seconds saw 15 answers, 5 of them 502 in a row, from 6 s to 14 s after the script started (about 10 s of downtime; it was 5 min 44 s). The stop of a worker, measured on the live stack by recreating it and running `docker stop -t 60` one second later: before, it took the whole 60 s of the cap and exited with 137 (SIGKILL; the real `stop_grace_period` is 330 s); after, 0.18 s and 143 (SIGTERM). These ten seconds hold only for a release whose api exits at start. For an api that starts but never becomes healthy, `up --wait` waits up to the 180 s `--wait-timeout` before the rollback begins, so the downtime is at least 3 minutes (derived from the script, not measured). Starting the new api beside the old one before switching Caddy would remove the downtime in both cases; that is not done.

Why it works, and where it stops: the old image ignores variables it does not know (`extra="ignore"` in `app/core/config.py`) and does not need the new one, and CI checks that the old release runs on the new schema. A change that makes the **old** image fail too (for example `BCRYPT_ROUNDS=4`, which production refuses) breaks both versions: the rollback then fails (exit 3) and you fix `.env` by hand. The script's own logic is tested without a server by `deploy/test_ecommerce_deploy.sh`.

### Manual

If the script cannot help (exit 3, or you want an older version):

```bash
ssh root@SERVER
cd /opt/ecommerce-demo
export IMAGE_TAG=vPREVIOUS
docker pull ghcr.io/nadeko0/fastapi-ecommerce-backend:$IMAGE_TAG
docker compose -f compose.prod.yml up -d --wait api celery-worker
docker compose -f compose.prod.yml up -d celery-beat
echo "$IMAGE_TAG" > state/current_tag
curl -fsS https://api.nadeko.dev/readyz
```

The database schema stays at the newest migration. That is safe for the previous release and, by the same CI check, for one release back; further back, restore a dump (see [OPERATIONS.md](OPERATIONS.md), "Mandatory Downgrade Rule").

## Stopping the demo

```bash
cd /opt/ecommerce-demo
export IMAGE_TAG=$(cat state/current_tag)
docker compose -f compose.prod.yml stop api celery-worker celery-beat   # the site answers 502; data is kept
docker compose -f compose.prod.yml stop                                  # also postgres and redis
docker compose -f compose.prod.yml down                                  # removes the containers and networks, keeps the volumes
```

To take the route away, remove the `api.nadeko.dev` block from the Caddyfile, `caddy validate`, `caddy reload`. The data volumes (`ecommerce-demo-postgres-data` and the others) are deleted only by an explicit `docker volume rm`; nothing in the pipeline does it.

## Security notes

- **The deploy key** can run one command. A stolen key can redeploy a tag that exists in the repository's own GHCR package (including an old one); it cannot push an image, open a shell, or read `.env`. The `restrict` option on the key is meant to refuse port forwarding too; that refusal has not been tested here. The command accepts only `vMAJOR.MINOR.PATCH <64 hex digits>`; the tests send dozens of malformed variants (separators, substitutions, newlines, Unicode digits, wrong hash lengths) and check that `docker` is never called.
- **The deploy user is in the `docker` group**, which is equivalent to root on the host if someone gets a shell as that user. The forced command and `restrict` are what prevent that; keep `/usr/local/bin/ecommerce-deploy` owned by root.
- **The workflow** has no `pull_request_target`, minimal `permissions` per job, and every third-party action pinned to a commit SHA. A tag only deploys if it is on `main`, CI is green on it and a reviewer approves.
- **A compromised api container** can reach Postgres (as the application role: no DDL) and Redis, the secrets in its own environment (a Stripe **test** key, random JWT and database passwords), and the internet. It cannot reach the other services or the Docker socket. The cloud metadata address is reachable from containers (see [LIMITATIONS.md](LIMITATIONS.md)); block it with a firewall rule on the host if it matters.
- **Not covered:** a second instance, backups of the demo database (it holds only test data), TLS between Caddy and the api (it is a private bridge network), and a payment made through the demo (the Stripe webhook below was checked with one test event, not with an order).

## Stripe webhook

Registered once in the Stripe **test** (sandbox) account: `https://api.nadeko.dev/api/v1/orders/webhooks/stripe`, for the event types the handlers act on. There are 18; the endpoint was registered with the first 16 below, so add the two `radar.early_fraud_warning.*` types if it does not have them (without them no early fraud warning is received): `payment_intent.succeeded`, `payment_intent.payment_failed`, `payment_intent.canceled`, `checkout.session.completed`, `checkout.session.async_payment_succeeded`, `checkout.session.async_payment_failed`, `checkout.session.expired`, `refund.created`, `refund.updated`, `refund.failed`, `charge.refunded` and `charge.dispute.created`, `.updated`, `.closed`, `.funds_reinstated`, `.funds_withdrawn`, then `radar.early_fraud_warning.created` and `radar.early_fraud_warning.updated`. The signing secret is shown only in the response that creates the endpoint; it goes into the server's `.env` as `STRIPE_WEBHOOK_SECRET` (never printed, never committed), and the api, worker and beat are recreated so they read it:

```bash
# on the machine with the Stripe CLI (logged in to the test account): -d "enabled_events[]=<type>" once per type above
stripe webhook_endpoints create --url https://api.nadeko.dev/api/v1/orders/webhooks/stripe -d "enabled_events[]=payment_intent.succeeded" ...  > response.json
# put .secret of response.json into /opt/ecommerce-demo/.env, then delete response.json
ssh root@SERVER 'cd /opt/ecommerce-demo && export IMAGE_TAG=$(cat state/current_tag) \
  && docker compose -f compose.prod.yml up -d --force-recreate --wait api celery-worker \
  && docker compose -f compose.prod.yml up -d --force-recreate celery-beat'
```

Checked with `stripe trigger payment_intent.succeeded`: the api log shows `Stripe event evt_... (payment_intent.succeeded) stored` and `POST /api/v1/orders/webhooks/stripe 200`, so the signature is accepted. That event matches no order; a payment through the demo has not been run. If you pipe the secret into `ssh` for a `read`, end it with a newline: `read` fails on input without one.

## Demo data

The catalog was filled once by a local helper script that is not in this repository (helper scripts are kept out of git, and the image contains only `app/` and `migrations/`). It was copied into the api container's `/tmp`, run there with `PYTHONPATH=/app` and removed. It created 27 categories, products and variants and also an admin and a user with random passwords printed once; those two accounts were deleted afterwards. The demo account was made through the public registration endpoint, and its email was marked verified with one `UPDATE users SET is_email_verified = true WHERE email = '...'` in the db container, because the mail goes to a stub and no confirmation link can arrive.

Since 8.0.0 an account whose email is not confirmed within 30 days of registration, and that has no order, is deleted by the nightly job. On the demo that is every account not marked verified by hand; the query that lists them is in [OPERATIONS.md](OPERATIONS.md#time-dst-and-gdpr-retention).

## Watching it

```bash
docker stats --no-stream $(docker ps --filter name=ecommerce-demo --format '{{.Names}}')   # against the limits above
docker compose -f /opt/ecommerce-demo/compose.prod.yml logs --since 10m api celery-worker
docker logs --since 10m caddy | grep -i error
```

Compare `docker stats` with the limits after ten minutes and after a day; a container above about 80% of its limit needs a larger one.

## See also

- [OPERATIONS.md](OPERATIONS.md): production configuration, probes, backups and the downgrade rule that makes an image rollback safe.
- [SECURITY.md](../SECURITY.md): the security design, including the release and deployment path.
- [TESTING.md](TESTING.md): CI, the tests of the deploy command, the rollback drill row.
- [RESILIENCE.md](RESILIENCE.md): what a failed release does to the demo.
- [LIMITATIONS.md](LIMITATIONS.md): what the demo deliberately does not do.
- [ARCHITECTURE.md](ARCHITECTURE.md): where the demo stack sits among the components.
