#!/usr/bin/env bash
# resource-gate.sh -- level 1 gate: disk, swap and memory pressure; wakes the agent to clean up.
#
# Port of our production gate. Run it through wake/event-wake.sh with wake/prompts/resource-gate.txt.
# Optional delivery to a monitoring service: RESOURCE_WEBHOOK_URL set and the POST answered 2xx
# means the service owns the event and nothing is pasted locally; URL absent or POST failed
# means a "WAKE:" line for the local agent (fallback).
#
# Quiet runs read only df and the memory counters; the slow size probes run on a WAKE only.
# Every subprocess has a timeout, so a run ends in about 25 s at worst.
#
# macOS: disk, swap, memory pressure level. Linux: disk and swap only -- there is no equivalent
# of the macOS pressure level here, so "pressure_high" never fires on Linux.
#
# State: $STATE_DIR/resource-gate.state.json. Quiet -> saved at once;
# WAKE -> .pending, saved by `--commit` (event-wake.sh, after a real injection).
# The pressure streak is saved at once in both cases: "consecutive" must not depend on delivery.
set -euo pipefail

# shellcheck source=../lib/config.sh
. "$(cd "$(dirname "$0")" && pwd)/../lib/config.sh"
# RESOURCE_GATE_FIXTURE replaces the metrics with a JSON file (tests only).
STATE="$STATE_DIR/resource-gate.state.json"
PENDING="$STATE.pending"
export RESOURCE_WEBHOOK_URL="${RESOURCE_WEBHOOK_URL:-}"
export RESOURCE_WEBHOOK_TOKEN_FILE="${RESOURCE_WEBHOOK_TOKEN_FILE:-$HOME/.secrets/resource-webhook.token}"
export RESOURCE_GATE_PRUNE_BIN="${RESOURCE_GATE_PRUNE_BIN:-$HOME/.local/bin/agent-jobs}"
mkdir -p "$STATE_DIR"

if [ "${1:-}" = "--commit" ]; then
  [ -f "$PENDING" ] && mv -f "$PENDING" "$STATE"
  exit 0
fi

python3 -I - "$STATE" "$PENDING" <<'PY'
from __future__ import annotations

import concurrent.futures
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

def env_num(name: str, default: float) -> float:
    return float(os.environ.get(name) or default)


# GB here is GiB: what df -k reports divided by 1024^2.
DISK_HIGH_GB = env_num("RESOURCE_DISK_HIGH_GB", 40)
DISK_MEDIUM_GB = env_num("RESOURCE_DISK_MEDIUM_GB", 80)
SWAP_HIGH_GB = env_num("RESOURCE_SWAP_HIGH_GB", 6)
PRESSURE_RUNS = int(env_num("RESOURCE_PRESSURE_RUNS", 2))
PRESSURE_NAMES = {1: "normal", 2: "warn", 4: "critical"}
HIGH_COOLDOWN_S = int(env_num("RESOURCE_HIGH_COOLDOWN_H", 6) * 3600)
MEDIUM_COOLDOWN_S = int(env_num("RESOURCE_MEDIUM_COOLDOWN_H", 24) * 3600)
COOLDOWN_S = {
    "disk_high": HIGH_COOLDOWN_S,
    "swap_high": HIGH_COOLDOWN_S,
    "pressure_high": HIGH_COOLDOWN_S,
    "disk_medium": MEDIUM_COOLDOWN_S,
}
RESOLVE_TIMEOUT_S = 5
SIZE_TIMEOUT_S = 10
POST_TIMEOUT_S = 10
TOP_PROCESSES = 5
# Reported for information, never counted as reclaimable: not on the safe cleanup list.
SIZE_ONLY = {"chrome_code_sign_clone_size_only"}

state_path, pending_path = Path(sys.argv[1]), Path(sys.argv[2])
fixture_path = os.environ.get("RESOURCE_GATE_FIXTURE")
fixture: dict = json.loads(Path(fixture_path).read_text()) if fixture_path else {}


