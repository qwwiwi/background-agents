#!/usr/bin/env bash
# rotate-warm.sh -- move WARM sections older than 14 days into COLD (MEMORY.md).
# Level 1: bash and python parsing, no model. Schedule: once a day, before trim-hot.
set -euo pipefail

# shellcheck source=common.sh
. "$(cd "$(dirname "$0")" && pwd)/common.sh"
LOG="$LOG_DIR/rotate-warm.log"
MAX_AGE_DAYS="${MEMORY_WARM_MAX_AGE_DAYS:-14}"
single_instance rotate-warm

log "=== rotate-warm START ==="

if [ ! -f "$WARM" ]; then
  log "no decisions.md, skip"
  exit 0
fi

CUTOFF="$(python3 -I -c "from datetime import datetime, timedelta, timezone; print((datetime.now(timezone.utc) - timedelta(days=int('$MAX_AGE_DAYS'))).strftime('%Y-%m-%d'))")"
log "cutoff: $CUTOFF (older -> COLD)"

KEEP="$(mktemp "${TMPDIR:-/tmp}/rotate-warm-keep.XXXXXX")"
ARCH="$(mktemp "${TMPDIR:-/tmp}/rotate-warm-arch.XXXXXX")"
trap 'rm -f "$KEEP" "$ARCH"' EXIT

python3 -I - "$WARM" "$KEEP" "$ARCH" "$CUTOFF" <<'PY'
import sys, re
from pathlib import Path

src = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
keep_path = Path(sys.argv[2])
arch_path = Path(sys.argv[3])
cutoff = sys.argv[4]

# Sections start with "## YYYY-MM-DD"
SECTION_RE = re.compile(r"^## (\d{4}-\d{2}-\d{2})", re.MULTILINE)

matches = list(SECTION_RE.finditer(src))

if not matches:
    keep_path.write_text(src, encoding="utf-8")
    arch_path.write_text("", encoding="utf-8")
    sys.exit(0)

# Anything before the first section is the static header
preamble = src[:matches[0].start()]
keep_chunks = [preamble]
arch_chunks = []

for i, m in enumerate(matches):
    start = m.start()
    end = matches[i + 1].start() if i + 1 < len(matches) else len(src)
    section = src[start:end]
    if m.group(1) < cutoff:
        arch_chunks.append(section)
    else:
        keep_chunks.append(section)

keep_path.write_text("".join(keep_chunks).rstrip() + "\n", encoding="utf-8")
arch_path.write_text("".join(arch_chunks), encoding="utf-8")
PY

ROT="$(grep -c "^## [0-9]" "$ARCH" || true)"
KEPT="$(grep -c "^## [0-9]" "$KEEP" || true)"
log "rotated=$ROT kept=$KEPT"

if [ "$ROT" -eq 0 ]; then
  log "nothing to rotate"
  exit 0
fi
if [ "${DRY_RUN:-0}" = "1" ]; then
  echo "dry run: would move $ROT sections from WARM to COLD"
  exit 0
fi

# Backup before rewriting WARM
cp "$WARM" "$WARM.pre-rotate.$(date -u +%Y%m%d%H%M%S)"

# Append rotated sections to COLD
{
  echo ""
  echo "## Archived from WARM ($(date -u +%Y-%m-%d))"
  echo ""
  cat "$ARCH"
} >> "$COLD"
log "appended $ROT sections -> COLD ($COLD)"

# Replace WARM with kept content
cp "$KEEP" "$WARM"
log "WARM rebuilt, $KEPT sections retained"
log "=== rotate-warm DONE ==="
