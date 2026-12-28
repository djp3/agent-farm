"""The program as it is run, reporting to a grange: main.py under a terminal of its own, and in CI
the core that was built for the Mac app and for the Linux package (AGENT_FARM_CORE names it).
The other tests run on the Python they are run with. What the core carries is another matter:
the Linux one has the OpenSSL of Ubuntu 24.04 beside it, which cannot reach a grange, and has to
use the one inside the cryptography library. It runs in a home folder of its own, with made-up
names and a key made for the run, and is told to leave this Mac's iTerm2 alone, which conftest
cannot see to in a program of its own. So it reaches nothing but a grange of ours."""
import fcntl
import json
import os
import pty
import select
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import mldsa

import grange_key
from grange_standins import Signed
from tls_standins import HELD

ROOT = Path(__file__).parent.parent
CORE = os.environ.get("AGENT_FARM_CORE")


def test_the_program_reports_to_a_grange_over_its_encrypted_port(tmp_path):
    pem = mldsa.MLDSA44PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    (tmp_path / "mira-barn-private.pem").write_bytes(pem)               # no passphrase: no store is asked for one
    g = Signed(public=grange_key.read(pem).public)
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({
        "grange_report": True, "grange_owner": "octo-cat", "grange_lead_agent": "mira-barn", "grange_port": g.port,
        "grange_key_file": str(tmp_path / "mira-barn-private.pem"),
        "grange_tls_keys": {f"127.0.0.1:{g.port}": HELD}}))
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "TERM": "xterm-256color", "LANG": "en_US.UTF-8",
           "AGENT_FARM_SETTINGS": str(settings), "AGENT_FARM_ITERM2": "off", "PYTHONDONTWRITEBYTECODE": "1"}
    ours, theirs = pty.openpty()
    fcntl.ioctl(theirs, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
    shown = b""

    def until(done, most):
        """Read what the program draws, so that it never waits on a full terminal."""
        nonlocal shown
        end = time.monotonic() + most
        while not done() and time.monotonic() < end:
            if select.select([ours], [], [], 0.05)[0]:
                try:
                    shown += os.read(ours, 65536)
                except OSError:                                         # it has gone
                    break
        return done()

    program = subprocess.Popen([CORE] if CORE else [sys.executable, str(ROOT / "main.py")], env=env, cwd=tmp_path,
                               stdin=theirs, stdout=theirs, stderr=theirs, start_new_session=True)
    os.close(theirs)
    try:
        # A core that was just built takes over half a minute to start the first time on CI's Mac.
        assert until(lambda: g.statements, 180), shown[-3000:].decode("utf-8", "replace")
        assert g.refused == [] and g.statements[0]["agents"] == [], "no session is running in that home folder"
        os.write(ours, b"q")
        assert until(lambda: program.poll() is not None, 15), "q quits it"
    finally:
        if program.poll() is None:
            program.kill()
            program.wait()
        os.close(ours)
        g.close()
