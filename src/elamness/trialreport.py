"""What the runs of a trial add up to, and a trial in words: for the inbox, the terminal and the
web screen alike, so that all three say the same.

Read from the folded state, like the scorecard. Counts are given as counts: after a handful of
runs a percentage would sound surer than it is. And what is not known of every run on a side,
such as what they cost, is not known of that side: never the average of some.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import odds
from .render import AGENT_NAMES, duration, local_clock, money, price_list, short
from .scorecard import seconds_between
from .state import SessionView, State, TrialView
from .words import plural

WITH, WITHOUT = "with", "without"
SIDES = (WITH, WITHOUT)

# How one run ended. The last says nothing about the skill, so such a run is made again.
PASSED, FAILED, NO_ANSWER = "passed", "failed", "no_answer"
ANSWERS = (PASSED, FAILED)

PREPARING, READY, RUNNING, PAUSED = "preparing", "ready", "running", "paused"
FINISHED, CANCELLED, IMPOSSIBLE = "finished", "cancelled", "impossible"

# How many of its runs go at once.
AT_ONCE = 2
ASKED_SHOWN = 80
# Its runs may cost so many times what was said of them before it asks again, and a dollar at
# least: nobody wants to be asked about cents.
DEARER = 2
ASKS_FROM_USD = 1.0
ASKS_AGAIN = " Once the runs have cost twice that, it asks before the next one."


# ---------------------------------------------------------------- counting


def passes(trial: TrialView, task: int, side: str) -> tuple[int, int]:
    """How many of a task's runs on one side passed, and how many had an answer at all."""
    said = [
        run["outcome"]
        for run in trial.runs
        if run["task"] == task and run["side"] == side and run["outcome"] in ANSWERS
    ]
    return said.count(PASSED), len(said)


def tallies(trial: TrialView) -> list[odds.Tally]:
    """How each task went on each side so far."""
    return [
        odds.Tally(
            *passes(trial, task["number"], WITHOUT),
            *passes(trial, task["number"], WITH),
        )
        for task in trial.fitting()
    ]


def planned(trial: TrialView) -> int:
    return 2 * trial.times * len(trial.fitting())


def ran(session: SessionView) -> dict[str, Any]:
    """What a run's row shows of its session."""
    reported = session.cost_run_usd is not None
    return {
        "status": session.status,
        "seconds": seconds_between(session.created_at, session.finished_at),
        "cost_usd": session.cost_run_usd if reported else session.cost_estimate_usd,
        "cost_reported": reported,
        "prices_as_of": None if reported else session.prices_as_of,
        "denials": session.denials,
    }


def side_of(state: State, trial: TrialView, side: str) -> dict[str, Any]:
    """One side of a trial, over those of its runs that have an answer."""
    runs = [run for run in trial.runs if run["side"] == side and run["outcome"] in ANSWERS]
    rows = [ran(state.sessions[run["session_id"]]) for run in runs]
    return {
        "runs": len(runs),
        "passed": sum(run["outcome"] == PASSED for run in runs),
        "opened": sum(bool(run["opened"]) for run in runs),
        "refused": sum(row["denials"] for row in rows),
        # Of one run, on average.
        "seconds": _average(rows, "seconds"),
        "cost_usd": _average(rows, "cost_usd"),
        "cost_reported": bool(rows) and all(row["cost_reported"] for row in rows),
        "prices_as_of": _oldest(rows),
    }


def _average(rows: list[dict[str, Any]], key: str) -> float | None:
    found = [row[key] for row in rows if row[key] is not None]
    return sum(found) / len(found) if found and len(found) == len(rows) else None


def _oldest(rows: list[dict[str, Any]]) -> str | None:
    """The date of the oldest prices that any of these costs was estimated at."""
    return min((row["prices_as_of"] for row in rows if row.get("prices_as_of")), default=None)


def estimate(trial: TrialView) -> dict[str, Any]:
    """What all its runs may take, going by the past run of each task. A past run of another
    agent or model says nothing about this one."""
    tasks = trial.fitting()
    alike = all((t["harness"], t["model"]) == (trial.harness, trial.model) for t in tasks)
    each = _average(tasks, "cost_usd") if alike else None
    took = _average(tasks, "seconds") if alike else None
    return {
        "runs": planned(trial),
        "cost_usd": None if each is None else planned(trial) * each,
        "cost_reported": all(task.get("cost_reported") for task in tasks),
        "prices_as_of": _oldest(tasks),
        "seconds": None if took is None else planned(trial) * _pace(tasks, took),
        "on_a_plan": alike and all(task.get("billing") == "subscription" for task in tasks),
    }


def _pace(tasks: list[dict[str, Any]], agent: float) -> float:
    """How many seconds pass from the end of one run to the end of the next, when an agent takes
    so many: several runs go at once, but copies are made one at a time, and checked so too."""
    tried = [task.get("after") or task.get("before") or {} for task in tasks]
    ready, check = (
        sum(float(one.get(key) or 0) for one in tried) / len(tried)
        for key in ("ready_seconds", "seconds")
    )
    return max((ready + agent + check) / AT_ONCE, ready, check)


