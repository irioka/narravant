"""Assemble release inputs from verified archives and generate a file inventory."""

import argparse
import importlib.metadata as metadata
import json
import os
import plistlib
import re
import shutil
import stat
import struct
import subprocess
import tarfile
from pathlib import Path

from build_inputs import backend_inputs, digest, rights_metadata

PACKAGING = Path(__file__).resolve().parent
ROOT = PACKAGING.parents[1]
PINS = json.loads((PACKAGING / "toolchain.json").read_text(encoding="utf-8"))
APP_ID = "io.narravant.desktop"


def require_digest(path, expected):
    if digest(path) != expected:
        raise SystemExit(f"Unexpected SHA-256: {path.name}")


def copy_application(resources, version):
    app = resources / "app"
    app.mkdir()
    package = json.loads((ROOT / "desktop/package.json").read_text(encoding="utf-8"))
    if package["version"] != version or package["devDependencies"]["electron"] != PINS["electron"]["version"]:
        raise SystemExit("VERSION, desktop package metadata and Electron pin must agree.")
    # Only runtime fields and files are copied from the development project.
    metadata = {key: package[key] for key in ("name", "productName", "version", "main")}
    (app / "package.json").write_text(json.dumps(metadata) + "\n", encoding="utf-8")
    for name in ("dist", "setup"):
        shutil.copytree(ROOT / "desktop" / name, app / name)
    shutil.copytree(ROOT / "frontend/dist", resources / "frontend")
    (resources / "backend").mkdir()
    shutil.copy2(ROOT / "backend/config.yaml", resources / "backend/config.yaml")
    shutil.copy2(ROOT / "VERSION", resources / "VERSION")
    shutil.copy2(ROOT / "LICENSE", resources / "LICENSE.NARRAVANT.txt")
    for project in ("frontend", "desktop"):
        copy_node_notices(project, resources / "notices" / project)


