#!/bin/sh
# Verify a signed Apple Silicon installer and load the bundled native dependencies in memory.
set -eu

if [ "$#" -ne 2 ]; then
    printf 'Usage: sh %s path/to/NARRAVANT.dmg PUBLISHED_SHA256\n' "$0" >&2
    exit 2
fi

if [ "$(uname -s)" != Darwin ] || [ "$(uname -m)" != arm64 ]; then
    printf 'Run on Apple Silicon macOS in a native terminal session.\n' >&2
    exit 2
fi

case "$1" in
    /*) dmg=$1 ;;
    *) dmg=$PWD/$1 ;;
esac
expected=$(printf '%s' "$2" | tr 'A-F' 'a-f')
actual=$(shasum -a 256 "$dmg")
if [ "${actual%% *}" != "$expected" ]; then
    printf 'DMG SHA-256 does not match.\n' >&2
    exit 1
fi

scratch=$(mktemp -d "${TMPDIR:-/tmp}/narravant-accept.XXXXXX")
mount=$scratch/dmg
mkdir "$mount"
mounted=false
cleanup() {
    if [ "$mounted" = true ]; then
        hdiutil detach "$mount" >/dev/null || { echo "Detach the DMG at $mount" >&2; exit 1; }
    fi
    rm -f "$scratch/python-entitlements.plist"
    rmdir "$mount" "$scratch"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

hdiutil attach -readonly -nobrowse -mountpoint "$mount" "$dmg" >/dev/null
mounted=true
app=$mount/NARRAVANT.app
sidecar=$app/Contents/Resources/sidecar
python=$sidecar/python/bin/python3.12
extension=$sidecar/wheels/sqlite_vec/vec0.dylib

codesign --verify --deep --strict "$app"
spctl --assess --type execute --verbose=4 "$app"
codesign --verify --strict "$python" "$extension"
read_signature() { codesign --display --verbose=4 "$1" 2>&1; }
read_team() { sed -n 's/^TeamIdentifier=//p'; }
app_signature=$(read_signature "$app")
flags=$(read_signature "$python")
extension_signature=$(read_signature "$extension")
team=$(printf '%s\n' "$app_signature" | read_team)
if [ -z "$team" ] || [ "$team" = 'not set' ] ||
    [ "$team" != "$(printf '%s\n' "$flags" | read_team)" ] ||
    [ "$team" != "$(printf '%s\n' "$extension_signature" | read_team)" ]; then
    printf 'The app, bundled Python and sqlite-vec do not share a signing team.\n' >&2
    exit 1
fi
if ! printf '%s\n' "$flags" | grep -E 'CodeDirectory .*flags=.*\([^)]*runtime[^)]*\)' >/dev/null; then
    printf 'The bundled Python does not declare Hardened Runtime.\n' >&2
    exit 1
fi
entitlements=$scratch/python-entitlements.plist
codesign --display --entitlements - "$python" >"$entitlements"
if [ -s "$entitlements" ]; then
    plutil -lint "$entitlements" >/dev/null
    validation=$(/usr/libexec/PlistBuddy -c 'Print :com.apple.security.cs.disable-library-validation' "$entitlements" 2>/dev/null || :)
    if [ "$validation" = true ]; then
        printf 'The bundled Python disables library validation.\n' >&2
        exit 1
    fi
fi

"$python" -I -B - "$sidecar/wheels" <<'PY'
import platform
import sqlite3
import sys
from contextlib import closing

sys.path.insert(0, sys.argv[1])

import numpy
import sqlite_vec
from scipy.linalg import norm

if platform.machine() != "arm64":
    raise SystemExit("Expected native arm64 CPython.")
with closing(sqlite3.connect(":memory:")) as connection:
    connection.enable_load_extension(True)
    sqlite_vec.load(connection)
    connection.enable_load_extension(False)
    value = connection.execute("SELECT vec_distance_l2('[3,4]', '[0,0]')").fetchone()
    if value != (5.0,) or norm(numpy.array([3.0, 4.0])) != 5.0:
        raise SystemExit("Unexpected sqlite-vec or SciPy result.")
print("PASS arm64 CPython, sqlite-vec, NumPy and SciPy.")
PY
