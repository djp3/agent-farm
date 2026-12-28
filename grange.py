"""
What agent-farm reports to agent-grange, the relay that carries each machine's session
status to the team's boards. agent-grange passes on whatever it is given and leaves the
choice of sessions to agent-farm, so the choice lives here: a list of regular expressions
in the settings, each on or off. A session is reported when its name matches a pattern
that is on. Matching is re.search, so a pattern matches anywhere in the name unless it is
anchored with ^ or $.

samples() draws a few strings a pattern matches, for the settings panel to show beside it.

The push (agent-grange's docs/requirements.md, 4.5 and 5.1): PUT
https://<address>:<port>/v1/statement with a statement, the whole list of agents, each with
github_account, agent_name and state, under the name of a lead agent and with that lead
agent's signature (grange_key.py). agent-farm is the lead agent for this computer's sessions.
The grange is the one on this computer, 127.0.0.1, unless the settings or the environment
name another (address.py): one whose port has been opened to other computers.
A grange keeps no timer for it: a statement says when it expires, and one that is not signed
again by then takes its sessions off every teammate's board. So a push goes on every change,
RESIGN_S after the last the grange took, and RETRY_S after one it did not. Only those three
strings of a session leave the machine. The account is the user's GitHub login, the name and
state are the session's as the monitor shows them. report() picks the agents on the UI thread
(reported() needs its timer there), Reporter decides when a push is due, and put_statement()
signs and sends it from a worker thread, after look() has asked the grange which key it
remembers for the lead agent. A key file that came with its entry file (grange_key.py) is
signed under the group and the key serial the entry gives (Lead), and one whose entry says
it is another agent's key signs nothing (fitting()).

Every call is signed, the two that only read as well as the put (_ask(); section 5.7 of
agent-grange's requirements): a grange whose port can be reached from other computers
answers nothing that does not carry the signature of a key it can check. The key is the lead
agent's own, the one its statements are signed with, so agent-farm holds no other.

And every call goes encrypted, to a grange that has proved the TLS key its address is held
to (grange_tls.py; section 5.8 of the requirements for 1.5.0). The caller of put_statement()
says which key that is, `held`: the hash a person confirmed for the address, "" when nobody
has. A grange that shows any other is sent nothing, and the Reply has the hash it showed
(NOT_CONFIRMED, KEY_CHANGED). There is no plain HTTP to fall back to, so a grange from before
1.5.0, which speaks nothing else, is too old.

Python's re has no time limit, and some patterns backtrack catastrophically: (a+)+b on a
long run of a's tries every way to split it. So every search here runs under a timer
(_time_limit): a pattern's examples get TIME_LIMIT_S in all, and so does each name it is
checked against. re's matching loop checks for signals, so the timer stops a runaway
search; a pattern that runs out of time has no examples, and counts as not matching.
Each name's answer for a pattern is remembered, running out of time included, so a slow
pattern costs its time once per name rather than on every snapshot; and report() spends at
most MATCH_BUDGET_S a snapshot on names it hasn't checked yet, leaving the rest for the
next one, so a burst of new names never holds the screen for long.
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import random
import re
import signal
import socket
import string
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import address
import grange_key
import grange_tls

from re import _constants as sre      # the parse tree re builds; stable in practice, and
from re import _parser as sre_parse   # samples() gives up quietly if it ever changes

PATTERN_MAX = 200       # characters in one pattern
SAMPLE_COUNT = 4        # samples shown for a pattern
SAMPLE_MAX = 40         # characters in one sample; a longer draw is dropped
REPEAT_EXTRA = 3        # a repeat draws at most this many past its minimum
TIME_LIMIT_S = 0.25     # for one pattern's examples, and for checking one name against it
DRAW_STEPS = 5000       # pieces of a pattern the drawer may visit, across all of its draws
MATCH_BUDGET_S = 0.1    # report()'s time for names not checked yet; the rest wait a snapshot
DECIDED_MAX = 4096      # remembered (pattern, name) answers; past it they are all forgotten

HOST = "127.0.0.1"      # where a grange serves its API: its own computer, unless its port is opened further
DEFAULT_PORT = 7788     # GRANGE_PORT in the grange's .env
PROTO = 3               # the protocol of agent-grange 1.2.0, the first that takes a statement
LIFETIME_S = 300.0      # how long a statement stands: its sessions leave the boards this long after the last
RESIGN_S = 100.0        # a statement the grange took is signed again after this, a third of its life (R4.20)
RETRY_S = 20.0          # and one it did not take is tried again after this
FAREWELL_S = 30.0       # the life of the empty statement that turning reporting off sends
QUIT_LIMIT_S = 1.0      # and the time that statement gets on the way out, when agent-farm quits
LEFT = "nothing is signed after the statement on the way out"    # Reply.problem for a push it overtook
AHEAD_MAX_MS = 100 * 365 * 86_400_000   # no statement serial is signed further past this computer's clock: 100 years
AHEAD = ("the grange names a serial over 100 years ahead of this computer's clock, "
         "and nothing is signed past that")                      # Reply.problem for a push not signed for it
TIMEOUT_S = 3.0         # for one request in all: connecting, sending and the whole answer
LOOKUP_GRACE_S = 0.25   # past that, how long a request to a host's name is waited for before it is given up
FIRST_KEY_SERIAL = 1    # of the first key a super user signs: what a call is signed with before a grange has said
FIELD_MAX = 256         # bytes in each string the grange accepts
AGENTS_MAX = 200        # agents in one statement
REPLY_MAX = 64 * 1024   # bytes of an answer read, for its {"error": ...}
VIEW_MAX = 1024 * 1024  # bytes of what a grange holds of a lead agent: a key entry and a statement at most
# Reply.kind. The history file holds them, so one is never renamed.
KINDS = ("accepted", "out of date", "not running", "no answer", "refused",
         "too old", "no group", "no key", "other key", "clock")
# And the two for a grange that is not held to the TLS key it showed: nobody has confirmed one
# for its address, or another was confirmed. Nothing was sent, and nothing is until a person has
# seen to it, so these are no answers of the grange's and are never in the history.
NOT_CONFIRMED, KEY_CHANGED = "not confirmed", "key changed"
NO_TLS = "does not speak TLS"           # one that is "too old", or no grange: this is all that is known of it
# Why a grange refused, as it says it (agent-grange's R5.42): a code under REASON beside the
# words under "error", with each number the refusal speaks of in a field of its own. These
# are the ones a statement or a view can get that agent-farm does something about; any
# other is shown by its words.
REASON = "refusal_reason"
GROUP_NOT_CARRIED = "group_not_carried"             # with "groups", the names it does carry
GROUP_WITHOUT_KEY = "group_without_superuser_key"
NO_KEY_ENTRY = "no_key_entry"
KEY_SERIAL_MISMATCH = "key_serial_mismatch"         # with "key_serial_remembered"
SIGNATURE_INVALID = "signature_invalid"
EXPIRED = "expired"                                 # these two with "expires_at" and "grange_clock"
TOO_FAR_AHEAD = "expires_too_far_ahead"
NOT_NEWER = "not_newer"                             # with "key_serial_taken" and "statement_serial_taken"
# Why a grange of 1.3.0 refuses a call for its signature (401), before it looks at what was
# asked. Those above that are about the group or the key come this way too, with that status.
SIGNED_TOO_LONG_AGO = "signed_too_long_ago"         # these two with "signed_at" and "grange_clock"
SIGNED_TOO_FAR_AHEAD = "signed_too_far_ahead"
NOT_SIGNED = 401                                    # the status of every such refusal
ABOUT_THE_KEY = (NO_KEY_ENTRY, KEY_SERIAL_MISMATCH, SIGNATURE_INVALID)    # what the grange holds is not what was thought
SETTLED = (GROUP_NOT_CARRIED, GROUP_WITHOUT_KEY, EXPIRED, TOO_FAR_AHEAD)  # nothing about the key to ask again
GROUPS_SHOWN = 4                                    # names of the groups a grange carries, in a status
HISTORY_KEEP_S = 25 * 3600   # the chart's day, and an hour to spare
HISTORY_SAVE_S = 60.0        # a span that only grows is saved at most this often
# A GitHub login: letters, digits and single hyphens or underscores, not at either end, at most
# 39 characters. The underscore is for Enterprise Managed Users, whose logins are
# handle_shortcode (mira_acme); refused, their sessions could never be reported.
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|[-_](?=[A-Za-z0-9])){0,38}")
_CODE = re.compile(r"[a-z]+(?:_[a-z]+)*")      # a refusal's reason, when it is one: _reason()

log = logging.getLogger("agent_farm.grange")

_ANY = string.ascii_lowercase + string.digits                   # what . draws from
_POOL = _ANY + string.ascii_uppercase + "-_ ."                  # a class draws from these first
_REPEATS = {sre.MAX_REPEAT, sre.MIN_REPEAT, getattr(sre, "POSSESSIVE_REPEAT", sre.MAX_REPEAT)}
_EMPTY = {sre.AT, sre.ASSERT, sre.ASSERT_NOT}                   # take no characters


def check(pattern: str) -> str | None:
    """Why a pattern can't be used, or None when it can."""
    if not pattern.strip():
        return "empty"
    if len(pattern) > PATTERN_MAX:
        return f"longer than {PATTERN_MAX} characters"
    try:
        re.compile(pattern)
    except Exception as e:          # usually re.error ("missing ), unterminated subpattern at
        return str(e)               # position 0"); OverflowError for a{9999999999}; whatever it
    return None                     # is, the pattern can't be used and typing it mustn't crash


