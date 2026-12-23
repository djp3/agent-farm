"""
Passive collector for Claude Code and Codex Desktop sessions on this machine.

Everything here is read-only. Claude Code already writes:
  ~/.claude/sessions/<pid>.json                      live registry (status busy|idle)
  ~/.claude/projects/<slug>/<sessionId>.jsonl        transcript
  ~/.claude/projects/<slug>/<sessionId>/subagents/   one .jsonl + .meta.json per subagent
  ~/.claude/teams/session-<id8>/config.json          team membership (lead + teammates)
The computer's session host (desktop.py) says which tab or window holds each session, and the
process table shows the shells Claude Code is running commands in, as children of the
session's process.

Claude collection reads its existing registries and transcripts. Codex collection reads
metadata-only lifecycle events from its optional hooks and asks the documented app-server only
for titles and working folders by exact observed session id. It never requests Codex conversation
items or transcript data. Neither integration sends input to an agent.
"""
from __future__ import annotations

import glob
import json
import logging
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from datetime import datetime
from pathlib import Path

from apppaths import log_dir
from typing import Optional, Sequence

import desktop
from helpers import Debounce as _Debounce
from helpers import fmt_age

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None

CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
SESSIONS_DIR = CLAUDE_DIR / "sessions"
PROJECTS_DIR = CLAUDE_DIR / "projects"
TEAMS_DIR = CLAUDE_DIR / "teams"
LOG_DIR = log_dir()  # logs/ next to the code, or where the platform keeps the packaged app's

log = logging.getLogger("agent_farm.collector")


class ErrorCounter(logging.Handler):
    """Counts WARNING+ records so the UI can show a terse badge. Keeps timestamps so the
    badge can reflect *recent* problems and clear when things have been quiet."""
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.count = 0
        self._when: list[float] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.count += 1
        self._when.append(record.created)
        del self._when[:-500]

    def recent(self, window_s: float = 600.0) -> int:
        cutoff = time.time() - window_s
        return sum(1 for t in self._when if t >= cutoff)


def setup_logging(filename: str = "agent-farm.log", level: int = logging.INFO) -> Path:
    """Send everything under the 'monitor' logger to logs/<filename> (rotating, 1 MB x 3)."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / filename
    root = logging.getLogger("agent_farm")
    if not any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        h = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3)
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
        root.addHandler(h)
    root.setLevel(level)
    root.propagate = False
    return path


_debounce = _Debounce()

# ---- git repo lookup, cached per folder ------------------------------------ #
GIT_TTL_S = 60.0
# A folder git cannot read yet (macOS holds the call while it asks the user for Files and
# Folders access, so it times out) is retried rarely and mentioned in the log rarely.
GIT_NO_ACCESS_TTL_S = 300.0
_git_cache: dict[str, tuple[float, dict, float]] = {}
_git_debounce = _Debounce(every_s=900)


# ps by absolute path, so nothing is resolved through a PATH entry that a user-level process
# could write to. Which git runs is the platform's to say (desktop.py).
PS = "/bin/ps"
_git_path: Optional[str] = None          # resolved once; "" means no usable git


def find_git() -> str:
    """The git this computer's Desktop finds, else ''."""
    return desktop.current().find_git()


def git_path() -> str:
    global _git_path
    if _git_path is None:
        _git_path = find_git()
        log.info("git: %s", _git_path or "not found")
    return _git_path


def _git(cwd: str, *args: str) -> str:
    r = subprocess.run([git_path(), "-C", cwd, *args], capture_output=True, text=True, timeout=2)
    return r.stdout.strip() if r.returncode == 0 else ""


def git_info(cwd: str) -> dict:
    """{'root', 'repo', 'remote', 'branch'} for the repository containing cwd, or {} if none.
    Cached for GIT_TTL_S so the per-second collector never shells out repeatedly."""
    if not cwd or not os.path.isdir(cwd):
        return {}
    now = time.time()
    hit = _git_cache.get(cwd)
    if hit and now - hit[0] < hit[2]:
        return hit[1]
    info: dict = {}
    ttl = GIT_TTL_S
    if not git_path():                    # nothing to run; the detail pane says what to install
        _git_cache[cwd] = (now, {"error": "no git"}, GIT_NO_ACCESS_TTL_S)
        return _git_cache[cwd][1]
    try:
        root = _git(cwd, "rev-parse", "--show-toplevel")
        if root:
            remote = _git(cwd, "remote", "get-url", "origin")
            if remote.endswith(".git"):
                remote = remote[:-4]
            # A linked worktree has its own git dir but shares the main checkout's
            # common dir; when the two differ, this is a worktree of that main repo.
            git_dir = os.path.abspath(os.path.join(cwd, _git(cwd, "rev-parse", "--git-dir") or ".git"))
            common = os.path.abspath(os.path.join(cwd, _git(cwd, "rev-parse", "--git-common-dir") or ".git"))
            worktree = os.path.normpath(git_dir) != os.path.normpath(common)
            main_root = os.path.dirname(common) if worktree else ""
            info = {
                "root": root,
                "repo": os.path.basename(root),
                "remote": remote,
                "branch": _git(cwd, "rev-parse", "--abbrev-ref", "HEAD"),
                "worktree": worktree,
                "main_repo": os.path.basename(main_root) if worktree else "",
                "main_root": main_root,
                "claude_worktree": worktree and "/.claude/worktrees/" in root + "/",
            }
    except subprocess.TimeoutExpired:
        info, ttl = {"error": "no access"}, GIT_NO_ACCESS_TTL_S
        if _git_debounce.ok(("git-access", cwd)):
            log.warning("git lookup timed out in %s: %s", cwd, desktop.current().git_timeout_cause)
    except Exception as e:
        if _debounce.ok(("git", cwd)):
            log.warning("git lookup failed in %s: %r", cwd, e)
    _git_cache[cwd] = (now, info, ttl)
    return info

