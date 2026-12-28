"""The key agent-farm signs with and what it signs (grange_key.py).

tests/data/grange holds a key made for these tests alone, the way agent-grange's make new-key
makes one (openssl 3.5: genpkey -algorithm ML-DSA-44 -aes256), with its public half; its
passphrase is PASSPHRASE below, and it signs nothing anywhere else. statement_example.json is
agent-grange's own docker/tests/statement_example.json: a key entry, statements, and the text
each signature covers, made with keys that were thrown away.
"""
import base64
import hashlib
import json
import os
import random
import shutil
import subprocess
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, mldsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import grange
import grange_key
from grange_key import KeyProblem

REAL_OPEN_KEY = grange.open_key         # conftest gives every test a stand-in for the module's
DATA = Path(__file__).parent / "data" / "grange"
PEM = (DATA / "throwaway-private.pem").read_bytes()
PASSPHRASE = "a made-up passphrase for the tests"
EXAMPLE = json.loads((DATA / "statement_example.json").read_text())
AGENTS = [{"github_account": "mira", "agent_name": "barn-door-pr-7 fix tests", "state": "busy"},
          {"github_account": "mira", "agent_name": "hayloft-pr-12 review", "state": "waiting"}]


def public_bytes(text: str) -> bytes:
    assert text.startswith("ml-dsa-44:")
    return base64.b64decode(text.removeprefix("ml-dsa-44:"), validate=True)


def checks(public: str, sig: bytes, text: bytes) -> bool:
    """Whether sig is the signature of text under a public key written as a grange writes one."""
    try:
        mldsa.MLDSA44PublicKey.from_public_bytes(public_bytes(public)).verify(sig, text)
    except InvalidSignature:
        return False
    return True


def problem(pem: bytes, passphrase: str = "") -> KeyProblem:
    with pytest.raises(KeyProblem) as e:
        grange_key.read(pem, passphrase)
    assert e.value.kind in grange_key.PROBLEMS
    return e.value


def pem_of(der: bytes, label: str = "PRIVATE KEY") -> bytes:
    body = base64.encodebytes(der).decode()
    return f"-----BEGIN {label}-----\n{body}-----END {label}-----\n".encode()