def clean(entries: object) -> list[dict]:
    """The settings file's list as {"pattern": str, "enabled": bool} entries. Anything else
    is dropped. A pattern that doesn't compile is kept, so a hand edit survives the next
    save, but it never matches. An entry without "enabled" is on."""
    out = []
    for e in entries if isinstance(entries, list) else []:
        if isinstance(e, dict) and isinstance(e.get("pattern"), str) and e["pattern"]:
            enabled = e.get("enabled", True)
            out.append({"pattern": e["pattern"], "enabled": enabled if isinstance(enabled, bool) else True})
    return out


@lru_cache(maxsize=256)
def _compiled(pattern: str) -> re.Pattern | None:
    return None if check(pattern) else re.compile(pattern)


def _on_main_thread() -> bool:
    return threading.current_thread() is threading.main_thread()


class _TooSlow(BaseException):
    """The time limit ran out. A BaseException, so no `except Exception` on the way swallows it."""


@contextmanager
def _time_limit(seconds: float):
    """Raise _TooSlow in the block once `seconds` have passed. The timer is SIGALRM, which
    only the main thread receives (the UI runs there); on any other thread the block can't
    be bounded, so _TooSlow comes at once and the caller takes its safe answer. Not nestable."""
    if not _on_main_thread():
        raise _TooSlow
    armed = True

    def on_alarm(_signum, _frame):
        if armed:                       # a signal that lands after the block has ended is ignored
            raise _TooSlow

    previous = signal.signal(signal.SIGALRM, on_alarm)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        armed = False
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous if previous is not None else signal.SIG_DFL)


_slow_warned: set[str] = set()
_decided: dict[tuple[str, str], bool] = {}      # (pattern, name) -> matched; too slow is False


def _search(pattern: str, rx: re.Pattern, name: str) -> bool:
    """Whether rx finds a match in the name within TIME_LIMIT_S; too slow counts as no, and the
    pattern is logged once, without the name. Remembered, so each name costs this once."""
    key = (pattern, name)
    hit = _decided.get(key)
    if hit is not None:
        return hit
    try:
        with _time_limit(TIME_LIMIT_S):
            hit = rx.search(name) is not None
    except _TooSlow:
        if not _on_main_thread():
            return False                # it couldn't be timed here; the main thread may manage it
        if pattern not in _slow_warned:
            _slow_warned.add(pattern)
            log.warning("agent-grange pattern %r took over %.2fs on a session name; "
                        "counted as not matching", pattern, TIME_LIMIT_S)
        hit = False
    if len(_decided) >= DECIDED_MAX:
        _decided.clear()
    _decided[key] = hit
    return hit


def _matches(name: str, entries: list[dict], deadline: float | None = None) -> bool | None:
    """Whether a pattern that is on matches the name; None when the answer needs a search not
    made yet and the deadline (time.monotonic()) has passed."""
    for e in entries:
        rx = _compiled(e["pattern"]) if e["enabled"] else None
        if rx is None:
            continue
        if deadline is not None and (e["pattern"], name) not in _decided and time.monotonic() >= deadline:
            return None
        if _search(e["pattern"], rx, name):
            return True
    return False


def reported(name: str, entries: list[dict]) -> bool:
    """Whether a session with this name goes to agent-grange: a pattern that is on matches it.
    A pattern that takes longer than TIME_LIMIT_S on the name counts as not matching, so a
    slow pattern never reports a session by accident (it is logged once, without the name)."""
    return _matches(name, entries) is True


# ---- the push --------------------------------------------------------------------

def gh_login() -> str:
    """The GitHub login gh is signed in with on github.com, or "" when there is none. Only
    the `user:` line under github.com in gh's hosts.yml is read: the file can hold a token
    too, and no other line is kept or logged."""
    base = os.environ.get("GH_CONFIG_DIR") or \
        Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "gh"
    try:
        text = (Path(base) / "hosts.yml").read_text(errors="replace")
    except (OSError, ValueError):
        return ""
    host = ""
    for line in text.splitlines():
        if line[:1] not in ("", " ", "\t", "#"):
            host = line.split(":", 1)[0].strip().strip("\"'")
        elif host == "github.com":
            m = re.fullmatch(r"[ ]{2,4}user:\s*([\"']?)([^\"'\s]+)\1\s*", line)
            if m and LOGIN.fullmatch(m[2]):
                return m[2]
    return ""


def _fit(s: str) -> str:
    """s as valid text of at most FIELD_MAX bytes of UTF-8, cut at a character boundary. A lone
    surrogate (a name taken from bytes that weren't UTF-8) becomes "?": it can't be encoded,
    and the push would fail on every try."""
    return s.encode("utf-8", "replace")[:FIELD_MAX].decode("utf-8", "ignore")


def report(sessions, entries: list[dict], owner: str,
           budget: float = MATCH_BUDGET_S) -> tuple[list[dict], int]:
    """The statement's agents: one per session whose name a pattern that is on matches, in the
    order given, each with exactly github_account, agent_name and state; and how many sessions
    matched. Past AGENTS_MAX the rest are left out, since the grange would refuse the whole
    list. A session without a name is never sent: a board finds the pull request from the name.
    Names not checked yet get `budget` seconds in all (and a slow search its TIME_LIMIT_S
    past it); one still unchecked then is left out until a later call has checked it.
    `sessions` are anything with .name and .status. Call it on the main thread (reported())."""
    deadline = time.monotonic() + budget
    picked = [s for s in sessions if s.name
              and not (getattr(s, "is_codex", False) and s.status == "unknown")
              and _matches(s.name, entries, deadline)]
    agents = [{"github_account": _fit(owner), "agent_name": _fit(s.name), "state": _fit(s.status)}
              for s in picked[:AGENTS_MAX]]
    return agents, len(picked)


@dataclass(frozen=True)
class Reply:
    """How one push went: the HTTP status, or None when nothing answered; what went wrong in a
    few words ("" when the grange took the statement); and `found`, the kind of trouble when
    it took a look at what the grange holds to tell (the status alone says "refused").
    `reason` is the grange's code for a refusal shown in its own words, which is what the log
    has of one: the words are for the status line, and can name the lead agent. `shown` is the
    hash of the TLS key a grange showed that is not held to it (NOT_CONFIRMED, KEY_CHANGED)."""
    code: int | None
    problem: str = ""
    found: str = ""
    reason: str = ""
    shown: str = ""

    @property
    def kind(self) -> str:
        """The reply's sort, one of KINDS, for the status line; the log notes only a change of kind."""
        if self.found:
            return self.found
        if self.code == 204:
            return "accepted"
        if self.code == 503:
            return "out of date"
        if self.code is None:
            return "not running" if self.problem == "not running" else "no answer"
        return "refused"


