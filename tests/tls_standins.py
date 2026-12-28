"""The encrypted port of the granges the tests stand in for (agent-grange's requirements for
1.5.0, 5.8): TLS 1.3, and a certificate that carries an ML-DSA-44 key made for the run. It is
served with pyOpenSSL, as agent-farm calls it, so the tests run where Python's own ssl could
not serve such a key: on Ubuntu 24.04, where CI runs them."""
import datetime
import functools
import socket
import tempfile
import time
from http.server import ThreadingHTTPServer

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import mldsa
from cryptography.x509.oid import NameOID
from OpenSSL import SSL

import grange
import grange_tls

EXCHANGE = "X25519MLKEM768"


class TlsKey:
    """A grange's TLS key, or another kind of key a server may show, with the certificate made
    from it and `hash`, what a person confirms ("" for another kind of key)."""

    def __init__(self, key=None, common_name="barn"):
        self.key = mldsa.MLDSA44PrivateKey.generate() if key is None else key
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
        now = datetime.datetime.now(datetime.timezone.utc)
        self.certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                            .public_key(self.key.public_key()).serial_number(x509.random_serial_number())
                            .not_valid_before(now - datetime.timedelta(days=800))       # long over: no caller looks
                            .not_valid_after(now - datetime.timedelta(days=400))
                            .sign(self.key, None if key is None else hashes.SHA256()))
        self.hash = grange_tls.key_hash(self.certificate)

    def context(self) -> SSL.Context:
        context = SSL.Context(SSL.TLS_SERVER_METHOD)
        context.set_min_proto_version(SSL.TLS1_3_VERSION)
        # From a file, both of them: pyOpenSSL does not know an ML-DSA key that is handed to it.
        with tempfile.NamedTemporaryFile(suffix=".pem") as f:
            f.write(self.key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            f.write(self.certificate.public_bytes(serialization.Encoding.PEM))
            f.flush()
            context.use_certificate_file(f.name)
            context.use_privatekey_file(f.name)
        return context


TLS = TlsKey()              # the key of every stand-in that is given no other
HELD = TLS.hash             # and what a person confirmed for it


def confirmed(put=grange.put_statement):
    """grange.put_statement, to a stand-in whose key was confirmed, unless it is told another."""
    return functools.partial(put, held=HELD)


def serve(sock: socket.socket, key: TlsKey = TLS, seconds: float = 30) -> grange_tls.Encrypted:
    """The grange's end of an encrypted connection, once the handshake is done. A grange takes
    one key exchange, and refuses a caller without it in the handshake. pyOpenSSL has no way
    to say which are taken, so here such a caller is hung up on just after."""
    sock.setblocking(False)
    tls = SSL.Connection(key.context(), sock)
    tls.set_accept_state()
    over = grange_tls.Encrypted(tls, sock, time.monotonic() + seconds)
    over._do(tls.do_handshake)
    if tls.get_group_name() != EXCHANGE:
        raise ConnectionAbortedError("a grange takes no other key exchange")
    return over


class TlsServer(ThreadingHTTPServer):
    """An HTTP server on an encrypted port. `key` may be changed while it runs, as
    `make new-tls-key` does; `over` counts the connections that have ended, however far they got."""
    daemon_threads = True

    def __init__(self, address, handler, key: TlsKey = TLS):
        self.key, self.over = key, 0
        super().__init__(address, handler)

    def finish_request(self, request, client_address):
        try:
            connection = serve(request, self.key)
            self.RequestHandlerClass(connection, client_address, self)
            connection._tls.shutdown()      # says that it has no more to say
        except (OSError, SSL.Error):        # refused in the handshake, or gone before it was over
            pass
        finally:
            self.over += 1

    def handle_error(self, request, client_address):
        pass                                # a caller that hangs up is no error of the server's
