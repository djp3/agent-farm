"""What agent-farm needs from the computer it runs on, behind one interface.

The monitor is the same everywhere: it reads what Claude Code writes and draws the tree, the
usage and the limits from it. What differs between the Mac and Linux is here, in two parts:

  Desktop      the computer: where the packaged app keeps its files, which git and which codex
               to run, where Claude Code keeps its sign-in, and what to call things in the window
  SessionHost  what the sessions run in (a terminal, or the Claude or ChatGPT app), for one collector:
               which tab or window holds a session, and bringing it forward (the o key)

with one implementation of each per platform:

  mac_desktop    iTerm2, the Claude and ChatGPT apps, the Keychain, ~/Library, Homebrew's or Apple's git
  linux_desktop  X11 windows, Claude Code's credentials file, the XDG folders, git on PATH

Shared code asks current() and never looks at sys.platform itself. A platform module imports
nothing of agent-farm's but this module and helpers.py (see there for why). Another platform
(Windows, say) is a third module beside these two, named in current(); DEVELOPMENT.md lists
what else it brings and where the shared code still assumes a Unix-like system.
"""
from __future__ import annotations

import logging
import os
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from helpers import Debounce

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None

if TYPE_CHECKING:                       # only for the annotations: the collector imports this module
    from collector import Instance

log = logging.getLogger("agent_farm.desktop")
_debounce = Debounce(every_s=24 * 3600)      # the slow way to the process table works too: say so once a day


class Proc(NamedTuple):
    """One process, as the process table has it."""
    pid: int
    ppid: int
    name: str                # the system may cut a long one short (to 16 characters on the Mac, 15 on Linux)
    tty: str | None = None   # its terminal ("/dev/ttys003"), "" for none, None when the table does not say


@dataclass(frozen=True)
class Heart:
    """The heart first on the fleet line, for a host followed over a connection (iTerm2's)."""
    state: str          # "connected", "waiting" (not yet, or the host is not running) or "refused"
    beat_age: float     # seconds since the host last said something
    words: str          # the tooltip's line about it


@dataclass(frozen=True)
class FocusSupport:
    """Whether the o key can bring sessions forward here, as the fleet line and its tooltip say it."""
    ok: bool
    note: str = ""      # the fleet line's red note when it cannot
    words: str = ""     # the tooltip's line, or "" for none


class SessionHost(ABC):
    """What the sessions run in, followed for one collector."""

    def start(self) -> None:
        """Begin any background work (the Mac follows iTerm2 over a connection kept open)."""

    def refresh_once(self) -> None:
        """Read once what start() would follow (the collector's dump runs without it)."""

    def locate(self, inst: Instance) -> tuple[str, str]:
        """(id, title) of the tab or window that holds this live session (by its tty, or its
        process), or ("", "") when unknown."""
        return "", ""

    @abstractmethod
    def target(self, inst: Instance) -> str:
        """What focus() will look for, for the log line that asks for it."""

    @abstractmethod
    def focus(self, inst: Instance, label: str = "") -> tuple[bool, str]:
        """Bring the session forward: (done, why not). It may take seconds, so never on the
        thread that draws."""

    @abstractmethod
    def focus_support(self) -> FocusSupport:
        """Whether focus() can work here at all."""

    def heart(self) -> Heart | None:
        """The connection's heart, for a host followed over one; None for no heart."""
        return None


class Desktop(ABC):
    """The computer agent-farm runs on. Stateless: current() makes a new one whenever asked."""

    name: str = ""
    this_machine: str = ""          # "this Mac": where agent-grange runs, and what is monitored
    log_folder_hint: str = ""       # where the packaged app's window opens its log folder from
    git_install_hint: str = ""      # how to get a git, when none was found
    git_timeout_detail: str = ""    # the detail pane, when git did not answer in a folder
    git_timeout_cause: str = ""     # the log's likely reason for that
    sign_in_words: str = "reads the Claude Code sign-in from its credentials file"   # Settings
    sign_in_store: str = ""         # where read_sign_in() looks, or "" when there is no such place
    curl: str = ""                  # the system's curl, by absolute path: its TLS uses the system's trust store

    @abstractmethod
    def app_log_dir(self, app: str) -> Path:
        """Where the packaged app keeps its logs (a checkout keeps them next to the code)."""

    @abstractmethod
    def app_data_dir(self, app: str) -> Path:
        """Where the packaged app keeps its settings."""

    @abstractmethod
    def find_git(self) -> str:
        """The git to run, or "" when there is no usable one."""

    def codex_executable(self) -> str:
        """The codex to ask for a Codex session's title and folder: the ChatGPT app's own, else
        the command-line tool's, or "" when there is none."""
        return ""

    def read_sign_in(self) -> tuple[str | None, str]:
        """Claude Code's sign-in from the system's own store, filed the way Claude Code files
        it there, as (text, why not) with exactly one set. Claude Code falls back to its
        credentials file, and so does the caller; with no store there is only the file."""
        return None, "Claude Code credentials file not found"

    secret_store: str = ""          # where keep_secret() keeps one ("the Keychain"); "" for nowhere

    def read_secret(self, name: str) -> tuple[tuple[str, ...], str]:
        """A secret agent-farm kept under this name with keep_secret(), from the system's own
        store: (the forms it may have come back in, why not), the first empty when there is
        none. More than one form when the store may have written the secret another way than
        it was given; the caller tries each. The store may ask the user first, so never on
        the thread that draws."""
        return (), "there is nowhere on this system that keeps one"

    def keep_secret(self, name: str, secret: str) -> str:
        """Keep a secret under a name in the system's own store, in place of the one already
        there: "" when it is kept, else why not. The secret is never put on a command line,
        where any program could read it. Never on the thread that draws."""
        return "there is nowhere on this system for agent-farm to keep it"

    def read_process_table(self) -> list[Proc] | None:
        """Every process, the quickest way this system has, terminals included; None when there
        is no such way here. It may raise: process_table() has another way."""
        return None

    def process_table(self) -> list[Proc]:
        """Every process on the computer, read once a second. The platform's quick way counts
        only if this process is in it, under its own parent: the system may have changed how it
        lays the table out. psutil works anywhere, but makes several calls for each process."""
        try:
            procs = self.read_process_table()
            if procs is not None:
                me = os.getpid(), os.getppid()
                if any(p[:2] == me for p in procs):
                    return procs
                raise ValueError("agent-farm itself is not in it, under its parent")
        except Exception as e:
            if _debounce.ok("process table"):
                log.warning("the quick way to read the process table failed, the other costs more CPU: %r", e)
        if psutil is None:
            return []
        return [Proc(p.info["pid"], p.info["ppid"], p.info["name"] or "")
                for p in psutil.process_iter(["pid", "ppid", "name"])]

    @abstractmethod
    def session_host(self) -> SessionHost:
        """A new host to follow the sessions in, for one collector."""


def current() -> Desktop:
    """This computer's Desktop. The platform modules are imported here, when first asked for,
    since each imports this one. A platform without one is said so, rather than taken for
    another."""
    if sys.platform == "darwin":
        from mac_desktop import MacDesktop
        return MacDesktop()
    if sys.platform == "linux":
        from linux_desktop import LinuxDesktop
        return LinuxDesktop()
    raise RuntimeError(f"agent-farm has no Desktop for {sys.platform!r} (desktop.py says how to add one)")
