# Elamness for the desktop

The daemon's web screen in a native window, with what needs you counted in the menu bar and on the Dock icon (on Windows and Linux, in the tray icon's tooltip and menu). Built with [Tauri 2](https://tauri.app): one small app for macOS, Windows and Linux around the same page the browser shows.

## What it does

- **Finds the daemon** the way `elam` does: `--home`, else `$ELAMNESS_HOME`, else `~/.local/state/elamness` (`%LOCALAPPDATA%\elamness` on Windows); the port from `--port`, else the one the daemon records there while it runs. It reads the API token from that folder and opens the web screen with it.
- **Starts the daemon** when it is not running, if you ask: `elam daemon` from your login shell, so agents find the same tools as in a terminal. The daemon keeps running when you quit the app; `elam stop` stops it, and so does **Stop Elamness** at the end of Insights. The app then says that it is stopped, and starts it again when you ask. Its log is `daemon.log` in `~/Library/Logs/Elamness`, in `~/.cache/elamness` on Linux and in `%LOCALAPPDATA%\Elamness Logs` on Windows. On Windows and Linux a daemon started here lets agents run under your home folder, never in the home folder itself. Named with `--home` or `--port`, the app follows that daemon and leaves starting it to you.
- **Counts what needs you** every few seconds: a number next to the menu bar icon, the same number on the Dock icon, and a notification when a new item arrives. The notification says only that something waits, never what.
- **Stays in the menu bar** when you close the window; Quit ends it.

## What it never does

It only talks to the daemon on 127.0.0.1. No update check, no analytics, nothing remote (the daemon fetches Git for Windows when you press its button), and the web view keeps nothing on disk (incognito), so no session text lands in a cache.

## Build

Needs Rust (`brew install rust`) and Node.

```sh
cd desktop
npm ci
npm run build        # Elamness.app under src-tauri/target/release/bundle/macos/
```

On Windows, the installer that brings the daemon, its Python and the sandbox too is made as [docs/windows.md](../docs/windows.md#install) says, and opening that app starts its daemon. `npm run tauri build -- --bundles nsis` makes one with the app alone. Neither needs an administrator, and neither is signed, so Windows warns before it runs. On Linux, `npm run tauri build -- --bundles deb,appimage`, after installing `libwebkit2gtk-4.1-dev`, `libayatana-appindicator3-dev` and `librsvg2-dev`. CI builds both, starts them against a real daemon and checks what they show (`tools/try_desktop.py`). The installer for Windows has passed its trial on a Windows 11 PC too (`tools/try_installer.py`); the Linux app, both the `.deb` and the AppImage, has passed on Ubuntu 24.04 and 26.04 on a virtual screen, and the `.deb` for ARM on 26.04, but none has been on a real desktop yet.

`npm run tauri build -- --debug` makes a quicker debug build, and `npm run tauri build -- --bundles dmg` an installer (it asks Finder to lay out the window, so run it from a normal desktop). The app is signed ad hoc (`signingIdentity: "-"`), which is enough to run it on the Mac that built it; giving it to others without a warning needs a Developer ID and notarization.

To check a build without looking at it: `open -n -W Elamness.app --args --self-check /tmp/report.json` makes the app write what its web view shows and what the menu bar, Dock and notification calls answered, then quit.

To point it at another daemon: `open -n Elamness.app --args --home ~/other-state --port 7459`.

## Licences of what it holds

The app carries `THIRD-PARTY.txt`: every Rust package in it, and in the installer for Windows the Python and the sandbox too, each with the text of its licence. **Licences** in the app's menu opens it. After a change to `Cargo.lock`, or to the commit in `tools/build_mxc.py`, run `uv run python tools/gather_licences.py` in the folder above and commit what it writes; `tests/test_licences.py` fails until then. It stops at a package that brings no licence, or one it does not know: read that package's terms first.

## Icons and the installer's look

From `desktop/`, regenerate the app icon, tray template, Windows installer artwork
and the two copies of the small mark used by the web screen and desktop startup window.

```sh
uv run --with pillow python tools/make_icons.py
npm run tauri -- icon src-tauri/icons/app-icon.png -o src-tauri/icons
```

Commit the updated desktop icons and both `mark.png` files. The Tauri command
also generates iOS and Android directories for mobile projects. The installer's
sentences are in `src-tauri/installer-words.nsh`.