# How long a subagent transcript may sit unchanged and still count as running.
SUBAGENT_RUNNING_GRACE_S = 90
# A subagent whose transcript ends mid tool-call but has been silent this long is 'stale'.
SUBAGENT_STALE_S = 15 * 60
# A stale subagent silent this long is not coming back: it moves to the archive, a log.
STALE_ARCHIVE_S = 24 * 3600
_TEAMMATE_RE = re.compile(r'<teammate-message[^>]*\bteammate_id="([^"]+)"')
# Claude Code runs every command it is asked for (Bash tool, monitors) as a child of its own
# process: `<shell> -c "source …/shell-snapshots/snapshot-… && … eval '<command>' …"`. The
# snapshot path tells those shells from the MCP servers and helpers it also starts.
SHELL_MARK = "/shell-snapshots/snapshot-"
_EVAL_RE = re.compile(r"\beval '((?:[^']|'\"'\"')*)'")
COMMANDS_KEPT = 200        # recent commands per transcript, to name the shells running them
# A command issued this long after its shell started is a later run of the same command.
SHELL_ISSUE_SLACK_S = 10
# On first open, only read this much from the end of a large transcript.
FIRST_READ_TAIL_BYTES = 3 * 1024 * 1024


def _parse_ts(s: Optional[str]) -> Optional[float]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# C0 controls except newline and tab, DEL, C1 controls, and the Unicode bidi controls that
# can make text render misleadingly. Everything shown comes from files another program
# wrote, and the UI is a terminal: an assistant message containing ESC ] 52 ; ... would
# otherwise travel through Textual untouched and rewrite the clipboard.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\x80-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")


def clean_text(s) -> str:
    """Text from a transcript, registry, meta file or iTerm2, made safe to put on screen."""
    if not s:
        return ""
    if not isinstance(s, str):
        s = str(s)
    return _CONTROL_RE.sub("", s)


def _first_line(s: str, n: int = 160) -> str:
    s = (s or "").strip().replace("\r", "")
    s = s.split("\n", 1)[0]
    return (s[: n - 1] + "…") if len(s) > n else s


def _tool_summary(name: str, inp: dict) -> str:
    """One line describing a tool call, preferring the model's own description."""
    if not isinstance(inp, dict):
        return name
    for key in ("description", "pattern", "command", "file_path", "query", "prompt", "url", "skill"):
        v = inp.get(key)
        if isinstance(v, str) and v.strip():
            return _first_line(v, 120)
    return name


