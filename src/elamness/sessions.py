"""Runs agent processes and turns their output into events.

The daemon owns every agent process, so a session keeps running when a client
disconnects. Nothing here decides what an agent may do: an agent's own
permission checks stay on, and a refused call becomes an inbox item.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import (
    asking,
    budgets,
    checking,
    copies,
    failures,
    freezing,
    gitinfo,
    judging,
    planning,
    pricing,
    procs,
    sandbox,
    system,
    testwatch,
)
from . import effects as fx
from . import events as ev
from .agents.base import (
    Adapter,
    Norm,
    RunRequest,
    StreamParser,
    check_allow_rule,
    check_harness_session,
    check_model,
    compact,
    truncate,
)
from .agents.env import child_env, granted_env
from .errors import Conflict, ElamError, LogNotWritten, NotFound, what_failed
from .events import new_id
from .protected import instruction_paths
from .rules import PLACEHOLDER, check_shown, check_stored, expand, stored_form
from .state import (
    ACTIVE_STATUSES,
    BudgetView,
    InboxItem,
    PlanView,
    RuleView,
    SessionView,
    State,
    covers_of,
    run_cost_from,
)
from .store import EventStore
from .words import copies_deleted, plural, protected_words

LINE_LIMIT = 32 * 1024 * 1024
PROMPT_LIMIT = 200_000
PROMPT_SHOWN = 4_000  # characters of a prompt that lists and pages carry
MAX_ALLOW_RULES = 64
MAX_LISTED_PATHS = 100
MAX_LISTED_EFFECTS = 50
MAX_LISTED_SKIPPED = 50
EXIT_POLL_SECONDS = 0.05
# The longest a session's start waits for an adapter to say how the run is connected.
CONNECTION_WAIT_SECONDS = 5.0
CONNECTION_KEYS = ("harness_version", "billing", "billing_source")
NOTE_LIMIT = 20_000
DECISIONS = frozenset({"approve", "deny", "dismiss", "send_back"})
SUPERSEDED = "superseded"  # set by the daemon when a newer review replaces an open one
DIFF_SCOPES = frozenset({"review", "round", "conversation"})
APPROVED_PROMPT = "The request you were waiting on was approved. Continue the task."
# A step that was under way when a run was cut may have taken effect, in whole or in part.
CHECK_FIRST = (
    "What you were doing then may have taken effect, in whole or in part: "
    "check before you repeat a step."
)
RESUME_PROMPT = (
    "The session was interrupted: Elamness stopped while it ran, not the person. "
    f"{CHECK_FIRST} Then continue the task from where you stopped."
)
BUDGET_PROMPT = (
    "The run was stopped when its folder's budget was used up, and the person has let it "
    f"go on. {CHECK_FIRST} Then continue the task from where you stopped."
)
RETRY_PROMPT = (
    "The run stopped because its provider failed ({why}), not because the person stopped it. "
    f"{CHECK_FIRST} Then continue the task from where you stopped."
)
# A used-up allowance is retried this long after its reset. A provider that did not
# answer is tried again after 5 minutes, then 15, then 45. A conversation whose last runs
# were this many retries in a row waits for a person instead.
RETRY_AFTER_RESET_SECONDS = 60
RETRY_UNAVAILABLE_SECONDS = 300
RETRY_UNAVAILABLE_FACTOR = 3
MAX_RETRIES_IN_A_ROW = 3
OUT_OF_DATE = "a later run of this conversation started"
FOLDER_CHANGED = "the folder changed while the judge ran, and no other session was working in it"
OWN_FILE = "one of Elamness's own files: no agent is given a rule for it"
REFUSED_AGAIN = (
    "refused again although this rule was already added: "
    "the agent takes no rule for this call, so it cannot be approved from here"
)
# Said of a call refused in the run that was given it once: it can be approved again, since
# each approval gives the next run a fresh folder, but the person should know it is a repeat.
ONCE_AGAIN = (
    "approved once already in this run, so it went through before or a rule in the settings "
    "refuses it"
)
# Said instead when the hook that lets it through never ran, so that approving it once again
# would only loop.
ONCE_NO_HOOK = (
    "approved once, but the agent did not run the hook that lets it through: its settings turn "
    "hooks off, or its version is too old; approving it for the folder needs no hook"
)
# Said after an approval that lets exact calls through once, so the agent makes the same one.
APPROVED_ONCE_NOTE = "It was approved for that exact call, once: make it again with the same input."
SENT_BACK_PROMPT = (
    "Your work was reviewed and sent back with the note below. Address it, then stop.\n\n{note}"
)
STOPPED_REASON = "the daemon stopped while the session was running"
CHECK_STOPPED = "the daemon stopped while the check was running"
CHECK_CANCELLED = "a person cancelled the check"
MAX_CHECKS = 2
PLAN_STOPPED = "the daemon stopped between two steps of the plan"
# The kind of item a landing that did not land opens. It can only be dismissed.
LANDING_ITEM = "landing"
# A run that has said nothing for QUIET_AFTER_SECONDS while its programs did no work for
# IDLE_AFTER_SECONDS (see procs.Activity) is put to the person once per quiet spell: deny
# stops it, dismiss lets it go on. Nothing stops a run for being quiet.
QUIET_ITEM = "quiet"
# A run stopped because its model call used up its folder's budget.
BUDGET_ITEM = "budget"
# The kind of item a run opens that left nothing to review and ended by asking the person
# something, and how much of its last message the item carries: the end, where the question is.
QUESTION_ITEM = "question"
SAID_SHOWN = 4_000
QUIET_AFTER_SECONDS = 15 * 60.0
IDLE_AFTER_SECONDS = 5 * 60.0
QUIET_CARRIED_ON = "it carried on"
QUIET_ENDED = "the run ended"
# A check that does not pass on a run in a workspace is run once more, on a clean copy of
# the folder as it was before the conversation's first run. What it did there is evidence
# for the worker and the person, never a decision: a check is often the task's own goal,
# red before the work by design, so the loop goes on as it would without it. Only a check
# in the sandbox with no network is run again: there the extra run can change nothing but
# the copy, while one with no sandbox or with the network could do what nobody asked twice.
BASE_CHECKED = frozenset({checking.FAIL, checking.TIMEOUT, checking.NO_NUMBER, checking.EMPTY})
BASES = "bases"  # under the state directory: the copies base checks run in, removed after
ONCE = "once"  # under the state directory: a folder per run where its once-approvals are used
MAX_BASES = 256  # base results kept for reuse; the oldest goes first
# What the agent says or does that ends a quiet spell, as the session's last output counts it.
SPOKE = frozenset({"message", "tool_call", "tool_result", "denied"})


@dataclass(frozen=True)
class TrialRun:
    """Which run of a trial a session is (trials.py), and what its side of the trial has."""

    trial_id: str
    task: int
    side: str
    number: int
    # The person's folder that the task came from: its saved rules and its budget hold for this
    # run too, though it works in a copy.
    folder: Path
    beside: Path | None = None
    skills_off: tuple[str, ...] = ()
    # Done once the agent has ended and what it left is frozen, before the check looks at it.
    before_check: Callable[[], None] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"task": self.task, "side": self.side, "number": self.number}


@dataclass
class _Run:
    """One live agent process and what has been seen from it so far."""

    session_id: str
    adapter: Adapter
    request: RunRequest
    role: str = "worker"
    proc: asyncio.subprocess.Process | None = None
    checkout: Path | None = None
    env: dict[str, str] = field(default_factory=dict)
    before: gitinfo.Capture | None = None
    denials: list[dict[str, Any]] = field(default_factory=list)
    effects: list[dict[str, Any]] = field(default_factory=list)
    refused: set[str] = field(default_factory=set)
    calls: set[str] = field(default_factory=set)
    overlap: set[str] = field(default_factory=set)
    # What the adapter's status commands say about the connection, asked at launch.
    connection: asyncio.Task[dict[str, Any]] | None = None
    # Every process seen under the agent, by pid, with its start time; and the task that
    # looks. What the agent starts in groups of its own still ends with it.
    seen: dict[int, str] = field(default_factory=dict)
    watcher: asyncio.Task[None] | None = None
    # Its agent has ended, and what it left in groups of its own is being ended.
    sweeping: bool = False
    # When those processes last did any work; the open item about this run going quiet, if
    # any; and when the person last chose to keep waiting.
    activity: procs.Activity = field(default_factory=procs.Activity)
    quiet_item: str | None = None
    quiet_kept: datetime | None = None
    # Elamness's estimate for each model call so far, None where there is none.
    estimates: list[float | None] = field(default_factory=list)
    finished: bool = False
    stopped: bool = False
    # Its end is being written down, which reads the checkout first and can take a while.
    recording: bool = False


@dataclass
class _Review:
    """What one finished run changed, and what is now waiting for a person."""

    compared: bool = False  # False when the folder could not be read, or was too large
    tree: str | None = None
    base: str | None = None
    round_files: list[gitinfo.FileChange] = field(default_factory=list)
    files: list[gitinfo.FileChange] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    # The tree the worker's run ended with. After a check, `tree` is the folder as the
    # check left it, and this stays the worker's own: what a judge is shown.
    worker_tree: str | None = None
    # Files the run and its check changed that no diff shows, being too large, say.
    unshown: list[str] = field(default_factory=list)
    # The folder as the run left it, for what its check then changes. Gone after a restart.
    frozen: gitinfo.Capture | None = None


@dataclass
class _Check:
    """One check of one worker run, from its start to the event that ends it."""

    check_id: str
    worker_id: str
    root_id: str
    setup: dict[str, Any]
    review: _Review
    task: asyncio.Task[None] | None = None
    done: bool = False


class SessionManager:
    """Starts, follows and stops agent processes.

    `state` must already be subscribed to `store`, so that it reflects every
    event as soon as it is appended.
    """

    def __init__(
        self,
        store: EventStore,
        state: State,
        adapters: Mapping[str, Adapter],
        *,
        allowed_roots: Iterable[Path | str],
        objects: Path | str,
        protected: Iterable[Path | str] = (),
        max_active: int = 4,
        kill_after: float = 5.0,
        tree_every: float = 2.0,
        state_home: Path | str | None = None,
        max_checks: int = MAX_CHECKS,
        quiet_after: float = QUIET_AFTER_SECONDS,
        idle_after: float = IDLE_AFTER_SECONDS,
    ) -> None:
        self._store = store
        self._state = state
        self._adapters = dict(adapters)
        self._allowed_roots = [Path(root).expanduser().resolve() for root in allowed_roots]
        self._objects = Path(objects)
        self._objects.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._protected = tuple(Path(path) for path in protected)
        self._max_active = max_active
        self._kill_after = kill_after
        self._tree_every = tree_every
        self._quiet_after = quiet_after
        self._idle_after = idle_after
        self._sweeps: set[asyncio.Task[Any]] = set()
        self._closing = False  # the daemon is stopping: what is left gets less time
        self._runs: dict[str, _Run] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # Finished worker runs whose review waits for a judge's verdict.
        self._waiting: dict[str, _Review] = {}
        # What follows the end of a run and the log did not take (_or_later), by session, with
        # the newest event of that moment.
        self._put_off: dict[str, tuple[int, Callable[[], Any]]] = {}
        # The state directory, which a check's sandbox hides. By default the one that
        # holds `objects`, as it is for the daemon.
        self._state_home = Path(state_home) if state_home is not None else self._objects.parent
        self._remove_bases()
        self._remove_once()
        # Checks that are running or waiting for a slot, by the worker session they check.
        self._checks: dict[str, _Check] = {}
        # What a trial wants done before the check of one of its runs, by session.
        self._before_check: dict[str, Callable[[], None]] = {}
        # The check's run on the untouched base, by repository, tree and check setup, so
        # every round, and every try of a task made from one commit, share a single run.
        self._bases: dict[tuple[str, str, str], asyncio.Task[dict[str, Any] | None]] = {}
        self._max_checks = max_checks
        self._check_slots: asyncio.Semaphore | None = None
        self._trials_check = asyncio.Lock()
        # Whoever reads or writes frozen trees that the log may not name yet goes through
        # it, so that none of them is deleted (copies.py).
        self.gate = copies.Gate()

    @property
    def allowed_roots(self) -> list[Path]:
        return list(self._allowed_roots)

    def unlogged(self) -> list[str]:
        """Frozen trees that no event names yet: those of the checks that have not ended."""
        return [one.review.tree for one in self._checks.values() if one.review.tree]

    # ------------------------------------------------------------------ checks

    def check_cwd(self, cwd: Path | str) -> Path:
        """Return the resolved directory, or refuse one an agent should not run in."""
        directory = Path(cwd).expanduser().resolve()
        if not directory.is_dir():
            raise ElamError(f"not a directory: {directory}")
        if directory == Path(directory.anchor) or directory == Path.home().resolve():
            raise ElamError(f"refusing to run an agent in {directory}; choose a project directory")
        if not any(directory == root or root in directory.parents for root in self._allowed_roots):
            raise ElamError(
                f"{directory} is outside the allowed roots; start the daemon with --allow-root"
            )
        return directory

    def folder_of(self, cwd: Path | str, workspace_id: str | None = None) -> tuple[Path, Path]:
        """The folder saved rules belong to, and the root of this run's own copy of it.

        For a workspace that is its source repository and the worktree. Otherwise it is
        the checkout the directory is in, or the directory itself, and both are the same.
        Paths are resolved, as an agent reports them, so a symlinked state directory
        does not keep a worktree's own path in a saved rule.
        """
        workspace = self._state.workspaces.get(workspace_id or "")
        if workspace is None:
            directory = Path(cwd).resolve()
            root = gitinfo.checkout_root(directory) or directory
            workspace = next(
                (w for w in self._state.workspaces.values() if Path(w.path).resolve() == root),
                None,
            )
            if workspace is None:
                return root, root
        return Path(workspace.repo).resolve(), Path(workspace.path).resolve()

    def _session(self, session_id: str) -> SessionView:
        session = self._state.sessions.get(session_id)
        if session is None:
            raise NotFound(f"no such session: {session_id}")
        return session

    def _can_continue(self, session: SessionView | None) -> bool:
        if session is None or not session.harness_session_id:
            return False
        adapter = self._adapters.get(session.harness)
        return bool(adapter and adapter.supports_resume)

    # ------------------------------------------------------------------- start

    def start(
        self,
        *,
        harness: str,
        prompt: str,
        cwd: Path | str,
        model: str | None = None,
        allow_tools: Iterable[str] = (),
        workspace_id: str | None = None,
        parent: SessionView | None = None,
        reason: str = ev.REASON_START,
        review_item_id: str | None = None,
        env_names: Iterable[str] = (),
        default_rules: bool = True,
        judge: Mapping[str, Any] | None = None,
        role: str = "worker",
        judges: str | None = None,
        sent_back_by: str | None = None,
        plan_id: str | None = None,
        check: Mapping[str, Any] | None = None,
        task_id: str | None = None,
        attempt: int | None = None,
        independent: bool = False,
        once: Iterable[tuple[str, str]] = (),
        trial: TrialRun | None = None,
    ) -> str:
        """Start an agent and return the new session's id. Must be called on the event loop.

        `env_names` are variables to pass to the agent from the daemon's own
        environment, beyond the short list every agent gets. Only a person names them.
        `check` is the person's check; a continuation always carries its parent's instead.
        `task_id` and `attempt` say which attempt of a task this conversation is; only a
        record, never part of the prompt. A continuation carries its parent's.
        `once` are calls a person approved once, as (tool name, digest): this run lets each
        through one time, and no later run of the conversation is given them.
        `trial` makes it one run of a trial, in a copy of the person's folder. It asks the
        person nothing and is never continued: the trial counts how it ended.
        """
        adapter = self._adapters.get(harness)
        if adapter is None:
            known = ", ".join(sorted(self._adapters))
            raise ElamError(f"unknown harness: {harness} (available: {known})")
        if role not in ev.ROLES:
            raise ElamError(f"unknown role: {role}")
        prompt = prompt.strip()
        if not prompt:
            raise ElamError("the prompt is empty")
        if len(prompt) > PROMPT_LIMIT:
            raise ElamError(f"the prompt is longer than {PROMPT_LIMIT} characters")
        directory = self.check_cwd(cwd)
        home, home_root = self.folder_of(directory, workspace_id)
        if trial is not None:
            home = trial.folder
        setup = judging.check_setup(judge, set(self._adapters))
        # The check comes only from the person's start request. A continuation keeps the one
        # its conversation started with, whatever it was asked for.
        check_setup = checking.check_setup(parent.check if parent is not None else check)
        once_calls = tuple(dict.fromkeys((str(name), str(found)) for name, found in once))
        if role != "worker" and (
            list(allow_tools) or list(env_names) or setup or check_setup or once_calls
        ):
            # A judge or a planner reads; it is never handed a rule, a variable, a judge or
            # a check.
            raise ElamError(f"a {role} is never given a rule, a variable, a judge or a check")
        if check_setup is not None and parent is None:
            self._check_ready(check_setup, directory)
        # A worker in a workspace of its own may edit files there from the start. A
        # continuation already carries what its parent had.
        from_workspace: list[str] = []
        in_a_copy = bool(workspace_id or trial)
        if in_a_copy and parent is None and default_rules and role == "worker":
            from_workspace = [check_allow_rule(rule) for rule in adapter.workspace_rules(directory)]
        # A worker's first run also gets the rules saved for its folder, put back with its own
        # copy of the folder. A judge never does, and a continuation has them from its parent.
        replayed: list[str] = []
        if parent is None and role == "worker":
            folder, root = home, home_root
            found = self._state.saved_rules(str(folder), harness)
            replayed = list(dict.fromkeys(expand(saved.rule, root) for saved in found))
        given = [check_allow_rule(rule) for rule in allow_tools]
        tools = tuple(dict.fromkeys([*from_workspace, *replayed, *given]))
        if len(tools) > MAX_ALLOW_RULES:
            if replayed:
                raise ElamError(
                    f"more than {MAX_ALLOW_RULES} allow rules, {len(replayed)} of them saved "
                    f"for {folder}; see them with: elam rules ls -C {folder}"
                )
            raise ElamError(f"more than {MAX_ALLOW_RULES} allow rules")
        passed = granted_env(env_names)
        # The first run of a checked worker is told about the check. Only the agent sees the
        # note; the stored prompt stays the person's own words.
        handed = prompt
        if check_setup is not None and parent is None:
            handed = checking.task_note(check_setup, prompt)
        # Nor is why the last run was cut, unless the prompt is already Elamness's own on it.
        cut = _cut_note(parent) if parent is not None else None
        if cut and reason not in (ev.REASON_RESUMED, ev.REASON_RETRIED):
            handed = f"{cut}\n\n{prompt}"
        request = RunRequest(
            prompt=handed,
            cwd=directory,
            model=check_model(model),
            allow_tools=tools,
            resume_id=check_harness_session(parent.harness_session_id) if parent else None,
            protected_paths=self._protected,
            read_only=role != "worker",
            # A judge on a result has the whole of it in its prompt. A planner and a plan's
            # judge read the code.
            no_tools=role == "judge" and judges is not None,
            # The task manager says so for each of its runs; continuations inherit it.
            independent=independent or role == "judge" or bool(parent and parent.independent),
            once=once_calls,
            once_dir=self._state_home / ONCE / new_id("onc") if once_calls else None,
            beside=trial.beside if trial else None,
            skills_off=trial.skills_off if trial else (),
        )
        adapter.launch(request)  # refuses a request this harness cannot carry out
        if len(self._state.active_sessions()) >= self._max_active:
            raise Conflict(f"{self._max_active} sessions are already running")
        budget = self._state.live_budget(str(home))
        if budget is not None and budget.used_up:
            raise Conflict(budgets.used_up_words(budget.to_dict()))
        if request.once_dir is not None:
            request.once_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

        session_id = new_id("ses")
        run = _Run(
            session_id=session_id,
            adapter=adapter,
            request=request,
            checkout=gitinfo.checkout_root(request.cwd),
            env=passed,
            role=role,
        )
        # Sessions sharing a folder see each other's edits. A judge only reads, so it is
        # never listed as sharing the folder; it does note which workers ran beside it.
        for other in self._runs.values():
            if other.finished or other.stopped or not _share_a_folder(run, other):
                continue
            if role == "worker" and other.role == "worker":
                other.overlap.add(session_id)
                run.overlap.add(other.session_id)
            elif role == "worker":
                other.overlap.add(session_id)
            elif other.role == "worker":
                run.overlap.add(other.session_id)
        sent_back = 1 if reason == ev.REASON_SENT_BACK else 0
        if parent is not None:
            task_id, attempt = parent.task_id, parent.attempt
        self._store.append(
            ev.SESSION_CREATED,
            actor="user",
            session_id=session_id,
            workspace_id=workspace_id,
            task_id=task_id,
            data={
                "harness": harness,
                "prompt": truncate(prompt, PROMPT_SHOWN),
                "cwd": str(request.cwd),
                "model": request.model,
                "parent_id": parent.id if parent else None,
                "allow_tools": list(tools),
                "role": role,
                "judge": setup,
                "judges": judges,
                "sent_back_by": sent_back_by,
                "reason": reason,
                "root_id": (parent.root_id or parent.id) if parent else session_id,
                "round": (parent.round if parent else 0) + sent_back,
                "review_item_id": review_item_id,
                "checkout": str(run.checkout) if run.checkout else None,
                "folder": str(home),
                "default_rules": from_workspace,
                "saved_rules": replayed,
                "env_granted": sorted(passed),
                "plan_id": plan_id,
                "check": check_setup,
                "task_id": task_id,
                "attempt": attempt,
                **({"independent": True} if request.independent else {}),
                **({"trial_id": trial.trial_id, "trial": trial.to_dict()} if trial else {}),
                # A judge goes through all of what was asked, not through its start.
                **({"asked": prompt} if role == "worker" and len(prompt) > PROMPT_SHOWN else {}),
                **({"approved_once": [name for name, _ in once_calls]} if once_calls else {}),
            },
        )
        self._runs[session_id] = run
        if trial is not None and trial.before_check is not None:
            self._before_check[session_id] = trial.before_check
        task = asyncio.get_running_loop().create_task(self._run(run), name=f"session-{session_id}")
        self._tasks[session_id] = task
        task.add_done_callback(lambda _task, sid=session_id: self._tasks.pop(sid, None))
        return session_id

    def continue_session(
        self,
        session_id: str,
        prompt: str,
        extra_allow: Iterable[str] = (),
        *,
        reason: str = ev.REASON_FOLLOW_UP,
        review_item_id: str | None = None,
        sent_back_by: str | None = None,
        once: Iterable[tuple[str, str]] = (),
    ) -> str:
        """Start a new session that carries on the agent's own conversation. Rules in
        `extra_allow` stay with the conversation; calls in `once` are for this run only."""
        parent = self._session(session_id)
        if parent.status in ACTIVE_STATUSES:
            raise Conflict("the session is still running")
        if not self._can_continue(parent):
            raise ElamError(f"this {parent.harness} session cannot be continued")
        if parent.role != "worker":
            # A planner goes on only through its plan's loop, never as a worker.
            raise ElamError(f"a {parent.role} session is not continued; it only reads")
        if parent.trial_id:
            raise ElamError("a run of a trial is not continued; its folder was a copy for it alone")
        if any(member.id in self._checks for member in self._state.conversation(parent.root_id)):
            raise Conflict("the check of this conversation is still running")
        started = self.start(
            harness=parent.harness,
            prompt=prompt,
            cwd=parent.cwd,
            model=parent.requested_model,
            allow_tools=[*parent.allow_tools, *extra_allow],
            workspace_id=parent.workspace_id,
            parent=parent,
            reason=reason,
            review_item_id=review_item_id,
            env_names=parent.env_granted,
            judge=parent.judge,
            sent_back_by=sent_back_by,
            once=once,
        )
        # However it goes on, the question its last run ended with no longer waits.
        self.supersede_items(parent.root_id, QUESTION_ITEM, keep=review_item_id)
        return started

    def at_work(self) -> dict[str, int]:
        """How many runs and checks are going or waiting for their turn, but for a trial's,
        which go with the trial."""
        own = {session.id for session in self._state.own_sessions()}
        return {"runs": len(own & self._runs.keys()), "checks": len(own & self._checks.keys())}

    async def wait(self, session_id: str) -> None:
        """Return once the session's process has ended and its events are written."""
        task = self._tasks.get(session_id)
        if task is not None:
            await asyncio.shield(task)

    async def wait_for_all(self, session_id: str) -> None:
        """Return once nothing of a session runs any more, its check included."""
        await self.wait(session_id)
        for entry in list(self._state.checks.get(self._session(session_id).root_id, [])):
            task = self._tasks.get(f"check-{entry.get('check_id')}")
            if task is not None and entry.get("session_id") == session_id:
                await asyncio.wait({task})

    # ------------------------------------------------------------------- inbox

    def resolve_inbox(
        self, item_id: str, decision: str, note: str | None = None, *, always: bool = False
    ) -> dict[str, Any]:
        """Record a person's decision on an inbox item, and act on an approval.

        With `always`, approving a refused call also saves the rules it adds for the
        session's folder, so later worker runs there start with them.
        """
        item = self._state.inbox.get(item_id)
        if item is None:
            raise NotFound(f"no such inbox item: {item_id}")
        if item.status != "open":
            raise Conflict("that item is already resolved")
        if decision not in DECISIONS:
            raise ElamError(f"decision must be one of: {', '.join(sorted(DECISIONS))}")
        if note is not None and len(note) > NOTE_LIMIT:
            raise ElamError(f"the note is longer than {NOTE_LIMIT} characters")
        if always and (decision != "approve" or item.kind != "permission"):
            raise ElamError("always only goes with approving a refused tool call")
        if item.kind == LANDING_ITEM and decision != "dismiss":
            raise ElamError(
                "a landing item can only be dismissed: elam dismiss ITEM; "
                "to land the work again: elam land SESSION"
            )
        if item.kind == QUIET_ITEM and decision not in ("deny", "dismiss"):
            raise ElamError(
                "a quiet run is stopped with deny (elam deny ITEM) "
                "or left to go on with dismiss (elam dismiss ITEM)"
            )
        if item.kind == QUESTION_ITEM and decision not in ("send_back", "dismiss"):
            raise ElamError(
                "a question is answered (elam answer ITEM YOUR ANSWER) "
                "or left unanswered (elam dismiss ITEM)"
            )
        if item.kind == BUDGET_ITEM and decision not in ("approve", "dismiss"):
            raise ElamError(
                "a run stopped at its budget is resumed with approve (elam approve ITEM) "
                "once the budget allows it, or left stopped with dismiss (elam dismiss ITEM)"
            )

        continued: str | None = None
        saved: list[RuleView] = []
        if item.kind == "plan":
            continued = self._resolve_plan(item, decision, note)
        elif decision == "approve":
            # Worked out before the approval, saved only once it has gone through.
            to_save = self._approved_rules(item) if always else []
            continued = self._act_on_approval(item, always=always)
            saved = [
                self._save(folder, harness, rule, "approval", item.id)
                for folder, harness, rule in to_save
            ]
        elif decision == "send_back":
            continued = self._send_back(item, note)
        self._store.append(
            ev.INBOX_RESOLVED,
            actor="user",
            session_id=item.session_id,
            data={
                "item_id": item_id,
                "decision": decision,
                "note": note,
                "continued_session_id": continued,
            },
        )
        if item.kind == "permission" and decision in ("deny", "dismiss"):
            self._review_what_is_left(item.session_id)
        if item.kind == QUIET_ITEM:
            self._quiet_decided(item, decision)
        outcome: dict[str, Any] = {
            "item_id": item_id,
            "decision": decision,
            "continued_session_id": continued,
        }
        if always:
            outcome["saved_rules"] = [rule.to_dict() for rule in saved]
        if item.kind == "plan":
            outcome["plan_id"] = item.data.get("plan_id")
        return outcome

    def _review_what_is_left(self, session_id: str | None) -> None:
        """After a refused call is turned down, show what that run had already changed.

        A run that ends with a refused call opens only the permission item. Once that is
        closed without an approval, the files the run changed would wait for nobody.
        """
        session = self._state.sessions.get(session_id or "")
        if session is None or session.role != "worker":
            return
        latest = self._state.conversation(session.root_id)[-1]
        if latest.id != session.id or latest.status in ACTIVE_STATUSES:
            return  # a later run of the conversation puts its own work before the person
        with contextlib.suppress(Exception):  # the decision itself is already recorded
            self._open_review(session, self._rebuild_review(session))

    # ------------------------------------------------------- provider failures

    def _open_failed(
        self, session_id: str, harness: str, failure: dict[str, Any] | None, said: str
    ) -> None:
        """The item of a failed run: what stopped it and what to do, when its agent said.

        A run its provider stopped waits in its own conversation: a person can retry it
        (approve), and Elamness retries it by itself a minute after a used-up allowance
        resets, after a growing wait when the provider did not answer, or once another
        run on the same harness works.
        """
        if failure is None:
            self._open_item(session_id, "failed", f"{harness} session failed", detail=said)
            return
        name = failures.LABELS[failure["class"]]
        todo = failures.what_to_do(failure, harness)
        if failure["class"] not in failures.PROVIDER:
            self._open_item(
                session_id,
                "failed",
                f"{harness} session failed: {name}",
                detail="\n".join(line for line in (todo, said) if line),
                data={
                    "failure": failure,
                    "harness": harness,
                    "retry": False,
                    "todo": todo,
                    "said": truncate(said, 2000),
                },
            )
            return
        session = self._state.sessions.get(session_id)
        retry = bool(
            failure["class"] in failures.RETRYABLE
            and session is not None
            and session.role == "worker"
            and self._can_continue(session)
        )
        retries = self._retries_in_a_row(session) if session is not None else 0
        by_itself = retry and retries < MAX_RETRIES_IN_A_ROW
        retry_at = self._retry_at(failure, retries) if by_itself else None
        # A used-up allowance whose reset is known is not lifted by another run that works:
        # that run may draw on another model's allowance, and an early retry stops again.
        when_back = by_itself and not (failure["class"] == failures.LIMIT and retry_at)
        lines = [todo]
        if retry_at and not when_back:
            lines.append("Elamness retries it by itself a minute after the reset.")
        elif retry_at:
            minutes = _unavailable_wait(retries) // 60
            lines.append(
                f"Elamness retries it by itself in {minutes} minutes, "
                f"or once a run on {harness} works again."
            )
        elif when_back:
            lines.append(f"Elamness retries it by itself once a run on {harness} works again.")
        elif retry:
            lines.append(f"It stopped {MAX_RETRIES_IN_A_ROW} times in a row: retry it yourself.")
        if said:
            lines.append(said)
        self._open_item(
            session_id,
            "failed",
            f"{harness} stopped: {name}",
            detail="\n".join(lines),
            # The screen leads with what to do and folds what the agent said; the detail
            # keeps every line for the terminal and older readers.
            data={
                "failure": failure,
                "harness": harness,
                "retry": retry,
                "retry_at": retry_at,
                "retry_when_back": when_back,
                "todo": todo,
                "said": truncate(said, 2000),  # cut as the detail is
            },
        )

    def _retries_in_a_row(self, session: SessionView) -> int:
        """How many of the conversation's last runs, up to this one, were retries."""
        count = 0
        for member in reversed(self._state.conversation(session.root_id)):
            if member.reason != ev.REASON_RETRIED:
                break
            count += 1
        return count

    def _retry_at(self, failure: dict[str, Any], retries: int) -> str | None:
        """When Elamness retries a held run by itself: a minute after a used-up allowance
        resets, or after a wait that grows with each retry when the provider did not
        answer. None when nothing says when."""
        if failure["class"] == failures.UNAVAILABLE:
            wait = timedelta(seconds=_unavailable_wait(retries))
            return _iso(datetime.now(UTC) + wait)
        if failure["class"] != failures.LIMIT:
            return None
        reset = _moment(failure.get("resets_at"))
        return _iso(reset + timedelta(seconds=RETRY_AFTER_RESET_SECONDS)) if reset else None

    def retry_due(self, now: datetime | None = None) -> list[str]:
        """Start each retry whose time has come, and return the runs started.

        The time is on the item, in the log, so a retry waits out a restart or a sleeping
        Mac and starts once: its item closes as it starts, and an item whose conversation
        has a later run is closed as out of date instead.
        """
        moment = now or datetime.now(UTC)
        started: list[str] = []
        for item in self._held():
            when = _moment(item.data.get("retry_at"))
            if when is None or when > moment:
                continue
            with contextlib.suppress(Exception):  # the next look tries again
                continued = self._retry(item)
                if continued:
                    started.append(continued)
        return started

    def _provider_back(self, harness: str) -> None:
        """A run on `harness` worked, so each run its provider stopped goes on now."""
        for item in self._held():
            if item.data.get("retry_when_back") and item.data.get("harness") == harness:
                with contextlib.suppress(Exception):  # it waits for its time or a person
                    self._retry(item)

    def _held(self) -> list[InboxItem]:
        """Open items of runs a provider stopped, oldest first."""
        return sorted(
            (
                item
                for item in self._state.inbox.values()
                if item.status == "open"
                and item.kind == "failed"
                and failures.is_provider(item.data.get("failure"))
            ),
            key=lambda item: item.opened_seq,
        )

    def _retry(self, item: InboxItem) -> str | None:
        """Retry a held run for Elamness itself, and close its item."""
        session = self._state.sessions.get(item.session_id or "")
        if session is None:
            return None
        latest = self._state.conversation(session.root_id)[-1]
        if latest.id != session.id:
            self._close_held(item, "dismiss", OUT_OF_DATE)
            return None
        if latest.status in ACTIVE_STATUSES:
            return None
        continued = self._run_again(item)
        self._close_held(item, "approve", None, continued)
        return continued

    def _run_again(self, item: InboxItem) -> str:
        """Carry on the conversation of a run its provider stopped. The agent's own session
        holds the request, even one that never reached the model, so it goes on from there."""
        if not item.data.get("retry"):
            raise ElamError("this run cannot be retried as it is; start it again")
        session = self._session(item.session_id or "")
        if self._state.conversation(session.root_id)[-1].id != session.id:
            raise Conflict(f"this item is out of date: {OUT_OF_DATE}")
        why = failures.label(item.data.get("failure")) or "it failed"
        return self.continue_session(
            session.id, RETRY_PROMPT.format(why=why), reason=ev.REASON_RETRIED
        )

    def _close_held(
        self, item: InboxItem, decision: str, note: str | None, continued: str | None = None
    ) -> None:
        self._store.append(
            ev.INBOX_RESOLVED,
            actor="system",
            session_id=item.session_id,
            data={
                "item_id": item.id,
                "decision": decision,
                "note": note,
                "continued_session_id": continued,
            },
        )

    # ------------------------------------------------------------ quiet runs

    def watch_quiet(self, now: datetime | None = None) -> list[str]:
        """Put to the person each run that has said nothing for a while and whose programs
        did no work meanwhile, once per quiet spell, and close such items that no run needs
        any more. Returns the ids of the items it opened. Nothing is stopped here."""
        moment = now or datetime.now(UTC)
        clock = time.monotonic()
        for item in list(self._state.open_inbox()):
            if item.kind != QUIET_ITEM:
                continue
            run = self._runs.get(item.session_id or "")
            if run is None or run.quiet_item != item.id:  # its run ended, or the daemon did
                self._resolve_quiet(item.id, QUIET_ENDED)
        opened: list[str] = []
        for run in list(self._runs.values()):
            session = self._state.sessions.get(run.session_id)
            if (
                session is None
                or session.status != "running"
                or session.trial_id  # a trial gives each of its runs a time limit
                or run.quiet_item is not None
                or run.stopped
                or run.finished
                or run.proc is None
                or run.proc.returncode is not None
            ):
                continue
            said = _moment(session.last_output_at)
            if said is None:
                continue
            since = max(said, run.quiet_kept) if run.quiet_kept else said
            idle = run.activity.idle_for(clock)
            fresh = run.activity.seen_at is not None and clock - run.activity.seen_at <= max(
                60.0, 5 * self._tree_every
            )
            if (
                (moment - since).total_seconds() < self._quiet_after
                or idle is None
                or not fresh
                or idle < self._idle_after
            ):
                continue
            run.quiet_item = self._open_quiet(session, said, moment)
            opened.append(run.quiet_item)
        return opened

    def _open_quiet(self, session: SessionView, said: datetime, moment: datetime) -> str:
        quiet = _minutes(moment - said)
        title = (
            f"{session.harness} has said nothing for {quiet}, and its programs are doing no work"
        )
        calls = list(session.open_calls)
        if calls:
            since = _moment(calls[0].get("since"))
            waited = f", called {_minutes(moment - since)} ago" if since else ""
            first = f"It is waiting on {calls[0]['name']}{waited}."
        else:
            first = "No call of its is open, so it may be waiting on its model."
        detail = (
            f"{first} Nothing has stopped it. Stop the run, or keep waiting: if it stays "
            f"quiet, Elamness asks again in {_minutes(timedelta(seconds=self._quiet_after))}."
        )
        data = {
            "harness": session.harness,
            "quiet_since": session.last_output_at,
            "open_calls": [{"name": c["name"], "since": c["since"]} for c in calls[:5]],
        }
        return self._open_item(session.id, QUIET_ITEM, title, detail, data)

    def _quiet_decided(self, item: InboxItem, decision: str) -> None:
        """Deny stops the quiet run; dismiss lets it go on, asked about again only after
        another quiet spell from now."""
        run = self._runs.get(item.session_id or "")
        if run is not None and run.quiet_item == item.id:
            run.quiet_item = None
            run.quiet_kept = datetime.now(UTC)
        if decision == "deny":
            with contextlib.suppress(Conflict, NotFound):  # it ended meanwhile
                self.cancel(item.session_id or "")

    def _close_quiet(self, run: _Run, note: str) -> None:
        item_id, run.quiet_item = run.quiet_item, None
        if item_id is not None:
            self._resolve_quiet(item_id, note)

    def _resolve_quiet(self, item_id: str, note: str) -> None:
        item = self._state.inbox.get(item_id)
        if item is None or item.status != "open":
            return
        self._store.append(
            ev.INBOX_RESOLVED,
            actor="system",
            session_id=item.session_id,
            data={
                "item_id": item.id,
                "decision": "dismiss",
                "note": note,
                "continued_session_id": None,
            },
        )

    # ------------------------------------------------------------ saved rules

    def _approved_rules(self, item: InboxItem) -> list[tuple[str, str, str]]:
        """What approving this item would save: (folder, harness, stored rule) for each rule."""
        owner = self._session(item.session_id or "")
        folder, root = self.folder_of(owner.cwd, owner.workspace_id)
        rules = [d["rule"] for d in item.data.get("denials", []) if d.get("rule")]
        return [
            (str(folder), owner.harness, stored_form(check_shown(rule), root))
            for rule in dict.fromkeys(rules)
        ]

    def save_rule(self, folder: Path | str, harness: str, rule: str) -> RuleView:
        """Save an allow rule a person typed for a folder. Saving it twice keeps one."""
        if harness not in self._adapters:
            known = ", ".join(sorted(self._adapters))
            raise ElamError(f"unknown harness: {harness} (available: {known})")
        home, root = self.folder_of(self.check_cwd(folder))
        check_shown(rule)
        stored = check_stored(rule) if PLACEHOLDER in rule else stored_form(rule, root)
        return self._save(str(home), harness, stored, "added", None)

    def _save(
        self, folder: str, harness: str, rule: str, source: str, item_id: str | None
    ) -> RuleView:
        for saved in self._state.saved_rules(folder, harness):
            if saved.rule == rule:
                return saved
        rule_id = new_id("rul")
        self._store.append(
            ev.RULES_SAVED,
            actor="user",
            data={
                "rule_id": rule_id,
                "folder": folder,
                "harness": harness,
                "rule": rule,
                "source": source,
                "item_id": item_id,
            },
        )
        return self._state.rules[rule_id]

    def set_budget(self, folder: Path | str, usd: Any) -> BudgetView:
        """Set the budget for a folder's runs. Setting it again changes the amount and
        keeps counting from when it was first set."""
        amount = budgets.check_usd(usd)
        home = str(self.folder_of(self.check_cwd(folder))[0])
        live = self._state.live_budget(home)
        budget_id = live.id if live is not None else new_id("bud")
        self._store.append(
            ev.BUDGET_SET,
            actor="user",
            data={"budget_id": budget_id, "folder": home, "usd": amount},
        )
        return self._state.budgets[budget_id]

    def remove_budget(self, budget_id: str) -> BudgetView:
        """End a budget: runs in its folder are no longer counted or held to it."""
        budget = self._state.budgets.get(budget_id)
        if budget is None:
            raise NotFound(f"no such budget: {budget_id}")
        if budget.removed:
            raise Conflict("that budget is already removed")
        self._store.append(ev.BUDGET_REMOVED, actor="user", data={"budget_id": budget_id})
        return budget

    def list_budgets(self, folder: Path | str | None = None) -> list[BudgetView]:
        """The live budgets, all of them or the one for runs in `folder`."""
        found = [budget for budget in self._state.budgets.values() if not budget.removed]
        if folder is not None:
            home, _root = self.folder_of(Path(folder).expanduser().resolve())
            found = [budget for budget in found if budget.folder == str(home)]
        return found

    def remove_rule(self, rule_id: str) -> RuleView:
        """Stop a saved rule from reaching later runs. The log keeps that it was saved."""
        saved = self._state.rules.get(rule_id)
        if saved is None:
            raise NotFound(f"no such saved rule: {rule_id}")
        if saved.removed:
            raise Conflict("that rule is already removed")
        self._store.append(ev.RULES_REMOVED, actor="user", data={"rule_id": rule_id})
        return saved

    def list_rules(self, folder: Path | str | None = None) -> list[RuleView]:
        """The live saved rules, all of them or those that apply to runs in `folder`."""
        found = [rule for rule in self._state.rules.values() if not rule.removed]
        if folder is not None:
            home, _root = self.folder_of(Path(folder).expanduser().resolve())
            found = [rule for rule in found if rule.folder == str(home)]
        return found

    def _act_on_approval(self, item: InboxItem, *, always: bool = False) -> str | None:
        if item.session_id is None:
            return None
        if item.kind == "permission":
            denials = [d for d in item.data.get("denials", []) if d.get("rule")]
            if not denials:
                raise ElamError(
                    "no exact rule could be worked out for the refused calls; "
                    "continue the session yourself and name what to allow"
                )
            # A call whose rule would let more through than the call itself (an MCP tool, a
            # web search or fetch) is let through once, by its digest, unless the person
            # approves always, which saves the rule for the folder as well.
            once = (
                []
                if always
                else [(d["tool_name"], d["digest"]) for d in denials if d.get("digest")]
            )
            rules = [d["rule"] for d in denials if always or not d.get("digest")]
            prompt = f"{APPROVED_PROMPT} {APPROVED_ONCE_NOTE}" if once else APPROVED_PROMPT
            return self.continue_session(
                item.session_id,
                prompt,
                extra_allow=rules,
                once=once,
                reason=ev.REASON_APPROVED,
            )
        if item.kind == "interrupted":
            return self.continue_session(item.session_id, RESUME_PROMPT, reason=ev.REASON_RESUMED)
        if item.kind == BUDGET_ITEM:
            return self.continue_session(item.session_id, BUDGET_PROMPT, reason=ev.REASON_RESUMED)
        if item.kind == "failed" and failures.is_provider(item.data.get("failure")):
            return self._run_again(item)
        return None

    def _send_back(self, item: InboxItem, note: str | None) -> str:
        """Send reviewed work back to the agent, in the same conversation, with a note, or
        give it the answer to the question it ended on."""
        if item.kind not in ("review", QUESTION_ITEM) or item.session_id is None:
            raise ElamError("only a review item can be sent back")
        asked = item.kind == QUESTION_ITEM
        if not note or not note.strip():
            raise ElamError(
                "an answer needs some text"
                if asked
                else "sending work back needs a note that says what to change"
            )
        owner = self._session(item.session_id)
        latest = self._state.conversation(owner.root_id)[-1]  # never fork the conversation
        if asked:  # the person's own words are the next message, as in any conversation
            return self.continue_session(latest.id, note.strip(), review_item_id=item.id)
        return self.continue_session(
            latest.id,
            SENT_BACK_PROMPT.format(note=note.strip()),
            reason=ev.REASON_SENT_BACK,
            review_item_id=item.id,
            sent_back_by="user",
        )

    def _supersede_reviews(self, root_id: str) -> None:
        """Close the open review items of a conversation that a newer review replaces."""
        self.supersede_items(root_id, "review")

    def supersede_items(self, root_id: str, kind: str, keep: str | None = None) -> None:
        """Close a conversation's open items of one kind, which something newer replaces, but
        for the one a person is deciding on right now."""
        members = {session.id for session in self._state.conversation(root_id)}
        for item in list(self._state.open_inbox()):
            if item.kind == kind and item.session_id in members and item.id != keep:
                self._store.append(
                    ev.INBOX_RESOLVED,
                    session_id=item.session_id,
                    data={
                        "item_id": item.id,
                        "decision": SUPERSEDED,
                        "note": None,
                        "continued_session_id": None,
                    },
                )

    # -------------------------------------------------------------------- diff

    async def diff(self, session_id: str, scope: str = "review") -> dict[str, Any]:
        """The diff of one finished session, read from its frozen trees.

        "round" is what that run changed. "review" is what its review item put in
        front of a person: everything since the conversation was last accepted.
        "conversation" is everything since the conversation's first run began.
        """
        session = self._session(session_id)
        if scope not in DIFF_SCOPES:
            raise ElamError(f"scope must be one of: {', '.join(sorted(DIFF_SCOPES))}")
        if session.status in ACTIVE_STATUSES:
            raise Conflict("the session is still running")
        if session.copies_deleted_at:
            when = copies_deleted(session.copies_deleted_at)
            raise NotFound(f"{when}, so this diff can no longer be shown")
        base, tree, unshown = session.tree_before, session.tree_after, set(session.unshown)
        starts_at: int | None = None
        if scope == "conversation":
            runs = self._state.conversation(session.root_id)
            runs = [run for run in runs if run.created_seq <= session.created_seq]
            # An earlier run may have no copy, or none any more.
            known = [run for run in runs if run.tree_before]
            if known:
                base = known[0].tree_before
                starts_at = runs.index(known[0]) + 1
            for earlier in runs[(starts_at or 1) - 1 :]:
                unshown.update(earlier.unshown)
        elif scope == "review":
            items = [
                item
                for item in self._state.inbox.values()
                if item.kind == "review" and item.session_id == session.id
            ]
            if items and items[-1].data.get("tree"):
                base, tree = items[-1].data.get("tree_base"), items[-1].data["tree"]
                starts_at = items[-1].data.get("starts_at_run")
                unshown.update(items[-1].data.get("unshown") or [])
        if not session.git_dir or not base or not tree:
            raise NotFound("no snapshot of the folder was kept for this session")
        git_dir = Path(session.git_dir)
        files, text = await asyncio.gather(
            asyncio.to_thread(gitinfo.changed_files, git_dir, self._objects, base, tree),
            asyncio.to_thread(gitinfo.patch, git_dir, self._objects, base, tree),
        )
        if files is None or text is None:
            raise NotFound("the snapshot of the folder can no longer be read")
        return {
            "session_id": session.id,
            "scope": scope,
            "base": base,
            "tree": tree,
            "files": [
                {**_file_dict(change), **({"unshown": True} if change.path in unshown else {})}
                for change in gitinfo.with_unshown(files, unshown)
            ],
            "patch": text[0],
            "truncated": text[1],
            "skipped": session.skipped,
            "unshown": sorted(unshown),
            "plain": session.plain,
            "shared_with": session.shared_with,
            "starts_at_run": starts_at if starts_at != 1 else None,
        }

    def _open_item(
        self,
        session_id: str,
        kind: str,
        title: str,
        detail: str = "",
        data: dict[str, Any] | None = None,
        item_id: str | None = None,
    ) -> str:
        opened = item_id or new_id("inb")
        session = self._state.sessions.get(session_id)
        if session is not None and session.trial_id:
            return opened  # the trial counts how it ended, and asks once, for all its runs
        with self._or_later(
            session_id, lambda: self._open_item(session_id, kind, title, detail, data, opened)
        ):
            self._store.append(
                ev.INBOX_OPENED,
                session_id=session_id,
                data={
                    "item_id": opened,
                    "kind": kind,
                    "title": title,
                    "detail": truncate(detail, 2000),
                    "data": data or {},
                },
            )
        return opened

    def open_item(
        self,
        session_id: str,
        kind: str,
        title: str,
        detail: str = "",
        data: dict[str, Any] | None = None,
        item_id: str | None = None,
    ) -> str:
        """Open an inbox item on a session for another part of the daemon. Returns its id."""
        return self._open_item(session_id, kind, title, detail, data, item_id)

    # -------------------------------------------------------------------- plan

    def start_plan(
        self,
        *,
        task: str,
        cwd: Path | str,
        plan: Any,
        harness: str,
        model: str | None = None,
        allow_tools: Iterable[str] = (),
        workspace_id: str | None = None,
        env_names: Iterable[str] = (),
        default_rules: bool = True,
        judge: Mapping[str, Any] | None = None,
        check: Mapping[str, Any] | None = None,
    ) -> str:
        """Settle a plan before a worker starts, and return the plan's id.

        The worker's whole setup is checked now and stored as the person gave it, so the
        worker that starts later gets exactly that. Variables are stored by name only.
        """
        setup = planning.check_setup(plan, set(self._adapters))
        adapter = self._adapters.get(harness)
        if adapter is None:
            known = ", ".join(sorted(self._adapters))
            raise ElamError(f"unknown harness: {harness} (available: {known})")
        task = task.strip()
        if not task:
            raise ElamError("the prompt is empty")
        if len(task) > PROMPT_LIMIT:
            raise ElamError(f"the prompt is longer than {PROMPT_LIMIT} characters")
        directory = self.check_cwd(cwd)
        worker_judge = judging.check_setup(judge, set(self._adapters))
        # The check is the worker's. The planner and the plan's judge never get one.
        worker_check = checking.check_setup(check)
        if worker_check is not None:
            self._check_ready(worker_check, directory)
        rules = [check_allow_rule(rule) for rule in allow_tools]
        if len(rules) > MAX_ALLOW_RULES:
            raise ElamError(f"more than {MAX_ALLOW_RULES} allow rules")
        names = list(dict.fromkeys(env_names))
        granted_env(names)  # refuses a name that is never passed, or one that is not set
        checked_model = check_model(model)
        # Refuses a request this harness cannot carry out, such as a rule codex does not take.
        adapter.launch(
            RunRequest(
                prompt=task,
                cwd=directory,
                model=checked_model,
                allow_tools=tuple(rules),
                protected_paths=self._protected,
            )
        )
        kept, was_cut = planning.cut(task)
        plan_id = new_id("pln")
        self._store.append(
            ev.PLAN_REQUESTED,
            actor="user",
            workspace_id=workspace_id,
            data={
                "plan_id": plan_id,
                "task": kept,
                "task_cut": was_cut,
                "cwd": str(directory),
                "workspace_id": workspace_id,
                "worker": {
                    "harness": harness,
                    "model": checked_model,
                    "allow_tools": rules,
                    "env": names,
                    "default_rules": default_rules,
                    "judge": worker_judge,
                    "check": worker_check,
                },
                "planner": setup["planner"],
                "judge": setup["judge"],
                "send_backs": setup["send_backs"],
                "start": setup["start"],
            },
        )
        try:
            self._start_planner(plan_id, planning.planner_prompt(kept))
        except Exception as exc:  # noqa: BLE001 - a plan must never end in silence
            self._plan_failed(plan_id, None, f"the planner could not be started: {exc}")
        return plan_id

    def _start_planner(
        self,
        plan_id: str,
        prompt: str,
        parent: SessionView | None = None,
        sent_back_by: str | None = None,
    ) -> str:
        """Start a planner, or carry on its conversation. It is read-only either way."""
        plan = self._state.plans[plan_id]
        if parent is not None:
            return self.start(
                harness=parent.harness,
                prompt=prompt,
                cwd=parent.cwd,
                model=parent.requested_model,
                workspace_id=parent.workspace_id,
                parent=parent,
                reason=ev.REASON_SENT_BACK,
                role="planner",
                sent_back_by=sent_back_by,
                plan_id=plan_id,
            )
        return self.start(
            harness=str(plan.planner.get("harness")),
            prompt=prompt,
            cwd=plan.cwd,
            model=plan.planner.get("model"),
            workspace_id=plan.workspace_id,
            role="planner",
            plan_id=plan_id,
        )

    def _start_plan_judge(self, plan_id: str) -> str:
        """A fresh judge each round. It is told its earlier points in the prompt instead."""
        plan = self._state.plans[plan_id]
        prompt = planning.judge_prompt(
            round_no=plan.round,
            task=plan.task,
            plan=plan.text,
            done_when=plan.done_when,
            points=plan.points,
        )
        return self.start(
            harness=str(plan.judge.get("harness")),
            prompt=prompt,
            cwd=plan.cwd,
            model=plan.judge.get("model"),
            workspace_id=plan.workspace_id,
            role="judge",
            plan_id=plan_id,
        )

    def _start_worker(self, plan_id: str) -> str:
        """Start the worker with the plan as it stands.

        It is a fresh session with the setup from the person's request and nothing from
        the planner or the judge: the plan is text in its prompt, never a rule or a variable.
        """
        plan = self._state.plans[plan_id]
        worker = plan.worker
        session_id = self.start(
            harness=str(worker.get("harness")),
            prompt=planning.worker_prompt(plan.task, plan.text, plan.done_when),
            cwd=plan.cwd,
            model=worker.get("model"),
            allow_tools=list(worker.get("allow_tools") or []),
            workspace_id=plan.workspace_id,
            env_names=list(worker.get("env") or []),
            default_rules=bool(worker.get("default_rules", True)),
            judge=worker.get("judge"),
            plan_id=plan_id,
            check=worker.get("check"),
        )
        self._store.append(
            ev.PLAN_SETTLED,
            actor="user",
            session_id=session_id,
            data={"plan_id": plan_id, "outcome": "started", "session_id": session_id},
        )
        return session_id

    def _current_plan(self, session: SessionView) -> PlanView | None:
        """The plan a planner or a plan's judge answers for, if its answer is still awaited.

        Only the newest session of a plan that is still planning counts, and only once.
        """
        plan = self._state.plans.get(session.plan_id or "")
        if plan is None or plan.status != "planning":
            return None
        handled = {entry.get("session_id") for entry in [*plan.drafts, *plan.verdicts]}
        if session.id in handled:
            return None
        newest = max(
            (s for s in self._state.sessions.values() if s.plan_id == plan.id and _plans(s)),
            key=lambda s: s.created_seq,
            default=None,
        )
        return plan if newest is not None and newest.id == session.id else None

    def _plan_answer(
        self,
        session: SessionView,
        answer: str | None,
        error: Any,
        *,
        changed_alone: bool,
        read_code: bool,
    ) -> None:
        """A planner or a plan's judge ended. Whatever goes wrong, the plan reaches the person."""
        plan = self._current_plan(session)
        if plan is None:
            return
        try:
            if changed_alone:
                # It had no rule to change anything, and nothing else was at work there.
                why = f"the folder changed while {_who(session)} ran, and no other session "
                self._plan_failed(plan.id, session, why + "was working in it")
            elif answer is None:
                self._plan_failed(
                    plan.id, session, f"{_who(session)} failed: {error or 'no result'}"
                )
            elif session.role == "planner":
                self._plan_drafted(plan, session, answer)
            else:
                contested = [point["id"] for point in plan.points if planning.awaits_judge(point)]
                verdict, raised, answers, why = planning.parse_verdict(answer, contested)
                self._plan_decide(plan, session, verdict, raised, answers, why, read_code)
        except Exception as exc:  # noqa: BLE001 - see the docstring
            self._plan_failed(plan.id, session, what_failed(exc))

    def _plan_no_answer(self, session: SessionView, why: str) -> None:
        plan = self._current_plan(session)
        if plan is not None:
            self._plan_failed(plan.id, session, why)

    def _plan_drafted(self, plan: PlanView, session: SessionView, answer: str) -> None:
        """Record the planner's plan and its answers, then hand the plan to a judge."""
        if plan.round < 0:
            text, answers = answer.strip(), []
        else:
            asked = [point["id"] for point in plan.points if planning.awaits_planner(point)]
            answers, text = planning.parse_revision(answer, asked)
        if not text.strip():
            self._plan_failed(plan.id, session, "the planner gave no plan")
            return
        text, was_cut = planning.cut(text)
        self._store.append(
            ev.PLAN_DRAFTED,
            actor="agent",
            session_id=session.id,
            data={
                "plan_id": plan.id,
                "round": plan.round + 1,
                "text": text,
                "text_cut": was_cut,
                "done_when": planning.parse_plan(text)[1],
                "session_id": session.id,
                "answers": answers,
            },
        )
        try:
            self._start_plan_judge(plan.id)
        except Exception as exc:  # noqa: BLE001 - the plan goes to the person instead
            self._plan_failed(plan.id, None, f"the plan's judge could not be started: {exc}")

    def _plan_decide(
        self,
        plan: PlanView,
        session: SessionView | None,
        verdict: str,
        raised: list[str],
        answers: list[dict[str, Any]],
        why: str | None,
        read_code: bool,
    ) -> None:
        """Record a verdict on the newest plan, then send it back, start the worker or ask."""
        agreed = verdict == ev.VERDICT_AGREE
        points = []
        if verdict != ev.VERDICT_NONE:
            points = [
                {"id": len(plan.points) + number, "text": text, "blocking": not agreed}
                for number, text in enumerate(raised, start=1)
            ]
        else:
            answers = []  # an answer that cannot be read settles no point
        withdrawn = {entry["point"] for entry in answers if entry["answer"] == "withdrawn"}
        still = [p for p in planning.blocking(plan.points) if p["id"] not in withdrawn]
        still += [p for p in points if p["blocking"]]
        used = sum(
            1
            for entry in plan.verdicts
            if entry.get("seq", 0) > plan.asked_seq and entry.get("next") == "revise"
        )
        if verdict == ev.VERDICT_NONE:
            what_next = "ask"
        elif agreed and not still:
            what_next = "start" if plan.start == "auto" else "ask"
        elif used < plan.send_backs:
            what_next = "revise"
        else:
            what_next = "ask"
        self._store.append(
            ev.PLAN_VERDICT,
            actor="agent",
            session_id=session.id if session else None,
            data={
                "plan_id": plan.id,
                "round": plan.round,
                "verdict": verdict,
                "points": points,
                "answers": answers,
                "why": why,
                "session_id": session.id if session else None,
                "harness": plan.judge.get("harness"),
                "model": (session.model if session else None) or plan.judge.get("model"),
                "read_code": read_code,
                "next": what_next,
            },
        )
        if what_next == "revise":
            try:
                self._send_plan_back(plan.id, None, by="judge")
                return
            except Exception as exc:  # noqa: BLE001 - the person decides instead
                self._plan_ask(plan.id, f"the plan could not be sent back to the planner: {exc}")
                return
        if what_next == "start":
            try:
                self._start_worker(plan.id)
                return
            except Exception as exc:  # noqa: BLE001 - the person decides instead
                self._plan_ask(plan.id, f"the two agree, but the worker could not start: {exc}")
                return
        self._plan_ask(plan.id)

    def _plan_failed(self, plan_id: str, session: SessionView | None, why: str) -> None:
        """No verdict: a planner or a judge failed, stopped, or could not start. Never agreement."""
        plan = self._state.plans.get(plan_id)
        if plan is None or plan.status != "planning":
            return
        self._store.append(
            ev.PLAN_VERDICT,
            actor="system",
            session_id=session.id if session else None,
            data={
                "plan_id": plan_id,
                "round": plan.round
                + (1 if session is not None and session.role == "planner" else 0),
                "verdict": ev.VERDICT_NONE,
                "points": [],
                "answers": [],
                "why": why,
                "session_id": session.id if session else None,
                "harness": session.harness if session else None,
                "model": session.model if session else None,
                "read_code": False,
                "next": "ask",
            },
        )
        self._plan_ask(plan_id)

    def _send_plan_back(self, plan_id: str, note: str | None, by: str) -> str:
        """Give the plan back to the planner with the points to answer, and any note."""
        plan = self._state.plans[plan_id]
        if plan.round < 0:  # there is no plan yet: a planner starts over
            return self._start_planner(plan_id, planning.planner_prompt(plan.task, note=note))
        asked = [point for point in plan.points if planning.awaits_planner(point)]
        prompt = planning.revise_prompt(plan.round + 1, asked, note)
        latest = self._state.sessions.get(plan.planner_session_id or "")
        if (
            latest is not None
            and latest.status not in ACTIVE_STATUSES
            and self._can_continue(latest)
        ):
            return self._start_planner(plan_id, prompt, parent=latest, sent_back_by=by)
        # Its conversation cannot go on, so a fresh planner gets the plan so far as well.
        fresh = planning.planner_prompt(plan.task, plan=plan.text) + "\n\n" + prompt
        return self._start_planner(plan_id, fresh)

    def _plan_ask(self, plan_id: str, extra: str | None = None) -> None:
        """Put the plan in front of the person. The worker waits for them."""
        plan = self._state.plans[plan_id]
        if plan.status != "planning":
            return
        last = plan.verdicts[-1] if plan.verdicts else {}
        still = planning.blocking(plan.points)
        if extra:
            title = f"plan: {extra}"
        elif last.get("verdict") == ev.VERDICT_NONE:
            title = f"plan: no verdict ({last.get('why')}); the worker has not started"
        elif not still and last.get("verdict") == ev.VERDICT_AGREE:
            title = "plan: the planner and the judge agree; start the worker?"
        else:
            contested = plural(len(still), "point")
            title = f"plan: {contested} still contested; the worker has not started"
        unread = bool(last) and last.get("verdict") != ev.VERDICT_NONE and not last.get("read_code")
        if unread:
            title += " (the judge did not read the code)"
        lines = plan_lines(plan)
        owner = plan.planner_session_id or next(
            (
                s.id
                for s in sorted(self._state.sessions.values(), key=lambda s: -s.created_seq)
                if s.plan_id == plan.id
            ),
            None,
        )
        self._store.append(
            ev.INBOX_OPENED,
            session_id=owner,
            data={
                "item_id": new_id("inb"),
                "kind": "plan",
                "title": title,
                "detail": truncate("\n".join(lines), 2000),
                "data": {
                    "plan_id": plan.id,
                    "cwd": plan.cwd,
                    "task": truncate(plan.task, 4000),
                    "text": plan.text,
                    "done_when": plan.done_when,
                    "points": plan.points,
                    "verdicts": plan.verdicts[-10:],
                    "read_code": not unread,
                    "why": extra or last.get("why"),
                    "can_start": bool(plan.text.strip()),
                },
            },
        )

    def _resolve_plan(self, item: InboxItem, decision: str, note: str | None) -> str | None:
        """Act on a person's decision on a plan item. Only approve starts the worker."""
        plan = self._state.plans.get(str(item.data.get("plan_id") or ""))
        if plan is None:
            raise NotFound("the plan of that item is not on record")
        if decision == "approve":
            if not plan.text.strip():
                raise ElamError(
                    "there is no plan to start from yet; send it back with a note, or deny it"
                )
            return self._start_worker(plan.id)
        if decision == "send_back":
            if not note or not note.strip():
                raise ElamError("sending a plan back needs a note that says what to change")
            return self._send_plan_back(plan.id, note.strip(), by="user")
        self._store.append(
            ev.PLAN_SETTLED,
            actor="user",
            data={
                "plan_id": plan.id,
                "outcome": "refused" if decision == "deny" else "dismissed",
                "session_id": None,
            },
        )
        return None

    # -------------------------------------------------------------------- stop

    def cancel(self, session_id: str, by: str | None = None) -> str:
        """Stop a running session, or the check running on a finished worker session. `by` says
        what stopped it when that was not the person.

        Returns what was stopped: "session" or "check".
        """
        session = self._session(session_id)
        running = self._checks.get(session_id)
        if running is not None and not running.done:
            self._stop_check(running, checking.CANCELLED, CHECK_CANCELLED)
            return "check"
        if session.status not in ACTIVE_STATUSES:
            raise Conflict(f"the session is already {session.status}")
        run = self._runs.get(session_id)
        if run is not None:  # stopped first: a log that cannot be written keeps no agent going
            run.stopped = True
            self._terminate(run)
        who, why = ("system", {"by": by}) if by else ("user", {})
        self._store.append(ev.SESSION_CANCELLED, actor=who, session_id=session_id, data=why)
        if _plans(session):
            self._plan_no_answer(session, f"{_who(session)} was cancelled")
        elif session.role == "judge":
            self._no_verdict(session, "the judge was cancelled")
        return "session"

    def interrupt_stale(self, why: str | None = None) -> int:
        """Mark sessions an earlier daemon left running, or, with `why`, those whose end this
        one could not write down. What an earlier one left of their programs is ended apart
        from this (Core.end_left)."""
        stale = [s for s in self._state.active_sessions() if s.id not in self._runs]
        for session in stale:
            self._interrupt(session.id, why or STOPPED_REASON)
        # A plan whose daemon stopped between a planner and its judge has nothing running.
        running = {s.plan_id for s in self._state.active_sessions() if s.plan_id}
        for plan in list(self._state.plans.values()):
            if plan.status == "planning" and plan.id not in running:
                self._plan_failed(plan.id, None, why or PLAN_STOPPED)
        # A check an earlier daemon was running has no process now: it never passed.
        for entry in self._state.running_checks():
            worker = self._state.sessions.get(str(entry.get("session_id")))
            if worker is None or worker.id in self._checks:
                continue
            stale_check = _Check(
                check_id=str(entry.get("check_id")),
                worker_id=worker.id,
                root_id=worker.root_id,
                setup=worker.check or {},
                review=self._rebuild_review(worker),
            )
            self._check_end(stale_check, checking.INTERRUPTED, why=why or CHECK_STOPPED)
        return len(stale)

    @contextlib.contextmanager
    def _or_later(self, session_id: str, again: Callable[[], Any]) -> Iterator[None]:
        """What follows the end of a run that is on the record: an item, a check, a verdict.
        When the log does not take it, `again` does it once the log can be written (settle),
        or the work would never be put before the person."""
        try:
            yield
        except LogNotWritten:
            session = self._state.sessions.get(session_id)
            if session is not None and session.status not in ACTIVE_STATUSES:
                # The first that failed: what is tried in its place says less.
                self._put_off.setdefault(session_id, (self._state.last_seq, again))
            raise

    def settle(self, why: str) -> None:
        """The log can be written again: do what it did not take when a run had ended, unless a
        newer run of the conversation puts its work before the person, and mark what ended
        without a word of it in the log, with `why`."""
        put_off, self._put_off = self._put_off, {}
        for session_id, (seq, again) in put_off.items():
            root_id = self._state.sessions[session_id].root_id
            if any(each.created_seq > seq for each in self._state.conversation(root_id)):
                continue
            with contextlib.suppress(Exception):  # when the log is full again, it is put off again
                again()
        self.interrupt_stale(why)

    def interrupt_all(self) -> None:
        """Mark every running session and check as interrupted and ask them to stop. What the
        log does not take is marked by the next daemon."""
        for running in list(self._checks.values()):
            with contextlib.suppress(LogNotWritten):
                self._stop_check(running, checking.INTERRUPTED, CHECK_STOPPED)
        for run in list(self._runs.values()):
            if not run.finished and not run.stopped:
                run.stopped = True
                with contextlib.suppress(LogNotWritten):
                    self._interrupt(run.session_id)
            self._terminate(run)

    async def shutdown(self) -> None:
        """Stop every running agent and what it started, and wait for them to go. Called
        when the daemon exits: nothing it leaves running would be known to the next one."""
        self._closing = True
        self.interrupt_all()
        for base in self._bases.values():
            base.cancel()
        tasks = [task for task in [*self._tasks.values(), *self._bases.values()] if not task.done()]
        if tasks:
            await asyncio.wait(tasks, timeout=self._kill_after + 2)
        if self._sweeps:
            await asyncio.wait(set(self._sweeps), timeout=5.0)

    def _stop_if_spent(self, run: _Run) -> None:
        """Stop a run whose model call used up its folder's budget, and say so.

        The call that used it up has been made: a budget can be passed by that call, and
        by the calls other runs in the folder make before their next one is counted.
        """
        session = self._state.sessions.get(run.session_id)
        budget = self._state.budget_counting(session) if session is not None else None
        if session is None or budget is None or not budget.used_up or run.stopped:
            return
        run.stopped = True
        spent = budget.to_dict()
        self._store.append(
            ev.SESSION_CANCELLED,
            session_id=session.id,
            data={
                "by": "budget",
                "budget_id": budget.id,
                "spent_usd": budget.spent_usd,
                "usd": budget.usd,
            },
        )
        self._terminate(run)
        why = budgets.used_up_words(spent)
        if _plans(session):
            self._plan_no_answer(session, f"{_who(session)} was stopped: {why}")
        elif session.role == "judge":
            self._no_verdict(session, f"the judge was stopped: {why}")
        else:
            self._open_item(
                session.id,
                BUDGET_ITEM,
                f"{session.harness} run was stopped at its folder's budget",
                detail=why,
                data={
                    "budget_id": budget.id,
                    "folder": budget.folder,
                    "usd": budget.usd,
                    "spent_usd": budget.spent_usd,
                    "can_continue": self._can_continue(session),
                },
            )

    def _interrupt(self, session_id: str, why: str = STOPPED_REASON) -> None:
        session = self._state.sessions.get(session_id)
        self._store.append(ev.SESSION_INTERRUPTED, session_id=session_id, data={"error": why})
        if session is not None and _plans(session):
            self._plan_no_answer(session, f"{_who(session)} was interrupted: {why}")
            return
        if session is not None and session.role == "judge":
            self._no_verdict(session, f"the judge was interrupted: {why}")
            return
        harness = session.harness if session else "agent"
        self._open_item(
            session_id,
            "interrupted",
            f"{harness} session was interrupted",
            detail=why,
            data={"can_continue": self._can_continue(session)},
        )

    def _terminate(self, run: _Run) -> None:
        proc = run.proc
        if proc is None or proc.returncode is not None:
            return
        self._spawn(self._stop_tree(run))
        asyncio.get_running_loop().call_later(self._kill_after, self._kill, run)

    async def _stop_tree(self, run: _Run) -> None:
        """Read the tree while the agent still holds it together, then stop all of it."""
        await self._end_tree(run, system.STOP)
        if run.proc is not None and run.proc.returncode is None:
            system.end_own_group(run.proc.pid, system.STOP)

    def _kill(self, run: _Run) -> None:
        proc = run.proc
        if proc is not None and proc.returncode is None:
            system.end_own_group(proc.pid, system.KILL)
            self._spawn(self._end_tree(run, system.KILL))

    async def _end_tree(self, run: _Run, sig: int) -> int:
        """Signal each process group, other than the agent's own, that a process the run
        started leads or lives in: Claude Code starts each command's shell in a group of
        its own, which a signal to the agent's group never reaches. Each one is checked
        against a fresh process table first, pid and start time. Returns how many."""
        proc = run.proc
        if proc is None:
            return 0
        alive = proc.returncode is None
        return await asyncio.to_thread(procs.end_groups, proc.pid, run.seen, sig, root_alive=alive)

    def _spawn(self, work: Coroutine[Any, Any, Any]) -> None:
        """Run `work` in the background, keeping hold of it until it is done."""
        task = asyncio.get_running_loop().create_task(work)
        self._sweeps.add(task)
        task.add_done_callback(self._sweeps.discard)

    # --------------------------------------------------------------------- run

    async def _run(self, run: _Run) -> None:
        try:
            await self._run_process(run)
        except Exception as exc:  # noqa: BLE001 - a session must never end silently
            if not run.stopped and not self._has_ended(run):
                with contextlib.suppress(LogNotWritten):  # Core settles it once it can
                    self._fail(run, what_failed(exc))
        finally:
            self._kill(run)  # only reached with a live process if this task was cancelled
            if run.watcher is not None:
                run.watcher.cancel()
            # While a program it left behind may still run, that program may still not decide.
            if run.proc is not None and not run.sweeping:
                procs.ended(run.proc.pid)
            if run.connection is not None and not run.connection.done():
                run.connection.cancel()
            if run.quiet_item is not None:
                with contextlib.suppress(LogNotWritten):  # the next look at quiet runs does it
                    self._close_quiet(run, QUIET_ENDED)
            if run.request.once_dir is not None:
                # What this run approved once ends with it.
                shutil.rmtree(run.request.once_dir, ignore_errors=True)
            self._runs.pop(run.session_id, None)
            if run.session_id not in self._checks:
                self._before_check.pop(run.session_id, None)

    async def _freeze_before(self, run: _Run) -> None:
        """Freeze the folder as the run finds it, and record what that is compared with."""
        run.before = await asyncio.to_thread(
            freezing.freeze, run.request.cwd, self._objects, self._last_frozen(run)
        )
        if run.stopped or run.before is None:
            return
        drift = await asyncio.to_thread(self._drift, run.before, self._previous_tree(run))
        if run.stopped:
            return
        plain = run.before.plain
        self._store.append(
            ev.SESSION_BASELINE,
            session_id=run.session_id,
            data={
                "checkout": None if plain else str(run.before.root),
                "git_dir": str(run.before.git_dir),
                "head": run.before.head,
                "tree": run.before.tree,
                "skipped": [] if plain else list(run.before.skipped[:MAX_LISTED_SKIPPED]),
                "shared_with": sorted(run.overlap),
                "drift": drift[:MAX_LISTED_PATHS],
                **({"plain": True} if plain else {}),
            },
        )

    def _has_ended(self, run: _Run) -> bool:
        """Whether how this run ended is in the log."""
        session = self._state.sessions.get(run.session_id)
        return session is not None and session.finished_at is not None

    async def _run_process(self, run: _Run) -> None:
        request = run.request
        async with self.gate.using():
            await self._freeze_before(run)
        if run.stopped:
            return
        blocked = getattr(run.adapter, "blocked", None)
        if callable(blocked):  # off the event loop: the agent's own program may answer it
            reason = await asyncio.to_thread(blocked)
            if run.stopped:
                return
            if reason is not None:
                self._fail(run, reason)
                return
        launch = run.adapter.launch(request)
        mark = procs.mark()
        ask = getattr(run.adapter, "connection", None)
        if callable(ask):  # off the event loop, alongside the agent's own start
            run.connection = asyncio.create_task(asyncio.to_thread(_ask_connection, ask))
        try:
            proc = await asyncio.create_subprocess_exec(
                *launch.argv,
                cwd=str(request.cwd),
                env=child_env({**launch.env, **run.env, **mark}),
                stdin=asyncio.subprocess.PIPE
                if launch.stdin_text is not None
                else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=LINE_LIMIT,
                **system.own_group(),
            )
        except OSError as exc:
            self._fail(run, f"could not start {run.adapter.name}: {exc.strerror or exc}")
            return
        run.proc = proc
        try:
            system.adopt(proc.pid)
        except OSError as exc:  # it could not be ended with its run, so it does not run
            proc.kill()
            self._fail(run, f"could not take charge of {run.adapter.name}: {exc.strerror or exc}")
            return
        procs.started(
            proc.pid, f"the {run.adapter.name} run {run.session_id}", run.seen, mark[procs.MARKER]
        )
        run.watcher = asyncio.create_task(
            procs.watch(proc, run.seen, self._tree_every, run.activity)
        )
        if run.stopped:  # cancelled while the process was being created
            self._terminate(run)

        parser = run.adapter.parser()
        stderr_tail: deque[str] = deque(maxlen=20)
        readers = [
            asyncio.create_task(self._read(run, proc.stdout, parser)),
            asyncio.create_task(_drain(proc.stderr, stderr_tail)),
        ]
        if launch.stdin_text is not None:
            readers.append(asyncio.create_task(_feed(proc.stdin, launch.stdin_text)))
        try:
            returncode = await _exit_code(proc)
            # Anything the agent left running in the background goes with it. That also
            # closes the pipes such a process may still hold, so the readers reach the end.
            system.end_own_group(proc.pid, system.STOP)
            if await self._end_tree(run, system.STOP):
                run.sweeping = True
                self._spawn(self._kill_tree_later(run))
            await self._settle(run, readers, proc)
        finally:
            for reader in readers:
                reader.cancel()

        tail = "\n".join(stderr_tail)
        for norm in parser.close(returncode, tail):
            await self._record(run, norm)
        if not run.finished and not run.stopped:
            detail = f"{run.adapter.name} exited with code {returncode} before reporting a result"
            if tail:
                detail += f": {truncate(tail, 1000)}"
            self._fail(run, detail)

    async def _kill_tree_later(self, run: _Run) -> None:
        """What ignored the polite stop at the run's end gets the hard one a little later."""
        proc = run.proc
        if proc is None:
            return
        began = time.monotonic()
        try:
            while await asyncio.to_thread(procs.any_left, proc.pid, run.seen):
                grace = min(self._kill_after, 1.0) if self._closing else self._kill_after
                left = began + grace - time.monotonic()
                if left <= 0:
                    await self._end_tree(run, system.KILL)
                    return
                await asyncio.sleep(min(left, 0.25))
        finally:
            procs.ended(proc.pid)

    async def _read(
        self, run: _Run, stream: asyncio.StreamReader | None, parser: StreamParser
    ) -> None:
        """Feed the agent's output to its parser, one line at a time, until it ends. When what
        it says cannot be written down, the agent is stopped: nobody would see what it does,
        and no budget would hold."""
        if stream is None:
            return
        try:
            while True:
                try:
                    raw = await stream.readline()
                except ValueError:
                    continue  # one line longer than LINE_LIMIT; skip it
                if not raw:
                    return
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                for norm in parser.feed(line):
                    await self._record(run, norm)
        except Exception:
            self._terminate(run)
            raise

    async def _settle(
        self, run: _Run, readers: list[asyncio.Task[None]], proc: asyncio.subprocess.Process
    ) -> None:
        """Wait for the readers to reach the end of the agent's output, but not for ever.

        The limit is for a pipe that something still holds. A reader that is writing down how
        the run ended is waited for: cut there, the run would stay running for good.
        """
        _, pending = await asyncio.wait(readers, timeout=self._kill_after)
        if pending:  # something outlived the agent and ignored the polite stop
            system.end_own_group(proc.pid, system.KILL)
            _, pending = await asyncio.wait(pending, timeout=1.0)
        while pending and run.recording:
            _, pending = await asyncio.wait(pending, timeout=0.1)
        for reader in pending:
            reader.cancel()
        outcomes = await asyncio.gather(*readers, return_exceptions=True)
        if pending:  # a process that left the group still holds the pipes; let go of them
            _close_pipes(proc)
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                raise outcome

    async def _record(self, run: _Run, norm: Norm) -> None:
        """Append the events for one normalized item from the agent's stream."""
        if run.stopped or run.finished:
            return
        session_id = run.session_id
        data = norm.data
        if run.quiet_item is not None and norm.kind in SPOKE:
            self._close_quiet(run, QUIET_CARRIED_ON)
        if norm.kind == "started":
            data = await self._connected(run, data)
            if run.stopped or run.finished:
                return
            if run.request.beside is None and not run.request.skills_off:
                # Only a trial asks which skills a run had.
                data = {key: value for key, value in data.items() if key != "skills"}
            self._store.append(ev.SESSION_STARTED, actor="agent", session_id=session_id, data=data)
        elif norm.kind == "usage":
            cost = pricing.estimate(data.get("model"), data)
            run.estimates.append(cost)
            self._store.append(
                ev.SESSION_USAGE,
                actor="agent",
                session_id=session_id,
                data={
                    **data,
                    "call": len(run.estimates),
                    "cost_usd": cost,
                    "cost_basis": "estimate" if cost is not None else None,
                    "prices_as_of": pricing.PRICES_AS_OF,
                },
            )
            self._stop_if_spent(run)
        elif norm.kind == "message":
            self._store.append(ev.SESSION_MESSAGE, actor="agent", session_id=session_id, data=data)
        elif norm.kind == "tool_call":
            self._store.append(
                ev.SESSION_TOOL_CALL, actor="agent", session_id=session_id, data=data
            )
            run.calls.add(str(data.get("tool_use_id")))
            self._note_effects(run, data)
        elif norm.kind == "tool_result":
            self._store.append(
                ev.SESSION_TOOL_RESULT, actor="agent", session_id=session_id, data=data
            )
            for effect in run.effects:
                if effect["id"] == data.get("tool_use_id"):
                    effect["ok"] = not data.get("is_error")
        elif norm.kind == "denied":
            denial = {"rule": None, **data}
            if self._names_own_file(denial):
                denial["rule"], denial["why_not"] = None, OWN_FILE
            elif denial["rule"] and denial["rule"] in run.request.allow_tools:
                # Approving it again would only loop: the agent refuses it with the rule.
                denial["rule"], denial["why_not"] = None, REFUSED_AGAIN
            elif denial.get("digest") and any(
                found == denial["digest"] for _, found in run.request.once
            ):
                # A repeat of a call let through once, or one a rule refused all the same. The
                # hook leaves a file named by the digest when it lets a call through.
                folder = run.request.once_dir
                used = folder is not None and (folder / denial["digest"]).exists()
                denial["note"] = ONCE_AGAIN if used else ONCE_NO_HOOK
            run.denials.append(denial)
            run.refused.add(str(data.get("tool_use_id")))
            self._store.append(
                ev.SESSION_PERMISSION_DENIED, actor="agent", session_id=session_id, data=denial
            )
        elif norm.kind == "limits":
            self._store.append(
                ev.HARNESS_LIMITS,
                session_id=session_id,
                data={"harness": run.adapter.name, **data},
            )
        elif norm.kind == "finished":
            run.recording = True
            try:
                async with self.gate.using():
                    await self._finish(run, data)
            finally:
                run.recording = False

    async def _connected(self, run: _Run, data: dict[str, Any]) -> dict[str, Any]:
        """The started item, with what the adapter's status commands add under it.

        The stream's own values win. A status command that fails or is slow means not
        known: the run waits for it a few seconds at most.
        """
        if run.connection is None or run.connection.cancelled():
            return data
        try:
            facts = await asyncio.wait_for(asyncio.shield(run.connection), CONNECTION_WAIT_SECONDS)
        except TimeoutError:
            return data  # the task is let go of when the run ends
        merged = dict(data)
        for key in CONNECTION_KEYS:
            value = facts.get(key)
            if merged.get(key) is None and isinstance(value, str) and value:
                merged[key] = value
        return merged

    def _note_effects(self, run: _Run, call: dict[str, Any]) -> None:
        """Keep what a call does that the diff will not show, and which files it edits: at the
        run's end some of those may turn out to be in no diff either."""
        name, said, root = str(call.get("name")), call.get("input"), None
        where = "the folder's checkout"
        if run.before is not None:
            root = run.before.root
            where = "the folder" if run.before.plain else where
        noted = {"id": call.get("tool_use_id"), "ok": None, "name": name}
        what = fx.side_effect(name, said, root, where)
        if what:
            run.effects.append({**noted, "what": what, "edits": []})
        edits = fx.edits_inside(name, said, root)
        if edits:
            run.effects.append({**noted, "what": None, "edits": edits})

    async def _finish(self, run: _Run, data: dict[str, Any]) -> None:
        run.finished = True
        session = self._state.sessions.get(run.session_id)
        root_id = session.root_id if session else run.session_id
        base = self._state.review_base(root_id) or (run.before.tree if run.before else None)
        review = await asyncio.to_thread(self._review, run, base)
        if run.stopped:  # cancelled while the checkout was being read
            return
        name = run.adapter.name
        ok = bool(data.get("ok"))
        result = data.get("result")
        failure = None if ok else failures.failure_of(data.get("failure"))
        said = _failed_words(failure, name, data.get("error"))
        ran = [
            {"what": effect["what"], "ok": effect["ok"]}
            for effect in run.effects
            if effect["what"] and str(effect["id"]) not in run.refused
        ]
        changed = gitinfo.with_unshown(review.round_files, review.unshown)
        round_paths = [change.path for change in changed]
        # A resumed agent session may report the whole conversation's cost so far.
        whole = getattr(run.adapter, "cost_covers_conversation", False) is True
        version = session.harness_version if session else None
        covers = covers_of(name, version, whole and bool(run.request.resume_id))
        parent = (
            self._state.sessions.get(session.parent_id) if session and session.parent_id else None
        )
        agent_session = session.harness_session_id if session else None
        cost_run = run_cost_from(data, covers, agent_session, parent)
        works = session is not None and session.role == "worker"
        asks = asking.question_in(str(result)) if ok and result and works else None
        self._store.append(
            ev.SESSION_FINISHED,
            actor="agent",
            session_id=run.session_id,
            data={
                "ok": ok,
                "result": truncate(str(result), 8000) if result else None,
                **({"asks": asks} if asks else {}),
                "error": data.get("error"),
                "num_turns": data.get("num_turns"),
                "cost_usd": data.get("cost_usd"),
                **({"query_cost_usd": data["query_cost_usd"]} if "query_cost_usd" in data else {}),
                "cost_covers": covers,
                "cost_run_usd": cost_run,
                "cost_estimate_usd": pricing.total(run.estimates),
                "provider": data.get("provider"),
                **({"failure": failure} if failure else {}),
                "usage": compact(data.get("usage") or {}),
                "changed_files": len(round_paths) if review.compared else None,
                "changed_paths": round_paths[:MAX_LISTED_PATHS],
                "added": _total(review.round_files, "added"),
                "deleted": _total(review.round_files, "deleted"),
                "tree_after": review.tree,
                "skipped": review.skipped[:MAX_LISTED_SKIPPED],
                "unshown": review.unshown[:MAX_LISTED_PATHS],
                "shared_with": sorted(run.overlap),
                "effects": ran[:MAX_LISTED_EFFECTS],
                "effects_total": len(ran),
                "denials": len(run.denials),
                "peak_memory_bytes": run.activity.peak_rss,
            },
        )
        if ok:
            with contextlib.suppress(Exception):  # this run's own outcome comes first
                self._provider_back(name)
        if session is not None and _plans(session):
            # Like a judge, a planner or a plan's judge opens no item of its own: a call it
            # was refused is on the record, and the plan's loop decides what follows.
            answer = str(result or "") if ok else None
            self._plan_answer(
                session,
                answer,
                said,
                changed_alone=bool(round_paths) and not run.overlap,
                read_code=bool(run.calls - run.refused),
            )
            return
        if session is not None and session.role == "judge":
            # A judge opens no item of its own: a call it was refused is on the record
            # and is never something a person can approve.
            if round_paths and not run.overlap:
                # It had no rule to change anything, and nothing else was at work there.
                self._no_verdict(session, FOLDER_CHANGED)
            else:
                answer = str(result or "") if ok else None
                self._verdict_in(session, answer, said, bool(round_paths))
            return
        if run.denials and ok and session is not None and session.check:
            # A worker that tried to run the check itself, say, was refused. The check runs
            # anyway: a pass carries on with the refused calls on the review item, and
            # anything else opens the permission item with the check's result on it.
            self._begin_check(session, review)
        elif run.denials:
            names = ", ".join(dict.fromkeys(str(d.get("tool_name")) for d in run.denials))
            self._open_item(
                run.session_id,
                "permission",
                f"{name} was refused {plural(len(run.denials), 'tool call')}: {names}",
                detail="\n".join(_denial_line(d) for d in run.denials),
                data={"denials": run.denials, "can_continue": run.adapter.supports_resume},
            )
        elif not ok:
            self._open_failed(run.session_id, name, failure, str(data.get("error") or result or ""))
        elif session is not None and session.check:
            # The check runs first; a judge, if any, is asked only once it passes.
            self._begin_check(session, review)
        elif session is not None and session.judge:
            await self._ask_judge(session, review)
        elif session is not None:
            self._open_review(session, review)

    # ------------------------------------------------------------------- check

    def _check_ready(self, setup: dict[str, Any], directory: Path) -> None:
        """Refuse, at the start of a conversation, a check that could not run as asked."""
        if setup["fixed"] and gitinfo.checkout_root(directory) is None:
            raise ElamError(f"--fixed needs a git checkout, and {directory} is not in one")
        if setup["unsandboxed"]:
            return
        info = sandbox.detect()
        if not info.usable:
            hint = sandbox.install_hint(info)
            raise ElamError(
                f"the check cannot run in a sandbox here: {info.why or 'none found'}"
                + (f"; {hint}" if hint else "")
                + "; or run it with no sandbox, as you: --check-unsandboxed "
                '(in the API: "unsandboxed": true in the check)'
            )

    def _begin_check(self, worker: SessionView, review: _Review) -> None:
        """Start the check of a worker run that ended cleanly. Must be called on the loop.

        `check.started` is appended before anything that could wait or fail, so from here
        on the run has a check in the log that some `check.finished` must end.
        """
        setup = worker.check or {}
        kind: str | None = None
        if not setup.get("unsandboxed"):
            with contextlib.suppress(Exception):
                kind = sandbox.detect().kind
        running = _Check(
            check_id=new_id("chk"),
            worker_id=worker.id,
            root_id=worker.root_id,
            setup=setup,
            review=review,
        )
        with self._or_later(worker.id, lambda: self._begin_check(worker, review)):
            self._store.append(
                ev.CHECK_STARTED,
                session_id=worker.id,
                data={
                    "check_id": running.check_id,
                    "command": setup.get("command"),
                    "timeout": setup.get("timeout"),
                    "round": worker.round,
                    "sandbox": kind,
                    "unsandboxed": bool(setup.get("unsandboxed")),
                    "network": bool(setup.get("network")),
                    "fixed": list(setup.get("fixed") or []),
                    "at_least": setup.get("at_least"),
                    "at_most": setup.get("at_most"),
                },
            )
        self._checks[worker.id] = running
        try:
            task = asyncio.get_running_loop().create_task(
                self._check_task(running), name=f"check-{worker.id}"
            )
        except Exception as exc:  # noqa: BLE001 - the check must still end
            self._check_end(running, checking.ERROR, why=f"the check could not start: {exc}")
            return
        running.task = task
        key = f"check-{running.check_id}"
        self._tasks[key] = task
        task.add_done_callback(lambda _task, k=key: self._tasks.pop(k, None))

    async def _check_task(self, running: _Check) -> None:
        """Run one check. Whatever fails around it, it ends with an event and an item."""
        try:
            await self._check_steps(running)
        except asyncio.CancelledError:
            if not running.done:
                self._check_end(running, checking.INTERRUPTED, why=CHECK_STOPPED)
        except Exception as exc:  # noqa: BLE001 - see the docstring
            if not running.done:
                with contextlib.suppress(LogNotWritten):  # Core settles it once it can
                    self._check_end(running, checking.ERROR, why=what_failed(exc))
        finally:
            if self._checks.get(running.worker_id) is running:
                self._checks.pop(running.worker_id, None)

    @contextlib.asynccontextmanager
    async def check_place(self, of_a_trial: bool = False) -> AsyncIterator[None]:
        """One of the few places for checks that run at once, for whatever runs a check. All
        trials share one of them, so that a check of the person's own does not wait for theirs."""
        if self._check_slots is None:
            self._check_slots = asyncio.Semaphore(self._max_checks)
        first = self._trials_check if of_a_trial else contextlib.nullcontext()
        async with first, self._check_slots:
            yield

    async def run_command(
        self, setup: dict[str, Any], folder: Path, scratch: Path | None = None
    ) -> sandbox.SandboxResult:
        """The person's check command, in `folder`: the one place a session's check runs, and
        what a trial runs before its sessions."""
        return await sandbox.run(
            checking.argv(setup),
            folder=folder,
            state_home=self._state_home,
            env=child_env(),  # the base environment only: no variable a person granted
            timeout=float(setup.get("timeout") or checking.DEFAULT_TIMEOUT),
            network=bool(setup.get("network")),
            unsandboxed=bool(setup.get("unsandboxed")),
            max_output=checking.OUTPUT_KEPT,
            scratch=scratch,
        )

    async def _check_steps(self, running: _Check) -> None:
        worker = self._session(running.worker_id)
        setup = running.setup
        if setup.get("fixed"):
            hits = await asyncio.to_thread(self._fixed_changed, worker, running.review)
            if running.done:
                return
            if hits is None:
                why = "the frozen trees cannot be read, so the fixed paths cannot be checked"
                self._check_end(running, checking.ERROR, why=why)
                return
            if hits:
                self._check_end(running, checking.FIXED_CHANGED, fixed_paths=hits)
                return
        async with self.check_place(bool(worker.trial_id)):
            if running.done:
                return
            folder = Path(worker.cwd)
            get_ready = self._before_check.pop(worker.id, None)
            try:
                if get_ready is not None:
                    await asyncio.to_thread(get_ready)
                before = sandbox.protected_present(folder)
                result = await self.run_command(setup, folder)
            except (ElamError, OSError) as exc:
                if not running.done:
                    self._check_end(running, checking.ERROR, why=str(exc))
                return
            appeared = sandbox.appeared(folder, before)
        if running.done:
            return
        after: tuple[str | None, list[str], list[str]] = (None, [], [])
        if not worker.trial_id:  # whose copy is deleted next, and which nobody accepts
            async with self.gate.using():
                after = await asyncio.to_thread(self._after_check, worker, running.review)
        tree, paths, hidden = after
        if running.done:
            return
        outcome, number = checking.classify(
            setup, result.exit_code, result.timed_out, result.output, appeared
        )
        base: dict[str, Any] | None = None
        if (
            outcome in BASE_CHECKED
            and worker.workspace_id
            and not setup.get("unsandboxed")
            and not setup.get("network")
        ):
            base = await self._check_base(worker, setup)
            if running.done:
                return
        what_next = self._check_end(
            running,
            outcome,
            result=result,
            number=number,
            appeared=appeared,
            tree=tree,
            check_paths=paths,
            unshown=hidden,
            base=base,
        )
        if what_next == checking.NEXT_JUDGE:
            await self._ask_judge(self._session(running.worker_id), running.review)

    async def _check_base(
        self, worker: SessionView, setup: dict[str, Any]
    ) -> dict[str, Any] | None:
        """How the check does on a clean copy of the folder as it was before the
        conversation's first run, for a run in a workspace. Run once per repository, tree
        and check, whoever asks; None when it could not be run."""
        root = self._state.sessions.get(worker.root_id)
        tree = root.tree_before if root else None
        if not tree or not worker.git_dir or not worker.checkout or worker.plain:
            return None
        key = (worker.git_dir, tree, json.dumps(setup, sort_keys=True))
        task = self._bases.get(key)
        if task is None:
            task = asyncio.get_running_loop().create_task(
                self._run_base(worker, setup, tree), name=f"base-{worker.id}"
            )
            self._bases[key] = task
            while len(self._bases) > MAX_BASES:
                self._bases.pop(next(iter(self._bases)))
        # A run that stops while it waits leaves the base run to anyone else waiting on it.
        return await asyncio.shield(task)

    async def _run_base(
        self, worker: SessionView, setup: dict[str, Any], tree: str
    ) -> dict[str, Any] | None:
        try:
            inside = Path(worker.cwd).resolve().relative_to(Path(worker.checkout).resolve())
        except (ValueError, OSError):
            return None
        directory = self._state_home / BASES / new_id("base")
        try:
            why = await asyncio.to_thread(
                gitinfo.materialize, Path(worker.git_dir), self._objects, tree, directory
            )
            if why is not None:
                return None
            async with self.check_place():
                result = await self.run_command(setup, directory / inside)
            lacked = await asyncio.to_thread(gitinfo.lacked, Path(worker.checkout), directory)
        except (ElamError, OSError):
            return None
        finally:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(system.remove_tree, directory)
        outcome, number = checking.classify(
            setup, result.exit_code, result.timed_out, result.output, []
        )
        return {
            "result": outcome,
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
            "seconds": result.seconds,
            "number": number,
            "tree": tree,
            # What git ignores that the run's folder has and the copy did not, even after
            # its own check ran there, such as installed packages: [] when it lacked
            # nothing, so the two runs are alike, and None when it cannot be told.
            "lacked": None if lacked is None else lacked[:MAX_LISTED_PATHS],
            "lacked_total": None if lacked is None else len(lacked),
            "output": checking.tail(result.output, checking.DETAIL_OUTPUT),
        }

    def _remove_once(self) -> None:
        """What a stopped daemon's runs had approved once: none of those runs goes on. The
        folder itself stays, so the deny rules that keep agents out of it cover it."""
        folder = self._state_home / ONCE
        if folder.is_dir() and not folder.is_symlink():
            for leftover in folder.iterdir():
                if leftover.is_dir() and not leftover.is_symlink():
                    shutil.rmtree(leftover, ignore_errors=True)
                else:
                    leftover.unlink(missing_ok=True)

    def _remove_bases(self) -> None:
        """Copies a stopped daemon left behind."""
        folder = self._state_home / BASES
        if folder.is_dir():
            for leftover in folder.iterdir():
                if leftover.is_dir() and not system.is_link(leftover):
                    system.remove_tree(leftover)
                else:
                    leftover.unlink(missing_ok=True)

    def _fixed_changed(self, worker: SessionView, review: _Review) -> list[str] | None:
        """Paths under a fixed path that the conversation changed since its first frozen
        tree, or None when that cannot be told. Runs off the event loop."""
        runs = self._state.conversation(worker.root_id)
        first = next((run for run in runs if run.tree_before), None)
        now = review.worker_tree or review.tree
        if not worker.git_dir or first is None or not now:
            return None
        trees = str(first.tree_before), now
        changed = gitinfo.changed_files(Path(worker.git_dir), self._objects, *trees)
        if changed is None:
            return None
        # An earlier run's are as the log lists them, which has an end; this run's are all here.
        paths = {change.path for change in changed}.union(review.unshown)
        paths.update(*(run.unshown for run in runs))
        # What a run changed whose copies are gone is only in the log, when it is all there.
        # A person who accepted it since has seen it.
        accepted = (self._state.accepted.get(worker.root_id) or {}).get("seq", 0)
        for run in runs[: runs.index(first)]:
            if run.created_seq > accepted:
                if run.changed_files != len(run.changed_paths):
                    return None
                paths.update(run.changed_paths)
        prefix = ""
        if worker.checkout and not worker.plain:
            with contextlib.suppress(ValueError):
                inside = Path(worker.cwd).resolve().relative_to(Path(worker.checkout).resolve())
                prefix = "" if str(inside) == "." else inside.as_posix()
        fixed = list((worker.check or {}).get("fixed") or [])
        return checking.fixed_hits(sorted(paths), fixed, prefix)

    def _after_check(
        self, worker: SessionView, review: _Review
    ) -> tuple[str | None, list[str], list[str]]:
        """Freeze the folder again after a check, and note which files the check changed, and
        those of them no diff shows.

        The review then shows the folder as it is. Runs off the event loop.
        """
        if review.frozen is None:
            return None, [], []
        after = freezing.freeze(Path(worker.cwd), self._objects, review.frozen)
        if after is None:
            return None, [], []
        moved, hidden = gitinfo.changes(review.frozen, after, self._objects)
        paths = [change.path for change in gitinfo.with_unshown(moved or [], hidden)]
        review.unshown = sorted({*review.unshown, *hidden})
        if moved is None or not review.tree:
            return None, paths, hidden
        review.tree = after.tree
        if review.base:
            found = gitinfo.changed_files(after.git_dir, self._objects, review.base, after.tree)
            if found is not None:
                review.files = found
        return after.tree, paths, hidden

    def _check_end(
        self,
        running: _Check,
        outcome: str,
        *,
        result: sandbox.SandboxResult | None = None,
        number: float | None = None,
        appeared: list[str] | None = None,
        fixed_paths: list[str] | None = None,
        tree: str | None = None,
        check_paths: list[str] | None = None,
        unshown: list[str] | None = None,
        why: str | None = None,
        base: dict[str, Any] | None = None,
    ) -> str:
        """Record how a check ended, then send the work back, or put it before the person.

        Returns what comes next. A pass with a judge leaves the judge to the caller,
        which is the only one that can wait for it to start.
        """
        running.done = True
        if self._checks.get(running.worker_id) is running:
            self._checks.pop(running.worker_id, None)
        worker = self._state.sessions.get(running.worker_id)
        if worker is None:
            return checking.NEXT_DONE
        known = self._state.checks.get(worker.root_id, [])
        if any(e.get("check_id") == running.check_id and e.get("result") for e in known):
            return checking.NEXT_DONE  # this check's end is already on the record
        setup = running.setup
        what_next = checking.NEXT_REVIEW
        latest = self._state.conversation(worker.root_id)[-1]
        denials = self._denials_of(worker)
        try:
            used = self._send_backs(worker.root_id, "check")
            if worker.trial_id:
                what_next = checking.NEXT_DONE  # right or not at the first try is the result
            elif denials and outcome != checking.PASS:
                what_next = checking.NEXT_PERMISSION
            elif (
                outcome in checking.SENT_BACK
                and used < int(setup.get("send_backs") or 0)
                and latest.status not in ACTIVE_STATUSES
                and self._can_continue(latest)
            ):
                if _idle_round(latest, "check"):
                    why = why or IDLE_ROUND
                else:
                    what_next = checking.NEXT_SENT_BACK
            elif outcome == checking.PASS and worker.judge:
                what_next = checking.NEXT_JUDGE
            elif outcome == checking.PASS:
                paths, ran, _ = self._unreviewed(worker.root_id, running.review)
                if not paths and not ran and not denials:
                    what_next = checking.NEXT_DONE
        except Exception:  # noqa: BLE001 - the person decides instead
            what_next = checking.NEXT_PERMISSION if denials else checking.NEXT_REVIEW
        output = result.output if result is not None else ""
        moved = list(check_paths or [])
        entry: dict[str, Any] = {
            "check_id": running.check_id,
            "result": outcome,
            "exit_code": result.exit_code if result is not None else None,
            "timed_out": bool(result and result.timed_out),
            "seconds": result.seconds if result is not None else None,
            "output": output,
            "output_bytes": result.output_bytes if result is not None else 0,
            "cut": bool(result and result.cut),
            "number": number,
            # What the test summaries in the output said they ran, where there were any.
            "tests": checking.test_counts(output) if result is not None else None,
            "sandbox": result.sandbox if result is not None else None,
            "unsandboxed": bool(setup.get("unsandboxed")),
            "tree": tree,
            "changed_paths": moved[:MAX_LISTED_PATHS],
            "changed_total": len(moved),
            "unshown": list(unshown or [])[:MAX_LISTED_PATHS],
            "fixed_paths": list(fixed_paths or [])[:MAX_LISTED_PATHS],
            "appeared": list(appeared or []),
            "why": why,
            "base": base,
            "next": what_next,
        }
        self._store.append(ev.CHECK_FINISHED, session_id=worker.id, data=entry)
        if what_next == checking.NEXT_SENT_BACK:
            try:
                self.continue_session(
                    latest.id,
                    checking.send_back_prompt(setup, entry),
                    reason=ev.REASON_SENT_BACK,
                    sent_back_by="check",
                )
                return what_next
            except Exception:  # noqa: BLE001 - it could not be sent back; the person decides
                what_next = checking.NEXT_REVIEW
        if what_next == checking.NEXT_PERMISSION:
            self._permission_after_check(worker, denials, entry)
        if what_next == checking.NEXT_REVIEW:
            self._review_or_note(worker, running.review)
        return what_next

    def _denials_of(self, session: SessionView) -> list[dict[str, Any]]:
        """The calls a session was refused, as they were recorded."""
        if not session.denials:
            return []
        found = self._store.read(session_id=session.id, types=[ev.SESSION_PERMISSION_DENIED])
        return [dict(event.data) for event in found]

    def _permission_after_check(
        self, worker: SessionView, denials: list[dict[str, Any]], entry: dict[str, Any]
    ) -> None:
        """The permission item a refused run opens, with the check that did not pass on it."""
        started = self._latest_check(worker.root_id) or entry
        check = {**started, **entry}
        setup = worker.check or {}
        used = self._send_backs(worker.root_id, "check")
        names = ", ".join(dict.fromkeys(str(d.get("tool_name")) for d in denials))
        refused = f"{worker.harness} was refused {plural(len(denials), 'tool call')}: {names}"
        words = _check_words(check, used)
        title = f"{words}; {refused}" if check.get("appeared") else f"{refused}; {words}"
        # The refused calls as a permission item shows them, then the check. A protected path
        # that appeared is named first.
        about = _check_lines(check, [])
        first = about[:1] if check.get("appeared") else []
        lines = first + [_denial_line(d) for d in denials] + about[len(first) :]
        adapter = self._adapters.get(worker.harness)
        try:
            self._open_item(
                worker.id,
                "permission",
                title,
                detail="\n".join(lines),
                data={
                    "denials": denials,
                    "can_continue": bool(adapter and adapter.supports_resume),
                    "check": _check_data(check, setup, used),
                },
            )
        except Exception as exc:  # noqa: BLE001 - a check never ends in silence
            self._open_item(
                worker.id,
                "permission",
                refused,
                detail=what_failed(exc),
                data={
                    "denials": denials,
                    "can_continue": bool(adapter and adapter.supports_resume),
                },
            )

    def _review_or_note(self, worker: SessionView, review: _Review) -> None:
        """Open the review item after a check. If even that breaks, open a plain one."""
        try:
            self._open_review(worker, review, checked=True)
        except Exception as exc:  # noqa: BLE001 - a check never ends in silence
            self._open_item(
                worker.id,
                "review",
                "the check ended, and its review could not be built",
                detail=what_failed(exc),
                data={"cwd": worker.cwd, "can_continue": self._can_continue(worker)},
            )

    def _stop_check(self, running: _Check, outcome: str, why: str) -> None:
        """Stop a running check's command, and record its end at once."""
        if running.task is not None and not running.task.done():
            running.task.cancel()
        if not running.done:
            self._check_end(running, outcome, why=why)

    def _latest_check(self, root_id: str) -> dict[str, Any] | None:
        """The newest ended check of a conversation since a person last accepted it."""
        accepted = self._state.accepted.get(root_id)
        since = accepted["seq"] if accepted else 0
        ended = [
            entry
            for entry in self._state.checks.get(root_id, [])
            if entry.get("result") and int(entry.get("finished_seq") or 0) > since
        ]
        return ended[-1] if ended else None

    def _check_paths(self, root_id: str) -> list[str]:
        """Paths the checks changed since a person last accepted the conversation."""
        accepted = self._state.accepted.get(root_id)
        since = accepted["seq"] if accepted else 0
        found = [
            path
            for entry in self._state.checks.get(root_id, [])
            if int(entry.get("finished_seq") or 0) > since
            for path in entry.get("changed_paths") or []
        ]
        return list(dict.fromkeys(found))

    def _check_note(self, worker: SessionView) -> str | None:
        """What the judge is told about the check: that it passed. Never its output."""
        if not worker.check:
            return None
        latest = self._latest_check(worker.root_id)
        if latest is None or latest.get("result") != checking.PASS:
            return None
        return checking.judge_section(worker.check, latest)

    # ------------------------------------------------------------------- judge

    async def _ask_judge(self, worker: SessionView, review: _Review) -> None:
        """Hand a finished run to its judge. The person's review waits for the verdict.

        Whatever goes wrong here, the run must not be left with neither a verdict nor a
        review item, so every failure ends as "no verdict".
        """
        self._waiting[worker.id] = review
        try:
            async with self.gate.using():
                await self._start_judge(worker, review)
        except Exception as exc:  # noqa: BLE001 - see the docstring
            self._no_verdict_for(worker, f"the judge could not be started: {exc}")

    async def _start_judge(self, worker: SessionView, review: _Review) -> None:
        setup = worker.judge or {}
        text: tuple[str, bool] | None = None
        # The worker's own diff: what a check left in the folder is not the worker's work.
        worker_tree = review.worker_tree or review.tree
        if worker.git_dir and review.base and worker_tree:
            text = await asyncio.to_thread(
                gitinfo.patch,
                Path(worker.git_dir),
                self._objects,
                review.base,
                worker_tree,
                judging.DIFF_LIMIT,
            )
        # What the worker's diff does to the tests that were there, read from the diff.
        tests = [change.path for change in review.files if testwatch.is_test_path(change.path)]
        test_edits: list[str] = []
        if tests and worker.git_dir and review.base and worker_tree:
            found = await asyncio.to_thread(
                gitinfo.patch_of,
                Path(worker.git_dir),
                self._objects,
                review.base,
                worker_tree,
                tests,
            )
            weakened, edited = _test_edits_in(found)
            test_edits = [*weakened, *edited]
        # From the second round: what changed since the folder the last notes were about.
        since_notes: tuple[str, bool] | None = None
        last_read = self._last_noted_tree(worker.root_id)
        if worker.git_dir and last_read and worker_tree:
            since_notes = await asyncio.to_thread(
                gitinfo.patch,
                Path(worker.git_dir),
                self._objects,
                last_read,
                worker_tree,
                judging.ROUND_DIFF_LIMIT,
            )
        # What a person asked, in the order it was asked. The diff starts at the last
        # accepted point, so requests from before it are shown as already settled.
        accepted = self._state.accepted.get(worker.root_id)
        since = accepted["seq"] if accepted else 0
        asked = [
            session
            for session in self._state.conversation(worker.root_id)
            if session.reason in (ev.REASON_START, ev.REASON_FOLLOW_UP)
            or (session.reason == ev.REASON_SENT_BACK and session.sent_back_by == "user")
        ]
        # A worker a plan started was given the task and the plan, so its task is the plan's.
        root = self._state.sessions.get(worker.root_id)
        plan = self._state.plans.get((root.plan_id if root else None) or "")

        def asked_text(session: SessionView) -> str:
            if plan and session.id == worker.root_id:
                # Longer than the limit by these dots, so the judge is told that it is cut.
                return f"{plan.task}..." if plan.task_cut else plan.task
            return session.request

        earlier = [asked_text(session) for session in asked if session.created_seq <= since]
        current = [asked_text(session) for session in asked if session.created_seq > since]
        if not current:  # for example a run that went on after an approval
            current, earlier = earlier[-1:], earlier[:-1]
        prompt = judging.judge_prompt(
            task=current[0] if current else worker.request,
            later=current[1:],
            accepted_earlier=earlier,
            answer=worker.result,
            patch=text[0] if text else None,
            patch_cut=bool(text and text[1]),
            ran=self._unreviewed(worker.root_id)[1],
            earlier=self._verdicts_since_accept(worker.root_id),
            plan=plan.text if plan else None,
            done_when=plan.done_when if plan else None,
            check=self._check_note(worker),
            since_notes=since_notes[0] if since_notes else None,
            since_notes_cut=bool(since_notes and since_notes[1]),
            test_edits=test_edits,
            unshown=self._unshown(worker.root_id, by_checks=False),
            left_out=self._state.runs_left_out(worker.root_id, review.base),
        )
        self.start(
            harness=str(setup.get("harness")),
            prompt=prompt,
            cwd=worker.cwd,
            model=setup.get("model"),
            role="judge",
            judges=worker.id,
        )

    def _verdict_in(
        self, judge: SessionView, answer: str | None, error: Any, changed: bool = False
    ) -> None:
        """A judge finished. Record what it said and act on it."""
        worker = self._state.sessions.get(judge.judges or "")
        if worker is None:
            return
        if answer is None:
            said = judging.Reading(ev.VERDICT_NONE, "", f"the judge failed: {error or 'no result'}")
        else:
            said = judging.parse_verdict(answer)
        self._decide(worker, judge, said, changed)

    def _no_verdict(self, judge: SessionView, why: str) -> None:
        worker = self._state.sessions.get(judge.judges or "")
        if worker is not None:
            self._decide(worker, judge, judging.Reading(ev.VERDICT_NONE, "", why))

    def _no_verdict_for(self, worker: SessionView, why: str) -> None:
        self._decide(worker, None, judging.Reading(ev.VERDICT_NONE, "", why))

    def _decide(
        self,
        worker: SessionView,
        judge: SessionView | None,
        said: judging.Reading,
        changed: bool = False,
    ) -> None:
        """Record a verdict, then either send the work back or put it before the person."""
        verdict, notes, why, requirements = said
        if any(
            entry.get("judge_session_id") == judge.id
            for entry in self._state.verdicts.get(worker.root_id, [])
            if judge is not None
        ):
            return  # this judge's verdict is already on the record
        setup = worker.judge or {}
        latest = self._state.conversation(worker.root_id)[-1]
        send_back = (
            verdict == ev.VERDICT_REVISE
            and self._send_backs(worker.root_id, "judge") < int(setup.get("send_backs", 0))
            and latest.status not in ACTIVE_STATUSES
            and self._can_continue(latest)
        )
        held = send_back and _idle_round(latest, "judge")
        send_back = send_back and not held
        review = self._waiting.pop(worker.id, None) or self._rebuild_review(worker)
        paths, ran, _ = self._unreviewed(worker.root_id, review)
        nothing_to_see = not paths and not ran and not worker.denials
        if send_back:
            what_next = "sent_back"
        elif verdict == ev.VERDICT_PASS and nothing_to_see:
            what_next = "done"
        else:
            what_next = "review"
        with self._or_later(worker.id, lambda: self._decide(worker, judge, said, changed)):
            self._store.append(
                ev.JUDGE_VERDICT,
                actor="agent",
                session_id=worker.id,
                data={
                    "verdict": verdict,
                    "notes": notes,
                    "why": why,
                    "requirements": list(requirements),
                    "round": worker.round,
                    "judge_session_id": judge.id if judge else None,
                    "harness": setup.get("harness"),
                    "model": (judge.model if judge else None) or setup.get("model"),
                    "next": what_next,
                    "wording": judging.wording() if judge else None,
                    # Another session changed the folder while the judge read an older diff.
                    "folder_changed": changed,
                    "held": IDLE_ROUND if held else None,
                },
            )
        if what_next == "sent_back":
            try:
                self.continue_session(
                    latest.id,
                    judging.SENT_BACK_BY_JUDGE.format(notes=notes),
                    reason=ev.REASON_SENT_BACK,
                    sent_back_by="judge",
                )
                return
            except ElamError:
                pass  # it could not be sent back after all; the person decides
        if what_next != "done":
            self._open_review(worker, review, judged=True)

    def _send_backs(self, root_id: str, by: str) -> int:
        """How often `by` (the judge or the check) sent this work back since a person was
        last shown it. Each keeps its own count."""
        members = {session.id for session in self._state.conversation(root_id)}
        shown = [
            item.opened_seq
            for item in self._state.inbox.values()
            if item.kind == "review" and item.session_id in members
        ]
        since = max(shown, default=0)
        return sum(
            1
            for session in self._state.conversation(root_id)
            if session.sent_back_by == by and session.created_seq > since
        )

    def _last_noted_tree(self, root_id: str) -> str | None:
        """The worker's tree that the newest judge notes since the last accept were about."""
        said = [v for v in self._verdicts_since_accept(root_id) if v.get("notes")]
        if not said:
            return None
        read = self._state.sessions.get(str(said[-1].get("worker_session_id") or ""))
        return read.tree_after if read else None

    def _verdicts_since_accept(self, root_id: str) -> list[dict[str, Any]]:
        accepted = self._state.accepted.get(root_id)
        since = accepted["seq"] if accepted else 0
        return [v for v in self._state.verdicts.get(root_id, []) if v.get("seq", 0) > since]

    def _rebuild_review(self, worker: SessionView) -> _Review:
        """Work out a finished run's review from the log alone, after a restart."""
        base = self._state.review_base(worker.root_id)
        # After a check, the folder as the check left it is what a person reviews.
        tree = worker.tree_checked or worker.tree_after
        review = _Review(
            compared=worker.changed_files is not None,
            tree=tree,
            base=base,
            skipped=list(worker.skipped),
            worker_tree=worker.tree_after,
            unshown=list(worker.unshown),
        )
        if worker.git_dir and base and tree:
            found = gitinfo.changed_files(Path(worker.git_dir), self._objects, base, tree)
            review.files = found or []
        return review

    def _last_frozen(self, run: _Run) -> gitinfo.Capture | None:
        """What the conversation's last run left, for a folder in no checkout. It goes on being
        frozen as one, although the agent may have run `git init` there."""
        session = self._state.sessions.get(run.session_id)
        parent = self._state.sessions.get((session.parent_id if session else None) or "")
        if parent is None or not parent.plain or not parent.git_dir:
            return None
        return gitinfo.Capture(
            root=run.request.cwd,
            git_dir=Path(parent.git_dir),
            head=None,
            tree=parent.tree_checked or parent.tree_after or parent.tree_before,
            plain=True,
        )

    def _previous_tree(self, run: _Run) -> str | None:
        """The frozen tree the previous run of this conversation ended with, if any.

        When a check ran after it, that is the tree after the check: what a check left in
        the folder is not drift.
        """
        session = self._state.sessions.get(run.session_id)
        parent = self._state.sessions.get((session.parent_id if session else None) or "")
        if parent is None:
            return None
        if parent.copies_deleted_at:
            # Work that was accepted and landed is still in the person's repository.
            accepted = self._state.accepted.get(parent.root_id) or {}
            item = self._state.inbox.get(str(accepted.get("item_id") or ""))
            return accepted.get("tree") if item and item.session_id == parent.id else None
        return parent.tree_checked or parent.tree_after

    def _drift(self, before: gitinfo.Capture, previous: str | None) -> list[str]:
        """Paths that changed between two runs of one conversation. Runs off the event loop.

        Whatever changed them, it was not this conversation's agent, and a review that
        starts before them will show them. So they are named.
        """
        if not previous or not before.tree or previous == before.tree:
            return []
        moved = gitinfo.changed_files(before.git_dir, self._objects, previous, before.tree)
        return [change.path for change in moved or []]

    def _names_own_file(self, denial: dict[str, Any]) -> bool:
        """True when a refused call names one of the files agents are kept out of."""
        said = json.dumps(denial.get("input"), default=str, ensure_ascii=False)
        text = f"{said} {denial.get('rule') or ''}"
        return any(system.names(text, str(path)) for path in self._protected)

    def _review(self, run: _Run, base: str | None) -> _Review:
        """Freeze the folder again and work out what changed. Runs off the event loop."""
        before = run.before
        after = freezing.freeze(run.request.cwd, self._objects, before) if before else None
        if before is None or after is None:
            return _Review()
        _name_uncovered_edits(run, after)
        this_run, hidden = gitinfo.changes(before, after, self._objects)
        review = _Review(compared=True, unshown=hidden, frozen=after)
        if not after.plain:  # there each of them is among the unshown, if it changed
            review.skipped = sorted({*before.skipped, *after.skipped})
        if this_run is None:  # no frozen trees, only the names of what looks changed
            return review
        review.round_files = this_run
        review.tree = review.worker_tree = after.tree
        since_accepted = gitinfo.changed_files(after.git_dir, self._objects, base, after.tree)
        if since_accepted is None:  # the earlier runs' trees are gone, so this run's change alone
            review.base, review.files = before.tree, this_run
        else:
            review.base, review.files = base, since_accepted
        return review

    def _unreviewed(
        self, root_id: str, review: _Review | None = None
    ) -> tuple[list[str], list[dict[str, Any]], list[str]]:
        """What a person has not accepted yet: changed paths, those no diff shows among them,
        commands, and drift."""
        accepted = self._state.accepted.get(root_id)
        since = accepted["seq"] if accepted else 0
        members = [s for s in self._state.conversation(root_id) if s.created_seq > since]
        ran = [effect for session in members for effect in session.effects]
        drift = sorted({path for session in members for path in session.drift})
        if review is None:
            return [], ran, drift
        shown = gitinfo.with_unshown(review.files, self._unshown(root_id, review))
        return [change.path for change in shown], ran, drift

    def _unshown(
        self, root_id: str, review: _Review | None = None, by_checks: bool = True
    ) -> list[str]:
        """Files changed since a person last accepted the conversation that no diff shows, or
        not all of what changed in them: by its runs, and by its checks unless told not to."""
        accepted = self._state.accepted.get(root_id)
        since = accepted["seq"] if accepted else 0
        found = set(review.unshown if review else [])
        for session in self._state.conversation(root_id):
            if session.created_seq > since:
                found.update(session.unshown)
        for entry in self._state.checks.get(root_id, []) if by_checks else ():
            if int(entry.get("finished_seq") or 0) > since:
                found.update(entry.get("unshown") or [])
        return sorted(found)

    def _open_review(
        self, session: SessionView, review: _Review, judged: bool = False, checked: bool = False
    ) -> None:
        """Put a finished run in front of a person, if it left anything to look at.

        A run that was judged or checked always opens one. The check's result leads. A run
        that left nothing but a question waits for the answer.
        """
        root_id = session.root_id
        paths, ran, drift = self._unreviewed(root_id, review)
        unshown = self._unshown(root_id, review)
        verdicts = self._verdicts_since_accept(root_id)
        check = self._latest_check(root_id) if session.check else None
        if not paths and not ran and not judged and not checked and check is None:
            if session.asks:
                self._open_question(session)
            return
        used = self._send_backs(root_id, "check")
        with self._or_later(
            session.id, lambda: self._open_review(session, review, judged, checked)
        ):
            self._supersede_reviews(root_id)
        by_check = set(self._check_paths(root_id))
        lines = [path for path in paths if path not in by_check][:20]
        lines += [f"ran: {effect['what']}" for effect in ran[:10]]
        title = _review_title(len(paths), len(ran))
        if session.asks:
            title += "; it asks you something"
            lines = [f"asks you: {session.asks}", *lines]
        # Accepting an edit to CLAUDE.md or AGENTS.md changes what later agents are told.
        instructions = instruction_paths(paths)
        if instructions:
            title += "; it edits agent instructions"
            lines = [f"edits agent instructions: {', '.join(instructions[:5])}", *lines]
        # A check that passes after the tests it ran were skipped or rewritten proves less.
        weakened, edited = self._test_edits(session, review, paths)
        if edited:
            lines = [f"edits existing tests: {'; '.join(edited[:5])}", *lines]
        if weakened == [testwatch.CUT]:
            title += "; it edits existing tests" if edited else ""
            title += "; its test changes were not read whole"
            lines = [testwatch.CUT, *lines]
        elif weakened:
            title += "; it weakens existing tests"
            lines = [f"weakens existing tests: {'; '.join(weakened[:5])}", *lines]
        elif edited:
            title += "; it edits existing tests"
        if verdicts:
            title = f"{_verdict_words(verdicts[-1])}; {title}"
            lines += _verdict_lines(verdicts)
        # Calls this run was refused although its check passed: never approved, still shown.
        refused = self._denials_of(session) if session.check else []
        if refused:
            title += f"; {plural(len(refused), 'refused call')}, not approved"
            lines = [
                f"refused calls ({len(refused)}), not approved:",
                *("  " + _denial_line(d) for d in refused),
                *lines,
            ]
        check_data: dict[str, Any] | None = None
        check_paths = [path for path in paths if path in by_check]
        if check is not None:
            title = f"{_check_words(check, used)}; {title}"
            lines = _check_lines(check, check_paths) + lines
            check_data = _check_data(check, session.check or {}, used)
            if used:
                check_data["sent_back"] = _why_sent_back(self._state.checks[session.root_id])
        self._open_item(
            session.id,
            "review",
            title,
            detail="\n".join(lines),
            data={
                "cwd": session.cwd,
                "paths": paths[:MAX_LISTED_PATHS],
                "files": len(paths),
                "added": _total(review.files, "added"),
                "deleted": _total(review.files, "deleted"),
                "tree_base": review.base,
                "tree": review.tree,
                "starts_at_run": self._state.starts_at_run(root_id, review.base),
                "round": session.round,
                "asks": session.asks,
                "effects": ran[:MAX_LISTED_EFFECTS],
                "effects_total": len(ran),
                "skipped": review.skipped[:MAX_LISTED_SKIPPED],
                "unshown": unshown[:MAX_LISTED_PATHS],
                "compared": review.compared,
                "plain": session.plain,
                "shared_with": session.shared_with,
                "drift": drift[:MAX_LISTED_PATHS],
                "verdicts": verdicts[-10:],
                "check": check_data,
                "check_paths": check_paths[:MAX_LISTED_PATHS],
                "instructions": instructions[:MAX_LISTED_PATHS],
                "weakened_tests": weakened[:MAX_LISTED_PATHS],
                "edited_tests": edited[:MAX_LISTED_PATHS],
                "refused": refused[:MAX_LISTED_EFFECTS],
                "refused_total": len(refused),
                "can_continue": self._can_continue(session),
            },
        )

    def _open_question(self, session: SessionView) -> None:
        """A run ended by asking something and left nothing to review. The answer carries on
        its conversation, so it is no send-back and says nothing about the agent's work."""
        said = session.result or ""
        self._open_item(
            session.id,
            QUESTION_ITEM,
            f"{session.harness} asks you something",
            detail=session.asks or "",
            data={
                "cwd": session.cwd,
                "harness": session.harness,
                "asks": session.asks,
                "said": said if len(said) <= SAID_SHOWN else "..." + said[-SAID_SHOWN:],
                "can_continue": self._can_continue(session),
            },
        )

    def _test_edits(
        self, session: SessionView, review: _Review, paths: list[str]
    ) -> tuple[list[str], list[str]]:
        """What the change does to the tests that were there, read from its diff."""
        tests = [path for path in paths if testwatch.is_test_path(path)]
        if not tests or not session.git_dir:
            return [], []
        found = gitinfo.patch_of(
            Path(session.git_dir), self._objects, review.base, review.tree, tests
        )
        return _test_edits_in(found)

    def _fail(self, run: _Run, error: str) -> None:
        run.finished = True
        self._store.append(ev.SESSION_FAILED, session_id=run.session_id, data={"error": error})
        session = self._state.sessions.get(run.session_id)
        if session is not None and _plans(session):
            self._plan_no_answer(session, f"{_who(session)} failed: {error}")
            return
        if session is not None and session.role == "judge":
            self._no_verdict(session, f"the judge failed: {error}")
            return
        self._open_item(
            run.session_id, "failed", f"{run.adapter.name} session failed", detail=error
        )


