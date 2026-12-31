# Working on Elamness

For anyone changing this code, person or agent.

## Commands

```bash
uv sync                          # set up the environment
uv run pytest                    # all tests; no real agent is started
uv run ruff check .              # lint
uv run ruff format .             # format
uv run elam daemon               # run the daemon from the source tree
```

Tests against the real agent CLIs spend a little of a real subscription. They are off unless you set `ELAMNESS_REAL_AGENTS=1`. Do not turn them on in CI.

## Layout

| Path | What it holds |
|---|---|
| `src/elamness/events.py`, `store.py`, `state.py` | event types, the append-only log, state folded from it |
| `src/elamness/sessions.py` | starts agent processes and turns their output into events |
| `src/elamness/procs.py`, `guard.py` | what runs under a run or a check, by process tree and by its mark; the small program that ends it all when the daemon is killed |
| `src/elamness/judging.py`, `planning.py` | what a judge, a planner and a plan's judge are told, and how their answers are read |
| `src/elamness/checking.py` | a check: its setup, how its result is read, and what the worker and the judge are told |
| `src/elamness/asking.py` | whether a run's last message ends by asking the person something |
| `src/elamness/rules.py` | the stored form of allow rules saved for a folder |
| `src/elamness/pricing.py` | list prices with their date, and the estimate of one model call's cost |
| `src/elamness/scorecard.py` | the scorecard, counted from the folded state; nothing is stored for it |
| `src/elamness/sandbox.py`, `protected.py` | the sandbox for commands Elamness runs itself; the protected names it and the Claude adapter share |
| `src/elamness/system/` | what differs between macOS and Linux (`posix.py`) and Windows (`windows.py`): locks, process groups and jobs, finding programs, links, paths in rules |
| `src/elamness/workspaces.py`, `gitinfo.py` | git worktrees, and what changed in a checkout |
| `src/elamness/freezing.py` | freezing any folder before and after a run: a checkout through `gitinfo.py`, any other folder by itself |
| `src/elamness/tasks.py` | a task: one prompt given to several agents at once, when it has settled, and which attempt the person chose |
| `src/elamness/landing.py` | landing accepted work onto the person's branch, one at a time per repository; the one git helper a landing uses |
| `src/elamness/trials.py`, `trialreport.py` | trials of a skill: past tasks run again with it and without it, and what is said of one |
| `src/elamness/skills.py`, `pasttasks.py`, `odds.py` | what a trial stands on: a skill read from disk, the past tasks that can be run again and the copy each run gets, and whether a difference could be luck |
| `src/elamness/copies.py` | the copies of folders that diffs are read from: which are still needed, and deleting the others |
| `src/elamness/core.py` | wires the above together for one state directory |
| `src/elamness/agents/` | one adapter per agent CLI, the environment allowlist, the mock agent |
| `src/elamness/daemon/` | the HTTP API and the daemon's start and stop |
| `src/elamness/web/` | the web screen: one page, its style sheet and ES modules, served by the daemon; `logic.js` holds the logic node tests |
| `src/elamness/setup.py` | what a first run still needs, and the one download: Git for Windows, on a click |
| `src/elamness/demo.py` | the free demo run and the practice project made for it; never in a project of the person's |
| `src/elamness/cli.py`, `render.py` | the `elam` command |
| `tests/` | tests, recorded output in `fixtures/`, node tests of the web screen in `web/` |
| `tools/try_install.py`, `try_desktop.py`, `try_service.py` | what CI does with the built package, the built desktop app and the service examples in docs/running.md |
| `tools/scrub_capture.py` | makes a recorded agent stream safe to commit |
| `tools/make_pictures.py` | makes the README's pictures, from real runs with a scripted model |
| `tools/build_mxc.py` | builds the sandbox for checks on Windows, without its telemetry |
| `tools/build_runtime.py`, `tools/try_installer.py` | what the Windows installer carries, and a run through what it installs |
| `docs/` | design and milestone notes |

## Rules that must keep holding

Each of these is guarded by tests, in `tests/test_rules.py` and beside the code they cover. Keep it that way: a change to one of them needs its test changed in the same commit, and a reason.

- Only the vendor's own CLI is started. No code reads, copies or forwards a login or a credential file.
- No adapter passes a flag that skips permission checks or a sandbox, and none makes an agent's permissions wider than the user configured them.
- An approval adds only the rule the person was shown. When no rule matches exactly the call that was refused, there is no rule.
- Values that reach an agent's command line (model, allow rules, session ids) are checked so they cannot be read as flags. The prompt goes on standard input.
- The only thing fetched from another machine is Git for Windows, in `setup.py`, when the person asks, and it is run only when it matches the hash written there.
- Agents get the environment from `agents/env.py`, never `os.environ`.
- The API binds loopback only and checks host, origin and token before any route. The one exception: a GET of one of the web screen's fixed files needs no token, and still gets the host and origin checks.
- The web screen puts agent text on the page as text only: no HTML sink, no inline script, no file from another origin, and the token never in a URL.
- Everything `elam` and `elamnessd` print goes through `render.terminal_text`, installed on the streams by `main`: hidden and control characters are shown, never acted on. `--json` is plain ASCII. The web screen shows the same characters the same way.
- Agents run only under allowed roots, never in `/` or the home directory.
- Events are only ever appended.
- A cost Elamness works out itself is always shown as an estimate with the date of its prices, what an agent reports is shown as reported, and what is not known is shown as not known, never as zero and never as a subscription.
- Commands Elamness runs itself go through `sandbox.py`, as a list of words, and never without a sandbox unless the caller asked for that by name. Only the person does, and the free demo where there is none: all that its check runs, Elamness wrote. The one shell is a check's: the person's own command line, given to `/bin/sh -c` (`cmd.exe` on Windows) inside the sandbox, built in `checking.argv` and nowhere else.

## Conventions

- **Events.** Adding a type or a field is fine. Do not change what an existing field means: old logs must still replay. `State.apply` must tolerate fields it does not know. An append can fail (`LogNotWritten`, a full disk): stop what runs before recording that it was stopped, and wrap what must follow a recorded end in `SessionManager._or_later`.
- **A new adapter.** Add `agents/<name>_cli.py` with `detect`, `launch` and `parser`; register it in `agents/__init__.py`; record real output, scrub it with `tools/scrub_capture.py`, read the result, and test the parser on it. Say in the test file which shapes were recorded and which were written by hand.
- **Tests.** Use the mock agent or a `FakeAgent` from `tests/helpers.py`. A test must not depend on an agent CLI being installed. Work only in pytest's temporary directories.
- **Dependencies.** A new runtime dependency needs a reason in the pull request.
- **Style.** Type hints everywhere. Docstrings say what a thing is for and why, in plain words. Lines up to 100 characters. No em dashes in code, docs or messages.
- **Commits.** A short imperative subject, then why. No tool or assistant attribution lines.