# --------------------------------------------------------------------------- #
# Transcript tailing
# --------------------------------------------------------------------------- #
@dataclass
class TranscriptState:
    path: Path
    offset: int = 0
    partial: bytes = b""              # bytes, so a UTF-8 char split across reads survives
    size: int = 0
    mtime: float = 0.0

    title: str = ""
    git_branch: str = ""
    cwd: str = ""
    model: str = ""
    effort: str = ""                   # effort level on the latest assistant row (high, xhigh, …)
    last_prompt: str = ""
    last_prompt_ts: Optional[float] = None
    last_text: str = ""
    last_text_ts: Optional[float] = None
    last_ts: Optional[float] = None
    last_row_kind: str = ""            # 'text' | 'tool_use' | 'tool_result' | 'prompt' | other
    pending_tools: dict = field(default_factory=dict)   # tool_use_id -> (name, summary, ts)
    permission_pending: bool = False
    permission_ts: Optional[float] = None
    away_summary: str = ""
    context_tokens: int = 0
    cost_usd: float = 0.0
    queued: list = field(default_factory=list)          # [{"content", "ts"}] prompts typed while busy
    spawns: dict = field(default_factory=dict)          # agent_id -> {name, description, ts}
    finished_agents: dict = field(default_factory=dict) # teammate name -> when its last reply arrived
    commands: dict = field(default_factory=dict)        # command -> (summary, ts), latest issue last
    bad_rows: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    # ---- incremental read -------------------------------------------------
    def poll(self) -> bool:
        """Read any new bytes. Returns True if something changed."""
        try:
            st = self.path.stat()
        except FileNotFoundError:
            return False
        if st.st_size == self.size and st.st_mtime == self.mtime:
            return False
        self.mtime = st.st_mtime
        if st.st_size < self.offset:            # truncated/rotated: start over
            self.offset, self.partial = 0, b""
        try:
            with self.path.open("rb") as f:
                if self.offset == 0 and st.st_size > FIRST_READ_TAIL_BYTES:
                    f.seek(st.st_size - FIRST_READ_TAIL_BYTES)
                    f.readline()                 # drop the partial first line
                    self.offset = f.tell()
                else:
                    f.seek(self.offset)
                data = f.read()
                self.offset = f.tell()
        except OSError:                          # removed between stat() and open()
            return False
        self.size = st.st_size
        lines = (self.partial + data).split(b"\n")
        self.partial = lines.pop()               # b'' or an incomplete trailing line
        before = self.bad_rows
        with self.lock:
            for raw in lines:
                if not raw.strip():
                    continue
                try:
                    self._ingest(raw.decode("utf-8", errors="replace"))
                except Exception as e:           # one malformed row must not poison the rest
                    self.bad_rows += 1
                    if _debounce.ok(("ingest", str(self.path))):
                        # Never the row itself: transcripts carry prompts and pasted text.
                        log.warning("bad transcript row in %s: %r (%d bytes)", self.path.name, e, len(raw))
        if self.bad_rows > before and _debounce.ok(("badrows", str(self.path))):
            log.warning("%d malformed row(s) skipped in %s (total %d)",
                        self.bad_rows - before, self.path.name, self.bad_rows)
        return True

    def _ingest(self, line: str) -> None:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            self.bad_rows += 1
            return
        if not isinstance(row, dict):
            self.bad_rows += 1
            return
        t = row.get("type")
        ts = _parse_ts(row.get("timestamp"))
        if ts:
            self.last_ts = ts
        if row.get("gitBranch"):
            self.git_branch = row["gitBranch"]
        if row.get("cwd"):
            self.cwd = row["cwd"]

        if t == "custom-title":
            self.title = clean_text(row.get("customTitle")) or self.title
        elif t == "last-prompt":
            lp = clean_text(row.get("lastPrompt"))
            if lp and not self._note_teammate_messages(lp, ts) and not lp.startswith("<"):
                self.last_prompt = lp
        elif t == "user":
            self._ingest_user(row, ts)
        elif t == "assistant":
            self._ingest_assistant(row, ts)
        elif t == "attachment":
            att = row.get("attachment") or {}
            ev = att.get("hookEvent") or ""
            if ev == "PermissionRequest":
                self.permission_pending, self.permission_ts = True, ts
            elif ev in ("PostToolUse", "UserPromptSubmit", "Stop", "SessionEnd"):
                self.permission_pending = False
        elif t == "system":
            if row.get("subtype") == "away_summary":
                self.away_summary = clean_text(row.get("content"))
        elif t == "cost-state":
            try:
                self.cost_usd = float(row.get("totalCostUSD") or 0)
            except (TypeError, ValueError):
                pass
        elif t == "queue-operation":
            # enqueue: user typed while busy. dequeue: oldest item starts a turn (no content
            # in the row). remove: a specific item was absorbed mid-turn or deleted.
            # popAll: everything was consumed at once.
            op = row.get("operation")
            c = clean_text(row.get("content"))
            if op == "enqueue":
                self.queued.append({"content": c, "ts": ts})
            elif op == "dequeue":
                if self.queued:
                    self.queued.pop(0)
            elif op == "remove":
                idx = next((k for k, q in enumerate(self.queued) if q["content"] == c), 0 if self.queued else None)
                if idx is not None:
                    self.queued.pop(idx)
            elif op == "popAll":
                self.queued.clear()

    def _ingest_user(self, row: dict, ts: Optional[float]) -> None:
        msg = row.get("message") or {}
        content = msg.get("content")
        if isinstance(content, str):
            relay = self._note_teammate_messages(content, ts)
            if not row.get("isMeta") and not relay and not content.startswith("<"):
                self.last_prompt, self.last_prompt_ts = clean_text(content), ts
                self.last_row_kind = "prompt"
                self.permission_pending = False
            return
        if not isinstance(content, list):
            return
        for c in content:
            if not isinstance(c, dict):
                continue
            ct = c.get("type")
            if ct == "tool_result":
                self.pending_tools.pop(c.get("tool_use_id"), None)
                self.last_row_kind = "tool_result"
                self.permission_pending = False
            elif ct == "text" and not row.get("isMeta"):
                txt = c.get("text") or ""
                relay = self._note_teammate_messages(txt, ts)
                if txt and not relay and not txt.startswith("<"):
                    self.last_prompt, self.last_prompt_ts = clean_text(txt), ts
                    self.last_row_kind = "prompt"
        tur = row.get("toolUseResult")
        if isinstance(tur, dict) and tur.get("status") == "teammate_spawned":
            aid = tur.get("agent_id") or tur.get("teammate_id") or ""
            self.spawns[aid.split("@")[0]] = {
                "name": clean_text(tur.get("name")),
                "description": "",
                "ts": ts,
            }

    def _note_teammate_messages(self, text: str, ts: Optional[float] = None) -> bool:
        """A <teammate-message teammate_id="X"> in the head's transcript means X reported
        back at that moment. Teammates stay resident and can be given more work, so the
        time is kept, not just the fact: X counts as finished only until its own transcript
        changes again. Returns True if the text is such a relay (so it is not shown as the
        user's prompt)."""
        if text and "teammate-message" in text:
            when = ts or time.time()
            for name in _TEAMMATE_RE.findall(text):
                self.finished_agents[name] = max(when, self.finished_agents.get(name, 0.0))
            return True
        return False

    def _ingest_assistant(self, row: dict, ts: Optional[float]) -> None:
        msg = row.get("message") or {}
        if not isinstance(msg, dict):
            return
        if msg.get("model"):
            self.model = msg["model"]
        eff = row.get("perTurnEffort") or row.get("effort")
        if isinstance(eff, str) and eff:
            self.effort = eff
        usage = msg.get("usage") or {}
        if usage:
            self.context_tokens = (
                int(usage.get("input_tokens") or 0)
                + int(usage.get("cache_read_input_tokens") or 0)
                + int(usage.get("cache_creation_input_tokens") or 0)
            )
        content = msg.get("content")
        if not isinstance(content, list):            # a plain-string assistant message
            if isinstance(content, str) and content.strip():
                self.last_text, self.last_text_ts = clean_text(content), ts
                self.last_row_kind = "text"
            return
        for c in content:
            if not isinstance(c, dict):
                continue
            ct = c.get("type")
            if ct == "text":
                txt = c.get("text") or ""
                if txt.strip():
                    self.last_text, self.last_text_ts = clean_text(txt), ts
                    self.last_row_kind = "text"
            elif ct == "tool_use":
                name = c.get("name") or "?"
                inp = c.get("input") or {}
                self.pending_tools[c.get("id")] = (clean_text(name), clean_text(_tool_summary(name, inp)), ts)
                self.last_row_kind = "tool_use"
                cmd = inp.get("command") if isinstance(inp, dict) else None
                if isinstance(cmd, str) and cmd:
                    self.commands.pop(cmd, None)
                    self.commands[cmd] = (clean_text(_tool_summary(name, inp)), ts)
                    if len(self.commands) > COMMANDS_KEPT:
                        del self.commands[next(iter(self.commands))]
                if name in ("Agent", "Task") and isinstance(inp, dict):
                    nm = clean_text(inp.get("name"))
                    if nm:
                        self.spawns.setdefault(nm, {}).update(
                            {"name": nm, "description": clean_text(inp.get("description")), "ts": ts}
                        )

    # ---- derived ----------------------------------------------------------
    @property
    def current_tool(self) -> Optional[tuple]:
        with self.lock:                          # the worker thread mutates pending_tools
            vals = list(self.pending_tools.values())
        if not vals:
            return None
        return max(vals, key=lambda v: v[2] or 0)


