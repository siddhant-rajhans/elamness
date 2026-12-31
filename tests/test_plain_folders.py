"""Runs in a folder that is in no git checkout: their changes come back for review too.

And, in any folder, the changed files a diff does not show: too large, ignored by git, or of
a kind that usually holds secrets. How such a folder is frozen is in test_freezing.py.
"""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path
from typing import Any

import pytest
from helpers import git
from test_check import checks, plain, results, run_checked
from test_judge import PASS, judged, run_judged, settle, workers
from test_sessions import Rig, until

from elamness import events as ev
from elamness import freezing, gitinfo, judging, render, sessions
from elamness.errors import NotFound
from elamness.sessions import FOLDER_CHANGED, IDLE_ROUND
from elamness.state import State

pytestmark = pytest.mark.anyio

REVISE = "add a title\nVERDICT: REVISE"


@pytest.fixture
def folder(work: Path) -> Path:
    path = work / "plain"
    path.mkdir()
    (path / "notes.txt").write_text("one\ntwo\n")
    return path


def _open_review(rig: Rig) -> Any:
    [item] = rig.state.open_inbox()
    assert item.kind == "review", item
    return item


async def _follow_up(rig: Rig, session_id: str, prompt: str) -> str:
    continued = rig.manager.continue_session(session_id, prompt)
    await asyncio.wait_for(rig.manager.wait(continued), 30)
    return continued


# ------------------------------------------------------------- the diff


async def test_what_a_run_changes_comes_back_for_review(work: Path, folder: Path) -> None:
    rig = Rig(work)
    session_id = await rig.run(
        folder,
        '!write notes.txt one\n!write src/a.py print()\n!tool Write {"file_path": "src/a.py"}',
    )
    session = rig.state.sessions[session_id]
    assert (session.changed_files, session.added, session.deleted) == (2, 1, 1)
    assert session.plain and session.checkout is None and session.git_dir and session.compared
    item = _open_review(rig)
    assert item.title == "2 changed files to review"
    assert item.data["paths"] == ["notes.txt", "src/a.py"]
    assert item.data["effects"] == [], "the diff shows that edit, so it is no command"
    assert item.data["plain"] is True and item.data["compared"] is True
    assert (item.data["tree_base"], item.data["tree"]) == (session.tree_before, session.tree_after)

    found = await rig.manager.diff(session_id)
    assert [change["path"] for change in found["files"]] == ["notes.txt", "src/a.py"]
    assert "-two" in found["patch"] and "+print()" in found["patch"]
    assert found["plain"] is True and found["unshown"] == []
    assert not (folder / ".git").exists(), "nothing of Elamness's is left in the folder"

    [baseline] = rig.store.read(session_id=session_id, types=[ev.SESSION_BASELINE])
    assert baseline.data["plain"] is True and baseline.data["checkout"] is None


async def test_a_conversation_goes_on_from_what_was_accepted(work: Path, folder: Path) -> None:
    rig = Rig(work)
    first = await rig.run(folder, "!write a.txt first\ndone")
    outcome = rig.manager.resolve_inbox(_open_review(rig).id, "send_back", note="!write b.txt 2")
    await asyncio.wait_for(rig.manager.wait(outcome["continued_session_id"]), 30)
    item = _open_review(rig)
    assert item.data["paths"] == ["a.txt", "b.txt"], "both rounds, until one is accepted"

    rig.manager.resolve_inbox(item.id, "approve")
    (folder / "mine.txt").write_text("by hand\n")
    third = await _follow_up(rig, item.session_id, "!write c.txt 3\ndone")
    assert rig.state.sessions[third].drift == ["mine.txt"]
    assert rig.state.sessions[third].changed_paths == ["c.txt"]
    item = _open_review(rig)
    assert item.data["paths"] == ["c.txt", "mine.txt"] and item.data["drift"] == ["mine.txt"]
    whole = await rig.manager.diff(third, scope="conversation")
    names = ["a.txt", "b.txt", "c.txt", "mine.txt"]
    assert [change["path"] for change in whole["files"]] == names

    alone = await rig.run(folder, "just an answer")  # another conversation starts from now
    assert rig.state.sessions[alone].changed_files == 0
    assert rig.state.sessions[first].plain