def run(cmd: list[str], timeout: float) -> str | None:
    """Returns stdout even on a non-zero exit (du exits 1 on one unreadable file), None on timeout."""
    try:
        return subprocess.run(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, errors="replace", timeout=timeout,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None


def raw(key: str, cmd: list[str]) -> str:
    out = fixture[key] if key in fixture else run(cmd, RESOLVE_TIMEOUT_S)
    if not out:
        raise ValueError(f"{key}: no output")
    return out


def disk_path() -> str:
    """The data volume on macOS (the root volume is a read-only snapshot there), / elsewhere."""
    default = "/System/Volumes/Data" if Path("/System/Volumes/Data").is_dir() else "/"
    return os.environ.get("RESOURCE_DISK_PATH") or default


def mac_memory() -> dict:
    swap = raw("swap", ["/usr/sbin/sysctl", "vm.swapusage"])
    pressure = raw("pressure", ["/usr/sbin/sysctl", "kern.memorystatus_vm_pressure_level"])

    def swap_gb(field: str) -> float:
        found = re.search(rf"{field} = ([\d.]+)([MG])", swap)
        if not found:
            raise ValueError(f"swap: no {field}")
        return float(found[1]) / (1024 if found[2] == "M" else 1)

    level = int(pressure.rsplit(":", 1)[-1])
    return {
        "swap_used_gb": round(swap_gb("used"), 2),
        "swap_total_gb": round(swap_gb("total"), 2),
        "pressure": PRESSURE_NAMES.get(level, f"level_{level}"),
        "pressure_elevated": level in (2, 4),
    }


def linux_memory() -> dict:
    text = str(fixture["meminfo"]) if "meminfo" in fixture else Path("/proc/meminfo").read_text()
    kb = {name: int(value) for name, value in re.findall(r"^(\w+):\s+(\d+) kB", text, re.M)}
    if "SwapTotal" not in kb or "SwapFree" not in kb:
        raise ValueError("meminfo: no swap counters")
    return {
        "swap_used_gb": round((kb["SwapTotal"] - kb["SwapFree"]) / 1024**2, 2),
        "swap_total_gb": round(kb["SwapTotal"] / 1024**2, 2),
        "pressure": "n/a",
        "pressure_elevated": False,
    }


def read_metrics() -> dict:
    df = raw("df", ["/bin/df", "-k", "-P", disk_path()]).strip().splitlines()[-1].split()
    memory = mac_memory() if fixture.get("platform", sys.platform) == "darwin" else linux_memory()
    return {
        "free_disk_gb": round(int(df[3]) / 1024**2, 1),
        "total_disk_gb": round(int(df[1]) / 1024**2, 1),
        **memory,
    }


def top_processes() -> list[list]:
    # comm= is the executable path only: arguments may carry secrets and never leave ps.
    rows = []
    try:
        listing = raw("ps", ["/bin/ps", "-axo", "rss=,comm="])
    except ValueError:
        return rows  # an extra detail must never cost the wake itself
    for line in listing.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            rows.append([Path(parts[1]).name[:40], int(parts[0]) // 1024])
    return sorted(rows, key=lambda row: -row[1])[:TOP_PROCESSES]


def du_mb(paths: list[str]) -> int | None:
    if not paths:
        return 0
    out = run(["/usr/bin/du", "-sk", *paths], SIZE_TIMEOUT_S)
    if not out:
        return None
    return sum(int(kb) for kb in re.findall(r"^(\d+)\t", out, re.M)) // 1024


def prune_reclaimable_mb() -> int | None:
    """Largest size in the dry-run output: the total when printed, a lower bound otherwise."""
    binary = os.environ["RESOURCE_GATE_PRUNE_BIN"]
    agent = os.environ.get("RESOURCE_PRUNE_AGENT", "")
    if not agent or not os.access(binary, os.X_OK):
        return None
    out = run([binary, "prune", "--agent", agent, "--dry-run"], SIZE_TIMEOUT_S)
    scale = {"k": 1 / 1024, "K": 1 / 1024, "M": 1, "G": 1024, "T": 1024**2}
    sizes = [float(n) * scale[u] for n, u in re.findall(r"(\d+(?:\.\d+)?)\s?([kKMGT])(?:i?B)?\b", out or "")]
    return round(max(sizes)) if sizes else None


def measure_candidates() -> dict:
    if "candidates_mb" in fixture:
        return fixture["candidates_mb"]
    home = Path.home()
    pnpm = shutil.which("pnpm")
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        brew = pool.submit(run, ["brew", "--cache"], RESOLVE_TIMEOUT_S)
        store = pool.submit(run, [pnpm, "store", "path"], RESOLVE_TIMEOUT_S) if pnpm else None
        mac = sys.platform == "darwin"
        clones = pool.submit(run, ["/usr/bin/find", "/private/var/folders", "-maxdepth", "5", "-type", "d",
                                   "-name", "*code_sign_clone*", "-prune"], RESOLVE_TIMEOUT_S) if mac else None
        pnpm_default = home / ("Library/pnpm/store" if mac else ".local/share/pnpm/store")
        tmp_glob = os.environ.get("RESOURCE_TMP_GLOB", "")
        store_path = (store.result() or "").strip() if store else ""
        targets = {
            "library_caches": [home / "Library/Caches"],
            "npx_cache": [home / ".npm/_npx"],
            "dot_cache": [home / ".cache"],
            "pnpm_store": [store_path or pnpm_default],
            "brew_cache": [(brew.result() or "").strip() or home / "Library/Caches/Homebrew"],
            "tmp_glob": glob.glob(tmp_glob) if tmp_glob else [],
            "chrome_code_sign_clone_size_only": ((clones.result() or "") if clones else "").splitlines(),
        }
        existing = {name: [str(p) for p in paths if Path(p).exists()] for name, paths in targets.items()}
        sizes = {name: pool.submit(du_mb, paths) for name, paths in existing.items()}
        prune = pool.submit(prune_reclaimable_mb)
        return {name: job.result() for name, job in sizes.items()} | {"agent_jobs_prune": prune.result()}


def reclaimable_mb(candidates: dict) -> int:
    # brew --cache normally lives inside ~/Library/Caches: do not count it twice.
    skip = SIZE_ONLY | {"brew_cache"} if candidates.get("library_caches") is not None else SIZE_ONLY
    return sum(size or 0 for name, size in candidates.items() if name not in skip)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the Bearer token to another host and turn the POST into a GET."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def post_event(event: dict) -> bool:
    """True only when the webhook accepted the event. Never prints the URL or the token."""
    url = os.environ.get("RESOURCE_WEBHOOK_URL", "")
    if not url:
        return False
    if os.environ.get("DRY_RUN") == "1":
        print("webhook: skipped (DRY_RUN)")
        return False
    headers = {"Content-Type": "application/json"}
    token_file = Path(os.environ["RESOURCE_WEBHOOK_TOKEN_FILE"])
    try:
        if token_file.is_file():
            headers["Authorization"] = f"Bearer {token_file.read_text().strip()}"
        req = urllib.request.Request(url, data=json.dumps(event).encode(), headers=headers, method="POST")
        with urllib.request.build_opener(NoRedirect).open(req, timeout=POST_TIMEOUT_S) as resp:
            print(f"webhook: delivered, http {resp.status}")
            return True
    except urllib.error.HTTPError as err:
        print(f"webhook: failed, http {err.code}")
    except Exception as err:
        print(f"webhook: failed, {type(err).__name__}")
    return False


try:
    metrics = read_metrics()
except (OSError, ValueError, IndexError) as err:
    # Non-zero exit: event-wake.sh logs error-check, state stays as it was.
    print(f"probe failed: {err}")
    sys.exit(1)

try:
    old = json.loads(state_path.read_text())
    last_fired = {name: int(ts) for name, ts in old["last_fired"].items()}
    streak = int(old["pressure_streak"])
except Exception:
    last_fired, streak = {}, 0

now = int(fixture.get("now", time.time()))
streak = streak + 1 if metrics.pop("pressure_elevated") else 0
metrics["pressure_streak"] = streak

active = []
if metrics["free_disk_gb"] < DISK_HIGH_GB:
    active.append("disk_high")
elif metrics["free_disk_gb"] < DISK_MEDIUM_GB:
    active.append("disk_medium")
if metrics["swap_used_gb"] > SWAP_HIGH_GB:
    active.append("swap_high")
if streak >= PRESSURE_RUNS:
    active.append("pressure_high")
fired = [c for c in active if now - last_fired.get(c, 0) >= COOLDOWN_S[c]]

summary = (f"free={metrics['free_disk_gb']}GB swap={metrics['swap_used_gb']}GB "
           f"pressure={metrics['pressure']}")
state_path.write_text(json.dumps({"last_fired": last_fired, "pressure_streak": streak}))

if not fired:
    pending_path.unlink(missing_ok=True)
    cooling = f", in cooldown: {'+'.join(active)}" if active else ""
    print(f"quiet: {summary}{cooling}")
    sys.exit(0)

severity = "medium" if fired == ["disk_medium"] else "high"
kind = "+".join(fired)
fired_at = {c: now for c in fired}
# A high disk wake covers the medium band: a partial cleanup must not wake again at once.
if "disk_high" in fired:
    fired_at["disk_medium"] = now
new_state = {"last_fired": last_fired | fired_at, "pressure_streak": streak}

host = socket.gethostname()
metrics["top_rss_mb"] = top_processes()
candidates = measure_candidates()
bucket = now // (HIGH_COOLDOWN_S if severity == "high" else MEDIUM_COOLDOWN_S)
event = {
    "source": os.environ.get("RESOURCE_SOURCE") or "resources",
    "host": host,
    "severity": severity,
    "kind": kind,
    "metrics": metrics,
    "candidates": candidates,
    "dedup_key": f"resources:{host}:{kind}:{bucket}",
}
sizes = ", ".join(f"{name}={'n/a' if size is None else f'{size}MB'}" for name, size in candidates.items())

print(f"disk {metrics['free_disk_gb']} of {metrics['total_disk_gb']} GB free, "
      f"swap {metrics['swap_used_gb']} of {metrics['swap_total_gb']} GB, "
      f"pressure {metrics['pressure']} (streak {streak})")
print(f"disk thresholds: high below {DISK_HIGH_GB:g} GB, medium below {DISK_MEDIUM_GB:g} GB")
print("top rss: " + ", ".join(f"{name} {mb}MB" for name, mb in metrics["top_rss_mb"]))
print(f"cleanup candidates (n/a = not measured in {SIZE_TIMEOUT_S} s): {sizes}")
print(f"reclaimable known: {reclaimable_mb(candidates)}MB")
delivered = post_event(event)
if delivered:
    state_path.write_text(json.dumps(new_state))
    pending_path.unlink(missing_ok=True)
else:
    pending_path.write_text(json.dumps(new_state))
    print(f"WAKE: RESOURCES severity={severity} kind={kind} {summary}")
# Last on purpose: event-wake.sh cuts report lines at 400 chars, the lines above carry the same data.
print("EVENT: " + json.dumps(event, ensure_ascii=False))
PY
