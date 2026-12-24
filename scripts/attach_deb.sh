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
# How the job went is asked of the run itself, however the watching of it went: GitHub not
# answering for a while is no failed job, and is waited out.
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
# A watch that ends badly says nothing of the job. GitHub can answer "not found" for a run it
# started a moment ago (it did for 0.2.42's: the release ended saying the job had failed, while
# the job ran on and attached the package), and a long watch can lose GitHub partway. So the
# run is asked how it ended, and while it has not ended, or GitHub has no answer, it is watched
# again: $ASKS times at the most, a quarter of a minute apart, before giving up on an answer.
# The answer is what gh writes to its output and nothing else. What it says beside that (a
# hint, the requests it made when GH_DEBUG is set) goes to a file of its own, for the words at
# the end if no answer comes: taken in with the answer, it would make a job that succeeded
# read as one that did not, and a job still running read as over.
ASKS=20
ENDED="" WHY=""
BESIDE=$(mktemp "${TMPDIR:-/tmp}/attach_deb.XXXXXX")
trap 'rm -f "$BESIDE"' EXIT
for _ in $(seq "$ASKS"); do
    gh run watch "$RUN" --repo "$REPO" --interval 15 >/dev/null 2>&1 || true
    # success, failure, cancelled, timed_out...: one word, or nothing while the run is not over
    if ENDED=$(gh run view "$RUN" --repo "$REPO" --json status,conclusion \
                   --jq 'select(.status == "completed") | .conclusion' 2>"$BESIDE") \
            && [[ $ENDED =~ ^[a-z_]*$ ]]; then
        [ -z "$ENDED" ] || break
        WHY="the run was not over when the watch on it ended"
    else
        WHY=$(cat "$BESIDE")
        [ -n "$WHY" ] || WHY=$ENDED         # it answered, but not with how a run ends
        ENDED=""
    fi
    sleep 15
done
[ -n "$ENDED" ] || die "GitHub did not say how the Linux package job went, asked $ASKS times; it may still be running: $URL
The last answer: $WHY"
[ "$ENDED" = success ] || die "the Linux package job did not succeed ($ENDED): $URL"
[ -n "$(assets | grep -xF "$DEB")" ] || die "the Linux package job finished, but $TAG does not carry $DEB: $URL"
echo "attached: https://github.com/$REPO/releases/download/$TAG/$DEB"
