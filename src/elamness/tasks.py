"""Tasks: one prompt given to several agents at once, and the person picks one.

Each attempt is an ordinary worker conversation in a workspace of its own, made from the
repository's HEAD. Everything a conversation does (the check, the judge, refused calls,
review items) works per attempt, unchanged; this module only starts the attempts, notices
when none of them is still working, puts one item before the person that compares them,
and records which one the person chose.

A task never deletes, merges, commits or pushes anything. Every workspace stays as it is.
Putting a chosen attempt onto a branch is a landing, which only a person asks for.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from . import checking, failures, gitinfo, judging, render
from . import events as ev
from .agents.base import Adapter, check_allow_rule, check_model
from .agents.env import granted_env
from .errors import Conflict, ElamError, NotFound
from .events import Event, new_id
from .sessions import LANDING_ITEM, MAX_ALLOW_RULES, PROMPT_LIMIT, SUPERSEDED, SessionManager
from .state import ACTIVE_STATUSES, InboxItem, SessionView, State, TaskView
from .store import EventStore
from .words import is_are, noun, plural
from .workspaces import WorkspaceManager

MIN_ATTEMPTS = 2
ITEM_KIND = "task"
NOT_STARTED = "the daemon stopped before this attempt started"
# What each kind of open item says about where an attempt stands.
ITEM_STATES = {
    "review": "to review",
    "question": "asks you something",
    "permission": "waits on a permission",
    "failed": "failed",
    "interrupted": "interrupted",
}


class TaskManager:
    """Starts the attempts of a task, opens its item when it settles, and closes it.

    `state` must already be subscribed to `store`. This manager subscribes after it, and
    its listener only notes what it needs and schedules one look at the open tasks on the
    event loop: a conversation passes through moments where nothing runs and the next
    step has not been written yet, so the look waits until the current step is done.
    """

    def __init__(
        self,
        store: EventStore,
        state: State,
        sessions: SessionManager,
        workspaces: WorkspaceManager,
        adapters: Mapping[str, Adapter],
        *,
        max_active: int = 4,
        loop_of: Callable[[], asyncio.AbstractEventLoop | None] = lambda: None,
    ) -> None:
        self._store = store
        self._state = state
        self._sessions = sessions
        self._workspaces = workspaces
        self._adapters = adapters
        self._max_active = max_active
        self._loop_of = loop_of
        self._loop: asyncio.AbstractEventLoop | None = None
        # Worker runs whose judge is about to be asked or is being asked, by session id.
        # Kept in memory: after a restart there is no judge on its way, and the run counts
        # as ended.
        self._owed: set[str] = set()
        self._creating: set[str] = set()
        self._scheduled = False
        store.subscribe(self._on_event)
        self.settle()

    # ------------------------------------------------------------------ start

    async def create(
        self,
        *,
        cwd: Path | str,
        attempts: Iterable[Mapping[str, Any]],
        prompt: str,
        check: Mapping[str, Any] | None = None,
        judge: Mapping[str, Any] | None = None,
        allow_tools: Iterable[str] = (),
        env_names: Iterable[str] = (),
        default_rules: bool = True,
    ) -> str:
        """Give one prompt to several agents, each in a workspace of its own.

        Everything that would refuse the start of any attempt is checked first, so a
        refusal makes nothing. Must be called on the event loop.
        """
        self._loop = asyncio.get_running_loop()
        wanted = self._wanted(attempts)
        prompt = (prompt or "").strip()
        if not prompt:
            raise ElamError("the prompt is empty")
        if len(prompt) > PROMPT_LIMIT:
            raise ElamError(f"the prompt is longer than {PROMPT_LIMIT} characters")
        check_setup = checking.check_setup(check)
        judge_setup = judging.check_setup(judge, set(self._adapters))
        rules = [check_allow_rule(rule) for rule in allow_tools]
        if len(rules) > MAX_ALLOW_RULES:
            raise ElamError(f"more than {MAX_ALLOW_RULES} allow rules")
        names = list(dict.fromkeys(env_names))
        granted_env(names)  # refuses a name that is never passed, or is not set
        directory = self._sessions.check_cwd(cwd)
        if check_setup is not None:
            # The same refusals the first run of each attempt would give: a fixed path
            # without a checkout, or no sandbox when one is needed.
            self._sessions._check_ready(check_setup, directory)
        self._check_slots(len(wanted), judge_setup is not None)
        repo, commit, dirty = await asyncio.to_thread(_head, directory)
        self._check_slots(len(wanted), judge_setup is not None)

        task_id = new_id("tsk")
        self._creating.add(task_id)
        try:
            self._store.append(
                ev.TASK_CREATED,
                actor="user",
                task_id=task_id,
                data={
                    "task_id": task_id,
                    "prompt": prompt,
                    "repo": str(repo),
                    "commit": commit,
                    "dirty": dirty > 0,
                    "dirty_paths": dirty,
                    "attempts": wanted,
                    "check": check_setup,
                    "judge": judge_setup,
                    "allow_tools": rules,
                    "env_granted": sorted(names),
                    "default_rules": default_rules,
                },
            )
            made: list[tuple[int, str | None, str | None]] = []
            short = task_id.partition("_")[2][:8]
            for number in range(1, len(wanted) + 1):
                try:
                    workspace_id = await self._workspaces.create(
                        str(repo), name=f"task-{short}-{number}", base=commit
                    )
                except Exception as exc:  # noqa: BLE001 - the attempt is recorded as failed
                    made.append((number, None, f"its workspace could not be made: {exc}"))
                else:
                    made.append((number, workspace_id, None))
            # Every attempt starts here, with no wait between them.
            for (number, workspace_id, error), asked in zip(made, wanted, strict=True):
                session_id: str | None = None
                if workspace_id is not None:
                    try:
                        session_id = self._sessions.start(
                            harness=asked["harness"],
                            prompt=prompt,
                            cwd=self._state.workspaces[workspace_id].path,
                            model=asked["model"],
                            allow_tools=rules,
                            workspace_id=workspace_id,
                            env_names=names,
                            default_rules=default_rules,
                            judge=judge_setup,
                            check=check_setup,
                            task_id=task_id,
                            attempt=number,
                            independent=True,
                        )
                    except Exception as exc:  # noqa: BLE001 - recorded, so the task can settle
                        error = f"it could not be started: {exc}"
                self._attempt_started(task_id, number, asked, session_id, workspace_id, error)
        finally:
            self._creating.discard(task_id)
            self._record_unstarted(task_id)
        self._schedule()
        return task_id

    def _wanted(self, attempts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        wanted: list[dict[str, Any]] = []
        for asked in attempts:
            if not isinstance(asked, Mapping) or not isinstance(asked.get("harness"), str):
                raise ElamError("each attempt needs a harness, for example claude or codex")
            harness = asked["harness"]
            if harness not in self._adapters:
                known = ", ".join(sorted(self._adapters))
                raise ElamError(f"unknown harness: {harness} (available: {known})")
            unknown = sorted(set(asked) - {"harness", "model"})
            if unknown:
                raise ElamError(f"unknown field in an attempt: {unknown[0]}")
            wanted.append({"harness": harness, "model": check_model(asked.get("model"))})
        cap = self._max_active - 1
        if len(wanted) < MIN_ATTEMPTS:
            raise ElamError(
                f"a task needs at least {MIN_ATTEMPTS} attempts; for one, use: elam run"
            )
        if len(wanted) > cap:
            raise ElamError(
                f"a task can have at most {plural(cap, 'attempt')} while {self._max_active} "
                "sessions may run at once"
            )
        return wanted

    def _check_slots(self, attempts: int, judged: bool) -> None:
        """No queue: every attempt needs a free session now, and one more for a judge."""
        needed = attempts + (1 if judged else 0)
        free = self._max_active - len(self._state.active_sessions())
        if needed > free:
            for_judge = " and 1 for the judge" if judged else ""
            raise Conflict(
                f"this task needs {plural(needed, 'free session slot')}, {attempts} for the "
                f"attempts{for_judge}; {max(free, 0)} of {self._max_active} are free now"
            )

    def _attempt_started(
        self,
        task_id: str,
        number: int,
        asked: Mapping[str, Any],
        session_id: str | None,
        workspace_id: str | None,
        error: str | None,
    ) -> None:
        self._store.append(
            ev.TASK_ATTEMPT_STARTED,
            task_id=task_id,
            session_id=session_id,
            workspace_id=workspace_id,
            data={
                "task_id": task_id,
                "attempt": number,
                "harness": asked.get("harness"),
                "model": asked.get("model"),
                "session_id": session_id,
                "workspace_id": workspace_id,
                "error": error,
            },
        )

    def settle(self) -> None:
        """Record what an earlier daemon did not come to, or the log did not take: attempts
        that never started, and tasks that settled and have no item yet."""
        self._record_unstarted()
        self.reconcile()

    def _record_unstarted(self, only: str | None = None) -> None:
        """An attempt a task meant to start and has no record of: it failed to start."""
        for task in list(self._state.tasks.values()):
            if only is not None and task.id != only:
                continue
            if task.status == "closed" or task.id in self._creating:
                continue
            for number, asked in enumerate(task.wanted, 1):
                if task.attempt(number) is None:
                    self._attempt_started(task.id, number, asked, None, None, NOT_STARTED)

    # ---------------------------------------------------------------- settled

    def _on_event(self, event: Event) -> None:
        """Note what a settled task depends on and is not in the log yet, then look later.

        It never appends and never raises: it runs inside another event's append.
        """
        with contextlib.suppress(Exception):
            if event.type == ev.SESSION_FINISHED and event.data.get("ok"):
                session = self._state.sessions.get(event.session_id or "")
                if (
                    session is not None
                    and session.task_id
                    and session.role == "worker"
                    and session.judge
                    and not session.check
                    and not session.denials
                ):
                    self._owed.add(session.id)
            elif event.type == ev.CHECK_FINISHED and event.data.get("next") == checking.NEXT_JUDGE:
                self._owed.add(str(event.session_id))
            elif event.type == ev.JUDGE_VERDICT:
                self._owed.discard(str(event.session_id))
            if any(task.status != "closed" for task in self._state.tasks.values()):
                self._schedule()

    def _schedule(self) -> None:
        if self._scheduled:
            return
        loop = self._loop or self._loop_of()
        if loop is None or loop.is_closed():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return  # off the loop: the next event on it looks instead
        self._scheduled = True
        loop.call_soon_threadsafe(self._scheduled_look)

    def _scheduled_look(self) -> None:
        self._scheduled = False
        with contextlib.suppress(Exception):  # the next event looks again
            self.reconcile()

    def reconcile(self) -> None:
        """Open the item of every task that has just settled, and only then."""
        for task in list(self._state.tasks.values()):
            if task.status == "closed" or task.id in self._creating:
                continue
            if len(task.attempts) < len(task.wanted) or not self.settled(task):
                continue
            signature = [self._latest_id(found) for found in task.attempts]
            opened = task.item_id is None or task.item_id in self._state.inbox
            if task.settles and task.signature == signature and opened:
                continue
            self._open_task_item(task, signature)

    def settled(self, task: TaskView) -> bool:
        """No attempt is still working: every attempt's newest run, its check and its
        judge have ended. An attempt waiting on a person counts as settled."""
        if task.id in self._creating or len(task.attempts) < len(task.wanted):
            return False
        return all(self._attempt_settled(found) for found in task.attempts)

    def _attempt_settled(self, attempt: Mapping[str, Any]) -> bool:
        return not self._attempt_working(attempt) and not self._retry_waits(attempt)

    def _attempt_working(self, attempt: Mapping[str, Any]) -> bool:
        """The attempt's newest run, its check or its judge is still going, or owed."""
        root_id = attempt.get("session_id")
        if not root_id:
            return False
        members = self._state.conversation(str(root_id))
        if not members:
            return False
        if members[-1].status in ACTIVE_STATUSES:
            return True
        ids = {member.id for member in members}
        if ids & self._owed:
            return True
        if any(entry.get("result") is None for entry in self._state.checks.get(root_id, [])):
            return True
        return any(judge.status in ACTIVE_STATUSES for judge in self._state.judges_of(ids))

    def _retry_waits(self, attempt: Mapping[str, Any]) -> bool:
        """Its provider stopped it, and Elamness retries it by itself at a set time. The
        task waits for that retry, but a person may choose another attempt meanwhile."""
        root_id = str(attempt.get("session_id") or "")
        return bool(root_id) and any(
            item.data.get("retry_at") for item in self._open_items(root_id, {"failed"})
        )

    def _latest_id(self, attempt: Mapping[str, Any]) -> str | None:
        """The attempt's newest run and its open items. When either changes, the task item
        is out of date: a refused call turned down opens the review it now waits on."""
        root_id = str(attempt.get("session_id") or "")
        members = self._state.conversation(root_id)
        if not members:
            return None
        items = [item.id for item in self._open_items(root_id)]
        return " ".join([members[-1].id, *items])

    def _open_task_item(self, task: TaskView, signature: list[str | None]) -> None:
        old = self._state.inbox.get(task.item_id or "")
        if old is not None and old.status == "open":
            self._resolve(old, SUPERSEDED, None, actor="system")
        rows = [attempt_row(self._state, task, found) for found in task.attempts]
        item_id = new_id("inb")
        title = settled_title(task, rows)
        self._store.append(
            ev.TASK_SETTLED,
            task_id=task.id,
            data={
                "task_id": task.id,
                "item_id": item_id,
                "signature": signature,
                "passed": sum(1 for row in rows if row["passed"]),
                "attempts": len(rows),
            },
        )
        self._store.append(
            ev.INBOX_OPENED,
            task_id=task.id,
            data={
                "item_id": item_id,
                "kind": ITEM_KIND,
                "title": title,
                "detail": "\n".join(render.comparison_lines(rows))[:2000],
                "data": {
                    "task_id": task.id,
                    "repo": task.repo,
                    "commit": task.commit,
                    "dirty": task.dirty,
                    "check": bool(task.check),
                    "judge": bool(task.judge),
                    "passed": sum(1 for row in rows if row["passed"]),
                    "attempts": rows,
                },
            },
        )

    # ----------------------------------------------------------- the person

    def accept(self, task_id: str, number: int) -> dict[str, Any]:
        """Accept one attempt: its review is accepted as `elam accept` would, every other
        attempt's open items are passed over, and the task is closed with it chosen."""
        task = self._open(task_id)
        attempt = task.attempt(number)
        if attempt is None:
            raise NotFound(f"{task.id} has no attempt {number}")
        if not attempt.get("session_id"):
            raise Conflict(f"attempt {number} never started: {attempt.get('error')}")
        self._refuse_while_working(task)
        root_id = str(attempt["session_id"])
        review = self._open_items(root_id, kinds={"review"})
        if not review and not self._accepted_already(root_id):
            row = attempt_row(self._state, task, attempt)
            raise Conflict(
                f"attempt {number} has no open review item to accept (it is {row['state']}); "
                "only work waiting for review can be chosen"
            )
        if review:
            self._sessions.resolve_inbox(review[-1].id, "approve")
        others = [found for found in task.attempts if found.get("number") != number]
        self._pass_over(task, others, f"attempt {number} of {task.id} was chosen")
        self._close(task, "accepted", number, root_id)
        return self.view(task.id)

    def cancel(self, task_id: str) -> dict[str, Any]:
        """Stop the running attempts and their checks and judges, pass over what is open,
        and close the task with nothing chosen."""
        task = self._open(task_id)
        for attempt in task.attempts:
            members = self._state.conversation(str(attempt.get("session_id") or ""))
            ids = {member.id for member in members}
            # A stopped check or judge opens the attempt's review at once; it is passed
            # over below with the rest.
            running = [
                session.id
                for session in self._state.active_sessions()
                if session.id in ids or session.judges in ids
            ]
            checking_ids = [
                str(entry.get("session_id"))
                for entry in self._state.running_checks()
                if entry.get("session_id") in ids
            ]
            for session_id in [*running, *checking_ids]:
                with contextlib.suppress(ElamError):  # it ended on its own meanwhile
                    self._sessions.cancel(session_id)
        self._pass_over(task, task.attempts, f"{task.id} was cancelled")
        self._close(task, "cancelled", None, None)
        return self.view(task.id)

    def _open(self, task_id: str) -> TaskView:
        task = self._state.tasks.get(task_id)
        if task is None:
            raise NotFound(f"no such task: {task_id}")
        if task.status == "closed":
            if task.outcome == "accepted":
                raise Conflict(f"{task.id} is already closed: attempt {task.chosen} was accepted")
            raise Conflict(f"{task.id} is already closed: it was {task.outcome}")
        if task.id in self._creating:
            raise Conflict(f"{task.id} is still starting its attempts")
        return task

    def _refuse_while_working(self, task: TaskView) -> None:
        working = [
            str(found.get("number")) for found in task.attempts if self._attempt_working(found)
        ]
        if working:
            raise Conflict(
                f"{noun(len(working), 'attempt')} {', '.join(working)} of {task.id} "
                f"{is_are(len(working))} still working; wait until the task settles, or stop "
                f"it with: elam task cancel {task.id}"
            )

    def _accepted_already(self, root_id: str) -> bool:
        """The person accepted this attempt's newest review themselves, and nothing ran since."""
        accepted = self._state.accepted.get(root_id)
        members = self._state.conversation(root_id)
        return bool(accepted and members and accepted["seq"] > members[-1].created_seq)

    def _open_items(self, root_id: str, kinds: set[str] | None = None) -> list[InboxItem]:
        """An attempt's open items. A landing's item is about the person's branch, not about
        the attempt's work, so it is never one of them."""
        ids = {member.id for member in self._state.conversation(root_id)}
        found = [
            item
            for item in self._state.open_inbox()
            if item.session_id in ids
            and item.kind != LANDING_ITEM
            and (kinds is None or item.kind in kinds)
        ]
        return sorted(found, key=lambda item: item.opened_seq)

    def _pass_over(self, task: TaskView, attempts: Iterable[Mapping[str, Any]], note: str) -> None:
        for attempt in attempts:
            for item in self._open_items(str(attempt.get("session_id") or "")):
                self._resolve(item, ev.PASSED_OVER, note, actor="user")

    def _close(
        self, task: TaskView, outcome: str, number: int | None, session_id: str | None
    ) -> None:
        item = self._state.inbox.get(task.item_id or "")
        if item is not None and item.status == "open":
            decision = "approve" if outcome == "accepted" else "dismiss"
            note = f"attempt {number} accepted" if number is not None else "cancelled"
            self._resolve(item, decision, note, actor="user")
        self._store.append(
            ev.TASK_CLOSED,
            actor="user",
            task_id=task.id,
            data={
                "task_id": task.id,
                "outcome": outcome,
                "attempt": number,
                "session_id": session_id,
            },
        )

    def _resolve(self, item: InboxItem, decision: str, note: str | None, *, actor: str) -> None:
        self._store.append(
            ev.INBOX_RESOLVED,
            actor=actor,
            session_id=item.session_id,
            task_id=str(item.data.get("task_id") or "") or None,
            data={
                "item_id": item.id,
                "decision": decision,
                "note": note,
                "continued_session_id": None,
            },
        )

    # ------------------------------------------------------------------ read

    def view(self, task_id: str) -> dict[str, Any]:
        """A task with each attempt as it stands now, and its inbox items."""
        task = self._state.tasks.get(task_id)
        if task is None:
            raise NotFound(f"no such task: {task_id}")
        found = task.to_dict()
        found["settled"] = task.status == "closed" or self.settled(task)
        found["attempts"] = [attempt_row(self._state, task, item) for item in task.attempts]
        found["workspaces_kept"] = True
        return found

    def items(self, task_id: str) -> list[dict[str, Any]]:
        return [
            item.to_dict()
            for item in self._state.inbox.values()
            if item.data.get("task_id") == task_id and item.kind == ITEM_KIND
        ]

    def listed(self) -> list[dict[str, Any]]:
        listed = []
        for task in self._state.tasks.values():
            found = task.to_dict()
            found["settled"] = task.status == "closed" or self.settled(task)
            listed.append(found)
        return listed


