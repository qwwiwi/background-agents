"""Detection core of answer-assist-gate.sh.

The owner answered a student (or a client) in a group chat by voice or a long text; the agent is
woken to add a supplement: a scheme, an explanation or a link.

Reads the watched chats through a chat HTTP API (GET only) that you provide, and reports owner
answers that still have no supplement. Output follows the event-wake.sh convention: report lines,
then either `quiet: ...` or `WAKE: ...` plus case blocks.

API contract:
    GET /chats/{chat_id}/messages?format=json&page_size=N&before_id=M
        {"messages": [{"id", "date" (ISO), "out", "sender_id", "text", "has_media", "media_kind"}],
         "next_before_id": int | null}, newest first
    GET /chats/{chat_id}/messages/{msg_id}
        {"success": true, "data": {the fields above plus "reply_to", "sender", "duration"}}
`media_kind` is "voice", "photo", "document" and so on. A transcript of a voice message is a reply
to it from one of `transcriber_ids`.

Tests: ANSWER_ASSIST_FIXTURE (JSON file instead of the API), ANSWER_ASSIST_NOW (ISO time),
ANSWER_ASSIST_API_URL, GATE_FORCE_WINDOW=1 (ignore the night window).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

TZ_NAME = os.environ.get("ANSWER_ASSIST_TZ") or "Europe/Moscow"
try:
    from zoneinfo import ZoneInfo

    TZ: Any = ZoneInfo(TZ_NAME)
except Exception:  # tzdata missing: only the default zone has an exact fixed offset
    if TZ_NAME != "Europe/Moscow":
        raise
    TZ = timezone(timedelta(hours=3), "MSK")

log = logging.getLogger("answer-assist-gate")

API_URL = "http://127.0.0.1:8080"
HTTP_TIMEOUT_S = 10
# event-wake.sh cuts report lines at 400 and the whole report at 6000 characters. Lines and the report
# are sized in UTF-8 bytes (a Cyrillic letter is 2), which also holds for callers that count bytes.
LINE_BYTES = 380
REPORT_BYTES = 5600
# Media kinds that are never a scheme/file supplement.
NON_SUPPLEMENT_KINDS = {"voice", "video_note", "audio", "sticker", "gif"}
# Seen keys older than this are dropped from the state (answers older than max_age never wake).
SEEN_TTL = timedelta(days=3)
# What the caller keeps of the report: 6000 bytes in total (REPORT_BYTES leaves a margin).
CALLER_BYTES = 6000
# The student's question may take this share (1/N) of the first case's budget; every rendered owner
# answer gets at least ANSWER_MIN_BYTES (its id line, the start of the text and a pointer).
QUESTION_SHARE = 4
ANSWER_MIN_BYTES = 900
MAX_NOTES = 8


class ApiError(Exception):
    """The api did not answer or answered with an error."""


@dataclass
class Msg:
    """One Telegram message as the gate needs it."""

    id: int
    date: datetime
    sender_id: Optional[int]
    text: str
    has_media: bool
    media_kind: Optional[str]
    out: bool = False
    reply_to: Optional[int] = None
    sender: str = ""
    duration: Optional[int] = None
    detailed: bool = False


@dataclass
class Config:
    """Gate settings from the chats config file."""

    chats: List[Tuple[str, str]]
    owner_ids: Set[int]
    supplement_sender_ids: Set[int]
    transcriber_ids: Set[int]
    team_ids: Set[int]
    team_names: Set[str]
    opt_out_markers: List[str]
    min_text_chars: int = 200
    min_voice_s: int = 20
    min_age_min: int = 3
    max_age_min: int = 180
    max_cases_per_wake: int = 3
    photo_lookback_min: int = 15
    quiet_hours: Tuple[int, int] = (1, 8)
    page_size: int = 100
    max_pages: int = 3

    @classmethod
    def load(cls, path: Path) -> "Config":
        """Reads the config file.

        Args:
            path: the chats config file.

        Returns:
            The parsed config.
        """
        raw = json.loads(path.read_text(encoding="utf-8"))
        ints = lambda key: {int(x) for x in raw.get(key, [])}  # noqa: E731
        return cls(
            chats=[(str(c["id"]), str(c.get("title", ""))) for c in raw["chats"]],
            owner_ids=ints("owner_ids"),
            supplement_sender_ids=ints("supplement_sender_ids"),
            transcriber_ids=ints("transcriber_ids"),
            team_ids=ints("team_ids"),
            team_names={str(x) for x in raw.get("team_names", [])},
            opt_out_markers=[str(x).lower() for x in raw.get("opt_out_markers", [])],
            min_text_chars=int(raw.get("min_text_chars", 200)),
            min_voice_s=int(raw.get("min_voice_s", 20)),
            min_age_min=int(raw.get("min_age_min", 3)),
            max_age_min=int(raw.get("max_age_min", 180)),
            max_cases_per_wake=int(raw.get("max_cases_per_wake", 3)),
            photo_lookback_min=int(raw.get("photo_lookback_min", 15)),
            quiet_hours=tuple(raw.get("quiet_hours", [1, 8]))[:2],  # type: ignore[arg-type]
            page_size=int(raw.get("page_size", 100)),
            max_pages=int(raw.get("max_pages", 3)),
        )


def parse_date(value: str) -> datetime:
    """Parses a api ISO date into an aware datetime."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def msg_from(raw: Dict[str, Any], detailed: bool) -> Msg:
    """Builds a Msg from a api list item or a single-message payload."""
    sender_id = raw.get("sender_id")
    reply_to = raw.get("reply_to")
    duration = raw.get("duration")
    return Msg(
        id=int(raw["id"]),
        date=parse_date(str(raw["date"])),
        sender_id=int(sender_id) if isinstance(sender_id, int) else None,
        text=str(raw.get("text") or ""),
        has_media=bool(raw.get("has_media")),
        media_kind=raw.get("media_kind") if isinstance(raw.get("media_kind"), str) else None,
        out=bool(raw.get("out")),
        reply_to=int(reply_to) if isinstance(reply_to, int) else None,
        sender=str(raw.get("sender") or ""),
        duration=int(duration) if isinstance(duration, (int, float)) else None,
        detailed=detailed,
    )


