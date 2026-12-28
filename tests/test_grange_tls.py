"""The encrypted port of a grange and the fingerprint a person confirms for it (agent-grange's
requirements for 1.5.0, 5.8): that nothing is sent to a grange that does not show the key it is
held to, what the settings panel asks and what its buttons do, and what is kept. The granges
are our own on free ports of this computer; made-up names only, and keys made for the run."""
import asyncio
import errno
import hashlib
import json
import logging
import os
import socket
import ssl
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding
from OpenSSL import SSL
from textual.widgets import Button

import grange
import grange_tls
import main
from collector import Instance
from grange_standins import AGENTS, Signed, lead
from settings import Settings
from tls_impostor import Impostor
from tls_standins import HELD, TLS, TlsKey, serve

PUT = grange.put_statement          # the real one, told of no key: conftest replaces the module's copy
OTHER = "sha256:" + "0" * 64
ON = [{"pattern": r"^proj-\d+", "enabled": True}]


@pytest.fixture
def signed():
    made = []

    def make(**kwargs):
        made.append(Signed(**kwargs))
        return made[-1]

    yield make
    for g in made:
        g.close()


@pytest.fixture
def answering():
    """A server that does one thing with the connections it is given, and what it was sent."""
    made = []

    def make(serving):
        server, got = socket.create_server(("127.0.0.1", 0)), []

        def run():
            while True:
                try:
                    sock, _ = server.accept()
                except OSError:
                    return
                with sock:
                    try:
                        serving(sock, got)
                    except (OSError, SSL.Error):
                        pass

        threading.Thread(target=run, daemon=True).start()
        made.append(server)
        return server.getsockname()[1], got

    yield make
    for server in made:
        server.close()


def _over(g) -> int:
    """How many connections the grange was made, once the first of them has ended there too."""
    end = time.monotonic() + 5
    while not g.server.over and time.monotonic() < end:
        time.sleep(0.01)
    return g.server.over


# ---- the key a grange is held to -----------------------------------------------------------

def test_the_hash_is_of_the_keys_1312_bytes_and_not_of_the_certificate():
    """As agent-grange's R5.51 has it: the bytes that follow this head in the certificate."""
    der = TLS.certificate.public_bytes(Encoding.DER)
    at = der.index(bytes.fromhex("30820532300b06096086480165030403110382052100")) + 22
    assert TLS.hash == "sha256:" + hashlib.sha256(der[at:at + 1312]).hexdigest()
    assert len(TLS.hash) == 71 and grange_tls.is_hash(TLS.hash)
    assert not any(map(grange_tls.is_hash, ("", TLS.hash[7:], TLS.hash.upper(), TLS.hash + "0", None, 7)))


def test_a_grange_that_shows_the_key_confirmed_for_it_is_sent_the_statement(signed):
    g = signed()
    assert PUT(g.port, lead(), AGENTS, held=HELD) == grange.Reply(204)
    assert g.routes() == ["GET /v1/mesh/gossip", "PUT /v1/statement"] and g.refused == []


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])        # a name's call is on a thread of its own
def test_a_grange_whose_key_nobody_has_confirmed_is_sent_nothing_and_its_key_is_said(signed, host):
    g = signed()
    reply = PUT(g.port, lead(), AGENTS, host=host)
    assert (reply.kind, reply.code, reply.shown) == (grange.NOT_CONFIRMED, None, HELD)
    assert _over(g) == 1 and g.calls == [], "it proved its key, and was sent nothing"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_a_grange_that_shows_another_key_than_the_one_confirmed_is_sent_nothing(signed, host):
    g = signed()
    reply = PUT(g.port, lead(), AGENTS, host=host, held=OTHER)
    assert (reply.kind, reply.code, reply.shown) == (grange.KEY_CHANGED, None, HELD)
    assert HELD in reply.problem and OTHER in reply.problem
    assert _over(g) == 1 and g.calls == []


def _two_addresses(monkeypatch, *ports):
    """The system's lookup, stood in for: a name whose addresses lead to these ports here."""
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port)) for port in ports])


@pytest.mark.parametrize("first", ["says nothing", "shows another key", "speaks plain HTTP", "hangs up"])
def test_a_name_whose_first_address_is_not_the_confirmed_grange_is_reached_at_its_second(
        signed, answering, monkeypatch, first):
    g, sent = signed(), []
    if first == "shows another key":
        port = signed(tls=TlsKey()).port
    else:
        def serving(sock, got):
            got.append(sock.recv(65536))
            if first == "says nothing":
                time.sleep(1.5)
            elif first == "speaks plain HTTP":
                sock.sendall(b"HTTP/1.0 400 Bad Request\r\n\r\n")
        port, sent = answering(serving)
    _two_addresses(monkeypatch, port, g.port)
    began = time.monotonic()
    assert PUT(g.port, lead(), AGENTS, limit=1.0, host="two.example", held=HELD) == grange.Reply(204)
    assert time.monotonic() - began < 2 * 1.0, "two calls, each inside its limit"
    assert g.statements[0]["agents"] == AGENTS
    assert all(b"PUT" not in part and b"Grange-" not in part for part in sent), "the start of a handshake, and no more"


