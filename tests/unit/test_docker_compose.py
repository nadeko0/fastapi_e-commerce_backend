"""docker-compose.yml, read as text.

No YAML parser is a dependency of this project and Docker is not available
to the test suite, so these checks look at the lines of one service's block
(everything indented under "  <service>:"). Crude, and enough for what they
pin: settings whose absence was a finding of the security review.
"""

import os
import re

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _read(name):
    with open(os.path.join(_ROOT, name), encoding="utf-8") as f:
        return f.read()


def service_block(name):
    lines = _read("docker-compose.yml").splitlines()
    start = lines.index(f"  {name}:")
    block = []
    for line in lines[start + 1:]:
        if line.strip() and not line.startswith("   ") and not line.startswith("  #"):
            break
        block.append(line)
    return "\n".join(block)


def _without_comments(text):
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def _base_image(service):
    """The official image a compose service is built from: the FROM of
    docker/<service>/Dockerfile, which docker-compose.yml builds."""
    dockerfile = _read(f"docker/{service}/Dockerfile")
    return re.search(r"^FROM (\S+)\s*$", dockerfile, re.M).group(1)


def test_redis_memory_is_capped_and_never_evicted():
    # Without maxmemory a flood of guest carts grows Redis until the kernel
    # kills the container, taking the Celery queue, the token blacklist and
    # every cart with it. With an eviction policy Redis would instead drop
    # keys: allkeys-* can drop the Celery queue, and volatile-* the token
    # blacklist and password-change watermarks (they carry a TTL), which
    # would make revoked tokens valid again. noeviction drops nothing and
    # refuses writes when full.
    redis = _without_comments(service_block("redis"))
    assert re.search(r"--maxmemory\s*\n\s*- \$\{REDIS_MAXMEMORY:-\d+[kmg]b\}", redis), redis
    assert re.search(r"--maxmemory-policy\s*\n\s*- noeviction\b", redis), redis


def test_redis_appends_every_write_to_disk_on_the_kept_volume():
    # The token blacklist, password-change watermarks, refresh-token state
    # and the Celery queues live in this Redis. With RDB snapshots alone a
    # crash (OOM kill, host loss) loses everything since the last snapshot,
    # and revoked tokens become valid again. AOF with fsync every second
    # bounds the loss to about one second (Redis persistence docs). The AOF
    # directory lives under /data, which is the redis_data volume.
    redis = _without_comments(service_block("redis"))
    assert re.search(r'--appendonly\s*\n\s*- "yes"', redis), redis
    assert re.search(r"--appendfsync\s*\n\s*- everysec\b", redis), redis
    assert re.search(r"^\s*- redis_data:/data\s*$", redis, re.M), redis


def test_redis_refuses_to_start_without_a_password():
    # ${REDIS_PASSWORD} empty or unset turned into "--requirepass" with no
    # argument (or an empty one): Redis exited with a config error, stayed
    # unhealthy, and nothing depending on it started. ${VAR:?message} makes
    # `docker compose` itself stop with that message instead.
    redis = _without_comments(service_block("redis"))
    assert re.search(r"--requirepass\s*\n\s*- \$\{REDIS_PASSWORD:\?[^}]+\}", redis), redis
    assert "${REDIS_PASSWORD}" not in redis


def test_redis_healthcheck_authenticates_without_the_password_in_its_arguments():
    # An unauthenticated `redis-cli ping` gets NOAUTH from a Redis with a
    # password and the container is never healthy. redis-cli reads
    # REDISCLI_AUTH from its environment, which keeps the password out of
    # the healthcheck's command line (`-a` would also print a warning).
    redis = _without_comments(service_block("redis"))
    assert re.search(r"REDISCLI_AUTH: \$\{REDIS_PASSWORD:\?[^}]+\}", redis), redis
    healthcheck = redis[redis.index("healthcheck:"):]
    assert "redis-cli ping" in healthcheck
    # Exit status alone is not trusted: the reply has to be PONG.
    assert "grep -q PONG" in healthcheck
    assert " -a " not in healthcheck and "REDIS_PASSWORD" not in healthcheck


_INIT_SCRIPT = "docker/postgres/initdb/10-app-role.sh"


