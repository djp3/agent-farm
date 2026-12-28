"""Shared test setup."""
from pathlib import Path

import pytest

import codex_sessions
import collector
import grange
import grange_key
import linux_desktop
import mac_desktop


@pytest.fixture(autouse=True)
def no_real_iterm2(monkeypatch):
    """An app started in a test never opens the iTerm2 connection. Collector.start would ask
    the iTerm2 on this Mac for a pass and keep a thread connected to it for the rest of the
    run, and a reconnect from that thread lands in whichever test has faked the library."""
    monkeypatch.setattr(collector.Collector, "start", lambda self: None)


@pytest.fixture(autouse=True)
def no_real_settings(monkeypatch, tmp_path):
    """Every test gets its own empty settings file. Without this an app started in a test
    reads the checkout's settings.json: the result depends on what the developer saved, a
    test that changes a setting writes it back there, and with plan limits on the app would
    read the Claude Code sign-in from the Keychain and call the usage endpoint. A test that
    names its own file with monkeypatch.setenv still gets that one."""
    monkeypatch.setenv("AGENT_FARM_SETTINGS", str(tmp_path / "settings.json"))
    monkeypatch.delenv("CLAUDE_MONITOR_SETTINGS", raising=False)
    monkeypatch.delenv("AGENT_FARM_GRANGE", raising=False)     # nor the grange the developer's shell names


@pytest.fixture(autouse=True)
def no_real_codex(monkeypatch, tmp_path):
    """An app started in a test never lists the Codex sessions of whoever runs it, nor starts
    their codex to ask for the titles."""
    monkeypatch.setattr(codex_sessions, "EVENTS_FILE", tmp_path / "no-codex-events.jsonl")


class _Pushes(list):
    """The pushes an app made, as (port, agents); beside them who signed each, how long it was
    to stand, the time limit it was given (None for the usual one), whether it was the
    statement on the way out, the address it went to, and the TLS key held to there."""

    def __init__(self):
        super().__init__()
        self.leads, self.stands, self.limits, self.lasts, self.hosts, self.helds = [], [], [], [], [], []


@pytest.fixture(scope="session")
def grange_test_key():
    """The key made for the tests (tests/data/grange), opened once."""
    data = Path(__file__).parent / "data" / "grange"
    return grange_key.read((data / "throwaway-private.pem").read_bytes(), "a made-up passphrase for the tests")


@pytest.fixture(autouse=True)
def grange_pushes(monkeypatch, tmp_path, grange_test_key):
    """No test reaches the agent-grange on this Mac, whose port is the default one: an app with
    reporting on would put made-up sessions on the team's boards. The pushes are kept here,
    as (port, agents), for a test that asks for this fixture by name, and each is accepted;
    `leads`, `stands`, `limits`, `lasts`, `hosts` and `helds` hold, for each, who signed it, how
    long it was to stand, the time it was given, whether it was the statement on the way out, the
    address it went to, and the hash of the TLS key that address was held to.
    gh's sign-in is read from an empty folder, so the owner is only what a test sets.

    Nor does any test read a key file of whoever runs it, or ask their Keychain or keyring for
    a passphrase: an app's key file opens as the key made for the tests, without a file or a
    store being touched, and the stores themselves fail a test that reaches them. The tests of
    the real push, of opening a key and of the stores hold their own references, taken at import."""
    pushes = _Pushes()

    def accept(port, lead, agents, stands_s=grange.LIFETIME_S, limit=None, last=False, host=grange.HOST,
               held=""):
        pushes.append((port, agents))
        pushes.hosts.append(host)
        pushes.helds.append(held)
        pushes.leads.append(lead)
        pushes.stands.append(stands_s)
        pushes.limits.append(limit)
        pushes.lasts.append(last)
        lead.key_serial = lead.key_serial or 1      # as the real one learns it from the grange
        return grange.Reply(204)

    def reached(*args, **kwargs):
        pytest.fail("a test reached the system's store of secrets")

    monkeypatch.setattr(grange, "put_statement", accept)
    monkeypatch.setattr(grange, "open_key", lambda path, typed="", kept=None: (grange_test_key, None))
    for module in (mac_desktop, linux_desktop):
        monkeypatch.setattr(module, "read_secret", reached)
        monkeypatch.setattr(module, "keep_secret", reached)
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    return pushes


@pytest.fixture(autouse=True)
def grange_fresh_matching(monkeypatch):
    """Each test starts with no remembered pattern answers, so one test's timing (a slow
    pattern running out of time, say) is never another's."""
    monkeypatch.setattr(grange, "_decided", {})
