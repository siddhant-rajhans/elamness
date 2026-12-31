"""What one run cost, so that sums over a conversation count each run once.

After a resume Claude Code reports the whole conversation's cost so far, under the same
agent session id. The figures are from a real run with Claude Code 2.1.319: the first
run reported 0.00504115, its continuation 0.00537434, of which 0.00033319 was that run.
Every stream and log here is written by hand; the mock stands in for the agent.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from test_cli import Elam
from test_scorecard import Log

from elamness import events as ev
from elamness import render
from elamness.agents.mock import MockAdapter
from elamness.scorecard import scorecard
from elamness.state import TaskView, run_cost
from elamness.tasks import attempt_row

FIRST, TOTAL, OWN = 0.00504115, 0.00537434, 0.00033319


class WholeMock(MockAdapter):
    """The mock, reporting a resumed run's cost for the whole conversation, like Claude."""

    name = "whole"
    cost_covers_conversation = True


def row_of(state: Any) -> dict[str, Any]:
    [folder] = scorecard(state)["folders"]
    [row] = folder["agents"]
    return row


def old_log(harness: str, second: float | None, first: float | None = FIRST) -> Log:
    """A log as written before this piece: no cost_covers, no cost_run_usd."""
    log = Log()
    for session_id, parent, cost in (("ses_a", None, first), ("ses_b", "ses_a", second)):
        log.add(
            ev.SESSION_CREATED,
            session_id,
            "user",
            harness=harness,
            prompt="do it",
            cwd="/work/repo",
            model="m",
            parent_id=parent,
            root_id="ses_a",
            reason="follow_up" if parent else "start",
        )
        log.add(ev.SESSION_STARTED, session_id, "agent", model="m", harness_session_id="h-1")
        log.add(ev.SESSION_FINISHED, session_id, "agent", ok=True, cost_usd=cost)
    return log


def runs(start_daemon: Callable[..., Running], capsys: pytest.CaptureFixture[str]) -> Elam:
    return Elam(start_daemon(adapters={"mock": MockAdapter(), "whole": WholeMock()}), capsys)


def conversation(elam: Elam, repo: Path, harness: str) -> tuple[str, str, str]:
    """A first run and its continuation, with the real figures; and what the second printed."""
    elam("run", harness, "-C", str(repo), f'!finish {{"cost_usd": {FIRST}}}\nfirst')
    first = elam.json("ls")[0]["id"]
    printed = elam("continue", first, f'!finish {{"cost_usd": {TOTAL}}}\nagain')
    second = elam.json("ls")[0]["id"]
    return first, second, printed


# ---------------------------------- rule 1: a conversation's sum is its runs' sum


def test_a_conversation_costs_the_sum_of_its_runs(
    start_daemon: Callable[..., Running], capsys: pytest.CaptureFixture[str], repo: Path
) -> None:
    elam = runs(start_daemon, capsys)
    first, second, _ = conversation(elam, repo, "whole")
    found = elam.json("show", second)["session"]
    assert (found["cost_covers"], found["cost_run_usd"]) == ("conversation", pytest.approx(OWN))
    assert found["cost_usd"] == TOTAL, "cost_usd is still what the agent reported"
    assert elam.json("show", first)["session"]["cost_covers"] == "run"
    [folder] = elam.json("score", "-C", str(repo))["folders"]
    [row] = folder["agents"]
    assert row["cost_usd"] == pytest.approx(TOTAL, abs=1e-12), "not 0.01041549"
    assert row["cost_runs"] == 2


# ----------------------------------- rule 2: a log written before this piece


def test_an_older_claude_log_replays_to_the_corrected_sums() -> None:
    log = old_log("claude", TOTAL)
    first, second = log.state.sessions["ses_a"], log.state.sessions["ses_b"]
    assert (first.cost_usd, second.cost_usd) == (FIRST, TOTAL), "cost_usd reads back unchanged"
    assert (first.cost_covers, second.cost_covers) == ("run", "conversation")
    assert (first.cost_run_usd, second.cost_run_usd) == (FIRST, pytest.approx(OWN))
    assert row_of(log.state)["cost_usd"] == pytest.approx(TOTAL, abs=1e-12)


