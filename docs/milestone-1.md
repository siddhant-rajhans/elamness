# Milestone 1: inbox and review

The second stage of the build order. It was built in pieces; this page says what each holds and how it was checked. All of them are built except a rule that lets Codex reach the network. Stage 3, tasks and checks, is next.

| Piece | State |
|---|---|
| Review: the diff, the commands outside it, accept, send back | Built |
| The working folder: edits allowed inside a workspace, protected paths, Elamness's own files, grants such as ssh | Built |
| Rules saved per folder | Built |
| The judge on the result | Built |
| The judge loop on the plan | Built |
| A web screen | Built |
| A rule that lets Codex reach the network | Not built |

## Review: what is in it

- **The folder is frozen before and after every run.** The diff of a run is the difference between the two, so it is right in a folder that was already dirty and when the agent commits its own work.
- **Freezing leaves the checkout as it was.** It builds a git tree in a copy of the index and writes the objects it needs into Elamness's own state directory. The repository's index, branches, refs, stash and object store are not written to. One exception is listed under Known limits.
- **The diff is kept.** `elam diff SESSION` works after the folder has moved on, and after a workspace is removed.
- **Commands outside the diff are listed.** A command that ran on another machine, a file written outside the folder's checkout, a call to an outside tool: each is shown beside the diff. A run that changed no file but ran such a command still opens a review item, marked "no diff".
- **Accept or send back.** `elam accept ITEM` records that the work is accepted, and the next review of that conversation starts from there. `elam send-back ITEM NOTE` continues the same conversation with the note.
- **One open review per conversation.** A newer review replaces an older open one and covers everything since the last accepted point.
- **Shared folders are labelled.** When two sessions run in one checkout at the same time, each review says so, because each diff may include the other's edits.
- **Changes between runs are named.** A review starts where the conversation began, or where it was last accepted. If files changed in the folder between two runs of the conversation, by another agent or by hand, the review names them, so accepting does not quietly cover work its agent did not do.

## The working folder: what is in it

- **A worker in a workspace may edit from the start.** A run started with `-w` gets one rule that allows edits inside that worktree and nowhere else. A plain folder gets nothing by default, and `--no-default-rules` turns it off for a workspace. Codex is not given its `workspace-write` rule by default, because that also lets it run commands and it has not been run for real.
- **Protected paths are not approvable.** Claude Code refuses a write to `.git`, `.claude`, `.vscode`, `.mcp.json`, shell profiles and similar paths whatever the allow rules say. Such a refusal is shown with the reason and cannot be approved from the inbox, because approving it could never go through.
- **No approval loops.** A call that is refused although its rule was already added is not approvable again. A refused call that names one of Elamness's own files is never approvable, and `elam` then offers to dismiss the item, not to approve it.
- **Agents are kept out of Elamness's own files.** Every agent is told not to read or change the API token, the event log, the daemon's files and the object directory. For Claude Code these are deny rules, and a deny rule wins over any allow rule a person gives. The workspaces are not on the list, since agents work there.
- **Grants.** `--grant ssh` passes the ssh agent's socket to the worker, and `--pass-env NAME` passes any one variable. Only names are accepted, and the values come from the environment the daemon was started in. A vendor's API key or endpoint switch, a variable that makes a program load code, and Elamness's own variables are never passed. The names are recorded with the session and carried to its continuations; the values are not recorded.

## Rules saved per folder: what is in it

An approval adds a rule for one conversation. `elam approve ITEM --always` also saves that rule for the folder, so later worker runs there start with it.

- **What is saved.** Exactly the rules the approval adds, nothing more. When the approval fails, nothing is saved. `elam rules add [-C DIR] HARNESS RULE` saves one by hand.
- **Which folder.** For a run in a workspace, the repository the workspace was made from. Otherwise the checkout the run is in, or its directory when there is no checkout. A rule reaches runs in exactly that folder: not a sibling, not the folder above it.
- **No old paths.** A rule that names a path inside the run's own folder is stored with `{folder}` in place of that folder, so `Edit(//home/a/ws_1/src/x.py)` is kept as `Edit({folder}/src/x.py)`. A later run gets it back with its own folder. A rule saved in one worktree therefore names the next worktree, never the old one. A rule with a path outside the folder, or no path, is kept as it is.
- **Who gets them.** A worker's first run, for the harness the rule was saved for. A judge never gets one. A continuation already carries its parent's rules and gets none added. The run's `session.created` event lists them, `elam run` prints each one, and `elam show SESSION` lists them.
- **Checked twice.** Every rule is checked as an allow rule when it is saved and again when a run gets it. The cap of 64 allow rules still holds, and a run that saved rules push over it fails and points at `elam rules ls`.
- **Removing.** `elam rules rm RULE_ID` stops a rule reaching later runs. Removing is an event of its own, so the log still shows the rule was saved. `elam rules ls [-C DIR]` lists what is saved.

