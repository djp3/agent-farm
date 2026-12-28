"""A grange that is not on this computer: where its address is set (the settings, the
environment, the two fields of the settings panel), how a call reaches it, what the status
line and the log say of it, and what becomes of the statement that stands at the grange
left behind. Made-up names and addresses only. No test here reaches another computer: an
app's pushes are conftest's, and the calls that are real go to a grange of our own on this
one, by its name or its IPv6 address."""
import asyncio
import errno
import json
import logging
import os
import socket
import threading
import time
from pathlib import Path

import pytest
from textual import events

import grange
import main
import settings as settings_module
from collector import Instance
from grange_standins import AGENTS, Signed, lead
from settings import Settings
from tls_standins import confirmed

REAL_PUT = confirmed()              # conftest replaces the module's copy for every test
ON = [{"pattern": r"^proj-\d+", "enabled": True}]
EXPECTED = [{"github_account": "octo-cat", "agent_name": "proj-12 fix tests", "state": "waiting"},
            {"github_account": "octo-cat", "agent_name": "proj-7 docs", "state": "idle"}]
HERE = grange.HOST


# ---- the settings and the environment ----------------------------------------------------

def test_the_granges_address_is_a_setting_and_one_that_is_no_address_is_not_taken(tmp_path, monkeypatch, caplog):
    p = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_FARM_SETTINGS", str(p))
    assert (Settings.load().grange_host, Settings.load().grange_port) == ("127.0.0.1", 7788)
    p.write_text(json.dumps({"grange_host": "Barn.Local.", "grange_port": 17981}))
    s = Settings.load()
    assert (s.grange_host, s.grange_port) == ("barn.local", 17981), "kept as an address is written"
    assert "barn.local" not in repr(s), "a host's name can hold a person's, and the panel logs the settings"
    for wrong in ("192.168.1", "barn local", "http://barn.local", "barn\x1b[2J", "", 7788):
        p.write_text(json.dumps({"grange_host": wrong, "grange_port": 17981}))
        with caplog.at_level(logging.WARNING, logger="agent_farm.settings"):
            s = Settings.load()
        assert (s.grange_host, s.grange_port) == ("127.0.0.1", 17981)
    assert all("\x1b" not in r.getMessage() and "barn local" not in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("named, place", [
    ("192.168.1.20", ("192.168.1.20", 7791)),               # another address, the port as the file has it
    ("192.168.1.20:17981", ("192.168.1.20", 17981)),
    (":17981", ("barn.local", 17981)),                      # another port, the address as the file has it
    ("[fd7a::5]:7788", ("fd7a::5", 7788)),
    ("  Hayloft.Local  ", ("hayloft.local", 7791)),
    ("", ("barn.local", 7791)),
])
def test_the_environment_names_a_grange_for_one_run_over_what_the_settings_hold(named, place):
    saved = Settings(grange_host="barn.local", grange_port=7791)
    assert settings_module.grange_place(saved, settings_module.grange_named({"AGENT_FARM_GRANGE": named})) == place
    assert (saved.grange_host, saved.grange_port) == ("barn.local", 7791), "the settings are left as they were"


def test_what_the_environment_holds_that_names_no_grange_is_passed_over_whole(caplog):
    saved = Settings(grange_host="barn.local", grange_port=7791)
    for wrong in ("192.168.1:17981", "hayloft.local:0", "hay loft", "hayloft.local:17981:1", "secret-token 123"):
        with caplog.at_level(logging.WARNING, logger="agent_farm.settings"):
            named = settings_module.grange_named({"AGENT_FARM_GRANGE": wrong})
            assert named == (None, None), "nothing is taken from half of it"
            assert settings_module.grange_place(saved, named) == ("barn.local", 7791), wrong
    said = [r.getMessage() for r in caplog.records]
    assert len(said) == 5 and all(m.startswith("AGENT_FARM_GRANGE does not name a grange (") for m in said)
    assert not any("secret-token" in m or "hayloft" in m for m in said), "what it holds is not written out"


def test_the_mac_app_hands_the_environments_grange_on_to_the_monitor():
    swift = (Path(__file__).parent.parent / "macos" / "Sources" / "AgentFarm" / "AppDelegate.swift").read_text()
    assert 'ProcessInfo.processInfo.environment["AGENT_FARM_GRANGE"]' in swift
    assert 'env.append("AGENT_FARM_GRANGE=\\(grange)")' in swift


# ---- the call ------------------------------------------------------------------------

@pytest.fixture
def signed():
    made = []

    def make(**kwargs):
        made.append(Signed(**kwargs))
        return made[-1]

    yield make
    for g in made:
        g.close()


def test_a_grange_is_reached_by_a_hosts_name(signed):
    g = signed()
    assert REAL_PUT(g.port, lead(), AGENTS, host="localhost") == grange.Reply(204)
    assert g.routes() == ["GET /v1/mesh/gossip", "PUT /v1/statement"] and g.statements[0]["agents"] == AGENTS


def test_a_grange_is_reached_by_an_ipv6_address():
    try:
        g = Signed(bind="::1")
    except OSError:
        pytest.skip("this computer has no IPv6 loopback")
    try:
        assert REAL_PUT(g.port, lead(), AGENTS, host="::1") == grange.Reply(204)
        assert g.calls[0][2]["Host"] == f"[::1]:{g.port}"
    finally:
        g.close()


def test_nothing_is_sent_to_this_computer_when_another_is_named(signed):
    g = signed()
    reply = REAL_PUT(g.port, lead(), AGENTS, host="127.0.0.2", limit=0.5)    # its own block, and nothing listens there
    assert reply.code is None and g.calls == []


def test_a_name_that_takes_long_to_look_up_holds_a_call_no_longer_than_its_limit(monkeypatch):
    """The system's lookup of a name has no limit of its own, and quitting waits on a call."""
    looking = threading.Event()

    def slow(host, *args, **kwargs):
        looking.set()
        time.sleep(3.0)
        raise socket.gaierror(socket.EAI_NONAME, "found too late to matter")

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    began = time.monotonic()
    reply = REAL_PUT(7788, lead(), AGENTS, limit=0.3, host="slow.example")
    took = time.monotonic() - began
    assert looking.is_set() and reply == grange.Reply(None, "no answer in 0.3 s") and reply.kind == "no answer"
    assert took < 0.3 + grange.LOOKUP_GRACE_S + 0.5, took


def _found_after(monkeypatch, name, seconds):
    """The system's lookup, stood in for: `name` is this computer, found after `seconds`."""
    real, found = socket.getaddrinfo, threading.Event()

    def slow(host, *args, **kwargs):
        if host != name:
            return real(host, *args, **kwargs)
        time.sleep(seconds)
        found.set()
        return real("127.0.0.1", *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    return found


def test_a_name_found_after_the_limit_has_passed_is_sent_nothing(monkeypatch, signed):
    """The call has been answered as one that got no answer. A statement sent all the same,
    once the name is found, would stand at the grange while the status line says the push
    failed, and quitting would not take it down: only a statement the grange is known to
    have taken is followed by the empty one."""
    g = signed()
    found = _found_after(monkeypatch, "slow.example", 0.8)
    who = lead()
    who.key_serial = 1                                   # known from before: the call is the statement itself
    assert REAL_PUT(g.port, who, AGENTS, limit=0.3, host="slow.example") == grange.Reply(None, "no answer in 0.3 s")
    assert found.wait(5)
    time.sleep(0.5)                                      # long enough to connect and send, were anything sent
    assert g.calls == [] and g.statements == []


def test_a_name_found_inside_the_limit_gets_its_call(monkeypatch, signed):
    g = signed()
    _found_after(monkeypatch, "barn.example", 0.2)
    assert REAL_PUT(g.port, lead(), AGENTS, limit=2.0, host="barn.example") == grange.Reply(204)
    assert g.routes() == ["GET /v1/mesh/gossip", "PUT /v1/statement"] and g.statements[0]["agents"] == AGENTS


def test_with_ipv6_turned_off_a_name_that_has_such_an_address_too_is_reached_by_its_other(monkeypatch, signed):
    """The system refuses to make a socket for it, before there is anything to connect."""
    g, real = signed(), socket.socket

    class NoIPv6(real):
        def __init__(self, family=-1, *args, **kwargs):
            if family == socket.AF_INET6:
                raise OSError(errno.EAFNOSUPPORT, os.strerror(errno.EAFNOSUPPORT))
            super().__init__(family, *args, **kwargs)

    six = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", g.port, 0, 0))
    four = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", g.port))
    found = [six, four]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: found)
    monkeypatch.setattr(socket, "socket", NoIPv6)
    assert REAL_PUT(g.port, lead(), AGENTS, host="barn.example") == grange.Reply(204)
    found.remove(four)                                   # and with no other, that is what went wrong
    reply = REAL_PUT(g.port, lead(), AGENTS, host="barn.example")
    assert reply == grange.Reply(None, os.strerror(errno.EAFNOSUPPORT))


DEAD = "192.0.2.1"                  # an address kept for examples: nothing is ever sent to it here


def _addresses(monkeypatch, name, addresses):
    """The system's lookup and connecting, stood in for: `name` has these addresses, in this
    order, and a connect to DEAD gets no answer, as when a firewall drops it: it waits out
    the time it was given. The time each such connect was given is what comes back. Nothing
    reaches the network."""
    real_lookup, real_connect, given = socket.getaddrinfo, socket.socket.connect, []

    def lookup(host, port, *args, **kwargs):
        if host != name:
            return real_lookup(host, port, *args, **kwargs)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (a, port)) for a in addresses]

    def connect(self, where):
        if where[0] != DEAD:
            return real_connect(self, where)
        given.append(self.gettimeout())
        time.sleep(self.gettimeout())
        raise TimeoutError("timed out")

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket.socket, "connect", connect)
    return given