def again_in(kind: str) -> float:
    """How long after an answer of this kind the next push is due, when the list stays the same."""
    return RESIGN_S if kind == "accepted" else RETRY_S


def _said(data: bytes) -> dict:
    """The JSON object of an answer, or {} when it is not one."""
    try:
        said = json.loads(data)
    except Exception:
        return {}
    return said if isinstance(said, dict) else {}


def _words(said: dict) -> str:
    """The "error" of a refusal, made safe to show on one line."""
    e = said.get("error")
    return " ".join(e.split())[:200] if isinstance(e, str) else ""


def _reason(said: dict) -> str:
    """The code a refusal gives for why (REASON), when it is shaped like one, else "": lowercase
    letters and underscores, as every code of agent-grange's is. It is a name for a rule, never
    for a person, a lead agent or a group, so it can go where the words can't."""
    r = said.get(REASON)
    return r if isinstance(r, str) and _CODE.fullmatch(r) else ""


def _call(port: int, method: str, path: str, body: bytes | None = None,
          most: int = REPLY_MAX, limit: float | None = None, host: str = HOST,
          signed: dict[str, str] | None = None, held: str = "") -> tuple[int | None, bytes, str]:
    """One request to the grange at `host`: (status, up to `most` + 1 bytes of the answer, its
    reason), or (None, b"", what went wrong). A grange that isn't running or doesn't answer is
    an answer like any other. What it raises is grange_tls.Stopped alone: the grange is not
    held to the key it showed, `held` being the hash its address is held to, or it does not
    speak TLS, and nothing was sent. http.client rather than urllib, so no proxy setting can
    route it anywhere else; a bytes body always goes with Content-Length, never chunked.
    `signed` is the headers that sign the call (grange_key.call_headers).

    `limit` (TIMEOUT_S when none is given) bounds the whole request, not just each wait: the
    connecting, the handshake, the sending and the whole answer have that time between them,
    so a grange that answers a byte at a time can't hold the push (and so every push after
    it, one being out at a time). The addresses of a name share it too (_Connection), so one
    that gives no answer leaves time for the next.

    A host's name has to be looked up before there is a connection to give up on, and the
    system's lookup takes as long as it takes: half a minute, where the name server does not
    answer. So a request to a name runs on a thread of its own, and is given up when the
    limit has passed. The thread ends by itself, and whatever it gets then is dropped: a name
    found, or a connection made, after the limit has passed is sent nothing (_request()). An
    IP address is looked up nowhere, and its request runs here."""
    limit = TIMEOUT_S if limit is None else limit
    if address.is_number(host):
        return _request(host, port, method, path, body, most, limit, signed, held)
    got: list[tuple[int | None, bytes, str] | grange_tls.Stopped] = []

    def ask() -> None:
        try:
            got.append(_request(host, port, method, path, body, most, limit, signed, held))
        except grange_tls.Stopped as e:         # raised again below, on the thread that asked
            got.append(e)

    asking = threading.Thread(target=ask, name="grange-call", daemon=True)
    asking.start()
    asking.join(limit + LOOKUP_GRACE_S)
    if not got:
        return None, b"", f"no answer in {limit:g} s"
    if isinstance(got[0], grange_tls.Stopped):
        raise got[0]
    return got[0]


class _Connection(http.client.HTTPConnection):
    """An encrypted connection to a grange that is held to one TLS key (grange_tls.connect()),
    which is all done before http.client is given it to send on.

    Its connecting gives the addresses of a host's name the call's time between them.
    http.client's own gives each address the whole of it, so a name whose first address gives
    no answer (an IPv6 address a firewall drops, beside an IPv4 one that works) has none left
    when the second is reached, and the grange there is never reported to. Here each address
    in turn gets an even share of what is left of the limit, which counts from before the name
    is looked up: the last gets all that remains, and one that fails at once (refused, no
    route) costs the others nothing. An address has failed too when what answers there does
    not show the key held to in its share of the time. Nothing has been sent to it, so the
    next is tried, and when none is left the call fails for what tells the most: another key,
    then no encryption, then whatever went wrong last.

    `wire` is the socket underneath, for _request() to close: http.client is done with the
    connection before it has read the answer."""
    default_port = http.client.HTTPS_PORT

    def __init__(self, host: str, port: int, limit: float, held: str) -> None:
        super().__init__(host, port, timeout=limit)
        self.until, self.held = time.monotonic() + limit, held
        self.wire: socket.socket | None = None

    def connect(self) -> None:
        found = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        failed: Exception | None = None
        for n, (family, kind, proto, _, where) in enumerate(found):
            now = time.monotonic()
            if now >= self.until:
                failed = failed if isinstance(failed, grange_tls.Stopped) else TimeoutError()
                break
            share = (self.until - now) / (len(found) - n)
            sock = None
            try:                            # with IPv6 turned off, there is no making a socket for it either
                sock = socket.socket(family, kind, proto)
                sock.settimeout(share)
                sock.connect(where)
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)     # as http.client sets it
                except OSError:
                    pass
                self.sock = grange_tls.connect(sock, self.held, self.until, now + share)
            except (OSError, grange_tls.Stopped) as e:
                if sock is not None:
                    sock.close()
                other_key = isinstance(e, grange_tls.NotHeld)
                if other_key and not self.held:     # nobody has confirmed one: the first shown is the one to ask about
                    raise
                if not isinstance(failed, grange_tls.Stopped) or \
                        (other_key and not isinstance(failed, grange_tls.NotHeld)):
                    failed = e
                continue
            self.wire = sock
            return
        raise failed or OSError("no address to connect to")


def _request(host: str, port: int, method: str, path: str, body: bytes | None, most: int, limit: float,
             signed: dict[str, str] | None, held: str) -> tuple[int | None, bytes, str]:
    """_call()'s request, on whichever thread it runs."""
    conn = _Connection(host, port, limit, held)
    headers = {"Connection": "close", **(signed or {})}
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        # Nothing is sent once the limit has passed, however long the lookup and the connecting
        # took: every step from the connecting on is held to the same moment (conn.until). By
        # then the call has been answered as one that got no answer, or is about to be, and a
        # statement sent after that would stand at a grange the status calls unreached.
        conn.connect()
        conn.request(method, path, body=body, headers=headers)
        r = conn.getresponse()
        data = r.read(most + 1)
    except ConnectionRefusedError:
        return None, b"", "not running"
    except socket.gaierror:             # the system's words for it differ, and say less
        return None, b"", "no address for that name"
    except (OSError, http.client.HTTPException, ValueError) as e:   # ValueError: a port out of range
        if isinstance(e, TimeoutError):
            return None, b"", f"no answer in {limit:g} s"
        return None, b"", getattr(e, "strerror", None) or type(e).__name__
    finally:
        conn.close()
        if conn.wire is not None:
            conn.wire.close()
    return r.status, data, r.reason or ""


@dataclass(frozen=True)
class Held:
    """What a grange holds of one lead agent: the serial and the public key of the key entry
    it remembers, and the serial of the newest statement it has taken under that key, 0 when
    it has taken none."""
    key_serial: int
    public_key: str
    statement_serial: int


def _whole(n: object) -> bool:
    return isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= grange_key.SERIAL_MAX


def _json(code: int | None, data: bytes, most: int) -> dict | None:
    """A 200 answer's JSON object, or None for anything else."""
    if code != 200 or len(data) > most:
        return None
    try:
        said = json.loads(data)
    except Exception:
        return None
    return said if isinstance(said, dict) else None


