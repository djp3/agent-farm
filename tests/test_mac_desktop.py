"""The Mac's side of desktop.py (mac_desktop.py), as tests/test_linux_desktop.py is Linux's.

The tab map comes over one connection to iTerm2's Python API: one pass per connection, never
while iTerm2 is not running, the pass out of the environment once connected, a re-read on each
announcement and once a minute, and focus over the connection when there is one. A session is
brought forward by activating iTerm2 through Launch Services first. git is Homebrew's, else
Apple's when the developer tools are installed, else none (Apple's stub would pop up the
installer dialog). The process table is read in one call. Every helper program is run by
absolute path."""
import asyncio
import ctypes
import errno
import fcntl
import os
import subprocess
import sys
import termios
import threading
import types

import psutil
import pytest

import collector
import linux_desktop
import mac_desktop
from desktop import Proc
from mac_desktop import ITerm2Map


class FakeSession:
    def __init__(self, sid, tty, name="tab"):
        self.session_id, self.tty, self.name = sid, tty, name
        self.activated = None

    async def async_get_variable(self, name):
        return {"tty": self.tty, "name": self.name}[name]

    async def async_activate(self, select_tab=True, order_window_front=True):
        self.activated = (select_tab, order_window_front)


class FakeTab:
    def __init__(self, *sessions):
        self.sessions = list(sessions)


class FakeWindow:
    def __init__(self, *tabs):
        self.tabs = list(tabs)


class FakeApp:
    def __init__(self, *windows):
        self.terminal_windows = list(windows)
        self.refreshes = 0

    async def async_refresh(self):
        self.refreshes += 1

    def get_session_by_id(self, sid):
        return next((s for w in self.terminal_windows for t in w.tabs for s in t.sessions if s.session_id == sid), None)


def test_the_pass_is_fetched_once_under_agent_farms_name_and_leaves_the_environment(monkeypatch):
    monkeypatch.delenv("ITERM2_COOKIE", raising=False)
    asked, seen = [], {}
    monkeypatch.setattr(mac_desktop.iterm2_auth, "applescript_auth_disabled", lambda: False)
    monkeypatch.setattr(mac_desktop.iterm2_auth, "request_cookie_and_key",
                        lambda launch, name, runner: asked.append((launch, name)) or "COOKIE-SECRET KEY-SECRET")

    async def create():
        seen["cookie"] = os.environ.get("ITERM2_COOKIE")
        return "connection"
    monkeypatch.setattr(mac_desktop.iterm2.Connection, "async_create", staticmethod(create))
    assert asyncio.run(ITerm2Map()._connect()) == "connection"
    assert asked == [(True, "agent-farm")] and seen["cookie"] == "COOKIE-SECRET"
    assert "ITERM2_COOKIE" not in os.environ and "ITERM2_KEY" not in os.environ

    async def refused():
        raise ConnectionRefusedError("no")
    monkeypatch.setattr(mac_desktop.iterm2.Connection, "async_create", staticmethod(refused))
    with pytest.raises(ConnectionRefusedError):
        asyncio.run(ITerm2Map()._connect())
    assert "ITERM2_COOKIE" not in os.environ                        # gone on failure too


def test_the_librarys_exit_on_an_old_version_is_an_error_not_an_exit(monkeypatch):
    monkeypatch.setattr(mac_desktop.iterm2_auth, "applescript_auth_disabled", lambda: True)

    async def exits():
        raise SystemExit(1)
    monkeypatch.setattr(mac_desktop.iterm2.Connection, "async_create", staticmethod(exits))
    with pytest.raises(RuntimeError):
        asyncio.run(ITerm2Map()._connect())


def test_while_iterm2_is_not_running_nothing_is_asked_and_the_map_empties(monkeypatch):
    m = ITerm2Map()
    m.by_tty = {"/dev/ttys001": {"id": "old"}}
    monkeypatch.setattr(mac_desktop, "iterm_running", lambda: False)

    async def must_not_connect():
        raise AssertionError("no pass request or connection while iTerm2 is not running")
    monkeypatch.setattr(m, "_connect", must_not_connect)

    class Stop(Exception):
        pass

    async def stop(_s):
        raise Stop
    monkeypatch.setattr(mac_desktop.asyncio, "sleep", stop)
    with pytest.raises(Stop):
        asyncio.run(m._follow_forever())
    assert m.by_tty == {}


def test_the_map_covers_every_window_tab_and_session():
    app = FakeApp(FakeWindow(FakeTab(FakeSession("A", "/dev/ttys001", "one"), FakeSession("B", "/dev/ttys002")),
                             FakeTab(FakeSession("C", ""))),
                  FakeWindow(FakeTab(FakeSession("D", "/dev/ttys004", None))))
    m = ITerm2Map()
    asyncio.run(m._read(app))
    assert set(m.by_tty) == {"/dev/ttys001", "/dev/ttys002", "/dev/ttys004"}        # no tty, no entry
    assert m.lookup("ttys001") == {"id": "A", "tty": "/dev/ttys001", "name": "one"}
    assert m.lookup("/dev/ttys004")["name"] == ""
    assert m.lookup("") == {} and m.lookup("ttys009") == {}


class FakeWebsocket:
    def __init__(self):
        self.closed = asyncio.Event()

    async def wait_closed(self):
        await self.closed.wait()


class FakeConnection:
    def __init__(self):
        self.websocket = FakeWebsocket()


