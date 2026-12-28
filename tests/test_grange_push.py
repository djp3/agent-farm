"""The push to agent-grange: which entries go, what reaches the wire, when a push is due,
what each answer means, and the switch, the g key and the login field that drive it. Made-up
names only. The HTTP tests talk to a server of their own on a free port; nothing here
reaches the grange on this Mac (conftest's grange_pushes takes the app's pushes)."""
import asyncio
import base64
import json
import logging
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import mldsa
from textual import events

import desktop
import grange
import grange_key
import linux_desktop
import mac_desktop
import main
from collector import Instance
from settings import Settings
from tls_standins import TlsServer, confirmed, serve

REAL_PUT = confirmed()              # conftest replaces the module's copies for every test
REAL_OPEN = grange.open_key
DATA = Path(__file__).parent / "data" / "grange"
ON = [{"pattern": r"^proj-\d+", "enabled": True}, {"pattern": "review", "enabled": False}]


def session(name, status="busy"):
    return SimpleNamespace(name=name, status=status)


# ---- what goes -------------------------------------------------------------------

def test_a_push_carries_the_matching_sessions_in_order_with_exactly_three_fields():
    sessions = [session("proj-12 fix tests", "waiting"), session("review the docs"),
                session("proj-7 lunch", "dead"), session("scratch", "idle")]
    agents, matched = grange.report(sessions, ON, "octo-cat")
    assert agents == [{"github_account": "octo-cat", "agent_name": "proj-12 fix tests", "state": "waiting"},
                      {"github_account": "octo-cat", "agent_name": "proj-7 lunch", "state": "dead"}]
    assert matched == 2


def test_no_pattern_that_is_on_means_an_empty_list():
    assert grange.report([session("proj-1 a")], [{"pattern": "proj", "enabled": False}], "octo-cat") == ([], 0)


def test_a_long_name_is_cut_to_256_bytes_at_a_character_boundary():
    name = "proj-1 " + "é" * 300                 # two bytes each
    [agent], _ = grange.report([session(name)], ON, "octo-cat")
    cut = agent["agent_name"].encode()
    assert len(cut) <= grange.FIELD_MAX and len(cut) >= grange.FIELD_MAX - 1
    assert name.startswith(agent["agent_name"])


def test_a_name_that_is_not_valid_text_is_made_valid_and_still_goes(server):
    name = "proj-1 caf" + b"\xe9".decode("utf-8", "surrogateescape")    # from bytes that weren't UTF-8
    agents, _ = grange.report([session(name)], ON, "octo-cat")
    assert agents[0]["agent_name"] == "proj-1 caf?"
    g = server()
    assert REAL_PUT(g.port, lead(), agents).kind == "accepted"
    assert json.loads(g.got[0][3].decode("utf-8"))["signed"]["agents"] == agents and checks(g.said())


def test_a_session_without_a_name_is_not_sent_even_when_a_pattern_matches_nothing():
    assert grange.report([session(""), session("proj-1")], [{"pattern": ".*", "enabled": True}], "o") == \
        ([{"github_account": "o", "agent_name": "proj-1", "state": "busy"}], 1)


def test_past_200_matches_the_rest_are_left_out_and_counted():
    # This contract is about the 200-entry cap, not report()'s default per-snapshot time budget.
    agents, matched = grange.report(
        [session(f"proj-{i}") for i in range(230)], ON, "octo-cat", budget=1.0,
    )
    assert len(agents) == grange.AGENTS_MAX and matched == 230
    assert agents[0]["agent_name"] == "proj-0" and agents[-1]["agent_name"] == "proj-199"


SLOW = r"(a+)+b"                    # backtracks catastrophically on a long run of a's


def test_a_slow_pattern_costs_its_time_once_per_name_not_every_snapshot(monkeypatch):
    monkeypatch.setattr(grange, "TIME_LIMIT_S", 0.05)
    rules = [{"pattern": SLOW, "enabled": True}, {"pattern": "^zebra", "enabled": True}]
    sessions = [session("a" * 40 + f"-{i}") for i in range(4)] + [session("zebra-1"), session("aab")]
    began = time.monotonic()
    agents, _ = grange.report(sessions, rules, "octo-cat", budget=10)
    assert time.monotonic() - began >= 4 * grange.TIME_LIMIT_S      # each slow name ran out once
    assert [a["agent_name"] for a in agents] == ["zebra-1", "aab"]
    began = time.monotonic()
    for _ in range(5):                                              # the next snapshots
        assert grange.report(sessions, rules, "octo-cat", budget=10)[0] == agents
    assert time.monotonic() - began < grange.TIME_LIMIT_S           # nothing ran out again
    rules[1]["pattern"] = "^aa"                                     # an edited pattern is checked anew
    assert [a["agent_name"] for a in grange.report(sessions, rules, "octo-cat")[0]] == \
        [s.name for s in sessions[:4]] + ["aab"]


def test_a_burst_of_new_names_is_checked_over_several_snapshots_instead_of_freezing(monkeypatch):
    monkeypatch.setattr(grange, "TIME_LIMIT_S", 0.05)
    rules = [{"pattern": SLOW, "enabled": True}, {"pattern": "^zebra", "enabled": True}]
    sessions = [session("a" * 40 + f"-{i}") for i in range(12)] + [session("zebra-1")]
    budget, calls, agents = 0.1, 0, None
    while agents != [{"github_account": "octo-cat", "agent_name": "zebra-1", "state": "busy"}]:
        began = time.monotonic()
        agents, _ = grange.report(sessions, rules, "octo-cat", budget=budget)
        assert time.monotonic() - began < budget + grange.TIME_LIMIT_S + 0.1   # one snapshot's share
        calls += 1
        assert calls < 20
    assert calls > 1                    # 12 slow names were more than one snapshot's share
    assert agents == grange.report(sessions, rules, "octo-cat", budget=0)[0]   # all remembered now

# ---- the owner from gh -----------------------------------------------------------------

def _hosts(tmp_path, text):
    d = tmp_path / "gh"
    d.mkdir(exist_ok=True)
    (d / "hosts.yml").write_text(text)


def test_the_owner_is_gh_s_login_on_github_com(tmp_path):
    assert grange.gh_login() == ""               # conftest's empty folder
    _hosts(tmp_path, "ghe.example.com:\n    user: someone-else\n"
                     "github.com:\n    oauth_token: not-for-us\n    git_protocol: https\n"
                     "    users:\n        octo-cat:\n    user: octo-cat\n")
    assert grange.gh_login() == "octo-cat"
    _hosts(tmp_path, 'github.com:\n  user: "octo-cat"\n')
    assert grange.gh_login() == "octo-cat"


def test_no_login_when_gh_has_none_for_github_com_or_it_is_not_a_login(tmp_path):
    _hosts(tmp_path, "ghe.example.com:\n    user: someone-else\n")
    assert grange.gh_login() == ""
    _hosts(tmp_path, "github.com:\n    user: -not-a-login-\n")
    assert grange.gh_login() == ""


def test_an_enterprise_managed_users_login_is_a_login(tmp_path):
    """Their logins are handle_shortcode: refused, their sessions were never reported."""
    for login in ("mira_acme", "mira-dev_acme", "octo-cat", "a", "a" * 39):
        assert grange.LOGIN.fullmatch(login), login
    for wrong in ("_mira", "mira_", "mira__acme", "mira-_acme", "mira acme", "mira.acme", "a" * 40, ""):
        assert not grange.LOGIN.fullmatch(wrong), wrong
    _hosts(tmp_path, "github.com:\n    user: mira_acme\n")
    assert grange.gh_login() == "mira_acme"


def test_an_enterprise_managed_users_login_is_kept_in_the_settings(tmp_path, monkeypatch):
    p = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_FARM_SETTINGS", str(p))
    p.write_text(json.dumps({"grange_owner": "mira_acme"}))
    assert Settings.load().grange_owner == "mira_acme"


# ---- the wire ------------------------------------------------------------------------

KEY = grange_key.read((DATA / "throwaway-private.pem").read_bytes(), "a made-up passphrase for the tests")
OTHER_KEY = "ml-dsa-44:" + base64.b64encode(
    mldsa.MLDSA44PrivateKey.generate().public_key().public_bytes_raw()).decode()


def lead(group="default", name="mira-barn"):
    return grange.Lead(group, name, KEY)


def checks(said: dict) -> bool:
    """Whether a statement's signature is KEY's over the text a grange builds from its fields."""
    s = said["signed"]
    text = grange_key.statement_text(s["group"], s["lead_agent"], s["key_serial"], s["statement_serial"],
                                     s["expires_at"], s["agents"])
    try:
        mldsa.MLDSA44PublicKey.from_public_bytes(base64.b64decode(KEY.public.removeprefix("ml-dsa-44:"))) \
            .verify(base64.b64decode(said["sig"]), text)
    except InvalidSignature:
        return False
    return True


class Grange:
    """A grange of our own on a free port, encrypted as from agent-grange 1.5.0, answering the
    three routes agent-farm uses and keeping what it was asked. It carries one group and
    remembers one key entry, for mira-barn; `taken` is the digest's pair for that lead agent.
    `code` and `body` answer each PUT, or `puts` does, one answer a PUT, the last repeating.
    `view` and `mesh`, when given, are (code, body) for the two GETs whatever is asked.
    `hold`, when given, is called with each PUT's statement before it is answered, and may
    wait: the PUTs are answered in the order it lets them go."""

    def __init__(self, code=204, body=b"", headers=(), *, group="default", proto=3, key_serial=1,
                 public=None, taken=None, entries=None, puts=None, view=None, mesh=None, hold=None):
        self.got, self.asked = [], []
        public = KEY.public if public is None else public
        if entries is None:
            entries = [{"signed": {"format_version": 1, "group": group, "lead_agent": "mira-barn",
                                   "key_serial": key_serial, "public_key": public}, "sig": "AAAA"}]
        puts = list(puts) if puts else [(code, body)]
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self, code, body, more=()):
                self.send_response(code)
                for k, v in more:
                    self.send_header(k, v)
                if body:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                outer.asked.append(self.path)
                url = urlsplit(self.path)
                asked = parse_qs(url.query)
                if url.path == "/v1/mesh/gossip":
                    if view is not None:
                        return self.answer(*view)
                    if asked.get("group", [group]) != [group]:
                        return self.answer(404, b'{"error": "this grange does not carry that group"}')
                    who = asked["lead_agent"][0]
                    digest = {"mira-barn": taken or [key_serial, 0]} if entries else {}
                    said = {"proto": proto, "group": {
                        "agent_name": group, "sending_grange": "barn", "granges": {"barn": [1, 2, False]},
                        "lead_agent_digest": digest,
                        "key_entries": [e for e in entries if e["signed"]["lead_agent"] == who],
                        "lead_agent_statements": []}}
                    return self.answer(200, json.dumps(said).encode())
                if url.path == "/v1/mesh":
                    if mesh is not None:
                        return self.answer(*mesh)
                    return self.answer(200, json.dumps({"proto": proto, "group": group, "groups": [group]}).encode())
                self.answer(404, b'{"error": "no such route"}')

            def do_PUT(self):
                n = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(n)
                outer.got.append((self.command, self.path, dict(self.headers), body))
                if hold is not None:
                    hold(json.loads(body))
                self.answer(*(puts.pop(0) if len(puts) > 1 else puts[0]), headers)

            def log_message(self, *args):
                pass

        self.server = TlsServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def said(self, i=-1) -> dict:
        """The statement of the i-th PUT."""
        return json.loads(self.got[i][3])

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def server():
    made = []

    def make(*args, **kwargs):
        made.append(Grange(*args, **kwargs))
        return made[-1]

    yield make
    for g in made:
        g.close()


AGENTS = [{"github_account": "octo-cat", "agent_name": "proj-12 fix tests ☕", "state": "busy"}]


