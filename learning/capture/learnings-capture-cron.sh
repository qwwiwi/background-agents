#!/usr/bin/env bash
# learnings-capture-cron.sh -- collect the owner's corrections from the chat gateway log.
#
# Level 1: no model, needs node 18+. Reads the new bytes of CAPTURE_LOG since the last run,
# extracts correction events, removes secrets and appends them to episodes.jsonl under a file
# lock. learning/learnings-promote.py turns repeated corrections into rules. Schedule: every 6h.
#
# Settings: CAPTURE_LOG (the log to read), CAPTURE_OWNER_ID (owner's user id in that log),
# CAPTURE_AGENT_TAGS ("agent|claude"), CAPTURE_VOICE=1 (see lib/extract.mjs before you turn it on).
# Log format: see lib/extract.mjs.
#
# Flags:
#   --dry-run   parse + extract but do not append; do not advance offset.
#   --help      usage.
#
# Exit codes:
#   0  success (including 0 events) OR another instance already running
#   1  error (including partial failure that withholds offset advance)
#   2  bad args / preconditions

set -euo pipefail

# ---- Paths ----
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../../lib/config.sh
. "$SCRIPT_DIR/../../lib/config.sh"

MEMORY_DIR="${MEMORY_DIR:-$HOME/.claude/agent-memory}"
CAPTURE_LOG="${CAPTURE_LOG:-}"
EPISODES="${EPISODES_FILE:-$MEMORY_DIR/core/learnings/episodes.jsonl}"
LOCK="${EPISODES}.lock"
export CAPTURE_OWNER_ID="${CAPTURE_OWNER_ID:-}"
export CAPTURE_AGENT_TAGS="${CAPTURE_AGENT_TAGS:-agent|claude}"
export CAPTURE_VOICE="${CAPTURE_VOICE:-0}"
export AGENT_NAME="${AGENT_NAME:-agent}"

CAPTURE_STATE="${STATE_DIR}/capture"
OFFSET_FILE="${CAPTURE_STATE}/last_offset"
SOURCE_STATE="${CAPTURE_STATE}/source-state.json"
RUN_LOCK="${CAPTURE_STATE}/capture-cron.lock"
LOG_FILE="${LOG_DIR}/learnings-capture.log"
METRICS_FILE="${LOG_DIR}/learnings-capture-metrics.jsonl"

RUN_EXTRACT="${SCRIPT_DIR}/lib/run-extract.mjs"

DRY_RUN="${DRY_RUN:-0}"

# ---- Args ----
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --help|-h)
      cat <<USAGE
learnings-capture-cron.sh -- collect the owner's corrections from the chat log

Usage:
  $0                  # full run (appends events, advances offset)
  $0 --dry-run        # parse + extract only, no append, no offset advance
  $0 --help           # this message
USAGE
      exit 0 ;;
    *)
      echo "unknown arg: $1" >&2
      exit 2 ;;
  esac
done

# ---- Logging / dirs ----
mkdir -p "${LOG_DIR}" "${CAPTURE_STATE}" "$(dirname "${EPISODES}")"

log() {
  printf '[%s] %s\n' "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$*" >> "${LOG_FILE}"
}

# ---- run-level flock so two cron runs cannot overlap ----
# We use a Python helper that opens the lock file and tries non-blocking
# LOCK_EX. If acquired, the helper holds the fd open while reading stdin
# (until parent closes it). On contention, helper exits 1 quickly.
acquire_run_lock() {
  exec 9>"${RUN_LOCK}"
  if python3 -I -c '
import fcntl, os, sys
fd = int(sys.argv[1])
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)
' 9 2>/dev/null; then
    return 0
  else
    return 1
  fi
}

if ! acquire_run_lock; then
  log "SKIP: another capture-cron is running (run-lock held), exiting 0"
  exit 0
fi

# ---- Run identity (for metrics) ----
run_id="$(python3 -I -c 'import uuid; print(uuid.uuid4())')"
start_ms="$(python3 -I -c 'import time; print(int(time.time()*1000))')"

# ---- emit one JSONL metrics line per run ----
emit_metrics() {
  local exit_code="$1"
  local extracted="${2:-0}"
  local deduped="${3:-0}"
  local written="${4:-0}"
  local skipped_sanitize="${5:-0}"
  local failed="${6:-0}"
  local chunk_bytes="${7:-0}"
  local offset_before="${8:-0}"
  local offset_after="${9:-0}"
  local rotation_detected="${10:-false}"
  python3 -I - "$exit_code" "$extracted" "$deduped" "$written" "$skipped_sanitize" \
           "$failed" "$chunk_bytes" "$offset_before" "$offset_after" "$rotation_detected" \
           "$run_id" "$start_ms" "$DRY_RUN" "$METRICS_FILE" <<'PY'
import json, os, sys, time
(exit_code, extracted, deduped, written, skipped_sanitize, failed,
 chunk_bytes, offset_before, offset_after, rotation_detected,
 run_id, start_ms, dry_run, metrics_file) = sys.argv[1:15]
end_ms = int(time.time() * 1000)
duration_ms = end_ms - int(start_ms)
record = {
    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "run_id": run_id,
    "exit_code": int(exit_code),
    "extracted": int(extracted),
    "deduped": int(deduped),
    "written": int(written),
    "skipped_sanitize": int(skipped_sanitize),
    "failed": int(failed),
    "chunk_bytes": int(chunk_bytes),
    "duration_ms": duration_ms,
    "offset_before": int(offset_before),
    "offset_after": int(offset_after),
    "rotation_detected": rotation_detected.lower() == "true",
    "dry_run": dry_run == "1",
}
with open(metrics_file, "a") as f:
    f.write(json.dumps(record) + "\n")
PY
}

