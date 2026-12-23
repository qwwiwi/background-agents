#!/usr/bin/env bash
# learnings-promote.sh -- weekly entry for learnings-promote.py: one instance, output to the log.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=../lib/config.sh
. "$SCRIPT_DIR/../lib/config.sh"
export STATE_DIR LOG_DIR
LOG="$LOG_DIR/learnings-promote.log"
single_instance learnings-promote

log "=== learnings-promote.sh START ==="
RC=0
# the python script writes its own lines into the log
python3 -I "$SCRIPT_DIR/learnings-promote.py" "$@" || RC=$?
log "=== learnings-promote.sh DONE rc=$RC ==="
exit "$RC"
