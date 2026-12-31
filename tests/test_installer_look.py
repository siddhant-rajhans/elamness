"""The look of the installer for Windows: its sentences and its picture.

Only a build on Windows shows them, so what would go wrong there without a word is asked here.
"""

from __future__ import annotations

import json
import re
import struct
from pathlib import Path

DESKTOP = Path(__file__).resolve().parent.parent / "desktop"
APP = DESKTOP / "src-tauri"
LOOK = json.loads((APP / "tauri.conf.json").read_text("utf-8"))["bundle"]["windows"]["nsis"]
# Every sentence Tauri's installer asks for, by name, and the version these are from.
KIT = "2.12"
ASKED = """
addOrReinstall alreadyInstalled alreadyInstalledLong appRunning appRunningOkKill
chooseHowToInstall chooseMaintenanceOption createDesktop deleteAppData dontUninstall
dontUninstallDowngrade failedToKillApp installingWebview2 newerVersionInstalled
noPermissionToCloseApp older olderOrUnknownVersionInstalled silentDowngrades unableToUninstall
uninstallApp uninstallBeforeInstalling unknown webview2AbortError webview2DownloadError
webview2DownloadSuccess webview2Downloading webview2InstallError webview2InstallSuccess
"""


def _sentences() -> dict[str, str]:
    text = (APP / LOOK["customLanguageFiles"]["English"]).read_text("utf-8")
    found = {}
    for line in text.splitlines():
        if not line.startswith(";"):
            said = re.fullmatch(r'LangString (\w+) \$\{LANG_ENGLISH\} "([^"]+)"', line)
            assert said, line
            found[said[1]] = said[2]
    return found


def test_the_installer_has_every_sentence_it_asks_for() -> None:
    """One it does not find it shows as nothing. When the version is what fails: compare with
    crates/tauri-bundler/src/bundle/windows/nsis/languages/English.nsh of the new one."""
    lock = json.loads((DESKTOP / "package-lock.json").read_text("utf-8"))
    version = lock["packages"]["node_modules/@tauri-apps/cli"]["version"]
    assert version.startswith(KIT + "."), "its installer may ask for others"
    assert sorted(_sentences()) == sorted(ASKED.split())


def test_what_the_installer_fills_in_is_left_for_it() -> None:
    said = _sentences()
    for name in ("appRunning", "appRunningOkKill", "failedToKillApp", "noPermissionToCloseApp"):
        assert "{{product_name}}" in said[name]
    assert said["olderOrUnknownVersionInstalled"].startswith("An $R4 version"), "older, unknown"
    # Three lines of a label and one of a check box are all the room there is.
    for name in ("alreadyInstalledLong", "olderOrUnknownVersionInstalled", "newerVersionInstalled"):
        assert len(said[name]) < 190
    assert len(said["deleteAppData"]) < 70


def test_the_picture_is_one_the_installer_can_show() -> None:
    picture = (APP / LOOK["sidebarImage"]).read_bytes()
    size, width, height, _, bits, packed = struct.unpack("<IiiHHI", picture[14:34])
    assert (picture[:2], size, width, height, bits, packed) == (b"BM", 40, 164, 314, 24, 0)
    for icon in (LOOK["installerIcon"], LOOK["uninstallerIcon"]):
        assert (APP / icon).read_bytes()[:4] == b"\0\0\1\0"
