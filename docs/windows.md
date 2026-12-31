# Elamness on Windows

**Status: early.** On 30 December 2026 it ran on a Windows 11 computer (x64, build 26300) for the first time: the whole test suite, with the mock agent, the web screen in Edge, the daemon as a scheduled task, and the trials of the package and of the installer. What that found is corrected, or written down under [Checks and their sandbox](#checks-and-their-sandbox). The suite also runs on GitHub's Windows machines when a commit asks for it ([CONTRIBUTING.md](../CONTRIBUTING.md)). The real Claude Code and the real Codex have run there through Elamness too, with a stand-in in place of their models ([Claude Code](#claude-code), [Codex](#codex)). No agent has done real work on Windows yet.

A few tests are skipped there: those about things Windows does not have, such as file modes, and those of the Linux and macOS sandboxes. `tests/test_windows.py` tests the calls to Windows itself, and `tests/test_sandbox_windows.py` attacks the sandbox for checks (below) on a Windows 11 machine; both run only there.

## Install

**With the installer.** It brings the app, a Python of its own with Elamness in it, and the sandbox for checks. The [release](https://github.com/siddhant-rajhans/elamness/releases/tag/v0.1.4) has one for Intel and AMD processors, `Elamness_0.1.4_x64-setup.exe`, and one for ARM processors, `Elamness_0.1.4_arm64-setup.exe`. It asks for no administrator, and installs in `%LOCALAPPDATA%\Programs\Elamness`.

1. Run it. It is not signed yet, so Windows says "Windows protected your PC": choose **More info**, then **Run anyway**. Where Smart App Control is on, Windows does not run it at all; leave that on, and wait for a signed one.
2. Open Elamness from the Start menu. It starts the daemon by itself, and shows what a first run still needs.
3. Without Git, press **Install Git**. Elamness fetches the installer from Git for Windows' own releases on GitHub, and runs it only if its SHA-256 is the one written in [setup.py](../src/elamness/setup.py). If you are an administrator, Windows asks you first, and Git is then there for everyone on the computer. Any other account gets it for itself alone.
4. Install Claude Code with the line shown there, start it once and sign in, then press **Check again**. Nothing needs a restart. Codex works too, once its sandbox is set up ([Codex](#codex)).
5. **Try a free demo run** needs no agent: the built-in one changes one line in a practice project of its own, for you to accept or send back.

In a terminal, `elam` is `%LOCALAPPDATA%\Programs\Elamness\elam.cmd`; the installer does not change your `PATH`. The app lets agents run in any folder inside your home folder.

**With the package.** You need [uv](https://docs.astral.sh/uv/), Git for Windows and an agent. In PowerShell:

```powershell
uv tool install https://github.com/siddhant-rajhans/elamness/releases/download/v0.1.4/elamness-0.1.4-py3-none-any.whl
elam daemon --allow-root $HOME\code
```

Leave it running, and run `elam open` in a second window. It has no sandbox for checks until you build one ([below](#checks-and-their-sandbox)); without it a check is refused unless you ask for no sandbox. `elam demo` shows a free demo run and needs no agent.

**To build the installer:** `python tools/build_mxc.py`, `uv run --no-project python tools/build_runtime.py desktop/src-tauri/runtime`, then in `desktop`, `npm ci` and `npx tauri build --config src-tauri/with-runtime.json`. `python tools/try_installer.py` then installs it, uses it, installs it over itself while it runs and removes it. That trial passed from start to end on a Windows 11 PC on 30 December 2026. CI does the same when a commit asks for it, on Windows Server 2025 (x64) and Windows 11 (ARM), and has Elamness install Git there too. It passed on both on 31 December 2026.

**Updating:** run the newer installer. When the daemon is running it asks first, since going on stops it and its agents. **Removing** it, in Windows Settings, leaves your log and workspaces in `%LOCALAPPDATA%\elamness`; delete that folder too if you want them gone.

## How it differs

| | macOS and Linux | Windows |
|---|---|---|
| Ending a run and what it started | process groups, a polite stop and then a hard one | a job object per run, started suspended so that whatever it starts itself is in it (not what it has Windows start for it, through WMI or the Task Scheduler); always a hard stop |
| A daemon that is killed or crashes | a second small program ends its runs | its runs end with it |
| Which program sent a request | `lsof` and `ps` | the system's TCP and process tables, and the run's job |
| The state directory | `~/.local/state/elamness` | `%LOCALAPPDATA%\elamness`. A new one is open only to your account, Windows itself and administrators; one that was there keeps its permissions. Other accounts may ask for the folder's own dates, as on a Mac, and for nothing in it |
| Finding `git` and the agents | `PATH` | absolute folders only, never the current folder: the daemon's `PATH`, then what Windows has saved as `PATH` since, then the usual places of Git, Claude Code and Codex. A repository in the current folder could hold a `git.exe` of its own; an npm `.cmd` file is read for the program behind it and never run |
| Stopping the daemon | `elam stop`, Ctrl-C, SIGTERM, or closing its window | `elam stop`, Ctrl-C or Ctrl-Break. Closing its window ends it at once, and its runs with it |

`python -m elamness` is the `elam` command, for when its folder is not on `PATH`. To start the daemon when you log in, see [running.md](running.md).

## Refused there for now

- **Approving a PowerShell call.** Claude Code matches PowerShell rules without regard to case and resolves aliases first, so a rule could cover more than the call that was shown. With Git for Windows installed, Claude Code has its Bash tool too, whose calls can be approved.

## Claude Code

On 31 December 2026 the real Claude Code (2.1.358) ran through Elamness on GitHub's Windows machines, Windows Server 2025 (x64) and Windows 11 (ARM), with a stand-in that played its model. It was installed by the line Elamness shows. This runs again every week, with the newest version ([agents.yml](../.github/workflows/agents.yml)).

- The rule for its workspace holds: edits inside went through, and a command nobody had allowed was refused and reached the inbox. The rule names a Windows path the way Claude Code wants it (`//c/Users/...`).
- An approved command went through, and a call approved once went through once.
- It ended with its run, with everything it had started, and with a daemon that was killed.
- [Runs that go wrong](../bench/README.md#runs-that-go-wrong) ended there as they do on a Mac, all 16. On Windows 11 their checks ran in the sandbox below; a server has none, so there they ran without.

## Codex

Codex gives the commands it runs to a sandbox of its own, on Windows as elsewhere. It has more than one there, and Elamness uses the one Codex calls its default, whatever your Codex settings say (`-c windows.sandbox="elevated"`).

**It has to be set up once.** Start `codex` in a terminal and choose **Set up default sandbox**, or type `/setup-default-sandbox` there. Windows asks for an administrator, since the setup makes two accounts and firewall rules for Codex. Until then Elamness refuses a Codex run before it starts, and says how to set it up, there and in the first steps on the web screen. It asks Codex itself (`codex doctor`) and never sets anything up.

On 30 December 2026 the real Codex (0.180.0) ran through Elamness on a Windows 11 computer, with a stand-in that played its model and asked for each of these. `uv run python tools/try_codex.py`, in a copy of the source, does it again; it costs nothing.

- Commands and edits in the run's workspace worked. The commands run as an account of Codex's. With no edits allowed, reading worked and every write was refused.
- A write beside the workspace, Elamness's token, a commit in the repository the workspace came from and the internet were out of its reach.
- Its commands could reach programs that listen on the same computer. Whether that is Codex's doing or that of the firewall program there (simplewall) is not known. Elamness's own door needs the token.
- What they made belongs to that account, and was still open to you and to Elamness: a check in its own sandbox read, changed and deleted it, and the work landed on the project's branch.
- Stopping a run ended its commands, and so did the end of a run for a program that a command had left behind.

Why not the others:

- **None.** Codex then refuses every command and every edit, so it can only talk.
- **The one for people who are not administrators** (`unelevated`). By Codex's source its commands run as you, so they could read Elamness's token, and only programs that use a proxy when told to are kept off the network. It has not been tried here.
- **The one Codex is building on Microsoft's MXC.** Not tried, and kept off (`windows.allow_mxc=false`), since Codex may come to pick it by itself.

## Not done

- Signing the installers, and updates from inside the app.
- Pressing **Install Git** where Windows asks an administrator first. CI's accounts have those rights from the start, so Windows does not ask there.
- A run of either agent on a real model.

## Checks and their sandbox

A check runs in the process container of [Microsoft Execution Containers](https://github.com/microsoft/mxc) (MXC, MIT). It can read your files but not Elamness's state directory, write only in its folder and a scratch directory, not write `.git` or the other protected names, and reach no network, this computer's own addresses included, unless the check asks for the network. `elam sandbox` says whether it works on your computer, and whether that last part holds there (see the firewall programs below).

**It needs Windows 11 24H2 or later with the updates of August 2026** (build 26100.9278, 26200.9278, 26300.9550 or 28000.2804). Windows 10 and Windows Server 2025 do not have it. There, a check is refused unless you ask for it to run with no sandbox at all, with `--check-unsandboxed`.

**The installer brings it.** Without the installer you build it once. With git, [rustup](https://rustup.rs) and Visual Studio's C++ build tools installed:

```powershell
python tools/build_mxc.py
```

It puts `wxc-exec.exe` in `%LOCALAPPDATA%\Programs\elamness`; restart the daemon after it. The builds Microsoft releases send it diagnostic events that cannot be switched off, and Elamness sends nothing anywhere. The script builds one named commit without the part that sends, and leaves the program's SHA-256 beside it. Elamness never starts a `wxc-exec.exe` without that mark.

**A check's command is a line for `cmd.exe`**, not `sh` and not PowerShell: `npm test && npm run lint`, `%VAR%`, `type file`. It is one line; put `&&` between commands. For PowerShell, write `powershell -File check.ps1`. Git for Windows' `sh` does not start inside the container, and nor do the hooks and scripts that need it.

What it does not do:

- As on the other systems, a check can read your other files. Only the state directory is hidden. A check in a workspace, which is in that directory, can see the names of what is there and open none of it. On a Windows 11 that cannot let a folder be listed without being read, which came with a later update, it can read a workspace that is made while it runs.
- A hard link to a file in the state directory, made before the check by something outside the sandbox, can be read through. A check cannot make one.
- `%LOCALAPPDATA%` is an empty folder of the container's own, so tools do not find their caches there. npm, pip and uv get an empty one that is gone after the check.
- `.git` and the other protected names are read-only only if they are there when the check starts. One that a check makes is found afterwards, and stops the loop.
- **A firewall program can open this computer's own addresses to a check.** Windows blocks them for a program in the container, but another program's filter can be set to overrule that, and the rule for loopback that [simplewall](https://github.com/henrypp/simplewall) brings is. A check can then reach what listens on this computer. It still cannot read Elamness's token. Elamness tries this once and says so when it finds it open, in `elam sandbox` and in the first steps on the web screen. What closes it again is that rule in the firewall program.
- **A daemon started over SSH has no desktop, and in the container some programs do not start without one.** A check that runs Python or git ends with `0xC0000142` there. Start the daemon where you are signed in.

CI builds it and runs the attacks on Windows 11 on ARM, as an administrator and as an ordinary account. On 30 December 2026 they ran on an x64 Windows 11 computer too, as an ordinary account: all failed as they should but the one that reaches this computer, which had simplewall. The attacks from inside a workspace are newer, and have run in CI only.