def test_a_name_none_of_whose_addresses_is_the_confirmed_grange_says_what_tells_the_most(signed, answering, monkeypatch):
    a, b = signed(tls=TlsKey()), signed(tls=TlsKey())
    web, _ = answering(lambda sock, got: sock.sendall(b"HTTP/1.0 400 Bad Request\r\n\r\n"))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        nothing = s.getsockname()[1]                     # and nobody listens there

    def said(*ports, held=HELD):
        _two_addresses(monkeypatch, *ports)
        r = PUT(ports[0], lead(), AGENTS, host="two.example", held=held)
        return r.kind, r.shown

    assert said(a.port, b.port) == said(web, a.port) == said(a.port, web) == said(a.port, nothing) \
        == ("key changed", a.server.key.hash)
    assert said(web, nothing) == said(nothing, web) == ("too old", "")
    over = _over(b)
    assert said(a.port, b.port, held="") == ("not confirmed", a.server.key.hash)
    assert b.server.over == over, "with none confirmed, the first one shown is the one to ask about"


def test_every_connection_is_held_to_the_key_and_not_the_first_alone(signed):
    """Something else answers at the address between asking what the grange holds and the put."""
    new = TlsKey()

    def replaced(_n):
        g.server.key = new

    g, who = signed(before=replaced), lead()
    reply = PUT(g.port, who, AGENTS, held=HELD)
    assert (reply.kind, reply.shown) == (grange.KEY_CHANGED, new.hash)
    assert g.routes() == ["GET /v1/mesh/gossip"] and g.statements == []
    assert who.key_serial is None, "what the grange before said is not taken for this one's"


def test_a_copy_of_a_granges_certificate_is_no_use_without_its_key():
    """The certificate is no secret: any caller is shown it. Whoever shows it has to sign the
    handshake with the key it carries, which is checked though the certificate is not."""
    for key, kind in ((TLS.key, 20), (TlsKey().key, 21)):           # 20: it went on; 21: it said no
        impostor = Impostor(TLS.certificate, key)
        reply = PUT(impostor.port, lead(), AGENTS, held=HELD)
        impostor.close()
        assert impostor.answer == kind
        assert reply.kind == "no answer"
    assert reply.problem == "the encrypted connection failed: bad signature"


@pytest.mark.parametrize("held", [HELD, ""], ids=["confirmed", "not confirmed"])
def test_a_grange_with_the_right_key_over_a_classical_key_exchange_is_sent_nothing(held):
    """One built or set up wrong, since a grange takes the post-quantum one alone. Nobody is asked
    to confirm such a one either."""
    impostor = Impostor(TLS.certificate, TLS.key)                   # it knows X25519 and no other
    reply = PUT(impostor.port, lead(), AGENTS, held=held)
    impostor.close()
    assert reply == grange.Reply(None, "its key exchange is not the post-quantum one that a grange takes")
    assert impostor.answer == 20, "the handshake was good, and that was all it got"


def test_the_connection_is_tls_1_3_with_the_exchange_a_grange_takes(answering):
    def serving(sock, got):
        over = serve(sock)
        got.append((over._tls.get_protocol_version_name(), over._tls.get_group_name(), over._tls.get_servername()))

    port, got = answering(serving)
    PUT(port, lead(), AGENTS, held=HELD)
    assert got == [("TLSv1.3", "X25519MLKEM768", None)], "and the name asked for is not sent in the clear"


# ---- what is no grange, or an older one ----------------------------------------------------

def test_a_grange_that_speaks_plain_http_is_too_old_and_is_sent_nothing():
    """One from before 1.5.0: it takes the start of a handshake for a bad request. There is no
    going back to plain HTTP for it."""
    asked = []

    class Handler(BaseHTTPRequestHandler):
        def handle_one_request(self):
            asked.append(self.connection.recv(65536))
            self.connection.sendall(b"HTTP/1.0 400 Bad Request\r\n\r\n")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    who = lead()
    who.key_serial = 1
    reply = PUT(server.server_address[1], who, AGENTS, held=HELD)
    server.shutdown()
    server.server_close()
    assert reply == grange.Reply(None, grange.NO_TLS, found="too old") and reply.kind == "too old"
    assert who.key_serial is None
    [hello] = asked
    assert hello[0] == 0x16 and b"HTTP" not in hello and b"mira-barn" not in hello


def test_a_port_that_is_an_ssh_servers_is_not_said_to_be_an_old_grange_and_no_more(answering, farm, caplog, monkeypatch):
    port, _ = answering(lambda sock, got: (sock.sendall(b"SSH-2.0-barn\r\n"), sock.recv(65536)))
    app, _ = farm(types.SimpleNamespace(port=port))

    async def steps(app, pilot):
        await _until(pilot, lambda: app.grange.reply is not None)
        assert app.grange_words() == (
            f"On, but what answers on port {port} does not speak TLS. Either it is a grange older than agent-grange "
            "1.5.0 (make update brings it up to date), or that is not the grange's port. Trying again every 20 s.")
        assert app._grange_now() == ("not encrypted", main.YELLOW)

    _run(app, steps)
    status = grange.Reporter()
    monkeypatch.setattr(logging.getLogger("agent_farm"), "propagate", True)      # the app's log stops there
    with caplog.at_level(logging.INFO, logger="agent_farm.grange"):
        status.done(grange.Reply(None, grange.NO_TLS, found="too old"), 1.0, 7788, "barn.local")
    assert [r.getMessage() for r in caplog.records][-1] == (
        "what answers on another computer, port 7788 does not speak TLS, and is sent nothing: it is a grange older "
        "than agent-grange 1.5.0, or that is not the grange's port")


