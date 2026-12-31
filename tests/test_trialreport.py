"""What a trial says of itself: the same words in the inbox, the terminal and the web screen.

Hand-made trials, since only the counting and the words are asked here. How the numbers come
about is in test_trials.py.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from elamness import odds, trialreport
from elamness.state import SessionView, State, TrialView
from elamness.trialreport import FAILED, NO_ANSWER, PASSED, WITH, WITHOUT

BEGAN = datetime(2026, 12, 31, 15, 0, tzinfo=UTC)


def task(number: int, **more: Any) -> dict[str, Any]:
    return {
        "number": number,
        "prompt": f"do thing {number}",
        "fits": True,
        "why": None,
        "harness": "claude",
        "model": None,
        "cost_usd": 0.5,
        "cost_reported": True,
        "seconds": 100.0,
        "billing": "subscription",
        "check": {"command": "pytest -q"},
        "env_names": [],
        **more,
    }


def trial(tasks: list[dict[str, Any]] | None = None, **more: Any) -> TrialView:
    tasks = tasks or [task(1), task(2), task(3)]
    options: dict[str, Any] = {
        "skill": {"name": "tdd", "left_out": [], "commands": []},
        "harness": "claude",
        "wanted": len(tasks),
        "times": 3,
        "status": "ready",
        **more,
    }
    return TrialView(id="trl_1", folder="/w/repo", tasks=tasks, **options)


def ran(state: State, one: TrialView, number: int, side: str, outcomes: list[str], **said: Any):
    """Add runs of one task on one side, with what their sessions say."""
    for outcome in outcomes:
        session = SessionView(
            id=f"ses_{len(state.sessions)}",
            harness="claude",
            prompt="x",
            cwd="/w/copy",
            created_at=BEGAN.isoformat(),
            created_seq=len(state.sessions),
        )
        session.status = "finished"
        session.finished_at = (BEGAN + timedelta(seconds=said.get("seconds", 60))).isoformat()
        session.cost_run_usd = said.get("cost", 0.25)
        session.cost_estimate_usd = said.get("estimate")
        session.prices_as_of = said.get("prices_as_of")
        session.denials = said.get("denials", 0)
        state.sessions[session.id] = session
        one.runs.append(
            {
                "task": number,
                "side": side,
                "number": 1,
                "session_id": session.id,
                "outcome": outcome,
                "why": None,
                "opened": said.get("opened", side == WITH),
            }
        )


def finished(state: State, one: TrialView, early: bool = False) -> str:
    """Give the trial its verdict, and return all it says."""
    verdict = odds.compare(trialreport.tallies(one))
    one.status = "finished"
    one.result = {
        "word": verdict.word,
        "chance": float(verdict.chance),
        "chance_words": odds.in_words(verdict.chance),
        "early": early,
    }
    return all_of(state, one)


def all_of(state: State, one: TrialView) -> str:
    title, lines = trialreport.told(state, one)
    return "\n".join([title, *lines])


# ------------------------------------------------------- what the person says yes to


def test_what_it_would_take() -> None:
    assert all_of(State(), trial()).split("\n") == [
        "try the skill tdd: 18 runs of 3 past tasks",
        "Each task runs 3 times with the skill and 3 times without it, by claude, 2 at once, each "
        "in a fresh copy of the folder as it was. The task's own check says which runs pass.",
        "About $9.00 at API prices, going by what the past runs were reported to cost; on your own "
        "sign-in it comes off your plan. Once the runs have cost twice that, it asks before the "
        "next one. About 15m 00s in all.",
        "If all 9 runs with it pass, it counts as a help when at most 4 of the 9 without it do.",
        "task 1: do thing 1",
        "task 2: do thing 2",
        "task 3: do thing 3",
    ]


@pytest.mark.parametrize(
    ("ready", "check", "words"),
    [
        # 18 runs of 100 seconds each, two at once; and with what is done around each of them.
        (0, 0, "About 15m 00s in all."),
        (10, 50, "About 24m 00s in all."),
        # Copies are made one at a time, and so do the checks go: the slower of these sets the pace.
        (300, 20, "About 1h 30m in all."),
        (5, 200, "About 1h 00m in all."),
    ],
)
def test_the_time_it_takes_has_the_checks_and_the_copies_in_it(
    ready: float, check: float, words: str
) -> None:
    seen = {"result": "passed", "seconds": check, "ready_seconds": ready}
    one = trial([task(number, after=seen) for number in (1, 2, 3)])
    assert words in all_of(State(), one)
    never = [task(number, before=seen, after=None) for number in (1, 2, 3)]
    assert words in all_of(State(), trial(never)), "where no work ever passed the check"


@pytest.mark.parametrize(
    ("change", "words"),
    [
        (
            {"cost_reported": False, "prices_as_of": "2026-12-20", "billing": "api"},
            "About $9.00 at API prices, going by what the past runs are estimated to have cost at "
            "Anthropic's list prices of 2026-12-20. Once the runs have cost twice that,",
        ),
        ({"cost_usd": None}, "What the runs will cost is not known. About 15m"),
        ({"harness": "codex"}, "What the runs will cost is not known.\n"),
        ({"model": "a-smaller-one"}, "What the runs will cost is not known.\n"),
        ({"env_names": ["DATABASE_URL"]}, "The runs get what the past ones got: DATABASE_URL."),
        ({"check": {"unsandboxed": True}}, "A check runs with no sandbox, as you, as it did then."),
        ({"why": "why it is special"}, "task 1: do thing 1 (why it is special)"),
    ],
)
def test_what_is_special_about_one_of_its_tasks(change: dict[str, Any], words: str) -> None:
    said = all_of(State(), trial([task(1, **change), task(2), task(3)]))
    assert words in said


def test_it_asks_again_once_its_runs_cost_far_more_than_it_said() -> None:
    def asks(cost: float | None, each: float | None, agreed: float = 0.0) -> str | None:
        """What it asks after two runs at `cost`, when all 18 were expected at `each`."""
        state, tasks = State(), [task(number, cost_usd=each) for number in (1, 2, 3)]
        one = trial(tasks, status="running", agreed_usd=agreed)
        ran(state, one, 1, WITH, ["passed", "no_answer"], cost=cost)
        return (trialreport.too_dear(state, one) or (0, None))[1]

    said = "its runs have cost $18.00 so far, and about $9.00 was expected for all of them"
    assert (asks(9.0, 0.5), asks(8.9, 0.5)) == (said, None)
    assert asks(9.0, None) is None, "it had said that it does not know"
    assert asks(None, 0.5) is None, "what a run cost is not known"
    # The person knew of $10 when they said yes again, so that yes goes as far as $20.
    assert asks(9.0, 0.5, agreed=10.0) is None and asks(10.0, 0.5, agreed=10.0)
    # About cents it does not ask, nor says that it would.
    assert asks(0.49, 0.001) is None and asks(0.5, 0.001)
    cheap = all_of(State(), trial([task(number, cost_usd=0.001) for number in (1, 2, 3)]))
    assert "About $0.02 at API prices" in cheap and "twice that" not in cheap


def test_what_is_special_about_the_skill() -> None:
    skill = {"name": "tdd", "left_out": ["allowed-tools"], "commands": ["!`git status`"]}
    said = all_of(State(), trial(skill=skill))
    assert "The runs get the skill without: allowed-tools." in said
    assert "Opening the skill runs: !`git status`." in said
    assert "without: allowed-tools" not in all_of(State(), trial(skill=skill, installed=True))


def test_tasks_that_cannot_be_used_are_named_when_fewer_are_left_than_wanted() -> None:
    tasks = [task(1), task(2, fits=False, why="its check cannot tell"), task(3, fits=None)]
    said = all_of(State(), trial(tasks, wanted=2, times=4, why="With 1 task, more runs."))
    assert said.split("\n")[1] == "With 1 task, more runs."
    assert said.endswith("\nNot used, task 2: do thing 2: its check cannot tell")
    assert "Not used" not in all_of(State(), trial(tasks, wanted=1, times=4))


def test_why_a_skill_could_not_be_tried() -> None:
    one = trial([task(1, fits=False, why="no")], status="impossible", why="no")
    assert all_of(State(), one) == "the skill tdd could not be tried\nno"
    both = trial([task(n, fits=False, why=f"no {n}") for n in (1, 2)], status="impossible")
    both.why = "none of the 2 past tasks looked at can be used"
    assert all_of(State(), both).split("\n")[1:] == [
        "none of the 2 past tasks looked at can be used",
        "task 1: do thing 1: no 1",
        "task 2: do thing 2: no 2",
    ]


@pytest.mark.parametrize(
    "status", ["ready", "running", "paused", "cancelled", "finished", "impossible"]
)
def test_beside_a_picture_of_its_runs_it_does_not_say_again_what_that_shows(status: str) -> None:
    tasks = [task(1), task(2, fits=False, why="it cannot tell"), task(3)]
    state, one = State(), trial(tasks, wanted=3, why="why it is so")
    if status not in ("ready", "impossible"):
        ran(state, one, 1, WITH, [PASSED])
        ran(state, one, 3, WITHOUT, [FAILED])
    if status == "finished":
        finished(state, one)
    one.status = status
    lines = trialreport.told(state, one)[1]
    shown = [line for line in lines if "do thing" in line or "passed with it" in line]
    assert shown
    notes = trialreport.summary(state, one)["notes"]
    assert notes == [line for line in lines if line not in shown]


# ------------------------------------------------------------------- how it went


def test_a_verdict_with_all_that_belongs_to_it() -> None:
    state, one = State(), trial()
    for number in (1, 2, 3):
        ran(state, one, number, WITH, [PASSED] * 3, seconds=90, cost=0.4)
        ran(state, one, number, WITHOUT, [FAILED, PASSED, FAILED], seconds=120, cost=0.55)
    assert finished(state, one).split("\n") == [
        "the skill tdd helped: 9 of 9 runs passed with it, 3 of 9 without it",
        "Luck alone would give a difference this large about 1 time in 62.",
        "task 1: do thing 1: 3 of 3 with it, 1 of 3 without it",
        "task 2: do thing 2: 3 of 3 with it, 1 of 3 without it",
        "task 3: do thing 3: 3 of 3 with it, 1 of 3 without it",
        "The agent opened the skill in 9 of 9 runs.",
        "A run took 1m 30s with it and 2m 00s without it, on average.",
        "A run cost $0.4000 with it and $0.5500 without it at API prices, on average, as reported "
        "by the agent.",
    ]


def test_which_tests_a_check_got_is_said_before_it_runs_and_not_beside_its_results() -> None:
    why = "checked with tests/new.py from the work that passed"
    state, one = State(), trial([task(1, why=why, tests=["tests/new.py"]), task(2, why="rare")])
    assert f"task 1: do thing 1 ({why})" in all_of(state, one)
    for number in (1, 2):
        ran(state, one, number, WITH, [PASSED])
    one.status = "running"
    assert all_of(state, one).split("\n")[2:] == [
        "task 1: do thing 1: 1 of 1 with it",
        "task 2: do thing 2 (rare): 1 of 1 with it",
    ]


def test_how_a_task_went_ends_the_sentence_that_asked_for_it() -> None:
    asked = ["Make it 0.", "x" * 200, "Why is it 0?"]
    state, one = State(), trial([task(n, prompt=what) for n, what in enumerate(asked, 1)])
    for number in (1, 2, 3):
        ran(state, one, number, WITH, [PASSED])
    one.status = "running"
    ends = [line[-30:] for line in all_of(state, one).split("\n")[2:]]
    assert ends[0].endswith("task 1: Make it 0: 1 of 1 with it"[-30:])
    assert ends[1].endswith("xx...: 1 of 1 with it")
    assert ends[2].endswith("Why is it 0?: 1 of 1 with it")


@pytest.mark.parametrize(
    ("has", "lacks", "words"),
    [
        ([FAILED] * 3, [PASSED] * 3, "the skill tdd hurt: 0 of 9 runs passed with it, 9 of 9"),
        ([PASSED] * 3, [PASSED] * 3, "Every run passed on both sides: these tasks are too easy"),
        ([FAILED] * 3, [FAILED] * 3, "No run passed on either side: these tasks are too hard"),
        (
            [PASSED, PASSED, FAILED],
            [PASSED, FAILED, FAILED],
            "One counts when that is rarer than 1 time in 20.",
        ),
    ],
)
def test_other_verdicts(has: list[str], lacks: list[str], words: str) -> None:
    state, one = State(), trial()
    for number in (1, 2, 3):
        ran(state, one, number, WITH, has)
        ran(state, one, number, WITHOUT, lacks)
    assert words in finished(state, one)


def test_it_says_when_it_stopped_early_and_when_the_skill_was_not_opened() -> None:
    state, one = State(), trial([task(1)], times=4)
    ran(state, one, 1, WITH, [PASSED], opened=False)
    ran(state, one, 1, WITHOUT, [PASSED])
    said = finished(state, one, early=True)
    assert "It stopped after 2 of 8 runs, for the rest could not change that." in said
    assert "The agent did not open the skill in the one run that had it" in said


def test_calls_that_were_refused_are_told_with_what_to_do() -> None:
    state, one = State(), trial([task(1)], times=4)
    ran(state, one, 1, WITH, [FAILED], denials=3)
    ran(state, one, 1, WITHOUT, [FAILED])
    assert "Refused calls: 3 with it, 0 without it. Allow more on both sides with --allow." in (
        finished(state, one)
    )


def test_what_is_not_known_of_every_run_is_not_known_of_its_side() -> None:
    state, one = State(), trial([task(1)], times=4)
    ran(state, one, 1, WITH, [PASSED] * 3, cost=0.2)
    ran(state, one, 1, WITH, [PASSED], cost=None)
    ran(state, one, 1, WITHOUT, [PASSED] * 4, cost=None, estimate=0.3, prices_as_of="2026-12-20")
    has, lacks = (trialreport.side_of(state, one, side) for side in (WITH, WITHOUT))
    assert (has["cost_usd"], lacks["cost_usd"]) == (None, pytest.approx(0.3))
    assert "A run cost" not in finished(state, one)
    for run in one.runs[:4]:
        session = state.sessions[run["session_id"]]
        session.cost_run_usd, session.cost_estimate_usd = None, 0.2
        session.prices_as_of = "2026-12-24"
    assert (
        "A run cost $0.2000 with it and $0.3000 without it at API prices, on average, estimated "
        "at Anthropic's list prices of 2026-12-20 and 2026-12-24."
    ) in finished(state, one)


def test_a_side_with_no_run_yet_is_left_out() -> None:
    state, one = State(), trial([task(1)], times=4, status="running")
    assert all_of(state, one) == "trying the skill tdd: 0 of 8 runs done\ntask 1: do thing 1"
    ran(state, one, 1, WITHOUT, [FAILED])
    assert all_of(state, one) == (
        "trying the skill tdd: 1 of 8 runs done\n"
        "0 of 1 run passed without it\n"
        "task 1: do thing 1: 0 of 1 without it"
    )


def test_a_run_with_no_answer_counts_for_nothing() -> None:
    state, one = State(), trial([task(1)], times=4, status="running")
    ran(state, one, 1, WITH, [PASSED, NO_ANSWER])
    ran(state, one, 1, WITHOUT, [NO_ANSWER])
    one.runs[-1]["outcome"] = None  # and neither does one that is still going
    assert trialreport.tallies(one) == [odds.Tally(0, 0, 1, 1)]
    assert all_of(state, one) == (
        "trying the skill tdd: 1 of 8 runs done\n"
        "1 of 1 run passed with it\n"
        "task 1: do thing 1: 1 of 1 with it"
    )
    found = trialreport.summary(state, one)
    assert (found["planned"], found["counted"]) == (8, 1)


@pytest.mark.parametrize(
    ("until", "words"),
    [
        (None, "0 of 8 runs done; it goes on when you approve"),
        ("2027-01-01T09:30:00Z", "0 of 8 runs done; it goes on by itself at "),
    ],
)
def test_a_trial_that_waits(until: str | None, words: str) -> None:
    one = trial([task(1)], times=4, status="paused", why="no answer from claude", until=until)
    said = all_of(State(), one).split("\n")
    assert said[0] == "the trial of the skill tdd waits: no answer from claude"
    assert said[1].startswith(words) and len(said) == 3, "no count of what did not run"


def test_a_trial_that_was_stopped_before_it_ran() -> None:
    one = trial([task(1)], times=4, status="cancelled")
    assert all_of(State(), one).split("\n") == [
        "the trial of the skill tdd was stopped",
        "stopped after 0 of 8 runs, so there is no verdict",
        "task 1: do thing 1",
    ]


def test_how_much_of_a_plan_is_used() -> None:
    window = {"name": "5-hour", "used": 0.826}
    assert trialreport.plan_used("claude", window) == (
        "83% of your Claude plan's 5-hour window is used"
    )
