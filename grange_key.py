"""
The key agent-farm signs with, and what it signs, for agent-grange 1.2.0 and later.

A grange takes nothing unsigned. What goes on the team's boards is a statement: the whole
list of sessions, under the name of a lead agent, with that lead agent's signature over it.
agent-farm is the lead agent for the sessions of the computer it runs on. Its key is made by
the group's super user with `make new-key` in agent-grange, who also tells every grange the
public half; agent-farm registers nothing and only ever signs. The contract is agent-grange's
docs/requirements.md: 4.5 for the statement and R4.15 for the text the signature covers.

The key file (R8.16) is what `openssl genpkey -algorithm ML-DSA-44 -aes256` writes: a PKCS#8
private key in PEM, under a passphrase. read() opens it. OpenSSL writes the key as its 32-byte
seed and the long key made from it, side by side; the cryptography library, which does the
signing, loads a key file only when it holds the seed alone. So the file is opened here:
the wrapper is PBES2 (a key from the passphrase by PBKDF2, then AES in CBC mode), and inside
it the seed is taken from whichever of the forms holds one. A file wrapped some other way is
refused, never handed to the library to try: make new-key writes no other, and the library
does whatever work such a file asks of it (_other_wrapper()).

Not every key file says whether it is whole. The form openssl writes holds the seed and the
key made from it, and a seed that does not make that key is refused as damage. A file that
holds the seed alone has nothing to hold the seed to, and the passphrase's wrapper checks
nothing either: with a byte of the seed changed it opens as another key, as good a key as
any. Nothing in such a file can tell. What tells is the public half: nothing is signed with a
Key until its `public` is the one a grange remembers for the lead agent
(grange.put_statement()), which is also what says whose key it is. Nothing here can do
that, for nothing here knows the lead agent. An entry file names its key by the same public
half, so a key with a changed seed is no entry's key, and goes to a grange as any key
without an entry file does.

Every call to a grange is signed as well, the ones that only read included (call_text() and
call_headers()): a grange of 1.3.0 answers nothing else, which is what lets a later release
open its port to other computers. That is section 5.7 of agent-grange's requirements for
1.3.0; every name it gives is in the constants below, so a change there is one here.

Beside the key file lies its entry file, <id>-entry-<serial>.json (R8.16): the entry the super
user signed for the key, which is no secret and says what the key is, its group, the kind of
agent it is a key for, that agent's id, and the key serial. load() finds the one that names
the key it has just opened, by the public half, and hands it on as Key.entry; misfit() says
when that is not a key to report this computer's sessions with. agent-farm holds no super
user key, so it cannot check an entry's signature and does not try: an entry only says what
to sign under, and a grange, which can check, still decides. With no entry file there, the
group and the id are the settings' and a grange names the serial, as before there was one.

Signatures are ML-DSA-44 as FIPS 204 gives it: over the text itself, with an empty context
string. Two signatures of one text differ, so a test checks one rather than comparing it.

Nothing here logs, and nothing here keeps the passphrase: read() uses it and lets it go. A
Key shows nothing of itself in repr().
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric import mldsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# A lead agent id, and a group's name: 1 to 56 lowercase letters, digits and hyphens, with no
# hyphen first or last (agent-grange's rule for GRANGE_ID, section 7).
ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,54}[a-z0-9])?")
ID_WORDS = "1 to 56 lowercase letters, digits and hyphens, with no hyphen first or last"
DEFAULT_GROUP = "default"       # GRANGE_GROUP's default
FORMAT_VERSION = 1              # which form of signed text this is (R4.15)
SERIAL_MAX = (1 << 53) - 1      # a serial or a time is at most this, so every JSON reader keeps it exact
KEY_PREFIX = "ml-dsa-44:"       # before a public key's base64
KEY_BYTES = 1312                # an ML-DSA-44 public key
SIG_BYTES = 2420                # and a signature
SEED_BYTES = 32                 # what a private key is made from
EXPANDED_BYTES = 2560           # the private key made from it
KEYS_DIR = "agent-grange-keys"  # in the home folder: where make new-key leaves a key (R8.16)
KEY_FILE_END = "-private.pem"   # after the lead agent id, in the name make new-key gives a key file
CALL_FIRST_LINE = "agent-grange call v1"    # of the text a call's signature covers (R5.45)
SIGNER_KIND = "lead_agent"      # the kind of key agent-farm signs a call with: its statements' own
# The six headers a signed call carries (R5.44), in the order they are written.
CALL_GROUP, CALL_KIND, CALL_ID = "Grange-Group", "Grange-Signer-Kind", "Grange-Signer-Id"
CALL_SERIAL, CALL_AT, CALL_SIG = "Grange-Key-Serial", "Grange-Signed-At", "Grange-Signature"
KEY_FILE_MAX = 64 * 1024        # bytes of a key file read; one is under 4 KB
ENTRY_MAX = 16 * 1024           # bytes of an entry file read; one is under 6 KB
ENTRIES_MOST = 64               # entry files read beside one key file; a key has one for each serial it had
ENTRY_FILE = re.compile(r".+-entry-[0-9]+\.json")   # as make new-key names one: <id>-entry-<serial>.json
READ_ONLY_KIND = "read_only_agent"                   # the other kind of key a super user signs (R4.24)
OLD_LEAD_NAME = "grange"        # what an entry file of agent-grange 1.1.0 calls its lead agent (R8.16)
# KeyProblem.kind when the key opens and its entry says it is not the one wanted (misfit()).
MISFITS = ("read-only", "another's", "another group")
ROUNDS_MAX = 10_000_000         # PBKDF2 rounds a file may ask for; openssl writes 2048

PROBLEMS = ("missing", "unreadable", "locked", "wrong passphrase", "not a key", "unsupported")  # KeyProblem.kind
# The library has ML-DSA-44 only where the OpenSSL it was built on does. The ones on PyPI all
# do; one compiled on a machine against its system's own may not.
NO_ML_DSA = "its cryptography library has no ML-DSA-44, which takes OpenSSL 3.5 or later"

_PBES2 = bytes.fromhex("2a864886f70d01050d")
_PBKDF2 = bytes.fromhex("2a864886f70d01050c")
_HMACS = {bytes.fromhex("2a864886f70d0207"): "sha1", bytes.fromhex("2a864886f70d0209"): "sha256",
          bytes.fromhex("2a864886f70d020a"): "sha384", bytes.fromhex("2a864886f70d020b"): "sha512"}
_AES_CBC = {bytes.fromhex("608648016503040102"): 16, bytes.fromhex("608648016503040116"): 24,
            bytes.fromhex("60864801650304012a"): 32}            # the cipher, and its key's bytes
_ML_DSA_44 = bytes.fromhex("608648016503040311")
_SEQUENCE, _OCTETS, _INTEGER, _OID, _SEED_ALONE = 0x30, 0x04, 0x02, 0x06, 0x80
_PEM = re.compile(rb"-----BEGIN ((?:ENCRYPTED )?PRIVATE KEY)-----(.*?)-----END \1-----", re.S)


class KeyProblem(Exception):
    """Why a key file can't be used. `kind` is one of PROBLEMS or of MISFITS; str() says it in
    a few words, and never holds anything from inside the key file. A misfit's words name the
    agent or the group its entry file gives, so they are shown and never logged."""

    def __init__(self, kind: str, words: str) -> None:
        super().__init__(words)
        self.kind = kind


@dataclass(frozen=True)
class Entry:
    """What an entry file says of a key (R4.11): the group, the kind of agent the key is for
    (SIGNER_KIND, a lead agent, or READ_ONLY_KIND), that agent's id, the key serial, and the
    public key as a grange writes one. Its signature is the super user's, which nothing here
    can check."""
    group: str
    kind: str
    agent: str
    key_serial: int
    public_key: str = field(repr=False)


class Key:
    """A lead agent's private key, held while agent-farm runs. `public` is its other half as
    a grange writes one: ml-dsa-44: and the key's 1312 bytes in base64. `entry` is the entry
    file's word on it, when one lay beside the file it was opened from (load())."""

    def __init__(self, private: mldsa.MLDSA44PrivateKey) -> None:
        self._private = private
        self.public = KEY_PREFIX + base64.b64encode(private.public_key().public_bytes_raw()).decode("ascii")
        self.entry: Entry | None = None

    def sign(self, text: bytes) -> bytes:
        return self._private.sign(text)

    def __repr__(self) -> str:
        return "Key(ml-dsa-44)"


