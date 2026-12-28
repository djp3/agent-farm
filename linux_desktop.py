"""Linux: X11 windows, Claude Code's credentials file, the XDG folders, git, codex.

LinuxDesktop and X11Host are Linux's side of desktop.py. A session is brought forward by
finding the X11 window of the terminal it runs in (wmctrl and xprop) and activating it; that is
best-effort, and unavailable on Wayland. Claude Code on Linux keeps its sign-in only in its
credentials file, so there is no store to look in first. A Codex session has no terminal: the
ChatGPT app's window is found by the program that owns it.

Helper programs are run by absolute path, so nothing is resolved through a PATH entry that a
user-level process could write to (Ubuntu's ~/.profile puts ~/.local/bin first). git is looked
for where apt puts it, then where a build from source does; both are writable only by root. So
are the places codex is looked for: the ChatGPT package's own, then a system-wide install's.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

import psutil

from desktop import Desktop, FocusSupport, Proc, SessionHost

log = logging.getLogger("agent_farm.linux")

PS = "/bin/ps"                       # as collector.PS; on merged-/usr systems it is /usr/bin/ps
WMCTRL = "/usr/bin/wmctrl"           # the wmctrl package
XPROP = "/usr/bin/xprop"             # x11-utils
SECRET_TOOL = "/usr/bin/secret-tool" # libsecret-tools: the desktop's keyring (GNOME Keyring, KWallet)
GIT_CANDIDATES = ("/usr/bin/git", "/usr/local/bin/git")
CHATGPT_APP = "/usr/lib/chatgpt/ChatGPT"       # the chatgpt package; Codex Desktop is part of it
CODEX_CANDIDATES = ("/usr/lib/chatgpt/resources/codex", "/usr/local/bin/codex", "/usr/bin/codex")


def _use_system_libraries() -> None:
    """PyInstaller's Linux bootloader puts the packaged app's own libraries on LD_LIBRARY_PATH,
    and every program started from here would load those: the system's curl with the OpenSSL of
    the day the package was built. Give them back the path from before. This process is not
    affected, since the loader read the variable when it started."""
    if getattr(sys, "frozen", False) and "LD_LIBRARY_PATH" in os.environ:
        before = os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
        if before is None:
            del os.environ["LD_LIBRARY_PATH"]
        else:
            os.environ["LD_LIBRARY_PATH"] = before


_use_system_libraries()              # while loading: before anything here or elsewhere starts a program


def _xdg_dir(variable: str, default: str, app: str) -> Path:
    """$variable/app, or ~/default/app when the variable is unset or not an absolute path (as
    the XDG Base Directory spec says to treat a relative one)."""
    value = os.environ.get(variable, "")
    path = Path(value) if value else Path()
    if not path.is_absolute():
        path = Path.home() / default
    return path / app


def _installed(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def find_git() -> str:
    """apt's git, else one built from source into /usr/local, else ''."""
    return next((git for git in GIT_CANDIDATES if _installed(git)), "")


def find_codex() -> str:
    """The codex inside the ChatGPT app, else one installed for the whole system, else ''."""
    return next((codex for codex in CODEX_CANDIDATES if _installed(codex)), "")


# ---- the process table ----------------------------------------------------- #
# /proc/<pid>/stat has a process's name, parent and terminal in one small file, which psutil
# reads several times over for each process. Reading it once takes a seventh of the CPU, and
# saves starting ps for the terminals.
PROC = "/proc"
PTY_MAJOR = 136                      # /dev/pts/N is device 136,N


def _tty_path(device: int) -> str | None:
    """The terminal a process's device number stands for, or "" for none. /dev/pts/N is named
    after its minor number, which the device file confirms; None, for ps to answer, for another
    kind (a console) or one that is not there."""
    if not device:
        return ""
    path = f"/dev/pts/{os.minor(device)}"
    try:
        return path if os.major(device) == PTY_MAJOR and os.stat(path).st_rdev == device else None
    except OSError:
        return None