def copy_node_notices(project, output):
    package_root = ROOT / project
    packages = json.loads((package_root / "package-lock.json").read_text(encoding="utf-8"))["packages"]
    summary = []
    for relative, locked in packages.items():
        if not relative:
            continue
        source = package_root / relative
        manifest = source / "package.json"
        if not manifest.is_file():
            if locked.get("optional"):
                continue
            raise SystemExit(f"Missing locked Node package: {relative}")
        installed = json.loads(manifest.read_text(encoding="utf-8"))
        if installed["version"] != locked["version"]:
            raise SystemExit(f"Node package differs from lock: {relative}")
        summary.append({field: installed.get(field) for field in ("name", "version", "license")})
        for path in source.iterdir():
            if not path.is_file() or not path.name.lower().startswith(("license", "licence", "copying", "notice")):
                continue
            if path.suffix.lower() in {".md", ".txt", ".rst", ".html", ".apache", ".bsd", ".mit", ""}:
                dest = output / relative / path.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dest)
    output.mkdir(parents=True, exist_ok=True)
    (output / "packages.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


def install_macos_wheels(output, cache):
    requirements = output / "mac-requirements.txt"
    uv = ["uv", "--cache-dir", str(cache)] if cache else ["uv"]
    subprocess.run(
        [*uv, "export", "--project", str(ROOT / "backend"), "--locked", "--no-dev",
         "--no-emit-project", "--quiet", "-o", str(requirements)],
        check=True,
    )
    wheels = output / "wheel-install"
    subprocess.run(
        [*uv, "pip", "install", "-r", str(requirements), "--require-hashes", "--only-binary", ":all:",
         "--python-platform", "aarch64-apple-darwin", "--python-version", "3.12", "--target", str(wheels)],
        check=True,
    )
    return wheels


def add_macos_preview(resources, runtime_archive, wheels):
    require_digest(runtime_archive, PINS["macPreview"]["archiveSha256"])
    sidecar = resources / "sidecar"
    sidecar.mkdir()
    with tarfile.open(runtime_archive, "r:gz") as archive:
        archive.extractall(sidecar, filter="data")
    python = sidecar / "python"
    # Start from the redistributable runtime and drop package installers and headers.
    for path in (python / "bin").iterdir():
        if path.name != "python3.12":
            path.unlink()
    for path in (python / "include", python / "lib/python3.12/site-packages"):
        shutil.rmtree(path)
    for cache in sorted(python.rglob("__pycache__"), reverse=True):
        shutil.rmtree(cache)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".lock", ".agents")
    shutil.copytree(wheels, sidecar / "wheels", symlinks=True, ignore=ignore)
    scripts = sidecar / "wheels/bin"
    if scripts.is_dir():
        shutil.rmtree(scripts)
    shutil.copytree(ROOT / "backend/src/narravant", sidecar / "backend/src/narravant", ignore=ignore)
    shutil.copy2(ROOT / "VERSION", sidecar / "VERSION")
    (sidecar / "entry.py").write_text(
        'import sys\nfrom pathlib import Path\n\n'
        'root = Path(__file__).resolve().parent\n'
        'sys.path[:0] = [str(root / "wheels"), str(root / "backend/src")]\n'
        'from narravant.desktop_runtime import main\n\nraise SystemExit(main())\n',
        encoding="utf-8",
    )
    launcher = sidecar / "narravant-sidecar"
    launcher.write_text(
        '#!/bin/sh\nset -eu\nbase=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)\n'
        'exec "$base/python/bin/python3.12" -I -B "$base/entry.py" "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    notices = resources / "notices"
    notices.mkdir()
    packages = [{"name": d.metadata["Name"], "version": d.version} for d in metadata.distributions(path=[str(wheels)])]
    (notices / "python-packages.json").write_text(
        json.dumps(sorted(packages, key=lambda package: package["name"].lower()), indent=2) + "\n", encoding="utf-8",
    )
    shutil.copy2(python / "lib/python3.12/LICENSE.txt", notices / "CPython.LICENSE.txt")


def native_type(path):
    with path.open("rb") as stream:
        head = stream.read(8)
        if head.startswith(b"\x7fELF"):
            return "ELF"
        if head.startswith(b"MZ"):
            stream.seek(60)
            offset = stream.read(4)
            if len(offset) == 4:
                stream.seek(struct.unpack("<I", offset)[0])
                header = stream.read(6)
                if header[:4] == b"PE\0\0":
                    return f'PE-{int.from_bytes(header[4:], "little"):04x}'
        if head[:4] == b"\xcf\xfa\xed\xfe":
            return f'Mach-O-{int.from_bytes(head[4:], "little"):08x}'
        if head[:4] in {b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"}:
            if path.suffix.lower() in {".a", ".dylib", ".so"} or path.stat().st_mode & stat.S_IXUSR:
                width = 20 if head[3] == 0xbe else 32
                count = int.from_bytes(head[4:], "big")
                if 1 <= count <= 8:
                    architectures = [
                        int.from_bytes(stream.read(width)[:4], "big") for _ in range(count)
                    ]
                    if 0x0100000c in architectures:
                        return "Mach-O-universal-arm64"
                return "Mach-O-universal-unsupported"
    return None


def inventory(payload, target):
    expected = {"win-x64": "PE-8664", "mac-arm64": "Mach-O-0100000c"}[target]
    files = []
    for path in sorted(payload.rglob("*")):
        relative = path.relative_to(payload)
        if (
            any(part == ".env" or part.startswith(".env.") for part in relative.parts)
            or path.suffix.lower() in {".pfx", ".p12", ".sqlite3", ".sqlite", ".db", ".pyc"}
            or (path.suffix.lower() == ".pem" and relative.parts[-2:] != ("certifi", "cacert.pem"))
            or any(part in {".git", ".kiro", "__pycache__", "playwright-core"} for part in relative.parts)
            or path.name.startswith(("smoke-entry", "gui-probe", "synthetic."))
        ):
            raise SystemExit(f"Unexpected private or test input: {relative.as_posix()}")
        if path.is_symlink():
            if target == "win-x64" or not path.resolve(strict=True).is_relative_to(payload):
                raise SystemExit(f"Unexpected link: {relative.as_posix()}")
            files.append({"path": relative.as_posix(), "link": os.readlink(path)})
        elif path.is_file():
            kind = native_type(path)
            compatible = {expected, "Mach-O-universal-arm64"} if target == "mac-arm64" else {expected}
            if kind is not None and kind not in compatible:
                raise SystemExit(f"Unexpected binary ({kind}): {relative.as_posix()}")
            files.append({
                "path": relative.as_posix(),
                "bytes": path.stat().st_size,
                "mode": f"{stat.S_IMODE(path.stat().st_mode):04o}",
                "sha256": digest(path),
                **({"binary": kind} if kind else {}),
            })
    return files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=("win-x64", "mac-arm64"))
    parser.add_argument("electron_archive", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--frozen-sidecar", type=Path)
    parser.add_argument("--windows-python", type=Path, help="Path in WSL to the native Windows freezer's Python executable")
    parser.add_argument("--python-archive", type=Path)
    parser.add_argument("--uv-cache", type=Path)
    args = parser.parse_args()
    if args.target == "win-x64":
        if not args.frozen_sidecar or not args.windows_python or args.python_archive or args.uv_cache:
            parser.error("Windows requires --frozen-sidecar and --windows-python.")
    elif args.frozen_sidecar or args.windows_python or not args.python_archive:
        parser.error("The WSL macOS preview requires --python-archive.")

    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise SystemExit("Expected a three-part VERSION.")
    require_digest(args.electron_archive, PINS["electron"][args.target])
    output = args.output.resolve()
    output.mkdir()
    payload = output / "payload"
    subprocess.run(["unzip", "-q", str(args.electron_archive.resolve()), "-d", str(payload)], check=True)
    if args.target == "win-x64":
        (payload / "electron.exe").rename(payload / "NARRAVANT.exe")
        resources = payload / "resources"
        consumed = json.loads((args.frozen_sidecar / "freeze-inputs.json").read_text(encoding="utf-8"))
        if consumed != backend_inputs(ROOT):
            raise SystemExit("Frozen sidecar inputs differ from the backend being assembled.")
        shutil.copytree(args.frozen_sidecar / "dist/narravant-sidecar", resources / "sidecar")
        shutil.copytree(args.frozen_sidecar / "notices", resources / "notices")
        stamp = subprocess.check_output(["wslpath", "-w", str(PACKAGING / "windows-metadata.py")], text=True).strip()
        native_payload = subprocess.check_output(["wslpath", "-w", str(payload)], text=True).strip()
        subprocess.run([str(args.windows_python.resolve(strict=True)), stamp, native_payload, version], check=True)
    else:
        bundle = payload / "NARRAVANT.app"
        (payload / "Electron.app").rename(bundle)
        (bundle / "Contents/MacOS/Electron").rename(bundle / "Contents/MacOS/NARRAVANT")
        resources = bundle / "Contents/Resources"
        plist = bundle / "Contents/Info.plist"
        contents = plistlib.loads(plist.read_bytes())
        contents.update(
            CFBundleName="NARRAVANT", CFBundleDisplayName="NARRAVANT", CFBundleIdentifier=APP_ID,
            CFBundleExecutable="NARRAVANT",
            CFBundleIconFile="NARRAVANT.icns",
            CFBundleVersion=version, CFBundleShortVersionString=version,
            NSHumanReadableCopyright=rights_metadata(ROOT)[0],
            LSMinimumSystemVersion=PINS["macPreview"]["minimumSystemVersion"],
        )
        plist.write_bytes(plistlib.dumps(contents, fmt=plistlib.FMT_BINARY))
        (resources / "electron.icns").unlink()
        shutil.copy2(ROOT / "desktop/packaging/NARRAVANT.icns", resources / "NARRAVANT.icns")
        wheels = install_macos_wheels(output, args.uv_cache)
        add_macos_preview(resources, args.python_archive, wheels)
        for filename in ("LICENSE", "LICENSES.chromium.html"):
            (payload / filename).rename(resources / "notices" / filename)
    # The upstream welcome app is unnecessary once our production entry is present.
    (resources / "default_app.asar").unlink()
    copy_application(resources, version)
    files = inventory(payload, args.target)
    report = {
        "version": version, "target": args.target,
        "buildKind": "windows-release-input" if args.target == "win-x64" else "macos-wsl-preview",
        "electron": PINS["electron"]["version"],
        "backendLockSha256": digest(ROOT / "backend/uv.lock"),
        "frontendLockSha256": digest(ROOT / "frontend/package-lock.json"),
        "desktopLockSha256": digest(ROOT / "desktop/package-lock.json"),
        "files": files,
    }
    (output / "inventory.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{args.target}: {len(files)} entries, {sum(f.get('bytes', 0) for f in files)} bytes")


if __name__ == "__main__":
    main()
