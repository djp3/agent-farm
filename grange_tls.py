"""
The encrypted connection to a grange, and the key a grange is held to on it.

From agent-grange 1.5.0 every connection to a grange's port is TLS 1.3, from its own computer
as from another (its docs/requirements.md, 5.8). No authority vouches for a grange. It has a
key of its own, its TLS key, which it makes at its first start, and whoever calls it holds
its address to that key, as ssh holds a host to its key: the first time, a person compares
the key's hash with the one the grange's user sent (`make up` prints it) and confirms it, and
from then on any other key at that address is refused (R5.52).

    connect(sock, held, until)     the connection, once the grange has proved the key held to
    key_hash(certificate)          "sha256:5be1..." for the key a certificate carries

Before anything is sent connect() looks at the key shown, and unless it is the one the
address is held to it raises NotHeld, which has the key's hash and says nothing was sent.
Nothing here confirms a key or keeps one: a person does, in the settings panel.

Of the certificate the key is all that counts. A grange signs its own, afresh at every start,
so its dates, its name and who signed it say nothing and are not looked at. That the other
end has the private half of the key it shows is another matter, and OpenSSL checks that in
every handshake, whatever it is told about the certificate: a copy of a grange's
certificate is of no use without its key.

The library is pyOpenSSL, and not Python's own ssl. A grange takes one key exchange,
X25519MLKEM768, and shows an ML-DSA-44 key (R5.50), which take OpenSSL 3.5, and Python's ssl
uses whichever OpenSSL that Python was built on: 3.0 on Ubuntu 24.04, where the Linux package
is made. pyOpenSSL uses the one inside the cryptography library, the same on every computer,
which grange_key.py signs with as well.
"""
from __future__ import annotations

import errno
import hashlib
import io
import os
import re
import select
import socket
import time

from cryptography.hazmat.primitives.asymmetric import mldsa
from OpenSSL import SSL

HASH = re.compile(r"sha256:[0-9a-f]{64}")       # a TLS key's hash, as a grange writes it (R5.51)
EXCHANGE = "X25519MLKEM768"                     # the one key exchange a grange takes, post-quantum (R5.50)
SEND_MAX = 16 * 1024                            # bytes handed to OpenSSL at a time: one TLS record's
CLOSED = "the connection was closed"
# What went wrong with a server that answered, in the words of the OSError: none of it is a grange's.
NOT_A_GRANGES = "an answer that is not a grange's"
OTHER_EXCHANGE = "its key exchange is not the post-quantum one that a grange takes"
FAILED = "the encrypted connection failed: "                # and OpenSSL's reason after it
# OpenSSL's reason for giving up when the first bytes to come are not a TLS server's. A plain
# HTTP server takes the start of a handshake for a bad request, and says so in plain text.
NOT_TLS = "wrong version number"


class Stopped(Exception):
    """The connection was ended before anything was sent on it, and trying it again would come
    to the same until something is done about it."""


class NotHeld(Stopped):
    """The grange showed a key that the address is not held to: `shown` is its hash, and `held`
    the hash the address is held to, "" when nobody has confirmed one yet."""

    def __init__(self, shown: str, held: str = "") -> None:
        super().__init__(f"it shows the key {shown}, and " +
                         (f"{held} was confirmed" if held else "none was confirmed"))
        self.shown, self.held = shown, held


class NotEncrypted(Stopped):
    """What answers does not speak TLS: a grange from before 1.5.0, which speaks plain HTTP."""


def is_hash(text: object) -> bool:
    return isinstance(text, str) and HASH.fullmatch(text) is not None


def key_hash(certificate) -> str:
    """The hash of the ML-DSA-44 key in a certificate (an x509.Certificate), over the key's 1312
    bytes and nothing around them (R5.51); "" when it carries no such key, or cannot be read."""
    try:
        key = certificate.public_key()
    except Exception:           # ValueError, UnsupportedAlgorithm, and whatever else a made-up one can cause
        return ""
    if not isinstance(key, mldsa.MLDSA44PublicKey):
        return ""
    return "sha256:" + hashlib.sha256(key.public_bytes_raw()).hexdigest()


def _broken(code: int, words: str = "") -> OSError:
    """An OSError of the right kind (ConnectionResetError for ECONNRESET), with the system's
    words for it unless others are given."""
    return OSError(code, words or os.strerror(code))