def too_dear(state: State, trial: TrialView) -> tuple[float, str] | None:
    """What its runs have cost, and that in words, once it is far more than the person said yes
    to: the next run is not covered by that yes."""
    expected = estimate(trial)["cost_usd"]
    if expected is None:
        return None
    spent = sum(ran(state.sessions[run["session_id"]])["cost_usd"] or 0.0 for run in trial.runs)
    if spent < max(DEARER * expected, DEARER * trial.agreed_usd, ASKS_FROM_USD):
        return None
    return spent, (
        f"its runs have cost ${spent:.2f} so far, and about ${expected:.2f} was expected for all "
        "of them"
    )


def summary(state: State, trial: TrialView) -> dict[str, Any]:
    """All that is said of a trial beside what the log has of it."""
    title, lines = told(state, trial)
    return {
        "planned": planned(trial),
        "counted": sum(run["outcome"] in ANSWERS for run in trial.runs),
        "sides": {side: side_of(state, trial, side) for side in SIDES},
        "estimate": estimate(trial),
        "title": title,
        "lines": lines,
        "notes": told(state, trial, beside_runs=True)[1],
    }


# ---------------------------------------------------------------- in words


def told(state: State, trial: TrialView, *, beside_runs: bool = False) -> tuple[str, list[str]]:
    """A trial in one line, and what a person should know of it. Beside a picture of its tasks
    and their runs, what that shows is left out."""
    name = str(trial.skill.get("name") or "?")
    if trial.status == PREPARING:
        looked = sum(task["fits"] is not None for task in trial.tasks)
        said = f"{plural(looked, 'past task')} looked at, {len(trial.fitting())} of "
        return f"getting a trial of the skill {name} ready", [f"{said}{trial.wanted} found"]
    if trial.status == IMPOSSIBLE:
        each = _unfit(trial) if len(trial.tasks) > 1 and not beside_runs else []
        return f"the skill {name} could not be tried", [str(trial.why or ""), *each]
    each_task = [] if beside_runs else _each_task(trial)
    if trial.status == READY:
        many = f"{plural(planned(trial), 'run')} of {plural(len(trial.fitting()), 'past task')}"
        more = [str(trial.why)] if trial.why else []
        lines = [*more, *_what_it_takes(trial), *each_task]
        if len(trial.fitting()) < trial.wanted and not beside_runs:
            lines += [f"Not used, {line}" for line in _unfit(trial)]
        return f"try the skill {name}: {many}", lines

    sides = {side: side_of(state, trial, side) for side in SIDES}
    has, lacks = sides[WITH], sides[WITHOUT]
    counts = _counts(sides)
    done = f"{has['runs'] + lacks['runs']} of {plural(planned(trial), 'run')}"
    so_far = [*([counts] if counts and not beside_runs else []), *each_task]
    if trial.status == RUNNING:
        return f"trying the skill {name}: {done} done", so_far
    if trial.status == PAUSED:
        when = local_clock(trial.until)
        goes = f"by itself at {when}, or now if you approve" if when else "when you approve"
        head = f"the trial of the skill {name} waits: {trial.why}"
        return head, [f"{done} done; it goes on {goes}", *so_far]
    if trial.status == CANCELLED:
        said = f"stopped after {done}, so there is no verdict"
        return f"the trial of the skill {name} was stopped", [said, *so_far]

    word = str((trial.result or {}).get("word"))
    head = {odds.HELPED: "helped", odds.HURT: "hurt"}.get(word, "made no difference to rely on")
    lines = [_luck(trial, sides)]
    if (trial.result or {}).get("early"):
        lines.append(f"It stopped after {done}, for the rest could not change that.")
    lines += [*each_task, *_beside_passing(trial, sides)]
    return f"the skill {name} {head}: {counts}", lines


def _counts(sides: Mapping[str, Mapping[str, Any]]) -> str:
    """How many runs passed on each side. A side that has none yet is left out."""
    said: list[str] = []
    for name, side in sides.items():
        if side["runs"]:
            all_of_them = side["runs"] if said else f"{plural(side['runs'], 'run')} passed"
            said.append(f"{side['passed']} of {all_of_them} {name} it")
    return ", ".join(said)


def _luck(trial: TrialView, sides: Mapping[str, Mapping[str, Any]]) -> str:
    """How sure the verdict is."""
    result = trial.result or {}
    chance = result.get("chance_words")
    if result.get("word") in (odds.HELPED, odds.HURT):
        return f"Luck alone would give a difference this large {chance}."
    if all(side["passed"] == side["runs"] for side in sides.values()):
        return "Every run passed on both sides: these tasks are too easy to show what it adds."
    if not any(side["passed"] for side in sides.values()):
        return "No run passed on either side: these tasks are too hard to show what it adds."
    return (
        f"Luck alone gives a difference this large {chance}. One counts when that is rarer than "
        f"1 time in {1 / odds.RELY_ON}."
    )


