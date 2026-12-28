"""Every call to a grange is signed, the ones that only read as well: what a grange of 1.3.0
asks, as its requirements have it (section 5.7, R5.44 to R5.46). The grange here is one of
our own on a free port, which checks each call as those requirements say a grange does,
from the text it builds itself out of the request as it arrived. Made-up names only, and
the key made for the tests; nothing here reaches a real grange."""
import base64
import hashlib
import logging
import time

import pytest

import grange
import grange_key
from grange_standins import AGENTS, KEY, OTHER_KEY, SIX, Signed, lead, verifies
from tls_standins import confirmed

REAL_PUT = confirmed()              # conftest replaces the module's copy for every test


@pytest.fixture
def signed():
    made = []

    def make(**kwargs):
        made.append(Signed(**kwargs))
        return made[-1]

    yield make
    for g in made:
        g.close()


# ---- what is signed ------------------------------------------------------------------

def test_every_call_is_signed_the_ones_that_only_read_as_well(signed):
    g = signed()
    before = int(time.time() * 1000)
    assert REAL_PUT(g.port, lead(), AGENTS) == grange.Reply(204)
    after = int(time.time() * 1000)
    assert g.refused == [], "a grange that checks every call took each one"
    assert g.routes() == ["GET /v1/mesh/gossip", "PUT /v1/statement"]
    assert g.statements[0]["agents"] == AGENTS and g.statements[0]["lead_agent"] == "mira-barn"
    for method, target, headers, body in g.calls:
        assert all(len(headers.get_all(name)) == 1 for name in SIX), "each of the six, once"
        assert (headers["Grange-Group"], headers["Grange-Signer-Kind"], headers["Grange-Signer-Id"],
                headers["Grange-Key-Serial"]) == ("default", "lead_agent", "mira-barn", "1")
        assert before <= int(headers["Grange-Signed-At"]) <= after          # this computer's clock, in milliseconds
        assert len(headers["Grange-Signature"]) == 3228 and len(base64.b64decode(headers["Grange-Signature"])) == 2420
    assert g.calls[0][3] == b"" and g.calls[1][3], "the read has no body, and the put has the statement"


def test_the_signature_is_for_that_one_call_and_no_other(signed):
    """Each line of the signed text is there so that a signature made for one call serves no
    other: not under another method, on another path or with other parameters, or with
    another body."""
    g = signed()
    assert REAL_PUT(g.port, lead(), AGENTS).kind == "accepted"
    (_, read_target, read, _), (_, put_target, put, body) = g.calls

    def text(headers, method, target, body):
        return "".join(line + "\n" for line in (
            "agent-grange call v1", headers["Grange-Group"], headers["Grange-Signer-Kind"], headers["Grange-Signer-Id"],
            headers["Grange-Key-Serial"], headers["Grange-Signed-At"], method, target,
            hashlib.sha256(body).hexdigest())).encode()

    assert read_target == "/v1/mesh/gossip?lead_agent=mira-barn&group=default"
    assert verifies(KEY.public, read["Grange-Signature"], text(read, "GET", read_target, b""))
    assert verifies(KEY.public, put["Grange-Signature"], text(put, "PUT", put_target, body))
    assert not verifies(KEY.public, read["Grange-Signature"], text(read, "GET", "/v1/mesh/gossip?lead_agent=mira-barn", b""))
    assert not verifies(KEY.public, read["Grange-Signature"], text(read, "PUT", read_target, b""))
    assert not verifies(KEY.public, put["Grange-Signature"], text(put, "PUT", put_target, body + b" "))
    assert not verifies(KEY.public, read["Grange-Signature"], text(put, "GET", read_target, b"")), "nor at another time"
    assert not verifies(OTHER_KEY, read["Grange-Signature"], text(read, "GET", read_target, b""))


