"""
Token-usage aggregation across every Claude Code transcript on this machine.

Read-only. It tails ~/.claude/projects/**/*.jsonl (head sessions and subagents) and
buckets per local day:

  output tokens, input tokens (incl. cache reads/writes), API messages, sessions active,
  output tokens per model, and Claude Code's own cost estimate where a session wrote a
  `cost-state` row.

Claude Code writes one transcript row per content block of an API message, each
carrying the *same* usage object, so usage is counted once per message id.
The cost figures come only from Claude Code's cost-state rows.

It also buckets each message by hour, project and model (see projects.py), weighted by what
its tokens are worth relative to other tokens. Those weights only ever split the week's
limit across projects, and they never reach the screen as money.

It also keeps, for the last day, when each session and subagent was running: from one
user or assistant row to the next, unless the row ended the turn (stop reason end_turn,
or the user interrupting), and never more than ACTIVITY_GAP_S past a row. That cap is
what keeps a permission prompt left open overnight from counting as a night of work.
A background command counts too, from its launch until Claude Code reports it finished,
so an agent waiting on one is at work.
"""
from __future__ import annotations

import glob
import json
import logging
import os
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Optional

from projects import Projects

CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
PROJECTS_DIR = CLAUDE_DIR / "projects"
WINDOW_DAYS = 14                    # what the panel shows; older files are never read
CHUNK_BYTES = 8 * 1024 * 1024       # transcripts are read in slices, never whole (one here is 89 MB)
WARN_EVERY_S = 900                  # per-file read failures are logged at most this often

log = logging.getLogger("agent_farm.usage")

_NEEDLES = (b'"usage"', b'"cost-state"')

ACTIVITY_H = 24                     # the agents-at-work chart covers this many clock hours
ACTIVITY_GAP_S = 600                # longest silence after a row still counted as running
                                    # (the Bash tool's own ceiling for a foreground command)
ENDS_TURN = frozenset({"end_turn", "stop_sequence", "refusal"})
# User rows are only timed, never parsed: a tool result can be megabytes. Inside string
# values JSON escapes quotes, so these byte patterns match the row's own structure.
_USER_ROW, _ASSISTANT_ROW = b'"type":"user"', b'"type":"assistant"'
_META_ROW = b'"isMeta":true'
_TS_KEY = b'"timestamp":"'
_INTERRUPTED = b"[Request interrupted by user"
# When a background command ends, Claude Code queues a notice for the agent naming the tool
# call that started it. Monitors also send notices while they run; those are not an end.
_NOTICE = b"<task-notification>"
_NOTICE_TOOL = re.compile(rb"<tool-use-id>([^<]+)</tool-use-id>")
_NOTICE_STATUS = re.compile(rb"<status>([a-z_]+)</status>")
RECENT_COMMANDS = 50                # foreground commands remembered, in case one is backgrounded
LAUNCH_MATCH_S = 60                 # a shell starting this soon after a launch row is that launch's


# Relative worth of a model's tokens (input, output, cache read): Anthropic's list rates per
# million, by family and from the version on which they apply, as the model catalog in Claude
# Code 2.1.322 prices them. A version not listed takes the rates of the newest one below it,
# so a new release (Fable 5.3, Opus 6) is weighed like its predecessor until it is added here.
# Haiku 5.5 is at its rate for prompts over 100K tokens, which is what Claude Code's are.
MODEL_RATES = {
    "fable": {(5,): (10, 50, 1), (5, 1): (10, 50, 0.25), (5, 2): (8, 40, 0.2)},
    "opus": {(4,): (15, 75, 1.5), (4, 5): (5, 25, 0.5), (5, 5): (4, 20, 0.2)},
    "sonnet": {(3, 5): (3, 15, 0.3), (5,): (2, 10, 0.2), (5, 5): (2, 10, 0.1)},
    "haiku": {(3, 5): (0.8, 4, 0.08), (4, 5): (1, 5, 0.1), (5, 5): (0.5, 2.5, 0.05)},
}
UNKNOWN_MODEL_WEIGHTS = (5, 25, 0.5)            # a family not listed
CACHE_WRITE_5M, CACHE_WRITE_1H = 1.25, 2.0      # a cache write, in terms of the model's input
# The family, and its version: the numbers after it ("fable-5-2", "haiku-4-5-20251001"), or
# before it in the older names ("3-5-sonnet-20241022"). Numbers past two digits are a date.
_MODEL_NAME = re.compile(r"(?<![a-z])(?:(\d{1,2})-(\d{1,2})-)?(" + "|".join(MODEL_RATES) + r")((?:-\d{1,2}(?!\d))*)")