def _follow_with(monkeypatch, app, recheck_s=60.0):
    callbacks = []

    async def subscribe(_connection, callback):
        callbacks.append(callback)
    for name in ("async_subscribe_to_layout_change_notification", "async_subscribe_to_new_session_notification",
                 "async_subscribe_to_terminate_session_notification"):
        monkeypatch.setattr(mac_desktop, name, subscribe)

    async def get_app(_connection):
        return app
    monkeypatch.setattr(mac_desktop.iterm2, "async_get_app", get_app)
    monkeypatch.setattr(mac_desktop, "ITERM_SETTLE_S", 0.01)
    monkeypatch.setattr(mac_desktop, "ITERM_RECHECK_S", recheck_s)
    return callbacks


def test_an_announcement_rereads_the_map_and_a_closed_connection_ends_it(monkeypatch):
    tab = FakeTab(FakeSession("A", "/dev/ttys001"))
    app = FakeApp(FakeWindow(tab))
    callbacks = _follow_with(monkeypatch, app)
    m, connection = ITerm2Map(), FakeConnection()

    async def scenario():
        follow = asyncio.ensure_future(m._follow(connection))
        await asyncio.sleep(0.05)
        assert m.connected and set(m.by_tty) == {"/dev/ttys001"} and app.refreshes == 0
        tab.sessions.append(FakeSession("B", "/dev/ttys002"))          # a new tab...
        for callback in callbacks:                                     # ...is a burst of announcements
            await callback(connection, None)
        await asyncio.sleep(0.1)
        assert set(m.by_tty) == {"/dev/ttys001", "/dev/ttys002"} and app.refreshes == 1
        connection.websocket.closed.set()                              # iTerm2 quit
        await asyncio.wait_for(follow, 1)
    asyncio.run(scenario())
    assert len(callbacks) == 3                                         # layout, new session, ended session


def test_without_announcements_it_still_rereads_now_and_then(monkeypatch):
    app = FakeApp(FakeWindow(FakeTab(FakeSession("A", "/dev/ttys001"))))
    _follow_with(monkeypatch, app, recheck_s=0.02)
    m, connection = ITerm2Map(), FakeConnection()

    async def scenario():
        follow = asyncio.ensure_future(m._follow(connection))
        await asyncio.sleep(0.15)
        connection.websocket.closed.set()
        await asyncio.wait_for(follow, 1)
    asyncio.run(scenario())
    assert app.refreshes >= 3


def _loop_in_thread():
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    return loop


def test_focus_goes_over_the_connection_after_activating_iterm2(monkeypatch):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return mac_desktop.subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(mac_desktop.subprocess, "run", run)
    session = FakeSession("S-1", "/dev/ttys001")
    m = ITerm2Map()
    m.available, m.connected, m._app, m._loop = True, True, FakeApp(FakeWindow(FakeTab(session))), _loop_in_thread()
    try:
        assert m.focus("S-1", "label") == (True, "")
        assert calls == [[mac_desktop.OPEN, "-b", mac_desktop.ITERM_BUNDLE_ID]]       # no it2
        assert session.activated == (True, True)
        # a session the connection does not know falls back to it2
        monkeypatch.setattr(mac_desktop.os.path, "exists", lambda p: True)
        assert m.focus("S-gone", "label") == (True, "")
        assert calls[-1] == [mac_desktop.IT2, "session", "focus", "S-gone"]
    finally:
        m._loop.call_soon_threadsafe(m._loop.stop)


