#!/usr/bin/env bash
# Local checks: syntax, shellcheck (when installed), offline tests.
set -euo pipefail
cd "$(dirname "$0")/.."

SCRIPTS=(wake/*.sh watchers/*.sh memory/*.sh learning/*.sh learning/capture/*.sh reports/*.sh backup/*.sh
  lib/*.sh examples/01-resource-gate/resource-gate.sh scripts/check.sh)

echo "== bash -n"
for script in "${SCRIPTS[@]}"; do
  bash -n "$script"
done

if command -v shellcheck >/dev/null 2>&1; then
  echo "== shellcheck"
  # -x -P SCRIPTDIR: follow the "source=" directives relative to each script
  shellcheck -x -P SCRIPTDIR --shell=bash --exclude=SC2034 "${SCRIPTS[@]}" config.example.env
else
  echo "== shellcheck not installed, skipped"
fi

if command -v node >/dev/null 2>&1; then
  echo "== node --check"
  for module in learning/capture/lib/*.mjs; do
    node --check "$module"
  done
else
  echo "== node not installed, learning capture is not checked"
fi

echo "== tests"
python3 -B -m unittest discover -s tests
echo "OK"
