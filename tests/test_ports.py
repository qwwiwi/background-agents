"""Offline tests of the ported production scripts: stub commands, temp directories.

No network, no model, no tmux. The environment is built from scratch: HOME is a temp dir and PATH
holds only the system tools, so a real claude, gws or restic on this machine is never found.
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
WAKE = ROOT / "wake/event-wake.sh"
RESOURCE = ROOT / "watchers/resource-gate.sh"
OPS = ROOT / "watchers/personal-ops-watch.sh"
ITEMS = ROOT / "watchers/new-items-watch.sh"
JOURNAL = ROOT / "watchers/journal.sh"
DONECHECK = ROOT / "watchers/donecheck-watch.sh"
ANSWER = ROOT / "watchers/answer-assist-gate.sh"
ROTATE = ROOT / "memory/memory-rotate.sh"
ROTATE_WARM = ROOT / "memory/rotate-warm.sh"
TRIM = ROOT / "memory/trim-hot.sh"
COMPRESS = ROOT / "memory/compress-warm.sh"
REFLECT = ROOT / "memory/reflection-cron.sh"
CAPTURE = ROOT / "learning/capture/learnings-capture-cron.sh"
PROMOTE = ROOT / "learning/learnings-promote.sh"
DIGEST = ROOT / "reports/weekly-digest.sh"
BACKUP = ROOT / "backup/raw-backup-then-free.sh"

NODE = shutil.which("node")


class Base(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name).resolve()
        self.state = self.dir / "state"
        self.memory = self.dir / "memory"
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        (bin_dir / "python3").symlink_to(sys.executable)
        if NODE:
            (bin_dir / "node").symlink_to(NODE)
        self.env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(self.dir),
            "LANG": "C", "TMPDIR": str(self.dir), "WATCH_CONFIG": str(self.dir / "none"),
            "STATE_DIR": str(self.state), "MEMORY_DIR": str(self.memory), "FAKE_DIR": str(self.dir),
            # any accidental HTTP call goes to a closed local port instead of the network
            "http_proxy": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9",
            "no_proxy": "127.0.0.1,localhost",
        }

    def script(self, name: str, body: str) -> Path:
        path = self.dir / name
        path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body)
        path.chmod(0o755)
        return path

    def write(self, rel: str, text: str) -> Path:
        path = self.dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def run_cmd(self, *args: object, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(a) for a in args], env={**self.env, **env}, cwd=self.dir,
                              capture_output=True, encoding="utf-8", timeout=30, check=False)

    def ok(self, *args: object, **env: str) -> str:
        result = self.run_cmd(*args, **env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout


class WakeSignatureTest(Base):
    def test_changed_item_list_is_not_muted_as_repeat(self) -> None:
        tmux = self.script("tmux", 'case "$*" in *display-message*) echo claude ;; *load-buffer*) cat >/dev/null ;; esac\n')
        check = self.script("check", '[ "${1:-}" = "--commit" ] && exit 0\necho "WAKE: same"\ncat "$FAKE_DIR/items"\n')
        prompt = self.write("prompt.txt", "go")
        env = {"TMUX_BIN": str(tmux)}
        for first, second in (("RED a: x", "RED b: x"), ("NEW 1", "NEW 2"), ('{"id":"1"}', '{"id":"2"}'),
                              ("WAKE: other a", "WAKE: other b")):
            with self.subTest(item=first):
                self.write("items", first + "\n")
                self.assertIn(" wake ", self.ok("bash", WAKE, "s", check, prompt, **env))
                self.assertIn("skip-repeat", self.ok("bash", WAKE, "s", check, prompt, **env))
                self.write("items", second + "\n")
                self.assertIn(" wake ", self.ok("bash", WAKE, "s", check, prompt, **env))


class WakePromptTest(Base):
    def test_repo_dir_is_substituted_in_the_task_only(self) -> None:
        check = self.script("check", 'echo "WAKE: x"\necho "ITEM {{REPO_DIR}}"\n')
        prompt = self.write("prompt.txt", "run {{REPO_DIR}}/watchers/journal.sh")
        out = self.ok("bash", WAKE, "p", check, prompt, DRY_RUN="1")
        self.assertIn(f"run {ROOT}/watchers/journal.sh", out)
        self.assertIn("ITEM {{REPO_DIR}}", out)


class ResourceGateTest(Base):
    def fixture(self, free_gb: int = 200, level: int = 1, **extra: Any) -> str:
        data = {
            "platform": "darwin", "now": 1_800_000_000, "ps": "2048 /usr/bin/hog --token=x\n",
            "df": f"Filesystem 1024-blocks Used Available Capacity Mounted\n/dev/d 500000000 1 {free_gb * 1024**2} 1% /\n",
            "swap": "vm.swapusage: total = 2048.00M  used = 100.00M  free = 1948.00M",
            "pressure": f"kern.memorystatus_vm_pressure_level: {level}",
            "candidates_mb": {"npx_cache": 10}, **extra,
        }
        return str(self.write("fixture.json", json.dumps(data)))

    def test_healthy_is_quiet(self) -> None:
        out = self.ok(RESOURCE, RESOURCE_GATE_FIXTURE=self.fixture())
        self.assertIn("quiet: free=200.0GB", out)
        self.assertNotIn("WAKE:", out)

    def test_low_disk_wakes_until_committed_then_cools_down(self) -> None:
        fixture = self.fixture(free_gb=20)
        for _ in range(2):  # not committed -> the wake comes again
            out = self.ok(RESOURCE, RESOURCE_GATE_FIXTURE=fixture)
            self.assertIn("WAKE: RESOURCES severity=high kind=disk_high", out)
        event = json.loads(out.split("EVENT: ")[1])
        self.assertEqual(event["metrics"]["top_rss_mb"], [["hog --token=x"[:40], 2]])
        self.ok(RESOURCE, "--commit")
        self.assertIn("in cooldown: disk_high", self.ok(RESOURCE, RESOURCE_GATE_FIXTURE=fixture))

    def test_pressure_needs_two_runs(self) -> None:
        fixture = self.fixture(level=4)
        self.assertNotIn("WAKE:", self.ok(RESOURCE, RESOURCE_GATE_FIXTURE=fixture))
        self.assertIn("kind=pressure_high", self.ok(RESOURCE, RESOURCE_GATE_FIXTURE=fixture))

    def test_linux_swap_from_meminfo(self) -> None:
        meminfo = "SwapTotal:       16777216 kB\nSwapFree:         8388608 kB\n"
        out = self.ok(RESOURCE, RESOURCE_GATE_FIXTURE=self.fixture(platform="linux", meminfo=meminfo))
        self.assertIn("WAKE: RESOURCES severity=high kind=swap_high", out)
        self.assertIn("pressure=n/a", out)

    def test_broken_probe_is_an_error(self) -> None:
        result = self.run_cmd(RESOURCE, RESOURCE_GATE_FIXTURE=self.fixture(df="nonsense"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("probe failed", result.stdout)


class OpsWatchTest(Base):
    def setUp(self) -> None:
        super().setUp()
        secret = "sk-" + "a" * 30
        chats = self.script("chats", f"""case "$1" in
  list) echo "-100500 | active | Client A"; echo "-100600 | closed | Old" ;;
  read) echo "12.01 09:00 | 999 | когда созвон? {secret}"; echo "12.01 09:05 | 111 | отвечу" ;;