_tails: dict[str, TranscriptState] = {}


def tail_for(path: Path) -> TranscriptState:
    key = str(path)
    st = _tails.get(key)
    if st is None:
        st = _tails[key] = TranscriptState(path=path)
    st.poll()
    return st


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class Shell:
    """A command Claude Code is running in a shell of its own: a background command, a
    monitor, or a foreground command still in progress."""
    pid: int
    started: float
    command: str                     # as the shell was given it
    label: str = ""                  # the model's description of it, from the transcript
    owner: str = ""                  # agent_id of the subagent that issued it; "" for the head
    owner_name: str = ""             # that subagent's name
    stale: bool = False              # still running, but the agent that started it has stopped


def _shell_command(script: str) -> str:
    """The command inside Claude Code's wrapper, with the shell's quoting of single quotes
    undone; the whole script if the wrapper ever changes shape."""
    m = _EVAL_RE.search(script or "")
    return clean_text(m.group(1).replace("'\"'\"'", "'") if m else script)


@dataclass
class Agent:
    """A subagent / teammate under a head session."""
    agent_id: str
    name: str
    agent_type: str = ""
    description: str = ""
    model: str = ""
    color: str = ""
    status: str = "unknown"          # running | shell | dormant | stale | starting | archived
    archived: bool = False           # from an earlier run of this session: a log, not a live teammate
    stopped: bool = False            # archived because it stopped mid-task a day ago, in this run
    transcript: Optional[TranscriptState] = None
    started_ts: Optional[float] = None
    last_activity: Optional[float] = None
    shells: list[Shell] = field(default_factory=list)   # the commands it issued that are still running

    @property
    def activity(self) -> str:
        t = self.transcript
        if not t:
            return self.description
        if self.status == "running" and t.current_tool:
            name, summ, _ = t.current_tool
            return f"{name}: {summ}"
        if t.last_text:
            return _first_line(t.last_text)
        return self.description

    @property
    def last_ts(self) -> Optional[float]:
        return self.transcript.last_ts if self.transcript else None


