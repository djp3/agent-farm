"""The supplement that finds `claude` processes missing from the registry must survive
the macOS case where reading a process's command line raises a bare PermissionError."""
import collector
import desktop
from collector import Collector
from desktop import Proc


class FakeProc:
    def __init__(self, cmdline=None, error=None):
        self._cmdline = cmdline or []
        self._error = error

    def cmdline(self):
        if self._error:
            raise self._error
        return self._cmdline

    def create_time(self):
        return 1000.0

    def cwd(self):
        return "/tmp/work"


def test_permission_error_on_one_process_keeps_the_others(monkeypatch):
    details = {
        2: FakeProc(error=PermissionError("force permission denied (KERN_PROCARGS2)")),
        3: FakeProc(cmdline=["claude", "-n", "orchard"]),
        4: FakeProc(cmdline=["claude", "-n"]),          # dangling -n: no name, no crash
    }
    monkeypatch.setattr(collector.psutil, "Process", details.__getitem__)     # 5 has gone: a KeyError
    table = [Proc(1, 0, "launchd"), *(Proc(pid, 1, "claude") for pid in (2, 3, 4, 5))]
    found = Collector._unregistered(set(), table)
    assert [i.pid for i in found] == [3, 4]
    assert found[0].name == "orchard" and found[0].kind == "unregistered"
    assert found[1].name == ""


def test_known_pids_and_other_names_are_skipped(monkeypatch):
    monkeypatch.setattr(collector.psutil, "Process", lambda pid: FakeProc(cmdline=["claude"]))
    table = [Proc(7, 1, "claude"), Proc(8, 1, "claude"), Proc(9, 1, "claude-helper")]
    assert [i.pid for i in Collector._unregistered({7}, table)] == [8]


def test_a_process_table_that_cannot_be_read_loses_only_what_it_adds(monkeypatch):
    class Broken:
        def process_table(self):
            raise PermissionError("sysctl denied")
    monkeypatch.setattr(desktop, "current", Broken)
    assert Collector._process_table() == []
    assert Collector._unregistered(set(), []) == [] and Collector._shells_under([], {10}) == {}