## The judge on the result: what is in it

`elam run HARNESS --judge HARNESS[:MODEL] [--send-backs N] PROMPT` pairs a worker with a judge. The two can be any agent programs and models, in either order.

- **What the judge gets.** One prompt holding the task, anything the person asked afterwards (in the order asked, and with requests whose results were already accepted set apart as settled), the worker's last message, the diff of everything waiting for review, the commands that ran outside the diff, and the judge's own earlier notes. From the second round, it also gets the diff from the folder its last notes were about to the folder now, or a line saying nothing changed, so it can see what was done about them; that diff is cut at 40,000 characters. It needs no tool. A diff over 120,000 characters is cut, and the prompt says so.
- **What it returns.** A line for each thing the task asked for (`MET`, `NOT MET` or `CANNOT TELL`, with what shows it), notes, and one line: `VERDICT: PASS` or `VERDICT: REVISE`. Anything else is no verdict: no such line, two lines that disagree, a revise with no notes, a pass that lists something as not met, a judge that failed, was cancelled or was interrupted. No verdict is never a pass.
- **The loop.** On revise the notes, led by what is not met, go back to the worker in the same conversation, and the judge reads the new result. After the send-backs run out (2 unless set), or on a pass or no verdict, the work goes to the person. The loop always ends on a judgment of the newest work.
- **What the person sees.** One review item, whose title starts with what the judge said and, where something is still open, how many of the requirements it found met, with each round's list, verdict and notes. A passed answer that changed nothing needs nobody and opens no item.
- **What stops it.** A worker that is refused a tool call or fails is not judged; the refusal goes to the person as before, and the judge runs once the work goes on.

The judge is read-only, and the code keeps it so in five places:

- it is started with no allow rule, no granted variable and no judge of its own, and asking for any of these is refused;
- Claude Code as a judge is handed no tool at all (`--tools ""`), and is also denied `Edit`, `Bash`, `PowerShell`, `WebFetch`, `WebSearch` and every tool of every MCP server, so the person's own settings cannot hand it those; none of the person's MCP servers is started for it. Codex as a judge runs in its read-only sandbox, with its commands, its helper agents and web search switched off;
- a tool call a judge is refused is recorded and opens no inbox item, so there is nothing to approve;
- a judge session cannot be continued, so it never turns into a worker;
- if the folder changed while a judge ran and no other session was working in it, its verdict is thrown away. If workers were at it there, the verdict stands and is labelled.

It never answers a permission request, and never accepts, merges or pushes. Its pass is advice in the title of a review item that the person still has to accept.

## The judge loop on the plan: what is in it

`elam run HARNESS --plan [--planner HARNESS[:MODEL]] [--plan-judge HARNESS[:MODEL]] [--plan-ask] PROMPT` settles a plan before any worker starts. A planner reads the code and writes a plan. A second agent, the plan's judge, reads the plan and agrees or raises points. With only `--plan`, the `--judge` agent plans and the worker's own harness and model check the plan, so with two models one plans and judges the result while the other checks the plan and does the work. The API takes the same as `plan` on `POST /v1/sessions`.

