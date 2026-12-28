import os
import pty
import signal
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

import collector
import linux_desktop
import mac_desktop
from desktop import Proc

_real_tty_matches = linux_desktop._session_tty_matches


@pytest.fixture(autouse=True)
def focus_enabled(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(
        linux_desktop, "_installed", lambda path: path in {linux_desktop.WMCTRL, linux_desktop.XPROP},
    )
    monkeypatch.setattr(linux_desktop, "_process_started_at", lambda pid: 1000.0)
    monkeypatch.setattr(linux_desktop, "_session_tty_matches", lambda pid, tty: True)


def test_find_git_prefers_apts_then_a_source_build_and_never_searches_path(monkeypatch):
    monkeypatch.setenv("PATH", "/home/someone/.local/bin")
    present = {"/usr/bin/git", "/usr/local/bin/git"}
    monkeypatch.setattr(linux_desktop, "_installed", lambda path: path in present)
    assert linux_desktop.find_git() == "/usr/bin/git"
    present.discard("/usr/bin/git")
    assert linux_desktop.find_git() == "/usr/local/bin/git"
    present.clear()
    assert linux_desktop.find_git() == ""


def test_every_helper_is_run_by_absolute_path():
    """Nothing is looked up on PATH, where Ubuntu puts the user-writable ~/.local/bin first."""
    source = Path(linux_desktop.__file__).read_text()
    assert "shutil" not in source and "which(" not in source
    helpers = [linux_desktop.PS, linux_desktop.WMCTRL, linux_desktop.XPROP, linux_desktop.SECRET_TOOL,
               *linux_desktop.GIT_CANDIDATES,
               linux_desktop.CHATGPT_APP, *linux_desktop.CODEX_CANDIDATES]
    assert all(os.path.isabs(helper) for helper in helpers)
    assert linux_desktop.PS == collector.PS


def test_focus_session_refuses_when_no_matching_window(monkeypatch):
    monkeypatch.setattr(linux_desktop, "_matching_windows", lambda pid: [])
    assert linux_desktop.focus_session(100, "/dev/pts/3", expected_started_at=1000.0) == (
        False, "no terminal window matched this session"
    )


def test_window_list_parses_titles_with_spaces(monkeypatch):
    monkeypatch.setattr(linux_desktop.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 0, "0x01200004  0  3439  host  Agent Farm — Monitor\n", ""
    ))
    assert linux_desktop._window_list() == [("0x01200004", 3439, "Agent Farm — Monitor")]