esac
""")
        events = {"items": [{"summary": "Call @client_a", "description": "Чат: «A» (-100500)",
                             "start": {"dateTime": "2026-01-12T15:00:00+03:00"},
                             "end": {"dateTime": "2026-01-12T16:00:00+03:00"}}]}
        calendar = self.script("calendar", f"cat <<'EOF'\n{json.dumps(events, ensure_ascii=False)}\nEOF\n")
        dm = self.script("dm", '[ "$1" = "client_a" ] || exit 1\necho "11.01 20:00 | Anna | ок"\n')
        llm = self.write("llm.json", json.dumps({"issues": [
            {"id": "unanswered-a", "severity": "high", "what": "вопрос без ответа", "suggest": "ответить"}]}))
        self.env.update({
            "OPS_WATCH_CHATS_CMD": str(chats), "OPS_WATCH_CALENDAR_CMD": str(calendar),
            "OPS_WATCH_DM_CMD": str(dm), "OPS_WATCH_FAKE_LLM": str(llm),
            "OPS_WATCH_NOW": "2026-01-12T12:00:00+03:00", "OPS_WATCH_OWNER_IDS": "111",
            "OPS_WATCH_DUMP_DIGEST": str(self.dir / "digest.txt"),
        })

    def test_wake_commit_dedup(self) -> None:
        self.assertIn("WAKE: personal-ops-watch 1 new issue(s): unanswered-a", self.ok(OPS))
        self.assertIn("WAKE:", self.ok(OPS))  # skipped injection -> again, without a second LLM call
        costs = self.state / "logs/personal-ops-watch.cost.log"
        self.assertEqual(len(costs.read_text().splitlines()), 1)
        self.ok(OPS, "--commit")
        self.assertIn("nothing new", self.ok(OPS))

    def test_digest_has_roles_sources_and_no_secrets(self) -> None:
        self.ok(OPS)
        digest = (self.dir / "digest.txt").read_text()
        self.assertIn("client 999 | когда созвон? [redacted]", digest)
        self.assertIn("Owner (owner) | отвечу", digest)
        self.assertIn("chat:-100500", digest)
        self.assertIn("### DM client_a", digest)
        self.assertNotIn("Old", digest)

    def test_calendar_covers_two_weeks_but_dms_only_for_the_next_48h(self) -> None:
        events = {"items": [{"summary": f"Call @{user}", "start": {"dateTime": f"{day}T15:00:00+03:00"},
                             "end": {"dateTime": f"{day}T16:00:00+03:00"}}
                            for user, day in (("client_a", "2026-01-13"), ("client_b", "2026-01-17"))]}
        calendar = self.script("calendar", 'echo "$2" > "$FAKE_DIR/calendar.to"\n'
                               f"cat <<'EOF'\n{json.dumps(events)}\nEOF\n")
        dm = self.script("dm", 'echo "$1" >> "$FAKE_DIR/dm.calls"\necho "11.01 20:00 | Anna | ок"\n')
        self.ok(OPS, OPS_WATCH_CALENDAR_CMD=str(calendar), OPS_WATCH_DM_CMD=str(dm))
        self.assertEqual((self.dir / "calendar.to").read_text().strip(), "2026-01-26T12:00:00+03:00")
        self.assertIn("Call @client_b", (self.dir / "digest.txt").read_text())
        self.assertEqual((self.dir / "dm.calls").read_text().split(), ["client_a"])

    def digest_with(self, calendar_body: str) -> str:
        calendar = self.script("calendar", calendar_body)
        self.ok(OPS, OPS_WATCH_CALENDAR_CMD=str(calendar))
        return (self.dir / "digest.txt").read_text()

    def test_digest_states_the_exact_calendar_window(self) -> None:
        window = "window: 2026-01-12T12:00:00+03:00 .. 2026-01-26T12:00:00+03:00"
        self.assertIn(f"{window} | fully loaded", self.digest_with("echo '{\"items\": []}'\n"))
        cut = self.digest_with("echo '{\"items\": [], \"nextPageToken\": \"x\"}'\n")
        self.assertIn(f"{window} | TRUNCATED", cut)
        for body in ("exit 1\n", "echo '{\"error\": \"denied\"}'\n"):
            with self.subTest(body=body):
                self.assertIn(f"{window} | NOT LOADED", self.digest_with(body))

    def test_calendar_cut_by_the_digest_limit_is_marked_truncated(self) -> None:
        events = {"items": [{"summary": f"Call {n} " + "x" * 150, "description": "y" * 400,
                             "start": {"dateTime": "2026-01-13T15:00:00+03:00"},
                             "end": {"dateTime": "2026-01-13T16:00:00+03:00"}} for n in range(60)]}
        digest = self.digest_with(f"cat <<'EOF'\n{json.dumps(events)}\nEOF\n")
        self.assertIn("[digest truncated]", digest)
        self.assertIn("| TRUNCATED", digest)
        self.assertNotIn("fully loaded", digest)

    def test_moving_window_does_not_pay_for_the_model_again(self) -> None:
        self.ok(OPS)
        self.assertIn("LLM skipped", self.ok(OPS, OPS_WATCH_NOW="2026-01-12T13:00:00+03:00"))

    def test_quiet_hours_and_dry_run_make_no_call(self) -> None:
        self.assertIn("quiet hours", self.ok(OPS, OPS_WATCH_NOW="2026-01-12T03:00:00+03:00"))
        out = self.ok(OPS, DRY_RUN="1", OPS_WATCH_FAKE_LLM="", OPENROUTER_MODEL="a/b",
                      OPS_WATCH_KEY_FILE=str(self.write("key", "k")))
        self.assertIn("DRY_RUN, LLM skipped", out)
        self.assertNotIn("WAKE:", out)

    def test_quiet_hours_across_midnight(self) -> None:
        for hour, quiet in (("23", True), ("03", True), ("12", False)):
            out = self.ok(OPS, OPS_WATCH_QUIET_HOURS="23-8", OPS_WATCH_NOW=f"2026-01-12T{hour}:30:00+03:00")
            self.assertEqual("quiet hours" in out, quiet, hour)

    def test_budget_alert_once(self) -> None:
        env = {"OPS_WATCH_MONTHLY_CAP_USD": "0"}
        self.assertIn("monthly LLM budget reached", self.ok(OPS, **env))
        self.ok(OPS, "--commit")
        self.assertNotIn("WAKE:", self.ok(OPS, **env))

    def test_all_sources_down_alerts_once(self) -> None:
        env = {"OPS_WATCH_CHATS_CMD": "", "OPS_WATCH_CALENDAR_CMD": "/bin/false"}
        self.assertIn("WAKE: ALERT", self.ok(OPS, **env))
        self.ok(OPS, "--commit")
        self.assertIn("already alerted", self.ok(OPS, **env))


class NewItemsTest(Base):
    def setUp(self) -> None:
        super().setUp()
        cmd = self.script("items", """state="$2"