class HttpApi:
    """Read-only client of the chat API: GET requests only."""

    def __init__(self, base: str = API_URL) -> None:
        self.base = base.rstrip("/")

    def _get(self, path: str, query: Optional[Dict[str, str]] = None, missing_ok: bool = False) -> Any:
        url = self.base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # A deleted message is not an API outage (some APIs answer it 200 with "success": false).
            if missing_ok and exc.code == 404:
                return None
            raise ApiError(f"GET {path}: HTTP {exc.code}") from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise ApiError(f"GET {path}: {exc}") from exc

    def list_page(self, chat_id: str, before_id: Optional[int], page_size: int) -> Dict[str, Any]:
        """One structured page, ids descending (newest first)."""
        query = {"format": "json", "page_size": str(page_size)}
        if before_id is not None:
            query["before_id"] = str(before_id)
        data = self._get(f"/chats/{chat_id}/messages", query)
        if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
            raise ApiError(f"chat {chat_id}: unexpected page {str(data)[:120]}")
        return data

    def message(self, chat_id: str, msg_id: int) -> Optional[Dict[str, Any]]:
        """Single message with reply_to, sender name and duration; None if absent."""
        data = self._get(f"/chats/{chat_id}/messages/{msg_id}", missing_ok=True)
        if not isinstance(data, dict) or not data.get("success"):
            return None
        inner = data.get("data")
        if isinstance(inner, str):
            try:
                inner = json.loads(inner)
            except ValueError:
                return None
        return inner if isinstance(inner, dict) and "id" in inner else None