@pytest.mark.parametrize("says", [b"HTTP/1.0 400 Bad Request\r\n\r\n", b"<!DOCTYPE HTML>\n<html>", b"SSH-2.0-barn\r\n"])
@pytest.mark.parametrize("first", [True, False])
def test_what_does_not_speak_tls_is_told_apart_however_soon_it_answers(answering, says, first):
    """Its answer can be there before the handshake first looks for one, or only after a wait."""
    def serving(sock, got):
        if not first:
            sock.recv(65536)
            time.sleep(0.1)
        sock.sendall(says)
        sock.recv(65536)

    port, _ = answering(serving)
    sock = socket.create_connection(("127.0.0.1", port))
    if first:
        sock.recv(1, socket.MSG_PEEK)                    # it has come
    with sock, pytest.raises(grange_tls.NotEncrypted):
        grange_tls.connect(sock, HELD, time.monotonic() + 5)


def test_a_server_with_another_kind_of_key_is_not_a_grange(answering):
    web = TlsKey(rsa.generate_private_key(public_exponent=65537, key_size=2048))
    assert web.hash == ""

    def serving(sock, got):
        got.append(serve(sock, web).makefile().read(1))

    port, got = answering(serving)
    for held in ("", HELD):
        assert PUT(port, lead(), AGENTS, held=held) == grange.Reply(None, "an answer that is not a grange's")
    assert not any(got)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_a_certificate_that_cannot_be_read_is_not_a_granges(answering, host):
    """Of a version there is none of: the library raises an error of its own over that, which came
    out of put_statement() by an address, and ended the thread that asks by a name."""
    odd = TlsKey()
    der = odd.certificate.public_bytes(Encoding.DER).replace(b"\xa0\x03\x02\x01\x02", b"\xa0\x03\x02\x01\x04", 1)
    odd.certificate = types.SimpleNamespace(public_bytes=lambda _: ssl.DER_cert_to_PEM_cert(der).encode())
    port, got = answering(lambda sock, got: got.append(serve(sock, odd).makefile().read(1)))
    assert PUT(port, lead(), AGENTS, host=host, held=HELD) == grange.Reply(None, "an answer that is not a grange's")
    assert not any(got)


def test_a_server_of_an_older_tls_is_refused(answering):
    def serving(sock, got):
        context = TlsKey(rsa.generate_private_key(public_exponent=65537, key_size=2048)).context()
        context.set_min_proto_version(SSL.TLS1_2_VERSION)
        context.set_max_proto_version(SSL.TLS1_2_VERSION)
        tls = SSL.Connection(context, sock)
        tls.set_accept_state()
        tls.do_handshake()
        got.append("connected")

    port, got = answering(serving)
    reply = PUT(port, lead(), AGENTS, held=HELD)
    assert reply.kind == "no answer" and reply.problem.startswith("the encrypted connection failed: ")
    assert got == []


def test_a_port_that_takes_the_connection_and_closes_it_gave_no_answer(answering):
    """As Docker's does while the grange behind it is starting."""
    port, _ = answering(lambda sock, got: sock.recv(65536))
    reply = PUT(port, lead(), AGENTS, held=HELD)
    assert reply.kind == "no answer"
    assert reply.problem in ("the connection was closed", os.strerror(errno.ECONNRESET))


def test_an_answer_cut_short_is_no_answer(answering):
    """Whoever is on the way can end a connection, and must not pass off half of an answer as
    the whole of it: with no length given, the end has to be said on the encrypted side."""
    def serving(whole):
        def go(sock, got):
            over = serve(sock)
            over.makefile().readline()
            over.sendall(b"HTTP/1.0 503 Service Unavailable\r\n\r\n{\"error\": \"out of date\"}")
            if whole:
                over._tls.shutdown()
        return go

    assert PUT(answering(serving(True))[0], lead(), AGENTS, held=HELD).kind == "out of date"
    assert PUT(answering(serving(False))[0], lead(), AGENTS, held=HELD).kind == "no answer"


@pytest.mark.parametrize("stage", ["handshake", "answer"])
def test_the_limit_covers_the_handshake_and_the_wait_for_the_answer(answering, stage):
    def serving(sock, got):
        if stage == "answer":
            serve(sock).makefile().readline()
        time.sleep(1.5)

    port, _ = answering(serving)
    began = time.monotonic()
    reply = PUT(port, lead(), AGENTS, limit=0.3, held=HELD)
    assert reply == grange.Reply(None, "no answer in 0.3 s") and time.monotonic() - began < 1.0


# ---- what is kept ----------------------------------------------------------------------

