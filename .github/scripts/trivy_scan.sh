#!/usr/bin/env bash
# Scan images with Trivy and fail on a fixable HIGH or CRITICAL finding in OS
# packages or binaries. Usage, from the repository root: trivy_scan.sh IMAGE...
set -u

TRIVY=aquasec/trivy@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36 # 0.77.0

# The volume shares one vulnerability database download among the scans.
# --table-mode detailed: a table only for findings, not one row per clean package.
status=0
for image in "$@"; do
  echo "::group::$image"
  docker run --rm -v /var/run/docker.sock:/var/run/docker.sock -v "$PWD:/repo:ro" \
    -v trivy-cache:/trivy-cache \
    "$TRIVY" image --cache-dir /trivy-cache --skip-version-check --no-progress --table-mode detailed \
    --ignorefile /repo/.trivyignore.yaml \
    --severity CRITICAL,HIGH --ignore-unfixed --exit-code 1 "$image" ||
    { status=1; echo "::error::Trivy scan of $image failed (see its group above)"; }
  echo "::endgroup::"
done
exit $status
