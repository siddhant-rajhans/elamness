"""The scorecard: which agents passed in a folder, at what cost, and how often each judge
agreed with the person.

Everything here is read from the folded state. Nothing is stored and no event is written,
so a log written before the scorecard existed gives one too. The answer is plain data;
the API sends it as it is and `elam score` and the web screen lay it out.

The unit is a conversation: a worker's first run and every run that continues it. A
conversation belongs to the folder its first run was in, known by the same key saved rules
use (a workspace counts as its source repository), and to the agent that ran it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from . import checking, failures
from . import events as ev
from .state import ACTIVE_STATUSES, SessionView, State, TaskView

# The decisions on a review item that a person makes and the scorecard counts.
ACCEPT = "approve"
SEND_BACK = "send_back"
# A person chose another attempt of the same task: not accepted, and never a send-back.
PASSED_OVER = ev.PASSED_OVER
PERSON = "user"
# What a judge said that can agree or disagree with a person.
READABLE_VERDICTS = frozenset({ev.VERDICT_PASS, ev.VERDICT_REVISE})
# A check that ended without saying anything about the work: the command could not be run,
# or it was stopped. Counted apart from a check the work failed.
NO_RESULT = frozenset({checking.ERROR, checking.CANCELLED, checking.INTERRUPTED})
# How one attempt of a task ended, for the comparison.
SOLVED = "solved"
FAILED = "failed"
NO_ANSWER = "no_result"
NOT_STARTED = "not_started"
# Its provider stopped it (signed out, plan limit, no credits...): nothing is known of
# the agent's work, so it is left out of the agent's record and counted apart.
PROVIDER = "provider"
PENDING = "pending"
UNGRADED = "ungraded"


def scorecard(
    state: State, folder: str | None = None, since: datetime | None = None
) -> dict[str, Any]:
    """Count the work in `folder` (every folder when None), from conversations whose first
    run started at or after `since` (all of them when None).

    `folder` is a key as `SessionManager.folder_of` gives it. The result is JSON-ready.
    """
    # A trial's runs repeat past work and are decided by nobody: they are counted with it.
    workers = [s for s in state.own_sessions() if s.role == "worker"]
    members: dict[str, list[SessionView]] = {}
    for session in sorted(workers, key=lambda s: s.created_seq):
        members.setdefault(session.root_id or session.id, []).append(session)

    names = model_names(state)
    folders: dict[str, dict[str, Any]] = {}
    kept: dict[str, str] = {}  # root id -> folder key, for the conversations counted
    for root_id, runs in members.items():
        first = runs[0]
        key = folder_key(state, first)
        if folder is not None and key != folder:
            continue
        if not _within(first.created_at, since):
            continue
        kept[root_id] = key
        row = _agent_row(_folder(folders, key), agent_of(runs, names))
        _count_conversation(state, row, root_id, runs)

    _count_judges(state, folders, kept, members, names)
    _count_tasks(state, folders, folder, since, names)
    _count_planning(state, folders, folder, since)

    return {
        "folder": folder,
        "since": since.isoformat() if since else None,
        "folders": [_finish(folders[key]) for key in sorted(folders)],
    }


def folder_key(state: State, session: SessionView) -> str:
    """The folder a session's work counts for, from what the log recorded.

    The same key saved rules use: a workspace's source repository, else the checkout the
    run was in, else its directory. A trial's run was in a copy of the folder it counts for.
    Nothing is looked up on disk, so a log from another machine, or about folders that are
    gone, still gives the same keys.
    """
    if session.trial_id and session.folder:
        return session.folder
    workspace = state.workspaces.get(session.workspace_id or "")
    if workspace is not None and workspace.repo:
        return workspace.repo
    root = session.checkout or session.cwd
    return state.repo_at(root) or root


def agent_of(
    runs: list[SessionView], names: dict[tuple[str, str], str] | None = None
) -> tuple[str, str]:
    """The harness and model of a conversation: the first model an agent reported, else
    what the name the first run asked for turned out to be (see `model_names`)."""
    first = runs[0]
    reported = next((run.model for run in runs if run.model), None)
    return agent_name(names or {}, first.harness, reported, first.requested_model)


def model_names(state: State) -> dict[tuple[str, str], str]:
    """The model each name a run asked for turned out to be, by the newest run that said.

    An agent reports its full model name when it starts ("claude-haiku-5-5"), so a run
    that never started, or failed before it said, has only the name it asked for
    ("haiku"). Keyed by harness and that name, "" for the harness's own default, so both
    kinds of run count for one agent. A name no run has reported stays as it was asked.
    """
    names: dict[tuple[str, str], str] = {}
    for session in sorted(state.sessions.values(), key=lambda found: found.created_seq):
        if session.model:
            names[(session.harness, session.requested_model or "")] = session.model
    return names


def agent_name(
    names: dict[tuple[str, str], str], harness: str, reported: str | None, asked: str | None
) -> tuple[str, str]:
    """An agent as the scorecard keys it: the model it reported, else the one it asked
    for under the name runs that did report gave it."""
    if reported:
        return harness, reported
    return harness, names.get((harness, asked or ""), asked or "")


# ------------------------------------------------------------------ helpers


def _folder(folders: dict[str, dict[str, Any]], key: str) -> dict[str, Any]:
    if key not in folders:
        folders[key] = {
            "folder": key,
            "agents": {},
            "judges": {},
            "planning": None,
            "tasks": [],
            "task_agents": {},
            "pairs": {},
        }
    return folders[key]


def _agent_row(found: dict[str, Any], agent: tuple[str, str]) -> dict[str, Any]:
    harness, model = agent
    rows = found["agents"]
    if (harness, model) not in rows:
        rows[(harness, model)] = {
            "harness": harness,
            "model": model or None,
            "conversations": 0,
            "runs": 0,
            "open": 0,
            "closed": 0,
            "accepted": 0,
            "accepted_first_time": 0,
            "sent_back": 0,
            "checked": 0,
            "check_passed_first": 0,
            "check_passed_later": 0,
            "check_not_passed": 0,
            # check_not_passed, split: the work failed it, it gave no result, it still runs.
            "check_failed": 0,
            "check_no_result": 0,
            "check_pending": 0,
            # Attempts of a task that never started, so they have no conversation.
            "not_started": 0,
            # Conversations whose newest run its provider stopped: neither open nor closed.
            "provider": 0,
            "refused": 0,
            **_money(),
            "seconds": 0.0,
            "timed_runs": 0,
        }
    return rows[(harness, model)]


def _money() -> dict[str, Any]:
    return {"cost_usd": None, "cost_runs": 0}


def _add_cost(row: dict[str, Any], session: SessionView) -> None:
    """Add what this run alone cost; a run whose cost is not known is left out of the count."""
    cost = session.cost_run_usd
    if isinstance(cost, int | float) and not isinstance(cost, bool):
        row["cost_usd"] = (row["cost_usd"] or 0.0) + float(cost)
        row["cost_runs"] += 1


def _count_conversation(
    state: State, row: dict[str, Any], root_id: str, runs: list[SessionView]
) -> None:
    ids = {run.id for run in runs}
    row["conversations"] += 1
    row["runs"] += len(runs)
    for run in runs:
        row["refused"] += run.denials
        _add_cost(row, run)
        took = seconds_between(run.created_at, run.finished_at)
        if took is not None:
            row["seconds"] += took
            row["timed_runs"] += 1

    # A person's decisions on this conversation's review items, in the order they were made,
    # and passing it over for another attempt of its task, on whatever item was open. Each
    # item belongs to one session, so each decision is counted once, here.
    decisions = [
        item.decision
        for item in state.items_of(ids)
        if _by_person(item) and (item.kind == "review" or item.decision == PASSED_OVER)
    ]
    row["sent_back"] += decisions.count(SEND_BACK)
    if _held(runs[-1] if runs else None):
        row["provider"] += 1
    elif _is_open(state, ids, root_id):
        row["open"] += 1
    else:
        row["closed"] += 1
        counted = (ACCEPT, SEND_BACK, PASSED_OVER)
        accepted = [decision for decision in decisions if decision in counted]
        if accepted and accepted[-1] == ACCEPT:
            row["accepted"] += 1
            if SEND_BACK not in decisions:
                row["accepted_first_time"] += 1

    checks = state.checks.get(root_id) or []
    if checks:
        row["checked"] += 1
        results = [entry.get("result") for entry in checks]
        if results[0] == "pass":
            row["check_passed_first"] += 1
        elif "pass" in results:
            row["check_passed_later"] += 1
        else:
            row["check_not_passed"] += 1
            ended = [result for result in results if result]
            if not ended or results[-1] is None:
                row["check_pending"] += 1
            elif ended[-1] in NO_RESULT:
                row["check_no_result"] += 1
            else:
                row["check_failed"] += 1


def _by_person(item: Any) -> bool:
    """A decision a person made. An item the daemon closed itself is not one."""
    return item.status == "resolved" and item.resolved_by == PERSON


def _is_open(state: State, ids: set[str], root_id: str) -> bool:
    """Still going: a run, its judge or its check still working, or an item still open."""
    if _working(state, ids):
        return True
    # A landing's item is about the person's branch, not the conversation's work.
    if any(item.status == "open" and item.kind != "landing" for item in state.items_of(ids)):
        return True
    return any(entry.get("result") is None for entry in state.checks.get(root_id) or [])


def _working(state: State, ids: set[str]) -> bool:
    """One of these runs, or a judge of one, is still going."""
    runs = [state.sessions[one] for one in ids if one in state.sessions]
    return any(one.status in ACTIVE_STATUSES for one in [*runs, *state.judges_of(ids)])


def _count_judges(
    state: State,
    folders: dict[str, dict[str, Any]],
    kept: dict[str, str],
    members: dict[str, list[SessionView]],
    names: dict[tuple[str, str], str],
) -> None:
    """Each judge's verdicts on the conversations counted, and how often a person agreed."""
    for root_id, key in kept.items():
        ids = {run.id for run in members[root_id]}
        reviews = [item for item in state.items_of(ids) if item.kind == "review"]
        judged = state.verdicts.get(root_id) or []
        for verdict in judged:
            row = _judge_row(_folder(folders, key), _judge_of(state, verdict, names))
            said = verdict.get("verdict")
            if said not in READABLE_VERDICTS:
                row["unread"] += 1
                continue
            row["verdicts"] += 1
            if verdict.get("next") != "review":
                continue
            row["shown"] += 1
            item = next((i for i in reviews if i.opened_seq > int(verdict.get("seq") or 0)), None)
            if item is None or not _by_person(item) or item.decision not in (ACCEPT, SEND_BACK):
                continue
            row["decided"] += 1
            if (said == ev.VERDICT_PASS) == (item.decision == ACCEPT):
                row["agreed"] += 1
        for session in state.judges_of(ids):
            if session.role == "judge":
                row = _judge_row(_folder(folders, key), _session_agent(session, names))
                row["sessions"] += 1
                _add_cost(row, session)


