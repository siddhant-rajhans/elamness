"""The test summaries in a check's output: counted, shown, and never a pass when empty.

The samples are what each runner printed on macOS (pytest 9, Python 3.13's unittest,
node 26, go 1.25, cargo 1.9x), or its documented summary line where the runner was not
installed (jest, vitest, mocha, rspec).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_check import checks, plain, results, run_checked
from test_judge import workers
from test_sessions import Rig

from elamness import checking, render

pytestmark = pytest.mark.anyio

SAMPLES = {
    "pytest -q": (
        "FAILED t.py::test_bad - assert False\n1 failed, 2 passed, 2 skipped in 0.03s\n",
        (2, 1, 2),
    ),
    "pytest, all skipped": ("1 skipped in 0.01s\n", (0, 0, 1)),
    "pytest, none": ("no tests ran in 0.01s\n", (0, 0, 0)),
    "pytest, framed": ("=" * 30 + " 1 skipped in 0.01s " + "=" * 30 + "\n", (0, 0, 1)),
    "pytest, coloured": (
        "\x1b[32m== \x1b[1m3 passed\x1b[0m\x1b[32m in 0.10s ==\x1b[0m\n",
        (3, 0, 0),
    ),
    "pytest, long": ("== 1 passed, 2 warnings in 75.12s (0:01:15) ==\n", (1, 0, 0)),
    "pytest, deselected": ("5 deselected in 0.02s\n", (0, 0, 5)),
    "unittest": ("-" * 70 + "\nRan 2 tests in 0.000s\n\nOK (skipped=1)\n", (1, 0, 1)),
    "unittest, none": ("Ran 0 tests in 0.000s\n\nNO TESTS RAN\n", (0, 0, 0)),
    "unittest, failed": ("Ran 3 tests in 0.002s\n\nFAILED (failures=1, errors=1)\n", (1, 2, 0)),
    "node, spec": (
        "\u2139 tests 2\n\u2139 suites 0\n\u2139 pass 1\n\u2139 fail 0\n\u2139 cancelled 0\n"
        "\u2139 skipped 1\n\u2139 todo 0\n\u2139 duration_ms 72.49\n",
        (1, 0, 1),
    ),
    "node, tap": (
        "# tests 2\n# suites 0\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 1\n# todo 0\n"
        "# duration_ms 66.02\n",
        (1, 0, 1),
    ),
    "go -v": (
        "--- PASS: TestOk (0.00s)\n--- SKIP: TestSkip (0.00s)\nPASS\nok  \tx/g\t0.07s\n",
        (1, 0, 1),
    ),
    "go, nothing to run": (
        "ok  \tx/g\t0.07s [no tests to run]\n?   \tx/g/sub\t[no test files]\n",
        (0, 0, 0),
    ),
    "cargo, with doc tests": (
        "running 2 tests\ntest result: ok. 1 passed; 0 failed; 1 ignored; 0 measured;"
        " 0 filtered out; finished in 0.00s\nrunning 0 tests\ntest result: ok. 0 passed;"
        " 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s\n",
        (1, 0, 1),
    ),
    "jest": (
        "Test Suites: 1 passed, 1 total\nTests:       1 skipped, 3 passed, 4 total\n",
        (3, 0, 1),
    ),
    "vitest": (" Test Files  1 passed (1)\n      Tests  1 failed | 2 passed (3)\n", (2, 1, 0)),
    "mocha": ("  2 passing (5ms)\n  1 pending\n  1 failing\n\n  1) x\n", (2, 1, 1)),
    "rspec": ("3 examples, 1 failure, 1 pending\n", (1, 1, 1)),
}


@pytest.mark.parametrize("name", SAMPLES)
def test_each_runners_summary_is_counted(name: str) -> None:
    output, (passed, failed, skipped) = SAMPLES[name]
    found = checking.test_counts(output)
    assert found is not None
    assert (found["passed"], found["failed"], found["skipped"]) == (passed, failed, skipped)


@pytest.mark.parametrize(
    "output",
    [
        "",
        "all good\n",
        "ok 1 - works\nok 2 - also\n",  # plain TAP names no totals
        "ok  \tx/g\t0.107s\n?   \tx/g/sub\t[no test files]\n",  # go without -v names no tests
        "3 passed, 1 frobbed in 0.1s\n",  # a word pytest does not print
        "Found 3 errors in 2 files.\n",
    ],
)
def test_an_output_with_no_summary_it_knows_claims_nothing(output: str) -> None:
    assert checking.test_counts(output) is None


def test_the_last_pytest_summary_is_the_run_and_runners_add_up() -> None:
    nested = "1 failed in 0.01s\nmore output\n5 passed in 0.50s\n"
    assert checking.test_counts(nested) == {
        "passed": 5,
        "failed": 0,
        "skipped": 0,
        "runners": ["pytest"],
    }
    both = "4 passed in 0.1s\n# tests 1\n# pass 0\n# fail 0\n# skipped 1\n"
    assert checking.test_counts(both) == {
        "passed": 4,
        "failed": 0,
        "skipped": 1,
        "runners": ["node", "pytest"],
    }


def test_exit_0_is_a_pass_only_if_a_test_passed_and_none_failed() -> None:
    assert checking.classify({}, 0, False, "1 skipped in 0.01s\n", []) == ("empty", None)
    assert checking.classify({}, 0, False, "no tests ran in 0.01s\n", []) == ("empty", None)
    assert checking.classify({}, 0, False, "1 failed, 2 passed in 0.03s\n", []) == ("fail", None)
    assert checking.classify({}, 0, False, "3 passed in 0.1s\n", []) == ("pass", None)
    assert checking.classify({}, 0, False, "made it\n", []) == ("pass", None)
    assert checking.classify({}, 5, False, "no tests ran in 0.01s\n", []) == ("fail", None)
    bounded = {"at_least": 1}
    assert checking.classify(bounded, 0, False, "1 skipped in 0.01s\n5\n", []) == ("pass", 5.0)
    assert checking.EMPTY in checking.SENT_BACK and checking.EMPTY in checking.RESULTS


def test_counts_in_words() -> None:
    assert checking.count_words({"passed": 0, "failed": 0, "skipped": 0}) == "no test ran"
    assert checking.count_words({"passed": 12, "failed": 0, "skipped": 1}) == "12 passed, 1 skipped"
    assert checking.count_words({"passed": 0, "failed": 2, "skipped": 0}) == "0 passed, 2 failed"
    assert checking.count_words(None) == ""
    line = render.check_finished_line(
        {"result": "pass", "tests": {"passed": 3, "failed": 0, "skipped": 1}}
    )
    assert "[3 passed, 1 skipped]" in line
    assert "no test passed" in render.check_result_words({"result": "empty"})


def test_the_worker_and_the_judge_are_told_the_counts() -> None:
    setup = {"command": "pytest -q"}
    empty = {"result": "empty", "exit_code": 0, "tests": {"passed": 0, "failed": 0, "skipped": 4}}
    told = checking.send_back_prompt(setup, empty)
    assert (
        "Its output reports 0 passed, 4 skipped: a check in which no test passes is not a pass."
        in told
    )
    piped = {"result": "fail", "exit_code": 0, "tests": {"passed": 9, "failed": 3, "skipped": 0}}
    told = checking.send_back_prompt(setup, piped)
    assert "Its output reports 9 passed, 3 failed: a reported failure is not a pass." in told
    note = checking.judge_section(setup, {"tests": {"passed": 12, "failed": 0, "skipped": 1}})
    assert note.endswith("Its output reports 12 passed, 1 skipped.")


# The check fails while every test is skipped, and prints a line the mock agent acts on, so
# the round it is sent back to writes done.txt and the next check has a test that passed.
SKIPS_ONCE = (
    "if test -f done.txt; then echo '1 passed in 0.01s'; "
    "else echo '!write done.txt ok'; echo '3 skipped in 0.01s'; fi"
)


async def test_a_check_where_every_test_was_skipped_goes_back_until_one_passes(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    first = await run_checked(rig, repo, prompt="!write a.txt x\ndone", check=plain(SKIPS_ONCE))

    assert results(rig, first) == [("empty", "sent_back"), ("pass", "review")]
    one, two = checks(rig, first)
    assert one["exit_code"] == 0 and one["tests"] == {
        "passed": 0,
        "failed": 0,
        "skipped": 3,
        "runners": ["pytest"],
    }
    assert "no test passes is not a pass" in workers(rig)[1].prompt
    [item] = rig.state.open_inbox()
    assert item.title.startswith("check passed; ")
    assert "tests: 1 passed (pytest)" in item.detail
    assert item.data["check"]["tests"]["passed"] == 1


async def test_a_piped_check_that_exits_0_over_a_failure_is_a_fail(work: Path, repo: Path) -> None:
    rig = Rig(work)
    command = "printf 'FAILED t.py::x\\n1 failed, 2 passed in 0.03s\\n' | tail -1"
    first = await run_checked(rig, repo, check=plain(command, send_backs=0))

    assert results(rig, first) == [("fail", "review")]
    [item] = rig.state.open_inbox()
    assert item.title.startswith("check failed; ")
    assert "check: " + command + ": fail, exit 0" in item.detail
    assert "tests: 2 passed, 1 failed (pytest)" in item.detail