def test_postgres_and_redis_are_published_on_loopback_only():
    # A port published without an address listens on every interface, and
    # Docker's own iptables rules put it in front of ufw/firewalld. The
    # services reach both over the compose network; the published ports are
    # for a developer's own machine.
    for service, variable, port in (("db", "DOCKER_POSTGRES_PORT", 5432), ("redis", "DOCKER_REDIS_PORT", 6379)):
        block = _without_comments(service_block(service))
        published = re.findall(r'^\s*- "([^"]+)"\s*$', block[block.index("ports:"):], re.M)[0]
        assert published == f"127.0.0.1:${{{variable}:-{port}}}:{port}", (service, published)


def test_the_api_is_published_on_loopback_unless_asked_otherwise():
    # .env.example runs as development with a JWT secret everyone can read:
    # published on every interface, whoever reached the port could sign an
    # administrator's token.
    api = _without_comments(service_block("api"))
    assert '"${DOCKER_API_BIND:-127.0.0.1}:${DOCKER_API_PORT:-8000}:8000"' in api
    assert re.search(r"^DOCKER_API_BIND=127\.0\.0\.1$", _read(".env.example"), re.M)


def test_the_database_container_gets_only_its_own_variables():
    db = _without_comments(service_block("db"))
    assert "env_file" not in db


def test_no_container_may_gain_privileges():
    compose = _without_comments(_read("docker-compose.yml"))
    hardening = compose[compose.index("x-hardening: &app-hardening"):compose.index("services:")]
    assert "no-new-privileges:true" in hardening
    assert re.search(r"cap_drop:\s*\n\s*- ALL", hardening)
    for service in ("api", "celery-worker", "celery-beat", "migrate"):
        assert "<<: *app-hardening" in service_block(service), service
    for service in ("db", "redis"):
        assert "no-new-privileges:true" in service_block(service), service


def test_the_application_connects_as_its_own_role_not_the_superuser():
    # POSTGRES_USER is the superuser the image creates and the owner of the
    # schema (migrations); the api and Celery services override it with the
    # unprivileged role the init script creates.
    for service in ("api", "celery-worker", "celery-beat"):
        block = _without_comments(service_block(service))
        assert re.search(r"POSTGRES_USER: \$\{APP_DB_USER:\?[^}]+\}", block), service
        assert re.search(r"POSTGRES_PASSWORD: \$\{APP_DB_PASSWORD:\?[^}]+\}", block), service


def test_the_database_creates_that_role_on_first_start():
    db = _without_comments(service_block("db"))
    assert "./docker/postgres/initdb:/docker-entrypoint-initdb.d:ro" in db
    assert re.search(r"APP_DB_USER=\$\{APP_DB_USER:\?[^}]+\}", db)
    assert re.search(r"APP_DB_PASSWORD=\$\{APP_DB_PASSWORD:\?[^}]+\}", db)


def test_migrations_have_a_service_that_runs_them_as_the_owner():
    migrate = _without_comments(service_block("migrate"))
    assert "alembic" in migrate and "upgrade" in migrate and "head" in migrate
    assert "APP_DB_USER" not in migrate
    assert re.search(r"profiles:\s*\n\s*- migrate", migrate)


def test_the_init_script_grants_data_access_only():
    script = _read(_INIT_SCRIPT)
    assert "NOSUPERUSER" in script and "NOCREATEDB" in script and "NOCREATEROLE" in script
    assert "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public" in script
    assert "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public" in script
    # Tables the migrations create later, as the owner, are granted too.
    assert 'ALTER DEFAULT PRIVILEGES FOR ROLE :"owner" IN SCHEMA public' in script
    assert "ALL PRIVILEGES" not in script and "GRANT CREATE" not in script
    # The password reaches psql through its environment (\getenv), not its
    # command line, and the role must not be the superuser itself.
    assert r"\getenv app_password APP_DB_PASSWORD" in script
    assert '"$APP_DB_USER" = "$POSTGRES_USER"' in script


def test_the_init_script_keeps_unix_line_endings():
    # Run by sh in the container: a checkout with CRLF breaks it there.
    with open(os.path.join(_ROOT, _INIT_SCRIPT), "rb") as f:
        assert b"\r\n" not in f.read()
    assert re.search(r"^\*\.sh\s+text\s+eol=lf\s*$", _read(".gitattributes"), re.M)


_PINNED = r"@sha256:[0-9a-f]{64}$"