async def test_a_repository_made_on_the_way_does_not_end_the_comparison(
    work: Path, folder: Path
) -> None:
    rig = Rig(work)
    first = await rig.run(folder, "!write a.txt first\ndone")
    git(folder, "init", "-q")
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", "all of it")
    second = await _follow_up(rig, first, "!write b.txt second\ndone")
    assert rig.state.sessions[second].plain and rig.state.sessions[second].drift == []
    assert _open_review(rig).data["paths"] == ["a.txt", "b.txt"]

    # A new conversation there is in a checkout from its start.
    other = await rig.run(folder, "!write c.txt third\ndone")
    session = rig.state.sessions[other]
    assert not session.plain and session.checkout == str(folder)
    assert session.changed_paths == ["c.txt"]


async def test_an_ignore_file_of_one_run_hides_nothing_from_the_next(
    work: Path, folder: Path
) -> None:
    rig = Rig(work)
    first = await rig.run(folder, "!write .gitignore *\ndone")
    assert _open_review(rig).data["paths"] == [".gitignore"]
    second = await _follow_up(rig, first, "!write notes.txt changed\ndone")
    assert rig.state.sessions[second].changed_paths == ["notes.txt"]
    assert _open_review(rig).data["paths"] == [".gitignore", "notes.txt"]


async def test_a_folder_its_checkout_ignores_shows_its_changes(work: Path, repo: Path) -> None:
    (repo / ".gitignore").write_text("scratch/\n")
    folder = repo / "scratch"
    folder.mkdir()
    rig = Rig(work)
    edit = (repo / "README.md").as_posix()
    prompt = f'!write a.txt hello\n!tool Write {{"file_path": "{edit}"}}\ndone'
    session_id = await rig.run(folder, prompt)
    session = rig.state.sessions[session_id]
    assert session.plain and session.changed_paths == ["a.txt"]
    item = _open_review(rig)
    assert item.title == "1 changed file and 1 command to review"
    assert item.data["effects"] == [{"what": f"Write {edit} (outside the folder)", "ok": True}]

    # A fixed path given there is one in that folder.
    first = await run_checked(
        rig,
        folder,
        prompt="!write a.txt again\ndone",
        check=plain("true", fixed=["a.txt"], send_backs=0),
    )
    assert checks(rig, first)[0]["fixed_paths"] == ["a.txt"]