def test_a_push_asks_what_the_grange_holds_then_puts_a_signed_statement(server):
    g = server(key_serial=3)
    before = int(time.time() * 1000)
    assert REAL_PUT(g.port, lead(), AGENTS) == grange.Reply(204)
    after = int(time.time() * 1000)
    assert g.asked == ["/v1/mesh/gossip?lead_agent=mira-barn&group=default"]
    [(method, path, headers, body)] = g.got
    assert (method, path) == ("PUT", "/v1/statement")
    assert int(headers["Content-Length"]) == len(body) and "Transfer-Encoding" not in headers
    assert headers["Content-Type"] == "application/json"
    said = json.loads(body)
    signed = said["signed"]
    assert {k: signed[k] for k in ("format_version", "group", "lead_agent", "key_serial", "agents")} == \
        {"format_version": 1, "group": "default", "lead_agent": "mira-barn", "key_serial": 3, "agents": AGENTS}
    assert before <= signed["statement_serial"] <= after            # the time, in milliseconds
    assert before + 300_000 <= signed["expires_at"] <= after + 300_000
    assert checks(said)


def test_the_next_push_does_not_ask_again_and_its_serial_is_higher(server):
    g, who = server(), lead()
    for _ in range(5):                                   # well inside one millisecond of each other
        assert REAL_PUT(g.port, who, AGENTS).kind == "accepted"
    assert len(g.asked) == 1
    serials = [json.loads(body)["signed"]["statement_serial"] for *_, body in g.got]
    assert serials == sorted(set(serials)) and len(serials) == 5
    assert all(checks(json.loads(body)) for *_, body in g.got)


def test_a_clock_set_back_still_gives_a_higher_serial(server, monkeypatch):
    g, who = server(), lead()
    REAL_PUT(g.port, who, AGENTS)
    first = g.said()["signed"]["statement_serial"]
    monkeypatch.setattr(grange.time, "time", lambda: 1_000_000.0)       # 1970
    assert REAL_PUT(g.port, who, AGENTS).kind == "accepted"
    assert g.said()["signed"]["statement_serial"] == first + 1


def test_the_serial_is_past_the_newest_the_grange_has_taken(server):
    """Another holder of the key, or a clock that was ahead, has left a serial in the future."""
    ahead = int(time.time() * 1000) + 10**9
    g = server(key_serial=2, taken=[2, ahead])
    assert REAL_PUT(g.port, lead(), AGENTS).kind == "accepted"
    assert g.said()["signed"]["statement_serial"] == ahead + 1
    g = server(key_serial=2, taken=[1, ahead])           # taken under a key since replaced: not counted
    assert REAL_PUT(g.port, lead(), AGENTS).kind == "accepted"
    assert g.said()["signed"]["statement_serial"] < ahead


def test_a_serial_a_grange_names_from_over_a_hundred_years_ahead_is_not_signed_past(server):
    """What a grange says it has taken is not signed, and on the way from another computer
    anyone can say it. One answer naming a serial just short of the largest there is must not
    have the lead agent sign the last serials it has: a grange that took one of those would
    take nothing later under the key."""
    who = lead()
    g = server(taken=[1, grange_key.SERIAL_MAX - 2])
    assert REAL_PUT(g.port, who, AGENTS) == grange.Reply(None, grange.AHEAD)
    assert g.got == [] and who.last_serial == 0          # nothing signed, and what it named is not kept
    assert who.key_serial is None                        # the next push begins by asking again
    honest = server()
    assert REAL_PUT(honest.port, who, AGENTS).kind == "accepted"
    assert abs(honest.said()["signed"]["statement_serial"] - time.time() * 1000) < 60_000


def test_a_refusal_that_names_a_serial_from_over_a_hundred_years_ahead_is_not_signed_past_either(server):
    forged = refusal("not_newer", key_serial_taken=1, statement_serial_taken=grange_key.SERIAL_MAX - 2)
    g = server(puts=[(409, forged), (204, b"")])
    who = lead()
    who.key_serial = 1                                   # known from before: nothing to ask
    assert REAL_PUT(g.port, who, AGENTS) == grange.Reply(None, grange.AHEAD)
    assert len(g.got) == 1                               # the one it refused: no second, signed past it
    assert who.last_serial == g.said()["signed"]["statement_serial"]
    assert REAL_PUT(g.port, who, AGENTS).kind == "accepted"     # and the next push goes as any other
    assert abs(g.said()["signed"]["statement_serial"] - time.time() * 1000) < 60_000


def test_a_serial_a_century_ahead_is_still_signed_past_as_a_clock_that_was_wrong_leaves_one(server):
    ahead = int(time.time() * 1000) + grange.AHEAD_MAX_MS - 60_000
    g = server(taken=[1, ahead])
    assert REAL_PUT(g.port, lead(), AGENTS).kind == "accepted"
    assert g.said()["signed"]["statement_serial"] == ahead + 1
    assert grange.AHEAD_MAX_MS * 1000 < grange_key.SERIAL_MAX        # and the serials are nowhere near used up


def test_the_status_of_a_serial_too_far_ahead_does_not_send_you_to_the_grange_s_port():
    r = grange.Reporter()
    r.next_push(A, T)
    r.done(grange.Reply(None, grange.AHEAD), T, 7788)
    assert r.words(True, "", 7788, T, "barn.local") == (
        "On, but the push to barn.local:7788 failed (the grange names a serial over 100 years ahead of "
        "this computer's clock, and nothing is signed past that). Trying again every 20 s.")


def test_an_empty_list_is_a_statement_too_and_stands_as_long_as_it_is_given(server):
    g = server()
    before = int(time.time() * 1000)
    assert REAL_PUT(g.port, lead(), [], 30.0).kind == "accepted"
    signed = g.said()["signed"]
    assert signed["agents"] == [] and checks(g.said())
    assert before + 30_000 <= signed["expires_at"] <= int(time.time() * 1000) + 30_000


def test_a_key_file_that_is_not_the_key_the_grange_remembers_signs_nothing(server):
    g = server(key_serial=4, public=OTHER_KEY)
    reply = REAL_PUT(g.port, lead(), AGENTS)
    assert reply.kind == "other key" and g.got == []
    assert reply.problem == "another key for mira-barn in the group default (key serial 4)"


def test_a_grange_that_remembers_no_key_for_the_lead_agent_is_sent_nothing(server):
    for g in (server(entries=[]),
              server(entries=[{"signed": {"lead_agent": "hay-loft", "key_serial": 1, "public_key": KEY.public}}])):
        reply = REAL_PUT(g.port, lead(), AGENTS)
        assert reply.kind == "no key" and g.got == []
        assert reply.problem == "no key for mira-barn in the group default"


def test_a_grange_that_does_not_carry_the_group_is_told_apart_by_what_it_does_carry(server):
    g = server(group="default")
    reply = REAL_PUT(g.port, lead(group="staging"), AGENTS)
    assert reply.kind == "no group" and g.got == []
    assert reply.problem == "the group 'staging' (it carries 'default')"
    assert g.asked == ["/v1/mesh/gossip?lead_agent=mira-barn&group=staging", "/v1/mesh"]
    several = server(view=(404, b'{"error": "not carried"}'), mesh=(400, b'{"error": "which group?"}'))
    reply = REAL_PUT(several.port, lead(group="staging"), AGENTS)
    assert reply.kind == "no group" and reply.problem == "the group 'staging'"


def test_a_group_name_from_a_grange_is_shown_only_when_it_is_one(server):
    g = server(view=(404, b"{}"), mesh=(200, json.dumps({"proto": 3, "group": "x\n\x1b[31mred"}).encode()))
    reply = REAL_PUT(g.port, lead(group="staging"), AGENTS)
    assert reply.kind == "no group" and reply.problem == "the group 'staging' (it carries '?')"


@pytest.mark.parametrize("how", [
    dict(view=(400, b'{"error": "grange is required"}'), mesh=(200, b'{"proto": 2, "group": "default"}')),
    dict(view=(404, b'{"error": "no such route"}'), mesh=(404, b'{"error": "no such route"}')),
    dict(view=(200, b'{"proto": 2, "group": "default", "granges": {}}')),
    dict(view=(200, b'{"proto": 3, "group": "default"}')),             # the group as a name: before 1.2.0
    dict(proto=2),
    dict(code=404, body=b'{"error": "no such route"}'),                 # a view like 1.2.0's, and no route
])
def test_a_grange_from_before_1_2_0_is_too_old(server, how):
    g = server(**how)
    assert REAL_PUT(g.port, lead(), AGENTS).kind == "too old"


@pytest.mark.parametrize("code,error", [(409, "the statement has key serial 1 and statement serial 5, and "
                                               "this grange has taken key serial 1 and statement serial 9"),
                                        (403, "the signature does not check against the key of mira-barn")])
def test_after_a_refusal_about_the_key_or_the_serials_the_next_push_asks_again(server, code, error):
    g = server(puts=[(code, json.dumps({"error": error}).encode()), (204, b"")])
    who = lead()
    reply = REAL_PUT(g.port, who, AGENTS)
    assert reply == grange.Reply(code, error) and reply.kind == "refused"
    assert REAL_PUT(g.port, who, AGENTS).kind == "accepted"
    assert len(g.asked) == 2 and len(g.got) == 2
    assert g.said(1)["signed"]["statement_serial"] > g.said(0)["signed"]["statement_serial"]


@pytest.mark.parametrize("code,error", [(400, "agents: not a list"), (413, "the body is over 1048576 bytes")])
def test_a_refusal_says_what_the_grange_said(server, code, error):
    g = server(code, json.dumps({"error": error}).encode())
    who = lead()
    reply = REAL_PUT(g.port, who, [])
    assert reply == grange.Reply(code, error) and reply.kind == "refused"
    REAL_PUT(g.port, who, [])
    assert len(g.asked) == 1                             # nothing about the key was refused


def test_an_out_of_date_grange_is_a_reply_to_wait_out(server):
    body = json.dumps({"error": "image out of date", "fix": "make update", "details": ["x"]}).encode()
    g = server(view=(503, body))
    reply = REAL_PUT(g.port, lead(), [])
    assert reply.code == 503 and reply.kind == "out of date" and g.got == []
    g = server(503, body, headers=[("Retry-After", "60"), ("Connection", "close")])      # between the two
    reply = REAL_PUT(g.port, lead(), [])
    assert reply.code == 503 and reply.kind == "out of date"


@pytest.mark.parametrize("view", [
    b"junk", b"[]", b'"proto"', b'{"proto": true, "group": {}}', b'{"proto": 3, "group": {"key_entries": "x"}}',
    b'{"proto": 3, "group": {"key_entries": [7, null, {"signed": 3}, {"signed": {"lead_agent": "mira-barn"}}]}}',
])
def test_an_answer_that_is_not_what_a_grange_says_is_a_reply_never_an_error(server, view):
    g = server(view=(200, view))
    reply = REAL_PUT(g.port, lead(), AGENTS)
    assert reply.kind in ("no answer", "too old", "no key") and g.got == []
    if reply.kind == "no answer":                        # not JSON, or not an object
        assert reply == grange.Reply(None, "an answer that is not a grange's")


@pytest.mark.parametrize("serial", [True, "1", 0, -1, 1.0, 1 << 53, None])
def test_a_key_entry_with_a_serial_that_is_not_one_is_no_key(server, serial):
    g = server(entries=[{"signed": {"lead_agent": "mira-barn", "key_serial": serial, "public_key": KEY.public}}])
    assert REAL_PUT(g.port, lead(), AGENTS).kind == "no key" and g.got == []


def test_a_digest_that_is_not_a_pair_of_serials_counts_for_nothing(server):
    for taken in ([1], [1, "9"], [1, -5], [1, True], "x", [1, 2, 3], [1, 1 << 60]):
        g = server(taken=taken)
        assert REAL_PUT(g.port, lead(), AGENTS).kind == "accepted"
        assert g.said()["signed"]["statement_serial"] <= int(time.time() * 1000)


def test_an_answer_too_long_to_be_what_a_grange_holds_is_not_read_through(server, monkeypatch):
    monkeypatch.setattr(grange, "VIEW_MAX", 2000)
    g = server(view=(200, json.dumps({"proto": 3, "group": {"key_entries": []}}).encode() + b" " * 4000))
    reply = REAL_PUT(g.port, lead(), AGENTS)
    assert reply == grange.Reply(None, "an answer that is not a grange's") and g.got == []
    assert g.asked == ["/v1/mesh/gossip?lead_agent=mira-barn&group=default"]