def test_focus_is_unavailable_without_x11_or_on_wayland(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    assert linux_desktop.focus_available() == (False, "X11 terminal focus is unavailable on Wayland")


def test_focus_is_unavailable_when_wayland_display_exists_without_session_type(monkeypatch):
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("DISPLAY", ":0")
    assert linux_desktop.focus_available() == (False, "X11 terminal focus is unavailable on Wayland")


def test_focus_is_unavailable_without_display(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    assert linux_desktop.focus_available() == (False, "no X11 display is available")


def test_focus_is_unavailable_when_wmctrl_is_missing(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.setattr(linux_desktop, "_installed", lambda path: False)
    assert linux_desktop.focus_available() == (False, "wmctrl is not installed")


def test_focus_is_unavailable_when_xprop_is_missing(monkeypatch):
    monkeypatch.setattr(linux_desktop, "_installed", lambda path: path == linux_desktop.WMCTRL)
    assert linux_desktop.focus_available() == (False, "xprop is not installed")


def test_tty_lookup_does_not_cache_terminal_devices(monkeypatch):
    replies = iter(("?\n", "pts/19\n"))
    calls = []

    def run(command, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, next(replies), "")

    monkeypatch.setattr(linux_desktop.subprocess, "run", run)
    monkeypatch.setattr(linux_desktop, "_session_tty_matches", _real_tty_matches)
    assert not linux_desktop._session_tty_matches(193, "/dev/pts/19")
    assert linux_desktop._session_tty_matches(193, "/dev/pts/19")
    assert len(calls) == 2


@pytest.mark.skipif(sys.platform != "linux", reason="PTY integration requires Linux")
def test_tty_lookup_sees_a_pty_opened_after_psutil_warmed_its_terminal_map():
    linux_desktop.psutil.Process(os.getpid()).terminal()
    pid, master = pty.fork()
    if pid == 0:
        os.execl("/bin/sleep", "sleep", "30")
    try:
        tty = os.readlink(f"/proc/{pid}/fd/0")
        assert tty.startswith("/dev/pts/")
        assert linux_desktop._session_tty_matches(pid, tty)
    finally:
        os.kill(pid, signal.SIGTERM)
        os.waitpid(pid, 0)
        os.close(master)


def _proc(tmp_path, monkeypatch, stats):
    """A made-up /proc: pid -> the text of its stat file, or None for one that has just ended."""
    for pid, stat in stats.items():
        (tmp_path / str(pid)).mkdir()
        if stat is not None:
            (tmp_path / str(pid) / "stat").write_bytes(stat)
    (tmp_path / "meminfo").write_text("not a process")
    monkeypatch.setattr(linux_desktop, "PROC", str(tmp_path))


def test_the_process_table_comes_from_one_file_per_process(monkeypatch, tmp_path):
    pts, console = os.makedev(136, 3), os.makedev(4, 1)
    monkeypatch.setattr(linux_desktop, "_tty_path",
                        lambda device: {0: "", pts: "/dev/pts/3", console: None}[device])
    _proc(tmp_path, monkeypatch, {
        1: b"1 (systemd) S 0 1 1 0 -1 4194560 97 0\n",
        20: b"20 (claude) S 1 20 20 %d 20 4194304 5 0\n" % pts,
        21: b"21 (tmux: server) (x) S 1 21 21 0 -1 4194304 5 0\n",      # spaces and brackets in the name
        22: b"22 (caf\xc3) R 20 22 20 %d 20 4194304 5 0\n" % console,     # a name cut inside a character
        23: None,
    })
    assert sorted(linux_desktop.read_process_table()) == [
        Proc(1, 0, "systemd", ""), Proc(20, 1, "claude", "/dev/pts/3"),
        Proc(21, 1, "tmux: server) (x", ""), Proc(22, 20, "caf\ufffd", None)]


def test_a_terminal_its_device_number_does_not_name_is_left_to_ps(monkeypatch):
    devices = {"/dev/pts/300": os.makedev(136, 300)}
    real = os.stat
    monkeypatch.setattr(linux_desktop.os, "stat", lambda path, **kw: types.SimpleNamespace(
        st_rdev=devices[path]) if path in devices else real(path, **kw))
    assert linux_desktop._tty_path(os.makedev(136, 300)) == "/dev/pts/300"
    assert linux_desktop._tty_path(0) == ""
    assert linux_desktop._tty_path(os.makedev(4, 300)) is None              # a console or a serial line
    assert linux_desktop._tty_path(os.makedev(136, 99999)) is None          # gone, or another container's


@pytest.mark.skipif(sys.platform != "linux", reason="reads the real /proc")
def test_the_real_process_table_has_a_childs_parent_name_and_terminal(monkeypatch):
    def one_at_a_time(*a, **k):
        raise AssertionError("psutil.process_iter reads several files for every process")
    monkeypatch.setattr(linux_desktop.psutil, "process_iter", one_at_a_time)
    pid, master = pty.fork()
    if pid == 0:
        os.execl("/bin/sleep", "sleep", "30")
    apart = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)       # in no terminal
    try:
        tty = os.readlink(f"/proc/{pid}/fd/0")
        for _ in range(100):                          # the fork has its own name once it runs sleep
            table = {p.pid: p for p in linux_desktop.LinuxDesktop().process_table()}
            if table[pid].name == "sleep":
                break
            time.sleep(0.02)
        assert table[pid] == Proc(pid, os.getpid(), "sleep", tty)
        assert table[apart.pid] == Proc(apart.pid, os.getpid(), "sleep", "")
        assert table[os.getpid()].ppid == os.getppid()
    finally:
        os.kill(pid, signal.SIGTERM)
        os.waitpid(pid, 0)
        os.close(master)
        apart.kill()
        apart.wait()


def test_focus_refuses_a_reused_pid_that_started_after_the_registry_session(monkeypatch):
    matcher_calls = []
    monkeypatch.setattr(linux_desktop, "_process_started_at", lambda pid: 5000.0)
    monkeypatch.setattr(linux_desktop, "_matching_windows", lambda pid: matcher_calls.append(pid) or ["0x01"])
    ok, reason = linux_desktop.focus_session(
        100, "/dev/pts/3", expected_started_at=1000.0,
    )
    assert not ok
    assert "process identity" in reason
    assert matcher_calls == []


def test_focus_revalidates_process_identity_immediately_before_activation(monkeypatch):
    starts = iter((1000.0, 5000.0))
    calls = []
    monkeypatch.setattr(linux_desktop, "_process_started_at", lambda pid: next(starts))
    monkeypatch.setattr(linux_desktop, "_matching_windows", lambda pid: ["0x01"])
    monkeypatch.setattr(
        linux_desktop.subprocess, "run",
        lambda command, **kwargs: calls.append(command)
        or subprocess.CompletedProcess(command, 0, "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x01\n", ""),
    )
    ok, reason = linux_desktop.focus_session(
        100, "/dev/pts/3", expected_started_at=1000.0,
    )
    assert not ok
    assert "session changed before activation" in reason
    assert calls == []


def test_focus_session_uses_unique_cwd_title_for_shared_terminal_server(monkeypatch):
    class Process:
        def __init__(self, pid):
            self.pid = pid

        def parents(self):
            return [Process(3439)] if self.pid == 100 else []

        def cwd(self):
            return os.path.join(os.path.expanduser("~"), "Projects", "agent-farm")

    monkeypatch.setattr(linux_desktop.psutil, "Process", Process)
    windows = (
        "0x01  0  3439  host  rafael@host: ~/Downloads\n"
        "0x02  0  3439  host  rafael@host: ~/Projects/agent-farm\n"
        "0x03  0  3439  host  rafael@host: ~\n"
    )
    calls = []

    def run(command, **_kwargs):
        calls.append(command)
        if command[0] == "/usr/bin/wmctrl" and command[1] == "-lp":
            return subprocess.CompletedProcess(command, 0, windows, "")
        if command[0] == "/usr/bin/xprop":
            return subprocess.CompletedProcess(command, 0, "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x02\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(linux_desktop.subprocess, "run", run)
    assert linux_desktop.focus_session(100, "/dev/pts/3", expected_started_at=1000.0) == (True, "")
    assert ["/usr/bin/wmctrl", "-ia", "0x02"] in calls


def test_focus_session_matches_unique_gnome_terminal_session_title(monkeypatch):
    class Process:
        def __init__(self, pid):
            self.pid = pid

        def parents(self):
            return [Process(3439)] if self.pid == 100 else []

        def cwd(self):
            return "/home/rafael/Projects/agent-farm"

        def exe(self):
            return "/usr/libexec/gnome-terminal-server" if self.pid == 3439 else "/usr/bin/claude"

    monkeypatch.setattr(linux_desktop.psutil, "Process", Process)
    windows = (
        "0x01  0  3439  host  ✳ agent-farm Linux OS port\n"
        "0x02  0  3439  host  ◐ agent-frolic Linux OS port\n"
        "0x03  0  9000  host  ✳ agent-farm Linux OS port\n"
    )
    calls = []

    def run(command, **_kwargs):
        calls.append(command)
        if command[0] == "/usr/bin/wmctrl" and command[1] == "-lp":
            return subprocess.CompletedProcess(command, 0, windows, "")
        if command[0] == "/usr/bin/xprop":
            return subprocess.CompletedProcess(command, 0, "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x01\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(linux_desktop.subprocess, "run", run)
    assert linux_desktop.focus_session(
        100, "/dev/pts/12", expected_started_at=1000.0,
        session_name="agent-farm Linux OS port",
    ) == (True, "")
    assert ["/usr/bin/wmctrl", "-ia", "0x01"] in calls
    assert ["/usr/bin/wmctrl", "-ia", "0x03"] not in calls


def test_a_session_whose_ancestors_own_no_window_is_not_matched_by_title_alone(monkeypatch):
    """A session under tmux: its ancestors are tmux's, which own no window. Another session of
    the same name has a GNOME Terminal window; that one must not be raised."""
    class Process:
        def __init__(self, pid):
            self.pid = pid

        def parents(self):
            return [Process(4000)] if self.pid == 100 else []   # the tmux server

        def cwd(self):
            return "/home/rafael/Projects/agent-farm"

        def exe(self):
            return "/usr/libexec/gnome-terminal-server" if self.pid == 3439 else "/usr/bin/tmux"

    monkeypatch.setattr(linux_desktop.psutil, "Process", Process)
    calls = []

    def run(command, **_kwargs):
        calls.append(command)
        if command[:2] == ["/usr/bin/wmctrl", "-lp"]:
            return subprocess.CompletedProcess(command, 0, "0x02a00004  0  3439  host  ✳ main\n", "")
        if command[0] == "/usr/bin/xprop":
            return subprocess.CompletedProcess(
                command, 0, "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x2a00004\n", ""
            )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(linux_desktop.subprocess, "run", run)
    assert linux_desktop.focus_session(
        100, "/dev/pts/12", expected_started_at=1000.0, session_name="main",
    ) == (False, "no terminal window matched this session")
    assert not any(command[:2] == ["/usr/bin/wmctrl", "-ia"] for command in calls)


def test_session_name_lookup_logs_when_no_window_title_matches(monkeypatch):
    messages = []
    monkeypatch.setattr(linux_desktop, "_window_list", lambda: [
        ("0x01", 3439, "some other terminal title"),
    ])
    monkeypatch.setattr(linux_desktop.log, "info", lambda message, *args: messages.append(message % args))
    assert linux_desktop._matching_windows_by_session_name("agent-farm Linux OS port") == []
    assert messages == [
        "focus title lookup for 'agent-farm Linux OS port': no matching title among 1 windows"
    ]


def test_focus_session_does_not_guess_between_duplicate_gnome_terminal_titles(monkeypatch):
    class Process:
        def __init__(self, pid):
            self.pid = pid

        def parents(self):
            return [Process(3439)] if self.pid == 100 else []

        def cwd(self):
            return "/home/rafael/Projects/agent-farm"

        def exe(self):
            return "/usr/libexec/gnome-terminal-server"

    monkeypatch.setattr(linux_desktop.psutil, "Process", Process)
    windows = (
        "0x01  0  3439  host  ◑ agent-farm Linux OS port\n"
        "0x02  0  3439  host  ◐ agent-farm Linux OS port\n"
    )
    calls = []

    def run(command, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, windows, "")

    monkeypatch.setattr(linux_desktop.subprocess, "run", run)
    ok, reason = linux_desktop.focus_session(
        100, "/dev/pts/12", expected_started_at=1000.0,
        session_name="agent-farm Linux OS port",
    )
    assert not ok
    assert "multiple terminal windows matched" in reason
    assert not any(command[:2] == ["/usr/bin/wmctrl", "-ia"] for command in calls)


def test_focus_session_does_not_guess_when_multiple_windows_match(monkeypatch):
    monkeypatch.setattr(linux_desktop, "_matching_windows", lambda pid: ["0x01", "0x02"])
    monkeypatch.setattr(linux_desktop, "_matching_windows_by_cwd", lambda pid: [])
    assert linux_desktop.focus_session(100, "/dev/pts/3", expected_started_at=1000.0) == (
        False, "multiple terminal windows matched; cannot choose the session window"
    )


def test_focus_session_handles_a_process_that_exited(monkeypatch):
    monkeypatch.setattr(linux_desktop, "_matching_windows", lambda pid: (_ for _ in ()).throw(
        linux_desktop.psutil.NoSuchProcess(pid)
    ))
    ok, reason = linux_desktop.focus_session(100, "/dev/pts/3", expected_started_at=1000.0)
    assert not ok and "process" in reason


def test_focus_session_handles_an_unreadable_process(monkeypatch):
    monkeypatch.setattr(linux_desktop, "_matching_windows", lambda pid: (_ for _ in ()).throw(
        linux_desktop.psutil.AccessDenied(pid)
    ))
    ok, reason = linux_desktop.focus_session(100, "/dev/pts/3", expected_started_at=1000.0)
    assert not ok and "process" in reason


def test_focus_session_activates_only_a_unique_match(monkeypatch):
    calls = []
    monkeypatch.setattr(linux_desktop, "_matching_windows", lambda pid: ["0x01"])
    def run(cmd, **_kwargs):
        calls.append(cmd)
        if cmd[0] == "/usr/bin/xprop":
            return subprocess.CompletedProcess(cmd, 0, "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x01\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(linux_desktop.subprocess, "run", run)
    assert linux_desktop.focus_session(100, "/dev/pts/3", expected_started_at=1000.0) == (True, "")
    assert calls == [
        ["/usr/bin/wmctrl", "-ia", "0x01"],
        ["/usr/bin/xprop", "-root", "_NET_ACTIVE_WINDOW"],
    ]


def test_focus_waits_longer_for_the_window_manager_to_confirm_activation(monkeypatch):
    monkeypatch.setattr(linux_desktop, "_matching_windows", lambda pid: ["0x01"])
    times = iter((0.0, 1.1))
    monkeypatch.setattr(linux_desktop.time, "monotonic", lambda: next(times))
    monkeypatch.setattr(linux_desktop.time, "sleep", lambda _delay: None)
    active_windows = iter(("0x02", "0x01"))

    def run(cmd, **_kwargs):
        if cmd[0] == "/usr/bin/xprop":
            window_id = next(active_windows)
            return subprocess.CompletedProcess(
                cmd, 0, f"_NET_ACTIVE_WINDOW(WINDOW): window id # {window_id}\n", ""
            )
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(linux_desktop.subprocess, "run", run)
    assert linux_desktop.focus_session(100, "/dev/pts/3", expected_started_at=1000.0) == (True, "")


def test_focus_confirms_a_window_whose_id_xprop_writes_without_wmctrls_padding(monkeypatch):
    """wmctrl lists ids padded to eight hex digits; xprop reports the active one unpadded."""
    pid = os.getpid()
    calls = []

    def run(cmd, **_kwargs):
        calls.append(cmd)
        if cmd[:2] == ["/usr/bin/wmctrl", "-lp"]:
            return subprocess.CompletedProcess(cmd, 0, f"0x03a00007  0  {pid}  host  ✳ main\n", "")
        if cmd[0] == "/usr/bin/xprop":
            return subprocess.CompletedProcess(
                cmd, 0, "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x3a00007\n", ""
            )
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(linux_desktop.subprocess, "run", run)
    assert linux_desktop.focus_session(pid, "/dev/pts/3", expected_started_at=1000.0) == (True, "")
    assert ["/usr/bin/wmctrl", "-ia", "0x03a00007"] in calls


def test_window_ids_compare_as_numbers():
    assert linux_desktop._same_window("0x03a00007", "0x3a00007")
    assert linux_desktop._same_window("0x3A00007", "0x03a00007")
    assert not linux_desktop._same_window("0x03a00007", "0x03a00008")
    assert not linux_desktop._same_window("0x03a00007", "")


def test_focus_does_not_claim_success_until_the_window_is_active(monkeypatch):
    monkeypatch.setattr(linux_desktop, "_matching_windows", lambda pid: ["0x01"])
    def run(cmd, **_kwargs):
        if cmd[0] == "/usr/bin/xprop":
            return subprocess.CompletedProcess(cmd, 0, "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x02\\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(linux_desktop.subprocess, "run", run)
    ok, reason = linux_desktop.focus_session(100, "/dev/pts/3", expected_started_at=1000.0)
    assert not ok
    assert "activation was not confirmed" in reason


# ---- the collector on Linux ---------------------------------------------------------------- #
def test_a_codex_session_brings_forward_the_window_the_chatgpt_app_owns(monkeypatch):
    """Found by the program that owns it: a browser tab titled ChatGPT is not the app, and the
    row's made-up pid is never looked up as a terminal's."""
    monkeypatch.setattr(linux_desktop, "focus_session", lambda *a: pytest.fail("looked for a terminal window"))
    owners = {100: "/usr/lib/firefox/firefox", 200: linux_desktop.CHATGPT_APP}
    monkeypatch.setattr(linux_desktop, "_executable", lambda pid: owners.get(pid, ""))
    windows = [("0x01", 100, "ChatGPT"), ("0x02", 200, "orchard")]
    monkeypatch.setattr(linux_desktop, "_window_list", lambda: windows)
    ran = []

    def run(command, **kw):
        ran.append(command)
        return subprocess.CompletedProcess(command, 0, "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x2", "")

    monkeypatch.setattr(linux_desktop.subprocess, "run", run)
    inst = collector.Instance(pid=2_000_000_001, name="orchard", entrypoint="codex-desktop")
    assert linux_desktop.X11Host().focus(inst) == (True, "")
    assert ran[0] == [linux_desktop.WMCTRL, "-ia", "0x02"]

    ran.clear()
    windows.pop()
    assert linux_desktop.X11Host().focus(inst) == (False, "ChatGPT has no window open")
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    assert linux_desktop.X11Host().focus(inst) == (False, "X11 terminal focus is unavailable on Wayland")
    assert ran == []


def test_find_codex_prefers_the_apps_own_then_a_system_wide_install(monkeypatch):
    monkeypatch.setenv("PATH", "/home/someone/.local/bin")
    present = {"/usr/lib/chatgpt/resources/codex", "/usr/local/bin/codex", "/usr/bin/codex"}
    monkeypatch.setattr(linux_desktop, "_installed", lambda path: path in present)
    for expected in linux_desktop.CODEX_CANDIDATES:
        assert linux_desktop.LinuxDesktop().codex_executable() == expected
        present.discard(expected)
    assert linux_desktop.LinuxDesktop().codex_executable() == ""


def test_on_linux_the_collector_uses_linux_tools_and_never_iterm2(monkeypatch):
    """On Linux the collector's host is X11Host: starting it follows nothing in the background,
    and no tab map is asked about a tty. git comes from PATH."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(mac_desktop.ITerm2Map, "start_background",
                        lambda self: (_ for _ in ()).throw(AssertionError("iTerm API must not start")))
    c = collector.Collector()
    assert isinstance(c.host, linux_desktop.X11Host)
    c.host.start()
    assert collector.find_git() == linux_desktop.find_git()
    monkeypatch.setattr(
        collector.subprocess, "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, "100 ?\n", ""),
    )
    assert collector.Collector._ttys_for([100]) == {}
    assert c.host.locate(collector.Instance(pid=100, tty="/dev/pts/3")) == ("", "")


def test_linux_collector_passes_registry_start_time_and_session_name_to_focus(monkeypatch):
    calls = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        linux_desktop, "focus_session",
        lambda pid, tty, label="", expected_started_at=None, session_name="":
            calls.append((pid, tty, label, expected_started_at, session_name)) or (True, ""),
    )
    instance = collector.Instance(pid=77, name="agent-farm", tty="/dev/pts/7", started_at=1234.5)
    assert collector.Collector().focus_instance(instance, "orchard") == (True, "")
    assert calls == [(77, "/dev/pts/7", "orchard", 1234.5, "agent-farm")]
    app = collector.Instance(pid=78, entrypoint="claude-desktop")
    assert collector.Collector().focus_instance(app, "app") == (False, "Claude Desktop focus is unavailable on Linux")


def test_a_window_title_that_is_not_text_does_not_stop_the_window_list(monkeypatch):
    """Titles come from every program on the desktop; one can be cut in the middle of a character."""
    real = subprocess.run
    raw = b"0x01  0  100  host  caf\xc3\n0x02  0  200  host  orchard\n"
    code = f"import sys; sys.stdout.buffer.write({raw!r})"
    monkeypatch.setattr(linux_desktop.subprocess, "run",
                        lambda command, **kw: real([sys.executable, "-c", code], **kw))
    assert linux_desktop._window_list() == [("0x01", 100, "caf\ufffd"), ("0x02", 200, "orchard")]


@pytest.mark.parametrize("frozen, env, expected", [
    (True, {"LD_LIBRARY_PATH": "/app/_internal"}, None),
    (True, {"LD_LIBRARY_PATH": "/app/_internal", "LD_LIBRARY_PATH_ORIG": "/opt/mine"}, "/opt/mine"),
    (True, {}, None),
    (False, {"LD_LIBRARY_PATH": "/opt/mine"}, "/opt/mine"),          # from a checkout it is the user's own
])
def test_programs_the_packaged_app_starts_use_the_systems_libraries(frozen, env, expected):
    code = (f"import os, sys; sys.frozen = {frozen}; import linux_desktop\n"
            "print(os.environ.get('LD_LIBRARY_PATH'), 'LD_LIBRARY_PATH_ORIG' in os.environ)")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          cwd=Path(linux_desktop.__file__).parent, env={"PATH": "/usr/bin:/bin", **env})
    assert done.stdout.strip() == f"{expected} False", done.stderr


def test_a_shell_left_in_the_sessions_folder_is_not_taken_for_the_session(monkeypatch):
    """Whichever terminal it is: the windows compared are only those the session's terminal owns."""
    class Process:
        def __init__(self, pid):
            self.pid = pid

        def parents(self):
            return [Process(3439)] if self.pid == 100 else []

        def cwd(self):
            return "/srv/orchard"

        def exe(self):
            return "/usr/bin/xfce4-terminal"

    monkeypatch.setattr(linux_desktop.psutil, "Process", Process)
    windows = [("0x01", 3439, "✳ orchard"), ("0x02", 3439, "me@host: /srv/orchard"), ("0x03", 9000, "✳ orchard")]
    monkeypatch.setattr(linux_desktop, "_window_list", lambda: windows)
    assert linux_desktop._focus_windows(100, "orchard") == ["0x01"]
    windows[0] = ("0x01", 3439, "something else")        # no window has its name: the folder then
    assert linux_desktop._focus_windows(100, "orchard") == ["0x02"]


# ---- the secrets agent-farm keeps for itself --------------------------------------

REAL_READ_SECRET, REAL_KEEP_SECRET = linux_desktop.read_secret, linux_desktop.keep_secret   # conftest bars the module's


NAME = "grange-key/default/mira-barn"
ROOT = Path(linux_desktop.__file__).parent


def _secret_tool(monkeypatch, code=0, out=b"", there=True, err=b""):
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, code, out, err)
    monkeypatch.setattr(linux_desktop.subprocess, "run", run)
    monkeypatch.setattr(linux_desktop, "secret_tool", lambda: linux_desktop.SECRET_TOOL if there else "")
    return calls


def test_a_secret_goes_to_the_keyring_on_standard_input_never_on_a_command_line(monkeypatch):
    calls = _secret_tool(monkeypatch)
    assert REAL_KEEP_SECRET("grange-key/default/mira-barn", "pâté words") == ""
    [(cmd, kwargs)] = calls
    assert cmd == ["/usr/bin/secret-tool", "store", "--label", "agent-farm: grange-key/default/mira-barn",
                   "service", "agent-farm", "account", "grange-key/default/mira-barn"]
    assert kwargs["input"] == "pâté words".encode("utf-8") and "pâté" not in " ".join(cmd)
    assert "text" not in kwargs and "encoding" not in kwargs    # bytes, as given: no locale has a say


def test_a_secret_is_read_back_from_the_keyring(monkeypatch):
    calls = _secret_tool(monkeypatch, out="pâté words".encode("utf-8"))    # as the tool writes one to a program
    assert REAL_READ_SECRET("grange-key/default/mira-barn") == (("pâté words",), "")
    assert calls[0][0] == ["/usr/bin/secret-tool", "lookup", "service", "agent-farm",
                           "account", "grange-key/default/mira-barn"]
    assert "text" not in calls[0][1] and "encoding" not in calls[0][1]
    _secret_tool(monkeypatch, code=1)
    assert REAL_READ_SECRET("grange-key/default/mira-barn") == ((), "the keyring holds none")
    _secret_tool(monkeypatch, code=0, out=b"")
    assert REAL_READ_SECRET("grange-key/default/mira-barn") == ((), "the keyring holds none")


def _a_python_of_its_own(tmp_path, body: str, **env) -> str:
    """What `body` prints, run in a Python of its own whose secret-tool is a stand-in that keeps
    what it is given in a file beside itself, and reaches no keyring. The locale it runs under
    is the test's to say."""
    tool = tmp_path / "secret-tool"
    tool.write_text('#!/bin/sh\ncase "$1" in\n  store) cat > "$0.kept" ;;\n'
                    '  lookup) [ -f "$0.kept" ] && cat "$0.kept" ;;\nesac\n')
    tool.chmod(0o755)
    code = f"import linux_desktop\nlinux_desktop.SECRET_TOOL = {str(tool)!r}\nNAME = {NAME!r}\n" + body
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, encoding="utf-8", cwd=ROOT, timeout=60,
                          env={"PATH": "/usr/bin:/bin", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", **env})
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_a_secret_is_kept_and_read_as_utf8_whatever_the_locale_writes_text_in(tmp_path):
    """The C locale writes ASCII alone, and has no "â" and no "牧". Python wrote the secret
    in the locale's encoding, so keeping this one raised there. The locale is not asked now:
    the secret is its UTF-8 on the way in and on the way out."""
    secret = "pâté 牧场"
    body = f"print(ascii((linux_desktop.keep_secret(NAME, {secret!a}), linux_desktop.read_secret(NAME))))"
    assert _a_python_of_its_own(tmp_path, body, LC_ALL="C") == ascii(("", ((secret,), "")))
    assert (tmp_path / "secret-tool.kept").read_bytes() == secret.encode("utf-8")


ENDS = ["hay\n", "hay\n\n", "\n", "a\rb", "a\r\nb", "hay\r", " hay "]


@pytest.mark.parametrize("secret", ENDS)
def test_a_secret_comes_back_from_the_keyring_whole_its_line_feeds_included(monkeypatch, secret):
    """secret-tool keeps a secret as the bytes it is given and writes them back with nothing
    added, unless it writes to a terminal (seen with libsecret-tools 0.21.7 and a keyring made
    for the purpose). One line feed was taken off the end all the same, so a secret that ends
    in one came back without it; and read as text, a carriage return came back a line feed."""
    _secret_tool(monkeypatch, out=secret.encode("utf-8"))
    assert REAL_READ_SECRET(NAME) == ((secret,), "")


@pytest.mark.parametrize("secret", ENDS)
def test_what_is_kept_is_what_is_read_back_through_a_stand_in_secret_tool(tmp_path, secret):
    body = f"print(ascii((linux_desktop.keep_secret(NAME, {secret!a}), linux_desktop.read_secret(NAME))))"
    assert _a_python_of_its_own(tmp_path, body, LC_ALL="C") == ascii(("", ((secret,), "")))
    assert (tmp_path / "secret-tool.kept").read_bytes() == secret.encode("utf-8")


def test_a_secret_longer_than_secret_tool_reads_is_refused_unrun(monkeypatch):
    """secret-tool reads 8192 bytes of a secret, keeps those in place of the one there, and
    ends with 0 (seen with libsecret-tools 0.21.7: 8193 bytes and 9000 each came back as
    8192). So a longer one would be kept cut short and reported kept."""
    calls = _secret_tool(monkeypatch)
    assert REAL_KEEP_SECRET(NAME, "h" * 8192) == ""
    [(_, kwargs)] = calls
    assert len(kwargs["input"]) == 8192
    assert REAL_KEEP_SECRET(NAME, "h" * 8193) == "it is too long for the keyring to keep"
    assert REAL_KEEP_SECRET(NAME, "牧" * 2731) == "it is too long for the keyring to keep"     # 8193 bytes: bytes count
    assert REAL_KEEP_SECRET(NAME, "牧" * 2730) == ""                                          # 8190
    assert REAL_KEEP_SECRET(NAME, "牧" * 1024) == ""                                          # all the field takes
    assert len(calls) == 3


def test_a_keyring_that_cannot_be_asked_is_not_one_that_holds_no_secret(monkeypatch, caplog):
    """secret-tool ends with 1 both times. It says nothing when the keyring holds none, and
    says why when it could not ask: no session's bus to reach it by, an unlock turned away
    (seen with libsecret-tools 0.21.7). Any other end is a failure too. The log has the
    number it ended with, and none of its words, which can hold a path."""
    caplog.set_level("INFO")
    _secret_tool(monkeypatch, code=1)
    assert REAL_READ_SECRET(NAME) == ((), "the keyring holds none")
    _secret_tool(monkeypatch, code=1, err=b"\n")
    assert REAL_READ_SECRET(NAME) == ((), "the keyring holds none")
    assert caplog.text == ""
    said = b"secret-tool: Cannot spawn a message bus without a machine-id: /home/mira/made-up\n"
    _secret_tool(monkeypatch, code=1, err=said)
    assert REAL_READ_SECRET(NAME) == ((), "the keyring would not give it")
    _secret_tool(monkeypatch, code=2)
    assert REAL_READ_SECRET(NAME) == ((), "the keyring would not give it")
    _secret_tool(monkeypatch, code=1, out=b"hay", err=said)                 # and nothing it wrote is a secret then
    assert REAL_READ_SECRET(NAME) == ((), "the keyring would not give it")
    assert "exit 1" in caplog.text and "exit 2" in caplog.text
    assert "mira" not in caplog.text and "machine-id" not in caplog.text and NAME not in caplog.text


def test_a_secret_that_cannot_be_written_and_an_item_that_is_not_text_are_said_not_raised(monkeypatch):
    calls = _secret_tool(monkeypatch)
    assert REAL_KEEP_SECRET(NAME, "hay\ud800") == "it holds a character that cannot be written"
    assert calls == []
    _secret_tool(monkeypatch, out=b"caf\xc3")              # cut in the middle of a character
    assert REAL_READ_SECRET(NAME) == ((), "what the keyring holds is not text")


@pytest.mark.parametrize("name", ["--help", "--version", "-barn", "-", ".barn", "/barn", "", "a" * 201])
def test_a_name_secret_tool_would_read_as_an_option_is_refused_unrun(monkeypatch, name):
    """The name is an argument of secret-tool's. Asked to look up --help it prints its help and
    ends well, so the help came back as the secret; asked to store under it, it kept nothing
    and ended well. A name begins with a letter or a digit."""
    calls = _secret_tool(monkeypatch, out=b"Usage:\n  secret-tool [OPTION...] attribute value ...\n")
    assert REAL_READ_SECRET(name) == ((), "not a name a secret is kept under")
    assert REAL_KEEP_SECRET(name, "hay") == "that is not a name a secret can be kept under"
    assert calls == []
    assert REAL_KEEP_SECRET("a" * 200, "hay") == "" and REAL_KEEP_SECRET(NAME, "hay") == ""    # the longest, and ours
    assert all(not word.startswith("-") or word == "--label" for cmd, _ in calls for word in cmd[1:])


def test_without_secret_tool_there_is_nowhere_to_keep_a_secret_and_the_desktop_says_so(monkeypatch):
    calls = _secret_tool(monkeypatch, there=False)
    assert "secret-tool is not installed" in REAL_KEEP_SECRET("grange-key/default/mira-barn", "hay")
    assert REAL_READ_SECRET("grange-key/default/mira-barn") == ((), "secret-tool is not installed")
    assert calls == [] and linux_desktop.LinuxDesktop().secret_store == ""
    _secret_tool(monkeypatch)
    assert linux_desktop.LinuxDesktop().secret_store == "your keyring"


def test_the_keyring_refusing_or_a_bad_name_is_said_not_raised(monkeypatch):
    calls = _secret_tool(monkeypatch, code=1)
    assert REAL_KEEP_SECRET("grange-key/default/mira-barn", "hay") == "the keyring would not take it"
    assert REAL_KEEP_SECRET("two words", "hay") != "" and REAL_KEEP_SECRET("grange-key/default/mira-barn", "") != ""
    assert REAL_READ_SECRET("two words")[0] == () and len(calls) == 1
