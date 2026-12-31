"""Finding past tasks that can be run again, and the copy each such run works in.

The sessions are real ones of the scripted agent; what is asked here is what Elamness makes of
them afterwards.
"""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from typing import Any

import pytest
from helpers import git, link_to_folder
from test_check import A_SANDBOX, plain
from test_judge import settle
from test_saved_rules import worktree
from test_sessions import Rig, until
from test_skills import skill

from elamness import pasttasks, sandbox, skills, system
from elamness.agents.base import SkillPlaces
from elamness.errors import ElamError

pytestmark = pytest.mark.anyio

WORK = "!write done.txt yes\ndone"
# Fails, and says what makes it pass, which the scripted agent then does.
FAIL_ONCE = "echo '!write done.txt ok'; test -f done.txt"
CLAUDE = SkillPlaces(".claude/skills", (), beside=True, switches=True)
CODEX = SkillPlaces(".agents/skills", (), needs_git=True)


@pytest.fixture(autouse=True)
def a_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "_detected", A_SANDBOX)


async def past(rig: Rig, cwd: Path, prompt: str = WORK, **options: Any) -> str:
    """Do a task with a check, to its end."""
    options.setdefault("check", plain("test -f done.txt"))
    first = rig.manager.start(harness="mock", prompt=prompt, cwd=cwd, **options)
    await settle(rig)
    return first


def task_of(rig: Rig, session_id: str) -> dict[str, Any]:
    return pasttasks.describe(rig.state, rig.state.sessions[session_id])


def objects(work: Path) -> Path:
    return work.parent / "objects"


def made(work: Path, task: dict[str, Any], tree: str | None = None) -> pasttasks.Copy:
    count = len(list(work.parent.glob("copies/*")))
    return pasttasks.make(
        task, tree or task["tree"], objects(work), work.parent / "copies" / f"cp_{count}"
    )


# ---------------------------------------------------------------- finding them


async def test_a_conversation_with_a_check_is_a_task(work: Path, repo: Path) -> None:
    rig = Rig(work)
    root = await past(rig, repo, "do it", check=plain(FAIL_ONCE, timeout=60), model="mock-large")
    first, second = sorted(rig.state.sessions.values(), key=lambda one: one.created_seq)
    task = task_of(rig, root)

    assert (task["session_id"], task["prompt"]) == (root, "do it")
    assert (task["harness"], task["model"]) == ("mock", "mock-large")
    assert (task["check"]["command"], task["check"]["timeout"]) == (FAIL_ONCE, 60)
    assert first.check and first.check["send_backs"] == 3
    assert task["check"]["send_backs"] == 0, "a run passes at its first try or it does not"
    assert (task["tree"], task["head"]) == (first.tree_before, first.head)
    assert (task["inside"], task["name"], task["plain"]) == (".", "repo", False)
    assert (task["solved"], task["tries"], task["helped"]) == (second.tree_checked, 2, 0)
    assert task["seconds"] is not None and task["seconds"] >= 0
    assert pasttasks.find(rig.state, str(repo)) == [task]
    assert json.loads(json.dumps(task)) == task, "it can be written to the log as it is"


async def test_a_task_that_never_passed_is_one_too(work: Path, repo: Path) -> None:
    rig = Rig(work)
    root = await past(rig, repo, "try it", check=plain("test -f done.txt", send_backs=0))
    task = task_of(rig, root)
    assert (task["solved"], task["tries"], task["helped"]) == (None, None, 0)


async def test_what_the_person_added_before_it_passed_is_counted(work: Path, repo: Path) -> None:
    rig = Rig(work)
    root = await past(rig, repo, "try it", check=plain("test -f done.txt", send_backs=0))
    [item] = rig.state.open_inbox()
    rig.manager.resolve_inbox(item.id, "send_back", note="!write done.txt yes")
    await settle(rig)
    task = task_of(rig, root)
    assert (task["tries"], task["helped"]) == (2, 1)


