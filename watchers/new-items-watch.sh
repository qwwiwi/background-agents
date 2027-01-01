#!/usr/bin/env bash
# new-items-watch.sh -- level 1 gate: wake the agent when new items appear in any source.
#
# Port of our production watcher of new call recordings; the detector itself is yours.
# Run it through wake/event-wake.sh with wake/prompts/new-items-watch.txt.
#
# Your commands (absolute paths, executable):
#   NEW_ITEMS_CMD --state <file>   keeps the "seen" list in <file> and prints one JSON object per
#                                  NEW item: {"id": "...", "dedup_key": "...", "action": "...",
#                                  "kind": "..."}. Non-zero exit = the source could not be read:
#                                  the "seen" list is dropped and this gate exits 1.
#   NEW_ITEMS_STORAGE_CMD          optional: prints {"used_gb": 7.0, "total_gb": 10.0, "percent": 70.0}
#                                  of the storage behind the source; >= threshold -> wake.
#
# The command works on a PENDING copy of the state. `--commit` (called by event-wake.sh only after
# a real injection) promotes it, so a skipped wake is announced again on the next pass.
# A storage wake repeats at most once per NEW_ITEMS_STORAGE_REPEAT_H hours after an injected wake.
# While the cleanup question is open with the owner (journal.sh: asked_owner/deferred for the subject
# "storage YYYY-MM-DD", no storage_cleaned after it) it repeats once per
# NEW_ITEMS_STORAGE_ASKED_REPEAT_H hours, plus one wake per question when usage first reaches
# NEW_ITEMS_STORAGE_HIGH percent.
# The command's stderr goes to $LOG_DIR/new-items-watch.log.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=../lib/config.sh
. "$HERE/../lib/config.sh"
export STATE_DIR LOG_DIR

DIR="$STATE_DIR/new-items"
STATE="$DIR/seen.json"
PENDING="$DIR/seen.pending.json"
STORAGE_TS="$DIR/storage-wake.ts"            # "<epoch> <percent> <question>" of the last INJECTED storage wake;
                                             # <question>: the open one already told about HIGH, or "-"
STORAGE_PENDING="$DIR/storage-wake.pending"  # the same for the wake emitted this pass
STORAGE_THRESHOLD="${NEW_ITEMS_STORAGE_THRESHOLD:-60}"
STORAGE_REPEAT_H="${NEW_ITEMS_STORAGE_REPEAT_H:-6}"
STORAGE_ASKED_REPEAT_H="${NEW_ITEMS_STORAGE_ASKED_REPEAT_H:-72}"
STORAGE_HIGH="${NEW_ITEMS_STORAGE_HIGH:-70}"
JOURNAL="${JOURNAL_FILE:-$STATE_DIR/journal.jsonl}"   # the file journal.sh writes
STORAGE_TIMEOUT_S="${NEW_ITEMS_STORAGE_TIMEOUT_S:-60}"
LOG="$LOG_DIR/new-items-watch.log"

if [ "${1:-}" = "--commit" ]; then
  if [ -f "$PENDING" ]; then mv "$PENDING" "$STATE"; fi
  if [ -f "$STORAGE_PENDING" ]; then mv "$STORAGE_PENDING" "$STORAGE_TS"; fi
  echo "committed"
  exit 0
fi

CMD="${NEW_ITEMS_CMD:-}"
if [ ! -x "$CMD" ]; then
  echo "NEW_ITEMS_CMD is not set or not executable: '$CMD'"
  exit 1
fi
mkdir -p "$DIR" "$LOG_DIR"

if [ -f "$STATE" ]; then cp "$STATE" "$PENDING"; else rm -f "$PENDING"; fi

RC=0
ERRF="$(mktemp "${TMPDIR:-/tmp}/new-items-watch.XXXXXX")"
trap 'rm -f "$ERRF"' EXIT
OUT="$("$CMD" --state "$PENDING" 2>"$ERRF")" || RC=$?
# a failed run may leave a partial "seen" list: a later --commit (storage wake) must not confirm it
if [ "$RC" -ne 0 ]; then rm -f "$PENDING"; fi
if [ -s "$ERRF" ]; then
  while IFS= read -r l; do log "watcher: $l"; done < <(head -n 50 "$ERRF")
fi
NEW="$(printf '%s\n' "$OUT" | grep '^{' || true)"

# --- storage of the source (>= threshold -> wake, at most once per REPEAT_H) ---
STORAGE_WAKE=""
rm -f "$STORAGE_PENDING"
if [ -n "${NEW_ITEMS_STORAGE_CMD:-}" ]; then
  SRC=0
  # bounded: a hung storage API call must not eat the 300 s of event-wake.sh and drop the items WAKE
  SOUT="$(run_limited "$STORAGE_TIMEOUT_S" "$NEW_ITEMS_STORAGE_CMD" 2>"$ERRF")" || SRC=$?
  if [ -s "$ERRF" ]; then
    while IFS= read -r l; do log "storage: $l"; done < <(head -n 20 "$ERRF")
  fi
  if [ "$SRC" -ne 0 ]; then
    log "storage: command failed rc=$SRC"
  else
    # one JSON line: {"used_gb": 7.01, "total_gb": 10.0, "percent": 70.1}
    PARSED="$(printf '%s\n' "$SOUT" | grep '^{' | tail -n 1 | python3 -I -c '