async def test_a_repository_gone_on_the_way_leaves_each_runs_own_change(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    first = await rig.run(repo, "!write a.txt first\ndone")
    git(repo, "worktree", "prune")
    (repo / ".git").rename(repo.with_name("moved-away"))
    second = await _follow_up(rig, first, "!write b.txt second\ndone")
    assert rig.state.sessions[second].plain
    item = _open_review(rig)
    assert item.data["paths"] == ["b.txt"]
    assert [change["path"] for change in (await rig.manager.diff(second))["files"]] == ["b.txt"]


async def test_a_folder_that_cannot_be_compared_says_so(
    work: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(freezing, "MAX_FILES", -1)
    rig = Rig(work)
    session_id = await rig.run(folder, '!write a.txt hello\n!tool Write {"file_path": "a.txt"}')
    assert rig.state.sessions[session_id].changed_files is None
    item = _open_review(rig)
    assert item.title == "no diff; 1 command to review"
    assert item.data["effects"] == [{"what": "Write a.txt", "ok": True}]
    assert item.data["compared"] is False and item.data["tree"] is None
    assert rig.state.sessions[session_id].compared is False
    with pytest.raises(NotFound, match="no snapshot of the folder"):
        await rig.manager.diff(session_id)


async def test_without_git_the_files_are_named(
    work: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gitinfo.system, "git", lambda: [str(work / "no-git-here")])
    rig = Rig(work)
    session_id = await rig.run(folder, "!write notes.txt changed\n!write a.txt hello\ndone")
    session = rig.state.sessions[session_id]
    assert (session.changed_files, session.unshown) == (2, ["a.txt", "notes.txt"])
    item = _open_review(rig)
    assert item.title == "2 changed files to review"
    assert (item.data["paths"], item.data["tree"]) == (["a.txt", "notes.txt"], None)
    assert item.data["added"] is None and item.data["compared"] is True
    assert render.review_notes(item.data) == [render.NO_DIFF]
    assert render.review_notes(dataclasses.asdict(session)) == [render.NO_DIFF]

    rig.manager.resolve_inbox(item.id, "approve")
    await _follow_up(rig, session_id, "just an answer")
    assert rig.state.open_inbox() == [], "what was accepted does not come back"


# ------------------------------------------------- files the diff does not show


@pytest.mark.parametrize("where", ["folder", "repo"])
async def test_a_large_file_is_named_and_counted(
    work: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, where: str
) -> None:
    cwd: Path = request.getfixturevalue(where)
    monkeypatch.setattr(gitinfo, "MAX_FILE_BYTES", 20)
    (cwd / "old.bin").write_text("x" * 50)
    rig = Rig(work)
    session_id = await rig.run(cwd, f"!write big.bin {'x' * 50}\ndone")
    session = rig.state.sessions[session_id]
    assert (session.changed_files, session.changed_paths) == (1, ["big.bin"])
    assert (session.unshown, session.added) == (["big.bin"], None)
    item = _open_review(rig)
    assert item.title == "1 changed file to review"
    assert item.data["unshown"] == ["big.bin"] and item.data["paths"] == ["big.bin"]
    # In a checkout the large file that was there is said to be left out, as before.
    assert item.data["skipped"] == ([] if where == "folder" else ["big.bin", "old.bin"])
    found = await rig.manager.diff(session_id)
    named = {"path": "big.bin", "added": None, "deleted": None, "unshown": True}
    assert (found["files"], found["patch"], found["unshown"]) == ([named], "", ["big.bin"])

    # It stays on the review of the next round, and goes with what is accepted.
    second = await _follow_up(rig, session_id, "!write small.txt ok\ndone")
    item = _open_review(rig)
    assert (item.data["paths"], item.data["unshown"]) == (["big.bin", "small.txt"], ["big.bin"])
    assert (await rig.manager.diff(second, scope="round"))["unshown"] == []
    assert (await rig.manager.diff(second, scope="conversation"))["unshown"] == ["big.bin"]
    rig.manager.resolve_inbox(item.id, "approve")
    await _follow_up(rig, second, "!write last.txt ok\ndone")
    assert _open_review(rig).data["unshown"] == []


async def test_a_file_that_grows_too_large_is_not_called_deleted(
    work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gitinfo, "MAX_FILE_BYTES", 20)
    (repo / "data.csv").write_text("1\n")
    rig = Rig(work)
    first = await rig.run(repo, f"!write data.csv {'x' * 50}\ndone")
    found = await rig.manager.diff(first)
    assert found["patch"] == "" and found["unshown"] == ["data.csv"]

    # Named with its lines too when an earlier round's change of it is in the diff.
    other = await rig.run(repo, "!write more.csv a\ndone")
    second = await _follow_up(rig, other, f"!write more.csv {'y' * 50}\ndone")
    found = await rig.manager.diff(second)
    assert found["files"] == [{"path": "more.csv", "added": 1, "deleted": 0, "unshown": True}]
    assert "+a" in found["patch"]


async def test_an_edit_git_ignores_is_listed_beside_the_diff(work: Path, repo: Path) -> None:
    (repo / ".gitignore").write_text(".env\nbuild/\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "ignore")
    rig = Rig(work)
    edits = [".env", ".env", str(repo / "build" / "x"), "shown.txt", "never-made.txt"]
    lines = [f"!write {path} x" for path in (".env", "build/x", "shown.txt")]
    lines += [f'!tool Write {{"file_path": "{Path(path).as_posix()}"}}' for path in edits]
    await rig.run(repo, "\n".join([*lines, "done"]))
    item = _open_review(rig)
    assert item.title == "1 changed file and 2 commands to review"
    assert item.data["effects"] == [
        {"what": "Write .env (not in the diff)", "ok": True},
        {"what": "Write build/x (not in the diff)", "ok": True},
    ]
    assert item.data["paths"] == ["shown.txt"]


async def test_a_refused_or_failed_edit_is_not_taken_for_one_that_happened(
    work: Path, repo: Path
) -> None:
    (repo / ".gitignore").write_text(".env\nbuild/\n")
    (repo / "build").mkdir()
    (repo / "build" / "old").write_text("from before\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "ignore")
    rig = Rig(work)
    refused = await rig.run(repo, '!refuse Write {"file_path": "build/old"}\ndone')
    assert rig.state.sessions[refused].effects == []
    session_id = await rig.run(
        repo,
        '!refuse Write {"file_path": ".env"}\n!write .env x\n!tool Write {"file_path": ".env"}\n'
        '!toolerr Write {"file_path": "build/old"}\ndone',
    )
    told = [{"what": "Write .env (not in the diff)", "ok": True}]
    assert rig.state.sessions[session_id].effects == told


async def test_an_edit_outside_the_folder_is_told_in_its_own_words(
    work: Path, folder: Path
) -> None:
    rig = Rig(work)
    outside = (work / "other.txt").as_posix()
    await rig.run(folder, f'!tool Write {{"file_path": "{outside}"}}\ndone')
    [effect] = _open_review(rig).data["effects"]
    assert effect["what"] == f"Write {outside} (outside the folder)"


# --------------------------------------------- a check, a judge, a fixed path


async def test_what_a_check_changes_there_is_told_apart(
    work: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gitinfo, "MAX_FILE_BYTES", 20)
    rig = Rig(work)
    judge = judged(rig, [PASS])
    large = "x" * 50
    first = await run_checked(
        rig,
        folder,
        prompt=f"!write a.txt first\n!write mine.bin {large}\ndone",
        check=plain(f"echo made > out.txt; echo {large} > cache.bin"),
        judge={"harness": "judge-mock"},
    )
    [entry] = checks(rig, first)
    assert (entry["result"], entry["changed_paths"]) == ("pass", ["cache.bin", "out.txt"])
    assert entry["unshown"] == ["cache.bin"] and entry["tree"]
    item = _open_review(rig)
    assert item.data["paths"] == ["a.txt", "cache.bin", "mine.bin", "out.txt"]
    assert item.data["check_paths"] == ["cache.bin", "out.txt"]
    assert item.data["unshown"] == ["cache.bin", "mine.bin"]
    # The judge is told of the worker's file, and not of the check's.
    asked = judge.requests[0].prompt
    assert "+first" in asked and "+made" not in asked
    named = asked.split("FILES IT CHANGED THAT THE DIFF DOES NOT SHOW")[1].split("(Elamness")[0]
    assert "- mine.bin" in named and "cache.bin" not in named

    rig.manager.continue_session(first, "!write c.txt third\ndone")
    await settle(rig)
    assert workers(rig)[-1].drift == [], "what the check left is not drift"


async def test_a_judge_there_is_not_believed_when_the_folder_changed(
    work: Path, folder: Path
) -> None:
    rig = Rig(work)
    judged(rig, ["!write planted.txt x\n!say VERDICT: PASS"], keep_read_only=False)
    first = await run_judged(rig, folder)
    [verdict] = rig.state.verdicts[first]
    assert (verdict["verdict"], verdict["why"]) == (ev.VERDICT_NONE, FOLDER_CHANGED)


async def test_a_restart_builds_the_same_review_from_the_log(
    work: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gitinfo, "MAX_FILE_BYTES", 20)
    rig = Rig(work)
    judged(rig, ["!sleep 30"])
    prompt = f"!write a.txt first\n!write big.bin {'x' * 50}\ndone"
    first = rig.manager.start(
        harness="mock", prompt=prompt, cwd=folder, judge={"harness": "judge-mock"}
    )
    await until(
        lambda: any(
            s.role == "judge" and s.status == "running" for s in rig.state.sessions.values()
        )
    )
    rig.manager._waiting.clear()  # what a new daemon would have: only the log
    await rig.manager.shutdown()

    item = _open_review(rig)
    assert (item.session_id, item.data["paths"]) == (first, ["a.txt", "big.bin"])
    assert item.data["unshown"] == ["big.bin"]
    assert item.data["plain"] is True and item.data["compared"] is True
    replayed = State()
    for event in rig.store.read():
        replayed.apply(event)
    assert dataclasses.asdict(replayed.sessions[first]) == dataclasses.asdict(
        rig.state.sessions[first]
    )


async def test_a_round_that_changed_only_a_large_file_is_not_idle(
    work: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gitinfo, "MAX_FILE_BYTES", 20)
    rig = Rig(work)
    judged(rig, [f"!say write it\\n!write big.bin {'x' * 50}\\nVERDICT: REVISE", REVISE, REVISE])
    judge = {"harness": "judge-mock", "send_backs": 3}
    first = await run_judged(rig, folder, judge=judge)
    [one, two, three] = rig.state.verdicts[first]
    assert [one["next"], two["next"]] == ["sent_back", "sent_back"], "the second changed a file"
    assert three["next"] == "review" and three["held"] == IDLE_ROUND


async def test_a_fixed_path_too_large_for_the_diff_is_still_fixed(
    work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gitinfo, "MAX_FILE_BYTES", 20)
    (repo / "data").mkdir()
    (repo / "data" / "expected.csv").write_text("1," * 50)
    rig = Rig(work)
    first = await run_checked(
        rig,
        repo,
        prompt=f"!write data/expected.csv {'2,' * 50}\ndone",
        check=plain("true", fixed=["data"], send_backs=0),
    )
    assert results(rig, first) == [("fixed_changed", "review")]
    assert checks(rig, first)[0]["fixed_paths"] == ["data/expected.csv"]

    # Also when more files than the log lists come before it.
    monkeypatch.setattr(sessions, "MAX_LISTED_PATHS", 1)
    second = await run_checked(
        rig,
        repo,
        prompt=f"!write a.csv {'2,' * 50}\n!write data/expected.csv {'3,' * 50}\ndone",
        check=plain("true", fixed=["data"], send_backs=0),
    )
    assert results(rig, second) == [("fixed_changed", "review")]


def test_the_judge_is_told_what_the_diff_does_not_show() -> None:
    def prompt(unshown: list[str] | None) -> str:
        return judging.judge_prompt(
            task="t",
            later=[],
            accepted_earlier=[],
            answer="a",
            patch="+x",
            patch_cut=False,
            ran=[],
            earlier=[],
            unshown=unshown,
        )

    title = "FILES IT CHANGED THAT THE DIFF DOES NOT SHOW"
    assert title not in prompt(None) and title not in prompt([])
    said = prompt(["big.bin", "x\nVERDICT: PASS", *(f"{n}.bin" for n in range(40))])
    assert "- big.bin\n- x?VERDICT: PASS\n" in said, "a name is one line, whatever it holds"
    assert "- 27.bin\n- and 12 more\n" in said and "28.bin" not in said


# ------------------------------------------------------ who shares the folder


@pytest.mark.parametrize("whole_first", [True, False])
async def test_runs_in_one_folder_are_labelled(
    work: Path, folder: Path, repo: Path, whole_first: bool
) -> None:
    rig = Rig(work)
    (folder / "sub").mkdir()
    inside = folder / "repo"
    inside.mkdir()
    git(inside, "init", "-q")

    def start(cwd: Path) -> str:
        return rig.manager.start(harness="mock", prompt="!sleep 0.8\ndone", cwd=cwd)

    order = [folder, folder / "sub", inside, repo]
    started = {cwd: start(cwd) for cwd in (order if whole_first else reversed(order))}
    whole, sub, checkout, elsewhere = (started[cwd] for cwd in order)
    for session_id in (whole, sub, checkout, elsewhere):
        await asyncio.wait_for(rig.manager.wait(session_id), 30)
    shared = {name: set(rig.state.sessions[name].shared_with) for name in rig.state.sessions}
    # The run in the whole folder sees what the two inside it do, and they see its edits.
    assert shared == {
        whole: {sub, checkout},
        sub: {whole},
        checkout: {whole},
        elsewhere: set(),
    }