def test_the_fingerprints_confirmed_are_kept_by_address_and_port(tmp_path, monkeypatch, caplog):
    p = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_FARM_SETTINGS", str(p))
    assert Settings.load().grange_tls_keys == {}
    good = {"127.0.0.1:7788": HELD, "Barn.local:7791": OTHER, "[FD7A::5]:7788": HELD}
    bad = {"192.168.1.20": HELD, ":7788": HELD, "a b:7788": HELD, "x:0": HELD, "y:1": "sha256:12", "z:1": None}
    p.write_text(json.dumps({"grange_tls_keys": {**good, **bad}}))
    with caplog.at_level(logging.WARNING, logger="agent_farm.settings"):
        s = Settings.load()
    assert s.grange_tls_keys == {"127.0.0.1:7788": HELD, "barn.local:7791": OTHER, "[fd7a::5]:7788": HELD}
    said = [r.getMessage() for r in caplog.records]
    assert len(said) == len(bad) and not any("192.168" in m for m in said)
    assert "barn" not in repr(s), "the settings are logged, and an address can hold a person's name"
    s.save()
    assert Settings.load().grange_tls_keys == s.grange_tls_keys
    p.write_text(json.dumps({"grange_tls_keys": ["127.0.0.1:7788"]}))
    assert Settings.load().grange_tls_keys == {}


def test_why_nothing_is_sent_names_the_grange_and_what_to_do():
    assert grange.not_held("", 7788) == \
        "nothing is sent until you confirm the fingerprint that the grange on port 7788 shows."
    assert grange.not_held(OTHER, 7788, "barn.local") == \
        "nothing is sent: the grange at barn.local:7788 shows another fingerprint than the one confirmed for it."


# ---- the app ---------------------------------------------------------------------------

def _instances():
    return [Instance(pid=101, session_id="s1", name="proj-12 fix tests", status="waiting"),
            Instance(pid=102, session_id="s2", name="scratch", status="busy")]


@pytest.fixture
def farm(tmp_path, monkeypatch):
    """An app that reports to a grange of ours for real."""
    def make(g, **saved):
        monkeypatch.setattr(grange, "put_statement", PUT)
        p = tmp_path / "settings.json"
        monkeypatch.setenv("AGENT_FARM_SETTINGS", str(p))
        if saved or not p.exists():
            p.write_text(json.dumps({"grange_patterns": ON, "grange_lead_agent": "mira-barn", "grange_report": True,
                                     "grange_owner": "octo-cat", "grange_port": g.port, **saved}))
        app = main.AgentFarm()
        app.collector.snapshot = _instances
        return app, p
    return make


def _run(app, steps, size=(110, 60)):
    async def go():
        async with app.run_test(size=size) as pilot:
            await steps(app, pilot)
            await pilot.press("escape", "q")
    asyncio.run(go())


async def _until(pilot, done, most=6.0):
    end = time.monotonic() + most
    while not done():
        assert time.monotonic() < end, "it never came to that"
        await pilot.pause(0.05)


def _status(app):
    return str(app.screen.query_one("#grange-status").render())


def _asked(app):
    """The words about a fingerprint and the button under them, or None when nothing is asked."""
    box = app.screen.query_one("#grange-fingerprint")
    if not box.display:
        return None
    return (str(app.screen.query_one("#grange-fingerprint-words").render()),
            [b.id for b in box.query(Button) if b.display])


async def _press(app, pilot, button):
    app.screen.query_one(button).scroll_visible(animate=False)
    await pilot.pause(0.1)
    await pilot.click(button)


def test_the_first_time_nothing_is_sent_until_the_fingerprint_is_confirmed_and_then_at_once(signed, farm):
    g = signed()
    app, p = farm(g)

    async def steps(app, pilot):
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        [toast] = [n.message for n in app._notifications]
        assert toast == ("Reporting to agent-grange is on, but nothing is sent until you confirm the fingerprint "
                         f"that the grange on port {g.port} shows (s for Settings).")
        assert app._grange_now() == ("fingerprint to confirm", main.YELLOW)
        app.collector.snapshot = lambda: [Instance(pid=101, session_id="s1", name="proj-12 fix tests", status="busy")]
        await pilot.pause(2.5)
        assert g.server.over == 1 and g.calls == [], "it is asked once, not at every change or every 20 s"
        assert app.grange_history.spans == [], "nothing was reported"

        await pilot.press("s")
        await pilot.pause(0.3)
        assert _status(app).startswith("On, but nothing is sent until you confirm the fingerprint")
        words, buttons = _asked(app)
        assert HELD in words.split("\n"), "whole, and on a line of its own, to be compared"
        assert "the TLS key that make up prints in agent-grange on this " in words and buttons == ["grange-confirm"]
        assert "If a tunnel brings a grange on another computer here, compare it with the one the grange's user " \
               "sent you" in words, "an address of this computer's says only where the tunnel begins"
        assert not p.read_text().count("sha256"), "nothing is kept that nobody confirmed"
        await _press(app, pilot, "#grange-confirm")
        await _until(pilot, lambda: g.statements)
        await pilot.pause(0.3)
        assert _asked(app) is None and _status(app).startswith("On: 1 session signed and sent")
        assert json.loads(p.read_text())["grange_tls_keys"] == {f"127.0.0.1:{g.port}": HELD}

    _run(app, steps)
    assert [s["agents"] for s in g.statements] == [
        [{"github_account": "octo-cat", "agent_name": "proj-12 fix tests", "state": "busy"}], []], \
        "and the statement on the way out is sent to the same key"

    g.statements.clear()                                 # started again, it asks nobody
    app, _ = farm(g)

    async def again(app, pilot):
        await _until(pilot, lambda: g.statements)
        assert app.grange_fingerprint() is None and not list(app._notifications)

    _run(app, again)