- **What the planner gets.** The task, and the instruction to read the code as it needs, to change nothing, and to end with the plan. The plan must have a section that starts with a line `DONE WHEN:` and lists how to check the work is done. The text after the last such line is the plan's done list.
- **What the plan's judge gets.** The task, the plan and its done list (or a note that there is none), and from the second round on its own earlier points with what the planner said to each.
- **What the judge returns.** Zero or more points, each on a line of its own as `POINT: text`, and one line: `VERDICT: AGREE` or `VERDICT: REVISE`. For a point the planner contested it answers `POINT 3: WITHDRAWN` or `POINT 3: KEPT: reason`.
- **What the planner returns on a send-back.** One line per point, `POINT 3: ACCEPTED` or `POINT 3: CONTESTED: reason`, then a line `PLAN:` and the whole revised plan. A point it does not answer counts as contested with the reason "not answered". With no `PLAN:` line, the plan is the answer without its point lines.
- **The loop.** On revise, with send-backs left (2 unless set), the planner's own conversation goes on with the points. The plan's judge is a fresh session each round, since a judge session is never continued. Every new plan is judged before anything is decided, so the loop ends on a judgment of the newest plan.
- **Point states.** Each point ends accepted (by the planner), withdrawn (by the judge) or contested (kept by the judge, or still open when the send-backs ran out). The two agree only when the verdict is AGREE and no point is open or contested. Points written next to an AGREE are kept as remarks and do not block. An AGREE next to a point the judge keeps is not agreement: the plan goes back, or to the person when no send-back is left.
- **No verdict.** An answer with no verdict line, both verdict words, a REVISE with no point (a kept point counts as one), an AGREE that leaves a contested point neither withdrawn nor kept, and a planner or judge that failed, was cancelled, could not be started, was interrupted by a restart or gave no plan. No verdict is never agreement.
- **What ends it.** Agreement starts the worker at once. With `--plan-ask` (`"start": "ask"`), contested points after the cap, or no verdict, an inbox item of kind `plan` opens with the plan, its done list, each point and its state, and the verdicts. `elam approve ITEM` starts the worker with the plan as it stands. `elam send-back ITEM NOTE` continues the planner with the note and gives the loop its send-backs again. `elam deny ITEM` and `elam dismiss ITEM` record "refused" or "dismissed" and start nothing.
- **The worker.** A fresh session, never a continuation of the planner or the judge, with exactly the harness, model, allow rules, variables, workspace and judge the person asked for, plus what any first worker run gets (the workspace rule, saved rules). Its prompt is the task followed by the agreed plan. Nothing in the plan can add a rule or a variable.
- **After the plan.** When that worker has a judge on the result, the judge's prompt also carries the agreed plan and its done list in sections of their own, and the task from the plan, not the shortened session prompt.
- **What is kept.** The task and each plan are stored in full up to 60,000 characters in their own events (`plan.requested`, `plan.drafted`), which say when one was cut. `elam plan show PLAN` and `GET /v1/plans/{id}` print them.
- **Did the judge read the code?** A verdict records whether the judge's session made at least one tool call that was not refused. When it did not, the inbox item and the terminal say so.

The planner and the plan's judge are read-only, as the judge on the result is:

- they are started with `read_only` set, no allow rule, no granted variable, no saved rule and no workspace rule, and asking for any of these is refused;
- Claude Code in either role is handed `Read`, `Grep` and `Glob` and nothing else, under the same denials as a judge on the result; Codex runs in its read-only sandbox, with its helper agents and web search switched off;
- a tool call either of them is refused is recorded and opens no inbox item;
- a planner goes on only through its plan's loop, never with `elam continue`, and a judge session is never continued;
- a planner or judge whose run changed files in the folder while no other session was working there is not believed: the plan goes to the person with no verdict.

Every failure on the way, including a hand-off that breaks and a daemon that stopped between two steps, ends in the plan item, never in silence.

Known limits:

- **It has been run for real once, with Claude Code on Haiku in every role.** See "Checked against real agents". No other pairing has been run, and Codex as a planner or as a judge that reads the code cannot be run where this was built.
- **A point is one line, or a few lines without a gap.** A blank line ends it.
- **A planner that answers in its own words gets its whole answer, minus point lines, as the plan** when it leaves out `PLAN:`.
- **There is no terminal flag for the plan's send-backs.** The API takes `send_backs` from 0 to 5.
- **A long task and plan can make the result judge's prompt too long.** Past 200,000 characters it is not started, and the work goes to the person with no verdict, as with any long conversation.
- **A worker the plan started is told the plan, not held to it.** The result judge checks the work against it; nothing else does.

## A web screen: what is in it

`elam open` opens one page in a browser on the same machine. It does what `elam` does in a terminal.

