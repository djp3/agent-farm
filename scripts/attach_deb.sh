#!/bin/bash
# Attach the Linux package to a published release.
#
#   scripts/attach_deb.sh [TAG]        (default: v<VERSION>)
#
# The .deb is built on GitHub's Ubuntu runner, by release.yml's linux-package job, run on its
# own (linux_only) from the release's tag: it builds agent-farm_<VERSION>_amd64.deb from that
# tag and uploads it to the release, replacing one already there. This starts that job, waits
# for it, and checks that the release then carries the package. scripts/release.sh runs it once
# the Mac release is out; run it by hand to try again after it failed.
set -euo pipefail
cd "$(dirname "$0")/.."

REPO=${GITHUB_REPO:-djp3/agent-farm}
TAG=${1:-v$(tr -d '[:space:]' < VERSION)}
DEB="agent-farm_${TAG#v}_amd64.deb"

die() { echo "attach_deb: $*" >&2; exit 1; }
assets() { gh release view "$TAG" --repo "$REPO" --json assets --jq '.assets[].name'; }
runs() {
    gh run list --repo "$REPO" --workflow release.yml --branch "$TAG" --event workflow_dispatch \
        --limit 20 --json databaseId --jq '.[].databaseId'
}

assets >/dev/null || die "no release $TAG on $REPO"
BEFORE=$(runs)
SAID=$(gh workflow run release.yml --repo "$REPO" --ref "$TAG" -f linux_only=true 2>&1) \
    || die "could not start the Linux package job on $TAG: $SAID"
# gh prints the new run's address when GitHub returns it. When it does not, the run is the one
# on this tag that was not there a moment ago: GitHub lists a dispatched run within seconds.
# (No reader below stops at its first match: under pipefail the writer it left would fail the
# pipeline, and the script would end unheard. awk's !n++ reads to the end and keeps the first.)
RUN=$(printf '%s\n' "$SAID" | sed -n 's#.*/actions/runs/\([0-9][0-9]*\).*#\1#p' | awk '!n++')
for _ in $(seq 30); do
    [ -n "$RUN" ] && break
    RUN=$(runs | grep -vxF -f <(printf '%s\n' "$BEFORE") | awk '!n++' || true)
    [ -n "$RUN" ] || sleep 2
done
[ -n "$RUN" ] || die "the Linux package job was started on $TAG, but its run did not appear; see https://github.com/$REPO/actions/workflows/release.yml"
URL="https://github.com/$REPO/actions/runs/$RUN"
echo "building $DEB on GitHub: $URL"
gh run watch "$RUN" --repo "$REPO" --exit-status --interval 15 >/dev/null \
    || die "the Linux package job failed: $URL"
[ -n "$(assets | grep -xF "$DEB")" ] || die "the Linux package job finished, but $TAG does not carry $DEB: $URL"
echo "attached: https://github.com/$REPO/releases/download/$TAG/$DEB"