def _settled(app):
    """The second in which nothing in the panel is clicked is over (it is as long as a test makes it)."""
    app.screen._settled_at = float("-inf")
    app.screen.query_one("#settings").release_mouse()


def test_a_grange_with_another_key_is_sent_nothing_until_the_old_one_is_forgotten_and_the_new_confirmed(
        signed, farm, monkeypatch):
    monkeypatch.setattr(main.SettingsScreen, "SETTLE_S", 60)             # however slow the computer the test is on
    g, new = signed(), TlsKey()
    app, p = farm(g, grange_tls_keys={f"127.0.0.1:{g.port}": HELD})

    async def steps(app, pilot):
        await _until(pilot, lambda: g.statements)
        before = len(g.calls)
        g.server.key = new                               # make new-tls-key, or something else at that port
        app.collector.snapshot = lambda: [Instance(pid=101, session_id="s1", name="proj-12 fix tests", status="busy")]
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        assert app._grange_now() == ("another fingerprint", main.RED)
        await pilot.press("s")
        await pilot.pause(0.3)
        words, buttons = _asked(app)
        assert f"confirmed  {HELD}" in words.split("\n") and f"shows now  {new.hash}" in words.split("\n")
        assert buttons == ["grange-forget"], "a changed key is never confirmed in one step"
        assert "or its user says so of a grange that a tunnel brings here, forget the old one" in words
        assert "shows another fingerprint than the one confirmed for it" in _status(app)
        assert len(g.calls) == before
        await _press(app, pilot, "#grange-forget")
        await _until(pilot, lambda: _asked(app) is not None and _asked(app)[1] == ["grange-confirm"])
        assert new.hash in _asked(app)[0] and HELD not in _asked(app)[0]
        await _press(app, pilot, "#grange-confirm")      # a double click's second one, on what came up there
        app.screen.query_one("#grange-confirm", Button).press()          # and Enter pressed twice
        await pilot.pause(0.1)
        assert json.loads(p.read_text())["grange_tls_keys"] == {} and len(g.calls) == before
        _settled(app)
        await _press(app, pilot, "#grange-confirm")
        await _until(pilot, lambda: len(g.statements) == 2)
        assert json.loads(p.read_text())["grange_tls_keys"] == {f"127.0.0.1:{g.port}": new.hash}

    _run(app, steps)


@pytest.mark.parametrize("second", ["a click", "Enter"])
def test_the_second_click_of_a_double_click_on_confirm_turns_no_pattern_on(signed, farm, second, monkeypatch):
    """The fingerprint goes from the panel at once and the patterns below come up in its place. In
    a window of this size one that was off comes up under the pointer."""
    monkeypatch.setattr(main.SettingsScreen, "SETTLE_S", 60)
    g = signed()
    patterns = [{"pattern": f"^barn-{n}", "enabled": n == 0} for n in range(6)]
    app, p = farm(g, grange_patterns=patterns)

    async def steps(app, pilot):
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        await pilot.press("s")
        await pilot.pause(0.3)
        confirm = app.screen.query_one("#grange-confirm", Button)
        confirm.scroll_visible(animate=False)
        await pilot.pause(0.1)
        at = confirm.region.center
        if second == "a click":
            await pilot.click(offset=at)
        else:
            confirm.focus()
            await pilot.press("enter")
        await _until(pilot, lambda: _asked(app) is None)
        await pilot.pause(0.1)
        under, _ = app.screen.get_widget_at(*at)
        assert (under.id or "").startswith("grange-on-"), "the click is on a pattern's button, so this tests it"
        await (pilot.click(offset=at) if second == "a click" else pilot.press("enter"))
        await pilot.pause(0.2)
        saved = json.loads(p.read_text())
        assert saved["grange_patterns"] == patterns and len(saved["grange_tls_keys"]) == 1
        _settled(app)                                    # and after a moment it is clicked as ever
        await pilot.click(offset=at)
        await pilot.pause(0.2)
        assert json.loads(p.read_text())["grange_patterns"] != patterns

    _run(app, steps, size=(90, 30))


@pytest.mark.parametrize("closed", [False, True])
def test_the_mouse_is_given_back_a_moment_after_a_confirm_with_settings_open_or_closed(signed, farm, monkeypatch, closed):
    monkeypatch.setattr(main.SettingsScreen, "SETTLE_S", 0.4)
    g = signed()
    app, _ = farm(g)

    async def steps(app, pilot):
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        await pilot.press("s")
        await pilot.pause(0.3)
        took, capture = [], app.capture_mouse
        monkeypatch.setattr(app, "capture_mouse", lambda widget: (took.append(widget), capture(widget)))
        await _press(app, pilot, "#grange-confirm")
        if closed:
            await pilot.press("escape")
        await _until(pilot, lambda: len(took) >= 2)
        assert took[0].id == "settings" and took[-1] is None and app.mouse_captured is None

    _run(app, steps)


