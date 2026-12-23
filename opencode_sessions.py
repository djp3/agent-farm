"""Collect OpenCode sessions from the SQLite database OpenCode already writes.

OpenCode 2.x keeps every session, message and tool call in one SQLite database under the
XDG data folder — the same root on every platform. This module opens it strictly read-only
with the standard library's sqlite3, derives each session's state from its newest messages,
and maps child sessions (parent_id) to the subagents under their head. Nothing is hooked,
no OpenCode process is asked or started, and nothing is ever written: a database that is
missing, unreadable or older than 2.x simply yields no sessions.
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
from urllib.parse import quote

from apppaths import opencode_db
from collector import Agent, Instance, clean_text
from helpers import Debounce

log = logging.getLogger("agent_farm.opencode")

QUIET_KEEP_S = 24 * 3600       # a session is listed this long after its last recorded activity
BUSY_TTL_S = 15 * 60           # busy evidence older than this: the service may have died mid-turn
WAITING_TTL_S = 30 * 60        # a question may sit waiting longer than a tool may run
QUESTION_TOOL = "question"     # OpenCode's ask-the-user tool: a running one means the session waits
RECENT_MESSAGES = 12           # the newest messages a session's state is read from
OPENCODE_DB = opencode_db()

_debounce = Debounce()
_state: dict[str, dict] = {}   # {session id: what the detail pane shows}, refreshed every snapshot()


def _seconds(value) -> float | None:
    """An epoch-milliseconds value from the database, as seconds. The tables store integers;
    the message JSON sometimes stores them as strings. Anything else says nothing."""
    try:
        return int(value) / 1000
    except (TypeError, ValueError):
        return None


def _connect():
    """Open OpenCode's database read-only, or None when there is nothing to read. A missing
    file is the common case (OpenCode not installed) and stays quiet; a file that cannot be
    read, or one without the 2.x tables, is said once an hour and yields nothing."""
    path = OPENCODE_DB
    if not path.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=1.0)
        con.row_factory = sqlite3.Row
        con.execute("SELECT 1 FROM session_v2 LIMIT 1")     # a 1.x database has no such table
        return con
    except sqlite3.Error as e:
        if _debounce.ok("database"):
            log.warning("OpenCode database %s could not be read: %r", path, e)
        return None


def _read_sessions(con) -> dict[str, sqlite3.Row]:
    """Every unarchived session — heads and children alike — keyed by id."""
    return {row["id"]: row for row in con.execute(
        "SELECT id, parent_id, directory, title, agent, model, time_created, time_updated,"
        " time_busy, time_idle, cost, tokens_input, tokens_output, tokens_reasoning,"
        " tokens_cache_read, tokens_cache_write"
        " FROM session_v2 WHERE time_archived IS NULL")}


def _read_messages(con, session_id: str) -> list[dict]:
    """The session's newest messages, oldest first: id, type, both times and the parsed data.
    A row whose data is not JSON says nothing and is skipped."""
    rows = con.execute(
        "SELECT id, type, time_created, time_updated, data FROM session_message"
        " WHERE session_id = ? ORDER BY seq DESC LIMIT ?", (session_id, RECENT_MESSAGES)).fetchall()
    out = []
    for row in reversed(rows):
        try:
            data = json.loads(row["data"])
        except (ValueError, TypeError):
            data = {}
        out.append({"id": row["id"], "type": row["type"], "ts": _seconds(row["time_created"]),
                    "evidence": _seconds(row["time_updated"]) or _seconds(row["time_created"]),
                    "data": data if isinstance(data, dict) else {}})
    return out


def _read_parts(con, message_id: str) -> list[dict]:
    """One message's parts, in order: type and parsed data."""
    out = []
    for row in con.execute("SELECT type, data FROM session_part WHERE message_id = ? ORDER BY ordinal",
                           (message_id,)):
        try:
            data = json.loads(row["data"])
        except (ValueError, TypeError):
            data = {}
        if isinstance(data, dict):
            out.append({"type": row["type"], "data": data})
    return out


_LIVE_TYPES = ("user", "assistant", "idle")   # the message types that say something about state