def der(tag: int, value: bytes) -> bytes:
    n = len(value)
    size = bytes([n]) if n < 128 else bytes([0x80 | len(n.to_bytes((n.bit_length() + 7) // 8, "big"))]) \
        + n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([tag]) + size + value


def private_key_info(inner: bytes, oid: str = "608648016503040311") -> bytes:
    """A PKCS#8 PrivateKeyInfo around `inner`, by default for ML-DSA-44."""
    return der(0x30, der(0x02, b"\0") + der(0x30, der(0x06, bytes.fromhex(oid))) + der(0x04, inner))


def named(oid: str, *after: bytes) -> bytes:
    """A way of locking, as a key file names one: its name, then whatever goes with it."""
    return der(0x30, der(0x06, bytes.fromhex(oid)) + b"".join(after))


SALT, IV, ROUNDS = bytes(range(8)), bytes(range(16)), 2048
PBKDF2 = named("2a864886f70d01050c", der(0x30, der(0x04, SALT) + der(0x02, ROUNDS.to_bytes(2, "big"))
                                         + named("2a864886f70d0209", der(0x05, b""))))        # with HMAC-SHA256
AES_256_CBC = named("60864801650304012a", der(0x04, IV))


def wrapped(data: bytes, kdf: bytes = PBKDF2, cipher: bytes = AES_256_CBC, scheme: bytes = b"") -> bytes:
    """A key file whose encrypted part is `data`, locked as openssl locks one (PBES2, a key by
    PBKDF2, then AES-256 in CBC mode) unless a way is given in place of one of those."""
    how = scheme or named("2a864886f70d01050d", der(0x30, kdf + cipher))
    return pem_of(der(0x30, how + der(0x04, data)), "ENCRYPTED PRIVATE KEY")


def locked(plain: bytes, passphrase: str) -> bytes:
    """A key file that holds `plain` under a passphrase, wrapped as openssl wraps one."""
    pad = 16 - len(plain) % 16
    e = Cipher(algorithms.AES(hashlib.pbkdf2_hmac("sha256", passphrase.encode(), SALT, ROUNDS, 32)),
               modes.CBC(IV)).encryptor()
    return wrapped(e.update(plain + bytes([pad]) * pad) + e.finalize())


# ---- the key file ----------------------------------------------------------------

def test_the_key_file_openssl_writes_opens_with_its_passphrase():
    key = grange_key.read(PEM, PASSPHRASE)
    theirs = serialization.load_pem_public_key((DATA / "throwaway-public.pem").read_bytes())
    assert public_bytes(key.public) == theirs.public_bytes_raw()
    assert len(public_bytes(key.public)) == grange_key.KEY_BYTES


def test_without_its_passphrase_the_file_is_locked_and_with_another_it_is_wrong():
    assert problem(PEM).kind == "locked"
    for wrong in ("x", PASSPHRASE + " ", PASSPHRASE.upper(), "pâté", "\n", "0" * 300):
        assert problem(PEM, wrong).kind == "wrong passphrase"


def test_many_wrong_passphrases_are_all_wrong_never_an_error():
    """One wrong passphrase in 256 leaves bytes that end like padding, and what is under
    them is then read as a key; that must come out as a wrong passphrase too."""
    for i in range(600):
        assert problem(PEM, f"not it {i}").kind == "wrong passphrase"


def test_a_passphrase_with_characters_beyond_ascii_opens_its_key():
    private = mldsa.MLDSA44PrivateKey.generate()
    word = "pâté 牧场 🚜"
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.BestAvailableEncryption(word.encode()))
    assert public_bytes(grange_key.read(pem, word).public) == private.public_key().public_bytes_raw()
    assert problem(pem, "pate").kind == "wrong passphrase"


def test_a_key_written_as_its_seed_alone_opens_locked_or_not():
    private = mldsa.MLDSA44PrivateKey.generate()
    ours = private.public_key().public_bytes_raw()
    locked = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                   serialization.BestAvailableEncryption(b"hay"))
    plain = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption())
    assert public_bytes(grange_key.read(locked, "hay").public) == ours
    assert public_bytes(grange_key.read(plain).public) == ours
    assert public_bytes(grange_key.read(plain, "a passphrase it does not need").public) == ours


def long_key(seed: bytes) -> bytes:
    """A stand-in for the key ML-DSA-44 makes from a seed: the two parts of it that name the
    public key (FIPS 204), and zeros for the rest, which grange_key never reads."""
    public = mldsa.MLDSA44PrivateKey.from_seed_bytes(seed).public_key().public_bytes_raw()
    return public[:32] + bytes(32) + hashlib.shake_256(public).digest(64) + bytes(grange_key.EXPANDED_BYTES - 128)


def test_the_seed_beside_the_key_made_from_it_is_the_form_openssl_writes():
    """The fixture is that form; this one is built here, so the form is pinned whatever
    openssl made the fixture: SEQUENCE { OCTET STRING seed, OCTET STRING expanded key }."""
    seed = bytes(range(32))
    both = der(0x30, der(0x04, seed) + der(0x04, long_key(seed)))
    key = grange_key.read(pem_of(private_key_info(both)))
    assert key.public == grange_key.Key(mldsa.MLDSA44PrivateKey.from_seed_bytes(seed)).public


def test_a_seed_that_does_not_make_the_key_beside_it_is_damage_not_another_key():
    """Nothing in the wrapper would notice a changed seed, and a changed seed is another key."""
    seed, other = bytes(range(32)), bytes(range(1, 33))
    p = problem(pem_of(private_key_info(der(0x30, der(0x04, other) + der(0x04, long_key(seed))))))
    assert p.kind == "not a key" and "damaged" in str(p)
    for at in (0, 31, 64, 127):                         # either naming of the public key, changed
        key = bytearray(long_key(seed))
        key[at] ^= 1
        p = problem(pem_of(private_key_info(der(0x30, der(0x04, seed) + der(0x04, bytes(key))))))
        assert p.kind == "not a key" and "damaged" in str(p)


def test_a_seed_alone_has_nothing_to_be_held_to_so_its_public_half_is_what_tells():
    """Any 32 bytes are a seed. A file that holds the seed alone opens as another key when a
    byte of the seed is changed, locked or not, and nothing in the file says so: what signs
    with the key first compares its public half with the one a grange remembers (grange_key.py
    says so, and grange.put_statement() does it). The two keys never have the same public
    half, so that tells."""
    seed = bytes(range(32))
    whole = grange_key.read(pem_of(private_key_info(der(0x80, seed))))
    for at in (0, 15, 31):
        changed = bytearray(seed)
        changed[at] ^= 1
        other = grange_key.read(pem_of(private_key_info(der(0x80, bytes(changed)))))
        assert other.public != whole.public
    private = mldsa.MLDSA44PrivateKey.from_seed_bytes(seed)
    locked = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                   serialization.BestAvailableEncryption(b"hay"))
    assert grange_key.read(locked, "hay").public == whole.public
    body = base64.b64decode(b"".join(locked.splitlines()[1:-1]))
    opened = set()
    for i in range(len(body) - 64, len(body)):          # the encrypted key: four blocks of 16
        try:
            opened.add(grange_key.read(pem_of(body[:i] + bytes([body[i] ^ 0x55]) + body[i + 1:],
                                              "ENCRYPTED PRIVATE KEY"), "hay").public)
        except KeyProblem as e:
            assert e.kind in ("not a key", "wrong passphrase")
    assert opened and whole.public not in opened        # some open, each as a key that is not this one


