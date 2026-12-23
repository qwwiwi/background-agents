#!/usr/bin/env bash
# answer-assist-gate.sh -- level 1 gate: the owner answered someone in a watched group chat and no
# supplement (scheme, explanation, link) followed yet.
#
# Port of our production gate. Run it through wake/event-wake.sh with wake/prompts/answer-assist.txt.
# Wakes when the owner answered (text 200+ chars, or a 20+ s voice whose transcript arrived)
# 3-180 min ago. Detection lives in answer_assist_gate.py (the chat API contract is there too);
# this wrapper keeps the event-wake.sh contract.
#
# Night window: 01:00-08:00 (ANSWER_ASSIST_TZ, default Europe/Moscow) it prints "quiet" and touches
# nothing. API unreachable -> "quiet: api unreachable", exit 0.
# State: $STATE_DIR/answer-assist-gate.state.json. Quiet -> saved at once;
# WAKE -> .pending, saved by `--commit` (event-wake.sh, after a real injection).
# `--sent <chat_id> <message_id>`: the agent records a supplement it sent; that id is never an owner
# answer and counts as a supplement to its question (kept 3 days). All state writes are atomic.
# A damaged (empty/corrupt) state file -> "quiet: state file damaged" + one stderr line, no WAKE.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=../lib/config.sh
. "$SCRIPT_DIR/../lib/config.sh"
export ANSWER_ASSIST_TZ="${ANSWER_ASSIST_TZ:-Europe/Moscow}"
export ANSWER_ASSIST_API_URL="${ANSWER_ASSIST_API_URL:-http://127.0.0.1:8080}"
STATE_DIR="${ANSWER_ASSIST_STATE_DIR:-$STATE_DIR}"
STATE="$STATE_DIR/answer-assist-gate.state.json"
PENDING="$STATE.pending"
CONFIG="${ANSWER_ASSIST_CONFIG:-$SCRIPT_DIR/../answer-assist-chats.json}"
HELPER="$SCRIPT_DIR/answer_assist_gate.py"
mkdir -p "$STATE_DIR"

if [ "${1:-}" = "--commit" ]; then
  [ -f "$PENDING" ] && mv -f "$PENDING" "$STATE"
  exit 0
fi

if [ "${1:-}" = "--sent" ]; then
  # --sent <chat_id> <message_id>: the agent records the supplement it just sent (never an owner answer).
  if [ "$#" -ne 3 ]; then
    echo "usage: answer-assist-gate.sh --sent <chat_id> <message_id>" >&2
    exit 2
  fi
  [ -f "$HELPER" ] || { echo "helper missing: $HELPER" >&2; exit 1; }
  exec python3 -I "$HELPER" --sent "$STATE" "$PENDING" "$2" "$3"
fi

if [ ! -f "$CONFIG" ] || [ ! -f "$HELPER" ]; then
  echo "quiet: config or helper missing ($CONFIG, $HELPER)"
  exit 0
fi

exec python3 -I "$HELPER" "$STATE" "$PENDING" "$CONFIG"