def _each_task(trial: TrialView) -> list[str]:
    """Each task with what is special about it, and how it went so far. Which tests its check
    got is said before it runs, and not again beside every result."""
    lines = []
    for task in trial.fitting():
        said = {side: passes(trial, task["number"], side) for side in SIDES}
        went = ", ".join(f"{ok} of {runs} {side} it" for side, (ok, runs) in said.items() if runs)
        note = f" ({task['why']})" if task.get("why") and not (went and task.get("tests")) else ""
        asked = _asked(task)
        if went and not note and not asked.endswith("..."):
            asked = asked.rstrip(".")  # what follows is the rest of the sentence
        lines.append(f"{asked}{note}" + (f": {went}" if went else ""))
    return lines


def _asked(task: Mapping[str, Any]) -> str:
    return f"task {task['number']}: {short(str(task.get('prompt') or ''), ASKED_SHOWN)}"


def _unfit(trial: TrialView) -> list[str]:
    """Why each task that was looked at and cannot be used cannot."""
    return [f"{_asked(task)}: {task['why']}" for task in trial.tasks if task["fits"] is False]


def _what_it_takes(trial: TrialView) -> list[str]:
    """What the person says yes to."""
    tasks, times = trial.fitting(), trial.times
    each = "Each task" if len(tasks) > 1 else "The task"
    agent = trial.harness + (f" ({trial.model})" if trial.model else "")
    lines = [
        f"{each} runs {plural(times, 'time')} with the skill and {plural(times, 'time')} without "
        f"it, by {agent}, {AT_ONCE} at once, each in a fresh copy of the folder as it was. The "
        "task's own check says which runs pass.",
        _cost_guess(trial),
    ]
    most, runs = odds.most_without(len(tasks), times), len(tasks) * times
    if most is not None:
        few = f"at most {most}" if most else "none"
        lines.append(
            f"If all {runs} runs with it pass, it counts as a help when {few} of the {runs} "
            "without it do."
        )
    names = sorted({name for task in tasks for name in task.get("env_names") or ()})
    if names:
        lines.append(f"The runs get what the past ones got: {', '.join(names)}.")
    if any((task.get("check") or {}).get("unsandboxed") for task in tasks):
        lines.append("A check runs with no sandbox, as you, as it did then.")
    if trial.skill.get("left_out") and not trial.installed:
        lines.append(f"The runs get the skill without: {', '.join(trial.skill['left_out'])}.")
    if trial.skill.get("commands"):
        lines.append(f"Opening the skill runs: {', '.join(trial.skill['commands'][:3])}.")
    return lines


def _cost_guess(trial: TrialView) -> str:
    guess = estimate(trial)
    took = f" About {duration(guess['seconds'], 1)} in all." if guess["seconds"] else ""
    if guess["cost_usd"] is None:
        return f"What the runs will cost is not known.{took}"
    how = "were reported to cost"
    if not guess["cost_reported"]:
        dated = f" of {guess['prices_as_of']}" if guess["prices_as_of"] else ""
        how = f"are estimated to have cost at {price_list(trial.harness)} list prices{dated}"
    plan = "; on your own sign-in it comes off your plan" if guess["on_a_plan"] else ""
    again = DEARER * guess["cost_usd"] >= ASKS_FROM_USD
    return (
        f"About ${guess['cost_usd']:.2f} at API prices, going by what the past runs {how}{plan}."
        f"{ASKS_AGAIN if again else ''}{took}"
    )


def _beside_passing(trial: TrialView, sides: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """What else the two sides show, beside how many passed."""
    has, lacks = sides[WITH], sides[WITHOUT]
    lines = []
    if has["runs"] and has["opened"]:
        lines.append(f"The agent opened the skill in {has['opened']} of {has['runs']} runs.")
    elif has["runs"]:
        where = "the one run" if has["runs"] == 1 else f"any of the {has['runs']} runs"
        lines.append(
            f"The agent did not open the skill in {where} that had it: its description did not "
            "make it look."
        )
    if has["seconds"] is not None and lacks["seconds"] is not None:
        took = [duration(side["seconds"], 1) for side in (has, lacks)]
        lines.append(f"A run took {took[0]} with it and {took[1]} without it, on average.")
    if has["cost_usd"] is not None and lacks["cost_usd"] is not None:
        costs = [money(side["cost_usd"]) for side in (has, lacks)]
        lines.append(
            f"A run cost {costs[0]} with it and {costs[1]} without it at API prices, on average, "
            f"{_how_known(trial, has, lacks)}."
        )
    if has["refused"] or lacks["refused"]:
        lines.append(
            f"Refused calls: {has['refused']} with it, {lacks['refused']} without it. Allow more "
            "on both sides with --allow."
        )
    return lines


def _how_known(trial: TrialView, *sides: Mapping[str, Any]) -> str:
    if all(side["cost_reported"] for side in sides):
        return "as reported by the agent"
    dates = sorted({side["prices_as_of"] for side in sides if side["prices_as_of"]})
    return f"estimated at {price_list(trial.harness)} list prices of {' and '.join(dates)}"


def plan_used(harness: str, window: Mapping[str, Any]) -> str:
    """Why a trial leaves the rest of a plan alone."""
    whose = AGENT_NAMES.get(harness, harness)
    used = round(float(window["used"]) * 100)
    return f"{used}% of your {whose} plan's {window.get('name')} window is used"