def test_a_name_whose_first_address_gives_no_answer_is_reached_at_its_second(monkeypatch, signed):
    """An IPv6 address a firewall drops, say, beside an IPv4 one that works. Each address had
    the whole of the call's time to be connected to, so none was left for the second, and a
    grange every other program reached by that name was never reported to."""
    g = signed()
    given = _addresses(monkeypatch, "two.example", [DEAD, "127.0.0.1"])
    began = time.monotonic()
    assert REAL_PUT(g.port, lead(), AGENTS, limit=1.0, host="two.example") == grange.Reply(204)
    took = time.monotonic() - began
    assert g.routes() == ["GET /v1/mesh/gossip", "PUT /v1/statement"] and g.statements[0]["agents"] == AGENTS
    assert len(given) == 2 and all(0.4 < share <= 0.5 for share in given), given    # half of each call's time
    assert took < 2 * 1.0, took                                                     # and each call inside its own


def test_a_name_none_of_whose_addresses_answers_takes_the_call_s_time_and_no_more(monkeypatch):
    given = _addresses(monkeypatch, "none.example", [DEAD, DEAD, DEAD])
    began = time.monotonic()
    reply = REAL_PUT(7788, lead(), AGENTS, limit=0.6, host="none.example")
    took = time.monotonic() - began
    assert reply == grange.Reply(None, "no answer in 0.6 s")
    assert took < 0.6 + grange.LOOKUP_GRACE_S + 0.3, took
    assert len(given) == 3 and sum(given) <= 0.6 + 0.01, given       # all three tried, inside the one limit


