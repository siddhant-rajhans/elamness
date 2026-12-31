# Quickstart

A ten-minute tour of Elamness, from installing it to removing it. Every command here exists in `elam --help`. The output shown comes from the built-in mock agent, with paths shortened; real agents print the same kind of lines with their own words.

## What you need

- Python 3.11 or newer, git, and [uv](https://docs.astral.sh/uv/).
- For real runs, Claude Code or the Codex CLI, installed and signed in the way you normally use it. Elamness uses that login as it is and reads no credential file. Everything up to "A real run" works without either.
- Linux, macOS or Windows. On Windows, [windows.md](windows.md#install) says what works today. Codex needs its sandbox [set up once](windows.md#codex) there.

## 1. Install

Either way gives you the `elam` command. Pick one.

**From a clone,** to read or change the code:

```bash
git clone https://github.com/siddhant-rajhans/elamness.git
cd elamness
uv sync
uv run elam --version
```

From a clone, run every command as `uv run elam ...` from inside the clone, and name the folder to work in with `-C DIR`.

**As a tool,** to use it from any folder:

```bash
uv tool install git+https://github.com/siddhant-rajhans/elamness.git
elam --version
```

The rest of this page writes `elam`. From a clone, read it as `uv run elam`.

## 2. Start the daemon

The daemon owns the event log and the agent processes. It must be told where agents may run: they are refused anywhere else, and never run directly in `/` or your home directory. Pick a directory that holds projects you trust, since agent CLIs skip their "do you trust this folder" question when run this way.

```bash
elam daemon --allow-root ~/code
```

In PowerShell write the folder as `$HOME\code`; the rest of this page is the same there, but for the paths shown.

```text
Elamness daemon on http://127.0.0.1:7421  (state: ~/.local/state/elamness)
  agents may run under ~/.local/state/elamness/workspaces
  agents may run under ~/code
```

Leave it running and open a second terminal: closing its window stops it and the agents it runs. `--allow-root` can be given more than once. Without it, the daemon allows the directory it was started in. To keep it running in the background, see [running.md](running.md).

The daemon starts agents with the `PATH` it was started with, so start it from a shell where `claude` or `codex` works.

## 3. Check it

```bash
elam status
```

```text
daemon     running on 127.0.0.1:7421, version 0.0.1
state      ~/.local/state/elamness
runs in    ~/.local/state/elamness/workspaces
runs in    ~/code
sessions   0 running
inbox      0 open
sandbox    bwrap (bubblewrap 0.9.0), usable
sleep      kept awake whenever agents run (closing the lid still sleeps it)
usage      Claude  5h 31%, on pace, resets in 2h 10m; week 12%, on pace, resets in 4d 3h  (read 4m ago)

HARNESS  INSTALLED  SIGNED IN  VERSION   NOTE
claude   yes        yes        ...       signed in with a Claude subscription
codex    yes        yes        ...       signed in with a ChatGPT plan
mock     yes        -          built-in  Built-in stand-in agent for tests and demos; spends nothing.
```

The `usage` lines say how much of a plan's limits is used, once a program has reported it. If `claude` or `codex` says "no" here, fix that first: run it by hand and sign in. `elam harnesses --refresh` asks again.

## 4. A first run with the mock agent

The mock agent spends nothing and needs no login. Plain lines of its prompt come back as messages. Lines that start with `!` are directives it acts out, one per line: `!write PATH TEXT` writes a file, `!deny TOOL JSON` makes a call that needs approval. Use single quotes, so the shell leaves the `!` alone.

```bash
cd ~/code/demo            # any git repository under an allowed root
elam run mock "hello"
```

```text
session ses_3fc9e1d86f8f  mock  in ~/code/demo
started  model mock-1
connected mock, billing not reported
  hello
finished  0 changed files
```

Every run is a session, and everything in it is an event in the log. `elam ls` lists sessions, `elam show SESSION` shows one, and `elam log SESSION` prints its events. Any unique start of an id is enough.

## 5. A workspace

A workspace is a git worktree on its own branch, `elam/NAME`, so an agent never works in your checkout and two agents never share one.

```bash
elam ws add -n first      # from ~/code/demo; or: elam ws add ~/code/demo -n first
```

```text
ws_2ddd2a96e235  first  on elam/first
  ~/.local/state/elamness/workspaces/ws_2ddd2a96e235
  run an agent in it with: elam run <harness> -w first <prompt>
```

A worker in a workspace may edit files inside it from the start. With that rule Claude Code also runs commands that only read, and lets a command write a file inside the workspace through a redirect. Any other command, the network, or a file elsewhere still needs a rule. Elamness lists the commands that ran beside the diff.

```bash
elam run mock -w first '!write notes.txt hi
I wrote notes.txt'
```

```text
session ses_94cffa58a9f5  mock  in ~/.local/state/elamness/workspaces/ws_2ddd2a96e235
allowing  Edit  (it is a workspace of its own)
started  model mock-1
connected mock, billing not reported
  wrote notes.txt
  I wrote notes.txt
finished  1 changed file
needs you: [review] 1 changed file to review
           notes.txt
           elam diff ses_94cffa58a9f5
           elam accept inb_9838da01e744   (or: elam send-back inb_9838da01e744 WHAT TO CHANGE)
```

## 6. Review it

The run changed a file, so a review item waits in the inbox. Read the diff:

```bash
elam diff ses_94
```

```text
1 file changed, +1 -0
  +1    -0     notes.txt

diff --git a/notes.txt b/notes.txt
new file mode 100644
index 0000000..45b983b
--- /dev/null
+++ b/notes.txt
@@ -0,0 +1 @@
+hi
```

The diff is kept, so it still reads the same after the folder has moved on. `--round` shows only this run, `--all` the whole conversation, and `--stat` only the file list.

Send it back with a note, and the same conversation goes on:

```bash
elam send-back inb_98 '!write notes.txt bye
changed it'
```

```text
session ses_744cc8220a0f  mock  in ~/.local/state/elamness/workspaces/ws_2ddd2a96e235  (sent back; continues ses_94cffa58a9f5)
...
needs you: [review] 1 changed file to review
           notes.txt
           elam diff ses_744cc8220a0f
           elam accept inb_c84ed0d85af3   (or: elam send-back inb_c84ed0d85af3 WHAT TO CHANGE)
```

With a real agent the note is plain words, such as `"Use bye instead of hi"`. Accept the work when it is right:

```bash
elam accept inb_c84
```

```text
inb_c84ed0d85af3: accepted
```

Accepting records the decision; the next review starts from here. It does not commit, merge or push: the work is on the workspace's branch, `elam/first`, for you to merge as you would any branch, or to land with `elam land` ([step 16](#16-land-accepted-work)).

## 7. Approve a refused call

In a plain folder nothing is allowed from the start. When the agent's own permission check refuses a call, the run ends with exit code 3 and the inbox shows the one rule an approval would add.

```bash
elam run mock '!deny Bash {"command": "npm test"}
I need to run the tests'
```

```text
session ses_8492882c48da  mock  in ~/code/demo
started  model mock-1
connected mock, billing not reported
> Bash  {"command": "npm test"}
x refused  Bash  {"command": "npm test"}
  I need to run the tests
finished  0 changed files, 1 refused call
needs you: [permission] mock was refused 1 tool call: Bash
           Bash: Bash needs approval (approving allows: Bash)
           elam approve inb_8b73a49220a5   (or deny, dismiss)
```

For Claude Code the rule is exact, such as `Bash(npm test)` or `Edit(//home/you/code/demo/notes.txt)`. Nothing wider than what is shown is allowed. A rule can name an MCP tool only whole, so for an MCP call, a web search or a web fetch the item says `approving lets this exact call through once`: the agent may make that one call, with that input, one time; `--always` allows the tool and saves its rule. Then pick one:

```bash
elam approve inb_8b7              # allow it for this conversation, and the agent goes on
elam approve inb_8b7 --always     # also save the rule for this folder
elam deny inb_8b7                 # or turn it down
```

With `--always`, later worker runs in that folder start with the rule:

```text
allowing  Bash
saved     Bash  for ~/code/demo  (rul_2155d4f8adb9)
session ses_30f04ed41002  mock  in ~/code/demo  (approved; continues ses_8492882c48da)
...
```

`elam rules ls` lists saved rules, `elam rules rm RULE_ID` removes one, and `elam rules add HARNESS RULE` saves one by hand. You can also give rules up front with `--allow`, for example `--allow "Bash(npm test)"`.

An agent started this way cannot ask and wait: it puts its question in its last message and stops. That waits for you too:

```bash
elam run mock "There are two ways to do this. Which one do you want?"
```

```text
...
finished  0 changed files
needs you: [question] mock asks you something
           There are two ways to do this. Which one do you want?
           elam show ses_5b1d7e2a90c4   (all it said)
           elam answer inb_e07c41f6d2b8 YOUR ANSWER   (or dismiss)
```

```bash
elam answer inb_e07 "The first one"
```

Your answer is the next message of the same conversation.

## 8. A real run

The same commands, with a real agent. These spend a little of your subscription.

```bash
elam ws add ~/code/demo -n notes
elam run claude -w notes "Create a file named notes.txt that contains exactly: hi"
elam diff SESSION
elam send-back ITEM "Change the content of notes.txt to exactly: bye"
elam accept ITEM
```

`-m MODEL` picks a model, passed to the agent as it is, such as `-m haiku` for Claude Code. For Codex use `elam run codex ...`. Codex runs read-only unless you give it `--allow workspace-write`, which lets it edit files, and run commands, in its working directory.

Not every path has been run against real agents yet. Codex as a planner has not, and Codex as a worker has on macOS only; Claude Code as worker, judge and planner has. [What has not been checked](milestone-1.md#not-checked-against-real-agents) lists the rest.

The README's [What a run looks like](../README.md#what-a-run-looks-like) shows a real run of these steps from start to end.

## 9. A judge on the result

A judge is a second agent, on any program and model, that reads the worker's result and either passes it or sends it back with notes. It sends work back at most twice unless you say `--send-backs N`, and then the work comes to you with every verdict.

```bash
elam run claude -w notes --judge claude:haiku "Add a short README section on how to run the tests"
elam run claude -w notes --judge codex "..."      # Codex as the judge; also run for real
```

It goes through the task one requirement at a time and says for each whether the work shows it done. What is not met goes back to the worker. What it cannot tell comes to you by name ("judge cannot tell: it works on Python 3.11"), so you know where to look first.

The judge only reads: it gets no tool and no rule, it never answers a permission request, and its pass is advice in the title of a review item that you still accept. The mock agent can stand in as a judge, but it only echoes what it was given, so it always ends with "no verdict" and the work comes to you.

## 10. A plan first

`--plan` has a planner read the code and write a plan with a `DONE WHEN:` list, and a second agent check it. The worker starts once they agree. A plan needs a planner: give `--planner HARNESS[:MODEL]`, or `--judge`, whose agent then plans.

```bash
elam run claude -w notes --judge claude:haiku --plan "Add a function that reverses a string, with a test"
elam run claude -w notes --planner claude:haiku --plan-ask "..."     # wait for me even when they agree
```

When they cannot agree, or with `--plan-ask`, a `plan` item waits in the inbox. `elam plan show PLAN` prints the plan, `elam approve ITEM` starts the worker with it, `elam send-back ITEM NOTE` gives it back to the planner, and `elam deny ITEM` drops it. `elam plan ls` lists plans.

## 11. The web screen

```bash
elam open
```

This opens one page in your browser with the inbox, the sessions and their events as they happen, and each run's diff. You can approve, answer, accept, send back and start runs from it. The token rides in the part of the address after `#`, which a browser never sends. `elam open --print` prints the address instead of opening it. Until there is a run, it shows what a first one still needs, and **Try a free demo run** gives you a change to decide on in a practice project of its own, with no agent installed. CI drives the page in Chrome on all three systems.

## 12. A check

`--check CMD` runs a command you choose in the agent's folder after each run that ended cleanly. Exit status 0 passes. A fail goes back to the same conversation with the end of the output, three times at most unless you say `--check-send-backs N`, and then the work comes to you with the result. The check runs in the sandbox of the next step; on a machine without one, `--check-unsandboxed` runs it as you, and says so. The mock agent never writes `done.txt` unless told to, so this check fails:

```text
$ elam run mock -C ~/code/some-project --check 'test -f done.txt' --check-unsandboxed --check-send-backs 1 "hello"
session ses_7d623fc175d5  mock  in ~/code/some-project
check     test -f done.txt  (up to 1 send-back; timeout 600 s; no sandbox, as you asked)
started  model mock-1
connected mock, billing not reported
  A check decides when this task is done. When you finish, this command is run for you in this folder, and its output comes back to you if it fails:
  test -f done.txt
  Do not run it yourself.
  The task:
  hello
finished  0 changed files
check     test -f done.txt  (round 1, no sandbox, as asked)
check     failed (exit 1, 0.1 s)  (no sandbox)  ->  sent back to the worker
session ses_34bc7c5ceb0c  mock  in ~/code/some-project  (sent back by the check; continues ses_7d623fc175d5)
...
check     failed (exit 1, 0.1 s)  (no sandbox)  ->  over to you
inbox  [review] check still fails after 1 send-back; nothing changed in the folder  (inb_f11679b80a30)
needs you: [review] check still fails after 1 send-back; nothing changed in the folder
           check: test -f done.txt: fail, exit 1 (no sandbox)
           elam diff ses_34bc7c5ceb0c
           elam accept inb_f11679b80a30   (or: elam send-back inb_f11679b80a30 WHAT TO CHANGE)
```

The mock echoes what it is handed, so you can see the note the agent gets before your task on the first run; the stored prompt, and `elam show`, keep only your words. A worker that tries to run the check itself and is refused does not stop it: the check runs anyway, and a pass lists the refused call on the review item, while a fail opens the permission item with the check's result on it.

With `"!write done.txt yes"` as the prompt it passes, and the review item's title starts with "check passed". A pass ends the loop; you still accept the work. `--fixed tests` sends the work back, without running the check, if the agent changed anything under `tests`, and `--at-least 0.9` makes the check pass only if the last number it prints is at least 0.9. With `--judge` as well, the judge reads only work whose check passed.

## 13. The sandbox

A check runs the command you chose in an agent's folder, inside a sandbox. You can try that sandbox on its own. It needs no daemon.

```bash
elam sandbox
elam sandbox run -C ~/code/some-project -- python -m pytest -q
```

The first says which sandbox was found: bubblewrap on Linux, `sandbox-exec` on macOS, `mxc` on Windows 11. On Windows see [windows.md](windows.md#checks-and-their-sandbox). On Linux install the `bubblewrap` package if it says it is missing, and on Ubuntu 24.04 see [below](#ubuntu-2404-and-containers). The second runs the tests where they cannot read Elamness's state directory, write outside the folder and a scratch directory, write `.git`, or reach the network (`--network` turns it on). The last line gives the exit status, which is also `elam`'s. A command in the sandbox can still read your other files; see [milestone-2.md](milestone-2.md#known-limits).

### Ubuntu 24.04 and containers

Ubuntu 24.04 keeps programs from making the user namespaces that bubblewrap needs. It has a profile of its own that lets bubblewrap do so and holds every other program back as before. Turn it on once:

```bash
sudo apt install bubblewrap apparmor-profiles
sudo cp /usr/share/apparmor/extra-profiles/bwrap-userns-restrict /etc/apparmor.d/
sudo systemctl reload apparmor
```

`elam sandbox` then says `usable     yes`. A daemon looks once, as it starts, so start one that was running again. Ubuntu 26.04 has the profile on from the start and needs only `bubblewrap`.

A container often refuses user namespaces too, and what it allows is up to whoever starts it. Where the container itself is the wall you want, run a check with `--check-unsandboxed`.

## 14. The scorecard

`elam score` counts, from the log, how each agent and model did in the folder you are in. Here, in `~/code/demo`, after one mock run accepted after one send-back, one checked run whose check never passed, and one that passed its first check and was accepted:

```text
$ elam score
folder ~/code/demo
AGENT        CONVERSATIONS  RUNS  OPEN  STOPPED  ACCEPTED  FIRST TIME  SENT BACK  CHECK: FIRST  LATER   NOT PASSED  REFUSED  COST  TIME
mock/mock-1  3              5     1     0        2 of 2    1 of 2      1          1 of 2        0 of 2  1 of 2      0        -     1s

Cost is what each agent reported, at API prices; a subscription is not billed per run.
Agreement counts only the verdicts put before you that you then decided.
Solved means the attempt passed the task's check, its judge, or both when it had both.
Stopped means its provider stopped the newest run (signed out, plan limit, no credits); it is left out of OPEN, ACCEPTED and SOLVED.
```

The conversation whose check failed waits for you, so it is open and not counted as accepted or not. The mock reports no cost, so the column says "-". A worker with `--judge` adds a table of judges and how often you agreed with their verdicts. `elam score --all` shows every folder, `--since 30` only conversations started in the last 30 days, and the web screen has the same tables under Evals. When a folder has tasks with several attempts, `elam score` adds two tables: every attempt each agent was scheduled for (solved, failed, no result, never started), and each pair of agents on the tasks both were given.

## 15. Several attempts at one task

`elam task run` gives one prompt to several agents at once, one `--try` each, each in a workspace of its own made from the repository's HEAD. Every attempt gets the same check. Here, two mock agents with the check from step 12; with real agents it would be `--try claude:haiku --try claude:opus`:

```text
$ elam task run -C ~/code/demo --try mock --try mock:mock-big --check 'test -f done.txt' --check-unsandboxed '!write done.txt yes'
task tsk_d90b2f8e9496  2 attempts from commit ff81591ceb00 of ~/code/demo
attempt 1  mock  started as ses_cdc91661cbe3 in workspace ws_e81f7177c821
attempt 2  mock/mock-big  started as ses_c18ec33771f6 in workspace ws_8f195620dab3
attempt 2  ended: [review] check passed; 1 changed file to review
attempt 1  ended: [review] check passed; 1 changed file to review

needs you: [task] task settled: 2 of 2 attempts passed their check
#  AGENT          STATE      CHECK  JUDGE  SEND-BACKS  FILES    REFUSED  COST  TIME  ITEM
1  mock/mock-1    to review  pass   -      0           1 +1 -0  0        -     0s    review inb_28a3685408a0
2  mock/mock-big  to review  pass   -      0           1 +1 -0  0        -     0s    review inb_0380277f3e1c
attempt 1: session ses_cdc91661cbe3 in ~/.local/state/elamness/workspaces/ws_e81f7177c821 (branch elam/task-d90b2f8e-1)
attempt 2: session ses_c18ec33771f6 in ~/.local/state/elamness/workspaces/ws_8f195620dab3 (branch elam/task-d90b2f8e-2)

  elam task show tsk_d90b2f8e9496
  elam diff ses_cdc91661cbe3   (attempt 1)
  elam diff ses_c18ec33771f6   (attempt 2)
  elam task accept tsk_d90b2f8e9496 N   (N is one of: 1, 2)
  elam task cancel tsk_d90b2f8e9496   (choose none)

$ elam task accept tsk_d90b2f8e9496 2
tsk_d90b2f8e9496: attempt 2 (mock/mock-big) accepted
passed over: attempt 1
nothing was merged, committed or pushed; every workspace stays as it is:
  attempt 1: ~/.local/state/elamness/workspaces/ws_e81f7177c821 (branch elam/task-d90b2f8e-1)
  attempt 2: ~/.local/state/elamness/workspaces/ws_8f195620dab3 (branch elam/task-d90b2f8e-2)
remove one when you are done with it: elam ws rm WORKSPACE
to land the chosen attempt on your branch: elam land tsk_d90b2f8e9496
```

Each attempt needs a free session, and a judge one more; there is no queue, so a start without enough is refused. Changes you have not committed are in no attempt, and the first lines say so when there are any. An attempt still works alone: `elam send-back` on its review sends just that one back, and the task settles again when it ends. `elam task cancel` stops them all and chooses none.

## 16. Land accepted work

`elam land` puts the work you accepted in step 6 onto your own branch as one commit. It lands the tree you accepted, not the folder as it is now, and builds on the workspace's base:

```text
$ elam land ses_94 -m "Add notes.txt"
landing lnd_e313592c317a: the tree accepted in inb_c84ed0d85af3 of ses_94cffa58a9f5
onto main at 44186aa8d53f in ~/code/demo
landing lnd_e313592c317a  started: 44186aa8d53f is the tip, building on 44186aa8d53f
landing lnd_e313592c317a  ready: a fast-forward to 5627224513fa; check: the conversation has no check
landed: main 44186aa8d53f -> 5627224513fa, a fast-forward

$ git log -1 --format='%s%n%b'
Add notes.txt
Elamness-Session: ses_94cffa58a9f5

$ elam land ses_94
elam: nothing new to land: the accepted work is already in 5627224513fa
```

The default branch is the one checked out in the repository; `--onto BRANCH` names another. With a check (step 12), it runs on the result first unless it already passed on this very tree; `--no-check` skips it. When your branch moved on, the result is a merge, and a conflict comes back as an inbox item with the paths. Your checkout changes only by git's own fast-forward, and your uncommitted changes stay. Nothing is pushed. `elam landings` lists them, and `elam cancel LANDING` stops one still queued or running.

## Where the state lives

Everything is in one directory: `$ELAMNESS_HOME` if set, else `$XDG_STATE_HOME/elamness`, else `~/.local/state/elamness`. It holds the event log (`events.sqlite3`), the API token (`token`), the workspaces, the copies of your folders that diffs are read from (`objects/`), and while a landing's check runs, its checkout (`landings/`). Nothing is sent anywhere. `elam --home DIR ...` uses another directory, and `elam --port N daemon` another port.

## The copies it keeps

To show what a run changed, Elamness copies its folder before and after it. A conversation's copies are deleted 30 days after nothing needs them any more: it has ended, you decided on it, and what you accepted in a workspace was landed. Its diffs can no longer be shown then; the log keeps the rest.

`elam copies ls` shows how much there is and what is still needed, `elam copies keep DAYS` changes the 30 days (`forever` keeps everything), and `elam copies rm -C DIR` deletes a folder's now, except what is still needed. Add `--dry-run` to see first what would go. Insights on the web screen does the same.

## Removing it

1. Remove the workspaces first, so git forgets their worktrees: `elam ws ls`, then `elam ws rm WORKSPACE` for each (`--force` removes one with uncommitted changes, and keeps them on a ref it prints, `refs/elamness/kept/WORKSPACE`; delete it with `git update-ref -d`). Each keeps its `elam/NAME` branch in your repository; delete one with `git branch -D elam/NAME` once you no longer want it.
2. Stop the daemon: `elam stop`. If you set up a service from [running.md](running.md), remove it as that page says, or it starts the daemon again when you log in.
3. Delete the state directory: `rm -rf ~/.local/state/elamness`, or wherever `elam status` said it was.
4. If you used `uv tool install`: `uv tool uninstall elamness`. From a clone, delete the clone.

If you deleted the state directory before removing the workspaces, run `git worktree prune` in each repository you made one from.