def read_process_table() -> list[Proc]:
    """Every process, from one read of one file each."""
    ttys: dict[int, str | None] = {}
    procs = []
    for pid in filter(str.isdigit, os.listdir(PROC)):
        try:
            fd = os.open(f"{PROC}/{pid}/stat", os.O_RDONLY)
            try:
                stat = os.read(fd, 4096)
            finally:
                os.close(fd)
        except OSError:              # it ended since the listing, or is hidden from us
            continue
        # "pid (name) state ppid pgrp session tty ...", where the name may hold spaces and brackets
        before, _, after = stat.rpartition(b")")
        _state, ppid, _pgrp, _session, device = after.split(None, 5)[:5]
        device = int(device)
        if device not in ttys:
            ttys[device] = _tty_path(device)
        procs.append(Proc(int(pid), int(ppid), before.partition(b"(")[2].decode("utf-8", "replace"), ttys[device]))
    return procs


def focus_available() -> tuple[bool, str]:
    """Whether this process can attempt X11 window activation."""
    session = os.environ.get("XDG_SESSION_TYPE", "").lower()
    if session == "wayland" or (os.environ.get("WAYLAND_DISPLAY") and session != "x11"):
        return False, "X11 terminal focus is unavailable on Wayland"
    if not os.environ.get("DISPLAY"):
        return False, "no X11 display is available"
    if not _installed(WMCTRL):
        return False, "wmctrl is not installed"
    if not _installed(XPROP):
        return False, "xprop is not installed"
    return True, ""


def _process_started_at(pid: int) -> float | None:
    try:
        return psutil.Process(pid).create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return None


def _same_session_process(pid: int, expected_started_at: float | None) -> bool:
    """Reject missing registry timestamps and PID reuse before associating a window."""
    if expected_started_at is None:
        return False
    actual = _process_started_at(pid)
    return actual is not None and abs(actual - expected_started_at) <= 120.0


