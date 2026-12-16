"""Collect Codex Desktop session metadata and hook-derived status.

Hooks are the state source. The documented app-server is used only to resolve a hook's
session id to a title and working directory; this module never requests turn or item data.
What differs between platforms (which codex to run, where the events are kept) is asked of
desktop.py.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import logging
import os
import atexit
import fcntl
import select
import subprocess
import threading
import time

import desktop
from apppaths import app_version, codex_events_file
from collector import Instance, clean_text

log = logging.getLogger("agent_farm.codex")
APP_SERVER_TIMEOUT_S = 5.0
METADATA_TTL_S = 20.0
EVENT_TAIL_BYTES = 2 * 1024 * 1024
BUSY_TTL_S = 15 * 60
WAITING_TTL_S = 30 * 60
ENDED_KEEP_S = 10 * 60          # how long a session that ended is still listed
QUIET_KEEP_S = 24 * 3600       # and one that says nothing: Codex may have gone without a SessionEnd
EVENTS_FILE = codex_events_file()

_BUSY_EVENTS = {"UserPromptSubmit", "PreModelRequest", "PostToolUse"}
_IDLE_EVENTS = {"Stop", "Interrupt"}
_ALLOWED_EVENTS = _BUSY_EVENTS | _IDLE_EVENTS | {"SessionStart", "PermissionRequest", "SessionEnd"}
_TERMINAL_SOURCES = {"cli", "exec"}      # a thread's source, when the command-line tool started it
_lock = threading.RLock()
_client: "AppServerClient | None" = None
_metadata_cache: dict[str, tuple[float, dict | None]] = {}
_wanted: dict[str, float] = {}         # the lookups still to make, {session id: the time asked at}
_resolver: threading.Thread | None = None
_server_retry_after = 0.0


class AppServerClient:
    """One persistent, metadata-only app-server connection."""

    def __init__(self, executable: str):
        self.executable = executable
        self.proc: subprocess.Popen | None = None
        self.buffer = bytearray()
        self.next_id = 0
        self.lock = threading.Lock()

    def _start(self) -> None:
        self.close()
        self.proc = subprocess.Popen(
            [self.executable, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        self.buffer.clear()
        response_id = 0
        self.proc.stdin.write((json.dumps({"method": "initialize", "id": response_id, "params": {
            "clientInfo": {"name": "agent_farm", "title": "agent-farm", "version": app_version() or "unknown"},
            "capabilities": {"experimentalApi": False},
        }}) + "\n").encode())
        self.proc.stdin.flush()
        deadline = time.monotonic() + APP_SERVER_TIMEOUT_S
        while True:
            response = self._read_message(deadline)
            if response.get("id") == response_id:
                break
        if response.get("error"):
            raise RuntimeError("app-server initialize failed")
        self._notify("initialized", {})
        self.next_id = 1

    def _notify(self, method: str, params: dict) -> None:
        if not self.proc or not self.proc.stdin:
            raise RuntimeError("app-server is not running")
        self.proc.stdin.write((json.dumps({"method": method, "params": params}) + "\n").encode())
        self.proc.stdin.flush()

    def _read_message(self, deadline: float) -> dict:
        if not self.proc or not self.proc.stdout:
            raise RuntimeError("app-server is not running")
        while time.monotonic() < deadline:
            newline = self.buffer.find(b"\n")
            if newline >= 0:
                line = bytes(self.buffer[:newline])
                del self.buffer[:newline + 1]
                try:
                    value = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(value, dict):
                    return value
                continue
            ready, _, _ = select.select([self.proc.stdout], [], [], max(0, deadline - time.monotonic()))
            if not ready:
                break
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            if not chunk:
                raise RuntimeError("app-server closed its output")
            self.buffer.extend(chunk)
        raise TimeoutError("app-server response timed out")

    def request(self, method: str, params: dict) -> dict:
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                self._start()
            if not self.proc or not self.proc.stdin:
                raise RuntimeError("app-server is not running")
            request_id = self.next_id
            self.next_id += 1
            self.proc.stdin.write((json.dumps({"method": method, "id": request_id, "params": params}) + "\n").encode())
            self.proc.stdin.flush()
            deadline = time.monotonic() + APP_SERVER_TIMEOUT_S
            while True:
                response = self._read_message(deadline)
                if response.get("id") == request_id:
                    return response

    def metadata(self, session_id: str) -> dict | None:
        result = self.request("thread/read", {"threadId": session_id, "includeTurns": False})
        if result.get("error"):
            return None
        thread = result.get("result", {}).get("thread")
        return thread if isinstance(thread, dict) else None

    def close(self) -> None:
        proc, self.proc = self.proc, None
        self.buffer.clear()
        if not proc:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=0.5)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except Exception:
                pass


def _app_server() -> AppServerClient | None:
    global _client
    with _lock:
        if _client and _client.proc and _client.proc.poll() is None:
            return _client
        if time.monotonic() < _server_retry_after:
            return None
        if _client:
            _client.close()
            _client = None
        executable = desktop.current().codex_executable()
        if not executable:
            return None
        _client = AppServerClient(executable)
        return _client


def _parse_time(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.timestamp()
    except (ValueError, OverflowError):
        return None


class _Events:
    """The events file, followed: each read takes in only what was written since the last one.
    The hook trims the file in place now and then, so what comes before the place reached is
    compared with what was there; when it is not the same, the file is read afresh."""

    def __init__(self, path):
        self.path = path
        self.latest: dict[str, dict] = {}       # each session's last event
        self.offset = 0
        self.before = b""                       # the bytes just before the offset

    def read(self, now: float) -> dict[str, dict]:
        try:
            with self.path.open("rb") as f:
                fcntl.flock(f, fcntl.LOCK_SH)   # never while the hook is trimming it
                size = f.seek(0, os.SEEK_END)
                f.seek(self.offset - len(self.before))
                if (size < self.offset or f.read(len(self.before)) != self.before
                        or not self.offset and size > EVENT_TAIL_BYTES):
                    self.latest, self.before = {}, b""
                    self.offset = max(0, size - EVENT_TAIL_BYTES)
                    f.seek(self.offset)
                    if self.offset:
                        self.offset += len(f.readline())        # the rest of a row cut in two
                raw = f.read(size - self.offset)
        except OSError:
            self.__init__(self.path)            # gone, so are its sessions
            return self.latest
        raw = raw[:raw.rfind(b"\n") + 1]        # a row still being written is for the next read
        if raw:
            self.offset += len(raw)
            self.before = (self.before + raw)[-256:]
            for line in raw.splitlines():
                self._take(line, now)
        return self.latest

    def _take(self, line: bytes, now: float) -> None:
        """The hook appends under a lock, so a later row is a later event, whatever its time
        says: the clock can be set back, and a time that cannot be read says nothing. Malformed
        rows are ignored fail-closed."""
        try:
            event = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(event, dict):
            return
        sid, name = event.get("session_id"), event.get("event")
        received = _parse_time(event.get("received_at"))
        if not isinstance(sid, str) or not sid or not isinstance(name, str) or name not in _ALLOWED_EVENTS:
            return
        prior = self.latest.get(sid)
        if name == "SessionStart" and event.get("source") == "compact" and prior:
            return                              # Codex shortened the conversation; the turn goes on
        invalid_time = received is None
        received = now if invalid_time else received
        self.latest[sid] = {"event": name, "turn_id": event.get("turn_id"),
                            "_approvals": _approvals_after(prior["_approvals"] if prior else {}, event, received),
                            "source": event.get("source"),
                            "_received_ts": received, "_invalid_time": invalid_time}


_events: _Events | None = None


def _read_events(now: float | None = None) -> dict[str, dict]:
    """Each session's last event among the recent ones."""
    global _events
    if _events is None or _events.path != EVENTS_FILE:
        _events = _Events(EVENTS_FILE)
    return _events.read(time.time() if now is None else now)