def _judge_of(
    state: State, verdict: dict[str, Any], names: dict[tuple[str, str], str]
) -> tuple[str, str]:
    """The judge that gave a verdict: its session as it ran, else what the verdict names."""
    session = state.sessions.get(str(verdict.get("judge_session_id") or ""))
    if session is not None:
        return _session_agent(session, names)
    worker = state.sessions.get(str(verdict.get("worker_session_id") or ""))
    setup = (worker.judge if worker else None) or {}
    harness = verdict.get("harness") or setup.get("harness") or ""
    model = verdict.get("model") or setup.get("model") or ""
    return agent_name(names, str(harness), None, str(model))


def _session_agent(session: SessionView, names: dict[tuple[str, str], str]) -> tuple[str, str]:
    return agent_name(names, session.harness, session.model, session.requested_model)


def _judge_row(found: dict[str, Any], agent: tuple[str, str]) -> dict[str, Any]:
    rows = found["judges"]
    if agent not in rows:
        rows[agent] = {
            "harness": agent[0],
            "model": agent[1] or None,
            "verdicts": 0,
            "unread": 0,
            "shown": 0,
            "decided": 0,
            "agreed": 0,
            "sessions": 0,
            **_money(),
        }
    return rows[agent]


def _count_planning(
    state: State, folders: dict[str, dict[str, Any]], folder: str | None, since: datetime | None
) -> None:
    """What planners and plan judges cost, one line per folder. They are not workers."""
    for session in state.sessions.values():
        planning = session.role == "planner" or (session.role == "judge" and not session.judges)
        if not planning or not _within(session.created_at, since):
            continue
        key = folder_key(state, session)
        if folder is not None and key != folder:
            continue
        found = _folder(folders, key)
        if found["planning"] is None:
            found["planning"] = {"sessions": 0, **_money()}
        found["planning"]["sessions"] += 1
        _add_cost(found["planning"], session)