import json, sys
try:
    d = json.loads(sys.stdin.read())
    print(float(d["percent"]), float(d["used_gb"]), float(d["total_gb"]))
except Exception:
    sys.exit(1)
' 2>/dev/null)" || PARSED=""
    if [ -z "$PARSED" ]; then
      log "storage: unparsable output"
    else
      read -r PCT USED TOTAL <<< "$PARSED"
      log "storage: ${PCT}% (${USED} of ${TOTAL} GB)"
      NOW="$(date +%s)"
      LAST=0; LAST_PCT=0; ESCALATED="-"  # an old state file holds the epoch (and percent) only
      if [ -f "$STORAGE_TS" ]; then read -r LAST LAST_PCT ESCALATED < "$STORAGE_TS" || true; fi
      [[ "$LAST" =~ ^[0-9]+$ ]] || LAST=0
      [[ "$LAST_PCT" =~ ^[0-9]+(\.[0-9]+)?$ ]] || LAST_PCT=0
      ANSWER="$(python3 -I - "$JOURNAL" "$PCT" "$LAST_PCT" "${ESCALATED:--}" "$STORAGE_HIGH" "$STORAGE_REPEAT_H" "$STORAGE_ASKED_REPEAT_H" <<'PY'
import json, re, sys
path, pct, last_pct, escalated, high, repeat, asked_repeat = sys.argv[1:8]
question = ""  # id of the open cleanup question: its first asked_owner/deferred line
try:
    with open(path, encoding="utf-8") as f:
        for number, raw in enumerate(f):
            try:
                d = json.loads(raw)
                subject, event = str(d.get("subject", "")), d.get("event")
            except (ValueError, AttributeError):
                continue
            if not re.fullmatch(r"storage \d{4}-\d{2}-\d{2}", subject):
                continue
            if event in ("asked_owner", "deferred"):
                question = question or f"{number}:{d.get('ts', '')}".replace(" ", "_")
            elif event == "storage_cleaned":
                question = ""
except OSError:
    pass
if not question:
    print(repeat, "-")
else:
    over = float(pct) >= float(high)
    # the owner already got a wake at or above the high mark for this question
    known = escalated == question or float(last_pct) >= float(high)
    print(0 if over and not known else asked_repeat, question if over or known else "-")
PY
)" || ANSWER="$STORAGE_REPEAT_H -"
      read -r REPEAT_H ESCALATED <<< "$ANSWER"
      OVER="$(python3 -I -c 'import sys; print(1 if float(sys.argv[1]) >= float(sys.argv[2]) else 0)' "$PCT" "$STORAGE_THRESHOLD")"
      if [ "$OVER" = "1" ] && [ $((NOW - LAST)) -ge $((REPEAT_H * 3600)) ]; then
        echo "$NOW $PCT $ESCALATED" > "$STORAGE_PENDING"
        STORAGE_WAKE="WAKE: new-items: storage ${PCT}% (${USED} of ${TOTAL} GB), threshold ${STORAGE_THRESHOLD}% – propose what to clean to the owner"
      fi
    fi
  fi
fi

if [ -n "$NEW" ]; then
  echo "WAKE: new-items: $(printf '%s\n' "$NEW" | wc -l | tr -d ' ') new item(s), watcher rc=$RC"
  # before the list: event-wake.sh cuts a long report, and --commit would start the storage timer
  if [ -n "$STORAGE_WAKE" ]; then echo "$STORAGE_WAKE"; fi
  while read -r line; do
    FIELDS="$(printf '%s' "$line" | python3 -I -c '
import json, sys
try:
    d = json.loads(sys.stdin.read())
    print(str(d.get("id") or "-").replace(" ", "_"), d.get("action", ""), d.get("kind", ""))
except Exception:
    print("-", "unparsable")
')"
    read -r ITEM_ID NOTE <<< "$FIELDS"
    "$HERE/journal.sh" item_found "$ITEM_ID" "$NOTE" || true
  done <<< "$NEW"
  printf '%s\n' "$NEW"
else
  # nothing to announce: promote state right away, but never from a failed run
  if [ -f "$PENDING" ]; then mv "$PENDING" "$STATE"; fi
  if [ -n "$STORAGE_WAKE" ]; then echo "$STORAGE_WAKE"; fi
  echo "quiet rc=$RC"
fi
# a failed source fails the run, also when it printed items
if [ "$RC" -ne 0 ]; then exit 1; fi
exit 0