def _approvals_after(approvals: dict[str, float], event: dict, received: float) -> dict[str, float]:
    """The approvals still asked for after this event: {agent: when}, "" for the main agent.
    Tools run side by side, so one finishing (PostToolUse) does not say that another was
    approved. An agent's next model request does: Codex makes it once all its tools are done.
    Anything else of the main agent's (a prompt, the turn's end) leaves nothing to approve."""
    name, agent = event["event"], event.get("agent_id")
    agent = agent if isinstance(agent, str) else ""
    if name == "PermissionRequest":
        return {**approvals, agent: received}
    if name == "PostToolUse":
        return approvals
    if name == "PreModelRequest" or agent:
        return {a: t for a, t in approvals.items() if a != agent}
    return {}


def _event_status(event: dict, now: float) -> tuple[str, float]:
    name, since = event["event"], event["_received_ts"]
    age = now - since
    if event.get("_invalid_time") or age < -300:
        return "unknown", since
    asked = [t for t in event.get("_approvals", {}).values() if now - t <= WAITING_TTL_S]
    if asked:
        return "waiting", min(asked)
    if name in _BUSY_EVENTS:
        return ("unknown" if age > BUSY_TTL_S else "busy"), since
    if name == "PermissionRequest":
        return ("unknown" if age > WAITING_TTL_S else "waiting"), since
    if name == "SessionEnd":
        return "dead", since
    if name in _IDLE_EVENTS:
        return "idle", since
    return "unknown", since


