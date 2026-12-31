"""Whether a difference between two sides of a trial is one to rely on.

Each task was run a few times without the skill and a few times with it. If the skill made no
difference, then which side of a task its passes fell on was luck, and every way of dealing them
out was as likely as any other. Counting those ways, task by task, says exactly how often luck
alone would give a difference at least this large. Tasks are never mixed: an easy one passes on
both sides, and that says nothing.

This is Fisher's exact test, one table for each task, in whole numbers from start to end. No
assumption stands in for a small count, which is all a trial has.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from fractions import Fraction
from math import comb

# A difference counts when luck alone gives one this large in fewer than 1 of 20 trials,
# looked at from both sides: a skill can hurt as well as help.
RELY_ON = Fraction(1, 20)
MAX_TIMES = 20

HELPED = "helped"
HURT = "hurt"
NO_DIFFERENCE = "no_difference"


@dataclass(frozen=True)
class Tally:
    """How one task went on each side."""

    without_passed: int
    without_runs: int
    with_passed: int
    with_runs: int


@dataclass(frozen=True)
class Verdict:
    word: str
    # How often luck alone gives a difference at least this large: 1 when it always may.
    chance: Fraction


def compare(tallies: Iterable[Tally]) -> Verdict:
    """What the runs of all tasks together say."""
    ways, seen = [1], 0
    for one in tallies:
        ways = _together(ways, _dealt(one))
        seen += one.with_passed
    total = sum(ways)
    up = Fraction(sum(ways[seen:]), total)
    down = Fraction(sum(ways[: seen + 1]), total)
    chance = min(Fraction(1), 2 * min(up, down))
    if chance >= RELY_ON:
        return Verdict(NO_DIFFERENCE, chance)
    return Verdict(HELPED if up < down else HURT, chance)


def decided(tallies: Iterable[Tally], times: int) -> bool:
    """Whether the runs that are left, `times` on each side of each task in all, can no longer
    make a difference that counts, however they end. Stopping then changes no verdict."""
    so_far = list(tallies)
    best = [
        Tally(one.without_passed, times, one.with_passed + times - one.with_runs, times)
        for one in so_far
    ]
    worst = [
        Tally(one.without_passed + times - one.without_runs, times, one.with_passed, times)
        for one in so_far
    ]
    return compare(best).word != HELPED and compare(worst).word != HURT


def can_tell(tasks: int, times: int) -> bool:
    """Whether a trial of this size could show anything, were the two sides as far apart as
    they can be: every run passes on one and none on the other."""
    return tasks > 0 and times > 0 and Fraction(2, comb(2 * times, times) ** tasks) < RELY_ON


def times_needed(tasks: int) -> int:
    """The fewest runs of each task on each side with which a trial can show something."""
    return next((n for n in range(1, MAX_TIMES) if can_tell(tasks, n)), MAX_TIMES)


def most_without(tasks: int, times: int) -> int | None:
    """If every run with the skill passes: how many without it may pass, whichever tasks they
    are on, and the difference still counts. None when it never does."""
    # The likeliest way to deal out each number of passes, over the tasks so far.
    worst = [Fraction(1)]
    one = [Fraction(comb(times, k), comb(2 * times, times + k)) for k in range(times + 1)]
    for _ in range(tasks):
        sums = range(len(worst) + times)
        worst = [
            max(worst[s - k] * one[k] for k in range(times + 1) if 0 <= s - k < len(worst))
            for s in sums
        ]
    counts = [passed for passed, chance in enumerate(worst) if 2 * chance < RELY_ON]
    return counts[-1] if counts else None


def _dealt(one: Tally) -> list[int]:
    """For each number of a task's passes that may fall on its side with the skill, the ways
    to deal them out so."""
    passes = one.without_passed + one.with_passed
    return [comb(one.with_runs, k) * comb(one.without_runs, passes - k) for k in range(passes + 1)]


def _together(some: list[int], more: list[int]) -> list[int]:
    ways = [0] * (len(some) + len(more) - 1)
    for i, a in enumerate(some):
        for j, b in enumerate(more):
            ways[i + j] += a * b
    return ways


def in_words(chance: Fraction) -> str:
    """How often luck alone does it: "about 1 time in 56"."""
    if chance > Fraction(2, 3):
        return "most of the time"
    return f"about 1 time in {round(1 / chance)}"