- **Inbox, the first view.** Every open item. A permission item shows each refused call, the rule an approval would add or why it cannot be approved, and Approve, Approve for this folder, Deny and Dismiss. Approve is left out when no rule can be approved. A review item shows the changed paths with their line counts, the commands outside the diff, the notes on skipped files, a shared folder and changes between runs, each judge verdict, and View diff, Accept and Send back with a note box. A plan item shows the task, the plan, its done list, each point with its state, the verdicts, and Start the worker, Send back and Deny. A failed item offers Deny and Dismiss, and an interrupted one also Resume, which is what the API does with them today.
- **Sessions.** Newest first, with status, agent, model and role. One session's view shows its events as they arrive, its diff (everything waiting for review, only this run, or the whole conversation) with added and removed lines in their own colours, and its conversation: the runs that continue it and the judges that read them. A running session can be cancelled.
- **New run.** Agent, model, a folder or a workspace, the prompt, allow rules, a judge, the plan options and the ssh grant. It posts what `elam run` posts, with the same defaults and the same refusals.
- **Status line.** The daemon's version, how many sessions run, how many items wait, and any plan-limit warning.
- **Light or dark** follows the browser, in CSS. The layout works at 380 pixels wide and at desktop width.

How the token gets there:

- `elam open` opens `http://127.0.0.1:PORT/#token=TOKEN`. `elam open --print` prints that address instead. A browser never sends the part after `#`, so the token is in no request line and no log.
- The page reads the token from there, keeps it in `sessionStorage` for that tab only, and removes it from the address bar at once.
- Every API call sends it as `Authorization: Bearer`. The event stream is read with `fetch` and a stream reader so the header can go with it; `EventSource` cannot send one. The token is never put in a query string.
- Opened without a token, the page says to run `elam open` and has a box to paste one.

Why agent text is text only: messages, tool inputs, diffs, notes, plans, verdicts and titles all come from agents, and an agent can be talked into writing anything. If any of it became markup, a script inside a diff could press "approve" with the person's token. So it is put on the page with `createTextNode` only, the page is built with `document.createElement`, and the attributes it may set are a fixed list with nothing that loads a URL or runs code.

The daemon's side:

- **No token for the page's own files.** `/`, `/app.css`, `/app.js`, `/dom.js` and `/logic.js` are served on a GET without the token, since they hold no secret. Everything under `/v1` keeps all three checks exactly as before, and the loopback host and same-site origin checks apply to the page's files too.
- **Only those files.** A fixed table maps each path to a file and a type. No file path is built from a request, so there is no listing and no way out of the folder. Any other method on those paths is refused, HEAD included.
- **Headers.** Every one of those responses carries the content security policy `default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`, and `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer` and `Cache-Control: no-store`. Scripts are served as `text/javascript`.
- **No outside origin.** No font, script, style or image comes from the network.
- **Loopback only.** The daemon still binds `127.0.0.1` and accepts only loopback host names. To reach the page from a phone, forward the port to it, for example over ssh.

How it was checked:

- `tests/test_web.py` runs against a real daemon. One test for each of the nine rules: every `/v1` route and method still needs the token, a loopback host and a same-site origin, found by walking the routes, not from a list; the host check guards the page's files; only the fixed files are served, with 19 paths that try to reach other files and six other methods, HEAD among them; the four headers on every file; no HTML sink, inline script or handler in any web file; no `EventSource`, no token in a URL, and the token read only from the fragment, `sessionStorage` and the paste box; no outside origin; `elam open --print`; and the page's logic under node.
- `tests/web/logic.test.mjs`, run with `node --test` from pytest and skipped when node is not installed: reading the token, splitting the event stream at every possible cut (also inside a character and between the two halves of a line end), classing diff lines without being fooled by `+++` and `---` lines inside or outside a hunk, the buttons of each kind of item, the event lines, the status line and the run request.
- `tests/web/app.test.mjs` and `tests/web/notoken.test.mjs` run the page script itself on a small stand-in for a browser (`tests/web/fakepage.mjs`: a fake document, `location`, `history` and `sessionStorage`, with `fetch` and the event stream faked per test). The first loads the inbox, approves for the folder, sends back with and without a note, opens and closes a diff, opens a session and sends it an event as it runs, opens a planner's session with its plan's steps from other sessions, fills in the new-run form and opens a plan. It checks that every request carries the token as a header and never in its URL, and that agent text holding a script tag is on the page as text. The second opens the page with no token, gives it a wrong one and then the right one. These found two faults in the page script, both fixed.
- `tests/test_web_browser.py` opens the page in Chrome through Playwright, against a real daemon with the mock agent. It is off unless `ELAMNESS_BROWSER_TESTS=1` and needs the `browser` dependency group (`uv sync --group browser`); once asked for, a missing package or browser fails it. The `browser` workflow runs it on Linux and macOS, and `platforms` on Windows. Seven tests: the token leaves the address bar at once, rides in no request URL, goes as a bearer header, survives a reload and is absent from a second tab; a wrong token is refused and forgotten, and the right one can be pasted; a refused call is approved and the conversation carries on; work is sent back, which needs a note, and then accepted; a run is started from the form; markup in a diff and in a prompt stays text, with no element made from it and the page title unchanged; and an inline script and an outside image added to the page are both blocked by the browser, so the policy is enforced and not only sent. Every test also fails on a console error, a console warning or a broken policy.
- Each rule was also checked by breaking it and seeing its test fail: letting any GET through without the token, skipping the host check for the page's files, serving HEAD, serving one more path, dropping a header, serving a script with another type, adding an HTML sink, adding an inline handler, putting the token in the stream's query string, using `EventSource`, linking a style sheet from another origin, printing the token in a query string, a diff classer that only looks at the first characters, offering Approve with no rule, splitting a line end in two, and reading the whole fragment as the token.