def key_file(group: str, lead_agent: str, named: str = "") -> Path:
    """Where the lead agent's key file is looked for: the file the settings name, else where
    make new-key leaves one, ~/agent-grange-keys/<group>/<id>/<id>-private.pem. Never raises:
    this is asked each time the status is drawn."""
    if named:
        try:
            return Path(named).expanduser()
        except RuntimeError:            # ~name, for a user this computer does not have: as it is
            return Path(named)          # written, where no file is, and the status shows the name
    return Path.home() / KEYS_DIR / group / lead_agent / f"{lead_agent}{KEY_FILE_END}"


def load(path: Path, passphrase: str = "") -> Key:
    """The key in a file, or KeyProblem. With it, as Key.entry, what the entry file beside
    the key file says of it, when there is one that names this key."""
    try:
        with open(path, "rb") as f:
            pem = f.read(KEY_FILE_MAX + 1)
    except FileNotFoundError:
        raise KeyProblem("missing", "there is no such file") from None
    except OSError as e:
        raise KeyProblem("unreadable", e.strerror or type(e).__name__) from None
    except ValueError:                                  # a NUL in it, or half of a two-part character:
        raise KeyProblem("unreadable", "that is not a name a file can have") from None      # the system is not asked
    if len(pem) > KEY_FILE_MAX:
        raise KeyProblem("not a key", "it is too long to be a key file")
    key = read(pem, passphrase)
    key.entry = entry_for(key.public, entries_beside(path))
    return key


