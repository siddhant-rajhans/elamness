# Changelog

What changed, newest first. Elamness is early: the API and the event fields may still change from one version to the next, though logs written by older versions keep replaying.

## 0.1.5, 31 December 2026

- **Find out whether a skill helps, on your own work.** `elam trial run SKILL` takes tasks you gave an agent before, runs each again a few times with the skill and a few times without it, and lets each task's own check say which runs pass. Then it says whether the difference is one to rely on, or could well be luck. It says what that takes before anything is spent, asks again if the runs cost twice as much, leaves 20% of your plan alone and touches nothing in your project. On the web screen it is under Evals. [docs/skill-trials.md](docs/skill-trials.md) has an example, and says what the answer does and does not mean.
- `npm ci` works in a check started with `--check-network` when a package is not on your computer yet. It stopped, and npm said that files in its cache belong to root: its usual place for them is one that the sandbox keeps commands from writing to.
- **On Windows 11, Node, npm and uv work in a check that runs in a workspace.** They stopped there with "operation not permitted" or "Access is denied". They look at the folders above the one they are started in, and for a workspace those are in Elamness's state folder, which was closed as a whole. What is in it still cannot be read.
- **The real Claude Code has run through Elamness on Windows,** on Windows 11 and on Windows Server, with a stand-in in place of its model: its edits, refusals, one-time approvals and the benchmark of runs that go wrong. Nothing had to be changed for it. [docs/windows.md](docs/windows.md#claude-code) says what was tried. The same trials run every week with the newest Claude Code and Codex.
- After an update, while the daemon you started before it still runs, a command that is new to that daemon says so and what to do. It said only "Not Found".

## 0.1.4, 31 December 2026

- **The installer for Windows 11 is in the release,** for Intel and AMD processors and for ARM ones. It brings the app, a Python of its own and the sandbox for checks, and needs no administrator. It is not signed yet, so Windows warns before it runs; [docs/windows.md](docs/windows.md#install) has the steps.
- The app for Linux is in the release for ARM processors too, as a `.deb`.
- **The free demo shows its check on every system.** It left the check out on Windows, and where Linux keeps bubblewrap from starting, as Ubuntu 24.04 does. There the check runs without a sandbox now, and the demo says so: all it runs is what Elamness wrote. Checks in your own projects are refused there as before, unless you ask for them.
- Where bubblewrap is installed and cannot start, Elamness says what to do about it. On Ubuntu 24.04 that is [three commands](docs/quickstart.md#ubuntu-2404-and-containers).
- `elam land` says what to type when git has no name and email on this computer yet. It showed the start of git's own message, which broke off before the commands.
- A check stopped in the moment it starts no longer leaves running what its command had already started. On Python 3.11 and 3.12 Elamness also waited for that to end by itself.
- On Windows, **Install Git** says that Windows asks first when you are an administrator. It said Git would be installed for you alone. That is so only for an account that is not one; an administrator's Git is there for everyone on the computer.

## 0.1.3, 30 December 2026

The first public version. The versions below it were private; what they changed is kept here for the record.

- **`elam demo` shows the idea in one command,** with no agent, no account and nothing spent: a script plays the agent, its first try breaks a test and it says it is done, the check sends it back, and the second try comes to you. Ctrl-C deletes all of it. The free demo on the web screen does the same.
- A review of work that was sent back says what the check had found: "sent back 1 time: check failed (2 passed, 1 failed)".
- On a Mac, checks work in folders deep down. When a folder's path was longer than about 200 characters, the sandbox could not read its own rules, and every check there counted as failed.
- The package installs the command `elamness` too. It is `elam` by another name, for `uvx`.
- **Elamness has its own licence,** the [Elamness License 1.0](LICENSE), instead of the PolyForm Shield License. It is free for individuals, and for organizations with no more than 5 people, less than $1M in revenue and less than $1M raised. Larger ones need [a paid licence](docs/paid-licence.md) after a 30-day trial. Competing products, hosting Elamness for others and selling it need written permission, and the credit "Elamness by Siddhant Rajhans" stays. Code your agents write is yours. Versions up to 0.1.2 keep the licence they came with.
- **Contributions are welcome.** [CONTRIBUTING.md](CONTRIBUTING.md) says how an idea becomes a merged change, and [the contributor agreement](docs/contributor-agreement.md) what you agree to: you keep your copyright, and Elamness's owner may license your work with it. You sign with a line in [CONTRIBUTORS.md](CONTRIBUTORS.md).
- Elamness has a clearer mark, the same in the apps, the web screen and the installer for Windows.
- Insights and the apps' About box say who made Elamness, and the installer for Windows shows the licence before it installs.
- The installer for Windows is not in this release yet. The package runs there; see [docs/windows.md](docs/windows.md#install).

## 0.1.2, 30 December 2026

- **Codex runs on Windows.** Elamness refused it there, because Codex's documentation does not say what `codex exec` does without its Windows sandbox. Its source does, and a Windows 11 PC showed the same: it refuses every command and edit. Elamness now starts Codex in the sandbox Codex calls its default. That has to be set up once, as an administrator; until it is, a run is refused before it starts, with how to set it up. [docs/windows.md](docs/windows.md#codex) says what was tried: the real Codex, with a stand-in for its model.
- On Windows, what Codex makes in a workspace can be read by you and by Elamness, and its commands start in the workspace. They run as an account of Codex's, which the state folder's permissions shut out too far. The next start puts that right for new workspaces; in one made by an earlier version, do not start Codex.
- On Windows, a run no longer counts Windows' own services as its programs. That could happen for a moment, when Windows gave a program of the run a number that a service still named as its parent's: the run showed too much memory, and a decision from an app those services had opened could be refused as the agent's.
- Codex's commands are shown as they are, without the shell Codex hands them to (`/bin/zsh -lc '...'`). Those that only read are left off the review, as Claude Code's already were, and so are PowerShell's.
- A command that reads by its name, but was told to run another program or write a file, is listed in the review: `git -c diff.external=./x diff`, `PATH=./x ls`, `sort -uo names.txt names.txt`. It was left off, though the log had it.
- On Windows and Linux the web screen's hints name the key those keyboards have: `Ctrl+Enter` sends a note, `Ctrl+K` opens the commands. They said ⌘, the Mac's. Both ways of pressing it worked before and still do.
- On Windows the app's start page writes the state folder as `~\AppData\Local\elamness`, no longer with a slash of each kind.
- The desktop apps say whose work they hold: `THIRD-PARTY.txt` names every package in them, with the text of its licence, and **Licences** in the app's menu opens it. Elamness's own licence is in the app too.
- On Windows, `elam sandbox` and the first steps on the web screen say when a check can connect to programs on this computer after all, because a firewall program overrules Windows. Until now only the documentation did.
- After a decision the web screen says what was decided and on what: "Accepted: Fix the total". It named the item by its id: "inb_4f...: accept".
- **About Elamness** in the app's menu opens on Windows and Linux. It did nothing there.
- The installer for Windows has Elamness's own icon and picture, and says in plain words what it asks: that closing the window leaves the app open near the clock, and that your log and your work stay when you update or remove it.

## 0.1.1, 30 December 2026

- The copies of your folders that diffs are read from no longer pile up. A conversation's are deleted 30 days after nothing needs them any more: it has ended, you decided on it, and what you accepted in a workspace was landed. Its diffs can no longer be shown then; the log keeps every run, the names of the files it changed and what you decided. `elam copies ls` shows what is kept, `elam copies keep DAYS` changes the 30 days (`elam copies keep forever` turns it off), `elam copies rm` deletes some now, and Insights on the web screen has a card for all of it.
  **On the first start with this version** the daemon looks after one minute, and deletes the copies of conversations that were done more than 30 days ago. To keep them, run `elam copies keep forever` in that minute.
- **Agents no longer go on when the daemon is gone.** On macOS and Linux, closing the terminal window `elam daemon` ran in, killing the daemon or a crash of it left its agents at work: they went on changing files and using up your plan, with nobody watching and no budget to stop them. Closing the window now stops the daemon the way Ctrl-C does, and when it is killed or crashes its agents end with it.
- **A full disk no longer leaves an agent at work unseen.** When the log could not be written, an agent went on to its end with nothing recorded and no budget holding, a new run was refused with "the daemon hit an internal error", and a run could stay "running" until a restart. Now the agent is stopped, the screen and `elam status` say what is wrong, and once there is room again what was missed is settled by itself. A daemon that cannot use its state directory says so in one sentence, not with a Python traceback.
- **`elam stop` stops the daemon, however it was started.** Until now that took Ctrl-C in the window it ran in, and a daemon that the Mac app started, or that starts when you log in, has none. While an agent, a check or a landing is going, `elam stop` says so and changes nothing; `elam stop --now` interrupts them, and what was done so far waits in the inbox. **Stop Elamness** at the end of Insights, also in the command list, does the same. The app then says that Elamness is stopped, and starts it again when you ask.
- What a check wrote to its temporary folder no longer stays there for good when the daemon was killed during the check. The next start removes it.
- `elam` and the desktop app no longer send their token to whatever program listens on the usual port when no daemon of theirs runs, and say that it is not running instead of "missing or wrong token". The app also finds a daemon that was started again on another port.
- A command given in the moment the daemon starts no longer says that it is not running.
- Two conversations that take turns in one workspace can be landed in more cases: the workspace's last landing may be where any of a conversation's accepted reviews starts, not only its first.
- **What is wrong with the daemon can be read on the web screen.** A plan limit that is close, a daemon that does not answer and a log that cannot be written were written across the plan rings at the top. They have a line of their own below it now. A plan limit is said in plain words, there and in `elam status`, and no longer once its window has reset.
- A page left open across an update says that it is still the old one, and offers to reload.
- On a narrow window the cards in Insights no longer run over the edge.
- **The installer for Windows is in the release,** added later on 30 December: its trial passed from start to end on a Windows 11 PC. The program in it is this version's, unchanged since; only how it is packed was corrected.

## 0.1.0, 29 December 2026

The first release.

The first two stages of the build order in [docs/prd.md](docs/prd.md), and the first pieces of the third. [docs/milestone-0.md](docs/milestone-0.md), [docs/milestone-1.md](docs/milestone-1.md) and [docs/milestone-2.md](docs/milestone-2.md) say how each part was checked and what its limits are.

### Licence

- Elamness is under the [PolyForm Shield License 1.0.0](https://polyformproject.org/licenses/shield/1.0.0). You may use, change and share it for any purpose except providing a product that competes with it. It is source-available, not open source.
- A contribution needs a contributor agreement; see [CONTRIBUTING.md](CONTRIBUTING.md).

### Windows

- A native port. Its test suite passes on Windows with the mock agent; no real agent has run there yet. Codex runs are refused there for now. [docs/windows.md](docs/windows.md) says what differs.
- One installer for Windows brings the app, a Python of its own with Elamness in it and the sandbox; opening the app starts the daemon. CI builds and installs it, but its trial has not passed from start to end yet ([docs/windows.md](docs/windows.md#install)), so it is not in this release. It is not signed either.
- The web screen says what a first run still needs, on every system, and on Windows installs Git on a click, checked against a pinned hash. A program installed while the daemon runs is found without a restart.
- Checks run in a sandbox on Windows 11: the process container of Microsoft's MXC, built from source with `tools/build_mxc.py` so that it sends nothing. A check's command is a line for `cmd.exe` there. Where Windows does not have it, a check is refused unless you ask for no sandbox.
- The desktop app builds and runs on Windows and Linux, and the computer is kept from idle sleep there too.
- `python -m elamness` is the `elam` command.
- CI installs the built package on all three systems and uses it from outside the source tree, a killed daemon included.

### The web screen

- One room in place of a sidebar and pages: the decision in hand in the middle, and at the foot, always, a box to write the next task in (`/`), with the agent and the folder beside it. Two corners fold away: what happened, and what waits or works. What needs you and each plan's usage are at the top; Sessions, New run, Evals and Insights open as panels over the room, and Esc closes them. The layout follows the design of [Infinitary](https://github.com/infinitary-labs/infinitary-apps) (MIT); no code or drawing of it is used.
- **Try a free demo run**, on the first screen, needs no agent, no folder and no money. One click, and two seconds later there is a change to one line to look at, accept or send back, in a practice project made for it. Nothing of yours is touched, and that project is not offered as the folder of your next task.
- What waits for you says what it is about: the words you asked for the work in, the project and the workspace by its name, on the card, in the list and in `elam inbox`. Before, a card said "check passed; 2 changed files to review" and the workspace's id, so two of them could not be told apart without opening them.

### Judges, planners and reviews

- A judge or a planner is handed only the tools it uses: none for a judge on a result, and reading and searching files for a planner and a plan's judge. On Claude Code it can no longer reach the MCP servers you configured for yourself, start helper agents or workflows, or make a worktree; on Codex it starts no helper agents and does not search the web. It also costs less: what a Claude judge on Opus 5.6 is sent before a word of the work went from 46,950 characters to 7,062, and a planner from 49,156 to 15,800 ([bench/README.md](bench/README.md)).
- A judge goes through the task one requirement at a time before its verdict: met, not met, or cannot tell, each with what shows it. What is open leads the notes the worker gets and the review you see, a pass that says something is not met counts as no verdict, and the next judge goes through the same list again. In a task, each attempt's row says how much of it the judge found done.
- A judge reads all of what was asked. The log kept the first 4,000 characters of a prompt, and a judge was given those: with a long specification pasted in, it passed work without having seen what the rest of it asked for. The whole request is kept now, a judge is shown up to 60,000 characters of it, and where one is longer still the judge is told so.
- A run in a folder that is not in git comes back with its diff. Before, the review there said "no diff" and listed the edits the agent reported, and a file that a command changed was not seen at all. Elamness now compares the folder with a copy it keeps in its state directory, and writes nothing in the folder itself. Installed packages and caches are left out. Large files, and those that usually hold secrets, are only named. [docs/design.md](docs/design.md#a-folder-without-git) has the limits.
- A change that the diff does not show is named: a file over 2 MB, or the edit of a file that git ignores. A run that changed only such a file used to end with nothing to review.
- A review names a test that was there and now expects something else: "it edits existing tests" in its title, and "changes 1 assertion in tests/test_a.py" under it. Before, only a test that was deleted, skipped or thinned was named, so an agent that put its own wrong result into the test passed the check without a word. Found by [bench/faults.py](bench/faults.py). A test that is only moved, renamed or added is not named, and `--check-fixed tests` still stops such an edit outright.
- A run that ends by asking you something waits for your answer. Without a terminal an agent cannot ask and wait: it puts its question in the last message and stops. When it had changed nothing, Elamness said that nothing needed you. Now a `question` item opens with what it asked and all of its last message, and `elam answer ITEM ANSWER`, or Answer on the screen, carries on the same conversation. It is not counted as work sent back. When it changed files as well, its review shows the question.
- A judge or a planner no longer starts in Claude Code's plan mode when your settings name it: that mode told a judge to write a plan file instead of a verdict.

### Fixed

- Looking at what a run changed no longer runs a hook that the repository names.
- A new file that grew over 2 MB in a later run was shown as deleted. It is named as changed now, and one under a `--fixed` path is caught.
- [docs/quickstart.md](docs/quickstart.md) shows what the program prints today, and a test follows it: every step that needs no real agent is run with the page's own command and compared with the page.
- What an agent left running in a session of its own just before it exited could outlive the run. It is now known by a mark in its environment, and ended.
- With thousands of sessions, the scorecard held the daemon for seconds and every refresh of the web screen fetched the whole history. Both now stay quick: 10,000 sessions take 40 ms to score, and the screen asks for the newest 200 and those still going, with older ones on request.
- A run in a checkout that took more than a few seconds to read at its end stayed "running" for good. It now ends, and one whose checkout cannot be read fails and says why.

### Stage 1: core and agents

- Claude Code and the Codex CLI, driven through their own headless modes on the logins you already have. No API key, and no credential file is read.
- A built-in mock agent that spends nothing, for trying Elamness and for the tests.
- An append-only event log in SQLite, with current state rebuilt from it by replay.
- An inbox for refused tool calls, failed runs, changed files and interrupted runs.
- Approving a refused call adds the one exact rule shown and resumes the same conversation.
- Follow-ups, cancelling, and recovery after the daemon stops or is killed.
- Workspaces: a git worktree on its own branch per task.
- A local HTTP API on the loopback interface, guarded by a token, host and origin checks, with a server-sent event stream.
- The `elam` command, and the `elamnessd` daemon.
- A short allowlist of environment variables for agents, and checks that keep model names, allow rules and session ids from being read as flags.

### Stage 2: inbox and review

- Review: every run's folder is frozen before and after, so its diff is kept and readable later. `elam diff`, `elam accept` and `elam send-back`, with the commands that ran outside the diff listed beside it.
- The working folder: a worker in a workspace may edit inside it from the start; Claude Code's protected paths and Elamness's own files cannot be approved; `--grant ssh` and `--pass-env` pass named variables.
- Allow rules saved per folder: `elam approve --always` and `elam rules`.
- A judge on the result: `--judge HARNESS[:MODEL]` has a second agent pass the work or send it back, at most twice unless set.
- A judge loop on the plan: `--plan` has a planner write a plan with a done list and a second agent check it before any worker starts. `elam plan show` and `elam plan ls`.
- A web screen: `elam open`, with the token kept out of URLs and agent text shown as text only.
- Not yet built: a rule that lets Codex reach the network.

### Stage 3: tasks and checks, first piece

- A sandbox for the commands Elamness runs itself: bubblewrap on Linux, `sandbox-exec` on macOS. The command cannot read the state directory, writes only in its folder and a private scratch directory, cannot write `.git` or the other protected names, and has no network unless asked. With no usable sandbox the run is refused, unless an unsandboxed run is asked for by name.
- `elam sandbox` says which sandbox was found and what to install; `elam sandbox run -- CMD` runs a command in it. `elam status` names the sandbox the daemon found, from a new `sandbox` field in `GET /v1/health`.
- The list of protected names moved to `protected.py`, shared by the Claude adapter and the sandbox.
- CI installs bubblewrap and fails, instead of skipping, when the real sandbox tests cannot run.

### Stage 3: a check on one conversation

- `elam run --check CMD`: after each clean worker run the command runs in the folder, in the sandbox. Exit status 0 passes. A fail goes back to the same conversation with the end of the output, at most 3 times unless `--check-send-backs N`, and then the review item comes to you with the check's result leading its title. A pass is never an accept.
- `--check-timeout`, `--check-network`, `--check-unsandboxed`, `--fixed PATH` (paths the agent must leave as they were), and `--at-least` and `--at-most` for a number the check prints.
- With `--judge` too, the order is worker, check, judge, person; a judge's send-back is followed by the check again.
- The first run is told about the check before the person's task, and a send-back says the check runs again; the stored prompt stays the person's. A run with refused calls is checked too: a pass goes on with the calls listed on the review item, and anything else opens the permission item with the check's result on it.
- `elam accept ITEM` prints "ITEM: accepted".
- New events `check.started` and `check.finished`; `session.created` carries `check`. The API takes `check` on `POST /v1/sessions` and on a plan, and the conversation route and a session's read include the checks. `elam cancel` on a worker session stops its running check.
- `elam run`, `show`, `log`, `inbox` and the web screen show checks, their output as text only.
- The one shell in the source is the check's own command, given to `/bin/sh -c` inside the sandbox; `AGENTS.md` and `CONTRIBUTING.md` say so, and `tests/test_rules.py` keeps it to that one place.
- Denying or dismissing a refused call now opens the review item for what that run had already changed. Before, those files waited for nobody.

### Stage 3: the scorecard

- `elam score [-C DIR] [--all] [--since DAYS]`: per folder, each agent and model with its conversations and runs, how many you accepted and how many of those the first time, how often you sent work back, how its checks went (passed on the first check, later, or not), refused calls, cost at API prices as the agent reported it, and time. Each judge with its verdicts and how often you agreed with the ones put before you. What planners and plan judges cost, in one line.
- Counts, never percentages: "3 of 4", and "-" where there is nothing to count. A conversation still going, or with an open item, is shown as open.
- Read from the event log: nothing new is stored and no event was added, so a log written before this gives a scorecard too.
- `GET /v1/scorecard` with `cwd`, `all` and `since`, and a Scorecard tab on the web screen.

### Stage 3: several attempts at one task

- `elam task run --try HARNESS[:MODEL] --try ... [-C REPO] PROMPT`: one prompt given to several agents at once, each an ordinary worker conversation in a workspace of its own, all made from the repository's HEAD, which is recorded on the task. Every attempt gets the same check, judge, allow rules and grants. Uncommitted changes are in no attempt, and `elam task run` says so first.
- No queue: a task needs a free session for every attempt and one more for a judge, at least 2 attempts and at most one fewer than the session cap. Anything that would refuse a start is checked before any workspace is made.
- When no attempt is still working, one inbox item of kind `task` compares them: state, check, verdict, send-backs, files and lines, refused calls, cost, time, the open item, the workspace and the session. An attempt waiting on you counts as settled. Sending one back settles the task again, with a new item.
- `elam task accept TASK N` accepts attempt N's review as `elam accept` would and resolves the other attempts' open items with a new decision, `passed_over`. `elam task cancel TASK` stops the attempts and chooses none. Nothing is deleted, merged, committed or pushed. `elam task ls` and `elam task show TASK`.
- `elam accept` on one attempt's review says the task stays open, and how to close it.
- The scorecard counts a conversation passed over as not accepted, and never as sent back.
- New events `task.created`, `task.attempt_started`, `task.settled` and `task.closed`; `session.created` carries `task_id` and `attempt`. API routes under `/v1/tasks`. The web screen shows the task item with an accept button per attempt waiting for review, and a task's page.

### Stage 3: landing accepted work, the merge queue

- `elam land SESSION|TASK [--onto BRANCH] [--no-check] [-m MESSAGE] [-d]`: the work a person accepted in a workspace goes onto a local branch of their own repository as one commit whose tree is exactly the accepted tree, after the conversation's check passed on the result. A task id lands the attempt chosen through the task. It says what it lands and where first, follows the landing, and ends with the branch's tip before and after, or why it did not land and what to do next. Exit status 0 when it landed or there was nothing to land.
- It lands what was accepted, never the workspace's folder as it is now, and it works after the workspace was removed. A second landing from one workspace builds on the first. Everything between the commit it builds on and the accepted tree must have been in that conversation's accepted reviews, or the landing is refused with the paths.
- When the branch moved on, the result is a merge made without a checkout (git 2.38 or newer); a conflict ends with the paths. The check runs on the merged result in a checkout of its own under the state directory, sharing the limit of two checks at a time, unless no merge was needed and the last check passed on this very tree, or `--no-check` was given.
- The branch moves only to the result, only when its tip is still the one read at the start: by git's own fast-forward in the checkout where it is checked out (your uncommitted changes in the way stop it, and the rest stay), or by `update-ref` with the old tip when it is checked out nowhere. No hook of the repository runs, nothing is stashed, reset or pushed, and every git command comes from one fixed list.
- One landing at a time per repository, in the order asked; landings of other repositories do not wait. `elam landings [LANDING] [-a]` lists and shows them, and `elam cancel LANDING` takes one out of the queue or stops it. A stop ends queued and running landings as `interrupted`; one that moved the branch is recorded as landed, also after a stop between the move and its record.
- The commit's subject is your `-m`, else the first line of what you asked for since the conversation's last landing. The answer to `elam land` names files the check left in the accepted tree, since they land with it.
- A landing that did not land opens one inbox item of kind `landing`, which can only be dismissed, and is closed when the conversation is landed again. It is never counted by a task or the scorecard.
- New events `landing.requested`, `landing.started`, `landing.prepared` and `landing.finished`; API routes `POST /v1/landings`, `GET /v1/landings`, `GET /v1/landings/{id}` and `POST /v1/landings/{id}/cancel`; a session's read and its conversation include its latest landing. `elam show` and the web screen show a conversation's latest landing in one line.

### Stage 3: Today, usage and a desktop app

- `GET /v1/limits`: how much of each agent plan's usage is used, from what this machine already has. Codex's reading comes from its own session log, Claude's from the newest Claude run through Elamness; each says when it was taken, and nothing is fetched.
- The web screen opens on Today: what needs you first, then what is running and what ran earlier today. Each run is a lane of its sessions, judges included, with an amber dot where it waits for you and its outcome in words (the check, the judge, your decision).
- A strip along the bottom of every view: what needs you, running runs as lanes, and each plan window as a ring that fills with use.
- The New run form can set a check, and a review whose judge asked for changes can go back to the worker with the judge's notes in one click.
- A new look for the web screen in light and dark, a count of what needs you in the rail, and number keys 1 to 4 to switch views.
- `desktop/`: a Tauri 2 app around the web screen. It finds or starts the daemon, counts what needs you in the menu bar and on the Dock icon, tells you when a new item arrives, and talks only to 127.0.0.1 with an incognito web view.

### Stage 3: how a session is connected, and what each model call used

- Each session records how it is connected: the agent program and its version, and whether it runs on your own sign-in or on an API key, as the agent itself says. Claude Code says so on the first line of its stream; for Codex the same status commands `elam status` uses are asked, for a few seconds at most, when a run starts. A billing the agent does not report is shown as not reported, never as a subscription.
- Claude Code is started with `--include-partial-messages`, so each model call's final token counts are seen. New event `session.usage`, one per model call: the model, input, output, cache read and cache write tokens (five-minute and one-hour), and whether the output count is final. `session.finished` gains `cost_estimate_usd` and `provider`; `cost_usd` is still what the agent reports.
- Elamness estimates each call's cost itself, from Anthropic's list prices of 2026-11-03 in `pricing.py`. A call it cannot price exactly (another model, fast mode, a long Haiku 5.5 prompt, a count that was never final) has no estimate, and then neither has the session. An estimate is always shown as one, with the date of its prices.
- `elam show` gains `connected:`, `calls:` and `estimate:` lines; `elam calls SESSION` lists the calls, their totals and what the agent reported; `elam run` says how the session is connected and, on an API key only, prints a line per call. API route `GET /v1/sessions/{id}/calls`; a session's read gains `harness_version`, `billing`, `billing_source`, `provider`, `calls`, `calls_not_final`, `calls_unpriced`, `tokens`, `cost_estimate_usd` and `prices_as_of`.
- On a session that continues an earlier one, the agent's cost covers the whole conversation so far while the calls are that run's alone: the figure is labelled so and not compared with the run's estimate.
- Only a subscription sign-in could be recorded from the real Claude Code. The API-key path was built and tested against the mock agent. Codex reports usage once per run, with no model and no per-call counts, so a Codex session has no calls and no estimate.

### Fixed: a conversation's cost counted its earlier runs again

- After a resume (`elam continue`, a send-back, an approval) Claude Code reports the cost of the whole conversation so far. The scorecard and `elam task` added that figure up per session, so a conversation counted its earlier runs again for every follow-up.
- `session.finished` gains `cost_covers` (`run` or `conversation`) and `cost_run_usd`, what that run alone cost: the reported total less its parent's, when the agent resumed the parent's own session. `cost_usd` is still what the agent reported. A log written before this replays to the corrected sums: a `claude` session whose parent has the same agent session id is taken to cover the conversation.
- The scorecard and the task rows add up each run's own cost. A run whose cost cannot be worked out has none, never a negative or zero one, and the sums say so (`N of M runs`).
- `elam show`, `elam calls`, the calls route and the finished line of `elam run` say what each figure covers: this run, or the conversation so far. The estimate is compared with this run's own reported cost.

### Stage 3: costs per query, Evals and Insights

- Costs per query and per run on Today, and benchmark costs read from a run's `records.jsonl` in the window. A continued Claude run counts only its own spend (see `cost_run_usd` below).
- The scorecard counts every attempt a task scheduled, so one that never started is on its agent's row, and says of a check that never passed whether the work failed it, it gave no result, or it still runs.
- Head to head: for each pair of agents given the same task, how often both solved it, one only, or neither. Which attempt you kept is counted apart, only where both solved it. `elam score` prints both tables.
- The web screen's Scorecard tab is now Evals: each agent's accepted share, first-time passes and cost and time per accepted change, then tasks, pairs and a grid of every task.
- Insights (`GET /v1/insights` and a tab, key 5): how long work waited on you next to how long agents ran, the calls you keep approving with a button that saves the rule, the checks that fail, spend by agent and role, refused calls and failed runs.

### Merged: one cost for each run

- The costs per query from the Mac app and the cost per run from pull request 19 are one figure now. `cost_usd` is what the agent reported; `cost_run_usd` is what that run alone cost.
- `cost_run_usd` is Claude Code's own figure for the run when its stream gives one (`query_cost_usd`, from `model_usage_since_last_result`). Otherwise it is the reported total, less the parent's when the agent resumed the parent's own session and reports the whole conversation so far: Claude Code does from 2.1.277, and a version that is not known counts as a current one.
- Today, Evals, Insights, the scorecard and the task rows all add up `cost_run_usd`, so a follow-up never counts the runs before it again. A log written by either line replays to the same figures.

### Stage 3: watching a run

Ideas from [Infinitary](https://github.com/infinitary-labs/infinitary-apps) (MIT), rebuilt for Elamness; no code was copied.

- Repeated calls: a run that makes the same call with the same input and gets the same result is flagged on Today, on its page and under `elam run`, after 3 identical failures or 10 identical successes. Each call is counted on its own, so other calls in between do not hide a loop. Nothing is stopped and no item opens: cancel the run if it is stuck. `session.tool_call` and `session.tool_result` carry `call_digest` and `result_digest`, a fingerprint of the whole input and result before they are shortened for the log; an older log is counted from what it stored. A Claude Bash call counts by its command, not the description Claude writes for it each time.
- A running lane on Today says what the agent is waiting on ("Running Bash for 4m") once a call has been open a minute, and "No output for 6m" once it has said nothing for five minutes, updated every 30 seconds in place. These are facts to read; nothing stops a quiet run.
- A judge from the second round on is also given what changed since its last notes, beside the whole diff, or told that nothing did. Each judge is a fresh session, so this is how it sees what the worker did about its notes. That diff is cut at 40,000 characters.
- The New run form says, for the folder you choose, how each agent's closed work there ended ("Claude (opus) 3 of 4 accepted"), from the scorecard, and names the one with the most accepted work when it leads with at least 2. It never chooses the agent for you.
- Plan usage: each window in `GET /v1/limits` carries its length and its pace, read from the reading alone: on pace, ahead of pace with when it would be used up at that rate, or used up. A ring whose window reset after the reading says "reset" instead of showing the old percent, a ring ahead of pace is amber before 75%, and an agent with two windows used up says when the later one resets. `elam status` prints the same in a `usage` line per agent.
- On a Mac the daemon keeps the computer from idle sleep while a run, a check or a landing is going, with `caffeinate -i -w` on its own process, and lets go a minute after the last one ends. Closing the lid still sleeps it. `--allow-sleep` turns it off; `elam status` and `GET /v1/health` (`awake`) say whether it is held.

### Stage 3: provider failures

From [Infinitary](https://github.com/infinitary-labs/infinitary-apps) (MIT): its notes on what Claude Code's typed failure fields and Codex's error codes mean. Rebuilt for Elamness; no code was copied.

- A run its provider stopped is told apart from one the agent failed: signed out, not signed in, sign-in refused, out of credits, plan limit reached, provider unavailable, or model not served. Each is read from the agent's own typed fields, never from its words: what those fields do not say stays an ordinary failure. `session.finished` carries `failure` (class, code, status, resets_at). A full context is named too, and stays the agent's.
- Codex's stream gives a failure only as words, so its typed code is read from the thread's own session log once the process has ended. Checked against a real run of Codex 0.171.0 with no sign-in (`http_connection_failed` with status 401), and Claude Code 2.1.311 with none (`authentication_failed` with no status).
- The run's item says what stopped it and what to do, and Retry now (`elam approve`) carries on its conversation as a `retried` run. Elamness retries it by itself a minute after a used-up allowance resets, after 5, 15 and then 45 minutes when the provider did not answer, and otherwise once another run on the same harness works; after three retries in a row it waits for you. The time is kept in the log, so a retry waits out a restart or a sleeping Mac.
- It never uses up an attempt: Evals counts such a conversation and attempt apart, as Stopped, and leaves them out of the accepted share and of Solved. A task waiting for a retry at a set time does not settle until the retry has run, though you may choose another attempt meanwhile, which passes the held one over. Insights groups failed runs by what stopped them.
- Not yet: a judge or planner its provider stopped gives no verdict and is not retried; its no-verdict reason now says what stopped it, and the attempt is counted as Stopped.

### Stage 3: what the screen says about a stopped run

Ideas from [Infinitary](https://github.com/infinitary-labs/infinitary-apps)'s design notes (MIT): lead with the answer, fold long supporting text, one mark per state, and the exact time behind a short age. No code, assets or words were reused.

- The card of a run its provider stopped leads with what to do, then when Elamness tries again, with a countdown for a timed retry. What the agent said follows as one line, or folded under "What codex said" when it is longer, such as a provider's whole error. Its chip says stopped, not failed.
- Sessions marks each run's state with a dot, says stopped for a run its provider stopped, and shows a retry, an approval, a resume or a send-back by why it ran and its conversation's first prompt, not the words Elamness sent the agent.
- The status strip says Signed out, Not signed in, Sign-in refused or Out of credits beside that agent's plan usage while such a run waits, where it said No reading yet.
- A session's page says "stopped by the provider: signed out" for such a run, and every age on Today and in Sessions shows its exact local time when you point at it.
- Today counts a timed retry down in place every 30 seconds, and keeps it and a running lane's facts current while a note is being typed or a diff is open.

### Stage 3: Today from the keyboard

- With more than one item waiting, Today lists them in a queue beside the item in hand, so every item fits in one look. J and K move through the queue, O opens the item's session, plan or task, and 1 to 5 still switch views.
- Each decision answers to one key, printed on the item in hand's button: A approve, Shift+A approve for the folder, R retry, D deny, X dismiss, B send back (it opens the note when there is none), Shift+B send back with the judge's notes, and V the diff.
- A decision waits five seconds before it reaches the daemon, which cannot take one back: Z or Undo cancels it, and a page closed meanwhile still sends it. After a decision the next item comes to hand and the page stays where it is; the word that it went links the continued session, the plan or the task, and Shift+O opens it, also once the word has gone.
- In a note, Command-Enter sends it back and Escape returns to the queue. A note typed on Today survives a redraw, moving away and Undo.
- Command-K (Ctrl+K), or ? outside a field, opens a command list: the item in hand's decisions with their keys, where the last five decisions led, the other waiting items, and the views. Typing narrows it by every word typed.

### Stage 3: a calmer screen

- Paper for the work and a quiet grey shelf for the sidebar, in place of the indigo rail. Colour is kept for states: the logo's blue marks the item in hand and where the keyboard is, amber is waiting for you, green passed and red failed. A run that is working is said in words, with no colour and no pulse.
- Three voices: the interface in the system sans; what an agent wrote (a plan, its task, a judge's notes, its messages) in the system serif, set as quoted text; and commands, paths, ids and diffs in mono.
- A run's lane is one neutral tone. A judge's or planner's part is hollow, a run its provider stopped is hollow amber, and only a failure is red.
- What just happened shows over the foot of the page, so the page never moves when it shows, and goes a few seconds after it is left alone: it waits while the pointer or the keyboard is on it, or the window is behind another. An error stays until you change view.
- In a window under 1080 pixels the item in hand sits above the queue, so the decision stays in view; under 900 pixels the status strip keeps to one line.
- Another view starts at its top; a redraw of the same one keeps its place.
- The desktop app's start page takes the same colours.
- Counts the screen writes itself read "1 file" and "3 files", not "file(s)", and its middle dots are commas or colons.
- Every text colour meets WCAG AA (4.5:1) in light and dark, measured, and the state marks meet 3:1. A mark always sits beside the word for its state.
- The rules taken from Infinitary's design notes (MIT) for the stopped-run screen still hold: the answer first, one mark per state. Its look was not taken.

### Stage 3: Today as a stage

- The item in hand is one raised card in the middle of Today, and each other waiting item is a sliver behind it, two at most. A pager over it says where it is ("2 / 5"), with the way to the cards before and after; J and K page through them.
- L, or the Stack and List switch, shows the others as the queue beside the card instead, and back. The choice lasts as long as the tab.
- A card comes in the way it moved: the next one from below, going back from above, up off the stack after a decision, and rising onto an empty stage. A redraw does not move, and none of it runs under reduced motion.
- On the stack the card in hand takes the keyboard; in the list its queue row does. The head says how many decisions are about to be sent.
- Under the stage, the keys that work there, as keycaps. With nothing waiting, Today is one quiet line in an empty room, with the ways to a new run and to Sessions.
- A blue-black room in dark mode and a pale grey one in light, where the shelf and the stage share one tone and the work sits on cards above it.
- Ids, times, counts and costs read in mono, and keycaps too.
- A review card says at a glance, under its title: the lines changed and in how many files, the check, the judge, how often it went back, what ran outside the diff and calls refused. Each fact is words; a state also gets a mark beside them. On Today the rest stays folded under it.
- A review whose change edits agent instructions (CLAUDE.md, AGENTS.md, GEMINI.md, .cursorrules and the like at any depth, or anything under .claude, .codex, .cursor, .agents or .gemini) says so in its title, its first line and its facts, since accepting it changes what every later agent in the folder is told. From Infinitary's design notes (MIT).
- A review whose change weakens the tests that were there says so in its title, first line and facts: a deleted test file, a test marked to skip or expected to fail, a test taken out, or assertions removed, for pytest and unittest, Jest, Vitest, Mocha, Go, Rust, JUnit and Playwright. Such edits can turn a failing check green without fixing anything; they stay allowed, but a person sees them before accepting. New tests are never counted against a change. From Infinitary's rule that old tests belong to the person (MIT).
- The judge is told the same, in a section of its own read from the diff, which outranks the worker's account, and asked to say whether each deleted, skipped or thinned test is justified.
- Item titles, the lines `elam` prints and the daemon's messages count the same way: "1 tool call", "2 changed files to review", "a protected path appeared", "attempt 2 of tsk_1 is still working". Items already in a log are read back the same way: a title such as "1 changed file(s) to review", a judge's or a landing's reason, and the protected paths line of a detail. A check's output and an agent's calls quoted in a detail stay exactly as they were.
- The stage, the card stack, the pager and the stack-or-list switch are ideas from Infinitary's design notes (MIT), drawn in Elamness's own colours and code; no code or asset was copied.

### A greyed-out View diff says why

- On a session's page, the View diff button is off while the run goes on, and now says beside it that the diff can be read once the run ends. From Infinitary's rule that a control that cannot act shows its reason (MIT).

### While the daemon does not answer, nothing is decided

- When the daemon stops answering (it is restarting, or it stopped), the status line says since when, and a decision is refused at once with that reason instead of being held for 5 seconds and failing. Nothing waits to be sent later, and what was typed for it stays on the page. A decision already held when the daemon went away says the same when it cannot be sent. Once the daemon answers again, a line says decisions are on. From Infinitary's design notes (MIT).

### ⌘Enter starts a run

- In the New run form, Enter still adds a line, so a prompt with code in it is never sent half written, and now ⌘Enter (Ctrl+Enter) starts the run, once however long it is held, and never while an input method is composing; the form says so under the prompt. A note in a review card ignores Enter while composing too. From Infinitary's design notes (MIT), which keep one rule for every Enter.

### A session's events follow the newest line only while the reader is there

- The session page's events now scroll in a box of their own instead of growing the page, so the diff and the conversation stay within reach. The box follows the newest line only while the reader is at its bottom: scrolled up to read earlier output, nothing moves, and a button counts the lines that came in ("2 new lines below") and takes the reader down when pressed. The box can take keyboard focus, so it scrolls from the keyboard too. From Infinitary's design notes (MIT).

### A round that changed nothing is not sent back again

- When the agent answers the check's send-back, or the judge's, without changing a single file, the same check would fail the same way and the judge would read the same diff, so another send-back only spends a round. Such a round now goes to the person, and the review says "not sent back again: the agent changed no file after the last send-back". After a person's own send-back the check's or the judge's next send-back still goes, since the agent has not seen that output or those notes since. From Infinitary's design notes (MIT).

### Attempts and judges keep no shared notes

- Claude Code's auto memory is one pool for every worktree of a repository, so two attempts of a task side by side read and extended each other's notes, and a judge could read what the worker it judges had noted. Task attempts and judges now run with `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, so each attempt is its own work and each verdict the judge's own. Ordinary runs keep the person's setup as before. No Claude run names its terminal any more (`CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1`), which cost a model call of its own. Both variables were checked in Claude Code 2.1.352. From Infinitary's design notes (MIT).

### A budget for a folder, and each model call on the session page

- Asked by Sid on 2026-11-23. `elam budget set USD -C DIR` (or the session page) sets how much the runs in a folder may spend, counted from when it is set, on every run not on a sign-in. A run does not start once the budget is used up, and a run whose model call uses it up is stopped and put to you as a `budget` item: raise the budget, then resume. `elam budget ls` shows what each budget has counted; `elam budget rm` removes one. It counts Elamness's own estimate of each call, so a call it cannot price (a model on neither price list, such as the reviewer Codex runs on its approvals) is shown as not counted.
- The session page shows how the run is connected (the agent, its version, a sign-in or an API key), its folder's budget with a way to set, change or remove it, and each model call with its tokens and estimate, as `elam calls` does.
- The inbox hint for a `quiet` item said `elam approve`, which a quiet item refuses; it now says `elam deny` to stop the run or `dismiss` to keep waiting.

### A read-only run may not use PowerShell either

- A judge and any other read-only Claude run is denied Claude Code's PowerShell tool as well as Bash, where that tool is turned on; Claude Code 2.1.352 does not offer it on a Mac. Found while porting Elamness to Windows.

### Each Codex call is priced, so a budget counts Codex runs

- Codex's stream gives token counts only for the whole turn, with no model. Elamness now reads each model call from Codex's own session log while the run goes on: the run's thread, the helper agents it starts, and the reviewer that checks its approvals. So a Codex run has calls and an estimate as a Claude run does, on the session page, in `elam calls` and in a folder's budget. A resumed thread's earlier calls are not counted again, and a call whose record names no model takes the model its thread was set to. The turn's finish waits until the process has ended and the last call is in.
- `pricing.py` has OpenAI's list prices for the models Codex runs, checked on 2026-12-23: the standard tier, cached input, the 30-minute cache write, and the long-prompt price for a request with over 272,000 tokens in. A call on another service tier (priority, flex, fast) has no estimate, for Claude as well. Claude Opus 5.6, Sonnet 5.6 and Opus 4.5 were added to Anthropic's list.
- On a run's page, a Codex query's cost is that estimate, so token rates are typed in only for a model on neither list. `elam calls` on an older session shows the price date its calls were estimated at.
- `tests/test_standin_agents.py` (opt-in, `ELAMNESS_STANDIN_AGENTS=1`) runs the real `claude` and `codex` on an API key against a local stand-in for the model APIs, set up in a scratch settings folder, so a budget meets a real agent's calls without spending anything: Claude's estimate matches what Claude Code reports, the next call is stopped by the budget, and a resumed Codex thread counts each call once. `tests/standin_api.py` is the stand-in.

### The worker and the judge side by side

- Asked by Sid on 2026-11-23. The page of any session in a judged conversation, worker or judge, opens with a table of its runs: each worker run on the left with why it ran (the first run, sent back by the judge or the check, your follow-up), what it changed and its check with the test counts, and on the right the judge that read it with its verdict and notes, or why there is none yet ("waits for the check", "not asked: the check did not pass", "judging now"). Whichever is working shows its newest line as it arrives. The header also names the task and attempt a session belongs to.

### A check where no test passed is not a pass, and counts are shown

- Exit status 0 used to be a pass whatever the output said. Now the test summaries in a check's output are read (pytest, unittest, node's test runner, jest, vitest, mocha, rspec, cargo and go), and a run whose summary reports a failure is a fail, which catches a command piped through `tail` that exits 0 over failing tests. A run where no test passed, because none ran or every one was skipped, is the new result `empty`: it goes back to the worker like a fail, told that a check in which no test passes is not a pass. An output with no summary Elamness knows is read by its exit status as before, and a check with bounds by its number alone.
- The counts ("12 passed, 1 skipped") are shown with the check's result in the review's facts, the item's detail, the session page and `elam` output, and the judge is told them with the pass.
- Each runner's summary line was checked against what it printed here, except jest, vitest, mocha and rspec, read from their documented formats.
- From Infinitary's design notes (MIT), which never show an empty or all-skipped check as green; the code is Elamness's own.

### A failing check is run again on the untouched base

- When a check in the sandbox with no network fails, times out or gives no number in a workspace, Elamness runs it once more on a clean copy of the folder as it was before the conversation's first run, written from the repository's objects without touching the repository, its index or its hooks. One run serves every round and every attempt of a task made from the same commit, and the copy is removed when it ends. What it found is evidence, never a decision, since a check is often the task's own goal and red before the work by design. If it passed there, the worker is told its change broke it, and the item says the check fails "though it passed before this conversation". If it failed there too, the worker is told to leave a failure outside what it was asked to do and say so, and the item says "as it did before this conversation". The screen shows the base result and its output beside the run's.
- The copy has none of the files git ignores. When the run's folder has some the copy lacked even after its own check ran (a virtual environment the agent installed, say), the comparison is not called alike: the worker is told nothing about it and the item names what the copy lacked. Linking those files in was ruled out, since an editable install among them would test the run's code instead of the base. A check with no sandbox or with the network is never run the extra time, since it could do twice what was asked once.
- From Infinitary's design notes (MIT), which compare a failing check with the base branch before an agent spends a rerun on it; the code is Elamness's own.

### A run says how much memory it held

- `elam show` and the session page give each finished run's peak memory, "about 1.5 GB": the most its programs held together at any of the looks Elamness already takes every 2 seconds. It is an estimate, since memory the programs share is counted for each and a peak between two looks is missed. A run too short to be looked at says nothing, never zero. It is only a report: nothing is limited or refused by it.
- From Infinitary's design notes (MIT), which report a run's measured peak; the code is Elamness's own.

### An agent is told why its last run was cut

- After a cancel, a budget stop, a daemon stop or a provider failure, the agent's own transcript says only that it was interrupted, which it reads as the person's doing, and it could redo a half-finished step. The next message now opens with a line of Elamness's own: what cut the run, whether the person did it, and to check what already took effect before repeating a step. Resuming an interrupted run and the automatic retry say the same. The stored prompt stays the person's own words.
- From Infinitary's design notes (MIT), which name the cut in the next message; the code is Elamness's own.

### A judge looks for tests that cannot fail

- A judge was told only to decide whether the work did the task. It is now also told what to send back: a new or edited test that could never fail (no assertion, an expected value worked out by the code under test, a check of what a stand-in was told to return), code the task does not need, a second copy of something already there, and a patch over a symptom. The project's own rules win where they differ.
- Each `judge.verdict` carries `wording`, a digest of the fixed words that judge was given, so a change in how often a judge passes work can be told from a change in these words.
- From Infinitary's design notes (MIT), which make such tests findings and keep a digest with each verdict; the code is Elamness's own.

### Removing a workspace keeps its work

- `elam ws rm --force` deleted the only copy of what an agent had written but not committed. That work is now saved first as one commit on `refs/elamness/kept/WORKSPACE` in your repository, on no branch, and the command prints the ref. A commit on no branch is kept the same way, with or without `--force`. Files git ignores are not kept. When the copy cannot be made, or the folder holds a git repository of its own with work in it, a changed submodule included, nothing is removed and the message says why.
- From Infinitary's design notes (MIT), which save unlanded work on a hidden ref before a working copy goes; the code is Elamness's own.

### Fixed: gaps found in a review of the entries below

- A program an agent started could still decide in four ways, each tried on a live daemon: a command its shell left in the background, a request whose sender left before it could be looked up, one sent as the connection was reset, and a program that outlived its run by ignoring the first end signal. All are refused now, the second and third with `asker_gone`. A decision the screen sends as its app quits can be refused that way while something runs; its item then stays open.
- Cancelling a check left running what the check had started in a session of its own. It ends with the check now. A daemon that stops also waits until what its runs left behind has ended.
- The note on weakened tests could be missed: a line holding U+2028 or a form feed passed for a diff header, a file name with an accent or a quote was not read, and a long test diff was cut without a word. The first two are read right, and a cut is said.
- An edit to `claude.md` or `.Claude/` is named as agent instructions, since a Mac's usual disk opens it as `CLAUDE.md`.
- A held arrow key, Page Down or Space scrolls the page again; the rule that a held key acts once had stopped it.

### A run gone quiet is put to you, never stopped by itself

- A run that has said nothing for 15 minutes, while its programs did no work for 5 (no program started or ended, and together they used under 2 seconds of CPU), opens one `quiet` item: "claude has said nothing for 15 minutes, and its programs are doing no work", with the call it waits on. Stop the run (`elam deny`, D on the screen) or keep waiting (`elam dismiss`, X), and it asks again only after another 15 quiet minutes. The item closes by itself when the agent says anything or the run ends. A long build or test run is quiet but busy, so it is never asked about; nor is anything where the process table cannot be read. Measured on macOS: a Claude Code process whose model request never answered used about 0.1 seconds of CPU a minute.
- From Infinitary's design notes (MIT), which watch for runs that stall; the code is Elamness's own.

### A call approved once goes through once

- A rule names an MCP tool or a web search whole, and a web fetch by its domain, so approving one send, search or fetch let the agent make any such call, with any input, for the rest of the conversation. Approving such a call now lets that exact call through once, in the run that carries on: a hook Elamness adds to that run's settings matches the call by a digest of its tool and its whole input, and lets the first match through. Any other call, and the same call made again, is refused as before; the repeat's item says it was approved once already, and approving it again lets it through once more. A deny rule still wins over the hook. The hook is started without a shell, so it works the same on Windows with and without Git Bash; when your settings turn hooks off, the item says that this is why the call was refused again.
- Approving for the folder (`--always`, or Approve for this folder) still allows the tool for the rest of the conversation and saves its rule. Shell commands, edits and reads keep their exact rules, which already name only the call.
- A retry, a resume or a later follow-up is not given the call again: if the agent makes it there, it is asked about again. So for MCP tools and web calls there is no approval for the whole conversation any more: a new query, URL or message waits for the person, unless the tool is approved for the folder.
- The inbox, `elam approve` and the web screen say which approval this is: "approving lets this exact call through once; approving for the folder, every call of mcp__gmail__send".
- Checked with the real `claude` 2.1.352 against a local stand-in for the API and a stdio MCP server: approved once, the agent's two identical sends reached the server once, and approving the refused repeat let it through once more; approved always, both went through. A web fetch and a web search approved once went through as well, so the input the hook sees is the one the refusal named.
- From Infinitary's design notes (MIT), which key a one-time approval to a hash of the exact call; the code is Elamness's own.

### Every Claude run starts in the default permission mode, or a stricter one

- Claude Code took its permission mode from the person's settings or the folder's own `.claude/settings.json`, so acceptEdits let edits through unasked and a bypass in the person's settings let every call through, past the inbox. Every run Elamness starts now passes `--permission-mode default`, the way a Codex run starts in the sandbox Elamness chose for it; a call no rule allows is refused and reaches the inbox. To let edits in a folder through, approve one for the folder and the rule is saved. Checked on Claude Code 2.1.352 with an empty config folder and no requests sent: without the flag a bypass in the person's settings and acceptEdits in the folder's were each honoured, and with it both runs reported the default mode.
- A stricter mode the person's or the folder's settings name, plan or dontAsk, is kept rather than loosened to default, since no run may get more than the person configured. Elamness reads it where Claude Code 2.1.352 does: the run folder's `.claude/settings.local.json`, then its `.claude/settings.json`, then the person's own `settings.json`, the first that names a mode. Checked with the real `claude` against a local stand-in for the API: a folder set to plan ran in plan, and one set to acceptEdits ran in default.
- The mode each run started in is still shown, and if a run reports a mode other than default, plan or dontAsk, it says what it may let through, in `elam log`, `elam show` and on the session page: acceptEdits "accepts edits in its folder without asking", and any other mode "may let calls through without asking, so they skip the inbox".
- From Infinitary's design notes (MIT), which check the mode a client started in; the code is Elamness's own.

### What a run or a check starts ends with it

- Claude Code starts each command's shell as the leader of a process group of its own, so the signal Elamness sent to the agent's group at a cancel or at the run's end never reached a dev server or watcher started from a command; nor did it reach a server a check's tests started in a session of its own. Each run and check now notes the processes under it every 2 seconds, and a cancel reads the tree at once. At the end every group one of them leads or lives in gets the end signal, then a kill a few seconds later. Each is checked against a fresh process table, pid and start time, so a pid the system has handed to another program since is never hit. A program started and left in its own session in the last moment before the agent exits can still outlive it. From Infinitary's design notes (MIT).

### A program an agent started cannot decide anything

- Every program of the account can read the daemon's token, an agent's shell included, so the token alone cannot tell a person from an agent calling `elam approve` or curl on its own refused call. Now a request that would change anything (any method but GET, HEAD and OPTIONS) is refused with `forbidden_agent` when it comes from a program that a run or a check the daemon started is behind: the daemon finds the program at the other end of the connection with lsof and walks its parents and process group with ps. Claude Code starts each command's shell in a process group of its own, so the walk goes by parents, and by group for a program whose parent has left. Reading stays allowed. It costs about 70 ms and is asked only while something runs; where lsof or ps is missing it is skipped and the token stays the wall. A program that detaches itself on purpose (a double fork into a new session) still gets past; this closes the ordinary path. From Infinitary's design notes (MIT), which refuse the same requests by the peer's ancestry.

### Rules with hidden characters are never saved for a folder

- A refused call whose rule holds a character a screen does not show as it is (a direction override, a zero width character, a control character) can be approved once, for the run it came from, but never saved for the folder: `--always`, the screen's Approve for this folder and `elam rules add` all refuse it and name the characters. Such a rule can read as one command and match another. The screen leaves that button out and says why on the card. From Infinitary's design notes (MIT), which treat this as the "Trojan Source" class.

### Fixed: a held key decided more than once

- Holding a decision's key repeated it on each item that came to hand: holding A approved one item after another. Now a held key acts once. Auto-repeat still moves through Today with J and K and still types in a field, a held ⌘Enter sends a note once, and a held Enter runs one command from the command list. Found through Infinitary's design notes (MIT), which ask that keys never fire by accident.

### Fixed: a key meant for an item that went landed on the next one

- When the item in hand stopped waiting without a decision from this page (settled from `elam` or another window, or replaced by a newer review), the next item came to hand silently, and a key pressed for the old item decided the new one. Now the page says which item went, and the next decision key is held back once with a line saying nothing was decided; pressed again, it decides. Moving with J or K, or picking an item, ends the hold. From Infinitary's design notes (MIT): the next key press never lands on a different item.

### Fixed: one agent on two rows, rules saved with an old worktree

- Evals named an attempt that never started by the model it asked for and one that started by the model it reported, so one agent could be two rows and its own opponent. A name asked for now counts as the model its newest run reported.
- Insights counted an approved rule with the run's own worktree in its path, so one rule approved in two workspaces was two rows, and Save rule stored the old worktree's path. It now counts and saves the rule with `{folder}`, as approving for the folder does.
- The meters and the waiting bar on Insights are labelled with counts and lengths, not percents.


### Fixed: a same-size edit left out of a frozen folder

- Freezing a folder builds its tree in a copy of the index. The copy was stamped with the time of the copy, and git trusts a file's size and time unless the file changed in or after the second its index was written. So an edit that kept a file's size, made in the same second the checkout was written, was left out of the frozen tree: its review did not show it. The copy now keeps the index's own time. Seen with the mock agent under load; a real agent starts seconds after its workspace is made.

### Fixed: agent text on the terminal

- Earlier code printed agent text (messages, tool inputs, diffs, notes, prompts, titles, plans) to the terminal as it was, escape sequences included, so an agent could retitle the window or rewrite lines already printed. Everything `elam` and `elamnessd` print now goes through one filter installed on standard output and error: control characters are shown as `^[`, `^G` and the like, and C1 controls, direction overrides, invisible tag characters and other format characters as `<U+XXXX>`, never acted on.
- `--json` output is plain ASCII: every other character is written as an escape. `elam log --json` and following a run with `--json` included.
- `elam sandbox run` shows control characters in a command's output instead of removing them.
- The web screen names the same hidden characters the same way, so a direction override in a diff cannot make it read differently.

### Docs

- A quickstart, notes on running the daemon in the background, and contributor and security notes.