log "=== learnings-capture START ==="

# ---- Preconditions ----
if ! command -v node >/dev/null 2>&1; then
  log "ERROR: node not in PATH"
  emit_metrics 1
  exit 1
fi
if ! command -v python3 >/dev/null 2>&1; then
  log "ERROR: python3 not in PATH (lock helper requires it)"
  emit_metrics 1
  exit 1
fi
if [[ ! -f "${RUN_EXTRACT}" ]]; then
  log "ERROR: run-extract.mjs missing at ${RUN_EXTRACT}"
  emit_metrics 1
  exit 1
fi
if [[ -z "${CAPTURE_OWNER_ID}" || -z "${CAPTURE_LOG}" ]]; then
  log "ERROR: CAPTURE_LOG and CAPTURE_OWNER_ID must be set"
  echo "CAPTURE_LOG and CAPTURE_OWNER_ID must be set" >&2
  exit 2
fi
if [[ ! -f "${CAPTURE_LOG}" ]]; then
  log "WARN: log missing at ${CAPTURE_LOG} -- nothing to do"
  emit_metrics 0
  exit 0
fi

# ---- Load previous offset/source-state ----
prev_offset=0
prev_inode=""
if [[ -f "${OFFSET_FILE}" ]]; then
  prev_offset="$(cat "${OFFSET_FILE}" 2>/dev/null || echo 0)"
  if ! [[ "${prev_offset}" =~ ^[0-9]+$ ]]; then
    prev_offset=0
  fi
fi
if [[ -f "${SOURCE_STATE}" ]]; then
  prev_inode="$(python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1])).get("inode",""))' "${SOURCE_STATE}" 2>/dev/null || echo "")"
fi

# ---- open once, then fstat and read: a log rotation between the two cannot mix files ----
read_result_dir="$(mktemp -d "${TMPDIR:-/tmp}/learnings-read.XXXXXX")"
trap 'rm -rf "${read_result_dir}" 2>/dev/null || true' EXIT

read_state_json="${read_result_dir}/state.json"
read_data_bin="${read_result_dir}/data.bin"

python3 -I - "${CAPTURE_LOG}" "${prev_offset}" "${read_state_json}" "${read_data_bin}" <<'PY'
import json
import os
import sys

path, prev_str, state_out, data_out = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
prev = int(prev_str)
fd = os.open(path, os.O_RDONLY)
try:
    st = os.fstat(fd)
    size = st.st_size
    truncated = prev > size
    read_from = 0 if truncated else prev
    os.lseek(fd, read_from, os.SEEK_SET)
    chunks = []
    remaining = size - read_from
    while remaining > 0:
        chunk = os.read(fd, min(remaining, 1 << 20))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    data = b"".join(chunks)
    with open(data_out, "wb") as f:
        f.write(data)
    state = {
        "inode": st.st_ino,
        "size": size,
        "mtime": int(st.st_mtime),
        "read_from": read_from,
        "truncated": truncated,
        "read_bytes": len(data),
    }
    with open(state_out, "w") as f:
        json.dump(state, f)
finally:
    os.close(fd)
PY

cur_inode="$(python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1]))["inode"])' "${read_state_json}")"
cur_size="$(python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1]))["size"])' "${read_state_json}")"
read_from="$(python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1]))["read_from"])' "${read_state_json}")"
truncated_flag="$(python3 -I -c 'import json,sys;print(str(json.load(open(sys.argv[1]))["truncated"]).lower())' "${read_state_json}")"

# Rotation detection (inode mismatch) — re-read full file in that case.
rotation_detected=false
if [[ -n "${prev_inode}" && "${prev_inode}" != "${cur_inode}" ]]; then
  log "ROTATION: inode changed ${prev_inode} -> ${cur_inode}, reset offset"
  rotation_detected=true
  read_from=0
  python3 -I - "${CAPTURE_LOG}" "${read_data_bin}" "${read_state_json}" <<'PY'
