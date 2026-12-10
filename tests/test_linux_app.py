import os
import subprocess
import sys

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
