#!/usr/bin/env bash
# Tests for ecommerce-deploy. Run: bash test_ecommerce_deploy.sh [path/to/ecommerce-deploy]
#
# Two kinds of test:
#  1. Rejections run the real file the way sshd does (a new process with
#     SSH_ORIGINAL_COMMAND set) and check that docker was never called.
#  2. Roll-out, rollback and the compose check source the real script and call
#     its real main(); only `docker` and `curl` are stand-ins that log their
#     arguments, so the order of the calls and the tag each one sees can be
#     asserted.
set -u
SCRIPT=$(cd "$(dirname "${1:-$(dirname "$0")/ecommerce-deploy}")" && pwd)/$(basename "${1:-ecommerce-deploy}")
WORK=$(mktemp -d)
trap 'rm -r --one-file-system -- "$WORK"' EXIT

mkdir "$WORK/bin" "$WORK/deploy" "$WORK/deploy/state"
LOG=$WORK/calls.log
RUNNING=$WORK/running_tag
# The "server's" compose file; its real sha256 is what a matching release sends.
printf 'services: {}\n' > "$WORK/deploy/compose.prod.yml"
SHA=$(sha256sum "$WORK/deploy/compose.prod.yml" | cut -d' ' -f1)
OTHER_SHA=$(printf 'x' | sha256sum | cut -d' ' -f1)

# docker stand-in. Knobs (environment): MIGRATE_RC, UP_FAILS_FOR_TAG (tag whose
# `up api` fails). `up ... api` records the tag that is "running".
cat > "$WORK/bin/docker" <<'STUB'
#!/usr/bin/env bash
echo "IMAGE_TAG=${IMAGE_TAG-} docker $*" >> "$LOG"
case "$*" in
  *"image inspect"*) echo "image digest: ghcr.io/x@sha256:test" ;;
  *"run --rm migrate"*) exit "${MIGRATE_RC:-0}" ;;
  *"up -d --wait"*api*)
    if [ "${IMAGE_TAG-}" = "${UP_FAILS_FOR_TAG-}" ]; then exit 1; fi
    echo "$IMAGE_TAG" > "$RUNNING" ;;
esac
exit 0
STUB
# curl stand-in: the health check passes only while HEALTHY_TAG is running.
cat > "$WORK/bin/curl" <<'STUB'
#!/usr/bin/env bash
echo "curl $*" >> "$LOG"
[ "$(cat "$RUNNING" 2>/dev/null)" = "${HEALTHY_TAG-}" ]
STUB
chmod +x "$WORK/bin/docker" "$WORK/bin/curl"
export LOG RUNNING PATH="$WORK/bin:$PATH"

pass=0; fail=0
ok()  { pass=$((pass + 1)); }
bad() { fail=$((fail + 1)); echo "FAIL: $1"; }
check() { if eval "$2"; then ok; else bad "$1"; fi; }

reset() { : > "$LOG"; rm -f "$RUNNING" "$WORK/deploy/state/"*; unset MIGRATE_RC UP_FAILS_FOR_TAG HEALTHY_TAG; }

# run_main <ssh original command> -> sets rc and OUT; runs the real main() with
# the paths pointed at the temp dir and the health-check retries made instant.
run_main() {
  OUT=$(
    export SSH_ORIGINAL_COMMAND=$1
    # shellcheck disable=SC1090
    source "$SCRIPT"
    DEPLOY_DIR=$WORK/deploy; STATE_FILE=$WORK/deploy/state/current_tag
    LOCK_FILE=$WORK/deploy/state/deploy.lock; HEALTH_TRIES=2; HEALTH_SLEEP=0
    main 2>&1
  ); rc=$?
}

echo "== valid commands are accepted"
for t in v0.0.1 v1.2.3 v10.20.30 v7.1.0; do
  reset; export HEALTHY_TAG=$t; run_main "$t $SHA"
  check "accepted $t" 'grep -q "docker pull ghcr.io/nadeko0/fastapi-ecommerce-backend:$t" "$LOG"'