def read(pem: bytes, passphrase: str = "") -> Key:
    """The key in a key file's bytes, or KeyProblem: "locked" when it needs a passphrase and
    none was given, "wrong passphrase", "not a key" for anything that isn't an ML-DSA-44
    private key with its seed, or "unsupported" where the file is such a key and this copy of
    agent-farm cannot use one (NO_ML_DSA)."""
    block = _PEM.search(pem)
    if block is None:
        raise KeyProblem("not a key", "it is not a private key in PEM")
    try:
        der = base64.b64decode(block[2], validate=False)
    except (binascii.Error, ValueError):
        raise KeyProblem("not a key", "it is not a private key in PEM") from None
    if block[1] == b"PRIVATE KEY":                      # no passphrase on it
        try:
            return _key(der)
        except ValueError:
            raise KeyProblem("not a key", "it does not hold a private key") from None
    if not passphrase:
        raise KeyProblem("locked", "it needs its passphrase")
    try:
        plain = _unwrap(der, passphrase.encode("utf-8"))
    except ValueError:
        raise KeyProblem("not a key", "it does not hold a private key") from None
    try:
        return _key(plain)
    except KeyProblem:
        raise
    except ValueError:                                  # what a wrong key leaves is not a key
        raise KeyProblem("wrong passphrase", "that is not its passphrase") from None


def _items(der: bytes) -> list[tuple[int, bytes]]:
    """The (tag, value) items that make up `der`, end to end; ValueError unless they fill it
    exactly. Short tags and definite lengths only, which is all DER has here."""
    out, i, n = [], 0, len(der)
    while i < n:
        if i + 2 > n or der[i] & 0x1F == 0x1F:
            raise ValueError("der")
        tag, size, i = der[i], der[i + 1], i + 2
        if size & 0x80:
            k = size & 0x7F
            if not 1 <= k <= 4 or i + k > n:
                raise ValueError("der")
            size, i = int.from_bytes(der[i:i + k], "big"), i + k
        if i + size > n:
            raise ValueError("der")
        out.append((tag, der[i:i + size]))
        i += size
    return out