@pytest.mark.parametrize("box", ["#grange-fingerprint", "#grange-confirmed"])
def test_an_answer_that_comes_as_settings_opens_or_closes_does_not_end_the_program(signed, farm, box):
    """A box of the panel is there a moment before what is in it, and a moment after. The answer
    has the status drawn at once, and looking for what was not there ended the program."""
    g = signed()
    app, _ = farm(g, grange_tls_keys={f"127.0.0.1:{g.port}": HELD} if box == "#grange-confirmed" else {})

    async def steps(app, pilot):
        await _until(pilot, lambda: app.grange_fingerprint() or app.grange_confirmed() and g.statements)
        await pilot.press("s")
        await pilot.pause(0.3)
        await app.screen.query_one(box).remove_children()
        app.screen._show_grange_status()
        await app.screen.query_one("#grange-fingerprint").remove()
        app.screen._show_grange_status()

    _run(app, steps)


def test_a_change_soon_after_another_has_its_own_moment(signed, farm, monkeypatch):
    app, _ = farm(signed())

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.3)
        for seconds in (0.3, 60):
            monkeypatch.setattr(main.SettingsScreen, "SETTLE_S", seconds)
            app.screen._settle()
        await pilot.pause(0.8)
        assert app.mouse_captured is not None, "the first one's end is not the second's"
        _settled(app)

    _run(app, steps)


