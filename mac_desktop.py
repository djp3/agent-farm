"""The Mac: iTerm2 and the Claude app, the Keychain, ~/Library, Homebrew's or Apple's git.

MacDesktop and ITermHost are the Mac's side of desktop.py. iTerm2's Python API says which tab
owns each tty, over one connection kept open (ITerm2Map), and a session is brought forward by
selecting its tab, or the Claude app when it runs there. Claude Code keeps its sign-in in the
Keychain.

Helper programs are run by absolute path, so nothing is resolved through a PATH entry that a
user-level process could write to. git is the exception by design: Homebrew's build is
preferred (located by asking brew for its prefix), then Apple's, which exists on every Mac but
is only a stub that pops up the developer-tools installer unless the command line tools are
present, so it is used only when xcode-select confirms they are.
"""
from __future__ import annotations

import asyncio
import ctypes
import errno
import hashlib
import logging
import os
import pwd
import re
import struct
import subprocess
import threading
import time
import unicodedata
from pathlib import Path
from typing import Optional

from desktop import Desktop, FocusSupport, Heart, Proc, SessionHost
from helpers import Debounce, fmt_age

try:
    import iterm2
    from iterm2 import auth as iterm2_auth
    from iterm2 import notifications as iterm2_notifications
    from iterm2.app import invalidate_app as iterm2_forget_app
    from iterm2.notifications import (async_subscribe_to_layout_change_notification,
                                      async_subscribe_to_new_session_notification,
                                      async_subscribe_to_terminate_session_notification)
except ImportError:  # pragma: no cover
    iterm2 = None

log = logging.getLogger("agent_farm.mac")
_debounce = Debounce()

IT2 = "/Applications/iTerm.app/Contents/Resources/utilities/it2"
ITERM_BUNDLE_ID = "com.googlecode.iterm2"
CLAUDE_APP_BUNDLE_ID = "com.anthropic.claudefordesktop"
CODEX_APP = Path("/Applications/ChatGPT.app")      # Codex Desktop is part of the ChatGPT app
CODEX_IN_APP = "Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
CODEX_CLI_CANDIDATES = ("/opt/homebrew/bin/codex", "/usr/local/bin/codex")   # Apple silicon, Intel
OPEN = "/usr/bin/open"
XCODE_SELECT = "/usr/bin/xcode-select"
APPLE_GIT = "/usr/bin/git"
BREW_CANDIDATES = ("/opt/homebrew/bin/brew", "/usr/local/bin/brew")   # Apple silicon, Intel
GIT_INSTALL_HINT = "run  xcode-select --install  for Apple's git, or  brew install git  for Homebrew's"
SECURITY = "/usr/bin/security"
KEYCHAIN_TIMEOUT_S = 120        # macOS may be showing the user an allow/deny dialog
KEYCHAIN_SERVICE = "Claude Code-credentials"
STORAGE_DIR_VAR = "CLAUDE_SECURESTORAGE_CONFIG_DIR"         # where Claude Code keeps the sign-in, if set
ACCOUNT_NAME = re.compile(r"[a-zA-Z0-9._-]+")               # the user names Claude Code files the item under
NO_ACCOUNT = "claude-code-user"                             # its stand-in for any other name


def _run_quiet(cmd: list[str], timeout: float = 5) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception:
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def find_git() -> str:
    """Homebrew's git, else Apple's when the developer tools are installed, else ''."""
    for brew in BREW_CANDIDATES:
        if os.path.exists(brew):
            prefix = _run_quiet([brew, "--prefix"])
            cand = os.path.join(prefix, "bin", "git") if prefix else ""
            if cand and os.access(cand, os.X_OK):
                return cand
    if _run_quiet([XCODE_SELECT, "-p"]) and os.access(APPLE_GIT, os.X_OK):
        return APPLE_GIT
    return ""