@dataclass
class Instance:
    """A head agent session: one per terminal tab or desktop-app conversation."""
    pid: int
    session_id: str = ""
    name: str = ""
    cwd: str = ""
    kind: str = ""
    entrypoint: str = ""             # cli, claude-desktop, codex-desktop or codex-cli
    started_at: Optional[float] = None
    status: str = "unknown"          # busy | idle | shell | waiting | dead | unknown
    status_detail: str = ""
    status_since: Optional[float] = None
    alive: bool = True
    tty: str = ""
    host_session: str = ""           # the tab or window that holds it, as its SessionHost names it
    host_title: str = ""
    transcript: Optional[TranscriptState] = None
    agents: list[Agent] = field(default_factory=list)
    git: dict = field(default_factory=dict)      # from git_info(cwd); {} when not a repository
    shells: list[Shell] = field(default_factory=list)   # every shell under the process, subagents' too

    @property
    def own_shells(self) -> list[Shell]:
        return [s for s in self.shells if not s.owner]

    @property
    def is_app(self) -> bool:
        """Running inside the Claude desktop app rather than a terminal."""
        return self.entrypoint == "claude-desktop"

    @property
    def is_codex(self) -> bool:
        """A Codex session, observed through its lifecycle hooks."""
        return self.entrypoint in ("codex-desktop", "codex-cli")

    @property
    def is_codex_app(self) -> bool:
        """Running inside Codex Desktop rather than a terminal."""
        return self.entrypoint == "codex-desktop"

    @property
    def is_opencode(self) -> bool:
        """An OpenCode session, observed through its read-only SQLite database."""
        return self.entrypoint == "opencode"

    @property
    def project(self) -> str:
        return Path(self.cwd).name if self.cwd else ""

    @property
    def branch(self) -> str:
        b = (self.transcript.git_branch if self.transcript else "") or self.git.get("branch", "")
        return "" if b == "HEAD" else b          # "HEAD" means "not a git repo" here

    @property
    def activity(self) -> str:
        t = self.transcript
        if not t:
            if self.is_opencode:
                return self._opencode_activity()
            return ""
        if self.status == "waiting":
            return self.status_detail
        if self.status == "busy":
            if t.current_tool:
                name, summ, _ = t.current_tool
                return f"{name}: {summ}"
            return "thinking…" if not t.last_text else _first_line(t.last_text)
        if t.last_text:
            return _first_line(t.last_text)
        return ""

    def _opencode_activity(self) -> str:
        """One line from what OpenCode's database persisted about this session: the question
        it waits on, the tool it runs, its newest message, or a placeholder when it is busy
        with nothing to show yet."""
        from opencode_sessions import display_state    # late: that module imports this one
        st = display_state(self.session_id)
        if self.status == "waiting":
            return self.status_detail
        tool = st.get("tool")
        if tool:
            return f"{tool[0]}: {tool[1]}"
        if st.get("last_text"):
            return _first_line(st["last_text"])
        if self.status == "busy":
            return "thinking…"
        return ""

    @property
    def last_prompt(self) -> str:
        return _first_line(self.transcript.last_prompt, 200) if self.transcript else ""

    @property
    def model(self) -> str:
        return self.transcript.model if self.transcript else ""