def test_focus_without_a_connection_or_it2_says_so(monkeypatch):
    monkeypatch.setattr(mac_desktop.subprocess, "run",
                        lambda cmd, **kw: mac_desktop.subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(mac_desktop.os.path, "exists", lambda p: False)
    m = ITerm2Map()
    m.available = True
    assert m.focus("S-1", "label") == (False, "iTerm2 is not connected")


def test_told_to_leave_iterm2_alone_it_is_asked_for_no_pass_though_it_runs(monkeypatch):
    """What tests/test_grange_core.py tells the whole program, which conftest does not reach."""
    table = [Proc(os.getpid(), os.getppid(), "python"), Proc(2, 1, "iTerm2")]      # without us it is not believed
    monkeypatch.setattr(mac_desktop, "read_process_table", lambda: table)
    assert mac_desktop.iterm_running()
    monkeypatch.setenv("AGENT_FARM_ITERM2", "off")
    assert not mac_desktop.iterm_running()
    monkeypatch.setattr(ITerm2Map, "_connect", lambda self: pytest.fail("it was connected to"))
    follower = ITerm2Map()
    follower.refresh_once()
    assert follower.by_tty == {}


def test_iterm_running_reads_the_process_table(monkeypatch):
    def running(name):
        table = [Proc(os.getpid(), os.getppid(), "python"), Proc(2, 1, name)]
        monkeypatch.setattr(mac_desktop, "read_process_table", lambda: table)
        return mac_desktop.iterm_running()
    assert running("iTerm2")
    assert not running("iTermServer-3.7.2")


# ---- the process table --------------------------------------------------------------------- #
on_a_mac = pytest.mark.skipif(sys.platform != "darwin", reason="reads the Mac's own process table")


def _kinfo(pid, ppid, name, device=mac_desktop.NO_DEVICE):
    return mac_desktop.KINFO_PROC.pack(pid, name, ppid, device)


def _me():
    return _kinfo(os.getpid(), os.getppid(), b"python")


@on_a_mac
def test_the_process_table_has_a_childs_parent_name_and_terminal():
    """The real table, against a process whose every field is known: the layout it is read by is
    the one this macOS has."""
    ours, its = os.openpty()
    child = subprocess.Popen(["/bin/cat"], stdin=its, stdout=its, stderr=its, start_new_session=True,
                             preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
    apart = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)       # in no terminal
    try:
        table = {p.pid: p for p in mac_desktop.read_process_table()}
        assert table[child.pid] == Proc(child.pid, os.getpid(), "cat", os.ttyname(its))
        assert table[apart.pid] == Proc(apart.pid, os.getpid(), "sleep", "")
        assert table[1].name == "launchd" and table[1].ppid == 0
    finally:
        for p in (child, apart):
            p.kill()
            p.wait()
        os.close(ours)
        os.close(its)


@on_a_mac
def test_the_mac_never_asks_about_each_process_in_turn(monkeypatch):
    """With 1,700 processes that was 80 ms of CPU every second."""
    def one_at_a_time(*a, **k):
        raise AssertionError("psutil.process_iter makes several calls for every process")
    monkeypatch.setattr(psutil, "process_iter", one_at_a_time)
    assert any(p.pid == os.getpid() for p in mac_desktop.MacDesktop().process_table())


@pytest.mark.parametrize("table", [
    lambda: _kinfo(os.getpid(), os.getppid() + 1, b"python"),        # not where our parent is kept
    lambda: _me() + b"\0" * 8,                                       # records of another size
    lambda: (_ for _ in ()).throw(OSError(1, "Operation not permitted")),
])
def test_a_table_of_another_layout_is_not_believed(monkeypatch, table):
    class P:
        info = {"pid": 5, "ppid": 1, "name": "claude"}
    monkeypatch.setattr(mac_desktop, "_kinfo_procs", table)
    monkeypatch.setattr(psutil, "process_iter", lambda attrs: [P()])
    assert mac_desktop.MacDesktop().process_table() == [Proc(5, 1, "claude", None)]


def test_a_table_that_outgrows_its_room_is_asked_for_again(monkeypatch):
    """Processes start between asking how big the table is and reading it."""
    answers = []

    class Libc:
        def sysctl(self, mib, n, table, size, new, new_size):
            answers.append("size" if table is None else "table")
            if table is None:
                size._obj.value = len(_me())
            elif answers.count("table") < 3:
                ctypes.set_errno(errno.ENOMEM)
                return -1
            else:
                ctypes.memmove(table, _me(), len(_me()))
                size._obj.value = len(_me())
            return 0
    monkeypatch.setattr(mac_desktop, "_libc", Libc())
    assert mac_desktop.read_process_table() == [Proc(os.getpid(), os.getppid(), "python", "")]
    assert answers == ["size", "table"] * 3


def test_a_terminal_its_device_number_does_not_name_is_left_to_ps(monkeypatch):
    pty = os.makedev(16, 7)
    monkeypatch.setattr(mac_desktop.os, "stat", lambda path: types.SimpleNamespace(
        st_rdev={"/dev/ttys007": pty}[path]))
    assert mac_desktop._tty_path(pty) == "/dev/ttys007"
    assert mac_desktop._tty_path(mac_desktop.NO_DEVICE) == ""
    assert mac_desktop._tty_path(os.makedev(4, 7)) is None          # another driver's number 7

    def gone(path):
        raise FileNotFoundError(path)
    monkeypatch.setattr(mac_desktop.os, "stat", gone)
    assert mac_desktop._tty_path(pty) is None


def test_the_map_records_its_state_and_each_beat(monkeypatch):
    app = FakeApp(FakeWindow(FakeTab(FakeSession("A", "/dev/ttys001"))))
    callbacks = _follow_with(monkeypatch, app)
    m, connection = ITerm2Map(), FakeConnection()
    assert m.state == "starting" and m.beat_at == 0.0

    async def scenario():
        follow = asyncio.ensure_future(m._follow(connection))
        await asyncio.sleep(0.05)
        assert m.state == "connected" and m.connected_at > 0
        first = m.beat_at
        assert first > 0
        await callbacks[0](connection, None)
        await asyncio.sleep(0.1)
        assert m.beat_at > first                                       # an announcement is a beat
        connection.websocket.closed.set()
        await asyncio.wait_for(follow, 1)
    asyncio.run(scenario())
    for _ in range(3):
        m._failed(ConnectionRefusedError("no"))
    assert m.state == "refused"


def test_the_heart_beats_and_says_what_it_shows():
    import main
    from desktop import Heart
    look = lambda state, age: main.heart_look(Heart(state, age, ""))
    assert look("connected", 0.2) == (main.HEART, main.HEART_BEAT)
    assert look("connected", 30.0) == (main.HEART, main.HEART_CALM)
    assert look("waiting", 0.0) == (main.HEART_HOLLOW, main.GRAY)
    assert look("refused", 0.0) == (main.HEART_HOLLOW, main.RED)
    line = main.fleet_line([], False, 0, "", look("connected", 0.2))
    assert line.plain.startswith("♥ ") and line.spans[0].style == main.HEART_BEAT
    assert not main.fleet_line([], False, 0).plain.startswith("♥")
    assert "connected for 2m00s, 14 sessions" in mac_desktop.heart_words("connected", 100.0, 14, 220.0)
    assert "Enable Python API" in mac_desktop.heart_words("refused", 0, 0, 1.0)
    assert "not running" in mac_desktop.heart_words("not running", 0, 0, 1.0)
    tip = main.fleet_tooltip([], main.get_ordering(main.DEFAULT_ORDERING), 0, heart_words="♡ connecting to iTerm2…")
    assert "♡ connecting to iTerm2…" in tip


def test_the_host_turns_the_maps_state_into_the_heart(monkeypatch):
    """Not running and starting both wait (a gray hollow heart); with no Python API, no heart."""
    host = mac_desktop.ITermHost()
    m = host.map
    for state, shown in (("connected", "connected"), ("refused", "refused"),
                         ("not running", "waiting"), ("starting", "waiting")):
        m.state = state
        assert host.heart().state == shown, state
        assert host.heart().words == mac_desktop.heart_words(state, m.connected_at, len(m.by_tty), 0) \
            or state == "connected"
    m.state = "unavailable"
    assert host.heart() is None


# ---- releasing connections (2026-11-18: 509 leaked connections hung iTerm2) ----------------- #
class FakeTransport:
    def __init__(self):
        self.aborted = False

    def abort(self):
        self.aborted = True


class ClosingWebsocket(FakeWebsocket):
    def __init__(self, close_hangs=False):
        super().__init__()
        self.close_hangs, self.close_calls, self.transport = close_hangs, 0, FakeTransport()

    async def close(self):
        self.close_calls += 1
        if self.close_hangs:                                           # a stuck iTerm2 never answers
            await asyncio.Event().wait()
        self.closed.set()


class ReleasableConnection:
    """Shaped like iterm2.Connection: a websocket, and the library's reader as a task."""
    def __init__(self, close_hangs=False):
        self.websocket = ClosingWebsocket(close_hangs)
        self._Connection__dispatch_forever_future = asyncio.ensure_future(asyncio.Event().wait())

    @property
    def released(self):
        return self.websocket.transport.aborted and self._Connection__dispatch_forever_future.done()


class Stop(Exception):
    pass


def _drive(monkeypatch, m, follow, cycles):
    """Run _follow_forever with iTerm2 running for `cycles` connections, each followed by
    `follow`. Returns the waits between them, the connections, and how many were open at once
    when each was made."""
    waits, made, open_at_connect = [], [], []
    monkeypatch.setattr(mac_desktop, "iterm_running", lambda: True)

    async def connect():
        open_at_connect.append(sum(not c.released for c in made))
        made.append(ReleasableConnection())
        return made[-1]
    monkeypatch.setattr(m, "_connect", connect)
    monkeypatch.setattr(m, "_follow", follow)

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) >= cycles:
            raise Stop
    monkeypatch.setattr(m, "_sleep", sleep)
    with pytest.raises(Stop):
        asyncio.run(m._follow_forever())
    return waits, made, open_at_connect


