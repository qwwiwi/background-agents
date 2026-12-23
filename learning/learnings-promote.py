#!/usr/bin/env python3
"""learnings-promote.py -- turn repeated corrections into rules.

Level 1: no model. Reads episodes.jsonl (corrections captured from the owner), groups them by
similar rule text, scores each group on frequency + severity + recency, and:

  - GREEN zone (core/LEARNINGS.md): appends on its own, with a .bak copy
  - YELLOW zone (core/warm/decisions.md): appends on its own, with a .bak copy
  - RED zone (rules about CLAUDE.md, rules.md, USER.md, secrets, production): writes to
    core/promotion-drafts.md for the owner to review

State in $STATE_DIR/learnings-promote-state.json prevents double promotion. Schedule: weekly.
Manual: python3 learnings-promote.py [--dry-run] [--min-frequency N]
"""

from __future__ import annotations
import argparse
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

def _env_path(name: str, default: Path) -> Path:
    return Path(os.environ.get(name) or default)


ROOT = _env_path("MEMORY_DIR", Path.home() / ".claude" / "agent-memory")
STATE_HOME = _env_path("STATE_DIR", Path.home() / ".local/state/agent-watch")
EPISODES_FILE = _env_path("EPISODES_FILE", ROOT / "core" / "learnings" / "episodes.jsonl")
STATE_FILE = STATE_HOME / "learnings-promote-state.json"
LOG_FILE = _env_path("LOG_DIR", STATE_HOME / "logs") / "learnings-promote.log"

LEARNINGS_MD = ROOT / "core" / "LEARNINGS.md"
DECISIONS_MD = ROOT / "core" / "warm" / "decisions.md"
DRAFTS_MD = ROOT / "core" / "promotion-drafts.md"

# RED files - never written autonomously
RED_FILES = {"CLAUDE.md", "rules.md", "USER.md"}

# Severity keywords -> score boost
SEVERITY_KEYWORDS = {
    "critical": ["critical", "security", "secret", "token", "password",
                 "production", "prod", "rm -rf", "force push", "drop table",
                 "gateway restart", "data loss", "корневая", "критич"],
    "high":     ["deploy", "staging", "auth", "permission", "API key",
                 "encrypt", "TLS", "review", "code review", "double review",
                 "pre-commit", "ssh", "atomic", "regression"],
    "medium":   ["workflow", "process", "skill", "skill activation",
                 "test", "lint", "format", "cron", "launchd"],
}

# Zone classification (target -> file)
ZONE_TARGETS = {
    "green": LEARNINGS_MD,    # autonomous
    "yellow": DECISIONS_MD,   # autonomous
    "red": DRAFTS_MD,          # owner review required
}


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"{ts} {msg}\n"
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a") as f:
        f.write(line)
    sys.stderr.write(line)


def load_episodes() -> list[dict]:
    if not EPISODES_FILE.exists():
        return []
    eps: list[dict] = []
    with EPISODES_FILE.open() as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            try:
                eps.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
    return eps


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {"promoted_keys": [], "last_run": None}
    try:
        return json.loads(STATE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {"promoted_keys": [], "last_run": None}


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2))