def test_a_name_with_no_address_says_so_in_words_of_its_own(monkeypatch):
    def none(host, *args, **kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided, or not known")

    monkeypatch.setattr(socket, "getaddrinfo", none)
    reply = REAL_PUT(7788, lead(), AGENTS, host="nowhere.example")
    assert reply == grange.Reply(None, "no address for that name") and reply.kind == "no answer"


# ---- what is said of it ----------------------------------------------------------------

def test_a_grange_here_is_named_by_its_port_and_one_elsewhere_by_its_address():
    assert [grange.place(7788, host) for host in ("127.0.0.1", "localhost", "::1")] == ["port 7788"] * 3
    assert grange.place(17981, "192.168.1.20") == "192.168.1.20:17981"
    assert grange.place(7788, "barn.local") == "barn.local:7788" and grange.place(7788, "fd7a::5") == "[fd7a::5]:7788"


@pytest.mark.parametrize("reply, words", [
    (None, "On: sending to barn.local:7791…"),
    (grange.Reply(204), "On: 2 sessions signed and sent to barn.local:7791, accepted just now."),
    (grange.Reply(None, "not running"),
     "On, but nothing answers at barn.local:7791: no agent-grange is running there, or that is not its port. "
     "Trying again every 20 s."),
    (grange.Reply(None, "no answer in 3 s"),
     "On, but the push to barn.local:7791 failed (no answer in 3 s). A grange on another computer has to have "
     "opened its port to this one. Trying again every 20 s."),
    (grange.Reply(401, "no key for mira-barn in the group default", found="no key"),
     "On, but the grange at barn.local:7791 remembers no key for mira-barn in the group default. Your group's "
     "super user sends it (make new-key or make reload-key in agent-grange). Trying again every 20 s."),
    (grange.Reply(401, "the group 'default'", found="no group"),
     "On, but the grange at barn.local:7791 does not carry the group 'default'. Trying again every 20 s."),
    (grange.Reply(404, found="too old"),
     "On, but the grange at barn.local:7791 is older than agent-grange 1.5.0, the first whose port "
     "is encrypted (make update brings it up to date). Trying again every 20 s."),
    (grange.Reply(None, "an answer that is not a grange's"),
     "On, but the push to barn.local:7791 failed (an answer that is not a grange's). Trying again every 20 s."),
    (grange.Reply(None, "the encrypted connection failed: bad signature"),
     "On, but the push to barn.local:7791 failed (the encrypted connection failed: bad signature). Trying again "
     "every 20 s."),
    (grange.Reply(None, "its key exchange is not the post-quantum one that a grange takes"),
     "On, but the push to barn.local:7791 failed (its key exchange is not the post-quantum one that a grange "
     "takes). Trying again every 20 s."),
    (grange.Reply(None, grange.NO_TLS, found="too old"),
     "On, but what answers at barn.local:7791 does not speak TLS. Either it is a grange older than agent-grange "
     "1.5.0 (make update brings it up to date), or that is not the grange's port. Trying again every 20 s."),
])
def test_the_status_line_names_a_grange_elsewhere_by_its_address(reply, words):
    status = grange.Reporter()
    status.next_push(EXPECTED, 0.0)
    if reply is not None:
        status.done(reply, 1.0, 7791, "barn.local")
    assert status.words(True, "", 7791, 1.5, "barn.local") == words


def test_the_log_has_no_address_of_another_computer(caplog):
    """A host's name can hold a person's, as a lead agent id can, and the log has neither."""
    status = grange.Reporter()
    with caplog.at_level(logging.INFO, logger="agent_farm.grange"):
        for reply in (grange.Reply(204), grange.Reply(None, "not running"), grange.Reply(None, "no answer in 3 s"),
                      grange.Reply(401, "words", reason="key_removed"), grange.Reply(404, found="too old")):
            status.done(reply, 1.0, 7791, "dons-barn.local")
    said = [r.getMessage() for r in caplog.records]
    assert said == ["agent-grange on another computer, port 7791 took the statement",
                    "no agent-grange on another computer, port 7791; trying every 20 s",
                    "agent-grange on another computer, port 7791: no answer in 3 s",
                    "agent-grange on another computer, port 7791 refused the statement (401, key_removed)",
                    "agent-grange on another computer, port 7791 is older than agent-grange 1.5.0 and is sent "
                    "nothing until make update"]


# ---- the app ---------------------------------------------------------------------------

def _instances():
    return [Instance(pid=101, session_id="s1", name="proj-12 fix tests", status="waiting"),
            Instance(pid=102, session_id="s2", name="scratch", status="busy"),
            Instance(pid=103, session_id="s3", name="proj-7 docs", status="idle")]


def _app(tmp_path, monkeypatch, **saved):
    p = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_FARM_SETTINGS", str(p))
    p.write_text(json.dumps({"grange_patterns": ON, "grange_lead_agent": "mira-barn", "grange_report": True,
                             "grange_owner": "octo-cat", **saved}))
    app = main.AgentFarm()
    app.collector.snapshot = _instances
    return app, p


def _run(app, steps):
    async def go():
        async with app.run_test(size=(110, 70)) as pilot:
            await pilot.pause(0.3)
            await steps(app, pilot)
            await pilot.press("q")
    asyncio.run(go())


def _status(app):
    return str(app.screen.query_one("#grange-status").render())


def _went(pushes):
    """Each push as (address, port, how many agents)."""
    return [(host, port, len(agents)) for host, (port, agents) in zip(pushes.hosts, pushes)]


async def _until(pilot, done, most=4.0):
    """Wait for what a push on its worker brings about."""
    began = time.monotonic()
    while not done() and time.monotonic() - began < most:
        await pilot.pause(0.05)
    assert done()


def test_the_lists_go_to_the_grange_the_settings_name(tmp_path, monkeypatch, grange_pushes):
    app, _ = _app(tmp_path, monkeypatch, grange_host="barn.local", grange_port=7791)

    async def steps(app, pilot):
        assert grange_pushes == [(7791, EXPECTED)] and grange_pushes.hosts == ["barn.local"]
        await pilot.pause(1.2)                           # the tooltip follows on the next snapshot
        assert "agent-grange: On: 2 sessions signed and sent to barn.local:7791" in app.query_one("#fleet").tooltip

    _run(app, steps)
    assert _went(grange_pushes) == [("barn.local", 7791, 2), ("barn.local", 7791, 0)]
    assert grange_pushes.lasts == [False, True], "and the statement on the way out goes where the last one stands"


def test_the_environment_names_the_grange_for_the_run_and_the_settings_file_is_not_touched(tmp_path, monkeypatch,
                                                                                         grange_pushes):
    monkeypatch.setenv("AGENT_FARM_GRANGE", "192.168.1.20:17981")
    app, p = _app(tmp_path, monkeypatch, grange_host="barn.local")
    before = p.read_text()

    async def steps(app, pilot):
        assert app.grange_at == ("192.168.1.20", 17981)
        assert _went(grange_pushes) == [("192.168.1.20", 17981, 2)]
        await pilot.press("s")
        await pilot.pause(0.2)
        assert app.screen.query_one("#grange-host").value == "barn.local", "the fields hold what is saved"
        assert "AGENT_FARM_GRANGE names 192.168.1.20:17981: agent-farm starts with that, over what is saved here." \
            in _status(app)
        assert "sent to 192.168.1.20:17981" in _status(app)
        app.screen.query_one("#grange-host").focus()
        await pilot.press("tab", "tab", "tab")           # through both fields, changing neither
        await pilot.pause(0.3)
        assert app.grange_at == ("192.168.1.20", 17981), "going through the fields takes the run nowhere else"
        await pilot.press("escape")

    _run(app, steps)
    assert p.read_text() == before
    assert _went(grange_pushes) == [("192.168.1.20", 17981, 2), ("192.168.1.20", 17981, 0)]


def test_the_address_and_the_port_are_typed_in_the_panel_and_the_lists_go_there_at_once(tmp_path, monkeypatch,
                                                                                        grange_pushes):
    app, p = _app(tmp_path, monkeypatch)

    async def steps(app, pilot):
        assert _went(grange_pushes) == [(HERE, 7788, 2)]
        await pilot.press("s")
        await pilot.pause(0.2)
        host, port = app.screen.query_one("#grange-host"), app.screen.query_one("#grange-port")
        assert (host.value, port.value) == ("127.0.0.1", "7788")
        host.focus()
        host.value = "Barn.Local"
        await pilot.press("enter")
        # What stands at the grange left behind is taken back there, and the list goes to the new one.
        await _until(pilot, lambda: len(grange_pushes) == 3)
        assert _went(grange_pushes)[1:] == [(HERE, 7788, 0), ("barn.local", 7788, 2)]
        assert grange_pushes.stands[1:] == [grange.FAREWELL_S, grange.LIFETIME_S]
        assert host.value == "barn.local" and json.loads(p.read_text())["grange_host"] == "barn.local"
        await _until(pilot, lambda: "2 sessions signed and sent to barn.local:7788" in _status(app))
        port.focus()
        port.value = "17981"
        await pilot.press("tab")                         # leaving the field saves it as Enter does
        await _until(pilot, lambda: len(grange_pushes) == 5)
        assert _went(grange_pushes)[3:] == [("barn.local", 7788, 0), ("barn.local", 17981, 2)]
        assert json.loads(p.read_text())["grange_port"] == 17981 and app.grange_at == ("barn.local", 17981)
        host.focus()
        host.value = ""
        await pilot.press("enter")                       # emptied: this computer's own again
        await _until(pilot, lambda: len(grange_pushes) == 7)
        assert _went(grange_pushes)[5:] == [("barn.local", 17981, 0), (HERE, 17981, 2)]
        assert host.value == "127.0.0.1" and json.loads(p.read_text())["grange_host"] == "127.0.0.1"
        await _until(pilot, lambda: "sent to port 17981" in _status(app))
        await pilot.press("escape")

    _run(app, steps)


def test_what_is_typed_that_is_no_address_or_no_port_is_not_saved_and_says_why(tmp_path, monkeypatch, grange_pushes):
    app, p = _app(tmp_path, monkeypatch, grange_host="barn.local")
    before = p.read_text()

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.2)
        host, port = app.screen.query_one("#grange-host"), app.screen.query_one("#grange-port")
        host.focus()
        for wrong in ("192.168.1", "barn local", "http://barn.local", "barn.local:7788"):
            host.value = wrong
            await pilot.press("enter")
            await pilot.pause(0.2)
            assert f"{wrong!r} is not an address (an IP address or a host's name is one), so it was not saved." \
                in _status(app)
            assert app.settings.grange_host == "barn.local" and app.grange_at == ("barn.local", 7788)
        await pilot.press("backspace")                   # being put right: the note goes
        await pilot.pause(0.2)
        assert "not an address" not in _status(app)
        port.focus()
        port.value = "70000"
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert "'70000' is not a port (a number from 1 to 65535 is one), so it was not saved." in _status(app)
        assert app.settings.grange_port == 7788
        await pilot.press("x", "-")                      # the field takes digits alone
        assert port.value == "70000"
        port.value = ""
        await pilot.press("enter")                       # emptied: the usual port, which it already was
        await pilot.pause(0.2)
        assert port.value == "7788" and "not a port" not in _status(app)
        host.value = "barn.local"                        # so that leaving the panel saves nothing either
        await pilot.press("escape")

    _run(app, steps)
    assert p.read_text() == before and all(host == "barn.local" for host in grange_pushes.hosts)