# ------------------------------------------------------------------ helpers


def _head(directory: Path) -> tuple[Path, str, int]:
    """The repository, its HEAD commit, and how many paths are not committed. Off the loop."""
    top = gitinfo.git(directory, "rev-parse", "--show-toplevel")
    if not top or not top.strip():
        raise ElamError(f"{directory} is not inside a git repository; a task needs one")
    repo = Path(top.strip())
    commit = gitinfo.git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    if not commit or not commit.strip():
        raise ElamError(f"{repo} has no commit yet; every attempt starts from one")
    status = gitinfo.git(repo, "status", "--porcelain", "--untracked-files=normal") or ""
    return repo, commit.strip(), sum(1 for line in status.splitlines() if line.strip())


def attempt_row(state: State, task: TaskView, attempt: Mapping[str, Any]) -> dict[str, Any]:
    """One attempt as the comparison shows it, read from the folded state."""
    number = int(attempt.get("number") or 0)
    root_id = str(attempt.get("session_id") or "")
    members = state.conversation(root_id) if root_id else []
    workspace = state.workspaces.get(str(attempt.get("workspace_id") or ""))
    row: dict[str, Any] = {
        "number": number,
        "harness": attempt.get("harness"),
        "model": next((m.model for m in members if m.model), None) or attempt.get("model"),
        "state": "not started",
        "error": attempt.get("error"),
        "session_id": root_id or None,
        "latest_session_id": members[-1].id if members else None,
        "workspace_id": attempt.get("workspace_id"),
        "workspace": workspace.path if workspace else None,
        "branch": workspace.branch if workspace else None,
        "check": None,
        "judge": None,
        "requirements": None,
        "send_backs": 0,
        "files": None,
        "added": None,
        "deleted": None,
        "refused": 0,
        "cost_usd": None,
        "cost_runs": 0,
        "runs_counted": 0,
        "seconds": None,
        "item": None,
        "passed": False,
        "chosen": task.chosen == number and task.outcome == "accepted",
        "failure": None,
    }
    if not members:
        return row
    ids = {member.id for member in members}
    ended = [entry for entry in state.checks.get(root_id, []) if entry.get("result")]
    if ended:
        last = ended[-1]
        row["check"] = {
            "result": last.get("result"),
            "number": last.get("number"),
            "exit_code": last.get("exit_code"),
            "runs": len(ended),
        }
    verdicts = state.verdicts.get(root_id, [])
    if verdicts:
        row["judge"] = verdicts[-1].get("verdict")
        row["requirements"] = judging.counted(verdicts[-1].get("requirements"))
    row["send_backs"] = sum(1 for member in members if member.reason == ev.REASON_SENT_BACK)
    row["refused"] = sum(member.denials for member in members)
    # Each run's own cost: a resumed agent may report the whole conversation's so far.
    costs = [
        float(m.cost_run_usd)
        for m in members
        if isinstance(m.cost_run_usd, int | float) and not isinstance(m.cost_run_usd, bool)
    ]
    row["cost_usd"] = sum(costs) if costs else None
    row["cost_runs"] = len(costs)
    row["runs_counted"] = len(members)
    took = [_seconds(m.created_at, m.finished_at) for m in members]
    timed = [t for t in took if t is not None]
    row["seconds"] = sum(timed) if timed else None
    items = state.items_of(ids)
    reviews = [item for item in items if item.kind == "review"]
    if reviews:
        data = reviews[-1].data
        row["files"], row["added"], row["deleted"] = (
            data.get("files"),
            data.get("added"),
            data.get("deleted"),
        )
    open_items = [i for i in items if i.status == "open" and i.kind != LANDING_ITEM]
    if open_items:
        newest = open_items[-1]
        row["item"] = {"id": newest.id, "kind": newest.kind, "title": newest.title}
    row["failure"] = members[-1].failure if members[-1].status == "failed" else None
    row["passed"] = _passed(task, row)
    row["state"] = _state_words(state, task, row, members, bool(open_items))
    return row