def test_a_grange_of_1_2_0_passes_the_signature_over_and_answers_as_it_did(signed):
    g = signed(checks=False, proto=3, key_serial=3)
    who = lead()
    assert REAL_PUT(g.port, who, AGENTS).kind == "accepted"
    assert g.routes() == ["GET /v1/mesh/gossip", "PUT /v1/statement"] and g.statements[0]["key_serial"] == 3
    assert g.serials() == [1, 3], "the serial it could not know yet is the one such a grange never reads"
    assert who.key_serial == 3


# ---- the key serial ------------------------------------------------------------------

def test_a_grange_that_remembers_another_key_serial_says_which_and_the_call_is_signed_again_with_it(signed):
    g, who = signed(key_serial=4), lead()
    assert REAL_PUT(g.port, who, AGENTS).kind == "accepted"
    assert g.routes() == ["GET /v1/mesh/gossip", "GET /v1/mesh/gossip", "PUT /v1/statement"]
    assert g.serials() == [1, 4, 4] and g.refused == ["key_serial_mismatch"]
    assert g.statements[0]["key_serial"] == 4 and (who.key_serial, who.call_serial) == (4, 4)
    assert REAL_PUT(g.port, who, AGENTS).kind == "accepted"          # the next push asks nothing
    assert g.routes()[3:] == ["PUT /v1/statement"] and g.refused == ["key_serial_mismatch"]
    who.key_serial = None                                            # as after a refusal about the key
    assert REAL_PUT(g.port, who, AGENTS).kind == "accepted"
    assert g.serials()[4:] == [4, 4], "and an asking after that begins with the serial it named"


def test_a_key_signed_again_between_two_pushes_is_put_right_in_the_one_push(signed):
    g, who = signed(), lead()
    assert REAL_PUT(g.port, who, AGENTS).kind == "accepted"
    g.key_serial = 3                                                 # removed, and the same key signed again
    assert REAL_PUT(g.port, who, AGENTS).kind == "accepted"
    assert g.routes()[2:] == ["PUT /v1/statement", "GET /v1/mesh/gossip", "PUT /v1/statement"]
    assert g.serials()[2:] == [1, 3, 3], "the refusal of the put named the serial, so the asking was signed with it"
    assert g.refused == ["key_serial_mismatch"] and who.key_serial == 3 and g.statements[-1]["key_serial"] == 3


def test_a_grange_that_names_one_serial_and_then_another_is_not_asked_a_third_time(signed):
    serials = iter([2, 3, 4, 5, 6])
    g = signed(before=lambda n: setattr(g, "key_serial", next(serials)))
    reply = REAL_PUT(g.port, lead(), AGENTS)
    assert (reply.kind, reply.code, reply.reason) == ("refused", 401, "key_serial_mismatch")
    assert g.routes() == ["GET /v1/mesh/gossip"] * 2 and g.statements == []


# ---- what a refusal of the call comes to -----------------------------------------------

def test_a_grange_that_remembers_no_key_for_the_lead_agent_says_so_of_the_call(signed):
    g = signed()
    g.entry = False
    reply = REAL_PUT(g.port, lead(), AGENTS)
    assert (reply.kind, reply.code) == ("no key", 401)
    assert reply.problem == "no key for mira-barn in the group default"
    assert g.routes() == ["GET /v1/mesh/gossip"] and g.statements == [], "nothing is put where the asking was refused"
    g.entry = True                                   # a grange that had just started: its first repair brought it
    assert REAL_PUT(g.port, lead(), AGENTS).kind == "accepted"


def test_a_key_file_that_is_not_the_key_the_grange_remembers_fails_the_calls_signature(signed):
    g = signed(key_serial=2, public=OTHER_KEY)
    reply = REAL_PUT(g.port, lead(), AGENTS)
    assert (reply.kind, reply.code) == ("other key", 401)
    assert reply.problem == "another key for mira-barn in the group default (key serial 2)"
    assert g.refused == ["key_serial_mismatch", "signature_invalid"] and g.statements == []