# ---- why a grange refused, as it says it (agent-grange's R5.42) ---------------------------

def refusal(reason, error="words for a person", **fields) -> bytes:
    return json.dumps({"error": error, "refusal_reason": reason, **fields}).encode()


def test_a_grange_that_has_taken_a_later_statement_says_which_and_the_next_is_signed_past_it_at_once(server):
    ahead = int(time.time() * 1000) + 10**9
    g = server(puts=[(409, refusal("not_newer", key_serial_taken=1, statement_serial_taken=ahead)), (204, b"")])
    who = lead()
    who.key_serial = 1                                   # known from before: nothing to ask
    assert REAL_PUT(g.port, who, AGENTS) == grange.Reply(204)
    assert g.asked == [] and len(g.got) == 2             # put right without a look, and without a refusal shown
    assert g.said(1)["signed"]["statement_serial"] == ahead + 1 and checks(g.said(1))
    assert who.last_serial == ahead + 1 and who.key_serial == 1


def test_a_statement_still_not_newer_the_second_time_is_a_refusal_in_the_grange_s_words(server):
    ahead = int(time.time() * 1000) + 10**9
    said = refusal("not_newer", "the newest this grange has taken has 1 and more", key_serial_taken=1,
                   statement_serial_taken=ahead)
    g = server(409, said)
    who = lead()
    who.key_serial = 1
    reply = REAL_PUT(g.port, who, AGENTS)
    assert reply == grange.Reply(409, "the newest this grange has taken has 1 and more", reason="not_newer")
    assert reply.kind == "refused"
    assert len(g.got) == 2 and who.last_serial > ahead   # tried twice, no more, and the next is past it


def test_a_later_statement_under_a_newer_key_means_the_key_was_replaced(server):
    g = server(key_serial=2, public=OTHER_KEY,
               puts=[(409, refusal("not_newer", key_serial_taken=2, statement_serial_taken=5))])
    who = lead()
    who.key_serial = 1
    reply = REAL_PUT(g.port, who, AGENTS)
    assert reply.kind == "other key" and "(key serial 2)" in reply.problem
    assert len(g.got) == 1 and len(g.asked) == 1         # asked what it holds; signed nothing more


def test_a_grange_that_names_another_key_serial_is_asked_what_it_holds_and_signed_for_by_that(server):
    """The same key under another serial: the statement names the serial the grange remembers."""
    g = server(key_serial=2, puts=[(409, refusal("key_serial_mismatch", key_serial_remembered=2)), (204, b"")])
    who = lead()
    who.key_serial = 1
    assert REAL_PUT(g.port, who, AGENTS) == grange.Reply(204)
    assert [json.loads(body)["signed"]["key_serial"] for *_, body in g.got] == [1, 2]
    assert who.key_serial == 2 and len(g.asked) == 1


@pytest.mark.parametrize("reason,how,kind", [
    ("signature_invalid", dict(public=OTHER_KEY), "other key"),
    ("key_serial_mismatch", dict(public=OTHER_KEY, key_serial=7), "other key"),
    ("no_key_entry", dict(entries=[]), "no key"),
    ("signature_invalid", dict(entries=[]), "no key"),
])
def test_a_refusal_about_the_key_is_settled_by_what_the_grange_holds(server, reason, how, kind):
    g = server(puts=[(403 if reason == "signature_invalid" else 409, refusal(reason, key_serial_remembered=7))], **how)
    who = lead()
    who.key_serial = 1
    reply = REAL_PUT(g.port, who, AGENTS)
    assert reply.kind == kind and len(g.got) == 1 and len(g.asked) == 1
    assert who.key_serial is None


def test_a_signature_refused_though_the_grange_holds_this_key_is_shown_in_its_words_not_tried_for_ever(server):
    g = server(403, refusal("signature_invalid", "the signature does not check against the key of mira-barn"))
    who = lead()
    reply = REAL_PUT(g.port, who, AGENTS)
    assert reply == grange.Reply(403, "the signature does not check against the key of mira-barn",
                                 reason="signature_invalid")
    assert len(g.got) == 2 and len(g.asked) == 2 and who.key_serial is None


def test_a_group_the_grange_does_not_carry_is_named_with_those_it_does(server):
    g = server(409, refusal("group_not_carried", groups=["default", "staging"]))
    who = lead(group="barn")
    who.key_serial = 1
    reply = REAL_PUT(g.port, who, AGENTS)
    assert reply.kind == "no group" and reply.problem == "the group 'barn' (it carries 'default' and 'staging')"
    assert len(g.got) == 1 and g.asked == []
    for groups, said in [(["default"], " (it carries 'default')"), ([], ""), ("default", ""), (None, ""),
                         (["a", "b", "c"], " (it carries 'a', 'b' and 'c')"),
                         (list("abcdefg"), " (it carries 'a', 'b', 'c', 'd' and 3 more)"),
                         (["ok", "x\n\x1b[31m", 7], " (it carries 'ok' and '?')")]:
        assert grange._carried({"groups": groups}) == said


def test_the_view_of_a_group_not_carried_says_so_itself_and_nothing_more_is_asked(server):
    g = server(view=(404, refusal("group_not_carried", groups=["default"])))
    reply = REAL_PUT(g.port, lead(group="staging"), AGENTS)
    assert reply.kind == "no group" and reply.problem == "the group 'staging' (it carries 'default')"
    assert g.asked == ["/v1/mesh/gossip?lead_agent=mira-barn&group=staging"] and g.got == []


def test_a_grange_that_has_the_group_without_its_super_users_key_takes_nothing_and_says_so(server):
    words = "the group 'default' with its super user's key, so it takes nothing in that group"
    view = {"proto": 3, "group": {"name": "default", "group_superuser_public_key_hash": None, "key_entries": []}}
    g = server(view=(200, json.dumps(view).encode()))
    reply = REAL_PUT(g.port, lead(), AGENTS)
    assert reply.kind == "no group" and reply.problem == words and g.got == []
    g = server(409, refusal("group_without_superuser_key"))
    who = lead()
    who.key_serial = 1
    reply = REAL_PUT(g.port, who, AGENTS)
    assert reply.kind == "no group" and reply.problem == words and len(g.got) == 1


@pytest.mark.parametrize("reason,apart_ms,said", [
    ("expired", 12 * 60_000 + 400, "refuses the list as already expired: its clock is 12 min ahead of this computer's"),
    ("expired", 3_725_000, "refuses the list as already expired: its clock is 1 h 2 min ahead of this computer's"),
    ("expires_too_far_ahead", -(3 * 86_400_000 + 4 * 3_600_000 + 9_000),
     "refuses the list as expiring too far ahead: its clock is 3 d 4 h behind this computer's"),
    ("expired", None, "refuses the list as already expired: its clock and this computer's differ"),
    ("expired", "soon", "refuses the list as already expired: its clock and this computer's differ"),
])
def test_a_statement_refused_for_its_time_says_how_far_apart_the_two_clocks_are(server, monkeypatch, reason,
                                                                               apart_ms, said):
    at = 1_800_000_000.0
    monkeypatch.setattr(grange.time, "time", lambda: at)
    clock = int(at * 1000) + apart_ms if isinstance(apart_ms, int) else apart_ms
    g = server(409, refusal(reason, expires_at=int(at * 1000) + 300_000, grange_clock=clock))
    who = lead()
    who.key_serial = 1
    reply = REAL_PUT(g.port, who, AGENTS)
    assert reply.kind == "clock" and reply.problem == said
    assert len(g.got) == 1 and g.asked == [] and who.key_serial == 1    # nothing about the key to ask


@pytest.mark.parametrize("seconds,said", [(0, "0 s"), (40.4, "40 s"), (60, "1 min"), (61, "1 min 1 s"),
                                          (3600, "1 h"), (3725, "1 h 2 min"), (86400, "1 d"), (90000, "1 d 1 h"),
                                          (10 * 86400 + 59, "10 d")])
def test_a_length_of_time_in_its_two_largest_units(seconds, said):
    assert grange._span(seconds) == said


def test_a_reason_not_known_here_is_shown_by_its_words(server):
    g = server(409, refusal("quota_of_the_moon", "the moon is full"))
    who = lead()
    reply = REAL_PUT(g.port, who, AGENTS)
    assert reply == grange.Reply(409, "the moon is full", reason="quota_of_the_moon") and reply.kind == "refused"
    assert len(g.got) == 1 and who.key_serial is None    # and the next push asks what the grange holds
    for code, reason in ((400, "malformed"), (413, "body_too_large")):
        g = server(code, refusal(reason, "as the grange worded it"))
        who = lead()
        assert REAL_PUT(g.port, who, AGENTS) == grange.Reply(code, "as the grange worded it", reason=reason)
        assert who.key_serial == 1                       # nothing about the key was refused


@pytest.mark.parametrize("fields", [
    dict(reason="not_newer"), dict(reason="not_newer", key_serial_taken="1", statement_serial_taken=5),
    dict(reason="not_newer", key_serial_taken=1, statement_serial_taken=-5),
    dict(reason="not_newer", key_serial_taken=1, statement_serial_taken=True),
    dict(reason="not_newer", key_serial_taken=1, statement_serial_taken=1 << 60),
    dict(reason="key_serial_mismatch", key_serial_remembered="x"), dict(reason="group_not_carried", groups=7),
    dict(reason=7), dict(reason=["not_newer"]), dict(reason=None),
])
def test_a_refusal_whose_fields_are_not_what_they_should_be_is_an_answer_never_an_error(server, fields):
    g = server(409, refusal(fields.pop("reason"), **fields))
    who = lead()
    who.key_serial = 1
    reply = REAL_PUT(g.port, who, AGENTS)
    assert reply.kind in grange.KINDS and reply.kind != "accepted" and 1 <= len(g.got) <= 2
    assert who.last_serial <= int(time.time() * 1000) + 5


def test_on_the_way_out_asking_the_grange_again_gets_only_the_time_it_is_given_too(monkeypatch):
    who = lead()                                         # the key serial is not known: it asks first
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        began = time.monotonic()
        reply = REAL_PUT(s.getsockname()[1], who, [], grange.FAREWELL_S, 0.2)
        took = time.monotonic() - began
    assert reply.kind == "no answer" and "0.2" in reply.problem and took < 1.0


def test_after_the_statement_on_the_way_out_nothing_is_signed_as_that_lead_agent(server):
    g = server()
    who = lead()
    assert REAL_PUT(g.port, who, AGENTS).kind == "accepted"
    assert REAL_PUT(g.port, who, [], grange.FAREWELL_S, grange.QUIT_LIMIT_S, last=True).kind == "accepted"
    reply = REAL_PUT(g.port, who, AGENTS)
    assert reply == grange.Reply(None, grange.LEFT) and reply.kind == "no answer"
    assert len(g.got) == 2 and g.said()["signed"]["agents"] == []       # the empty one stands
    # The last statement may be signed again, for a grange that has taken a later one.
    late = server(puts=[(409, refusal("not_newer", key_serial_taken=1, statement_serial_taken=who.last_serial + 5)),
                        (204, b"")])
    assert REAL_PUT(late.port, who, [], grange.FAREWELL_S, grange.QUIT_LIMIT_S, last=True).kind == "accepted"
    assert late.said()["signed"]["statement_serial"] == who.last_serial > late.said(0)["signed"]["statement_serial"]


def test_a_push_the_statement_on_the_way_out_overtakes_is_not_signed_again_past_it(server):
    """agent-farm quits while a push is out, and the grange takes the empty statement first.
    It refuses the push as not newer and says which serial it took; at any other time the
    push is signed again past that one, at once. Here that would put the sessions back on
    the boards for five minutes after agent-farm quit."""
    arrived, gone = threading.Event(), threading.Event()

    def hold(said):
        if said["signed"]["agents"]:                     # the push: kept until the last statement is taken
            arrived.set()
            gone.wait(5)

    ahead = int(time.time() * 1000) + 10**6
    g = server(puts=[(204, b""), (409, refusal("not_newer", key_serial_taken=1, statement_serial_taken=ahead))],
               hold=hold)
    who, replies = lead(), []
    who.key_serial = 1
    out = threading.Thread(target=lambda: replies.append(REAL_PUT(g.port, who, AGENTS)))
    out.start()
    assert arrived.wait(5)
    assert REAL_PUT(g.port, who, [], grange.FAREWELL_S, grange.QUIT_LIMIT_S, last=True).kind == "accepted"
    gone.set()
    out.join(5)
    assert [json.loads(put[3])["signed"]["agents"] for put in g.got] == [AGENTS, []]    # and no third
    assert g.said(1)["signed"]["statement_serial"] > g.said(0)["signed"]["statement_serial"]
    assert replies == [grange.Reply(None, grange.LEFT)]


