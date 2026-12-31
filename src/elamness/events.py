"""The event model. Everything that happens is one appended event.

The screens, the inbox, cost tracking and audit are all read from this log;
nothing else is a source of truth.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field

# Workspaces
WORKSPACE_CREATED = "workspace.created"
WORKSPACE_REMOVED = "workspace.removed"

# Sessions
SESSION_CREATED = "session.created"
SESSION_BASELINE = "session.baseline"
SESSION_STARTED = "session.started"
SESSION_MESSAGE = "session.message"
SESSION_TOOL_CALL = "session.tool_call"
SESSION_TOOL_RESULT = "session.tool_result"
SESSION_PERMISSION_DENIED = "session.permission_denied"
# One model call of a session and what it used, with Elamness's own estimate of its cost.
SESSION_USAGE = "session.usage"
SESSION_FINISHED = "session.finished"
SESSION_FAILED = "session.failed"
SESSION_CANCELLED = "session.cancelled"
SESSION_INTERRUPTED = "session.interrupted"

# Inbox: things that need a person
INBOX_OPENED = "inbox.opened"
INBOX_RESOLVED = "inbox.resolved"

# Harness-level facts, such as plan limits reported by the agent itself
HARNESS_LIMITS = "harness.limits"

# A judge's verdict on a worker's run. Its session id is the worker's.
JUDGE_VERDICT = "judge.verdict"
VERDICT_PASS = "pass"
VERDICT_REVISE = "revise"
VERDICT_NONE = "none"  # no verdict that can be read; never counted as a pass

# Allow rules a person saved for a folder, so later worker runs there start with them.
RULES_SAVED = "rules.saved"
RULES_REMOVED = "rules.removed"

# A spending limit a person set for a folder's runs, in US dollars. Setting it again
# changes the amount and keeps counting from the first setting; removing it ends it.
BUDGET_SET = "budget.set"
BUDGET_REMOVED = "budget.removed"

# A plan settled by a planner and a judge before a worker starts. Their session id is
# the planner's or the judge's session, or none.
PLAN_REQUESTED = "plan.requested"
PLAN_DRAFTED = "plan.drafted"
PLAN_VERDICT = "plan.verdict"
PLAN_SETTLED = "plan.settled"
VERDICT_AGREE = "agree"

# A check: a command the person chose, run after a worker's run in its folder. Its
# session id is the worker's.
CHECK_STARTED = "check.started"
CHECK_FINISHED = "check.finished"

# A task: one prompt given to several agents at once, each in a workspace of its own, and
# the person picks one. Its task id is on each event; an attempt is an ordinary conversation.
TASK_CREATED = "task.created"
TASK_ATTEMPT_STARTED = "task.attempt_started"
TASK_SETTLED = "task.settled"
TASK_CLOSED = "task.closed"

# A person's decision on an item of an attempt that was not chosen. Never an accept and
# never a send-back.
PASSED_OVER = "passed_over"

# A trial of a skill: tasks from the past, each run again a few times with the skill and a few
# times without it (trials.py). `trial_id` is in the data of each, and on every session that is
# one of its runs.
TRIAL_CREATED = "trial.created"
TRIAL_TASK_TRIED = "trial.task_tried"
TRIAL_PREPARED = "trial.prepared"
TRIAL_STARTED = "trial.started"
TRIAL_RUN_COUNTED = "trial.run_counted"
TRIAL_PAUSED = "trial.paused"
TRIAL_FINISHED = "trial.finished"
TRIAL_TYPES = frozenset(
    {
        TRIAL_CREATED,
        TRIAL_TASK_TRIED,
        TRIAL_PREPARED,
        TRIAL_STARTED,
        TRIAL_RUN_COUNTED,
        TRIAL_PAUSED,
        TRIAL_FINISHED,
    }
)

# A landing: work a person accepted, put onto a branch of their own repository as a commit,
# because that person asked for it. Its session id is the conversation's first session, its
# workspace id the workspace the work was done in, and `landing_id` is in its data.
LANDING_REQUESTED = "landing.requested"
LANDING_STARTED = "landing.started"
LANDING_PREPARED = "landing.prepared"
LANDING_FINISHED = "landing.finished"

# The copies of folders that diffs are read from (copies.py). `copies.deleted` names the
# conversations whose copies are gone, by their first sessions; `copies.kept_for` how many
# days copies are kept once nothing needs them, None for good.
COPIES_DELETED = "copies.deleted"
COPIES_KEPT_FOR = "copies.kept_for"

ALL_TYPES = frozenset(
    {
        WORKSPACE_CREATED,
        WORKSPACE_REMOVED,
        SESSION_CREATED,
        SESSION_BASELINE,
        SESSION_STARTED,
        SESSION_MESSAGE,
        SESSION_TOOL_CALL,
        SESSION_TOOL_RESULT,
        SESSION_PERMISSION_DENIED,
        SESSION_USAGE,
        SESSION_FINISHED,
        SESSION_FAILED,
        SESSION_CANCELLED,
        SESSION_INTERRUPTED,
        INBOX_OPENED,
        INBOX_RESOLVED,
        HARNESS_LIMITS,
        JUDGE_VERDICT,
        RULES_SAVED,
        RULES_REMOVED,
        BUDGET_SET,
        BUDGET_REMOVED,
        PLAN_REQUESTED,
        PLAN_DRAFTED,
        PLAN_VERDICT,
        PLAN_SETTLED,
        CHECK_STARTED,
        CHECK_FINISHED,
        TASK_CREATED,
        TASK_ATTEMPT_STARTED,
        TASK_SETTLED,
        TASK_CLOSED,
        *TRIAL_TYPES,
        LANDING_REQUESTED,
        LANDING_STARTED,
        LANDING_PREPARED,
        LANDING_FINISHED,
        COPIES_DELETED,
        COPIES_KEPT_FOR,
    }
)

ACTORS = frozenset({"system", "agent", "user", "plugin"})

# What a session is in its conversation. A judge and a planner are read-only roles.
# A judge with `judges` set reads a worker's run; one with `plan_id` set checks a plan.
ROLES = frozenset({"worker", "judge", "planner"})

# Why a session exists. All but "start" continue an earlier session's conversation.
REASON_START = "start"
REASON_FOLLOW_UP = "follow_up"  # a person sent a follow-up
REASON_APPROVED = "approved"  # a refused call was approved
REASON_RESUMED = "resumed"  # an interrupted session was picked up again
REASON_SENT_BACK = "sent_back"  # a review sent the work back with a note
REASON_RETRIED = "retried"  # the provider stopped the run before, and it went on
REASONS = frozenset(
    {
        REASON_START,
        REASON_FOLLOW_UP,
        REASON_APPROVED,
        REASON_RESUMED,
        REASON_SENT_BACK,
        REASON_RETRIED,
    }
)


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Event(BaseModel):
    """One appended fact. `seq` is assigned by the store and gives the total order."""

    seq: int = 0
    id: str = Field(default_factory=lambda: new_id("evt"))
    ts: str = Field(default_factory=now_iso)
    type: str
    actor: str = "system"
    session_id: str | None = None
    workspace_id: str | None = None
    task_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