# --------------------------------------------------------------------------- #
# Collector
# --------------------------------------------------------------------------- #
class Collector:
    def __init__(self):
        self.host = desktop.current().session_host()
        self._transcript_paths: dict[str, Path] = {}
        # Textual's "exclusive" thread workers are only flagged as cancelled, they keep
        # running, so a slow tick would otherwise overlap the next ones over shared state.
        self._busy = threading.Lock()

    def start(self) -> None:
        """Begin background work the app needs: the session host's (the Mac's iTerm2 tab map)."""
        self.host.start()

    # ---- helpers ----------------------------------------------------------
    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def _find_transcript(self, session_id: str, cwd: str) -> Optional[Path]:
        p = self._transcript_paths.get(session_id)
        if p and p.exists():
            return p
        if cwd:
            slug = re.sub(r"[^A-Za-z0-9]", "-", cwd)
            cand = PROJECTS_DIR / slug / f"{session_id}.jsonl"
            if cand.exists():
                self._transcript_paths[session_id] = cand
                return cand
        hits = glob.glob(str(PROJECTS_DIR / "*" / f"{session_id}.jsonl"))
        if hits:
            self._transcript_paths[session_id] = Path(hits[0])
            return Path(hits[0])
        return None

    @staticmethod
    def _ttys_for(pids: list[int], procs: Sequence[desktop.Proc] = ()) -> dict[int, str]:
        """pid -> /dev/ttysNNN, from the process table where it says, and for the rest via
        one `ps` call. (psutil caches the tty table at first use, so terminals opened
        after the monitor started would come back empty.)"""
        told = {p.pid: p.tty for p in procs if p.tty is not None}
        m = {pid: told[pid] for pid in pids if told.get(pid)}
        pids = [pid for pid in pids if pid not in told]
        if not pids:
            return m
        try:
            out = subprocess.run(
                [PS, "-o", "pid=,tty=", "-p", ",".join(str(p) for p in pids)],
                capture_output=True, text=True, timeout=2,
            ).stdout
        except Exception as e:
            if _debounce.ok("ps-tty"):
                log.warning("ps tty lookup failed: %r", e)
            return m
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0].isdigit() and parts[1] not in ("?", "??", "-"):
                m[int(parts[0])] = "/dev/" + parts[1]
        return m


    def _agents_for(self, inst: Instance, transcript: Optional[Path]) -> list[Agent]:
        agents: list[Agent] = []
        if transcript is None:
            return agents
        sub_dir = transcript.parent / inst.session_id / "subagents"
        now = time.time()
        proc_start = inst.started_at or 0.0      # the current process; earlier runs' agents are logs
        if sub_dir.is_dir():
            for meta_path in sorted(sub_dir.glob("agent-*.meta.json")):
                jsonl = meta_path.with_name(meta_path.name.replace(".meta.json", ".jsonl"))
                try:
                    meta = json.loads(meta_path.read_text())
                except Exception:
                    meta = {}
                agent_id = meta_path.name[len("agent-"):-len(".meta.json")]
                tail = tail_for(jsonl) if jsonl.exists() else None
                a = Agent(
                    agent_id=agent_id,
                    name=clean_text(meta.get("name") or meta.get("agentType")) or agent_id,   # unnamed agents show their type
                    agent_type=clean_text(meta.get("agentType")),
                    description=clean_text(meta.get("description")),
                    model=clean_text(meta.get("model")),
                    color=meta.get("color") or "",
                    transcript=tail,
                )
                try:
                    a.started_ts = meta_path.stat().st_mtime
                except FileNotFoundError:
                    pass
                a.last_activity = max(tail.mtime if tail else 0.0, a.started_ts or 0.0) or None
                if inst.transcript:
                    sp = inst.transcript.spawns.get(a.name) or {}
                    a.description = a.description or sp.get("description", "")
                # Teammates live inside the head process. Anything last active before this
                # process started belongs to an earlier run and cannot be woken again.
                a.archived = (not inst.alive) or bool(
                    proc_start and a.last_activity and a.last_activity < proc_start)
                if a.archived:
                    a.status = "archived"
                elif tail is None:
                    a.status = "starting"
                elif inst.transcript and tail.mtime <= inst.transcript.finished_agents.get(a.name, -1.0) + 1.0:
                    a.status = "dormant"         # reported back and silent since; reusable by the head
                else:
                    age = now - tail.mtime
                    mid_work = tail.last_row_kind in ("tool_use", "tool_result", "prompt")
                    if age < SUBAGENT_RUNNING_GRACE_S:
                        a.status = "running"
                    elif mid_work and age < SUBAGENT_STALE_S:
                        a.status = "running"     # a long tool call can be silent for minutes
                    elif mid_work and age < STALE_ARCHIVE_S:
                        a.status = "stale"       # silent too long mid tool-call: killed or crashed?
                    elif mid_work:
                        a.status, a.archived, a.stopped = "archived", True, True
                    else:
                        a.status = "dormant"
                agents.append(a)

        # Team config: members other than the lead (present when a team is formed).
        team_cfg = TEAMS_DIR / f"session-{inst.session_id[:8]}" / "config.json"
        if team_cfg.exists():
            try:
                cfg = json.loads(team_cfg.read_text())
                lead = cfg.get("leadAgentId")
                known = {a.name for a in agents}
                for m in cfg.get("members") or []:
                    if m.get("agentId") == lead or m.get("name") in known:
                        continue
                    agents.append(Agent(
                        agent_id=m.get("agentId") or m.get("name") or "?",
                        name=clean_text(m.get("name")) or "?",
                        agent_type=clean_text(m.get("agentType")),
                        description=clean_text(f"teammate ({m.get('backendType', '')})"),
                        status="running" if inst.alive else "archived",
                        archived=not inst.alive,
                        started_ts=(m.get("joinedAt") or 0) / 1000 or None,
                    ))
            except Exception:
                pass
        agents.sort(key=lambda a: a.started_ts or 0)
        return agents

    # ---- main entry -------------------------------------------------------
    def snapshot(self) -> Optional[list[Instance]]:
        """One pass over the registry, transcripts and processes. Returns None when the
        previous pass is still running, so callers simply skip that tick."""
        if not self._busy.acquire(blocking=False):
            return None
        try:
            return self._snapshot_locked()
        finally:
            self._busy.release()

    def _snapshot_locked(self) -> list[Instance]:
        instances: dict[int, Instance] = {}
        now = time.time()

        for f in sorted(SESSIONS_DIR.glob("*.json")):
            try:
                reg = json.loads(f.read_text())
                pid = int(reg.get("pid") or f.stem.split(".")[0])
            except Exception as e:
                if _debounce.ok(("registry", f.name)):
                    log.warning("unreadable registry file %s: %r", f.name, e)
                continue
            inst = Instance(
                pid=pid,
                session_id=reg.get("sessionId") or "",
                name=clean_text(reg.get("name")),
                cwd=reg.get("cwd") or "",
                kind=reg.get("kind") or "",
                entrypoint=reg.get("entrypoint") or "",
                started_at=(reg.get("startedAt") or 0) / 1000 or None,
                status=reg.get("status") or "unknown",
                status_since=(reg.get("statusUpdatedAt") or 0) / 1000 or None,
            )
            inst.alive = self._pid_alive(pid)
            if not inst.alive:
                inst.status = "dead"
            instances[pid] = inst

        # Claude processes not in the registry (older builds, odd entrypoints).
        procs = self._process_table()
        for inst in self._unregistered(set(instances), procs):
            instances[inst.pid] = inst

        live = [i.pid for i in instances.values() if i.alive]
        ttys = self._ttys_for(live, procs)
        shells = self._shells_under(procs, set(live))
        for inst in instances.values():
            try:
                self._fill_instance(inst, ttys, shells.get(inst.pid, []), now)
            except Exception as e:               # one broken instance must not blank the others
                inst.status_detail = "collector error (see the log)"
                if _debounce.ok(("instance", inst.pid)):
                    log.exception("collecting pid=%s name=%r failed: %r", inst.pid, inst.name, e)

        out = list(instances.values())
        # Codex state comes from lifecycle hooks; exact-session metadata is resolved through
        # the documented app-server. Keep this additive: Claude collection stays intact.
        try:
            from codex_sessions import snapshot as codex_snapshot
            codex = codex_snapshot()
            for inst in codex:
                if inst.alive and inst.cwd:
                    inst.git = git_info(inst.cwd)
            out.extend(codex)
        except Exception:
            if _debounce.ok("codex"):           # this runs every second
                log.exception("Codex metadata collection failed")
        # OpenCode sessions are read from its own SQLite database, strictly read-only. Keep
        # this additive too: no process, shell, transcript or host-session collection touches
        # them, and a failure here costs only these rows.
        try:
            from opencode_sessions import snapshot as opencode_snapshot
            opencode = opencode_snapshot()
            for inst in opencode:
                if inst.cwd:
                    inst.git = git_info(inst.cwd)
            out.extend(opencode)
        except Exception:
            if _debounce.ok("opencode"):        # this runs every second too
                log.exception("OpenCode session collection failed")
        out.sort(key=lambda i: (not i.alive, i.started_at or 0))
        return out

    def focus_instance(self, inst: Instance, label: str = "") -> tuple[bool, str]:
        """Bring whatever hosts this session to the front: its terminal, or its desktop app."""
        if inst.is_opencode:
            return False, "can't find the window OpenCode is running in"
        if inst.is_codex and not inst.is_codex_app:
            return False, "Codex does not say which terminal it runs in"
        return self.host.focus(inst, label)

    @staticmethod
    def _process_table() -> list[desktop.Proc]:
        """Every process with its pid, parent and name, read once per tick for the terminals
        and the two lookups below. A failure costs only what they add, never the registered
        sessions."""
        try:
            return desktop.current().process_table()
        except Exception as e:
            if _debounce.ok("psutil-scan"):
                log.warning("process scan failed: %r", e)
            return []

    @staticmethod
    def _unregistered(known: set[int], procs: Sequence[desktop.Proc]) -> list[Instance]:
        """`claude` processes with no registry entry. Only the name is read for every
        process; command line and cwd are read per claude process, each under its own
        guard, because macOS refuses the command line of some system processes with a
        plain PermissionError that psutil does not translate."""
        found: list[Instance] = []
        for p in procs:
            if p.name != "claude" or p.pid in known:
                continue
            try:
                proc = psutil.Process(p.pid)
                cmd = proc.cmdline() or []
                inst = Instance(pid=p.pid, kind="unregistered",
                                started_at=proc.create_time(), cwd=proc.cwd() or "")
                if "-n" in cmd and cmd.index("-n") + 1 < len(cmd):
                    inst.name = clean_text(cmd[cmd.index("-n") + 1])
                found.append(inst)
            except Exception:                # gone, unreadable, odd argv: skip this one
                continue
        return found

    @staticmethod
    def _shells_under(procs: Sequence[desktop.Proc], heads: set[int]) -> dict[int, list[Shell]]:
        """The command shells each head process is running, by its pid. Only children of a
        live head are looked at; only their argv and start time are read, never logged."""
        found: dict[int, list[Shell]] = {}
        for p in procs:
            if p.ppid not in heads:
                continue
            try:
                proc = psutil.Process(p.pid)
                argv = proc.cmdline() or []
                if not any(SHELL_MARK in a for a in argv):
                    continue
                shell = Shell(pid=p.pid, started=proc.create_time(), command=_shell_command(argv[-1]))
            except Exception:                    # gone or unreadable: it will show next tick
                continue
            found.setdefault(p.ppid, []).append(shell)
        return found

    @staticmethod
    def _attribute_shells(inst: Instance, shells: list[Shell]) -> None:
        """Name each shell from the transcript that issued its command and give it to that
        agent: the head, or the subagent whose command it is (the latest issue before the
        shell started, when several ran the same command). An agent with nothing else going
        on while one of its shells runs is waiting on it: the 'shell' state. A shell whose
        subagent has stopped mid-task (stale) will never be read: it is stale too."""
        sources = [("", inst.transcript)] + [(a.agent_id, a.transcript) for a in inst.agents
                                             if not a.archived or a.stopped]     # this run's agents
        for s in shells:
            best = None
            for owner, tr in sources:
                hit = tr.commands.get(s.command) if tr else None
                ts = (hit[1] or 0.0) if hit else 0.0
                if hit and ts <= s.started + SHELL_ISSUE_SLACK_S and (best is None or ts > best[2]):
                    best = (owner, hit[0], ts)
            if best:
                s.owner, s.label = best[0], best[1]
        inst.shells = sorted(shells, key=lambda s: s.started)
        for s in inst.shells:
            s.owner_name = inst.name
        for a in inst.agents:
            a.shells = [s for s in inst.shells if s.owner == a.agent_id]
            for s in a.shells:
                s.owner_name, s.stale = a.name, a.status in ("stale", "archived")
            if a.shells and a.status == "dormant":
                a.status = "shell"
        if inst.status == "idle" and inst.own_shells:
            inst.status, inst.status_detail = "shell", "waiting on a command it started"

    def _fill_instance(self, inst: Instance, ttys: dict[int, str], shells: list[Shell], now: float) -> None:
        if inst.alive:
            inst.tty = ttys.get(inst.pid, "")
            inst.host_session, title = self.host.locate(inst)
            inst.host_title = clean_text(title)
        tpath = self._find_transcript(inst.session_id, inst.cwd) if inst.session_id else None
        if tpath:
            inst.transcript = tail_for(tpath)
            if not inst.name and inst.transcript.title:
                inst.name = inst.transcript.title
            if not inst.cwd:
                inst.cwd = inst.transcript.cwd
        if inst.alive and inst.cwd:
            inst.git = git_info(inst.cwd)
        self._refine_status(inst)
        inst.agents = self._agents_for(inst, tpath)
        self._attribute_shells(inst, shells)

    @staticmethod
    def _refine_status(inst: Instance) -> None:
        """Turn busy/idle into busy/idle/waiting using transcript evidence."""
        t = inst.transcript
        if not inst.alive or t is None:
            return
        if t.permission_pending:
            inst.status, inst.status_detail = "waiting", "permission prompt"
            inst.status_since = t.permission_ts or inst.status_since
            return
        tool = t.current_tool
        if tool and tool[0] in ("AskUserQuestion", "ExitPlanMode"):
            inst.status, inst.status_detail = "waiting", f"{tool[0]}: {tool[1]}"
            inst.status_since = tool[2] or inst.status_since
            return
        inst.status_detail = ""