class FixtureApi:
    """Api stub for tests: {"down": bool, "chats": {chat_id: [full message dicts]}}."""

    def __init__(self, path: Path) -> None:
        self.data = json.loads(path.read_text(encoding="utf-8"))

    def _msgs(self, chat_id: str) -> List[Dict[str, Any]]:
        if self.data.get("down"):
            raise ApiError("fixture: api down")
        return list(self.data.get("chats", {}).get(chat_id, []))

    def list_page(self, chat_id: str, before_id: Optional[int], page_size: int) -> Dict[str, Any]:
        """Mimics format=json: no reply_to, sender or duration in list items."""
        msgs = sorted(self._msgs(chat_id), key=lambda m: -int(m["id"]))
        if before_id is not None:
            msgs = [m for m in msgs if int(m["id"]) < before_id]
        page = msgs[:page_size]
        hidden = {"reply_to", "sender", "duration"}
        items = [{k: v for k, v in m.items() if k not in hidden} for m in page]
        more = len(msgs) > page_size
        return {"messages": items, "next_before_id": items[-1]["id"] if more and items else None}

    def message(self, chat_id: str, msg_id: int) -> Optional[Dict[str, Any]]:
        """Full message dict by id."""
        for m in self._msgs(chat_id):
            if int(m["id"]) == msg_id:
                return dict(m)
        return None


@dataclass
class Case:
    """One student question with the owner's answer(s) still lacking a supplement."""

    chat_id: str
    title: str
    student: Msg
    photo_ids: List[int]
    answers: List[Tuple[Msg, str, Optional[int]]] = field(default_factory=list)
    keys: List[str] = field(default_factory=list)


def is_supplement(m: Msg) -> bool:
    """A photo or a file (not a voice, sticker or similar)."""
    return m.has_media and (m.media_kind or "") not in NON_SUPPLEMENT_KINDS


def committed_pairs(chat_id: str, seen: Mapping[str, str],
                    loaded_at: datetime) -> List[Tuple[int, int, datetime]]:
    """(question id, answer id, commit time) of the pairs of one chat reported in a committed run.

    The commit time is the timestamp stored with the pair (the wake run that reported it); an entry
    without a readable one counts as committed at `loaded_at`.
    """
    pairs: List[Tuple[int, int, datetime]] = []
    for key, at in seen.items():
        parts = key.split("|")
        if len(parts) == 3 and parts[0] == chat_id and parts[1].isdigit() and parts[2].isdigit():
            try:
                committed_at = parse_date(str(at))
            except ValueError:
                committed_at = loaded_at
            pairs.append((int(parts[1]), int(parts[2]), committed_at))
    return pairs


