"""The exact test behind a trial's verdict, against every way of dealing the passes out."""

from __future__ import annotations

from fractions import Fraction
from itertools import combinations, combinations_with_replacement, product

import pytest

from elamness import odds
from elamness.odds import Tally


def by_hand(tallies: list[Tally]) -> Fraction:
    """The same chance by listing every way the runs of each task could have fallen on the
    two sides, and counting."""
    ways = []
    for one in tallies:
        runs = [True] * (one.without_passed + one.with_passed)
        runs += [False] * (one.without_runs + one.with_runs - len(runs))
        ways.append(
            [
                sum(runs[i] for i in chosen)
                for chosen in combinations(range(len(runs)), one.with_runs)
            ]
        )
    seen = sum(one.with_passed for one in tallies)
    sums = [sum(dealt) for dealt in product(*ways)]
    up = Fraction(sum(s >= seen for s in sums), len(sums))
    down = Fraction(sum(s <= seen for s in sums), len(sums))
    return min(Fraction(1), 2 * min(up, down))


@pytest.mark.parametrize(
    "tallies",
    [
        [Tally(0, 3, 3, 3)],
        [Tally(0, 4, 4, 4)],
        [Tally(1, 4, 3, 4)],
        [Tally(1, 3, 3, 3), Tally(0, 3, 3, 3)],
        [Tally(3, 3, 1, 3), Tally(3, 3, 0, 3)],
        [Tally(2, 3, 3, 3), Tally(3, 3, 3, 3), Tally(0, 2, 1, 3)],
        [Tally(0, 1, 1, 1)] * 6,
        [Tally(0, 2, 0, 2)],
    ],
)
def test_the_chance_is_what_listing_every_way_gives(tallies: list[Tally]) -> None:
    assert odds.compare(tallies).chance == by_hand(tallies)


def test_what_counts_as_a_difference() -> None:
    assert odds.compare([Tally(0, 4, 4, 4)]) == odds.Verdict(odds.HELPED, Fraction(1, 35))
    assert odds.compare([Tally(4, 4, 0, 4)]) == odds.Verdict(odds.HURT, Fraction(1, 35))
    # Three runs on each side of one task cannot tell, however they end.
    assert odds.compare([Tally(0, 3, 3, 3)]) == odds.Verdict(odds.NO_DIFFERENCE, Fraction(1, 10))
    # The same passes, spread over two tasks that differ in how hard they are.
    both = [Tally(0, 3, 3, 3), Tally(3, 3, 3, 3)]
    assert odds.compare(both).chance == Fraction(1, 10)  # the easy one says nothing


def test_nothing_to_compare_is_no_difference() -> None:
    for tallies in ([], [Tally(0, 0, 0, 0)], [Tally(3, 3, 0, 0)], [Tally(2, 2, 2, 2)]):
        assert odds.compare(tallies) == odds.Verdict(odds.NO_DIFFERENCE, Fraction(1))


@pytest.mark.parametrize(("tasks", "times"), [(1, 4), (1, 5), (2, 3), (3, 2)])
def test_stopping_early_never_changes_the_verdict(tasks: int, times: int) -> None:
    """Every state a trial can be in after some of its runs, against every way it can end."""
    counts = [(runs, passed) for runs in range(times + 1) for passed in range(runs + 1)]
    sides = list(product(counts, repeat=2))
    stopped = 0
    for state in combinations_with_replacement(sides, tasks):
        now = [Tally(a_passed, a, b_passed, b) for (a, a_passed), (b, b_passed) in state]
        ends = product(
            *(
                [
                    Tally(one.without_passed + i, times, one.with_passed + j, times)
                    for i in range(times - one.without_runs + 1)
                    for j in range(times - one.with_runs + 1)
                ]
                for one in now
            )
        )
        may_differ = any(odds.compare(end).word != odds.NO_DIFFERENCE for end in ends)
        assert odds.decided(now, times) is not may_differ
        stopped += not may_differ
    assert stopped


def test_how_large_a_trial_has_to_be() -> None:
    assert [odds.times_needed(tasks) for tasks in range(1, 8)] == [4, 3, 2, 2, 2, 1, 1]
    assert not odds.can_tell(1, 3)
    assert not odds.can_tell(5, 1)
    assert not odds.can_tell(0, 5)
    assert not odds.can_tell(3, 0)


@pytest.mark.parametrize(("tasks", "times"), [(1, 4), (2, 3), (3, 2), (3, 3), (6, 1), (4, 2)])
def test_how_many_may_pass_without_it(tasks: int, times: int) -> None:
    """The most that still counts whichever tasks they are on, and one more no longer does."""
    most = odds.most_without(tasks, times)
    assert most is not None
    for passed in product(range(times + 1), repeat=tasks):
        verdict = odds.compare([Tally(k, times, times, times) for k in passed])
        if sum(passed) <= most:
            assert verdict.word == odds.HELPED
    assert any(
        odds.compare([Tally(k, times, times, times) for k in passed]).word != odds.HELPED
        for passed in product(range(times + 1), repeat=tasks)
        if sum(passed) == most + 1
    )


def test_a_trial_that_cannot_tell_says_so() -> None:
    assert odds.most_without(1, 3) is None
    assert odds.most_without(5, 1) is None


def test_chances_in_words() -> None:
    assert odds.in_words(Fraction(1, 35)) == "about 1 time in 35"
    assert odds.in_words(Fraction(1, 2)) == "about 1 time in 2"
    assert odds.in_words(Fraction(1)) == "most of the time"
