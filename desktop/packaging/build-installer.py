"""Compile a per-user Windows EXE, or an independently named test installer."""

import argparse
import json
import os
import re
import shutil
import subprocess
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from assemble import PACKAGING, PINS, ROOT, inventory
from build_inputs import digest, rights_metadata


def sign_and_verify(path, sign, verify):
    subprocess.run([*sign, str(path)], check=True)
    subprocess.run([*verify, str(path)], check=True)


def comparable_inventory(files):
    if os.name == "nt":
        # Normalize the path order and omit the POSIX mode when consuming a WSL inventory.
        contents = [{key: value for key, value in item.items() if key != "mode"} for item in files]
        return sorted(contents, key=lambda item: item["path"])
    return files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--makensis", type=Path, required=True)
    parser.add_argument("--qa-id", help="Unique hexadecimal test ID in an isolated install registration")
    parser.add_argument("--version", help="Synthetic version, allowed with --qa-id")
    parser.add_argument("--signtool", type=Path, help="Windows SDK SignTool executable for a signed installer")
    parser.add_argument("--certificate-thumbprint", help="Code-signing certificate in CurrentUser\\My")
    parser.add_argument("--timestamp-url", help="RFC 3161 timestamp URL")
    args = parser.parse_args()
    if args.qa_id is not None and re.fullmatch(r"[0-9a-f]{12}", args.qa_id) is None:
        parser.error("--qa-id must be 12 lowercase hexadecimal characters.")
    if args.version is not None and (not args.qa_id or not re.fullmatch(r"\d+\.\d+\.\d+", args.version)):
        parser.error("--version is reserved for isolated QA builds.")
    signing = (args.signtool, args.certificate_thumbprint, args.timestamp_url)
    if any(value is not None for value in signing):
        if not all(signing) or args.qa_id or os.name != "nt":
            parser.error("Signed builds require all three signing options and native Windows, with no QA override.")
        if not re.fullmatch(r"[0-9a-fA-F]{40}", args.certificate_thumbprint):
            parser.error("Supply a 40-digit hexadecimal certificate thumbprint.")
        if not re.fullmatch(r"https?://[A-Za-z0-9.-]+(?::\d+)?(?:/[A-Za-z0-9._/-]*)?", args.timestamp_url):
            parser.error("Supply an HTTP or HTTPS RFC 3161 timestamp URL.")

    payload, output = args.payload.resolve(), args.output.resolve()
    compiler = args.makensis.resolve()
    if (not (payload / "NARRAVANT.exe").is_file() or output.suffix.lower() != ".exe"
            or output.exists() or output.is_relative_to(payload)):
        parser.error("Supply a payload and a new .exe installer path outside it.")
    compiler_version = subprocess.check_output([str(compiler), "-VERSION"], text=True).strip()
    if not re.fullmatch(r"v" + re.escape(PINS["windows"]["nsis"]) + r"(?:[-+].*)?", compiler_version):
        raise SystemExit(f"Unexpected NSIS version: {compiler_version}")

    version = args.version or (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    copyright_notice, publisher = rights_metadata(ROOT)
    files = inventory(payload, "win-x64")
    if args.qa_id is None:
        recorded_bytes = (payload.parent / "inventory.json").read_bytes()
        recorded = json.loads(recorded_bytes)
        if (
            comparable_inventory(recorded["files"]) != comparable_inventory(files)
            or recorded["version"] != version
            or recorded["target"] != "win-x64"
        ):
            raise SystemExit("Payload differs from the assembled inventory.")
    paths = [Path(item["path"]) for item in files]
    dirs = sorted({parent for name in paths for parent in name.parents if parent.parts},
                  key=lambda path: (-len(path.parts), path.as_posix()))
    if any(not re.fullmatch(r"[A-Za-z0-9_.,+@() !#-]+", part) or part in {".", ".."}
           for path in paths for part in path.parts):
        raise SystemExit("Unsupported character in an installer payload path.")

    build_directory = output.parent if args.signtool else None
    with TemporaryDirectory(prefix="narravant-nsis-", dir=build_directory) as work:
        installed = Path(work) / "installed.txt"
        records = [kind + "|" + "\\".join(path.parts) for kind, group in (("F", paths), ("D", dirs)) for path in group]
        installed.write_bytes(("\r\n".join(["NARRAVANT-INSTALL-1", *records]) + "\r\n").encode("ascii"))
        options = []
        env = None
        staged_output = output
        if args.qa_id:
            qa_payload = Path(work) / "qa-payload"
            shutil.copytree(payload, qa_payload)
            manifest = qa_payload / "resources" / "app" / "package.json"
            package = json.loads(manifest.read_text(encoding="utf-8"))
            package["narravantQaId"] = args.qa_id
            manifest.write_text(json.dumps(package) + "\n", encoding="utf-8")
            payload = qa_payload
            options += [
                f"-DINSTALL_NAME=NARRAVANT Packaging QA {args.qa_id}", f"-DAPP_ID=io.narravant.qa.{args.qa_id}",
                f"-DPROFILE_NAME=narravant-qa-{args.qa_id}",
            ]
        if args.signtool:
            signtool = args.signtool.resolve(strict=True)
            # NSIS invokes this executable with cmd.exe for the embedded uninstaller.
            if re.search(r'[%!&^|<>"\r\n]', str(signtool) + work):
                parser.error("SignTool and the temporary directory must use paths without shell metacharacters.")
            env = os.environ | {"NARRAVANT_SIGNTOOL": str(signtool), "TEMP": work, "TMP": work}
            thumbprint = args.certificate_thumbprint
            timestamp = args.timestamp_url
            sign = [str(signtool), "sign", "/sha1", thumbprint, "/fd", "SHA256", "/tr", timestamp, "/td", "SHA256"]
            verify = [str(signtool), "verify", "/pa", "/tw"]
            signed_payload = Path(work) / "signed-payload"
            shutil.copytree(payload, signed_payload)
            if inventory(signed_payload, "win-x64") != files:
                raise SystemExit("The signing copy differs from the checked payload.")
            for name in ("NARRAVANT.exe", "resources/sidecar/narravant-sidecar.exe"):
                sign_and_verify(signed_payload / name, sign, verify)
            files = inventory(signed_payload, "win-x64")
            payload = signed_payload
            staged_output = Path(work) / output.name
            options += [f"-DCERTIFICATE_THUMBPRINT={thumbprint}", f"-DTIMESTAMP_URL={timestamp}"]
        subprocess.run(
            [str(compiler), "-V2", "-INPUTCHARSET", "UTF8",
             f"-DAPP_VERSION={version}", f"-DPAYLOAD_FILES={payload / '*'}", f"-DSETUP_EXE={staged_output}",
             f"-DFILE_LIST={installed}", f"-DAPP_ICON={PACKAGING.parent / 'setup' / 'icon.ico'}",
             f"-DCOPYRIGHT_NOTICE={copyright_notice}", f"-DPUBLISHER={publisher}",
             *options, str(PACKAGING / "windows.nsi")],
            check=True,
            env=env,
        )
        if args.signtool:
            sign_and_verify(staged_output, sign, verify)
            report = output.with_suffix(".inventory.json")
            signed_inventory = {
                "version": version,
                "target": "win-x64",
                "unsignedInventorySha256": sha256(recorded_bytes).hexdigest(),
                "installerSha256": digest(staged_output),
                "files": files,
            }
            staged_report = Path(work) / report.name
            staged_report.write_text(json.dumps(signed_inventory, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            staged_report.rename(report)
            try:
                staged_output.rename(output)
            except OSError:
                report.unlink()
                raise
    print(f"{digest(output)}  {output.name}  ({output.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
