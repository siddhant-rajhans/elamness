"""Trials of a skill: past tasks run again, with it and without it, to see whether it helps.

A skill is a page of instructions somebody wrote for an agent. Whether it makes the agent's work
in one person's project better is a guess until the same tasks are done both ways. The person's
own history has such tasks (pasttasks.py): what was asked, the folder as it was then, and a check
that says whether the work is right. So a trial needs no tests of its own, and no judge.

It goes in three steps. First, at no cost, each task's check is tried in a clean copy: it has to
fail on the folder as it was at the start and pass on the work that passed then, or it could not
tell a good run from a bad one. Then the person sees what the trial would take, and says yes. Then
each task runs a few times on each side, every run in a copy of its own, and odds.py says whether
the difference is one that luck alone would seldom give.

A run is an ordinary session, with the rules the past one ended with and the same check, but it
asks the person nothing and is not sent back: it passed at its first try or it did not. When the
agent's provider stops a run, that says nothing about the skill. The run is made again, by itself
once the provider is back, or when the person says so.

Everything a trial knows is in the log. After a restart it goes on from there.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import math
import os
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import (
    checking,
    failures,
    gitinfo,
    odds,
    pasttasks,
    sandbox,
    skills,
    system,
    trialreport,
    usage,
)
from . import events as ev
from .agents.base import Adapter, SkillPlaces, check_allow_rule, check_model
from .agents.env import granted_env
from .config import Paths
from .errors import Conflict, ElamError, LogNotWritten, NotFound, what_failed
from .events import Event, new_id
from .render import short
from .rules import expand
from .sessions import MAX_ALLOW_RULES, SUPERSEDED, SessionManager, TrialRun
from .state import ACTIVE_STATUSES, SessionView, State, TrialView
from .store import EventStore
from .trialreport import (
    AT_ONCE,
    CANCELLED,
    FAILED,
    FINISHED,
    IMPOSSIBLE,
    NO_ANSWER,
    PASSED,
    PAUSED,
    PREPARING,
    READY,
    RUNNING,
    SIDES,
    WITH,
    WITHOUT,
)
from .words import plural

ITEM_KIND = "trial"
# What stopped a session, when the trial did it.
OUT_OF_TIME, TRIAL_ENDED = "time", "trial"

DEFAULT_TASKS = 3
MAX_TASKS = 12
DEFAULT_TIMES = 3
# How many past tasks are looked at, to find as many as it needs whose check can tell.
MAX_TRIED = 12
# A run gets three times as long as the past one took, and never less than this.
RUN_MINUTES = 15
MAX_MINUTES = 24 * 60
SETUP_SECONDS = 1_800
# No run is started once this much of the plan is used in one of its windows: what is left is
# for the person's own work, until the window starts again or they say to go on.
PLAN_SHARE = 0.8
AGAIN_AFTER = timedelta(minutes=5)
RESET_MARGIN = timedelta(minutes=1)
# After so many times in a row that it went on by itself and no run had an answer, it asks.
MAX_GOES = 3
PROMPT_KEPT = 300
OUTPUT_KEPT = 800

# A run's copy of the folder, among the workspaces; and in a trial's own folder, its copy of the
# skill and of the tests its tasks' work came with.
COPIES = "cp"
SKILL, TESTS = "skill", "tests"

NO_TASKS = (
    "no past task in this folder can be run again: that takes one that was started with a check, "
    'for example: elam run claude --check "pytest -q" "fix the parser"'
)
PASSES_ALREADY = "its check passes before any work is done, so it cannot tell good work from none"
NEVER_SOLVED = "its check never passed then, so it is not known whether any run can pass it"
STOPPED_OFTEN = "Elamness was stopped several times while it ran"


@dataclass(frozen=True)
class Answer:
    """How a run ended, or why none was started."""

    outcome: str
    why: str | None = None
    # For one that says nothing: when to go on without asking the person, if ever, or that
    # another run may be made at once.
    until: datetime | None = None
    at_once: bool = False
    spares_plan: bool = False
    over_usd: float | None = None


async def _no_objection(_harness: str) -> None:
    """Stands in for the daemon's look at whether an agent can run at all."""


