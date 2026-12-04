"""Freeze the locked backend into a one-folder Windows sidecar."""

import importlib.metadata as metadata
import json
import platform
import re
import subprocess
import sys
import tomllib
from pathlib import Path

from build_inputs import backend_inputs

PACKAGING = Path(__file__).resolve().parent
ROOT = PACKAGING.parents[1]


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Usage: freeze-sidecar.py NEW_OUTPUT_DIRECTORY")
    pin = json.loads((PACKAGING / "toolchain.json").read_text(encoding="utf-8"))["windows"]
    if sys.platform != "win32" or platform.machine().lower() not in {"amd64", "x86_64"}:
        raise SystemExit("Use native Windows x64 Python.")
    if platform.python_version() != pin["python"]:
        raise SystemExit(f"Expected CPython {pin['python']}.")
    tools = {name: version for name, version in pin.items() if name not in {"python", "nsis"}}
    for name, version in tools.items():
        if metadata.version(name) != version:
            raise SystemExit(f"Expected {name} {version}.")
    locked = tomllib.loads((ROOT / "backend/uv.lock").read_text(encoding="utf-8"))["package"]
    allowed = {(p["name"], p["version"]) for p in locked} | set(tools.items())
    distributions = sorted(metadata.distributions(), key=lambda candidate: candidate.metadata["Name"].lower())
    for dist in distributions:
        name = re.sub(r"[-_.]+", "-", dist.metadata["Name"]).lower()
        if (name, dist.version) not in allowed:
            raise SystemExit(f"Unexpected package in the packaging environment: {name} {dist.version}.")
    inputs = backend_inputs(ROOT)

    output = Path(sys.argv[1]).resolve()
    output.mkdir()
    subprocess.run(
        [
            sys.executable, "-m", "PyInstaller", "--onedir", "--noupx",
            "--name", "narravant-sidecar", "--paths", str(ROOT / "backend/src"),
            "--collect-submodules", "uvicorn",
            "--collect-submodules", "scipy._external.array_api_compat",
            "--collect-binaries", "sqlite_vec", "--collect-data", "certifi",
            "--add-data", str(ROOT / "VERSION") + ":.",
            "--workpath", str(output / "work"),
            "--distpath", str(output / "dist"),
            "--specpath", str(output),
            str(PACKAGING / "sidecar-entry.py"),
        ],
        cwd=output,
        check=True,
    )
    notices = output / "notices"
    notices.mkdir()
    dependencies = []
    for dist in distributions:
        name = dist.metadata["Name"]
        dependencies.append({"name": name, "version": dist.version})
        for member in dist.files or ():
            if ".dist-info/" not in member.as_posix():
                continue
            if (
                "licenses" not in {part.lower() for part in member.parts}
                and not member.name.lower().startswith(("license", "licence", "copying", "notice"))
            ):
                continue
            target = notices / member
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(member.locate().read_bytes())
    (notices / "python-packages.json").write_text(json.dumps(dependencies, indent=2) + "\n", encoding="utf-8")
    license_file = Path(sys.base_prefix) / "LICENSE.txt"
    (notices / "CPython.LICENSE.txt").write_bytes(license_file.read_bytes())
    if backend_inputs(ROOT) != inputs:
        raise SystemExit("Backend inputs changed during the build.")
    (output / "freeze-inputs.json").write_text(json.dumps(inputs, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