done

echo "== everything else is rejected before docker is touched"
rejected=(
  "" " " "v1.2.3" "v1.2.3 " " v1.2.3 $SHA" "$SHA" "$SHA v1.2.3"
  "v1.2.3;id" "v1.2.3 && id" 'v1.2.3$(id)' 'v1.2.3`id`' "v1.2.3|id" "v1.2.3&id" "v1.2.3>x"
  "../v1.2.3 $SHA" "v1.2.3/../x $SHA" "v1.2 $SHA" "1.2.3 $SHA" "v1.2.3.4 $SHA"
  "v1.2.3-rc1 $SHA" "v1.2.3+b $SHA" "latest $SHA" "main $SHA" "V1.2.3 $SHA"
  "v1.2.3;id $SHA" "v1.2.3 && id $SHA" "v1.2.3\$(id) $SHA" "-v1.2.3 $SHA" "v1.2.3'' $SHA"
  "v١.٢.٣ $SHA"
  "v1.2.3 $SHA " "v1.2.3 $SHA;id" "v1.2.3 $SHA && id" "v1.2.3 $SHA extra" "v1.2.3  $SHA" "v1.2.3	$SHA"
  $'v1.2.3 '"$SHA"$'\n' $'v1.2.3 '"$SHA"$'\nid' $'v1.2.3\n'"$SHA" $'id\nv1.2.3 '"$SHA"
  "v1.2.3 ${SHA^^}" "v1.2.3 ${SHA:0:63}" "v1.2.3 ${SHA}0" "v1.2.3 ${SHA:0:63}g" "v1.2.3 ${SHA:0:63};"
  "v1.2.3 \$(id)" "v1.2.3 ../../etc/passwd"
  "v1.2.3$(printf 'x%.0s' {1..40}) $SHA" "v$(printf '9%.0s' {1..40}).0.0 $SHA"
)
for r in "${rejected[@]}"; do
  reset
  (export SSH_ORIGINAL_COMMAND=$r; bash "$SCRIPT") >/dev/null 2>&1; rc=$?
  check "rejected [$(printf '%q' "$r")] with exit 2" '[ "$rc" -eq 2 ]'
  check "docker not called for [$(printf '%q' "$r")]" '[ ! -s "$LOG" ]'
done
reset
(unset SSH_ORIGINAL_COMMAND; bash "$SCRIPT") >/dev/null 2>&1; rc=$?
check "rejected when SSH_ORIGINAL_COMMAND is unset (interactive login)" '[ "$rc" -eq 2 ] && [ ! -s "$LOG" ]'

echo "== the server's compose.prod.yml differs from the release's"
reset; echo v1.0.0 > "$WORK/deploy/state/current_tag"; echo v1.0.0 > "$RUNNING"; export HEALTHY_TAG=v1.0.1
run_main "v1.0.1 $OTHER_SHA"
check "exit 4" '[ "$rc" -eq 4 ]'
check "docker was not called at all (nothing pulled, nothing restarted)" '[ ! -s "$LOG" ]'
check "state file unchanged" '[ "$(cat "$WORK/deploy/state/current_tag")" = v1.0.0 ]'
check "the message says how to fix it" 'grep -q "nothing was changed" <<<"$OUT" && grep -q "DEPLOYMENT.md" <<<"$OUT"'
reset; mv "$WORK/deploy/compose.prod.yml" "$WORK/compose.moved"
run_main "v1.0.1 $SHA"
mv "$WORK/compose.moved" "$WORK/deploy/compose.prod.yml"
check "a missing compose file is a mismatch too (exit 4, docker not called)" '[ "$rc" -eq 4 ] && [ ! -s "$LOG" ]'