Known limits:

- **A person has not looked at it.** The browser tests drive headless Chrome on Linux, macOS and Windows. Layout, colours, the light and dark switch, a narrow screen and other browsers are not checked.
- **There are no links into a view.** The views are not in the address, so the back button and a bookmark do not reach a session.
- **`elam open` hands the address to the browser on its command line,** on systems where Python's `webbrowser` starts a program. Other users on the same machine may see a process's command line for a moment. `elam open --print` avoids that.
- **A folder for a new run must be typed as a full path.** The page cannot know which folder you are in.
- **A session's view shows its own events,** and for a session of a plan the plan's steps. A judge's events are on the judge's own session, one click away.
- **A note is one note.** Comments tied to a line of the diff are not built.

## Who can grant

The API takes a grant from anything that holds the token in the state directory. Elamness keeps agents out of that file, and Claude Code by itself refuses to read outside the folder. That holds for a worker with ordinary rules.

Anything that holds the token can also save a rule for a folder. So a grant taken that way no longer ends with the conversation: it lasts for every later run in that folder until the rule is removed.

It does not hold for a worker a person has allowed to run any command. Such a worker runs as the person: it can read the token through a program of its own and call the API. Until stage 4 puts workers in a sandbox, a rule as wide as bare `Bash` hands over everything the person can do on that machine, Elamness included.

A check is a grant too. It runs what the worker wrote, as the person, with no agent permission rule in between. In the sandbox that code cannot read the token or write outside the folder, though it can read the person's other files. With `--check-unsandboxed` it runs with no wall at all, so a worker with no rule to run anything gets one through its check: it can read the token and call the API. See [the check](milestone-2.md#a-check-what-is-in-it).

## What a review covers

| Scope | From | To | Command |
|---|---|---|---|
| Review (default) | The last accepted point of the conversation, or its first run's start | The end of this run | `elam diff SESSION` |
| Round | The start of this run | The end of this run | `elam diff SESSION --round` |
| Conversation | The start of the conversation's first run | The end of this run | `elam diff SESSION --all` |

A person accepts the whole change. The judge on the result reads the same thing: the default review scope, everything waiting for review.

## What the diff leaves out