async def _closed_at_once(_connection):
    from websockets.exceptions import ConnectionClosedError
    raise ConnectionClosedError(None, None)                           # what every reconnect hit


def test_a_connection_that_fails_is_closed_and_cut(monkeypatch):
    m = ITerm2Map()
    _, made, _ = _drive(monkeypatch, m, _closed_at_once, 1)
    (connection,) = made
    assert connection.websocket.close_calls == 1                       # a closing handshake first
    assert connection.websocket.transport.aborted                      # then the socket, regardless
    assert connection._Connection__dispatch_forever_future.cancelled()  # and the library's reader
    assert not m.connected and m.state == "starting" and m._app is None


def test_a_close_that_never_finishes_still_cuts_the_socket(monkeypatch):
    monkeypatch.setattr(mac_desktop, "ITERM_CLOSE_S", 0.05)

    async def scenario():
        connection = ReleasableConnection(close_hangs=True)
        await asyncio.wait_for(ITerm2Map()._release(connection), 1)
        return connection
    connection = asyncio.run(scenario())
    assert connection.websocket.close_calls == 1 and connection.released


def test_a_release_cancelled_while_the_reader_stops_still_cuts_the_socket():
    async def slow_reader():
        while True:                                                    # shrugs off the first cancel
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(10)

    async def scenario():
        connection = ReleasableConnection()
        connection._Connection__dispatch_forever_future.cancel()
        reader = connection._Connection__dispatch_forever_future = asyncio.ensure_future(slow_reader())
        await asyncio.sleep(0)
        release = asyncio.ensure_future(ITerm2Map()._release(connection))
        await asyncio.sleep(0.05)                                      # waiting on the reader now
        release.cancel()
        with pytest.raises(asyncio.CancelledError):
            await release
        reader.cancel()
        return connection
    connection = asyncio.run(scenario())
    assert connection.websocket.close_calls == 0                       # no time for a goodbye...
    assert connection.websocket.transport.aborted                      # ...but the socket is cut


def test_failures_back_off_instead_of_reconnecting_every_second(monkeypatch):
    waits, made, open_at_connect = _drive(monkeypatch, ITerm2Map(), _closed_at_once, 10)
    assert waits == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0, 60.0]
    assert all(c.released for c in made)
    assert max(open_at_connect) == 0                                   # never more than the one in use