def scan_chat(api: Any, cfg: Config, chat_id: str, title: str, now: datetime,
              seen: Mapping[str, str], sent: Optional[Set[str]] = None) -> Tuple[List[Case], List[str]]:
    """Finds the open cases in one chat.

    Args:
        api: HttpApi or FixtureApi.
        cfg: gate config.
        chat_id: chat id as the api path takes it.
        title: chat title for the report.
        now: current time (aware).
        seen: keys reported in committed runs, with the time of that run.
        sent: `chat|message id` of the supplements the agent sent (recorded by `--sent`); such a
            message is never an owner answer and always counts as a supplement to its question.

    Returns:
        Open cases (oldest answer first) and one-line notes on skipped answers.

    Raises:
        ApiError: the api is unreachable or answered with an error.
    """
    horizon = now - timedelta(minutes=cfg.max_age_min + 10)
    sent = sent or set()
    pairs = committed_pairs(chat_id, seen, now)
    msgs: Dict[int, Msg] = {}
    before: Optional[int] = None
    for _ in range(cfg.max_pages):
        page = api.list_page(chat_id, before, cfg.page_size)
        items = [msg_from(raw, detailed=False) for raw in page.get("messages", [])]
        for m in items:
            msgs[m.id] = m
        before = page.get("next_before_id")
        if not items or before is None or min(m.date for m in items) < horizon:
            break

    def detail(msg_id: int) -> Optional[Msg]:
        known = msgs.get(msg_id)
        if known is not None and known.detailed:
            return known
        raw = api.message(chat_id, msg_id)
        if raw is None:
            return None
        m = msg_from(raw, detailed=True)
        msgs[m.id] = m
        return m

    def worth_detail(m: Msg) -> bool:
        # Only messages that can be an answer, a transcript or a supplement cost a detail GET.
        if m.date < horizon:
            return False
        if f"{chat_id}|{m.id}" in sent:
            return True
        if m.sender_id in cfg.owner_ids and (
                m.media_kind == "voice" or (not m.has_media and len(m.text.strip()) >= cfg.min_text_chars)):
            return True
        if m.sender_id in cfg.transcriber_ids and m.text.strip():
            return True
        return m.sender_id in cfg.supplement_sender_ids and is_supplement(m)

    recent = sorted(m.id for m in msgs.values() if worth_detail(m))
    for msg_id in recent:
        detail(msg_id)

    # A long voice may get its transcript in several replies: all of them, in id order.
    transcripts: Dict[int, List[Msg]] = {}
    for m in sorted(msgs.values(), key=lambda x: x.id):
        if m.sender_id in cfg.transcriber_ids and m.reply_to is not None and m.text.strip():
            transcripts.setdefault(m.reply_to, []).append(m)

    notes: List[str] = []
    cases: Dict[int, Case] = {}
    for msg_id in recent:
        ans = msgs[msg_id]
        if ans.sender_id not in cfg.owner_ids or ans.reply_to is None:
            continue
        if f"{chat_id}|{ans.id}" in sent:
            continue  # the agent's own supplement, recorded by `--sent`
        if ans.out and any(ans.reply_to in (q, a) and ans.date > at for q, a, at in pairs):
            # A message the api account itself sent as a reply to a question (or to the owner's answer)
            # after its pair was committed is the agent's supplement, not a new owner answer. One that
            # existed before the commit (trimmed out of the report) is still an answer.
            continue
        age_min = (now - ans.date).total_seconds() / 60
        if not cfg.min_age_min <= age_min <= cfg.max_age_min:
            continue
        transcript_id: Optional[int] = None
        if ans.media_kind == "voice":
            if (ans.duration or 0) < cfg.min_voice_s:
                continue
            parts = transcripts.get(ans.id)
            if not parts:
                notes.append(f"{chat_id}/{ans.id}: voice without transcript yet")
                continue
            text, transcript_id = " ".join(t.text.strip() for t in parts), parts[0].id
        elif not ans.has_media and len(ans.text.strip()) >= cfg.min_text_chars:
            text = ans.text.strip()
        else:
            continue
        key = f"{chat_id}|{ans.reply_to}|{ans.id}"
        if key in seen:
            continue
        if any(marker in text.lower() for marker in cfg.opt_out_markers):
            notes.append(f"{chat_id}/{ans.id}: opt-out marker")
            continue
        student = detail(ans.reply_to)
        if student is None:
            continue
        if (student.sender_id is None or student.sender_id in cfg.team_ids
                or student.sender in cfg.team_names):
            continue
        supplied = any(
            m.id > ans.id and m.reply_to in (student.id, ans.id) and (
                f"{chat_id}|{m.id}" in sent
                or (m.sender_id in cfg.supplement_sender_ids and is_supplement(m)))
            for m in msgs.values()
        )
        if supplied:
            notes.append(f"{chat_id}/{ans.id}: supplement already sent")
            continue
        case = cases.get(student.id)
        if case is None:
            case = Case(chat_id, title, student, photos_before(api, cfg, chat_id, msgs, student))
            cases[student.id] = case
        case.answers.append((ans, text, transcript_id))
        case.keys.append(key)
    return sorted(cases.values(), key=lambda c: c.answers[0][0].date), notes


def photos_before(api: Any, cfg: Config, chat_id: str, msgs: Dict[int, Msg],
                  student: Msg) -> List[int]:
    """Ids of the student's media sent right before the question (an album, a screenshot)."""
    # The page right before the question: msgs may hold unrelated detail-fetched messages only.
    page = api.list_page(chat_id, student.id, 10)
    older = [msg_from(raw, detailed=False) for raw in page.get("messages", [])]
    since = student.date - timedelta(minutes=cfg.photo_lookback_min)
    ids: List[int] = []
    for m in sorted(older, key=lambda x: -x.id):
        if m.sender_id != student.sender_id or not m.has_media or m.date < since:
            break
        ids.append(m.id)
    return sorted(ids)


def blen(text: str) -> int:
    """UTF-8 length in bytes."""
    return len(text.encode("utf-8"))


