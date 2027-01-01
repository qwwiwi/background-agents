#!/usr/bin/env bash
# journal.sh -- append one event to the job journal. The agent writes every step here, so a daily
# audit can find the items where a step is missing.
# Usage: journal.sh <event> <subject> [note]
#   event:   one of $JOURNAL_EVENTS; any other name exits 2 -- the journal must stay a restorable
#            chain of known events.
#   subject: item id or "<name> <YYYY-MM-DD>"
# One JSON line per event in $JOURNAL_FILE. No secrets and no personal data in notes.
set -euo pipefail

# shellcheck source=../lib/config.sh
. "$(cd "$(dirname "$0")" && pwd)/../lib/config.sh"

J="${JOURNAL_FILE:-$STATE_DIR/journal.jsonl}"
ALLOWED="${JOURNAL_EVENTS:-item_found wake job_started notified job_done client_sent published backup_done done_green done_red done_red_transient asked_owner deferred storage_cleaned note error}"

EVENT="${1:?event}"
SUBJECT="${2:?subject}"
NOTE="${3:-}"

case " $ALLOWED " in
  *" $EVENT "*) ;;
  *)
    echo "journal: unknown event '$EVENT'. Allowed: $ALLOWED" >&2
    exit 2
    ;;
esac

mkdir -p "$(dirname "$J")"
python3 -I - "$J" "$EVENT" "$SUBJECT" "$NOTE" <<'PY'
import datetime as dt, json, sys
path, event, subject, note = sys.argv[1:5]
line = {"ts": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "event": event, "subject": subject, "note": note[:300]}
with open(path, "a", encoding="utf-8") as f:
    f.write(json.dumps(line, ensure_ascii=False) + "\n")
PY