def test_only_a_connection_that_settled_resets_the_wait(monkeypatch):
    app = FakeApp(FakeWindow(FakeTab(FakeSession("A", "/dev/ttys001"))))
    m = ITerm2Map()
    plan = iter(["drop", "drop", "read", "drop", "read+steady", "drop"])

    async def follow(_connection):
        step = next(plan)
        if step.startswith("read"):
            await m._read(app)                                         # got as far as reading the map
        if step == "read+steady":
            monkeypatch.setattr(mac_desktop, "ITERM_STEADY_S", 0.0)      # ...and lasted long enough
        await _closed_at_once(_connection)
    waits, _, _ = _drive(monkeypatch, m, follow, 6)
    # a read alone doesn't settle it (iTerm2 can drop a connection right after); a read that lasted does
    assert waits == [1.0, 2.0, 4.0, 8.0, 1.0, 2.0]


def test_a_connection_made_after_the_timeout_is_released(monkeypatch):
    monkeypatch.setattr(mac_desktop.iterm2_auth, "applescript_auth_disabled", lambda: True)
    monkeypatch.setattr(mac_desktop, "ITERM_CONNECT_S", 0.05)
    made = []

    async def late():
        made.append(ReleasableConnection())
        try:
            await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            pass                                                       # the handshake finished anyway
        return made[0]
    monkeypatch.setattr(mac_desktop.iterm2.Connection, "async_create", staticmethod(late))

    async def scenario():
        with pytest.raises(TimeoutError):
            await ITerm2Map()._connect()
        await asyncio.sleep(0.1)
    asyncio.run(scenario())
    assert made[0].released


def test_a_new_connection_gets_a_new_app_not_the_old_one_over_a_dead_connection(monkeypatch):
    """The root cause of the instant failures: iterm2.async_get_app keeps one App for the process
    and refreshes it over the connection it was made with, which died with the old iTerm2."""
    from websockets.exceptions import ConnectionClosedError

    class OldApp:
        async def async_refresh(self):
            raise ConnectionClosedError(None, None)
    monkeypatch.setattr(mac_desktop.iterm2.App, "instance", OldApp())
    fresh = FakeApp()

    async def construct(connection):
        return fresh
    monkeypatch.setattr(mac_desktop.iterm2.App, "async_construct", staticmethod(construct))
    assert asyncio.run(ITerm2Map._app_for("new connection")) is fresh


def test_releasing_forgets_the_subscriptions_and_the_app(monkeypatch):
    handlers = mac_desktop.iterm2_notifications._handlers
    mine, theirs, apps = object(), object(), object()
    monkeypatch.setitem(handlers, ("s1", 1), [mine, theirs])
    monkeypatch.setitem(handlers, ("s2", 2), [apps])

    class App:
        tokens = [(("s2", 2), apps)]
    monkeypatch.setattr(mac_desktop.iterm2.App, "instance", App)
    m = ITerm2Map()
    m._tokens = [(("s1", 1), mine), None]                              # a fake subscription returns None
    m._forget(App())
    assert handlers[("s1", 1)] == [theirs] and ("s2", 2) not in handlers
    assert mac_desktop.iterm2.App.instance is None and m._tokens == []


def test_the_one_shot_read_releases_its_connection(monkeypatch):
    app = FakeApp(FakeWindow(FakeTab(FakeSession("A", "/dev/ttys001"))))
    made = []
    monkeypatch.setattr(mac_desktop, "iterm_running", lambda: True)

    async def connect():
        made.append(ReleasableConnection())
        return made[-1]

    async def get_app(_connection):
        return app
    m = ITerm2Map()
    monkeypatch.setattr(m, "_connect", connect)
    monkeypatch.setattr(mac_desktop.iterm2, "async_get_app", get_app)
    m.refresh_once()
    assert set(m.by_tty) == {"/dev/ttys001"} and made[0].released


def test_many_instant_failures_leave_at_most_one_connection_open_to_iterm2(monkeypatch):
    """The 2026-11-18 hang against a real websocket server on a unix socket, where the library
    looks for iTerm2's, and the library's own connection code: every connection fails at once,
    as each one did after iTerm2 crashed, and none of them may stay open."""
    import shutil
    import tempfile
    from websockets.asyncio.server import unix_serve

    home = tempfile.mkdtemp(prefix="af-", dir="/tmp")                  # a unix socket path must be short
    try:
        folder = os.path.join(home, "Library", "Application Support", "iTerm2", "private")
        os.makedirs(folder)
        monkeypatch.setenv("HOME", home)
        monkeypatch.delenv("IT2_SUITE", raising=False)
        monkeypatch.setenv("ITERM2_COOKIE", "test")
        monkeypatch.setenv("ITERM2_KEY", "test")
        monkeypatch.setattr(mac_desktop.iterm2_auth, "applescript_auth_disabled", lambda: True)   # no AppleScript

        def no_tcp(self):
            raise AssertionError("never the real iTerm2's port")
        monkeypatch.setattr(mac_desktop.iterm2.Connection, "_get_tcp_connect_coro", no_tcp)
        monkeypatch.setattr(mac_desktop, "iterm_running", lambda: True)
        _follow_with(monkeypatch, None)
        monkeypatch.setattr(mac_desktop.iterm2, "async_get_app", _closed_at_once)
        m, cycles, now_open, most = ITerm2Map(), [], [0], [0]

        async def sleep(_seconds):
            cycles.append(_seconds)
            if len(cycles) >= 25:
                raise Stop
            await asyncio.sleep(0.02)                                  # time for the server to see a close
        monkeypatch.setattr(m, "_sleep", sleep)

        async def handler(ws):
            now_open[0] += 1
            most[0] = max(most[0], now_open[0])
            try:
                await ws.wait_closed()
            finally:
                now_open[0] -= 1

        async def scenario():
            async with unix_serve(handler, os.path.join(folder, "socket"), subprotocols=["api.iterm2.com"]):
                with pytest.raises(Stop):
                    await m._follow_forever()
                await asyncio.sleep(0.1)
                assert now_open[0] == 0
        asyncio.run(scenario())
        assert len(cycles) == 25 and most[0] == 1
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_a_lost_connection_is_logged_with_where_it_was_raised_now_and_then(monkeypatch, caplog):
    monkeypatch.setattr(mac_desktop, "_debounce", mac_desktop.Debounce())
    with caplog.at_level("INFO", logger=mac_desktop.log.name):
        _drive(monkeypatch, ITerm2Map(), _closed_at_once, 3)
    lost = [r for r in caplog.records if "lost the connection" in r.getMessage()]
    assert len(lost) == 3 and lost[0].exc_info and not lost[1].exc_info and not lost[2].exc_info
    assert "_closed_at_once" in caplog.text                            # the traceback, once
    assert "trying again in 2s" in lost[1].getMessage()