import json, os, sys
path, data_out, state_out = sys.argv[1], sys.argv[2], sys.argv[3]
fd = os.open(path, os.O_RDONLY)
try:
    st = os.fstat(fd)
    size = st.st_size
    os.lseek(fd, 0, os.SEEK_SET)
    chunks = []
    remaining = size
    while remaining > 0:
        chunk = os.read(fd, min(remaining, 1 << 20))
        if not chunk: break
        chunks.append(chunk)
        remaining -= len(chunk)
    data = b"".join(chunks)
    with open(data_out, "wb") as f:
        f.write(data)
    state = {
        "inode": st.st_ino, "size": size, "mtime": int(st.st_mtime),
        "read_from": 0, "truncated": False, "read_bytes": len(data),
    }
    with open(state_out, "w") as f:
        json.dump(state, f)
finally:
    os.close(fd)
PY
  cur_size="$(python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1]))["size"])' "${read_state_json}")"
elif [[ "${truncated_flag}" == "true" ]]; then
  log "TRUNCATION: prev_offset=${prev_offset} > cur_size=${cur_size}, reset offset"
  rotation_detected=true
fi

if (( read_from == cur_size )); then
  log "NOOP: no new bytes (offset=${read_from})"
  emit_metrics 0 0 0 0 0 0 0 "${prev_offset}" "${prev_offset}" "${rotation_detected}"
  exit 0
fi

chunk_bytes=$(( cur_size - read_from ))
log "RUN: prev_offset=${prev_offset} read_from=${read_from} cur_size=${cur_size} chunk=${chunk_bytes}B dry_run=${DRY_RUN} run_id=${run_id}"

extract_args=(
  --episodes-path "${EPISODES}"
  --lock-path "${LOCK}"
  --source "$(basename "${CAPTURE_LOG}")"
)
if (( DRY_RUN == 1 )); then
  extract_args+=(--dry-run)
fi

set +e
summary_json="$(node "${RUN_EXTRACT}" "${extract_args[@]}" < "${read_data_bin}")"
rc=$?
set -e

if (( rc != 0 )); then
  log "ERROR: run-extract exited ${rc} (treating as partial-failure: NOT advancing offset)"
fi

# ---- Parse summary (last line of stdout is JSON) ----
last_line="$(printf '%s\n' "${summary_json}" | tail -n 1)"

# One python call parses all fields.
parsed="$(printf '%s' "${last_line}" | python3 -I -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    d = {}
fields = ["extracted","deduped","written","skippedSanitize","failed","accounted","partialFailure"]
out = []
for k in fields:
    v = d.get(k, 0)
    if isinstance(v, bool):
        v = "true" if v else "false"
    out.append(f"{k}={v}")
print("\n".join(out))
' 2>/dev/null || echo '')"

extracted=0; deduped=0; written=0; skipped_sanitize=0; failed=0; accounted=0; partial_failure=false
if [[ -n "${parsed}" ]]; then
  while IFS='=' read -r k v; do
    case "$k" in
      extracted) extracted="$v" ;;
      deduped) deduped="$v" ;;
      written) written="$v" ;;
      skippedSanitize) skipped_sanitize="$v" ;;
      failed) failed="$v" ;;
      accounted) accounted="$v" ;;
      partialFailure) partial_failure="$v" ;;
    esac
  done <<< "${parsed}"
fi

log "DONE: extracted=${extracted} deduped=${deduped} written=${written} sanitize_skipped=${skipped_sanitize} failed=${failed} partial=${partial_failure}"

# ---- Dry-run path: stream EVENT lines + summary, do not advance state ----
if (( DRY_RUN == 1 )); then
  printf '%s\n' "${summary_json}"
  emit_metrics 0 "${extracted}" "${deduped}" "${written}" "${skipped_sanitize}" "${failed}" "${chunk_bytes}" "${prev_offset}" "${prev_offset}" "${rotation_detected}"
  exit 0
fi

# ---- do not advance the offset after a partial failure ----
if [[ "${partial_failure}" == "true" || "${rc}" != "0" ]]; then
  log "PARTIAL: extracted=${extracted} accounted=${accounted} failed=${failed} rc=${rc}; NOT advancing offset (will retry next run)"
  emit_metrics 1 "${extracted}" "${deduped}" "${written}" "${skipped_sanitize}" "${failed}" "${chunk_bytes}" "${prev_offset}" "${prev_offset}" "${rotation_detected}"
  exit 1
fi

# ---- Persist offset + source-state on success ----
printf '%s' "${cur_size}" > "${OFFSET_FILE}.tmp"
mv "${OFFSET_FILE}.tmp" "${OFFSET_FILE}"

cat "${read_state_json}" > "${SOURCE_STATE}.tmp"
mv "${SOURCE_STATE}.tmp" "${SOURCE_STATE}"

emit_metrics 0 "${extracted}" "${deduped}" "${written}" "${skipped_sanitize}" "${failed}" "${chunk_bytes}" "${prev_offset}" "${cur_size}" "${rotation_detected}"
exit 0
