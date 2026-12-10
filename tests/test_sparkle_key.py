"""scripts/check_sparkle_key.sh, which a release runs before it builds anything: is the key it
would sign with the one installed copies trust? These run it against a generate_keys of their
own, so no keychain is asked anything."""
import base64
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

if sys.platform != "darwin":
    pytest.skip("Sparkle key tests require Apple's PlistBuddy and Swift", allow_module_level=True)

from sparkle_standins import ANOTHER_KEY, GENERATE_KEYS, SEED, SEEDS_KEY, THE_APPS_KEY, shim, trusting

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "check_sparkle_key.sh"

@pytest.fixture
def checkout(tmp_path):
    (tmp_path / "scripts").mkdir()
    shutil.copy(SCRIPT, tmp_path / "scripts" / SCRIPT.name)
    shutil.copy(ROOT / "scripts" / "sparkle_public_key.sh", tmp_path / "scripts" / "sparkle_public_key.sh")
    (tmp_path / "macos").mkdir()
    shutil.copy(ROOT / "macos" / "Info.plist", tmp_path / "macos" / "Info.plist")
    shim(tmp_path / "tools" / "bin" / "generate_keys", GENERATE_KEYS)
    return tmp_path


def run(checkout: Path, *key, **env) -> subprocess.CompletedProcess:
    """The check, asked about the key a release names: the keychain's under this app's account
    unless `key` says otherwise ("--account", name or "--ed-key-file", path)."""
    env = {"PATH": "/usr/bin:/bin", "ASKED": str(checkout / "asked"), **env}
    args = list(key) or ["--account", "agent-farm"]
    return subprocess.run(["/bin/bash", str(checkout / "scripts" / SCRIPT.name), str(checkout / "tools"), *args],
                          capture_output=True, text=True, env=env)


def asked(checkout: Path) -> list:
    path = checkout / "asked"
    return path.read_text().splitlines() if path.exists() else []


def test_the_key_the_app_trusts_passes(checkout):
    done = run(checkout, ANSWER=THE_APPS_KEY)
    assert done.returncode == 0, done.stderr
    assert "account agent-farm" in done.stdout


def test_the_keychain_is_asked_by_this_apps_account_and_only_for_the_public_half(checkout):
    """A login keychain can hold another project's Sparkle key under no account name. Asked
    without an account, generate_keys answers with that one."""
    run(checkout, ANSWER=THE_APPS_KEY)
    assert asked(checkout) == ["--account agent-farm -p"]
    run(checkout, "--account", "another-account", ANSWER=THE_APPS_KEY)
    assert asked(checkout)[-1] == "--account another-account -p"


def test_a_key_that_is_not_the_apps_stops_the_release(checkout):
    done = run(checkout, ANSWER=ANOTHER_KEY)
    assert done.returncode == 1 and done.stdout == ""
    assert "is not the one in macos/Info.plist" in done.stderr and "'agent-farm'" in done.stderr


def test_no_key_under_the_account_stops_the_release(checkout):
    done = run(checkout)
    assert done.returncode == 1 and "no Sparkle key in the login keychain under the account 'agent-farm'" in done.stderr


def test_a_key_file_is_held_to_the_apps_key_and_the_keychain_left_alone(checkout):
    """What the GitHub Actions release signs with. Its public half is worked out from it and
    compared, as the keychain's is."""
    key = checkout / "exported.key"
    key.write_text(base64.b64encode(SEED).decode() + "\n")
    trusting(checkout, SEEDS_KEY)
    done = run(checkout, "--ed-key-file", str(key))
    assert done.returncode == 0, done.stderr
    assert str(key) in done.stdout and asked(checkout) == []
    trusting(checkout, THE_APPS_KEY)
    done = run(checkout, "--ed-key-file", str(key))
    assert done.returncode == 1 and "is not the one in macos/Info.plist" in done.stderr and asked(checkout) == []


def test_a_key_file_in_sparkles_older_form_is_read_too(checkout):
    """Older versions of Sparkle exported 96 bytes, the last 32 of them the public key."""
    key = checkout / "exported.key"
    key.write_text(base64.b64encode(bytes(64) + base64.b64decode(SEEDS_KEY)).decode())
    trusting(checkout, SEEDS_KEY)
    assert run(checkout, "--ed-key-file", str(key)).returncode == 0