def _status_from(messages: list[dict], parts_of, now: float) -> tuple[str, str, float | None]:
    """(status, detail, since) from the newest messages. `parts_of(message_id)` gives a
    message's parts.

    The newest live message decides: an idle message ends the turn and its outcome becomes
    the detail; an assistant message still streaming, or one with a tool still running, is
    busy — a running question tool is waiting; a lone user message is a turn just started.
    Busy and waiting evidence past its TTL is unknown: the OpenCode service may have died
    mid-turn. Synthetic, system and compaction rows are annotations, not state."""
    for m in reversed(messages):
        if m["type"] not in _LIVE_TYPES:
            continue
        since = m["evidence"]
        if m["type"] == "idle":
            return "idle", clean_text(m["data"].get("outcome")), m["ts"] or since
        if m["type"] == "user":
            return ("unknown" if now - since > BUSY_TTL_S else "busy"), "", since
        # assistant
        running = None
        for part in parts_of(m["id"]):
            if part["type"] != "tool":
                continue
            state = part["data"].get("state")
            state = state if isinstance(state, dict) else {}
            if state.get("status") == "running":
                name = clean_text(part["data"].get("name")) or "tool"
                running = (name, _summary(name, state.get("input")))
        if running:
            name, summary = running
            waiting = name == QUESTION_TOOL
            if now - since > (WAITING_TTL_S if waiting else BUSY_TTL_S):
                return "unknown", "", since
            return ("waiting" if waiting else "busy"), f"{name}: {summary}", since
        times = m["data"].get("time")
        completed = _seconds(times.get("completed")) if isinstance(times, dict) else None
        if completed is None:
            return ("unknown" if now - since > BUSY_TTL_S else "busy"), "", since
        return "idle", "", completed
    return "unknown", "", None


def _first_line(s, n: int = 120) -> str:
    s = (s or "").strip().replace("\r", "")
    s = s.split("\n", 1)[0]
    return (s[: n - 1] + "…") if len(s) > n else s


def _summary(name: str, inp) -> str:
    """One line describing what a tool call does, from the input it was given: the command,
    the pattern, the file. The question tool's input is a list of questions with no single
    string to show, so it gets its own line."""
    if name == QUESTION_TOOL and isinstance(inp, dict):
        qs = inp.get("questions")
        if isinstance(qs, list) and qs and isinstance(qs[0], dict):
            return _first_line(qs[0].get("header") or qs[0].get("question") or "")
    if isinstance(inp, dict):
        for key in ("description", "command", "pattern", "path", "query", "url", "prompt", "id", "code"):
            v = inp.get(key)
            if isinstance(v, str) and v.strip():
                return _first_line(v)
    return name


def _clip(s, n: int = 200) -> str:
    """Persisted text made safe and short enough for the detail pane."""
    s = clean_text(s or "").replace("\n", " ").strip()
    return (s[: n - 1] + "…") if len(s) > n else s


def _decode_model(raw):
    """(provider, model id, variant) from the session's model JSON. An absent, malformed or
    field-less value degrades to empty strings rather than failing collection."""
    if not isinstance(raw, str) or not raw.strip():
        return "", "", ""
    try:
        m = json.loads(raw)
    except (ValueError, TypeError):
        return "", "", ""
    if not isinstance(m, dict):
        return "", "", ""
    return (clean_text(m.get("providerID") or ""), clean_text(m.get("id") or ""),
            clean_text(m.get("variant") or ""))


def _model_string(provider: str, model_id: str, variant: str) -> str:
    """A concise model label, shown only when there is something to show."""
    parts = [p for p in (provider, model_id) if p]
    if not parts:
        return ""
    s = " / ".join(parts)
    return f"{s} ({variant})" if variant else s