def test_a_group_the_grange_does_not_carry_is_said_of_the_call_and_names_no_other_group(signed):
    g = signed(group="staging")
    reply = REAL_PUT(g.port, lead(), AGENTS)
    assert (reply.kind, reply.code, reply.problem) == ("no group", 401, "the group 'default'")
    assert len(g.calls) == 1, "it is not asked which group it does carry: it told the call that much"
    g = signed()
    g.superuser = False
    reply = REAL_PUT(g.port, lead(), AGENTS)
    assert reply.kind == "no group" and "with its super user's key" in reply.problem


@pytest.mark.parametrize("ahead_ms, words", [
    (5 * 60_000, "refuses the call as signed too long ago: its clock is 5 min ahead of this computer's"),
    (-2 * 3600_000, "refuses the call as signed too far ahead: its clock is 2 h behind this computer's"),
])
def test_a_call_refused_for_its_time_says_by_how_much_the_two_clocks_differ(signed, ahead_ms, words):
    g = signed()
    g.ahead_ms = ahead_ms
    reply = REAL_PUT(g.port, lead(), AGENTS)
    assert (reply.kind, reply.code, reply.problem) == ("clock", 401, words)
    assert len(g.calls) == 1
    status = grange.Reporter()
    status.done(reply, 0.0, g.port)
    assert status.words(True, "", 7788, 1.0) == f"On, but the grange on port 7788 {words}. Trying again every 20 s."


def test_a_put_refused_for_its_time_does_not_ask_about_the_key_again(signed):
    g, who = signed(key_serial=2), lead()
    assert REAL_PUT(g.port, who, AGENTS).kind == "accepted"
    g.ahead_ms = -10 * 60_000
    reply = REAL_PUT(g.port, who, AGENTS)
    assert reply.kind == "clock" and "its clock is 10 min behind this computer's" in reply.problem
    assert g.routes()[3:] == ["PUT /v1/statement"] and who.key_serial == 2
    g.ahead_ms = 0
    assert REAL_PUT(g.port, who, AGENTS).kind == "accepted" and g.routes()[4:] == ["PUT /v1/statement"]


def test_a_key_that_was_removed_is_shown_in_the_granges_words_and_not_signed_again(signed, caplog):
    g = signed(key_serial=2)
    g.removed = True
    with caplog.at_level(logging.INFO, logger="agent_farm.grange"):
        reply = REAL_PUT(g.port, lead(), AGENTS)
        grange.Reporter().done(reply, 0.0, g.port)
    assert (reply.kind, reply.code, reply.reason, reply.problem) == ("refused", 401, "key_removed", "refused: key removed")
    assert g.routes() == ["GET /v1/mesh/gossip"], "the serial it names is the removal's: nothing is signed under that"
    assert [r.getMessage() for r in caplog.records] == [
        f"agent-grange on port {g.port} refused the statement (401, key_removed)"]


def test_a_refusal_with_a_reason_not_known_here_is_shown_by_its_words(signed):
    g = signed(view=(401, {"error": "this grange wants\nsomething new", "refusal_reason": "something_new"}))
    reply = REAL_PUT(g.port, lead(), AGENTS)
    assert (reply.kind, reply.code, reply.reason, reply.problem) == \
        ("refused", 401, "something_new", "this grange wants something new")
    assert len(g.calls) == 1


def test_the_asking_that_tells_an_old_grange_from_a_group_not_carried_is_signed_too(signed):
    g = signed(view=(400, {"error": "which grange?"}))               # what a grange from before 1.2.0 says
    reply = REAL_PUT(g.port, lead(), AGENTS)
    assert g.routes() == ["GET /v1/mesh/gossip", "GET /v1/mesh"] and g.refused == []
    assert (reply.kind, reply.code, reply.problem) == ("refused", 400, "which grange?")


def test_a_serial_past_what_a_grange_takes_signs_no_call():
    who = lead()
    who.call_serial = grange_key.SERIAL_MAX + 1
    reply = REAL_PUT(1, who, AGENTS)                 # nothing is asked of that port, or of any
    assert (reply.code, reply.problem) == (None, "a serial or a time past what a grange takes")
