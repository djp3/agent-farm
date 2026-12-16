import os
import subprocess
import sys

import psutil
import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="GTK/VTE host tests require Linux")


HOST = os.path.join(os.path.dirname(os.path.dirname(__file__)), "linux", "agent_farm.py")


def _host(*args, env=None):
    return subprocess.run(
        ["/usr/bin/python3", HOST, *args], capture_output=True, text=True,
        env=env or os.environ.copy(), timeout=20,
    )


def test_linux_host_builds_and_closes_under_xvfb(tmp_path):
    core = tmp_path / "fake-core"
    core.write_text("#!/bin/sh\nexit 0\n")
    core.chmod(0o755)
    env = {**os.environ, "GDK_BACKEND": "x11"}
    run = subprocess.run(
        ["xvfb-run", "-a", "/usr/bin/python3", HOST,
         "--smoke-test", "--core", str(core)],
        capture_output=True, text=True, env=env, timeout=20,
    )
    assert run.returncode == 0, run.stderr
    assert "GTK/VTE host ready; focused=Terminal" in run.stdout


def test_linux_host_smoke_test_reports_core_failure():
    run = subprocess.run(
        ["xvfb-run", "-a", "/usr/bin/python3", HOST,
         "--smoke-test", "--core", "/bin/false"],
        capture_output=True, text=True, timeout=20,
    )
    assert run.returncode != 0
    assert "GTK/VTE host ready" in run.stdout


def test_linux_host_rejects_non_executable_core(tmp_path):
    core = tmp_path / "not-executable"
    core.write_text("#!/bin/sh\nexit 0\n")
    core.chmod(0o644)
    run = subprocess.run(
        ["xvfb-run", "-a", "/usr/bin/python3", HOST,
         "--smoke-test", "--core", str(core)],
        capture_output=True, text=True, timeout=20,
    )
    assert run.returncode != 0
    assert "not executable" in run.stdout + run.stderr


def test_linux_host_reports_missing_core(tmp_path):
    run = subprocess.run(
        ["xvfb-run", "-a", "/usr/bin/python3", HOST, "--smoke-test",
         "--core", str(tmp_path / "missing")],
        capture_output=True, text=True, timeout=20,
    )
    assert run.returncode != 0
    output = run.stdout + run.stderr
    assert "core executable does not exist" in output
    assert "Traceback" not in output


def test_linux_host_reports_missing_display():
    env = {**os.environ, "DISPLAY": "", "WAYLAND_DISPLAY": ""}
    run = _host("--smoke-test", env=env)
    assert run.returncode != 0
    assert "no graphical display is available" in run.stderr
    assert "Traceback" not in run.stderr


def test_linux_host_reports_missing_gi_dependency(tmp_path):
    (tmp_path / "gi.py").write_text("raise ImportError('deliberately hidden PyGObject')\n")
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}
    run = subprocess.run(
        ["/usr/bin/python3", HOST, "--smoke-test"], capture_output=True,
        text=True, env=env, timeout=10,
    )
    assert run.returncode != 0
    assert "GTK/VTE dependencies are missing" in run.stderr
    assert "Traceback" not in run.stderr


@pytest.mark.parametrize("core, at_least", [
    ("trap '' TERM; while :; do sleep 0.2; done", 1),     # does not stop when asked to
    ("while :; do sleep 0.2; done", 0),
])
def test_closing_the_window_does_not_wait_for_ever_on_the_monitor(tmp_path, core, at_least):
    fake = tmp_path / "fake-core"
    fake.write_text(f"#!/bin/sh\necho $$ > {tmp_path}/pid\n{core}\n")
    fake.chmod(0o755)
    code = f"""
import importlib.util, time
spec = importlib.util.spec_from_file_location("host", {HOST!r})
host = importlib.util.module_from_spec(spec); spec.loader.exec_module(host)
host.KILL_AFTER_S = 1
made, closed = host.create_window, []
def create_window(*args):
    window = made(*args)
    host.GLib.timeout_add(700, lambda: (closed.append(time.monotonic()), window.close())[1])
    return window
host.create_window = create_window
host.main(["--smoke-test", "--core", {str(fake)!r}])
print("closed after", time.monotonic() - closed[0])
"""
    run = subprocess.run(["xvfb-run", "-a", "/usr/bin/python3", "-c", code], capture_output=True, text=True,
                         env={**os.environ, "GDK_BACKEND": "x11"}, timeout=20)
    took = float(run.stdout.rsplit("closed after", 1)[1])
    assert at_least * 0.9 <= took < 4, run.stderr
    assert _has_ended(int((tmp_path / "pid").read_text()))


def _has_ended(pid) -> bool:
    """Gone, or a zombie: killed, with its parent gone, until init gets round to it."""
    try:
        psutil.Process(pid).wait(3)
        return True
    except psutil.TimeoutExpired:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True
