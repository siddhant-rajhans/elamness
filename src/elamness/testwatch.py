"""Edits that weaken or rewrite the tests a change found in place.

A deleted test file, a test marked to skip, assertions taken out, or another expected value
can turn a failing check green without fixing anything. Such edits stay allowed (sometimes a
test is wrong), but a review names them before anyone accepts the change. New test files are
not looked at: adding tests never weakens the ones there were.

Only the diff of test files is read, and only by these patterns. They cover pytest and
unittest, Jest, Vitest and Mocha, Go, Rust, JUnit and Playwright; another framework's
edits go unnamed, never wrongly named.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable

from .words import plural

# A path that holds tests, by the conventions of the common test runners.
TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|specs?)/"
    r"|(^|/)test_[^/]*\.py$|_tests?\.(py|go|rs)$"
    r"|\.(test|spec)\.[cm]?[jt]sx?$"
    r"|Tests?\.(java|kt|cs|swift)$"
)
# A test switched off: skipped, expected to fail, or left to do.
SKIP = re.compile(
    r"@pytest\.mark\.(skip|skipif|xfail)\b|\bpytest\.(skip|xfail)\("
    r"|@unittest\.(skip|expectedFailure)|\bself\.skipTest\("
    r"|\b(it|test|describe)\.(skip|todo|fixme)\(|\bx(it|describe|test)\("
    r"|\bt\.Skip(Now|f)?\(|#\[ignore\]|@(Disabled|Ignore)\b"
)
# One assertion, in any of those frameworks.
ASSERT = re.compile(
    r"^\s*assert\b|\bself\.assert[A-Z]\w*\(|\bexpect\(|\bassert[A-Z]\w*\("
    r"|\bassert(_eq|_ne)?!\(|\bt\.(Error|Errorf|Fatal|Fatalf|Fail)\("
)
# The start of one test, skipped or not, so marking a test to skip is not removing it.
TEST_START = re.compile(
    r"^\s*(async\s+)?def\s+test\w*\(|^\s*x?(it|test)(\.\w+)?\(|^\s*func\s+Test\w*\("
    r"|@Test\b|#\[test\]"
)
# A value written out in code or data: a string, a number, or a constant.
VALUE = re.compile(
    r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`"
    r"|\b\d[\w.]*|\b(?:True|False|None|true|false|null|nil|undefined)\b"
)
# A line whose values say nothing of what is expected: a comment, an import, a test's name.
ASIDE = re.compile(
    r"^\s*(#|//|/?\*|\"\"\"|'''|(import|from|use|package)\b|x?(it|test|describe)(\.\w+)*\()"
)

# Said when the test files' diff was too long to be read to its end.
CUT = "the test changes are too long to read whole, so some may weaken tests unnamed"


def is_test_path(path: str) -> bool:
    return bool(TEST_PATH.search(path))


def weakened(patch: str) -> list[str]:
    """What a unified diff of test files does to the tests that were there, in words:
    "deletes tests/test_a.py", "skips 1 test in tests/test_b.py",
    "removes 2 assertions from tests/test_c.py". Empty when it weakens none."""
    found: list[str] = []
    for path, deleted, added, removed in _files(patch):
        if deleted:
            found.append(f"deletes {path}")
            continue
        skips = _count(added, SKIP) - _count(removed, SKIP)
        tests = _count(removed, TEST_START) - _count(added, TEST_START)
        checks = _count(removed, ASSERT) - _count(added, ASSERT)
        if tests > 0:
            found.append(f"removes {plural(tests, 'test')} from {path}")
        if skips > 0:
            found.append(f"skips {plural(skips, 'test')} in {path}")
        if checks > 0:
            found.append(f"removes {plural(checks, 'assertion')} from {path}")
    return found


def edited(patch: str) -> list[str]:
    """What a unified diff changes in what the tests that were there expect, in words:
    "changes 1 assertion in tests/test_a.py", "changes 2 values in tests/data/want.json".

    An assertion counts when it reads otherwise than before, and any other line when only a
    value on it does: a row in a table of cases, an expected output kept in a file. A line
    that only moved, a comment, an import and a renamed helper do not. Adding tests changes
    none of the ones there were."""
    found: list[str] = []
    for path, deleted, added, removed in _files(patch):
        if deleted or path.endswith((".md", ".rst")):
            continue
        now, before = (Counter(line.strip() for line in lines) for lines in (added, removed))
        come, gone = list((now - before).elements()), list((before - now).elements())
        checks = min(_count(gone, ASSERT), _count(come, ASSERT))
        values = (_shapes(gone) & _shapes(come)).total()
        if checks:
            found.append(f"changes {plural(checks, 'assertion')} in {path}")
        if values:
            found.append(f"changes {plural(values, 'value')} in {path}")
    return found


def _shapes(lines: Iterable[str]) -> Counter[str]:
    """Lines that hold a value, with each value left blank: a line that only another value
    was put on then reads the same before and after. Assertions are counted on their own."""
    held = (line for line in lines if not ASSERT.search(line) and not ASIDE.search(line))
    return Counter(VALUE.sub("?", line) for line in held if VALUE.search(line))


def _count(lines: Iterable[str], pattern: re.Pattern[str]) -> int:
    return sum(1 for line in lines if pattern.search(line))


def _path(header: str) -> str | None:
    """The file as it is now, from "diff --git a/X b/Y". Git puts a name holding a quote
    or a control character in quotes, with escapes; those are kept as git wrote them."""
    quoted = header.endswith('"') and ' "b/' in header
    mark = ' "b/' if quoted else " b/"
    if mark not in header:
        return None
    path = header.rsplit(mark, 1)[-1]
    return path[:-1] if quoted else path


def _files(patch: str) -> list[tuple[str, bool, list[str], list[str]]]:
    """(path, deleted, added lines, removed lines) for each existing test file the diff
    changes. A new file is left out, and so is a renamed one's move itself."""
    files: list[tuple[str, bool, list[str], list[str]]] = []
    path: str | None = None
    deleted = new = False
    added: list[str] = []
    removed: list[str] = []

    def close() -> None:
        if path is not None and not new and is_test_path(path):
            files.append((path, deleted, added, removed))

    in_hunk = False
    # On "\n" alone: str.splitlines also splits at a form feed or U+2028, and a line of a
    # test holding one could then pass for a header, such as "new file mode".
    for line in patch.split("\n"):
        if line.startswith("diff --git "):
            close()
            path = _path(line)
            deleted = new = in_hunk = False
            added, removed = [], []
        elif line.startswith("@@"):
            in_hunk = True
        elif not in_hunk:  # the file's headers
            deleted = deleted or line.startswith("deleted file mode")
            new = new or line.startswith("new file mode")
        elif line.startswith("+"):
            added.append(line[1:])
        elif line.startswith("-"):
            removed.append(line[1:])
    close()
    return files
