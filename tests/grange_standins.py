"""A grange of our own, for the tests of what agent-farm sends one: its port is encrypted, as
from agent-grange 1.5.0 (tls_standins.py), and it checks every call's signature as
agent-grange's requirements say a grange does (section 5.7), from the text it builds itself
out of the request as it arrived. Beside it, the key made for the tests and the lead agent it
is the key of. Made-up names only."""
import base64
import hashlib
import json
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import mldsa

import grange
import grange_key
from tls_standins import TLS, TlsServer

DATA = Path(__file__).parent / "data" / "grange"
KEY = grange_key.read((DATA / "throwaway-private.pem").read_bytes(), "a made-up passphrase for the tests")
OTHER_KEY = "ml-dsa-44:" + base64.b64encode(
    mldsa.MLDSA44PrivateKey.generate().public_key().public_bytes_raw()).decode()
AGENTS = [{"github_account": "octo-cat", "agent_name": "proj-12 fix tests ☕", "state": "busy"}]
SIX = ("Grange-Group", "Grange-Signer-Kind", "Grange-Signer-Id", "Grange-Key-Serial", "Grange-Signed-At",
       "Grange-Signature")
NUMBER = re.compile(r"[1-9][0-9]{0,15}")            # decimal digits, no sign, no leading zero


def lead(group="default", name="mira-barn"):
    return grange.Lead(group, name, KEY)


def verifies(public: str, sig_b64: str, text: bytes) -> bool:
    try:
        mldsa.MLDSA44PublicKey.from_public_bytes(base64.b64decode(public.removeprefix("ml-dsa-44:"))) \
            .verify(base64.b64decode(sig_b64), text)
    except (InvalidSignature, ValueError):
        return False
    return True


