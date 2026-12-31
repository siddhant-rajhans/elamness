"""Insights: where the time and the money went, and what keeps coming back.

Read from the folded state like the scorecard, and like it nothing is stored and no event is
written. Four questions, each answered from what the log already holds:

- How long did work wait on the person, next to how long the agents worked?
- Which refused calls does the person keep approving, so they could be a saved rule?
- Which checks keep failing, and how?
- What did each agent cost, as a worker, a judge and a planner?
"""

from __future__ import annotations

import os
from datetime import datetime
from statistics import median
from typing import Any

from . import checking, failures
from .rules import stored_form
from .scorecard import (
    _within,
    agent_name,
    folder_key,
    model_names,
    parse_time,
    seconds_between,
)
from .state import SessionView, State

PERSON = "user"
# The kinds of item that hold work up until a person decides.
WAITING_KINDS = ("permission", "question", "review", "plan", "task", "failed", "landing")
TOP = 8
ERROR_KEPT = 160


def insights(
    state: State,
    folder: str | None = None,
    since: datetime | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Count the work in `folder` (every folder when None) from sessions created at or
    after `since` (all of them when None). The result is JSON-ready."""
    everyone = [
        session
        for session in state.sessions.values()
        if _within(session.created_at, since)
        and (folder is None or folder_key(state, session) == folder)
    ]
    # The runs of trials cost something, and are otherwise counted with their trial.
    sessions = [session for session in everyone if not session.trial_id]
    kept = {session.id: session for session in sessions}
    return {
        "folder": folder,
        "since": since.isoformat() if since else None,
        "waiting": _waiting(state, kept, now),
        "approvals": _approvals(state, kept),
        "refused": _refused(state, kept),
        "checks": _checks(state, kept),
        "spend": _spend(everyone, model_names(state)),
        "failures": _failures(sessions),
    }


def _waiting(state: State, kept: dict[str, SessionView], now: datetime | None) -> dict[str, Any]:
    """How long items stayed open before the person decided them, by kind, next to the time
    the agents themselves ran."""
    kinds: dict[str, list[float]] = {}
    open_items = 0
    oldest: float | None = None
    for item in state.inbox.values():
        if item.session_id not in kept or item.kind not in WAITING_KINDS:
            continue
        if item.status == "open":
            open_items += 1
            began = parse_time(item.opened_at)
            if now is not None and began is not None and now >= began:
                age = (now - began).total_seconds()
                oldest = age if oldest is None else max(oldest, age)
            continue
        if item.resolved_by != PERSON:
            continue
        took = seconds_between(item.opened_at, item.resolved_at)
        if took is not None:
            kinds.setdefault(item.kind, []).append(took)
    every = [took for waits in kinds.values() for took in waits]
    agent = [
        took
        for session in kept.values()
        if (took := seconds_between(session.created_at, session.finished_at)) is not None
    ]
    return {
        "decided": len(every),
        "seconds": round(sum(every), 3),
        "median_seconds": round(median(every), 3) if every else None,
        "longest_seconds": round(max(every), 3) if every else None,
        "kinds": [
            {
                "kind": kind,
                "decided": len(waits),
                "seconds": round(sum(waits), 3),
                "median_seconds": round(median(waits), 3),
            }
            for kind, waits in sorted(kinds.items(), key=lambda pair: -sum(pair[1]))
        ],
        "open": open_items,
        "oldest_open_seconds": round(oldest, 3) if oldest is not None else None,
        "agent_seconds": round(sum(agent), 3),
        "agent_runs": len(agent),
    }


def _approvals(state: State, kept: dict[str, SessionView]) -> list[dict[str, Any]]:
    """The rules the person allowed by approving a refused call, most often first, and
    whether each is already saved for its folder.

    A rule is counted in the form it is saved in: a path inside the run's own copy of the
    folder (a workspace's worktree, say) becomes {folder}. So one rule approved in two
    workspaces of a repository is one row, and saving it lets the next workspace use it
    instead of pointing that run back at an old worktree.
    """
    found: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in sorted(state.inbox.values(), key=lambda i: i.opened_seq):
        session = kept.get(item.session_id or "")
        if session is None or item.kind != "permission":
            continue
        if item.decision != "approve" or item.resolved_by != PERSON:
            continue
        home = folder_key(state, session)
        for asked in dict.fromkeys(
            str(d["rule"]) for d in item.data.get("denials") or [] if d.get("rule")
        ):
            rule = _stored(asked, _own_roots(state, session))
            if rule is None:
                continue
            row = found.setdefault(
                (home, session.harness, rule),
                {
                    "folder": home,
                    "harness": session.harness,
                    "rule": rule,
                    "approved": 0,
                    "saved": False,
                    "last_at": None,
                },
            )
            row["approved"] += 1
            row["last_at"] = item.resolved_at
    for (home, harness, rule), row in found.items():
        row["saved"] = rule in {saved.rule for saved in state.saved_rules(home, harness)}
    rows = sorted(found.values(), key=lambda row: (-row["approved"], row["rule"]))
    return rows[: TOP * 2]


def _own_roots(state: State, session: SessionView) -> list[str]:
    """Where a run's own copy of its folder was: the checkout git named, the workspace's
    worktree, the directory it ran in. Each as the log recorded it and with its links
    followed, since an agent names the real path (/private/tmp on a Mac, not /tmp)."""
    workspace = state.workspaces.get(session.workspace_id or "")
    found = [session.checkout, workspace.path if workspace else None, session.cwd]
    roots = [root for root in found if root]
    return list(dict.fromkeys([*roots, *(os.path.realpath(root) for root in roots)]))


def _stored(rule: str, roots: list[str]) -> str | None:
    """The rule as saving it would store it, or None for one that cannot be saved."""
    try:
        for root in roots:
            stored = stored_form(rule, root)
            if stored != rule:
                return stored
        return stored_form(rule, roots[0]) if roots else rule
    except Exception:  # noqa: BLE001 - a rule that cannot be stored is simply not offered
        return None


def _refused(state: State, kept: dict[str, SessionView]) -> list[dict[str, Any]]:
    """Refused calls by tool, with what the person then did about them."""
    tools: dict[str, dict[str, Any]] = {}
    for item in state.inbox.values():
        if item.session_id not in kept or item.kind != "permission":
            continue
        for denial in item.data.get("denials") or []:
            name = str(denial.get("tool_name") or "?")
            row = tools.setdefault(name, {"tool": name, "refused": 0, "approved": 0, "denied": 0})
            row["refused"] += 1
            if item.decision == "approve":
                row["approved"] += 1
            elif item.decision in ("deny", "dismiss"):
                row["denied"] += 1
    return sorted(tools.values(), key=lambda row: (-row["refused"], row["tool"]))[:TOP]


def _checks(state: State, kept: dict[str, SessionView]) -> list[dict[str, Any]]:
    """Each check command with how its runs ended, the ones that fail most first."""
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for root_id, entries in state.checks.items():
        root = kept.get(root_id)
        if root is None:
            continue
        home = folder_key(state, root)
        for entry in entries:
            result = entry.get("result")
            if result is None:
                continue
            command = str(entry.get("command") or (root.check or {}).get("command") or "?")
            row = found.setdefault(
                (home, command),
                {"folder": home, "command": command, "runs": 0, "passed": 0, "results": {}},
            )
            row["runs"] += 1
            if result == checking.PASS:
                row["passed"] += 1
            else:
                row["results"][result] = row["results"].get(result, 0) + 1
    rows = sorted(found.values(), key=lambda row: (-(row["runs"] - row["passed"]), -row["runs"]))
    return rows[:TOP]


def _spend(sessions: list[SessionView], names: dict[tuple[str, str], str]) -> list[dict[str, Any]]:
    """What each agent cost and how long it ran, apart for workers, judges, planners and the
    runs of trials."""
    found: dict[tuple[str, str, str], dict[str, Any]] = {}
    for session in sessions:
        _, model = agent_name(names, session.harness, session.model, session.requested_model)
        role = "trial" if session.trial_id else session.role
        row = found.setdefault(
            (role, session.harness, model),
            {
                "role": role,
                "harness": session.harness,
                "model": model or None,
                "runs": 0,
                "cost_usd": None,
                "cost_runs": 0,
                "seconds": 0.0,
                "timed_runs": 0,
            },
        )
        row["runs"] += 1
        cost = session.cost_run_usd
        if isinstance(cost, int | float) and not isinstance(cost, bool):
            row["cost_usd"] = (row["cost_usd"] or 0.0) + float(cost)
            row["cost_runs"] += 1
        took = seconds_between(session.created_at, session.finished_at)
        if took is not None:
            row["seconds"] += took
            row["timed_runs"] += 1
    rows = sorted(
        found.values(), key=lambda row: (-(row["cost_usd"] or 0.0), -row["seconds"], row["harness"])
    )
    for row in rows:
        row["seconds"] = round(row["seconds"], 3)
    return rows


def _failures(sessions: list[SessionView]) -> list[dict[str, Any]]:
    """Runs that failed or were interrupted, grouped by agent and what they said."""
    found: dict[tuple[str, str, str], dict[str, Any]] = {}
    for session in sessions:
        if session.status not in ("failed", "interrupted"):
            continue
        # What stopped it when the agent's typed fields said, so one cause is one row
        # however the provider worded it; else what the run said.
        kind = failures.label(session.failure)
        said = kind or " ".join(str(session.error or session.status).split())
        if len(said) > ERROR_KEPT:
            said = said[: ERROR_KEPT - 1] + "…"
        row = found.setdefault(
            (session.harness, session.status, said),
            {
                "harness": session.harness,
                "status": session.status,
                "error": said,
                "provider": failures.is_provider(session.failure),
                "runs": 0,
                "last_session_id": None,
            },
        )
        row["runs"] += 1
        row["last_session_id"] = session.id
    return sorted(found.values(), key=lambda row: -row["runs"])[:TOP]