- **Files git ignores.** They are not part of a frozen tree, so a change to an ignored file is not in the diff. An edit the agent reports of one is listed with the commands, marked "not in the diff".
- **Changed files over 2 MB.** They are not copied. The review counts and names them: "changed, but not in the diff".
- **Runs that crash or are cancelled.** The folder is frozen when a run reports its result. A run that ends without one has a starting point but no diff.
- **In a folder that is not a git checkout,** installed packages and caches such as `node_modules` and `.venv`. Files that usually hold secrets, by their names, are named when they change, and never shown. [design.md](design.md#a-folder-without-git) has the list and the limits.

## Which commands count as "outside the diff"

The list is a guide to what is worth a look. It is not a check on what is allowed, and the full record of every call is always in the event log (`elam log SESSION`).

- A shell command is left off the list only when every part of it is a program that just reads or prints, such as `ls`, `cat`, `grep`, `git status` or `git diff`, with no redirect, background job or substitution, and nothing that makes it write a file or run another program.
- File edits inside the checkout are left off, because the diff shows them.
- Reading tools and web search are left off. Everything else is listed, including every tool from an MCP server and every web fetch.
- When it cannot tell, it lists the command.

## How it was checked

`uv run pytest` runs 536 tests and skips 16: the fifteen checks against real agents and the browser tests, which are both asked for by name. None of the 536 starts a real agent. The web screen's node tests run inside two of them, which are skipped when node is not installed. They are the tests of milestone 0 and these:

- **Frozen trees** (`tests/test_capture.py`): a clean folder, a dirty one, staged changes, new, deleted, binary, large, ignored and unreadable files, a commit made during the run, a worktree, a repository with no commit, and a diff longer than the limit. One test fingerprints the repository's index, objects, refs, stash and status and checks that freezing changes none of them.
- **Commands outside the diff** (`tests/test_effects.py`): commands that only read, more than twice as many that may change something, edits inside and outside the checkout, and tools from outside.
- **Review** (`tests/test_review.py`): the review item, the kept diff, sending back, accepting (also where there is no diff), a newer review replacing an older one, a send-back that must not fork the conversation, commands beside the diff, commands from before a refused call, two sessions in one folder, and changes made between runs.
- **The working folder** (`tests/test_working_folder.py`): the workspace rule and turning it off, 10 protected paths and 5 ordinary ones, a refused protected write that cannot be approved, a call refused despite its rule, agents kept out of Elamness's own files, the deny rules Claude is given, a variable that reaches the agent and its continuations, 13 variables that are never passed, and grants from the terminal.
- **The judge** (`tests/test_judge.py`): reading a verdict (4 good answers, 7 that are no verdict), the prompt, the setup checks, a pass, a revise that goes back with its notes, the cap on send-backs, no verdict in three forms, a judge that cannot start, is cancelled or is interrupted by a restart, a worker that is refused or fails, an answer that changed nothing, a judge that changes files, and the terminal output of a judged run.
- **The judge loop on the plan** (`tests/test_plan.py`): reading a plan's done list, a revision and a verdict (9 good answers, 7 that are no verdict), the setup checks, the judge's prompt, one test for each of the twelve rules the loop keeps (read-only roles, no item for a refused call, a fresh worker with exactly the request, no verdict in seven forms, a contested point at the cap, a withdrawn point, the cap and the last judgment, waiting for approval, deny and dismiss, the plan stored in full and given to the result judge, failures that end in a plan item, among them a planner that cannot be asked for, a worker that cannot start after agreement and a plan that cannot be sent back, an older log), a judge that reads no code, a planner or judge that changes files, remarks, an agreement beside a kept point, and the terminal output of a planned run.
- **Rules saved per folder** (`tests/test_saved_rules.py`): the stored form and where `{folder}` may stand, rules reaching workers and never judges, continuations getting none added, a rule from one worktree naming the next, one harness only, one folder only, removal, saving exactly what an approval adds and nothing when it fails, a rule reaching the next workspace of a repository, refusing a rule that fails the check, the cap, and the API and `elam rules`.
- **Older logs** (`tests/test_state.py`): a log written by the milestone 0 code replays into the same sessions and inbox, with the new fields filled in from what an old log can know.
- **The API and `elam`** (`tests/test_api.py`, `tests/test_cli.py`): the diff endpoint and its errors, sending back, and the terminal output for each.
- **The web screen** (`tests/test_web.py`, `tests/web/`): see "A web screen: what is in it".

Each rule below was also checked by removing it and seeing a test fail: the copy of the index, the separate object directory, the size limit, the note a send-back needs, continuing from the newest run, replacing older reviews, leaving refused calls off the list, starting from the last accepted point, and treating a redirect or a second line as not quiet. The same was done for saved rules (workers only, first runs only, the placeholder, one harness, one folder, removal, an ordinary approval saving nothing, saving only after the approval went through) and for the working folder: the workspace rule staying inside workspaces, protected paths, the loop guard, each place that keeps agents out of Elamness's files, the refused variable names, and grants reaching continuations.

## Checked against real agents

On 2026-11-21, on Linux with Python 3.11 and Claude Code 2.1.319 signed in with a subscription, model Haiku. The checks are in `tests/test_real_agents.py` and are off unless `ELAMNESS_REAL_AGENTS=1` is set. There are fifteen, four of them from milestone 0. Fourteen start Claude Code. Two start Codex: as the judge in one of the paired checks below, and for a plain answer and a follow-up, as in milestone 0. They call the session runner directly, not the daemon.

The same file was run on macOS that day: 12 of the fifteen passed, and the 3 that use ssh were skipped because no host was named there. Its first run there failed only because the installed Codex CLI, 0.141.0, was too old for the `gpt-6-astra` model; with 0.171.0 the run passed.

- **Reading needs no rule.** Claude read a file in the folder with no allow rule and was not refused.
- **A folder rule lets it edit.** With `Edit(//FOLDER/**)` Claude wrote a file without being refused, the review item listed it, and the kept diff showed the new line.
- **Sending back works end to end.** A send-back with a note resumed the same Claude conversation, Claude changed the file as the note said, the round's diff showed the old line removed and the new one added, and the review's diff showed only the new line.
- **Protected paths stay closed.** With the same folder rule, Claude was still refused a write to `.claude/settings.json`, and the file was not made.
- **ssh runs under a host rule.** With `Bash(ssh -o BatchMode=yes HOST *)` Claude ran `timeout 20 ssh -o BatchMode=yes HOST 'echo ...'` without being refused, so the `timeout` wrapper does not need its own rule. The run opened a review item marked "no diff" that listed the command. The login was a key file; the test names its host in `ELAMNESS_TEST_SSH_HOST`.
- **`--grant ssh` reaches keys held in an ssh agent.** The ssh command used no config file and no key file, so only a key in the agent could log in. With the agent's socket in the test's own environment and no grant, the command ran under its rule and the host refused the login. With the grant, the same command succeeded. The log kept the variable's name and not the socket's path. The same two runs were also done by hand through the daemon and `elam`. The test names its target in `ELAMNESS_TEST_SSH_AGENT_TARGET`.
- **A subagent's commands are seen.** Claude started a subagent, the subagent ran the ssh command, and that call was on the record and listed beside the diff.
- **A workspace rule is enough to edit.** Given only the rule a workspace run gets, Claude wrote a file without being refused.
- **What a workspace's edit rule lets a shell command do.** Checked later, with the same rule and nothing else, by asking for four commands. `printf 'x' > note.txt` ran: a redirect into the workspace counts as an edit there. The same redirect to a file outside was refused, with a message that the path is outside the working directories. `touch made.txt` was refused as a command that needs approval. `ls` ran. The command that wrote the file was listed beside the diff.
- **A protected write cannot be approved.** In that same setup Claude was refused a write to `.claude/settings.json`; the inbox item gave the reason, offered no rule, and approving it was turned down.
- **A deny rule wins over a broad allow.** With `Read` and `Bash(cat *)` allowed, Claude was still refused a file named as protected, with both the Read tool and `cat`. The file was a stand-in, not the real token.
- **Reading outside the folder is refused by Claude Code itself.** With no rules at all, `cat` on a file outside the folder was blocked.
- **A Claude worker judged by Codex, and by Claude.** Two checks in `tests/test_real_agents.py`: Haiku wrote a two-line file, the judge read the diff from its prompt and answered with a verdict line that could be read, and the review item said the judge passed it. Neither judge changed a file.
- **Opus as worker with Astra as judge, through `elam`.** One run by hand: `elam run claude -m opus -w WORKSPACE --judge codex:gpt-6-astra`. The worker wrote the file, the judge answered "Nothing must change" with `VERDICT: PASS`, and the review item carried that line.
- **Codex as a worker, judged by Claude.** One run by hand on macOS, in a scratch repository: Codex fixed a one-line bug, the Claude judge passed it, and accepting the work went through. This is the direction of the pairing that could not be run on Linux, where Codex's sandbox could not start.
- **A plan settled before the work, end to end.** One run by hand through the daemon and `elam`: `elam run claude -m haiku -w WORKSPACE --judge claude:haiku --plan`, for a task to add a small function and its test. The planner read the folder and wrote a plan with a `DONE WHEN:` list. The plan's judge read the folder too and sent the plan back twice, each time with one point (the checks would leave cache folders behind; then a wrong folder name in the clean-up step). The planner accepted both and rewrote the plan, the judge agreed in round 3, and the worker started as a fresh session and wrote both files. It was then refused the test commands, which waited in the inbox as usual. That run also found a fault that is now fixed and tested: a point that named `__pycache__` reached the planner without its underscores.
- **A saved rule carries on, and stays narrow.** One run by hand through the daemon and `elam`. In a plain folder Claude was refused a write, and `elam approve ITEM --always` let it through and saved `Edit({folder}/notes.txt)`. The next run in that folder wrote the file without being refused. In a workspace of the same repository, with the workspace's own edit rule turned off, the saved rule arrived naming the workspace's copy of the file: the write went there and the plain folder's file stayed as it was. A write to another file in that workspace was refused.
- **End to end through the daemon and `elam`.** One run by hand: `elam ws add`, `elam run claude -w`, `elam diff`, `elam send-back`, `elam accept`, with the workspace sitting beside the files agents are kept out of, as it does in real use. Claude was then asked to read the API token. Claude Code refused, the inbox gave the reason and offered no rule, approving was turned down, and the token did not appear in the event log. The README's sample is that run.

## Not checked against real agents

- A judge that says revise in a real run. The mock covers the loop; the real judges passed the work they were shown.
- Codex as a worker on Linux, because its sandbox cannot start where this was built. It ran on macOS. Codex as a planner or a plan's judge has not been run.
- The web screen with a person looking at it, or in a browser other than Chrome. See "A web screen: what is in it".
- ssh on macOS. The three checks that use ssh were skipped there.

## Known limits

- **A repository's own filters run when a folder is frozen.** Freezing uses `git add` on a copy of the index, and that runs any clean filter the repository has set up. git-lfs is the common one, and it writes into `.git/lfs`. Elamness does not switch filters off, because the frozen tree would then differ from what git itself would store.
- **A diff does not last for good.** The copies it is read from are deleted 30 days after nothing needs them any more; see [How long the copies are kept](design.md#how-long-the-copies-are-kept).
- **Codex has no deny rules.** Its sandbox limits what it writes and whether it reaches the network, not what it reads, so a Codex agent can read Elamness's files. It cannot reach the API from inside its sandbox.
- **The list of protected paths is Claude Code's, as documented.** If the list changes, the loop guard still stops a second approval of a call that was refused with its rule.
- **A variable passed with `--grant` or `--pass-env` lasts for one conversation.** Only allow rules can be saved for a folder.
- **A rule saved in a workspace also reaches runs in the repository it was made from,** and the other way round. They are the same folder to Elamness, and each run gets the rule with its own copy's path.
- **A folder whose path reads as a pattern gets no saved path rules.** Characters such as `*` or `[` mean a pattern inside a rule, so a rule put back with such a path would cover more than that folder. The run is refused with the reason.
- **A saved rule matches its folder exactly.** A rule saved for a plain folder does not reach a run in a folder below it, unless both are in the same checkout.
- **Only Claude Code's `//path` form is rewritten to `{folder}`.** A rule of another agent that names an absolute path is saved as it is.
- **A judge reads text the worker wrote.** That text can carry instructions. The prompt tells the judge to treat it as material, and nothing a judge says can approve, accept or push, but a judge can still be talked into a wrong pass. A command check, in stage 3, is stronger evidence than a judge.
- **A judge on the result has no way to read the code beyond the diff.** It judges from its prompt. The planner and the plan's judge do read the code.
- **A Codex judge or planner can call an MCP tool you approved in Codex's own settings.** Those servers run outside Codex's sandbox, and Codex has no one switch that leaves them out, so they are started for it too. Codex refuses it every other MCP tool (checked on codex-cli 0.171.0). A Claude judge or planner has none.
- **Editing a folder by hand while a judge reads it drops that verdict.** Elamness cannot tell a person's edit from a judge's, so with no other session in the folder it throws the verdict away and says so.
- **The judge is not told which large files were left out of the diff,** and a follow-up sent while a judge is still reading can be met with that judge's notes on the older work.
- **A very long conversation can outgrow the prompt.** Past 200,000 characters the judge is not started, and the work goes to the person with no verdict.
- The quiet-command list is short on purpose, so harmless commands outside it are listed. That is noise, not a miss.
- A review item lists at most 50 commands and 100 paths. The counts are exact, and the rest is in the event log.
- Accepting records a decision. It does not commit, merge or push anything. Landing the accepted work onto a branch is a separate request, added in [milestone 2](milestone-2.md#landing-what-is-in-it).
- A note is free text. Comments tied to a line of the diff are not built yet.
- **Codex cannot be given the network.** Its only rule is `workspace-write`; there is no rule yet that lets a Codex run reach the network.