def _ask(port: int, lead: Lead, key_serial: int, method: str, path: str, body: bytes | None = None,
         most: int = REPLY_MAX, limit: float | None = None, host: str = HOST,
         held: str = "") -> tuple[int | None, bytes, str, int]:
    """One call to the grange, signed as the lead agent under the key serial given (R5.44):
    _call()'s answer, and the time the call was signed, in milliseconds, which is what a
    grange's refusal of a call for its time is measured from. Every call goes this way, the
    ones that only read as well. Raises what _call() does, and nothing else."""
    signed_at = int(time.time() * 1000)
    try:
        signed = grange_key.call_headers(lead.key, lead.group, lead.lead_agent, key_serial, signed_at, method,
                                         path, body)
    except ValueError:
        return None, b"", "a serial or a time past what a grange takes", signed_at
    return *_call(port, method, path, body, most, limit, host, signed, held), signed_at


def look(port: int, lead: Lead, limit: float | None = None, host: str = HOST, held: str = "") -> Held | Reply:
    """Ask the grange what it holds of the lead agent: GET /v1/mesh/gossip, which answers
    with the key entry it remembers and the serials of the newest statement it has taken
    (agent-grange's R5.36). Asking changes nothing there. A Reply when there is nothing to
    sign against, its kind saying why: the grange is not running, out of date or too old, it
    does not carry the group, or it remembers no key for the lead agent. Raises what _call()
    does, and nothing else.

    The asking is a call, and signed like any other, under a key serial: the one this grange
    last named (`lead.call_serial`), which before it has named any is that of a first key. A
    grange of 1.3.0 that remembers another serial says which, and the call is signed again
    with that, once. An older grange passes the serial over, and what it answers gives it."""
    group, lead_agent = lead.group, lead.lead_agent
    path = f"/v1/mesh/gossip?lead_agent={lead_agent}&group={group}"
    serial = lead.call_serial
    for again in (True, False):
        code, data, problem, signed_at = _ask(port, lead, serial, "GET", path, most=VIEW_MAX, limit=limit,
                                              host=host, held=held)
        remembered = _said(data).get("key_serial_remembered") if code == NOT_SIGNED else None
        if not (again and _said(data).get(REASON) == KEY_SERIAL_MISMATCH and _whole(remembered)
                and remembered >= 1 and remembered != serial):
            break
        serial = lead.call_serial = remembered
    if code is None or code == 503:
        return Reply(code, problem if code is None else "")
    said = _json(code, data, VIEW_MAX)
    if said is None:
        if code == 200:                 # whatever answers on that port, it is not saying what a grange says
            return Reply(None, grange_tls.NOT_A_GRANGES)
        refusal = _said(data)
        if code == NOT_SIGNED:
            return _not_signed(lead, refusal, serial, _words(refusal) or problem, signed_at)
        if refusal.get(REASON) == GROUP_NOT_CARRIED:
            return Reply(code, f"the group {_shown(group)}{_carried(refusal)}", found="no group")
        return _why_not(port, lead, serial, code, _words(refusal) or problem, limit, _reason(refusal), host,
                        held)
    about = said.get("group")
    if not _whole(said.get("proto")) or said["proto"] < PROTO or not isinstance(about, dict):
        return Reply(code, found="too old")
    if about.get("group_superuser_public_key_hash", "") is None:    # it has the group, and no key to check with
        return Reply(code, _no_superuser_key(group), found="no group")
    entries = about.get("key_entries")
    for e in entries if isinstance(entries, list) else []:
        signed = e.get("signed") if isinstance(e, dict) else None
        if not isinstance(signed, dict) or signed.get("lead_agent") != lead_agent:
            continue
        serial, public = signed.get("key_serial"), signed.get("public_key")
        if not _whole(serial) or serial < 1 or not isinstance(public, str):
            continue
        digest = about.get("lead_agent_digest")
        newest = digest.get(lead_agent) if isinstance(digest, dict) else None
        taken = newest[1] if (isinstance(newest, list) and len(newest) == 2 and all(map(_whole, newest))
                              and newest[0] == serial) else 0
        return Held(serial, public, taken)
    return Reply(code, f"no key for {lead_agent} in the group {group}", found="no key")


def _not_signed(lead: Lead, said: dict, key_serial: int, words: str, signed_at: int) -> Reply:
    """What a grange's refusal of a call for its signature comes to (401; R5.46), from its
    reason. The checks come in one order on every route, so what a refusal says of the group
    and of the key is the same whatever was asked: this grange does not carry the group, or
    remembers no key for the lead agent, or remembers one that this key file's signature
    does not check against, which is another key. One for the call's time says both clocks.
    Any other is shown by its words: a key that was removed, and a reason not known here."""
    reason = said.get(REASON)
    if reason == GROUP_NOT_CARRIED:
        return Reply(NOT_SIGNED, f"the group {_shown(lead.group)}{_carried(said)}", found="no group")
    if reason == GROUP_WITHOUT_KEY:
        return Reply(NOT_SIGNED, _no_superuser_key(lead.group), found="no group")
    if reason == NO_KEY_ENTRY:
        return Reply(NOT_SIGNED, f"no key for {lead.lead_agent} in the group {lead.group}", found="no key")
    if reason == SIGNATURE_INVALID:
        return Reply(NOT_SIGNED, f"another key for {lead.lead_agent} in the group {lead.group} "
                                 f"(key serial {key_serial})", found="other key")
    if reason in (SIGNED_TOO_LONG_AGO, SIGNED_TOO_FAR_AHEAD):
        return Reply(NOT_SIGNED, _clocks(reason, said.get("grange_clock"), signed_at), found="clock")
    return Reply(NOT_SIGNED, words, reason=_reason(said))


def _why_not(port: int, lead: Lead, key_serial: int, code: int, problem: str, limit: float | None = None,
             reason: str = "", host: str = HOST, held: str = "") -> Reply:
    """Why a grange that gave no reason would not show what it holds. A 1.2.0 grange that does
    not carry the group says so with a reason (look() has dealt with that); one from before
    the reasons answers 404 for it, but so does one from before the route, and one from before
    1.2.0 answers 400 for want of what it used to be asked. GET /v1/mesh tells them apart
    without reading anyone's English: it gives the protocol the grange speaks, and the group
    it carries when it carries one."""
    group = lead.group
    c, data, _, _ = _ask(port, lead, key_serial, "GET", "/v1/mesh", most=VIEW_MAX, limit=limit, host=host,
                         held=held)
    mesh = _json(c, data, VIEW_MAX)
    if c == 404 or (mesh is not None and (not _whole(mesh.get("proto")) or mesh["proto"] < PROTO)):
        return Reply(code, found="too old")
    carried = mesh.get("group") if mesh is not None else None
    if code == 404 or (isinstance(carried, str) and carried != group):
        named = (f" (it carries {_shown(carried)})"
                 if isinstance(carried, str) and carried != group else "")
        return Reply(code, f"the group {_shown(group)}{named}", found="no group")
    return Reply(code, problem, reason=reason)


def _shown(name: str) -> str:
    """A group's name as a grange gave it, safe on one line."""
    return repr(name if grange_key.ID.fullmatch(name) else "?")


def _carried(said: dict) -> str:
    """The groups a refusal says the grange does carry, as " (it carries 'a' and 'b')"; ""
    when it names none."""
    names = said.get("groups")
    names = [_shown(n) for n in names if isinstance(n, str)] if isinstance(names, list) else []
    if not names:
        return ""
    shown, more = names[:GROUPS_SHOWN], len(names) - GROUPS_SHOWN
    last = f"{more} more" if more > 0 else shown.pop()
    return f" (it carries {', '.join(shown) + ' and ' if shown else ''}{last})"


def _no_superuser_key(group: str) -> str:
    """A grange that has the group and no super user key for it: what it "does not carry"."""
    return f"the group {_shown(group)} with its super user's key, so it takes nothing in that group"