def test_a_key_file_that_is_no_key_or_no_file_stops_the_release(checkout):
    key = checkout / "exported.key"
    key.write_text("made up")
    done = run(checkout, "--ed-key-file", str(key))
    assert done.returncode == 1 and "does not hold a Sparkle key" in done.stderr
    assert str(SEED.hex()) not in done.stderr + done.stdout
    gone = run(checkout, "--ed-key-file", str(checkout / "nowhere.key"))
    assert gone.returncode == 1 and "names no file that can be read" in gone.stderr and asked(checkout) == []


def test_only_the_public_half_of_a_key_file_is_ever_printed(checkout):
    key = checkout / "exported.key"
    key.write_text(base64.b64encode(SEED).decode())
    done = subprocess.run(["/bin/bash", str(checkout / "scripts" / "sparkle_public_key.sh"), str(key)],
                          capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
    assert done.returncode == 0 and done.stdout.strip() == SEEDS_KEY
    assert base64.b64encode(SEED).decode() not in done.stdout + done.stderr


@pytest.mark.parametrize("named", ["-", "a pipe"])
def test_a_key_that_can_be_read_only_once_is_refused_for_what_it_is(checkout, named):
    """Sparkle's tools take "-" (standard input) or a pipe; a release reads the key three times."""
    import os
    if named == "a pipe":
        named = str(checkout / "key.fifo")
        os.mkfifo(named)
    done = run(checkout, "--ed-key-file", named)
    assert done.returncode == 1 and "must be a file, not \"-\" or a pipe" in done.stderr
    assert asked(checkout) == []


def test_a_key_that_is_there_and_could_not_be_read_is_not_called_missing(checkout):
    """A locked keychain, or access refused or cancelled: generate_keys says so on standard
    output, which used to be thrown away, and every failure read as "no key"."""
    done = run(checkout, ANSWER=THE_APPS_KEY, REFUSAL="Access denied: the user cancelled the keychain prompt")
    assert done.returncode == 1 and "no Sparkle key" not in done.stderr
    assert "could not be had from the login keychain. generate_keys said:" in done.stderr
    assert "    Access denied: the user cancelled the keychain prompt" in done.stderr


def test_what_it_is_given_is_found_from_where_it_was_called(checkout):
    """It moves to the checkout before it looks: a relative name used to be looked for there."""
    elsewhere = checkout / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "exported.key").write_text(base64.b64encode(SEED).decode())
    trusting(checkout, SEEDS_KEY)
    script = str(checkout / "scripts" / SCRIPT.name)
    env = {"PATH": "/usr/bin:/bin", "ASKED": str(checkout / "asked")}
    by_file = subprocess.run(["/bin/bash", script, "../tools", "--ed-key-file", "exported.key"],
                             capture_output=True, text=True, cwd=elsewhere, env=env)
    assert by_file.returncode == 0, by_file.stderr
    trusting(checkout, THE_APPS_KEY)
    by_account = subprocess.run(["/bin/bash", script, "../tools", "--account", "agent-farm"],
                                capture_output=True, text=True, cwd=elsewhere, env={**env, "ANSWER": THE_APPS_KEY})
    assert by_account.returncode == 0, by_account.stderr


def test_it_is_told_which_key_and_reads_no_setting_of_its_own(checkout):
    """Which key signs is the release's to say, once; the check is handed the same arguments."""
    done = run(checkout, ANSWER=THE_APPS_KEY, SPARKLE_ACCOUNT="someone-else",
               SPARKLE_PRIVATE_KEY_FILE=str(checkout / "nowhere.key"))
    assert done.returncode == 0, done.stderr
    assert asked(checkout) == ["--account agent-farm -p"]
    for wrong in ([], ["--account"], ["--key", "x"]):
        bad = subprocess.run(["/bin/bash", str(checkout / "scripts" / SCRIPT.name), str(checkout / "tools"), *wrong],
                             capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
        assert bad.returncode != 0 and "usage: check_sparkle_key.sh" in bad.stderr, wrong
