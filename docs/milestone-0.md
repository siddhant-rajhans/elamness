# Milestone 0: core and agents

The first step of the build order: a daemon that runs real agents on the logins a person already has, records what they do, and brings what needs a decision to one place.

This page is a record of milestone 0 as it was on 2026-11-20. Some of its limits were lifted in [milestone 1](milestone-1.md): there is now a diff view with accept and send back, `--grant ssh` passes the ssh agent's socket, and there is a web screen. The test count below is milestone 0's; milestone 1 says how many there are now.

## What is in it

- An append-only event log in SQLite, and state folded from it.
- Sessions for Claude Code, the Codex CLI and a built-in mock agent.
- An inbox: refused tool calls, failed runs, changed files, interrupted runs.
- Approval of a refused call, which resumes the same conversation with one exact rule added.
- Follow-ups, cancelling, and recovery after the daemon stops or is killed.
- Workspaces: a git worktree per task.
- A local HTTP API with a server-sent event stream, and the `elam` command.

## How it was checked

`uv run pytest` runs 206 tests and skips 4. None of the 206 starts a real agent: they use the mock agent, recorded output, and stand-in programs that record how they were called.

- The API tests talk to a real daemon on a loopback port. Three more start the daemon as a separate process and stop it with a signal.
- The Claude Code parser is tested on recorded output from Claude Code 2.1.319: a plain answer, and a run where two tool calls were refused.
- The Codex parser is tested on recorded output from codex-cli 0.160.0 for a plain answer. Its command, patch, MCP and web search events are written by hand from the definitions in Codex's source, because they could not be recorded where this was built.
- The rules in the README's "The rules it keeps" that code could break have tests: the environment allowlist, the checks that keep model names and allow rules from being read as flags, the host, origin and token checks, the allowed roots, the append-only log and the lock on the state directory. Each of these tests was confirmed by removing the rule and seeing the test fail.
- The rules about what the code must never contain, a flag that skips checks or the name of a credential store, are guarded by tests that search the source.

The 4 skipped tests run the real CLIs and are off unless `ELAMNESS_REAL_AGENTS=1` is set.

## Checked against real agents

On 2026-11-20, on Linux with Python 3.11, Claude Code 2.1.319 and codex-cli 0.160.0, each signed in with a subscription:

- Claude Code answered a prompt through Elamness.
- Claude Code was refused a file write. The refusal reached the inbox with the rule `Edit(<that one file>)`. Approving it resumed the same conversation, the file was written, and a review item opened. This was run both through the core directly and through the daemon and `elam`.
- Codex answered a prompt, and then a follow-up in the same conversation, with the sandbox named as read-only both times.

## Not checked against real agents

- Any Codex run that executes a command or edits a file, the `workspace-write` rule, and a command Codex declines. Codex's sandbox could not start inside the container this was built in.
- That a resumed Codex run enforces the sandbox it is given. On resume the sandbox is set with `-c sandbox_mode=...`. Codex accepts that setting on new and resumed runs and rejects a value that is not a sandbox mode, which was checked; a resumed run that then tries to write was not.
- Approval rules for Claude other than a file write: shell commands, reads, web fetches, MCP tools. Checked later: on Claude Code 2.1.352, against a local stand-in for the API, an MCP call approved once went through once and an identical second call was refused, and one approved always went through each time (see A call approved once in [design.md](design.md)).
- Cancelling a real agent mid-run, long runs, and sub-agents.
- Anything on macOS beyond the test suite.

## Known limits

- One person, one machine. The token in the state directory is the only credential.
- A review item says which files changed. There is no diff view and no accept or send back yet.
- A refused shell command gets an exact rule only when it is one simple command. A compound command, a redirect or a command with `*` in it cannot be approved from the inbox. Continue the session with `--allow` and name what to allow.
- Codex has no per-call approval. It is read-only, or it may write in the working directory. A wider sandbox in your own Codex configuration is not used.
- An agent gets your proxy and certificate settings but not your SSH agent, so git over SSH from inside an agent will not find your keys.
- Sessions have no time limit and no spending cap.
- Stopping the daemon stops running agents. They can be continued afterwards.
- Claude Code's own settings apply, including its permission mode. Elamness shows the mode in effect and does not change it, so a mode that asks for nothing means nothing reaches the inbox. Changed later: every run now starts in the default mode, or in a stricter one (plan or dontAsk) that the settings name (see Adapters in [design.md](design.md)).
- Windows is not supported. Changed later: a native port is being written; see [windows.md](windows.md).
- The API and the event fields may still change.

## Not in this milestone, on purpose

Tasks and checks, remote compute, a sandbox around the agent, a web screen, the Agent Client Protocol, API-key credentials, teams, and a plug-in registry. See the build order in the README.

## Next

Milestone 1, inbox and review: show the diff for a review item, accept it or send it back to the agent with a note, and a first web screen on the same API.
