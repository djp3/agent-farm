"""Collect Codex Desktop session metadata and hook-derived status.

Hooks are the state source. The documented app-server is used only to resolve a hook's
session id to a title and working directory; this module never requests turn or item data.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import atexit
from pathlib import Path
import select
import shutil
import subprocess
import threading
import time

from collector import Instance, clean_text

log = logging.getLogger("agent_farm.codex")
APP_SERVER_TIMEOUT_S = 5.0
METADATA_TTL_S = 20.0
EVENT_TAIL_BYTES = 2 * 1024 * 1024
BUSY_TTL_S = 15 * 60
WAITING_TTL_S = 30 * 60
EVENTS_FILE = Path(os.environ.get("AGENT_FARM_CODEX_EVENTS_FILE") or
                   Path.home() / "Library" / "Application Support" / "agent-farm" / "codex-events.jsonl")
PILOT_EVENTS_FILE = Path.home() / "Library" / "Application Support" / "agent-farm" / "codex-hook-pilot.jsonl"

_BUSY_EVENTS = {"UserPromptSubmit", "PreModelRequest", "PostToolUse"}
_IDLE_EVENTS = {"Stop", "Interrupt"}
_ALLOWED_EVENTS = _BUSY_EVENTS | _IDLE_EVENTS | {"SessionStart", "PermissionRequest", "SessionEnd"}
_lock = threading.RLock()
_client: "AppServerClient | None" = None
_metadata_cache: dict[str, tuple[float, dict | None]] = {}
_server_retry_after = 0.0


def _codex_executable() -> str | None:
    bundled_paths = (
        Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
        Path.home() / "Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
    )
    for bundled in bundled_paths:
        if bundled.is_file():
            return str(bundled)
    return shutil.which("codex")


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
            "clientInfo": {"name": "agent_farm", "title": "agent-farm", "version": "0.2.38"},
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
        executable = _codex_executable()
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


def _read_events(now: float | None = None) -> dict[str, dict]:
    """Read recent metadata-only hook events; malformed rows are ignored fail-closed."""
    now = time.time() if now is None else now
    latest: dict[str, dict] = {}
    for path in (PILOT_EVENTS_FILE, EVENTS_FILE):
        try:
            with path.open("rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - EVENT_TAIL_BYTES))
                raw = f.read(EVENT_TAIL_BYTES)
            if size > EVENT_TAIL_BYTES:
                first_newline = raw.find(b"\n")
                raw = raw[first_newline + 1:] if first_newline >= 0 else b""
        except OSError:
            continue
        for line in raw.splitlines():
            try:
                event = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(event, dict):
                continue
            sid, name = event.get("session_id"), event.get("event")
            received = _parse_time(event.get("received_at"))
            if not isinstance(sid, str) or not sid or name not in _ALLOWED_EVENTS:
                continue
            invalid_time = received is None
            received = now if invalid_time else received
            prior = latest.get(sid)
            if prior is None or received >= prior["_received_ts"]:
                latest[sid] = {"event": name, "turn_id": event.get("turn_id"),
                               "source": event.get("source"), "received_at": event["received_at"],
                               "_received_ts": received, "_invalid_time": invalid_time}
    return latest


def _event_status(event: dict, now: float) -> tuple[str, float]:
    name, since = event["event"], event["_received_ts"]
    age = now - since
    if event.get("_invalid_time") or age < -300:
        return "unknown", since
    if name in _BUSY_EVENTS:
        return ("unknown" if age > BUSY_TTL_S else "busy"), since
    if name == "PermissionRequest":
        return ("unknown" if age > WAITING_TTL_S else "waiting"), since
    if name == "SessionEnd":
        return "dead", since
    if name in _IDLE_EVENTS:
        return "idle", since
    return "unknown", since


def _session_ids(events: dict[str, dict]) -> list[str]:
    return list(events)


def _read_metadata(session_id: str, now: float) -> dict | None:
    global _client, _server_retry_after
    cached = _metadata_cache.get(session_id)
    if cached and now - cached[0] < METADATA_TTL_S:
        return cached[1]
    client = _app_server()
    metadata = None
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
    short_id = session_id[-8:].lstrip("_-") or session_id[-8:]
    return Instance(
        pid=_synthetic_pid(session_id), session_id=session_id,
        name=name or f"Codex session {short_id}", cwd=cwd,
        kind="codex", entrypoint="codex-desktop", started_at=None,
        status=visible_state, status_since=status_since, alive=visible_state != "dead",
    )


def snapshot(now: float | None = None) -> list[Instance]:
    """Return locally observable Codex sessions, with unknown states retained locally."""
    now = time.time() if now is None else now
    events = _read_events(now)
    out = []
    for session_id in _session_ids(events):
        thread = _read_metadata(session_id, now)
        out.append(_as_instance(session_id, events[session_id], thread, now))
    return out


def close() -> None:
    """Stop the persistent app-server process during application shutdown."""
    global _client
    with _lock:
        if _client:
            _client.close()
            _client = None


atexit.register(close)
