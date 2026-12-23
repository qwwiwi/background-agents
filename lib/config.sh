# shellcheck shell=bash
# Common setup for scripts that a scheduler runs directly (without wake/event-wake.sh).
# Source it: . "$(dirname "$0")/../lib/config.sh"
# It loads config.env from the repository root (or $WATCH_CONFIG), sets STATE_DIR and LOG_DIR
# and defines log / single_instance / file_size / run_limited.

_LIB_REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
_LIB_CONFIG="${WATCH_CONFIG:-$_LIB_REPO_DIR/config.env}"
if [ -f "$_LIB_CONFIG" ]; then
  set -a
  # shellcheck source=/dev/null
  . "$_LIB_CONFIG"
  set +a
fi

# state and logs may hold pieces of chats: readable by the owner only
umask 077
STATE_DIR="${STATE_DIR:-$HOME/.local/state/agent-watch}"
LOG_DIR="${LOG_DIR:-$STATE_DIR/logs}"

# log <message...> -- one timestamped line into $LOG (set LOG before the first call)
log() {
  mkdir -p "$(dirname "$LOG")"
  echo "$(date -u +%FT%TZ) $*" >> "$LOG"
}

# single_instance <name> -- exit quietly when another run of the same job is still active.
# Uses python fcntl on fd 9: macOS has no flock(1). The lock lives as long as the script.
single_instance() {
  mkdir -p "$STATE_DIR"
  exec 9>"$STATE_DIR/$1.lock"
  if ! python3 -I -c 'import fcntl
try: fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError: raise SystemExit(1)' 2>/dev/null; then
    log "lock held, skip"
    exit 0
  fi
}

# file_size <path> -- bytes; the same on macOS and Linux
file_size() {
  wc -c < "$1" | tr -d ' '
}

# run_limited <seconds> <command...> -- macOS has no "timeout", python does it everywhere.
# Exit code 124 on timeout.
run_limited() {
  python3 -I -c 'import os, signal, subprocess, sys
proc = subprocess.Popen(sys.argv[2:], start_new_session=True)
try:
    sys.exit(proc.wait(timeout=float(sys.argv[1])))
except subprocess.TimeoutExpired:
    os.killpg(proc.pid, signal.SIGKILL)
    sys.exit(124)' "$@"
}
