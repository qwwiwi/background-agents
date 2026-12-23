#!/usr/bin/env bash
# resource-gate.sh -- level 1: memory, disk and load. No model, macOS and Linux.
#
# Prints "quiet: ..." while the machine is healthy and "WAKE: resources <kinds>"
# when it is not. Disk fires at once; memory and load must stay bad for
# RESOURCE_RUNS runs in a row, so a short spike does not wake anyone.
#
# Try it: RESOURCE_FAKE_DISK_FREE_GB=1 ./resource-gate.sh
# Fake values: RESOURCE_FAKE_{MEM_FREE_PCT,DISK_FREE_GB,LOAD,CPUS}.
set -euo pipefail

# Nothing to mark as delivered: repeats are limited by event-wake.sh.
if [ "${1:-}" = "--commit" ]; then
  exit 0
fi

MEM_FREE_MIN_PCT="${MEM_FREE_MIN_PCT:-10}"
DISK_FREE_MIN_GB="${DISK_FREE_MIN_GB:-10}"
DISK_PATH="${DISK_PATH:-/}"
LOAD_PER_CPU_MAX="${LOAD_PER_CPU_MAX:-2}"
RESOURCE_RUNS="${RESOURCE_RUNS:-2}"
STATE_DIR="${STATE_DIR:-$HOME/.local/state/agent-watch}"
STREAK_FILE="$STATE_DIR/resource-gate.streak"   # "<memory runs> <load runs>"

fail() {
  echo "error: resource probe failed: $1"
  exit 1
}

mem_free_pct() {
  if [ -n "${RESOURCE_FAKE_MEM_FREE_PCT:-}" ]; then
    echo "$RESOURCE_FAKE_MEM_FREE_PCT"
  elif [ -r /proc/meminfo ]; then
    awk '/^MemTotal:/ {t=$2} /^MemAvailable:/ {a=$2} END {if (t && a != "") printf "%d\n", a * 100 / t}' /proc/meminfo
  else
    sysctl -n kern.memorystatus_level
  fi
}

disk_free_gb() {
  if [ -n "${RESOURCE_FAKE_DISK_FREE_GB:-}" ]; then
    echo "$RESOURCE_FAKE_DISK_FREE_GB"
  else
    df -Pk "$DISK_PATH" | awk 'NR == 2 {printf "%d\n", $4 / 1048576}'
  fi
}

load_1m() {
  if [ -n "${RESOURCE_FAKE_LOAD:-}" ]; then
    echo "$RESOURCE_FAKE_LOAD"
  elif [ -r /proc/loadavg ]; then
    awk '{print $1}' /proc/loadavg
  else
    sysctl -n vm.loadavg | awk '{print $2}'
  fi
}

MEM="$(mem_free_pct)" || fail "memory"
DISK="$(disk_free_gb)" || fail "disk"
LOAD="$(load_1m)" || fail "load"
CPUS="${RESOURCE_FAKE_CPUS:-$(getconf _NPROCESSORS_ONLN)}"

# An empty or odd value must be an error, never a silent "healthy".
NUMBER='^[0-9]+([.,][0-9]+)?$'
[[ "$MEM" =~ $NUMBER ]] || fail "memory value '$MEM'"
[[ "$DISK" =~ $NUMBER ]] || fail "disk value '$DISK'"
[[ "$LOAD" =~ $NUMBER ]] || fail "load value '$LOAD'"
[[ "$CPUS" =~ ^[1-9][0-9]*$ ]] || fail "cpu count '$CPUS'"
LOAD="${LOAD/,/.}"

# less <a> <b>: true when a < b (decimal numbers)
less() { awk -v a="$1" -v b="$2" 'BEGIN {exit !(a + 0 < b + 0)}'; }

MEM_RUNS=0
LOAD_RUNS=0
if [ -f "$STREAK_FILE" ]; then
  read -r MEM_RUNS LOAD_RUNS < "$STREAK_FILE" || true
fi
[[ "$MEM_RUNS" =~ ^[0-9]+$ ]] || MEM_RUNS=0
[[ "$LOAD_RUNS" =~ ^[0-9]+$ ]] || LOAD_RUNS=0

if less "$MEM" "$MEM_FREE_MIN_PCT"; then MEM_RUNS=$((MEM_RUNS + 1)); else MEM_RUNS=0; fi
if less "$(awk -v l="$LOAD_PER_CPU_MAX" -v c="$CPUS" 'BEGIN {print l * c}')" "$LOAD"; then
  LOAD_RUNS=$((LOAD_RUNS + 1))
else
  LOAD_RUNS=0
fi

if [ "${DRY_RUN:-0}" != "1" ]; then
  mkdir -p "$STATE_DIR"
  echo "$MEM_RUNS $LOAD_RUNS" > "$STREAK_FILE"
fi

KINDS=""
if less "$DISK" "$DISK_FREE_MIN_GB"; then KINDS="$KINDS disk_low"; fi
if [ "$MEM_RUNS" -ge "$RESOURCE_RUNS" ]; then KINDS="$KINDS memory_low"; fi
if [ "$LOAD_RUNS" -ge "$RESOURCE_RUNS" ]; then KINDS="$KINDS load_high"; fi

SUMMARY="disk free ${DISK} GB, memory free ${MEM}%, load ${LOAD} on ${CPUS} cpu"
if [ -z "$KINDS" ]; then
  echo "quiet: $SUMMARY"
  exit 0
fi
# The WAKE line has no numbers on purpose: it must stay the same for the same problem.
echo "WAKE: resources$KINDS"
echo "$SUMMARY"