class Lead:
    """The lead agent agent-farm speaks as: its group, its id and its key, and what the grange
    has said of them. One push is out at a time (Reporter), on its worker thread; the statement
    on the way out, when agent-farm quits, is signed on the thread that draws, and a push may
    be out just then. So a serial is chosen and signed under `_lock`, as one step, and once
    the last statement is signed (`left`) nothing else is: see put_statement().

    A key that came with its entry file (Key.entry) is a key for the group that entry gives,
    under the serial it gives: the group is the entry's, whatever was passed, and the first
    call is signed with that serial. fitting() has turned away a key whose entry names
    another agent than `lead_agent`. A grange still says which serial it remembers."""

    def __init__(self, group: str, lead_agent: str, key: grange_key.Key) -> None:
        entry = key.entry
        self.group, self.lead_agent, self.key = (entry.group if entry else group), lead_agent, key
        self.key_serial: int | None = None      # of the key's entry, once the grange has been asked
        # What a call is signed with meanwhile: the last a grange named, and before it has named
        # any, the entry file's, or a first key's when there is no entry file.
        self.call_serial = entry.key_serial if entry else FIRST_KEY_SERIAL
        self.last_serial = 0                    # the statement serial last signed
        self.left = False                       # the statement on the way out is signed: no other is
        self._lock = threading.Lock()


def put_statement(port: int, lead: Lead, agents: list[dict], stands_s: float = LIFETIME_S,
                  limit: float | None = None, last: bool = False, host: str = HOST, held: str = "") -> Reply:
    """Sign the list as the lead agent's statement, to stand for `stands_s` seconds, and put
    it to the grange at `host`, this computer's unless another is named; say how it went
    (_put()). Never raises: every way it can go wrong is an answer. `held` is the hash of the
    TLS key a person confirmed for that address and port, "" when none has been.

    Each request makes a connection of its own, so the grange proves its key at every one. One
    that shows another key than `held` is sent nothing, and the answer says so and has the
    hash of the key it showed. What the grange before said of the lead agent's key says
    nothing of whatever answers now, so the next push begins by asking."""
    try:
        return _put(port, lead, agents, stands_s, limit, last, host, held)
    except grange_tls.NotHeld as e:
        lead.key_serial = None
        return Reply(None, str(e), found=KEY_CHANGED if e.held else NOT_CONFIRMED, shown=e.shown)
    except grange_tls.NotEncrypted:         # a grange from before 1.5.0, or the port of something else
        lead.key_serial = None
        return Reply(None, NO_TLS, found="too old")


def _put(port: int, lead: Lead, agents: list[dict], stands_s: float, limit: float | None, last: bool,
         host: str, held: str) -> Reply:
    """put_statement()'s work. Raises what _call() does, and nothing else.

    The statement names the serial of the key that signed it, which is the grange's to say:
    the first push, and the one after any the grange would not take for its key, begins by
    asking what the grange holds (look()). That also catches a key file that is not the key
    the grange remembers before anything is signed with it. The statement's own serial has
    only to rise (R4.19): it is the time in milliseconds, or one past the last signed or the
    newest the grange has taken, whichever is highest, so a restart, a clock set back and a
    grange that has taken a later one are all the same case.

    What a grange says it has taken is its word, unsigned, and when the grange is on another
    computer anyone on the way can say it instead. Signed past on trust, one answer naming a
    serial just short of the largest there is (grange_key.SERIAL_MAX) would have this lead
    agent sign the last serials it has, and a grange that took one of them would take nothing
    later under the key: only a new key would let it report again. So no serial is signed
    further than AHEAD_MAX_MS past this computer's clock. That leaves room for any clock that
    was once wrong, and the serials run to some 285,000 years. Such a push is answered with
    AHEAD, what the grange named is not kept, and the next push begins by asking again.

    The put is a call, and signed as one beside the statement's own signature (_ask()),
    under the same key serial. A grange checks the call first, and refuses it with 401 for
    what it would have refused the statement for: its group, its key, its time.

    A refusal says why as a code (_refused()). Two kinds are put right here and now, once,
    so that they never reach the status line: a grange that has taken a later statement says
    which, and the next is signed past it; and one that names another key serial, or no key,
    or a signature that does not check, is asked again what it holds, which either gives the
    serial to sign with or says the key file is not the grange's key.

    `last` marks the statement on the way out, when agent-farm quits. It is signed on the
    thread that draws, perhaps while a push is out on its worker, and nothing is signed as
    this lead agent after it. Otherwise a push the grange takes second, and so refuses as
    not newer, would be signed again past the last statement, and the sessions it lists would
    be back on the boards for as long as it stands. Such a push is answered with LEFT."""
    taken, key_serial = 0, lead.key_serial      # the serial is this call's own: the other thread may forget it
    for last_try in (False, True):
        if key_serial is None:
            known = look(port, lead, limit, host, held)
            if isinstance(known, Reply):
                return known
            if known.public_key != lead.key.public:
                return Reply(200, f"another key for {lead.lead_agent} in the group {lead.group} "
                                  f"(key serial {known.key_serial})", found="other key")
            key_serial = lead.key_serial = lead.call_serial = known.key_serial
            taken = max(taken, known.statement_serial)
        with lead._lock:                        # one step, so that the last statement's serial is the highest
            if lead.left and not last:
                return Reply(None, LEFT)
            lead.left = lead.left or last
            now = int(time.time() * 1000)
            serial = max(now, lead.last_serial + 1, taken + 1)
            if serial > now + AHEAD_MAX_MS:     # only what a grange named can put it there
                lead.key_serial = None
                return Reply(None, AHEAD)
            try:
                body = grange_key.statement(lead.key, lead.group, lead.lead_agent, key_serial, serial,
                                            now + int(stands_s * 1000), agents)
            except ValueError:
                lead.key_serial = None
                return Reply(None, "a serial or a time past what a grange takes")
            lead.last_serial = serial
        code, data, problem, signed_at = _ask(port, lead, key_serial, "PUT", "/v1/statement", body,
                                              limit=limit, host=host, held=held)
        if code is None or code == 204:
            return Reply(code, problem if code is None else "")
        if code == 404:                     # no such route: a grange from before 1.2.0
            return Reply(code, found="too old")
        said = _said(data)
        reason, again = said.get(REASON), False
        if reason == KEY_SERIAL_MISMATCH and _whole(said.get("key_serial_remembered")) \
                and said["key_serial_remembered"] >= 1:
            lead.call_serial = said["key_serial_remembered"]    # the asking that comes next is signed with it
        if reason == NOT_NEWER and said.get("key_serial_taken") == key_serial \
                and _whole(said.get("statement_serial_taken")):
            taken, again = said["statement_serial_taken"], True     # sign past it
            if taken <= now + AHEAD_MAX_MS:     # one further ahead is not signed past, so not kept either
                with lead._lock:
                    lead.last_serial = max(lead.last_serial, taken)
        elif reason in ABOUT_THE_KEY or reason == NOT_NEWER:
            key_serial = lead.key_serial = None         # ask what it holds, and sign by that
            again = True
        elif reason not in SETTLED and code in (403, 409):
            lead.key_serial = None                      # no reason given, or one not known here: the
        if last_try or not again:                       # next push asks first
            if code == NOT_SIGNED:
                return _not_signed(lead, said, key_serial, _words(said) or problem, signed_at)
            return _refused(lead, code, said, _words(said) or problem, now)
    raise AssertionError("unreachable")     # the second try always returns


def _refused(lead: Lead, code: int, said: dict, words: str, signed_at: int) -> Reply:
    """What a refusal of a statement comes to, from its reason (agent-grange's R5.42). One
    with no reason, or a reason not known here, is shown by its words, as R5.42 asks."""
    reason = said.get(REASON)
    if reason == GROUP_NOT_CARRIED:
        return Reply(code, f"the group {_shown(lead.group)}{_carried(said)}", found="no group")
    if reason == GROUP_WITHOUT_KEY:
        return Reply(code, _no_superuser_key(lead.group), found="no group")
    if reason == NO_KEY_ENTRY:
        return Reply(code, f"no key for {lead.lead_agent} in the group {lead.group}", found="no key")
    if reason in (EXPIRED, TOO_FAR_AHEAD):
        return Reply(code, _clocks(reason, said.get("grange_clock"), signed_at), found="clock")
    return Reply(code, words, reason=_reason(said))