def test_base_images_are_pinned_by_digest_on_their_current_majors():
    # A tag alone can point at a different image on the next pull: builds
    # stop being reproducible and a replaced image is taken unnoticed. The
    # tag stays in front of the digest for the reader (Docker uses the
    # digest). python 3.13, postgres 18, redis 8.12, uv 0.13.17.
    dockerfile = _read("Dockerfile")
    references = re.findall(r"^FROM (\S+)", dockerfile, re.M)
    stages = set(re.findall(r"^FROM \S+ AS (\S+)", dockerfile, re.M))
    references += [
        ref for ref in re.findall(r"^COPY --from=(\S+)", dockerfile, re.M) if ref not in stages
    ]
    references += [_base_image("postgres"), _base_image("redis")]
    expected_tags = [
        "python:3.13-slim", "python:3.13-slim", "ghcr.io/astral-sh/uv:0.13.17",
        "postgres:18.7-alpine", "redis:8.12.2-alpine",
    ]
    assert sorted(ref.split("@")[0] for ref in references) == sorted(expected_tags), references
    for ref in references:
        assert re.search(_PINNED, ref), ref
    ci_uv = re.search(r'^\s*UV_VERSION: "([\d.]+)"', _read(".github/workflows/ci.yml"), re.M)
    assert ci_uv and ci_uv.group(1) == "0.13.17", "CI and the image use the same uv"


def test_postgres_and_redis_are_built_with_alpine_security_updates():
    # The official images ship packages Alpine has already fixed until Docker
    # Library rebuilds them; the CI image scan fails on those. The compose
    # services build thin images that apply the updates, and CI scans those.
    for service, compose_name in (("postgres", "db"), ("redis", "redis")):
        block = _without_comments(service_block(compose_name))
        assert re.search(rf"^\s*context: \./docker/{service}\s*$", block, re.M), block
        assert re.search(r"^RUN apk upgrade --no-cache\s*$", _read(f"docker/{service}/Dockerfile"), re.M)
    # The updates are a RUN layer: a cached one would keep the packages of the
    # first build for good. Every service built here is built without cache.
    for compose_name in ("api", "migrate", "db", "redis"):
        block = _without_comments(service_block(compose_name))
        assert re.search(r"^\s*build:\s*$", block, re.M), compose_name
        assert re.search(r"^\s*no_cache: true\s*$", block, re.M), compose_name


def test_the_application_services_run_one_image():
    # With a build of its own each service had its own image, and `up --build`
    # skips migrate (it is behind a profile): after a code update, migrations
    # ran from the old image and the new code met the old schema.
    images = {}
    for name in ("api", "celery-worker", "celery-beat", "migrate"):
        found = re.findall(r"^\s*image: (\S+)\s*$", _without_comments(service_block(name)), re.M)
        assert len(found) == 1, name
        images[name] = found[0]
    assert len(set(images.values())) == 1, images
    # The worker and beat take the image api builds; they never pull it.
    for name in ("celery-worker", "celery-beat"):
        block = _without_comments(service_block(name))
        assert "build:" not in block, name
        assert re.search(r"^\s*pull_policy: never\s*$", block, re.M), name


def test_the_application_services_run_an_init_process():
    # As in deploy/compose.prod.yml: without one, the app process is PID 1 and
    # a SIGTERM that arrives before it installs its handlers is ignored, so
    # `docker compose down` right after a start waits out stop_grace_period.
    for name in ("api", "celery-worker", "celery-beat"):
        assert re.search(r"^\s*init: true\s*$", _without_comments(service_block(name)), re.M), name


def test_postgres_data_volume_follows_the_18_layout():
    # From 18 the image keeps PGDATA in /var/lib/postgresql/18/docker and
    # declares /var/lib/postgresql as its VOLUME. A volume still mounted on
    # /var/lib/postgresql/data is refused by the 18 entrypoint at start.
    db = _without_comments(service_block("db"))
    assert re.search(r"^\s*- postgres_data:/var/lib/postgresql\s*$", db, re.M), db
    assert "/var/lib/postgresql/data" not in db


def test_postgres_healthchecks_ask_over_tcp():
    # While the init scripts run, the image's temporary server listens on the
    # Unix socket only: pg_isready without -h calls it ready, and a client
    # that connects over the network is then refused.
    db = _without_comments(service_block("db"))
    assert re.search(r'"pg_isready -h 127\.0\.0\.1 ', db), db
    assert '--health-cmd "pg_isready -h 127.0.0.1 ' in _read(".github/workflows/ci.yml")