# ---- the process table ----------------------------------------------------- #
# psutil makes several calls for each process, and the kernel walks its whole process list to
# answer each one: with 1,700 processes that was 80 ms of CPU a second, most of what the app
# used. KERN_PROC_ALL hands over every process in one call, terminals included, in under 1 ms.
CTL_KERN, KERN_PROC, KERN_PROC_ALL = 1, 14, 0          # <sys/sysctl.h>
NO_DEVICE = -1                                         # NODEV, of a process without a terminal
# One struct kinfo_proc, the same 648 bytes on Apple silicon and Intel: p_pid at 40, p_comm at
# 243, e_ppid at 560 and e_tdev at 572.
KINFO_PROC = struct.Struct("=40x i 199x 17s 300x i 8x i 72x")
_libc = ctypes.CDLL(None, use_errno=True)


def _kinfo_procs() -> bytes:
    """The kernel's process table: one struct kinfo_proc after another."""
    mib = (ctypes.c_int * 3)(CTL_KERN, KERN_PROC, KERN_PROC_ALL)
    size = ctypes.c_size_t()
    for _ in range(5):
        if _libc.sysctl(mib, 3, None, ctypes.byref(size), None, ctypes.c_size_t(0)):
            break
        size.value += size.value // 8                  # room for what starts before the next call
        table = ctypes.create_string_buffer(size.value)
        if not _libc.sysctl(mib, 3, table, ctypes.byref(size), None, ctypes.c_size_t(0)):
            return table.raw[:size.value]
        if ctypes.get_errno() != errno.ENOMEM:         # ENOMEM: more started than there was room for
            break
    code = ctypes.get_errno()
    raise OSError(code, f"sysctl KERN_PROC_ALL: {os.strerror(code)}")


def _tty_path(device: int) -> str | None:
    """The terminal a process's device number stands for, or "" for none. A pty is named after
    its minor number, which the device file confirms; None, for ps to answer, when it does not.
    (devname(3) knows them all, but takes half a millisecond over each.)"""
    if device == NO_DEVICE:
        return ""
    path = f"/dev/ttys{os.minor(device):03d}"
    try:
        return path if os.stat(path).st_rdev == device else None
    except OSError:
        return None


def read_process_table() -> list[Proc]:
    """Every process, from one call."""
    ttys: dict[int, str | None] = {}
    procs = []
    for pid, comm, ppid, device in KINFO_PROC.iter_unpack(_kinfo_procs()):
        if device not in ttys:
            ttys[device] = _tty_path(device)
        procs.append(Proc(pid, ppid, comm.split(b"\0", 1)[0].decode("utf-8", "replace"), ttys[device]))
    return procs


def keychain_service() -> str:
    """The Keychain item that holds the sign-in, named the way Claude Code (2.1.321) names it.
    A CLAUDE_CONFIG_DIR gets an item of its own, suffixed with the first 8 hex characters of
    the SHA-256 of the path exactly as set, Unicode NFC being the only change; even a dir that
    names the default one gets the suffix. CLAUDE_SECURESTORAGE_CONFIG_DIR, when set, decides
    instead: its value is hashed, and set but empty it means the plain item. Otherwise a custom
    dir never uses the plain item, which holds another account's sign-in."""
    store = os.environ.get(STORAGE_DIR_VAR)
    named = store if store is not None else os.environ.get("CLAUDE_CONFIG_DIR", "")
    if not named:
        return KEYCHAIN_SERVICE
    key = unicodedata.normalize("NFC", named).encode()
    return f"{KEYCHAIN_SERVICE}-{hashlib.sha256(key).hexdigest()[:8]}"


def keychain_account() -> str:
    """The account Claude Code (2.1.321) files its Keychain item under: $USER, else the login
    name, with its stand-in when the name has characters it doesn't accept."""
    try:
        name = os.environ.get("USER") or pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, OSError):
        name = NO_ACCOUNT
    return name if ACCOUNT_NAME.fullmatch(name) else NO_ACCOUNT


