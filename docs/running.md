# Running the daemon in the background

`elam daemon` runs in the foreground, which is the simplest way to start. To have it start when you log in instead, run it as a user service. Below are three examples: a systemd user unit for Linux, a launchd agent for macOS and a scheduled task for Windows.

**They are examples, not an installer.** Read each line before you use one, and change the paths to match your machine. CI takes each one from this page, installs it the way the page says and asks the daemon for its status ([tools/try_service.py](../tools/try_service.py)).

## Before you start

- **The agent CLIs must be on the daemon's `PATH`.** The daemon starts `claude` and `codex` itself, with the `PATH` it was started with. A service does not read your shell's profile, so its `PATH` is short and usually does not hold them. Find where they are with `command -v claude codex` in your normal shell, and put those directories in the service's `PATH`, as both examples do.
- **Granted variables come from the daemon's environment too.** `--grant ssh` passes `SSH_AUTH_SOCK`, and `--pass-env NAME` passes `NAME`, from the environment the daemon was started in, not from the terminal where you typed `elam run`. If you want them, set them in the service.
- **Say where agents may run.** Always pass `--allow-root`. Without it the daemon allows the directory it was started in, which for a service is not one you chose.
- **Use the full path of `elam`.** With `uv tool install` it is usually `~/.local/bin/elam`; `command -v elam` says where. From a clone, use `uv run --project /path/to/elamness elam daemon ...`, or the `elam` inside the clone's `.venv/bin/`.
- **One daemon per state directory.** A second one on the same state directory refuses to start. A second one with another `--home` needs another `--port` too. `--home` and `--port` go before `daemon` on the command line.
- **`elam stop` stops the daemon, however it was started,** and so does **Stop Elamness** at the end of Insights on the web screen. While an agent, a check or a landing is going it stays as it is and says so; `elam stop --now` interrupts them. A service set up as below then stays stopped until you log in again or start it by hand, since each is started again only after a failure.
- **Stopping the daemon stops the agents it is running.** Their sessions are marked interrupted, and each opens an inbox item; approving it resumes the run. Closing the terminal window it runs in stops it too, and so does losing the ssh connection it was started over, unless it was started with `nohup`. A daemon that is killed or crashes takes its agents with it as well, and the next start marks their sessions.
- **The daemon keeps the computer from idle sleep while anything runs.** While a run, a check or a landing is going, it holds `/usr/bin/caffeinate -i -w PID` on a Mac (PID being its own), `systemd-inhibit --what=idle` on Linux with systemd, and asks Windows the same on Windows. It lets go a minute after the last one ends, and the hold also ends if the daemon is killed. Closing the lid, choosing Sleep or a low battery still sleeps the computer, and a run going then may fail when its agent's connection drops. `elam status` says whether it is held now. To let it sleep anyway, start the daemon with `--allow-sleep`.

## Linux: a systemd user unit

Save as `~/.config/systemd/user/elamness.service`. `%h` is your home directory. Change the `PATH` line to hold the directories `command -v claude codex` printed, and the allowed root to your own.

```ini
[Unit]
Description=Elamness daemon (coding agents on your own logins)

[Service]
Type=simple
ExecStart=%h/.local/bin/elam daemon --allow-root %h/code
# Must hold elam, claude and codex. Check with: command -v elam claude codex
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
# Only if you use --grant ssh and your ssh agent's socket is here:
# Environment=SSH_AUTH_SOCK=%t/ssh-agent.socket
Restart=on-failure
TimeoutStopSec=30

[Install]
WantedBy=default.target
```

Then:

```bash
systemctl --user daemon-reload
systemctl --user enable --now elamness
systemctl --user status elamness
journalctl --user -u elamness        # what the daemon printed
elam status
```

A user service stops when you log out, unless lingering is on for your user (`loginctl enable-linger`). To start it again after `elam stop`: `systemctl --user start elamness`. To remove it: `systemctl --user disable --now elamness`, then delete the file.

## macOS: a launchd agent

Save as `~/Library/LaunchAgents/elamness.daemon.plist`. launchd does not expand `~` or variables, so replace every `/Users/YOU` with your home directory, and change the `PATH` and the allowed root as above.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>elamness.daemon</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/YOU/.local/bin/elam</string>
    <string>daemon</string>
    <string>--allow-root</string>
    <string>/Users/YOU/code</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <!-- Must hold elam, claude and codex. Check with: command -v elam claude codex -->
    <key>PATH</key>
    <string>/Users/YOU/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key>
    <false/>
  </dict>
  <key>StandardOutPath</key>
  <string>/Users/YOU/Library/Logs/elamness.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/YOU/Library/Logs/elamness.log</string>
</dict>
</plist>
```

Then:

```bash
plutil -lint ~/Library/LaunchAgents/elamness.daemon.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/elamness.daemon.plist
launchctl print gui/$(id -u)/elamness.daemon | head
elam status
```

To start it again after `elam stop`: `launchctl kickstart gui/$(id -u)/elamness.daemon`. To remove it: `launchctl bootout gui/$(id -u)/elamness.daemon`, then delete the file.

Whether a launchd agent gets your ssh agent's `SSH_AUTH_SOCK` has not been checked. If `--grant ssh` does not reach your keys, run the daemon in a terminal instead.

## Windows: a scheduled task

In PowerShell, as yourself and not as an administrator. Change the allowed root to your own. The task starts when you log in, without a window, and has the `PATH` your account has.

```powershell
$elam = (Get-Command elam).Source
$action = New-ScheduledTaskAction -Execute $elam -Argument "daemon --allow-root `"$HOME\code`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0 -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName elamness -Action $action -Trigger $trigger -Settings $settings
Start-ScheduledTask -TaskName elamness
elam status
```

A console window may open with it; minimise it, and do not close it, since that ends the daemon at once, with the agents it is running, and so does `Stop-ScheduledTask -TaskName elamness`. To start it again after `elam stop`: `Start-ScheduledTask -TaskName elamness`. To remove it: `Unregister-ScheduledTask -TaskName elamness`.

## Checking it

`elam status` from any terminal should show the daemon, the allowed roots, and `claude` and `codex` as installed. If they show as not installed, the service's `PATH` is missing their directories. If `elam status` says the daemon is not running, read the service's log: the most common cause is another daemon already on port 7421.

If the disk that holds the state directory is full, Elamness can record nothing. It stops what runs and refuses to start anything new, and `elam status` and the web screen say why. Make room, and within half a minute the daemon carries on by itself: what was running is in the inbox as interrupted, and approving it resumes the run.