# -------------------------------------------------------------------- tasks


def _count_tasks(
    state: State,
    folders: dict[str, dict[str, Any]],
    folder: str | None,
    since: datetime | None,
    names: dict[tuple[str, str], str],
) -> None:
    """Every attempt a task scheduled, with how it ended, and each pair of agents on the
    tasks both were given.

    A task is one prompt given to several agents from one commit, so its attempts can be
    compared. An attempt that never started has no conversation; it is counted here, and
    on its agent's row, so a failure to launch does not vanish from the score.
    """
    from . import tasks as task_rows  # tasks imports the renderer; keep this module light

    for task in sorted(state.tasks.values(), key=lambda found: found.created_seq):
        if folder is not None and task.repo != folder:
            continue
        if not _within(task.created_at, since):
            continue
        found = _folder(folders, task.repo)
        graded = bool(task.check or task.judge)
        attempts = []
        for attempt in sorted(task.attempts, key=lambda a: int(a.get("number") or 0)):
            row = task_rows.attempt_row(state, task, attempt)
            outcome = _attempt_outcome(state, task, row)
            runs = state.conversation(row["session_id"]) if row["session_id"] else []
            reported = next((run.model for run in runs if run.model), None)
            agent = agent_name(names, str(row["harness"] or ""), reported, attempt.get("model"))
            if outcome == NOT_STARTED:
                _agent_row(found, agent)["not_started"] += 1
            attempts.append(
                {
                    "number": row["number"],
                    "harness": agent[0],
                    "model": agent[1] or None,
                    "outcome": outcome,
                    "first_try": outcome == SOLVED and not row["send_backs"],
                    "check": (row["check"] or {}).get("result"),
                    "judge": row["judge"],
                    "send_backs": row["send_backs"],
                    "chosen": bool(row["chosen"]),
                    "cost_usd": row["cost_usd"],
                    "seconds": row["seconds"],
                    "session_id": row["session_id"],
                    "error": row["error"],
                }
            )
            _task_agent(found, agent, outcome, attempts[-1]["first_try"])
        found["tasks"].append(
            {
                "id": task.id,
                "prompt": _short(task.prompt),
                "created_at": task.created_at,
                "status": task.status,
                "outcome": task.outcome,
                "graded": graded,
                "attempts": attempts,
            }
        )
        if graded:
            _count_pairs(found, attempts)


