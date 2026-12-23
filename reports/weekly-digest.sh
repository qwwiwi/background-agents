#!/usr/bin/env bash
# weekly-digest.sh -- once a week: how many times each background job ran, errors, alerts, disk.
#
# Level 1: no model. Reads $LOG_DIR/<job>.log of the jobs in DIGEST_JOBS. A run is a line with
# "=== ... START ===", an alert is a line with "ALERT [type]"; lines start with an ISO UTC time.
# With DIGEST_BOT_TOKEN_FILE and DIGEST_CHAT_ID the digest goes to Telegram, otherwise (or with
# DRY_RUN=1) it is printed.
set -euo pipefail

# shellcheck source=../lib/config.sh
. "$(cd "$(dirname "$0")" && pwd)/../lib/config.sh"
LOG="$LOG_DIR/weekly-digest.log"
JOBS="${DIGEST_JOBS:-memory-rotate rotate-warm trim-hot compress-warm reflection-cron learnings-promote learnings-capture}"
TOKEN_FILE="${DIGEST_BOT_TOKEN_FILE:-}"
CHAT_ID="${DIGEST_CHAT_ID:-}"
AGENT_NAME="${AGENT_NAME:-Agent}"

log "=== weekly-digest START ==="

# 7-day window (python: "date" differs between macOS and Linux)
SINCE="$(python3 -I -c "from datetime import datetime, timedelta, timezone; print((datetime.now(timezone.utc)-timedelta(days=7)).strftime('%Y-%m-%dT%H:%M:%SZ'))")"

# recent <job> -- log lines of the window; accepts "2026-01-01T.." and "[2026-01-01T..]"
recent() {
  local f="$LOG_DIR/$1.log"
  [ -f "$f" ] || return 0
  awk -v since="$SINCE" '{ t = $1; sub(/^\[/, "", t); sub(/\]$/, "", t); if (t >= since) print }' "$f"
}

# escape for Telegram HTML
html() { sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

ROWS=""
ALERTS=""
for job in $JOBS; do
  lines="$(recent "$job")"
  runs="$(grep -c "=== .* START ===" <<< "$lines" || true)"
  # "failed=0" is a success counter, not an error
  errors="$(grep -ciE "(error|fail|exception|alert)" <<< "${lines//failed=0/}" || true)"
  ROWS="${ROWS}$(printf '%-22s %s runs, %s errors' "$job" "$runs" "$errors")"$'\n'
  ALERTS="${ALERTS}$(grep "ALERT \[" <<< "$lines" || true)"$'\n'
done
# the three most frequent alert types: the text inside "ALERT [...]"
TOP_ALERTS="$(sed -n 's/.*ALERT \[\([^]]*\)\].*/\1/p' <<< "$ALERTS" | sort | uniq -c | sort -rn | head -3 || true)"
DISK_USE="$(df -P -h "$HOME" | awk 'NR==2 {print $5}')"

DIGEST="<b>$(printf '%s' "$AGENT_NAME" | html) weekly digest</b>
<i>since $SINCE</i>

<b>Background jobs (7 days)</b>
<pre>$(printf '%s' "$ROWS" | html)</pre>

<b>System</b>
<pre>disk used              ${DISK_USE}</pre>"

if [ -n "$TOP_ALERTS" ]; then
  DIGEST="${DIGEST}

<b>Top alerts</b>
<pre>$(printf '%s' "$TOP_ALERTS" | html)</pre>"
fi

if [ "${DRY_RUN:-0}" = "1" ] || [ -z "$TOKEN_FILE" ] || [ -z "$CHAT_ID" ]; then
  printf '%s\n' "$DIGEST"
  log "digest printed, not sent"
  log "=== weekly-digest DONE ==="
  exit 0
fi
if [ ! -r "$TOKEN_FILE" ]; then
  log "token file missing, cannot send"
  exit 1
fi

# The URL with the token goes through stdin: command-line arguments are visible to other processes.
HTTP="$(printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$(tr -d '\r\n' < "$TOKEN_FILE")" |
  curl -s -o /dev/null -w "%{http_code}" --max-time 10 -K - \
    --data-urlencode "chat_id=${CHAT_ID}" \
    -d "parse_mode=HTML" \
    --data-urlencode "text=${DIGEST}" 2>/dev/null)" || HTTP="000"

log "TG sendMessage http=$HTTP"
log "=== weekly-digest DONE ==="
[ "$HTTP" = "200" ]
