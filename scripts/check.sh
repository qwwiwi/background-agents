#!/usr/bin/env bash
# Local checks: syntax, shellcheck (when installed), offline tests.
set -euo pipefail
cd "$(dirname "$0")/.."

SCRIPTS=(wake/event-wake.sh examples/01-resource-gate/resource-gate.sh scripts/check.sh)

echo "== bash -n"
for script in "${SCRIPTS[@]}"; do
  bash -n "$script"
done

if command -v shellcheck >/dev/null 2>&1; then
  echo "== shellcheck"
  shellcheck "${SCRIPTS[@]}" config.example.env --shell=bash --exclude=SC2034
else
  echo "== shellcheck not installed, skipped"
fi

echo "== tests"
python3 -B -m unittest discover -s tests -v
echo "OK"