def _attempt_outcome(state: State, task: TaskView, row: dict[str, Any]) -> str:
    root_id = row["session_id"]
    if not root_id:
        return NOT_STARTED
    members = state.conversation(root_id)
    ids = {member.id for member in members}
    working = _working(state, ids) or any(
        entry.get("result") is None for entry in state.checks.get(root_id) or []
    )
    if working or _retry_waits(state, ids):
        return PENDING
    if not task.check and not task.judge:
        return UNGRADED
    if row["passed"]:
        return SOLVED
    if _held(members[-1]) or _judge_held(state, ids):
        return PROVIDER
    if task.check:
        result = (row["check"] or {}).get("result")
        if result is None or result in NO_RESULT:
            return NO_ANSWER
        if result != checking.PASS:
            return FAILED
    if task.judge and row["judge"] not in READABLE_VERDICTS:
        return NO_ANSWER
    return FAILED


def _held(session: SessionView | None) -> bool:
    """The run failed because its provider stopped it."""
    return (
        session is not None and session.status == "failed" and failures.is_provider(session.failure)
    )


def _judge_held(state: State, ids: set[str]) -> bool:
    """The newest judge of a conversation was stopped by its provider: it said nothing."""
    judges = state.judges_of(ids)
    return bool(judges) and _held(judges[-1])