def wrap(prefix: str, text: str) -> List[str]:
    """Report lines of at most LINE_BYTES UTF-8 bytes, split at spaces where possible."""
    out: List[str] = []
    lead = prefix
    for para in text.splitlines() or [""]:
        line = lead
        for word in para.split(" "):
            cand = word if line in (lead, "") else " " + word
            while blen(line + cand) > LINE_BYTES:
                if line.strip() and line != lead:
                    out.append(line)
                    line, lead, cand = "  ", "  ", word
                    continue
                # A single word longer than a line: cut it by characters.
                room = cand
                while blen(line + room) > LINE_BYTES:
                    room = room[:-1]
                out.append(line + room)
                line, lead, cand = "  ", "  ", cand[len(room):]
            line += cand
        out.append(line)
        lead = "  "
    return out


def fmt_time(dt: datetime) -> str:
    """dd.mm HH:MM with the zone abbreviation."""
    return dt.astimezone(TZ).strftime("%d.%m %H:%M %Z")


def size(lines: List[str]) -> int:
    """Bytes the lines take in the report (newline included)."""
    return sum(blen(ln) + 1 for ln in lines)


def cut_lines(lines: List[str], room: int, pointer: str) -> List[str]:
    """The lines as they are if they fit `room` bytes, else the leading ones plus the pointer line.

    The first line is always kept (the start of the text must reach the session).
    """
    if size(lines) <= room:
        return lines
    keep: List[str] = []
    for ln in lines:
        if keep and size(keep + [ln]) + blen(pointer) + 1 > room:
            break
        keep.append(ln)
    return keep + [pointer]


