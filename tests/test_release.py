"""scripts/release.sh, run for real in a scratch checkout. Everything outside it is a
stand-in that notes how it was called: the keychain, git, GitHub, Apple's notary, the build,
Sparkle's tools. The script itself, scripts/check_appcast.py, scripts/check_sparkle_key.sh
and scripts/sparkle_public_key.sh are the real ones. So these show what a release does and
what it refuses to do, which a test that only reads the script cannot: nothing is tagged or
published unless the zip and the feed are both signed, and nothing is built with a key that
is not the app's. (Ported from agent-grange-viz's, without its dry runs: every step that
would leave this Mac is a stand-in here.)"""
import base64
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from sparkle_standins import ANOTHER_KEY, GENERATE_KEYS, SEED, SEEDS_KEY, THE_APPS_KEY, appcast, shim, trusting

ROOT = Path(__file__).resolve().parent.parent
VERSION = "9.9.9"

NOTES_A_CALL = '#!/bin/sh\necho "{name} $*" >> "$CALLS"\n'
GIT = NOTES_A_CALL.format(name="git") + """case "$1 $2" in
    "status --porcelain") [ -n "${DIRTY:-}" ] && echo "$DIRTY"; exit 0 ;;
    "rev-parse -q") exit 1 ;;                 # no such tag here
    "ls-remote --exit-code") exit 2 ;;        # nor on origin
esac
exit 0
"""
# gh: before publishing there is no such release; once asked for its files (--json), the release
# lists $ASSETS. The Linux package job's run is 4242, which gh names when it starts it unless
# $GH_NO_URL; then it is found in the run list, where $OLD_RUN was already. Asked how the run
# ended, it says $RUN_ENDED (success, unless told otherwise), as the real gh does with the
# script's --jq: nothing while the run is not over. GitHub's bad moments are $WATCH_LOST watches
# that end with "not found", then $NOT_FOUND askings that do, then $STILL_RUNNING answered with
# a run that is not over. With $GH_HINTS it has a word to say beside each answer about a run,
# on its error output, as the real gh does with a hint or under GH_DEBUG.
GH = NOTES_A_CALL.format(name="gh") + f"""case "$1 $2" in
    "release view")
        case "$*" in *--json*) printf '%s\\n' ${{ASSETS-agent-farm-{VERSION}.zip appcast.xml agent-farm_{VERSION}_amd64.deb}}; exit 0 ;; esac
        exit 1 ;;
    "workflow run") [ -n "${{GH_NO_URL:-}}" ] || echo "https://github.com/djp3/agent-farm/actions/runs/4242"; exit 0 ;;
    "run list") echo "${{OLD_RUN:-}}"; [ "$(grep -c '^gh run list' "$CALLS")" -lt 2 ] || echo 4243; exit 0 ;;
    "run watch")
        [ "$(grep -c '^gh run watch' "$CALLS")" -gt "${{WATCH_LOST:-0}}" ] && exit 0
        echo "failed to get run: HTTP 404: Not Found" >&2; exit 1 ;;
    "run view")
        n=$(grep -c '^gh run view' "$CALLS")
        [ "$n" -gt "${{NOT_FOUND:-0}}" ] || {{ echo "HTTP 404: Not Found" >&2; exit 1; }}
        [ -z "${{GH_HINTS:-}}" ] || echo "hint: gh has a word to say beside its answer" >&2
        [ "$n" -gt "$(( ${{NOT_FOUND:-0}} + ${{STILL_RUNNING:-0}} ))" ] || exit 0
        echo "${{RUN_ENDED:-success}}"; exit 0 ;;
esac
exit 0
"""
SECURITY = '#!/bin/sh\necho \'  1) ABCDEF0123456789ABCDEF0123456789ABCDEF01 "Developer ID Application: Made Up (TEAM123456)"\'\n'
# scripts/build_app.sh: it notes how it was called. The app it leaves has the source's Info.plist,
# and loses its feed unless it was asked for the copy that updates itself (WITH_UPDATES=1), as
# the real build does; $BUILD_LOSES names keys it leaves out besides.
BUILD = ('#!/bin/sh\necho "build_app WITH_UPDATES=${WITH_UPDATES:-} $*" >> "$CALLS"\n'
         "mkdir -p dist/agent-farm.app/Contents\n"
         "cp macos/Info.plist dist/agent-farm.app/Contents/Info.plist\n"
         '[ "${WITH_UPDATES:-0}" = 1 ] || BUILD_LOSES="SUFeedURL ${BUILD_LOSES:-}"\n'
         'for key in ${BUILD_LOSES:-}; do\n'
         '    /usr/libexec/PlistBuddy -c "Delete :$key" dist/agent-farm.app/Contents/Info.plist\n'
         "done\n")
