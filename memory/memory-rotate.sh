#!/usr/bin/env bash
# memory-rotate.sh -- archive COLD (MEMORY.md) when it gets large.
# Over 5 KB -> the whole file goes to core/archive/YYYY-MM.md, only the first 5 lines stay.
# Level 1, no model. Schedule: once a day.
set -euo pipefail

# shellcheck source=common.sh
. "$(cd "$(dirname "$0")" && pwd)/common.sh"
LOG="$LOG_DIR/memory-rotate.log"
ARCHIVE_DIR="$MEMORY_DIR/core/archive"
MAX_SIZE="${MEMORY_COLD_MAX_BYTES:-5120}"
single_instance memory-rotate

log "=== memory-rotate START ==="

if [ ! -f "$COLD" ]; then
  log "no MEMORY.md, skip"
  exit 0
fi

SIZE="$(file_size "$COLD")"
log "COLD size: $SIZE bytes"

if [ "$SIZE" -lt "$MAX_SIZE" ]; then
  log "below threshold ($MAX_SIZE), skip"
  exit 0
fi
if [ "${DRY_RUN:-0}" = "1" ]; then
  echo "dry run: would archive $COLD ($SIZE bytes)"
  exit 0
fi

# Last month's date is the archive label
LAST_MONTH="$(python3 -I -c "from datetime import datetime, timezone; d=datetime.now(timezone.utc); m=d.month-1 or 12; y=d.year if d.month>1 else d.year-1; print(f'{y:04d}-{m:02d}')")"
ARCHIVE_FILE="$ARCHIVE_DIR/${LAST_MONTH}.md"
mkdir -p "$ARCHIVE_DIR"

# Backup
cp "$COLD" "$COLD.pre-rotate.$(date -u +%Y%m%d%H%M%S)"

# Append the snapshot: a second rotation in the same month must not overwrite the first one
cat "$COLD" >> "$ARCHIVE_FILE"
log "archived snapshot -> $ARCHIVE_FILE"

# Trim COLD to the header only: first 5 lines (heading and index intro)
head -5 "$COLD" > "$COLD.tmp"
mv "$COLD.tmp" "$COLD"

log "COLD: $SIZE -> $(file_size "$COLD") bytes (kept header only)"
log "=== memory-rotate DONE ==="