class Signed:
    """A grange of our own on a free port. Before it looks at what a call asks it
    checks the call's signature, in the order of R5.46, and refuses with 401 and a code:
    the six headers, each once and well formed; the group; the key entry it remembers for
    the lead agent, mira-barn's alone, and its serial; the signature, over the nine lines of
    R5.45 built here from the headers and from the request as it arrived; and the time,
    within 60 seconds of its own clock. Then it answers the three routes agent-farm uses.

    What it remembers can be changed while it runs: `key_serial`, `public`, `entry` (False:
    no entry), `removed`, `superuser` (False: the group has no super user key), `ahead_ms`
    (its clock against this computer's). `calls` keeps each call as it arrived, `refused`
    the code of each refusal, and `statements` the statements it took. `before`, when given,
    is called with the number of the call about to be checked. `checks=False` makes it one that
    passes the six headers over. `bind` is the address it listens on, this computer's own in
    IPv4 unless another is given, and `tls` the TLS key it shows."""

    def __init__(self, *, group="default", key_serial=1, public=None, proto=5, view=None, before=None, checks=True,
                 bind="127.0.0.1", tls=TLS):
        self.group, self.key_serial, self.public = group, key_serial, KEY.public if public is None else public
        self.entry, self.removed, self.superuser, self.ahead_ms = True, False, True, 0
        self.calls, self.refused, self.statements = [], [], []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self, code, said=None, more=()):
                body = b"" if said is None else json.dumps(said).encode()
                self.send_response(code)
                for k, v in more:
                    self.send_header(k, v)
                if body:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def refuse(self, code, reason, **fields):
                outer.refused.append(reason)
                self.answer(code, {"error": f"refused: {reason.replace('_', ' ')}", "refusal_reason": reason, **fields},
                            [("WWW-Authenticate", "Grange-Signature")] if code == 401 else ())

            def not_signed(self, body) -> bool:
                """Refuse the call for its signature, and say whether it was refused."""
                got = {name: self.headers.get_all(name) or [] for name in SIX}
                if any(len(values) != 1 for values in got.values()):
                    return self.refuse(401, "call_not_signed") or True
                group, kind, who, serial, at, sig = (got[name][0] for name in SIX)
                if not (grange_key.ID.fullmatch(group) and kind in ("lead_agent", "read_only_agent")
                        and grange_key.ID.fullmatch(who) and NUMBER.fullmatch(serial) and NUMBER.fullmatch(at)
                        and len(sig) == 3228):
                    return self.refuse(401, "call_not_signed") or True
                if group != outer.group:
                    return self.refuse(401, "group_not_carried") or True
                if not outer.superuser:
                    return self.refuse(401, "group_without_superuser_key") or True
                if kind != "lead_agent" or who != "mira-barn" or not outer.entry:
                    return self.refuse(401, "no_key_entry") or True
                if outer.removed:
                    return self.refuse(401, "key_removed", key_serial_remembered=outer.key_serial) or True
                if int(serial) != outer.key_serial:
                    return self.refuse(401, "key_serial_mismatch", key_serial_remembered=outer.key_serial) or True
                text = "".join(line + "\n" for line in (
                    "agent-grange call v1", group, kind, who, serial, at, self.command, self.path,
                    hashlib.sha256(body).hexdigest())).encode()
                if not verifies(outer.public, sig, text):
                    return self.refuse(401, "signature_invalid") or True
                clock = int(time.time() * 1000) + outer.ahead_ms
                if int(at) < clock - 60_000:
                    return self.refuse(401, "signed_too_long_ago", signed_at=int(at), grange_clock=clock) or True
                if int(at) > clock + 60_000:
                    return self.refuse(401, "signed_too_far_ahead", signed_at=int(at), grange_clock=clock) or True
                return False

            def handle_call(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.calls.append((self.command, self.path, self.headers, body))
                if before is not None:
                    before(len(outer.calls))
                if checks and self.not_signed(body):
                    return
                url = urlsplit(self.path)
                asked = parse_qs(url.query)
                if checks and asked.get("group", [outer.group]) != [outer.group]:
                    return self.refuse(403, "not_the_signers_group", group=outer.group)
                entry = {"signed": {"format_version": 1, "group": outer.group, "lead_agent": "mira-barn",
                                    "key_serial": outer.key_serial,
                                    "public_key": None if outer.removed else outer.public}, "sig": "AAAA"}
                if (self.command, url.path) == ("GET", "/v1/mesh/gossip"):
                    if view is not None:
                        return self.answer(*view)
                    return self.answer(200, {"proto": proto, "group": {
                        "group_superuser_public_key_hash": "ab12", "sending_grange": "barn",
                        "lead_agent_digest": {"mira-barn": [outer.key_serial, 0]} if outer.entry else {},
                        "key_entries": [entry] if outer.entry and asked["lead_agent"] == ["mira-barn"] else [],
                        "lead_agent_statements": []}})
                if (self.command, url.path) == ("GET", "/v1/mesh"):
                    return self.answer(200, {"proto": proto, "group": outer.group})
                if (self.command, url.path) == ("PUT", "/v1/statement"):
                    said = json.loads(body)
                    s = said["signed"]
                    if checks and s["group"] != self.headers["Grange-Group"]:
                        return self.refuse(403, "not_the_signers_group", group=self.headers["Grange-Group"])
                    if checks and s["lead_agent"] != self.headers["Grange-Signer-Id"]:
                        return self.refuse(403, "not_the_signers_statement")
                    if s["key_serial"] != outer.key_serial:
                        return self.refuse(409, "key_serial_mismatch", key_serial_remembered=outer.key_serial)
                    text = grange_key.statement_text(s["group"], s["lead_agent"], s["key_serial"],
                                                     s["statement_serial"], s["expires_at"], s["agents"])
                    if not verifies(outer.public, said["sig"], text):
                        return self.refuse(403, "signature_invalid")
                    outer.statements.append(s)
                    return self.answer(204)
                self.answer(404, {"error": "no such route"})

            do_GET = do_PUT = handle_call

            def log_message(self, *args):
                pass

        class Server(TlsServer):
            address_family = socket.AF_INET6 if ":" in bind else socket.AF_INET

        self.server = Server((bind, 0), Handler, tls)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def routes(self) -> list[str]:
        return [f"{method} {target.split('?')[0]}" for method, target, _, _ in self.calls]

    def serials(self) -> list[int]:
        """The key serial each call was signed under."""
        return [int(headers["Grange-Key-Serial"]) for _, _, headers, _ in self.calls]

    def close(self):
        self.server.shutdown()
        self.server.server_close()