def test_two_threads_signing_as_one_lead_agent_never_sign_the_same_serial(server, monkeypatch):
    """The push's worker and the thread that draws, at the same millisecond."""
    monkeypatch.setattr(grange.time, "time", lambda: T)
    g = server()
    who = lead()
    who.key_serial = 1
    threads = [threading.Thread(target=lambda: [REAL_PUT(g.port, who, AGENTS) for _ in range(8)]) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    serials = sorted(json.loads(put[3])["signed"]["statement_serial"] for put in g.got)
    assert serials == list(range(int(T * 1000), int(T * 1000) + 32))


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_no_grange_running_is_a_reply_not_an_error():
    reply = REAL_PUT(_free_port(), lead(), [])
    assert reply == grange.Reply(None, "not running") and reply.kind == "not running"


def test_a_grange_that_never_answers_is_given_up_on(monkeypatch):
    monkeypatch.setattr(grange, "TIMEOUT_S", 0.3)
    with socket.socket() as s:                   # accepts the connection, never answers
        s.bind(("127.0.0.1", 0))
        s.listen()
        reply = REAL_PUT(s.getsockname()[1], lead(), [])
    assert reply.code is None and reply.kind == "no answer" and "0.3" in reply.problem


def test_the_statement_on_the_way_out_gets_only_the_time_it_is_given(monkeypatch):
    """Quitting waits on the grange no longer than QUIT_LIMIT_S; the key's serial is known by
    then, so there is nothing to ask first."""
    who = lead()
    who.key_serial = 1
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        began = time.monotonic()
        reply = REAL_PUT(s.getsockname()[1], who, [], grange.FAREWELL_S, 0.2)
        took = time.monotonic() - began
    assert reply.kind == "no answer" and "0.2" in reply.problem and took < 1.0


# ---- when -----------------------------------------------------------------------------

A = [{"github_account": "o", "agent_name": "proj-1", "state": "busy"},
     {"github_account": "o", "agent_name": "proj-2", "state": "idle"}]
T = 1_800_000_000.0                 # the clock's time: a statement expires by the clock


def test_a_grange_that_answers_a_byte_at_a_time_is_given_up_on_in_the_time_for_one_push(monkeypatch):
    monkeypatch.setattr(grange, "TIMEOUT_S", 0.3)
    srv = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def drip():
        c, _ = srv.accept()
        try:
            over = serve(c)
            over.makefile().readline()
            for ch in b"HTTP/1.1 204 No Content\r\nX-Slow: " + b"a" * 50 + b"\r\n\r\n":
                if stop.wait(0.05):     # each byte well inside the timeout for one wait
                    break
                over.sendall(bytes([ch]))
        except OSError:
            pass                        # the push hung up on it
        c.close()

    t = threading.Thread(target=drip, daemon=True)
    t.start()
    began = time.monotonic()
    reply = REAL_PUT(srv.getsockname()[1], lead(), [])
    took = time.monotonic() - began
    stop.set()
    t.join(5)
    srv.close()
    assert reply == grange.Reply(None, "no answer in 0.3 s")
    assert took < 1.0                   # the whole answer would take over 3 s


def test_a_push_goes_on_a_change_and_before_the_statement_expires_but_not_for_a_new_order():
    r = grange.Reporter()
    assert r.next_push(A, T) == A
    r.done(grange.Reply(204), T + 0.1, 7788)
    assert r.next_push(A, T + 1) is None
    assert r.next_push(list(reversed(A)), T + 2) is None            # a grange holds it to be the same list
    changed = [A[0], dict(A[1], state="waiting")]
    assert r.next_push(changed, T + 3) == changed
    r.done(grange.Reply(204), T + 3.1, 7788)
    assert r.next_push(changed, T + 3 + grange.RESIGN_S - 0.5) is None
    assert r.next_push(changed, T + 3 + grange.RESIGN_S) == changed  # signed again, a third of its life on
    assert grange.RESIGN_S * 3 <= grange.LIFETIME_S                  # R4.20: room for it to cross the mesh


def test_one_push_is_out_at_a_time_and_the_latest_list_follows_it():
    r = grange.Reporter()
    r.next_push(A, T)
    assert r.next_push(A[:1], T + 1) is None                         # the first is still out
    r.done(grange.Reply(204), T + 1.5, 7788)
    assert r.next_push(A[:1], T + 2) == A[:1]


@pytest.mark.parametrize("reply", [grange.Reply(None, "not running"), grange.Reply(409, "not newer"),
                                   grange.Reply(200, found="no key"), grange.Reply(503)])
def test_a_statement_the_grange_did_not_take_is_tried_again_sooner_but_not_every_second(reply):
    r = grange.Reporter()
    r.next_push(A, T)
    r.done(reply, T, 7788)
    assert all(r.next_push(A, T + t) is None for t in range(1, int(grange.RETRY_S)))
    assert r.next_push(A, T + grange.RETRY_S) == A
    assert grange.RETRY_S < grange.RESIGN_S


@pytest.mark.parametrize("reply", [grange.Reply(None, "not running"), grange.Reply(409, "not newer"),
                                   grange.Reply(200, found="no key"), grange.Reply(200, found="other key"),
                                   grange.Reply(404, found="too old"), grange.Reply(503)])
def test_a_list_that_keeps_changing_goes_no_sooner_to_a_grange_that_did_not_take_the_last(reply):
    """Sessions change state all the time. A grange that takes nothing is tried every RETRY_S,
    as the status says, not on every change."""
    r = grange.Reporter()
    lists = [[dict(A[0], state=state)] for state in ("busy", "waiting")]
    assert r.next_push(lists[0], T) == lists[0]
    r.done(reply, T, 7788)
    assert all(r.next_push(lists[t % 2], T + t) is None for t in range(1, int(grange.RETRY_S)))
    assert r.next_push(lists[1], T + grange.RETRY_S) == lists[1]
    r.done(grange.Reply(204), T + grange.RETRY_S, 7788)
    assert r.next_push(lists[0], T + grange.RETRY_S + 1) == lists[0]    # taken: a change goes at once again


def test_a_grange_with_no_key_for_the_lead_agent_is_asked_on_schedule_however_the_list_changes(server):
    g = server(entries=[])
    r, who = grange.Reporter(), lead()
    for t in range(60):                                  # a minute of snapshots, a change in each
        push = r.next_push([dict(AGENTS[0], state="busy" if t % 2 else "waiting")], T + t)
        if push is not None:
            reply = REAL_PUT(g.port, who, push)
            assert reply.kind == "no key"
            r.done(reply, T + t, g.port)
    assert len(g.asked) == 3 and g.got == []             # at 0, 20 and 40 s; it was once 60 times


@pytest.mark.parametrize("miss", [grange.Reply(None, "no answer in 5 s"), grange.Reply(None, "not running"),
                                  grange.Reply(409, "not newer"), grange.Reply(503)])
def test_a_grange_that_took_a_statement_and_not_the_next_gets_a_changed_list_once_more_at_once(miss):
    """The statement it took still stands there, with the list as it was. One answer that did
    not come (a slow moment, a restart) must not keep a change from the boards for RETRY_S.
    A second miss running puts it on the schedule."""
    r = grange.Reporter()
    lists = [[dict(A[0], state=state)] for state in ("busy", "waiting")]
    assert r.next_push(lists[0], T) == lists[0]
    r.done(grange.Reply(204), T, 7788)
    again = T + grange.RESIGN_S
    assert r.next_push(lists[0], again) == lists[0]      # signed again, and this one is not taken
    r.done(miss, again + 5, 7788)
    assert r.next_push(lists[0], again + 6) is None      # the same list waits for the schedule
    assert r.next_push(lists[1], again + 7) == lists[1]  # a changed one goes at once, the once
    r.done(miss, again + 8, 7788)
    assert all(r.next_push(lists[t % 2], again + 7 + t) is None for t in range(1, int(grange.RETRY_S)))
    assert r.next_push(lists[0], again + 7 + grange.RETRY_S) == lists[0]


def test_one_statement_not_taken_costs_the_boards_a_second_and_a_grange_gone_for_good_one_more_try(server):
    def minute(g):                                       # a minute of snapshots, a change in each
        r, who = grange.Reporter(), lead()
        for t in range(60):
            push = r.next_push([dict(AGENTS[0], state="busy" if t % 2 else "waiting")], T + t)
            if push is not None:
                r.done(REAL_PUT(g.port, who, push), T + t, g.port)
        return len(g.got)

    assert minute(server(puts=[(204, b""), (503, b""), (204, b"")])) == 60   # the second not taken: none is late
    assert minute(server(puts=[(204, b""), (503, b"")])) == 5                # at 0, 1 and 2 s, then at 22 and 42 s


def test_turning_reporting_on_again_tries_at_once_whatever_the_last_answer_was():
    r = grange.Reporter()
    assert r.next_push(A, T) == A
    r.done(grange.Reply(200, found="no key"), T, 7788)
    assert r.next_push(None, T + 1) == []                # off: the empty list, as ever
    r.done(grange.Reply(200, found="no key"), T + 1, 7788)
    assert r.next_push(None, T + 2) is None
    assert r.next_push(A, T + 3) == A                    # on again: not held off by answers from before


def test_after_the_computer_slept_or_its_clock_moved_the_statement_is_signed_at_once():
    """The time is the clock's, which goes on through sleep: a statement that expired while
    the lid was shut is signed again on the first snapshot after. And a clock set back makes
    the last push look as if it were in the future, which must not hold the next one off."""
    r = grange.Reporter()
    r.next_push(A, T)
    r.done(grange.Reply(204), T, 7788)
    assert r.next_push(A, T + 3600) == A
    r.done(grange.Reply(204), T + 3600, 7788)
    assert r.next_push(A, T - 86400) == A


def test_turning_it_off_sends_one_empty_list_then_nothing():
    r = grange.Reporter()
    assert r.next_push(None, T) is None                              # never on: nothing to clear
    r.next_push(A, T + 1)
    r.done(grange.Reply(204), T + 1, 7788)
    assert r.next_push(None, T + 2) == []
    r.done(grange.Reply(204), T + 2, 7788)
    assert r.next_push(None, T + 3) is None and r.next_push(None, T + 300) is None
    assert r.next_push(A, T + 301) == A and r.reply is None          # on again: a fresh start


def test_an_empty_list_while_on_is_pushed_and_then_needs_no_clearing():
    r = grange.Reporter()
    assert r.next_push([], T) == []
    r.done(grange.Reply(204), T, 7788)
    assert r.next_push(None, T + 1) is None


def test_the_status_says_what_happened(monkeypatch):
    r = grange.Reporter()
    assert r.words(False, "", 7788, T) == "Off: nothing is sent."
    assert r.words(True, grange.not_ready("", "mira-barn"), 7788, T) == \
        "On, but nothing is sent until there is a GitHub login to send as the owner."
    r.next_push(A, T, matched=2)
    assert r.words(True, "", 7788, T) == "On: sending to port 7788…"
    r.done(grange.Reply(204), T + 10, 7788)
    assert r.words(True, "", 7788, T + 10.5) == "On: 2 sessions signed and sent to port 7788, accepted just now."
    assert "accepted 5 s ago" in r.words(True, "", 7788, T + 15)
    r.next_push(A[:1], T + 16, matched=1)                # on its way: the words still describe the
    assert r.words(True, "", 7788, T + 16) == "On: 2 sessions signed and sent to port 7788, accepted 6 s ago."
    r.done(grange.Reply(204), T + 16.5, 7788)            # last answer, until this one's comes
    assert r.words(True, "", 7788, T + 17) == "On: 1 session signed and sent to port 7788, accepted just now."
    assert "accepted just now" in r.words(True, "", 7788, T - 500)      # the clock set back: never "-483 s ago"
    for reply, said in [
            (grange.Reply(None, "not running"), "no agent-grange is running on port 7788"),
            (grange.Reply(503, "image out of date"), "make update"),
            (grange.Reply(400, "agents: not a list"), "refused the statement (400: agents: not a list)"),
            (grange.Reply(None, "no answer in 3 s"), "push to port 7788 failed (no answer in 3 s)"),
            (grange.Reply(404, found="too old"), "the grange on port 7788 is older than agent-grange 1.5.0"),
            (grange.Reply(404, "the group 'staging' (it carries 'default')", found="no group"),
             "the grange on port 7788 does not carry the group 'staging' (it carries 'default')."),
            (grange.Reply(200, "no key for mira-barn in the group default", found="no key"),
             "the grange on port 7788 remembers no key for mira-barn in the group default. Your group's super "
             "user sends it (make new-key or make reload-key in agent-grange)."),
            (grange.Reply(200, "another key for mira-barn in the group default (key serial 2)", found="other key"),
             "remembers another key for mira-barn in the group default (key serial 2), and not the key in "
             "this key file."),
            (grange.Reply(409, "refuses the list as already expired: its clock is 12 min ahead of this computer's",
                          found="clock"),
             "the grange on port 7788 refuses the list as already expired: its clock is 12 min ahead of this "
             "computer's.")]:
        r.done(reply, T + 20, 7788)
        words = r.words(True, "", 7788, T + 21)
        assert said in words and words.startswith("On, but ") and words.endswith("Trying again every 20 s.")
        assert reply.kind in grange.KINDS
    r.out = False
    r.next_push([dict(A[0], agent_name=f"proj-{i}") for i in range(200)], T + 100, matched=230)
    r.done(grange.Reply(204), T + 100, 7788)
    assert "30 more match, past the grange's limit of 200" in r.words(True, "", 7788, T + 100)


def test_what_is_still_missing_before_anything_can_be_signed(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / "agent-grange-keys" / "default" / "mira-barn" / "mira-barn-private.pem"
    assert "GitHub login" in grange.not_ready("", "", path)
    assert "lead agent id" in grange.not_ready("octo-cat", "", path)
    assert grange.not_ready("octo-cat", "mira-barn", path) == ""
    where = "~/agent-grange-keys/default/mira-barn/mira-barn-private.pem"       # the home folder as ~
    for kind, words, said in [("missing", "there is no such file", f"there is no key file at {where}."),
                              ("locked", "it needs its passphrase", f"the key file {where} needs its passphrase."),
                              ("wrong passphrase", "that is not its passphrase",
                               f"the passphrase given for the key file {where} does not open it."),
                              ("not a key", "it is not an ML-DSA-44 key",
                               f"the key file {where} cannot be used: it is not an ML-DSA-44 key."),
                              ("unreadable", "Permission denied",
                               f"the key file {where} cannot be used: Permission denied."),
                              ("unsupported", grange_key.NO_ML_DSA,
                               "this copy of agent-farm cannot sign: its cryptography library has no "
                               "ML-DSA-44, which takes OpenSSL 3.5 or later.")]:
        assert said in grange.not_ready("octo-cat", "mira-barn", path, grange_key.KeyProblem(kind, words))
    elsewhere = grange.not_ready("octo-cat", "mira-barn", Path("/keys/barn.pem"), grange_key.KeyProblem("locked", "x"))
    assert elsewhere == "the key file /keys/barn.pem needs its passphrase."


def test_the_log_notes_each_change_of_answer_once_and_never_a_session_or_who_signs(caplog):
    r = grange.Reporter()
    secret = "proj-9 the-secret-plan"
    replies = [grange.Reply(None, "not running")] * 3 + [grange.Reply(204)] * 2 + [
        grange.Reply(200, "no key for mira-barn in the group default", found="no key"),
        grange.Reply(200, "another key for mira-barn in the group default (key serial 2)", found="other key"),
        grange.Reply(404, "the group 'staging' (it carries 'default')", found="no group"),
        grange.Reply(404, found="too old"), grange.Reply(503),
        grange.Reply(409, "refuses the list as already expired: its clock is 12 min ahead", found="clock"),
        grange.Reply(403, "the signature does not check against the key of mira-barn", reason="signature_invalid"),
        grange.Reply(None, "no answer in 3 s"),
        grange.Reply(409, "mira-barn may not speak for the group staging")]
    with caplog.at_level(logging.INFO, logger="agent_farm.grange"):
        for t, reply in enumerate(replies):
            r.next_push([{"github_account": "octo-cat", "agent_name": secret, "state": "busy"}], T + t * 300)
            r.done(reply, T + t * 300, 7788)
    messages = [rec.getMessage() for rec in caplog.records]
    assert messages == ["no agent-grange on port 7788; trying every 20 s",
                        "agent-grange on port 7788 took the statement",
                        "agent-grange on port 7788 remembers no key for this lead agent",
                        "agent-grange on port 7788 remembers another key for this lead agent than the one "
                        "in the key file",
                        "agent-grange on port 7788 does not carry the group in the settings",
                        "agent-grange on port 7788 is older than agent-grange 1.5.0 and is sent nothing "
                        "until make update",
                        "agent-grange on port 7788 is out of date (503) until make update",
                        "agent-grange on port 7788 refuses the statement for its time: its clock and this "
                        "computer's differ",
                        "agent-grange on port 7788 refused the statement (403, signature_invalid)",
                        "agent-grange on port 7788: no answer in 3 s",
                        "agent-grange on port 7788 refused the statement (409, with no reason code)"]
    assert not any(secret in m or "octo-cat" in m or "mira-barn" in m or "staging" in m for m in messages)


@pytest.mark.parametrize("reason,logged", [
    ("signature_invalid", "signature_invalid"), ("quota_of_the_moon", "quota_of_the_moon"),
    ("mira-barn", "with no reason code"), ("the key of mira-barn", "with no reason code"),
    ("Mira", "with no reason code"), ("", "with no reason code"), (None, "with no reason code"),
])
def test_the_log_has_the_code_of_a_refusal_and_never_the_grange_s_words(server, caplog, reason, logged):
    """A grange's words for a refusal say which lead agent. They are for the status line; the
    log has the status and the code, and a code that is not shaped like one is not written."""
    g = server(403, refusal(reason, "the signature does not check against the key of mira-barn"))
    reply = REAL_PUT(g.port, lead(), AGENTS)
    assert reply.kind == "refused" and "mira-barn" in reply.problem
    r = grange.Reporter()
    r.next_push(AGENTS, T)
    with caplog.at_level(logging.INFO, logger="agent_farm.grange"):
        r.done(reply, T, g.port)
    assert [rec.getMessage() for rec in caplog.records] == [
        f"agent-grange on port {g.port} refused the statement (403, {logged})"]
    assert "the key of mira-barn" in r.words(True, "", g.port, T)       # the status line still says why


def test_a_view_refused_in_the_grange_s_words_carries_its_code_too(server):
    g = server(view=(409, refusal("view_not_given", "nothing of mira-barn is shown")))
    assert REAL_PUT(g.port, lead(), AGENTS) == grange.Reply(409, "nothing of mira-barn is shown",
                                                            reason="view_not_given")
    assert g.got == []


# ---- the key file and its passphrase ---------------------------------------------------

PEM = (DATA / "throwaway-private.pem").read_bytes()
PASSPHRASE = "a made-up passphrase for the tests"


def _asked_never():
    pytest.fail("the store was asked for a passphrase")


def test_a_key_file_that_is_not_there_or_is_no_key_never_has_the_store_asked(tmp_path):
    key, problem = REAL_OPEN(tmp_path / "none.pem", "", _asked_never)
    assert key is None and problem.kind == "missing"
    (tmp_path / "junk.pem").write_text("not a key\n")
    key, problem = REAL_OPEN(tmp_path / "junk.pem", "", _asked_never)
    assert key is None and problem.kind == "not a key"


def test_a_key_file_opens_with_the_passphrase_typed_and_the_store_is_left_alone(tmp_path):
    (tmp_path / "barn.pem").write_bytes(PEM)
    key, problem = REAL_OPEN(tmp_path / "barn.pem", PASSPHRASE, _asked_never)
    assert problem is None and key.public == KEY.public


def test_a_key_file_opens_with_the_passphrase_the_store_keeps_in_whichever_form_it_came_back(tmp_path):
    (tmp_path / "barn.pem").write_bytes(PEM)
    asked = []

    def kept():
        asked.append(1)
        return (PASSPHRASE.encode().hex(), PASSPHRASE)      # as the Mac's store may print one
    key, problem = REAL_OPEN(tmp_path / "barn.pem", "", kept)
    assert problem is None and key.public == KEY.public and asked == [1]
    key, problem = REAL_OPEN(tmp_path / "barn.pem", "typed wrong", kept)      # the kept one still opens it
    assert problem is None and key.public == KEY.public


def test_a_key_file_no_passphrase_opens_says_which_is_missing(tmp_path):
    (tmp_path / "barn.pem").write_bytes(PEM)
    assert REAL_OPEN(tmp_path / "barn.pem", "", lambda: ())[1].kind == "locked"            # none anywhere
    assert REAL_OPEN(tmp_path / "barn.pem")[1].kind == "locked"                            # and no store
    assert REAL_OPEN(tmp_path / "barn.pem", "", lambda: ("stale", ""))[1].kind == "wrong passphrase"
    assert REAL_OPEN(tmp_path / "barn.pem", "typed wrong", lambda: ())[1].kind == "wrong passphrase"


def test_the_passphrase_is_kept_under_the_group_and_the_lead_agent():
    assert grange.secret_name("default", "mira-barn") == "grange-key/default/mira-barn"
    assert mac_desktop.SECRET_NAME.fullmatch(grange.secret_name("a" * 56, "b" * 56))
    assert linux_desktop.SECRET_NAME.fullmatch(grange.secret_name("a" * 56, "b" * 56))


# ---- the app --------------------------------------------------------------------------

def _instances():
    return [Instance(pid=101, session_id="s1", name="proj-12 fix tests", status="waiting"),
            Instance(pid=102, session_id="s2", name="scratch", status="busy"),
            Instance(pid=103, session_id="s3", name="proj-7 docs", status="idle")]


def _app(tmp_path, monkeypatch, **saved):
    p = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_FARM_SETTINGS", str(p))
    p.write_text(json.dumps({"grange_patterns": ON, "grange_lead_agent": "mira-barn", **saved}))
    app = main.AgentFarm()
    app.collector.snapshot = _instances
    return app, p


def _run(app, steps):
    async def go():
        async with app.run_test(size=(110, 60)) as pilot:
            await pilot.pause(0.3)
            await steps(app, pilot)
            await pilot.press("q")
    asyncio.run(go())


EXPECTED = [{"github_account": "octo-cat", "agent_name": "proj-12 fix tests", "state": "waiting"},
            {"github_account": "octo-cat", "agent_name": "proj-7 docs", "state": "idle"}]


def test_with_reporting_on_the_app_pushes_the_matching_sessions_to_its_port(tmp_path, monkeypatch, grange_pushes):
    app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat", grange_port=7791)

    async def steps(app, pilot):
        assert grange_pushes[0] == (7791, EXPECTED)
        assert len(grange_pushes) == 1                   # snapshots with the same list don't push
        await pilot.pause(1.2)                           # the tooltip follows on the next snapshot
        assert "agent-grange: On: 2 sessions signed and sent to port 7791" in app.query_one("#fleet").tooltip

    _run(app, steps)


def test_with_reporting_off_nothing_is_pushed(tmp_path, monkeypatch, grange_pushes):
    app, _ = _app(tmp_path, monkeypatch, grange_owner="octo-cat")

    async def steps(app, pilot):
        assert grange_pushes == []
        assert "agent-grange" not in app.query_one("#fleet").tooltip

    _run(app, steps)


CONFIRMED = {f"127.0.0.1:{grange.DEFAULT_PORT}": "sha256:" + "0" * 64}


def test_g_turns_reporting_off_and_on_and_saves_it(tmp_path, monkeypatch, grange_pushes):
    app, p = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat", grange_tls_keys=CONFIRMED)

    async def steps(app, pilot):
        await pilot.press("g")
        await pilot.pause(0.3)
        assert json.loads(p.read_text())["grange_report"] is False
        assert grange_pushes[-1] == (grange.DEFAULT_PORT, [])         # the boards drop them now
        assert [n.message for n in app._notifications] == ["Stopped reporting to agent-grange."]
        await pilot.press("g")
        await pilot.pause(0.3)
        assert json.loads(p.read_text())["grange_report"] is True
        assert grange_pushes[-1] == (grange.DEFAULT_PORT, EXPECTED)
        assert [n.message for n in app._notifications][-1] == "Reporting 2 sessions to agent-grange."
        assert len(grange_pushes) == 3

    _run(app, steps)


def test_the_owner_comes_from_gh_when_the_settings_name_none(tmp_path, monkeypatch, grange_pushes):
    _hosts(tmp_path, "github.com:\n    user: octo-cat\n")
    app, _ = _app(tmp_path, monkeypatch, grange_report=True)

    async def steps(app, pilot):
        assert grange_pushes == [(grange.DEFAULT_PORT, EXPECTED)]

    _run(app, steps)


def test_without_a_login_nothing_is_pushed_and_the_status_says_why(tmp_path, monkeypatch, grange_pushes):
    app, _ = _app(tmp_path, monkeypatch, grange_report=True)

    async def steps(app, pilot):
        assert grange_pushes == []
        assert "nothing is sent until there is a GitHub login" in app.query_one("#fleet").tooltip

    _run(app, steps)


def _status(app):
    return str(app.screen.query_one("#grange-status").render())


def test_the_settings_switch_the_login_field_and_g_there(tmp_path, monkeypatch, grange_pushes):
    _hosts(tmp_path, "github.com:\n    user: octo-cat\n")
    app, p = _app(tmp_path, monkeypatch)

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.2)
        switch, box = app.screen.query_one("#grange_report"), app.screen.query_one("#grange-owner")
        assert switch.value is False and box.value == "" and box.placeholder == "octo-cat, from gh"
        assert _status(app) == "Off: nothing is sent."
        await pilot.click("#grange_report")
        await pilot.pause(0.3)
        assert grange_pushes == [(grange.DEFAULT_PORT, EXPECTED)]
        assert _status(app) == "On: 2 sessions signed and sent to port 7788, accepted just now."

        box.focus()
        await pilot.press(*"hubot")                       # typed, not yet the owner
        await pilot.pause(0.2)
        assert app.settings.grange_owner == "" and len(grange_pushes) == 1
        await pilot.press("enter")
        await pilot.pause(0.3)
        assert json.loads(p.read_text())["grange_owner"] == "hubot"
        assert grange_pushes[-1][1][0]["github_account"] == "hubot"

        box.value = "not a login!"
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert "is not a GitHub login" in _status(app) and app.settings.grange_owner == "hubot"
        box.value = ""                                     # back to gh's login
        await pilot.press("tab")                           # leaving the field saves it too
        await pilot.pause(0.3)
        assert app.settings.grange_owner == "" and grange_pushes[-1][1][0]["github_account"] == "octo-cat"

        await pilot.press("g")                             # tab led to the next field, where g is a letter
        await pilot.pause(0.2)
        assert switch.value is True and app.screen.query_one("#grange-lead").value == "g"   # over what was there
        assert app.settings.grange_lead_agent == "mira-barn"       # typed, not saved
        app.screen.query_one("#grange-lead").value = "mira-barn"
        switch.focus()
        await pilot.pause(0.2)
        await pilot.press("g")                             # from a switch, not a field: g flips it
        await pilot.pause(0.3)
        assert switch.value is False and json.loads(p.read_text())["grange_report"] is False
        assert grange_pushes[-1] == (grange.DEFAULT_PORT, [])
        await pilot.press("escape")

    _run(app, steps)


class _Keep(logging.Handler):
    """What the app logs. The app's log stops at the agent_farm logger (setup_logging), so
    caplog, on the root logger, never sees it."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.said = []

    def emit(self, record):
        self.said.append(record.getMessage())


def test_the_login_is_saved_but_never_written_to_the_log(tmp_path, monkeypatch):
    assert "hubot" not in repr(Settings(grange_owner="hubot"))
    app, p = _app(tmp_path, monkeypatch, grange_report=True)

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.2)
        app.screen.query_one("#grange-owner").focus()
        await pilot.press(*"hubot", "enter")
        await pilot.pause(0.3)
        await pilot.click("#grange_report")                 # any later change logs the settings again
        await pilot.pause(0.3)
        await pilot.press("escape")

    keep, farm = _Keep(), logging.getLogger("agent_farm")
    farm.addHandler(keep)
    try:
        _run(app, steps)
    finally:
        farm.removeHandler(keep)
    assert json.loads(p.read_text())["grange_owner"] == "hubot"
    assert Settings.load().grange_owner == "hubot"
    said = keep.said
    assert sum("settings changed" in m for m in said) >= 2
    assert not any("hubot" in m for m in said)

def test_esc_in_the_middle_of_typing_a_login_closes_the_panel_cleanly(tmp_path, monkeypatch, grange_pushes):
    app, p = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat")

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.2)
        box = app.screen.query_one("#grange-owner")
        box.focus()
        await pilot.press("backspace", "backspace", "backspace", "escape")
        await pilot.pause(0.3)
        assert not isinstance(app.screen, main.SettingsScreen) and app.is_running
        assert app.settings.grange_owner == "octo-cat"                       # esc drops the half-typed login
        assert all(a["github_account"] == "octo-cat" for _, agents in grange_pushes for a in agents)

    _run(app, steps)


def test_a_bad_owner_or_port_in_the_file_falls_back(tmp_path, monkeypatch):
    p = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_FARM_SETTINGS", str(p))
    p.write_text(json.dumps({"grange_owner": "no spaces allowed", "grange_port": 70000}))
    s = Settings.load()
    assert s.grange_owner == "" and s.grange_port == grange.DEFAULT_PORT
    p.write_text(json.dumps({"grange_owner": "octo-cat", "grange_port": 7791, "grange_report": True}))
    s = Settings.load()
    assert (s.grange_owner, s.grange_port, s.grange_report) == ("octo-cat", 7791, True)


# ---- the lead agent and its key, in the app --------------------------------------------

def _tooltip(app):
    return app.query_one("#fleet").tooltip


def _store(monkeypatch, name="the Keychain", says=""):
    """This system's store of secrets, stood in for: what was kept, as (name, secret). `name`
    "" is a system with none; `says` is why a secret was not kept."""
    kept = []

    def keep(self, under, secret):
        kept.append((under, secret))
        return says

    here = type(desktop.current())
    monkeypatch.setattr(here, "secret_store", name)
    monkeypatch.setattr(here, "keep_secret", keep)
    return kept


def test_without_a_lead_agent_id_nothing_is_pushed_and_the_status_says_why(tmp_path, monkeypatch, grange_pushes):
    app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat", grange_lead_agent="")

    async def steps(app, pilot):
        assert grange_pushes == []
        assert "nothing is sent until this computer has a lead agent id" in _tooltip(app)

    _run(app, steps)


def test_the_statement_is_signed_as_the_lead_agent_and_group_the_settings_name(tmp_path, monkeypatch, grange_pushes):
    app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat",
                  grange_lead_agent="hay-loft", grange_group="staging")

    async def steps(app, pilot):
        assert grange_pushes == [(grange.DEFAULT_PORT, EXPECTED)]
        [who] = grange_pushes.leads
        assert (who.group, who.lead_agent) == ("staging", "hay-loft")
        assert grange_pushes.stands == [grange.LIFETIME_S] and grange_pushes.limits == [None]

    _run(app, steps)


def test_a_key_file_that_needs_its_passphrase_waits_for_it_and_then_signs(tmp_path, monkeypatch, grange_pushes,
                                                                          grange_test_key):
    opened = []

    def open_key(path, typed="", kept=None):
        opened.append((path, typed))
        if typed == "hay":
            return grange_test_key, None
        return None, grange_key.KeyProblem("locked", "it needs its passphrase")

    monkeypatch.setattr(grange, "open_key", open_key)
    _store(monkeypatch)
    app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat")

    async def steps(app, pilot):
        await pilot.pause(2.2)                           # two more snapshots
        assert grange_pushes == []
        assert opened == [(grange_key.key_file("default", "mira-barn"), "")]    # asked once, not every second
        assert "needs its passphrase" in _tooltip(app)
        app.try_grange_passphrase("hay")
        await pilot.pause(0.5)
        assert opened[-1][1] == "hay" and grange_pushes == [(grange.DEFAULT_PORT, EXPECTED)]
        assert "needs its passphrase" not in app.grange_words()

    _run(app, steps)


def test_a_passphrase_that_opened_the_key_is_not_undone_by_a_later_answer_from_the_store(
        tmp_path, monkeypatch, grange_pushes, grange_test_key):
    """Opening the key with the passphrase the store keeps can wait on the store: a locked
    keyring asks to be unlocked. A passphrase typed meanwhile opens the key, and the store's
    answer, when it comes, is from before that."""
    asked, answered = threading.Event(), threading.Event()

    def open_key(path, typed="", kept=None):
        if typed == "hay":
            return grange_test_key, None
        asked.set()
        answered.wait(5)                                 # the store, with its prompt up
        return None, grange_key.KeyProblem("locked", "it needs its passphrase")

    monkeypatch.setattr(grange, "open_key", open_key)
    _store(monkeypatch)
    app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat")

    async def steps(app, pilot):
        assert asked.wait(5) and grange_pushes == [] and app._grange_key_busy
        app.try_grange_passphrase("hay")
        await pilot.pause(0.5)
        assert grange_pushes == [(grange.DEFAULT_PORT, EXPECTED)]
        who = app.grange_lead
        answered.set()                                   # the prompt is dismissed: the store keeps none
        await pilot.pause(1.5)
        assert not app._grange_key_busy
        assert app.grange_lead is who and app.grange_key_problem is None
        assert "2 sessions signed and sent" in app.grange_words()
        # The same key from the store changes nothing either: the serials signed so far are kept.
        app._grange_key_opened(app._grange_wanted(), grange_test_key, None)
        assert app.grange_lead is who and len(grange_pushes) == 1

    _run(app, steps)


def test_a_key_file_that_is_not_there_is_looked_for_again_and_found(tmp_path, monkeypatch, grange_pushes,
                                                                    grange_test_key):
    monkeypatch.setattr(grange, "RETRY_S", 0.5)
    there, opened = [], []

    def open_key(path, typed="", kept=None):
        opened.append(path)
        if there:
            return grange_test_key, None
        return None, grange_key.KeyProblem("missing", "there is no such file")

    monkeypatch.setattr(grange, "open_key", open_key)
    app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat",
                  grange_key_file="/keys/barn-private.pem")

    async def steps(app, pilot):
        await pilot.pause(1.2)
        assert grange_pushes == [] and "there is no key file at /keys/barn-private.pem" in _tooltip(app)
        there.append(True)                               # the super user's file arrives
        await pilot.pause(2.5)
        assert grange_pushes[0] == (grange.DEFAULT_PORT, EXPECTED)
        assert set(opened) == {Path("/keys/barn-private.pem")} and len(opened) >= 2

    _run(app, steps)


def test_a_copy_that_cannot_sign_says_so_and_does_not_go_on_opening_the_key_file(tmp_path, monkeypatch, grange_pushes):
    """No file put in place changes what the library can do, so the file, and the store that
    keeps its passphrase, are asked once and not every RETRY_S, as they are for a file that
    is not there. The words are about this copy, not about the file."""
    monkeypatch.setattr(grange, "RETRY_S", 0.5)
    opened = []

    def open_key(path, typed="", kept=None):
        opened.append(path)
        return None, grange_key.KeyProblem("unsupported", grange_key.NO_ML_DSA)

    monkeypatch.setattr(grange, "open_key", open_key)
    app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat")

    async def steps(app, pilot):
        await pilot.pause(2.2)
        assert grange_pushes == [] and len(opened) == 1
        assert "this copy of agent-farm cannot sign" in _tooltip(app) and "key file" not in app.grange_words()
        assert app._grange_now()[0] == "cannot sign"

    _run(app, steps)


def test_a_key_file_named_in_the_home_of_a_user_this_computer_does_not_have_reads_as_missing(
        tmp_path, monkeypatch, grange_pushes):
    """~keys/barn.pem in the settings file, typed for ~/keys/barn.pem. The file's place is
    asked for on the thread that draws, each time the status is drawn."""
    monkeypatch.setattr(grange, "open_key", REAL_OPEN)       # the file is looked for, and none is there
    app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat",
                  grange_key_file="~keys-nobody-here/barn.pem")

    async def steps(app, pilot):
        await pilot.pause(1.2)
        assert grange_pushes == []
        assert "there is no key file at ~keys-nobody-here/barn.pem" in _tooltip(app)
        await pilot.press("s")                           # the settings panel says the same
        await pilot.pause(0.2)
        assert "there is no key file at ~keys-nobody-here/barn.pem" in _status(app)
        await pilot.press("escape")

    _run(app, steps)


def test_turning_it_off_takes_the_sessions_back_with_an_empty_statement_that_soon_expires(tmp_path, monkeypatch,
                                                                                         grange_pushes):
    app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat")

    async def steps(app, pilot):
        await pilot.press("g")
        await pilot.pause(0.3)
        assert grange_pushes[-1] == (grange.DEFAULT_PORT, []) and len(grange_pushes) == 2
        assert grange_pushes.stands == [grange.LIFETIME_S, grange.FAREWELL_S]
        assert grange_pushes.leads[1] is grange_pushes.leads[0]         # signed by the key that put them there
        await pilot.press("g")                           # on again, so that quitting has something to take back

    _run(app, steps)


def test_quitting_takes_the_sessions_off_the_boards_and_waits_on_the_grange_only_briefly(tmp_path, monkeypatch,
                                                                                        grange_pushes):
    app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat")

    async def steps(app, pilot):
        assert grange_pushes == [(grange.DEFAULT_PORT, EXPECTED)]

    _run(app, steps)
    assert grange_pushes == [(grange.DEFAULT_PORT, EXPECTED), (grange.DEFAULT_PORT, [])]
    assert grange_pushes.stands[-1] == grange.FAREWELL_S and grange_pushes.limits[-1] == grange.QUIT_LIMIT_S
    assert grange.QUIT_LIMIT_S <= 1.0 and grange_pushes.leads[1] is grange_pushes.leads[0]
    assert grange_pushes.lasts == [False, True]          # nothing is signed as that lead agent after it


def test_after_the_statement_on_the_way_out_the_app_pushes_nothing_and_marks_no_answer(tmp_path, monkeypatch,
                                                                                    grange_pushes):
    """On the way out the app still runs for a moment: a snapshot comes, and the push that was
    out is answered. Neither is reporting any more."""
    app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat")

    async def steps(app, pilot):
        assert grange_pushes == [(grange.DEFAULT_PORT, EXPECTED)]
        app._grange_goodbye()
        assert grange_pushes[-1] == (grange.DEFAULT_PORT, []) and grange_pushes.lasts == [False, True]
        spans = [list(span) for span in app.grange_history.spans]
        app.collector.snapshot = lambda: _instances() + [Instance(pid=104, session_id="s4", name="proj-3 new",
                                                                  status="busy")]
        await pilot.pause(2.2)                           # two snapshots with another list
        app._grange_done(grange.Reply(None, grange.LEFT), grange.DEFAULT_PORT, True, "")
        app._grange_done(grange.Reply(409, "words"), grange.DEFAULT_PORT, True, "")
        assert len(grange_pushes) == 2 and app.grange.reply.kind == "accepted"
        assert [list(span) for span in app.grange_history.spans] == spans

    _run(app, steps)
    assert len(grange_pushes) == 2                       # and quitting sends no second one


def test_quitting_sends_nothing_when_nothing_of_ours_stands(tmp_path, monkeypatch, grange_pushes):
    for saved in (dict(grange_owner="octo-cat"),                                     # off
                  dict(grange_report=True, grange_owner="octo-cat", grange_lead_agent="")):
        app, _ = _app(tmp_path, monkeypatch, **saved)

        async def steps(app, pilot):
            pass

        _run(app, steps)
        assert grange_pushes == []
    tried = []

    def down(port, who, agents, stands_s=grange.LIFETIME_S, limit=None, last=False, host=grange.HOST, held=""):
        tried.append(agents)
        return grange.Reply(None, "not running")

    monkeypatch.setattr(grange, "put_statement", down)
    app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat")
    _run(app, steps)
    assert tried == [EXPECTED]                           # the grange never took one: nothing to take back


def test_naming_another_lead_agent_takes_the_first_ones_sessions_back_before_signing_as_the_new(
        tmp_path, monkeypatch, grange_pushes):
    app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat")

    async def steps(app, pilot):
        assert [who.lead_agent for who in grange_pushes.leads] == ["mira-barn"]
        app.settings.grange_lead_agent = "hay-loft"
        app._on_settings_changed()
        await pilot.pause(2.5)
        assert [(who.lead_agent, agents, stands) for who, (_, agents), stands
                in zip(grange_pushes.leads, grange_pushes, grange_pushes.stands)] == [
            ("mira-barn", EXPECTED, grange.LIFETIME_S),
            ("mira-barn", [], grange.FAREWELL_S),
            ("hay-loft", EXPECTED, grange.LIFETIME_S)]

    _run(app, steps)


def test_the_lead_agent_and_the_key_file_are_saved_but_kept_out_of_what_is_logged():
    s = Settings(grange_lead_agent="mira-barn", grange_key_file="/Users/mira/keys/barn.pem")
    assert "mira" not in repr(s) and "barn" not in repr(s)
    assert "grange_group='default'" in repr(s)


def test_a_bad_lead_agent_or_group_in_the_file_falls_back(tmp_path, monkeypatch):
    p = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_FARM_SETTINGS", str(p))
    p.write_text(json.dumps({"grange_lead_agent": "Mira Barn", "grange_group": "-staging", "grange_key_file": 7}))
    s = Settings.load()
    assert (s.grange_lead_agent, s.grange_group, s.grange_key_file) == ("", "default", "")
    p.write_text(json.dumps({"grange_lead_agent": "mira-barn", "grange_group": "staging",
                             "grange_key_file": "~/keys/barn.pem"}))
    s = Settings.load()
    assert (s.grange_lead_agent, s.grange_group, s.grange_key_file) == ("mira-barn", "staging", "~/keys/barn.pem")
    s.save()
    assert json.loads(p.read_text())["grange_lead_agent"] == "mira-barn"


# ---- the two rows of the settings panel ------------------------------------------------

def _only_hay_opens(monkeypatch, key):
    tried = []

    def open_key(path, typed="", kept=None):
        tried.append(typed)
        if typed == "hay":
            return key, None
        return None, grange_key.KeyProblem("wrong passphrase" if typed else "locked", "x")

    monkeypatch.setattr(grange, "open_key", open_key)
    return tried


def test_the_lead_agent_id_is_typed_in_the_panel_and_one_that_is_no_id_is_not_saved(tmp_path, monkeypatch,
                                                                                   grange_pushes):
    app, p = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat", grange_lead_agent="")

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.2)
        box = app.screen.query_one("#grange-lead")
        assert box.value == "" and "lead agent id" in _status(app) and grange_pushes == []
        box.focus()
        await pilot.press(*"Mira Barn", "enter")
        await pilot.pause(0.2)
        assert "'Mira Barn' is not a lead agent id (1 to 56 lowercase letters" in _status(app)
        assert app.settings.grange_lead_agent == "" and grange_pushes == []
        box.value = ""
        await pilot.press(*"mira-barn")                   # typed, not yet the id
        await pilot.pause(0.2)
        assert app.settings.grange_lead_agent == "" and "not a lead agent id" not in _status(app)
        await pilot.press("enter")
        await pilot.pause(0.5)
        assert json.loads(p.read_text())["grange_lead_agent"] == "mira-barn"
        assert grange_pushes == [(grange.DEFAULT_PORT, EXPECTED)]
        assert [who.lead_agent for who in grange_pushes.leads] == ["mira-barn"]
        box.value = "hay-loft"
        await pilot.press("tab")                          # leaving the field saves it too
        await pilot.pause(2.5)
        assert app.settings.grange_lead_agent == "hay-loft"
        assert [who.lead_agent for who in grange_pushes.leads] == ["mira-barn", "mira-barn", "hay-loft"]
        await pilot.press("escape")

    _run(app, steps)


def test_the_key_file_is_named_in_the_panel_which_starts_out_showing_the_usual_place(tmp_path, monkeypatch,
                                                                                    grange_pushes):
    monkeypatch.setenv("HOME", str(tmp_path))
    opened = []

    def open_key(path, typed="", kept=None):
        opened.append(path)
        return None, grange_key.KeyProblem("missing", "there is no such file")

    monkeypatch.setattr(grange, "open_key", open_key)
    app, p = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat")
    usual = "~/agent-grange-keys/default/mira-barn/mira-barn-private.pem"

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.2)
        box = app.screen.query_one("#grange-key-file")
        assert box.value == usual and app.settings.grange_key_file == ""
        box.focus()
        await pilot.press("enter")                       # the usual place, entered as it stands, names no file
        await pilot.pause(0.2)
        assert app.settings.grange_key_file == "" and "grange_key_file" not in json.loads(p.read_text())
        box.value = "keys/barn.pem"
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert "'keys/barn.pem' is not a whole path (one begins with / or ~), so it was not saved" in _status(app)
        assert app.settings.grange_key_file == ""
        await pilot.press("home", "~", "/")              # being put right: the note goes
        await pilot.pause(0.2)
        assert "not a whole path" not in _status(app) and box.value == "~/keys/barn.pem"
        await pilot.press("enter")
        await pilot.pause(0.8)
        assert json.loads(p.read_text())["grange_key_file"] == "~/keys/barn.pem"
        assert opened[-1] == tmp_path / "keys" / "barn.pem"
        assert "there is no key file at ~/keys/barn.pem" in _status(app)
        box.value = ""
        await pilot.press("tab")                         # emptied and left: the usual place again
        await pilot.pause(0.8)
        assert json.loads(p.read_text())["grange_key_file"] == "" and box.value == usual
        assert opened[-1] == tmp_path / "agent-grange-keys" / "default" / "mira-barn" / "mira-barn-private.pem"
        box.value = str(tmp_path / "agent-grange-keys" / "default" / "mira-barn" / "mira-barn-private.pem")
        box.focus()
        await pilot.press("enter")                       # the usual place written out in full is still no name
        await pilot.pause(0.2)
        assert app.settings.grange_key_file == "" and box.value == usual
        await pilot.press("escape")

    _run(app, steps)


def test_the_key_file_field_follows_the_lead_agent_id_until_a_file_is_named(tmp_path, monkeypatch, grange_pushes):
    monkeypatch.setenv("HOME", str(tmp_path))
    app, p = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat", grange_lead_agent="")

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.2)
        lead, box = app.screen.query_one("#grange-lead"), app.screen.query_one("#grange-key-file")
        assert box.value == "" and box.placeholder == "found by the lead agent id"
        lead.focus()
        await pilot.press(*"hay-loft", "enter")
        await pilot.pause(0.3)
        assert box.value == "~/agent-grange-keys/default/hay-loft/hay-loft-private.pem"
        await pilot.press("tab")                         # the next field is the key file's, before the passphrase's
        assert box.has_focus
        box.value = "/keys/barn.pem"
        await pilot.press("tab")
        await pilot.pause(0.3)
        assert app.screen.query_one("#grange-passphrase").has_focus
        assert app.settings.grange_key_file == "/keys/barn.pem"
        lead.focus()
        lead.value = ""
        await pilot.press(*"mira-barn", "enter")
        await pilot.pause(0.3)
        assert app.settings.grange_lead_agent == "mira-barn"
        assert box.value == "/keys/barn.pem" and app.settings.grange_key_file == "/keys/barn.pem"
        await pilot.press("escape")

    _run(app, steps)


@pytest.mark.parametrize("field,saved,typed", [("grange-lead", "grange_lead_agent", "hay-loft"),
                                               ("grange-owner", "grange_owner", "hubot"),
                                               ("grange-key-file", "grange_key_file", "/keys/barn.pem")])
def test_the_window_going_behind_another_saves_nothing_half_typed(tmp_path, monkeypatch, grange_pushes,
                                                                  field, saved, typed):
    """Leaving a field saves it, and a window that loses the focus takes it from the field too.
    Half an id would take the sessions off the boards and look for a key file under that name;
    half a login would send them as someone else's."""
    app, p = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat")

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.2)
        box = app.screen.query_one("#" + field)
        was = getattr(app.settings, saved)
        box.focus()
        box.value = ""
        await pilot.press(*typed[:3])                    # so far
        app.post_message(events.AppBlur())               # another window comes to the front
        await pilot.pause(1.5)
        assert not box.has_focus and not app.app_focus
        assert json.loads(p.read_text()).get(saved, "") == was and getattr(app.settings, saved) == was
        assert len(grange_pushes) == 1 and "not saved" not in _status(app)
        app.post_message(events.AppFocus())              # and this one again: the field has the focus back
        await pilot.pause(0.3)
        assert box.has_focus and box.value == typed[:3]
        await pilot.press(*typed[3:], "tab")             # the rest, and leaving the field saves it
        await pilot.pause(0.3)
        assert json.loads(p.read_text())[saved] == typed
        await pilot.press("escape")

    _run(app, steps)