def _int_col(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _message_text(message: dict, parts_of) -> str:
    """The text of one message, from its text parts — where OpenCode keeps content."""
    chunks = []
    for part in parts_of(message["id"]):
        if part["type"] == "text":
            t = part["data"].get("text")
            if isinstance(t, str) and t.strip():
                chunks.append(t.strip())
    return " ".join(chunks)


def _last_user_text(messages: list[dict], parts_of) -> tuple[str, float | None]:
    """(text, ts) of the newest user message that has any, for an agent's description."""
    for m in reversed(messages):
        if m["type"] == "user":
            text = _message_text(m, parts_of)
            if text:
                return _clip(text), m["ts"]
    return "", None


def _last_assistant_text(messages: list[dict], parts_of) -> tuple[str, float | None]:
    """(text, ts) of the newest assistant message that has any text."""
    for m in reversed(messages):
        if m["type"] == "assistant":
            text = _message_text(m, parts_of)
            if text:
                return _clip(text), m["ts"]
    return "", None


def _active_tool(messages: list[dict], parts_of):
    """(name, summary, ts) of the newest still-running tool, or None when nothing runs."""
    for m in reversed(messages):
        if m["type"] != "assistant":
            continue
        for part in parts_of(m["id"]):
            if part["type"] != "tool":
                continue
            state = part["data"].get("state")
            state = state if isinstance(state, dict) else {}
            if state.get("status") == "running":
                name = clean_text(part["data"].get("name")) or "tool"
                return (name, _summary(name, state.get("input")), m["ts"])
    return None


def _synthetic_pid(session_id: str) -> int:
    """A row key of OpenCode's own, in a range of its own: Codex's synthetic pids live from
    2_000_000_000 and must never collide."""
    number = int.from_bytes(hashlib.blake2s(session_id.encode(), digest_size=4).digest(), "big")
    return 3_000_000_000 + number % 147_000_000


def _as_instance(session_id: str, row, status: str, detail: str, since) -> Instance:
    title = clean_text(row["title"])
    short_id = session_id[-8:] or session_id
    return Instance(
        pid=_synthetic_pid(session_id), session_id=session_id,
        name=title or f"OpenCode session {short_id}",
        cwd=row["directory"] or "", kind="opencode", entrypoint="opencode",
        started_at=_seconds(row["time_created"]),
        status=status, status_detail=detail, status_since=since, alive=True,
    )


def _display_state(row, messages, parts_of, status, detail) -> dict:
    """What the detail pane shows for one session: the decoded model, the token and cost
    columns, and the newest prompt, reply and running tool. Persisted text is sanitized and
    clipped; full tool arguments, raw JSON and conversation history never go in."""
    provider, model_id, variant = _decode_model(row["model"])
    tokens = {name: _int_col(row["tokens_" + name])
              for name in ("input", "output", "reasoning", "cache_read", "cache_write")}
    try:
        cost = float(row["cost"] or 0)
    except (TypeError, ValueError):
        cost = 0.0
    prompt, prompt_ts = _last_user_text(messages, parts_of)
    text, text_ts = _last_assistant_text(messages, parts_of)
    return {
        "status": status, "status_detail": detail,
        "provider": provider, "model_id": model_id, "variant": variant,
        "model": _model_string(provider, model_id, variant),
        "tokens_input": tokens["input"], "tokens_output": tokens["output"],
        "tokens_reasoning": tokens["reasoning"],
        "tokens_cache_read": tokens["cache_read"], "tokens_cache_write": tokens["cache_write"],
        # the cache columns overlap the counts above, so they are kept separately, not summed
        "tokens_total": tokens["input"] + tokens["output"] + tokens["reasoning"],
        "cost": cost,
        "last_prompt": prompt, "last_prompt_ts": prompt_ts,
        "last_text": text, "last_text_ts": text_ts,
        "tool": _active_tool(messages, parts_of),
    }


def display_state(session_id: str) -> dict:
    """What the detail pane shows for one session; an empty mapping when nothing is known."""
    return _state.get(session_id, {})


_CHILD_STATES = {"busy": "running", "waiting": "running", "idle": "dormant",
                 "unknown": "stale"}     # a child session's own state, as an agent's state


def _child_agent(con, session_id: str, row, parts_of, now: float) -> Agent:
    """A child session as an agent under its head. A persisted child is never marked archived
    merely for age: only its newest messages say whether it runs, waits, sleeps or is stale."""
    messages = _read_messages(con, session_id)
    status, _detail, _since = _status_from(messages, parts_of, now)
    description, _ts = _last_user_text(messages, parts_of)
    provider, model_id, variant = _decode_model(row["model"])
    title = clean_text(row["title"])
    return Agent(
        agent_id=session_id,                      # stable: the child's own session id
        name=title or f"OpenCode session {session_id[-8:]}",
        agent_type=clean_text(row["agent"]),
        description=description,
        model=_model_string(provider, model_id, variant),
        status=_CHILD_STATES.get(status, "stale"),
        started_ts=_seconds(row["time_created"]),
    )


def snapshot(now: float | None = None) -> list[Instance]:
    """Return the OpenCode sessions worth a row, with their subagents attached."""
    now = time.time() if now is None else now
    con = _connect()
    if con is None:
        _state.clear()
        return []
    try:
        sessions = _read_sessions(con)
        parts_of = lambda mid: _read_parts(con, mid)
        children: dict[str, list[str]] = {}
        for sid, row in sessions.items():
            if row["parent_id"]:
                children.setdefault(row["parent_id"], []).append(sid)
        out, state = [], {}
        for sid, row in sessions.items():
            if row["parent_id"]:
                continue                            # children hang under their head, never alone
            updated = _seconds(row["time_updated"])
            if updated is not None and now - updated > QUIET_KEEP_S:
                continue                            # gone quiet: a day-old session earns no row
            messages = _read_messages(con, sid)
            status, detail, since = _status_from(messages, parts_of, now)
            inst = _as_instance(sid, row, status, detail, since)
            inst.agents = [_child_agent(con, cid, sessions[cid], parts_of, now)
                           for cid in children.get(sid, [])]
            out.append(inst)
            state[sid] = _display_state(row, messages, parts_of, status, detail)
        _state.clear()
        _state.update(state)
        return out
    finally:
        con.close()