# --------------------------------------------------------------------------- #
# Formatting helpers shared with the TUI
# --------------------------------------------------------------------------- #
def fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.0f}k"
    return str(n)


STATUS_GLYPH = {
    "busy": "●", "idle": "○", "shell": "○", "waiting": "◐", "dead": "✕", "unknown": "?",
    "running": "●", "dormant": "✓", "archived": "▫", "starting": "◌", "stale": "◍",
}


if __name__ == "__main__":
    c = Collector()
    c.host.refresh_once()            # the app follows the host on a thread; the dump is one-shot
    import codex_sessions
    codex_sessions.refresh_once()    # and looks up Codex's titles on another
    # OpenCode needs no refresh of its own: its rows are read from the database inside
    # snapshot(), so the dump never launches an OpenCode process.
    for inst in c.snapshot():
        print(f"{STATUS_GLYPH.get(inst.status, '?')} [{inst.pid}] {inst.name or '(unnamed)'}  "
              f"{inst.project}{'@' + inst.branch if inst.branch else ''}  {inst.status} {fmt_age(inst.status_since)}  "
              f"ctx={fmt_tokens(inst.transcript.context_tokens) if inst.transcript else '?'}  "
              f"tty={inst.tty} host={inst.host_title!r}")
        print(f"    prompt : {inst.last_prompt}")
        print(f"    doing  : {inst.activity}")
        for a in inst.agents:
            print(f"    └ {STATUS_GLYPH.get(a.status, '?')} {a.name} [{a.agent_type}] {a.status}: {a.activity}")
