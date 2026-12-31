<h1><img src="docs/images/banner.webp" alt="Elamness"></h1>

**Your coding agent says it's done. Elamness checks.**

Elamness runs Claude Code and Codex on your own machine, through the CLI and sign-in you already use.
When an agent says it is finished, Elamness runs your tests itself and sends a failure back into the same conversation. A second agent can review what passes. Then it comes to you once, with the diff, to accept or send back.

**Try it in one line.** It needs [uv](https://docs.astral.sh/uv/) and Git, but no agent and no account. A script plays the agent, so it spends nothing, and Ctrl-C deletes what it made.

```bash
uvx git+https://github.com/siddhant-rajhans/elamness demo
```

<img src="docs/images/demo.webp" alt="An agent says the task is done, but it broke another test. Elamness runs the tests, sends the failure back, and the agent fixes it. Codex then reviews what Claude Code wrote, and the change waits with its diff to be accepted.">

A real run of Elamness with Claude Code as the worker and Codex as the reviewer. The models' answers are scripted.

[Install](#install) · [Quickstart](docs/quickstart.md) · [What works today](#what-works-today) · [Measured results](#what-it-changes-measured) ·
[Contribute](CONTRIBUTING.md) · [Changelog](CHANGELOG.md)

It is an early release for macOS, Linux and [Windows](docs/windows.md). Its history stays on your machine; the agent CLIs talk to their own vendors.
It is free for individuals and small organizations, and [larger ones pay](docs/paid-licence.md). The code is here to read, run and change under [its own licence](#licence); that makes it source-available, not open source.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/today-dark.png">
  <img alt="The Today inbox shows a finished run, its passing check and judge verdict, and actions to view the diff, accept it or send it back." src="docs/images/today-light.png">
</picture>

A finished run waiting for review, from a real Elamness run with a scripted model ([the script](tools/make_pictures.py)).

## Install

You need Git and [uv](https://docs.astral.sh/uv/), and Claude Code or the Codex CLI, installed and signed in the way you normally use it.

```bash
uv tool install https://github.com/siddhant-rajhans/elamness/releases/download/v0.1.5/elamness-0.1.5-py3-none-any.whl
elam daemon --allow-root ~/code     # agents may run only under ~/code; leave it running
```

Give `--allow-root` the folder your projects are in; in PowerShell, `$HOME\code`. Then run `elam open` in a second terminal, and describe a task on the page it opens.

**To update,** stop the daemon with `elam stop`, install the newer file the same way and start the daemon again. What is open in the inbox stays. While an agent is at work `elam stop` changes nothing and says so; `elam stop --now` interrupts it, and approving its item in the inbox resumes it.

**On a Mac with Apple silicon** the same screen also comes as an app: `Elamness_0.1.5_aarch64.dmg` in the [release](https://github.com/siddhant-rajhans/elamness/releases/tag/v0.1.5). Install the package above first; the app starts it. The app is not notarized by Apple yet, so after a download macOS stops its first start: allow it under System Settings, Privacy & Security, with **Open Anyway**.

**On Linux** checks run in bubblewrap: `sudo apt install bubblewrap`. Ubuntu 24.04 needs [three commands](docs/quickstart.md#ubuntu-2404-and-containers) for it. The release has the app as a `.deb` for Intel and AMD (`amd64`) and for ARM (`arm64`), and as an AppImage for Intel and AMD. The [desktop guide](desktop/README.md) says how it works with the daemon.

**On Windows 11** an installer brings everything Elamness needs: the app, a Python of its own and the sandbox for checks. It is `Elamness_0.1.5_x64-setup.exe` in the [release](https://github.com/siddhant-rajhans/elamness/releases/tag/v0.1.5), or `Elamness_0.1.5_arm64-setup.exe` for an ARM processor, and its first page helps with Git and Claude Code. It is not signed yet, so Windows says "Windows protected your PC": choose **More info**, then **Run anyway**. The commands above work in PowerShell too, with Git for Windows. [docs/windows.md](docs/windows.md#install) has both ways.

**From source,** with Python 3.11 or newer:

```bash
git clone https://github.com/siddhant-rajhans/elamness.git
cd elamness
uv sync --locked
uv run elam daemon --allow-root ~/code     # agents may run only under ~/code; leave it running
```

In another terminal, in the same clone:

```bash
uv run elam status
uv run elam open                                        # the web screen
uv run elam run mock -C ~/code/some-project "hello"     # a stand-in agent; spends nothing
uv run elam run claude -C ~/code/some-project "explain what this repository does"
```

[docs/quickstart.md](docs/quickstart.md) is a ten-minute tour: installing `elam` as a tool, workspaces, review, approvals, a judge, a plan, a check, the web screen, the scorecard and a task with several attempts. [docs/running.md](docs/running.md) keeps the daemon running in the background.

## What works today

- **Your agents, your logins.** Claude Code and the Codex CLI are driven through their own headless modes. Elamness needs no API key and reads no credential file.
- **A record of everything.** Each run is a session. Everything that happens in it is an event in an append-only log on your machine.
- **An inbox for what needs you.** A tool call the agent was refused, a question it ended on, a run that failed, files that changed: each becomes one inbox item.
- **Approve and carry on.** Approving a refused call adds the one rule that allows it and resumes the same conversation.
- **A plan settled before work starts.** `--plan` has a planner read the code and write a plan with a "done" list, and a second agent check it. The planner accepts or contests each point. When they agree, the worker starts with the plan; when they cannot, the plan comes to you.
- **A judge for a worker.** `--judge` pairs the worker with a second agent on any program and model. The judge goes through the task one requirement at a time and passes the result or sends it back with notes, at most twice, and then it comes to you with the verdicts and what the judge could not tell.
- **Review what a run did.** The diff of every run is kept, even after the folder moves on, with the commands that ran outside it. The folder need not be in git. Accept the work, or send it back with a note and the same conversation goes on.
- **A worktree per task.** A workspace is a git worktree on its own branch, so agents never share a checkout and yours is left alone until you land work into it.
- **A web screen.** `elam open` opens one page in your browser that shows the inbox, the sessions and their events as they happen, and the diff of a run. You can approve, accept, send back and start runs from it. CI drives it in Chrome on all three systems.
- **A check that says when the work is done.** `--check 'pytest -q'` runs your command in the agent's folder after each clean run. A fail goes back to the same conversation with the end of the output, at most three times, and then the work comes to you with the result. A pass ends the loop; you still accept the work. With `--judge` too, the judge reads only work whose check passed.
- **A sandbox for the commands Elamness runs itself.** Checks, and `elam sandbox run -- pytest -q`, run where they cannot read Elamness's state, write outside the folder, touch `.git` or reach the network. It is bubblewrap on Linux, `sandbox-exec` on macOS and, on Windows 11, a [process container](docs/windows.md#checks-and-their-sandbox) that you build once. Its real tests run on CI; see [docs/milestone-2.md](docs/milestone-2.md).
- **Several attempts at one task.** `elam task run --try claude:haiku --try claude:opus --check 'pytest -q' PROMPT` gives one prompt to several agents at once, each in a workspace of its own made from the same commit. When none is still working, one inbox item compares them: checks, verdicts, files changed, cost and time. `elam task accept TASK N` accepts one and passes the others over. Nothing is merged until you land it, and every workspace stays.
- **Landing accepted work, one at a time per repository.** `elam land SESSION` puts the work you accepted in a workspace onto a branch of your own repository as one commit, after the conversation's check passed on the merged result. It lands what you accepted, not the folder as it is now. When your branch moved on, it merges without a checkout; a conflict comes back to you with the paths. Your checkout changes only by git's own fast-forward, and your uncommitted changes stay. Landings of one repository wait their turn. Nothing is pushed.
- **A scorecard per repository.** `elam score` counts, from the log, which agent and model you accepted work from, how its checks went, what it cost and how often each judge agreed with you. A task given to several agents counts every attempt it scheduled, started or not, and puts each pair of agents head to head. Counts, never percentages. The New run form shows the same counts for the folder you choose, without choosing for you.
- **A trial that says whether a skill helps.** `elam trial run SKILL` repeats tasks you gave an agent before, a few times with the skill and a few times without it, each in a fresh copy of the project as it was then. Each task's own check says which runs pass, and Elamness whether the difference is one to rely on or could well be luck. It says what a trial takes before it spends anything. [docs/skill-trials.md](docs/skill-trials.md) has an example.
- **Watching a run for you.** A run that repeats the same call with the same result is flagged on Today and on its page; a running lane says what the agent is waiting on and how long it has been quiet. Nothing is stopped for either. The daemon keeps the computer from idle sleep while anything runs.
- **A desktop app.** The same screen in a window of its own, with what needs you counted beside the clock, for macOS, Windows and Linux. The release has it for Macs with Apple silicon, for Windows 11, and for Linux as a `.deb` and an AppImage. See [desktop/README.md](desktop/README.md).
- **One local API.** Everything goes through a token-guarded HTTP API on the loopback interface. `elam` and the web screen are its clients.

## What it changes, measured

You can run each of these yourself, and they spend nothing: the real programs run against a stand-in for the model API on your own computer. [bench/README.md](bench/README.md) has the numbers, how they were taken and what they do not show.

- **Runs that go wrong.** Fourteen ways a run goes wrong, each forced by a scripted model: a wrong change that is said to pass, a test edited to agree with it, a refused command passed over, a loop that never ends. Claude Code alone ended twelve of them without a word that anything was wrong. Through Elamness seven ended right, six were put to the person by name, and one, which only a judge could have caught, went by unnoticed. Two runs with nothing wrong raised no alarm.
- **What it adds to a run.** Nothing to what a worker sends to its model. A judge on a result sends about a seventh of what a run of the program alone does (7,062 characters against 50,929 on Opus 5.6). A whole run takes 0.12 s longer with Claude Code and 0.20 s longer with Codex.
- **Not measured yet:** how much a judge improves a real model's work. The [runner for that](bench/README.md#harness-bench-without-docker), on tasks of the public Harness-Bench, is built and checked; no model has been run on it.

## What a run looks like

A real run from 2026-11-21, with paths shortened. A workspace is made from a repository, and Claude Code is asked to write a file in it. In a workspace it may edit from the start:

```text
$ elam ws add ~/code/demo -n smoke
ws_17e3a4506aca  smoke  on elam/smoke
  ~/.local/state/elamness/workspaces/ws_17e3a4506aca

$ elam run claude -m haiku -w smoke "Use the Write tool to create a file named notes.txt in the current directory containing exactly the two letters: hi. Use no other tool."
session ses_a1cefc28016e  claude  in ~/.local/state/elamness/workspaces/ws_17e3a4506aca
allowing  Edit(//home/you/.local/state/elamness/workspaces/ws_17e3a4506aca/**)  (it is a workspace of its own)
started  model claude-haiku-5-5, permission mode default
connected claude 2.1.319, on your own sign-in (no API key)
> Write  {"file_path": "~/.local/state/elamness/workspaces/ws_17e3a4506aca/notes.txt", "content": "hi"}
  I created `notes.txt` in the working directory with the contents `hi`. I used only the Write tool, as you asked.
finished  2 turns, 1 changed file, $0.0049 at API prices, as reported
needs you: [review] 1 changed file to review
           notes.txt
           elam diff ses_a1cefc28016e
           elam accept inb_716040838e11   (or: elam send-back inb_716040838e11 WHAT TO CHANGE)
```

The diff is kept, so it can be read later even if the folder has moved on:

```text
$ elam diff ses_a1cefc28016e
1 file changed, +1 -0
  +1    -0     notes.txt

diff --git a/notes.txt b/notes.txt
new file mode 100644
--- /dev/null
+++ b/notes.txt
@@ -0,0 +1 @@
+hi
```

Sending the work back continues the same conversation with a note, and accepting closes the review:

```text
$ elam send-back inb_716040838e11 "Change the content of notes.txt to exactly the word: bye"
session ses_0a7ec605237f  claude  in ~/.local/state/elamness/workspaces/ws_17e3a4506aca  (sent back; continues ses_a1cefc28016e)
started  model claude-haiku-5-5, permission mode default
connected claude 2.1.319, on your own sign-in (no API key)
> Write  {"file_path": "~/.local/state/elamness/workspaces/ws_17e3a4506aca/notes.txt", "content": "bye"}
  I changed `notes.txt` so its content is now exactly `bye`. It's in the same working directory as before.
finished  2 turns, 1 changed file, $0.0058 at API prices, as reported
needs you: [review] 1 changed file to review
           notes.txt
           elam diff ses_0a7ec605237f
           elam accept inb_348760892027   (or: elam send-back inb_348760892027 WHAT TO CHANGE)

$ elam accept inb_348760892027
inb_348760892027: accepted
```

In a plain folder (`-C`) nothing is allowed from the start. There the same write is refused by Claude Code's own check, `elam` exits with code 3, and the inbox shows the one rule an approval would add. `elam approve` adds exactly that rule and the conversation goes on.

## See query and run costs

On **Today**, open a run to see each coding-agent prompt and review, with the run total above
the table. A query is one submitted prompt, including the tools it uses. Claude reports
an API-equivalent estimate. A Codex run gets Elamness's own estimate, from each model call at
OpenAI's list prices. When a run has a call whose model is on neither price list, expand
**Token prices** and enter the input, cached-input and output rates for the model. Known
subtotals show their coverage.

In **Evals → Benchmark costs**, open the evaluator’s `records.jsonl` for one run.
The file is read locally in the window. Each line is one model’s response to one item:

```json
{"mode":"live","model":"example","dataset":"invoices","item_id":"inv-03","prompt_tokens":1000,"completion_tokens":50,"attempts":1,"cached":false}
```

Supply a numeric `cost_usd` in the record or enter USD per million tokens under **Set model
prices**. A response reused from an earlier run (`cached: true`) retains its original query
cost and adds zero new spend. Provider prompt caching uses the separate `cached_input_tokens`
count, included in prompt tokens. If a reported query cost covers all retries, set
`cost_includes_retries: true`. Missing usage, rates or retry charges leave a subtotal.
Offline records show simulated queries and zero new spend. Selected files and entered rates
are kept in the current window until reload.

## Commands

| Command | What it does |
|---|---|
| `elam daemon [--allow-root DIR]... [--max-sessions N]` | Run the daemon in the foreground. Agents may only run under the allowed roots. |
| `elam stop [--now]` | Stop the daemon, however it was started: in a terminal, by the app or when you logged in. It stays as it is while an agent, a check or a landing is going; `--now` interrupts those. |
| `elam status`, `elam harnesses [--refresh]` | The daemon, the agent CLIs it found and whether they are signed in, and what is waiting. `--refresh` asks the CLIs again. |
| `elam open [--print]` | Open the web screen in a browser on this machine. `--print` prints its address instead. The token is in the part after `#`, which a browser never sends. |
| `elam run HARNESS [-m MODEL] [-C DIR] [-w WORKSPACE] [--allow RULE]... [--grant ssh] [--pass-env VARIABLE]... [--judge HARNESS[:MODEL] [--send-backs N]] [--no-default-rules] [-d] PROMPT` | Start an agent and follow it. A prompt of `-` is read from standard input. `-d` prints the session id and returns. `--no-default-rules` gives a workspace run no edit rule from the start. |
| `elam run HARNESS --check CMD [--check-timeout SECONDS] [--check-send-backs N] [--check-network] [--check-unsandboxed] [--fixed PATH]... [--at-least X] [--at-most X] PROMPT` | After each clean run, run CMD in the folder, in the sandbox. Exit status 0 passes; a fail goes back to the agent, up to 3 times by default. `--fixed` names paths the agent must leave alone; `--at-least` and `--at-most` bound the last number the check prints. With no sandbox here, `--check-unsandboxed` runs it as you. |
| `elam run HARNESS --plan [--planner HARNESS[:MODEL]] [--plan-judge HARNESS[:MODEL]] [--plan-ask] PROMPT` | Settle a plan first. A planner writes it, a second agent checks it, and the worker starts when they agree. `--plan-ask` waits for you even then. A plan needs `--planner`, or `--judge`, whose agent then plans. |
| `elam plan show PLAN`, `elam plan ls` | A plan's task, text, done list, points and verdicts; all plans. |
| `elam continue SESSION [--allow RULE]... PROMPT` | Send a follow-up in the same conversation. |
| `elam ls [-a]`, `elam show SESSION`, `elam log [SESSION] [-f] [-n N]` | List sessions (the last 20, or all with `-a`), show one, print or follow events (the last 50, or all with `-n 0`). `elam show` says how the session is connected (agent version, your own sign-in or an API key, or billing not reported), its model calls and tokens, the cost the agent reported, and Elamness's own estimate at dated list prices. |
| `elam calls SESSION` | A session's model calls: model, input, cache read, cache write and output tokens, and an estimate at its maker's list prices of the date shown (Anthropic's for Claude, OpenAI's for the models Codex runs), or `-` where there is none; then the totals and the cost the agent reported. The API-key path is checked with the real CLIs against a local stand-in for the model APIs (`ELAMNESS_STANDIN_AGENTS=1 uv run pytest tests/test_standin_agents.py`), which spends nothing. |
| `elam cancel SESSION\|LANDING` | Stop a running agent, or the check running on a finished run, or a queued or running landing. |
| `elam inbox [-a]`, `elam approve ITEM [--always]`, `elam deny ITEM`, `elam dismiss ITEM` | See and decide what is waiting; `-a` includes decided items. `--always` also saves the approved rules for the folder. |
| `elam answer ITEM ANSWER` | Answer the question an agent ended on. The answer is the next message of the same conversation; it is not counted as sending work back. |
| `elam rules ls [-C DIR]`, `elam rules add [-C DIR] HARNESS RULE`, `elam rules rm RULE_ID` | List, save and remove allow rules saved for a folder. Later worker runs there start with them. |
| `elam diff SESSION [--stat] [--round \| --all]` | What a finished run changed. By default, everything waiting for review. |
| `elam accept ITEM`, `elam send-back ITEM NOTE` | Accept reviewed work, or send it back to the agent with a note. On a plan item, `elam approve` starts the worker and `elam send-back` gives the plan back to the planner. |
| `elam copies ls`, `elam copies keep DAYS\|forever`, `elam copies rm (-C DIR \| -a) [--older-than DAYS] [--dry-run]` | The copies of your folders that diffs are read from: list them, set how long they are kept once nothing needs them any more (30 days at first), delete them now. What is still needed is never deleted. |
| `elam sandbox`, `elam sandbox run [-C DIR] [--network] [--timeout SECONDS] [--unsandboxed] -- CMD [ARG ...]` | Show the sandbox Elamness runs its own commands in, or run a command in it. It can write only in the folder and a scratch directory, cannot read the state directory, and has no network unless `--network`. Exits with the command's status, 124 on a timeout. Needs no daemon. |
| `elam score [-C DIR] [--all] [--since DAYS]` | Keep score for this folder, or every folder: which agent and model passed, how often you accepted its work the first time, how its checks went, what it cost at API prices, and how often each judge agreed with you. Read from the event log. `--since 30` counts only conversations started in the last 30 days. |
| `elam task run --try HARNESS[:MODEL] --try HARNESS[:MODEL]... [-C REPO] [--check CMD ...] [--judge HARNESS[:MODEL]] [-d] PROMPT` | Give one prompt to several agents at once, each in a workspace of its own made from the repository's HEAD, and follow them until none is still working. Every attempt gets the same check, judge, allow rules and grants. Each attempt needs a free session, and a judge one more; there is no queue. |
| `elam task ls`, `elam task show TASK`, `elam task accept TASK N`, `elam task cancel TASK` | List tasks; compare a task's attempts; accept attempt N and pass the others over; stop a task and choose none. Nothing is merged, and every workspace stays; `elam land TASK` lands the chosen attempt. |
| `elam trial tasks [-C DIR]`, `elam trial run SKILL [-C DIR] [--tasks N] [--times N] [--setup CMD] [-y]`, `elam trial start TRIAL` | See whether a skill helps: past tasks that had a check run again, with the skill and without it. `run` finds the tasks and says what the trial takes; no agent runs before `start`. `elam trial ls`, `show` and `cancel` list, show and stop them. See [docs/skill-trials.md](docs/skill-trials.md). |
| `elam land SESSION\|TASK [--onto BRANCH] [--no-check] [-m MESSAGE] [-d]` | Land the work you accepted in a workspace onto a local branch (default: the one checked out in the repository) as one commit, after the conversation's check passed on the result. Says what and where first, follows it, and ends with the branch's tip before and after, or why it did not land. Exits 0 when it landed or the branch already held the same work, 1 otherwise. Landing the same accepted work again is refused. `-d` returns once it is queued. Nothing is pushed. |
| `elam landings [LANDING] [-a]` | List queued, running and recent landings, or show one in full with its check's output. |
| `elam ws add [REPO] [-n NAME] [-b BASE]`, `elam ws ls [-a]`, `elam ws rm WORKSPACE [--force]` | Make, list and remove workspaces. Removing keeps the branch; `--force` also removes one with uncommitted changes, after keeping them on a ref it prints. |

Any unique start of an id is enough. Put `--json` before the command for machine-readable output. `--home DIR` and `--port N` also go before the command, and pick another state directory or port; see [docs/design.md](docs/design.md#the-state-directory). `elam run` exits 0 when the agent finished, 3 when it finished but is waiting on a permission, and 1 when it failed.

`--allow` takes a rule in the agent's own syntax. For Claude Code that is a permission rule such as `"Bash(npm test)"` or `"Edit(src/**)"`. For Codex the one rule is `workspace-write`, which lets it edit files in the working directory; without it Codex runs read-only.

Before you approve a refused call, `elam inbox` shows the rule the approval would add. Nothing wider than what it shows is allowed.

In a workspace (`-w`), Claude Code may edit files inside that worktree from the start, so a task does not stop at its first write. With that rule Claude Code also runs commands that only read, and lets a command write a file inside the worktree through a redirect. Everything else still needs a rule: any other command, the network, a file anywhere else. To let an agent use ssh, name the host: `--allow "Bash(ssh myhost *)"`. A rule as wide as `"Bash"` lets the agent run anything you can, which is your call to make and never a default.

## The rules it keeps

These are in the core, not in settings, so nothing built on top can switch them off.

- Agents are started only through the vendor's own program. Elamness does not read, copy or forward a login.
- A judge only reads. It gets no rule and no variable, cannot be continued into a worker, and its pass is advice: you still accept the work. A planner only reads too, and nothing in a plan can give the worker a rule or a variable.
- No flag that skips an agent's permission checks or sandbox is ever passed. Model names and allow rules that could be read as flags are refused.
- An agent process gets a short list of environment variables (paths, locale, proxy settings), not the daemon's whole environment. An API key in your shell does not reach it, so a run never moves from your plan to paid API use without you choosing that. You can pass more by name, such as the ssh agent's socket with `--grant ssh`, but never a vendor's API key or endpoint switch.
- Agents are told to keep out of Elamness's own files: the API token, the event log and the snapshots.
- The API listens on the loopback interface only, wants a token on every request, and refuses requests addressed to another host name or sent by a page on another origin. The web screen's own page, style sheet and scripts are the one exception to the token: they hold no secret. The page sends the token with every API call.
- The web screen puts what agents write on the page as text, never as markup, so a script inside a diff cannot press a button.
- `elam` prints what agents write as text only: an escape sequence or another hidden character is shown, as `^[` or `<U+202E>`, never acted on by your terminal. `--json` output is plain ASCII.
- Agents run only under the directories you allowed, and never directly in `/` or your home directory.
- The event log is append-only. The database itself refuses updates and deletes.
- Commands Elamness runs itself, a check included, run in a sandbox, and never without one unless you ask by name. A check's command comes only from the request that started the conversation; nothing an agent writes can set or change it, and its pass never accepts the work.
- Only you land work: no judge, check, plan, task or agent starts a landing. A landing moves only the branch you named, only forward, and only after the check passed on the exact commit it lands. It runs no hook of your repository, never stashes, resets or pushes, and changes your checkout only through git's own fast-forward.

One thing to know: agent CLIs skip their "do you trust this folder" question in headless mode. Only allow directories you trust.

## Your subscription

Elamness starts the same `claude` or `codex` you run by hand, on your machine, for you. Your plan's limits and terms still apply, and they are written for one person's ordinary use. Elamness does not pool, share or resell access, and it is not a way around a limit.

When Claude Code reports that you are near a plan limit, `elam status` shows the warning. The cost shown for a Claude run is what Claude Code says the run would cost at API prices. On a subscription that is a measure of use, not a bill. Elamness also estimates each model call's cost itself, from dated list prices, and always labels it an estimate.

## How it is built

A small daemon owns the event log and the agent processes, so a run keeps going when a client goes away. Current state is never stored: it is rebuilt by replaying the log, so the log is the only source of truth. Each agent CLI has one small adapter that knows how to find it, start it and read its output.

- [docs/design.md](docs/design.md): the parts, the event types, the API and the reasons behind them.
- [docs/milestone-0.md](docs/milestone-0.md), [docs/milestone-1.md](docs/milestone-1.md) and [docs/milestone-2.md](docs/milestone-2.md): what each stage holds, how it was checked against real agents, and its known limits.
- [AGENTS.md](AGENTS.md): conventions for anyone, person or agent, changing this code.

## Known limits

Elamness is early, and some of it has been checked only with the mock agent. Before you rely on it, read:

- [What has not been run against real agents](docs/milestone-1.md#not-checked-against-real-agents), such as a judge that sends work back in a real run, and ssh on macOS.
- [Known limits](docs/milestone-1.md#known-limits), and the limits listed under each piece of [milestone 1](docs/milestone-1.md).
- [The sandbox's limits](docs/milestone-2.md#known-limits): a command in it can still read your other files.
- [The check's limits](docs/milestone-2.md#a-check-known-limits): a check runs what the agent wrote. In its sandbox it has been tried with the real Claude Code program and [scripted answers](bench/README.md), and hardly yet with a real model.
- [The limits of several attempts](docs/milestone-2.md#several-attempts-known-limits): no queue, cost multiplies with attempts, and the workspaces stay until you remove them. Two real agents side by side have not been run yet.
- [The limits of landing](docs/milestone-2.md#landing-known-limits): nothing is pushed, a conflict is yours to resolve, the check runs in a fresh checkout without ignored files such as a virtual environment, landing commits are not signed, and merges need git 2.38.
- [What a trial of a skill does not show](docs/skill-trials.md#what-it-does-not-show). Trials have run with the real Claude Code and Codex on scripted answers, and not yet with a real model.
- [Who can grant](docs/milestone-1.md#who-can-grant): anything that holds the token can approve, and a worker you let run any command runs as you.

## Development

Bug reports, documentation fixes and patches are welcome. The contributor guide covers
the mock demo, tests, review process and contributor agreement. See
[CONTRIBUTING.md](CONTRIBUTING.md) and the [repository map](AGENTS.md).

Report vulnerabilities privately using the [security policy](SECURITY.md).

```bash
uv sync --locked
uv run pytest            # uses a built-in mock agent; no real agent runs
uv run ruff check .
uv run ruff format --check .
```

Tests against the real CLIs are off by default because they spend a little of a real subscription. Each sends one or two tiny prompts in a throwaway repository:

```bash
ELAMNESS_REAL_AGENTS=1 uv run pytest tests/test_real_agents.py -v
```

## What comes next

1. Core and agents. Built.
2. Inbox and review. Built, except a rule that lets Codex reach the network: review (the diff, accept, send back), edits inside a workspace, grants such as ssh, a judge that reviews a worker's result, allow rules saved per folder, a judge loop that settles a plan before work starts, and a web screen. Codex as a worker has run for real on macOS only; see [Known limits](#known-limits).
3. Tasks and checks, being built: a task is done when a command you choose passes. The sandbox those commands run in is built, and so are a check on one conversation, the scorecard, several attempts at one task, and landing accepted work through a queue per repository.
4. Compute and safety: run on other machines and clusters, inside a sandbox.
5. A plug-in registry and teams.

[docs/prd.md](docs/prd.md) has the whole list.

## Licence

The [Elamness License 1.0](LICENSE), in short: free for individuals, and for organizations with no more than 5 people, less than $1M in revenue and less than $1M raised. Any larger organization needs [a paid licence](docs/paid-licence.md) after a 30-day trial. Competing products, hosting it for others and selling it need written permission, and the credit "Elamness by Siddhant Rajhans" stays. The code your agents write is yours. That makes Elamness source-available, not open source. Only [LICENSE](LICENSE) counts, not this summary; see [NOTICE](NOTICE) too. Versions up to 0.1.2 are under the PolyForm Shield License 1.0.0. The desktop apps hold the work of others too, each part under its own terms: [THIRD-PARTY.txt](desktop/src-tauri/THIRD-PARTY.txt) lists them with their licences, and every app carries that file.