def test_a_copy_whose_library_has_no_ml_dsa_says_so_of_a_key_and_never_raises(monkeypatch, tmp_path):
    """The cryptography library has ML-DSA-44 only where the OpenSSL it was built on does, 3.5
    and later, and elsewhere refuses with an error of its own, which is no ValueError. Opening
    a key let that error out. It is a problem of a kind of its own: the file is a good key,
    and it is this copy of agent-farm that cannot use one."""
    def none(cls, seed):
        raise UnsupportedAlgorithm("ML-DSA-44 is not supported by this backend.")
    monkeypatch.setattr(mldsa.MLDSA44PrivateKey, "from_seed_bytes", classmethod(none))
    plain = pem_of(private_key_info(der(0x80, bytes(range(32)))))
    for p in (problem(PEM, PASSPHRASE), problem(plain), problem(plain, "a passphrase it does not need")):
        assert p.kind == "unsupported" and str(p) == grange_key.NO_ML_DSA
    path = tmp_path / "barn-private.pem"
    path.write_bytes(PEM)
    with pytest.raises(KeyProblem) as e:
        grange_key.load(path, PASSPHRASE)
    assert e.value.kind == "unsupported"
    assert problem(PEM).kind == "locked" and problem(PEM, "not it").kind == "wrong passphrase"     # as before
    assert problem(pem_of(private_key_info(bytes(32), oid="2b6570"))).kind == "not a key"


UNREAD_FORMS = {        # an ML-DSA-44 key each one, in a form some tool writes and agent-farm does not read
    "the seed with nothing around it": bytes(range(32)),
    "the long key with nothing around it": bytes(grange_key.EXPANDED_BYTES),
    "a seed that is too short": der(0x80, bytes(range(31))),
    "a seed under another tag": der(0x0c, bytes(range(32))),
    "a long key that is too short beside the seed": der(0x30, der(0x04, bytes(range(32))) + der(0x04, bytes(2559))),
    "two things where one belongs": der(0x80, bytes(range(32))) + der(0x80, bytes(range(32))),
}


@pytest.mark.parametrize("which", UNREAD_FORMS)
def test_a_key_in_a_form_that_is_not_read_is_not_a_wrong_passphrase(which):
    """A file that opens with its passphrase and names itself an ML-DSA-44 key had the right
    passphrase, whatever comes after the name. Called wrong, it would be typed again without
    end. It is said as the same file is said with no passphrase on it."""
    info = private_key_info(UNREAD_FORMS[which])
    plain, under = problem(pem_of(info)), problem(locked(info, "hay"), "hay")
    assert (plain.kind, str(plain)) == (under.kind, str(under))
    assert under.kind == "not a key" and "a form agent-farm does not read" in str(under)
    assert problem(locked(info, "hay"), "straw").kind == "wrong passphrase"
    assert problem(locked(info, "hay")).kind == "locked"


def test_the_wrapper_these_tests_make_is_one_agent_farm_opens():
    seed = bytes(range(32))
    key = grange_key.read(locked(private_key_info(der(0x80, seed)), "pâté"), "pâté")
    assert key.public == grange_key.Key(mldsa.MLDSA44PrivateKey.from_seed_bytes(seed)).public
    whole = private_key_info(der(0x04, bytes(grange_key.EXPANDED_BYTES)))      # the long key alone, as before
    assert "without the seed" in str(problem(locked(whole, "hay"), "hay"))
    other = private_key_info(bytes(32), oid="2b6570")                         # another kind of key, as before
    assert str(problem(locked(other, "hay"), "hay")) == "it is not an ML-DSA-44 key"
    assert problem(locked(b"not a key at all", "hay"), "hay").kind == "wrong passphrase"   # what a wrong one leaves


def test_a_key_written_without_its_seed_is_refused_and_says_why():
    p = problem(pem_of(private_key_info(der(0x04, bytes(grange_key.EXPANDED_BYTES)))))
    assert p.kind == "not a key" and "seed" in str(p)


def test_a_key_of_another_kind_is_refused():
    other = ed25519.Ed25519PrivateKey.generate()
    plain = other.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    locked = other.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                 serialization.BestAvailableEncryption(b"hay"))
    assert "ML-DSA-44" in str(problem(plain)) and problem(plain).kind == "not a key"
    assert "ML-DSA-44" in str(problem(locked, "hay")) and problem(locked, "hay").kind == "not a key"


@pytest.mark.parametrize("what", [
    b"", b"not a key at all\n", b"\xff\xfe\x00" * 40,
    (DATA / "throwaway-public.pem").read_bytes(),
    b"-----BEGIN PRIVATE KEY-----\n!!!!\n-----END PRIVATE KEY-----\n",
    b"-----BEGIN PRIVATE KEY-----\n-----END PRIVATE KEY-----\n",
    b"-----BEGIN ENCRYPTED PRIVATE KEY-----\nAAAA\n-----END ENCRYPTED PRIVATE KEY-----\n",
    b"-----BEGIN ENCRYPTED PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n",
    pem_of(private_key_info(der(0x30, der(0x04, bytes(31)) + der(0x04, bytes(2560))))),   # a short seed
    pem_of(private_key_info(der(0x30, der(0x04, bytes(32)) + der(0x04, bytes(100))))),    # a short key
    pem_of(private_key_info(der(0x80, bytes(33)))),
    pem_of(private_key_info(b"")),
    pem_of(der(0x30, b"") + b"\0"),
])
def test_what_is_not_a_key_file_is_refused_never_an_error(what):
    assert problem(what, "hay").kind == "not a key"