_FOR_ITS_TIME = {EXPIRED: "the list as already expired", TOO_FAR_AHEAD: "the list as expiring too far ahead",
                 SIGNED_TOO_LONG_AGO: "the call as signed too long ago",
                 SIGNED_TOO_FAR_AHEAD: "the call as signed too far ahead"}


def _clocks(reason: str, grange_clock: object, signed_at: int) -> str:
    """A statement refused for its time, or a call for the time it was signed, as the words
    after "the grange on port N": by how much the grange's clock and this computer's differ,
    which is what such a refusal means when the statement was signed a moment ago to stand
    five minutes, and the call a moment ago. The grange read its clock a moment after this
    computer read its own, which a difference of minutes is not about. Both times are
    milliseconds since 1970."""
    what = _FOR_ITS_TIME[reason]
    if not _whole(grange_clock):
        return f"refuses {what}: its clock and this computer's differ"
    apart = grange_clock - signed_at
    return (f"refuses {what}: its clock is {_span(abs(apart) / 1000)} "
            f"{'ahead of' if apart > 0 else 'behind'} this computer's")


def _span(seconds: float) -> str:
    """A length of time in its two largest units: 40 s, 12 min, 1 h 2 min, 3 d 4 h."""
    s = int(round(seconds))
    for size, unit, part, small in ((86400, "d", 3600, "h"), (3600, "h", 60, "min"), (60, "min", 1, "s")):
        if s >= size:
            rest = (s % size) // part
            return f"{s // size} {unit}" + (f" {rest} {small}" if rest else "")
    return f"{s} s"


def secret_name(group: str, lead_agent: str) -> str:
    """What the key file's passphrase is kept under in the system's store (Desktop.keep_secret)."""
    return f"grange-key/{group}/{lead_agent}"


def open_key(path: Path, typed: str = "", kept=None) -> tuple[grange_key.Key | None, grange_key.KeyProblem | None]:
    """Open the lead agent's key file, as (key, None) or (None, why not): with the passphrase
    typed this run when there is one, else with the one the system's store keeps. `kept` reads
    that one (it returns the forms it may come back in, as Desktop.read_secret does) and is
    called only when the file turns out to need a passphrase that `typed` isn't, so a file
    that is missing, or has none, never has the store asked. Reading the store and opening the
    file can each take a while: never on the thread that draws. The key comes with what the
    entry file beside it says of it, when there is one (Key.entry); fitting() holds it to that."""
    try:
        return grange_key.load(path, typed), None
    except grange_key.KeyProblem as e:
        problem = e
    for form in kept() if kept is not None and problem.kind in ("locked", "wrong passphrase") else ():
        if form and form != typed:
            try:
                return grange_key.load(path, form), None
            except grange_key.KeyProblem as e:
                problem = e
    return None, problem


def fitting(key: grange_key.Key | None, problem: grange_key.KeyProblem | None, group: str = "",
            lead_agent: str = "") -> tuple[grange_key.Key | None, grange_key.KeyProblem | None]:
    """open_key()'s answer, with a key that opened held to its entry file (grange_key.misfit):
    a read-only agent's key, or the key of another lead agent or group than `lead_agent` and
    `group` say, is (None, why not), before anything is signed with it or its passphrase is
    kept. A key with no entry file, and an answer that is already why not, pass as they are."""
    misfit = grange_key.misfit(key, group, lead_agent) if key is not None else None
    return (None, misfit) if misfit is not None else (key, problem)


def shown_path(path: Path | str) -> str:
    """A path as it is shown: with ~ for the home folder when it lies there."""
    where, home = str(path), str(Path.home())
    if where == home or where.startswith(home + os.sep):
        where = "~" + where[len(home):]
    return where


def not_ready(owner: str, lead_agent: str, path: Path | None = None,
              problem: grange_key.KeyProblem | None = None) -> str:
    """Why nothing can be signed yet, as the words after "On, but"; "" when there is an owner,
    a lead agent id and a key. `problem` is what opening the key file at `path` came to."""
    if not owner:
        return "nothing is sent until there is a GitHub login to send as the owner."
    if not lead_agent:
        return ("nothing is sent until this computer has a lead agent id: the name its sessions "
                "go under, which your group's super user makes a key for.")
    if problem is None:
        return ""
    where = shown_path(path)
    if problem.kind == "missing":
        return (f"there is no key file at {where}. Your group's super user makes one "
                "(make new-key in agent-grange) and sends it to you.")
    if problem.kind == "locked":
        return f"the key file {where} needs its passphrase."
    if problem.kind == "wrong passphrase":
        return f"the passphrase given for the key file {where} does not open it."
    if problem.kind == "unsupported":       # the file is a good key: it is this copy that cannot use one
        return f"this copy of agent-farm cannot sign: {problem}."
    return f"the key file {where} cannot be used: {problem}."


def not_held(held: str, port: int, host: str = HOST) -> str:
    """Why nothing is sent to a grange that is not held to the TLS key it showed, as the words
    after "On, but", like not_ready()'s. `held` is the hash confirmed for it, "" when none has
    been. The key goes by the name of fingerprint wherever a person reads of it: the lead
    agent's key is a "key" on the same screen."""
    if held:
        return f"nothing is sent: {the_grange(port, host)} shows another fingerprint than the one confirmed for it."
    return f"nothing is sent until you confirm the fingerprint that {the_grange(port, host)} shows."


def the_grange(port: int, host: str = HOST) -> str:
    return f"the grange {'on' if address.is_here(host) else 'at'} {place(port, host)}"


def place(port: int, host: str = HOST) -> str:
    """Where a grange is, as the status line names it: by its port alone on this computer,
    as it always was, and by its address and port anywhere else."""
    return f"port {port}" if address.is_here(host) else address.written(host, port)


def logged(port: int, host: str = HOST) -> str:
    """The same for the log, which has no address of another computer: a host's name can hold
    a person's, and the settings say which it is."""
    return f"on port {port}" if address.is_here(host) else f"on another computer, port {port}"