def render_case(case: Case, now: datetime, budget: Optional[int] = None) -> Tuple[List[str], int]:
    """Report block of one case.

    The question gets a fixed share of the budget (1/QUESTION_SHARE); the rest is split between the
    answers, so the id and the start of every rendered answer are always inside the block. Texts
    beyond their share are cut with a pointer to the full message.

    Args:
        case: the case.
        now: current time.
        budget: max block size in bytes (None: no cut).

    Returns:
        Report lines and how many of the case's answers were rendered (the rest wait for a next run).
    """
    s = case.student
    photos = (", photos/files sent right before it: " + ", ".join(map(str, case.photo_ids))
              if case.photo_ids else ", no photos before it")
    head = [
        f"--- case: chat {case.chat_id} «{case.title[:80]}»",
        f"student: {s.sender[:60] or '?'} (id {s.sender_id}), question msg {s.id} at {fmt_time(s.date)}{photos}",
    ]
    question = wrap("question: ", s.text.strip() or "[media without text]")
    answers = case.answers
    shares: List[Optional[int]] = [None] * len(answers)
    if budget is not None:
        q_pointer = (f"  [cut to fit the wake report; full question: GET /chats/{case.chat_id}/messages/{s.id}]")
        question = cut_lines(question, budget // QUESTION_SHARE, q_pointer)
        room = budget - size(head) - size(question)
        count = max(1, min(len(answers), room // ANSWER_MIN_BYTES))
        answers = answers[:count]
        shares = [room // count] * count
    out = head + question
    for (ans, text, transcript_id), share in zip(answers, shares):
        age = int((now - ans.date).total_seconds() // 60)
        kind = (f"voice {(ans.duration or 0) // 60}:{(ans.duration or 0) % 60:02d}, transcript msg {transcript_id}"
                if transcript_id is not None else f"text {len(text)} chars")
        line = f"owner answer msg {ans.id} ({kind}) at {fmt_time(ans.date)}, {age} min ago, reply to {s.id}"
        said = wrap("owner said: ", text)
        if share is not None:
            src = transcript_id if transcript_id is not None else ans.id
            pointer = (f"  [cut to fit the wake report; full text: GET /chats/{case.chat_id}/messages/{src}"
                       + (" and the next transcriber replies" if transcript_id is not None else "") + "]")
            said = cut_lines(said, share - size([line]), pointer)
        out += [line] + said
    return out, len(answers)


class StateError(Exception):
    """The state file exists but cannot be trusted."""


def atomic_write(path: Path, text: str) -> None:
    """Writes `text` to a temp file in the same directory, then os.replace: never a half-written file."""
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def write_state(path: Path, seen: Dict[str, str], sent: Dict[str, str]) -> None:
    """Atomic write of {"seen": ..., "sent": ...}."""
    atomic_write(path, json.dumps({"seen": seen, "sent": sent}, ensure_ascii=False))


def _fresh(entries: Any, now: datetime) -> Dict[str, str]:
    """Timestamp map without the entries older than SEEN_TTL (or unparseable)."""
    keep: Dict[str, str] = {}
    for key, at in entries.items():
        try:
            if now - parse_date(str(at)) <= SEEN_TTL:
                keep[str(key)] = str(at)
        except ValueError:
            continue
    return keep


def load_state(path: Path, now: datetime) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Committed pair keys and recorded sent ids, expired ones dropped.

    Returns:
        (seen, sent); both empty when the file does not exist yet (first run).

    Raises:
        StateError: the file exists but is empty, not JSON or has a wrong shape. Treating that as
            «nothing seen» would wake on every handled pair.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, {}
    except (OSError, UnicodeDecodeError) as exc:
        raise StateError(f"{path.name} unreadable: {exc}") from exc
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise StateError(f"{path.name} is empty or not valid JSON") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("seen"), dict):
        raise StateError(f"{path.name} has no «seen» object")
    sent = raw.get("sent", {})
    if not isinstance(sent, dict):
        raise StateError(f"{path.name} has a malformed «sent» object")
    return _fresh(raw["seen"], now), _fresh(sent, now)


def merge_sent(state_path: Path, now: datetime, sent: Dict[str, str]) -> Dict[str, str]:
    """`sent` plus whatever `--sent` wrote to the state file since this run loaded it (narrows the race)."""
    try:
        return {**load_state(state_path, now)[1], **sent}
    except StateError:
        return sent


def record_sent(argv: List[str]) -> int:
    """`--sent <state> <pending> <chat_id> <message_id>`: remember a supplement the agent sent.

    Written to the state and, when a wake is waiting for `--commit`, to the pending file too, so the
    commit does not lose it.

    Returns:
        0 on success, 2 for bad arguments, 1 when the state file is corrupt.
    """
    state_path, pending_path = Path(argv[0]), Path(argv[1])
    chat_id, msg_id = argv[2], argv[3]
    if not (re.fullmatch(r"-?\d+", chat_id) and re.fullmatch(r"\d+", msg_id)):
        print("answer-assist-gate: --sent needs numeric <chat_id> <message_id>", file=sys.stderr)
        return 2
    now_raw = os.environ.get("ANSWER_ASSIST_NOW")
    now = parse_date(now_raw) if now_raw else datetime.now(timezone.utc)
    key = f"{chat_id}|{msg_id}"
    for path in (state_path, pending_path):
        if path == pending_path and not path.exists():
            continue  # no wake is waiting for a commit
        try:
            seen, sent = load_state(path, now)
        except StateError as exc:
            print(f"answer-assist-gate: {exc}; not recording {key}", file=sys.stderr)
            return 1
        sent[key] = now.isoformat()
        write_state(path, seen, sent)
    print(f"recorded sent {key}")
    return 0


def run(argv: List[str]) -> int:
    """Gate entry point.

    Args:
        argv: [state_path, pending_path, config_path], or [--sent, state, pending, chat_id, message_id].

    Returns:
        Exit code, always 0 for a normal quiet/WAKE run.
    """
    if argv and argv[0] == "--sent":
        return record_sent(argv[1:5])
    state_path, pending_path, config_path = (Path(a) for a in argv[:3])
    cfg = Config.load(config_path)
    now_raw = os.environ.get("ANSWER_ASSIST_NOW")
    now = parse_date(now_raw) if now_raw else datetime.now(timezone.utc)

    start, end = cfg.quiet_hours
    hour = now.astimezone(TZ).hour
    quiet = start <= hour < end if start <= end else (hour >= start or hour < end)
    if os.environ.get("GATE_FORCE_WINDOW", "0") != "1" and quiet:
        print(f"quiet: outside {end:02d}-{start:02d} {TZ_NAME} window, nothing checked")
        return 0

    fixture = os.environ.get("ANSWER_ASSIST_FIXTURE")
    api: Any = (FixtureApi(Path(fixture)) if fixture
                 else HttpApi(os.environ.get("ANSWER_ASSIST_API_URL", API_URL)))
    try:
        seen, sent = load_state(state_path, now)
    except StateError as exc:
        # Never read a damaged state as «nothing seen»: that would wake on every handled pair.
        print(f"answer-assist-gate: {exc}; staying quiet, fix or remove {state_path}", file=sys.stderr)
        print("quiet: state file damaged")
        return 0

    cases: List[Case] = []
    notes_all: List[str] = []
    failed = 0
    for chat_id, title in cfg.chats:
        try:
            found, notes = scan_chat(api, cfg, chat_id, title, now, seen, set(sent))
        except ApiError as exc:
            log.warning("api error: %s", exc)
            failed += 1
            continue
        cases += found
        notes_all += [f"skip {note}" for note in notes]
    if failed and failed == len(cfg.chats):
        print("quiet: api unreachable")
        return 0

    cases.sort(key=lambda c: c.answers[0][0].date)
    if len(notes_all) > MAX_NOTES:
        notes_all = notes_all[:MAX_NOTES] + [f"skip ... {len(notes_all) - MAX_NOTES} more"]
    preamble = notes_all + [f"watched {len(cfg.chats)} chat(s), api errors {failed}, open cases {len(cases)}"]

    def wake_line(chosen: List[Case], rest: int) -> str:
        # Ids in the WAKE line: two different wakes must never print the same line (repeat suppression).
        ids = " ".join(f"{c.chat_id}/{c.student.id}<-{'+'.join(str(a[0].id) for a in c.answers)}" for c in chosen)
        line = (f"WAKE: ANSWER-ASSIST {len(chosen)} owner answer(s) to students without a supplement: {ids}"
                + (f", {rest} more next run" if rest else ""))
        while blen(line) > LINE_BYTES:
            line = line[:-1]
        return line

    # Cases go in while the report fits event-wake.sh's byte cut; the rest wait for the next run,
    # so a reported (and later committed) case is never one the session did not see. The first case
    # is cut to the room left after the preamble; the next ones go in only whole.
    candidates = cases[: cfg.max_cases_per_wake]
    room = REPORT_BYTES - size(preamble) - blen(wake_line(candidates, len(cases))) - 1
    report: List[Case] = []
    blocks: List[List[str]] = []
    used = 0
    for case in candidates:
        lines, count = render_case(case, now, budget=None if report else room)
        if report and used + size(lines) > room:
            break
        if count < len(case.answers):  # answers that did not fit wait for a next run
            case = Case(case.chat_id, case.title, case.student, case.photo_ids,
                        case.answers[:count], case.keys[:count])
        report.append(case)
        blocks.append(lines)
        used += size(lines)
    rest = len(cases) - len(report)
    emitted = preamble + ([wake_line(report, rest)] if report else [])
    # Final guard: what the caller keeps (6000 bytes) must hold every reported block to its last line.
    end = size(emitted)
    while report and end + size(blocks[len(report) - 1]) > CALLER_BYTES:
        print(f"answer-assist-gate: case {report[-1].student.id} does not fit the caller cut; not reported",
              file=sys.stderr)
        report.pop()
        blocks.pop()
    for lines in blocks:
        end += size(lines)
    if not report:
        write_state(state_path, seen, merge_sent(state_path, now, sent))
        pending_path.unlink(missing_ok=True)
        for line in preamble:
            print(line)
        print("quiet: no owner answers waiting for a supplement")
        return 0

    stamp = now.isoformat()
    new_seen = dict(seen)
    for case in report:
        for key in case.keys:
            new_seen[key] = stamp
    write_state(pending_path, new_seen, merge_sent(state_path, now, sent))
    for line in preamble + [wake_line(report, len(cases) - len(report))]:
        print(line)
    for lines in blocks:
        for line in lines:
            print(line)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="answer-assist-gate: %(message)s")
    sys.exit(run(sys.argv[1:]))