def read_keychain(service: str, account: str) -> tuple[str | None, str]:
    """Claude Code's sign-in from the Keychain, as (blob, reason) with exactly one set. The item
    is asked for by service and account, as Claude Code asks for it, so a copy filed under
    another account is never picked up."""
    cmd = [SECURITY, "find-generic-password", "-a", account, "-s", service, "-w"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=KEYCHAIN_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return None, "Keychain did not answer"
    except OSError:
        return None, "security tool missing"
    if r.returncode == 0:
        return r.stdout, ""
    log.info("plan limits: Keychain lookup failed (exit %d)", r.returncode)
    # 44 is errSecItemNotFound; anything else is most often the user declining the dialog
    if r.returncode == 44:
        return None, "no Claude Code sign-in in the Keychain"
    return None, "Keychain access declined"


SECRET_SERVICE = "agent-farm"   # the Keychain items agent-farm keeps for itself
# What a name may be. It goes into a command, where one that begins with a hyphen could be
# read as an option: a name begins with a letter or a digit, as on Linux.
SECRET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
SECRET_TIMEOUT_S = 120          # for keeping one and for reading one alike: macOS may be showing a dialog
#                                 either time, to allow it or to unlock the Keychain
SECURITY_LINE_MOST = 4095       # characters of a line `security -i` takes, its line feed among them: what
#                                 is past them it runs as another command (macOS 27.2)


def read_secret(name: str) -> tuple[tuple[str, ...], str]:
    """A secret keep_secret() put in the Keychain, as (forms, why not). `security` prints a
    secret that is not plain ASCII as hex digits, and one that is plain as it stands, so what
    comes back as an even run of hex digits may be either: both are given, the text first."""
    if not SECRET_NAME.fullmatch(name):
        return (), "not a name a secret is kept under"
    cmd = [SECURITY, "find-generic-password", "-s", SECRET_SERVICE, "-a", name, "-w"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=SECRET_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return (), "the Keychain did not answer"
    except OSError:
        return (), "the security tool is missing"
    if r.returncode == 44:              # errSecItemNotFound
        return (), "the Keychain holds none"
    if r.returncode != 0:
        return (), "the Keychain would not give it"
    said = r.stdout[:-1] if r.stdout.endswith("\n") else r.stdout
    if not said:                        # an item with nothing in it: keep_secret() keeps no such one
        return (), "the Keychain holds none"
    forms = [said]
    if len(said) % 2 == 0 and re.fullmatch(r"[0-9a-fA-F]+", said):
        try:
            forms.append(bytes.fromhex(said).decode("utf-8"))
        except ValueError:
            pass
    return tuple(forms), ""


def keep_secret(name: str, secret: str) -> str:
    """Put a secret in the Keychain under a name, in place of the one there; "" when done.
    It goes to `security` on its standard input, as the hex of its bytes, never as an argument:
    a command line can be read by any program on the Mac, and hex needs no quoting. The item is
    made by `security`, so `security` reads it back without macOS asking. A secret too long
    for the one line `security` takes is refused before anything is run: cut in two, its first
    part would be kept in place of the secret already there, and the rest would fail as a
    command, so the failure would be said only after the old secret was gone."""
    if not SECRET_NAME.fullmatch(name):
        return "that is not a name a secret can be kept under"
    if not secret:
        return "there is nothing to keep"
    try:
        sent = secret.encode("utf-8").hex()
    except UnicodeEncodeError:          # half of a character that takes two, by itself
        return "it holds a character that cannot be written"
    line = f"add-generic-password -U -s {SECRET_SERVICE} -a {name} -X {sent}\n"
    if len(line) > SECURITY_LINE_MOST:
        return "it is too long for the Keychain to keep"
    try:
        r = subprocess.run([SECURITY, "-i"], input=line, capture_output=True, text=True,
                           timeout=SECRET_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return "the Keychain did not answer"
    except OSError:
        return "the security tool is missing"
    if r.returncode != 0:
        log.info("keeping a secret in the Keychain failed (exit %d)", r.returncode)
        return "the Keychain would not take it"
    return ""


# --------------------------------------------------------------------------- #
# iTerm2 mapping
# --------------------------------------------------------------------------- #
ITERM_APP_NAME = "agent-farm"   # how iTerm2 names this connection (Scripts > Console)
ITERM_RECHECK_S = 60.0          # a full re-read even without an announcement, in case one was missed
ITERM_RETRY_S = 15.0            # while iTerm2 is not running, or turned the connection down
ITERM_SETTLE_S = 0.2            # a new tab is a burst of announcements; read once after it
ITERM_CONNECT_S = 10.0
ITERM_CLOSE_S = 2.0             # a closing handshake gets this long before the socket is cut
# The wait before connecting again after a connection ends: the first, doubling with each one
# in a row that didn't settle, up to the longest. One settles by reading the map and lasting
# ITERM_STEADY_S, so a connection iTerm2 drops at once can't become a tight reconnect loop.
ITERM_BACKOFF_S = (1.0, 60.0)
ITERM_STEADY_S = 60.0
ITERM_FOCUS_S = 3.0


ITERM_ENV = "AGENT_FARM_ITERM2"  # "off" leaves iTerm2 alone, for a test that runs the whole program


def iterm_running() -> bool:
    """Whether iTerm2 is running, from the process table: asking it through AppleScript would
    itself start an app, and a `tell` would start iTerm2. With ITERM_ENV off it is taken not
    to be, so it is asked for no pass and nothing connects to it."""
    if os.environ.get(ITERM_ENV) == "off":
        return False
    return any(p.name == "iTerm2" for p in MacDesktop().process_table())


class ITerm2Map:
    """Which iTerm2 session owns each tty, kept over one connection to iTerm2's Python API.

    The connection costs one pass (a cookie) from iTerm2, which comes through AppleScript, and
    macOS counts every osascript run as an app launch and quit. After that iTerm2 announces each
    tab and session that opens, closes or moves, and the map is re-read then, and once a minute
    in case an announcement was missed. (Before, `it2 session list` ran every few seconds and
    fetched a fresh pass every time.) When iTerm2 quits the map empties, and the connection is
    made again once iTerm2 is running; agent-farm never starts iTerm2 itself.
    """

    def __init__(self):
        self.by_tty: dict[str, dict] = {}
        self.available = iterm2 is not None or os.path.exists(IT2)
        self.connected = False
        # For the heart in the fleet line: "starting", "not running", "connected" or "refused"
        # (three failed connections in a row), when the map was last read (a beat), and since when
        # the connection has been up.
        self.state = "starting" if iterm2 is not None else "unavailable"
        self.beat_at = 0.0                      # time.monotonic()
        self.connected_at = 0.0                 # time.time()
        self._failures = 0                      # consecutive failed connections
        self._unsettled = 0                     # consecutive connections that ended before settling
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._app = None
        self._tokens: list = []                 # this connection's subscriptions
        self._releasing: set = set()            # releases of connections that came too late

    def start_background(self) -> None:
        """Keep the map on a thread of its own: the connection lives in an event loop there,
        and the once-a-second collector tick only reads by_tty."""
        if self._thread or iterm2 is None:
            return
        self._thread = threading.Thread(target=self._run, name="iterm2-api", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        asyncio.run(self._follow_forever())

    async def _follow_forever(self) -> None:
        self._loop = asyncio.get_running_loop()
        while True:
            if not iterm_running():
                self.by_tty = {}                # no iTerm2, no sessions in it
                self.state = "not running"
                await self._sleep(ITERM_RETRY_S)
                continue
            try:
                connection = await self._connect()
            except Exception as e:
                self._failed(e)
                await self._sleep(ITERM_RETRY_S)
                continue
            self._failures = 0
            began, lost = time.monotonic(), None
            try:
                await self._follow(connection)
            except Exception as e:
                lost = e
            finally:
                self.connected, self.state = False, "starting"
                app, self._app = self._app, None
                self._forget(app)
                await self._release(connection)
            wait = self._next_wait(began)
            if lost is not None:
                self._lost(lost, wait)
            await self._sleep(wait)

    @staticmethod
    async def _sleep(seconds: float) -> None:
        await asyncio.sleep(seconds)

    def _next_wait(self, began: float) -> float:
        """The wait before connecting again after a connection made at `began` ended
        (ITERM_BACKOFF_S). Every connection that ends counts against the wait unless it settled."""
        if self.beat_at > began and time.monotonic() - began >= ITERM_STEADY_S:
            self._unsettled = 0
        first, longest = ITERM_BACKOFF_S
        wait = min(longest, first * 2 ** self._unsettled)
        self._unsettled = min(self._unsettled + 1, 32)
        return wait

    def _lost(self, e: BaseException, wait: float) -> None:
        # Where it was raised, now and then: on 2026-11-18 every reconnect after an iTerm2 crash
        # failed at once, and only a traceback showed why (the library's old App, see _app_for).
        if _debounce.ok("iterm2-lost"):
            log.info("iTerm2: lost the connection; trying again in %.0fs", wait, exc_info=e)
        else:
            log.info("iTerm2: lost the connection: %r; trying again in %.0fs", e, wait)

    async def _release(self, connection) -> None:
        """Let go of a connection whatever state it is in. Each one left open holds a socket here
        and a thread in iTerm2 for good: on 2026-11-18, 509 of them used up iTerm2's threads and
        hung it. The library's reader is stopped, iTerm2 gets ITERM_CLOSE_S to take the closing
        handshake, and then the socket is cut regardless, since a protocol that counts itself
        closed, or an iTerm2 that never answers, would leave it open. The cut happens on every
        way out, a cancelled release included."""
        websocket = getattr(connection, "websocket", None)
        try:
            dispatch = getattr(connection, "_Connection__dispatch_forever_future", None)
            if dispatch is not None:
                dispatch.cancel()
                await asyncio.wait({dispatch}, timeout=ITERM_CLOSE_S)
                if dispatch.done() and not dispatch.cancelled():
                    dispatch.exception()        # seen here, so asyncio doesn't report it as lost
            if websocket is not None:
                await asyncio.wait_for(websocket.close(), ITERM_CLOSE_S)
        except Exception as e:
            log.debug("iTerm2: closing a connection: %r", e)
        finally:
            transport = getattr(websocket, "transport", None)
            if transport is not None:
                transport.abort()               # nothing to do once the socket is closed

    def _forget(self, app) -> None:
        """Take a connection's subscriptions and the library's App made over it out of the
        library's tables, which last as long as the process does: otherwise every connection
        adds callbacks there, and the old App keeps answering announcements. iTerm2 drops its
        side of them with the connection."""
        tokens, self._tokens = self._tokens + list(getattr(app, "tokens", None) or ()), []
        for token in tokens:
            if not (isinstance(token, tuple) and len(token) == 2):
                continue
            key, callback = token
            handlers = iterm2_notifications._handlers.get(key)
            if handlers and callback in handlers:
                handlers.remove(callback)
                if not handlers:
                    del iterm2_notifications._handlers[key]
        iterm2_forget_app()

    @staticmethod
    async def _app_for(connection):
        """The library's App, made over this connection. The library keeps one App for the
        whole process and refreshes it over the connection it was made with, and forgets it only
        in Connection.run(), which agent-farm doesn't use. So after iTerm2 restarted, every new
        connection refreshed the old App over the dead one and failed at once."""
        iterm2_forget_app()
        return await iterm2.async_get_app(connection)

    def _failed(self, e: BaseException) -> None:
        # One refusal is often iTerm2 starting up; a run of them is worth a warning.
        self._failures += 1
        if self._failures >= 3:
            self.state = "refused"
            if _debounce.ok("iterm2-connect"):
                log.warning("iTerm2: could not connect %d times in a row: %r", self._failures, e)
        else:
            log.info("iTerm2: could not connect (%d): %r", self._failures, e)

    async def _connect(self):
        """One pass request, then the connection. The pass is in the environment only while
        connecting, since every program agent-farm starts would inherit it, and iTerm2 takes it
        only once anyway."""
        if not iterm2_auth.applescript_auth_disabled():
            pair = await asyncio.to_thread(iterm2_auth.request_cookie_and_key, True, ITERM_APP_NAME,
                                           iterm2_auth.CommandLineApplescriptRunner)
            cookie, key = pair.split(" ")
            os.environ["ITERM2_COOKIE"], os.environ["ITERM2_KEY"] = cookie, key
        try:
            return await self._create()
        finally:
            os.environ.pop("ITERM2_COOKIE", None)
            os.environ.pop("ITERM2_KEY", None)

    async def _create(self):
        """A new connection, given ITERM_CONNECT_S. One that arrives after that, or after the
        wait was cancelled, is released instead of being left open."""
        async def create():
            try:
                return await iterm2.Connection.async_create()
            except SystemExit:                  # the library exits when iTerm2 finds it too old
                raise RuntimeError("iTerm2 turned down this version of its Python API library") from None
        task = asyncio.ensure_future(create())
        try:
            done, _ = await asyncio.wait({task}, timeout=ITERM_CONNECT_S)
        except BaseException:
            self._release_when_made(task)
            raise
        if task in done:
            return task.result()
        self._release_when_made(task)
        raise TimeoutError(f"iTerm2 did not answer within {ITERM_CONNECT_S:.0f}s")

    def _release_when_made(self, task) -> None:
        def made(t) -> None:
            if not t.cancelled() and t.exception() is None:
                release = asyncio.ensure_future(self._release(t.result()))
                self._releasing.add(release)
                release.add_done_callback(self._releasing.discard)
        task.add_done_callback(made)
        task.cancel()

    async def _follow(self, connection) -> None:
        """Re-read the map whenever iTerm2 announces a change, and every ITERM_RECHECK_S, until
        the connection closes."""
        changed = asyncio.Event()

        async def on_change(_connection, _message) -> None:
            changed.set()
        for subscribe in (async_subscribe_to_layout_change_notification,
                          async_subscribe_to_new_session_notification,
                          async_subscribe_to_terminate_session_notification):
            self._tokens.append(await subscribe(connection, on_change))
        self._app = await self._app_for(connection)
        self.connected, self.state, self.connected_at = True, "connected", time.time()
        log.info("iTerm2: connected, following its tabs")
        closed = asyncio.ensure_future(connection.websocket.wait_closed())
        try:
            while True:
                await self._read(self._app)
                waiter = asyncio.ensure_future(changed.wait())
                await asyncio.wait({waiter, closed}, timeout=ITERM_RECHECK_S,
                                   return_when=asyncio.FIRST_COMPLETED)
                waiter.cancel()
                if closed.done():
                    log.info("iTerm2: the connection closed")
                    return
                if changed.is_set():
                    await asyncio.sleep(ITERM_SETTLE_S)
                    changed.clear()
                await self._app.async_refresh()
        finally:
            closed.cancel()

    async def _read(self, app) -> None:
        m = {}
        for window in app.terminal_windows:
            for tab in window.tabs:
                for session in tab.sessions:
                    tty = await session.async_get_variable("tty")
                    if isinstance(tty, str) and tty:
                        name = await session.async_get_variable("name")
                        m[tty] = {"id": session.session_id, "tty": tty, "name": name if isinstance(name, str) else ""}
        self.by_tty = m
        self.beat_at = time.monotonic()

    def refresh_once(self) -> None:
        """Read the map over a connection of its own and close it (the collector's dump)."""
        if iterm2 is None or not iterm_running():
            return

        async def once() -> None:
            connection, app = await self._connect(), None
            try:
                app = await self._app_for(connection)
                await self._read(app)
            finally:
                self._forget(app)
                await self._release(connection)
        try:
            asyncio.run(once())
        except Exception as e:
            log.info("iTerm2: one-shot read failed: %r", e)

    def lookup(self, tty: str) -> dict:
        if not tty:
            return {}
        if not tty.startswith("/dev/"):
            tty = "/dev/" + tty
        return self.by_tty.get(tty, {})

    @staticmethod
    def activate(bundle_id: str, label: str = "") -> tuple[bool, str]:
        """Bring an application to the front through Launch Services (`open -b`). Unlike an
        AppleScript `activate` this needs no Automation permission, which matters now that
        agent-farm is its own app rather than a TUI inside iTerm2."""
        try:
            r = subprocess.run([OPEN, "-b", bundle_id], capture_output=True, text=True, timeout=5)
        except Exception as e:
            log.exception("focus %s: open -b %s failed to run", label, bundle_id)
            return False, repr(e)
        if r.returncode == 0:
            log.info("focus %s: activated %s", label, bundle_id)
            return True, ""
        msg = (r.stderr or r.stdout).strip()[:300]
        log.warning("focus %s: open -b %s rc=%d :: %s", label, bundle_id, r.returncode, msg)
        return False, msg or f"open exited {r.returncode}"

    def focus_app(self, label: str = "") -> tuple[bool, str]:
        """Bring the Claude desktop app to the front (sessions that run inside it have no
        terminal to focus). The app exposes no way to select a particular conversation."""
        return self.activate(CLAUDE_APP_BUNDLE_ID, label)

    def focus(self, session_id: str, label: str = "") -> tuple[bool, str]:
        """Bring an iTerm2 session to the front: over the connection when there is one, else
        through `it2 session focus <session-id>` (positional)."""
        if not self.available:
            log.warning("focus %s: neither iTerm2's Python API nor it2 at %s", label, IT2)
            return False, "it2 not installed"
        if not session_id:
            log.warning("focus %s: no iTerm2 session id mapped", label)
            return False, "no iTerm2 session mapped"
        # Order matters. First make iTerm2 the active app (through Launch Services: macOS
        # ignores an app activating itself from behind another app), then have iTerm2
        # select the tab and order its window front: an *active* app ordering a window
        # front switches to that window's Space. The other way round raced, and macOS
        # would activate iTerm2 on whatever window it already had on the current Space,
        # leaving the target on a Space the user was not looking at.
        ok, why = self.activate(ITERM_BUNDLE_ID, label)
        if not ok:
            return False, why
        loop, app = self._loop, self._app
        if self.connected and loop is not None and app is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._select(app, session_id), loop).result(ITERM_FOCUS_S)
                log.info("focus %s: ok (session %s)", label, session_id)
                return True, ""
            except Exception as e:
                log.info("focus %s: over the connection failed (%r); trying it2", label, e)
        if not os.path.exists(IT2):
            return False, "iTerm2 is not connected"
        cmd = [IT2, "session", "focus", session_id]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
        except Exception as e:
            log.exception("focus %s: %s failed to run", label, " ".join(cmd))
            return False, repr(e)
        if r.returncode != 0:
            msg = (r.stderr or r.stdout).strip()[:300]
            log.warning("focus %s: rc=%d cmd=%s :: %s", label, r.returncode, " ".join(cmd), msg)
            return False, msg or f"it2 exited {r.returncode}"
        log.info("focus %s: ok (session %s)", label, session_id)
        return True, ""

    @staticmethod
    async def _select(app, session_id: str) -> None:
        session = app.get_session_by_id(session_id)
        if session is None:
            raise LookupError(f"no iTerm2 session {session_id}")
        await session.async_activate(select_tab=True, order_window_front=True)


def heart_words(state: str, connected_at: float, sessions: int, now: float) -> str:
    """What the fleet line's tooltip says about the connection to iTerm2."""
    if state == "connected":
        return (f"♥ iTerm2: connected for {fmt_age(connected_at, now)}, {sessions} session{'s' if sessions != 1 else ''} "
                "mapped; it beats when iTerm2 announces a change, and once a minute besides")
    if state == "not running":
        return "♡ iTerm2 is not running; agent-farm connects when it starts"
    if state == "refused":
        return ("♡ iTerm2 keeps turning the connection down: check iTerm2 ▸ Settings ▸ General ▸ Magic ▸ "
                "Enable Python API; details in the log")
    if state == "starting":
        return "♡ connecting to iTerm2…"
    return ""


def _codex_apps() -> list[Path]:
    """Where the ChatGPT app can be: installed for everyone, then for this user."""
    return [CODEX_APP, Path.home() / "Applications" / CODEX_APP.name]


def find_codex() -> str:
    """The codex inside the ChatGPT app, else the command-line tool's, else ''."""
    candidates = [str(app / CODEX_IN_APP) for app in _codex_apps()] + list(CODEX_CLI_CANDIDATES)
    return next((c for c in candidates if os.path.isfile(c) and os.access(c, os.X_OK)), "")


def focus_codex(label: str = "") -> tuple[bool, str]:
    """Bring Codex Desktop to the front. Like the Claude app, it exposes no way to select a
    particular conversation."""
    app = next((app for app in _codex_apps() if app.exists()), None)
    if app is None:
        return False, "Codex Desktop app not found"
    try:
        r = subprocess.run([OPEN, "-a", str(app)], capture_output=True, text=True, timeout=5)
    except Exception as e:
        return False, repr(e)
    return (True, "") if r.returncode == 0 else (False, (r.stderr or "open failed")[:300])


# --------------------------------------------------------------------------- #
# The Mac's side of desktop.py
# --------------------------------------------------------------------------- #
class ITermHost(SessionHost):
    """Sessions in iTerm2 tabs, found through the tab map, and sessions in the Claude and Codex apps."""

    def __init__(self):
        self.map = ITerm2Map()

    def start(self) -> None:
        self.map.start_background()

    def refresh_once(self) -> None:
        self.map.refresh_once()

    def locate(self, inst) -> tuple[str, str]:
        it = self.map.lookup(inst.tty)
        return it.get("id", ""), it.get("title") or it.get("name") or ""

    def target(self, inst) -> str:
        return f"iTerm session {inst.host_session!r} title {inst.host_title!r}"

    def focus(self, inst, label: str = "") -> tuple[bool, str]:
        if inst.is_codex_app:
            return focus_codex(label)
        if inst.is_app:
            return self.map.focus_app(label)
        return self.map.focus(inst.host_session, label)

    def focus_support(self) -> FocusSupport:
        if not self.map.available:
            return FocusSupport(False, "it2 missing — open (o) unavailable",
                                "iTerm2's it2 CLI was not found, so the o key cannot open tabs")
        return FocusSupport(True)

    def heart(self) -> Heart | None:
        m = self.map
        if m.state == "unavailable":
            return None
        state = m.state if m.state in ("connected", "refused") else "waiting"
        return Heart(state, time.monotonic() - m.beat_at,
                     heart_words(m.state, m.connected_at, len(m.by_tty), time.time()))


class MacDesktop(Desktop):
    name = "macOS"
    this_machine = "this Mac"
    log_folder_hint = "Monitor ▸ Open Log Folder"
    git_install_hint = GIT_INSTALL_HINT
    git_timeout_detail = ("folder not readable yet: allow agent-farm under System Settings > "
                          "Privacy & Security > Files and Folders")
    git_timeout_cause = ("macOS is probably waiting for agent-farm to be allowed under System Settings > "
                         "Privacy & Security > Files and Folders")
    sign_in_words = "reads the Claude Code sign-in from your Keychain, so macOS may ask you to allow it"
    sign_in_store = "Keychain"
    curl = "/usr/bin/curl"

    def app_log_dir(self, app: str) -> Path:
        return Path.home() / "Library" / "Logs" / app

    def app_data_dir(self, app: str) -> Path:
        return Path.home() / "Library" / "Application Support" / app

    def find_git(self) -> str:
        return find_git()

    def codex_executable(self) -> str:
        return find_codex()

    def read_sign_in(self) -> tuple[str | None, str]:
        return read_keychain(keychain_service(), keychain_account())

    secret_store = "the Keychain"

    def read_secret(self, name: str) -> tuple[tuple[str, ...], str]:
        return read_secret(name)

    def keep_secret(self, name: str, secret: str) -> str:
        return keep_secret(name, secret)

    def read_process_table(self) -> list[Proc]:
        return read_process_table()

    def session_host(self) -> SessionHost:
        return ITermHost()
