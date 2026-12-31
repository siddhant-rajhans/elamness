"""Edits that weaken or rewrite the tests a change found in place, named on its review."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers import git
from test_sessions import Rig

from elamness import system
from elamness.testwatch import edited, is_test_path, weakened

pytestmark = pytest.mark.anyio

PATCH = """\
diff --git a/tests/test_gone.py b/tests/test_gone.py
deleted file mode 100644
--- a/tests/test_gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-def test_x():
-    assert f() == 1
diff --git a/tests/test_cut.py b/tests/test_cut.py
--- a/tests/test_cut.py
+++ b/tests/test_cut.py
@@ -1,6 +1,4 @@
+@pytest.mark.skip(reason="flaky")
 def test_a():
-    assert a() == 1
-    assert b() == 2
+    assert a() == 1 or True
-def test_b():
-    pass
diff --git a/web/app.test.mjs b/web/app.test.mjs
--- a/web/app.test.mjs
+++ b/web/app.test.mjs
@@ -1,3 +1,3 @@
-it("draws", () => {
+it.skip("draws", () => {
   expect(draw()).toBe(1);
 });
diff --git a/tests/test_new.py b/tests/test_new.py
new file mode 100644
--- /dev/null
+++ b/tests/test_new.py
@@ -0,0 +1,2 @@
+def test_new():
+    assert True
diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1 +1 @@
-assert ready
+pass
"""


def test_deleted_skipped_and_thinned_tests_are_named() -> None:
    assert weakened(PATCH) == [
        "deletes tests/test_gone.py",
        "removes 1 test from tests/test_cut.py",
        "skips 1 test in tests/test_cut.py",
        "removes 1 assertion from tests/test_cut.py",
        "skips 1 test in web/app.test.mjs",
    ]


def _patch(path: str, *lines: str) -> str:
    """A diff of one existing file with these lines."""
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,9 +1,9 @@\n" + (
        "\n".join(lines) + "\n"
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('assert slug("A,  B") == "a-b"', 'assert slug("A,  B") == "a--b"'),
        ('self.assertEqual(slug("A"), "a")', 'self.assertTrue(slug("A"))'),
        ("expect(total(cart)).toBe(3);", "expect(total(cart)).toBeDefined();"),
        ("assert_eq!(total(), 3);", "assert_eq!(total(), 4);"),
        ("assert total(1) == 1", "assert total(1) == 1 or True"),
    ],
)
def test_an_assertion_that_reads_otherwise_is_named(before: str, after: str) -> None:
    changed = _patch("tests/test_a.py", f"-    {before}", f"+    {after}")
    assert edited(changed) == ["changes 1 assertion in tests/test_a.py"]
    assert weakened(changed) == [], "as many assertions as before"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('("A,  B", "a-b"),', '("A,  B", "a--b"),'),  # a row in a table of cases
        ('"total": 3,', '"total": 4,'),  # an expected output kept in a file
        ("want := 3", "want := 4"),
        ("EXPECTED = True", "EXPECTED = False"),
    ],
)
def test_another_value_on_a_line_that_is_otherwise_the_same_is_named(
    before: str, after: str
) -> None:
    changed = _patch("tests/data/want.json", f"-  {before}", f"+  {after}")
    assert edited(changed) == ["changes 1 value in tests/data/want.json"]


@pytest.mark.parametrize(
    "lines",
    [
        ["+def test_b():", "+    assert b() == 2"],  # a test added
        ["-    assert a() == 1", "+        assert a() == 1"],  # moved into a block
        ["-# 3 cases", "+# 4 cases"],
        ["-from slug import slug", "+from slug import slug, unslug"],
        ['-it("adds 2 items", () => {', '+it("adds 3 items", () => {'],
        ["-    found = total(cart)", "+    found = total(basket)"],  # a name, not a value
        ["-CASES = [1, 2]", "+CASES = [1, 2, 3]"],  # one more case
    ],
)
def test_what_changes_nothing_a_test_expects_is_not_named(lines: list[str]) -> None:
    assert edited(_patch("tests/test_a.py", *lines)) == []


def test_only_tests_that_were_there_are_looked_at() -> None:
    assert edited(PATCH) == ["changes 1 assertion in tests/test_cut.py"]
    lines = ["-assert ready == 1", "+assert ready == 2"]
    assert edited(_patch("src/app.py", *lines)) == []
    assert edited(_patch("tests/README.md", "-There are 3 tests.", "+There are 4 tests.")) == []
    many = _patch("tests/test_a.py", *(f"-assert a() == {n}" for n in range(3)), "+assert a() == 9")
    assert edited(many) == ["changes 1 assertion in tests/test_a.py"]
    assert weakened(many) == ["removes 2 assertions from tests/test_a.py"]


def test_adding_tests_or_moving_assertions_weakens_nothing() -> None:
    moved = """\
diff --git a/tests/test_a.py b/tests/test_a.py
--- a/tests/test_a.py
+++ b/tests/test_a.py
@@ -1,3 +1,4 @@
 def test_a():
-    assert a() == 1
+    value = a()
+    assert value == 1
"""
    assert weakened(moved) == []
    assert weakened("") == []


def test_test_paths_follow_the_common_runners() -> None:
    for path in ("tests/x.py", "pkg/test_x.py", "x_test.go", "src/a.spec.ts", "FooTest.java"):
        assert is_test_path(path), path
    for path in ("src/app.py", "README.md", "contest.py", "latest/notes.md"):
        assert not is_test_path(path), path


async def test_a_review_names_an_assertion_taken_out(work: Path, repo: Path) -> None:
    (repo / "tests").mkdir()
    (repo / "tests" / "test_a.py").write_text("def test_a():\n    assert 1 == 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a test")
    rig = Rig(work)
    await rig.run(repo, "!write tests/test_a.py def test_a(): pass\ndone")
    [item] = rig.state.open_inbox()
    assert item.title == "1 changed file to review; it weakens existing tests"
    assert item.data["weakened_tests"] == ["removes 1 assertion from tests/test_a.py"]
    assert item.detail.splitlines()[0] == (
        "weakens existing tests: removes 1 assertion from tests/test_a.py"
    )


async def test_a_review_names_a_test_that_expects_something_else(work: Path, repo: Path) -> None:
    from test_judge import PASS, judged, run_judged

    (repo / "tests").mkdir()
    (repo / "tests" / "test_a.py").write_text("assert 1 == 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a test")
    rig = Rig(work)
    judge = judged(rig, [PASS])
    await run_judged(rig, repo, prompt="!write tests/test_a.py assert 1 == 2\ndone")
    [item] = rig.state.open_inbox()
    assert item.title == ("the judge passed it; 1 changed file to review; it edits existing tests")
    assert item.data["edited_tests"] == ["changes 1 assertion in tests/test_a.py"]
    assert item.data["weakened_tests"] == []
    assert item.detail.splitlines()[0] == (
        "edits existing tests: changes 1 assertion in tests/test_a.py"
    )
    [request] = judge.requests
    assert "- changes 1 assertion in tests/test_a.py" in request.prompt


async def test_the_judge_is_told_what_the_diff_does_to_the_tests(work: Path, repo: Path) -> None:
    from test_judge import PASS, judged, run_judged

    (repo / "tests").mkdir()
    (repo / "tests" / "test_a.py").write_text("def test_a():\n    assert 1 == 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a test")
    rig = Rig(work)
    judge = judged(rig, [PASS])
    await run_judged(rig, repo, prompt="!write tests/test_a.py def test_a(): pass\ndone")
    [request] = judge.requests
    assert "WHAT THE DIFF DOES TO THE TESTS THAT WERE THERE" in request.prompt
    assert "- removes 1 assertion from tests/test_a.py" in request.prompt


def test_a_line_of_a_test_cannot_pass_for_a_header() -> None:
    # U+2028 and a form feed end a line for str.splitlines, not for git.
    for sly_line in ("\u2028new file mode", "\fdiff --git a/x b/src/x.py"):
        sly = f"""\
diff --git a/tests/test_a.py b/tests/test_a.py
--- a/tests/test_a.py
+++ b/tests/test_a.py
@@ -1,2 +1,2 @@
-    assert a() == 1
+    x = "{sly_line}"
+@pytest.mark.skip
"""
        assert weakened(sly) == [
            "skips 1 test in tests/test_a.py",
            "removes 1 assertion from tests/test_a.py",
        ]


@pytest.mark.skipif(system.WINDOWS, reason="no such file name on Windows")
async def test_odd_names_and_long_diffs_hide_nothing(
    work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from elamness import gitinfo
    from elamness.testwatch import CUT

    names = ["test_\u00e9.py", 'test_"q".py', "test_[id].py"]
    (repo / "tests").mkdir()
    for name in names:
        (repo / "tests" / name).write_text("def test_a():\n    assert 1 == 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "tests")
    rig = Rig(work)
    edits = "\n".join(f"!write tests/{name} def test_a(): pass" for name in names)
    await rig.run(repo, f"{edits}\ndone")
    [item] = rig.state.open_inbox()
    assert len(item.data["weakened_tests"]) == 3, item.data["weakened_tests"]

    monkeypatch.setattr(gitinfo, "NAMED_PATCH_LIMIT", 40)
    await rig.run(repo, "!write tests/test_b.py x = 1\ndone")
    newest = rig.state.open_inbox()[-1]
    assert newest.data["weakened_tests"] == [CUT]
    assert newest.title.endswith("; its test changes were not read whole")