[ -f "$FAKE_DIR/broken" ] && { echo "api down" >&2; exit 3; }
touch "$state"
while read -r id; do
  grep -qx "$id" "$state" && continue
  echo "$id" >> "$state"
  echo "{\\"id\\": \\"$id\\", \\"action\\": \\"analyse\\"}"
done < "$FAKE_DIR/source"
""")
        self.write("source", "rec-1\n")
        self.env["NEW_ITEMS_CMD"] = str(cmd)

    def test_item_is_announced_until_committed(self) -> None:
        for _ in range(2):
            out = self.ok(ITEMS)
            self.assertIn("WAKE: new-items: 1 new item(s)", out)
        self.ok(ITEMS, "--commit")
        self.assertIn("quiet", self.ok(ITEMS))
        journal = (self.state / "journal.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(journal[0])["subject"], "rec-1")

    def test_failed_source_is_an_error_and_keeps_state(self) -> None:
        self.ok(ITEMS)
        self.ok(ITEMS, "--commit")
        before = (self.state / "new-items/seen.json").read_text()
        self.write("broken", "")
        self.assertEqual(self.run_cmd(ITEMS).returncode, 1)
        self.assertEqual((self.state / "new-items/seen.json").read_text(), before)

    def storage(self) -> dict[str, str]:
        """Storage command that reports the percent written into the "percent" file."""
        storage = self.script("storage", 'printf \'{"used_gb": 7, "total_gb": 10, "percent": %s}\\n\' '
                                         '"$(cat "$FAKE_DIR/percent")"\n')
        self.write("percent", "65")
        return {"NEW_ITEMS_STORAGE_CMD": str(storage)}

    def age(self, hours: int) -> None:
        stamp = self.state / "new-items/storage-wake.ts"
        fields = stamp.read_text().split()
        stamp.write_text(" ".join([str(int(time.time()) - hours * 3600), *fields[1:]]) + "\n")

    def wakes(self, env: dict[str, str]) -> bool:
        woke = "WAKE:" in self.ok(ITEMS, **env)
        if woke:
            self.ok(ITEMS, "--commit")
        return woke

    def test_storage_commit_does_not_confirm_a_partial_list_of_a_failed_source(self) -> None:
        env = self.storage()
        self.ok(ITEMS)
        self.ok(ITEMS, "--commit")
        before = (self.state / "new-items/seen.json").read_text()
        cmd = self.script("partial", 'echo rec-partial >> "$2"\nexit 3\n')
        result = self.run_cmd(ITEMS, NEW_ITEMS_CMD=str(cmd), **env)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("WAKE: new-items: storage", result.stdout)
        self.ok(ITEMS, "--commit")
        self.assertEqual((self.state / "new-items/seen.json").read_text(), before)
        self.assertTrue((self.state / "new-items/storage-wake.ts").exists())

    def test_items_of_a_failed_source_are_announced_but_the_run_fails(self) -> None:
        cmd = self.script("partial", 'echo rec-2 >> "$2"\necho \'{"id": "rec-2"}\'\nexit 3\n')
        result = self.run_cmd(ITEMS, NEW_ITEMS_CMD=str(cmd))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("WAKE: new-items: 1 new item(s)", result.stdout)
        self.ok(ITEMS, "--commit")
        self.assertFalse((self.state / "new-items/seen.json").exists())

    def test_storage_signal_survives_a_long_list_of_items(self) -> None:
        env = self.storage()
        self.write("source", "".join(f"rec-{n}\n" for n in range(200)))
        tmux = self.script("tmux", 'case "$*" in *display-message*) echo claude ;; '
                                   '*load-buffer*) cat > "$FAKE_DIR/pasted" ;; esac\n')
        prompt = self.write("prompt.txt", "go")
        self.ok("bash", WAKE, "n", ITEMS, prompt, TMUX_BIN=str(tmux), **env)
        pasted = (self.dir / "pasted").read_text(encoding="utf-8")
        self.assertIn("WAKE: new-items: storage 65.0%", pasted)
        self.assertIn("WAKE: new-items: 200 new item(s)", pasted)
        self.assertTrue((self.state / "new-items/storage-wake.ts").exists())

    def test_escalation_happens_once_per_open_question(self) -> None:
        self.write("source", "")
        env = self.storage()
        self.assertTrue(self.wakes(env))
        self.ok(JOURNAL, "asked_owner", "storage 2026-01-12")
        self.write("percent", "72")
        self.assertIn("WAKE:", self.ok(ITEMS, **env))
        self.assertTrue(self.wakes(env), "a skipped escalation is retried")
        self.write("percent", "65")
        self.age(73)
        self.assertTrue(self.wakes(env), "the usual reminder")
        self.write("percent", "72")
        self.assertFalse(self.wakes(env), "70% was already announced for this question")

        self.ok(JOURNAL, "storage_cleaned", "storage 2026-01-13")
        self.write("percent", "65")
        self.age(7)
        self.assertTrue(self.wakes(env))
        self.ok(JOURNAL, "asked_owner", "storage 2026-01-14")
        self.write("percent", "72")
        self.assertTrue(self.wakes(env), "a new question escalates again")

    def test_only_cleanup_closes_the_storage_question(self) -> None:
        self.write("source", "")
        env = self.storage()
        self.assertTrue(self.wakes(env))
        self.ok(JOURNAL, "asked_owner", "storage-migration 2026-01-12")
        self.age(7)
        self.assertTrue(self.wakes(env), "another subject does not open the storage question")
        self.ok(JOURNAL, "asked_owner", "storage 2026-01-12")
        self.ok(JOURNAL, "backup_done", "storage 2026-01-12")
        self.ok(JOURNAL, "storage_cleaned", "storage-migration 2026-01-12")
        self.age(71)
        self.assertFalse(self.wakes(env), "a backup is not a cleanup: the question stays open")

    def test_storage_wake_repeats_only_after_interval(self) -> None:
        storage = self.script("storage", 'echo \'{"used_gb": 7, "total_gb": 10, "percent": 70}\'\n')
        self.write("source", "")
        env = {"NEW_ITEMS_STORAGE_CMD": str(storage)}
        self.assertIn("storage 70.0%", self.ok(ITEMS, **env))
        self.ok(ITEMS, "--commit")
        self.assertNotIn("WAKE:", self.ok(ITEMS, **env))

    def test_asked_owner_is_reminded_after_72h_and_once_at_70_percent(self) -> None:
        self.write("source", "")
        storage = self.script("storage", 'printf \'{"used_gb": 7, "total_gb": 10, "percent": %s}\\n\' '
                                         '"$(cat "$FAKE_DIR/percent")"\n')
        env = {"NEW_ITEMS_STORAGE_CMD": str(storage)}
        stamp = self.state / "new-items/storage-wake.ts"

        def age(hours: int) -> None:
            fields = stamp.read_text().split()
            stamp.write_text(" ".join([str(int(time.time()) - hours * 3600), *fields[1:]]) + "\n")

        def wakes() -> bool:
            woke = "WAKE:" in self.ok(ITEMS, **env)
            if woke:
                self.ok(ITEMS, "--commit")
            return woke

        self.write("percent", "65")
        self.assertTrue(wakes())
        self.ok(JOURNAL, "asked_owner", "storage 2026-01-12")
        age(71)
        self.assertFalse(wakes(), "the question is open: no reminder before 72h")
        age(73)
        self.assertTrue(wakes())
        self.write("percent", "72")
        self.assertTrue(wakes(), "first crossing of 70% is announced at once")
        self.assertFalse(wakes())
        age(71)
        self.assertFalse(wakes())
        self.ok(JOURNAL, "storage_cleaned", "storage 2026-01-16")
        age(7)
        self.assertTrue(wakes(), "the question is closed: back to the usual interval")

    def test_journal_rejects_unknown_event(self) -> None:
        self.assertEqual(self.run_cmd(JOURNAL, "did_stuff", "x").returncode, 2)
        self.ok(JOURNAL, "job_done", "x", "note")


class DonecheckTest(Base):
    def setUp(self) -> None:
        super().setUp()
        cmd = self.script("sweep", """echo "$*" >> "$FAKE_DIR/sweep.calls"