def test_ci_integration_runs_on_the_postgres_and_redis_images_production_runs():
    # A Postgres- or Redis-only behaviour, and old code on new migrations, are
    # only worth testing on the servers that are deployed: the integration
    # job's images must be the ones docker-compose.yml builds from, tag and
    # digest. Bumping one without the other fails here.
    ci = _read(".github/workflows/ci.yml")
    job = _ci_job(ci, "integration")
    images = re.findall(r"^\s+image: (\S+)\s*$", job, re.M)
    assert sorted(images) == sorted([_base_image("postgres"), _base_image("redis")]), images
    assert "REAL_REDIS_URL: redis://localhost:6379/0" in job
    assert "-m real_redis" in job
    assert ".github/scripts/migration_compat.sh" in job


def _ci_job(ci, name):
    """One job's block of ci.yml: from its key to the next job's key."""
    start = ci.index(f"\n  {name}:")
    following = re.search(r"\n  [\w-]+:\n", ci[start + 1:])
    return ci[start:start + 1 + following.start()] if following else ci[start:]


def test_celery_worker_gets_time_to_finish_its_task_on_stop():
    # `docker stop` sends SIGTERM (Celery: warm shutdown, running tasks
    # finish) and SIGKILL after stop_grace_period, 10 s by default. A task
    # killed mid-run is, with acks_late and the Redis broker, redelivered
    # only after the visibility timeout (1 hour). The grace period has to
    # outlast the longest task: the hard time limit.
    from app import tasks

    worker = _without_comments(service_block("celery-worker"))
    grace = re.search(r"^\s*stop_grace_period: (\d+)s\s*$", worker, re.M)
    assert grace, worker
    assert int(grace.group(1)) > tasks.celery.conf.task_time_limit
    assert "stop_signal" not in worker  # the default, SIGTERM, is the warm shutdown


def test_celery_worker_healthcheck_ends_itself_before_docker_gives_up_on_it():
    # Docker counts a check that outlives its timeout as failed but leaves
    # the process running. Each check is a whole Celery process, so on a
    # starved host they piled up until the worker was killed for memory.
    worker = _without_comments(service_block("celery-worker"))
    check = re.search(r'"timeout (\d+) celery -A app\.tasks inspect ping', worker)
    docker_timeout = re.search(r"^\s*timeout: (\d+)s\s*$", worker, re.M)
    assert check, worker
    assert docker_timeout, worker
    assert int(check.group(1)) < int(docker_timeout.group(1))


def test_production_processes_without_a_logs_volume_write_no_log_file():
    # The filesystem is read-only: a LOG_FILE from .env stopped the worker and
    # beat at start, because only the api mounts a volume for it.
    compose = _read("deploy/compose.prod.yml")
    for name in ("celery-worker", "celery-beat"):
        block = compose.split(f"\n  {name}:\n")[1].split("\n\n  ")[0]
        assert "api_logs:" not in block, name
        assert re.search(r'^      LOG_FILE: ""$', block, re.M), name


def test_image_carries_oci_labels_filled_from_build_args():
    # image-spec annotations: version, revision and created vary per build and
    # arrive as build ARGs; the rest is fixed. The license is the repo's LICENSE.
    dockerfile = _read("Dockerfile")
    for arg in ("VERSION", "REVISION", "CREATED"):
        assert re.search(rf"^ARG {arg}=", dockerfile, re.M), arg
    labels = dockerfile[dockerfile.index("LABEL "):]
    for key, value in (
        ("title", None),
        ("description", None),
        ("source", "https://github.com/nadeko0/fastapi_e-commerce_backend"),
        ("licenses", "MIT"),
        ("version", "${VERSION}"),
        ("revision", "${REVISION}"),
        ("created", "${CREATED}"),
    ):
        match = re.search(rf'org\.opencontainers\.image\.{key}="([^"]+)"', labels)
        assert match, key
        if value:
            assert match.group(1) == value, key
    assert _read("LICENSE").startswith("MIT License")


def test_ci_passes_the_label_values():
    ci = _read(".github/workflows/ci.yml")
    build = _ci_job(ci, "docker-build")
    for arg in ("VERSION=", "REVISION=${{ github.sha }}", "CREATED="):
        assert arg in build, arg


def test_ci_docker_build_smoke_tests_the_compose_stack():
    ci = _read(".github/workflows/ci.yml")
    build = _ci_job(ci, "docker-build")
    for snippet in (
        "docker compose up -d --wait db redis",
        "docker compose --profile migrate run --rm migrate",
        "docker compose up -d --wait api",
        "/livez",
        "/readyz",
        "docker compose down -v",
    ):
        assert snippet in build, snippet
