# Design

What Elamness is made of, and why. This describes the code as it stands at the end of stage 2 ([milestone-1.md](milestone-1.md)), with the pieces of stage 3 built so far: the sandbox, the check, the scorecard, several attempts at one task, and landing accepted work, its merge queue ([milestone-2.md](milestone-2.md)). Parts that are planned and not built are marked "planned".

## Four things

- **Workspace.** Where an agent works: a directory you allowed, or a git worktree Elamness made for the task.
- **Session.** One run of one agent on one prompt. A follow-up, or an approval, starts a new session that continues the agent's own conversation and points at its parent.
- **Task.** One prompt given to several agents at once, each in a workspace of its own, and the person picks one. Each attempt is a conversation with the task's check and judge; see [The task](#the-task). A check also works on one conversation alone; see [The check](#the-check).
- **Event log.** The record. Everything above is read from it.

## The parts

```text
  elam (terminal), web screen     planned: editor, phone
        |
        |  HTTP on 127.0.0.1, bearer token
  +-----v--------------------------------------------+
  |  daemon                                          |
  |    API               daemon/app.py               |
  |    Core              core.py                     |
  |      EventStore      append-only SQLite log      |
  |      State           folded from the log         |
  |      SessionManager  runs agent processes        |
  |      WorkspaceManager  git worktrees             |
  |      TaskManager     several attempts at a task  |
  |      LandingManager  accepted work onto a branch |
  |      TrialManager    past tasks with a skill     |
  |      CopyKeeper      deletes copies of folders   |
  |      adapters        claude, codex, mock         |
  +-----|----------------|----------------|----------+
        v                v                v
    claude -p        codex exec       mock agent
```

One process, one SQLite file. This is a tool for one person on one machine, so there is no server to operate and nothing to sign up for.

## The event log

Every fact is one row in `events`: a sequence number, an id, a time, a type, an actor (`system`, `agent`, `user` or `plugin`), optional session, workspace and task ids, and a JSON payload. The sequence number gives one total order.

The log is append-only, and the database enforces it: triggers abort any `UPDATE` or `DELETE`, so even a second program opening the file cannot rewrite history.

Current state (sessions, workspaces, the inbox, plan limits) is not stored anywhere. `State` folds the log into it, at startup by replaying the whole log and afterwards one event at a time. That gives three things for free: a restart loses nothing, two clients can never disagree about what happened, and the event stream needs no bookkeeping, because a reader that fell behind just reads the log from where it stopped.

