"""Content fingerprints shared by the native freezer and the assembler."""

import hashlib


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def rights_metadata(root):
    notice = (root / "LICENSE").read_text(encoding="utf-8").splitlines()[2]
    prefix, symbol, year, holder = notice.split(" ", maxsplit=3)
    if prefix != "Copyright" or symbol != "(c)" or not year.isdecimal() or not holder:
        raise SystemExit("Expected a copyright holder in the project LICENSE.")
    return notice, holder


def backend_inputs(root):
    paths = [
        root / "VERSION", root / "backend/uv.lock",
        root / "desktop/packaging/sidecar-entry.py",
        root / "desktop/packaging/freeze-sidecar.py",
        root / "desktop/packaging/toolchain.json",
        *sorted((root / "backend/src/narravant").rglob("*.py")),
    ]
    return {path.relative_to(root).as_posix(): digest(path) for path in paths}