class Reporter:
    """When to push, decided on the UI thread. Give next_push() each snapshot's agents (None
    while reporting is off, or while there is nothing to sign with): it returns the list to
    sign and send now, or None. Give done() the answer. Times are the clock's (time.time()),
    because a statement expires by the clock: after the computer has slept, the time that
    passed counts.

    One push is out at a time, so they reach the grange in the order they were made. A push
    is due when the list changed in any way but order (a grange holds a reordered list to be
    the same one), RESIGN_S after one the grange took, so that the statement is signed again
    well before it expires, or RETRY_S after one it did not take, answered or not: a grange
    that is down is tried again on that schedule. That schedule holds however the list
    changes meanwhile: with sessions changing state every second, a grange that takes nothing
    would otherwise be asked every second. But the first statement a grange does not take
    after taking one does not start it: the one it took still stands there, with the list as
    it was, so a list that changes is tried once more at once, and the schedule holds from
    that try if it is not taken either. All of it rides on the snapshots, so a
    monitor that stops taking them stops signing, and its sessions leave the boards when the
    last statement expires. Turning reporting off sends one empty list, for the caller to
    give a short life, so the boards drop these sessions at once."""

    def __init__(self) -> None:
        self.sent: tuple | None = None      # the last list sent, as _key(); None while off
        self.last_try = float("-inf")
        self.out = False                    # a push is on its way
        self.reply: Reply | None = None     # the last answer, and when it came
        self.reply_at = 0.0
        self.first_miss = False             # the last answer is the first miss since a statement was taken
        self.count = 0                      # agents in the last push answered
        self.matched = 0                    # sessions that matched for it (more past AGENTS_MAX)
        self._out_counts = (0, 0)           # the same for the push on its way, until its answer

    @staticmethod
    def _key(agents: list[dict]) -> tuple:
        return tuple(sorted((a["github_account"], a["agent_name"], a["state"]) for a in agents))

    def next_push(self, agents: list[dict] | None, now: float, matched: int = 0) -> list[dict] | None:
        if self.out:
            return None
        if agents is None:                  # off
            if not self.sent:               # nothing of ours on the boards
                self.sent = None
                return None
            self.sent, agents, matched = None, [], 0
        else:
            key = self._key(agents)
            if self.sent is None:           # just turned on: an answer from before says nothing now
                self.reply = None
            wait = again_in(self.reply.kind) if self.reply is not None else RETRY_S
            # A list that changed goes at once to a grange that took the last one, and once to
            # one that took the one before and not the last: what it took still stands there,
            # with the list as it was, and one answer that did not come is no sign of more.
            # A grange that has missed twice running, or has taken nothing, is tried no sooner
            # for a change: each try costs it an answer, often a look at what it holds as well.
            held_off = self.reply is not None and self.reply.kind != "accepted" and not self.first_miss
            if (key == self.sent or held_off) and 0 <= now - self.last_try < wait:    # below 0: the clock was set back
                return None
            self.sent = key
        self.out, self.last_try = True, now
        self._out_counts = (len(agents), max(matched, len(agents)))
        return agents

    def moved(self) -> None:
        """The grange reported to is another one now, and what the last one answered says
        nothing of it. What was sent to the last one may still stand there: the caller takes
        it back as turning off does, with the empty list of next_push(None), and the list
        after that is the first for the grange now named, which goes at once."""
        self.reply, self.first_miss = None, False

    def dropped(self) -> None:
        """A push has come back that is of no account now: it went to a grange that is no
        longer the one reported to."""
        self.out = False

    def unsent(self) -> None:
        """A push has come back unsent: the grange showed another TLS key than the one it is held
        to. When it is tried again is the caller's to say. What it took before may still stand
        there, so what was sent is kept, for the empty list of next_push(None) to take back."""
        self.dropped()
        self.moved()

    def stopped(self) -> None:
        """No key is confirmed for the grange, or the one that was has been forgotten: nothing
        can be taken back there, and the list after this is the first for it, which goes at
        once, or when a push that is still on its way has come back."""
        self.moved()
        self.sent = None

    def done(self, reply: Reply, now: float, port: int, host: str = HOST) -> None:
        self.out = False
        if self.reply is None or reply.kind != self.reply.kind:
            said, where = _LOG.get(reply.kind), logged(port, host)
            if reply.kind == "accepted":
                log.info("agent-grange %s took the statement", where)
            elif reply.kind == "not running":
                log.info("no agent-grange %s; trying every %g s", where, RETRY_S)
            elif reply.problem == NO_TLS:
                log.warning("what answers %s %s, and is sent nothing: it is a grange older than agent-grange "
                            "1.5.0, or that is not the grange's port", where, NO_TLS)
            elif said:                      # these say which lead agent, so the log has its own words
                log.warning("agent-grange %s %s", where, said)
            elif reply.kind == "refused":   # in the grange's words, which can say it too: only its code
                log.warning("agent-grange %s refused the statement (%s, %s)", where, reply.code,
                            reply.reason or "with no reason code")
            else:                           # no answer: why not is in this program's words, or the system's
                log.warning("agent-grange %s: %s", where, reply.problem)
        took_the_last = self.reply is not None and self.reply.kind == "accepted"
        self.first_miss = took_the_last and reply.kind != "accepted"
        self.reply, self.reply_at = reply, now
        self.count, self.matched = self._out_counts     # the words describe this push, answered

    def words(self, on: bool, waiting_for: str, port: int, now: float, host: str = HOST) -> str:
        """The state of reporting in a sentence, for the settings panel and the fleet tooltip.
        `waiting_for` is why nothing can be signed or sent, not_ready()'s or not_held()'s, or "".
        A grange on this computer is named by its port, and one anywhere else by its address
        and port."""
        if not on:
            return "Off: nothing is sent."
        if waiting_for:
            return f"On, but {waiting_for}"
        r, again = self.reply, f"Trying again every {RETRY_S:g} s."
        here, to, grange = address.is_here(host), place(port, host), the_grange(port, host)
        if r is None:
            return f"On: sending to {to}…"
        if r.kind == "accepted":
            age = max(0.0, now - self.reply_at)
            s = (f"On: {self.count} session{'' if self.count == 1 else 's'} signed and sent to {to}, "
                 f"accepted {'just now' if age < 2 else f'{age:.0f} s ago'}.")
            if self.matched > self.count:
                s += f" {self.matched - self.count} more match, past the grange's limit of {AGENTS_MAX}."
            return s
        if r.kind == "not running":
            if here:
                return f"On, but no agent-grange is running on {to} (make up starts it). {again}"
            return (f"On, but nothing answers at {to}: no agent-grange is running there, or that is "
                    f"not its port. {again}")
        if r.kind == "out of date":
            return f"On, but the grange takes nothing until make update brings it up to date. {again}"
        if r.problem == NO_TLS:
            return (f"On, but what answers {'on' if here else 'at'} {to} {NO_TLS}. Either it is a grange older than "
                    f"agent-grange 1.5.0 (make update brings it up to date), or that is not the grange's port. {again}")
        if r.kind == "too old":
            return (f"On, but {grange} is older than agent-grange 1.5.0, the first whose port is "
                    f"encrypted (make update brings it up to date). {again}")
        if r.kind == "no group":
            return f"On, but {grange} does not carry {r.problem}. {again}"
        if r.kind == "no key":
            return (f"On, but {grange} remembers {r.problem}. Your group's super user "
                    f"sends it (make new-key or make reload-key in agent-grange). {again}")
        if r.kind == "other key":
            return (f"On, but {grange} remembers {r.problem}, and not the key in "
                    f"this key file. {again}")
        if r.kind == "clock":
            return f"On, but {grange} {r.problem}. {again}"
        if r.kind == "refused":
            return f"On, but the grange refused the statement ({r.code}: {r.problem}). {again}"
        answered = r.problem in (AHEAD, grange_tls.NOT_A_GRANGES, grange_tls.OTHER_EXCHANGE) \
            or r.problem.startswith(grange_tls.FAILED)
        if here or answered:                # and so its port is open
            return f"On, but the push to {to} failed ({r.problem}). {again}"
        return (f"On, but the push to {to} failed ({r.problem}). A grange on another computer has to "
                f"have opened its port to this one. {again}")


_LOG = {"out of date": "is out of date (503) until make update",
        "too old": "is older than agent-grange 1.5.0 and is sent nothing until make update",
        "no group": "does not carry the group in the settings",
        "no key": "remembers no key for this lead agent",
        "other key": "remembers another key for this lead agent than the one in the key file",
        "clock": "refuses the statement for its time: its clock and this computer's differ"}