def _session_tty_matches(pid: int, tty: str) -> bool:
    """Read the process's current TTY; unlike psutil's terminal map, this is not cached."""
    try:
        result = subprocess.run(
            [PS, "-o", "tty=", "-p", str(pid)],
            capture_output=True, text=True, timeout=2, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode:
        return False
    actual = result.stdout.strip()
    if not actual or actual in ("?", "??", "-"):
        return False
    actual = actual if actual.startswith("/dev/") else f"/dev/{actual}"
    expected = tty if tty.startswith("/dev/") else f"/dev/{tty}"
    return actual == expected


def _window_list() -> list[tuple[str, int, str]]:
    try:
        result = subprocess.run(
            [WMCTRL, "-lp"], capture_output=True, text=True, timeout=3, check=False,
            errors="replace",               # a title can be cut in the middle of a character
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.info("listing X11 windows failed: %s", exc)
        return []
    if result.returncode:
        log.info("listing X11 windows exited %d: %s", result.returncode, result.stderr[:300])
        return []
    windows = []
    for line in result.stdout.splitlines():
        fields = line.split(None, 4)
        if len(fields) >= 3:
            try:
                title = fields[4] if len(fields) == 5 else ""
                windows.append((fields[0], int(fields[2]), title))
            except ValueError:
                continue
    return windows


def _same_window(a: str, b: str) -> bool:
    """Compare X11 window ids as numbers: wmctrl pads them to eight hex digits (0x03a00007),
    xprop does not (0x3a00007)."""
    try:
        return int(a, 16) == int(b, 16)
    except ValueError:
        return False


def _matching_windows(pid: int) -> list[str]:
    """Match window-owning processes against the Claude session's live ancestors."""
    process = psutil.Process(pid)
    chain = [process, *process.parents()]
    pids = {proc.pid for proc in chain}
    return [window_id for window_id, window_pid, _title in _window_list() if window_pid in pids]


def _title_matches_cwd(title: str, cwd: str) -> bool:
    """Match a terminal title ending in the process's full cwd, including ~ notation."""
    cwd = os.path.normpath(cwd)
    candidates = [cwd]
    home = os.path.expanduser("~")
    if cwd == home:
        candidates.append("~")
    elif cwd.startswith(home + os.sep):
        candidates.append("~" + cwd[len(home):])
    return any(title.endswith(candidate) for candidate in candidates)


def _matching_windows_by_cwd(pid: int) -> list[str]:
    """Disambiguate shared terminal-server windows using a unique cwd title."""
    process = psutil.Process(pid)
    chain = [process, *process.parents()]
    pids = {proc.pid for proc in chain}
    cwd = process.cwd()
    return [
        window_id for window_id, window_pid, title in _window_list()
        if window_pid in pids and _title_matches_cwd(title, cwd)
    ]


def _title_matches_session_name(title: str, session_name: str) -> bool:
    if title == session_name:
        return True
    suffix = f" {session_name}"
    if not title.endswith(suffix):
        return False
    glyph = title[:-len(suffix)]
    return len(glyph) == 1 and unicodedata.category(glyph).startswith("S")


def _matching_windows_by_session_name(session_name: str) -> list[str]:
    """Find windows with the exact Claude session title, whoever owns them."""
    if not session_name:
        log.info("focus title lookup: session name is empty")
        return []
    windows = _window_list()
    matches = [window_id for window_id, _pid, title in windows if _title_matches_session_name(title, session_name)]
    if not matches:
        log.info(
            "focus title lookup for %r: no matching title among %d windows",
            session_name, len(windows),
        )
    return matches


def _focus_windows(pid: int, session_name: str = "") -> list[str]:
    """The session's window, chosen only among windows its own ancestors own. One terminal
    process can own many windows (GNOME Terminal's server owns all of its), so a title then
    narrows them: the session's name, which Claude Code gives its window, else the session's
    folder. The name goes first, since a shell left idle in the same folder is titled with the
    folder. A title alone never picks a window: another session can carry the same name."""
    owned = _matching_windows(pid)
    if len(owned) <= 1:
        return owned
    if session_name:
        by_name = [w for w in _matching_windows_by_session_name(session_name) if w in owned]
        if by_name:
            return by_name
    return _matching_windows_by_cwd(pid) or owned


def focus_session(
    pid: int, tty: str, label: str = "", expected_started_at: float | None = None,
    session_name: str = "",
) -> tuple[bool, str]:
    available, reason = focus_available()
    if not available:
        return False, reason
    try:
        if not _same_session_process(pid, expected_started_at):
            return False, "session process identity could not be verified; refusing to focus a possibly unrelated window"
        if not _session_tty_matches(pid, tty):
            return False, "session terminal changed; refusing to focus a possibly unrelated window"
        windows = _focus_windows(pid, session_name)
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess) as exc:
        log.info("focus %s: session process unavailable: %s", label, exc)
        return False, "session process is no longer available"
    except Exception as exc:
        log.info("focus %s: could not identify session window: %s", label, exc)
        return False, "could not identify this session's terminal window"
    if not windows:
        return False, "no terminal window matched this session"
    if len(windows) != 1:
        return False, "multiple terminal windows matched; cannot choose the session window"
    try:
        if (not _same_session_process(pid, expected_started_at)
                or not _session_tty_matches(pid, tty)
                or windows[0] not in _focus_windows(pid, session_name)):
            return False, "session changed before activation; refusing to focus a possibly unrelated window"
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess) as exc:
        log.info("focus %s: session process changed before activation: %s", label, exc)
        return False, "session process is no longer available"
    except Exception as exc:
        log.info("focus %s: could not revalidate session window: %s", label, exc)
        return False, "could not revalidate this session's terminal window"
    return _activate(windows[0], label, "the terminal")


