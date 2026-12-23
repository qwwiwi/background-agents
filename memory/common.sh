# shellcheck shell=bash
# Shared setup of the memory scripts. Layout under $MEMORY_DIR:
#   core/hot/recent.md      HOT: rolling journal, blocks "### YYYY-MM-DD HH:MM [tag]"
#   core/warm/decisions.md  WARM: sections "## YYYY-MM-DD ..." with "- " lines
#   core/MEMORY.md          COLD: the long-term file
# shellcheck source=../lib/config.sh
. "$(dirname "${BASH_SOURCE[0]}")/../lib/config.sh"

MEMORY_DIR="${MEMORY_DIR:-$HOME/.claude/agent-memory}"
HOT="$MEMORY_DIR/core/hot/recent.md"
WARM="$MEMORY_DIR/core/warm/decisions.md"
COLD="$MEMORY_DIR/core/MEMORY.md"
AGENT_NAME="${AGENT_NAME:-Agent}"
# Any command that reads a prompt on stdin and prints the answer. Split on spaces.
MEMORY_LLM_CMD="${MEMORY_LLM_CMD:-claude --model sonnet --print --output-format text}"

# llm_run <timeout_s> <prompt-file> -- runs in a temp directory so no project CLAUDE.md is picked up
llm_run() {
  local -a cmd
  read -r -a cmd <<< "$MEMORY_LLM_CMD"
  (cd "${TMPDIR:-/tmp}" && run_limited "$1" "${cmd[@]}" < "$2" 2>/dev/null)
}

llm_available() {
  command -v "${MEMORY_LLM_CMD%% *}" >/dev/null 2>&1
}

# memory_ingest <dataset> <abstract> <content-file> -- optional push to your search index:
# $MEMORY_INGEST_CMD <jsonl-file> <dataset>. Unset: does nothing. Failure is not fatal.
memory_ingest() {
  [ -n "${MEMORY_INGEST_CMD:-}" ] || return 0
  local jsonl
  jsonl="$(mktemp "${TMPDIR:-/tmp}/memory-ingest.XXXXXX")"
  python3 -I - "$1" "$2" "$3" > "$jsonl" <<'PY'
import hashlib, json, sys
from pathlib import Path
dataset, abstract, path = sys.argv[1:4]
content = Path(path).read_text(encoding="utf-8", errors="replace")
digest = hashlib.sha1(content.encode()).hexdigest()[:12]
print(json.dumps({"uri": f"memory://{dataset}/{digest}", "content": content, "abstract": abstract},
                 ensure_ascii=False))
PY
  "$MEMORY_INGEST_CMD" "$jsonl" "$1" >> "$LOG" 2>&1 || log "ingest failed (non-fatal)"
  rm -f "$jsonl"
}