def _one(der: bytes, tag: int) -> bytes:
    """The value of the single item `der` is, which must have this tag."""
    found = _items(der)
    if len(found) != 1 or found[0][0] != tag:
        raise ValueError("der")
    return found[0][1]


def _fields(der: bytes, *tags: int) -> list[bytes]:
    """The values of a sequence's first items, which must have these tags; more may follow."""
    found = _items(der)
    if len(found) < len(tags) or any(t != tag for (t, _), tag in zip(found, tags)):
        raise ValueError("der")
    return [v for _, v in found[:len(tags)]]


def _unwrap(der: bytes, passphrase: bytes) -> bytes:
    """What an EncryptedPrivateKeyInfo holds, decrypted: PBES2 with PBKDF2 and AES-CBC, the
    wrapper openssl writes. KeyProblem for any other wrapper (_other_wrapper()), for one that
    asks for more rounds than ROUNDS_MAX, and when what comes out is not padded as an
    encrypted key is, which is what a wrong passphrase gives nearly every time. ValueError
    when the file is not such a structure. Each way is known by its name, and what follows a
    name is read only once the name is one opened here: another way lays out what follows
    its own (AES-GCM has a nonce and a length where CBC has 16 bytes)."""
    how, data = _fields(_one(der, _SEQUENCE), _SEQUENCE, _OCTETS)
    if _fields(how, _OID)[0] != _PBES2:
        raise _other_wrapper()
    kdf, enc = _fields(_fields(how, _OID, _SEQUENCE)[1], _SEQUENCE, _SEQUENCE)
    kdf_oid, enc_oid = _fields(kdf, _OID)[0], _fields(enc, _OID)[0]
    if kdf_oid != _PBKDF2 or enc_oid not in _AES_CBC:
        raise _other_wrapper()
    kdf_params, iv = _fields(kdf, _OID, _SEQUENCE)[1], _fields(enc, _OID, _OCTETS)[1]
    salt, rounds = _fields(kdf_params, _OCTETS, _INTEGER)
    digest = "sha1"                                     # PBKDF2's own default
    for tag, value in _items(kdf_params)[2:]:
        if tag == _SEQUENCE:
            digest = _HMACS.get(_fields(value, _OID)[0], "")
    rounds = int.from_bytes(rounds, "big")
    if not digest:
        raise _other_wrapper()
    if not 1 <= rounds <= ROUNDS_MAX:                   # the file names the count: this is the limit on it
        raise KeyProblem("not a key", "it asks for more work to open than a key file does")
    if len(iv) != 16 or not data or len(data) % 16:
        raise ValueError("der")
    key = hashlib.pbkdf2_hmac(digest, passphrase, salt, rounds, _AES_CBC[enc_oid])
    d = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    plain = d.update(data) + d.finalize()
    pad = plain[-1]
    if not 1 <= pad <= 16 or plain[-pad:] != bytes([pad]) * pad:
        raise KeyProblem("wrong passphrase", "that is not its passphrase")
    return plain[:-pad]