| Type | Written when | Main fields |
|---|---|---|
| `session.created` | a session is accepted | harness, prompt, cwd, model, parent_id, allow_tools, role, reason, root_id, round, review_item_id, checkout, folder (the one its saved rules and budget belong to), default_rules, saved_rules, env_granted, judge, judges, sent_back_by, plan_id, check, task_id, attempt, trial_id and trial (which run of it: task, side, number), asked (all of the prompt, when `prompt` holds only its first 4,000 characters) |
| `session.baseline` | the folder has been frozen before the run | checkout, git_dir, head, tree, skipped, shared_with, drift, plain (true for a folder frozen by itself, outside git) |
| `session.started` | the agent reports it is running | harness_session_id, model, permission_mode, harness_version, billing, billing_source, skills (by name, in a run of a trial, from an agent that says) |
| `session.usage` | the agent made one model call | model, message_id, input_tokens, output_tokens, cache_read_input_tokens, cache_creation_input_tokens (and its 5m and 1h parts), service_tier, speed, final, call, cost_usd (Elamness's estimate), cost_basis, prices_as_of |
| `session.message` | the agent says something | text |
| `session.tool_call` | the agent calls a tool | tool_use_id, name, input, call_digest |
| `session.tool_result` | a tool returns | tool_use_id, is_error, content, result_digest |
| `session.permission_denied` | the agent's own checks refuse a call | tool_name, input, message, rule |
| `session.finished` | the agent reports a result | ok, result, asks (what its last message asks the person, when it ends by asking), error, num_turns, cost_usd (what the agent reported), query_cost_usd (the agent's own figure for this run, when it gives one), cost_covers, cost_run_usd (this run alone), cost_estimate_usd, provider, failure (why its provider stopped it, when the agent's typed fields said: class, code, status, resets_at; see Provider failures), usage, changed_files, changed_paths, added, deleted, tree_after, effects, effects_total, skipped, unshown (files that changed and that no diff shows, or not all of it), shared_with, peak_memory_bytes (null when never measured) |
| `session.failed` | the agent could not start, or died without a result | error |
| `session.cancelled` | a person stopped it, its model call used up its folder's budget, or its trial ended it | by (`budget`; `time` or `trial` in a trial), budget_id, spent_usd, usd, for a stop at the budget |
| `session.interrupted` | the daemon stopped while it ran, or the log could not be written when it ended | error |
| `inbox.opened` | something needs a person | item_id, kind, title, detail, data |
| `inbox.resolved` | a person decided, or a newer review replaced the item | item_id, decision, note, continued_session_id |
| `harness.limits` | an agent reports plan limits | harness, status, window, utilization, resets_at |
| `judge.verdict` | a judge has read a worker's run, or could not | verdict, notes, why, requirements (each thing the task asked for, as state, what and why), round, judge_session_id, harness, model, next, wording (a digest of the fixed words the judge was given) |
| `check.started` | a worker run that ended cleanly goes to its check | check_id, command, timeout, round, sandbox, unsandboxed, network, fixed, at_least, at_most |
| `check.finished` | the check ended, however it ended | check_id, result, exit_code, timed_out, seconds, output, output_bytes, cut, number, sandbox, unsandboxed, tree, changed_paths, changed_total, unshown, fixed_paths, appeared, why, next |
| `workspace.created` | a worktree is made | name, repo, path, branch, base |
| `workspace.removed` | a worktree is removed | forced, kept (the ref its uncommitted work was kept on, or null) |
| `rules.saved` | a person saved an allow rule for a folder | rule_id, folder, harness, rule, source, item_id |
| `rules.removed` | a person removed a saved rule | rule_id |
| `budget.set` | a person set a folder's budget, or changed its amount | budget_id, folder, usd |
| `budget.removed` | a person removed a folder's budget | budget_id |
| `copies.kept_for` | a person set how long the copies of folders are kept | days (null for good) |
| `copies.deleted` | the copies that these conversations' diffs are read from were deleted | conversations (the first session of each), why (`age` or `asked`), days |
| `plan.requested` | a person asked for a plan before a worker | plan_id, task, task_cut, cwd, workspace_id, worker, planner, judge, send_backs, start |
| `plan.drafted` | a planner wrote or revised the plan | plan_id, round, text, text_cut, done_when, session_id, answers |
| `plan.verdict` | the plan's judge read the newest plan, or there is no verdict | plan_id, round, verdict, points, answers, why, session_id, read_code, next |
| `plan.settled` | the worker started, or a person turned the plan down | plan_id, outcome, session_id |
| `task.created` | a person started a task | task_id, prompt, repo, commit, dirty, dirty_paths, attempts, check, judge, allow_tools, env_granted, default_rules |
| `task.attempt_started` | an attempt started, or could not | task_id, attempt, harness, model, session_id, workspace_id, error |
| `task.settled` | no attempt is still working, and the task item opens | task_id, item_id, signature, passed, attempts |
| `task.closed` | a person accepted an attempt through the task, or cancelled it | task_id, outcome, attempt, session_id |
| `trial.created` | a person began a trial of a skill | trial_id, folder, skill (name, description, source, digest, files, left_out, own_rules, commands), installed, harness, model, tasks (each past task as a run repeats it), wanted, times, allow_tools, setup, minutes, go |
| `trial.task_tried` | a past task's check was tried in clean copies | trial_id, task, fits, why, before, after (each: result, exit_code, seconds, ready_seconds (to make the copy ready), number, lacked, output), tests |
| `trial.prepared` | enough tasks fit, and what the trial takes is known | trial_id, times, why (when it takes more runs than asked for), item_id |
| `trial.started` | the person said yes, or it goes on by itself | trial_id |
| `trial.run_counted` | a run has ended, and says something of its side or nothing | trial_id, task, side, number, outcome (`passed`, `failed`, `no_answer`), why, opened |
| `trial.paused` | it cannot go on now | trial_id, why, until (null when it waits for the person), spares_plan, over_usd (what its runs had cost, when it asks because of that), item_id |
| `trial.finished` | it is over | trial_id, outcome (`finished`, `impossible`, `cancelled`), why, result (word, chance, chance_words, early), item_id |

Long text and large tool inputs are cut before they are stored. Thinking blocks are not stored.

Events only ever gain fields. A log written by an older version replays as it did: a field that is missing is filled in from what that log can know, and a test replays a log written by milestone 0 to keep it so.

### When it cannot be written

Most often because the disk is full. Nobody can watch, stop or judge what is not in the log, so nothing goes on that it does not take:

- A start, a decision or any other request that needs a new event is refused with status 507 (`log_not_written`) and the reason SQLite gave, such as "database or disk is full".
- A run whose output cannot be recorded is stopped. Its folder's budget would not hold either. A cancel, and a stop of the daemon, end the agent or the check first and are recorded after, so they work with a full disk too.
- The web screen, in a line below its top, and `elam status` say so, until what was missed is settled.

Every 30 seconds the daemon looks whether there is room again, at least 1 MB, and settles it. Where the end of a run was recorded and what follows it was not, that is done now: the item in the inbox, the check, the judge's verdict. A run, a check, a step of a plan or a landing whose end was not recorded is marked as interrupted, with the reason; a landing that had moved the branch is marked as landed. What still has to follow an end is known only in memory. When the daemon stops before there is room, such a run stays in the list as finished, with no item for it.

## Conversations

A session that continues another carries on the same conversation with the agent. Every session records the first session of its conversation (`root_id`), why it exists (`reason`), and how many times the work had been sent back before it (`round`).

| Reason | Started by |
|---|---|
| `start` | a person, with a new prompt |
| `follow_up` | a person, with `elam continue` |
| `approved` | approving a refused call |
| `resumed` | approving an interrupted run |
| `sent_back` | sending reviewed work back with a note; `sent_back_by` says who: `user`, `judge` or `check` |
| `retried` | retrying a run its provider stopped: a person approving its `failed` item, or Elamness at the set time or once another run on that harness works |

Every session also has a `role`: `worker`, `planner`, or `judge`. A judge with `judges` set reads one worker run; it is not part of the worker's conversation, and its verdict is an event on that worker session. A judge with `plan_id` set, and `judges` empty, checks a plan. A planner writes a plan and has `plan_id` set. Planners and judges are read-only. A planner's conversation goes on only through its plan's loop, and a judge session is never continued. The worker a plan starts also carries `plan_id`, and is a fresh conversation of its own.

## The judge

A worker session can carry a judge setup: a harness, a model and how often the judge may send work back. Continuations inherit it.

When a judged worker run ends cleanly, its review does not open at once. The session runner builds one prompt (`judging.judge_prompt`) and starts a judge session with it. When the judge ends, `judging.parse_verdict` reads its answer, a `judge.verdict` event is appended, and its `next` field says what follows:

| `next` | When | What happens |
|---|---|---|
| `sent_back` | revise, and send-backs are left | a `sent_back` worker session continues the conversation with the notes; `sent_back_by` is `judge` |
| `review` | a pass with something to look at, a revise with no send-backs left, or no verdict | the review item opens for the person, with the verdicts on it |
| `done` | a pass, and nothing changed | nothing; the run needed nobody |

Send-backs are counted since a person was last shown the work, so a person's own send-back gives the judge its send-backs again.

**One requirement at a time.** Before its verdict a judge goes through what was asked and gives each thing a line: `MET`, `NOT MET` or `CANNOT TELL`, with what shows it. A run that misses part of its task is a common way for work to go wrong (verification is the most frequent error class in [Harness-Bench](https://arxiv.org/abs/2605.27922), over seven harnesses and ten models), and "looks good" hides it.

- The verdict's `requirements` keeps the list: at most 30 lines, those not met kept first.
- The notes the worker gets lead with what is not met and what the judge cannot tell, and leave out what is met.
- The next judge is shown the last list and goes through it again, so nothing on it drops out between two rounds.
- What a judge cannot tell sends nothing back by itself. It is counted in the review's title and named beside it, since it is where a person should look.
- The list is asked for, not demanded: an answer without one is read by its verdict alone. A pass that says something is not met contradicts itself, so it is no verdict.

A judge that ends without a readable verdict, by failing, being cancelled or being interrupted by a restart, records a verdict of `none` with the reason, and the work goes to the person. After a restart the review is rebuilt from the frozen trees in the log.

## The check

A worker can carry a check: a command the person chose, such as `pytest -q`, with a timeout, how often it may send work back, whether it reaches the network, whether it runs with no sandbox, fixed paths, and bounds on a number. `checking.check_setup` checks it, and it is stored on `session.created` of the conversation's first session. Every continuation carries its parent's: `start` ignores a check given for a continuation, so nothing after the start request can set or change one. A judge, a planner and a plan's judge are refused one.

The loop's order is **worker, check, judge, person**:

1. The worker's run ends. A failure opens its item as before, and nothing else happens. A refused call in a run that ended cleanly goes to the check too; without a check it opens its permission item as before.
2. A run that ended cleanly goes to the check instead of to the judge or the review. `check.started` is appended at once, before anything that could wait, and the check runs in a task of its own, at most two at a time across the daemon.
3. With fixed paths, the conversation's first frozen tree is compared with the worker's tree. A changed path under a fixed one ends the check as `fixed_changed` without running anything.
4. The command runs through `sandbox.run` as `["/bin/sh", "-c", COMMAND]` (`cmd.exe` on Windows) in the run's folder, with the base environment (`child_env()` with nothing added), the state directory hidden, and only the end of its output kept. The protected names are recorded before it and looked for after it.
5. The folder is frozen again. That tree, and the paths the check changed, go on `check.finished`.
6. `checking.classify` decides the result, in this order: a protected path that appeared (`tampered`), a timeout, a non-zero status (`fail`), no number (`no_number`), a number out of bounds (`fail`), and only then `pass`. A check with no bounds is read with the test summaries in its output (below): one that reports a failure is a `fail`, and one where no test passed is `empty`.
7. A `fail`, `timeout` or `no_number` in a workspace, from a check in the sandbox with no network, runs the same check once more on the untouched base (below), and its result goes on `check.finished` as `base`.

| `next` | When | What happens |
|---|---|---|
| `sent_back` | `fail`, `timeout`, `fixed_changed`, `no_number` or `empty`, with send-backs left | a `sent_back` worker session continues the conversation with the end of the output; `sent_back_by` is `check` |
| `judge` | a pass, and the worker has a judge | the judge is asked, told in one line that the check passed |
| `review` | a pass with something to look at, the send-backs used up, or `error`, `tampered`, `cancelled`, `interrupted` | the review item opens, the check's result leading its title |
| `done` | a pass, no judge, nothing changed and no refused call | nothing; the run needed nobody |
| `permission` | anything but a pass, in a run with refused calls | the permission item opens as without a check, with the check's result on it; nothing is sent back |

A pass in a run with refused calls goes on as any pass, and the review item lists the calls, not approved, under `refused`. No permission item opens.

The check's send-backs and the judge's are counted apart, each since a person was last shown the work.

**Test counts.** `checking.test_counts` reads the summary lines that pytest, unittest, node's test runner (and tape), jest, vitest, mocha, rspec (and jasmine), cargo and go print, with colour codes taken out: passed, failed (errors included) and skipped (anything that did not run). Only pytest's last summary counts, since a plugin's own tests print the summaries of the runs they make; cargo's lines add up, one per test binary, doc tests included; go names its tests only with `-v`, and without it only a run where no package had a test to run is known. An output with no summary it knows claims nothing, and the exit status decides as before. The counts go on `check.finished` as `tests`, on the review item, in the item's facts, in the judge's note on a pass, and in what the worker is told when a fail or an `empty` sends the work back. A check with bounds is read by its number alone, the person's own measure.

**The untouched base.** `gitinfo.materialize` writes the conversation's first frozen tree into a new folder under `bases/` in the state directory, from the repository's objects alone: no checkout, index or hook of the repository is used, and the folder is removed when the check ends (and at start, for one a stopped daemon left). The check runs there as in the run's folder, in the same sandbox. One run serves every round and every task attempt with the same repository, tree and check setup; later askers wait for the first. Then `git ls-files --others --ignored --directory` in the run's checkout lists what git ignores, and whatever of it the copy still lacks after its own check ran is recorded as `lacked`, such as a virtual environment the agent installed. The copy is never given the run's ignored files: an editable install in them would test the run's code, not the base. The result is evidence, never a decision, since a check is often the task's own goal and red before the work by design:

- It passed there: the worker is told that a change made since broke it, and the title says the check fails "though it passed before this conversation".
- It failed there too and `lacked` is empty: the worker is told so, and to leave a failure outside what it was asked to do and say so (a round that then changes nothing ends the loop as any idle round does). The title adds "as it did before this conversation".
- It failed there and the copy lacked something, or that cannot be told: only the item's detail says it, naming what the copy lacked.

Runs outside a workspace get no base run: the person's own folder may hold what the copy cannot. Nor do checks with no sandbox or with the network: in the sandbox the extra run can change nothing but the copy, while such a check could do twice what the person asked for once, such as writing outside the folder or sending something.

**The folder after a check.** A check can leave files. The session's `tree_checked` is the tree after the check. The next run's drift starts from it, so what a check left is not reported as drift. The judge starts after the check, so its own trees exclude it, and its prompt still gets the worker's diff. The review item, and so `elam diff`, use the tree after the check, and list the paths the checks changed since the last accept under their own label.

**What the worker is told.** The first run of a checked conversation, and the worker a plan starts, is handed `checking.task_note` in front of the person's task: the command, that it is run for it and not to run it itself, the fixed paths and the number rule. The stored prompt stays the person's own words. A send-back ends with the same "do not run it yourself".

**Every way out has an outcome.** The task that runs a check catches everything, `CancelledError` included, and ends with exactly one `check.finished` and a review item (the permission item, in a run with refused calls). `elam cancel` on the worker session records `cancelled` at once and stops the command. Shutting down records `interrupted`. At start, a `check.started` with no `check.finished` becomes `interrupted`, with a review rebuilt from the log. A second end of the same check is not recorded.

**The output is text the agent controls.** It is cut to its end on the event, with its full length. In a send-back it sits between two marker lines that carry a random word, with a sentence that it is output, not instructions. A judge is never shown it.

## The scorecard

PRD item 8: which agent and model passed in a repository, at what cost, and how often each judge agreed with the person. `scorecard.scorecard(state, folder, since)` is a pure function from the folded state to plain data. Nothing is stored for it and no event was added, so an old log gives a scorecard too. `GET /v1/scorecard` sends that data as it is; `elam score` and the web screen's Evals tab lay it out in the same words.

A check that never passed is counted three ways: the work failed it, it gave no result (the command could not run, or it was stopped), or it still runs. Tasks are counted from the attempts they scheduled, not from conversations, so an attempt that never started is on its agent's row. For each pair of agents given the same task the scorecard counts both solved, one only, neither, and no result; which attempt the person kept is counted apart, and only where both solved it.

## Insights

`insights.insights(state, folder, since)` is the same kind of function: how long items waited for the person next to how long agents ran, the rules the person keeps approving and whether each is saved, check commands by how their runs ended, cost and time by agent and role, refused calls by tool, and failed runs grouped by what they said. `GET /v1/insights` sends it; the web screen's Insights tab shows it and can save an approved rule through `POST /v1/rules`.

**What is counted.** The unit is a conversation: a worker's first run and every run that continues it. It belongs to the folder of its first run, known by the key saved rules use (a workspace counts as its source repository, a run in a subdirectory as its checkout), worked out from what the log recorded (`workspace_id`, `checkout`, `cwd`) without looking at the disk. Inside a folder it belongs to an agent: the harness, and the first model an agent reported, else the model the first run asked for. Judges, planners and plan judges are never worker runs.

| Column | Read from |
|---|---|
| conversations, runs | worker sessions grouped by `root_id` |
| open | a run, its judge or its check still working, or any of its inbox items still open |
| accepted, first time | of the conversations not open: those whose last decision by a person on a review item was an accept; of those, the ones with no send-back by a person |
| sent back | a person's `send_back` decisions on its review items, each counted once, on the item |
| checks | `State.checks`: the first check passed, a later one passed, or none has |
| refused, cost, time | each run's `denials`, its reported `cost_usd`, and its `session.created` to its end |

A decision counts only when a person made it: an `inbox.resolved` by the `user` actor. A review the daemon closed as `superseded` is not one, and a permission item's approval is not an accept. Passing a conversation over for another attempt of its task (`passed_over`, on any of its items) is a person's decision too: after it the conversation counts as not accepted, and it is never a send-back.

**Judges.** A judge is its session's harness and model, else what the verdict names, else the worker's judge setup. A verdict of pass or revise counts as given. Agreement takes only the verdicts whose `next` was `review`, pairs each with the first review item of the conversation opened after it, and counts it when a person accepted or sent that item back: a pass accepted or a revise sent back is agreement, the other two are not. A verdict whose item was superseded, is still open, or was denied or dismissed is left out.

**Counts, never percentages.** Every cell is a count or "N of M", and "-" when there is nothing to count, so nobody reads much into two conversations. `--since DAYS` keeps the conversations whose first run started within that many days; a verdict or a check carries no time of its own in the folded state, so they follow their conversation.

## The task

PRD item 7 asks for several attempts: one prompt given to several agents at once, and the person picks one. `tasks.py` holds a `TaskManager`, owned by `Core` as the `WorkspaceManager` is. The session runner knows only that a session may carry a `task_id` and an `attempt` number, which its continuations inherit; the loop of worker, check, judge and person is not changed, and runs per attempt.

**Starting.** `TaskManager.create` checks everything that would refuse the start of any attempt first: the agents and models, the prompt, the check (and its sandbox), the judge, allow rules, variable names, the folder, and the free sessions (one per attempt, one more for a judge). Then it reads the repository's HEAD once, off the loop, with whether anything is not committed, and appends `task.created`. It makes one workspace per attempt from that commit, then starts every attempt with no wait between them, as an ordinary worker in its workspace with the task's prompt, check, judge, allow rules and grants. Each start, or the reason it failed, is a `task.attempt_started`. An attempt is handed exactly what `elam run` would hand it; nothing names the task or the other attempts.

**Settled.** A task is settled when every attempt is: its newest run has ended, no check of its conversation is running, no judge reads it, and no judge is on its way. Between two steps of a conversation there are moments where nothing runs and the next step is not in the log yet: a run has ended and its check is not started, a check passed and its judge's session is not made (the hand-off reads the diff first, off the loop). So the manager's listener on the store never decides anything inside another event's append. It notes the runs that are owed a verdict (a clean judged run with no check, and a check whose `next` is `judge`) until their `judge.verdict`, and schedules one look at the open tasks on the event loop, after the current step is done. That set is kept in memory: after a restart no judge is on its way, and the task settles from what the log holds. The look also runs once when the daemon starts, after stale sessions are marked interrupted.

**The task item.** When a task is settled and the newest run of some attempt, or that attempt's open items, differ from the last time it settled (its `signature`), the manager closes the older task item as `superseded`, appends `task.settled`, and opens one `task` item with the comparison in its data and detail. An attempt waiting on a person counts as settled.

**Choosing.** `accept` approves the attempt's open review item through `resolve_inbox`, exactly as `elam accept` does, resolves every other attempt's open items with `passed_over` as the person, resolves the task item, and appends `task.closed` with the attempt. It is refused while an attempt is working, for an attempt with no open review (unless the person accepted its newest review directly and nothing ran since), and for a closed task. `cancel` stops each attempt's running session, check and judge through `SessionManager.cancel`, then passes over what is open and closes the task. Neither deletes, merges, commits or pushes anything.

**Reading.** `State.tasks` folds the four events into a `TaskView`. The comparison is worked out from the folded state when it is read (`GET /v1/tasks/{id}`) and when the task item opens.

## Landing

A person who accepted an agent's work in a workspace can land it: `landing.py` puts the accepted frozen tree onto a branch of their own repository as one commit, after the conversation's check passed on the result. Its `LandingManager` is owned by `Core`. Only the API starts one (`POST /v1/landings`, actor `user`); nothing in the session runner, the tasks, the judge, the planner or the check refers to the manager, and a tripwire in `tests/test_rules.py` keeps it so.

**What lands.** The tree in `State.accepted` for the conversation, from the review item a person approved; never the workspace's folder as it is now, which a landing does not read or change. A task id means the attempt chosen through the task. At the request it is refused, with nothing recorded, when the conversation did not run in a workspace, nothing was accepted, the accepted review skipped files for their size, the repository is gone, the target is wrong (below), the work was not covered by reviews, or there is nothing new.

**The target.** `onto`, a local branch, else the branch checked out in the workspace's repository when the landing is asked for. Refused: a detached HEAD with no `onto`; a name that is not a local branch; an `elam/` branch; a target that does not contain the workspace's base commit, since landing there would carry other commits along; a target whose checkout a session is working in, or a conversation's check is still running in; and a branch in the middle of a rebase in some checkout. That last one is read from the checkout's `rebase-merge/head-name` or `rebase-apply/head-name`: git lists such a checkout as detached, would refuse to finish the rebase once the branch had moved, and would put the branch back without the landed commit if the rebase were aborted.

**The parent.** PARENT is the commit this workspace landed last, from any of its conversations, while the repository still has it; else the workspace's base. A person accepted diffs, and a landing puts a whole tree on a branch, so everything between PARENT's tree and the accepted tree must have been in this conversation's accepted reviews. `State.reviewed_from` follows them backwards: from the accepted tree to the tree its review starts from, on to the accepted review that ends there, and so on to the first. PARENT's tree must be one of these trees, or the landing is refused with up to 20 paths that differ. Those are read with `git cat-file --batch`, so the paths come from the same allowlist as every other git command of a landing. When the accepted tree is PARENT's tree there is nothing new.

**The commit.** The accepted tree's objects live in Elamness's own object store. `rev-list --objects` and `pack-objects --local`, reading that store with the repository as an alternate, pack only what the repository lacks, and `unpack-objects` writes it there. Then `commit-tree TREE -p PARENT` with the message on standard input: the person's `-m`, else the first line of what they asked for, without control or format characters, cut at 72: the first prompt they wrote in the conversation since its last landing, or the newest one they wrote when there is none since, and never the text of a send-back or an approval; a blank line; `Elamness-Session: ROOT`. It is never signed. Author and committer are whoever git's own identity rules name; with none, the landing ends in `error` with git's words.

**The queue.** One landing runs at a time per repository, keyed by its git common directory, in the order `landing.requested` was appended; each repository has its own runner, so different repositories do not wait for each other. At its start a landing looks at everything again: the target, PARENT and the review rule. It reads the target's tip T once, then makes L.

**Fast-forward or merge.** If T is an ancestor of L the result is L. Otherwise `merge-tree --write-tree` merges T and L with no checkout (git 2.38 or newer; an older git ends such a landing in `error`, and a fast-forward still works): a conflict ends as `conflict` with up to 100 paths, a clean merge that changes nothing ends as `nothing`, and anything else gives `M = commit-tree MERGED -p T -p L`, "Land NAME into TARGET".

**The check.** When the conversation has a check and the person did not say `--no-check`: with no merge and the conversation's newest finished check a pass on exactly the accepted tree, it is not run again, and `landing.prepared` names the check relied on. Otherwise the result is checked out with `git worktree add --detach` under `HOME/landings/LANDING_ID` and the conversation's command runs there through `sandbox.run` and `checking.classify`, with its own settings and the base environment, sharing the limit of two checks at a time with the conversations' checks (`SessionManager.check_place`). Only a pass goes on. The checkout and its worktree entry are removed on every way out, and leftovers of a stopped daemon at the next start. `HOME/landings` is one of Elamness's own files, so no agent is given a rule for it.

**The move.** The tip is read again: not T ends as `target_moved` with nothing moved. A session working in the target's checkout, a conversation's check still running there, or a rebase of the target begun meanwhile ends as `error`. Then `landing.prepared` is appended, and the branch moves: where the target is checked out (`git worktree list`) by `git merge --ff-only RESULT` in that checkout, so git itself refuses when the person's uncommitted changes are in the way (`blocked`) and keeps the rest. `git merge` moves whatever the checkout has checked out, so the checkout is asked which branch that is once more right before, and one that left the target ends the landing in `error` with nothing run; where it is checked out nowhere by `update-ref refs/heads/TARGET RESULT T`. The target is read back, and only the result commit there is `landed`. A checkout whose directory is gone is an `error`, never an `update-ref`.

**Git, one way.** Every git command goes through `landing.run_git`: a subcommand from a fixed list (`rev-parse`, `rev-list`, `cat-file`, `symbolic-ref`, `merge-base`, `pack-objects`, `unpack-objects`, `commit-tree`, `merge-tree`, `worktree`, `merge`, `update-ref`, `version`), `merge` only as `merge --ff-only`, with `core.hooksPath=/dev/null`, `core.fsmonitor=false`, `gc.auto=0`, `submodule.recurse=false` and `merge.autoStash=false`, `GIT_TERMINAL_PROMPT=0`, the base environment, no shell and a timeout. No hook of the repository runs, and git never stashes. A landing never pushes, fetches, names a remote, resets, switches, rebases or cleans, and moves no ref but the target, forward.

**Stop and restart.** A stop ends queued and running landings as `interrupted`, its check included; none is picked up again. One that already appended `landing.prepared` is left to finish. At the next start, a landing with `landing.prepared` whose result is the target's tip or an ancestor of it is finished as `landed`, and every other unfinished one as `interrupted`, so a landing that moved the branch is never recorded as one that did not. `cancel` takes a queued landing out of the queue or stops a running one and its check; once prepared it is too late.

**Reading.** `State.landings` folds `landing.requested`, `landing.started`, `landing.prepared` and `landing.finished` into a `LandingView`. Each carries the conversation's first session and the workspace, with `landing_id` in its data.

## Trials of a skill

A trial says whether a skill helps on a person's own work ([skill-trials.md](skill-trials.md) is the guide). `trials.py` holds a `TrialManager`, owned by `Core`. It repeats past tasks, each several times with the skill and as often without it, and counts which runs their own checks pass. No model judges anything, and nothing here needs a test suite written for it.

**A past task.** Any worker conversation that had a check, while the copies of its folder are kept (`pasttasks.describe`): the first prompt, the frozen tree it began from, its check, and the rules and variable names it had by its end. If the check passed at some point, the tree of that run is the task's solution. Those solved after more tries than one, with nothing added by the person, come first; one started several times from the same tree with the same words and check counts once. The copies of a task's conversation are kept as long as a trial that uses it is open.

**Can its check tell?** Before anything is spent, the check runs in a fresh copy of the start, where it must fail, and of the solution, where it must pass. A check often passes at the start because its test came with the work. Then the test files that the solution added or changed are kept, and put in place before the check of every run on both sides, after the agent has ended and what it left is frozen, so no agent sees them. A task whose check still passes at the start, or fails on the solution, is not used, with the reason in `trial.task_tried`; what a copy lacks because git ignores it is named there.

**The copies.** Each run works in a copy of its own under `workspaces/cp_...`, deleted when it ends (`gitinfo.stand_alone`): the tree as it was, in a repository of its own with the person's commits up to that one on a single branch, and no later commit, branch, tag, remote or hook. Its objects are read from the person's repository, in which no file is made or changed. A skill of the same name in the project is taken out of the copy without git missing it. `--setup` runs in each copy first, in the sandbox, with the network; the caches it fills are handed from one copy to the next while the trial goes on.

**The two sides** may differ in the skill alone. `skills.py` reads the skill's folder, takes its digest and makes the trial's own copy, without `allowed-tools` and `hooks`, which would give one side more than words. Claude Code gets a folder beside the copy with `--add-dir`, on both sides, empty on one. For Codex, which has no such option that would not also let it write there, the skill lies in the copy and git there ignores it. An installed skill is tried by switching it off on one side (`skillOverrides`), which only Claude Code can. An agent that lists its skills as it starts is held to its side: a run on the wrong one ends the trial.

**A run** is an ordinary worker session with `trial_id` set, `independent` of what else runs. It takes the folder's saved rules and budget, opens no inbox item, is never sent back or continued, and is left out of the scorecard and of the lists of sessions; what it cost is in Insights. `trials.answer_of` reads how it ended: `passed` and `failed` from its check, `failed` too when the agent gave up or ran out of time, and `no_answer` when it says nothing of the skill, because its provider stopped it, a person did or the daemon ended. One without an answer is made again.

**The order and the limits.** Every task runs once on both sides, then again; which side goes first alternates. At most two runs are at work at once, each until its check is done, so that agents do not run ahead of a slow check. One session is always left for the person, and one of the places for checks: all trials share the other. None starts once 80% of a window of the plan is used, unless the person has said to go on in spite of that. Nor does one start once the runs have cost twice what the person was told, until they say yes to that: a yes is for what was said. A trial that cannot go on is `paused`: until the provider's reset, for five minutes, or until the person approves its item. It does so by itself three times in a row without an answer at most.

**The verdict.** `odds.py` takes each task as a table of its own and works out exactly, in whole numbers, how often luck alone would deal out the passes at least this unevenly (Fisher's test, over all tasks together). Under 1 in 20, looked at from both sides, it is `helped` or `hurt`; else `no_difference`. A trial gets at least as many runs as could reach that. It ends early only when the runs that are left could no longer reach it, which changes no verdict. One that a person stops has none.

**Reading.** `State.trials` folds the events into a `TrialView`; `trialreport.py` says in words what there is to say of it, the same for the terminal, the inbox and the web screen. After a restart `look` drives every open trial on from what the log has.

## The plan

A request can ask for a plan to be settled before a worker starts. `plan.requested` stores the task in full up to 60,000 characters, and the worker exactly as the person asked for it: harness, model, allow rules, variable names, workspace and judge. `planning.py` holds the prompts and reads the answers; the session runner drives the loop, and `State.plans` folds the events into a `PlanView`.

1. A planner (role `planner`, read-only) reads the code and writes the plan, ending with a `DONE WHEN:` section. `plan.drafted` stores it in full.
2. A fresh judge session (role `judge`, read-only) reads the task, the plan and its own earlier points with the planner's answers. It raises `POINT:` lines and ends with `VERDICT: AGREE` or `VERDICT: REVISE`. `plan.verdict` records it, with whether the judge made a tool call that was not refused (`read_code`).
3. On revise, the planner's conversation goes on with the points. It accepts or contests each one and writes the whole plan again. The judge then withdraws or keeps each contested point.

| `next` | When | What happens |
|---|---|---|
| `revise` | revise, or an agreement beside a kept point, with send-backs left | the planner goes on with the points to answer |
| `start` | agreement with no open or contested point, and `start` is `auto` | a fresh worker starts with the task and the plan; `plan.settled` says `started` |
| `ask` | agreement with `start` set to `ask`, a point still contested at the cap, or no verdict | a `plan` inbox item opens |

Send-backs are counted since the person was last asked about the plan, so a person's send-back gives the loop its send-backs again. A planner or judge that fails, is cancelled, cannot start, is interrupted, or changes files while no other session works in the folder records a verdict of `none`, and the plan goes to the person. After a restart, a plan still planning with nothing running gets the same.

When the worker a plan started has a judge on the result, `judging.judge_prompt` is given the agreed plan and its done list, and the task from `plan.requested`.

## Sessions

A session is `starting`, then `running`, then one of `finished`, `failed`, `cancelled` or `interrupted`.

The daemon owns the agent process, so a run goes on when the client that started it goes away. For each run it:

1. checks the directory is under an allowed root, and is not `/` or the home directory;
2. checks the model name and allow rules cannot be read as command-line flags;
3. starts the agent in its own process group, with an environment built from a short allowlist and the prompt on standard input;
4. reads the agent's output line by line through the adapter's parser, and appends an event for each thing it reports;
5. when the agent exits, stops anything it left running in the background, and freezes the folder again to see what changed.

**The budget for a folder.** A person can set how much the runs in a folder may spend, in US dollars (`elam budget set 5 -C DIR`, or the session page). It belongs to the folder saved rules belong to: a workspace's source repository, or the checkout a run is in. It counts from when it is set: every model call a run in the folder makes after that, unless the run is on a sign-in, since a plan is not charged per call. A run whose billing the agent did not report is counted, since it may be charged. What it counts is Elamness's own estimate of each call at its maker's list prices (Anthropic's for Claude, OpenAI's for the models Codex runs), the same as `elam calls`; a call with no estimate (a model on neither list, such as the reviewer Codex runs on its approvals, a service tier other than the standard one, or a count that never became final) cannot be counted and is shown apart. Setting it again changes the amount and keeps the count; removing it ends it, and a new one counts from zero. It is held in two places. A run does not start in a folder whose budget is used up, whoever starts it: a person, a send-back, a judge, a retry; an internal start that is refused goes to the person as the work would have, so a judge refused by its budget ends as no verdict. And after every counted call, a run whose call used it up is stopped the way a person stops one, and a `budget` item asks whether to resume it once the budget is raised. The call that used it up has been made, so the budget can be passed by that call and by the calls other runs in the folder make before their next one is counted.

A process the agent left behind cannot keep a session open. Once the agent itself has exited, its process group is asked to stop, then made to, and the output pipes are let go of even if something outside the group still holds them.

## What a session starts with

- **Allow rules.** The ones the person gave, in the agent's own syntax. A worker started in a workspace also gets the adapter's workspace rule: for Claude Code, one `Edit` rule for that worktree. A worker's first run also gets the rules saved for its folder and harness, with `{folder}` put back as its own folder. A continuation carries what its parent had.
- **Deny rules for Elamness's own files.** The session runner hands every adapter the list of files no agent should touch. The Claude adapter turns them into `Read` and `Edit` deny rules, which win over allow rules.
- **Environment.** The short allowlist, plus any variable the person named. Names are checked against a list of prefixes that are never passed, and values are read from the daemon's own environment, so a request can pass on what the person's shell had but cannot inject a value.

When an agent refuses a call, the adapter works out the one rule that would let that exact call through. It gives none for a path Claude Code protects from its own allow rules, and the session runner gives none for a call that was refused although its rule was already there. Either way the inbox item says why and cannot be approved, because an approval would only be refused again.

**A call approved once.** For some calls no rule says enough: a rule names an MCP tool or a web search whole, and a web fetch by its domain, so the rule from one approved send or fetch would let every other call to that tool through for the rest of the conversation. For such a call the adapter also records a digest: SHA-256 of the tool's name and its whole input as JSON with sorted keys and whole numbers written as integers, taken before the input is cut for the log. A call whose input it never saw cannot be approved. Approving the call, without always, gives the run that carries on no rule for it. That run's `--settings` add a `PreToolUse` hook instead, matched on the tool's name, that runs `python -I -m elamness.agents.once FOLDER DIGEST...`, isolated so that a module in the run's folder cannot stand in for it. The settings name it as a program and its arguments (Claude Code 2.1.139 or later), so no shell reads it: on Windows without Git Bash that would be PowerShell, which prints a quoted path instead of running it. The hook reads the call Claude Code is about to make. When the call's digest is one it names and is not used yet, it marks it used in FOLDER, by creating a file that only one call can create, and answers allow. For any other call it answers nothing, so Claude Code's own check decides, and a deny rule still wins over the allow. FOLDER is the run's own, under the state directory's `once`, which is one of Elamness's own files; it is removed when the run ends, and a daemon that starts removes any left behind. So the call goes through once, in that run only: a retry after a provider stopped the run, a resume and a later follow-up are not given it, and ask again. A second identical call, or one a rule refuses all the same, is refused in the run. Its item says the call was approved once already in that run and can be approved again, since the next run gets a fresh folder. When the call's file is not in FOLDER, the hook never let it through, because the person's settings turn hooks off or their Claude Code is older; the item says that instead, and that approving for the folder needs no hook. Approving always adds the tool's rule for the rest of the conversation and saves it for the folder, as for any call. Only Claude Code runs are given such calls. Checked on Claude Code 2.1.352 against a local stand-in for the API, with a shell command and a stdio MCP server: the first identical call went through and the second was refused.

## Frozen folders and the diff

Before a run starts and when it reports its result, the working tree is frozen as a git tree. The diff of a run is the difference between the two trees, so it stays right in a checkout that was already dirty, and when the agent commits its own work.

Freezing must not disturb the checkout, so it does not write to the checkout's own index or object store:

- the tree is built in a copy of the index, in a temporary directory. The copy keeps the index's own modification time: git compares by content every file changed in or after the second its index was written, and trusts size and time for the rest, so a copy stamped "now" would leave a same-size edit made in that second out of the tree;
- the objects it needs are written under `objects/` in the state directory, with the repository's own objects read through git's alternates mechanism;
- no branch, ref or stash entry is made.

The trees stay readable after the folder moves on, and after a workspace is removed, because nothing they need lives in the working tree. If a tree cannot be written, the older comparison of `git status` output still says which paths changed.

**What a diff does not show is named.** A changed file over 2 MB is not copied. One that was in the tree before stays in it as it was, or the diff would say that it was deleted. Its name goes on the session as `unshown`: it counts as a changed file, the review and the diff name it, a judge is told of it, and a change to it under a `--fixed` path is caught. Files git ignores are not in a tree. When an agent reports that it edited one, the edit is listed with the commands, as "Write .env (not in the diff)".

**No hook runs when Elamness looks.** A repository can name a hook, and a file monitor, for git to run while it reads the files, and an agent can write there. Both are turned off whenever Elamness freezes a folder. A clean filter still runs; see below.

Two sessions in one checkout see each other's edits. That is allowed, because people do run several agents in one folder, and each session records which others ran beside it so its review can say the diff may include their changes.

The same folder can also change between two runs of one conversation, when another agent or the person works in it. A session that continues a conversation compares the tree it starts from with the tree the previous run ended on, and records the paths that differ as `drift`. The review names them.

One thing does reach the repository: `git add` runs the repository's clean filters, so a filter that keeps its own files, as git-lfs does under `.git/lfs`, still writes them.

### How long the copies are kept

A diff is read from copies of the folder, and with every run there are more of them. `copies.py` deletes a conversation's copies 30 days after nothing needs them any more; `elam copies keep` sets other days, or `forever`. The log itself keeps every run, the names of the files it changed and every decision.

**When nothing needs them.** Every run of the conversation has ended, with its judge, its check and its landings. None of its items is open, its task is closed and its plan settled. What a person accepted in a workspace was landed, or the branch had it already, or the workspace was removed. The days are counted from the last of these moments, and work less than a minute old always stays.

**What goes.** Conversations in one folder share what is the same in their copies. So `copies.deleted` is appended first, which takes the trees out of the folded state, and then the folder's store is swept: what the trees still in the state name stays (`git rev-list --objects`, over that store alone), and the rest goes, out of packs too. A store that no tree needs goes whole. The person's repository is not opened.

**Never under a run.** Whoever freezes a folder or hands a frozen tree on goes through a gate, side by side with others, and comes out when the log names the tree. A deletion waits up to 10 seconds until nobody is inside, and holds them up for one store at a time. A store is marked on the disk before the event is appended, so when the daemon stops halfway the next one goes on. The daemon looks a minute after its start and then every hour.

**Afterwards.** In place of a diff, Elamness says that its copies were deleted, and on which day. The conversation can still go on. Its next review starts from the tree last accepted if that was landed, since it is in the person's repository; else from the folder as the first run with a copy found it, and it says which run that is (`starts_at_run`). A judge is told how many runs the diff leaves out, so that it does not call their work missing. A failed check is not compared with the untouched base any more. For `--fixed`, the names in the log stand in for the copies.

### A folder without git

A folder in no checkout, or in one that ignores it, is frozen by itself (`freezing.py`). Elamness keeps a bare git repository of its own for each such folder, `objects/folder-...`, named after the folder's path, and reads the folder into trees there. Nothing is written in the folder, and no `.git` appears in it. From then on everything is as in a checkout: rounds, drift, accepting, sending back, the judge, the check. When the agent runs `git init` there, the conversation goes on being compared the way it began.

There may be no `.gitignore` to say what matters in such a folder, and it can hold anything, so:

- **Left out by name:** installed packages, caches and other tools' records (`node_modules`, `.venv`, `__pycache__`, `.next` and the like: `LEFT_OUT_DIRS`), besides whatever a `.gitignore` there names. A repository inside the folder is looked into by its own rules. A file that was looked at before a run is looked at after it too, whatever a new `.gitignore` says.
- **Named, and never copied:** a file over 2 MB; one that cannot be read; one whose content is only in the cloud, since reading it would download it; one whose name says that it usually holds a password or a key (`SECRETS`: `.env`, `*.pem`, `credentials`, `id_ed25519` and the like), since a diff may be sent to a judge; and what is left when 20,000 files, 100 MB or 20 seconds are used up, the smallest being copied first. These are compared by size and time, and a changed one is `unshown`.
- **Not compared at all:** a folder with more than 200,000 files, or whose files take more than 15 seconds to list. The run then has no diff. Its edits are listed like commands, and the review, the run's page and its last line say that what changed is not known.

The files are taken byte for byte: no filter, no change of line ends. Only files whose size or time changed since the last look are read again. On an Apple laptop a folder of 2,000 files (10 MB) takes half a second at the first look and a tenth of one later; 15,000 files (74 MB) take three seconds, then a third of one. Without git on the computer, files are compared by size and time alone, and the changed ones are named.

`--fixed` asks for a checkout, and only work done in a workspace's checkout can be landed.

## Commands outside the diff

A diff does not show a command that ran on another machine, a file written outside the checkout or a call to an outside tool. Each tool call is therefore classified as it arrives, and the ones that may have changed something the diff will not show are kept on the session as `effects`, with whether they succeeded.

The classification is a guide for a reviewer, not a permission check. It is deliberately one-sided: a shell command is left off only when every part of it is a known read-only program with no redirect, background job or substitution, no option that writes a file or runs another program (`sort -o`, `git -c diff.external=...`) and no variable that can (`PATH=... ls`), and anything it cannot parse is listed. PowerShell has its own list and is held to plainer words: a command with a variable, a block, a bracket or a share in it is listed. One for `cmd.exe` always is. Refused calls are never listed, since they did not run.

Cancelling sends the process group a polite stop, then a hard one five seconds later. When the daemon stops, running sessions are marked `interrupted` and their agents are stopped. Closing the terminal window it runs in is such a stop, unless it was started with `nohup`.

**A daemon that is killed, or crashes, can stop nothing,** and an agent does not notice that it is gone: a real Claude Code whose daemon was killed went on changing files and calling its model for as long as it was watched. So its programs are ended from outside.

- On Windows a run's job ends with the daemon that holds it.
- On macOS and Linux the daemon starts a second small program before its first run, the guard (`guard.py`), and tells it through a pipe what it starts and what has ended. The pipe closes when the daemon goes, whichever way that is. Then the guard ends what is left of those, and every program that carries one of that daemon's marks, with what runs under them: a polite stop, and a hard one after five seconds. Every run and every check has such a mark in its environment (`ELAMNESS_RUN_MARK`), and so has what it starts. The mark begins with a digest of the state directory, then says which daemon.
- A guard that was killed is started again for the next run. When it goes together with its daemon, the next daemon of that state directory ends what carries a mark of an earlier one as it starts. On a Mac that misses a check made only of the system's own programs, such as a shell script that calls no others: macOS hides their environment.

The next start finds the sessions still marked as running and marks them as interrupted.

## The inbox

An inbox item is something that waits for a person. Each session opens at most one when it ends, and at most one while it runs, when it has gone quiet.

| Kind | Opened when | What approving does |
|---|---|---|
| `permission` | the agent was refused one or more tool calls | starts a session that resumes the conversation with the listed rules allowed; a call no rule names exactly goes through once, in that session (see A call approved once) |
| `question` | the run ended by asking the person something and left nothing to review | nothing: it is answered with `send_back` or left with `dismiss`; the daemon closes it (`superseded`) when the conversation goes on in any other way |
| `failed` | the run failed | records the decision; for a run its provider stopped, retries it in its own conversation (see Provider failures) |
| `review` | the conversation has changes or commands a person has not accepted | accepts them: the next review of the conversation starts from this point |
| `task` | every attempt of a task has stopped working | nothing through this route: `elam task accept` or `elam task cancel` settles it |
| `interrupted` | the daemon stopped mid-run | resumes the conversation |
| `plan` | a plan was agreed with `start` set to `ask`, a point stayed contested after the send-backs, or there was no verdict | starts the worker with the plan as it stands |
| `trial` | a trial of a skill is ready, waits, or is over | starts it, or goes on with it; once it is over the item only says how it ended. `dismiss` and `deny` stop one that is ready or waits |
| `landing` | a landing ended as `conflict`, `check_failed`, `target_moved`, `blocked`, `error` or `interrupted` | nothing: it can only be dismissed; the daemon closes it (`superseded`) when the conversation is landed again |
| `budget` | a run's model call used up its folder's budget, and the run was stopped | resumes the conversation, once the budget allows a start again; `deny` is refused |
| `quiet` | a running agent has said nothing for 15 minutes while its programs did no work for 5: no program started or ended, and together they used under 2 seconds of CPU | nothing: `deny` stops the run and `dismiss` lets it go on, asked about again only after another 15 quiet minutes; the daemon closes it (`dismiss`, by the system) when the agent says anything or the run ends |

A `review` item covers everything since the conversation was last accepted, or since it began: the changed paths with line counts, the two frozen trees, and the commands outside the diff from every run in between. A conversation has at most one open review item. When a later run opens a new one, the daemon closes the older one with the decision `superseded`.

A review item on a checked conversation carries the check in its data: the command, the result, the exit status, the seconds, the number, the sandbox or none, and how many times the check sent the work back. For anything but a pass its detail holds the end of the output.

An agent that runs without a terminal cannot ask and wait: it puts the question in its last message and stops, and its program reports a run that went well. `asking.py` reads that message by its form (a question mark, or words such as "let me know which", at its end, with little but a list of options after them), and `session.finished` carries what it asks as `asks`. With nothing to review it opens a `question` item, which also holds the end of the message, where the choices are named. With something to review, the review says it: "it asks you something" in the title, and the question under it. An answer a judge has passed opens neither, since the judge found that everything asked for was there. A miss leaves the question on the session's page only.

`send_back` is a fifth decision, for review, plan and question items. It needs a note. On a review it starts a session that continues the conversation from its newest run with that note, so sending back never forks a conversation. On a plan it continues the planner with the note. On a question the note is the answer: it is sent as it is, as a follow-up, and the scorecard does not count it as work sent back. `deny` and `dismiss` on a plan item settle the plan as refused or dismissed and start nothing.

`passed_over` is a sixth decision, made only through a task: on the items of the attempts a person did not choose. It is the person's, never an accept and never a send-back.

`deny` and `dismiss` only record the decision, but for a `quiet` item, where `deny` stops the run. Nothing stops a run for being quiet by itself: a long build or test run says nothing either, so silence alone is never a reason, and the item only asks once the run's programs, read from the process table every 2 seconds, have done no work. A Claude Code process waiting on a model request that never answered used about 0.1 seconds of CPU a minute. Where the process table cannot be read, no quiet item opens. A `permission` item lists, for every refused call, the exact rule an approval would add, or, for a call no rule names exactly, that approving lets that exact call through once and that approving for the folder lets every call of the tool through, so approving never allows more than what is shown. When no exact rule exists for a call, the item says so and cannot be approved; the person can continue the session and name what to allow.

## Provider failures

A run can end because its provider stopped serving it: the sign-in is no longer accepted, the plan's allowance is used up, the account has no credits, or the service did not answer. That says nothing about the agent's work, so such a run never counts as the agent's failure and never uses up a task's attempt. `failures.py` names the classes, and each adapter reads them from its agent's typed fields only. A sentence is never read: providers reword them, and a wrong reading would quietly take a real failure out of an agent's record. What the typed fields do not say is an ordinary failure, as before.

| Class | Meaning | Read from |
|---|---|---|
| `signed_out` | the provider no longer accepts the sign-in | an HTTP 401: Claude's `api_error_status`, Codex's `unauthorized` or a 401 in its code |
| `no_login` | no sign-in was found, so no request went out | Claude's `authentication_failed` with no status |
| `refused` | the provider declines this sign-in here | Claude's code for an organisation that does not allow the sign-in |
| `no_credits` | the account's credit balance is too low | Claude's `billing_error` |
| `limit` | the plan's allowance is used up until its reset | Claude's rate-limit reading `rejected` (not on extra usage) before a `rate_limit` stop; Codex's `usage_limit_exceeded`, with the reset of its full windows |
| `unavailable` | overloaded, a server error, a passing 429 or 403, no connection | a 403, 408, 429 or 5xx status, Claude's `server_error` or `rate_limit`, Codex's overload and connection codes |
| `no_model` | the model asked for is not served | Codex's `model_not_found` |
| `context_full` | the conversation no longer fits the model | Claude's `prompt_too_long`, Codex's `context_window_exceeded` |

A 403 is never a sign-in failure on its own: it is also a firewall's page, which no sign-in changes. A Claude result that stopped on its own bound (`error_max_turns` and the like) is the agent's, whatever it met on the way, and so is a subagent's error the main agent went on from. `context_full` is named on the item but stays the agent's: the run itself grew past what the model takes.

Every other class is held. The run's `failed` item says what stopped it and what to do (sign in again, add credits, wait for the reset), and carries `failure`, `harness`, `retry`, `retry_at`, `retry_when_back`, `todo` (what to do) and `said` (what the agent said) in its data, so the screen can lead with what to do and fold a provider's long error. Approving it, the Retry now button, starts a `retried` run that resumes the agent's own session with a note saying why it stopped. The agent's session holds the request even when it never reached the model, so it goes on from there. `no_model` cannot be retried as it is: only another model fixes it.

Elamness retries a held run by itself, and closes its item as it starts the retry:

- A used-up allowance with a known reset: a minute after the reset (`retry_at`). Another run that works does not bring it forward: that run may draw on another model's allowance, so an early retry would stop again.
- A provider that did not answer (`unavailable`): after 5 minutes, then 15, then 45 (`retry_at`), or sooner once another run on the same harness works.
- Any other held run, and an allowance whose reset is not known: once another run on the same harness works (`retry_when_back`), since the provider answers again. A sign-in or a credit balance is the person's to fix, so these never retry on a timer.

The daemon looks for retries that are due every 30 seconds and once as it starts, so a retry waits out a restart or a sleeping Mac. A conversation whose last runs were three retries in a row waits for the person instead. An item whose conversation has a later run is closed as out of date, never retried. A held run is not an active one, so nothing keeps the Mac awake for it.

In Evals, a conversation whose newest run is held is counted apart (`provider`, shown as Stopped) and is neither open nor closed, so it does not lower an agent's accepted share. A task attempt held that way has the outcome `provider`: it is left out of Solved and counts as no result in the head to head. An attempt whose retry is due at a set time is still running, and its task does not settle until the retry has run. A person may still choose another attempt meanwhile: the held one is then passed over, like a cancelled task's, and never retried. Insights groups failed runs by their class, however the provider worded them.

## Adapters

An adapter is one small module per agent CLI. It provides:

- `detect()`: is the program installed, which version, and is it signed in. It asks the program's own status command and keeps only the answer to "signed in, yes or no, and with what kind of login".
- `launch(request)`: the command line, the text for standard input and any extra environment.
- `parser()`: an object fed one output line at a time, returning normalized items: `started`, `message`, `tool_call`, `tool_result`, `denied`, `limits`, `finished`.

Rules every adapter keeps: it never opens the CLI's credential files, it never passes a flag that skips the CLI's permission checks or sandbox, and it never makes an agent's permissions wider than the user configured them.

**Claude Code.** Started as `claude -p --output-format stream-json --verbose --include-partial-messages --permission-mode default`, with `--model`, `--resume` and `--settings` when needed. Allow rules go in as `--settings '{"permissions":{"allow":[...]}}'`, so a rule is never split on its spaces or commas. Every run starts with `--permission-mode default`, whatever looser mode the person's or the folder's settings name, the way a Codex run starts in the sandbox Elamness chose: a mode such as acceptEdits, or one that skips every check, would let calls past the inbox, and the flag outranks both settings files (checked on Claude Code 2.1.352). A stricter mode the settings name, plan or dontAsk, is passed instead, since no run may get more than the person configured. Elamness reads `permissions.defaultMode` where Claude Code 2.1.352 does, from the first file that names one: the run folder's `.claude/settings.local.json`, then its `.claude/settings.json` (in the folder the run starts in only, not a parent), then the person's own `settings.json` in `CLAUDE_CONFIG_DIR` or `~/.claude`. Only plain files up to 1 MiB are read, so a pipe in a folder cannot hold a launch. A person who wants edits in a folder to go through saves an `Edit` rule for it once. The mode in effect is recorded in `session.started`, and if a run still reports a mode other than default, plan or dontAsk, it is shown with what it may let through unasked. A judge or a planner is handed only what it uses: `--tools ""` for a judge on a result, which has everything in its prompt, and `--tools Read,Grep,Glob` for a planner and a plan's judge. `mcp__*` joins its deny rules, and `--strict-mcp-config` keeps the person's MCP servers from being started for it; where an organization sets the servers (`managed-mcp.json`) Claude Code exits at that flag, so there the rule alone holds. Such a run starts in the default mode even where the settings name plan: that mode allows more than those tools can do, and it tells the agent to write a plan file and to end by asking a person. Two variables go in the environment: `CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1` on every run, since naming the terminal costs a model call, and `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` on task attempts and judges, since auto memory is one pool for every worktree of a repository and those runs must each be their own. Elamness starts the program and does not use the Agent SDK: the program is what a subscription login is for.

A refused call maps to the narrowest rule that would let that exact call through:

| Refused call | Rule |
|---|---|
| `Bash` with one simple command | `Bash(<the command>)` |
| `Write`, `Edit`, `MultiEdit`, `NotebookEdit` on a path | `Edit(<that one path>)` |
| `Read` on a path | `Read(<that one path>)` |
| `WebFetch` of a URL | `WebFetch(domain:<its host>)` |
| `WebSearch`, or an MCP tool | the tool's name |
| a shell command with `*`, an operator such as `&&` or a pipe, a redirect, or a command substitution | none |
| any other tool, or a path with pattern characters | none |

The rules for a web fetch, a web search and an MCP tool let more through than the call, so approving such a call, without always, lets it through once instead (see A call approved once).

Claude Code says why a run failed in typed fields: the `error` of the main agent's assistant message, the result's `api_error_status`, `terminal_reason` and `subtype`, and the last rate-limit reading. Those are what Provider failures reads.

Claude Code's own rules explain the shell row. In a `Bash` rule a `*` matches any text, so a rule made from a command that contains one would allow more than that command. Claude Code also checks each part of a compound command, and each redirect target, on its own, so a single rule for the whole text would not let it through.

**Codex.** Started as `codex exec --json -`, or `codex exec resume --json <id> -` to continue. Commands run in Codex's own sandbox, and Elamness always names it on the command line: `--sandbox read-only`, or `--sandbox workspace-write` when that is allowed (`-c sandbox_mode=...` on resume). So a wider sandbox in the user's Codex configuration is not meant to apply to a run started here; [milestone-0.md](milestone-0.md) says how far that was checked. `danger-full-access` and the bypass flags are never passed, and neither is `--skip-git-repo-check`. On Windows every run also names which of Codex's sandboxes it gets, and none starts before `codex doctor` has said that this one is set up ([windows.md](windows.md#codex)). Codex hands each command to a shell and reports the two as one line (`/bin/zsh -lc '...'`); the shell is taken off the command and named beside it (`shell`) when it is the system's own, and left where it is when not, since it could then be any program. A judge or a planner is also started with `agents.enabled=false` (codex-cli 0.145 or newer), `features.multi_agent_v2=false` and `web_search="disabled"`, so it starts no helper agents and searches nothing, and a judge on a result with its command tools off. Its stream gives a failed turn only as words, so once the process has ended Elamness reads that turn's typed code (`codex_error_info`) and the last plan reading from the thread's own session log under `$CODEX_HOME/sessions`. The stream gives token counts only for the whole turn, with no model, so each model call is read from the same logs while the run goes on: a `token_usage_record` for each model response, with its model and counts, and a `raw_response_completed` event for each call of the reviewer that checks approvals, read once per response since some reviews have no record. A helper agent keeps its calls in a log of its own, whose first line names the thread that started it. Only lines written after the run's process started count, since a resumed thread's log holds the earlier runs' calls, even those written a moment before a send-back starts the next run. A call takes its thread's newest service tier, and when its record names no model (`codex exec` 0.171.0 leaves it out), the model the thread was set to; both are in the settings line Codex writes at each turn's start. Codex's input count holds its cached and written tokens, so a call's plain input is what is left. The turn's finish waits until the process has ended and the last call is in. The calls are priced at OpenAI's list prices: the standard tier, cached input, the 30-minute cache write that `codex exec` always uses, and the long-prompt price for all of a request with over 272,000 tokens in.

**Mock.** A stand-in that reads directives from its prompt. The tests use it, and it is a way to try Elamness without spending anything. The free demo run on the web screen is one of its runs: `demo.py` makes a new practice project for it, a small git repository under `workspaces/`, and the mock agent does there the one task it knows in plain words. It never runs in a project of the person's, since it changes a file. The project has a test and the run a check, which the first try breaks. Where there is no sandbox, and on Windows so far, that check runs without one: all it runs is what Elamness wrote. `elam demo` starts a daemon with a temporary state directory and a free port, starts that run, tells it in the terminal and opens the web screen; when it ends, the directory is deleted.

## The API

Everything, `elam` included, goes through one HTTP API under `/v1`. JSON in, JSON out. Errors are `{"error": {"code", "message"}}`.

| Route | Does |
|---|---|
| `GET /v1/health` | version, since when this daemon runs (`started_at`), state directory, allowed roots, counts, what is at work (`at_work`: runs, checks, landings and trials), plan limits, the sandbox found, and why the log could not be written, if it could not (`log_error`) |
| `POST /v1/stop` | stop the daemon once it has answered; refused with `conflict` while anything is at work, unless `interrupt` is set, and the answer says what that interrupted |
| `GET /v1/harnesses` | the agent CLIs and whether each is installed and signed in |
| `GET /v1/setup`, `POST /v1/setup/git`, `POST /v1/setup/demo` | what a first run still needs; install Git for Windows; make a practice project and start the free demo run in it |
| `GET /v1/workspaces`, `POST /v1/workspaces`, `DELETE /v1/workspaces/{id}` | list, make, remove |
| `GET /v1/sessions`, `POST /v1/sessions`, `GET /v1/sessions/{id}` | list, start, read; `newest=N` lists the newest N and those still going, each with its conversation, and `total` says how many there are; with `plan` set, `POST` starts a planner instead and answers with the plan; `check` sets the worker's check; a read includes the session's checks |
| `GET /v1/plans`, `GET /v1/plans/{id}` | list plans; read one with its sessions and inbox items |
| `GET /v1/tasks`, `POST /v1/tasks`, `GET /v1/tasks/{id}` | list tasks; start one from `cwd`, `attempts` (each a harness and a model), `prompt` and optional `check`, `judge`, `allow_tools`, `env`, `default_rules`; read one with each attempt as it stands and its task items |
| `POST /v1/tasks/{id}/accept`, `POST /v1/tasks/{id}/cancel` | choose one attempt (`attempt`: its number) and pass the others over; stop the task and close it with none chosen |
| `GET /v1/landings`, `POST /v1/landings`, `GET /v1/landings/{id}`, `POST /v1/landings/{id}/cancel` | list landings; land accepted work (`session_id` or `task_id`, optional `onto`, `check`, `message`); read one; cancel a queued or running one. A session's read and its conversation include its latest landing |
| `GET /v1/past-tasks` | the past tasks of a folder (`cwd`) that a trial could repeat, why its other conversations cannot be, and the skills each agent has there |
| `GET /v1/trials`, `POST /v1/trials`, `GET /v1/trials/{id}` | list trials (`at_work=1`: those that go on without anyone); begin one from `cwd` and `skill` (a folder or a name) and optional `sessions`, `tasks`, `times`, `harness`, `model`, `allow_tools`, `setup`, `minutes`, `go`; read one with its tasks, each of its runs, what there is to say of it and its inbox items |
| `POST /v1/trials/{id}/start`, `POST /v1/trials/{id}/cancel` | the person's yes to one that is ready or waits; stop it, with no verdict |
| `POST /v1/sessions/{id}/cancel`, `POST /v1/sessions/{id}/continue` | stop a session, or the check running on a finished worker session (`stopped` says which); follow up |
| `GET /v1/sessions/{id}/conversation` | every session of the conversation, the judges that read them, the verdicts and the checks |
| `GET /v1/sessions/{id}/diff` | the files and patch of a finished session; `scope` is `review` (default), `round` or `conversation` |
| `GET /v1/events` | a page of events after a sequence number |
| `GET /v1/events/stream` | server-sent events: everything after `after` or `Last-Event-ID`, then new ones as they land |
| `GET /v1/inbox`, `POST /v1/inbox/{id}/resolve` | list, each item with what it is `about` (the start of what was asked, the project, the workspace's name; worked out on reading, not stored), decide; `always` with an approval also saves its rules for the folder |
| `GET /v1/rules`, `POST /v1/rules`, `DELETE /v1/rules/{id}` | list (optional `folder`), save, remove the allow rules saved for folders |
| `GET /v1/budgets`, `POST /v1/budgets`, `DELETE /v1/budgets/{id}` | list (optional `folder`), set from `folder` and `usd` (setting it again changes the amount), remove a folder's budget |
| `GET /v1/copies` | the copies of folders that diffs are read from: how long they are kept, and for each folder its size, what still needs it and when the next go |
| `POST /v1/copies/keep`, `POST /v1/copies/delete` | keep them for `days` (null for good); delete what nothing needs now, of one `folder` or of `all`, with `older_than` days and `dry_run` |
| `GET /v1/scorecard` | the scorecard of one folder (`cwd`) or every folder (`all=1`), optionally only conversations started in the last `since` days |
| `GET /v1/insights` | waiting time, approved rules, failing checks, spend and failed runs, with the same `cwd`, `all` and `since` |
| `GET /`, `GET /app.css`, `GET /app.js`, `GET /dom.js`, `GET /logic.js` | the web screen's page, style sheet and scripts; no token needed |

Three checks run before any route. The request must be addressed to a loopback name, which stops a web page from reaching the daemon through DNS rebinding. It must not carry an `Origin` from another site. It must carry the token from the state directory as a bearer token. The daemon binds `127.0.0.1` and has no option to bind anything else.

A fourth check covers what the token cannot: every program of the account can read it, an agent's own shell included. A request that would change anything (any method but GET, HEAD and OPTIONS) is refused with `forbidden_agent` when a run or a check the daemon started is behind the program that sent it. `procs.py` finds that program with `lsof` from the connection's client port, then walks its parents with `ps`, and its process group. Claude Code starts each command's shell as the leader of its own process group, so a command that shell leaves in the background has neither a parent nor a group that names the run; it is known by the processes noted under the run every 2 seconds. What a run leaves behind stays the run's until it has ended. A sender that has left before it could be looked up is refused with `asker_gone`: a person's screen or terminal waits for its answer. A decision the screen sends as its app quits can be refused this way while something runs; its item then stays open. The lookup takes about 70 ms, so it runs only while a run or check is going, in a worker thread. Where `lsof` or `ps` is missing or fails, it is skipped and the token is the wall. A program that detaches itself on purpose, by a double fork into a new session, is not caught when it does so between two of those looks.

There is one exception to the token, and only to the token: a GET of one of the web screen's five fixed paths. Those files hold no secret. The host and origin checks still apply to them. Any other path, and any other method on those paths, needs the token as before.

## The web screen

One page, served by the daemon from plain files in `src/elamness/web/`: `index.html`, `app.css`, and three ES modules. `logic.js` holds everything that needs no page (reading the token, splitting the event stream, classing diff lines, choosing an inbox item's buttons, building a run request, showing hidden characters), so node can test it. `dom.js` builds elements. `app.js` draws the views and talks to the API. There is no build step and no framework.

It does what `elam` does: the inbox with each item's buttons, the sessions, one session's events as they arrive, its diff and its conversation, a judged conversation's worker and judge side by side (each worker run beside its check and the judge's verdict, with the newest line of whichever is working), a form for a new run, a task's attempts side by side, the scorecard (Evals), the trials of skills with a form to begin one, Insights with the copies kept of each folder and a button that stops the daemon, and, only when there is something, a line below the top for what is wrong with the daemon. A task is started from `elam` or the API, not from the page. A landing item shows as text with a dismiss button, and a conversation shows its latest landing in one line; there is no button that starts a landing, since the page cannot yet show which branch it would change before the click. It uses the API as it is and adds no route of its own.

**How the token gets there.** `elam open` opens `http://127.0.0.1:PORT/#token=TOKEN`. A browser never sends the part after `#` to a server, so the token is not in any request line or log. The page reads it, keeps it in `sessionStorage` for that tab, and removes it from the address bar with `history.replaceState`. Every API call sends it as `Authorization: Bearer`. The event stream is read with `fetch` and a stream reader, because `EventSource` cannot send a header and the token must not go in a query string. A page opened without a token says to run `elam open`, and has a box to paste one.

**Agent text is text.** Messages, tool inputs, diffs, notes, plans, verdicts and titles come from agents, and an agent can be steered by what it reads. So they reach the page only through `createTextNode`. No web file uses an HTML sink, an inline script or handler, `eval` or a `javascript:` URL, and the attributes the page may set are a fixed list that holds nothing that loads a URL or runs code. A script inside a diff is shown, not run, and cannot press "approve".

**Headers.** Every static response carries `Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer` and `Cache-Control: no-store`. Scripts are served as `text/javascript`. The policy is a second wall: even if agent text did become markup, an inline script would not run, nothing could be sent to another origin, and no other site can frame the page.

**What is served.** A fixed table maps each of the five paths to a file and a type. No file path is ever built from a request, so there is no directory listing and no path that leaves the folder.

**Loopback only.** The daemon still binds `127.0.0.1` and accepts only loopback host names. To use the page from a phone, forward the port, for example over ssh, and open it as `127.0.0.1` on the phone's side.

## Text on the terminal

Messages, tool inputs, diffs, notes, prompts, titles, plans and verdicts are text an agent controls, and a terminal acts on some characters instead of showing them. An escape sequence can retitle the window, move the cursor and rewrite lines already printed, which could hide a refused call or fake an "accepted" line. A direction override can make text read in another order than it runs.

So everything `elam` prints for a person is text only. `render.terminal_text` is the one filter: a new line and a tab stay, a carriage return becomes a new line, other C0 controls and DEL are shown in caret notation (`^[`, `^G`, `^?`), and C1 controls, the line and paragraph separators, format characters and lone surrogates are shown as `<U+XXXX>`. The zero width joiner and non-joiner stay, since emoji and several scripts need them. Ordinary text in any language passes unchanged.

The filter sits at the stream, not at each print. `cli.main` swaps `sys.stdout` and `sys.stderr` for thin wrappers whose `write` goes through the filter, and puts them back when it returns or raises. A `print` added later is covered without anyone remembering a helper, and so are argparse's help and errors. `elamnessd` does the same, and uvicorn is told not to colour its log lines. `--json` uses `ensure_ascii`, so it carries every character as an escape and the filter finds nothing to change in it.

The web screen never had this problem, since it only makes text nodes, but a direction override in a diff can still mislead the person reviewing it. `logic.js` has `visible`, the same rule in JavaScript, and `dom.js` passes every string through it before it becomes a text node or a title.

The event log keeps the exact text. This is only about how it is shown.

## The sandbox

Stage 3 adds checks: after an agent finishes, the daemon runs a command the person chose, such as `pytest -q`, in the agent's folder. That command runs files the agent just wrote, as the person, and no agent permission rule stands in between. Unchecked, that code could read the token and approve its own inbox item, plant a git hook, or leave a `.claude/settings.json` for the next round. So every command Elamness runs itself goes through `sandbox.py`: [the check](#the-check), and `elam sandbox run` to try it.

This is not a sandbox around agents. Agents still run under their own CLI's checks and sandbox; that is stage 4.

**What a sandboxed command may do.**

| | Allowed | Not allowed |
|---|---|---|
| Read | everything the person can read | the state directory, unless the folder itself is a workspace inside it |
| Write | the folder, and a scratch directory made for the run | everything else |
| Protected names at the top of the folder | read | write: `.git` (a directory, or a worktree's file) and the rest of Claude Code's protected list |
| Network | only with `network` on | everything, by default |
| Processes (Linux) | its own | seeing or signalling anything outside; outliving the run |

The scratch directory is made with mode 0700, is the command's `TMPDIR` and holds its `XDG_CACHE_HOME`, and is removed when the run ends, however it ends. With the network on it holds the caches of npm, pip and uv too: their usual places are the person's own, which are read-only here. A [trial](#trials-of-a-skill) hands the directory from the setup of one copy to the next, with nothing in it but the caches. Its name says which state directory it was made for, so that one a killed daemon left is removed at the next start. On Linux it is mounted as `/tmp`, so `TMPDIR` is `/tmp` there. Standard input is `/dev/null`, standard error goes with standard output, and only the end of the output is kept while all of it is counted. A timeout stops the process group, then kills it after two seconds; the exit status is then 124. The command is a list of words that is executed directly, never handed to a shell by the sandbox. The one shell is the check's: its command is the person's own line, so `checking.argv` passes it to `/bin/sh -c`, as a list of words, inside the sandbox.

The list of protected names lives in `protected.py`. The Claude adapter reads it too, so there is one list.

**Linux: bubblewrap.** `bwrap` with `--unshare-all` (`--share-net` when the network is on), `--die-with-parent` and `--new-session`. The whole system is mounted read-only, then a fresh `/dev`, `/proc` and an empty `/run`, which hides the session bus, container sockets and agent sockets. The scratch directory goes over `/tmp`, an empty tmpfs over the state directory, the folder is bound writable, and each protected name that exists is bound read-only over it. A later mount covers an earlier one, so the mounts are ordered parent before child by where they land. That keeps all three layouts right: the folder and the state directory apart, the folder inside the state directory (a workspace: its neighbours stay hidden), and the state directory inside the folder. With the network on, if `/etc/resolv.conf` points into `/run`, just that file is bound back, read-only. The sandbox has its own process namespace, so nothing it starts outlives it, and it cannot see the daemon.

A protected name that does not exist cannot be bound, so a command can create it. `protected_present` records which names exist before a run, and `appeared` says afterwards which are new. A protected name that is a symbolic link is refused: a mount or a rule holds the place a link points to, not the link.

**macOS: `sandbox-exec`.** A profile that starts from `(deny default)`, the shape Chromium's and the Codex CLI's profiles use, and allows process start and fork, signals inside the sandbox, `sysctl-read`, POSIX semaphores, two mach services ordinary programs ask for, reading everything except the state directory, writing to the folder (except the protected names, in any letter case, which also stops them being made) and to the scratch directory, and writing to `/dev/null` and `/dev/zero`. With the network on it allows sockets and the services name resolution and TLS ask. Paths in it are real paths: `/tmp` is `/private/tmp` there. A path with a double quote, a backslash or a control character is refused before a profile is written, on both platforms.

**Windows: MXC's process container.** `wxc-exec --config FILE`, with a request that denies what it does not name: every folder at the top of a fixed drive read-only (a grant on the drive itself would not reach them), the folder and the scratch directory writable, each protected name that is there read-only, the state directory denied, no network either way, no clipboard and no input to other windows. A workspace is in the state directory, and Node, npm and uv ask the folders above their own what they are and what is in them. So for a workspace it is what lies beside the way down to it that is denied, and Elamness's own files by name. The state directory itself is one that may be listed and not read, on a Windows that can do that: what is put there while the command runs is closed as well. The calls that make windows stay allowed, because `git` and Node do not start without them. The container ends with `wxc-exec`, which is in the run's job. Only a program the build script vouches for by its SHA-256 is started, since a Microsoft release sends events whenever it runs. The check's line goes to `cmd.exe /d /s /c`. See [windows.md](windows.md#checks-and-their-sandbox).

**No silent fallback.** `detect()` finds the tool and runs `true` inside it with the same rules a real run gets, so a tool that is installed but cannot start (a container that refuses user namespaces, say) is reported as not usable, with the first line of its error. The answer is kept for the life of the process. With no usable sandbox, `run` refuses and names what is missing. Only a caller that asks for `unsandboxed` by name gets a plain run, and the result then says there was no sandbox.

`elam status` shows which sandbox the daemon found, from a `sandbox` field in `GET /v1/health`. On Windows, `reaches_here()` also tries a connection to this computer from inside, once, since another firewall program's filter can overrule the one that closes that way. `elam sandbox` and `GET /v1/setup` say what it found; where nothing was tried, `reaches_here` is null.

## The state directory

`$ELAMNESS_HOME`, else `$XDG_STATE_HOME/elamness`, else `~/.local/state/elamness`. The directory is owner-only.

| File | Holds |
|---|---|
| `events.sqlite3` | the event log |
| `token` | the API token, made on first start, and made again if the file is empty or cut short |
| `daemon.json` | the running daemon's port and pid; removed when it stops. Without it `elam` and the desktop app connect to nothing: what listens on the usual port is then another program, which must not get the token |
| `daemon.lock` | held while a daemon runs, so two never share a log |
| `workspaces/` | the worktrees, the practice project of each free demo run (`demo_...`), which can be deleted, and the copies that runs of trials work in (`cp_...`), of which only what a diff needs stays |
| `objects/` | the copies of folders that diffs are read from, as git objects: one directory per repository, and one repository (`folder-...`) for each folder without git. See [How long the copies are kept](#how-long-the-copies-are-kept) |
| `landings/` | a landing's checkout of the result it is about to land, while its check runs; removed afterwards |
| `trials/` | an open trial's copy of its skill, and of the tests its tasks' work came with; removed when it is over |

## Plug points

Elamness is meant to be a small fixed core with a few places to plug things in, each on a standard that already exists. Most are still to be built.

| Plug point | Today | Planned |
|---|---|---|
| Agents | Claude Code and Codex, through their own CLIs | more CLIs; agents that speak the Agent Client Protocol |
| Models and credentials | whatever login the CLI already has | an explicit API key or gateway per harness |
| Compute | this machine | SSH hosts, containers, clusters through SkyPilot |
| Sandbox and policy | the agent's own permission checks and sandbox; bubblewrap on Linux and `sandbox-exec` on macOS and MXC on Windows around commands Elamness runs itself | an OS sandbox or OpenShell around the agent |
| Task sources | the CLI and the API | MCP servers and webhooks |
| Checks | a command the person chose, run in the sandbox after each clean worker run; several attempts at one task; a scorecard per folder | a judge that picks among attempts; checks from plug-ins |
| Clients | the HTTP API, `elam` and the web screen | an editor, a phone |
| Records | SQLite | OpenTelemetry export |

The rules listed in the README live in the core because plug-ins are not trusted: only the core starts a vendor CLI, a plug-in never sees a login, and the safe defaults cannot be switched off.

## Decisions

- **Python** (2026-11-20). The first people this is for work on machine learning code and read Python, and the Agent Client Protocol and SkyPilot both ship Python packages. The HTTP API and the event format do not depend on the language, so a client in another language, or a later rewrite of the daemon, changes neither.
- **Three runtime dependencies**: pydantic, starlette and uvicorn. The `elam` client uses the standard library, since it only ever talks to the loopback interface.
- **The vendor's CLI, not an SDK.** It is the supported way to use a subscription login, and it carries the user's own settings, permissions and tools with it.
- **No stored state.** One source of truth is simpler to trust than two that must agree.
- **Refusals wait; they do not block.** A headless agent that is refused a call finishes its turn and says so. Elamness turns that into an inbox item and resumes the conversation on approval, instead of holding a process open on a question nobody may be there to answer.