def _failed_words(failure: dict[str, Any] | None, harness: str, error: Any) -> str | None:
    """What a failed run said, led by what stopped it when its agent's typed fields said."""
    said = " ".join(str(error or "").split()) or None
    if failure is None:
        return said
    words = f"{harness} stopped: {failures.LABELS[failure['class']]}"
    return f"{words} ({said})" if said else words


def _test_edits_in(found: tuple[str, bool] | None) -> tuple[list[str], list[str]]:
    """What a patch of test files does to the tests that were there: what weakens them, with
    whether some of it went unread, and what it changes in what they expect."""
    if found is None:
        return [], []
    text, cut = found
    return [*testwatch.weakened(text), *([testwatch.CUT] if cut else [])], testwatch.edited(text)


def _minutes(span: timedelta) -> str:
    """A span in whole minutes, at least 1: "1 minute", "15 minutes"."""
    return plural(max(1, int(span.total_seconds() // 60)), "minute")


def _moment(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _unavailable_wait(retries: int) -> int:
    """Seconds before a provider that did not answer is tried again: 5 minutes, then 15,
    then 45."""
    return RETRY_UNAVAILABLE_SECONDS * RETRY_UNAVAILABLE_FACTOR**retries


def _ask_connection(ask: Any) -> dict[str, Any]:
    """Call an adapter's `connection()`; any failure means nothing is known."""
    try:
        facts = ask()
    except Exception:  # noqa: BLE001 - not knowing must never fail a run
        return {}
    return facts if isinstance(facts, dict) else {}


def _plans(session: SessionView) -> bool:
    """True for a planner or a plan's judge: a read-only session that works for a plan."""
    return bool(session.plan_id) and session.role != "worker"


def _who(session: SessionView) -> str:
    return "the planner" if session.role == "planner" else "the plan's judge"


def plan_lines(plan: PlanView) -> list[str]:
    """A plan's points with their states, then its verdicts, as lines for a person."""
    lines = []
    for point in plan.points:
        lines.append(f"point {point['id']} ({planning.point_words(point)}): {point['text']}")
        if point.get("planner_reason"):
            lines.append(f"  planner: {point['planner_reason']}")
        if point.get("judge_reason"):
            lines.append(f"  judge: {point['judge_reason']}")
    for entry in plan.verdicts[-5:]:
        said = entry.get("verdict") if entry.get("verdict") != ev.VERDICT_NONE else "no verdict"
        line = f"plan judge, round {int(entry.get('round') or 0) + 1}: {said}"
        if entry.get("why"):
            line += f": {entry['why']}"
        if entry.get("verdict") != ev.VERDICT_NONE and not entry.get("read_code"):
            line += " (it did not read the code)"
        lines.append(line)
    return lines


def _denial_line(denial: dict[str, Any]) -> str:
    """What was refused and what approving it would allow."""
    rule = denial.get("rule")
    if rule and denial.get("digest"):
        allows = "approving lets this exact call through once; approving for the folder, "
        allows += f"every call of {rule}"
    elif rule:
        allows = f"approving allows: {rule}"
    else:
        allows = denial.get("why_not") or "no exact rule; cannot be approved as is"
    if denial.get("note"):
        allows = f"{allows}; {denial['note']}"
    return f"{denial.get('tool_name')}: {denial.get('message') or 'refused'} ({allows})"


def _verdict_words(entry: dict[str, Any]) -> str:
    """The verdict to lead a review's title, with the judge's list where it leaves the
    person something to look at."""
    words = {
        ev.VERDICT_PASS: "the judge passed it",
        ev.VERDICT_REVISE: "the judge still wants changes",
    }.get(str(entry.get("verdict")), "no verdict from the judge")
    listed = entry.get("requirements") or []
    if any(one.get("state") != judging.MET for one in listed):
        words += f" ({judging.requirement_words(listed)})"
    return words


# A round that answered the check's (or the judge's) send-back and left every file as it
# found it would meet the same check, or the same notes, again: the person sees it instead
# of another send-back. After a person's own send-back, the next one still goes.
IDLE_ROUND = "not sent back again: the agent changed no file after the last send-back"


def _idle_round(session: SessionView, by: str) -> bool:
    return bool(
        session.sent_back_by == by
        and session.tree_before
        and session.tree_before == session.tree_after
        and not session.unshown
    )


def _verdict_lines(verdicts: list[dict[str, Any]]) -> list[str]:
    lines = []
    for entry in verdicts[-5:]:
        who = "/".join(str(part) for part in (entry.get("harness"), entry.get("model")) if part)
        said = entry.get("verdict") if entry.get("verdict") != ev.VERDICT_NONE else "no verdict"
        line = f"judge ({who}), round {int(entry.get('round') or 0) + 1}: {said}"
        if counted := judging.requirement_words(entry.get("requirements")):
            line += f", {counted}"
        detail = entry.get("why") or truncate(" ".join(str(entry.get("notes") or "").split()), 300)
        if entry.get("folder_changed"):
            line += " (another session changed the folder while it read)"
        if entry.get("held"):
            line += f" ({entry['held']})"
        lines.append(f"{line}: {detail}" if detail else line)
    return lines


CHECK_STILL = {
    checking.FAIL: ("check failed", "check still fails"),
    checking.TIMEOUT: ("check timed out", "check still times out"),
    checking.NO_NUMBER: ("check gave no number", "check still gives no number"),
    checking.EMPTY: ("no test passed in the check", "still no test passes in the check"),
    checking.FIXED_CHANGED: ("fixed paths changed", "fixed paths still changed"),
}


def _check_words(entry: dict[str, Any], used: int) -> str:
    """The check's result in a few words, to lead a review item's title."""
    result = entry.get("result")
    if result == checking.PASS:
        return "check passed"
    if result == checking.TAMPERED:
        return protected_words(entry["appeared"], " during the check")
    if result in CHECK_STILL:
        once, still = CHECK_STILL[str(result)]
        words = f"{still} after {plural(used, 'send-back')}" if used else once
        return words + _base_note(entry.get("base"))
    if result == checking.ERROR:
        return f"check could not run: {entry.get('why') or 'unknown error'}"
    if result == checking.CANCELLED:
        return "check cancelled"
    return f"check interrupted: {entry.get('why') or 'it was stopped'}"


def _check_lines(entry: dict[str, Any], check_paths: list[str]) -> list[str]:
    """A review item's first lines on the check, with the end of its output unless it passed."""
    lines = []
    if entry.get("appeared"):
        lines.append(protected_words(entry["appeared"], " during the check"))
    where = "no sandbox" if entry.get("unsandboxed") else f"sandbox: {entry.get('sandbox')}"
    said = f"check: {entry.get('command')}: {entry.get('result')}"
    if entry.get("exit_code") is not None:
        said += f", exit {entry['exit_code']}"
    if entry.get("number") is not None:
        said += f", number {entry['number']:g}"
    if entry.get("why"):
        said += f" ({entry['why']})"
    lines.append(f"{said} ({where})")
    tests = entry.get("tests")
    if isinstance(tests, dict):
        runners = ", ".join(tests.get("runners") or [])
        lines.append(f"tests: {checking.count_words(tests)}" + (f" ({runners})" if runners else ""))
    base = entry.get("base")
    if isinstance(base, dict) and base.get("result"):
        lines.append(_base_words(base))
    if entry.get("fixed_paths"):
        lines.append("fixed paths changed: " + ", ".join(entry["fixed_paths"][:20]))
    if entry.get("result") != checking.PASS and str(entry.get("output") or "").strip():
        lines.append("end of its output:")
        shown = checking.tail(str(entry["output"]), checking.DETAIL_OUTPUT)
        lines += ["  " + line for line in shown.rstrip("\n").split("\n")]
    if check_paths:
        lines.append("changed by the check: " + ", ".join(check_paths[:20]))
    return lines


def _base_note(base: Any) -> str:
    """What the base run adds to a title, when it says something for sure."""
    if not isinstance(base, dict) or not base.get("result"):
        return ""
    if base["result"] == checking.PASS:
        return ", though it passed before this conversation"
    return ", as it did before this conversation" if base.get("lacked") == [] else ""


def _base_words(base: dict[str, Any]) -> str:
    """What the check did on the folder as it was before the conversation, in one line."""
    if base.get("result") == checking.PASS:
        return "before this conversation it passed, on a clean copy of the folder as it was"
    said = f"before this conversation it did not pass either: {base.get('result')}"
    if base.get("exit_code") is not None:
        said += f", exit {base['exit_code']}"
    lines = [line.strip() for line in str(base.get("output") or "").splitlines()]
    last = next((line for line in reversed(lines) if line), "")
    if last:
        said += f", ending: {checking.tail(last, 200)}"
    lacked = base.get("lacked")
    if lacked is None:
        said += "; whether the clean copy lacked files git ignores could not be told"
    elif lacked:
        total = int(base.get("lacked_total") or len(lacked))
        listed = ", ".join(lacked[:5]) + (f" and {total - 5} more" if total > 5 else "")
        said += f"; but the clean copy lacked what git ignores and this folder has: {listed}"
    return said


def _check_data(entry: dict[str, Any], setup: dict[str, Any], used: int) -> dict[str, Any]:
    """The check as a review item carries it."""
    return {
        "command": entry.get("command") or setup.get("command"),
        "result": entry.get("result"),
        "exit_code": entry.get("exit_code"),
        "timed_out": entry.get("timed_out"),
        "seconds": entry.get("seconds"),
        "number": entry.get("number"),
        "tests": entry.get("tests"),
        "at_least": setup.get("at_least"),
        "at_most": setup.get("at_most"),
        "sandbox": entry.get("sandbox"),
        "unsandboxed": bool(entry.get("unsandboxed")),
        "send_backs": used,
        "send_backs_allowed": setup.get("send_backs"),
        "output": checking.tail(str(entry.get("output") or ""), checking.ITEM_OUTPUT),
        "output_bytes": entry.get("output_bytes"),
        "cut": entry.get("cut"),
        "appeared": entry.get("appeared") or [],
        "fixed_paths": entry.get("fixed_paths") or [],
        "why": entry.get("why"),
        "base": _base_data(entry.get("base")),
    }


def _why_sent_back(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """What the last check said that sent the work back, for the review of what came of it."""
    for entry in reversed(entries):
        if entry.get("next") == checking.NEXT_SENT_BACK:
            return {key: entry.get(key) for key in ("result", "exit_code", "tests")}
    return None


def _base_data(base: Any) -> dict[str, Any] | None:
    """The base run as an item carries it."""
    if not isinstance(base, dict) or not base.get("result"):
        return None
    keys = ("result", "exit_code", "timed_out", "seconds", "number", "lacked", "lacked_total")
    return {**{key: base.get(key) for key in keys}, "output": str(base.get("output") or "")}


def _name_uncovered_edits(run: _Run, after: gitinfo.Capture) -> None:
    """Say of each edit inside the folder whether its diff covers the file. One that git
    ignores is in none, so it is listed like a command."""
    edits = [
        effect
        for effect in run.effects
        if effect["edits"] and effect["ok"] is not False and str(effect["id"]) not in run.refused
    ]
    names = list(dict.fromkeys(path for effect in edits for path in effect["edits"]))
    uncovered = set(gitinfo.left_out(after, names))
    said = set()
    for effect in edits:
        here = [path for path in effect["edits"] if path in uncovered]
        what = fx.not_in_the_diff(effect["name"], here) if here else None
        if what not in said:  # once for a file edited many times
            effect["what"] = what
            said.add(what)


def _share_a_folder(one: _Run, other: _Run) -> bool:
    """Whether two runs see each other's edits: they are in the same checkout, or in the same
    folder, or one is in a folder without git that the other's is in, which is compared whole."""
    mine, theirs = one.checkout or one.request.cwd, other.checkout or other.request.cwd
    return (
        mine == theirs
        or (one.checkout is None and mine in theirs.parents)
        or (other.checkout is None and theirs in mine.parents)
    )


def _review_title(files: int, commands: int) -> str:
    if not files and not commands:
        return "nothing changed in the folder"
    if files and commands:
        return f"{plural(files, 'changed file')} and {plural(commands, 'command')} to review"
    if files:
        return f"{plural(files, 'changed file')} to review"
    return f"no diff; {plural(commands, 'command')} to review"


def _total(files: list[gitinfo.FileChange], side: str) -> int | None:
    """Lines added or deleted across files, or None when no file has a count."""
    counts = [getattr(change, side) for change in files]
    known = [count for count in counts if count is not None]
    return sum(known) if known else None


def _file_dict(change: gitinfo.FileChange) -> dict[str, Any]:
    return {"path": change.path, "added": change.added, "deleted": change.deleted}


def _cut_note(parent: SessionView) -> str | None:
    """What an agent is told before a message that follows a run cut short, or None. Its
    own transcript says only that it was interrupted, which reads as the person's doing."""
    if parent.status == "cancelled":
        if parent.cancelled_by == BUDGET_ITEM:
            why = "Your last run was cut when its folder's budget was used up, not by the person."
        else:
            why = "The person stopped your last run before it ended."
    elif parent.status == "interrupted":
        why = "Your last run was cut because Elamness stopped, not by the person."
    elif parent.status == "failed" and failures.is_provider(parent.failure):
        why = "Your last run was cut because its provider failed, not by the person."
    else:
        return None
    return f"[Elamness: {why} {CHECK_FIRST}]"


async def _exit_code(proc: asyncio.subprocess.Process) -> int:
    """Wait for the agent itself to exit.

    `proc.wait()` is not used: on several Python versions it also waits for the
    output pipes to close, and a background process the agent left behind can hold
    those open long after the agent is gone.
    """
    while proc.returncode is None:
        await asyncio.sleep(EXIT_POLL_SECONDS)
    return proc.returncode


def _close_pipes(proc: asyncio.subprocess.Process) -> None:
    transport = getattr(proc, "_transport", None)  # asyncio offers no public way to do this
    if transport is not None:
        transport.close()


async def _drain(stream: asyncio.StreamReader | None, tail: deque[str]) -> None:
    if stream is None:
        return
    while True:
        try:
            raw = await stream.readline()
        except ValueError:
            continue
        if not raw:
            return
        text = raw.decode("utf-8", "replace").rstrip()
        if text:
            tail.append(text)


async def _feed(stream: asyncio.StreamWriter | None, text: str) -> None:
    if stream is None:
        return
    with contextlib.suppress(OSError):
        stream.write(text.encode("utf-8"))
        await stream.drain()
    with contextlib.suppress(OSError):
        stream.close()
