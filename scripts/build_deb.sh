#!/usr/bin/env bash
# Build an Ubuntu 24.04-compatible amd64 Debian package from a checkout.
set -euo pipefail
cd "$(dirname "$0")/.."

OUTPUT_DIR=dist
while (($#)); do
    case "$1" in
        --output-dir)
            (($# >= 2)) || { echo "--output-dir requires a directory" >&2; exit 2; }
            OUTPUT_DIR=$2
            shift 2
            ;;
        *)
            echo "unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

VERSION=$(tr -d '[:space:]' < VERSION)
PY=.venv/bin/python
CORE=dist/python/agent-farm-core/agent-farm-core

for tool in dpkg-deb install cp mktemp; do
    command -v "$tool" >/dev/null || { echo "required package tool not found: $tool" >&2; exit 1; }
done
[ -x "$PY" ] || { echo "no Python at $PY; make it with: python3.14 -m venv .venv && .venv/bin/pip install --require-hashes -r requirements.lock" >&2; exit 1; }
[ -s requirements.lock ] || { echo "requirements.lock is missing or empty" >&2; exit 1; }

"$PY" scripts/check_requirements.py requirements.txt requirements-build.txt
"$PY" -m PyInstaller --noconfirm --clean --log-level WARN \
    --distpath dist/python --workpath build/pyinstaller packaging/agent-farm-core.spec
[ -x "$CORE" ] || { echo "PyInstaller did not produce executable $CORE" >&2; exit 1; }
if ! CORE_HELP=$("$CORE" --help 2>&1); then
    printf '%s\n' "$CORE_HELP" | sed 's/^/    /' >&2
    echo "the packaged Python core cannot start" >&2
    exit 1
fi

STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
ROOT="$STAGE/root"
mkdir -p \
    "$ROOT/usr/lib/agent-farm/core" \
    "$ROOT/usr/lib/agent-farm/linux" \
    "$ROOT/usr/share/applications" \
    "$ROOT/usr/share/icons/hicolor/512x512/apps" \
    "$ROOT/usr/share/doc/agent-farm" \
    "$ROOT/DEBIAN"
cp -a dist/python/agent-farm-core/. "$ROOT/usr/lib/agent-farm/core/"
install -m 755 linux/agent_farm.py "$ROOT/usr/lib/agent-farm/linux/agent_farm.py"
install -m 644 VERSION "$ROOT/usr/lib/agent-farm/VERSION"
install -m 644 linux/net.djp3.agent-farm.desktop "$ROOT/usr/share/applications/net.djp3.agent-farm.desktop"
install -m 644 resources/rooster.png \
    "$ROOT/usr/share/icons/hicolor/512x512/apps/agent-farm.png"
install -m 644 LICENSE "$ROOT/usr/share/doc/agent-farm/copyright"
install -m 644 resources/NOTICE-noto-emoji.txt \
    "$ROOT/usr/share/doc/agent-farm/NOTICE-noto-emoji.txt"
sed "s/__VERSION__/$VERSION/g" packaging/debian/control > "$ROOT/DEBIAN/control"

mkdir -p "$OUTPUT_DIR"
dpkg-deb --root-owner-group --build "$ROOT" "$OUTPUT_DIR/agent-farm_${VERSION}_amd64.deb"
echo "built $OUTPUT_DIR/agent-farm_${VERSION}_amd64.deb"