def _retry_waits(state: State, ids: set[str]) -> bool:
    """A run of the conversation waits for a retry Elamness starts by itself."""
    return any(
        item.status == "open" and item.kind == "failed" and item.data.get("retry_at")
        for item in state.items_of(ids)
    )


def _task_agent(found: dict[str, Any], agent: tuple[str, str], outcome: str, first: bool) -> None:
    rows = found["task_agents"]
    if agent not in rows:
        rows[agent] = {
            "harness": agent[0],
            "model": agent[1] or None,
            "scheduled": 0,
            SOLVED: 0,
            "solved_first_try": 0,
            FAILED: 0,
            NO_ANSWER: 0,
            NOT_STARTED: 0,
            PROVIDER: 0,
            PENDING: 0,
            UNGRADED: 0,
        }
    rows[agent]["scheduled"] += 1
    rows[agent][outcome] += 1
    if first:
        rows[agent]["solved_first_try"] += 1


def _count_pairs(found: dict[str, Any], attempts: list[dict[str, Any]]) -> None:
    """Each pair of different agents on one graded task: who solved it. An agent given the
    task twice is counted by its first attempt."""
    first: dict[tuple[str, str], dict[str, Any]] = {}
    for attempt in attempts:
        first.setdefault((attempt["harness"], attempt["model"] or ""), attempt)
    agents = sorted(first)
    for index, one in enumerate(agents):
        for other in agents[index + 1 :]:
            row = found["pairs"].setdefault(
                (one, other),
                {
                    "a": {"harness": one[0], "model": one[1] or None},
                    "b": {"harness": other[0], "model": other[1] or None},
                    "tasks": 0,
                    "both": 0,
                    "a_only": 0,
                    "b_only": 0,
                    "neither": 0,
                    "no_result": 0,
                    "pending": 0,
                    "chose_a": 0,
                    "chose_b": 0,
                },
            )
            a, b = first[one], first[other]
            row["tasks"] += 1
            outcomes = {a["outcome"], b["outcome"]}
            if PENDING in outcomes:
                row["pending"] += 1
            elif outcomes & {NO_ANSWER, NOT_STARTED, PROVIDER}:
                row["no_result"] += 1
            elif a["outcome"] == SOLVED and b["outcome"] == SOLVED:
                row["both"] += 1
                # Which one the person kept says nothing about correctness: both passed.
                row["chose_a"] += int(a["chosen"])
                row["chose_b"] += int(b["chosen"])
            elif a["outcome"] == SOLVED:
                row["a_only"] += 1
            elif b["outcome"] == SOLVED:
                row["b_only"] += 1
            else:
                row["neither"] += 1


def _short(text: str, limit: int = 140) -> str:
    line = " ".join(str(text or "").split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _finish(found: dict[str, Any]) -> dict[str, Any]:
    by_name = sorted(found["agents"].items(), key=lambda pair: (pair[0][0], pair[0][1]))
    judges = sorted(found["judges"].items(), key=lambda pair: (pair[0][0], pair[0][1]))
    for _key, row in by_name:
        row["seconds"] = round(row["seconds"], 3)
    return {
        "folder": found["folder"],
        "agents": [row for _key, row in by_name],
        "judges": [row for _key, row in judges],
        "planning": found["planning"],
        "tasks": found["tasks"],
        "task_agents": [found["task_agents"][key] for key in sorted(found["task_agents"])],
        "pairs": [found["pairs"][key] for key in sorted(found["pairs"])],
    }


def parse_time(stamp: str | None) -> datetime | None:
    """An event's time, or None for one that is missing or cannot be read."""
    if not stamp:
        return None
    try:
        found = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return found if found.tzinfo is not None else None


def _within(stamp: str, since: datetime | None) -> bool:
    if since is None:
        return True
    found = parse_time(stamp)
    return found is not None and found >= since


def seconds_between(start: str, end: str | None) -> float | None:
    began, ended = parse_time(start), parse_time(end)
    if began is None or ended is None or ended < began:
        return None
    return (ended - began).total_seconds()
