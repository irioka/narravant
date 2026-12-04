"""Set PE version and application icon resources using the native Windows build tools."""

import sys
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

import pefile
from build_inputs import rights_metadata
from PyInstaller.compat import win32api
from PyInstaller.utils.win32 import versioninfo
from PyInstaller.utils.win32.icon import IconFile, RT_GROUP_ICON, RT_ICON


def stamp(executable, version, description, notice, holder, icon=None):
    numbers = tuple(int(part) for part in version.split(".")) + (0,)
    fields = {
        "CompanyName": holder,
        "FileDescription": description,
        "FileVersion": version,
        "InternalName": executable.stem,
        "LegalCopyright": notice,
        "OriginalFilename": executable.name,
        "ProductName": "NARRAVANT",
        "ProductVersion": version,
    }
    value = versioninfo.VSVersionInfo(
        versioninfo.FixedFileInfo(filevers=numbers, prodvers=numbers),
        [
            versioninfo.StringFileInfo([
                versioninfo.StringTable("040904b0", [versioninfo.StringStruct(key, text) for key, text in fields.items()]),
            ]),
            versioninfo.VarFileInfo([versioninfo.VarStruct("Translation", [0x409, 1200])]),
        ],
    )

    with TemporaryDirectory(prefix="narravant-pe-") as directory:
        working_copy = Path(directory) / executable.name
        copyfile(executable, working_copy)
        with pefile.PE(str(working_copy), fast_load=True) as binary:
            binary.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]])
            overlay = binary.get_overlay()
            version_type = pefile.RESOURCE_TYPE["RT_VERSION"]
            entries = getattr(binary, "DIRECTORY_ENTRY_RESOURCE", None)
            resource_types = {entry.id: entry.directory.entries for entry in entries.entries} if entries else {}
            versions = [
                (entry.id, language.id)
                for entry in resource_types.get(version_type, [])
                for language in entry.directory.entries
            ]
            icon_groups = [
                (str(entry.name) if entry.name else entry.id, language.id)
                for entry in resource_types.get(RT_GROUP_ICON, [])
                for language in entry.directory.entries
            ]
            first_icon_id = 1 + max((entry.id for entry in resource_types.get(RT_ICON, []) if entry.id), default=0)

        handle = win32api.BeginUpdateResource(str(working_copy), False)
        try:
            for identifier, language in versions or [(1, 0x409)]:
                win32api.UpdateResource(handle, version_type, identifier, value.toRaw(), language)
            if icon is not None:
                group_data = icon.grp_icon_dir() + icon.grp_icondir_entries(first_icon_id)
                groups = icon_groups or [(1, 0x409)]
                for identifier, language in groups:
                    win32api.UpdateResource(handle, RT_GROUP_ICON, identifier, group_data, language)
                for language in {language for _, language in groups}:
                    for identifier, image in enumerate(icon.images, first_icon_id):
                        win32api.UpdateResource(handle, RT_ICON, identifier, image, language)
        except BaseException:
            win32api.EndUpdateResource(handle, True)
            raise
        win32api.EndUpdateResource(handle, False)
        # Windows can drop the appended PyInstaller archive when rewriting resources.
        with pefile.PE(str(working_copy), fast_load=True) as binary:
            rewritten_overlay = binary.get_overlay()
        if overlay and not rewritten_overlay:
            with working_copy.open("ab") as stream:
                stream.write(overlay)
        elif overlay != rewritten_overlay:
            raise SystemExit(f"Unexpected overlay change in {executable.name}.")
        copyfile(working_copy, executable)


def main():
    if sys.platform != "win32" or len(sys.argv) != 3:
        raise SystemExit("Use native Windows Python: windows-metadata.py PAYLOAD VERSION")
    payload, version = Path(sys.argv[1]), sys.argv[2]
    desktop = Path(__file__).resolve().parents[1]
    notice, holder = rights_metadata(desktop.parent)
    icon = IconFile(desktop / "setup" / "icon.ico")
    stamp(payload / "NARRAVANT.exe", version, "NARRAVANT", notice, holder, icon=icon)
    stamp(payload / "resources" / "sidecar" / "narravant-sidecar.exe", version, "NARRAVANT Backend", notice, holder)


if __name__ == "__main__":
    main()