def test_the_window_going_behind_another_saves_no_half_typed_address(tmp_path, monkeypatch, grange_pushes):
    """Half an address is an address too, as likely as not: "barn" on the way to "barn.local".
    The lists would go to it."""
    app, p = _app(tmp_path, monkeypatch)

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.2)
        box = app.screen.query_one("#grange-host")
        box.focus()
        box.value = ""
        await pilot.press(*"barn")
        app.post_message(events.AppBlur())               # another window comes to the front
        await pilot.pause(1.5)
        assert not box.has_focus and not app.app_focus
        assert app.settings.grange_host == "127.0.0.1" and app.grange_at == (HERE, 7788)
        assert "grange_host" not in json.loads(p.read_text()) and len(grange_pushes) == 1
        app.post_message(events.AppFocus())              # and this one again: the field has the focus back
        await pilot.pause(0.3)
        assert box.has_focus and box.value == "barn"
        await pilot.press(*".local", "tab")              # the rest, and leaving the field saves it
        await _until(pilot, lambda: app.grange_at == ("barn.local", 7788))
        assert json.loads(p.read_text())["grange_host"] == "barn.local"
        await pilot.press("escape")

    _run(app, steps)


def test_an_answer_from_the_grange_left_behind_says_nothing_of_the_one_now_named(tmp_path, monkeypatch):
    """A push is out when the address changes, and comes back failed. It is no word on the new
    grange: the status never says the new one failed, and the list goes there without
    waiting out the twenty seconds a failure would cost."""
    hold, calls = threading.Event(), []

    def put(port, who, agents, stands_s=grange.LIFETIME_S, limit=None, last=False, host=grange.HOST, held=""):
        calls.append((host, port, len(agents)))
        who.key_serial = who.key_serial or 1
        if len(calls) == 1:
            hold.wait(5.0)
            return grange.Reply(None, "no answer in 3 s")
        return grange.Reply(204)

    monkeypatch.setattr(grange, "put_statement", put)
    app, _ = _app(tmp_path, monkeypatch)
    seen = []

    async def steps(app, pilot):
        await _until(pilot, lambda: len(calls) == 1)
        app.grange_goes_to("barn.local", 7788)
        seen.append(app.grange_words())
        hold.set()
        await _until(pilot, lambda: len(calls) == 3)
        await _until(pilot, lambda: "accepted" in app.grange_words())
        seen.append(app.grange_words())

    _run(app, steps)
    assert calls[:3] == [(HERE, 7788, 2), (HERE, 7788, 0), ("barn.local", 7788, 2)]
    assert seen[0] == "On: sending to barn.local:7788…"
    assert seen[1].startswith("On: 2 sessions signed and sent to barn.local:7788, accepted")
    assert app.grange_history.spans == [] or all(kind == "accepted" for *_, kind in app.grange_history.spans), \
        "nor is the answer of the grange left behind a mark in the band"


def test_what_the_environment_says_is_read_once_however_long_the_panel_is_open(tmp_path, monkeypatch, caplog,
                                                                              grange_pushes):
    """The panel's status line is drawn again every second. A value that names no grange is
    logged as the app starts, and not again each time."""
    monkeypatch.setenv("AGENT_FARM_GRANGE", "hay loft")
    with caplog.at_level(logging.WARNING, logger="agent_farm.settings"):
        app, _ = _app(tmp_path, monkeypatch, grange_host="barn.local")

        async def steps(app, pilot):
            assert app.grange_at == ("barn.local", 7788)
            await pilot.press("s")
            await pilot.pause(2.5)
            assert "AGENT_FARM_GRANGE" not in _status(app)
            await pilot.press("escape")

        _run(app, steps)
    assert [r.getMessage() for r in caplog.records if "AGENT_FARM_GRANGE" in r.getMessage()] == [
        "AGENT_FARM_GRANGE does not name a grange (the address is not an IP address or a host's name); "
        "using the settings"]