class TrialManager:
    """Makes trials and drives them. `state` must already be subscribed to `store`."""

    def __init__(
        self,
        store: EventStore,
        state: State,
        sessions: SessionManager,
        adapters: Mapping[str, Adapter],
        paths: Paths,
        *,
        max_active: int = 4,
        check_ready: Callable[[str], Awaitable[None]] = _no_objection,
        loop_of: Callable[[], asyncio.AbstractEventLoop | None] = lambda: None,
    ) -> None:
        self._store = store
        self._state = state
        self._sessions = sessions
        self._adapters = adapters
        self._paths = paths
        self._max_active = max_active
        self._check_ready = check_ready
        self._loop_of = loop_of
        # What goes on for each trial, by its id; and all that is done beside that.
        self._drivers: dict[str, asyncio.Task[None]] = {}
        self._beside: set[asyncio.Task[Any]] = set()
        # Copies being made or looked at, which no session in the log names yet.
        self._using: set[str] = set()
        # For a trial whose copies are got ready by a command: where that keeps what it fetched,
        # so that only the first copy waits for it. Gone when the trial rests.
        self._fetched: dict[str, Path] = {}
        # How many runs are being got ready, and when each one under way began, by the clock
        # of the event loop.
        self._coming = 0
        self._began: dict[str, float] = {}
        self._news = asyncio.Event()
        self._told = False
        self._closing = False
        store.subscribe(self._on_event)

    # ------------------------------------------------------------- the person

    async def candidates(self, cwd: Path | str) -> dict[str, Any]:
        """The past tasks of a folder that a trial could use, in the order it would try them,
        why its other conversations cannot be, and the skills each agent has there."""
        directory = self._sessions.check_cwd(cwd)
        folder = str((await asyncio.to_thread(self._sessions.folder_of, directory))[0])
        there = await asyncio.to_thread(self._skills, directory, Path(folder))
        shown = ("session_id", "prompt", "harness", "model", "inside", "tries", "helped", "seconds")
        rows = [
            {
                **{key: task[key] for key in shown},
                "check": task["check"]["command"],
                "solved": task["solved"] is not None,
                "created_at": task["created_at"],
            }
            for task in pasttasks.find(self._state, folder)
        ]
        others = pasttasks.others(self._state, folder)
        return {"folder": folder, "tasks": rows, "others": others, "skills": there}

    def _skills(self, directory: Path, folder: Path) -> list[dict[str, str]]:
        found = []
        for harness, adapter in self._adapters.items():
            asked = getattr(adapter, "skill_places", None)
            if callable(asked):
                looked = _looked_in(asked(), directory, folder)
                found += [
                    {"harness": harness, "name": name, "description": description}
                    for name, description in skills.listed(looked)
                ]
        return found

    async def create(
        self,
        *,
        cwd: Path | str,
        skill: str,
        sessions: Iterable[str] = (),
        tasks: int | None = None,
        times: int | None = None,
        harness: str | None = None,
        model: str | None = None,
        allow_tools: Iterable[str] = (),
        setup: str | None = None,
        minutes: float | None = None,
        go: bool = False,
    ) -> str:
        """Begin a trial of a skill, given by its folder or by the name of an installed one, on
        past tasks of the folder `cwd` is in. All that would stop it from the start is looked at
        first. Nothing is spent before the person starts it, unless they said `go` already.
        Must be called on the event loop."""
        directory = self._sessions.check_cwd(cwd)
        folder = str((await asyncio.to_thread(self._sessions.folder_of, directory))[0])
        rules = [check_allow_rule(rule) for rule in allow_tools]
        if len(rules) > MAX_ALLOW_RULES:
            raise ElamError(f"more than {MAX_ALLOW_RULES} allow rules")
        _in_bounds("tasks", tasks, 1, MAX_TASKS)
        _in_bounds("times", times, 1, odds.MAX_TIMES)
        _in_bounds("minutes", minutes, 1, MAX_MINUTES)
        if setup is not None:
            setup = str((checking.check_setup({"command": setup}) or {})["command"])
        given = list(dict.fromkeys(sessions))
        found = self._given(folder, given) if given else pasttasks.find(self._state, folder)
        if not found:
            raise ElamError(NO_TASKS)
        # The agent the person used last, unless they name one: a trial is about one agent.
        newest = max(found, key=lambda task: task["seq"])
        agent = harness or str(newest["harness"])
        chosen = check_model(model if harness or model else newest["model"])
        places = self._places(agent)
        await self._check_ready(agent)
        found = self._that_can_run(found, agent, folder, places, rules)[:MAX_TRIED]
        read = await asyncio.to_thread(_read_skill, skill, directory, Path(folder), places)
        installed = await asyncio.to_thread(_installed, read, agent, places, rules)
        trial_id = new_id("trl")
        if not installed:
            # Its own copy: what is tried is one skill from start to end, whatever happens to
            # the folder it came from.
            await asyncio.to_thread(skills.place, read, self._paths.trials / trial_id / SKILL)
        self._store.append(
            ev.TRIAL_CREATED,
            actor="user",
            data={
                "trial_id": trial_id,
                "folder": folder,
                "skill": read.to_dict(),
                "installed": installed,
                "harness": agent,
                "model": chosen,
                # The whole of what was asked is in the log with the task's own session.
                "tasks": [
                    {"number": n, **task, "prompt": short(task["prompt"], PROMPT_KEPT)}
                    for n, task in enumerate(found, 1)
                ],
                "wanted": min(len(given) or tasks or DEFAULT_TASKS, len(found)),
                "times": times,
                "allow_tools": rules,
                "setup": setup,
                "minutes": minutes,
                "go": go,
            },
        )
        self._drive(self._state.trials[trial_id])
        return trial_id

    def start(self, trial_id: str) -> None:
        """The person's yes: to a trial that is ready, or to going on with one that waits."""
        trial = self._open(trial_id)
        if trial.status == PREPARING:
            raise Conflict(f"{trial.id} is still being prepared: what it takes is not known yet")
        if trial.status == RUNNING:
            raise Conflict(f"{trial.id} is already running")
        self._close_items(trial, "approve", "user")
        self._store.append(ev.TRIAL_STARTED, actor="user", data={"trial_id": trial.id})
        self._drive(trial)

    def cancel(self, trial_id: str) -> None:
        """End a trial where it is. What its runs did stays to be seen, but there is no verdict:
        one that is read whenever the person likes would find a difference in luck soon enough."""
        trial = self._open(trial_id)
        self._close_items(trial, "dismiss", "user")
        self._end(trial, CANCELLED, actor="user")

    def resolve(self, item_id: str, decision: str, note: str | None = None) -> str | None:
        """What the person said to a trial's item in the inbox. Returns the trial when it goes
        on by that; an item that only says how one ended is closed, whatever is said to it."""
        item = self._state.inbox.get(item_id)
        if item is None or item.kind != ITEM_KIND:
            raise NotFound(f"no such trial item: {item_id}")
        if item.status != "open":
            raise Conflict("that item is already resolved")
        if decision not in ("approve", "dismiss", "deny"):
            raise ElamError("a trial's item takes approve, to go on with it, or dismiss")
        trial = self._state.trials.get(str(item.data.get("trial_id")))
        if trial is None or trial.status not in (READY, PAUSED):
            self._close_item(item.id, decision, "user", note)
        elif decision == "approve":
            self.start(trial.id)
            return trial.id
        else:
            self.cancel(trial.id)
        return None

    def _open(self, trial_id: str) -> TrialView:
        trial = self._state.trials.get(trial_id)
        if trial is None:
            raise NotFound(f"no such trial: {trial_id}")
        if not trial.open:
            raise Conflict(f"{trial.id} has already ended: it is {trial.status}")
        return trial

    def _given(self, folder: str, ids: list[str]) -> list[dict[str, Any]]:
        """The tasks the person named, each by any session of its conversation."""
        if len(ids) > MAX_TASKS:
            raise ElamError(f"a trial takes {MAX_TASKS} tasks at most")
        found: dict[str, dict[str, Any]] = {}
        for session_id in ids:
            session = self._state.sessions.get(session_id)
            root = self._state.sessions.get(session.root_id) if session else None
            if root is None:
                raise NotFound(f"no such session: {session_id}")
            if pasttasks.folder_of(self._state, root) != folder:
                raise ElamError(f"{root.id} was not in {folder}: a trial is about one folder")
            try:
                found[root.id] = pasttasks.describe(self._state, root)
            except ElamError as exc:
                raise ElamError(f"{root.id} cannot be run again: {exc}") from None
        return list(found.values())

    def _places(self, harness: str) -> SkillPlaces:
        adapter = self._adapters.get(harness)
        if adapter is None:
            known = ", ".join(sorted(self._adapters))
            raise ElamError(f"unknown harness: {harness} (available: {known})")
        asked = getattr(adapter, "skill_places", None)
        if not callable(asked):
            raise ElamError(f"no skill can be tried with {harness} yet")
        return asked()

    def _that_can_run(
        self,
        found: list[dict[str, Any]],
        harness: str,
        folder: str,
        places: SkillPlaces,
        more: list[str],
    ) -> list[dict[str, Any]]:
        """The tasks on which this agent may do any work at all."""
        if places.needs_git and all(task["plain"] for task in found):
            raise ElamError(f"{harness} runs in git repositories only, and {folder} is in none")
        saved = self._state.saved_rules(folder, harness)
        from_start = self._adapters[harness].workspace_rules(self._paths.workspaces)
        able = [
            task
            for task in found
            if not (places.needs_git and task["plain"])
            and (more or saved or from_start or _own_rules(task, harness))
        ]
        if not able:
            hint = "--allow workspace-write" if harness == "codex" else 'a rule: --allow "RULE"'
            raise ElamError(
                f"{harness} may change nothing in a copy of the folder, so no run could do the "
                f"work: give both sides {hint}"
            )
        return able

    # ------------------------------------------------------------ the driver

    def look(self, now: datetime | None = None) -> None:
        """Go on with every trial that needs nobody for it: one that an earlier daemon left, and
        one that waited and may try again. Called every now and then."""
        moment = now or datetime.now(UTC)
        for trial in list(self._state.trials.values()):
            if self._closing or trial.id in self._drivers:
                continue
            due = trial.status == PAUSED and trial.until and moment >= _moment(trial.until)
            if trial.status == RUNNING and trial.goes >= MAX_GOES:
                self._pause(trial, Answer(NO_ANSWER, STOPPED_OFTEN))
            elif trial.status == RUNNING or due:
                self._store.append(ev.TRIAL_STARTED, data={"trial_id": trial.id})
                self._close_items(trial, SUPERSEDED, "system")
                self._drive(trial)
            elif trial.status == PREPARING:
                self._drive(trial)

    def _drive(self, trial: TrialView) -> None:
        if trial.id in self._drivers or self._closing:
            return
        task = asyncio.get_running_loop().create_task(self._go(trial), name=f"trial-{trial.id}")
        self._drivers[trial.id] = task
        task.add_done_callback(lambda _task: self._drivers.pop(trial.id, None))

    async def _go(self, trial: TrialView) -> None:
        """Take a trial as far as it goes without the person."""
        try:
            if trial.status == PREPARING:
                await self._prepare(trial)
            if trial.status == RUNNING:
                await self._make_runs(trial)
        except LogNotWritten:
            pass  # what is not in the log has not happened: look() goes on from there
        except Exception as exc:  # noqa: BLE001 - a trial must never end without a word
            with contextlib.suppress(LogNotWritten):
                if trial.status == PREPARING:
                    self._end(trial, IMPOSSIBLE, what_failed(exc))
                elif trial.open:
                    self._pause(trial, Answer(NO_ANSWER, what_failed(exc)))
        finally:
            fetched = self._fetched.pop(trial.id, None)
            if fetched is not None:
                await self._to_its_end(sandbox.remove_scratch, [fetched])

    def _on_event(self, _event: Event) -> None:
        """Something happened: wake the drivers, once for all that happens in one go. Safe from
        any thread, and it never raises: it runs inside another event's append."""
        if self._told or not self._drivers:
            return
        self._told = True
        try:
            (self._loop_of() or asyncio.get_running_loop()).call_soon_threadsafe(self._wake)
        except RuntimeError:  # there is no loop, or it is closing
            self._told = False

    def _wake(self) -> None:
        self._told = False
        news, self._news = self._news, asyncio.Event()
        news.set()

    async def _next(self, seconds: float | None = None) -> None:
        """Wait until something happened, or for so long. Not with asyncio.wait_for: that of
        Python 3.11 loses a cancel that comes just as what it waits for is there."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                await self._news.wait()

    def _later(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """Do it beside everything else, keeping hold of it until it is done."""
        task = asyncio.get_running_loop().create_task(work)
        self._beside.add(task)
        task.add_done_callback(self._beside.discard)
        return task

    async def _to_its_end(self, work: Callable[..., Any], *args: Any) -> Any:
        """Do it in a thread, and be here until it is done even when this is called off. A
        thread cannot be stopped: what it still writes would come after its folder was deleted,
        and a deletion nobody waits for could be going on when that is taken to be over."""
        task = self._later(asyncio.to_thread(work, *args))
        called_off: asyncio.CancelledError | None = None
        while not task.done():
            try:
                await asyncio.wait([task])
            except asyncio.CancelledError as exc:  # and it may come again
                called_off = exc
        if called_off is None:
            return task.result()
        if not task.cancelled():
            task.exception()  # nobody asks for it any more
        raise called_off

    # ------------------------------------------------------------- preparing

    async def _prepare(self, trial: TrialView) -> None:
        for task in trial.tasks:
            if len(trial.fitting()) >= trial.wanted:
                break
            if task["fits"] is None:
                tried = await self._try(trial, task)
                data = {"trial_id": trial.id, "task": task["number"], **tried}
                self._store.append(ev.TRIAL_TASK_TRIED, data=data)
        fits = len(trial.fitting())
        if not fits:
            why = str(trial.tasks[0]["why"])
            if len(trial.tasks) > 1:
                why = f"none of the {len(trial.tasks)} past tasks looked at can be used"
            self._end(trial, IMPOSSIBLE, why)
            return
        asked, needed = trial.times, odds.times_needed(fits)
        times = max(asked or DEFAULT_TIMES, needed)
        more = (
            f"With {plural(fits, 'task')}, fewer than {needed} runs on each side of each could "
            "show nothing."
        )
        # A yes said before holds, but not for more runs than were asked for.
        go = trial.go and times <= (asked or times)
        item_id = None if go else new_id("inb")
        self._store.append(
            ev.TRIAL_PREPARED,
            data={
                "trial_id": trial.id,
                "times": times,
                "why": more if times > (asked or times) else None,
                "item_id": item_id,
            },
        )
        if item_id is not None:
            self._open_item(trial, item_id)
        else:
            self._store.append(ev.TRIAL_STARTED, actor="user", data={"trial_id": trial.id})

    async def _try(self, trial: TrialView, task: dict[str, Any]) -> dict[str, Any]:
        """Whether a task's check can tell good work from none, found out in copies like those
        its runs get, and before anything is spent."""
        found: dict[str, Any] = {"fits": False, "why": None, "before": None, "after": None}
        try:
            granted_env(task["env_names"])
            found["before"] = await self._check_on(trial, task, task["tree"])
            if found["before"]["result"] == checking.PASS and task["solved"]:
                # With the tests that its work came with, the same check may tell.
                kept = self._tests_of(trial, task)
                async with self._sessions.gate.using():
                    tests = await self._to_its_end(
                        pasttasks.save_tests, task, self._paths.objects, kept
                    )
                if tests:
                    found["tests"] = tests
                    found["before"] = await self._check_on(trial, task, task["tree"], tests)
            if found["before"]["result"] == checking.PASS:
                return {**found, "why": PASSES_ALREADY}
            if not task["solved"]:
                return {**found, "fits": True, "why": NEVER_SOLVED}
            found["after"] = await self._check_on(trial, task, task["solved"])
            if found["after"]["result"] != checking.PASS:
                return {**found, "why": _fails_there(found["after"])}
            named = short(", ".join(found.get("tests") or ()), 120)
            why = f"checked with {named} from the work that passed" if named else None
            return {**found, "fits": True, "why": why}
        except LogNotWritten:
            raise
        except (ElamError, OSError) as exc:
            return {**found, "why": str(exc)}

    def _tests_of(self, trial: TrialView, task: Mapping[str, Any]) -> Path:
        return self._paths.trials / trial.id / TESTS / str(task["number"])

    async def _check_on(
        self, trial: TrialView, task: dict[str, Any], tree: str, tests: Iterable[str] = ()
    ) -> dict[str, Any]:
        """A task's check in a fresh copy of the folder as it was at `tree`."""
        setup, began = task["check"], time.monotonic()
        async with self._a_place() as place:
            copy = await self._copy(trial, task, tree, place)
            ready = time.monotonic() - began
            if tests:
                kept = self._tests_of(trial, task)
                await self._to_its_end(pasttasks.put_tests, kept, tests, copy.top)
            async with self._sessions.check_place(of_a_trial=True):
                there = sandbox.protected_present(copy.cwd)
                result = await self._sessions.run_command(setup, copy.cwd)
                appeared = sandbox.appeared(copy.cwd, there)
            outcome, number = checking.classify(
                setup, result.exit_code, result.timed_out, result.output, appeared
            )
            lacked = None
            if outcome != checking.PASS and not task["plain"]:
                lacked = await asyncio.to_thread(gitinfo.lacked, Path(trial.folder), copy.top)
        return {
            "result": outcome,
            "exit_code": result.exit_code,
            "seconds": result.seconds,
            "ready_seconds": round(ready, 3),
            "number": number,
            "lacked": (lacked or [])[:5],
            "said": None if outcome == checking.PASS else _what_it_said(result.output),
            "output": checking.tail(result.output, OUTPUT_KEPT),
        }

    @contextlib.asynccontextmanager
    async def _a_place(self) -> AsyncIterator[Path]:
        """A folder for one copy, gone with all in it afterwards unless a run has it by then."""
        place = self._paths.workspaces / new_id(COPIES)
        self._using.add(place.name)
        try:
            yield place
        finally:
            try:
                if place.name not in self._places_of_runs():
                    await self._to_its_end(system.remove_tree, place)
            finally:
                self._using.discard(place.name)

    async def _copy(
        self, trial: TrialView, task: dict[str, Any], tree: str, place: Path
    ) -> pasttasks.Copy:
        """The folder as it was at `tree`, without the skill, and made ready to work in."""
        objects, name = self._paths.objects, str(trial.skill["name"])
        where = self._places(trial.harness).project

        def write() -> pasttasks.Copy:
            copy = pasttasks.make(task, tree, objects, place)
            pasttasks.take_out(copy, task, tree, objects, name, where)
            return copy

        async with self._sessions.gate.using():
            copy: pasttasks.Copy = await self._to_its_end(write)
        if trial.setup:
            asked = {"command": trial.setup, "timeout": SETUP_SECONDS, "network": True}
            if trial.id not in self._fetched:
                self._fetched[trial.id] = sandbox.make_scratch()
            done = await self._sessions.run_command(asked, copy.cwd, self._fetched[trial.id])
            if done.exit_code != 0:
                said = short(checking.tail(done.output, OUTPUT_KEPT), 300)
                raise ElamError(f"`{trial.setup}` failed in a fresh copy: {said or 'no message'}")
        return copy

    # ---------------------------------------------------------------- running

    async def _make_runs(self, trial: TrialView) -> None:
        """Make every run that is left, and count each as it ends. When one could not be made or
        says nothing, no more are started, and those under way still end and count."""
        trouble: Answer | None = None
        coming: asyncio.Task[Answer | None] | None = None
        called_off = False
        try:
            while trial.status == RUNNING:
                if coming is not None and coming.done():
                    if not coming.cancelled():
                        trouble = _worse(trouble, coming.result())
                    coming = None
                trouble = _worse(trouble, self._count(trial))
                if trial.status != RUNNING:
                    return
                if trouble is not None and coming is not None and not called_off:
                    coming.cancel()  # once: again would cut short what it does before it ends
                    called_off = True
                going = [run for run in trial.runs if run["outcome"] is None]
                left = [] if trouble else self._left(trial)
                if left and coming is None and self._room():
                    self._coming += 1
                    coming = self._later(self._make(trial, *left[0]))
                    coming.add_done_callback(self._came)
                elif not left and not going and coming is None:
                    self._pause(trial, trouble) if trouble else self._finish(trial)
                    return
                await self._next(self._time_left(trial, going))
        finally:
            if coming is not None:
                if not called_off:
                    coming.cancel()
                await asyncio.wait([coming])  # it may still be ending its command

    def _came(self, _task: asyncio.Task[Any]) -> None:
        self._coming -= 1
        self._wake()

    def _left(self, trial: TrialView) -> list[tuple[dict[str, Any], int, str]]:
        """The runs still to be made, in order: every task once on both sides, then again. The
        side that goes first alternates, so that neither has the better hour. None are left once
        the rest could not make a difference that counts."""
        if odds.decided(trialreport.tallies(trial), trial.times):
            return []
        made = {
            (run["task"], run["number"], run["side"])
            for run in trial.runs
            if run["outcome"] != NO_ANSWER
        }
        return [
            (task, number, side)
            for number in range(1, trial.times + 1)
            for place, task in enumerate(trial.fitting())
            for side in (SIDES if (number + place) % 2 else SIDES[::-1])
            if (task["number"], number, side) not in made
        ]

    def _room(self, itself: int = 0) -> bool:
        """Whether one more run may start now, beside those being got ready. One of those asks
        with `itself` as 1. A run is at work until its check is done: else a slow check would let
        the agents run on ahead, each with a copy on disk, and past the point where the trial
        could have ended. One place for a session is always left for the person."""
        coming, sessions = self._coming - itself, self._state.sessions
        ours = coming + sum(
            run["outcome"] is None and answer_of(self._state, sessions[run["session_id"]]) is None
            for trial in self._state.trials.values()
            for run in trial.runs
        )
        taken = len(self._state.active_sessions()) + coming
        return ours < AT_ONCE and (taken + 1 < self._max_active or not taken)

    def _too_dear(self, trial: TrialView) -> Answer | None:
        """Its runs cost far more than the person was told when they said yes."""
        found = trialreport.too_dear(self._state, trial)
        return Answer(NO_ANSWER, found[1], over_usd=found[0]) if found else None

    async def _used_up(self, trial: TrialView) -> Answer | None:
        """Most of the person's plan is used, and what is left is theirs."""
        if trial.all_plan:
            return None
        now = datetime.now(UTC)
        for reading in await asyncio.to_thread(usage.readings, dict(self._state.limits)):
            for window in reading["windows"] if reading["harness"] == trial.harness else ():
                resets = window.get("resets_at")
                until = _moment(resets) if resets else now
                if window["used"] >= PLAN_SHARE and until > now:
                    why = trialreport.plan_used(trial.harness, window)
                    return Answer(NO_ANSWER, why, until + RESET_MARGIN, spares_plan=True)
        return None

    async def _make(
        self, trial: TrialView, task: dict[str, Any], number: int, side: str
    ) -> Answer | None:
        """Start one run in a copy of its own. Returns why it could not be, if it could not."""
        name, places = str(trial.skill["name"]), self._places(trial.harness)
        source = self._paths.trials / trial.id / SKILL / name
        tests, kept = task.get("tests"), self._tests_of(trial, task)
        try:
            if held := self._too_dear(trial) or await self._used_up(trial):
                return held
            if trial.installed:
                await asyncio.to_thread(_still_installed, trial, places)
            await asyncio.to_thread(sandbox.detect)  # found once, and the start asks for it
            async with self._a_place() as place:
                copy = await self._copy(trial, task, task["tree"], place)
                if side == WITH and not trial.installed:
                    await self._to_its_end(pasttasks.give, copy, task, source, places)
                put = functools.partial(pasttasks.put_tests, kept, tests or (), copy.top)
                while not self._room(itself=1):
                    await self._next()
                if trial.status != RUNNING:  # it was ended while this copy was made
                    return None
                if held := self._too_dear(trial):  # by what has run meanwhile
                    return held
                own = [expand(r, copy.top.resolve()) for r in _own_rules(task, trial.harness)]
                session_id = self._sessions.start(
                    harness=trial.harness,
                    prompt=self._state.sessions[task["session_id"]].request,
                    cwd=copy.cwd,
                    model=trial.model,
                    allow_tools=[*own, *trial.allow_tools],
                    env_names=task["env_names"],
                    check=task["check"],
                    independent=True,
                    trial=TrialRun(
                        trial.id,
                        task["number"],
                        side,
                        number,
                        Path(trial.folder),
                        beside=copy.beside if places.beside else None,
                        skills_off=(name,) if trial.installed and side == WITHOUT else (),
                        before_check=put if tests else None,
                    ),
                )
                self._began[session_id] = asyncio.get_running_loop().time()
        except LogNotWritten:
            raise
        except (ElamError, OSError) as exc:
            return Answer(NO_ANSWER, str(exc))
        return None

    def _count(self, trial: TrialView) -> Answer | None:
        """Write down how each run that has ended went. Returns why no more are to be started."""
        trouble: Answer | None = None
        for run in trial.runs:
            if run["outcome"] is not None:
                continue
            session = self._state.sessions[run["session_id"]]
            if wrong := _on_the_wrong_side(trial, run, session):
                self._end(trial, IMPOSSIBLE, wrong)
                return None
            if session.status in ACTIVE_STATUSES and self._time_left(trial, [run]) == 0:
                with contextlib.suppress(Conflict):  # it ended by itself meanwhile
                    self._sessions.cancel(session.id, by=OUT_OF_TIME)
            answer = answer_of(self._state, session)
            if answer is None:
                continue
            opened = self._opened(trial, session.id)
            self._store.append(
                ev.TRIAL_RUN_COUNTED,
                session_id=session.id,
                data={
                    "trial_id": trial.id,
                    **{key: run[key] for key in ("task", "side", "number")},
                    "outcome": answer.outcome,
                    "why": answer.why,
                    "opened": opened,
                },
            )
            self._began.pop(session.id, None)
            self._later(self._strip(session))
            if answer.outcome == NO_ANSWER and not answer.at_once:
                trouble = _worse(trouble, answer)
        return trouble

    def _time_left(self, trial: TrialView, going: list[dict[str, Any]]) -> float | None:
        """How many seconds until the first of these runs is out of time. Once an agent has
        ended, its check has the time that the check gives itself."""
        now, ends = asyncio.get_running_loop().time(), []
        for run in going:
            began = self._began.get(run["session_id"])
            took = float((trial.task(int(run["task"])) or {}).get("seconds") or 0)
            limit = trial.minutes * 60 if trial.minutes else max(RUN_MINUTES * 60, 3 * took)
            if began is not None and not self._state.sessions[run["session_id"]].finished_at:
                ends.append(began + limit)
        return max(min(ends) - now, 0.0) if ends else None

    def _opened(self, trial: TrialView, session_id: str) -> bool:
        """Whether the agent opened the skill in a run, by its own calls in the log."""
        kinds = (ev.SESSION_TOOL_CALL, ev.SESSION_PERMISSION_DENIED)
        found: set[Any] = set()
        after = 0
        while events := self._store.read(after=after, session_id=session_id, types=kinds):
            for event in events:
                call_id = event.data.get("tool_use_id")
                if event.type == ev.SESSION_PERMISSION_DENIED:
                    found.discard(call_id)
                elif skills.opens(str(trial.skill["name"]), event.data):
                    found.add(call_id)
            after = events[-1].seq
        return bool(found)

    # ------------------------------------------------------------- its ending

    def _pause(self, trial: TrialView, answer: Answer) -> None:
        """Wait, for the time the answer names or for the person: when it names none, or when
        going on by itself led nowhere several times."""
        if answer.over_usd is not None:  # runs that were under way have ended since
            answer = self._too_dear(trial) or answer
        until = answer.until if trial.goes < MAX_GOES else None
        item_id = new_id("inb")
        self._store.append(
            ev.TRIAL_PAUSED,
            data={
                "trial_id": trial.id,
                "why": answer.why,
                "until": _stamp(until) if until else None,
                "spares_plan": answer.spares_plan,
                "over_usd": answer.over_usd,
                "item_id": item_id,
            },
        )
        self._open_item(trial, item_id)

    def _finish(self, trial: TrialView) -> None:
        found = trialreport.tallies(trial)
        verdict = odds.compare(found)
        result = {
            "word": verdict.word,
            "chance": float(verdict.chance),
            "chance_words": odds.in_words(verdict.chance),
            "early": any(min(one.with_runs, one.without_runs) < trial.times for one in found),
        }
        self._end(trial, FINISHED, result=result)

    def _end(
        self,
        trial: TrialView,
        outcome: str,
        why: str | None = None,
        *,
        result: dict[str, Any] | None = None,
        actor: str = "system",
    ) -> None:
        item_id = None if outcome == CANCELLED else new_id("inb")
        self._store.append(
            ev.TRIAL_FINISHED,
            actor=actor,
            data={
                "trial_id": trial.id,
                "outcome": outcome,
                "why": why,
                "result": result,
                "item_id": item_id,
            },
        )
        driver = self._drivers.get(trial.id)
        if driver is not None and driver is not asyncio.current_task():
            driver.cancel()  # a check it runs, or a copy it makes, is for nothing now
        if item_id is not None:
            self._open_item(trial, item_id)
        for run in trial.runs:
            if run["outcome"] is None:
                session = self._state.sessions[run["session_id"]]
                with contextlib.suppress(ElamError):  # it ended by itself meanwhile
                    self._sessions.cancel(session.id, by=TRIAL_ENDED)
                self._later(self._strip(session))
        self._later(self._forget(trial, driver))

    async def _forget(self, trial: TrialView, driver: asyncio.Task[Any] | None) -> None:
        """Delete what was kept for a trial that is over, once nothing is at work on it."""
        if driver is not None:
            await asyncio.wait([driver])
        await asyncio.to_thread(system.remove_tree, self._paths.trials / trial.id)

    def _open_item(self, trial: TrialView, item_id: str) -> None:
        self._close_items(trial, SUPERSEDED, "system")
        title, lines = trialreport.told(self._state, trial)
        self._store.append(
            ev.INBOX_OPENED,
            data={
                "item_id": item_id,
                "kind": ITEM_KIND,
                "title": title,
                "detail": "\n".join(lines),
                "data": {
                    "trial_id": trial.id,
                    "status": trial.status,
                    "skill": trial.skill.get("name"),
                    "folder": trial.folder,
                    "word": (trial.result or {}).get("word"),
                    "until": trial.until,
                },
            },
        )

    def _close_items(self, trial: TrialView, decision: str, actor: str) -> None:
        for item in self._state.open_inbox():
            if item.kind == ITEM_KIND and item.data.get("trial_id") == trial.id:
                self._close_item(item.id, decision, actor)

    def _close_item(self, item_id: str, decision: str, actor: str, note: str | None = None) -> None:
        self._store.append(
            ev.INBOX_RESOLVED,
            actor=actor,
            data={
                "item_id": item_id,
                "decision": decision,
                "note": note,
                "continued_session_id": None,
            },
        )

    # -------------------------------------------------------- what is left over

    def _places_of_runs(self) -> dict[str, SessionView]:
        """The name of each run's place among the workspaces, with the run."""
        found = {}
        top = os.path.realpath(self._paths.workspaces)
        for session in self._state.sessions.values():
            if session.trial_id:
                below = os.path.relpath(os.path.realpath(session.cwd), top)
                found[below.split(os.sep)[0]] = session
        return found

    async def _strip(self, session: SessionView) -> None:
        """Delete the files a run worked on, once nothing of it runs any more. Its diff can still
        be read, from what Elamness froze and the small repository that is left."""
        await self._sessions.wait_for_all(session.id)
        for name, one in self._places_of_runs().items():
            if one is session:
                await asyncio.to_thread(pasttasks.strip, self._paths.workspaces / name)

    async def tidy(self) -> None:
        """Delete the copies an earlier daemon left, and what is left of a run's copy once what
        was frozen of it is deleted."""
        runs = self._places_of_runs()
        for place in list(self._paths.workspaces.glob(f"{COPIES}_*")):
            session = runs.get(place.name)
            if place.name in self._using:
                continue
            if session is None or session.copies_deleted_at:
                await asyncio.to_thread(system.remove_tree, place)
            elif answer_of(self._state, session) is not None:
                await asyncio.to_thread(pasttasks.strip, place)
        for place in list(self._paths.trials.glob("trl_*")):
            trial = self._state.trials.get(place.name)
            if trial is None or not trial.open:
                await asyncio.to_thread(system.remove_tree, place)

    def at_work(self) -> dict[str, int]:
        """How many trials are being prepared or run."""
        return {"trials": len(self._drivers)}

    def stop(self) -> None:
        """The daemon ends. What it was doing goes on after the next start."""
        self._closing = True
        for driver in self._drivers.values():
            driver.cancel()

    async def shutdown(self) -> None:
        self.stop()
        left = [task for task in [*self._drivers.values(), *self._beside] if not task.done()]
        if left:
            await asyncio.wait(left, timeout=5.0)

    # ------------------------------------------------------------------- read

    def items(self, trial_id: str) -> list[dict[str, Any]]:
        """Its items in the inbox, oldest first."""
        return [
            item.to_dict()
            for item in self._state.inbox.values()
            if item.kind == ITEM_KIND and item.data.get("trial_id") == trial_id
        ]

    def view(self, trial_id: str) -> dict[str, Any]:
        """A trial with each of its runs as it stands, and what there is to say of it."""
        trial = self._state.trials.get(trial_id)
        if trial is None:
            raise NotFound(f"no such trial: {trial_id}")
        sessions = self._state.sessions
        runs = [{**run, **trialreport.ran(sessions[run["session_id"]])} for run in trial.runs]
        return {**trial.to_dict(), "runs": runs, **trialreport.summary(self._state, trial)}

    def listed(self, *, at_work: bool = False) -> list[dict[str, Any]]:
        """Every trial, the newest first, without its tasks and runs; or only those that go on
        without anyone."""
        rows = [
            {**trial.to_dict(), **trialreport.summary(self._state, trial)}
            for trial in reversed(self._state.trials.values())
            if not at_work or trial.status in (PREPARING, RUNNING)
        ]
        return [
            {key: value for key, value in row.items() if key not in ("runs", "tasks")}
            for row in rows
        ]


