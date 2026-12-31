# Milestone 2: tasks and checks

The third stage of the build order in [prd.md](prd.md): a task that finishes when a check the person chose passes. It is being built in pieces; this page says what each holds and how it was checked.

| Piece | State |
|---|---|
| A sandbox for the commands Elamness runs itself | Built; its real-sandbox tests run on CI only |
| Text only on the terminal | Built; its browser test runs on CI only |
| A check that runs after an agent finishes | Built for one conversation; its real-sandbox tests run on CI only |
| The scorecard | Built |
| Several attempts at one task | Built; run with one real agent beside the mock, not yet with two real agents |
| A merge queue: landing accepted work | Built; its real-sandbox tests run on CI only |
| More agents | Not built |

## A sandbox: what is in it

A check runs a command such as `pytest -q` in a folder an agent just wrote to. That command runs the agent's code, as the person, with no permission rule in between. This piece is the wall around it. [design.md](design.md#the-sandbox) says how it is built.

- **Elamness's state directory is out of sight.** The command cannot read the token, the event log or the frozen trees. A folder that is a workspace inside the state directory stays visible; its neighbours do not.
- **It writes only where it should.** The folder, and a scratch directory made for the run with mode 0700, which is its `TMPDIR` and is removed afterwards on every way out. Everything else is read-only.
- **The protected names stay read-only.** `.git`, whether a directory or a worktree's file, and the rest of Claude Code's protected list: `.claude`, `.vscode`, `.envrc`, `.bashrc` and the others. The list lives in one place, `protected.py`, which the Claude adapter reads too.
- **No network by default.** `network=True`, or `--network`, turns it on.
- **On Linux, nothing outlives it.** Its own process namespace, `--die-with-parent` and `--new-session`. It cannot see or signal the daemon, and `/run`, where the session bus and agent sockets live, is empty.
- **Two backends.** bubblewrap on Linux, `sandbox-exec` on macOS with a profile that denies by default.
- **No silent fallback.** With no usable sandbox the run is refused and the reason named. A plain run happens only when asked for by name (`unsandboxed=True`, `--unsandboxed`), and it says so.
- **Found once, and tried.** `detect()` runs `true` inside the sandbox with the same rules a real run gets, so a tool that is installed but cannot start is reported as not usable, with its first line of error.
- **Paths that could break the profile are refused.** A double quote, a backslash, a new line or another control character. Spaces and parentheses work.
- **A way to try it.** `elam sandbox` says what was found and what to install. `elam sandbox run [-C DIR] [--network] [--timeout SECONDS] [--unsandboxed] -- CMD [ARG ...]` runs a command in it and exits with the command's status, 124 on a timeout. Both work without the daemon. `elam status` names the sandbox the daemon found.
- **Output is shown safely.** The command's output is text that an agent controls. `elam sandbox run` prints it through the same text only streams as every other command (see [Text on the terminal](#text-on-the-terminal-what-is-in-it)), so escape sequences are shown and cannot rewrite the terminal.

## How it was checked

`uv run pytest` runs 597 tests and skips 34 where this piece was built: the 18 real-sandbox tests, the fifteen checks against real agents and the browser tests. The new tests are in `tests/test_sandbox.py`, with the commands in `tests/test_cli.py` and two tripwires in `tests/test_rules.py`.

- **The bubblewrap command line** (pure, any machine): a reader that applies the mounts in order, as bubblewrap does, checks what each path shows in the three layouts (folder and state directory apart, the folder inside the state directory, the state directory inside the folder), a workspace's neighbours, a state directory inside a protected one, protected paths present and missing, a worktree's `.git` file, `/run` and `/tmp`, the network on and off, name resolution bound back only with the network, the command after a separator, spaces and parentheses, a state directory reached through a link, and the paths that are refused.
- **The macOS profile** (pure, any machine): deny by default, the read rule in the three layouts, reading a workspace inside the state directory, writes kept out of a state directory inside the folder, the protected names matched in any letter case and also when missing, regular expression characters in the folder's path escaped, no network rules unless asked, the folder kept in place, signals and mach services, balanced parentheses, refused paths.
- **Detection**: a tool that starts, one that is installed but fails with its first error line kept, one that is missing, an unsupported platform, and the cache and its reset. The probe uses the same flags as a real run.
- **Running** (no sandbox needed): refusing without a sandbox, the unsandboxed path, `/` and the home directory refused, an empty standard input, the output cap, a command killed by a signal, the environment being exactly the caller's, a timeout that also stops what the command started, and the scratch directory being private and removed after success, a timeout, an error and a cancel.
- **The real sandbox**, skipped unless `detect()` finds a usable one, and failing instead of skipping with `ELAMNESS_REQUIRE_SANDBOX=1`, which CI sets: a write in the folder works, a write outside fails while reading there works, `.git/config` and `.git/hooks` cannot be written, removed, moved or reached through a hard link, a worktree's `.git` file cannot be replaced, a missing `.claude` is refused on macOS and reported by `appeared` on Linux, the token cannot be read or listed in any of the three layouts, the scratch directory is `TMPDIR` and goes away, a listener on 127.0.0.1 cannot be reached by default and can with the network on, a timeout stops what the command started, the exit code and the output cap. On Linux also: `/run` is empty, the test's own process cannot be signalled, and `/etc/resolv.conf` can be read with the network on. On Linux CI gives pytest a base directory outside `/tmp`, because the sandbox mounts its scratch directory over `/tmp` and a wall tested there would hold even without the wall; the tests refuse to run there under `ELAMNESS_REQUIRE_SANDBOX=1`.
- **The commands**: `elam sandbox` with no sandbox, `elam sandbox run` refusing without one, the unsandboxed run with control characters shown (removed, when this piece was built) and words after `--` kept for the command, a timeout's 124, bad folders, a missing command, `elam status`, and every `elam` command named in the docs appearing in `elam --help`.

These rules were also checked by removing each and seeing a test fail: the mount order, the tmpfs over the state directory, the read-only protected paths, the network switch, the empty `/run`, `--die-with-parent`, the profile's protected names, its letter-case matching, its read and write exclusions of the state directory, its read rule for a workspace, the path refusal, the refusal of linked protected names, and the refusal to run without a sandbox.

## Not checked where it was built