def test_a_passphrase_typed_in_the_panel_is_tried_kept_when_it_opens_the_key_and_never_left_on_screen(
        tmp_path, monkeypatch, grange_pushes, grange_test_key):
    tried = _only_hay_opens(monkeypatch, grange_test_key)
    kept = _store(monkeypatch)
    app, p = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat")

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.3)
        box = app.screen.query_one("#grange-passphrase")
        assert box.password and box.value == ""
        assert "needs its passphrase" in _status(app) and grange_pushes == []
        box.focus()
        await pilot.press(*"straw")
        await pilot.pause(0.2)
        assert tried == [""]                              # typing tries nothing
        await pilot.press("enter")
        await pilot.pause(0.5)
        assert _status(app) == "That passphrase does not open the key file."
        assert kept == [] and box.value == "straw" and grange_pushes == []
        box.value = ""
        await pilot.press(*"hay", "tab")                  # leaving the field tries nothing either
        await pilot.pause(0.3)
        assert tried == ["", "straw"]
        box.focus()
        await pilot.press("enter")
        await pilot.pause(0.6)
        assert tried[-1] == "hay" and kept == [("grange-key/default/mira-barn", "hay")]
        assert box.value == ""                            # not left on screen
        assert _status(app) == "It opens the key file, and the Keychain keeps it now."
        assert grange_pushes == [(grange.DEFAULT_PORT, EXPECTED)]
        await pilot.press("escape")

    _run(app, steps)
    assert "hay" not in p.read_text() and "straw" not in p.read_text()    # never in the settings file


