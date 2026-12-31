"""Current state, rebuilt by folding the event log.

Nothing here is stored. Restarting the daemon replays the log and arrives at
the same state, which is what makes the log the only source of truth.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import events as ev
from . import failures, planning
from .events import Event
from .repetition import Repeats
from .words import mend, mend_lines

ACTIVE_STATUSES = frozenset({"starting", "running"})
# How much of what was asked an inbox item repeats, in characters.
ABOUT_SHOWN = 300
# How many days a folder's copies are kept once nothing needs them, unless a person said.
COPIES_DAYS = 30
# How a session can be billed, when its agent program says so.
SUBSCRIPTION_BILLING = "subscription"
BILLINGS = frozenset({SUBSCRIPTION_BILLING, "api_key"})
# A session's token sums, and the session.usage field each one adds up.
TOKEN_KEYS = (
    ("input", "input_tokens"),
    ("output", "output_tokens"),
    ("cache_read", "cache_read_input_tokens"),
    ("cache_write", "cache_creation_input_tokens"),
)


COVERS_RUN = "run"
COVERS_CONVERSATION = "conversation"
# Harnesses whose logs from before `cost_covers` was written report a resumed run's cost
# for the whole conversation so far.
COVERS_CONVERSATION_BEFORE = frozenset({"claude"})
# The version from which a harness reports a resumed session's whole conversation so far.
CONVERSATION_FROM: dict[str, tuple[int, int, int]] = {"claude": (2, 1, 277)}


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _dollars(value: Any) -> float | None:
    if type(value) in (int, float) and math.isfinite(value) and value >= 0:
        return float(value)
    return None


def covers_of(harness: str, version: str | None, resumed: bool) -> str:
    """What a run's reported total covers: the run, or the conversation so far.

    Only an agent that resumed its own session can report the conversation so far. Claude
    Code does from 2.1.277 and reported the run alone before; a version that is not known
    counts as a current one.
    """
    if not resumed:
        return COVERS_RUN
    since = CONVERSATION_FROM.get(harness)
    found = re.match(r"(\d+)\.(\d+)\.(\d+)", version or "")
    if since and found and tuple(int(part) for part in found.groups()) < since:
        return COVERS_RUN
    return COVERS_CONVERSATION


def run_cost_from(
    data: dict[str, Any], covers: str, session_agent_id: str | None, parent: SessionView | None
) -> float | None:
    """What one run alone cost, from its `session.finished` data.

    The agent's own figure for the run comes first (`query_cost_usd`, from Claude Code's
    `model_usage_since_last_result`); otherwise it is worked out from the reported total.
    """
    if "query_cost_usd" in data:
        return _dollars(data.get("query_cost_usd"))
    return run_cost(data.get("cost_usd"), covers, session_agent_id, parent)


def run_cost(
    reported: Any, covers: str | None, session_agent_id: str | None, parent: SessionView | None
) -> float | None:
    """What one run alone cost, from the total its agent reported.

    A total that covers the conversation, from an agent that resumed the parent's own
    agent session, is the parent's total plus this run's. When the parent's total is not
    known, or is more than this one, this run's cost is not known: never negative or 0.
    The runner and `State` both use this, so a live run and a replayed log agree.
    """
    if not _number(reported):
        return None
    if (
        covers != COVERS_CONVERSATION
        or parent is None
        or not session_agent_id
        or parent.harness_session_id != session_agent_id
    ):
        return float(reported)
    before = parent.cost_usd
    if not _number(before) or before > reported:
        return None
    return round(float(reported) - float(before), 10)


def _text_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


@dataclass
class SessionView:
    id: str
    harness: str
    prompt: str
    cwd: str
    status: str = "starting"
    model: str | None = None
    requested_model: str | None = None
    workspace_id: str | None = None
    parent_id: str | None = None
    harness_session_id: str | None = None
    permission_mode: str | None = None
    allow_tools: list[str] = field(default_factory=list)
    created_at: str = ""
    finished_at: str | None = None
    result: str | None = None
    asks: str | None = None  # what its last message asks the person, when it ends by asking
    error: str | None = None
    cost_usd: float | None = None
    # What the agent's reported total covers: "run", or "conversation" when the agent
    # resumed its own session and reported the whole conversation so far. And what this
    # run alone cost, as reported: None when it cannot be worked out, never 0 for that.
    cost_covers: str | None = None
    cost_run_usd: float | None = None
    num_turns: int | None = None
    # The most memory its programs held together at any look; None when never measured.
    peak_memory_bytes: int | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    denials: int = 0
    changed_files: int | None = None
    changed_paths: list[str] = field(default_factory=list)
    last_seq: int = 0
    # The conversation this session belongs to: the first session's id, why this
    # session exists, and how many times the work had been sent back before it.
    role: str = "worker"
    reason: str = "start"
    root_id: str = ""
    round: int = 0
    review_item_id: str | None = None
    created_seq: int = 0
    # The checkout the folder is in, frozen before and after a run that is not `plain`.
    # None when there is none.
    checkout: str | None = None
    git_dir: str | None = None
    tree_before: str | None = None
    tree_after: str | None = None
    skipped: list[str] = field(default_factory=list)
    # True when Elamness froze the folder alone: it is in no checkout, or in one that
    # ignores it, or was in none when the conversation began.
    plain: bool = False
    # Files the run changed that the diff does not show, being too large, say.
    unshown: list[str] = field(default_factory=list)
    # Whether the folder was compared before and after the run. None until the run ended.
    compared: bool | None = None
    shared_with: list[str] = field(default_factory=list)
    # Paths that changed in the folder between the previous run of this conversation
    # and this one: someone or something else was at work there.
    drift: list[str] = field(default_factory=list)
    added: int | None = None
    deleted: int | None = None
    # Calls that may have changed something the diff does not show.
    effects: list[dict[str, Any]] = field(default_factory=list)
    # Rules the session got for being in a workspace, and variables a person passed to it.
    default_rules: list[str] = field(default_factory=list)
    # Rules saved for the session's folder that it started with, as they were given to it.
    saved_rules: list[str] = field(default_factory=list)
    env_granted: list[str] = field(default_factory=list)
    # A worker's judge, if it has one: {"harness", "model", "send_backs"}.
    judge: dict[str, Any] | None = None
    # For a judge: the worker session whose run it reads.
    judges: str | None = None
    # Who sent the work back to start this session: "user" or "judge".
    sent_back_by: str | None = None
    # The plan this session plans, checks, or was started by.
    plan_id: str | None = None
    # A worker's check, if it has one: {"command", "timeout", "send_backs", "network",
    # "unsandboxed", "fixed", "at_least", "at_most"}. Only a person's start request sets it.
    check: dict[str, Any] | None = None
    # The folder frozen again after this run's check, when a check ran and could freeze it.
    # What a check left behind is in it, so the next run's drift starts from here.
    tree_checked: str | None = None
    # The task this conversation is an attempt of, and its number there. Continuations
    # carry their first session's.
    task_id: str | None = None
    attempt: int | None = None
    # Reads and adds to no notes other runs keep: a task attempt, its continuations, a judge.
    independent: bool = False
    # The folder its saved rules and its budget belong to: the source repository of its
    # workspace, or the checkout it ran in. None in a log written before it was recorded.
    folder: str | None = None
    # While it runs: when the agent last said anything (a message, a call, a result), and the
    # calls it is waiting on, oldest first: [{"id", "name", "since"}]. Facts for a person
    # to read; nothing stops a run for being quiet.
    last_output_at: str | None = None
    open_calls: list[dict[str, Any]] = field(default_factory=list)
    # Calls the agent repeated exactly (see `repetition`): one flag per streak, with
    # "name", "input", "failed", "count", "first_at" and "latest_at".
    repeating: list[dict[str, Any]] = field(default_factory=list)
    # How the session is connected, as the agent program reported it. `billing` is
    # "subscription", "api_key" or None when not known; `billing_source` is the agent's
    # own word for it. `provider` is who served the calls, from the agent's last line.
    harness_version: str | None = None
    billing: str | None = None
    billing_source: str | None = None
    provider: str | None = None
    # The session's model calls, counted from its session.usage events; the calls
    # themselves stay in the log. `tokens` sums input, output, cache_read, cache_write.
    # `cost_estimate_usd` is Elamness's own estimate at the prices of `prices_as_of`, and
    # None with no call or when any call has no estimate: never 0 for not known.
    calls: int = 0
    calls_not_final: int = 0
    calls_unpriced: int = 0
    tokens: dict[str, int] = field(default_factory=dict)
    cost_estimate_usd: float | None = None
    prices_as_of: str | None = None
    # Why a failed run stopped, when its agent's typed fields said (failures.py): a
    # provider failure is left out of the agent's record. None for any other run.
    failure: dict[str, Any] | None = None
    # What cancelled it when that was not the person: "budget", or "time" in a trial.
    cancelled_by: str | None = None
    # When Elamness deleted its copies of the folder, and with them this run's diff.
    copies_deleted_at: str | None = None
    # The commit its checkout was at when the run began.
    head: str | None = None
    # For a run of a trial (trials.py): which trial, which run of it ({"task", "side",
    # "number"}), and the skills the agent said it had, where it says so.
    trial_id: str | None = None
    trial: dict[str, Any] | None = None
    skills: list[str] | None = None
    # The whole request, when `prompt` holds only its start. A judge reads it; it is left out
    # of `to_dict`, so a list of sessions stays short.
    asked: str | None = None

    @property
    def request(self) -> str:
        """All of what the session was asked, as far as the log has it."""
        return self.asked or self.prompt

    def to_dict(self) -> dict[str, Any]:
        found = asdict(self)
        found.pop("asked")
        return found


@dataclass
class BudgetView:
    """A spending limit for a folder's runs, in US dollars, counted from when it was set.

    It counts Elamness's own estimate of each model call that a run in the folder made
    after it was set, unless that run is on a sign-in: a plan is not charged per call.
    A call with no estimate cannot be counted, and is counted apart, in `unpriced`.
    """

    id: str
    folder: str
    usd: float
    set_seq: int
    set_at: str
    changed_at: str | None = None
    removed: bool = False
    removed_at: str | None = None
    spent_usd: float = 0.0
    calls: int = 0
    unpriced: int = 0
    sessions: list[str] = field(default_factory=list)

    @property
    def used_up(self) -> bool:
        return self.spent_usd >= self.usd

    def to_dict(self) -> dict[str, Any]:
        left = max(round(self.usd - self.spent_usd, 10), 0.0)
        return {**asdict(self), "remaining_usd": left, "used_up": self.used_up}


@dataclass
class WorkspaceView:
    id: str
    repo: str
    path: str
    branch: str
    base: str
    name: str = ""
    status: str = "active"
    created_at: str = ""
    # The ref its unsaved work was kept on when it was removed; None when it had none.
    kept: str | None = None
    removed_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RuleView:
    """An allow rule saved for a folder. `rule` is the stored form, which may hold {folder}."""

    id: str
    folder: str
    harness: str
    rule: str
    source: str = "added"
    item_id: str | None = None
    created_at: str = ""
    removed: bool = False
    removed_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class InboxItem:
    id: str
    kind: str
    title: str
    session_id: str | None = None
    detail: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    status: str = "open"
    decision: str | None = None
    opened_at: str = ""
    opened_seq: int = 0
    resolved_at: str | None = None
    resolved_by: str | None = None
    note: str | None = None
    continued_session_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PlanView:
    """A plan settled before a worker starts, folded from the plan.* events.

    `status` is "planning", "waiting" (for the person), "started", "refused" or
    "dismissed". Each point is a dict with an id, its text, the round it was raised
    in, its state (see `planning`), and what the planner and the judge said to it.
    """

    id: str
    task: str
    cwd: str
    task_cut: bool = False
    workspace_id: str | None = None
    # The worker as the person asked for it: harness, model, allow_tools, env,
    # default_rules and judge. Nothing in a plan can change it.
    worker: dict[str, Any] = field(default_factory=dict)
    planner: dict[str, Any] = field(default_factory=dict)
    judge: dict[str, Any] = field(default_factory=dict)
    send_backs: int = planning.DEFAULT_SEND_BACKS
    start: str = "auto"
    status: str = "planning"
    round: int = -1  # the round of the newest draft; -1 before the first
    text: str = ""
    text_cut: bool = False
    done_when: str = ""
    points: list[dict[str, Any]] = field(default_factory=list)
    drafts: list[dict[str, Any]] = field(default_factory=list)
    verdicts: list[dict[str, Any]] = field(default_factory=list)
    planner_session_id: str | None = None
    worker_session_id: str | None = None
    item_id: str | None = None
    asked_seq: int = 0  # where in the log the person was last asked about it
    created_at: str = ""
    created_seq: int = 0
    settled_at: str | None = None

    def point(self, number: int) -> dict[str, Any] | None:
        return next((point for point in self.points if point["id"] == number), None)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TaskView:
    """A task folded from the task.* events: one prompt given to several agents at once.

    `status` is "running" until the first `task.settled`, then "settled", and "closed"
    once a person accepted an attempt through it or cancelled it. Whether it is settled
    right now is worked out by the task manager from the attempts, not stored here.
    Each attempt is a dict with its number, harness, model, and once it started its
    session (the first of its conversation) and workspace, or the error that stopped it.
    """

    id: str
    prompt: str
    repo: str
    commit: str
    attempts: list[dict[str, Any]] = field(default_factory=list)
    # The attempts as the person asked for them: {"harness", "model"}, in order.
    wanted: list[dict[str, Any]] = field(default_factory=list)
    dirty: bool = False
    dirty_paths: int = 0
    check: dict[str, Any] | None = None
    judge: dict[str, Any] | None = None
    status: str = "running"
    item_id: str | None = None  # the newest task item
    settled_seq: int = 0
    settles: int = 0
    # The newest run of each attempt when the task last settled. A task settles again only
    # when one of them changed.
    signature: list[str | None] = field(default_factory=list)
    outcome: str | None = None  # "accepted" or "cancelled"
    chosen: int | None = None
    created_at: str = ""
    created_seq: int = 0
    closed_at: str | None = None

    def attempt(self, number: int) -> dict[str, Any] | None:
        return next((found for found in self.attempts if found.get("number") == number), None)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# The states of a trial that something still follows.
TRIAL_OPEN = frozenset({"preparing", "ready", "running", "paused"})


@dataclass
class TrialView:
    """A trial of a skill, folded from the trial.* events and the sessions that are its runs.

    `status` is "preparing" while its tasks' checks are tried out, "ready" when it waits for the
    person's yes, "running", "paused", and then how it ended: "finished", "cancelled" or
    "impossible". Each of `tasks` is a past task with what trying its check said: `fits` is None
    until then. Each of `runs` is one run: its session, which run it is, and once it ended its
    `outcome`: "passed", "failed" or "no_answer".
    """

    id: str
    folder: str
    skill: dict[str, Any] = field(default_factory=dict)
    # The agent has the skill already: a run without it has it switched off.
    installed: bool = False
    harness: str = ""
    model: str | None = None
    tasks: list[dict[str, Any]] = field(default_factory=list)
    wanted: int = 0  # how many of the tasks it needs: it looks for as many that fit
    times: int = 0  # how often each task runs on each side; before it is ready, as asked for
    allow_tools: list[str] = field(default_factory=list)
    setup: str | None = None  # the person's command that gets a fresh copy ready
    minutes: float | None = None  # how long one run may take, when the person said
    go: bool = False  # the person said yes before it was ready
    status: str = "preparing"
    why: str | None = None
    until: str | None = None  # when a pause ends by itself
    # It waits to leave the person some of their plan; and they said to go on all the same.
    spares_plan: bool = False
    all_plan: bool = False
    # What its runs had cost when it asked whether to go on, for that was far more than it had
    # said they would; and how much that was when the person last said yes to it.
    over_usd: float | None = None
    agreed_usd: float = 0.0
    runs: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    item_id: str | None = None
    created_at: str = ""
    created_seq: int = 0
    started_at: str | None = None
    # How often it went on by itself since a run last had an answer or the person said yes.
    goes: int = 0
    finished_at: str | None = None

    @property
    def open(self) -> bool:
        return self.status in TRIAL_OPEN

    def task(self, number: int) -> dict[str, Any] | None:
        return next((task for task in self.tasks if task.get("number") == number), None)

    def fitting(self) -> list[dict[str, Any]]:
        """The tasks it repeats: those whose check can tell a good run from a bad one."""
        return [task for task in self.tasks if task.get("fits")][: self.wanted]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# The states a landing can end in, and the two before it ends.
LANDING_WAITING = frozenset({"queued", "running"})
LANDED = "landed"
NOTHING = "nothing"  # the branch has all of it already
LANDING_ENDS = frozenset(
    {
        LANDED,
        NOTHING,
        "conflict",
        "check_failed",
        "target_moved",
        "blocked",
        "error",
        "interrupted",
        "cancelled",
    }
)


@dataclass
class LandingView:
    """A landing folded from the landing.* events: accepted work put onto a branch.

    `status` is "queued", "running", then how it ended (see `LANDING_ENDS`). `tree` is the
    frozen tree the person accepted, from the review item `item_id`. `commit` is the commit
    made from that tree (L) and `result` what the target was to be moved to: L itself, or a
    merge of the target's tip and L.
    """

    id: str
    root_id: str
    workspace_id: str | None = None
    status: str = "queued"
    repo: str = ""
    common_dir: str = ""
    onto: str = ""
    onto_given: bool = False
    check: bool = True
    message: str | None = None
    tree: str | None = None
    item_id: str | None = None
    task_id: str | None = None
    base: str = ""
    # The target's tip when the landing was asked for, and runs after the accept that it
    # does not carry.
    tip_asked: str | None = None
    later_runs: int = 0
    # Read when it started.
    tip: str | None = None
    parent: str | None = None
    worktree: str | None = None
    # Recorded just before the branch is moved.
    prepared: bool = False
    commit: str | None = None
    result: str | None = None
    merged: bool | None = None
    check_result: str | None = None
    check_id: str | None = None
    check_output: str = ""
    check_exit_code: int | None = None
    check_sandbox: str | None = None
    # How it ended.
    why: str | None = None
    paths: list[str] = field(default_factory=list)
    git_lines: list[str] = field(default_factory=list)
    tip_after: str | None = None
    inbox_item_id: str | None = None
    created_at: str = ""
    created_seq: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    finished_seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class State:
    def __init__(self) -> None:
        self.sessions: dict[str, SessionView] = {}
        self.workspaces: dict[str, WorkspaceView] = {}
        self.inbox: dict[str, InboxItem] = {}
        self.limits: dict[str, dict[str, Any]] = {}
        # For each conversation (keyed by its first session), the point a person last
        # accepted: the frozen tree, if there was one, and where in the log it happened.
        # A later review shows what changed, and what ran, since then.
        self.accepted: dict[str, dict[str, Any]] = {}
        # For each conversation, every verdict a judge gave on it, oldest first.
        self.verdicts: dict[str, list[dict[str, Any]]] = {}
        # Allow rules saved for a folder, removed ones included, by id.
        self.rules: dict[str, RuleView] = {}
        # Budgets set for folders, removed ones included, by id; and the live one of each
        # folder, by folder.
        self.budgets: dict[str, BudgetView] = {}
        self._live_budgets: dict[str, str] = {}
        # Plans settled before a worker starts, by id.
        self.plans: dict[str, PlanView] = {}
        # For each conversation, every check run on it, oldest first: what check.started
        # said, with what check.finished said merged in once it ends ("result" is None
        # until then).
        self.checks: dict[str, list[dict[str, Any]]] = {}
        # Tasks, by id.
        self.tasks: dict[str, TaskView] = {}
        # Trials of skills, by id.
        self.trials: dict[str, TrialView] = {}
        # Landings, by id, in the order they were asked for.
        self.landings: dict[str, LandingView] = {}
        # How many days copies are kept once nothing needs them; None is for good.
        self.copies_days: int | None = COPIES_DAYS
        # Lookups, so that a long history costs no more to read than a short one: the sessions
        # of each conversation and the judges of each session, oldest first, the inbox items
        # of each session, those still open, and the landings of each conversation.
        self._runs_of: dict[str, list[SessionView]] = {}
        self._judges_of: dict[str, list[SessionView]] = {}
        self._items_of: dict[str, list[InboxItem]] = {}
        self._open: dict[str, InboxItem] = {}
        self._landings_of: dict[str, list[LandingView]] = {}
        self._repo_at: dict[str, str] = {}  # the repository of the workspace at each path
        # The calls of each run still going, counted for repeats. Dropped when it ends.
        self._repeats: dict[str, Repeats] = {}
        self.last_seq = 0

    @classmethod
    def replay(cls, log: Iterable[Event]) -> State:
        state = cls()
        for event in log:
            state.apply(event)
        return state

    def open_inbox(self) -> list[InboxItem]:
        return list(self._open.values())

    def active_sessions(self) -> list[SessionView]:
        return [s for s in self.sessions.values() if s.status in ACTIVE_STATUSES]

    def conversation(self, root_id: str) -> list[SessionView]:
        """Every session of one conversation, oldest first."""
        return list(self._runs_of.get(root_id, ()))

    def judges_of(self, session_ids: Iterable[str]) -> list[SessionView]:
        """The judges that read any of these sessions, oldest first."""
        found = [judge for one in session_ids for judge in self._judges_of.get(one, ())]
        return sorted(found, key=lambda session: session.created_seq)

    def with_judges(self, root_id: str) -> list[SessionView]:
        """A conversation's runs, then the judges that read them."""
        runs = self.conversation(root_id)
        return [*runs, *self.judges_of(run.id for run in runs)]

    def review_base(self, root_id: str) -> str | None:
        """The frozen tree a review of a conversation starts from: the one a person last
        accepted, else the folder before the first run since then that has a copy of it."""
        accepted = self.accepted.get(root_id) or {}
        if accepted.get("tree"):
            return accepted["tree"]
        since = accepted.get("seq", 0)
        runs = (run for run in self.conversation(root_id) if run.created_seq > since)
        return next((run.tree_before for run in runs if run.tree_before), None)

    def starts_at_run(self, root_id: str, base: str | None) -> int | None:
        """The number of the run a review from `base` starts with, when it should start earlier:
        there is no copy of the folder from where a person last accepted, or from before the
        first run, or none any more."""
        accepted = self.accepted.get(root_id) or {}
        if not base or base == accepted.get("tree"):
            return None
        since = accepted.get("seq", 0)
        for number, run in enumerate(self.conversation(root_id), 1):
            if run.created_seq > since and run.tree_before == base:
                return number if number > 1 else None
        return None

    def runs_left_out(self, root_id: str, base: str | None) -> int:
        """How many runs since the last accept a review from `base` does not show."""
        since = (self.accepted.get(root_id) or {}).get("seq", 0)
        earlier = self.conversation(root_id)[: (self.starts_at_run(root_id, base) or 1) - 1]
        return sum(1 for run in earlier if run.created_seq > since)

    def reviewed_from(self, root_id: str, tree: str) -> list[str]:
        """The frozen trees from each of which on a person accepted every change up to `tree`:
        that one, then where each accepted review that leads to it starts."""
        found = [tree]
        for item in reversed(self.items_of(run.id for run in self.conversation(root_id))):
            base = item.data.get("tree_base")
            accepted = item.kind == "review" and item.decision == "approve"
            if accepted and item.data.get("tree") in found and base and base not in found:
                found.append(base)
        return found

    def items_of(self, session_ids: Iterable[str]) -> list[InboxItem]:
        """The inbox items of these sessions, open or not, oldest first."""
        found = [item for one in session_ids for item in self._items_of.get(one, ())]
        return sorted(found, key=lambda item: item.opened_seq)

    def about(self, item: InboxItem) -> dict[str, str]:
        """What an item is about, for a person who has several: `task`, the start of what the
        work was asked for in, `folder`, the project's name, and `workspace`, the name of the
        worktree it is in. Worked out when it is read, so an item opened by an older version
        has it as well. What is not known is left out."""
        session = self.sessions.get(item.session_id or "")
        if session is not None and session.judges:
            session = self.sessions.get(session.judges, session)
        root = self.sessions.get(session.root_id, session) if session is not None else None
        plan = self.plans.get(str(item.data.get("plan_id") or (root and root.plan_id) or ""))
        trial = self.trials.get(str(item.data.get("trial_id") or ""))
        task = self.tasks.get(str(item.data.get("task_id") or "")) if root is None else None
        space = self.workspaces.get(
            (root and root.workspace_id) or (plan and plan.workspace_id) or ""
        )
        asked = task.prompt if task else plan.task if plan else root.prompt if root else ""
        asked = " ".join(asked.split())
        folder = (
            (task and task.repo)
            or (space and space.repo)
            or (root and (root.folder or root.cwd))
            or (plan and plan.cwd)
            or (trial and trial.folder)
        )
        found = {
            "task": asked if len(asked) <= ABOUT_SHOWN else asked[: ABOUT_SHOWN - 3] + "...",
            "folder": Path(folder).name if folder else "",
            "workspace": (space.name or space.id) if space else "",
        }
        return {name: words for name, words in found.items() if words}

    def newest_sessions(self, count: int) -> list[SessionView]:
        """The newest COUNT sessions and every one still going, each with the rest of its
        conversation and its judges, oldest first. A trial's runs are not among them: they are
        many, and are listed with their trial."""
        everyone = self.own_sessions()
        going = [one for one in self.active_sessions() if not one.trial_id]
        roots: dict[str, None] = {}
        for session in [*everyone[-count:], *going]:
            judged = self.sessions.get(session.judges or "")
            for one in (session, judged):
                if one is not None:
                    roots[one.root_id or one.id] = None
        found: dict[str, SessionView] = {}
        for root_id in roots:
            for one in self.with_judges(root_id):
                found[one.id] = one
        return sorted(found.values(), key=lambda session: session.created_seq)

    def own_sessions(self) -> list[SessionView]:
        """Every session but the runs of trials, oldest first."""
        return [session for session in self.sessions.values() if not session.trial_id]

    def repo_at(self, path: str) -> str | None:
        """The repository of the workspace at PATH, from what the log recorded."""
        return self._repo_at.get(path)

    def live_budget(self, folder: str | None) -> BudgetView | None:
        """The budget set for exactly this folder, unless it was removed."""
        budget = self.budgets.get(self._live_budgets.get(folder or "", ""))
        return budget if budget is not None and not budget.removed else None

    def budget_counting(self, session: SessionView) -> BudgetView | None:
        """The budget this session's model calls count towards, if any."""
        if session.billing == SUBSCRIPTION_BILLING:
            return None
        return self.live_budget(session.folder)

    def saved_rules(self, folder: str, harness: str) -> list[RuleView]:
        """The live rules saved for exactly this folder and harness, oldest first."""
        return [
            rule
            for rule in self.rules.values()
            if not rule.removed and rule.folder == folder and rule.harness == harness
        ]

    def apply(self, event: Event) -> None:
        self.last_seq = max(self.last_seq, event.seq)
        data = event.data
        kind = event.type

        if kind == ev.WORKSPACE_CREATED and event.workspace_id:
            self.workspaces[event.workspace_id] = WorkspaceView(
                id=event.workspace_id,
                repo=data.get("repo", ""),
                path=data.get("path", ""),
                branch=data.get("branch", ""),
                base=data.get("base", ""),
                name=data.get("name", ""),
                created_at=event.ts,
            )
            if data.get("path") and data.get("repo"):
                self._repo_at.setdefault(data["path"], data["repo"])
            return
        if kind == ev.WORKSPACE_REMOVED and event.workspace_id in self.workspaces:
            self.workspaces[event.workspace_id].status = "removed"
            self.workspaces[event.workspace_id].removed_at = event.ts
            self.workspaces[event.workspace_id].kept = _text_or_none(data.get("kept"))
            return

        if kind in (ev.PLAN_REQUESTED, ev.PLAN_DRAFTED, ev.PLAN_VERDICT, ev.PLAN_SETTLED):
            self._apply_plan(event)
            return

        if kind in (ev.TASK_CREATED, ev.TASK_ATTEMPT_STARTED, ev.TASK_SETTLED, ev.TASK_CLOSED):
            self._apply_task(event)
            return

        if kind.startswith("trial."):
            self._apply_trial(event)
            return

        if kind in (
            ev.LANDING_REQUESTED,
            ev.LANDING_STARTED,
            ev.LANDING_PREPARED,
            ev.LANDING_FINISHED,
        ):
            self._apply_landing(event)
            return

        if kind == ev.INBOX_OPENED:
            item_id = data.get("item_id", event.id)
            item = InboxItem(
                id=item_id,
                kind=data.get("kind", "note"),
                title=mend(data.get("title", "")),
                session_id=event.session_id,
                detail=mend_lines(data.get("detail", "")),
                data=data.get("data", {}),
                opened_at=event.ts,
                opened_seq=event.seq,
            )
            self.inbox[item_id] = self._open[item_id] = item
            self._items_of.setdefault(event.session_id or "", []).append(item)
            plan = self.plans.get(str((data.get("data") or {}).get("plan_id") or ""))
            if plan is not None and data.get("kind") == "plan":
                plan.status, plan.item_id, plan.asked_seq = "waiting", item_id, event.seq
            return
        if kind == ev.INBOX_RESOLVED:
            item = self.inbox.get(data.get("item_id", ""))
            if item is not None:
                self._open.pop(item.id, None)
                item.status = "resolved"
                item.decision = data.get("decision")
                item.resolved_at = event.ts
                item.resolved_by = event.actor
                item.note = data.get("note")
                item.continued_session_id = data.get("continued_session_id")
                plan = self.plans.get(str(item.data.get("plan_id") or ""))
                if item.kind == "plan" and plan is not None and item.decision == "send_back":
                    plan.status = "planning"
                owner = self.sessions.get(item.session_id or "")
                tree = item.data.get("tree")
                if item.kind == "review" and item.decision == "approve" and owner:
                    self.accepted[owner.root_id] = {
                        "tree": tree,
                        "seq": event.seq,
                        "item_id": item.id,
                    }
            return

        if kind == ev.RULES_SAVED and data.get("rule_id"):
            self.rules[data["rule_id"]] = RuleView(
                id=data["rule_id"],
                folder=data.get("folder", ""),
                harness=data.get("harness", ""),
                rule=data.get("rule", ""),
                source=data.get("source") or "added",
                item_id=data.get("item_id"),
                created_at=event.ts,
            )
            return
        if kind == ev.RULES_REMOVED:
            saved = self.rules.get(data.get("rule_id") or "")
            if saved is not None:
                saved.removed = True
                saved.removed_at = event.ts
            return

        if kind == ev.BUDGET_SET and data.get("budget_id"):
            self._set_budget(event, data)
            return
        if kind == ev.BUDGET_REMOVED:
            budget = self.budgets.get(data.get("budget_id") or "")
            if budget is not None and not budget.removed:
                budget.removed = True
                budget.removed_at = event.ts
                if self._live_budgets.get(budget.folder) == budget.id:
                    del self._live_budgets[budget.folder]
            return

        if kind == ev.COPIES_DELETED:
            for root_id in data.get("conversations") or []:
                self._forget_copies(str(root_id), event.ts)
            return
        if kind == ev.COPIES_KEPT_FOR:
            days = data.get("days")
            if days is None or (type(days) is int and days > 0):
                self.copies_days = days
            return

        if kind == ev.HARNESS_LIMITS:
            self.limits[data.get("harness", "unknown")] = {**data, "seen_at": event.ts}
            return

        if kind == ev.SESSION_CREATED and event.session_id:
            # Logs written before conversations were recorded carry only parent_id.
            parent = self.sessions.get(data.get("parent_id") or "")
            inherited = parent.root_id if parent else event.session_id
            session = SessionView(
                id=event.session_id,
                harness=data.get("harness", ""),
                prompt=data.get("prompt", ""),
                cwd=data.get("cwd", ""),
                requested_model=data.get("model"),
                workspace_id=event.workspace_id,
                parent_id=data.get("parent_id"),
                allow_tools=list(data.get("allow_tools", [])),
                created_at=event.ts,
                last_seq=event.seq,
                role=data.get("role") or "worker",
                reason=data.get("reason") or ("follow_up" if parent else "start"),
                root_id=data.get("root_id") or inherited,
                round=int(data.get("round") or (parent.round if parent else 0)),
                review_item_id=data.get("review_item_id"),
                created_seq=event.seq,
                checkout=data.get("checkout"),
                default_rules=list(data.get("default_rules") or []),
                saved_rules=list(data.get("saved_rules") or []),
                env_granted=list(data.get("env_granted") or []),
                judge=data.get("judge") or None,
                judges=data.get("judges"),
                sent_back_by=data.get("sent_back_by"),
                plan_id=data.get("plan_id"),
                check=data.get("check") or None,
                task_id=data.get("task_id") or (parent.task_id if parent else None),
                attempt=data.get("attempt") or (parent.attempt if parent else None),
                independent=bool(data.get("independent")),
                folder=_text_or_none(data.get("folder")),
                asked=_text_or_none(data.get("asked")),
                trial_id=_text_or_none(data.get("trial_id")),
                trial=data.get("trial") or None,
            )
            self.sessions[event.session_id] = session
            self._runs_of.setdefault(session.root_id, []).append(session)
            if session.judges:
                self._judges_of.setdefault(session.judges, []).append(session)
            trial = self.trials.get(session.trial_id or "")
            if trial is not None and session.trial:
                row = {**session.trial, "session_id": session.id, "outcome": None, "why": None}
                trial.runs.append({**row, "opened": None})
            return

        session = self.sessions.get(event.session_id or "")
        if session is None:
            return
        session.last_seq = event.seq

        if kind == ev.JUDGE_VERDICT:
            entry = {**data, "seq": event.seq, "worker_session_id": session.id}
            entry["why"] = mend(entry.get("why"))
            self.verdicts.setdefault(session.root_id, []).append(entry)
        elif kind == ev.CHECK_STARTED:
            entry = {**data, "seq": event.seq, "session_id": session.id, "result": None}
            self.checks.setdefault(session.root_id, []).append(entry)
        elif kind == ev.CHECK_FINISHED:
            self._finish_check(session, data, event.seq)
        elif kind == ev.SESSION_BASELINE:
            session.checkout = data.get("checkout") or session.checkout
            session.git_dir = data.get("git_dir")
            session.head = _text_or_none(data.get("head"))
            session.tree_before = data.get("tree")
            session.plain = bool(data.get("plain"))
            session.skipped = list(data.get("skipped") or [])
            session.shared_with = list(data.get("shared_with") or [])
            session.drift = list(data.get("drift") or [])
        elif kind == ev.SESSION_STARTED:
            session.last_output_at = event.ts
            session.status = "running"
            session.harness_session_id = data.get("harness_session_id")
            session.model = data.get("model") or session.model
            session.permission_mode = data.get("permission_mode")
            session.harness_version = _text_or_none(data.get("harness_version"))
            billing = data.get("billing")
            session.billing = billing if billing in BILLINGS else None
            session.billing_source = _text_or_none(data.get("billing_source"))
            session.skills = data.get("skills") if isinstance(data.get("skills"), list) else None
        elif kind == ev.SESSION_USAGE:
            self._count_call(session, data)
            self._count_budget(session, data)
        elif kind == ev.SESSION_TOOL_CALL:
            session.last_output_at = event.ts
            self._repeats.setdefault(session.id, Repeats()).call(data)
            call_id = data.get("tool_use_id")
            if isinstance(call_id, str) and session.status in ACTIVE_STATUSES:
                session.open_calls.append(
                    {"id": call_id, "name": str(data.get("name") or "?"), "since": event.ts}
                )
        elif kind == ev.SESSION_TOOL_RESULT:
            session.last_output_at = event.ts
            call_id = data.get("tool_use_id")
            session.open_calls = [c for c in session.open_calls if c["id"] != call_id]
            repeats = self._repeats.get(session.id)
            flag = repeats.result(data, event.ts) if repeats else None
            if flag is not None and not any(f is flag for f in session.repeating):
                session.repeating.append(flag)
        elif kind == ev.SESSION_MESSAGE:
            session.last_output_at = event.ts
        elif kind == ev.SESSION_PERMISSION_DENIED:
            session.denials += 1
            session.last_output_at = event.ts
            call_id = data.get("tool_use_id")
            session.open_calls = [c for c in session.open_calls if c["id"] != call_id]
            repeats = self._repeats.get(session.id)
            if repeats:
                repeats.refused(call_id)
        elif kind == ev.SESSION_FINISHED:
            session.status = "finished" if data.get("ok") else "failed"
            session.finished_at = event.ts
            self._ended(session)
            session.result = data.get("result")
            session.asks = _text_or_none(data.get("asks"))
            session.error = data.get("error")
            session.failure = None if data.get("ok") else failures.failure_of(data.get("failure"))
            session.cost_usd = _dollars(data.get("cost_usd"))
            self._cost_of_run(session, data)
            session.provider = _text_or_none(data.get("provider"))
            session.num_turns = data.get("num_turns")
            peak = data.get("peak_memory_bytes")
            session.peak_memory_bytes = peak if type(peak) is int and peak > 0 else None
            session.usage = data.get("usage") or {}
            session.changed_files = data.get("changed_files")
            session.compared = session.changed_files is not None
            session.changed_paths = list(data.get("changed_paths") or [])
            session.tree_after = data.get("tree_after")
            session.added = data.get("added")
            session.deleted = data.get("deleted")
            session.effects = list(data.get("effects") or [])
            session.skipped = list(data.get("skipped") or session.skipped)
            session.unshown = list(data.get("unshown") or [])
            session.shared_with = list(data.get("shared_with") or session.shared_with)
        elif kind == ev.SESSION_FAILED:
            session.status = "failed"
            session.finished_at = event.ts
            self._ended(session)
            session.error = data.get("error")
        elif kind == ev.SESSION_CANCELLED:
            session.status = "cancelled"
            session.cancelled_by = _text_or_none(data.get("by"))
            session.finished_at = event.ts
            self._ended(session)
        elif kind == ev.SESSION_INTERRUPTED:
            session.status = "interrupted"
            session.finished_at = event.ts
            self._ended(session)
            session.error = data.get("error")

    def _forget_copies(self, root_id: str, when: str) -> None:
        """The frozen trees of a conversation are gone, and nothing here leads to them."""
        members = self.with_judges(root_id)
        for session in members:
            if session.tree_before or session.tree_after or session.tree_checked:
                session.tree_before = session.tree_after = session.tree_checked = None
                session.copies_deleted_at = when
        for item in self.items_of(session.id for session in members):
            if item.data.get("tree"):
                gone = {"tree": None, "tree_base": None, "copies_deleted_at": when}
                item.data = {**item.data, **gone}
        accepted = self.accepted.get(root_id)
        if accepted and accepted.get("tree"):
            landed = {one.item_id for one in self.landings_of(root_id) if one.status == LANDED}
            # The commit of landed work has exactly this tree, and is in the person's repository:
            # the next review still starts from it.
            if accepted.get("item_id") not in landed:
                accepted.update(tree=None, copies_deleted_at=when)

    def _ended(self, session: SessionView) -> None:
        """A run that ended waits on no call, and its calls are no longer counted."""
        session.open_calls = []
        self._repeats.pop(session.id, None)

    def _cost_of_run(self, session: SessionView, data: dict[str, Any]) -> None:
        """What this run alone cost. A log written before these fields is worked out here."""
        parent = self.sessions.get(session.parent_id) if session.parent_id else None
        covers = data.get("cost_covers")
        if covers not in (COVERS_RUN, COVERS_CONVERSATION):
            same = (
                parent is not None
                and bool(session.harness_session_id)
                and parent.harness_session_id == session.harness_session_id
            )
            resumed = session.harness in COVERS_CONVERSATION_BEFORE and same
            covers = covers_of(session.harness, session.harness_version, resumed)
        session.cost_covers = covers
        if "cost_run_usd" in data:
            value = data.get("cost_run_usd")
            session.cost_run_usd = float(value) if _number(value) else None
        else:
            session.cost_run_usd = run_cost_from(data, covers, session.harness_session_id, parent)

    def _set_budget(self, event: Event, data: dict[str, Any]) -> None:
        """A budget set for a folder, or a new amount for the one it has."""
        usd = data.get("usd")
        if not _number(usd):
            return
        budget = self.budgets.get(data["budget_id"])
        if budget is not None and not budget.removed:
            budget.usd = float(usd)
            budget.changed_at = event.ts
            return
        folder = str(data.get("folder") or "")
        self.budgets[data["budget_id"]] = BudgetView(
            id=data["budget_id"], folder=folder, usd=float(usd), set_seq=event.seq, set_at=event.ts
        )
        self._live_budgets[folder] = data["budget_id"]

    def _count_budget(self, session: SessionView, data: dict[str, Any]) -> None:
        """Count one model call towards its folder's budget, when it has one."""
        budget = self.budget_counting(session)
        if budget is None:
            return
        cost = data.get("cost_usd")
        if not _number(cost):
            budget.unpriced += 1
            return
        budget.spent_usd = round(budget.spent_usd + float(cost), 10)
        budget.calls += 1
        if session.id not in budget.sessions:
            budget.sessions.append(session.id)

    @staticmethod
    def _count_call(session: SessionView, data: dict[str, Any]) -> None:
        """Count one model call into its session; the call itself stays in the log."""
        session.calls += 1
        if data.get("final") is not True:
            session.calls_not_final += 1
        for name, key in TOKEN_KEYS:
            value = data.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                session.tokens[name] = session.tokens.get(name, 0) + value
        cost = data.get("cost_usd")
        priced = isinstance(cost, int | float) and not isinstance(cost, bool)
        if not priced:
            session.calls_unpriced += 1
            session.cost_estimate_usd = None
        elif session.calls_unpriced == 0:
            session.cost_estimate_usd = round((session.cost_estimate_usd or 0.0) + cost, 10)
        if isinstance(data.get("prices_as_of"), str):
            session.prices_as_of = data["prices_as_of"]

    def _finish_check(self, session: SessionView, data: dict[str, Any], seq: int) -> None:
        """Merge a check's end into its start. A second end of one check changes nothing."""
        found = self.checks.setdefault(session.root_id, [])
        entry = next(
            (
                item
                for item in reversed(found)
                if item.get("check_id") == data.get("check_id") and item["session_id"] == session.id
            ),
            None,
        )
        if entry is None:
            entry = {"seq": seq, "session_id": session.id, "result": None}
            found.append(entry)
        if entry.get("result") is not None:
            return
        entry.update({**data, "finished_seq": seq})
        if data.get("tree"):
            session.tree_checked = data["tree"]

    def running_checks(self) -> list[dict[str, Any]]:
        """Checks that started and have not ended, oldest first."""
        return [
            entry
            for found in self.checks.values()
            for entry in found
            if entry.get("result") is None
        ]

    def landings_of(self, root_id: str) -> list[LandingView]:
        """Every landing of one conversation, oldest first."""
        return list(self._landings_of.get(root_id, ()))

    def _apply_landing(self, event: Event) -> None:
        data = event.data
        landing_id = str(data.get("landing_id") or "")
        if event.type == ev.LANDING_REQUESTED and landing_id:
            found = LandingView(
                id=landing_id,
                root_id=event.session_id or str(data.get("root_id") or ""),
                workspace_id=event.workspace_id,
                repo=data.get("repo", ""),
                common_dir=data.get("common_dir", ""),
                onto=data.get("onto", ""),
                onto_given=bool(data.get("onto_given")),
                check=data.get("check") is not False,
                message=data.get("message"),
                tree=data.get("tree"),
                item_id=data.get("item_id"),
                task_id=data.get("task_id"),
                base=data.get("base", ""),
                tip_asked=data.get("tip"),
                later_runs=int(data.get("later_runs") or 0),
                created_at=event.ts,
                created_seq=event.seq,
            )
            self.landings[landing_id] = found
            self._landings_of.setdefault(found.root_id, []).append(found)
            return
        landing = self.landings.get(landing_id)
        if landing is None or landing.status in LANDING_ENDS:
            return
        if event.type == ev.LANDING_STARTED:
            landing.status = "running"
            landing.started_at = event.ts
            landing.tip = data.get("tip")
            landing.parent = data.get("parent")
            landing.worktree = data.get("worktree")
        elif event.type == ev.LANDING_PREPARED:
            landing.prepared = True
            landing.commit = data.get("commit")
            landing.result = data.get("result")
            landing.merged = data.get("merged")
            landing.check_result = data.get("check_result")
            landing.check_id = data.get("check_id")
            landing.check_output = data.get("check_output") or ""
            landing.check_exit_code = data.get("check_exit_code")
            landing.check_sandbox = data.get("check_sandbox")
        elif event.type == ev.LANDING_FINISHED:
            landing.status = data.get("outcome") or "error"
            landing.finished_at = event.ts
            landing.finished_seq = event.seq
            landing.why = mend(data.get("why"))
            landing.paths = list(data.get("paths") or [])
            landing.git_lines = list(data.get("git_lines") or [])
            landing.tip_after = data.get("tip_after")
            landing.inbox_item_id = data.get("item_id")
            for name in ("commit", "result", "merged", "check_result", "check_id", "check_sandbox"):
                if data.get(name) is not None:
                    setattr(landing, name, data[name])
            landing.check_output = data.get("check_output") or landing.check_output
            if data.get("check_exit_code") is not None:
                landing.check_exit_code = data["check_exit_code"]

    def _apply_task(self, event: Event) -> None:
        data = event.data
        task_id = event.task_id or str(data.get("task_id") or "")
        if event.type == ev.TASK_CREATED and task_id:
            self.tasks[task_id] = TaskView(
                id=task_id,
                prompt=data.get("prompt", ""),
                repo=data.get("repo", ""),
                commit=data.get("commit", ""),
                wanted=[dict(found) for found in data.get("attempts") or []],
                dirty=bool(data.get("dirty")),
                dirty_paths=int(data.get("dirty_paths") or 0),
                check=data.get("check") or None,
                judge=data.get("judge") or None,
                created_at=event.ts,
                created_seq=event.seq,
            )
            return
        task = self.tasks.get(task_id)
        if task is None:
            return
        if event.type == ev.TASK_ATTEMPT_STARTED:
            number = int(data.get("attempt") or len(task.attempts) + 1)
            if task.attempt(number) is None:
                task.attempts.append(
                    {
                        "number": number,
                        "harness": data.get("harness"),
                        "model": data.get("model"),
                        "session_id": data.get("session_id"),
                        "workspace_id": data.get("workspace_id"),
                        "error": data.get("error"),
                    }
                )
        elif event.type == ev.TASK_SETTLED:
            task.settles += 1
            task.settled_seq = event.seq
            task.item_id = data.get("item_id") or task.item_id
            task.signature = list(data.get("signature") or [])
            if task.status == "running":
                task.status = "settled"
        elif event.type == ev.TASK_CLOSED and task.status != "closed":
            task.status = "closed"
            task.outcome = data.get("outcome")
            task.chosen = data.get("attempt")
            task.closed_at = event.ts

    def _apply_trial(self, event: Event) -> None:
        data = event.data
        trial_id = str(data.get("trial_id") or "")
        if event.type == ev.TRIAL_CREATED and trial_id:
            self.trials[trial_id] = TrialView(
                id=trial_id,
                folder=data.get("folder", ""),
                skill=dict(data.get("skill") or {}),
                installed=bool(data.get("installed")),
                harness=data.get("harness", ""),
                model=_text_or_none(data.get("model")),
                tasks=[{"fits": None, "why": None, **task} for task in data.get("tasks") or []],
                wanted=int(data.get("wanted") or 0),
                times=int(data.get("times") or 0),
                allow_tools=list(data.get("allow_tools") or []),
                setup=_text_or_none(data.get("setup")),
                minutes=data.get("minutes") if _number(data.get("minutes")) else None,
                go=bool(data.get("go")),
                created_at=event.ts,
                created_seq=event.seq,
            )
            return
        trial = self.trials.get(trial_id)
        if trial is None or not trial.open:
            return
        if event.type == ev.TRIAL_TASK_TRIED:
            task = trial.task(int(data.get("task") or 0))
            if task is not None:
                said = ("fits", "why", "before", "after", "tests")
                task.update({key: data.get(key) for key in said})
        elif event.type == ev.TRIAL_PREPARED:
            trial.status, trial.times = "ready", int(data.get("times") or trial.times)
            trial.why, trial.item_id = data.get("why"), data.get("item_id")
        elif event.type == ev.TRIAL_STARTED:
            by_hand = event.actor == "user"
            trial.all_plan = trial.all_plan or (by_hand and trial.spares_plan)
            trial.status, trial.why, trial.until = "running", None, None
            trial.spares_plan = False
            if by_hand and trial.over_usd:
                trial.agreed_usd = trial.over_usd
            trial.over_usd = None
            trial.started_at = trial.started_at or event.ts
            trial.goes = 0 if by_hand else trial.goes + 1
        elif event.type == ev.TRIAL_RUN_COUNTED:
            for run in trial.runs:
                if run["session_id"] == event.session_id and run["outcome"] is None:
                    run.update({key: data.get(key) for key in ("outcome", "why", "opened")})
                    if run["outcome"] in ("passed", "failed"):
                        trial.goes = 0
        elif event.type == ev.TRIAL_PAUSED:
            trial.status, trial.why = "paused", data.get("why")
            trial.until = _text_or_none(data.get("until"))
            trial.spares_plan = bool(data.get("spares_plan"))
            trial.over_usd = data.get("over_usd")
            trial.item_id = data.get("item_id") or trial.item_id
        elif event.type == ev.TRIAL_FINISHED:
            trial.status = data.get("outcome") or "finished"
            trial.why, trial.until = data.get("why"), None
            trial.result = data.get("result")
            trial.item_id = data.get("item_id") or trial.item_id
            trial.finished_at = event.ts

    def _apply_plan(self, event: Event) -> None:
        data = event.data
        plan_id = str(data.get("plan_id") or "")
        if event.type == ev.PLAN_REQUESTED and plan_id:
            self.plans[plan_id] = PlanView(
                id=plan_id,
                task=data.get("task", ""),
                task_cut=bool(data.get("task_cut")),
                cwd=data.get("cwd", ""),
                workspace_id=data.get("workspace_id"),
                worker=dict(data.get("worker") or {}),
                planner=dict(data.get("planner") or {}),
                judge=dict(data.get("judge") or {}),
                send_backs=int(data.get("send_backs") or 0),
                start=data.get("start") or "auto",
                created_at=event.ts,
                created_seq=event.seq,
            )
            return
        plan = self.plans.get(plan_id)
        if plan is None:
            return
        if event.type == ev.PLAN_DRAFTED:
            plan.round = int(data.get("round") or 0)
            plan.text = data.get("text", "")
            plan.text_cut = bool(data.get("text_cut"))
            plan.done_when = data.get("done_when", "")
            plan.planner_session_id = data.get("session_id") or plan.planner_session_id
            plan.drafts.append({**data, "seq": event.seq})
            for said in data.get("answers") or []:
                point = plan.point(int(said.get("point") or 0))
                if point is None:
                    continue
                accepted = said.get("answer") == planning.ACCEPTED
                point["state"] = planning.ACCEPTED if accepted else planning.CONTESTED
                point["planner_answer"] = said.get("answer")
                point["planner_reason"] = said.get("reason") or ""
                point["kept"] = point["ran_out"] = False
                point["judge_reason"] = ""
        elif event.type == ev.PLAN_VERDICT:
            plan.verdicts.append({**data, "seq": event.seq, "why": mend(data.get("why"))})
            for said in data.get("answers") or []:
                point = plan.point(int(said.get("point") or 0))
                if point is None:
                    continue
                if said.get("answer") == "withdrawn":
                    point["state"] = planning.WITHDRAWN
                else:
                    point["state"], point["kept"] = planning.CONTESTED, True
                point["judge_reason"] = said.get("reason") or ""
            for raised in data.get("points") or []:
                plan.points.append(
                    {
                        "id": int(raised.get("id") or len(plan.points) + 1),
                        "text": raised.get("text", ""),
                        "round": int(data.get("round") or 0),
                        "state": planning.OPEN if raised.get("blocking") else planning.REMARK,
                        "planner_answer": None,
                        "planner_reason": "",
                        "judge_reason": "",
                        "kept": False,
                        "ran_out": False,
                    }
                )
            if data.get("next") == "ask" and data.get("verdict") != ev.VERDICT_NONE:
                for point in plan.points:
                    if point["state"] == planning.OPEN:
                        point["state"], point["ran_out"] = planning.CONTESTED, True
        elif event.type == ev.PLAN_SETTLED:
            plan.status = data.get("outcome") or plan.status
            plan.worker_session_id = data.get("session_id") or plan.worker_session_id
            plan.settled_at = event.ts
