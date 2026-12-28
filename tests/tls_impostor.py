"""A TLS 1.3 server that shows one key's certificate and signs the handshake with whichever key it
is given, which is what somebody holding a copy of a grange's certificate, and not its key, can
do. No TLS library serves such a pair, so the handshake is written out here from RFC 8446, as
far as the server's Finished: X25519, TLS_AES_128_GCM_SHA256 and ML-DSA-44, one connection."""
import hashlib
import hmac
import os
import socket
import struct
import threading

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import Encoding

X25519, MLDSA44, AES_128_GCM_SHA256 = 0x001D, 0x0904, 0x1301


def _vec(size: int, data: bytes) -> bytes:
    return len(data).to_bytes(size, "big") + data


def _message(kind: int, body: bytes) -> bytes:
    return bytes([kind]) + _vec(3, body)


def _label(secret: bytes, label: str, context: bytes, length: int) -> bytes:
    info = struct.pack(">H", length) + _vec(1, b"tls13 " + label.encode()) + _vec(1, context)
    return hmac.new(secret, info + b"\x01", hashlib.sha256).digest()[:length]     # one block: 32 bytes at most


def _share(hello: bytes) -> tuple[bytes, bytes]:
    """The session id and the X25519 share of a ClientHello."""
    at = 4 + 2 + 32
    session = hello[at + 1:at + 1 + hello[at]]
    at += 1 + hello[at]
    at += 2 + int.from_bytes(hello[at:at + 2], "big")               # cipher suites
    at += 1 + hello[at] + 2                                         # compression, and the extensions' length
    while at < len(hello):
        kind, size = struct.unpack(">HH", hello[at:at + 4])
        data, at = hello[at + 4:at + 4 + size], at + 4 + size
        if kind == 51:                                              # key_share
            i = 2
            while i < len(data):
                group, n = struct.unpack(">HH", data[i:i + 4])
                if group == X25519:
                    return session, data[i + 4:i + 4 + n]
                i += 4 + n
    raise AssertionError("the client offers no X25519 share, so this server cannot answer it")


def _exactly(sock: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        got = sock.recv(n - len(data))
        if not got:
            return b""
        data += got
    return data


class Impostor:
    """Listens on this computer; `certificate` is shown and `key` signs. Once its connection is
    over, `answer` has the first byte of what the client sent back, when it sent anything:
    21 is an alert, 20 or 23 a client that took the handshake for good."""

    def __init__(self, certificate, key):
        self.certificate, self.key, self.answer = certificate, key, None
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        sock, _ = self.server.accept()
        sock.settimeout(5)
        with sock:
            kind, _, size = struct.unpack(">BHH", _exactly(sock, 5))
            hello = _exactly(sock, size)
            session, theirs = _share(hello)
            mine = X25519PrivateKey.generate()
            extensions = struct.pack(">HHH", 43, 2, 0x0304) + struct.pack(">HHHH", 51, 36, X25519, 32) + \
                mine.public_key().public_bytes_raw()
            said = _message(2, b"\x03\x03" + os.urandom(32) + _vec(1, session) +
                            struct.pack(">HB", AES_128_GCM_SHA256, 0) + _vec(2, extensions))
            sock.sendall(b"\x16\x03\x03" + _vec(2, said))

            def hashed():
                return hashlib.sha256(transcript).digest()

            transcript, nothing = hello + said, hashlib.sha256(b"").digest()
            early = hmac.new(bytes(32), bytes(32), hashlib.sha256).digest()
            shared = mine.exchange(X25519PublicKey.from_public_bytes(theirs))
            secret = hmac.new(_label(early, "derived", nothing, 32), shared, hashlib.sha256).digest()
            traffic = _label(secret, "s hs traffic", hashed(), 32)
            flight = _message(8, _vec(2, b""))                      # EncryptedExtensions
            flight += _message(11, _vec(1, b"") + _vec(3, _vec(3, self.certificate.public_bytes(Encoding.DER)) +
                                                       _vec(2, b"")))
            transcript += flight
            text = b" " * 64 + b"TLS 1.3, server CertificateVerify\x00" + hashed()
            verify = _message(15, struct.pack(">H", MLDSA44) + _vec(2, self.key.sign(text)))
            transcript += verify
            finished = _message(20, hmac.new(_label(traffic, "finished", b"", 32), hashed(), hashlib.sha256).digest())
            plain = flight + verify + finished + b"\x16"
            head = b"\x17\x03\x03" + struct.pack(">H", len(plain) + 16)
            sock.sendall(head + AESGCM(_label(traffic, "key", b"", 16)).encrypt(_label(traffic, "iv", b"", 12),
                                                                                plain, head))
            try:
                self.answer = (_exactly(sock, 1) or b"\x00")[0]
            except OSError:
                pass

    def close(self):
        self._thread.join(6)
        self.server.close()