case "$(cat "$FAKE_DIR/mode")" in
  red) echo "WAKE: done-check: 1 open"; echo "RED a: no summary" ;;
  crash) echo "boom" >&2; exit 1 ;;
  hang) sleep 30 ;;
esac
""")
        self.env.update({"DONECHECK_CMD": str(cmd), "DONECHECK_DIR": str(self.dir)})

    def test_report_passes_through_and_commit_reaches_the_sweep(self) -> None:
        self.write("mode", "red")
        self.assertIn("RED a: no summary", self.ok(DONECHECK))
        self.ok(DONECHECK, "--commit")
        self.assertIn("--commit", (self.dir / "sweep.calls").read_text())

    def test_failure_is_quiet_once_then_wakes(self) -> None:
        self.write("mode", "crash")
        self.assertIn("quiet:", self.ok(DONECHECK))
        self.assertIn("WAKE: done-check: обход падает 2 раза", self.ok(DONECHECK))
        self.assertIn("quiet:", self.ok(DONECHECK))

    def test_hung_sweep_is_killed(self) -> None:
        self.write("mode", "hang")
        started = time.monotonic()
        out = self.ok(DONECHECK, DONECHECK_BUDGET_S="1", DONECHECK_KILL_MARGIN_S="1")
        self.assertIn("таймаут", out)
        self.assertLess(time.monotonic() - started, 15)


class AnswerAssistTest(Base):
    NOW = "2026-01-12T12:15:00+00:00"

    def setUp(self) -> None:
        super().setUp()
        config = self.write("chats.json", (ROOT / "watchers/answer-assist-chats.example.json").read_text())
        self.env.update({"ANSWER_ASSIST_CONFIG": str(config), "ANSWER_ASSIST_NOW": self.NOW,
                         "GATE_FORCE_WINDOW": "1"})

    def msg(self, msg_id: int, sender: int, minute: int, text: str = "", **extra: Any) -> dict[str, Any]:
        return {"id": msg_id, "sender_id": sender, "date": f"2026-01-12T12:{minute:02d}:00+00:00",
                "text": text, "has_media": False, "media_kind": None, "sender": "s", **extra}

    def chat(self, *more: dict[str, Any]) -> None:
        messages = [
            self.msg(10, 999, 0, "Какую схему выбрать?"),
            self.msg(11, 111111111, 1, has_media=True, media_kind="voice", duration=40, reply_to=10),
            self.msg(12, 222222222, 2, "Ставьте агента на сервер", reply_to=11),
            *more,
        ]
        path = self.write("api.json", json.dumps({"chats": {"1000000001": messages}}, ensure_ascii=False))
        self.env["ANSWER_ASSIST_FIXTURE"] = str(path)

    def test_answer_without_supplement_wakes_until_committed(self) -> None:
        self.chat()
        out = self.ok(ANSWER)
        self.assertIn("WAKE: ANSWER-ASSIST 1", out)
        self.assertIn("owner said: Ставьте агента на сервер", out)
        self.assertIn("WAKE:", self.ok(ANSWER))
        self.ok(ANSWER, "--commit")
        self.assertIn("quiet:", self.ok(ANSWER))

    def test_supplement_or_sent_record_keeps_quiet(self) -> None:
        self.chat(self.msg(13, 111111111, 3, has_media=True, media_kind="photo", reply_to=10))
        self.assertIn("supplement already sent", self.ok(ANSWER))
        self.chat(self.msg(14, 111111111, 4, "x" * 250, reply_to=10))
        self.ok(ANSWER, "--sent", "1000000001", "14")
        self.assertIn("supplement already sent", self.ok(ANSWER))

    def test_api_down_is_quiet(self) -> None:
        out = self.ok(ANSWER, ANSWER_ASSIST_FIXTURE="", ANSWER_ASSIST_API_URL="http://127.0.0.1:9")
        self.assertIn("quiet: api unreachable", out)


class MemoryTest(Base):
    def llm(self, body: str = 'printf -- "- one\\n- two\\n- three\\n"\n') -> str:
        return str(self.script("llm", 'cat > "$FAKE_DIR/llm.prompt"\n' + body))

    def test_rotate_keeps_both_snapshots_of_one_month(self) -> None:
        cold = self.write("memory/core/MEMORY.md", "")
        for mark in ("first", "second"):
            cold.write_text("h1\nh2\nh3\nh4\nh5\n" + f"{mark}\n" + "x" * 6000)
            self.ok(ROTATE)
        archive = next((self.memory / "core/archive").glob("*.md")).read_text()
        self.assertIn("first", archive)
        self.assertIn("second", archive)
        self.assertEqual(cold.read_text(), "h1\nh2\nh3\nh4\nh5\n")

    def test_rotate_warm_moves_only_old_sections(self) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        warm = self.write("memory/core/warm/decisions.md", f"# W\n\n## 2020-01-01\n- old\n\n## {today}\n- new\n")
        self.ok(ROTATE_WARM)
        self.assertNotIn("old", warm.read_text())
        self.assertIn("- new", warm.read_text())
        self.assertIn("- old", (self.memory / "core/MEMORY.md").read_text())

    def hot(self) -> Path:
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        return self.write("memory/core/hot/recent.md",
                          f"# Hot\n\n### 2020-01-01 10:00 [tg]\n**Bot:** старое дело\n\n### {now} [tg]\n"
                          + "**Bot:** свежее дело " + "подробности " * 60 + "\n")

    def test_trim_hot_with_model_and_fallback(self) -> None:
        for command, expected in ((self.llm(), "- one"), ("no-such-model", "- 2020-01-01 10:00: старое дело")):
            with self.subTest(command=command):
                hot = self.hot()
                self.ok(TRIM, MEMORY_LLM_CMD=command, MEMORY_HOT_MIN_BYTES="0", AGENT_NAME="Bot")
                self.assertIn(expected, (self.memory / "core/warm/decisions.md").read_text())
                self.assertNotIn("старое", hot.read_text())
                self.assertIn("свежее", hot.read_text())

    def test_compress_warm_keeps_hand_written_sections(self) -> None:
        lines = "".join(f"- fact {n}\n" for n in range(60))
        warm = self.write("memory/core/warm/decisions.md",
                          f"# W\n\n## Rules\n- by hand\n\n## 2026-01-01 (auto-compressed from HOT)\n{lines}")
        ingest = self.script("ingest", 'cat "$1" >> "$FAKE_DIR/ingested"\n')
        self.ok(COMPRESS, MEMORY_LLM_CMD=self.llm(), MEMORY_INGEST_CMD=str(ingest))
        text = warm.read_text()
        self.assertIn("- by hand", text)
        self.assertIn("- three", text)
        self.assertNotIn("fact 7", text)
        self.assertIn("memory://decisions/", (self.dir / "ingested").read_text())

    def test_reflection_writes_a_file_and_dry_run_calls_nothing(self) -> None:
        self.hot()
        command = self.llm('echo "## Что делал"\n')
        self.ok(REFLECT, MEMORY_LLM_CMD=command, DRY_RUN="1")
        self.assertFalse((self.dir / "llm.prompt").exists())
        self.ok(REFLECT, MEMORY_LLM_CMD=command)
        self.assertIn("## Что делал", (self.memory / "core/reflections.md").read_text())
        self.assertNotIn("старое", (self.dir / "llm.prompt").read_text())


@unittest.skipUnless(NODE, "node is not installed")
class CaptureTest(Base):
    def setUp(self) -> None:
        super().setUp()
        secret = "sk-" + "b" * 40
        self.log = self.write("chat.log", "".join([
            "2026-01-12 10:00:00 [agent] replied chat=1 text\n",
            f"2026-01-12 10:01:00 [agent] msg user=111 src=own_text: никогда не пиши так, ключ {secret}\n",
            "2026-01-12 10:02:00 [agent] msg user=1110 src=own_text: всегда делай как я, чужой\n",
            "2026-01-12 10:03:00 [agent] [Voice/audio transcript]: всегда шли голосом\n",
        ]))
        self.env.update({"CAPTURE_LOG": str(self.log), "CAPTURE_OWNER_ID": "111"})
        self.episodes = self.memory / "core/learnings/episodes.jsonl"

    def test_only_the_owner_without_secrets_and_only_once(self) -> None:
        self.ok(CAPTURE)
        self.ok(CAPTURE)
        rows = [json.loads(line) for line in self.episodes.read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertIn("никогда не пиши так", rows[0]["rule"])
        self.assertIn("[REDACTED:", rows[0]["rule"])
        self.assertNotIn("bbbbbbbbbb", self.episodes.read_text())

    def test_dry_run_variable_writes_nothing(self) -> None:
        self.ok(CAPTURE, DRY_RUN="1")
        self.assertFalse(self.episodes.exists() and self.episodes.read_text())

    def test_voice_only_when_switched_on(self) -> None:
        self.ok(CAPTURE, CAPTURE_VOICE="1")
        self.assertIn("шли голосом", self.episodes.read_text())

    def test_missing_settings_are_an_error(self) -> None:
        self.assertEqual(self.run_cmd(CAPTURE, CAPTURE_OWNER_ID="").returncode, 2)


class PromoteTest(Base):
    def episodes(self, rule: str) -> None:
        ts = datetime.now(timezone.utc).isoformat()
        rows = "".join(json.dumps({"ts": ts, "rule": rule, "error": rule}, ensure_ascii=False) + "\n"
                       for _ in range(3))
        self.write("memory/core/learnings/episodes.jsonl", rows)

    def test_repeated_rule_is_promoted_once(self) -> None:
        self.episodes("всегда проверяй тесты перед ответом")
        self.ok(PROMOTE, "--dry-run")
        self.assertFalse((self.memory / "core/LEARNINGS.md").exists())
        self.ok(PROMOTE)
        self.ok(PROMOTE)
        self.assertEqual((self.memory / "core/LEARNINGS.md").read_text().count("**Rule:**"), 1)

    def test_dangerous_rule_goes_to_drafts(self) -> None:
        self.episodes("never print the password into the chat")
        self.ok(PROMOTE)
        self.assertIn("owner must approve", (self.memory / "core/promotion-drafts.md").read_text())
        self.assertFalse((self.memory / "core/LEARNINGS.md").exists())


class DigestTest(Base):
    def setUp(self) -> None:
        super().setUp()
        now = datetime.now(timezone.utc)
        new, old = (t.strftime("%Y-%m-%dT%H:%M:%SZ") for t in (now, now - timedelta(days=30)))
        self.write("state/logs/trim-hot.log", f"{old} === trim-hot START ===\n{new} === trim-hot START ===\n"
                                              f"{new} ALERT [disk] <full> error\n")
        self.env["DIGEST_JOBS"] = "trim-hot memory-rotate"

    def test_counts_only_the_last_week(self) -> None:
        out = self.ok(DIGEST)
        self.assertRegex(out, r"trim-hot +1 runs, 1 errors")
        self.assertRegex(out, r"memory-rotate +0 runs, 0 errors")
        self.assertIn("1 disk", out)

    @unittest.skipUnless(NODE, "node is not installed")
    def test_successful_capture_run_is_counted_without_errors(self) -> None:
        log = self.write("chat.log", "2026-01-12 10:01:00 [agent] msg user=1 src=own_text: всегда так\n")
        self.ok(CAPTURE, CAPTURE_LOG=str(log), CAPTURE_OWNER_ID="1")
        self.assertRegex(self.ok(DIGEST, DIGEST_JOBS="learnings-capture"),
                         r"learnings-capture +1 runs, 0 errors")

    def test_token_never_in_arguments(self) -> None:
        self.script("bin/curl", 'echo "$*" > "$FAKE_DIR/curl.args"\ncat > "$FAKE_DIR/curl.stdin"\necho 200\n')
        token = self.write("token", "123:FAKE\n")
        self.ok(DIGEST, DIGEST_BOT_TOKEN_FILE=str(token), DIGEST_CHAT_ID="42")
        self.assertNotIn("FAKE", (self.dir / "curl.args").read_text())
        self.assertIn("bot123:FAKE/sendMessage", (self.dir / "curl.stdin").read_text())


class BackupTest(Base):
    def setUp(self) -> None:
        super().setUp()
        self.src = self.dir / "raw"
        self.saved = self.write("raw/saved.bin", "x" * 12)
        self.changed = self.write("raw/changed.bin", "y" * 12)
        self.fresh = self.write("raw/fresh.bin", "z" * 12)
        listing = [{"type": "file", "path": str(self.saved), "size": 12},
                   {"type": "file", "path": str(self.changed), "size": 123}]
        self.write("ls.jsonl", "".join(json.dumps(row) + "\n" for row in listing))
        self.script("bin/restic", """echo "$1" >> "$FAKE_DIR/restic.calls"