def _key(der: bytes) -> Key:
    """The key in a PrivateKeyInfo. ValueError when it is not one; KeyProblem when it is one
    that can't be used: another kind of key, or an ML-DSA-44 key in a form that is not read
    here, the one written without its seed among them. What names itself an ML-DSA-44 key is
    one, so nothing past that name is a ValueError: read() takes a ValueError from a file it
    has unlocked for the leavings of a wrong passphrase, and no wrong passphrase leaves the
    name."""
    _version, algorithm, private = _fields(_one(der, _SEQUENCE), _INTEGER, _SEQUENCE, _OCTETS)
    if _fields(algorithm, _OID)[0] != _ML_DSA_44:
        raise KeyProblem("not a key", "it is not an ML-DSA-44 key")
    try:
        seed, expanded = _seed(private)
    except ValueError:
        raise KeyProblem("not a key", "it holds an ML-DSA-44 key in a form agent-farm does not read") from None
    try:
        private = mldsa.MLDSA44PrivateKey.from_seed_bytes(seed)
    except UnsupportedAlgorithm:                        # no ValueError: it would leave read() uncaught
        raise KeyProblem("unsupported", NO_ML_DSA) from None
    if expanded is not None:
        # The wrapper has no check of its own, so a damaged byte in the seed would open as
        # some other key. The long key names its public key twice over (FIPS 204: it begins
        # with rho, which begins the public key too, and after K holds tr, SHAKE256 of the
        # public key to 64 bytes), and the seed must make that public key.
        public = private.public_key().public_bytes_raw()
        if expanded[:32] != public[:32] or expanded[64:128] != hashlib.shake_256(public).digest(64):
            raise KeyProblem("not a key", "it is damaged: its seed does not make the key beside it")
    return Key(private)


def _seed(private: bytes) -> tuple[bytes, bytes | None]:
    """The seed in what a PrivateKeyInfo holds for an ML-DSA-44 key, and the long key beside
    it, or None where the seed is alone. ValueError when it is in neither form; KeyProblem
    for the long key by itself."""
    (tag, value), = _items(private)
    expanded = None
    if tag == _SEQUENCE:                                # the seed and the key made from it
        seed, expanded = _fields(value, _OCTETS, _OCTETS)
        if len(expanded) != EXPANDED_BYTES:
            raise ValueError("der")
    elif tag == _SEED_ALONE:                            # with nothing beside it to hold it to: what
        seed = value                                    # signs with the key compares its public half
    elif tag == _OCTETS:
        raise KeyProblem("not a key", "it holds the key without the seed it was made from, "
                                      "which agent-farm needs")
    else:
        raise ValueError("der")
    if len(seed) != SEED_BYTES:
        raise ValueError("der")
    return seed, expanded


def _other_wrapper() -> KeyProblem:
    """A file locked some other way than the one _unwrap() opens: another scheme, another way
    from passphrase to key, another cipher. It is refused here and now. The cryptography
    library can open some of them, but only for a key written as its seed alone, which
    openssl does not write; and it does whatever work the file asks for, with no limit of
    ours: minutes for the most rounds it takes, and for more than 2**31 - 1 it stops with an
    error that is no Exception, which nothing here catches."""
    return KeyProblem("not a key", "it is locked in another way than make new-key's, the one agent-farm opens")


# ---- the entry file ---------------------------------------------------------------

