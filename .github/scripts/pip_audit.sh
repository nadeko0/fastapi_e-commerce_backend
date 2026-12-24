#!/usr/bin/env bash
# Known vulnerabilities in every package of uv.lock. pip-audit itself and what
# it needs are installed by hash from pip-audit-requirements.txt; to move to a
# newer one, edit pip-audit.in and run the command in that file's header.
set -euo pipefail

work=$(mktemp -d)
uv venv -q "$work/venv"
uv pip install -q --python "$work/venv" --require-hashes -r .github/pip-audit-requirements.txt
uv export -q --all-groups --all-extras --no-emit-project --no-header --format requirements-txt -o "$work/req.txt"
"$work/venv/bin/pip-audit" --require-hashes --disable-pip --progress-spinner off -r "$work/req.txt"