- **The real sandbox tests did not run where this piece was built.** That machine has no bubblewrap, refuses unprivileged user namespaces and is not a Mac, so all 18 of them were skipped. They run on CI, on Linux with bubblewrap installed and on macOS, where skipping is not allowed.
- **The macOS profile has not been run by its author.** It follows the shape of the Codex CLI's public seatbelt profile, which is itself drawn from Chromium's. Its first real run is on CI.
- When this piece was built no check used the sandbox yet. The check that came next does; see [its section](#a-check-not-checked-where-it-was-built).

## Known limits

- **A sandboxed command can still read the person's other files.** Only Elamness's state directory is hidden. Keys, other repositories and anything else the person can read are readable inside. Hiding the state directory and keeping everything else read-only is the design; there is no list of private paths.
- **Its output is text an agent controls.** A check's output can carry instructions meant for whoever reads it next, a judge included.
- **On macOS there is no network at all inside it unless it is turned on, not even loopback.** A test suite that opens a local server fails there. A local socket pair still works.
- **On Linux with the network on, local services on abstract sockets are reachable.** The sandbox then shares the person's network namespace, and an abstract Unix socket is not a file that `/run` hiding can cover.
- **On Linux a protected path that did not exist can be created,** and is only found afterwards with `appeared`. On macOS the profile stops it being created.
- **A protected name that is a symbolic link is refused,** so a folder with such a link cannot be used in the sandbox.
- **Only the names at the top of the folder are guarded.** If `.git/hooks`, or one hook, is a link to a place inside the folder, or git is set to take its hooks from a directory in the repository, that place is as writable as the rest of the folder.
- **A second name for a protected file gets past the guard.** A hard link made before the run, from inside the folder to `.git/config` say, is a writable path to the same file. Nothing looks for one yet.
- **Writes inside the folder are allowed, not reviewed, by this piece.** The check shows what its command changed, but files git ignores, such as a virtual environment, are in no diff.
- **`sandbox-exec` is marked deprecated by Apple,** though it still ships with macOS and other tools rely on it.
- **Inside bubblewrap `TMPDIR` is `/tmp`,** which is the scratch directory, rather than the scratch directory's own path.
- **Unsandboxed runs stop the process group only.** A process that starts its own session can outlive an unsandboxed run.
- **`.git` is read-only, so git commands that write fail inside the sandbox.** A check that needs to commit or fetch will not work.

## Text on the terminal: what is in it

`elam` printed text that agents control (messages, tool inputs, diffs, notes, prompts, titles, plans, verdicts) straight to the terminal. A prompt holding an escape sequence came out of `elam run`, `show`, `log`, `ls` and `diff` with the escape byte intact, so an agent could retitle the window or rewrite earlier lines, for example to hide a refused call. The web screen never had this, since it only makes text nodes. [design.md](design.md#text-on-the-terminal) says how it is built.

- **One filter.** `render.terminal_text` shows what it used to remove. A new line and a tab stay; a carriage return becomes a new line. Other C0 controls and DEL are shown as `^[`, `^G`, `^?`. C1 controls, U+2028, U+2029, every format character (direction overrides and isolates, the tag characters U+E0000 to U+E007F, the byte order mark and the rest) and lone surrogates are shown as `<U+XXXX>`. The zero width joiner and non-joiner stay.
- **One choke point.** `cli.main` puts `sys.stdout` and `sys.stderr` behind wrappers that send every write through the filter, and puts them back afterwards, also on an exception. Every command is covered, argparse's help and errors too, and so is any `print` added later. A carriage return at the end of one write waits for the next, so `print("50%\r")` gives one new line, not two. `elamnessd` does the same, and uvicorn no longer colours its log lines.
- **`--json` is ASCII.** Every printed `json.dumps` uses `ensure_ascii`, so each character outside printable ASCII is an escape. Nothing is lost, and the filter has nothing to change.
- **Shown, not folded away.** `render.short` and the line splitting in `render.py` and `cli.py` show text before they split it, so a form feed, U+0085 or U+2028 is named instead of becoming a space or a line break, and table columns line up with what is printed.
- **The web screen names the same characters.** `visible` in `logic.js` follows the same rules, and `dom.js` passes every string through it before it becomes a text node or a `title`, `aria-label` or `placeholder`. Error messages that `app.js` shows go through it too, and so does the page's `short`, so a separator that counts as a space is named.
- **The event log is unchanged.** It keeps the exact text; only the showing changed.

## Text on the terminal: how it was checked

`uv run pytest` runs 619 tests and skips the same 34 as before where this piece was built. The new tests are in `tests/test_terminal_text.py`, `tests/test_render.py`, a tripwire in `tests/test_rules.py`, and the node tests in `tests/web/`, which pytest runs as one test.

- **The filter**: each C0 control, DEL, each C1 control, the separators, eleven format characters and the whole tag block, the two joiners kept, text in Latin, CJK, Arabic, Hebrew, Cyrillic and Hindi and emoji with skin tones, flags, keycaps and joined families unchanged, lone surrogates, an escape sequence cut across two strings, showing twice changing nothing, and a sweep over every code point that leaves no hidden character.
- **Every command, through a real daemon and the mock agent**: a session whose prompt, messages, written file and so its diff, refused tool input, send-back note, failure message, saved rule, plan task and plan all hold ESC, BEL, U+009B, U+202E, a tag character and DEL. `elam run`, `show`, `log`, `ls`, `inbox`, `diff`, `send-back`, `accept`, `approve`, `plan show`, `rules ls`, `status`, `ws ls` and `sandbox run --unsandboxed` print none of them, and show their visible forms wherever the text appears.
- **The same commands with `--json`**: ASCII only, nothing but printable characters and new lines, it parses, and the parsed text holds the original characters.
- **The streams**: put back after `main` returns, raises, or exits from argparse; standard error and `writelines` filtered; help and argument errors still printed, with an agent's words in an error shown; other attributes passed through; a carriage return held across writes.
- **The tripwire**: no `ensure_ascii=False` in `cli.py`, `main` installs the filter, and `elamnessd` installs it with uvicorn's colours off.
- **The web screen**: node tests for `visible` (the same classes, a tag character read as one code point, not two halves) and for `dom.js` making text nodes and the read attributes visible while a form's value stays as it is. The browser test of markup in a diff now also holds U+202E and checks the page shows `<U+202E>`.
- **Under a terminal**: `elam --help`, an argument error, `elam daemon` and `elamnessd` were run under a pseudo-terminal, and none printed an escape byte. Requests holding escape bytes in the request line and a header were sent to both daemons: uvicorn logs only `Invalid HTTP request received.`, and does not echo what it was sent.

These rules were checked by removing each and seeing a test fail: the stream wrappers in `main`, `ensure_ascii`, and `visible` in `dom.js`.

## Text on the terminal: not checked where it was built

- **The browser test did not run.** That machine has no Playwright; it runs on CI.
- **The error messages `app.js` writes with `textContent` have no test of their own.** They go through `visible`, but no node test shows a hidden character in one.
- **Python 3.14 was not tried.** From 3.14 argparse colours its help; the parsers are made with `color=False` there, which has not been run.

## Text on the terminal: known limits

- **A program that prints the parsed JSON acts on it.** `--json` is ASCII, but `jq -r`, a pager, or a script that prints the agent's text must do its own handling.
- **Text that is shown can still say anything.** A message can hold the words "accepted" on a line of its own. What changed is that it cannot erase or rewrite other lines.
- **Some emoji show their tag characters.** The flags of England, Scotland and Wales are tag sequences, and show as a black flag followed by `<U+E00xx>` names.
- **A tool input is shown as JSON,** where ESC and BEL already read as `\u001b` and `\u0007`, not `^[` and `^G`.
- **Only what goes through Python's streams is covered.** A write to `sys.stdout.buffer` or straight to the file descriptor, which `elam` does not make, would get past it, and so would a traceback printed after `main` has put the streams back. Agents' own processes write to pipes the daemon reads, not to the terminal.
- **The rule for which characters count as format characters comes from each side's Unicode data,** Python's `unicodedata` and the browser's `\p{Cf}`, which can differ by a version for characters added lately.

## A check: what is in it

PRD item 7, for one conversation: a person starts a worker with a command, and the work is done when that command passes. Several attempts and a task object are later pieces; the scorecard came next. [design.md](design.md#the-check) says how it is built.

```bash
elam run claude -w fix-parser --check 'pytest -q' "Make the parser accept empty input"
```

- **After each clean worker run, the check.** The daemon runs the command in the run's folder, inside the sandbox, as `/bin/sh -c COMMAND`: it is the person's own line. Exit status 0 is a pass.
- **A fail goes back to the same conversation** with the command, the exit status (or "timed out after N s") and the end of the output between two marker lines, at most 3 times by default (`--check-send-backs N`, 0 to 10). Then the work comes to the person.
- **A pass is not an accept.** It ends the loop and opens the review item, with the check's result leading its title ("check passed; 2 changed files to review", "check still fails after 3 send-backs; ..."). Nothing is accepted, committed, merged or pushed. A pass that left nothing to look at needs nobody, as a judge's pass does.
- **Only exit status 0 of a command that ran to its end is a pass.** A timeout (`--check-timeout`, default 600 s), a kill, a cancel, a daemon restart, a command that could not start, a sandbox that could not be set up and a missing number are never one.
- **Sandboxed by default.** With no usable sandbox the start of the run is refused with the reason and the way out. `--check-unsandboxed` runs it as the person, and that is stored on the conversation, written into each check event and shown on the review item and in `elam`.
- **The command comes only from the start request.** It is stored on the conversation's first session and every later run inherits it. A follow-up, an approval, a send-back or a plan cannot change it, and nothing an agent writes can.
- **Workers only.** A judge, a planner and a plan's judge never get one. With `--plan`, the check belongs to the worker the plan starts.
- **The base environment only.** Variables passed to the worker with `--grant` or `--pass-env` do not reach the check.
- **A refused call does not stop the check; a failed run does.** A run that ended cleanly with refused calls (a worker that tried to run the check itself, say) is checked anyway. If the check passes, the loop goes on as for any pass, no permission item opens, and the review item lists the refused calls under their own label, not approved. If it does not pass, nothing is sent back: the permission item opens as before, with the check's result on it (`next` is `permission`). After an approval, the continued run is checked as any other. A run that failed gets no check.
- **Turning down a refused call shows what the run had changed.** A run that ends with a refused call opens only the permission item. When that item is denied or dismissed, the review item for the files the run had already changed opens, with the check's result on it when there is one. Before this, those files waited for nobody. This holds with and without a check.
- **The worker is told about the check.** On the first run of the conversation, and for the worker a plan starts, the agent is handed a short note before the person's task: the command, that it is run for it, not to run it itself, and any fixed paths and number rule. The stored prompt stays the person's own words, so the judge, the review and `elam show` see only those. A send-back says the check runs again and not to run it.
- **Fixed paths.** `--fixed PATH` names files or directories that must stay as they were when the conversation started. A change under one sends the work back without running the check (`fixed_changed`), naming the paths. It needs a git checkout and plain relative paths.
- **Before the judge.** With `--judge` as well, the judge is asked only about work whose check passed, and is told so in one short section (never the output). A judge's send-back is followed by the check again. The check and the judge each keep their own count of send-backs.
- **A number.** `--at-least X` and `--at-most X` read the last number on the last line of output that is not empty. Exit status 0 and a number within the bounds pass; no number there is `no_number`.
- **What the check leaves in the folder is its own.** The folder is frozen again after the check. The next run's drift starts from that tree, the judge is shown the worker's diff, and the review item shows the folder as it is, with the paths the check changed under their own label.
- **A protected path that appears during the check stops the loop** (`tampered`), with nothing sent back and the paths named first on the review item.
- **Every way out has an outcome.** A cancel (`elam cancel` on the worker session), a shutdown, a restart, a sandbox that raises, a folder that is gone or an internal error all end with a `check.finished` event and a review item.
- **At most 2 checks run at once**; others wait their turn.
- **Its output is shown as text.** It goes through the same filter as all agent text on the terminal, and through `dom.js` on the web screen.

## A check: how it was checked

`uv run pytest` runs 706 tests and skips 39 where this piece was built: the 22 real-sandbox tests (four of them new), the 16 checks against real agents (one new) and the browser tests. The new tests are in `tests/test_check.py` and `tests/test_check_sandbox.py`, with one each in `tests/test_terminal_text.py`, `tests/test_rules.py` and `tests/test_real_agents.py`, and node tests in `tests/web/`.

- **The setup**: every field and its refusals, the fixed paths that are refused (absolute, `..`, `.`, empty parts, pattern characters, a backslash, a control character), the number read from the last line, the order results are decided in (a timeout is a timeout even with status 0; status 124 without one is a fail), and the send-back text with its random marker word.
- **The loop, with the mock agent and real small shell commands**: a pass that opens the review and leaves the checkout as it was, a pass with nothing to look at, a fail then a pass (the failing check prints a line the mock acts on), the cap and a person's send-back giving it back, each result kind, a timeout reported with status 0, a protected path made by the check, a sandbox that raises, a folder removed while its check waits for a slot, an internal error in two places, refused calls with a passing check (with and without a judge: a review item that lists them, no permission item) and with a failing check (the permission item with the check on it, nothing sent back, and the check on the run after the approval), a protected path beside a refused call, no check after a failed run.
- **With a judge**: the check first and a fail never reaching the judge, a judge's send-back followed by the check, the two caps counted apart, and a check that writes a file git does not ignore with a judge after it: the verdict is kept, the review shows the file under its own label, and the next run reports no drift.
- **Who gets a check**: refused for a judge and a planner, absent on a judge started for a checked worker, present on the worker a plan starts and absent on the planner and the plan's judge, inherited by every continuation and not changed by a later request.
- **The environment**: a variable passed to the worker does not reach the check.
- **Fixed paths**: changed (not run, sent back, then the cap), left alone, a folder inside a checkout, refused without a checkout, and frozen trees that cannot be read giving an error.
- **Numbers**: within, below, above, between, none, and a good number with a failing status.
- **The sandbox**: refusing the start without one, and the default with `detect` reporting a sandbox and `sandbox.run` replaced, which shows the command line, the base environment, the state directory and the sandbox's name on both events and the review item.
- **Stopping**: a cancel that stops the check's command, a follow-up refused while a check runs, a shutdown, a restart that finds a check with no end, and a third check waiting for one of two slots.
- **Old logs**: the milestone 0 log replays with no checks, and an end with no start or twice still folds.
- **Through the daemon**: `elam run` following a check through fail, send-back and pass, `elam show`, the options that need `--check`, the refusal without a sandbox, `elam cancel` on a check, and the API's plain 4xx answers.
- **The note to the agent**: the agent is handed it with the command, the fixed paths and the number rule while the stored prompt is the person's, the task's last line stays the result, a send-back does not repeat it, a judge's task has none, and a planned worker gets it.
- **Text**: a check's output with an escape sequence, a direction override and a tag character reaches no terminal raw in `elam run`, `show`, `log` and `inbox`; the web screen's review card and event lines show it as text, with the hidden characters named.
- **The real sandbox** (`tests/test_check_sandbox.py`, skipped here, run on CI): a check that passes inside it, one that cannot read the state directory, one that cannot plant a git hook, and a protected path made by a check.

These rules were also checked by removing each and seeing a test fail: a pass opening the review, the timeout and the exit status in the result, the sandbox by default and the refusal at the start, the check coming only from the start request, workers only, the base environment, the check after a refused call and the permission item when it fails, the fixed paths, the check before the judge, the two caps counted apart, the random word in the markers, the protected paths after the check, old logs replaying, and the catch-all that ends a broken check.

## A check: checked against a real agent

On Linux with Claude Code 2.1.319 on Haiku, through the daemon and `elam`, in workspaces, each with `--check 'python3 check_calc.py' --check-unsandboxed`. The check imported the worker's file and called two functions; the task named only one.

- **The first run found a flaw, which is fixed.** The worker wrote the file, the check failed and the failure went back. The worker then fixed the file and tried to run the check command itself. Claude Code refused that call, the run ended with a refused call, and as first built no check ran: the person got a permission item that could not be approved, though the work would have passed. A refused call no longer stops the check, and the worker is now told at the start that the check is run for it.
- **Fail, sent back, pass, with nobody stepping in.** The same task again: the check failed and went back; the worker answered with a question and changed nothing, so the check failed again and went back a second time; the worker then added the missing function and said it had not run the check, as asked; the check passed and the review item read "check passed; 1 changed file to review". Three worker runs, under two cents at API prices.
- **A refused call beside a passing check.** The worker wrote the file and was refused a `touch` command it had been told to run. The check ran anyway and passed, no permission item opened, and the review item read "check passed; 1 changed file to review; 1 refused call, not approved" with the refused call listed.
- **The note stays out of the record.** `elam show` printed the person's prompt as they wrote it, without the note the agent was handed.
- **The opt-in test** `test_a_claude_worker_is_sent_back_by_a_check_until_it_passes` in `tests/test_real_agents.py` passed.

## A check: not checked where it was built

- **A sandboxed check has not been run with a real agent.** The machine this was built on has no sandbox (no bubblewrap, no unprivileged user namespaces, not a Mac), so the four real-sandbox check tests were skipped there and every real run below used `--check-unsandboxed`. Their first sandboxed run is on CI, with the mock agent.
- **The web screen's check display has not been seen in a real browser**; the node tests drive it on a stand-in page.

## A check: known limits

- **A check is a grant.** It runs what the worker wrote, as the person, inside the sandbox. With `--check-unsandboxed` it runs with no wall at all, and can do anything the person can, the token included.
- **A fixed path is compared with the conversation's first frozen tree.** For runs whose copies were deleted, the names of the files in the log are used; when a run changed more files than the log names, the check ends in `error`. What a check itself writes under a fixed path counts as a change on the next run, and files git ignores under it are not seen.
- **`elam run` exits 0 when the check still fails at the cap**, as it does for any review item; the item's title says so.
- **The judge's diff after a second round includes what an earlier check left**, since the worker's next run starts from that folder. The review labels those paths; the judge's prompt does not.
- **Finding the sandbox can block the daemon once.** The first start with a check asks for it, and the API looks for it off the event loop first, but a check that starts after a restart, before anything else asked, finds it on the loop.
- **A worker that answers a failed check with a question uses up a send-back.** Seen in a real run: the worker asked instead of fixing, changed nothing, and the check failed again. When the loop ends, the review shows what the worker asked.
- **Files the check itself leaves behind are in the diff unless git ignores them,** listed as changed by the check. Seen in a real run: `__pycache__` in a repository that did not ignore it.
- **A refused call beside a passing check is shown, not approved.** Accepting the review allows nothing; to allow the call, continue the conversation and name it.
- **A follow-up waits for a running check**: `elam continue` on a conversation whose check runs is refused until it ends.
- **A check belongs to one conversation.** A task with several attempts gives each attempt the same check; see [Several attempts](#several-attempts-what-is-in-it).


## The scorecard: what is in it

PRD item 8: keep score per repository. Which program and model passed, at what cost, and how often each judge agreed with the person. [design.md](design.md#the-scorecard) says how it is counted.

```bash
elam score            # the folder you are in
elam score --all      # every folder
elam score --since 30 # only conversations started in the last 30 days
```

- **Read from the log.** `scorecard.py` is a pure function from the folded state. Nothing is stored for it, no event was added and nothing is written, so a log written before it gives a scorecard too.
- **One unit, a conversation.** A worker's first run and every run that continues it, grouped by folder with the key saved rules use (a workspace counts as its source repository), and inside a folder by agent: the harness and the model the agent reported, or the one asked for when it reported none.
- **For each agent:** conversations and the worker runs in them; conversations you accepted, how many of those you accepted without ever sending them back, and how many times you sent work back; of the conversations that had a check, how many passed on the first check, how many later and how many have not passed; refused calls; cost as the agent reported it, at API prices; and time, the sum of each run's start to end.
- **Only a person's decision counts,** once, on the review item it was made on. A review the daemon closed itself (superseded) is not a decision, and approving a refused call is not an accept.
- **Open is open.** A conversation with a run, a judge or a check still working, or with any item still open, is shown as open and not counted as accepted or not accepted.
- **For each judge:** the verdicts it gave, with any it could not give shown apart; how often it agreed with you, over only the verdicts put before you that you then decided (a pass you accepted or a revise you sent back agrees; a pass you sent back or a revise you accepted does not); and its cost.
- **Planners and plan judges are not workers.** They are left out of the agent rows, and their cost is one line per folder when it is not zero.
- **Counts, never percentages.** "3 of 4", and "-" where a column has nothing to say.
- **Three surfaces, one set of numbers.** `elam score [-C DIR] [--all] [--since DAYS]`, `GET /v1/scorecard` with `cwd`, `all` and `since` behind the same token, host and origin checks as every `/v1` route, and a Scorecard tab on the web screen. `--json` prints the route's answer, in ASCII.
- **Agent text is shown as text.** A model name goes through the filter on `elam`'s output, and onto the page through `dom.js` as a text node.

## The scorecard: how it was checked

`uv run pytest` runs 725 tests and skips 39 where this piece was built, the same 39 as before. The new tests are in `tests/test_scorecard.py`, with node tests in `tests/web/`.

- **Counting, on logs written by hand with the times each test needs:** two agents in one folder, with cost (some runs reporting none) and time; the model reported against the one asked for; a workspace, a run given the worktree's path, and the source repository counted as one folder, with another folder apart; accepted the first time, accepted after two send-backs, accepted after a judge's send-back only (still the first time), denied, and a refused call approved (not an accept), with each send-back counted once; a review closed as superseded and an "approve" written by the system, neither counted; checks passed first, later and never, and "-" without a check; a judge that agrees and disagrees on passes and revises, a verdict whose review was superseded, a verdict that could not be read, a pass with nothing to show, and judge cost; an old verdict with none of its judge fields, named from the worker's judge setup; planners and plan judges as one cost line and not workers; conversations open because a run, an item, a check or a judge is still going, or because a follow-up waits after an accept; `--since` with a continuation run late staying with its conversation; one folder and all; the state unchanged after counting; and the milestone 0 log.
- **Through the daemon, with the mock agent:** `elam score` from the repository, from a subdirectory of it and from a workspace's worktree printing the same scorecard; `--all`; `--since`; `--json` equal to the route's answer and ASCII; a model name holding an escape sequence, BEL, U+202E and a tag character, shown by name in `elam score` and kept exactly in `--json`; the route writing nothing and answering plain 400s for a missing folder and a bad `since`; the route's token, host and origin checks (also covered by the test over every `/v1` route); and `score` in `elam --help`, with `-C` and `--all` refused together.
- **The web screen:** node tests for the cell words ("3 of 4", "-", cost with the runs that reported none, time), and the Scorecard tab on the stand-in page: the request, both tables, the planning line, the notes, hidden characters in a model name shown as text, and choosing a time asking again with it.

These rules were also checked by removing each and seeing a test fail: nothing written by the route, the state left as it was, counts rather than percentages (in Python and in `logic.js`), "-" for an empty column, judges and planners kept out of the worker rows, only a person's decision counted, each send-back counted once, open conversations (a running check among them), the filter on the terminal (by printing around it), text nodes on the page, old verdicts and old sessions without `checkout`, and `--json` through `json_text`.

## The scorecard: not checked where it was built

- **One real run only.** By hand, through the daemon and `elam`: three conversations with the mock agent (one accepted at once, one accepted after a send-back, one whose check passed on its second try) and one with Claude Code on Haiku as worker, Haiku as judge and a check. `elam score` gave the mock 3 conversations, 5 runs, accepted 3 of 3, first time 2 of 3, sent back 1, check first 0 of 1 and later 1 of 1; it gave the real agent its reported model, 1 of 1 in each column, and the cost it reported; and it gave the judge 1 verdict, put to the person, agreed 1 of 1, with its own cost. `elam --json score` parsed and was ASCII. Two different real agents side by side, and a judge that disagrees with the person, have not been seen in a real run.
- **The Scorecard tab has not been seen in a real browser**; the node tests drive it on a stand-in page.

## The scorecard: known limits

- **Cost is what each agent reports, and may be missing.** The mock and some agent versions report none; the cell then says "-", or how many runs did report. It is a price at API rates, not what a subscription is billed.
- **Agreement only covers verdicts you saw and decided.** A judge's pass with nothing to show, a revise it sent back itself, and a verdict whose review was replaced or dismissed say nothing about agreement.
- **A folder is known by its path.** A moved or renamed repository starts a new scorecard, and a folder is keyed as the log recorded it, without looking at the disk: a run given a worktree's path through a link to the state directory may be counted under the worktree instead of its repository.
- **`--since` filters whole conversations** by when their first run started. A verdict or a check has no time of its own in the folded state, so a late run of an old conversation is not counted on its own.
- **"Accepted" is out of every conversation that is not open,** including one that changed nothing and so never reached a review: such a run reads as "0 of 1".
- **An agent that never reports a model is filed under the model it was asked for.** A run that fails before it starts can sit on a row of its own, `claude/haiku` beside `claude/claude-haiku-...`, and so can a judge that could not start.
- **Time runs from when a run was created to when it ended,** so it includes the agent's own start-up.
- **The scorecard does not compare the attempts of one task.** Each attempt counts as a conversation of its own; `elam task show` is where they are side by side.
- **The terminal table is wide,** thirteen columns; `--json` or the web screen read better on a narrow terminal.


## Several attempts: what is in it

PRD item 7 says a task finishes "by a check the person chooses ... with several attempts". The check was built first, for one conversation. This piece gives one task to several agents at once, each in a workspace of its own, and the person picks one. [design.md](design.md#the-task) says how it is built.

```bash
elam task run -C REPO --try claude:haiku --try claude:opus --check 'pytest -q' "Fix the parser"
elam task ls
elam task show TASK
elam task accept TASK 2
elam task cancel TASK
```

- **An attempt is an ordinary conversation.** Each `--try HARNESS[:MODEL]` starts one worker with the task's prompt and the task's check, judge, allow rules and grants. The check's send-backs, the judge, refused calls and review items all work per attempt, as they do for `elam run`. The same agent may be given twice.
- **A workspace of its own, from one commit.** The repository's HEAD is read once, and every attempt's workspace is made from that commit, which is recorded on the task. Changes not committed are in no attempt. `elam task run` says so in its first lines when the repository has any, and the task's data carries `dirty` and how many paths.
- **No queue.** A task needs a free session for every attempt, and one more when it has a judge. With too few, the start is refused with the numbers, before any workspace is made. At most `max_active - 1` attempts (3 with the default of 4 sessions), and at least 2: one attempt is `elam run`. Everything else a start could refuse (an unknown agent, a model name, the prompt, the check and its sandbox, the judge, allow rules, variables, a folder outside the allowed roots, a folder with no git commit) is checked first too, so a refusal makes nothing.
- **An attempt that cannot start still shows.** If its workspace cannot be made, or its agent refuses the start after the workspace was made, it is recorded as an attempt that failed to start, with the reason, and the task can still settle.
- **Attempts never meet.** No shared folder, no message between them, and nothing in an attempt's prompt, stored or handed to the agent, says there is a task or other attempts. An attempt is handed exactly what `elam run` with the same check would hand it.
- **Settled.** A task is settled when no attempt is still working: each attempt's newest run, its check and its judge have ended. An attempt waiting on a permission item, or ended in a failed item, counts as settled, so one stuck attempt cannot hide the others. A run whose judge is about to be asked counts as working.
- **One task item.** When the task settles, one inbox item of kind `task` opens. Its title says how many attempts passed their check, their judge, or both when both are set ("task settled: 1 of 2 attempts passed their check"). Its data and detail compare the attempts: number, agent, state, the newest check's result and number, the newest verdict, send-backs used, files changed with lines added and removed, refused calls, cost, time, the attempt's open item, its workspace and its session.
- **Settling again.** Sending an attempt back, approving its refused call or continuing it means the task is not settled any more. When it settles again the daemon closes the older task item (`superseded`) and opens a new one. The same happens when an attempt's open items change while the task is settled: turning down a refused call opens the review that run left, and the new task item offers to accept it.
- **Picking one.** `elam task accept TASK N` accepts attempt N's open review item exactly as `elam accept` would. Every other attempt's open items (review, permission, failed or interrupted) are resolved with a new decision, `passed_over`, made by the person, and the task item is resolved and the task closed with attempt N recorded. It is refused while any attempt is still working, for an attempt with no open review, and for a task already closed, so at most one attempt is ever accepted through a task.
- **A task deletes, merges, commits and pushes nothing.** Every workspace and its branch stays as it is; `elam task accept` and `elam task cancel` list where. Landing the chosen attempt is a separate request a person makes: `elam land TASK` ([Landing](#landing-what-is-in-it)).
- **One attempt at a time, too.** A person can still act on an attempt through its own items: `elam send-back`, `elam approve`, `elam accept`. Accepting an attempt's review that way does not close the task; `elam accept` says so and prints `elam task accept TASK N`, which then takes that attempt as long as nothing ran in it since.
- **Cancel.** `elam task cancel TASK` stops each attempt's running run, check and judge, resolves what is then open as `passed_over`, resolves the task item if there is one, and closes the task with nothing chosen.
- **Restart.** After a daemon restart, running attempts are interrupted as any session is, and the task settles from what the log holds. An attempt the old daemon never got to start is recorded as failed to start.
- **`passed_over` in the scorecard.** It is a person's decision. A conversation passed over counts as not accepted, and never as sent back.
- **Surfaces.** Events `task.created`, `task.attempt_started`, `task.settled` and `task.closed`, with the task id on each; `session.created` carries `task_id` and `attempt`. `elam task run|ls|show|accept|cancel`, the task item in `elam inbox`, and the API routes `POST /v1/tasks`, `GET /v1/tasks`, `GET /v1/tasks/{id}`, `POST /v1/tasks/{id}/accept` and `POST /v1/tasks/{id}/cancel`, behind the same checks as every `/v1` route. On the web screen, the task item in the inbox shows the comparison with an accept button for each attempt that has an open review, and a task's page shows the same. A task item cannot be resolved through `POST /v1/inbox/{id}/resolve`; the answer names the task commands.
- **Agent text is shown as text.** A model name an agent reported, an error and every other cell reach the terminal through the output filter and the page as text nodes.

## Several attempts: how it was checked

`uv run pytest` runs 764 tests and skips 39 where this piece was built, the same 39 as before. The new tests are in `tests/test_tasks.py`, with one in `tests/test_scorecard.py` and node tests in `tests/web/`.

- **Starting**: three attempts from one commit, each in its own workspace and branch, each session carrying the task and its number; the commit read once even when the person commits while the task starts; a continuation carrying its attempt; uncommitted changes in no attempt and recorded.
- **Refusals that make nothing**: one attempt, more than the cap, an unknown agent, a bad model name, an empty prompt, an unknown judge, a check with no sandbox, a variable that is not set, a folder with no commit, a folder outside git; the slot arithmetic with one and two sessions already running, with and without a judge; five attempts allowed with six sessions.
- **Settling**: two attempts where one passes its check and one does not; one waiting on a permission item while the other still works (no task item until it ends); one that fails; one whose agent refuses the start; send-backs by a check and a judge with the task settling once; a run whose judge is about to start, with and without a check, never settling the task early; sending one attempt back and the task settling again with the older item superseded; turning down a refused call on a settled task giving a new task item with that attempt's review.
- **Choosing**: accepting one of three (its review approved by the person, the other two passed over, the task item resolved, nothing open), accepting twice and cancelling after refused, an attempt with no open review refused, an attempt the person had already accepted directly, choosing while another attempt works refused, and the repository, its HEAD, its branches and every workspace left as they were.
- **Cancel**: while one attempt's agent runs and the other's check runs; both stopped, the review the stopped check opened passed over, no task item, the workspaces kept.
- **Restart**: running attempts interrupted by a daemon that stopped without a word, the task item opened by the next daemon from the log, a task whose attempts never started recorded as failed to start, and a second restart opening nothing new.
- **The prompt**: what each attempt's agent is handed equals what `elam run` with the same check hands it; neither it nor the stored prompt names the task, an attempt or another attempt's workspace or session.
- **Old logs and `elam log`**: a line for each task event; the milestone 0 log replays with no tasks and no task fields, `passed_over` folds as a resolved decision that is not an accept, and a task event for a task the log never created folds to nothing.
- **The scorecard**: a conversation accepted, continued and then passed over counts as not accepted; one passed over while it waited on a permission is not counted as sent back.
- **Through the daemon**: `elam task run` following two attempts to the comparison, with the uncommitted-changes note first, a line as each attempt starts and ends, the table and the commands; `elam task ls` and `show`; the task item in `elam inbox` and refused by `elam accept`; `elam accept` on an attempt's review saying the task stays open; `elam task accept` and a second accept refused; the API's plain 4xx answers for bad bodies and missing tasks; a model name with an escape sequence and a direction override shown by name in `elam task run`, `show` and `inbox` and kept exactly in `--json`.
- **The web screen**: node tests for the comparison's cells, the task item's buttons (one accept per attempt with a review, never a resolve), the task's status words, and on the stand-in page the task card's table with hidden characters named, its accept posting to the task, and the task's page.

These rules were also checked by removing each and seeing a test fail: one commit for every attempt, the slot for a judge, passing the others over, refusing a task already closed, refusing to choose while an attempt works, counting a run whose judge is on its way as working, looking at the tasks only after the step that wrote an event is done, a continuation carrying its task in its event, superseding the older task item, the task item refused by the inbox route, stopping a running check on cancel, and `passed_over` in the scorecard.

## Several attempts: not checked where it was built

- **One real run, with one real agent.** By hand, through the daemon and `elam`: `elam task run --try claude:haiku --try mock --check 'test -f hello.txt' --check-unsandboxed --check-send-backs 0`. Both attempts started from the same commit in workspaces of their own. Claude Code on Haiku wrote the file and its check passed; the mock changed nothing and its check failed. The task item read "task settled: 1 of 2 attempts passed their check" with both rows. `elam task accept TASK 1` accepted the first, passed the second over as a decision by the person, and closed the task; a second accept was refused; `elam score` then gave the real agent 1 of 1 accepted and the mock 0 of 1, with no send-back. Two different real agents on one task have not been run: Codex cannot be a worker on the machine this was built on.
- **The web screen's task card and page have not been seen in a real browser**; the node tests drive them on a stand-in page.

## Several attempts: known limits

- **No queue.** A task starts only when there is a free session for every attempt, and one more for a judge, at that moment.
- **Cost multiplies with attempts.** Three attempts spend about three times what one does, and a judge reads each.
- **Workspaces of attempts that were not chosen stay** until the person removes them with `elam ws rm`. So does the chosen one, landed or not.
- **Nothing compares the attempts for the person beyond the table.** No judge picks among them, and the files column counts files, not quality.
- **Attempts share the repository's refs.** Worktrees of one repository see each other's branches, so an attempt that runs `git branch` can see the other attempts' branch names, though not their uncommitted work.
- **A judge on its way when a task is cancelled still starts.** The judge's hand-off waits on reading the diff; a cancel in that moment does not reach it, so it runs, and its review opens on a closed task.
- **A cell shows the newest check and verdict of the conversation**, even when a later run, sent back by the person, ended without one.
- **Cost and time count the attempt's worker runs only.** A judge's cost is in the scorecard's judge rows.


## Landing: what is in it

PRD stage 3 lists "a merge queue". Until now a person who accepted an agent's work still merged it by hand. This piece lands it: the accepted work goes onto a branch of the person's own repository as one commit, after the conversation's check passed on the result, one landing at a time per repository. [design.md](design.md#landing) says how it is built.

```bash
elam land SESSION                 # onto the branch checked out in the workspace's repository
elam land SESSION --onto main -m "Parser accepts empty input"
elam land TASK                    # the attempt chosen through the task
elam landings                     # queued, running and recent ones
elam landings LANDING             # one in full, with the check's output
elam cancel LANDING
```

- **Only a person lands.** `POST /v1/landings`, behind the same checks as every `/v1` route, recorded with actor `user`. No judge, check, plan, task step or agent event starts one.
- **What can be landed.** A conversation that ran in a workspace, with a review a person accepted with a frozen tree. A task id means the attempt accepted through the task. Refused at the request, with the reason and nothing recorded: not in a workspace, nothing accepted, an accepted review that left files out for their size (named), a repository that is gone, changes no review covered, nothing new, and a wrong target.
- **It lands what was accepted.** The commit's tree is exactly the accepted tree. Work done after the accept is not landed, and the answer says how many later runs there were. A file the check wrote that git does not ignore is in the accepted tree, so it lands, and the answer names such paths. A landing never reads or changes the workspace's folder, index or branch, and works after the workspace was removed.
- **It builds on what this workspace landed last** (from any of its conversations, while the repository still has that commit), else on the workspace's base. Everything between that commit's tree and the accepted tree must have been in this conversation's accepted reviews; otherwise it is refused with up to 20 paths that differ. So a second conversation in a workspace lands once the first one's work was landed and nothing changed in between.
- **One commit.** `commit-tree` with the person's message, or the first line of what they asked for without control or format characters, cut at 72, then `Elamness-Session: ROOT`. That line is from the first prompt they wrote since the conversation's last landing, or the newest one they wrote when there is none since; a send-back's text is never used. Author and committer by git's own identity rules; with none, the landing ends in `error` with git's words. It is never signed. The accepted tree's objects that the repository lacks are copied into its object store first; until a landing, nothing of Elamness's is written there.
- **The target.** `--onto BRANCH`, a local branch, else the branch checked out in the repository when asked. Refused: a detached HEAD with no `--onto`, a name that is not a local branch, an `elam/` branch, a target whose checkout a session is working in or a conversation's check is still running in, a branch in the middle of a rebase in some checkout (git lists that checkout as detached, would refuse to finish the rebase once the branch moved, and would put the branch back without the landed commit if the rebase were aborted), and a target that does not contain the workspace's base, since landing there would carry other commits along. All of it is looked at again when a queued landing starts, and the checkout, the rebase and the tip once more before the move.
- **Fast-forward or merge.** The target's tip is read once at the start. If it is an ancestor of the commit, the result is the commit; otherwise a merge made with `merge-tree --write-tree`, without a checkout: a conflict ends with up to 100 paths, a merge that changes nothing ends as `nothing`, and a clean one gives a merge commit, "Land NAME into TARGET".
- **The check on the result.** When the conversation has a check and the person did not say `--no-check`: with no merge, and the newest finished check a pass whose recorded tree is the accepted tree, it is not run again and the landing says "already passed on this tree". Otherwise the result is checked out under the state directory and the conversation's command runs there, in the sandbox unless the conversation's check said otherwise, sharing the limit of two checks at a time. Only a pass goes on; anything else ends as `check_failed` with the output. The checkout is removed on every way out.
- **Moving the branch.** Only now, and only if its tip is still the one read at the start (`target_moved` otherwise). Where the target is checked out, by `git merge --ff-only` there: git's refusal, most often for the person's uncommitted changes in the way, ends it as `blocked` with git's lines, and other uncommitted changes stay. The checkout is asked which branch it is on once more right before, and one that left the target ends the landing in `error`. Checked out nowhere, by `update-ref` with the old tip. The target is read back afterwards.
- **One at a time per repository**, keyed by the git common directory, in the order asked; others wait as `queued`. Landings of different repositories do not wait for each other.
- **Cancel, stop, restart.** `elam cancel LANDING` removes a queued one or stops a running one with its check; once the branch is moving it is too late, and the answer says it landed. A stop ends queued and running landings as `interrupted`, and none is picked up again by itself. `landing.prepared` is recorded just before the move and `landing.finished` after it; at the next start a prepared landing whose result the target holds (at its tip or below a commit made on top) is finished as `landed`, every other as `interrupted`.
- **The inbox.** `conflict`, `check_failed`, `target_moved`, `blocked`, `error` and `interrupted` each open one item of kind `landing` on the conversation, with the reason in its title and the paths, git's lines or the check's output in its detail. It can only be dismissed; the daemon closes it when the conversation is landed again. It is not a review or a permission item: a task's rows and pass-over, the scorecard and the web inbox leave it out or show it as what it is.
- **Git, one way.** Every git command goes through one helper with a fixed list of subcommands, hooks switched off, no stash, no prompt, the base environment, no shell and a timeout. A landing never pushes, fetches, names a remote, resets, switches, stashes, rebases or cleans, and moves no ref but the target, forward.
- **Surfaces.** Events `landing.requested`, `landing.started`, `landing.prepared` and `landing.finished`; `elam land`, `elam landings`, `elam cancel LANDING`, and one line in `elam show`; `POST /v1/landings`, `GET /v1/landings`, `GET /v1/landings/{id}`, `POST /v1/landings/{id}/cancel`. On the web screen the landing item shows as text with a dismiss button, and a conversation shows its latest landing in one line. No button starts a landing yet: the page cannot show which branch it would change before the click.

## Landing: how it was checked

`uv run pytest` runs 830 tests and skips 42 where this piece was built: the 39 skipped before and the three real-sandbox tests of this piece. The new tests are in `tests/test_landing.py` and `tests/test_landing_sandbox.py`, with three tripwires in `tests/test_rules.py` and node tests in `tests/web/`. Every test uses real git in pytest's temporary directories, the mock agent and real small shell commands as checks; each repository has its own identity, and HOME and XDG_CONFIG_HOME point at an empty directory, so no global git configuration decides a test.

- **Landing**: a fast-forward (the tree, the parent, the message and trailer, the author, the person's checkout updated by git); the folder changed by a later run and by hand after the accept and not landed, with the workspace's folder and branch untouched; a removed workspace; a task's chosen attempt; a merge with its two parents and message; a conflict with its path; a merge that changes nothing; a git older than 2.38 (stubbed) with a merge needed, and a fast-forward that still works; no git identity; the commit's subject after a follow-up and a send-back: the follow-up's first line, never the send-back's text.
- **Refusals that record nothing**: nothing accepted, not in a workspace, skipped files, a branch that does not exist, an `elam/` branch, names that read as options, an empty message or one with NUL, an unknown session, neither id, a detached HEAD, a repository moved away, a target where a session works, a target where a conversation's check is still running, a branch stopped in the middle of a rebase (and landed once the rebase is aborted), a target without the workspace's base, changes made in the workspace before the conversation began (named), a second conversation before the first landed, and nothing new; a task with no accepted attempt and an unknown task.
- **The check**: not run again when it passed on the accepted tree, and run again when the newest failed, when its tree was not recorded, and when a merge was needed; passing on the workspace's tree and failing once merged, and the reverse; `--no-check`; a timeout; a sandbox that cannot start.
- **The checkout**: unrelated uncommitted changes and untracked files kept; an untracked file in the way giving `blocked` with git's line and the file as it was; a target checked out nowhere moved by its ref with the checkout untouched; a target whose checkout directory is gone; a worktree listing that fails, refused at the request and ending in `error` before the move; a checkout that left the target, not fast-forwarded even when its own branch could be; with `merge.autoStash` set, the person's edit neither stashed nor touched.
- **Hooks**: `post-checkout`, `post-merge`, `pre-merge-commit` and `reference-transaction` set in the repository and seen to run for git itself, and none run during a merge with a check, a fast-forward in the checkout, and an `update-ref`.
- **The queue**: two landings on one repository (the second queued, then seeing the first's result as its tip and merging onto it), and two on different repositories (one finishing while the other's check waits); a second landing of one conversation after a follow-up was accepted, building on the first after a fast-forward and after a merge; the first landed commit removed from the repository, falling back to the base.
- **Cancel, stop and restart**: cancel while queued and while the check runs, a second cancel refused, a cancel after the landing landed answered "too late ... already landed"; a target moved by the check itself; a stop with one landing in its check and one queued, both `interrupted` with their items, nothing moved and no checkout left; a restart after `landing.prepared` with the branch moved and a commit on top (`landed`), after `landing.prepared` with the branch not moved, and after `landing.started` alone (both `interrupted`), with a leftover checkout and a stray directory removed.
- **The inbox**: one item per failing landing, `approve`, `deny` and `send_back` refused on it, superseded when the conversation is landed again, dismissed; none for a landing that landed; an item on a task's attempt that does not make the task settle again, change its rows or the scorecard, and is not passed over, open or dismissed.
- **Old logs**: the milestone 0 log replays with no landings, and starting the landing manager on it writes nothing.
- **Through the daemon**: `elam land` saying what and where first, following, and its last line for a landing and for a conflict; a file name with an escape sequence shown as `^[` in `elam land` and `elam inbox`; `elam landings`, one landing in full, `elam show`'s line, `elam cancel LANDING`, `elam land -d` with a task id and `-m`; `elam approve` and `elam send-back` refused on a landing item; the API's 401, 400 and 404 answers, `check: false` recorded, the list and the conversation's latest landing; the note that names what the check left in the accepted tree.
- **Tripwires** in `tests/test_rules.py`: nothing in `sessions.py`, `tasks.py`, `judging.py`, `planning.py` or `checking.py` imports or names the landing manager (read from their syntax trees, not by searching for a word); the git helper's list is exactly the one above, every git call in `landing.py` goes through it with its subcommand written out, `merge` only with `--ff-only`, and nothing else in the module starts a process or calls `gitinfo`'s git helpers; the helper refuses `push`, `fetch`, `reset` and a merge without `--ff-only`; `landing.py` builds its environment from the allowlist; its check is `checking.argv(setup)` through `sandbox.run`.
- **The web screen**: node tests for the landing item's one button and the conversation's line, and on the stand-in page the landing card as text with its hidden characters named and the line on a conversation.

These rules were also checked by removing each and seeing a test fail: landing the accepted tree, refusing skipped files, refusing changes no review covered, reading the tip again before the move, letting only a passing check go on, git's own fast-forward in the checkout, switching hooks off, one queue per repository, building on the last landed commit, refusing a target without the base, removing the checkout, finishing a prepared landing as landed at a restart, the tripwire on the landing manager, and the tripwire on the git allowlist. After the build, 26 rules were removed one at a time in a copy of the tree. The tests above caught 22. The other four each got a test that fails without its rule: the guard that keeps a prepared landing from being recorded as one that did not land, switching git's auto-stash off, the landings directory among Elamness's own files, and landing only a worker's conversation. Three rules were added then, each with a test that fails without it: the last look at which branch the checkout is on before git fast-forwards it, refusing a branch in the middle of a rebase, and counting a check still running in the target's checkout as work there.

**Against a real agent.** Claude Code 2.1.319 on Haiku worked in a workspace of a scratch repository, with the check run with no sandbox, as that machine has none.

- **A fast-forward.** The worker changed a function until the check passed, and the review was accepted. `elam land` moved `main` forward without running the check again ("already passed on this tree"). The checkout held the new file with nothing uncommitted, and the commit had the person's identity, the prompt's first line and the trailer.
- **A check that fails only once merged.** `main` then got a commit by hand that breaks the check, and the worker a follow-up that passed in its workspace. The landing merged the two without a checkout, ran the check on the merged result, and ended as `check_failed` with the check's output. No branch had moved and the checkout was untouched.
- **An edit of the person's in the way.** With `main` repaired by hand and an uncommitted edit to the same file, the landing ended as `blocked` with git's lines; the edit and an untracked file were as they had been. With the edit taken away it landed as a merge whose second parent builds on the first landing, and the two older landing items were closed.
- **A conflict.** A hand edit to the line the worker then changed ended as `conflict` with the path. The item refused `elam approve` and was dismissed.
- **Targets.** An `elam/` branch was refused. A branch checked out nowhere was moved by its ref, and the checkout was left alone.
- **Two things this run changed.** The check's own leftover, a `__pycache__` file the scratch repository did not ignore, was in the accepted tree and landed; the answer to `elam land` now names such paths. And the second landing's commit carried the first prompt's line; the subject now comes from what the person asked for since the last landing.

## Landing: not checked where it was built

- **The real-sandbox tests did not run.** The machine this was built on has no bubblewrap, so the three tests that run a landing's check in the real sandbox (in its directory under the state directory, unable to read the token, unable to write the repository's `.git`) were skipped. They run on CI.
- **A landing's check has not run in a real sandbox after a real agent.** The real run below ran its checks with no sandbox, as that machine has none.
- **A task's chosen attempt was landed with the mock agent only,** and no landing has followed two real agents.
- **The web screen's landing card and line have not been seen in a real browser**; the node tests drive them on a stand-in page.
- **Only git 2.39 on Linux was used by hand.** An older git was stubbed by its version, not installed; macOS is covered by CI only.

## Landing: known limits

- **Nothing is pushed.** A landing ends on a local branch. Pushing it is yours.
- **A conflict is yours to resolve.** It ends the landing with the paths; nothing is sent back to the worker, and nothing tries again by itself.
- **A landing that does not land leaves objects no branch points at:** the copied tree and the commits it made. Git removes them in time with its own garbage collection.
- **The check runs in a fresh checkout,** so files git ignores (a virtual environment, installed packages, build output) are not there. A check that needs them fails on the result even when it passed in the workspace.
- **Landing commits are not signed, and no hook runs for them,** so a `pre-commit` or `commit-msg` hook the repository relies on is not run.
- **The workspace keeps its uncommitted changes after a landing,** since a landing never touches it; removing it needs `--force`.
- **A branch checked out between the last look and the move is not noticed.** If the target is checked out somewhere in that moment, `update-ref` moves it under that checkout.
- **Two conversations taking turns in one workspace may be refused.** A conversation lands only when the workspace's last landing (or its base) is where one of its accepted reviews starts; when another conversation's work sits in between unlanded, it is refused with the paths.
- **Accepted work whose workspace was removed can be landed for 30 days.** Then its copies are deleted (`elam copies keep` sets other days). As long as the workspace is there they are kept until the work is landed.
- **Merges need git 2.38 or newer.** With an older git, a landing whose target moved on ends in `error`; a fast-forward still works.
- **A repository's smudge filters run** when the result is checked out for the check, as they do for any checkout.
- **Cancelling a landing that waits for a check slot** takes effect when it gets the slot, which may be after a conversation's check ends.
- **What a check leaves behind lands, if git does not ignore it.** The folder is frozen after the check, so a cache or a report the check wrote is in the tree the person reviews and accepts. The review lists such paths under their own label and the answer to `elam land` names them; an ignore rule keeps them out.
- **A landing's new objects pass through the daemon's memory** on their way into the repository. Changed files over 2 MB are never in a frozen tree, but a landing with very many new files holds them all for a moment.

## Usage: what is in it

- **How a session is connected.** `session.started` records the agent program's version and how the run is billed: `subscription`, `api_key`, or nothing when the agent does not say. Claude Code says it on the first line of its stream. Codex does not, so its two status commands are asked when a run starts, for a few seconds at most.
- **One event per model call.** Claude Code is started with `--include-partial-messages`, and each model call becomes one `session.usage` event with its token counts. The counts on the `assistant` lines are those of the call's start, so the final output count is taken from the call's `message_delta`.
- **An estimate per call.** `pricing.py` holds Anthropic's list prices with their date. A call it cannot price exactly has no estimate, and then neither has its session. OpenAI's list prices, for Codex, were added later; see [design.md](design.md).
- **Where it shows.** `elam show`, `elam calls`, the line `elam run` prints when a session starts, and `GET /v1/sessions/{id}/calls`.

## Usage: how it was checked

`uv run pytest` runs 883 tests and skips 42 where this piece was built. The new tests are in `tests/test_model_calls.py` and `tests/test_usage_surfaces.py`. Each rule of the piece was removed in a copy of the tree, one at a time, 17 removals in all, and a test failed for every one.

**Against a real agent.** Claude Code 2.1.319 on Haiku, on a subscription sign-in, in a scratch repository:

- A run of three model calls gave three `session.usage` events, all final. Their estimates, 0.00292972, 0.00175363 and 0.0003578 dollars, add up to 0.00504115, which is the total the agent reported.
- `elam continue` on that conversation gave one call with an estimate of 0.00033319, and the agent reported 0.00537434: the total of the whole conversation, not of that run. `elam show` and `elam calls` label it so and do not compare the two.
- `elam run` printed `connected claude 2.1.319, on your own sign-in (no API key)`.

## Usage: not checked where it was built

- **A run on an API key.** Only a subscription sign-in could be recorded, so the API-key path (the billing, and the line per call in `elam run`) is tested with the mock agent only. Later, `tests/test_standin_agents.py` ran the real CLIs on an API key against a local stand-in for the model APIs.
- **Codex.** Its status commands are tested with a stand-in program. No real Codex run was made for this piece.
- **A subagent's calls, a fast-mode call and a model without a price** are tested with streams written by hand, not seen in a real run.
- **An estimate for any model but Haiku 5.5** has not been compared with what a real agent reported.

## Usage: known limits

- **An estimate is not a bill.** It uses list prices of one date. Prices change, and a provider other than Anthropic has its own.
- **The agent's reported cost of a continued session covers the whole conversation.** Claude Code reports a resumed run's cost that way, under the same agent session id. Each session now also records what its run alone cost (`cost_run_usd`): the reported total less its parent's. The scorecard and `elam task` add up those, so each run is counted once; a log written before this was replays to the same corrected sums. When the parent's total is not known, or is more than the session's, that run's cost is not known and the sums say that a run has no cost.
- **Codex had no calls and no estimate** when this piece was built: it reports usage once per run, with no model. Each Codex call is now read from its session log instead; see [design.md](design.md).
- **Fast mode, a Haiku 5.5 prompt over 100,000 tokens and every model outside the table** get no estimate.
- **The finished line of `elam run`** says, for a run whose reported total covers the conversation, the run's own cost when it is known and that the larger figure is for the conversation so far.
- **A call that used the model provider's own web search is estimated too low.** Searches are billed per request, and the per-call counts kept here do not carry them; the agent's reported total does.