# ---- helper programs, git, and focus -------------------------------------------------------- #
def _fake_run(answers):
    """subprocess.run stand-in: answers maps argv[0] (or the full argv tuple) to stdout."""
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        out = answers.get(tuple(cmd), answers.get(cmd[0]))
        if out is None:
            return subprocess.CompletedProcess(cmd, 1, "", "no")
        return subprocess.CompletedProcess(cmd, 0, out, "")
    return run, calls


def test_homebrew_git_preferred(monkeypatch):
    run, calls = _fake_run({"/opt/homebrew/bin/brew": "/opt/homebrew\n"})
    monkeypatch.setattr(mac_desktop.subprocess, "run", run)
    monkeypatch.setattr(os.path, "exists", lambda p: p == "/opt/homebrew/bin/brew")
    monkeypatch.setattr(os, "access", lambda p, mode: p == "/opt/homebrew/bin/git")
    assert mac_desktop.find_git() == "/opt/homebrew/bin/git"
    assert calls == [["/opt/homebrew/bin/brew", "--prefix"]]      # xcode-select never consulted


def test_apple_git_when_tools_installed_and_no_brew(monkeypatch):
    run, calls = _fake_run({"/usr/bin/xcode-select": "/Library/Developer/CommandLineTools\n"})
    monkeypatch.setattr(mac_desktop.subprocess, "run", run)
    monkeypatch.setattr(os.path, "exists", lambda p: False)
    monkeypatch.setattr(os, "access", lambda p, mode: p == "/usr/bin/git")
    assert mac_desktop.find_git() == "/usr/bin/git"


def test_no_git_when_tools_missing(monkeypatch):
    run, calls = _fake_run({})                                     # xcode-select -p fails
    monkeypatch.setattr(mac_desktop.subprocess, "run", run)
    monkeypatch.setattr(os.path, "exists", lambda p: False)
    monkeypatch.setattr(os, "access", lambda p, mode: True)       # the stub exists, but is unusable
    assert mac_desktop.find_git() == ""


def test_iterm_focus_activates_the_app_before_selecting_the_session(monkeypatch):
    """macOS ignores an app activating itself from behind another app, and only an
    active app ordering a window front switches to that window's Space, so iTerm2 is
    activated through Launch Services first and the session is focused second."""
    run, calls = _fake_run({mac_desktop.OPEN: "", mac_desktop.IT2: ""})
    monkeypatch.setattr(mac_desktop.subprocess, "run", run)
    monkeypatch.setattr(os.path, "exists", lambda path: path == mac_desktop.IT2)
    m = mac_desktop.ITerm2Map()
    m.available = True
    assert m.focus("SESSION-1", "label") == (True, "")
    assert calls == [[mac_desktop.OPEN, "-b", mac_desktop.ITERM_BUNDLE_ID],
                     [mac_desktop.IT2, "session", "focus", "SESSION-1"]]


def test_iterm_focus_stops_when_activation_fails(monkeypatch):
    run, calls = _fake_run({})                                     # open and it2 both fail
    monkeypatch.setattr(mac_desktop.subprocess, "run", run)
    m = mac_desktop.ITerm2Map()
    m.available = True
    ok, why = m.focus("SESSION-1", "label")
    assert ok is False and why
    assert calls == [[mac_desktop.OPEN, "-b", mac_desktop.ITERM_BUNDLE_ID]]   # no focus after a failed activation