def test_a_passphrase_is_tried_and_kept_with_reporting_off_too(tmp_path, monkeypatch, grange_pushes, grange_test_key):
    _only_hay_opens(monkeypatch, grange_test_key)
    kept = _store(monkeypatch)
    app, _ = _app(tmp_path, monkeypatch, grange_owner="octo-cat")

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.3)
        app.screen.query_one("#grange-passphrase").focus()
        await pilot.press(*"hay", "enter")
        await pilot.pause(0.6)
        assert kept == [("grange-key/default/mira-barn", "hay")] and grange_pushes == []
        assert _status(app) == "It opens the key file, and the Keychain keeps it now."
        await pilot.press("escape")

    _run(app, steps)


def test_a_passphrase_needs_the_lead_agent_id_first(tmp_path, monkeypatch, grange_pushes, grange_test_key):
    tried = _only_hay_opens(monkeypatch, grange_test_key)
    kept = _store(monkeypatch)
    app, _ = _app(tmp_path, monkeypatch, grange_owner="octo-cat", grange_lead_agent="")

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.3)
        app.screen.query_one("#grange-passphrase").focus()
        await pilot.press(*"hay", "enter")
        await pilot.pause(0.4)
        assert "Give the lead agent id first" in _status(app) and tried == [] and kept == []
        await pilot.press("escape")

    _run(app, steps)