GENERATE_APPCAST = NOTES_A_CALL.format(name="generate_appcast") + """out=""
while [ $# -gt 0 ]; do [ "$1" = "-o" ] && out=$2; shift; done
cp "$APPCAST" "$out"
"""
# Sparkle's sign_update --verify: it says why it fails on standard output ($SAYS).
SIGN_UPDATE = NOTES_A_CALL.format(name="sign_update") + '[ -z "${SAYS:-}" ] || echo "$SAYS"\nexit ${VERIFIES:-0}\n'
# scripts/sparkle_tools.sh refuses on its $TOOLS_REFUSED_AT'th call, when that is set.
TOOLS_OR_NOT = """n=$(grep -c '^sparkle_tools' "$CALLS")
if [ "$n" = "${TOOLS_REFUSED_AT:-}" ]; then echo "refusing to use it" >&2; exit 1; fi
"""


class Release:
    def __init__(self, tmp_path: Path):
        self.where = tmp_path
        self.root = root = tmp_path / "checkout"
        (root / "scripts").mkdir(parents=True)
        for real in ("release.sh", "attach_deb.sh", "check_appcast.py", "check_sparkle_key.sh", "sparkle_public_key.sh"):
            shutil.copy(ROOT / "scripts" / real, root / "scripts" / real)
        (root / "macos").mkdir()
        shutil.copy(ROOT / "macos" / "Info.plist", root / "macos" / "Info.plist")
        (root / "VERSION").write_text(VERSION + "\n")
        (root / "release-notes").mkdir()
        (root / "release-notes" / f"{VERSION}.md").write_text("A made-up release.\n\n- one thing\n")
        shim(root / "scripts" / "sparkle_tools.sh", NOTES_A_CALL.format(name="sparkle_tools") + TOOLS_OR_NOT
             + f'echo "{root}/tools"\n')
        shim(root / "scripts" / "build_app.sh", BUILD)
        shim(root / "tools" / "bin" / "generate_keys", GENERATE_KEYS)
        shim(root / "tools" / "bin" / "generate_appcast", GENERATE_APPCAST)
        shim(root / "tools" / "bin" / "sign_update", SIGN_UPDATE)
        for name, text in (("security", SECURITY), ("git", GIT), ("gh", GH),
                           ("xcrun", NOTES_A_CALL.format(name="xcrun")), ("spctl", NOTES_A_CALL.format(name="spctl")),
                           ("python3", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')):
            shim(root / "bin" / name, text)
        self.feed = tmp_path / "what-generate_appcast-writes.xml"
        self.feed.write_bytes(appcast())

    def run(self, **env) -> subprocess.CompletedProcess:
        env = {"PATH": f"{self.root / 'bin'}:/usr/bin:/bin", "CALLS": str(self.where / "calls"),
               "ASKED": str(self.where / "asked"), "ANSWER": THE_APPS_KEY, "APPCAST": str(self.feed), **env}
        env = {k: v for k, v in env.items() if v is not None}
        return subprocess.run(["/bin/bash", str(self.root / "scripts" / "release.sh")], capture_output=True, text=True,
                              env=env, cwd=self.where)

    @property
    def calls(self) -> list:
        path = self.where / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def called(self, start: str) -> list:
        return [c for c in self.calls if c.startswith(start)]

    def at(self, start: str) -> int:
        return next(i for i, c in enumerate(self.calls) if c.startswith(start))

    def nothing_left_this_mac(self) -> bool:
        """Nothing was tagged, pushed, published, or sent to Apple."""
        return not (self.called("git tag") or self.called("git push") or self.called("gh release create")
                    or self.called("xcrun notarytool submit"))

    def trusting(self, key: str) -> None:
        """The checkout's app trusts this public key."""
        trusting(self.root, key)


@pytest.fixture
def release(tmp_path):
    if sys.platform != "darwin":
        pytest.skip("macOS release integration tests require macOS")
    return Release(tmp_path)


# ---- what a release does -----------------------------------------------------------------------------
def test_a_release_tags_and_publishes_the_zip_and_the_appcast_together(release):
    done = release.run()
    assert done.returncode == 0, done.stderr
    assert f"released: https://github.com/djp3/agent-farm/releases/tag/v{VERSION}" in done.stdout
    published = release.called("gh release create")[0]
    assert published.endswith(f"dist/agent-farm-{VERSION}.zip dist/appcast/appcast.xml"), \
        "releases/latest/download/appcast.xml is the feed the app polls"
    assert f"gh release create v{VERSION} --repo djp3/agent-farm" in published
    order = [release.at(step) for step in ("sparkle_tools", "build_app", "xcrun notarytool submit",
                                           "xcrun stapler staple", "generate_appcast", "sign_update --verify",
                                           "git push origin HEAD", f"git tag -a v{VERSION}", "gh release create")]
    assert order == sorted(order), release.calls


DEB_URL = f"https://github.com/djp3/agent-farm/releases/download/v{VERSION}/agent-farm_{VERSION}_amd64.deb"
DISPATCH = f"gh workflow run release.yml --repo djp3/agent-farm --ref v{VERSION} -f linux_only=true"


def test_a_release_ends_with_the_linux_package_built_from_its_tag_and_attached(release):
    done = release.run()
    assert done.returncode == 0, done.stderr
    assert release.at("gh release create") < release.at(DISPATCH) < release.at("gh run watch 4242")
    assert f"attached: {DEB_URL}" in done.stdout


def test_in_github_actions_the_release_workflows_own_linux_job_attaches_it(release):
    done = release.run(GITHUB_ACTIONS="true")
    assert done.returncode == 0, done.stderr
    assert release.called("gh release create") and not release.called("gh workflow run")


RUN_URL = "https://github.com/djp3/agent-farm/actions/runs/4242"


@pytest.mark.parametrize("ended", ["failure", "cancelled", "timed_out"])
def test_a_failed_linux_job_leaves_the_mac_release_out_and_says_how_to_try_again(release, ended):
    done = release.run(RUN_ENDED=ended)
    assert done.returncode != 0
    assert release.called("gh release create") and not release.called("git push --delete")
    assert f"the Linux package job did not succeed ({ended}): {RUN_URL}" in done.stderr
    assert f"try again with: scripts/attach_deb.sh v{VERSION}" in done.stderr
    assert len(release.called("gh run watch")) == 1              # a job that is over is not watched again


def no_waiting(release) -> None:
    """The script's waits are noted and not sat through."""
    shim(release.root / "bin" / "sleep", NOTES_A_CALL.format(name="sleep"))


def test_a_run_github_cannot_find_yet_is_watched_again_and_not_taken_for_a_failed_job(release):
    """0.2.42's release ended with "the Linux package job failed": GitHub had answered "not found"
    for the run it had started a moment before. The job ran on and attached the package."""
    no_waiting(release)
    done = release.run(WATCH_LOST="1", NOT_FOUND="1")
    assert done.returncode == 0, done.stderr
    assert len(release.called("gh run watch 4242")) == 2 and release.called("sleep") == ["sleep 15"]
    assert f"attached: {DEB_URL}" in done.stdout
    assert "Not Found" not in done.stderr and "did not succeed" not in done.stderr


def test_a_watch_that_ends_while_the_job_still_runs_is_taken_up_again(release):
    no_waiting(release)
    done = release.run(WATCH_LOST="2", STILL_RUNNING="2")
    assert done.returncode == 0, done.stderr
    assert len(release.called("gh run watch 4242")) == 3 and f"attached: {DEB_URL}" in done.stdout


def test_a_job_that_failed_is_a_failed_job_though_no_watch_on_it_held(release):
    no_waiting(release)
    done = release.run(WATCH_LOST="99", RUN_ENDED="failure")
    assert done.returncode != 0 and f"the Linux package job did not succeed (failure): {RUN_URL}" in done.stderr
    assert len(release.called("gh run watch")) == 1 and not release.called("sleep")


def test_when_github_never_says_how_the_job_went_that_is_said_and_the_job_is_not_called_failed(release):
    no_waiting(release)
    done = release.run(WATCH_LOST="99", NOT_FOUND="99")
    assert done.returncode != 0
    assert (f"GitHub did not say how the Linux package job went, asked 20 times; it may still be running: {RUN_URL}\n"
            "The last answer: HTTP 404: Not Found") in done.stderr
    assert "did not succeed" not in done.stderr
    assert len(release.called("gh run watch 4242")) == 20 and len(release.called("gh run view 4242")) == 20
    assert f"its Linux package was not seen attached (why is above); try again with: scripts/attach_deb.sh v{VERSION}" in done.stderr


def test_a_run_that_is_never_over_is_given_up_on_with_what_was_last_seen(release):
    no_waiting(release)
    done = release.run(WATCH_LOST="99", STILL_RUNNING="99")
    assert done.returncode != 0 and "did not succeed" not in done.stderr
    assert "The last answer: the run was not over when the watch on it ended" in done.stderr


def test_what_gh_says_beside_its_answer_is_not_taken_for_the_answer(release, tmp_path):
    """A hint on gh's error output, or its requests under GH_DEBUG, came in with the answer:
    a job that succeeded read as "success" and more, which is not success."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    done = release.run(GH_HINTS="1", TMPDIR=str(scratch))
    assert done.returncode == 0, done.stderr
    assert f"attached: {DEB_URL}" in done.stdout and "hint:" not in done.stdout + done.stderr
    assert list(scratch.iterdir()) == []                         # and nothing of it is left behind
    done = release.run(GH_HINTS="1", RUN_ENDED="failure", TMPDIR=str(scratch))
    assert done.returncode != 0
    assert f"the Linux package job did not succeed (failure): {RUN_URL}" in done.stderr
    assert "hint:" not in done.stderr and list(scratch.iterdir()) == []


def test_a_job_still_running_is_not_called_over_for_what_gh_says_beside_its_answer(release):
    """With a word beside it, the nothing gh answers for a run that is not over was something,
    and the watching stopped there with the job called failed."""
    no_waiting(release)
    done = release.run(GH_HINTS="1", WATCH_LOST="2", STILL_RUNNING="2")
    assert done.returncode == 0, done.stderr
    assert len(release.called("gh run watch 4242")) == 3 and f"attached: {DEB_URL}" in done.stdout


def test_when_no_answer_comes_what_gh_said_beside_it_is_what_is_shown(release):
    no_waiting(release)
    done = release.run(GH_HINTS="1", WATCH_LOST="99", STILL_RUNNING="99")
    assert done.returncode != 0 and "the Linux package job did not succeed" not in done.stderr
    assert "The last answer: the run was not over when the watch on it ended" in done.stderr


def test_an_answer_that_is_not_how_a_run_ends_is_no_answer_and_is_shown_as_it_came(release):
    """More than one word, whatever put it there: never "did not succeed (all of that)"."""
    no_waiting(release)
    done = release.run(WATCH_LOST="99", RUN_ENDED="success\nand more beside")
    assert done.returncode != 0 and "the Linux package job did not succeed" not in done.stderr
    assert (f"GitHub did not say how the Linux package job went, asked 20 times; it may still be running: {RUN_URL}\n"
            "The last answer: success\nand more beside") in done.stderr
    assert len(release.called("gh run view 4242")) == 20


def test_a_linux_job_that_attaches_nothing_is_not_taken_for_success(release):
    done = release.run(ASSETS=f"agent-farm-{VERSION}.zip appcast.xml")
    assert done.returncode != 0
    assert f"does not carry agent-farm_{VERSION}_amd64.deb" in done.stderr


def test_when_gh_does_not_name_the_run_it_is_the_new_one_in_the_list(release):
    done = release.run(GH_NO_URL="1", OLD_RUN="1111")
    assert done.returncode == 0, done.stderr
    assert release.called("gh run watch 4243") and not release.called("gh run watch 1111")


def test_the_release_build_is_the_one_copy_that_updates_itself(release):
    release.run()
    assert release.called("build_app")[0].startswith("build_app WITH_UPDATES=1"), \
        "a copy built without it carries no feed"


@pytest.mark.parametrize("lost, said", [
    ("SUFeedURL", "does not carry the update feed: installed, it would never update again"),
    ("SURequireSignedFeed", "does not set SURequireSignedFeed"),
    ("SUVerifyUpdateBeforeExtraction", "does not set SUVerifyUpdateBeforeExtraction"),
    ("SUPublicEDKey", "does not carry the app's Sparkle key")])
def test_a_copy_that_would_not_update_itself_is_not_published(release, lost, said):
    """Its appcast would be signed and verify all the same, so nothing after the build would
    stop it: and nobody who installed that copy would ever be offered another."""
    done = release.run(BUILD_LOSES=lost)
    assert done.returncode == 1 and said in done.stderr, lost
    assert release.called("build_app") and not release.called("generate_appcast")
    assert release.nothing_left_this_mac()


def test_a_build_that_was_not_asked_for_the_copy_that_updates_is_caught(release):
    """Should the release ever stop saying it is one (WITH_UPDATES=1), the build leaves the
    feed out, as it does for a copy built by hand."""
    script = release.root / "scripts" / "release.sh"
    script.write_text(script.read_text().replace("WITH_UPDATES=1 CODESIGN_IDENTITY=", "CODESIGN_IDENTITY="))
    done = release.run()
    assert done.returncode == 1 and "does not carry the update feed" in done.stderr
    assert release.nothing_left_this_mac()


def test_the_tools_are_checked_again_after_the_build_before_they_are_given_the_key(release):
    """The build has SwiftPM at its packages, which is where the tools lie."""
    release.run()
    asked = [i for i, call in enumerate(release.calls) if call.startswith("sparkle_tools")]
    assert len(asked) == 2
    assert asked[0] < release.at("build_app") < asked[1] < release.at("generate_appcast")
    again = Release(release.where / "again")
    done = again.run(TOOLS_REFUSED_AT="2")
    assert done.returncode != 0 and "refusing to use it" in done.stderr
    assert again.called("build_app") and not again.called("generate_appcast") and not again.called("git tag")


def test_the_appcast_is_written_for_this_release_with_the_notes_inside_and_this_apps_key(release):
    release.run()
    written = release.called("generate_appcast")[0]
    assert "--account agent-farm" in written, "this app's key, nobody else's"
    assert f"--download-url-prefix https://github.com/djp3/agent-farm/releases/download/v{VERSION}/" in written
    assert "--embed-release-notes" in written and written.endswith("-o dist/appcast/appcast.xml dist/appcast")
    cast = release.root / "dist" / "appcast"
    assert (cast / f"agent-farm-{VERSION}.md").read_text().startswith("A made-up release."), \
        "the notes sit beside the zip under its name, which is how generate_appcast pairs them"
    assert release.called("sign_update")[0] == "sign_update --verify --account agent-farm dist/appcast/appcast.xml"


# ---- what it refuses ----------------------------------------------------------------------------------
@pytest.mark.parametrize("fault, written", [
    ("the feed is not signed, only the zip", appcast(feed_signed=False)),
    ("the zip is not signed", appcast(zip_signed=False)),
    ("neither is signed", appcast(zip_signed=False, feed_signed=False)),
    ("the feed was changed after it was signed", appcast(covers=7)),
    ("the notes are not in it", appcast(notes=False)),
])
def test_nothing_is_tagged_or_published_unless_the_zip_and_the_feed_are_both_signed(release, fault, written):
    """The first of these is what generate_appcast writes when the app does not ask for a
    signed feed. The script used to search for "edSignature", found the zip's, and went on."""
    release.feed.write_bytes(written)
    done = release.run()
    assert done.returncode == 1, fault
    assert "release: appcast.xml is not signed as the app requires" in done.stderr
    assert not (release.called("git tag") or release.called("git push") or release.called("gh release create")), fault


def test_a_feed_whose_signature_does_not_verify_is_not_published(release):
    done = release.run(VERIFIES="1", SAYS="Error: The signature does not match the feed")
    assert done.returncode == 1 and "the signature on appcast.xml does not verify" in done.stderr
    assert "sign_update said:\n    Error: The signature does not match the feed" in done.stderr
    assert not (release.called("git tag") or release.called("git push") or release.called("gh release create"))


def test_what_sign_update_says_is_shown_but_never_a_key_it_repeats(release):
    """One of sign_update's messages repeats the key text it could not read."""
    secret = "c2VjcmV0LWtleS1tYXRlcmlhbA=="
    done = release.run(VERIFIES="1", SAYS=f"ERROR! Failed to decode base64 encoded key data from: {secret}")
    assert done.returncode == 1 and "key data from: (not shown)" in done.stderr
    assert secret not in done.stderr + done.stdout


@pytest.mark.parametrize("answer, said", [(ANOTHER_KEY, "is not the one in macos/Info.plist"),
                                           (None, "no Sparkle key in the login keychain")])
def test_a_key_that_is_not_the_apps_is_found_before_anything_is_built(release, answer, said):
    """The key is first used when the appcast is written: after the build, and after Apple's
    notary has had its minutes."""
    done = release.run(ANSWER=answer)
    assert done.returncode == 1 and said in done.stderr
    assert "release: the Sparkle key is not usable; nothing was built" in done.stderr
    assert not release.called("build_app") and release.nothing_left_this_mac()
    assert (release.where / "asked").read_text().splitlines() == ["--account agent-farm -p"]


def test_a_key_file_named_from_where_the_script_was_called_is_still_found(release):
    """The script moves to the checkout before it does anything else. The file is held to the
    app's key as the keychain's is, and the keychain is left alone."""
    (release.where / "exported.key").write_text(base64.b64encode(SEED).decode())
    release.trusting(SEEDS_KEY)
    done = release.run(SPARKLE_PRIVATE_KEY_FILE="exported.key")
    assert done.returncode == 0, done.stderr
    assert f"--ed-key-file {release.where / 'exported.key'}" in release.called("generate_appcast")[0]
    assert not (release.where / "asked").exists(), "the keychain is left alone"
    gone = Release(release.where / "gone").run(SPARKLE_PRIVATE_KEY_FILE="nowhere.key")
    assert gone.returncode == 1 and "names no file that can be read" in gone.stderr


def test_a_key_on_standard_input_is_refused_and_not_taken_for_a_file_named_dash(release):
    done = release.run(SPARKLE_PRIVATE_KEY_FILE="-")
    assert done.returncode == 1 and "must be a file, not \"-\" or a pipe (-)" in done.stderr
    assert not release.called("build_app") and release.nothing_left_this_mac()


def test_a_key_file_that_is_not_the_apps_is_found_before_anything_is_built(release):
    (release.where / "exported.key").write_text(base64.b64encode(SEED).decode())
    done = release.run(SPARKLE_PRIVATE_KEY_FILE="exported.key")
    assert done.returncode == 1 and "is not the one in macos/Info.plist" in done.stderr
    assert not release.called("build_app") and release.nothing_left_this_mac()


def test_without_notes_or_from_a_dirty_tree_nothing_is_built(release):
    done = release.run(DIRTY=" M main.py")
    assert done.returncode == 1 and "working tree is not clean" in done.stderr and not release.called("build_app")
    (release.root / "release-notes" / f"{VERSION}.md").unlink()
    done = release.run()
    assert done.returncode == 1 and f"no release notes in release-notes/{VERSION}.md" in done.stderr
    assert not release.called("build_app") and release.nothing_left_this_mac()


def test_a_keychain_that_is_still_talking_does_not_end_the_release(release):
    """Under `set -o pipefail` a pipeline fails when its reader leaves early and the writer is
    killed for writing to nobody. The identity was read with an awk that stopped at the first
    match: with more to come from `security`, the script ended there, with nothing said."""
    shim(release.root / "bin" / "security", SECURITY.rstrip("\n") + """
sleep 0.3
i=0; while [ $i -lt 2000 ]; do echo "     another line, after the one that was wanted"; i=$((i+1)); done
""")
    done = release.run()
    assert done.returncode == 0, f"ended with {done.returncode}: {done.stderr[-300:]!r}"
    assert "identity: Developer ID Application: Made Up (TEAM123456)" in done.stdout


def test_when_the_tools_cannot_be_had_nothing_is_built(release):
    done = release.run(TOOLS_REFUSED_AT="1")
    assert done.returncode != 0 and "refusing to use it" in done.stderr
    assert not release.called("build_app") and release.nothing_left_this_mac()


def test_linux_ci_and_release_workflows_build_the_versioned_deb():
    ci = (ROOT / ".github" / "workflows" / "linux-ci.yml").read_text()
    release = (ROOT / ".github" / "workflows" / "release.yml").read_text()
    assert "runs-on: ubuntu-24.04" in ci
    assert "pull_request:" in ci and "push:" in ci
    assert "gir1.2-vte-3.91" in ci and "xvfb" in ci
    assert "scripts/build_deb.sh" in ci
    assert "runs-on: ubuntu-24.04" in release
    assert "needs: release" in release
    assert "scripts/build_deb.sh" in release
    assert 'gh release upload "$TAG"' in release
    assert "agent-farm_$(tr -d '[:space:]' < VERSION)_amd64.deb" in release


def test_the_debian_package_brings_curl_and_recommends_git_and_the_keyring_tool():
    """Plan limits run the system curl, which Ubuntu's desktop install leaves out; the collector
    shows each session's branch with git, but works without it; and the passphrase of the
    agent-grange key is kept in the keyring through secret-tool, and asked for at each start
    without it."""
    fields = dict(
        line.split(": ", 1) for line in
        (ROOT / "packaging" / "debian" / "control").read_text().splitlines()
        if ": " in line and not line.startswith(" ")
    )
    depends = [d.strip() for d in fields["Depends"].split(",")]
    assert "curl" in depends and "git" not in depends
    assert [r.strip() for r in fields["Recommends"].split(",")] == ["git", "libsecret-tools"]
    import linux_desktop
    assert linux_desktop.LinuxDesktop.curl == "/usr/bin/curl"
    assert linux_desktop.SECRET_TOOL == "/usr/bin/secret-tool"


def test_the_linux_window_its_desktop_entry_and_its_app_id_share_one_name():
    """A dock ties a running window to its menu entry by the entry's file name (GNOME, Wayland:
    the app id) or its StartupWMClass (X11: the window's WM_CLASS, made from the program name,
    which must be set before Gtk loads)."""
    import ast
    host = ROOT / "linux" / "agent_farm.py"
    tree = ast.parse(host.read_text())
    app_id = next(node.value.value for node in tree.body if isinstance(node, ast.Assign)
                  and [t.id for t in node.targets if isinstance(t, ast.Name)] == ["APP_ID"])
    entries = list((ROOT / "linux").glob("*.desktop"))
    assert [e.name for e in entries] == [f"{app_id}.desktop"]
    fields = dict(line.split("=", 1) for line in entries[0].read_text().splitlines() if "=" in line)
    assert fields["StartupWMClass"] == app_id
    assert f'"$ROOT/usr/share/applications/{app_id}.desktop"' in (ROOT / "scripts" / "build_deb.sh").read_text()

    def line_of(match):
        return min(node.lineno for node in ast.walk(tree) if match(node))
    prgname = line_of(lambda n: isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                      and n.func.attr == "set_prgname" and [ast.unparse(a) for a in n.args] == ["APP_ID"])
    gtk = line_of(lambda n: isinstance(n, ast.ImportFrom) and n.module == "gi.repository"
                  and "Gtk" in [a.name for a in n.names])
    assert prgname < gtk
    assert "Gtk.Application(application_id=APP_ID" in host.read_text()


def test_macos_ci_is_linux_cis_twin():
    """Every pull request runs the tests and builds the app on both platforms. The Mac's build
    is signed ad hoc and sees no secrets, as a pull request from a fork may not."""
    workflows = ROOT / ".github" / "workflows"
    mac, linux = (workflows / "macos-ci.yml").read_text(), (workflows / "linux-ci.yml").read_text()
    for ci in (mac, linux):
        assert "pull_request:" in ci and "push:\n    branches: [main]" in ci
        assert "permissions:\n  contents: read" in ci
        assert "--require-hashes -r requirements.lock" in ci and ".venv/bin/python -m pytest -q" in ci
        assert "--require-hashes -r requirements-test.lock" in ci
    assert "runs-on: macos-latest" in mac and "scripts/build_app.sh" in mac
    assert 'CODESIGN_IDENTITY: "-"' in mac and "secrets." not in mac
    assert "codesign --verify --deep --strict dist/agent-farm.app" in mac


def test_local_release_can_dispatch_the_linux_attachment_job():
    release = (ROOT / ".github" / "workflows" / "release.yml").read_text()
    docs = (ROOT / "DEVELOPMENT.md").read_text()
    assert "linux_only:" in release
    assert "if: ${{ !inputs.linux_only }}" in release
    assert "needs.release.result == 'success' || inputs.linux_only" in release
    assert "scripts/attach_deb.sh" in docs
    attach = (ROOT / "scripts" / "attach_deb.sh").read_text()
    assert 'gh workflow run release.yml --repo "$REPO" --ref "$TAG" -f linux_only=true' in attach