def test_a_codex_session_brings_the_chatgpt_app_forward_not_an_iterm2_tab(monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(mac_desktop, "CODEX_APP", tmp_path)
    monkeypatch.setattr(mac_desktop.subprocess, "run",
                        lambda cmd, **kw: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    inst = collector.Instance(pid=2_000_000_001, name="orchard", entrypoint="codex-desktop")
    assert mac_desktop.ITermHost().focus(inst, "orchard") == (True, "")
    assert ran == [[mac_desktop.OPEN, "-a", str(tmp_path)]]

    monkeypatch.setattr(mac_desktop, "CODEX_APP", tmp_path / "missing.app")
    monkeypatch.setattr(mac_desktop.Path, "home", lambda: tmp_path)
    assert mac_desktop.ITermHost().focus(inst, "orchard") == (False, "Codex Desktop app not found")
    assert len(ran) == 1                                 # nothing is opened when the app is not there
    own = tmp_path / "Applications" / "missing.app"
    own.mkdir(parents=True)
    assert mac_desktop.ITermHost().focus(inst, "orchard") == (True, "")
    assert ran[1:] == [[mac_desktop.OPEN, "-a", str(own)]]


def test_find_codex_prefers_the_chatgpt_apps_own_then_the_command_line_tools(monkeypatch, tmp_path):
    def program(path):
        path.parent.mkdir(parents=True)
        path.write_text("")
        path.chmod(0o755)
        return str(path)

    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    program(tmp_path / "bin" / "codex")                  # never looked up on PATH
    monkeypatch.setattr(mac_desktop.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(mac_desktop, "CODEX_APP", tmp_path / "everyone" / "ChatGPT.app")
    monkeypatch.setattr(mac_desktop, "CODEX_CLI_CANDIDATES", (str(tmp_path / "brew" / "codex"),))
    find = mac_desktop.MacDesktop().codex_executable
    assert find() == ""
    cli = program(tmp_path / "brew" / "codex")
    assert find() == cli
    own = program(tmp_path / "home" / "Applications" / "ChatGPT.app" / mac_desktop.CODEX_IN_APP)
    assert find() == own
    everyones = program(tmp_path / "everyone" / "ChatGPT.app" / mac_desktop.CODEX_IN_APP)
    assert find() == everyones


def test_on_the_mac_the_collector_follows_iterm2(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    c = collector.Collector()
    assert isinstance(c.host, mac_desktop.ITermHost)
    c.host.map.by_tty = {"/dev/ttys004": {"id": "S-4", "name": "orchard\x07"}}
    assert c.host.locate(collector.Instance(pid=4, tty="ttys004")) == ("S-4", "orchard\x07")   # cleaned by the collector


def test_open_is_absolute_and_git_has_a_way_to_get_it(monkeypatch):
    run, calls = _fake_run({"/usr/bin/open": ""})
    monkeypatch.setattr(mac_desktop.subprocess, "run", run)
    assert ITerm2Map().activate("com.example.app") == (True, "")
    assert all(cmd[0].startswith("/") for cmd in calls), calls
    assert "xcode-select --install" in mac_desktop.MacDesktop.git_install_hint


# ---- the secrets agent-farm keeps for itself --------------------------------------

REAL_READ_SECRET, REAL_KEEP_SECRET = mac_desktop.read_secret, mac_desktop.keep_secret   # conftest bars the module's


def _security(monkeypatch, code=0, out=""):
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, code, out, "")
    monkeypatch.setattr(mac_desktop.subprocess, "run", run)
    return calls


def test_a_secret_goes_to_security_on_its_standard_input_as_hex_never_on_a_command_line(monkeypatch):
    calls = _security(monkeypatch)
    secret = 'pâté "quoted" \\back; rm -rf'
    assert REAL_KEEP_SECRET("grange-key/default/mira-barn", secret) == ""
    [(cmd, kwargs)] = calls
    assert cmd == ["/usr/bin/security", "-i"]             # nothing of the secret, in any form
    assert kwargs["input"] == ("add-generic-password -U -s agent-farm -a grange-key/default/mira-barn "
                               f"-X {secret.encode().hex()}\n")
    assert kwargs["input"].count("\n") == 1 and "pâté" not in kwargs["input"]


@pytest.mark.parametrize("name", ["", "two words", 'a"b', "a;b", "a\nb", "a\\b", "$HOME", "ü", "a" * 201,
                                  "-barn", "--help", "-", ".barn", "/barn"])
def test_a_name_that_would_not_go_into_a_command_as_one_word_is_refused_unrun(monkeypatch, name):
    """Nor one that could be read as an option: a name begins with a letter or a digit."""
    calls = _security(monkeypatch)
    assert REAL_KEEP_SECRET(name, "hay") != "" and REAL_READ_SECRET(name)[0] == ()
    assert REAL_KEEP_SECRET("grange-key/default/mira-barn", "") != ""       # and nothing is not a secret
    assert calls == []


def test_the_names_agent_farm_keeps_secrets_under_are_names_a_secret_can_have(monkeypatch):
    calls = _security(monkeypatch)
    for name in ("grange-key/default/mira-barn", "a" * 200, "9-lives", "a.b_c/d-e", "a"):
        assert REAL_KEEP_SECRET(name, "hay") == "", name
    assert len(calls) == 5
    assert mac_desktop.SECRET_NAME.pattern == linux_desktop.SECRET_NAME.pattern      # one rule for both


def test_a_secret_too_long_for_one_line_of_securitys_is_refused_unrun(monkeypatch):
    """`security -i` takes 4095 characters of a line and runs the rest as another command: the
    first part of a longer secret would be kept, in place of the one there, and the rest fail."""
    name = "grange-key/default/mira-barn"
    calls = _security(monkeypatch)
    room = (4095 - len(f"add-generic-password -U -s agent-farm -a {name} -X \n")) // 2
    assert room > 1900
    assert REAL_KEEP_SECRET(name, "h" * room) == ""
    [(_, kwargs)] = calls
    assert len(kwargs["input"]) <= 4095 and kwargs["input"].count("\n") == 1
    assert REAL_KEEP_SECRET(name, "h" * (room + 1)) == "it is too long for the Keychain to keep"
    assert REAL_KEEP_SECRET(name, "牧" * (room // 3 + 1)) == "it is too long for the Keychain to keep"   # bytes count
    assert REAL_KEEP_SECRET(name, "牧" * 1024) == "it is too long for the Keychain to keep"   # all the field takes
    assert REAL_KEEP_SECRET(name, "h" * 1024) == ""                                # and as many plain letters fit
    assert REAL_KEEP_SECRET("a" * 200, "h" * 1900) == ""                           # the longest name has room
    assert len(calls) == 3


def test_a_secret_that_cannot_be_written_is_said_not_raised(monkeypatch):
    """Half of a character that takes two, by itself, has no UTF-8."""
    calls = _security(monkeypatch)
    assert REAL_KEEP_SECRET("grange-key/default/mira-barn", "hay\ud800") == "it holds a character that cannot be written"
    assert calls == []


def test_keeping_a_secret_says_when_the_keychain_would_not_take_it(monkeypatch):
    _security(monkeypatch, code=2)
    assert REAL_KEEP_SECRET("grange-key/default/mira-barn", "hay") == "the Keychain would not take it"

    def gone(cmd, **kwargs):
        raise FileNotFoundError(cmd[0])
    monkeypatch.setattr(mac_desktop.subprocess, "run", gone)
    assert REAL_KEEP_SECRET("grange-key/default/mira-barn", "hay") == "the security tool is missing"


def test_a_secret_is_read_back_in_each_form_security_may_print_it(monkeypatch):
    calls = _security(monkeypatch, out="plain ascii words\n")
    assert REAL_READ_SECRET("grange-key/default/mira-barn") == (("plain ascii words",), "")
    assert calls[0][0] == ["/usr/bin/security", "find-generic-password", "-s", "agent-farm",
                           "-a", "grange-key/default/mira-barn", "-w"]
    _security(monkeypatch, out="pâté 牧场".encode().hex() + "\n")       # not plain ASCII: printed as hex
    forms, why = REAL_READ_SECRET("grange-key/default/mira-barn")
    assert forms == ("pâté 牧场".encode().hex(), "pâté 牧场") and why == ""
    _security(monkeypatch, out="6869\n")                               # hex digits that may be the secret itself
    assert REAL_READ_SECRET("grange-key/default/mira-barn")[0] == ("6869", "hi")
    _security(monkeypatch, out="cafe\n")                               # hex that is not text: the one form
    assert REAL_READ_SECRET("grange-key/default/mira-barn")[0] == ("cafe",)
    _security(monkeypatch, out="abc\n")                                # an odd count is not hex of anything
    assert REAL_READ_SECRET("grange-key/default/mira-barn")[0] == ("abc",)


def test_keeping_a_secret_waits_for_the_keychain_as_long_as_reading_one_does(monkeypatch):
    """A locked Keychain asks for its password before a secret is kept as much as before one is
    read. Keeping gave up after half a minute where reading waited two, so a user who took
    longer over the same dialog was told the Keychain did not answer, and nothing was kept."""
    calls = _security(monkeypatch, out="hay\n")
    assert REAL_KEEP_SECRET("grange-key/default/mira-barn", "hay") == ""
    assert REAL_READ_SECRET("grange-key/default/mira-barn") == (("hay",), "")
    (_, keeping), (_, reading) = calls
    assert keeping["timeout"] == reading["timeout"] == mac_desktop.SECRET_TIMEOUT_S >= 120

    def never(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
    monkeypatch.setattr(mac_desktop.subprocess, "run", never)
    assert REAL_KEEP_SECRET("grange-key/default/mira-barn", "hay") == "the Keychain did not answer"
    assert REAL_READ_SECRET("grange-key/default/mira-barn") == ((), "the Keychain did not answer")


@pytest.mark.parametrize("printed", ["\n", ""])
def test_a_keychain_item_with_nothing_in_it_is_no_secret(monkeypatch, printed):
    """An item whose password was emptied (in Keychain Access, say): `security` prints an empty
    line and ends well. A store that holds none gives no form at all, and says why."""
    _security(monkeypatch, out=printed)
    assert REAL_READ_SECRET("grange-key/default/mira-barn") == ((), "the Keychain holds none")


def test_no_secret_kept_and_a_keychain_that_would_not_give_it_are_told_apart(monkeypatch):
    _security(monkeypatch, code=44)
    assert REAL_READ_SECRET("grange-key/default/mira-barn") == ((), "the Keychain holds none")
    _security(monkeypatch, code=51)
    assert REAL_READ_SECRET("grange-key/default/mira-barn") == ((), "the Keychain would not give it")


def test_the_mac_keeps_secrets_in_the_keychain_and_a_test_cannot_reach_it():
    mac = mac_desktop.MacDesktop()
    assert mac.secret_store == "the Keychain"
    with pytest.raises(pytest.fail.Exception):
        mac.read_secret("grange-key/default/mira-barn")
    with pytest.raises(pytest.fail.Exception):
        mac.keep_secret("grange-key/default/mira-barn", "hay")