def test_when_the_confirmed_grange_is_back_the_sessions_go_again_by_themselves(signed, farm, monkeypatch, caplog):
    """An SSH tunnel that led to the wrong computer for a while, say. Looking again sends nothing."""
    monkeypatch.setattr(grange, "RETRY_S", 1.2)
    monkeypatch.setattr(main.SettingsScreen, "SETTLE_S", 60)
    caplog.set_level(logging.INFO, "agent_farm")
    g, other = signed(), TlsKey()
    app, p = farm(g, grange_tls_keys={f"127.0.0.1:{g.port}": HELD})
    name = "proj-12 fix tests"
    app.collector.snapshot = lambda: [Instance(pid=101, session_id="s1", name=name, status="busy")]

    async def steps(app, pilot):
        nonlocal name
        await _until(pilot, lambda: g.statements)
        g.server.key, name = other, "proj-13 other"
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        calls, over = len(g.calls), g.server.over
        await pilot.press("s")
        await pilot.pause(0.3)
        assert "It looks again every 1.2 s, and reports again once the confirmed one is back." in _asked(app)[0]
        await _until(pilot, lambda: g.server.over >= over + 2)
        assert g.server.over <= over + 3, "on its schedule, and not with every snapshot"
        assert len(g.calls) == calls and _asked(app)[1] == ["grange-forget"]
        assert len(app._notifications) == 1, "the same key shown again is no news"
        g.server.key = TLS
        await _until(pilot, lambda: len(g.statements) == 2)
        await _until(pilot, lambda: _asked(app) is None)
        assert _status(app).startswith("On: 1 session signed and sent")
        assert json.loads(p.read_text())["grange_tls_keys"] == {f"127.0.0.1:{g.port}": HELD}
        assert app.mouse_captured is not None, "a click on its way to Forget is not for what came up there"
        _settled(app)

    _run(app, steps)
    assert [s["agents"][0]["agent_name"] for s in g.statements[:2]] == ["proj-12 fix tests", "proj-13 other"]
    assert sum("is not the one confirmed" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize("how", ["g", "quit", "another grange", "g, and the other still answers"])
def test_what_the_confirmed_grange_took_is_taken_back_after_another_key_was_shown(signed, farm, how):
    """What it took stands for five minutes. The grange is the confirmed one again before it is
    looked at again, and turning off, quitting and naming another take the sessions back there."""
    g, elsewhere = signed(), signed()
    app, _ = farm(g, grange_tls_keys={f"127.0.0.1:{g.port}": HELD})
    name = "proj-12 fix tests"
    app.collector.snapshot = lambda: [Instance(pid=101, session_id="s1", name=name, status="busy")]

    async def steps(app, pilot):
        nonlocal name
        await _until(pilot, lambda: g.statements)
        g.server.key, name = TlsKey(), "proj-13 other"
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        await pilot.pause(1.2)                           # snapshots go by, and nothing is sent or taken back
        assert len(g.statements) == 1
        if how.endswith("answers"):
            over = g.server.over
            await pilot.press("g")
            await _until(pilot, lambda: g.server.over == over + 1)
            await pilot.pause(1.2)
            assert g.server.over == over + 1, "it is tried once"
            return
        g.server.key = TLS
        if how == "g":
            await pilot.press("g")
        elif how == "another grange":
            app.grange_goes_to("127.0.0.1", elsewhere.port)
        if how != "quit":
            await _until(pilot, lambda: len(g.statements) == 2)

    _run(app, steps)
    assert [len(s["agents"]) for s in g.statements] == ([1] if how.endswith("answers") else [1, 0])


def test_quitting_does_not_wait_on_a_grange_where_nothing_of_ours_stands_any_more(signed, farm):
    g = signed()
    app, _ = farm(g, grange_tls_keys={f"127.0.0.1:{g.port}": HELD})
    name, over = "proj-12 fix tests", 0
    app.collector.snapshot = lambda: [Instance(pid=101, session_id="s1", name=name, status="busy")]

    async def steps(app, pilot):
        nonlocal name, over
        await _until(pilot, lambda: g.statements)
        g.server.key, name = TlsKey(), "proj-13 other"
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        app._grange_took_at -= grange.LIFETIME_S         # five minutes on, it has expired
        over = g.server.over

    _run(app, steps)
    assert g.server.over == over


def _told(app):
    return [n.message for n in app._notifications if "fingerprint" in n.message]


def test_a_fingerprint_to_see_to_is_told_when_the_window_is_back_in_sight(signed, farm, monkeypatch):
    """On the main screen that notice is all that says so."""
    monkeypatch.setattr(main.AgentFarm, "TELL_S", 0.6)
    g = signed()
    app, _ = farm(g)

    async def steps(app, pilot):
        app.see(False)
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        await pilot.pause(0.8)
        assert _told(app) == []
        app.see(True)                                    # it came out of sight
        await pilot.pause(0.1)
        assert len(_told(app)) == 1
        app.see(False)                                   # and goes before it is over
        app.see(True)
        await pilot.pause(0.1)
        assert len(_told(app)) == 1, "it is still there, and not said twice"
        app.see(False)
        await pilot.pause(0.8)
        assert _told(app) == []
        app.see(True)
        await pilot.pause(0.1)
        assert len(_told(app)) == 1
        await pilot.pause(0.8)                           # seen for as long as it stays: enough
        app.see(False)
        app.see(True)
        await pilot.pause(0.1)
        assert _told(app) == []

    _run(app, steps)


def test_a_fingerprint_seen_to_out_of_sight_is_not_told_of(signed, farm, monkeypatch):
    monkeypatch.setattr(grange, "RETRY_S", 0.3)
    g = signed(tls=TlsKey())
    app, _ = farm(g, grange_tls_keys={f"127.0.0.1:{g.port}": HELD})

    async def steps(app, pilot):
        app.see(False)
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        g.server.key = TLS                               # the confirmed one is back before anyone looks
        await _until(pilot, lambda: g.statements)
        await _until(pilot, lambda: app.grange_fingerprint() is None)
        app.see(True)
        await pilot.pause(0.1)
        assert _told(app) == []

    _run(app, steps)


def test_a_grange_that_showed_another_key_and_then_went_is_said_to_be_gone(signed, farm, monkeypatch):
    monkeypatch.setattr(grange, "RETRY_S", 0.5)
    g = signed(tls=TlsKey())
    app, _ = farm(g, grange_tls_keys={f"127.0.0.1:{g.port}": HELD})

    async def steps(app, pilot):
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        g.close()
        await _until(pilot, lambda: app.grange_fingerprint() is None)
        assert app.grange_words().startswith(f"On, but no agent-grange is running on port {g.port}")

    _run(app, steps)


def _kept(app):
    """The words about the fingerprint confirmed, or None when the panel shows none."""
    box = app.screen.query_one("#grange-confirmed")
    return str(app.screen.query_one("#grange-confirmed-words").render()) if box.display else None


def test_a_fingerprint_confirmed_by_mistake_can_be_forgotten_and_nothing_more_is_sent(signed, farm, monkeypatch):
    monkeypatch.setattr(main.SettingsScreen, "SETTLE_S", 60)
    g = signed()
    app, p = farm(g)

    async def steps(app, pilot):
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        await pilot.press("s")
        await pilot.pause(0.3)
        assert _kept(app) is None
        await _press(app, pilot, "#grange-confirm")
        await _until(pilot, lambda: g.statements)
        assert _asked(app) is None
        assert _kept(app) == f"The fingerprint you confirmed for the grange on port {g.port}:\n{HELD}"
        await _press(app, pilot, "#grange-forget-confirmed")             # a double click's second one
        await pilot.pause(0.1)
        assert json.loads(p.read_text())["grange_tls_keys"] and _kept(app)
        _settled(app)
        calls = len(g.calls)
        await _press(app, pilot, "#grange-forget-confirmed")
        await _until(pilot, lambda: _asked(app) is not None)
        assert HELD in _asked(app)[0] and _asked(app)[1] == ["grange-confirm"] and _kept(app) is None
        assert json.loads(p.read_text())["grange_tls_keys"] == {} and len(g.calls) == calls
        assert app.grange_waiting_for().startswith("nothing is sent until you confirm the fingerprint")

    _run(app, steps)
    assert len(g.statements) == 1, "nor on the way out"


def test_the_fingerprint_confirmed_is_shown_and_can_be_forgotten_with_reporting_off(signed, farm):
    g = signed()
    app, p = farm(g, grange_tls_keys={f"127.0.0.1:{g.port}": HELD, "barn.local:7788": OTHER}, grange_report=False)

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.3)
        assert HELD in _kept(app)
        await _press(app, pilot, "#grange-forget-confirmed")
        await pilot.pause(0.2)
        assert _kept(app) is None and _asked(app) is None
        assert json.loads(p.read_text())["grange_tls_keys"] == {"barn.local:7788": OTHER}, "that one alone"

    _run(app, steps)
    assert g.server.over == 0


