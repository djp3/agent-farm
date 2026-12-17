"""What differs between the Mac and Linux sits behind desktop.py: one Desktop and one SessionHost
per platform, picked by current(), and no other module looks at the platform itself."""
import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

import desktop
import linux_desktop
import mac_desktop
from helpers import Debounce

ROOT = Path(__file__).resolve().parent.parent
PLATFORM_MODULES = {"desktop.py", "mac_desktop.py", "linux_desktop.py"}
WORDS = ("name", "this_machine", "log_folder_hint", "git_install_hint", "git_timeout_detail",
         "git_timeout_cause", "sign_in_words", "curl")


@pytest.mark.parametrize("platform, kind, host", [
    ("darwin", mac_desktop.MacDesktop, mac_desktop.ITermHost),
    ("linux", linux_desktop.LinuxDesktop, linux_desktop.X11Host),
])
def test_current_is_this_platforms_desktop_and_each_is_complete(monkeypatch, platform, kind, host):
    """Each implements the whole interface (an abstract method left out could not be made),
    says every word the window shows, and gives each collector a host of its own."""
    monkeypatch.setattr(sys, "platform", platform)
    d = desktop.current()
    assert type(d) is kind
    for word in WORDS:
        assert getattr(d, word), word
    first, second = d.session_host(), d.session_host()
    assert type(first) is host and first is not second


def test_the_mac_reads_the_keychain_and_linux_only_the_file(monkeypatch):
    asked = []
    monkeypatch.setattr(mac_desktop, "read_keychain", lambda service, account: asked.append((service, account))
                        or ("blob", ""))
    monkeypatch.setenv("USER", "someone")
    for var in ("CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR"):
        monkeypatch.delenv(var, raising=False)
    assert mac_desktop.MacDesktop().read_sign_in() == ("blob", "")
    assert asked == [("Claude Code-credentials", "someone")] and mac_desktop.MacDesktop.sign_in_store == "Keychain"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no store on Linux")))
    assert linux_desktop.LinuxDesktop().read_sign_in() == (None, "Claude Code credentials file not found")
    assert linux_desktop.LinuxDesktop.sign_in_store == ""


@pytest.mark.parametrize("platform, logs, data", [
    ("darwin", "Library/Logs/agent-farm", "Library/Application Support/agent-farm"),
    ("linux", ".local/state/agent-farm", ".config/agent-farm"),
])
def test_the_packaged_app_loads_the_collector_and_keeps_its_files_where_the_platform_says(tmp_path, platform, logs, data):
    """The collector asks where the logs go while it is still loading, so a platform module that
    imported it back would fail there: and only in the packaged app (sys.frozen), which no other
    test runs as. A fresh process here pretends to be one."""
    code = (f"import psutil, sys; sys.platform = {platform!r}; sys.frozen = True\n"   # psutil reads the real one
            "import collector, apppaths, settings, main\n"
            "print(collector.LOG_DIR); print(apppaths.data_dir())\n")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, env=env)
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [str(tmp_path / logs), str(tmp_path / data)]


class _Plain(linux_desktop.LinuxDesktop):
    """A platform with no quick way to the process table, or one that does not work."""
    def __init__(self, read=lambda: None):
        self._read = read

    def read_process_table(self):
        return self._read()


def _through_psutil(monkeypatch):
    class P:
        def __init__(self, **info):
            self.info = info
    asked = []
    monkeypatch.setattr(desktop.psutil, "process_iter", lambda attrs: asked.append(attrs) or [
        P(pid=1, ppid=0, name="init"), P(pid=7, ppid=1, name=None)])          # 7's name was refused
    return asked, [desktop.Proc(1, 0, "init", None), desktop.Proc(7, 1, "", None)]


def test_a_platform_without_a_quick_way_to_the_process_table_reads_it_through_psutil(monkeypatch):
    asked, table = _through_psutil(monkeypatch)
    monkeypatch.setattr(desktop.log, "warning", lambda *a: pytest.fail("nothing is wrong"))
    assert _Plain().process_table() == table
    assert asked == [["pid", "ppid", "name"]]


@pytest.mark.parametrize("read", [
    lambda: (_ for _ in ()).throw(OSError(1, "Operation not permitted")),
    lambda: [],
    lambda: [desktop.Proc(os.getpid(), os.getppid() + 1, "python", "")],      # not our parent: misread
])
def test_a_quick_way_that_fails_gives_way_to_psutil_and_is_said_once(monkeypatch, read):
    _, table = _through_psutil(monkeypatch)
    said = []
    monkeypatch.setattr(desktop.log, "warning", lambda message, *args: said.append(message))
    monkeypatch.setattr(desktop, "_debounce", Debounce(every_s=3600))
    for _ in range(3):
        assert _Plain(read).process_table() == table
    assert len(said) == 1


def test_a_platform_without_a_desktop_is_said_so_not_taken_for_another(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(RuntimeError, match="no Desktop for 'win32'"):
        desktop.current()


def test_no_module_but_the_platform_ones_looks_at_the_platform():
    """A sys.platform check anywhere else is a difference the interface does not cover yet:
    it belongs in Desktop or SessionHost, with the Mac's and Linux's answers in their modules."""
    found = []
    for path in sorted(ROOT.glob("*.py")):
        if path.name in PLATFORM_MODULES:
            continue
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            if isinstance(node, ast.Attribute) and node.attr == "platform" \
                    and isinstance(node.value, ast.Name) and node.value.id == "sys":
                found.append(f"{path.name}:{node.lineno}")
    assert found == []


def test_the_platform_modules_import_nothing_of_agent_farms_but_the_interface_and_helpers():
    """See helpers.py: the collector is still loading when it first asks for the platform."""
    ours = {p.stem for p in ROOT.glob("*.py")}
    for name in PLATFORM_MODULES:
        tree = ast.parse((ROOT / name).read_text())
        typing_only = {id(n) for node in ast.walk(tree)          # `if TYPE_CHECKING:` never runs
                       if isinstance(node, ast.If) and getattr(node.test, "id", "") == "TYPE_CHECKING"
                       for n in ast.walk(node)}
        nodes = [node for node in ast.walk(tree) if id(node) not in typing_only]
        imported = {alias.name.split(".")[0] for node in nodes if isinstance(node, ast.Import)
                    for alias in node.names}
        imported |= {node.module.split(".")[0] for node in nodes
                     if isinstance(node, ast.ImportFrom) and node.module}
        assert imported & ours <= {"desktop", "helpers", "mac_desktop", "linux_desktop"}, name