class Encrypted:
    """A TLS connection over a socket, as http.client uses a socket: sendall(), and makefile()
    to read from. All that is done on it is done by `until` (time.monotonic()): a wait that
    would go past that raises TimeoutError, and so does whatever is begun after it, so a
    grange that answers a byte at a time gets no longer than one that does not answer. All
    else that goes wrong is an OSError.

    close() leaves the socket open: http.client closes a connection once it has the answer's
    headers, while the body is still to be read. Whoever made the socket closes it."""

    def __init__(self, tls: SSL.Connection, sock: socket.socket, until: float) -> None:
        self._tls, self._sock, self.until = tls, sock, until

    def _wait(self, events: int) -> None:
        left = self.until - time.monotonic()
        waiting = select.poll()                         # select() takes no descriptor past 1023
        waiting.register(self._sock, events)
        if left <= 0 or not waiting.poll(left * 1000):
            raise TimeoutError

    def _do(self, what, *args):
        """Call one of the TLS connection's own methods, waiting on the socket as it asks to."""
        while True:
            if time.monotonic() >= self.until:
                raise TimeoutError
            try:
                return what(*args)
            except SSL.WantReadError:
                self._wait(select.POLLIN)
            except SSL.WantWriteError:
                self._wait(select.POLLOUT)
            except SSL.SysCallError as e:               # -1 is the other end gone, with no word of it
                raise (_broken(e.args[0]) if e.args[0] > 0 else _broken(errno.ECONNRESET, CLOSED)) from None
            except SSL.ZeroReturnError:                 # and this is the other end gone, having said so
                raise _broken(errno.ECONNRESET, CLOSED) from None
            except SSL.Error as e:                      # a list of (library, function, reason), OpenSSL's own words
                why = e.args[0][-1][-1] if e.args and e.args[0] else "no reason given"
                if why == NOT_TLS:
                    raise NotEncrypted("what answers there does not speak TLS") from None
                raise _broken(errno.EPROTO, FAILED + why) from None

    def handshake(self) -> None:
        self._do(self._tls.do_handshake)

    def sendall(self, data) -> None:
        left = memoryview(data)
        while left:
            left = left[self._do(self._tls.send, left[:SEND_MAX]):]

    def read_into(self, into) -> int:
        """Bytes read, and 0 once the other end has said that it has no more to say. One that
        goes without saying so has cut its answer short, which is no answer."""
        try:
            return self._do(self._tls.recv_into, into)
        except ConnectionResetError:
            if self._tls.get_shutdown() & SSL.RECEIVED_SHUTDOWN:
                return 0
            raise

    def makefile(self, *_args, **_kwargs) -> io.BufferedReader:
        return io.BufferedReader(_Reader(self))

    def close(self) -> None:
        pass


class _Reader(io.RawIOBase):
    """What an Encrypted connection's makefile() reads from."""

    def __init__(self, over: Encrypted) -> None:
        super().__init__()
        self._over = over

    def readable(self) -> bool:
        return True

    def readinto(self, into) -> int:
        return self._over.read_into(into)


def connect(sock: socket.socket, held: str, until: float, shown_by: float | None = None) -> Encrypted:
    """Encrypt a socket that is connected to a grange, and hold the grange to the key whose
    hash is `held` ("" when nobody has confirmed one). By `until` (time.monotonic()), or
    TimeoutError; `shown_by`, when given, is an earlier end for the handshake alone, for a
    caller with another address to try. NotHeld when it shows another key, and always when
    `held` is ""; NotEncrypted when it does not speak TLS; OSError for anything else that goes
    wrong, a key exchange that is not a grange's among it. In none of these has anything been
    sent but a handshake."""
    context = SSL.Context(SSL.TLS_CLIENT_METHOD)
    context.set_min_proto_version(SSL.TLS1_3_VERSION)
    context.set_verify(SSL.VERIFY_NONE)                 # of the certificate; the key's own signature is checked
    sock.setblocking(False)
    tls = SSL.Connection(context, sock)
    tls.set_connect_state()
    over = Encrypted(tls, sock, until if shown_by is None else min(until, shown_by))
    over.handshake()
    over.until = until
    try:
        certificate = tls.get_peer_certificate(as_cryptography=True)
    except Exception:           # one that cannot be read at all: InvalidVersion, for one, is no ValueError
        certificate = None
    shown = key_hash(certificate) if certificate is not None else ""
    if not shown:
        raise _broken(errno.EPROTO, NOT_A_GRANGES)
    # pyOpenSSL cannot offer this one alone, so a server may choose another, which no grange does.
    # Over that, what is recorded today could be read once there are the computers for it.
    if tls.get_group_name() != EXCHANGE:
        raise _broken(errno.EPROTO, OTHER_EXCHANGE)
    if shown != held:
        raise NotHeld(shown, held)
    return over
