"""Helper programs the collector runs itself are run by absolute path: ps for a session's
terminal, when the process table does not say it. Which git runs is the platform's to say (tests/test_mac_desktop.py and
tests/test_linux_desktop.py); without one, nothing is ever run."""
import subprocess

import collector
from desktop import Proc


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


def test_git_info_runs_nothing_without_git(monkeypatch, tmp_path):
    monkeypatch.setattr(collector, "_git_path", "")
    monkeypatch.setattr(collector, "_git_cache", {})

    def must_not_run(*a, **k):
        raise AssertionError("no git command may run when git is absent")
    monkeypatch.setattr(collector.subprocess, "run", must_not_run)
    info = collector.git_info(str(tmp_path))
    assert info == {"error": "no git"}


def test_ps_is_absolute(monkeypatch):
    run, calls = _fake_run({"/bin/ps": "1 ttys001\n"})
    monkeypatch.setattr(collector.subprocess, "run", run)
    assert collector.Collector._ttys_for([1]) == {1: "/dev/ttys001"}
    assert calls == [["/bin/ps", "-o", "pid=,tty=", "-p", "1"]]


def test_ps_is_asked_only_for_terminals_the_process_table_does_not_say(monkeypatch):
    run, calls = _fake_run({"/bin/ps": "3 console\n"})
    monkeypatch.setattr(collector.subprocess, "run", run)
    table = [Proc(1, 0, "claude", "/dev/ttys001"), Proc(2, 0, "claude", "")]      # 2 runs in no terminal
    assert collector.Collector._ttys_for([1, 2], table) == {1: "/dev/ttys001"}
    assert calls == []
    table.append(Proc(3, 0, "claude", None))
    assert collector.Collector._ttys_for([1, 2, 3], table) == {1: "/dev/ttys001", 3: "/dev/console"}
    assert calls == [["/bin/ps", "-o", "pid=,tty=", "-p", "3"]]


def test_a_linux_tty_from_ps_is_normalized_too(monkeypatch):
    monkeypatch.setattr(collector.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 0, "100 pts/3\n", ""
    ))
    assert collector.Collector._ttys_for([100]) == {100: "/dev/pts/3"}
