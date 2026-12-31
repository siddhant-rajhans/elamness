# Contributing to Elamness

Bug reports, documentation fixes, test cases and patches are welcome. Start with an
[existing issue](https://github.com/siddhant-rajhans/elamness/issues) or
[open one](https://github.com/siddhant-rajhans/elamness/issues/new/choose) for a bug or idea.
For a first change, try reproducing a bug with the built-in mock agent, improving a
quickstart step or adding a test for a behavior you can reproduce.

Elamness is source-available under its [own licence](LICENSE), and a patch is merged once you
have signed the [contributor agreement](docs/contributor-agreement.md). See
[licence](#licence).

Use the [repository map and rules](AGENTS.md) to find the code for your change.
Follow the [code of conduct](CODE_OF_CONDUCT.md) and report security problems
[privately](SECURITY.md).

## From an idea to a merged change

1. **Say what you want to do.** For a typo or a small fix, go straight to a pull request. For anything larger, open an issue first and wait for a yes, so you do not spend a weekend on something that will not be merged. Issues marked `good first issue` have that yes already.
2. **Fork the repository** and make a branch from `main`; [Set up](#set-up) has the commands.
3. **Make one change per pull request,** with its tests and the docs it makes untrue.
4. **Sign the agreement** in your first pull request: read [docs/contributor-agreement.md](docs/contributor-agreement.md) and add your line to [CONTRIBUTORS.md](CONTRIBUTORS.md).
5. **Open the pull request against `main`** and fill in its form. Siddhant Rajhans reviews every one and decides what is merged. This is one person's project, so an answer can take some days.

You may use coding agents, and Elamness itself is a good way to run them. You answer for what you send: read every line, run the tests yourself, and be able to say why the change is right.

## Set up

You need Git and [uv](https://docs.astral.sh/uv/), which can install Python 3.11 or newer.
Install Node.js to run the web screen's JavaScript tests. Fork the repo and clone your fork.
Replace `YOUR-USERNAME` with your GitHub username.

```bash
git clone https://github.com/YOUR-USERNAME/elamness.git
cd elamness
git switch -c my-change
uv sync --locked
uv run elam --version
```

Try the app with its own state directory and port. Start the daemon from the clone in one terminal.

```bash
uv run elam --home /tmp/elam-dev --port 7500 daemon
```

In a second terminal in the clone, open the web screen and select **Try a free demo run**.
The demo makes a practice project in the development state directory and uses the mock agent.

```bash
uv run elam --home /tmp/elam-dev --port 7500 open
```

In PowerShell, use `"$env:TEMP\elam-dev"` for `--home`. Press Ctrl+C in the daemon terminal
when you are done.

## Run the tests

```bash
uv run pytest                    # all tests, with the mock agent; no real agent starts
uv run ruff check .              # lint
uv run ruff format --check .     # formatting; `uv run ruff format .` fixes it
```

Run a focused test during development, for example
`uv run pytest tests/test_web.py` for changes to the web screen and its local routes.
For a real-browser test, install Chrome and run the Playwright suite:

```bash
uv sync --locked --group browser
ELAMNESS_BROWSER_TESTS=1 uv run pytest tests/test_web_browser.py
```

GitHub Actions runs the default checks on pull requests. The jobs for a push to a tracked
branch depend on the last commit's message.

- Pull requests run the Linux suite on Python 3.11 and 3.14 and the Chrome tests on Linux.
- `[windows]` adds the Windows tests, sandbox and installer jobs to a push.
- `[all checks]` runs the full platform matrix, including the package and desktop smoke tests.
- `[agents]` runs the newest Claude Code and Codex against a stand-in for their models, on all three systems. That also happens by itself every Monday, and spends nothing.

Flag platform-specific changes in your pull request so a maintainer can run those jobs.

The tests of the real sandbox skip on a machine where none can start. CI installs bubblewrap and sets `ELAMNESS_REQUIRE_SANDBOX=1`, so there they fail instead. On Linux run them with a base directory outside `/tmp`, since the sandbox mounts its scratch directory there:

```bash
ELAMNESS_REQUIRE_SANDBOX=1 uv run pytest tests/test_sandbox.py --basetemp ~/elam-test-tmp
```

The tests use the built-in mock agent, recorded output in `tests/fixtures/` and stand-in programs. None needs Claude Code or Codex installed, and none may: a test must pass on a machine with neither. Work only in pytest's temporary directories.

The tests that drive the real CLIs spend a little of a real subscription, so they are off unless you ask for them. Never turn them on in CI.

```bash
ELAMNESS_REAL_AGENTS=1 uv run pytest tests/test_real_agents.py -v
```

## Rules that must keep holding

These are the promises Elamness makes to the person using it. They live in the core, not in settings, so nothing built on top can switch them off:

- Only the vendor's own CLI is started. No code reads, copies or forwards a login or a credential file.
- No adapter passes a flag that skips permission checks or a sandbox, and none makes an agent's permissions wider than the user configured them.
- An approval adds only the rule the person was shown. When no rule matches exactly the call that was refused, there is no rule.
- Values that reach an agent's command line (model, allow rules, session ids) are checked so they cannot be read as flags. The prompt goes on standard input.
- Agents get the environment from `agents/env.py`, never `os.environ`.
- The API binds loopback only and checks host, origin and token before any route. The one exception: a GET of one of the web screen's fixed files needs no token, and still gets the host and origin checks.
- The web screen puts agent text on the page as text only: no HTML sink, no inline script, no file from another origin, and the token never in a URL.
- Agents run only under allowed roots, never in `/` or the home directory.
- Events are only ever appended.
- Commands Elamness runs itself go through `sandbox.py`, as a list of words, and never without a sandbox unless the caller asked for that by name. The one shell is a check's: the person's own command line, given to `/bin/sh -c` (`cmd.exe` on Windows) inside the sandbox, built in `checking.argv` and nowhere else.

## How each rule has a test

Every rule above is guarded by at least one test. The milestone notes say which of them were checked by breaking the rule and seeing the test fail; do the same when you add one. Where to look:

| Rule | Tests |
|---|---|
| The vendor's CLI only; no credential files | `tests/test_rules.py` searches the source for credential stores; the adapter tests check detection keeps only "signed in, yes or no" |
| No flag that skips checks or a sandbox | `tests/test_rules.py` searches the source; `test_the_command_line` in `tests/test_claude_adapter.py` and `tests/test_codex_adapter.py` |
| An approval adds only the rule shown | `test_the_rule_an_approval_would_add` in `tests/test_claude_adapter.py`; `tests/test_working_folder.py`; `tests/test_saved_rules.py` |
| Nothing on the command line reads as a flag | `tests/test_env_and_inputs.py` |
| The environment comes from `agents/env.py` | `tests/test_rules.py`, `tests/test_env_and_inputs.py`, and `test_secrets_in_the_daemon_environment_do_not_reach_agents` in `tests/test_sessions.py` |
| Loopback, host, origin and token | `tests/test_api.py`, `tests/test_web.py`, and the loopback check in `tests/test_rules.py` |
| Agent text is text on the web screen | `tests/test_web.py` and the node tests in `tests/web/` |
| Allowed roots only | `tests/test_sessions.py`, `tests/test_cli.py` |
| Append only | `tests/test_store.py`: the database itself refuses an update or a delete |
| Elamness's own commands in the sandbox | `tests/test_sandbox.py`: the command line and profile, refusing without a sandbox, and the real sandbox, which must run in CI (`ELAMNESS_REQUIRE_SANDBOX=1`); `tests/test_sandbox_windows.py` for the one on Windows; `tests/test_check.py` and `tests/test_check_sandbox.py` for the check; no shell but the check's, in `tests/test_rules.py` |

A change to one of these rules needs its test changed in the same commit, and the reason in the commit message. A pull request that weakens a test without saying why will be asked to.

## Adding an adapter for another agent

An adapter is one small module that knows how to find an agent CLI, start it and read its output. Look at `src/elamness/agents/claude_cli.py` and `codex_cli.py` first.

1. Add `src/elamness/agents/<name>_cli.py` with:
   - `detect()`: is the program installed, its version, and whether it is signed in. Ask the program's own status command and keep only the answer to "signed in, yes or no, and with what kind of login". Never open its credential files.
   - `launch(request)`: the command line, the text for standard input and any extra environment. The prompt goes on standard input. Pass no flag that skips the CLI's permission checks or sandbox.
   - `parser()`: an object fed one output line at a time that returns normalized items: `started`, `message`, `tool_call`, `tool_result`, `denied`, `limits`, `finished`.
2. Register it in `src/elamness/agents/__init__.py`.
3. Record real output from the CLI, run it through `tools/scrub_capture.py`, read the result yourself to make sure nothing private is left, and put it in `tests/fixtures/`.
4. Test the parser on that recording, and test the command line. Say in the test file which shapes were recorded and which were written by hand.
5. If the agent can refuse a call, work out the narrowest rule that would allow exactly that call, or none. Never return a wider one.

[docs/design.md](docs/design.md#adapters) says more about what an adapter must and must not do.

## Changing events

The event log is the only source of truth, and logs written by older versions must keep replaying.

- Adding an event type, or a field to an existing one, is fine.
- Do not change what an existing field means, and do not remove one.
- `State.apply` must tolerate fields it does not know, and fill in a missing field from what an older log can know.
- `tests/fixtures/log_milestone0.jsonl` is a log written by the milestone 0 code. `tests/test_state.py`, `tests/test_plan.py` and `tests/test_saved_rules.py` replay it. Keep them passing, and when you add a field, add a check that an older log still replays without it.

## Style and pull requests

Push your branch to your fork and open a pull request. Link the issue if there is one,
explain the change and list the checks you ran. Include before and after screenshots
for visible changes. If you share logs, remove tokens, private paths and any private source text.

- Type hints everywhere. Docstrings say what a thing is for and why, in plain words. Lines up to 100 characters.
- No em dashes in code, docs or messages.
- A new runtime dependency needs a reason in the pull request. There are three today.
- What the desktop apps hold of others is listed with its licences in `desktop/src-tauri/THIRD-PARTY.txt`. When a Rust package or the sandbox's source changes, run `uv run python tools/gather_licences.py`; `tests/test_licences.py` asks for it.
- Commits: a short imperative subject, then why. No tool or assistant attribution lines.
- Keep the docs true. If a change makes a sentence in `README.md` or `docs/` wrong, fix it in the same pull request.

## Security problems

Do not open a public issue for a security problem. See [SECURITY.md](SECURITY.md).

## Licence

Elamness is licensed under the Elamness License 1.0. See [LICENSE](LICENSE).

Elamness is source-available, not open source: it is free for individuals and small organizations, and larger ones [pay for it](docs/paid-licence.md).

A contribution is taken only with [the contributor agreement](docs/contributor-agreement.md). You keep the copyright in your work and let the owner license it as part of Elamness, under these terms and others, paid licences included. You are credited, not paid. If you do not want that, a good bug report helps just as much.