# ----------------------------------------------------------------- one run


def answer_of(state: State, session: SessionView) -> Answer | None:
    """What a run says about its side, or None while it or its check is going."""
    if session.status in ACTIVE_STATUSES:
        return None
    if session.status == "cancelled":
        if session.cancelled_by == OUT_OF_TIME:
            return Answer(FAILED, "it ran out of time")
        if session.cancelled_by == "budget":
            return Answer(NO_ANSWER, "the folder's budget is used up")
        return Answer(NO_ANSWER, "one of its runs was stopped by hand")
    if session.status == "interrupted":
        return Answer(NO_ANSWER, "Elamness stopped while it ran", at_once=True)
    if session.status == "failed":
        said = short(session.error or "", 200)
        if failures.is_provider(session.failure):
            words = f"{session.harness}: {failures.label(session.failure)}"
            return Answer(NO_ANSWER, words, _again(session.failure or {}))
        if session.compared is None:  # it did not come as far as an end of its own
            return Answer(NO_ANSWER, said or f"{session.harness} could not run")
        return Answer(FAILED, said or "the agent gave up")
    checks = [
        entry
        for entry in state.checks.get(session.root_id, [])
        if entry.get("session_id") == session.id
    ]
    result = checks[-1].get("result") if checks else None
    if result is None:
        return None
    if result == checking.PASS:
        return Answer(PASSED)
    if result == checking.INTERRUPTED:
        return Answer(NO_ANSWER, "Elamness stopped while its check ran", at_once=True)
    if result == checking.CANCELLED:
        return Answer(NO_ANSWER, "the check of one of its runs was stopped by hand")
    if result == checking.ERROR:
        return Answer(NO_ANSWER, f"a check could not run: {checks[-1].get('why') or 'no reason'}")
    return Answer(FAILED, CHECK_SAID.get(str(result)))  # with no more said, it just failed


