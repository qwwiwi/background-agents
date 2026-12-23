#!/usr/bin/env bash
# raw-backup-then-free.sh -- free disk space: back up a folder of big files with restic, verify
# every file by path+size and a subset of the data, then delete ONLY the verified local files.
#
# This script deletes files. It is started by hand (or by the agent when the owner ordered it),
# never on a schedule. First run it with DRY_RUN=1: it only lists what it would back up and delete.
#
# Settings: BACKUP_SRC (folder), BACKUP_ENV_FILE (file with RESTIC_REPOSITORY, password and
# storage keys; keep it outside the repository), BACKUP_TAG, BACKUP_MIN_SIZE (default +50M:
# only files larger than this are deleted).
set -euo pipefail

# shellcheck source=../lib/config.sh
. "$(cd "$(dirname "$0")" && pwd)/../lib/config.sh"

SRC="${BACKUP_SRC:-}"
ENV_FILE="${BACKUP_ENV_FILE:-$HOME/.secrets/restic.env}"
TAG="${BACKUP_TAG:-raw-$(date -u +%Y%m%d)}"
HOST_NAME="${BACKUP_HOST:-$(uname -n)}"
MIN_SIZE="${BACKUP_MIN_SIZE:-+50M}"
free_gb() { df -k -P "$SRC" | awk 'NR==2{printf "%.1f", $4/1048576}'; }
size_of() { python3 -I -c 'import os, sys; print(os.path.getsize(sys.argv[1]))' "$1"; }

if [ -z "$SRC" ] || [ ! -d "$SRC" ]; then
  echo "BACKUP_SRC is not a folder: '$SRC'"
  exit 1
fi
SRC="$(cd "$SRC" && pwd)"   # restic lists absolute paths

if [ "${DRY_RUN:-0}" = "1" ]; then
  echo "dry run: free=$(free_gb)GB, would back up $SRC and then delete these verified files:"
  find "$SRC" -type f -size "$MIN_SIZE"
  exit 0
fi

mkdir -p "$LOG_DIR"
exec > >(tee -a "$LOG_DIR/raw-backup-$(date +%Y%m%d-%H%M).log") 2>&1
[ -f "$ENV_FILE" ] || { echo "no restic env file: $ENV_FILE"; exit 1; }
set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

INDEX="$(mktemp "${TMPDIR:-/tmp}/raw-snap-index.XXXXXX")"
trap 'rm -f "$INDEX"' EXIT
echo "start $(date) free=$(free_gb)GB"

restic backup --tag "$TAG" --host "$HOST_NAME" "$SRC"
SNAP="$(restic snapshots --tag "$TAG" --host "$HOST_NAME" --json | python3 -I -c "import json,sys;print(json.load(sys.stdin)[-1]['id'])")"
echo "snapshot $SNAP"

restic ls --json "$SNAP" | python3 -I -c "
import json,sys
for l in sys.stdin:
    try: d=json.loads(l)
    except Exception: continue
    if d.get('type')=='file': print(d['path']+'\t'+str(d.get('size',0)))
" > "$INDEX"

restic check --read-data-subset=10%

deleted=0
while IFS= read -r -d '' f; do
  s="$(size_of "$f")"
  # -x: the whole line must match, otherwise size 12 would "match" size 123 in the snapshot
  if grep -qxF -- "$(printf '%s\t%s' "$f" "$s")" "$INDEX"; then
    echo "verified, deleting: $f ($s)"
    rm -f -- "$f"
    deleted=$((deleted + 1))
  else
    echo "NOT in snapshot, kept: $f ($s)"
  fi
done < <(find "$SRC" -type f -size "$MIN_SIZE" -print0)
echo "done $(date) deleted=$deleted free=$(free_gb)GB snapshot=$SNAP"