def _passed(task: TaskView, row: Mapping[str, Any]) -> bool:
    """Passed its check, or its judge, or both when it has both."""
    if not task.check and not task.judge:
        return False
    check_ok = not task.check or (row["check"] or {}).get("result") == checking.PASS
    judge_ok = not task.judge or row["judge"] == ev.VERDICT_PASS
    return check_ok and judge_ok


def _state_words(
    state: State,
    task: TaskView,
    row: Mapping[str, Any],
    members: list[SessionView],
    has_open: bool,
) -> str:
    if row["chosen"]:
        return "accepted"
    latest = members[-1]
    if latest.status in ACTIVE_STATUSES:
        return "working"
    running = any(entry.get("result") is None for entry in state.checks.get(members[0].id, []))
    if running:
        return "working"
    stopped = failures.label(row["failure"]) if failures.is_provider(row["failure"]) else None
    if has_open and row["item"]:
        if stopped and row["item"]["kind"] == "failed":
            return f"stopped: {stopped}"
        return ITEM_STATES.get(row["item"]["kind"], "waits on you")
    if task.status == "closed":
        return "passed over"
    if latest.status == "cancelled":
        return "cancelled"
    if stopped:
        return f"stopped: {stopped}"
    if latest.status in ("failed", "interrupted"):
        return latest.status
    if state.accepted.get(members[0].id):
        return "accepted by you"
    return "done, nothing to review"


def _seconds(start: str, end: str | None) -> float | None:
    if not start or not end:
        return None
    try:
        took = datetime.fromisoformat(end).timestamp() - datetime.fromisoformat(start).timestamp()
    except ValueError:
        return None
    return took if took >= 0 else None


def settled_title(task: TaskView, rows: list[dict[str, Any]]) -> str:
    total = len(rows)
    if task.check and task.judge:
        what = "their check and their judge"
    elif task.check:
        what = "their check"
    elif task.judge:
        what = "their judge"
    else:
        return f"task settled: {plural(total, 'attempt')} to compare; none had a check or a judge"
    passed = sum(1 for row in rows if row["passed"])
    return f"task settled: {passed} of {plural(total, 'attempt')} passed {what}"