def _session_ids(events: dict[str, dict], now: float) -> list[str]:
    """The sessions still worth a row."""
    return [sid for sid, e in events.items()
            if now - e["_received_ts"] <= (ENDED_KEEP_S if e["event"] == "SessionEnd" else QUIET_KEEP_S)]


def _read_metadata(session_id: str, now: float) -> dict | None:
    """What Codex last said about the session, at once. The lookup itself is left to a thread of
    its own when it is due: Codex can take seconds to answer, or never do, and the refresh that
    asks here is the one that shows the Claude sessions too."""
    global _resolver
    cached = _metadata_cache.get(session_id)
    if cached is None or now - cached[0] >= METADATA_TTL_S:
        with _lock:
            _wanted[session_id] = now
            if _resolver is None:
                _resolver = threading.Thread(target=_resolve_wanted, name="codex-titles", daemon=True)
                _resolver.start()
    return cached[1] if cached else None


def _resolve_wanted() -> None:
    """Make the lookups asked for, one after another, until there are none."""
    global _resolver
    while True:
        with _lock:
            if not _wanted:
                _resolver = None
                return
            session_id = next(iter(_wanted))
            now = _wanted.pop(session_id)
        try:
            _look_up(session_id, now)
        except Exception:
            old = _metadata_cache.get(session_id)          # asked again when that is due, not at once
            _metadata_cache[session_id] = (now, old[1] if old else None)
            log.exception("looking up a Codex session failed")


def _look_up(session_id: str, now: float) -> dict | None:
    """Ask Codex about the session, and wait for the answer."""
    global _client, _server_retry_after
    cached = _metadata_cache.get(session_id)
    if cached and now - cached[0] < METADATA_TTL_S:
        return cached[1]
    client = _app_server()
    metadata = cached[1] if cached else None    # what it last said, when it cannot say now
    if client:
        try:
            metadata = client.metadata(session_id)
        except Exception as exc:
            log.debug("Codex metadata unavailable (%s)", type(exc).__name__)
            with _lock:
                if _client:
                    _client.close()
                    _client = None
                _server_retry_after = time.monotonic() + METADATA_TTL_S
    _metadata_cache[session_id] = (now, metadata)
    return metadata


def _synthetic_pid(thread_id: str) -> int:
    number = int.from_bytes(hashlib.blake2s(thread_id.encode(), digest_size=4).digest(), "big")
    return 2_000_000_000 + number % 147_000_000


def _as_instance(session_id: str, event: dict, thread: dict | None, now: float) -> Instance:
    name = clean_text(thread.get("name")) if isinstance(thread, dict) else ""
    cwd = thread.get("cwd", "") if isinstance(thread, dict) else ""
    state, status_since = _event_status(event, now)
    if not isinstance(cwd, str):
        cwd = ""
    visible_state = state if thread and name else "unknown"
    source = thread.get("source") if isinstance(thread, dict) else None     # a string, or an object for some
    in_terminal = isinstance(source, str) and source in _TERMINAL_SOURCES
    short_id = session_id[-8:].lstrip("_-") or session_id[-8:]
    return Instance(
        pid=_synthetic_pid(session_id), session_id=session_id,
        name=name or f"Codex session {short_id}", cwd=cwd,
        kind="codex", entrypoint="codex-cli" if in_terminal else "codex-desktop", started_at=None,
        status=visible_state, status_since=status_since, alive=visible_state != "dead",
    )


def snapshot(now: float | None = None) -> list[Instance]:
    """Return locally observable Codex sessions, with unknown states retained locally."""
    now = time.time() if now is None else now
    events = _read_events(now)
    out = []
    for session_id in _session_ids(events, now):
        thread = _read_metadata(session_id, now)
        inst = _as_instance(session_id, events[session_id], thread, now)
        if events[session_id]["event"] == "SessionEnd" and inst.status == "unknown":
            continue                        # over, and without a title: deleted, or never given one
        out.append(inst)
    return out


def refresh_once() -> None:
    """Look up every session now and wait for it (the collector's one-shot dump)."""
    now = time.time()
    for session_id in _session_ids(_read_events(now), now):
        _look_up(session_id, now)


def close() -> None:
    """Stop the persistent app-server process during application shutdown."""
    global _client
    with _lock:
        if _client:
            _client.close()
            _client = None


atexit.register(close)