@lru_cache(maxsize=256)
def model_rates(model: str) -> tuple[float, float, float]:
    """A model's (input, output, cache read) rates. `model` is the transcript's name for it,
    with or without "claude-" and in a cloud provider's spelling ("us.anthropic.fable-5-2-v1:0")."""
    m = _MODEL_NAME.search(model)
    if not m:
        return UNKNOWN_MODEL_WEIGHTS
    major, minor, family, after = m.groups()
    version = tuple(int(n) for n in after.split("-")[1:]) or ((int(major), int(minor)) if major else ())
    rates = MODEL_RATES[family]
    known = [v for v in rates if v <= version] or [min(rates)]
    return rates[max(known)]


def message_weight(model: str, usage: dict) -> float:
    """What a message's tokens are worth, for comparing one message with another."""
    inp, out, read = model_rates(model)
    writes = int(usage.get("cache_creation_input_tokens") or 0)
    split = usage.get("cache_creation")
    hour_writes = int(split.get("ephemeral_1h_input_tokens") or 0) if isinstance(split, dict) else 0
    hour_writes = min(writes, hour_writes)
    return (int(usage.get("input_tokens") or 0) * inp + int(usage.get("output_tokens") or 0) * out +
            int(usage.get("cache_read_input_tokens") or 0) * read +
            ((writes - hour_writes) * CACHE_WRITE_5M + hour_writes * CACHE_WRITE_1H) * inp)


def _epoch(ts: Optional[str]) -> float:
    if not ts:
        return 0.0
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _row_epoch(raw: bytes) -> float:
    """The row's own timestamp without parsing the row. It is the first one: the message
    comes before it and toolUseResult, which can hold timestamps of its own, after."""
    i = raw.find(_TS_KEY)
    if i < 0:
        return 0.0
    i += len(_TS_KEY)
    j = raw.find(b'"', i, i + 40)
    return _epoch(raw[i:j].decode("ascii", "replace")) if j > 0 else 0.0


def _local_day(ts: Optional[str]) -> Optional[str]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d")
    except ValueError:
        return None


@dataclass
class DayUsage:
    date: str
    out_tokens: int = 0
    in_tokens: int = 0              # input + cache_read + cache_creation
    messages: int = 0
    cost_usd: float = 0.0
    weight: float = 0.0             # what its messages were worth (message_weight), for limit use
    sessions: set = field(default_factory=set)
    # Each measure by model, for what a day's bar is made of. The parts add up to the measure.
    out_by_model: Counter = field(default_factory=Counter)
    in_by_model: Counter = field(default_factory=Counter)
    messages_by_model: Counter = field(default_factory=Counter)
    weight_by_model: Counter = field(default_factory=Counter)

    @property
    def session_count(self) -> int:
        return len(self.sessions)

    def by_model(self, measure: str) -> Counter:
        """A measure ("out_tokens", "in_tokens", "messages", "weight") split by model."""
        return getattr(self, BY_MODEL[measure])

    def copy(self) -> "DayUsage":
        """A day that shares nothing with this one, for a reader on another thread."""
        return replace(self, sessions=set(self.sessions),
                       **{name: Counter(getattr(self, name)) for name in BY_MODEL.values()})


BY_MODEL = {"out_tokens": "out_by_model", "in_tokens": "in_by_model",
            "messages": "messages_by_model", "weight": "weight_by_model"}


@dataclass
class _FileState:
    offset: int = 0
    partial: bytes = b""
    size: int = -1
    mtime: float = -1.0
    last_msg_id: str = ""
    last_ts: str = ""
    last_cost: float = 0.0           # last cost-state total seen, for deltas
    session_id: str = ""
    cwd: str = ""                    # the folder its last row ran in
    launch: str = ""                 # the folder its first row ran in
    act_last: float = 0.0            # time of the last user/assistant row
    act_ended: bool = True           # that row ended the turn (or there was none)
    spans: list = field(default_factory=list)    # [start, end] running, sorted and merged, last day only
    shells: dict = field(default_factory=dict)   # tool call id -> launch, background commands not done
    commands: dict = field(default_factory=dict)  # tool call id -> issue, recent foreground commands