CHECK_SAID = {
    checking.TIMEOUT: "its check ran out of time",
    checking.EMPTY: "its check ran no test that passed",
    checking.NO_NUMBER: "its check printed no number",
    checking.FIXED_CHANGED: "it changed paths that had to stay as they were",
    checking.TAMPERED: "a protected path appeared during its check",
}


def _again(failure: Mapping[str, Any]) -> datetime | None:
    """When a run that its provider stopped may be made again without asking, if ever."""
    now = datetime.now(UTC)
    if failure.get("class") == failures.LIMIT and failure.get("resets_at"):
        return max(_moment(str(failure["resets_at"])), now) + RESET_MARGIN
    return now + AGAIN_AFTER if failure.get("class") == failures.UNAVAILABLE else None


def _worse(one: Answer | None, other: Answer | None) -> Answer | None:
    """Of two reasons to wait, the one that takes longer: for the person, or until later."""
    if one is None or other is None:
        return one or other
    if one.until is None or other.until is None:
        return one if one.until is None else other
    return one if one.until >= other.until else other


def _on_the_wrong_side(
    trial: TrialView, run: Mapping[str, Any], session: SessionView
) -> str | None:
    """Why a run is not what its side says, by the list of skills its agent gave at its start.
    An agent that gives none is taken at its settings' word."""
    if session.skills is None:
        return None
    name = str(trial.skill["name"])
    # One that a plugin or a folder brings has that one's name in front.
    has = [one for one in session.skills if one.rsplit(":", 1)[-1] == name]
    if run["side"] == WITH and not has:
        return f"{session.harness} did not find the skill in a run that was given it"
    if run["side"] == WITHOUT and has:
        return (
            f"a run without the skill had one of that name all the same ({has[0]}), from a "
            "plugin perhaps: switch it off while the trial runs"
        )
    return None


