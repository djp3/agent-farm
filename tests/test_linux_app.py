import os
import re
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
    ("trap '' TERM; while :; do sleep 0.2; done", 0.5),   # does not stop when asked to: it is given time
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
    # KILL_AFTER_S is 1 here, but GLib's whole-second timers may go off early: 0.84 s was seen.
    assert at_least <= took < 4, run.stderr
    assert _has_ended(int((tmp_path / "pid").read_text()))


def _heard_out_of_sight(tmp_path, steps: str) -> dict[str, list[bytes]]:
    """What a monitor hears from its window while `steps` run beside it, in the window's own
    process: at(seconds, do) does something then, and note(name) keeps what was heard so far."""
    fake = tmp_path / "fake-core"
    fake.write_text(f"""#!/bin/sh
stty raw -echo
printf '\\033]0;a made-up title\\007'
exec cat > {tmp_path}/heard
""")
    fake.chmod(0o755)
    code = f"""
import ctypes, importlib.util, pathlib, shutil
spec = importlib.util.spec_from_file_location("host", {HOST!r})
host = importlib.util.module_from_spec(spec); spec.loader.exec_module(host)
host.LOOK_S = 1
from gi.repository import GdkX11
here, made, opened = pathlib.Path({str(tmp_path)!r}), host.create_window, []
x = ctypes.CDLL("libX11.so.6"); x.XOpenDisplay.restype = ctypes.c_void_p
def on_screen(there):                       # as a window manager minimizes a window, and puts it back
    display = ctypes.c_void_p(x.XOpenDisplay(None))
    (x.XMapWindow if there else x.XUnmapWindow)(display, ctypes.c_ulong(opened[0].get_window().get_xid()))
    x.XCloseDisplay(display)
def painted(so):                            # as a desktop stops painting a window wholly behind others
    gdk = opened[0].get_window()
    gdk.thaw_updates() if so else gdk.freeze_updates()
def note(name): shutil.copy(here / "heard", here / name)
def at(seconds, do, *args): host.GLib.timeout_add(int(seconds * 1000), lambda: do(*args) and False)
def create_window(*args):
    opened.append(made(*args))
    return opened[0]
host.create_window = create_window
{steps}
host.main(["--smoke-test", "--core", {str(fake)!r}])
"""
    run = subprocess.run(["xvfb-run", "-a", "/usr/bin/python3", "-c", code], capture_output=True, text=True,
                         env={**os.environ, "GDK_BACKEND": "x11"}, timeout=40)
    assert "Traceback" not in run.stderr, run.stderr
    names = [p.name for p in tmp_path.iterdir() if p.name not in ("heard", "fake-core")]
    return {name: re.findall(rb"\x1b\[5739[78]u", (tmp_path / name).read_bytes()) for name in names}


GONE, BACK = b"\x1b[57397u", b"\x1b[57398u"


def test_the_monitor_hears_when_its_window_is_minimized_and_when_it_is_back(tmp_path):
    heard = _heard_out_of_sight(tmp_path, """
at(4, note, "in-sight"); at(4.1, on_screen, False); at(5, note, "gone")
at(5.1, on_screen, True); at(7, note, "back"); at(7.1, lambda: opened[0].close())""")
    assert heard == {"in-sight": [], "gone": [GONE], "back": [GONE, BACK]}


def test_the_monitor_hears_when_its_window_is_no_longer_painted(tmp_path):
    heard = _heard_out_of_sight(tmp_path, """
at(3.5, painted, False); at(8, note, "covered"); at(8.1, painted, True); at(9, note, "back")
at(9.1, lambda: opened[0].close())""")
    assert heard == {"covered": [GONE], "back": [GONE, BACK]}


def test_a_monitor_started_out_of_sight_is_told_once_it_listens(tmp_path):
    """The one before it crashed with its title up, the same one."""
    heard = _heard_out_of_sight(tmp_path, """
import os, signal
at(2, lambda: setattr(opened[0], "_agent_farm_smoke", False))        # or it quits with its monitor
at(3, on_screen, False)
at(4, lambda: os.kill(opened[0]._agent_farm_pid, signal.SIGKILL))
at(5, lambda: opened[0]._agent_farm_spawn()); at(7, note, "second"); at(7.1, lambda: opened[0].close())""")
    assert heard == {"second": [GONE]}


def _has_ended(pid) -> bool:
    """Gone, or a zombie: killed, with its parent gone, until init gets round to it."""
    try:
        psutil.Process(pid).wait(3)
        return True
    except psutil.TimeoutExpired:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True