def test_a_damaged_key_file_is_refused_or_opens_as_the_same_key_never_as_another():
    """Cut short anywhere, or with any byte changed: a refusal, or, where the change touched
    nothing that is read (white space, the part of the long key past its two names), the same
    key. Never another key, and never any other error."""
    rng = random.Random(7)
    whole = grange_key.read(PEM, PASSPHRASE).public
    damaged = [PEM[:n] for n in range(0, len(PEM), 37)]
    for _ in range(400):
        i = rng.randrange(len(PEM))
        damaged.append(PEM[:i] + bytes([rng.randrange(256)]) + PEM[i + 1:])
    body = base64.b64decode(b"".join(PEM.splitlines()[1:-1]))
    for _ in range(600):                                # inside the structure, past the base64
        i = rng.randrange(len(body))
        damaged.append(pem_of(body[:i] + bytes([rng.randrange(256)]) + body[i + 1:], "ENCRYPTED PRIVATE KEY"))
    refused = 0
    for pem in damaged:
        try:
            assert grange_key.read(pem, PASSPHRASE).public == whole
        except KeyProblem as e:
            assert e.kind in grange_key.PROBLEMS
            refused += 1
    assert refused > 100


def test_any_change_where_the_seed_lies_is_refused():
    """The encrypted key starts 101 bytes into the file's structure, and the seed is within
    its first four 16-byte blocks; a changed byte there spoils the block it is in."""
    body = base64.b64decode(b"".join(PEM.splitlines()[1:-1]))
    start = len(body) - 2640                            # the encrypted bytes are the file's last item
    assert body[start - 4:start] == bytes.fromhex("04820a50")
    for i in range(start, start + 64):
        pem = pem_of(body[:i] + bytes([body[i] ^ 0x55]) + body[i + 1:], "ENCRYPTED PRIVATE KEY")
        assert problem(pem, PASSPHRASE).kind in ("not a key", "wrong passphrase"), i


BODY = base64.b64decode(b"".join(PEM.splitlines()[1:-1]))