echo "== successful deploy"
reset; echo v1.0.0 > "$WORK/deploy/state/current_tag"; echo v1.0.0 > "$RUNNING"; export HEALTHY_TAG=v1.0.1
run_main "v1.0.1 $SHA"
check "exit 0" '[ "$rc" -eq 0 ]'
check "state file records the new tag" '[ "$(cat "$WORK/deploy/state/current_tag")" = v1.0.1 ]'
check "migrate ran with the new tag" 'grep -q "IMAGE_TAG=v1.0.1 docker compose .*run --rm migrate" "$LOG"'
migrate_line=$(grep -n "run --rm migrate" "$LOG" | head -1 | cut -d: -f1)
up_line=$(grep -n "up -d --wait.*api" "$LOG" | head -1 | cut -d: -f1)
check "migrate runs before the roll-out" '[ "$migrate_line" -lt "$up_line" ]'
check "output does not print the environment" '! grep -qi "password\|secret" <<<"$OUT"'

echo "== failed migration leaves the running stack alone"
reset; echo v1.0.0 > "$WORK/deploy/state/current_tag"; echo v1.0.0 > "$RUNNING"; export MIGRATE_RC=1
run_main "v1.0.1 $SHA"
check "non-zero exit" '[ "$rc" -ne 0 ]'
check "no roll-out of api" '! grep -q "up -d --wait.*api" "$LOG"'
check "state file unchanged" '[ "$(cat "$WORK/deploy/state/current_tag")" = v1.0.0 ]'

echo "== failed health check rolls back to the previous tag"
reset; echo v1.0.0 > "$WORK/deploy/state/current_tag"; echo v1.0.0 > "$RUNNING"; export HEALTHY_TAG=v1.0.0
run_main "v1.0.2 $SHA"
check "exit 1 (deploy failed, rollback worked)" '[ "$rc" -eq 1 ]'
check "rolled back: v1.0.0 is running again" '[ "$(cat "$RUNNING")" = v1.0.0 ]'
check "roll-out call for the previous tag was made" 'grep -q "IMAGE_TAG=v1.0.0 docker compose .*up -d --wait.*api" "$LOG"'
check "state file still v1.0.0" '[ "$(cat "$WORK/deploy/state/current_tag")" = v1.0.0 ]'
check "says so" 'grep -q "rolled back to v1.0.0" <<<"$OUT"'

echo "== failed roll-out (container never healthy) also rolls back"
reset; echo v1.0.0 > "$WORK/deploy/state/current_tag"; echo v1.0.0 > "$RUNNING"
export HEALTHY_TAG=v1.0.0 UP_FAILS_FOR_TAG=v1.0.3
run_main "v1.0.3 $SHA"
check "exit 1 and v1.0.0 running" '[ "$rc" -eq 1 ] && [ "$(cat "$RUNNING")" = v1.0.0 ]'

echo "== rollback that fails is reported loudly (exit 3)"
reset; echo v1.0.0 > "$WORK/deploy/state/current_tag"; echo v1.0.0 > "$RUNNING"
export HEALTHY_TAG=nothing
run_main "v1.0.4 $SHA"
check "exit 3" '[ "$rc" -eq 3 ]'
check "message names the manual action" 'grep -q "ROLLBACK TO v1.0.0 FAILED" <<<"$OUT"'

echo "== first deploy that fails stops the new processes"
reset; export HEALTHY_TAG=nothing
run_main "v1.0.0 $SHA"
check "exit 1" '[ "$rc" -eq 1 ]'
check "stop was called, nothing removed" 'grep -q "compose .*stop api celery-worker celery-beat" "$LOG" && ! grep -q " down\| rm " "$LOG"'

echo "== a corrupt state file is ignored, not trusted"
reset; echo 'v1.0.0; rm -rf /' > "$WORK/deploy/state/current_tag"; export HEALTHY_TAG=nothing
run_main "v1.0.5 $SHA"
check "no rollback to the garbage value" '! grep -q "rm -rf" "$LOG" && grep -q "stop api" "$LOG"'

echo
echo "passed: $pass  failed: $fail"
[ "$fail" -eq 0 ]