def _base64_of(text: object, size: int) -> bool:
    """Whether `text` is `size` bytes in base64, in the one spelling that decoding and encoding
    again gives back (R4.11)."""
    if not isinstance(text, str) or len(text) != 4 * ((size + 2) // 3):
        return False
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return False
    return len(raw) == size and base64.b64encode(raw).decode("ascii") == text


def entry(data: bytes) -> Entry | None:
    """The entry in an entry file's bytes, or None for anything that is not a well-formed
    entry of a key (R4.11): JSON with `signed` and `sig`, format_version 1, a group, exactly
    one of lead_agent and read_only_agent, a key serial and a public key. A removal, which
    has null where the key would be, is no key's entry. An entry file made with agent-grange
    1.1.0 names its lead agent as `grange`; it is the same entry, and agent-grange's own tool
    reads it so (R8.16), so it is read here as that lead agent's. Never raises."""
    try:
        said = json.loads(data)
    except Exception:                       # not JSON, not UTF-8, too deep
        return None
    signed = said.get("signed") if isinstance(said, dict) else None
    if not isinstance(signed, dict) or not _base64_of(said.get("sig"), SIG_BYTES):
        return None
    version, group, serial, public = (signed.get(k) for k in ("format_version", "group", "key_serial", "public_key"))
    names = [(kind, signed[kind]) for kind in (SIGNER_KIND, READ_ONLY_KIND) if kind in signed]
    if not names and OLD_LEAD_NAME in signed:
        names = [(SIGNER_KIND, signed[OLD_LEAD_NAME])]
    if len(names) != 1:
        return None
    kind, agent = names[0]
    if isinstance(version, bool) or version != FORMAT_VERSION \
            or not isinstance(group, str) or not ID.fullmatch(group) \
            or not isinstance(agent, str) or not ID.fullmatch(agent) \
            or isinstance(serial, bool) or not isinstance(serial, int) or not 1 <= serial <= SERIAL_MAX \
            or not isinstance(public, str) or not public.startswith(KEY_PREFIX) \
            or not _base64_of(public[len(KEY_PREFIX):], KEY_BYTES):
        return None
    return Entry(group, kind, agent, serial, public)


def entries_beside(path: Path) -> list[Entry]:
    """The entries in the entry files that lie in a key file's folder, as make new-key names
    them, <id>-entry-<serial>.json: at most ENTRIES_MOST files, each read to ENTRY_MAX bytes.
    Whatever is not an entry is passed over, and so is a folder that cannot be read. Never
    raises. It reads files, so never on the thread that draws."""
    found = []
    try:
        with os.scandir(path.parent) as folder:
            files = sorted((f.name, f.path) for f in folder if ENTRY_FILE.fullmatch(f.name) and f.is_file())
    except (OSError, ValueError):
        return found
    for _name, where in files[:ENTRIES_MOST]:
        try:
            with open(where, "rb") as f:
                data = f.read(ENTRY_MAX + 1)
        except (OSError, ValueError):
            continue
        one = entry(data) if len(data) <= ENTRY_MAX else None
        if one is not None:
            found.append(one)
    return found


def entry_for(public: str, entries: list[Entry]) -> Entry | None:
    """The entry that names a key, by its public half: the one with the highest serial when
    several do (an entry made again for a key keeps its serial, so that is rare). None when
    none does, which is every key whose entry file was not kept with it."""
    mine = [e for e in entries if e.public_key == public]
    return max(mine, key=lambda e: e.key_serial) if mine else None


def named_by(entries: list[Entry], key_file_name: str = "") -> str:
    """The lead agent id that the entry files beside a key file give, before the key is open
    and its own entry can be told from the rest: the one id they name, or, when they name
    several, the one the key file is named for (<id>-private.pem). "" when that settles
    nothing. It fills in an id that was not typed; the key's own entry is still held to it
    once the key is open (misfit())."""
    ids = {e.agent for e in entries if e.kind == SIGNER_KIND}
    if len(ids) == 1:
        return next(iter(ids))
    stem = key_file_name[:-len(KEY_FILE_END)] if key_file_name.endswith(KEY_FILE_END) else ""
    return stem if stem in ids else ""


def misfit(key: Key, group: str = "", lead_agent: str = "") -> KeyProblem | None:
    """Why an open key is not one to report these sessions with, by its entry file, or None:
    it is a read-only agent's key, or another lead agent's than the settings name, or a key
    for another group than the settings file names. A group left at its default is no
    choice of one, and the entry's is used (grange.Lead). A key with no entry file is held
    to nothing here: a grange says what it remembers of it."""
    e = key.entry
    if e is None:
        return None
    if e.kind != SIGNER_KIND:
        return KeyProblem("read-only", "the entry file beside it says it is a read-only agent's key, "
                                       "and sessions are reported with a lead agent's")
    if lead_agent and e.agent != lead_agent:
        return KeyProblem("another's", f"the entry file beside it says it is {e.agent}'s key, not {lead_agent}'s. "
                                       f"Give that id as the lead agent id, or name {lead_agent}'s key file")
    if group and group != DEFAULT_GROUP and e.group != group:
        return KeyProblem("another group", f"the entry file beside it says it is a key for the group {e.group}, "
                                           f"and the settings file names the group {group}")
    return None


# ---- what is signed ---------------------------------------------------------------

def statement_text(group: str, lead_agent: str, key_serial: int, statement_serial: int,
                   expires_at: int, agents: list[dict]) -> bytes:
    """The text a statement's signature covers (R4.15): six lines, then one for each agent in
    the order of the list, its github_account, agent_name and state each in base64 with a
    space between. Every line ends with a line feed. A grange builds the same text from the
    fields it is sent, so nothing about the JSON's own spelling matters."""
    rows = [f"agent-grange statement v{FORMAT_VERSION}", group, lead_agent,
            f"{key_serial:d}", f"{statement_serial:d}", f"{expires_at:d}"]
    for a in agents:
        rows.append(" ".join(base64.b64encode(a[k].encode("utf-8")).decode("ascii")
                             for k in ("github_account", "agent_name", "state")))
    return ("\n".join(rows) + "\n").encode("utf-8")


def statement(key: Key, group: str, lead_agent: str, key_serial: int, statement_serial: int,
              expires_at: int, agents: list[dict]) -> bytes:
    """A signed statement as the body of PUT /v1/statement (4.5): everything the signature
    covers under "signed", and the signature in base64 under "sig". `agents` are dicts with
    github_account, agent_name and state; nothing else in one is sent. ValueError for a
    number a grange would refuse, so a statement that can't be taken is never signed."""
    for n in (key_serial, statement_serial, expires_at):
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= SERIAL_MAX:
            raise ValueError("a serial or a time out of range")
    agents = [{k: a[k] for k in ("github_account", "agent_name", "state")} for a in agents]
    sig = key.sign(statement_text(group, lead_agent, key_serial, statement_serial, expires_at, agents))
    return json.dumps({"signed": {"format_version": FORMAT_VERSION, "group": group, "lead_agent": lead_agent,
                                  "key_serial": key_serial, "statement_serial": statement_serial,
                                  "expires_at": expires_at, "agents": agents},
                       "sig": base64.b64encode(sig).decode("ascii")},
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def call_text(group: str, lead_agent: str, key_serial: int, signed_at: int, method: str, target: str,
              body: bytes | None = None) -> bytes:
    """The text a call's signature covers (R5.45): nine lines, each ended by a line feed. The
    first is the call's own, so the signature of a call is that of no statement; then the
    group, the kind of key, the lead agent id and its key serial, the time of signing in
    milliseconds, the method in capitals, the request target exactly as the request line has
    it (the path, and the query when there is one), and the SHA-256 of the body as it is
    sent, which for a call with none is the SHA-256 of nothing. So a signature made for one
    call serves no other."""
    rows = [CALL_FIRST_LINE, group, SIGNER_KIND, lead_agent, f"{key_serial:d}", f"{signed_at:d}",
            method.upper(), target, hashlib.sha256(body or b"").hexdigest()]
    return ("\n".join(rows) + "\n").encode("utf-8")


def call_headers(key: Key, group: str, lead_agent: str, key_serial: int, signed_at: int, method: str,
                 target: str, body: bytes | None = None) -> dict[str, str]:
    """The six headers that sign one call to a grange (R5.44): which key signed it, when, and
    the signature over call_text() in base64. ValueError for a number a grange would refuse."""
    for n in (key_serial, signed_at):
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= SERIAL_MAX:
            raise ValueError("a serial or a time out of range")
    sig = key.sign(call_text(group, lead_agent, key_serial, signed_at, method, target, body))
    return {CALL_GROUP: group, CALL_KIND: SIGNER_KIND, CALL_ID: lead_agent, CALL_SERIAL: f"{key_serial:d}",
            CALL_AT: f"{signed_at:d}", CALL_SIG: base64.b64encode(sig).decode("ascii")}
