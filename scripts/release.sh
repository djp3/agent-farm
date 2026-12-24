#!/bin/bash
# Cut a release of the Mac app and publish it where Sparkle looks for it.
#
#   scripts/release.sh
#
# Reads VERSION, builds dist/agent-farm.app signed with a Developer ID, notarizes and
# staples it, zips it, writes a Sparkle appcast signed with the agent-farm EdDSA key,
# tags v<VERSION>, and creates the GitHub release with the zip and appcast.xml attached.
# Then it has the Linux package built from that tag on GitHub's Ubuntu runner and attached to
# the same release (scripts/attach_deb.sh), and waits until it is there.
# The key signs twice: the zip, and the appcast itself, which the app takes only when signed
# (SURequireSignedFeed in macos/Info.plist). The notes in release-notes/<VERSION>.md go into
# the appcast, where Sparkle's update window shows them, and onto the GitHub release.
# Installed apps poll https://github.com/djp3/agent-farm/releases/latest/download/appcast.xml,
# so creating the release is what ships the update.
#
# One-time setup (DEVELOPMENT.md, "Releasing"):
#   - a "Developer ID Application" certificate in the login keychain
#   - notarization credentials: a notarytool keychain profile named agent-farm
#       xcrun notarytool store-credentials agent-farm --apple-id <id> --team-id <team> --password <app-specific>
#     or NOTARY_KEY_ID / NOTARY_ISSUER_ID / NOTARY_KEY_FILE (App Store Connect API key; what CI uses)
#   - the Sparkle key:  "$(scripts/sparkle_tools.sh)"/bin/generate_keys --account agent-farm -p
#     or SPARKLE_PRIVATE_KEY_FILE pointing at an exported key (what CI uses)
#     SPARKLE_PRIVATE_KEY_FILE must be a file: a release reads the key three times (to check
#     it is the app's, to sign, to verify), so not "-" or a pipe, though Sparkle's tools take those.
#   - gh logged in with push access to the repo
set -euo pipefail
# A key file named from where this was called must still be found once we have moved. ("-",
# which Sparkle's tools take for standard input, is no file's name: it is left as it is, and
# scripts/check_sparkle_key.sh says why a release cannot use it.)
case "${SPARKLE_PRIVATE_KEY_FILE:-}" in ""|/*|-) ;; *) SPARKLE_PRIVATE_KEY_FILE="$PWD/$SPARKLE_PRIVATE_KEY_FILE" ;; esac
cd "$(dirname "$0")/.."

VERSION=$(tr -d '[:space:]' < VERSION)
TAG="v$VERSION"
REPO=${GITHUB_REPO:-djp3/agent-farm}
NOTARY_PROFILE=${NOTARY_PROFILE:-agent-farm}
SPARKLE_ACCOUNT=${SPARKLE_ACCOUNT:-agent-farm}
APP=dist/agent-farm.app
ZIP=dist/agent-farm-$VERSION.zip
NOTES=release-notes/$VERSION.md

step() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
die() { echo "release: $*" >&2; exit 1; }

step "preflight $TAG"
# Sign by certificate hash rather than by name: a keychain can hold two certificates with
# the same name (a renewed one beside the old), and codesign rejects an ambiguous name.
# No awk here stops at its first match: under pipefail, a `security` cut off while it still
# had lines to write fails the pipeline, and the assignment would end the script unheard.
IDENTITY=${CODESIGN_IDENTITY:-$(security find-identity -v -p codesigning | awk '/Developer ID Application/ && !n++ {print $2}')}
[ -n "$IDENTITY" ] || die "no 'Developer ID Application' identity in the keychain (or set CODESIGN_IDENTITY)"
IDENTITY_NAME=$(security find-identity -v -p codesigning | awk -F'"' -v h="$IDENTITY" '$0 ~ h && !n++ {print $2}')
DIRTY=$(git status --porcelain)           # includes untracked files, which PyInstaller would bundle
if [ -n "$DIRTY" ]; then
    [ "${ALLOW_DIRTY:-0}" = 1 ] || die "working tree is not clean (ALLOW_DIRTY=1 overrides):
$DIRTY"
    echo "WARNING: building from a dirty tree; the release notes will say so" >&2
    NOTES_SUFFIX="

> Built from a dirty working tree (ALLOW_DIRTY=1); the tag may not reproduce this build."
else
    NOTES_SUFFIX=""
fi
git rev-parse -q --verify "refs/tags/$TAG" >/dev/null && die "tag $TAG already exists locally; bump VERSION, or delete it if the previous attempt did not publish"
git ls-remote --exit-code --tags origin "refs/tags/$TAG" >/dev/null 2>&1 && die "tag $TAG already exists on origin; bump VERSION first"
gh release view "$TAG" --repo "$REPO" >/dev/null 2>&1 && die "release $TAG already exists on GitHub"
[ -s "$NOTES" ] || die "no release notes in $NOTES; write what is new in $VERSION first (DEVELOPMENT.md, \"Releasing\")"
TOOLS=$(scripts/sparkle_tools.sh)
if [ -n "${NOTARY_KEY_FILE:-}" ]; then
    NOTARY_ARGS=(--key "$NOTARY_KEY_FILE" --key-id "${NOTARY_KEY_ID:?NOTARY_KEY_ID}" --issuer "${NOTARY_ISSUER_ID:?NOTARY_ISSUER_ID}")
else
    xcrun notarytool history --keychain-profile "$NOTARY_PROFILE" >/dev/null 2>&1 \
        || die "no notarytool keychain profile '$NOTARY_PROFILE'; create it with: xcrun notarytool store-credentials $NOTARY_PROFILE ..."
    NOTARY_ARGS=(--keychain-profile "$NOTARY_PROFILE")
fi
if [ -n "${SPARKLE_PRIVATE_KEY_FILE:-}" ]; then
    SPARKLE_KEY_ARGS=(--ed-key-file "$SPARKLE_PRIVATE_KEY_FILE")
else
    SPARKLE_KEY_ARGS=(--account "$SPARKLE_ACCOUNT")
fi
echo "identity: ${IDENTITY_NAME:-$IDENTITY} ($IDENTITY)"
echo "sparkle tools: $TOOLS"
# The key is not used until the appcast is written, after the build and the notary. Look at
# it now: a missing key, or one that is not the app's, should not cost a whole run to find.
# It is asked about the very key the appcast will be signed with, by the arguments that name
# it: which key is decided once, above.
scripts/check_sparkle_key.sh "$TOOLS" "${SPARKLE_KEY_ARGS[@]}" || die "the Sparkle key is not usable; nothing was built"

step "build"
# WITH_UPDATES=1: this copy is the one that is to update itself.
WITH_UPDATES=1 CODESIGN_IDENTITY="$IDENTITY" scripts/build_app.sh
# What was asked for is looked for in what was built. A copy that came out without its feed
# would pass every check that follows (its appcast is signed and verifies all the same) and
# be published, and nobody who installed it would ever be offered another. So: the feed the
# source names, both of the things that make the app refuse an unsigned update, and its key.
BUILT="$APP/Contents/Info.plist"
in_app() { /usr/libexec/PlistBuddy -c "Print :$1" "$BUILT" 2>/dev/null || true; }
in_source() { /usr/libexec/PlistBuddy -c "Print :$1" macos/Info.plist 2>/dev/null || true; }
[ -n "$(in_source SUFeedURL)" ] || die "macos/Info.plist names no update feed (SUFeedURL)"
[ "$(in_app SUFeedURL)" = "$(in_source SUFeedURL)" ] \
    || die "the copy that was built does not carry the update feed: installed, it would never update again.
(scripts/build_app.sh leaves the feed out unless it is told WITH_UPDATES=1)"
for key in SURequireSignedFeed SUVerifyUpdateBeforeExtraction; do
    [ "$(in_app "$key")" = "true" ] || die "the copy that was built does not set $key: it would take an unsigned update"
done
[ "$(in_app SUPublicEDKey)" = "$(in_source SUPublicEDKey)" ] \
    || die "the copy that was built does not carry the app's Sparkle key (SUPublicEDKey)"
# The tools were checked in preflight, and the build has had SwiftPM at its packages since.
# They are about to be handed the key: check them again, where they lie now.
TOOLS=$(scripts/sparkle_tools.sh)

step "notarize"
rm -f dist/notarize.zip
ditto -c -k --keepParent "$APP" dist/notarize.zip
xcrun notarytool submit dist/notarize.zip "${NOTARY_ARGS[@]}" --wait
xcrun stapler staple "$APP"
rm -f dist/notarize.zip
spctl --assess --type execute --verbose=2 "$APP"

step "archive + appcast"
rm -rf dist/appcast "$ZIP"
mkdir -p dist/appcast
ditto -c -k --keepParent "$APP" "$ZIP"
cp "$ZIP" dist/appcast/
# generate_appcast pairs notes with the archive whose name they share, and embeds them, so
# the appcast's own signature covers them and nothing else needs hosting.
cp "$NOTES" "dist/appcast/$(basename "$ZIP" .zip).md"
"$TOOLS/bin/generate_appcast" "${SPARKLE_KEY_ARGS[@]}" \
    --download-url-prefix "https://github.com/$REPO/releases/download/$TAG/" \
    --link "https://github.com/$REPO/releases" \
    --embed-release-notes \
    -o dist/appcast/appcast.xml dist/appcast
# Two signatures, and neither is taken on trust. The zip's is in its enclosure. The feed's own
# covers the rest (which version, which macOS, the notes), and generate_appcast leaves it out
# when the app does not ask for a signed feed, and both out when the key is not the app's. A
# search for "edSignature" finds the first and says nothing of the second.
scripts/check_appcast.py dist/appcast/appcast.xml || die "appcast.xml is not signed as the app requires"
# sign_update says why on its standard output, so that is kept, and shown when it fails: a
# keychain prompt that was refused is not a signature that is wrong. One thing it may say
# repeats a key it could not read, and that line is never shown.
if ! VERIFIED=$("$TOOLS/bin/sign_update" --verify "${SPARKLE_KEY_ARGS[@]}" dist/appcast/appcast.xml 2>&1); then
    VERIFIED=$(printf '%s\n' "$VERIFIED" | sed -e 's/\(key data from:\).*/\1 (not shown)/' -e 's/^/    /')
    die "the signature on appcast.xml does not verify with the key it was just signed with. sign_update said:
$VERIFIED"
fi
{ cat "$NOTES"; printf '%s\n' "$NOTES_SUFFIX"; } > dist/release-notes.md

step "publish $TAG"
git push origin HEAD                      # the release must be reproducible from the repo
# The tag is created last and removed again if publishing fails, so a re-run starts clean.
git tag -a "$TAG" -m "agent-farm $VERSION"
if ! { git push origin "$TAG" || { sleep 5; git push origin "$TAG"; }; }; then   # GitHub occasionally rejects a fresh tag once
    git tag -d "$TAG" >/dev/null
    die "pushing tag $TAG failed; nothing was published, re-run to try again"
fi
# --generate-notes adds GitHub's "Full Changelog" link after the notes.
if ! gh release create "$TAG" --repo "$REPO" --title "agent-farm $VERSION" --generate-notes \
        --notes-file dist/release-notes.md "$ZIP" dist/appcast/appcast.xml; then
    git push --delete origin "$TAG" >/dev/null 2>&1 || true
    git tag -d "$TAG" >/dev/null
    die "creating the GitHub release failed; the tag was removed again, re-run to try again"
fi
echo
echo "released: https://github.com/$REPO/releases/tag/$TAG"

# Every release carries the Linux package too, built from the tag just published. In GitHub
# Actions the Release workflow's own linux-package job builds it, after this script.
if [ "${GITHUB_ACTIONS:-}" != true ]; then
    step "linux package"
    scripts/attach_deb.sh "$TAG" \
        || die "the Mac release $TAG is out, but its Linux package was not seen attached (why is above); try again with: scripts/attach_deb.sh $TAG"
fi