def _executable(pid: int) -> str:
    try:
        return psutil.Process(pid).exe()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return ""


def focus_codex(label: str = "") -> tuple[bool, str]:
    """Bring the ChatGPT app's window forward: the window whose process is that program, whatever
    its title. Like the Claude app, it exposes no way to select a particular conversation, so
    with several windows open any of them will do."""
    available, reason = focus_available()
    if not available:
        return False, reason
    windows = [window for window, pid, _title in _window_list() if _executable(pid) == CHATGPT_APP]
    if not windows:
        return False, "ChatGPT has no window open"
    return _activate(windows[0], label, "ChatGPT")


def _activate(window: str, label: str, whose: str) -> tuple[bool, str]:
    """Ask the window manager for this window, and wait until it says the window is active."""
    command = [WMCTRL, "-ia", window]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=3, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        log.info("focus %s: %s failed: %s", label, command[0], exc)
        return False, f"could not activate {whose}'s window"
    if result.returncode:
        log.info("focus %s: wmctrl exited %d: %s", label, result.returncode, result.stderr[:300])
        return False, f"the window manager could not activate {whose}"
    deadline = time.monotonic() + 3.0
    while True:
        try:
            active = subprocess.run(
                [XPROP, "-root", "_NET_ACTIVE_WINDOW"],
                capture_output=True, text=True, timeout=2, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            active = None
        if active and active.returncode == 0:
            match = re.search(r"window id # (0x[0-9a-fA-F]+)", active.stdout)
            if match and _same_window(match.group(1), window):
                log.info("focus %s: activated window %s", label, window)
                return True, ""
        if time.monotonic() >= deadline:
            return False, "the window manager accepted the activation request, but activation was not confirmed"
        time.sleep(0.05)


# --------------------------------------------------------------------------- #
# Linux's side of desktop.py
# --------------------------------------------------------------------------- #
class X11Host(SessionHost):
    """Sessions in terminal windows on X11, and Codex sessions in the ChatGPT app's. Nothing is
    followed in the background: each window is looked for when the o key asks for it."""

    def target(self, inst) -> str:
        return f"terminal tty {inst.tty!r} session name {inst.name!r}"

    def focus(self, inst, label: str = "") -> tuple[bool, str]:
        if inst.is_codex_app:
            return focus_codex(label)
        if inst.is_app:
            return False, "Claude Desktop focus is unavailable on Linux"
        return focus_session(inst.pid, inst.tty, label, inst.started_at, inst.name or "")

    def focus_support(self) -> FocusSupport:
        ok, reason = focus_available()
        if ok:
            return FocusSupport(True, words="terminal focus available on X11")
        return FocusSupport(False, "terminal focus unavailable", f"terminal focus unavailable: {reason}")


SECRET_SERVICE = "agent-farm"   # the keyring items agent-farm keeps for itself
# What a name may be. It is an argument of secret-tool's, which reads one that begins with a
# hyphen as an option of its own (--help, for one, prints its help and ends well): a name
# begins with a letter or a digit.
SECRET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
SECRET_TIMEOUT_S = 30           # the keyring may be asking the user to unlock it
SECRET_BYTES_MOST = 8192        # what secret-tool reads of a secret: it keeps those, leaves the rest, and ends well


def secret_tool() -> str:
    """libsecret's command-line tool, which talks to the desktop's keyring; "" when it is not
    installed. Ubuntu has it in the libsecret-tools package."""
    return SECRET_TOOL if os.access(SECRET_TOOL, os.X_OK) else ""


def read_secret(name: str) -> tuple[tuple[str, ...], str]:
    """A secret keep_secret() put in the keyring, as (forms, why not). It comes back as bytes
    and is read as UTF-8, which is how keep_secret() wrote it, whatever the session's locale
    writes text in. It is what secret-tool writes, whole: the tool ends it with a line feed
    for a terminal and not for a program, so a line feed at the end is the secret's own.
    Where there is none the tool ends with 1 and says nothing; it ends with 1 as well when the
    keyring cannot be reached or stays locked, and then says why on its standard error, which
    is how the two are told apart."""
    tool = secret_tool()
    if not tool:
        return (), "secret-tool is not installed"
    if not SECRET_NAME.fullmatch(name):
        return (), "not a name a secret is kept under"
    try:
        r = subprocess.run([tool, "lookup", "service", SECRET_SERVICE, "account", name],
                           capture_output=True, timeout=SECRET_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return (), "the keyring did not answer"
    except OSError:
        return (), "secret-tool would not run"
    if r.returncode != 0 and (r.returncode != 1 or r.stderr.strip()):
        log.info("reading a secret from the keyring failed (exit %d)", r.returncode)    # never what it said
        return (), "the keyring would not give it"
    if r.returncode != 0 or not r.stdout:
        return (), "the keyring holds none"
    try:
        return (r.stdout.decode("utf-8"),), ""
    except UnicodeDecodeError:          # not one keep_secret() put there
        return (), "what the keyring holds is not text"


def keep_secret(name: str, secret: str) -> str:
    """Put a secret in the keyring under a name, in place of the one there; "" when done.
    secret-tool reads it from its standard input, so it is on no command line. It goes as the
    bytes of its UTF-8, never as text for Python to write in the locale's encoding: a locale
    that cannot write one of its characters would stop it, and one kept under one locale
    would read back as other characters under another. One longer than the tool reads is
    refused before the tool is run: its first part would be kept, in place of the secret
    already there, and the tool would end well all the same."""
    tool = secret_tool()
    if not tool:
        return "secret-tool is not installed (the libsecret-tools package), so there is nowhere to keep it"
    if not SECRET_NAME.fullmatch(name):
        return "that is not a name a secret can be kept under"
    if not secret:
        return "there is nothing to keep"
    try:
        sent = secret.encode("utf-8")
    except UnicodeEncodeError:          # half of a character that takes two, by itself
        return "it holds a character that cannot be written"
    if len(sent) > SECRET_BYTES_MOST:
        return "it is too long for the keyring to keep"
    try:
        r = subprocess.run([tool, "store", "--label", f"{SECRET_SERVICE}: {name}",
                            "service", SECRET_SERVICE, "account", name],
                           input=sent, capture_output=True, timeout=SECRET_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return "the keyring did not answer"
    except OSError:
        return "secret-tool would not run"
    if r.returncode != 0:
        log.info("keeping a secret in the keyring failed (exit %d)", r.returncode)
        return "the keyring would not take it"
    return ""


class LinuxDesktop(Desktop):
    name = "Linux"
    this_machine = "this computer"
    log_folder_hint = "Open Log Folder in the window's menu bar"
    git_install_hint = "install git with your package manager (sudo apt install git)"
    git_timeout_detail = "git did not answer in this folder; it is asked again in a few minutes"
    git_timeout_cause = "it is asked again in a few minutes"
    curl = "/usr/bin/curl"

    def app_log_dir(self, app: str) -> Path:
        return _xdg_dir("XDG_STATE_HOME", ".local/state", app)

    def app_data_dir(self, app: str) -> Path:
        return _xdg_dir("XDG_CONFIG_HOME", ".config", app)

    def find_git(self) -> str:
        return find_git()

    def codex_executable(self) -> str:
        return find_codex()

    def read_process_table(self) -> list[Proc]:
        return read_process_table()

    @property
    def secret_store(self) -> str:
        return "your keyring" if secret_tool() else ""

    def read_secret(self, name: str) -> tuple[tuple[str, ...], str]:
        return read_secret(name)

    def keep_secret(self, name: str, secret: str) -> str:
        return keep_secret(name, secret)

    def session_host(self) -> SessionHost:
        return X11Host()
