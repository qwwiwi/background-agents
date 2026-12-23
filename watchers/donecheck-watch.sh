#!/usr/bin/env bash
# donecheck-watch.sh -- level 1 gate: run a long "is everything really done?" sweep and wake the
# agent about what is still open, or about the sweep itself failing.
#
# Port of our production wrapper around the check of finished client calls; the sweep is yours.
# Run it through wake/event-wake.sh (hourly) with wake/prompts/donecheck-watch.txt.
#
# Your command (DONECHECK_CMD, absolute path, executable, run inside $DONECHECK_DIR):
#   <cmd> --state <file> --budget-s <n> [--dry-run]   one pass: print a "WAKE: ..." line plus
#       "RED <item>: <reason>" lines when something is open; save results as you go and stop
#       starting new checks when the budget is over; write alarms of this report to <file>.pending
#   <cmd> --state <file> --commit                     remember the alarms of the delivered report
#
# A sweep that fails (crash, timeout) is quiet the first time and wakes from the second failure in
# a row on (then every 24th failure, once a day with an hourly schedule).
#
# DONECHECK_GIT_PULL=1: $DONECHECK_DIR is switched to origin/main only when it is clean and has no
# unpushed commits (never `checkout -f`).
# A <state>.pending left by a pass nobody delivered is removed before every pass: a WAKE of this
# wrapper itself must never let `--commit` confirm alarms of an older report.
set -euo pipefail

# shellcheck source=../lib/config.sh
. "$(cd "$(dirname "$0")" && pwd)/../lib/config.sh"

CMD="${DONECHECK_CMD:-}"
DIR="${DONECHECK_DIR:-$HOME}"
SWEEP_STATE="${DONECHECK_STATE:-$STATE_DIR/donecheck/sweep.json}"
BUDGET_S="${DONECHECK_BUDGET_S:-240}"          # event-wake.sh kills the gate at 300 s; keep a margin
KILL_MARGIN_S="${DONECHECK_KILL_MARGIN_S:-40}" # hard kill at budget + margin (< 300 s)
FETCH_TIMEOUT_S="${DONECHECK_FETCH_TIMEOUT_S:-60}"  # a hung fetch must not eat the pass
LOG="$LOG_DIR/donecheck-watch.log"
FAILS="$SWEEP_STATE.fails"                     # sweep failures in a row

[ -d "$DIR" ] || { echo "DONECHECK_DIR missing: $DIR"; exit 1; }
[ -x "$CMD" ] || { echo "DONECHECK_CMD is not set or not executable: '$CMD'"; exit 1; }

if [ "${1:-}" = "--commit" ]; then
  cd "$DIR"
  "$CMD" --state "$SWEEP_STATE" --commit
  echo "committed"
  exit 0
fi
DRY=0
if [ "${1:-}" = "--dry-run" ] || [ "${DRY_RUN:-0}" = "1" ]; then DRY=1; fi

START_EPOCH="$(date +%s)"
DEADLINE=$((START_EPOCH + BUDGET_S))
mkdir -p "$(dirname "$SWEEP_STATE")"
if [ "$DRY" != "1" ]; then rm -f "$SWEEP_STATE.pending"; fi

# note <line> -- append to the gate log (never in a dry run)
note() {
  [ "$DRY" = "1" ] && return 0
  log "$1"
}

# times <n> -- «2 раза», «5 раз»
times() {
  local n="$1"
  if [ $((n % 10)) -ge 2 ] && [ $((n % 10)) -le 4 ] && { [ $((n % 100)) -lt 12 ] || [ $((n % 100)) -gt 14 ]; }; then
    echo "$n раза"
  else
    echo "$n раз"
  fi
}

# failed <why> -- a pass without a result: quiet the first time, WAKE from the second in a row, then daily
failed() {
  local why="$1" n=0
  if [ "$DRY" = "1" ]; then
    echo "quiet: dry-run: обход не завершился ($why)"
    exit 0
  fi
  note "sweep failed: $why"
  n="$(cat "$FAILS" 2>/dev/null || echo 0)"
  [[ "$n" =~ ^[0-9]+$ ]] || n=0
  n=$((n + 1))
  echo "$n" > "$FAILS"
  if [ "$n" -ge 2 ] && [ $(((n - 2) % 24)) -eq 0 ]; then
    echo "WAKE: done-check: обход падает $(times "$n") подряд ($why) – проверка не идёт, см. $LOG"
  else
    echo "quiet: done-check: обход не завершился ($why), сбоев подряд: $n – результаты сохранены, следующий проход продолжит"
  fi
  exit 0
}

if [ "${DONECHECK_GIT_PULL:-0}" = "1" ] && [ "$DRY" != "1" ]; then
  GIT_HTTP_LOW_SPEED_LIMIT=1000 GIT_HTTP_LOW_SPEED_TIME=20 run_limited "$FETCH_TIMEOUT_S" git -C "$DIR" fetch -q origin \
    || echo "fetch failed or timed out, using cached origin/main" >&2
  # Never `checkout -f`: uncommitted rows (or local commits not pushed yet) are data the sweep must see.
  DIRTY="$(git -C "$DIR" status --porcelain --untracked-files=no 2>/dev/null || true)"
  UNPUSHED="$(git -C "$DIR" rev-list --count origin/main..HEAD 2>/dev/null || echo 0)"
  if [ -z "$DIRTY" ] && [ "$UNPUSHED" = "0" ]; then
    git -C "$DIR" checkout -q --detach origin/main || echo "checkout origin/main failed, staying on current HEAD" >&2
  else
    echo "checkout has local changes (dirty: $([ -n "$DIRTY" ] && echo yes || echo no), unpushed commits: $UNPUSHED): not switching to origin/main" >&2
  fi
fi

LEFT=$((DEADLINE - $(date +%s)))
[ "$LEFT" -ge 1 ] || LEFT=1
ARGS=(--state "$SWEEP_STATE" --budget-s "$LEFT")
if [ "$DRY" = "1" ]; then ARGS+=(--dry-run); fi

ERRF="$(mktemp "${TMPDIR:-/tmp}/donecheck-watch.XXXXXX")"
trap 'rm -f "$ERRF"' EXIT
RC=0
OUT="$(cd "$DIR" && run_limited "$((LEFT + KILL_MARGIN_S))" "$CMD" "${ARGS[@]}" 2>"$ERRF" </dev/null)" || RC=$?
if [ -s "$ERRF" ]; then
  while IFS= read -r l; do note "sweep: $l"; done < <(head -n 50 "$ERRF")
fi

if [ "$RC" -ne 0 ]; then
  if [ "$RC" -eq 124 ] || [ "$RC" -eq 137 ] || [ "$RC" -eq 143 ]; then
    failed "таймаут $((LEFT + KILL_MARGIN_S)) с, rc=$RC"
  fi
  failed "rc=$RC: $(grep -v '^WARNING' "$ERRF" | tail -n 1 | cut -c1-200 || true)"
fi
if [ "$DRY" != "1" ]; then rm -f "$FAILS"; fi
printf '%s\n' "$OUT"
exit 0