def test_the_answer_to_a_list_on_its_way_when_the_fingerprint_was_forgotten_is_no_word_on_it(signed, farm):
    held_up, go = threading.Event(), threading.Event()

    def before(n):                                       # each call's number, before it is answered
        if n == 3:
            held_up.set()
            go.wait(5)

    g = signed(before=before)
    app, _ = farm(g, grange_tls_keys={f"127.0.0.1:{g.port}": HELD})
    name = "proj-12 fix tests"
    app.collector.snapshot = lambda: [Instance(pid=101, session_id="s1", name=name, status="busy")]

    async def steps(app, pilot):
        nonlocal name
        await _until(pilot, lambda: g.statements)
        name = "proj-13 other"
        await _until(pilot, held_up.is_set)
        counted, done = [], app.grange.done
        app.grange.done = lambda reply, *rest: (counted.append(reply.kind), done(reply, *rest))
        app.grange_forget(*app.grange_confirmed())
        await pilot.pause(1.2)
        assert app.grange_fingerprint() is None, "one push is out at a time"
        go.set()                                         # it was taken: nobody could stop it any more
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        await pilot.pause(1.2)
        assert app.grange_fingerprint() is not None and len(g.calls) == 3
        assert counted == [], "the status never says that a list was accepted there"

    try:
        _run(app, steps)
    finally:
        go.set()


def test_each_grange_is_asked_about_by_itself_and_one_confirmed_stays_so(signed, farm):
    a, b = signed(), signed(tls=TlsKey())
    app, p = farm(a, grange_tls_keys={f"127.0.0.1:{a.port}": HELD})

    async def steps(app, pilot):
        await _until(pilot, lambda: a.statements)
        app.grange_goes_to("127.0.0.1", b.port)
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        assert app.grange_fingerprint() == (("127.0.0.1", b.port), b.server.key.hash, "")
        assert [len(s["agents"]) for s in a.statements] == [1, 0], "the first was told that these sessions go"
        assert b.calls == []
        app.grange_goes_to("127.0.0.1", a.port)          # back: it is not asked about again
        assert app.grange_fingerprint() is None
        await _until(pilot, lambda: len(a.statements) == 3)

    _run(app, steps)


def test_a_grange_on_another_computer_is_compared_with_what_its_user_sent(signed, farm):
    g = signed()
    app, _ = farm(g)

    async def steps(app, pilot):
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        app.grange_fingerprint = lambda: (("barn.local", 7788), HELD, "")
        await pilot.press("s")
        await pilot.pause(0.3)
        assert "the TLS key the grange's user sent you, by a way nobody on the network can change" in _asked(app)[0]
        assert "make up" not in _asked(app)[0] and "tunnel" not in _asked(app)[0]

    _run(app, steps)


@pytest.mark.parametrize("held", ["", OTHER], ids=["new", "changed"])
def test_the_panel_has_the_granges_address_as_it_is(signed, farm, held):
    """With an interface's name after an IPv6 address: on Linux wlP2 and wlp2 are two of them."""
    app, _ = farm(signed(), grange_report=False)

    async def steps(app, pilot):
        app.grange_fingerprint = lambda: (("fe80::1%wlP2p33s0", 7788), HELD, held)
        await pilot.press("s")
        await pilot.pause(0.3)
        assert _asked(app)[0].startswith("The grange at [fe80::1%wlP2p33s0]:7788 shows ")

    _run(app, steps)


def test_turned_off_nothing_is_asked_and_turned_on_again_the_grange_shows_it_afresh(signed, farm):
    g, new = signed(), TlsKey()
    app, _ = farm(g)

    async def steps(app, pilot):
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        await pilot.press("g")
        await pilot.pause(0.3)
        assert app.grange_fingerprint() is None and app.grange_words() == "Off: nothing is sent."
        g.server.key = new
        app.clear_notifications()
        await pilot.press("g")
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        assert app.grange_fingerprint()[1] == new.hash and g.calls == []
        assert [n.message for n in app._notifications] == [
            f"Reporting to agent-grange is on: asking the grange on port {g.port} for its fingerprint first.",
            "Reporting to agent-grange is on, but nothing is sent until you confirm the fingerprint that the grange "
            f"on port {g.port} shows (s for Settings)."], "it does not say that sessions are reported"

    _run(app, steps)


def test_only_the_fingerprint_on_the_screen_is_confirmed(signed, farm):
    g = signed()
    app, _ = farm(g)

    async def steps(app, pilot):
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        at, shown, _held = app.grange_fingerprint()
        app.grange_fingerprint_settled(at, OTHER, "")                    # not the one it showed
        app.grange_fingerprint_settled(("127.0.0.1", 1), shown, "")      # nor there
        assert app.settings.grange_tls_keys == {} and app.grange_fingerprint() is not None

    _run(app, steps)


def test_the_log_says_that_one_was_shown_and_confirmed_without_an_address(signed, farm):
    kept, log = [], logging.getLogger("agent_farm")

    class Keep(logging.Handler):
        def emit(self, record):
            kept.append(record.getMessage())

    g = signed()
    app, _ = farm(g, grange_host="localhost")
    keep = Keep()
    log.addHandler(keep)

    async def steps(app, pilot):
        await _until(pilot, lambda: app.grange_fingerprint() is not None)
        app.grange_fingerprint_settled(*app.grange_fingerprint())

    try:
        _run(app, steps)
    finally:
        log.removeHandler(keep)
    assert f"the grange on port {g.port} shows a fingerprint that nobody has confirmed; nothing is sent to it" in kept
    assert f"the fingerprint of the grange on port {g.port} was confirmed" in kept
