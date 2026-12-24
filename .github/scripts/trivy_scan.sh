#!/usr/bin/env bash
# Scan images with Trivy and fail on a fixable HIGH or CRITICAL finding in OS
# packages or binaries. Usage, from the repository root:
#   trivy_scan.sh [--report-only] IMAGE...
# --report-only: a finding is a warning, not a failure. A scan that could not be
# done fails in both modes.
set -u

report_only=no
if [ "${1:-}" = "--report-only" ]; then
  report_only=yes
  shift
fi

TRIVY=aquasec/trivy@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36 # 0.77.0

# The volume shares one vulnerability database download among the scans.
# --table-mode detailed: a table only for findings, not one row per clean package.
status=0
for image in "$@"; do
  echo "::group::$image"
  rc=0
  # Exit code 10 means findings; Trivy's own errors exit with 1.
  docker run --rm -v /var/run/docker.sock:/var/run/docker.sock -v "$PWD:/repo:ro" \
    -v trivy-cache:/trivy-cache \
    "$TRIVY" image --cache-dir /trivy-cache --skip-version-check --no-progress --table-mode detailed \
    --ignorefile /repo/.trivyignore.yaml \
    --severity CRITICAL,HIGH --ignore-unfixed --exit-code 10 "$image" || rc=$?
  echo "::endgroup::"
  if [ "$rc" -eq 10 ] && [ "$report_only" = yes ]; then
    echo "::warning::Trivy found fixable HIGH or CRITICAL findings in $image (see its group above)"
  elif [ "$rc" -ne 0 ]; then
    status=1
    echo "::error::Trivy scan of $image failed (see its group above)"
  fi
done
exit $status