async def test_a_task_knows_the_persons_folder_and_where_in_it_it_ran(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    (repo / "app").mkdir()
    (repo / "app" / "x.txt").write_text("x\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "second")
    own = worktree(rig, repo, "a")
    in_place = await past(rig, repo / "app")
    apart = await past(rig, own / "app", "!write done.txt no\ndone", workspace_id="ws_a")

    assert [task_of(rig, one)["inside"] for one in (in_place, apart)] == ["app", "app"]
    assert task_of(rig, apart)["name"] == "repo", "not the workspace's own name"
    found = pasttasks.find(rig.state, str(repo))
    assert {task["session_id"] for task in found} == {in_place, apart}
    assert pasttasks.find(rig.state, str(work)) == []


async def test_the_most_telling_task_comes_first_and_the_same_one_once(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)

    async def do(prompt: str, check: dict[str, Any]) -> str:
        found = await past(rig, repo, prompt, check=check)
        (repo / "done.txt").unlink(missing_ok=True)
        return found

    unsolved = await do("never", plain("test -f done.txt", send_backs=0))
    at_once = await do(WORK, plain("test -f done.txt"))
    second_try = await do("second", plain(FAIL_ONCE))
    again = await do(WORK, plain("test -f done.txt"))
    found = [task["session_id"] for task in pasttasks.find(rig.state, str(repo))]
    assert found == [second_try, again, unsolved]
    assert at_once not in found


async def test_the_same_words_in_another_folder_of_the_project_are_another_task(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    for name in ("app", "lib"):
        (repo / name).mkdir()
        (repo / name / "x.txt").write_text("x\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "second")
    in_app = await past(rig, repo / "app")
    (repo / "app" / "done.txt").unlink()
    in_lib = await past(rig, repo / "lib")
    found = [task["session_id"] for task in pasttasks.find(rig.state, str(repo))]
    assert found == [in_lib, in_app]


async def test_a_rule_is_kept_without_the_path_of_the_folder_it_was_in(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    own = worktree(rig, repo, "a")
    rule = f"Edit(/{system.rule_path(str(own.resolve()))}/src/**)"
    root = await past(rig, own, workspace_id="ws_a", allow_tools=[rule, "Bash(ls:*)"])
    rules = task_of(rig, root)["allow_tools"]
    assert "Bash(ls:*)" in rules
    assert not [one for one in rules if "ws_a" in one], rules


async def test_why_a_conversation_cannot_be_run_again(work: Path, repo: Path) -> None:
    rig = Rig(work)
    root = rig.state.sessions[await past(rig, repo)]
    for change, why in (
        ({"check": None}, "there was no check"),
        ({"role": "judge"}, "a judge only reads"),
        ({"trial_id": "trl_1"}, "itself a run of a trial"),
        ({"copies_deleted_at": "2026-12-31T00:00:00Z"}, "has deleted its copies"),
        ({"tree_before": None}, "no copy of the folder as it was"),
        ({"head": None}, "no commit yet"),
        ({"cwd": str(work)}, "cannot be told where in the project"),
    ):
        with pytest.raises(ElamError, match=why):
            pasttasks.describe(rig.state, dataclasses.replace(root, **change))


async def test_why_the_others_in_a_folder_cannot_be_is_counted(work: Path, repo: Path) -> None:
    rig = Rig(work)
    await past(rig, repo)
    for _ in range(2):
        await past(rig, repo, "no check", check=None)
    old = rig.state.sessions[await past(rig, repo, "long ago")]
    old.copies_deleted_at = "2026-12-31T00:00:00Z"
    found = list(pasttasks.others(rig.state, str(repo)).items())
    assert [count for _, count in found] == [2, 1]
    assert "was no check" in found[0][0] and "has deleted its copies" in found[1][0]
    assert pasttasks.others(rig.state, str(work)) == {}


async def test_a_folders_name_becomes_one_that_means_nothing_in_a_rule(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    odd = work / ("my (odd) app!" if system.WINDOWS else "my (odd) *app*")
    odd.mkdir()
    git(odd, "init", "-q")
    git(odd, "commit", "-q", "--allow-empty", "-m", "first")
    assert task_of(rig, await past(rig, odd))["name"] == "my-odd-app"
    named = work / "beside"
    named.mkdir()
    assert task_of(rig, await past(rig, named))["name"] == "project"


# ------------------------------------------------------------------ their copies


async def test_a_copy_is_the_project_as_it_was_and_not_a_line_newer(work: Path, repo: Path) -> None:
    rig = Rig(work)
    (repo / "notes.txt").write_text("not committed\n")
    root = await past(rig, repo)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "the solution")
    task = task_of(rig, root)
    copy = made(work, task)

    assert (copy.top.name, copy.cwd, copy.top.parent) == ("repo", copy.top / ".", copy.place)
    assert (copy.top / "notes.txt").read_text() == "not committed\n"
    assert not (copy.top / "done.txt").exists()
    assert git(copy.top, "log", "--format=%s").split("\n") == ["first", ""]
    assert git(copy.top, "status", "--porcelain") == "?? notes.txt\n"
    assert copy.beside.is_dir() and not list(copy.beside.iterdir())
    solved = made(work, task, task["solved"])
    assert (solved.top / "done.txt").read_text() == "yes\n"


async def test_a_copy_of_a_folder_that_was_in_no_repository(work: Path) -> None:
    rig = Rig(work)
    folder = work / "notes"
    folder.mkdir()
    (folder / "a.txt").write_text("a\n")
    task = task_of(rig, await past(rig, folder))
    assert task["plain"]
    copy = made(work, task)
    assert sorted(path.name for path in copy.top.iterdir()) == ["a.txt"]


async def test_a_copy_without_the_folder_the_task_ran_in_is_refused(work: Path, repo: Path) -> None:
    rig = Rig(work)
    (repo / "empty").mkdir()  # git keeps no empty folder, so a copy has none either
    task = task_of(rig, await past(rig, repo / "empty", check=plain("test -f done.txt")))
    with pytest.raises(ElamError, match="does not have the folder it ran in"):
        made(work, task)
    assert not list((work.parent / "copies").iterdir()), "nothing is left of it"


async def frozen(rig: Rig, repo: Path, commit: bool = True) -> dict[str, Any]:
    """A task in the repository as it is now."""
    if commit:
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "with a skill")
    return task_of(rig, await past(rig, repo))


def without(work: Path, task: dict[str, Any], where: str = ".claude/skills") -> pasttasks.Copy:
    copy = made(work, task)
    pasttasks.take_out(copy, task, task["tree"], objects(work), "tidy", where)
    return copy


@pytest.mark.parametrize("committed", [True, False])
async def test_the_projects_own_copy_of_the_skill_is_taken_out(
    work: Path, repo: Path, committed: bool
) -> None:
    rig = Rig(work)
    skill(repo / ".claude" / "skills")
    skill(repo / ".claude" / "skills", name="other")
    skill(repo / "app" / ".claude" / "skills")  # some agents look there as well
    task = await frozen(rig, repo, commit=committed)
    copy = without(work, task)
    assert not list(copy.top.rglob("tidy"))
    assert (copy.top / ".claude" / "skills" / "other" / "SKILL.md").is_file()
    said = git(copy.top, "status", "--porcelain", "--untracked-files=all")
    assert "tidy" not in said, "git does not say that something was deleted"
    assert list((repo / ".claude" / "skills").iterdir()), "the person's own is left alone"


async def test_one_that_goes_by_the_name_in_its_file_is_taken_out_too(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    skill(repo / ".claude" / "skills").rename(repo / ".claude" / "skills" / "folder-name")
    copy = without(work, await frozen(rig, repo))
    assert not list((copy.top / ".claude" / "skills").glob("*"))


async def test_a_folder_of_skills_that_is_a_link_is_followed_inside_the_project(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    skill(repo / ".agents" / "skills")
    (repo / ".claude").mkdir()
    link_to_folder(repo / ".claude" / "skills", Path("..") / ".agents" / "skills")
    copy = without(work, await frozen(rig, repo))
    assert not (copy.top / ".agents" / "skills" / "tidy").exists()
    assert git(copy.top, "status", "--porcelain") == ""


async def test_a_folder_of_skills_outside_the_project_is_refused(work: Path, repo: Path) -> None:
    rig = Rig(work)
    outside = skill(work / "shared")
    (repo / ".claude").mkdir()
    link_to_folder(repo / ".claude" / "skills", work / "shared")
    task = await frozen(rig, repo)
    with pytest.raises(ElamError, match="leads out of the project"):
        without(work, task)
    assert (outside / "SKILL.md").is_file()


@pytest.mark.parametrize("places", [CLAUDE, CODEX])
async def test_the_skill_is_put_where_the_agent_finds_it(
    work: Path, repo: Path, tmp_path: Path, places: SkillPlaces
) -> None:
    rig = Rig(work)
    task = await frozen(rig, repo, commit=False)
    source = skills.place(skills.read(skill(tmp_path / "given")), tmp_path / "kept")
    copy = made(work, task)
    pasttasks.give(copy, task, source, places)
    home = copy.beside if places.beside else copy.top
    assert (home / places.project / "tidy" / "SKILL.md").is_file()
    assert git(copy.top, "status", "--porcelain") == "", "it is no part of the run's work"


async def test_a_skill_goes_into_a_folder_of_no_repository(work: Path, tmp_path: Path) -> None:
    rig = Rig(work)
    folder = work / "notes"
    folder.mkdir()
    task = task_of(rig, await past(rig, folder))
    source = skills.place(skills.read(skill(tmp_path / "given")), tmp_path / "kept")
    copy = made(work, task)
    pasttasks.give(copy, task, source, SkillPlaces(".agents/skills", ()))
    assert (copy.top / ".agents" / "skills" / "tidy" / "SKILL.md").is_file()


# ------------------------------------------------- the tests that the work came with


@pytest.fixture
def with_tests(repo: Path) -> Path:
    (repo / "tests").mkdir()
    (repo / "tests" / "old.sh").write_text("true\n")
    (repo / "tests" / "gone.sh").write_text("true\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "tests")
    return repo


async def solved_with_tests(rig: Rig, repo: Path) -> dict[str, Any]:
    """A task whose work changed one test, added one, deleted one, and changed the code."""
    lines = [
        "!write done.txt yes",
        "!write tests/old.sh test -f done.txt",
        "!write tests/deep/new.sh test -s done.txt",
        "!waitfor go.txt",
        "done",
    ]
    first = rig.manager.start(
        harness="mock", prompt="\n".join(lines), cwd=repo, check=plain("test -f done.txt")
    )
    await until((repo / "tests" / "deep" / "new.sh").exists)
    (repo / "tests" / "gone.sh").unlink()
    (repo / "tests" / "deep" / "new.sh").chmod(0o755)
    (repo / "go.txt").write_text("go\n")
    await settle(rig)
    return task_of(rig, first)


async def test_the_tests_that_the_work_came_with_are_put_into_a_copy(
    work: Path, with_tests: Path, tmp_path: Path
) -> None:
    rig = Rig(work)
    task = await solved_with_tests(rig, with_tests)
    kept = tmp_path / "tests"
    found = pasttasks.save_tests(task, objects(work), kept)
    assert sorted(found) == ["tests/deep/new.sh", "tests/gone.sh", "tests/old.sh"]
    held = sorted(path.relative_to(kept).as_posix() for path in kept.rglob("*.sh"))
    assert held == ["tests/deep/new.sh", "tests/old.sh"], "no code, and none that was deleted"

    copy = made(work, task)
    (copy.top / "tests" / "old.sh").write_text("what the run made of it\n")
    (copy.top / "tests" / "own.sh").write_text("a test of its own\n")
    pasttasks.put_tests(kept, found, copy.top)
    assert (copy.top / "tests" / "old.sh").read_text() == "test -f done.txt\n"
    assert (copy.top / "tests" / "deep" / "new.sh").read_text() == "test -s done.txt\n"
    if os.name != "nt":
        assert (copy.top / "tests" / "deep" / "new.sh").stat().st_mode & 0o111
        assert not (copy.top / "tests" / "old.sh").stat().st_mode & 0o111
    assert not (copy.top / "tests" / "gone.sh").exists()
    assert (copy.top / "tests" / "own.sh").exists()
    assert not (copy.top / "done.txt").exists(), "how it was solved is not brought along"


async def test_putting_tests_into_a_copy_follows_no_link_that_a_run_made(
    work: Path, with_tests: Path, tmp_path: Path
) -> None:
    rig = Rig(work)
    task = await solved_with_tests(rig, with_tests)
    kept = tmp_path / "tests"
    found = pasttasks.save_tests(task, objects(work), kept)
    outside = tmp_path / "outside"
    (outside / "deep").mkdir(parents=True)
    for name in ("old.sh", "gone.sh", "deep/new.sh"):
        (outside / name).write_text("mine\n")

    whole, one = made(work, task), made(work, task)
    for path in list((whole.top / "tests").iterdir()):
        path.unlink()
    (whole.top / "tests").rmdir()
    link_to_folder(whole.top / "tests", outside)
    (one.top / "tests" / "old.sh").unlink()
    link_to_folder(one.top / "tests" / "old.sh", outside / "old.sh")
    (one.top / "tests" / "deep").write_text("a file where a folder has to be\n")
    for copy in (whole, one):
        pasttasks.put_tests(kept, found, copy.top)
        assert (copy.top / "tests" / "old.sh").read_text() == "test -f done.txt\n"
        assert (copy.top / "tests" / "deep" / "new.sh").is_file()
        assert not (copy.top / "tests").is_symlink()
        assert not (copy.top / "tests" / "old.sh").is_symlink()
    assert {path.read_text() for path in outside.rglob("*.sh")} == {"mine\n"}
    assert (outside / "gone.sh").exists()


async def test_work_that_came_with_no_tests_brings_none(
    work: Path, repo: Path, tmp_path: Path
) -> None:
    rig = Rig(work)
    task = task_of(rig, await past(rig, repo))
    assert pasttasks.save_tests(task, objects(work), tmp_path / "tests") == []
    assert not (tmp_path / "tests").exists()


# -------------------------------------------------------------- what is left of one


async def test_only_the_small_repository_of_a_copy_is_left(
    work: Path, repo: Path, tmp_path: Path
) -> None:
    rig = Rig(work)
    copy = made(work, task_of(rig, await past(rig, repo)))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mine.txt").write_text("mine\n")
    (copy.top / "deep" / "er").mkdir(parents=True)
    link_to_folder(copy.top / "deep" / "link", outside)
    link_to_folder(copy.top / "link", outside)
    link_to_folder(copy.place / "link", outside)
    (copy.beside / "x.txt").write_text("x\n")
    pasttasks.strip(copy.place)
    assert [path.name for path in copy.place.iterdir()] == ["repo"]
    assert [path.name for path in copy.top.iterdir()] == [".git"]
    assert git(copy.top, "log", "--format=%s") == "first\n"
    assert (outside / "mine.txt").read_text() == "mine\n"
    pasttasks.strip(copy.place)  # and again, after a restart


async def test_a_copy_whose_repository_is_a_link_is_deleted_and_the_link_not_followed(
    work: Path, repo: Path, tmp_path: Path
) -> None:
    rig = Rig(work)
    copy = made(work, task_of(rig, await past(rig, repo)))
    (copy.top / ".git").rename(tmp_path / "elsewhere")
    link_to_folder(copy.top / ".git", tmp_path / "elsewhere")
    pasttasks.strip(copy.place)
    assert not copy.place.exists()
    assert (tmp_path / "elsewhere" / "HEAD").is_file()


async def test_nothing_is_left_of_the_copy_of_a_folder_in_no_repository(work: Path) -> None:
    rig = Rig(work)
    folder = work / "notes"
    folder.mkdir()
    copy = made(work, task_of(rig, await past(rig, folder)))
    pasttasks.strip(copy.place)
    assert not copy.place.exists()
    pasttasks.strip(copy.place)