def test_where_nothing_keeps_a_passphrase_or_the_store_will_not_the_panel_says_it_is_held_for_this_run(
        tmp_path, monkeypatch, grange_pushes, grange_test_key):
    for name, says, label, said in [
            ("", "", "held until agent-farm quits, as nothing here keeps it",
             "It opens the key file. Nothing here keeps it, so it is held until agent-farm quits."),
            ("the Keychain", "the Keychain would not take it", "Enter keeps it in the Keychain",
             "It opens the key file, but the Keychain would not take it, so it is held only until agent-farm quits.")]:
        _only_hay_opens(monkeypatch, grange_test_key)
        kept = _store(monkeypatch, name, says)
        app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat")

        async def steps(app, pilot):
            await pilot.press("s")
            await pilot.pause(0.3)
            assert any(label in str(w.render()) for w in app.screen.query("Label"))
            app.screen.query_one("#grange-passphrase").focus()
            await pilot.press(*"hay", "enter")
            await pilot.pause(0.6)
            assert _status(app) == said
            assert (kept == []) == (name == "")                     # no store is never asked to keep one
            assert grange_pushes[-1] == (grange.DEFAULT_PORT, EXPECTED)   # it signs for this run all the same
            await pilot.press("escape")

        _run(app, steps)
        grange_pushes.clear()