def _own_rules(task: Mapping[str, Any], harness: str) -> list[str]:
    """What the past run was allowed by its end. Another agent's were in that one's words."""
    return list(task["allow_tools"]) if task["harness"] == harness else []


def _fails_there(after: Mapping[str, Any]) -> str:
    """Why a task cannot be used whose check fails on the very work that passed."""
    why = "its check fails in a clean copy even on the work that passed then"
    if after["said"]:
        why += f": {after['said']}"
    if after["lacked"]:
        why += (
            f". A copy lacks what git ignores, such as {', '.join(after['lacked'][:3])}: try "
            "again with the setup command that installs it (--setup)"
        )
    return why


# "ImportError: No module named six", "error TS2307: Cannot find module", "error[E0432]: ...".
_SAYS_WHY = re.compile(r"error(\[\w+\]| \w+)?:\s+\S", re.IGNORECASE)


def _what_it_said(output: str) -> str:
    """The line that says the most about why a command failed: the first that names an error and
    says what it is, or that speaks of one and is not a heading, or else the last."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    told = [line for line in lines if _SAYS_WHY.search(line)]
    told += [line for line in lines if "error" in line.casefold() and line != line.upper()]
    return short([*told, *lines[-1:], ""][0], 200).rstrip(".")


# ------------------------------------------------------------------ the skill

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def _read_skill(given: str, directory: Path, folder: Path, places: SkillPlaces) -> skills.Skill:
    """The skill in a folder, or the one of this name that the project or the person has. A
    folder that only happens to have the name of a skill, such as `docs`, is not meant."""
    path = directory / Path(given).expanduser()
    if _NAME.fullmatch(given) and not (path / skills.SKILL_FILE).is_file():
        looked = _looked_in(places, directory, folder)
        found = skills.installed(given, looked)
        if found is not None:
            return skills.read(found)
        if not path.is_dir():
            named = ", ".join(map(str, looked))
            raise ElamError(f"there is no skill named {given}: looked in {named}")
    return skills.read(path)


def _looked_in(places: SkillPlaces, directory: Path, folder: Path) -> list[Path]:
    """Where an agent that runs in `directory` looks for skills, the nearest first."""
    near = [directory / places.project, folder / places.project]
    return list(dict.fromkeys([*near, *places.person]))


def _installed(
    skill: skills.Skill, harness: str, places: SkillPlaces, rules: Iterable[str]
) -> bool:
    """Whether the agent has the skill in every project already. Refuses what would make one
    side of the trial something else than it says."""
    own = skills.installed(skill.name, places.person)
    if own is None:
        return False
    if not places.switches:
        raise ElamError(
            f"{harness} has a skill named {skill.name} in {own}, and cannot go without an "
            "installed one for a single run: move it away while the trial runs"
        )
    if skills.digest_of(own) != skill.digest:
        raise ElamError(
            f"another skill named {skill.name} is installed in {own}, and a run would have both: "
            "try that one, or move it away while the trial runs"
        )
    named = f"Skill({skill.name})"
    if skills.RULES_FIELD in skill.left_out and not {"Skill", named} & set(rules):
        raise ElamError(
            f"{skill.name} is installed with {skills.RULES_FIELD}, so a run that nobody watches "
            f'may not open it: allow that with --allow "{named}"'
        )
    return True


def _still_installed(trial: TrialView, places: SkillPlaces) -> None:
    own = skills.installed(str(trial.skill["name"]), places.person)
    if own is None or skills.digest_of(own) != trial.skill.get("digest"):
        raise ElamError(
            f"the installed skill {trial.skill['name']} was changed or removed since the trial "
            "began: put it back as it was, or stop this trial and begin another"
        )


# ------------------------------------------------------------------- helpers


def _in_bounds(name: str, value: Any, low: float, high: float) -> None:
    if value is None:
        return
    number = isinstance(value, int | float) and not isinstance(value, bool)
    if not number or not math.isfinite(value) or not low <= value <= high:
        raise ElamError(f"{name} must be from {low} to {high}")


def _moment(stamp: str) -> datetime:
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
