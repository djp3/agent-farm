"""Helper programs are run by absolute path. git is resolved once, by the platform: on the Mac
Homebrew's build via `brew --prefix`, else Apple's when the developer tools are installed, else
none, in which case nothing is ever run (Apple's stub would pop up the installer dialog)."""
import os
import subprocess
import sys

import collector
import linux_desktop
import mac_desktop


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
    monkeypatch.setattr(sys, "platform", "darwin")
    run, calls = _fake_run({"/opt/homebrew/bin/brew": "/opt/homebrew\n"})
    monkeypatch.setattr(collector.subprocess, "run", run)
    monkeypatch.setattr(os.path, "exists", lambda p: p == "/opt/homebrew/bin/brew")
    monkeypatch.setattr(os, "access", lambda p, mode: p == "/opt/homebrew/bin/git")
    assert collector.find_git() == "/opt/homebrew/bin/git"
    assert calls == [["/opt/homebrew/bin/brew", "--prefix"]]      # xcode-select never consulted


def test_apple_git_when_tools_installed_and_no_brew(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    run, calls = _fake_run({"/usr/bin/xcode-select": "/Library/Developer/CommandLineTools\n"})
    monkeypatch.setattr(collector.subprocess, "run", run)
    monkeypatch.setattr(os.path, "exists", lambda p: False)
    monkeypatch.setattr(os, "access", lambda p, mode: p == "/usr/bin/git")
    assert collector.find_git() == "/usr/bin/git"


def test_no_git_when_tools_missing(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    run, calls = _fake_run({})                                     # xcode-select -p fails
    monkeypatch.setattr(collector.subprocess, "run", run)
    monkeypatch.setattr(os.path, "exists", lambda p: False)
    monkeypatch.setattr(os, "access", lambda p, mode: True)       # the stub exists, but is unusable
    assert collector.find_git() == ""


def test_git_info_runs_nothing_without_git(monkeypatch, tmp_path):
    monkeypatch.setattr(collector, "_git_path", "")
    monkeypatch.setattr(collector, "_git_cache", {})

    def must_not_run(*a, **k):
        raise AssertionError("no git command may run when git is absent")
    monkeypatch.setattr(collector.subprocess, "run", must_not_run)
    info = collector.git_info(str(tmp_path))
    assert info == {"error": "no git"}
    assert "xcode-select --install" in mac_desktop.MacDesktop.git_install_hint


def test_ps_and_open_are_absolute(monkeypatch):
    run, calls = _fake_run({"/bin/ps": "1 ttys001\n", "/usr/bin/open": ""})
    monkeypatch.setattr(collector.subprocess, "run", run)
    assert collector.Collector._ttys_for([1]) == {1: "/dev/ttys001"}
    m = mac_desktop.ITerm2Map()
    assert m.activate("com.example.app") == (True, "")
    assert all(cmd[0].startswith("/") for cmd in calls), calls


def test_iterm_focus_activates_the_app_before_selecting_the_session(monkeypatch):
    """macOS ignores an app activating itself from behind another app, and only an
    active app ordering a window front switches to that window's Space, so iTerm2 is
    activated through Launch Services first and the session is focused second."""
    run, calls = _fake_run({mac_desktop.OPEN: "", mac_desktop.IT2: ""})
    monkeypatch.setattr(collector.subprocess, "run", run)
    monkeypatch.setattr(os.path, "exists", lambda path: path == mac_desktop.IT2)
    m = mac_desktop.ITerm2Map()
    m.available = True
    assert m.focus("SESSION-1", "label") == (True, "")
    assert calls == [[mac_desktop.OPEN, "-b", mac_desktop.ITERM_BUNDLE_ID],
                     [mac_desktop.IT2, "session", "focus", "SESSION-1"]]


def test_iterm_focus_stops_when_activation_fails(monkeypatch):
    run, calls = _fake_run({})                                     # open and it2 both fail
    monkeypatch.setattr(collector.subprocess, "run", run)
    m = mac_desktop.ITerm2Map()
    m.available = True
    ok, why = m.focus("SESSION-1", "label")
    assert ok is False and why
    assert calls == [[mac_desktop.OPEN, "-b", mac_desktop.ITERM_BUNDLE_ID]]   # no focus after a failed activation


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


def test_on_the_mac_the_collector_follows_iterm2(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    c = collector.Collector()
    assert isinstance(c.host, mac_desktop.ITermHost)
    c.host.map.by_tty = {"/dev/ttys004": {"id": "S-4", "name": "orchard\x07"}}
    assert c.host.locate(collector.Instance(pid=4, tty="ttys004")) == ("S-4", "orchard\x07")   # cleaned by the collector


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


def test_linux_tty_output_is_normalized(monkeypatch):
    monkeypatch.setattr(collector.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 0, "100 pts/3\n", ""
    ))
    assert collector.Collector._ttys_for([100]) == {100: "/dev/pts/3"}