class History:
    """When reporting was on and how the grange answered, for the chart under agents at work:
    spans [start, end, kind] in wall-clock seconds, kind being a Reply.kind. An answered push
    covers the time until the next one is due. A push within twice that time of the last
    continues its span when the answer is of the same kind, and ends it and starts
    the next when not; a longer gap (the monitor quit, the Mac slept) starts a new one, and so
    does any push after reporting was turned off (stopped()), however soon: `closed` says the
    last span was ended that way. A restart is not an end, so a span carries on across one.
    Only times and kinds are kept: no session names, no counts, no owner. The file is JSON
    beside the settings, holding a day; None keeps it in memory only."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.spans: list[list] = []
        self.closed = False                  # the last span was ended by turning reporting off
        self._saved_at = float("-inf")
        self._unsaved = False
        self._load()

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return
        except Exception as e:               # a hand edit or a torn write: start afresh
            log.warning("could not read %s: %r (starting a new history)", self.path.name, e)
            return
        spans = data.get("spans") if isinstance(data, dict) else None
        for sp in spans if isinstance(spans, list) else []:
            if (isinstance(sp, list) and len(sp) == 3 and sp[2] in KINDS
                    and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in sp[:2])
                    and sp[0] <= sp[1]):
                self.spans.append([float(sp[0]), float(sp[1]), sp[2]])
        self.spans.sort(key=lambda sp: sp[0])
        self.closed = data.get("closed") is True
        self._unsaved = self._prune(time.time())     # the file loses them at its next save too

    def answered(self, now: float, kind: str, covers: float = RETRY_S) -> bool:
        """A push made while reporting was on got this answer, which covers the time until the
        next is due (again_in(kind)). True when a span began or ended, which the chart shows; a
        span that only grows is left to its regular redraw."""
        last = self.spans[-1] if self.spans else None
        if last is not None and not self.closed and last[0] <= now <= last[1] + covers:
            if last[2] == kind:
                last[1] = now + covers
                self._prune(now)                 # a span can grow for days: what it outlives goes
                self._save(now)
                return False
            last[1] = now
        self.spans.append([now, now + covers, kind])
        self.closed = False
        self._prune(now)
        self._save(now, force=True)
        return True

    def stopped(self, now: float) -> bool:
        """Reporting is off, or nothing can be sent: the last span ends now, if it has not
        already, and is closed, so that the next push starts a new one however soon it comes.
        True the first time, when the chart may change."""
        last = self.spans[-1] if self.spans else None
        if last is None or self.closed:
            # Called every snapshot while reporting is off: the day goes on passing, and what
            # falls out of it goes, from the file too, at the throttle's pace.
            if self._prune(now) or self._unsaved:
                self._save(now)
            return False
        last[1] = max(last[0], min(last[1], now))   # a heartbeat a little late has already run out
        self.closed = True
        self._save(now, force=True)
        return True

    def flush(self) -> None:
        """Save what the throttle held back; on quit."""
        if self._unsaved:
            self._save(time.time(), force=True)

    def _prune(self, now: float) -> bool:
        """Drop the spans that ended more than HISTORY_KEEP_S ago. True when any did."""
        kept = [sp for sp in self.spans if sp[1] > now - HISTORY_KEEP_S]
        dropped = len(kept) < len(self.spans)
        self.spans = kept
        return dropped

    def _save(self, now: float, force: bool = False) -> None:
        if self.path is None:
            return
        if not force and now - self._saved_at < HISTORY_SAVE_S:
            self._unsaved = True
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"spans": [[round(a), round(b), k] for a, b, k in self.spans],
                                       "closed": self.closed}) + "\n")
            os.replace(tmp, self.path)
            self._saved_at, self._unsaved = now, False
        except OSError as e:
            log.warning("could not write %s: %r", self.path.name, e)


class _GiveUp(Exception):
    """This draw can't make a usable sample."""


class _OutOfSteps(Exception):
    """The pattern's draws used up DRAW_STEPS: stop drawing, keep what was found."""


class _Steps:
    """The step budget shared by all of one pattern's draws. Output length alone doesn't
    bound the work: (?:(?:^){40}){40}... visits billions of anchors without a character."""

    def __init__(self, n: int) -> None:
        self.left = n

    def take(self) -> None:
        self.left -= 1
        if self.left < 0:
            raise _OutOfSteps


def samples(pattern: str, count: int = SAMPLE_COUNT) -> list[str] | None:
    """A few different strings the pattern matches, drawn from the pattern itself: readable
    letters and digits where it allows a choice, and short repeats. The same pattern always
    gets the same samples. Empty for an invalid pattern, or when no draw works (a pattern
    that needs a long string, or lookarounds that no draw satisfies). None when drawing and
    checking them took longer than TIME_LIMIT_S: the pattern backtracks badly enough that it
    would be slow on names too, or when called off the main thread, where it can't be timed.
    Worked out once per pattern; the panel redraws often."""
    if not _on_main_thread():
        return None                     # not cached: the main thread may well manage it
    found = _samples(pattern, count)
    return None if found is None else list(found)


@lru_cache(maxsize=256)
def _samples(pattern: str, count: int) -> tuple[str, ...] | None:
    rx = _compiled(pattern)
    if rx is None:
        return ()
    try:
        with _time_limit(TIME_LIMIT_S):
            return tuple(_draw_samples(pattern, rx, count))
    except _TooSlow:
        return None


def _draw_samples(pattern: str, rx: re.Pattern, count: int) -> list[str]:
    try:
        tree = sre_parse.parse(pattern)
    except Exception:
        return []
    rng, steps = random.Random(pattern), _Steps(DRAW_STEPS)
    out: list[str] = []
    for _ in range(count * 10):
        try:
            s = _draw(tree, rng, {}, steps)
        except (_GiveUp, RecursionError):
            continue
        except Exception:               # out of steps, or a parse tree this code doesn't know
            break
        if s not in out and rx.search(s):
            out.append(s)
            if len(out) == count:
                break
    return out


def _draw(items, rng: random.Random, groups: dict, steps: _Steps) -> str:
    steps.take()
    out = ""
    for op, av in items:
        out += _one(op, av, rng, groups, steps)
        if len(out) > SAMPLE_MAX:
            raise _GiveUp
    return out


def _one(op, av, rng: random.Random, groups: dict, steps: _Steps) -> str:
    steps.take()
    if op == sre.LITERAL:
        return chr(av)
    if op == sre.NOT_LITERAL:
        return rng.choice([c for c in _POOL if ord(c) != av])
    if op == sre.ANY:
        return rng.choice(_ANY)
    if op == sre.IN:
        return _from_class(av, rng)
    if op == sre.BRANCH:
        return _draw(rng.choice(av[1]), rng, groups, steps)
    if op == sre.SUBPATTERN:
        group, _add, _del, sub = av
        s = _draw(sub, rng, groups, steps)
        if group is not None:
            groups[group] = s
        return s
    if op in _REPEATS:
        lo, hi, sub = av
        if lo > SAMPLE_MAX:
            raise _GiveUp
        return "".join(_draw(sub, rng, groups, steps) for _ in range(rng.randint(lo, min(hi, lo + REPEAT_EXTRA))))
    if op == getattr(sre, "ATOMIC_GROUP", None):
        return _draw(av, rng, groups, steps)
    if op == sre.GROUPREF:
        return groups.get(av, "")       # an unset group fails the match; the check drops it
    if op == sre.GROUPREF_EXISTS:
        group, yes, no = av
        return _draw(yes if group in groups else (no or []), rng, groups, steps)
    if op in _EMPTY:
        return ""                       # a draw that breaks an anchor or lookaround is dropped
    raise _GiveUp                       # FAILURE, or something newer


def _from_class(items, rng: random.Random) -> str:
    if items and items[0][0] == sre.NEGATE:
        allowed = [c for c in _POOL if not _in_class(c, items[1:])]
    else:
        allowed = [c for c in _POOL if _in_class(c, items)] or _class_chars(items)
    if not allowed:
        raise _GiveUp
    return rng.choice(allowed)


def _in_class(c: str, items) -> bool:
    for op, av in items:
        if op == sre.LITERAL and ord(c) == av:
            return True
        if op == sre.RANGE and av[0] <= ord(c) <= av[1]:
            return True
        if op == sre.CATEGORY and _in_category(c, getattr(av, "name", "")):
            return True
    return False


def _in_category(c: str, name: str) -> bool:
    if "DIGIT" in name:
        hit = c.isdigit()
    elif "SPACE" in name:
        hit = c.isspace()
    elif "WORD" in name:
        hit = c.isalnum() or c == "_"
    elif "LINEBREAK" in name:
        hit = c == "\n"
    else:
        return False
    return hit != ("_NOT_" in name)


def _class_chars(items) -> list[str]:
    """A class with nothing in the readable pool ([é], [\\u4e00-\\u9fff]): its own characters."""
    out = []
    for op, av in items:
        if op == sre.LITERAL:
            out.append(chr(av))
        elif op == sre.RANGE:
            out.extend(chr(av[0] + k) for k in range(min(av[1] - av[0] + 1, 26)))
    return out