class UsageScanner:
    def __init__(self):
        # The scanner thread's working tallies. The UI never reads these: at the end of
        # each scan a frozen copy is published, so a redraw on the main thread can never
        # iterate a Counter the scanner is adding a key to.
        self.days: dict[str, DayUsage] = {}
        self._published: dict[str, DayUsage] = {}
        self._hours: dict[int, Counter] = {}    # epoch hour -> (project, model) -> weight
        self._published_hours: dict[int, Counter] = {}
        self._projects = Projects()
        self._publish_lock = threading.Lock()
        self._files: dict[str, _FileState] = {}
        # per transcript: (session id, running spans, open turn's last row or None, open shells' launches)
        self._published_activity: list[tuple[str, list, Optional[float], list[float]]] = []
        self._horizon = 0.0                     # spans ending before this are not kept
        self._warned: dict[str, float] = {}
        self.last_scan_duration = 0.0
        self.scanned_once = False
        self.file_count = 0
        self._busy = threading.Lock()           # a scan that overruns must not overlap the next

    # ---- public --------------------------------------------------------------
    def scan(self) -> bool:
        """Incrementally read new bytes from every transcript. Returns True if changed,
        False when nothing changed or the previous scan is still running."""
        if not self._busy.acquire(blocking=False):
            return False
        try:
            return self._scan_locked()
        finally:
            self._busy.release()

    def _scan_locked(self) -> bool:
        t0 = time.time()
        self._horizon = t0 - (ACTIVITY_H + 1) * 3600
        changed = False
        paths = glob.glob(str(PROJECTS_DIR / "*" / "*.jsonl")) + \
            glob.glob(str(PROJECTS_DIR / "*" / "*" / "subagents" / "*.jsonl"))
        self.file_count = len(paths)
        changed |= self._scan_paths(paths)
        self.last_scan_duration = time.time() - t0
        if not self.scanned_once:
            log.info("usage: first scan of %d transcripts took %.2fs", len(paths), self.last_scan_duration)
        self._publish()
        self.scanned_once = True
        return changed

    def _scan_paths(self, paths: list[str]) -> bool:
        changed = False
        for p in paths:
            try:
                changed |= self._scan_transcript(p)
            except Exception as e:           # unreadable or malformed file: skip it, say so rarely
                self._warn(p, e)
        return changed

    def _warn(self, path: str, exc: Exception) -> bool:
        now = time.time()
        if now - self._warned.get(path, 0.0) < WARN_EVERY_S:
            return False
        self._warned[path] = now
        log.warning("usage scan failed for %s: %r", path, exc)
        return True

    def _publish(self) -> None:
        """Replace the readable snapshot with independent copies of the working tallies."""
        frozen = {date: d.copy() for date, d in self.days.items()}
        oldest = int(time.time() // 3600) - WINDOW_DAYS * 24
        self._hours = {h: c for h, c in self._hours.items() if h >= oldest}
        hours = {h: Counter(c) for h, c in self._hours.items()}
        activity = []
        for st in self._files.values():
            spans = [(a, b) for a, b in st.spans if b > self._horizon]
            tail = st.act_last if not st.act_ended and st.act_last > self._horizon else None
            if spans or tail is not None or st.shells:
                activity.append((st.session_id, spans, tail, list(st.shells.values())))
        with self._publish_lock:
            self._published = frozen
            self._published_hours = hours
            self._published_activity = activity

    def report(self, n_days: int = 14) -> list[DayUsage]:
        """The last n_days of local days, oldest first, zero-filled. Reads the snapshot
        published by the last completed scan, never the scanner's working state."""
        with self._publish_lock:
            published = self._published
        today = datetime.now().date()
        out = []
        for i in range(n_days - 1, -1, -1):
            d = (today.fromordinal(today.toordinal() - i)).strftime("%Y-%m-%d")
            out.append(published.get(d) or DayUsage(date=d))
        return out

    def activity(self, now: Optional[float] = None, hours: int = ACTIVITY_H,
                 live_shells: Optional[dict[str, list[float]]] = None) -> list[tuple[float, float]]:
        """Agents at work per local clock hour, oldest first and the current hour last, as
        (hour start, agents). Agents is the running time of every session and subagent in
        that hour over the hour's length, so three agents running half an hour each is 1.5.
        The current hour is measured over the part of it that has passed.
        A background command not reported finished runs up to now when `live_shells` (session
        id -> start times of the shells running in it right now) has its shell; otherwise it
        is a silence, capped like any other, since its session may have been closed under it."""
        now = time.time() if now is None else now
        live_shells = live_shells or {}

        def running(sid: str, launch: float) -> bool:
            return any(launch - 5 <= s <= launch + LAUNCH_MATCH_S for s in live_shells.get(sid, ()))

        with self._publish_lock:
            published = self._published_activity
        spans: list[tuple[float, float]] = []
        for sid, done, tail, shells in published:
            # a row with no turn end after it is still running, up to the cap
            more = [(tail, min(now, tail + ACTIVITY_GAP_S))] if tail is not None else []
            more += [(t, now if running(sid, t) else min(now, t + ACTIVITY_GAP_S)) for t in shells]
            spans += _merged(done + more) if more else done      # one agent counts once at a time
        top = datetime.fromtimestamp(now).replace(minute=0, second=0, microsecond=0).timestamp()
        starts = [top - 3600 * (hours - 1 - k) for k in range(hours)]
        out = []
        for k, a in enumerate(starts):
            b = starts[k + 1] if k + 1 < hours else now
            busy = sum(max(0.0, min(b, e) - max(a, s)) for s, e in spans)
            out.append((a, busy / (b - a) if b > a else 0.0))
        return out

    def model_split(self, n_days: int = 14) -> list[tuple[str, int]]:
        c: Counter = Counter()
        for d in self.report(n_days):
            c.update(d.out_by_model)
        return c.most_common()

    def project_split(self, since: float) -> dict[str, Counter]:
        """Each project's weight per model from the hour holding `since` on, from the snapshot
        published by the last completed scan."""
        with self._publish_lock:
            hours = self._published_hours
        out: dict[str, Counter] = {}
        first = int(since // 3600)
        for hour, tally in hours.items():
            if hour >= first:
                for (project, model), weight in tally.items():
                    out.setdefault(project, Counter())[model] += weight
        return out

    # ---- internals -----------------------------------------------------------
    def _day(self, date: str) -> DayUsage:
        d = self.days.get(date)
        if d is None:
            d = self.days[date] = DayUsage(date=date)
        return d

    def _add_span(self, st: _FileState, a: float, b: float) -> None:
        """Add [a, b] to a file's running spans. A background command's span starts back at
        its launch, so unlike a turn's it can cover spans already recorded."""
        if b > a and b > self._horizon:
            st.spans = [list(s) for s in _merged(st.spans + [(a, b)])]

    def _launches(self, st: _FileState, msg: dict, ts: float) -> None:
        """Commands issued in an assistant row: background ones are running until their
        notice, foreground ones are remembered briefly in case they are moved to the
        background (their notice then names them too)."""
        content = msg.get("content")
        for c in content if isinstance(content, list) else ():
            inp = c.get("input") if isinstance(c, dict) and c.get("type") == "tool_use" else None
            if not isinstance(inp, dict) or not isinstance(inp.get("command"), str) or not c.get("id"):
                continue
            if inp.get("run_in_background") is True:
                st.shells[c["id"]] = ts
            else:
                st.commands[c["id"]] = ts
                if len(st.commands) > RECENT_COMMANDS:
                    del st.commands[next(iter(st.commands))]

    def _notices(self, st: _FileState, raw: bytes) -> None:
        """A row carrying task notices: each finished command ran from its launch to here."""
        at = _row_epoch(raw)
        for notice in raw.split(_NOTICE)[1:]:
            tool, status = _NOTICE_TOOL.search(notice), _NOTICE_STATUS.search(notice)
            if not tool or not at or (status and status.group(1) == b"running"):
                continue
            tid = tool.group(1).decode("ascii", "replace")
            start = st.shells.pop(tid, None) or st.commands.pop(tid, None)
            if start:
                self._add_span(st, start, at)

    def _activity(self, st: _FileState, ts: float, ends: bool) -> None:
        """A user or assistant row at `ts`. The agent ran from the previous row up to this
        one (at most ACTIVITY_GAP_S) unless that row ended its turn."""
        if not ts:
            return
        if not st.act_ended and ts > st.act_last:
            a, b = st.act_last, min(ts, st.act_last + ACTIVITY_GAP_S)
            if b > self._horizon:
                if st.spans and a <= st.spans[-1][1]:
                    st.spans[-1][1] = max(st.spans[-1][1], b)
                else:
                    st.spans.append([a, b])
        if ts >= st.act_last:
            st.act_last, st.act_ended = ts, ends

    def _new_lines(self, path: str, st: _FileState):
        """Yield the complete lines appended since the last call, reading CHUNK_BYTES at a
        time so memory stays bounded by a slice plus one partial line. A file first seen
        with a modification time before the window is skipped: nothing in it can reach
        the panel, and if it is written again later only the new bytes are read."""
        try:
            s = os.stat(path)
        except FileNotFoundError:
            return
        if s.st_size == st.size and s.st_mtime == st.mtime:
            return
        if st.size < 0 and s.st_mtime < time.time() - (WINDOW_DAYS + 1) * 86400:
            st.offset, st.size, st.mtime = s.st_size, s.st_size, s.st_mtime
            return
        st.size, st.mtime = s.st_size, s.st_mtime
        if s.st_size < st.offset:                    # truncated: start over
            st.offset, st.partial = 0, b""
        with open(path, "rb") as f:
            f.seek(st.offset)
            while True:
                data = f.read(CHUNK_BYTES)
                if not data:
                    break
                lines = (st.partial + data).split(b"\n")
                st.partial = lines.pop()
                st.offset = f.tell() - len(st.partial)
                yield from lines

    def _scan_transcript(self, path: str) -> bool:
        st = self._files.get(path)
        if st is None:
            st = self._files[path] = _FileState()
        changed = False
        for raw in self._new_lines(path, st):
            if _NOTICE in raw and (st.shells or st.commands):
                self._notices(st, raw)               # queued at the end, and again when delivered
            if _USER_ROW in raw and _ASSISTANT_ROW not in raw:
                if _META_ROW not in raw:             # meta rows are local, not the model working
                    self._activity(st, _row_epoch(raw), ends=_INTERRUPTED in raw)
                continue
            if not any(n in raw for n in _NEEDLES):
                continue
            try:
                row = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            t = row.get("type")
            ts = row.get("timestamp") or st.last_ts
            if row.get("timestamp"):
                st.last_ts = row["timestamp"]
            if row.get("sessionId"):
                st.session_id = row["sessionId"]
            if row.get("cwd") and isinstance(row["cwd"], str):
                st.cwd = row["cwd"]
                st.launch = st.launch or st.cwd
            if t == "assistant":
                msg = row.get("message") or {}
                if isinstance(msg, dict):              # every block row, before the dedupe below
                    self._activity(st, _epoch(row.get("timestamp")), msg.get("stop_reason") in ENDS_TURN)
                    self._launches(st, msg, _epoch(row.get("timestamp")))
                usage = msg.get("usage") if isinstance(msg, dict) else None
                if not isinstance(usage, dict):
                    continue
                mid = msg.get("id") or ""
                if mid and mid == st.last_msg_id:            # another block of the same message
                    continue
                st.last_msg_id = mid
                day = _local_day(ts)
                if not day:
                    continue
                d = self._day(day)
                out = int(usage.get("output_tokens") or 0)
                inp = int(usage.get("input_tokens") or 0)
                cr = int(usage.get("cache_read_input_tokens") or 0)
                cw = int(usage.get("cache_creation_input_tokens") or 0)
                d.out_tokens += out
                d.in_tokens += inp + cr + cw
                d.messages += 1
                model = (msg.get("model") or "?").replace("claude-", "")
                d.out_by_model[model] += out
                d.in_by_model[model] += inp + cr + cw
                d.messages_by_model[model] += 1
                worth = message_weight(model, usage)
                d.weight += worth
                d.weight_by_model[model] += worth
                if st.session_id:
                    d.sessions.add(st.session_id)
                at = _epoch(ts)
                if at and st.cwd:
                    tally = self._hours.setdefault(int(at // 3600), Counter())
                    tally[(self._projects.key(st.cwd, st.launch), model)] += worth
                changed = True
            elif t == "cost-state":
                try:
                    total = float(row.get("totalCostUSD") or 0.0)
                except (TypeError, ValueError):
                    continue
                delta = total - st.last_cost
                st.last_cost = total
                day = _local_day(ts)
                if day and delta > 0:
                    self._day(day).cost_usd += delta
                    changed = True
        return changed


def _merged(spans: list) -> list[tuple[float, float]]:
    """Overlapping or touching [start, end] spans joined, sorted by start."""
    out: list[list[float]] = []
    for a, b in sorted((a, b) for a, b in spans):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def fmt_count(n: float) -> str:
    n = float(n)
    if n >= 1e9:
        return f"{n / 1e9:.1f}B"
    if n >= 1e6:
        return f"{n / 1e6:.1f}M"
    if n >= 1e3:
        return f"{n / 1e3:.0f}k"
    return f"{int(n)}"


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    u = UsageScanner()
    u.scan()
    print(f"{u.file_count} transcripts, scan {u.last_scan_duration:.2f}s")
    for d in u.report(14):
        print(f"{d.date}  out {fmt_count(d.out_tokens):>6}  in {fmt_count(d.in_tokens):>6}  "
              f"msgs {d.messages:>5}  sessions {d.session_count:>2}  "
              f"cost ${d.cost_usd:7.2f}")
    print("model split:", u.model_split(14)[:5])