def asking_for(rounds: int) -> bytes:
    """The key file's body with its PBKDF2 round count, 2048, made `rounds`."""
    old = der(0x02, (2048).to_bytes(2, "big"))
    assert BODY.count(old) == 1
    new = der(0x02, rounds.to_bytes(rounds.bit_length() // 8 + 1, "big"))
    body, grow = BODY.replace(old, new), len(new) - len(old)
    for at in (5, 18, 20, 33):                          # the lengths that enclose the round count: each
        assert body[at] + grow < 0x80                   # one byte, as openssl writes them
        body = body[:at] + bytes([body[at] + grow]) + body[at + 1:]
    return body[:2] + (int.from_bytes(body[2:4], "big") + grow).to_bytes(2, "big") + body[4:]


def test_a_round_count_is_changed_in_a_file_that_is_still_a_key_file():
    assert asking_for(2048) == BODY
    assert problem(pem_of(asking_for(4096), "ENCRYPTED PRIVATE KEY"), PASSPHRASE).kind == "wrong passphrase"


@pytest.mark.parametrize("rounds", [grange_key.ROUNDS_MAX + 1, 2**31 - 1, 2**31, 2**40])
def test_a_file_that_asks_for_absurd_work_is_refused_without_doing_it(monkeypatch, rounds):
    """PBKDF2's round count is the file's to name. One past ROUNDS_MAX is not worked on."""
    monkeypatch.setattr(grange_key.hashlib, "pbkdf2_hmac", lambda *a: pytest.fail("worked on it"))
    p = problem(pem_of(asking_for(rounds), "ENCRYPTED PRIVATE KEY"), PASSPHRASE)
    assert p.kind == "not a key" and "work" in str(p)


OTHER_WRAPPERS = {      # each is one name in the file changed for another of the same length
    "another scheme, PBES1": ("2a864886f70d01050d", "2a864886f70d01050a"),
    "scrypt for PBKDF2": ("2a864886f70d01050c", "2b06010401da47040b"),
    "another cipher, AES-256-GCM": ("60864801650304012a", "60864801650304012e"),
    "another digest, SHA-224": ("2a864886f70d0209", "2a864886f70d0208"),
}


@pytest.mark.parametrize("which", OTHER_WRAPPERS)
@pytest.mark.parametrize("rounds", [2048, grange_key.ROUNDS_MAX + 1, 2**31 - 1, 2**31, 2**40])
def test_a_file_locked_some_other_way_is_refused_at_once_whatever_work_it_asks_for(monkeypatch, which, rounds):
    """Such a file once went to the cryptography library to try. The library does the work
    the file names, minutes of it for 2**31 - 1 rounds, and for more it stops with an error
    that is no Exception. make new-key writes no such file."""
    old, new = (bytes.fromhex(h) for h in OTHER_WRAPPERS[which])
    body = asking_for(rounds)
    assert body.count(old) == 1
    monkeypatch.setattr(grange_key.hashlib, "pbkdf2_hmac", lambda *a: pytest.fail("worked on it"))
    monkeypatch.setattr(serialization, "load_pem_private_key", lambda *a, **k: pytest.fail("handed on"))
    p = problem(pem_of(body.replace(old, new), "ENCRYPTED PRIVATE KEY"), PASSPHRASE)
    assert p.kind == "not a key" and "make new-key" in str(p)


LAID_OUT_ANOTHER_WAY = {    # each a way agent-farm does not open, with what follows its name as that way has it
    "AES-256-GCM, with its nonce and the length of its tag":
        dict(cipher=named("60864801650304012e", der(0x30, der(0x04, bytes(12)) + der(0x02, b"\x10")))),
    "a cipher with nothing after its name": dict(cipher=named("60864801650304012e")),
    "scrypt, with its four numbers":
        dict(kdf=named("2b06010401da47040b", der(0x30, der(0x04, SALT) + der(0x02, b"\x40\x00")
                                                 + der(0x02, b"\x08") + der(0x02, b"\x01")))),
    "a way from passphrase to key with nothing after its name": dict(kdf=named("2b06010401da47040b", der(0x05, b""))),
    "another scheme with nothing after its name": dict(scheme=named("2a864886f70d010503", der(0x05, b""))),
    "another scheme, and no more": dict(scheme=named("2a864886f70d010503")),
}


@pytest.mark.parametrize("which", LAID_OUT_ANOTHER_WAY)
def test_a_way_of_locking_is_known_by_its_name_before_what_follows_the_name_is_read(monkeypatch, which):
    """Above, one name is changed for another and what follows it is left as CBC's or PBKDF2's.
    A real file locked another way has that way's own things after the name, and is told the
    same: locked another way than make new-key's, and no work done on it."""
    monkeypatch.setattr(grange_key.hashlib, "pbkdf2_hmac", lambda *a: pytest.fail("worked on it"))
    p = problem(wrapped(bytes(64), **LAID_OUT_ANOTHER_WAY[which]), "hay")
    assert p.kind == "not a key" and "make new-key" in str(p)


def test_what_names_no_way_of_locking_holds_no_private_key():
    for how in (der(0x30, b""), der(0x30, der(0x04, b"no name")), der(0x04, b"not a list")):
        assert str(problem(wrapped(bytes(64), scheme=how), "hay")) == "it does not hold a private key"
    for part in (dict(kdf=der(0x30, b"")), dict(cipher=der(0x30, der(0x04, IV)))):
        assert str(problem(wrapped(bytes(64), **part), "hay")) == "it does not hold a private key"
    for part in (dict(kdf=named("2a864886f70d01050c")),                        # PBKDF2 and AES-256-CBC by name,
                 dict(cipher=named("60864801650304012a", der(0x02, b"\x10")))):  # with what follows not theirs
        assert str(problem(wrapped(bytes(64), **part), "hay")) == "it does not hold a private key"


def test_the_key_module_never_asks_the_library_to_read_a_file():
    """Signing and AES are the library's; reading what a file holds is done here, with limits."""
    source = Path(grange_key.__file__).read_text()
    assert "serialization" not in source and "load_pem" not in source and "load_der" not in source


def test_no_problem_says_anything_from_inside_the_file():
    seen = [str(problem(PEM)), str(problem(PEM, "x")), str(problem(b"junk")),
            str(problem(pem_of(private_key_info(der(0x04, bytes(2560))))))]
    for words in seen:
        assert PASSPHRASE not in words and "MII" not in words and len(words) < 120


def test_a_key_shows_nothing_of_itself():
    key = grange_key.read(PEM, PASSPHRASE)
    assert repr(key) == str(key) == "Key(ml-dsa-44)"
    assert "seed" not in vars(key) and all(not isinstance(v, bytes) for v in vars(key).values())


def test_loading_a_file(tmp_path):
    path = tmp_path / "barn-private.pem"
    with pytest.raises(KeyProblem) as e:
        grange_key.load(path, PASSPHRASE)
    assert e.value.kind == "missing"
    with pytest.raises(KeyProblem) as e:
        grange_key.load(tmp_path, PASSPHRASE)
    assert e.value.kind == "unreadable"
    path.write_bytes(PEM)
    assert grange_key.load(path, PASSPHRASE).public == grange_key.read(PEM, PASSPHRASE).public
    path.write_bytes(PEM + b"\n" * grange_key.KEY_FILE_MAX)
    with pytest.raises(KeyProblem) as e:
        grange_key.load(path, PASSPHRASE)
    assert e.value.kind == "not a key" and "long" in str(e.value)


@pytest.mark.parametrize("name", ["barn\0-private.pem", "\0", "barn\ud800-private.pem"])
def test_a_name_no_file_can_have_is_a_problem_with_a_name_never_an_error(tmp_path, name):
    """A NUL comes along unseen in text that is pasted. Python turns such a name away itself,
    before the system is asked, with an error that is not the system's."""
    for path in (tmp_path / name, str(tmp_path / name), Path(name)):
        with pytest.raises(KeyProblem) as e:
            grange_key.load(path, PASSPHRASE)
        assert e.value.kind == "unreadable" and str(e.value) == "that is not a name a file can have"
    with pytest.raises(KeyProblem) as e:                # as the settings would name it
        grange_key.load(grange_key.key_file("default", "mira-barn", f"~/keys/{name}"), PASSPHRASE)
    assert e.value.kind == "unreadable"
    key, why = REAL_OPEN_KEY(tmp_path / name, PASSPHRASE, lambda: pytest.fail("the store was asked"))
    assert key is None and why.kind == "unreadable"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_a_file_that_may_not_be_read_is_unreadable(tmp_path):
    path = tmp_path / "barn-private.pem"
    path.write_bytes(PEM)
    path.chmod(0)
    with pytest.raises(KeyProblem) as e:
        grange_key.load(path, PASSPHRASE)
    assert e.value.kind == "unreadable"


def test_the_key_file_is_the_one_the_settings_name_else_where_make_new_key_leaves_it(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert grange_key.key_file("default", "mira-barn") == \
        tmp_path / "agent-grange-keys" / "default" / "mira-barn" / "mira-barn-private.pem"
    assert grange_key.key_file("staging", "mira-barn") == \
        tmp_path / "agent-grange-keys" / "staging" / "mira-barn" / "mira-barn-private.pem"
    assert grange_key.key_file("default", "mira-barn", "~/keys/barn.pem") == tmp_path / "keys" / "barn.pem"
    assert grange_key.key_file("default", "mira-barn", "/keys/barn.pem") == Path("/keys/barn.pem")


def test_a_key_file_named_in_the_home_of_a_user_this_computer_does_not_have_is_missing_not_an_error():
    """~keys/barn.pem, typed for ~/keys/barn.pem: Path.expanduser raises for such a name."""
    with pytest.raises(RuntimeError):
        Path("~keys-nobody-here/barn.pem").expanduser()
    path = grange_key.key_file("default", "mira-barn", "~keys-nobody-here/barn.pem")
    assert path == Path("~keys-nobody-here/barn.pem")
    with pytest.raises(KeyProblem) as e:
        grange_key.load(path, PASSPHRASE)
    assert e.value.kind == "missing"


@pytest.mark.parametrize("name,good", [
    ("a", True), ("mira-barn", True), ("barn2", True), ("2", True), ("a" * 56, True),
    ("", False), ("a" * 57, False), ("-barn", False), ("barn-", False), ("Barn", False),
    ("mira_barn", False), ("mira barn", False), ("mira.barn", False), ("barn\n", False), ("é", False),
])
def test_the_rule_for_a_lead_agent_id_and_a_group_name(name, good):
    assert (grange_key.ID.fullmatch(name) is not None) is good


# ---- what is signed --------------------------------------------------------------

def _text_of(signed: dict) -> bytes:
    return grange_key.statement_text(signed["group"], signed["lead_agent"], signed["key_serial"],
                                     signed["statement_serial"], signed["expires_at"], signed["agents"])


def test_the_signed_text_is_agent_grange_s_byte_for_byte():
    text = _text_of(EXAMPLE["statement"]["signed"])
    assert text.decode() == EXAMPLE["statement_signed_text"]
    assert len(text) == 169                              # as R4.15 counts it
    assert _text_of(EXAMPLE["statement_with_no_agents"]["signed"]).decode() == \
        "agent-grange statement v1\ndefault\nalice-web\n1\n13\n1798034700000\n"


@pytest.mark.parametrize("which", ["statement", "statement_with_ten_agents", "statement_with_no_agents"])
def test_agent_grange_s_own_statements_check_against_the_text_built_here(which):
    """The signatures in the example were made by openssl, as a grange checks them. That they
    check here, over this module's text, is the two agreeing on the text and on the signature."""
    public = EXAMPLE["key_entry"]["signed"]["public_key"]
    s = EXAMPLE[which]
    sig = base64.b64decode(s["sig"], validate=True)
    assert checks(public, sig, _text_of(s["signed"]))
    for field, other in (("group", "staging"), ("lead_agent", "bob-docs"), ("key_serial", 2),
                         ("statement_serial", 99), ("expires_at", 1798034700001)):
        assert not checks(public, sig, _text_of({**s["signed"], field: other})), field
    if s["signed"]["agents"]:
        first, *rest = s["signed"]["agents"]
        for changed in ([{**first, "state": "idle"}, *rest], [{**first, "github_account": "bob"}, *rest],
                        rest, [*rest, first] if rest else [first, first]):
            assert not checks(public, sig, _text_of({**s["signed"], "agents": changed}))


def test_an_agent_cannot_pass_for_two_whatever_its_name_holds():
    """Each field is in base64, so a line feed or a space in one makes no new line or field."""
    one = [{"github_account": "mira", "agent_name": "barn\nmira hay busy", "state": "busy"}]
    two = [{"github_account": "mira", "agent_name": "barn", "state": "busy"},
           {"github_account": "mira", "agent_name": "hay", "state": "busy"}]
    a = grange_key.statement_text("default", "mira-barn", 1, 2, 3, one)
    assert a.count(b"\n") == 7 and a != grange_key.statement_text("default", "mira-barn", 1, 2, 3, two)
    wide = [{"github_account": "mira", "agent_name": "牧场 pr-7 🚜", "state": "busy"}]
    row = grange_key.statement_text("default", "mira-barn", 1, 2, 3, wide).split(b"\n")[6]
    assert [base64.b64decode(f).decode() for f in row.split(b" ")] == ["mira", "牧场 pr-7 🚜", "busy"]


def test_a_statement_is_the_body_a_grange_takes_and_its_signature_checks():
    key = grange_key.read(PEM, PASSPHRASE)
    body = grange_key.statement(key, "default", "mira-barn", 1, 12, 1798034700000, AGENTS)
    said = json.loads(body)
    assert list(said) == ["signed", "sig"]
    assert said["signed"] == {"format_version": 1, "group": "default", "lead_agent": "mira-barn",
                              "key_serial": 1, "statement_serial": 12, "expires_at": 1798034700000,
                              "agents": AGENTS}
    sig = base64.b64decode(said["sig"], validate=True)
    assert len(sig) == grange_key.SIG_BYTES and len(said["sig"]) == 3228
    assert base64.b64encode(sig).decode() == said["sig"]            # the one spelling (R4.11)
    assert checks(key.public, sig, _text_of(said["signed"]))        # as a grange checks it: from the fields
    assert not checks(key.public, sig, _text_of({**said["signed"], "statement_serial": 13}))
    assert b"\n" not in body and b": " not in body and b", " not in body   # compact


def test_a_statement_is_the_size_agent_grange_counts():
    """4.5: 3551 bytes with the example's two agents, 4214 with ten, 3387 with none."""
    key = grange_key.read(PEM, PASSPHRASE)
    for which, size in (("statement", 3551), ("statement_with_ten_agents", 4214), ("statement_with_no_agents", 3387)):
        s = EXAMPLE[which]["signed"]
        body = grange_key.statement(key, s["group"], s["lead_agent"], s["key_serial"], s["statement_serial"],
                                    s["expires_at"], s["agents"])
        assert len(body) == size


def test_only_the_three_fields_of_an_agent_are_sent_and_text_beyond_ascii_goes_as_it_is():
    key = grange_key.read(PEM, PASSPHRASE)
    agents = [{"github_account": "mira", "agent_name": "牧场 pr-7", "state": "busy", "folder": "/Users/mira/barn"}]
    body = grange_key.statement(key, "default", "mira-barn", 1, 2, 3, agents)
    assert json.loads(body)["signed"]["agents"] == [{"github_account": "mira", "agent_name": "牧场 pr-7",
                                                      "state": "busy"}]
    assert "牧场".encode() in body and b"folder" not in body and b"/Users" not in body


def test_each_signature_is_new_and_each_checks():
    key = grange_key.read(PEM, PASSPHRASE)
    text = grange_key.statement_text("default", "mira-barn", 1, 2, 3, AGENTS)
    a, b = key.sign(text), key.sign(text)
    assert a != b and checks(key.public, a, text) and checks(key.public, b, text)


@pytest.mark.parametrize("numbers", [(0, 2, 3), (1, 0, 3), (1, 2, 0), (-1, 2, 3), (1, 2, 1 << 53),
                                     (1, 2.0, 3), (True, 2, 3), (1, "2", 3)])
def test_a_number_a_grange_would_refuse_is_never_signed(numbers):
    key = grange_key.read(PEM, PASSPHRASE)
    with pytest.raises(ValueError):
        grange_key.statement(key, "default", "mira-barn", *numbers, AGENTS)
    grange_key.statement(key, "default", "mira-barn", 1, 2, (1 << 53) - 1, AGENTS)


def _openssl() -> str:
    """An openssl that knows ML-DSA (3.5 or later), or ""."""
    for path in (shutil.which("openssl"), "/opt/homebrew/opt/openssl@3/bin/openssl",
                 "/usr/local/opt/openssl@3/bin/openssl"):
        if path and os.path.exists(path):
            try:
                out = subprocess.run([path, "list", "-signature-algorithms"], capture_output=True, text=True,
                                     timeout=20, stdin=subprocess.DEVNULL).stdout
            except (OSError, subprocess.SubprocessError):
                continue
            if "ML-DSA-44" in out:
                return path
    return ""


@pytest.mark.skipif(not _openssl(), reason="no openssl 3.5 or later here to check against")
def test_openssl_checks_a_statement_signed_here(tmp_path):
    """A grange checks with OpenSSL's library; this is the same check from its command line."""
    key = grange_key.read(PEM, PASSPHRASE)
    said = json.loads(grange_key.statement(key, "default", "mira-barn", 1, 12, 1798034700000, AGENTS))
    (tmp_path / "text").write_bytes(_text_of(said["signed"]))
    (tmp_path / "sig").write_bytes(base64.b64decode(said["sig"]))

    def check(text: str) -> int:
        return subprocess.run([_openssl(), "pkeyutl", "-verify", "-pubin", "-inkey", str(DATA / "throwaway-public.pem"),
                               "-in", str(tmp_path / text), "-sigfile", str(tmp_path / "sig")],
                              capture_output=True, timeout=20, stdin=subprocess.DEVNULL).returncode
    assert check("text") == 0
    (tmp_path / "other").write_bytes(_text_of({**said["signed"], "statement_serial": 13}))
    assert check("other") != 0


# ---- a signed call (agent-grange's requirements for 1.3.0, R5.44 and R5.45) ---------------

def test_the_text_a_calls_signature_covers_is_nine_lines_as_the_requirements_write_them():
    """The requirements' own example, a read at 09:00:00 UTC on 2026-12-27, signed here as a
    lead agent signs it. Its text there is 173 bytes for a read-only agent; a lead agent's
    kind is five characters shorter."""
    text = grange_key.call_text("default", "alice-web", 1, 1798362000000, "GET", "/v1/agents?after=9124&wait=30")
    assert text == (b"agent-grange call v1\n"
                    b"default\n"
                    b"lead_agent\n"
                    b"alice-web\n"
                    b"1\n"
                    b"1798362000000\n"
                    b"GET\n"
                    b"/v1/agents?after=9124&wait=30\n"
                    b"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855\n")
    as_the_requirements_have_it = text.replace(b"lead_agent\nalice-web\n", b"read_only_agent\nalice-frolic\n")
    assert len(as_the_requirements_have_it) == 173
    body = b'{"signed":{},"sig":""}'
    put = grange_key.call_text("default", "alice-web", 12, 1798362000000, "put", "/v1/statement", body)
    assert put.split(b"\n")[4:] == [b"12", b"1798362000000", b"PUT", b"/v1/statement",
                                    hashlib.sha256(body).hexdigest().encode(), b""]
    assert grange_key.call_text("default", "alice-web", 1, 5, "GET", "/v1/mesh", b"") == \
        grange_key.call_text("default", "alice-web", 1, 5, "GET", "/v1/mesh"), "no body is the body of nothing"


def test_a_call_carries_six_headers_and_its_signature_checks_against_the_text():
    key = grange_key.read(PEM, PASSPHRASE)
    headers = grange_key.call_headers(key, "default", "mira-barn", 3, 1798362000000, "GET", "/v1/mesh")
    assert list(headers) == ["Grange-Group", "Grange-Signer-Kind", "Grange-Signer-Id", "Grange-Key-Serial",
                             "Grange-Signed-At", "Grange-Signature"]
    assert [headers[name] for name in list(headers)[:5]] == ["default", "lead_agent", "mira-barn", "3", "1798362000000"]
    sig = headers["Grange-Signature"]
    assert len(sig) == 3228 and len(base64.b64decode(sig, validate=True)) == grange_key.SIG_BYTES
    public = mldsa.MLDSA44PublicKey.from_public_bytes(base64.b64decode(key.public.removeprefix("ml-dsa-44:")))
    public.verify(base64.b64decode(sig), grange_key.call_text("default", "mira-barn", 3, 1798362000000, "GET", "/v1/mesh"))
    with pytest.raises(InvalidSignature):               # not the signature of a statement's text, or of another call's
        public.verify(base64.b64decode(sig), grange_key.call_text("default", "mira-barn", 3, 1798362000001, "GET", "/v1/mesh"))
    assert all("\n" not in value and "\r" not in value for value in headers.values())


@pytest.mark.parametrize("serial, at", [(0, 5), (-1, 5), (True, 5), (1.0, 5), (grange_key.SERIAL_MAX + 1, 5),
                                        (1, 0), (1, grange_key.SERIAL_MAX + 1), (1, "5")])
def test_a_call_with_a_number_a_grange_would_refuse_is_never_signed(serial, at):
    with pytest.raises(ValueError):
        grange_key.call_headers(grange_key.read(PEM, PASSPHRASE), "default", "mira-barn", serial, at, "GET", "/v1/mesh")