def normalize_text(text: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace."""
    text = (text or "").lower()
    text = re.sub(r"[^\w\sа-яё]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


# Topic vocabulary — domain keywords. Group episodes by intersection of their
# rule body with this vocabulary. Episodes sharing >=2 topic words are grouped.
TOPIC_VOCAB = {
    # ops
    "deploy", "staging", "production", "prod", "git", "commit", "push",
    "rebase", "merge", "pull", "branch", "rollback", "backup", "restic",
    "cron", "launchd", "systemd", "service", "restart", "kill", "process",
    # infra
    "gateway", "telegram", "ssh", "vpn", "docker", "server", "database",
    "supabase", "firebase", "openrouter", "openai", "anthropic", "claude",
    "codex", "opus", "sonnet",
    # process
    "review", "audit", "plan", "research", "skill", "learning", "memory",
    "rule", "policy", "workflow", "phase", "loop", "fast", "context",
    # security/data
    "secret", "token", "password", "key", "credential", "permission",
    "encrypt", "tls", "auth", "leak", "purge", "redact",
    # ru
    "разверн", "деплой", "пуш", "ревью", "правил", "конфиг", "скилл",
    "память", "гейтвей", "сервис", "крон",
}


def extract_topics(text: str) -> frozenset[str]:
    """Return set of topic words present in text."""
    norm = normalize_text(text)
    return frozenset(w for w in TOPIC_VOCAB if w in norm)


def episode_key(ep: dict) -> str:
    """Topic-based key. Episodes sharing the same sorted topic-set group together."""
    body = ((ep.get("rule") or "") + " " +
            (ep.get("error") or "") + " " +
            (ep.get("context") or ""))
    topics = extract_topics(body)
    if len(topics) < 2:
        # Fall back to first 30 chars of rule for low-topic episodes
        head = normalize_text(ep.get("rule") or ep.get("error") or "")[:30]
        return f"text:{head}" if head else ""
    return "topics:" + ",".join(sorted(topics))


def group_episodes(episodes: list[dict]) -> dict[str, list[dict]]:
    """Group by topic-set intersection."""
    groups: dict[str, list[dict]] = defaultdict(list)
    for ep in episodes:
        k = episode_key(ep)
        if k:
            groups[k].append(ep)
    return groups


def severity_score(text: str) -> tuple[float, str]:
    """Return (boost, level)."""
    lower = (text or "").lower()
    for kw in SEVERITY_KEYWORDS["critical"]:
        if kw in lower:
            return 0.4, "critical"
    for kw in SEVERITY_KEYWORDS["high"]:
        if kw in lower:
            return 0.3, "high"
    for kw in SEVERITY_KEYWORDS["medium"]:
        if kw in lower:
            return 0.15, "medium"
    return 0.0, "low"


def recency_score(episodes: list[dict]) -> float:
    """+0.2 if newest episode within last 7 days."""
    newest = 0
    for ep in episodes:
        ts_str = ep.get("ts") or ep.get("timestamp") or ""
        try:
            ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            newest = max(newest, ts.timestamp())
        except (ValueError, TypeError):
            continue
    if not newest:
        return 0.0
    age_days = (time.time() - newest) / 86400
    return 0.2 if age_days < 7 else 0.0


def classify_zone(episodes: list[dict]) -> str:
    """Return 'red' / 'yellow' / 'green' based on rule body."""
    text = " ".join(
        (ep.get("rule") or ep.get("error") or "") for ep in episodes
    ).lower()
    # RED: rules that touch security or RED-zone files
    red_patterns = [
        r"\b(rm -rf|force push|drop table|secret|password|token leak)\b",
        r"\bgateway restart\b",
        r"\bproduction deploy\b",
        r"\brules\.md\b",
        r"\bclaude\.md\b",
        r"\buser\.md\b",
        r"\bкорневая\b.*\bбезопасност\b",
    ]
    for pat in red_patterns:
        if re.search(pat, text):
            return "red"
    # YELLOW: operational, decisions.md / TOOLS.md material
    yellow_patterns = [
        r"\bdeploy\b", r"\bstaging\b", r"\bcron\b", r"\blaunchd\b",
        r"\bbackup\b", r"\bpath\b", r"\bcredential\b", r"\bmcp\b",
        r"\bingest\b", r"\bcompaction\b",
    ]
    for pat in yellow_patterns:
        if re.search(pat, text):
            return "yellow"
    return "green"


# Phrases indicating a clearly formulated rule. Single-episode promotion is
# allowed when the rule body contains one of these (explicit rule, not a
# one-off command).
RULE_FORMULATION_MARKERS = [
    "never", "always", "must", "должен", "должна", "нельзя", "запрещ",
    "обязательно", "всегда", "никогда", "только через", "только если",
    "не делай", "не используй", "не пиши", "не запускай",
    "не приходило", "не должно", "не должен",
    "сначала", "перед тем", "before", "after",
    "do not", "don't",
]


def has_rule_formulation(text: str) -> bool:
    norm = (text or "").lower()
    return any(m in norm for m in RULE_FORMULATION_MARKERS)


def score_group(group: list[dict]) -> dict:
    """Compute composite score. Single-episode allowed when rule is formulated."""
    n = len(group)
    freq_score = min(1.0, n / 5.0)  # cap at 5 occurrences = 1.0

    text = " ".join((ep.get("rule") or ep.get("error") or "") for ep in group)
    sev_boost, sev_level = severity_score(text)
    rec_boost = recency_score(group)
    length_boost = 0.1 if len(text) > 100 else 0.0
    rule_boost = 0.4 if has_rule_formulation(text) else 0.0

    score = freq_score + sev_boost + rec_boost + length_boost + rule_boost
    score = min(1.5, score)  # cap

    return {
        "score": round(score, 2),
        "freq_score": round(freq_score, 2),
        "sev_level": sev_level,
        "sev_boost": sev_boost,
        "rec_boost": rec_boost,
        "length_boost": length_boost,
        "rule_boost": rule_boost,
        "n_episodes": n,
    }


def render_promotion_entry(group: list[dict], scoring: dict, zone: str) -> str:
    """Markdown entry to append to target file."""
    rep = group[-1]  # newest
    ts = rep.get("ts", "?")[:10]
    rule = (rep.get("rule") or rep.get("error") or "").strip()
    ctx = (rep.get("context") or "").strip()[:120]

    occurrences = "\n".join(
        f"  - {(ep.get('ts') or '?')[:10]}: {(ep.get('error') or '')[:100]}"
        for ep in group[:5]
    )

    return f"""
### Promoted from episodes — {ts}

- **Rule:** {rule[:300]}
- **Context (latest):** {ctx}
- **Frequency:** {scoring['n_episodes']} occurrences
- **Score:** {scoring['score']} (freq={scoring['freq_score']}, sev={scoring['sev_level']}, recent={scoring['rec_boost']>0})
- **Zone:** {zone}
- **Source episodes:**
{occurrences}
"""


def append_to_file(path: Path, content: str, dry_run: bool) -> None:
    if dry_run:
        log(f"DRY-RUN would append to {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_suffix(path.suffix + f".bak.{int(time.time())}")
        backup.write_bytes(path.read_bytes())
        log(f"backup: {backup.name}")
    with path.open("a") as f:
        f.write(content)
    log(f"appended {len(content)} chars to {path}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", default=os.environ.get("DRY_RUN") == "1")
    ap.add_argument("--min-frequency", type=int, default=3,
                    help="minimum episode count for promotion (default 3)")
    ap.add_argument("--min-score", type=float, default=0.8,
                    help="minimum score for promotion (default 0.8)")
    args = ap.parse_args()

    log(f"=== learnings-promote START dry_run={args.dry_run} ===")

    episodes = load_episodes()
    log(f"loaded {len(episodes)} episodes")
    if not episodes:
        log("no episodes, nothing to do")
        return 0

    groups = group_episodes(episodes)
    log(f"grouped into {len(groups)} unique-key bins")

    state = load_state()
    promoted_keys = set(state.get("promoted_keys", []))

    promotions = []
    for key, group in groups.items():
        if key in promoted_keys:
            continue
        scoring = score_group(group)
        if scoring["n_episodes"] < args.min_frequency:
            continue
        if scoring["score"] < args.min_score:
            continue
        zone = classify_zone(group)
        promotions.append({"key": key, "group": group, "scoring": scoring, "zone": zone})

    log(f"qualified for promotion: {len(promotions)}")

    if not promotions:
        log("no new promotions")
        state["last_run"] = datetime.now(timezone.utc).isoformat()
        if not args.dry_run:
            save_state(state)
        return 0

    # Group by zone, append
    by_zone: dict[str, list] = defaultdict(list)
    for p in promotions:
        by_zone[p["zone"]].append(p)

    for zone, items in by_zone.items():
        target = ZONE_TARGETS[zone]
        chunk = ""
        for it in items:
            chunk += render_promotion_entry(it["group"], it["scoring"], zone)

        # RED: always go to DRAFTS, with banner
        if zone == "red":
            banner = ("\n## RED-zone promotion candidates "
                      f"({datetime.now(timezone.utc).strftime('%Y-%m-%d')})\n\n"
                      "The owner must approve manually before applying to "
                      "rules.md / CLAUDE.md / USER.md.\n")
            append_to_file(target, banner + chunk, args.dry_run)
        else:
            append_to_file(target, chunk, args.dry_run)

    if not args.dry_run:
        for p in promotions:
            promoted_keys.add(p["key"])
        state["promoted_keys"] = sorted(promoted_keys)
        state["last_run"] = datetime.now(timezone.utc).isoformat()
        save_state(state)

    log(f"=== learnings-promote DONE promoted={len(promotions)} "
        f"(green={len(by_zone.get('green', []))}, "
        f"yellow={len(by_zone.get('yellow', []))}, "
        f"red={len(by_zone.get('red', []))}) ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