# --------------------------- rule 3: a cost that cannot be worked out is not known


@pytest.mark.parametrize(("first", "second"), [(None, TOTAL), (0.006, TOTAL), (FIRST, None)])
def test_a_run_cost_that_cannot_be_worked_out_is_not_known(
    first: float | None, second: float | None
) -> None:
    log = old_log("claude", second, first)
    assert log.state.sessions["ses_b"].cost_run_usd is None, "never negative, never zero"
    row = row_of(log.state)
    assert row["cost_runs"] == (0 if first is None else 1), "the sum says a run has no cost"
    assert row["runs"] == 2
    words = render.cost_words(row, row["runs"])
    assert words == ("-" if first is None else f"${first:.4f} (1 of 2 runs)")
    assert run_cost(-1, "run", None, None) == -1.0 and run_cost(None, "run", None, None) is None


# --------------------------- rule 4: a harness whose total covers the run alone


def test_a_harness_that_reports_each_run_is_summed_as_before(
    start_daemon: Callable[..., Running], capsys: pytest.CaptureFixture[str], repo: Path
) -> None:
    for harness in ("mock", "codex"):
        log = old_log(harness, TOTAL)
        assert log.state.sessions["ses_b"].cost_run_usd == TOTAL
        assert row_of(log.state)["cost_usd"] == pytest.approx(FIRST + TOTAL)

    elam = runs(start_daemon, capsys)
    _, second, _ = conversation(elam, repo, "mock")
    found = elam.json("show", second)["session"]
    assert (found["cost_covers"], found["cost_run_usd"]) == ("run", TOTAL)
    shown = elam("show", second)
    assert "conversation so far" not in shown, "shown as a first run is"


# ------------------------------- rule 5: every figure says what it covers


def test_every_figure_says_whether_it_is_this_run_or_the_conversation(
    start_daemon: Callable[..., Running], capsys: pytest.CaptureFixture[str], repo: Path
) -> None:
    elam = runs(start_daemon, capsys)
    first, second, printed = conversation(elam, repo, "whole")
    assert (
        "$0.0003 this run at API prices, as reported ($0.0054 for the conversation so far)"
        in printed
    )
    shown = elam("show", second)
    assert (
        "$0.005374 at API prices for the conversation so far, as reported by the agent; "
        "this run: $0.000333" in shown
    )
    listed = elam("calls", second)
    assert "for the conversation so far, as reported by the agent; this run: $0.000333" in listed
    assert "conversation so far" not in elam("show", first)

    unknown = render.reported_words(TOTAL, {"cost_covers": "conversation", "cost_run_usd": None})
    assert unknown.endswith("for the conversation so far, as reported by the agent; "
                            "this run's own cost is not known")  # fmt: skip
    line = render.event_line(
        {
            "type": ev.SESSION_FINISHED,
            "data": {"ok": True, "cost_usd": TOTAL, "cost_covers": "conversation"},
        }
    )
    assert line == (
        "finished  $0.0054 at API prices for the conversation so far, as reported "
        "(this run not known)"
    )


# ------------------------------- rule 1 again, through a task's attempt


@pytest.mark.parametrize(
    ("first", "cost", "runs", "cell"),
    [
        (FIRST, TOTAL, 2, "$0.0054"),
        (None, None, 0, "-"),
        (0.006, 0.006, 1, "$0.0060 (1 of 2 runs)"),
    ],
)
def test_a_task_attempt_costs_the_sum_of_its_runs(
    first: float | None, cost: float | None, runs: int, cell: str
) -> None:
    log = old_log("claude", TOTAL, first)  # the second run resumed the first's agent session
    task = TaskView(id="tsk_1", prompt="do it", repo="/work/repo", commit="c0ffee")
    attempt = {"number": 1, "harness": "claude", "session_id": "ses_a"}
    row = attempt_row(log.state, task, attempt)
    assert row["cost_usd"] == (None if cost is None else pytest.approx(cost, abs=1e-12))
    assert (row["cost_runs"], row["runs_counted"]) == (runs, 2)
    assert render.task_cost_words(row) == cell
    assert render.task_cells(row)[8] == cell