def test_a_passphrase_for_a_key_file_that_is_not_there_keeps_nothing_and_says_where_it_looked(
        tmp_path, monkeypatch, grange_pushes):
    monkeypatch.setattr(grange, "open_key", lambda path, typed="", kept=None:
                        (None, grange_key.KeyProblem("missing", "there is no such file")))
    kept = _store(monkeypatch)
    app, _ = _app(tmp_path, monkeypatch, grange_owner="octo-cat", grange_key_file="/keys/barn-private.pem")

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.3)
        app.screen.query_one("#grange-passphrase").focus()
        await pilot.press(*"hay", "enter")
        await pilot.pause(0.5)
        assert _status(app).startswith("Nothing was kept: there is no key file at /keys/barn-private.pem.")
        assert kept == []
        await pilot.press("escape")

    _run(app, steps)


@pytest.mark.parametrize("field,typed,place", [
    ("grange-key-file", "~/keys/barn.pem", "~/keys/barn.pem"),
    ("grange-lead", "hay-loft", "~/agent-grange-keys/default/hay-loft/hay-loft-private.pem")])
def test_how_a_passphrase_went_is_not_left_on_the_line_once_the_key_is_looked_for_elsewhere(
        tmp_path, monkeypatch, grange_pushes, field, typed, place):
    """The words are about the file the passphrase was tried on. Left there when another file
    is named, or another lead agent id moves the usual place, they say of the old place what
    the line should say of the new one, as if the change had not been taken."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(grange, "open_key", lambda path, typed="", kept=None:
                        (None, grange_key.KeyProblem("missing", "there is no such file")))
    _store(monkeypatch)
    app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat")

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.3)
        app.screen.query_one("#grange-passphrase").focus()
        await pilot.press(*"hay", "enter")
        await pilot.pause(0.5)
        assert _status(app).startswith("Nothing was kept: there is no key file at "
                                       "~/agent-grange-keys/default/mira-barn/mira-barn-private.pem.")
        box = app.screen.query_one("#" + field)
        box.focus()
        box.value = typed
        await pilot.press("enter")
        await pilot.pause(0.8)
        assert "Nothing was kept" not in _status(app) and "mira-barn" not in _status(app)
        assert _status(app).startswith(f"On, but there is no key file at {place}.")
        await pilot.press("escape")

    _run(app, steps)


def test_a_passphrase_try_still_out_when_another_key_file_is_named_does_not_leave_the_line_saying_trying(
        tmp_path, monkeypatch, grange_pushes):
    """The app drops the answer of a try on a file the settings have moved on from, so the
    panel never hears how it went."""
    monkeypatch.setenv("HOME", str(tmp_path))
    answer = threading.Event()

    def open_key(path, typed="", kept=None):
        if typed:
            answer.wait(5)                               # the try with what was typed stays out
        return None, grange_key.KeyProblem("missing", "there is no such file")

    monkeypatch.setattr(grange, "open_key", open_key)
    _store(monkeypatch)
    app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat")

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.3)
        app.screen.query_one("#grange-passphrase").focus()
        await pilot.press(*"hay", "enter")
        await pilot.pause(0.3)
        assert _status(app) == "Trying the key file with it…"
        box = app.screen.query_one("#grange-key-file")
        box.focus()
        box.value = "~/keys/barn.pem"
        await pilot.press("enter")
        await pilot.pause(0.8)
        assert _status(app).startswith("On, but there is no key file at ~/keys/barn.pem.")
        answer.set()                                     # its answer is of the other file: nothing is said of it
        await pilot.pause(0.5)
        assert _status(app).startswith("On, but there is no key file at ~/keys/barn.pem.")
        await pilot.press("escape")

    try:
        _run(app, steps)
    finally:
        answer.set()


def test_the_workers_given_the_passphrase_are_not_described_by_what_they_are_given(tmp_path, monkeypatch,
                                                                                  grange_test_key):
    """Textual describes a worker by its arguments unless it is told what to say, and writes
    the description to its developer log (TEXTUAL_LOG, textual console)."""
    answer = threading.Event()

    def open_key(path, typed="", kept=None):
        answer.wait(5)                                   # both stay at work while they are looked at
        return (grange_test_key, None) if typed == "strawbale" else (None, grange_key.KeyProblem("locked", "x"))

    monkeypatch.setattr(grange, "open_key", open_key)
    _store(monkeypatch, name="")
    app, _ = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat",
                  grange_key_file="/keys/barn-private.pem")

    async def steps(app, pilot):
        app.try_grange_passphrase("strawbale")
        await pilot.pause(0.2)
        at_work = [w for w in app.workers if w.group == "grange-key"]
        said = [(w.name, w.description, repr(w)) for w in at_work]
        answer.set()
        await pilot.pause(0.5)
        assert sorted(name for name, _, _ in said) == ["_try_grange_passphrase", "open_grange_key"]
        for _, description, shown in said:
            for secret in ("strawbale", "mira-barn", "barn-private"):
                assert secret not in description and secret not in shown
        assert app.grange_lead is not None                # and the passphrase did open the key

    _run(app, steps)


def test_neither_the_passphrase_nor_the_lead_agent_id_is_ever_logged(tmp_path, monkeypatch, grange_test_key):
    _only_hay_opens(monkeypatch, grange_test_key)
    _store(monkeypatch)
    app, p = _app(tmp_path, monkeypatch, grange_report=True, grange_owner="octo-cat", grange_lead_agent="")

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.2)
        app.screen.query_one("#grange-lead").focus()
        await pilot.press(*"mira-barn", "enter")
        await pilot.pause(0.3)
        app.screen.query_one("#grange-passphrase").focus()
        await pilot.press(*"straw", "enter")
        await pilot.pause(0.4)
        app.screen.query_one("#grange-passphrase").value = ""
        await pilot.press(*"hay", "enter")
        await pilot.pause(0.6)
        await pilot.click("#grange_report")                 # any later change logs the settings again
        await pilot.pause(0.3)
        await pilot.press("escape")

    keep, farm = _Keep(), logging.getLogger("agent_farm")
    farm.addHandler(keep)
    try:
        _run(app, steps)
    finally:
        farm.removeHandler(keep)
    assert json.loads(p.read_text())["grange_lead_agent"] == "mira-barn"
    assert sum("settings changed" in m for m in keep.said) >= 2
    assert "the agent-grange key file is open" in keep.said
    assert not any("mira-barn" in m or "hay" in m or "straw" in m for m in keep.said)