case "$1" in
  snapshots) echo '[{"id": "abc"}]' ;;
  ls) cat "$FAKE_DIR/ls.jsonl" ;;
  check) [ ! -f "$FAKE_DIR/bad" ] ;;
esac
""")
        self.env.update({"BACKUP_SRC": str(self.src), "BACKUP_MIN_SIZE": "+0c",
                         "BACKUP_ENV_FILE": str(self.write("restic.env", "RESTIC_REPOSITORY=none\n"))})

    def left(self) -> list[str]:
        return sorted(p.name for p in self.src.iterdir())

    def test_dry_run_deletes_and_uploads_nothing(self) -> None:
        self.ok(BACKUP, DRY_RUN="1")
        self.assertEqual(len(self.left()), 3)
        self.assertFalse((self.dir / "restic.calls").exists())

    def test_only_exactly_verified_files_are_deleted(self) -> None:
        self.ok(BACKUP)
        self.assertEqual(self.left(), ["changed.bin", "fresh.bin"])

    def test_failed_check_deletes_nothing(self) -> None:
        self.write("bad", "")
        self.assertNotEqual(self.run_cmd(BACKUP).returncode, 0)
        self.assertEqual(len(self.left()), 3)


class ReadmeTest(unittest.TestCase):
    def test_switched_off_jobs_are_marked_in_the_table(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for script in (ROTATE, REFLECT, DIGEST):
            name = script.relative_to(ROOT).as_posix()
            with self.subTest(script=name):
                rows = [line for line in readme.splitlines() if line.startswith(f"| `{name}`")]
                self.assertEqual(len(rows), 1)
                self.assertIn("мы отключили", rows[0])


class ScheduleTest(unittest.TestCase):
    def test_every_schedule_points_to_executable_files(self) -> None:
        plists = sorted((ROOT / "schedule/launchd").glob("*.plist"))
        self.assertEqual(len(plists), 13)
        for path in plists:
            args = plistlib.loads(path.read_bytes())["ProgramArguments"]
            name = path.stem.removeprefix("com.example.")
            service = (ROOT / f"schedule/systemd/{name}.service").read_text()
            self.assertIn("ExecStart=" + " ".join(args), service)
            self.assertTrue((ROOT / f"schedule/systemd/{name}.timer").is_file())
            self.assertIn(" ".join(args), (ROOT / "schedule/crontab.jobs.example").read_text())
            for arg in args:
                if arg.startswith("{{REPO_DIR}}/"):
                    target = ROOT / arg.removeprefix("{{REPO_DIR}}/")
                    self.assertTrue(target.is_file(), arg)
                    if target.suffix == ".sh":
                        self.assertTrue(os.access(target, os.X_OK), arg)


if __name__ == "__main__":
    unittest.main()
