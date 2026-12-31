"""A trial of a skill: past tasks run again with it and without it, from start to verdict.

The past tasks and the runs are real sessions of the scripted agent. Its line `!skill tidy` opens
the skill when a run has it and does nothing when it has not, so what the skill's page says is
what makes the two sides of a trial differ.
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import os
import shlex
import threading
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from helpers import full, git, room
from test_check import A_SANDBOX, plain
from test_sessions import until
from test_skills import skill
from test_tasks import settle

from elamness import (
    copies,
    insights,
    pasttasks,
    sandbox,
    scorecard,
    system,
    trials,
    usage,
    words,
)
from elamness import events as ev
from elamness.agents.base import Launch, RunRequest, SkillPlaces
from elamness.agents.mock import MockAdapter
from elamness.config import Paths
from elamness.core import Core
from elamness.errors import Conflict, ElamError, NotFound
from elamness.events import Event
from elamness.state import State, TrialView

pytestmark = pytest.mark.anyio

ASK = "!skill tidy\ndone"
HELPS = "!write done.txt yes\n"
# Fails, and says what makes it pass: the scripted agent does that when it is sent back.
FAIL_ONCE = "echo '!write done.txt ok'; test -f done.txt"


@pytest.fixture(autouse=True)
def sandboxed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sandbox that is there, and commands that run with none."""
    real = sandbox.run

    async def run(argv: list[str], **options: Any) -> sandbox.SandboxResult:
        return await real(argv, **{**options, "unsandboxed": True})

    monkeypatch.setattr(sandbox, "_detected", A_SANDBOX)
    monkeypatch.setattr(sandbox, "run", run)


class Apart(MockAdapter):
    """The scripted agent, for tests in which one run differs from the next. `scripts` holds a
    script for each of the next runs of trials, in the order they start; None keeps the task's
    own. `person` is a folder of installed skills, as the agent's own would be."""

    def __init__(self, scripts: list[str | None] | None = None, person: Path | None = None) -> None:
        self.scripts = list(scripts or [])
        self.person = person
        self.requests: dict[str, RunRequest] = {}
        self._chosen: dict[str, str] = {}

    def launch(self, request: RunRequest) -> Launch:
        place = str(request.cwd)
        if request.beside or request.skills_off or f"{os.sep}cp_" in place:
            if place not in self._chosen:  # asked twice for each run; answer the same
                self.requests[place] = request
                self._chosen[place] = (self.scripts.pop(0) if self.scripts else None) or (
                    request.prompt
                )
            request = dataclasses.replace(request, prompt=self._chosen[place])
        if self.person is not None:  # every run has what is installed, unless it is off
            request = dataclasses.replace(request, beside=self.person)
        return super().launch(request)

    def skill_places(self) -> SkillPlaces:
        own = (self.person / ".claude" / "skills",) if self.person else ()
        return SkillPlaces(".claude/skills", own, beside=True, switches=True)


class Held:
    """After the next `quick` copies, each is held while it is being written, until all may go
    on. A thread cannot be stopped, so its folder must not be deleted before it has ended."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.quick = float("inf")
        self.go_on = threading.Event()
        self.writing: set[Path] = set()
        self.written = 0
        self.too_soon: list[Path] = []
        make, remove = pasttasks.make, system.remove_tree

        def held(task: Any, tree: str, objects: Path, place: Path) -> pasttasks.Copy:
            self.quick -= 1
            if self.quick >= 0:
                return make(task, tree, objects, place)
            self.writing.add(place)
            self.go_on.wait(20)
            try:
                return make(task, tree, objects, place)
            finally:
                self.written += 1
                self.writing.discard(place)

        def removed(path: Path) -> None:
            if path in self.writing:
                self.too_soon.append(path)
            remove(path)

        monkeypatch.setattr(pasttasks, "make", held)
        monkeypatch.setattr(system, "remove_tree", removed)


class Bench:
    """A core, a project in which tasks were done, and what a test does with a trial there."""

    def __init__(self, core: Core, repo: Path, shelf: Path) -> None:
        self.core = core
        self.repo = repo
        self.shelf = shelf

    async def did(self, prompt: str = ASK, check: str = FAIL_ONCE, **options: Any) -> str:
        """Do a task, and put the folder back as it was."""
        cwd = options.pop("cwd", self.repo)
        first = self.core.sessions.start(
            harness="mock",
            prompt=prompt,
            cwd=cwd,
            check=plain(check, **options.pop("more", {})),
            **options,
        )
        await settle(self.core)
        git(self.repo, "stash", "--include-untracked", "-q")
        for item in self.core.state.open_inbox():
            self.core.sessions.resolve_inbox(item.id, "dismiss")
        return first

    def skill(self, body: str = HELPS, top: str = "", name: str = "tidy") -> str:
        return str(skill(self.shelf, top, body, name))

    async def begin(self, given: str | None = None, **options: Any) -> TrialView:
        """Begin a trial, and wait until it needs somebody or is over."""
        trial_id = await self.core.trials.create(
            cwd=self.repo, skill=given or self.skill(), **options
        )
        trial = self.core.state.trials[trial_id]
        await self.rest(trial)
        return trial

    async def rest(self, trial: TrialView) -> None:
        await until(lambda: trial.id not in self.core.trials._drivers, timeout=60)
        await settle(self.core)
        await until(lambda: not self.core.trials._beside)

    async def go(self, trial: TrialView) -> None:
        self.core.trials.start(trial.id)
        await self.rest(trial)

    def said(self, trial: TrialView) -> str:
        """The trial's open item in the inbox, in full."""
        about = [
            item
            for item in self.core.state.open_inbox()
            if item.kind == "trial" and item.data["trial_id"] == trial.id
        ]
        assert [item.id for item in about] == [trial.item_id]
        [item] = about
        return f"{item.title}\n{item.detail}"

    def outcomes(self, trial: TrialView, side: str) -> list[str | None]:
        return [run["outcome"] for run in trial.runs if run["side"] == side]


@pytest.fixture
async def make_bench(tmp_path: Path, work: Path, repo: Path) -> AsyncIterator[Callable[..., Bench]]:
    made: list[Core] = []

    def make(adapter: MockAdapter | None = None, **options: Any) -> Bench:
        adapters = options.pop("adapters", {"mock": adapter or Apart()})
        core = Core(
            Paths(tmp_path / "home"),
            allowed_roots=[work],
            kill_after=0.3,
            adapters=adapters,
            **options,
        )
        made.append(core)
        return Bench(core, repo, tmp_path / "shelf")

    yield make
    for core in made:
        if core._lock_fd >= 0:
            await stop(core)


async def stop(core: Core) -> None:
    """End a core as the daemon does."""
    core.trials.stop()
    core.sessions.interrupt_all()
    await core.sessions.shutdown()
    await core.trials.shutdown()
    core.close()


# ------------------------------------------------------------------ the verdict


async def test_a_skill_that_helps(make_bench: Callable[..., Bench], repo: Path) -> None:
    bench = make_bench()
    past = await bench.did()
    before = git(repo, "status", "--porcelain"), git(repo, "log", "--all", "--format=%H")
    trial = await bench.begin()
    assert (trial.status, trial.times, len(trial.fitting())) == ("ready", 4, 1)
    assert not trial.runs, "nothing is spent before the person says yes"
    said = bench.said(trial)
    assert said.startswith("try the skill tidy: 8 runs of 1 past task\n")
    assert "The task runs 4 times with the skill and 4 times without it, by mock" in said

    await bench.go(trial)
    assert (trial.status, (trial.result or {})["word"]) == ("finished", "helped")
    assert bench.outcomes(trial, "with") == ["passed"] * 4
    assert bench.outcomes(trial, "without") == ["failed"] * 4
    said = bench.said(trial)
    assert said.startswith(
        "the skill tidy helped: 4 of 4 runs passed with it, 0 of 4 without it\n"
        "Luck alone would give a difference this large about 1 time in 35.\n"
    )
    assert "The agent opened the skill in 4 of 4 runs." in said

    # Every run was in a copy of its own, asked nobody anything, and was not sent back.
    core = bench.core
    runs = [core.state.sessions[run["session_id"]] for run in trial.runs]
    assert len({run.cwd for run in runs}) == 8
    assert {run.trial_id for run in runs} == {trial.id} and all(run.independent for run in runs)
    assert {run.folder for run in runs} == {str(repo)}
    assert len(core.state.sessions) == 8 + len(core.state.conversation(past))
    assert not [one for one in core.state.open_inbox() if one.kind != "trial"]
    order = [(run["number"], run["side"]) for run in trial.runs]
    assert order[:4] == [(1, "with"), (1, "without"), (2, "without"), (2, "with")]

    # The person's folder is as it was, and nothing of the copies' files is left.
    assert (git(repo, "status", "--porcelain"), git(repo, "log", "--all", "--format=%H")) == before
    left = [path for path in core.paths.workspaces.rglob("*") if ".git" not in path.parts]
    assert sorted({path.name for path in left if path.is_file()}) == []
    assert not list(core.paths.trials.iterdir())


async def test_a_skill_that_makes_no_difference_stops_early(
    make_bench: Callable[..., Bench],
) -> None:
    bench = make_bench()
    await bench.did("!write done.txt yes\ndone")
    trial = await bench.begin(go=True)
    assert (trial.status, (trial.result or {})["word"]) == ("finished", "no_difference")
    assert len(trial.runs) < 8 and (trial.result or {})["early"]
    said = bench.said(trial)
    assert "made no difference to rely on" in said
    assert "Every run passed on both sides: these tasks are too easy" in said
    assert f"It stopped after {len(trial.runs)} of 8 runs" in said
    assert "The agent did not open the skill in" in said


async def test_a_skill_that_hurts(make_bench: Callable[..., Bench]) -> None:
    bench = make_bench()
    await bench.did("!write done.txt yes\n!skill tidy\ndone")
    trial = await bench.begin(bench.skill("!fail it led me astray\n"), go=True)
    assert (trial.status, (trial.result or {})["word"]) == ("finished", "hurt")
    assert {run["why"] for run in trial.runs if run["side"] == "with"} == {"it led me astray"}
    assert bench.said(trial).startswith("the skill tidy hurt: 0 of 4 runs passed with it, 4 of 4")


async def test_several_tasks_need_fewer_runs_each(make_bench: Callable[..., Bench]) -> None:
    bench = make_bench()
    for number in range(3):
        await bench.did(f"!skill tidy\ntask {number}")
    trial = await bench.begin(times=2, go=True)
    assert (trial.status, len(trial.fitting()), trial.times) == ("finished", 3, 2)
    assert (trial.result or {})["word"] == "helped"
    first = [(run["task"], run["side"]) for run in trial.runs[:6]]
    assert first == [
        (1, "with"),
        (1, "without"),
        (2, "without"),
        (2, "with"),
        (3, "with"),
        (3, "without"),
    ]


# ------------------------------------------------------ what it finds out before


async def test_a_task_whose_check_passes_before_any_work_is_no_use(
    make_bench: Callable[..., Bench],
) -> None:
    bench = make_bench()
    await bench.did(check="true")
    trial = await bench.begin()
    assert (trial.status, trial.runs) == ("impossible", [])
    assert trial.why == trials.PASSES_ALREADY
    assert bench.said(trial).startswith("the skill tidy could not be tried\n")


async def test_the_tests_that_the_work_came_with_make_such_a_task_useful(
    make_bench: Callable[..., Bench], repo: Path
) -> None:
    (repo / "tests").mkdir()
    (repo / "tests" / "old.sh").write_text("true\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "tests")
    bench = make_bench()
    # The past run wrote a test beside its work, and the check runs every test there is.
    await bench.did(
        "!skill tidy\n!write tests/new.sh test -f done.txt\n!write done.txt yes\ndone",
        check="for one in tests/*.sh; do sh $one || exit 1; done",
    )
    # Now a run writes a test that says nothing, and the work itself only with the skill.
    lazy = "!skill tidy\n!write tests/new.sh true\ndone"
    apart = bench.core.adapters["mock"]
    assert isinstance(apart, Apart)
    apart.scripts = [lazy] * 8
    trial = await bench.begin(go=True)
    [task] = trial.fitting()
    assert task["tests"] == ["tests/new.sh"]
    assert task["why"] == "checked with tests/new.sh from the work that passed"
    assert (trial.status, (trial.result or {})["word"]) == ("finished", "helped")
    assert bench.outcomes(trial, "without") == ["failed"] * 4, "its own test would have passed"
    run = bench.core.state.sessions[trial.runs[0]["session_id"]]
    assert run.changed_files == 2, "what was put in for the check is not the run's work"


async def test_a_task_that_was_never_solved_can_be_used_and_says_so(
    make_bench: Callable[..., Bench],
) -> None:
    bench = make_bench()
    await bench.did("!skill tidy\nnot there yet", check="test -f done.txt", more={"send_backs": 0})
    trial = await bench.begin()
    assert trial.status == "ready"
    assert trial.fitting()[0]["why"] == trials.NEVER_SOLVED
    assert "its check never passed then" in bench.said(trial)


@pytest.mark.parametrize(
    ("output", "said"),
    [
        (
            "node:internal/modules/cjs/loader:1522\n  throw err;\n  ^\n\n"
            "Error: Cannot find module 'left-pad'\nRequire stack:\n"
            "    at x (node:internal/y:1)\n}\n\nNode.js v24.24.0\n",
            "Error: Cannot find module 'left-pad'",
        ),
        (
            "=========== ERRORS ===========\n_____ ERROR collecting test_a.py _____\n"
            "E   ModuleNotFoundError: No module named 'six'\n1 error in 0.05s\n",
            "E ModuleNotFoundError: No module named 'six'",
        ),
        ("src/a.ts(1,8): error TS2307: Cannot find module 'x'.\n", None),
        ("error[E0432]: unresolved import `x`\n --> src/a.rs:1:5\n", None),
        (
            "npm error code ENOTCACHED\nnpm error A complete log can be found in: /x\n",
            "npm error code ENOTCACHED",
        ),
        (
            "> shop@1.0.0 test\n> jest\n\nsh: jest: command not found\n",
            "sh: jest: command not found",
        ),
        ("\n", ""),
    ],
)
def test_the_line_that_says_why_a_check_failed(output: str, said: str | None) -> None:
    line = output.splitlines()[0].rstrip(".") if said is None else said
    assert trials._what_it_said(output) == line


async def test_a_task_whose_check_fails_even_on_the_work_that_passed(
    make_bench: Callable[..., Bench], repo: Path
) -> None:
    (repo / ".gitignore").write_text("installed/\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "ignore")
    (repo / "installed").mkdir()
    (repo / "installed" / "lib").write_text("a library\n")
    bench = make_bench()
    await bench.did("!write done.txt yes\ndone", check="test -f done.txt && test -f installed/lib")
    trial = await bench.begin()
    assert trial.status == "impossible"
    assert trial.why and "A copy lacks what git ignores, such as installed/" in trial.why

    ready = await bench.begin(setup="mkdir -p installed && touch installed/lib")
    assert ready.status == "ready"
    failed = await bench.begin(setup="echo no such package; exit 1")
    assert failed.status == "impossible"
    assert failed.why and "failed in a fresh copy: no such package" in failed.why

    # What the check said comes first: it may be something else that is missing.
    long = "yes all is well | head -200"
    unlucky = f"test -f installed/lib || {{ echo Error: no lib.; {long}; exit 1; }}"
    await bench.did("!write done.txt yes\nagain", check=f"test -f done.txt && {unlucky}")
    trial = await bench.begin(tasks=1)
    assert trial.tasks[0]["why"] == (
        "its check fails in a clean copy even on the work that passed then: Error: no lib. "
        "A copy lacks what git ignores, such as installed/: try again with the setup command "
        "that installs it (--setup)"
    )


async def test_what_one_copy_fetched_is_there_for_the_next(
    make_bench: Callable[..., Bench], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[Path, list[int]] = {}
    real = sandbox.run

    async def run(argv: list[str], **options: Any) -> sandbox.SandboxResult:
        done = await real(argv, **options)
        if scratch := options.get("scratch"):
            fetched = (scratch / sandbox.CACHE / "npm" / "log").read_text()
            seen.setdefault(scratch, []).append(len(fetched.split()))
        return done

    monkeypatch.setattr(sandbox, "run", run)
    bench = make_bench()
    await bench.did()
    setup = 'sleep 0.1; mkdir -p "$npm_config_cache" && echo x >> "$npm_config_cache/log"'
    trial = await bench.begin(setup=setup)
    assert trial.status == "ready"
    assert all(trial.tasks[0][when]["ready_seconds"] >= 0.1 for when in ("before", "after"))
    assert list(seen.values()) == [[1, 2]], "the two copies its check was tried in"
    assert not any(scratch.exists() for scratch in seen), "not kept while it waits for a yes"
    await bench.go(trial)
    assert trial.status == "finished"
    assert list(seen.values()) == [[1, 2], [*range(1, len(trial.runs) + 1)]]
    assert not any(scratch.exists() for scratch in seen)


async def test_it_looks_for_as_many_tasks_as_it_needs(make_bench: Callable[..., Bench]) -> None:
    bench = make_bench()
    good = [await bench.did(f"!skill tidy\ntask {number}") for number in range(2)]
    useless = await bench.did("useless", check="true")
    older = await bench.did("!skill tidy\nnot wanted", more={"send_backs": 0})
    trial = await bench.begin(tasks=2)
    assert [task["session_id"] for task in trial.fitting()] == good[::-1]
    tried = {task["session_id"] for task in trial.tasks if task["fits"] is not None}
    assert older not in tried, "it stops once it has enough"

    trial = await bench.begin(sessions=[useless, good[0]])
    assert [task["session_id"] for task in trial.fitting()] == [good[0]]
    said = bench.said(trial)
    assert f"Not used, task 1: useless: {trials.PASSES_ALREADY}" in said


async def test_a_yes_said_before_does_not_cover_more_runs_than_were_asked_for(
    make_bench: Callable[..., Bench],
) -> None:
    bench = make_bench()
    await bench.did()
    trial = await bench.begin(times=2, go=True)
    assert (trial.status, trial.times, trial.runs) == ("ready", 4, [])
    assert "With 1 task, fewer than 4 runs on each side of each could show nothing." in (
        bench.said(trial)
    )


# -------------------------------------------------------------------- refusals


async def test_what_is_refused_before_anything_is_done(
    make_bench: Callable[..., Bench], work: Path
) -> None:
    bench = make_bench()
    core, given = bench.core, bench.skill()
    with pytest.raises(ElamError, match="no past task in this folder"):
        await core.trials.create(cwd=bench.repo, skill=given)
    past = await bench.did()
    other = work / "other"
    other.mkdir()
    for options, why in (
        ({"skill": "nowhere"}, "there is no skill named nowhere"),
        ({"skill": str(work)}, "no SKILL.md"),
        ({"sessions": ["ses_nope"]}, "no such session"),
        ({"cwd": other, "sessions": [past]}, "a trial is about one folder"),
        ({"harness": "nobody"}, "unknown harness"),
        ({"tasks": 0}, "tasks must be from 1 to 12"),
        ({"times": 21}, "times must be from 1 to 20"),
        ({"minutes": float("nan")}, "minutes must be from"),
        ({"allow_tools": ["--flag"]}, "rule"),
        ({"setup": "  "}, "command"),
    ):
        with pytest.raises(ElamError, match=why):
            await core.trials.create(**{"cwd": bench.repo, "skill": given, **options})
    with pytest.raises(NotFound):
        core.trials.start("trl_nope")
    assert not core.state.trials and not list(core.paths.trials.iterdir())


def test_a_bare_name_means_an_installed_skill_before_a_folder_called_that(tmp_path: Path) -> None:
    repo, home = tmp_path / "repo", tmp_path / "home"
    for name in ("tidy", "docs"):
        (repo / name).mkdir(parents=True)
    installed = skill(home)
    places = SkillPlaces(".claude/skills", (home,))

    def found(given: str) -> Path:
        return trials._read_skill(given, repo, repo, places).source

    assert found("tidy") == installed.resolve()
    nearer = skill(repo / ".claude" / "skills")
    assert found("tidy") == nearer.resolve()
    with pytest.raises(ElamError, match="no SKILL.md"):
        found("docs")
    with pytest.raises(ElamError, match="there is no skill named other: looked in "):
        found("other")
    # The folder is meant when it is a skill itself, or is given as a path.
    own = skill(repo)
    assert found("tidy") == own.resolve()
    assert found(str(home / "tidy")) == installed.resolve()


async def test_the_trials_at_work_are_those_that_go_on_without_anyone(
    make_bench: Callable[..., Bench],
) -> None:
    bench = make_bench()
    await bench.did()
    manager = bench.core.trials
    trial_id = await manager.create(cwd=bench.repo, skill=bench.skill())
    assert [one["id"] for one in manager.listed(at_work=True)] == [trial_id]
    await bench.rest(bench.core.state.trials[trial_id])
    assert manager.listed(at_work=True) == []
    assert [one["status"] for one in manager.listed()] == ["ready"]


async def test_an_agent_that_may_change_nothing_is_not_tried(
    make_bench: Callable[..., Bench],
) -> None:
    class NoRules(Apart):
        name = "strict"

        def workspace_rules(self, workspace: Path) -> list[str]:
            return []

    bench = make_bench(adapters={"mock": Apart(), "strict": NoRules()})
    await bench.did()
    with pytest.raises(ElamError, match="strict may change nothing in a copy of the folder"):
        await bench.begin(harness="strict")
    trial = await bench.begin(harness="strict", allow_tools=["Edit"])
    assert (trial.status, trial.harness) == ("ready", "strict")
    assert "What the runs will cost is not known." in bench.said(trial), "another agent's past run"


# ------------------------------------------------------------ an installed skill


async def test_an_installed_skill_is_switched_off_for_one_side(
    make_bench: Callable[..., Bench], tmp_path: Path
) -> None:
    person = tmp_path / "person"
    skill(person / ".claude" / "skills", body=HELPS)
    apart = Apart(person=person)
    bench = make_bench(apart)
    await bench.did(ASK, check="echo '!write done.txt ok'; test -f done.txt")
    trial = await bench.begin("tidy", go=True)
    assert trial.installed and trial.status == "finished"
    assert (trial.result or {})["word"] == "helped"
    off = {request.skills_off for request in apart.requests.values()}
    assert off == {(), ("tidy",)}
    assert not list(bench.core.paths.trials.iterdir())


async def test_an_installed_skill_that_changes_meanwhile_stops_the_trial(
    make_bench: Callable[..., Bench], tmp_path: Path
) -> None:
    person = tmp_path / "person"
    own = skill(person / ".claude" / "skills", body=HELPS)
    bench = make_bench(Apart(person=person))
    await bench.did()
    trial = await bench.begin("tidy")
    (own / "SKILL.md").write_text("---\nname: tidy\ndescription: other\n---\nnow it differs\n")
    await bench.go(trial)
    assert (trial.status, trial.runs) == ("paused", [])
    assert trial.why and "was changed or removed since the trial began" in trial.why


async def test_an_installed_skill_that_would_make_both_sides_alike_is_refused(
    make_bench: Callable[..., Bench], tmp_path: Path
) -> None:
    person = tmp_path / "person"
    own = person / ".claude" / "skills"
    skill(own, body="another one\n")
    apart = Apart(person=person)
    bench = make_bench(apart)
    await bench.did()
    with pytest.raises(ElamError, match="another skill named tidy is installed"):
        await bench.begin()
    skill(own, top="allowed-tools: Bash\n", body=HELPS)
    with pytest.raises(ElamError, match=r'allow that with --allow "Skill\(tidy\)"'):
        await bench.begin("tidy")
    trial = await bench.begin("tidy", allow_tools=["Skill(tidy)"])
    assert trial.status == "ready"

    class NoSwitch(Apart):
        def skill_places(self) -> SkillPlaces:
            return dataclasses.replace(super().skill_places(), switches=False)

    bench.core.trials._adapters = {"mock": NoSwitch(person=person)}
    with pytest.raises(ElamError, match="cannot go without an installed one"):
        await bench.begin("tidy", allow_tools=["Skill(tidy)"])


async def test_a_run_that_has_the_skill_on_the_wrong_side_ends_the_trial(
    make_bench: Callable[..., Bench], tmp_path: Path
) -> None:
    class FromAPlugin(Apart):
        """An agent that has a skill of the same name from somewhere Elamness does not know."""

        def launch(self, request: RunRequest) -> Launch:
            found = super().launch(request)
            plugin = ["--beside", str(tmp_path / "plugin")]
            return dataclasses.replace(found, argv=[*found.argv, *plugin])

    skill(tmp_path / "plugin" / ".claude" / "skills", body=HELPS)
    bench = make_bench(FromAPlugin())
    await bench.did()
    trial = await bench.begin(go=True)
    assert trial.status == "impossible"
    assert trial.why and "a run without the skill had one of that name all the same" in trial.why
    assert not list(bench.core.paths.trials.iterdir())


async def test_a_skill_the_agent_does_not_find_ends_the_trial(
    make_bench: Callable[..., Bench], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pasttasks, "give", lambda *_: None)
    bench = make_bench()
    await bench.did()
    trial = await bench.begin(go=True)
    assert trial.status == "impossible"
    assert trial.why == "mock did not find the skill in a run that was given it"


# --------------------------------------------------------------- pausing, going on


async def test_a_run_the_provider_stopped_is_made_again_once_it_can_be(
    make_bench: Callable[..., Bench],
) -> None:
    resets = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=2)
    limit = f"!providerfail limit {resets.isoformat().replace('+00:00', 'Z')}"
    bench = make_bench(Apart([None, limit]))
    await bench.did()
    trial = await bench.begin(go=True)
    assert trial.status == "paused"
    assert "no_answer" in [run["outcome"] for run in trial.runs]
    assert trial.until and datetime.fromisoformat(trial.until) == resets + trials.RESET_MARGIN
    said = bench.said(trial)
    assert "the trial of the skill tidy waits: mock:" in said and "it goes on by itself at" in said

    core = bench.core
    core.trials.look(resets)
    assert trial.status == "paused", "not before its time"
    core.trials.look(resets + timedelta(minutes=2))
    await bench.rest(trial)
    assert (trial.status, (trial.result or {})["word"]) == ("finished", "helped")
    assert bench.outcomes(trial, "with") == ["passed"] * 4
    assert sorted(map(str, bench.outcomes(trial, "without"))) == ["failed"] * 4 + ["no_answer"]
    assert [item.status for item in core.state.inbox.values() if item.kind == "trial"] == [
        "resolved",
        "open",
    ]


async def test_what_only_the_person_can_settle_waits_for_them(
    make_bench: Callable[..., Bench],
) -> None:
    bench = make_bench(Apart(["!providerfail signed_out"]))
    await bench.did()
    trial = await bench.begin(go=True)
    assert (trial.status, trial.until) == ("paused", None)
    core = bench.core
    core.trials.look(datetime.now(UTC) + timedelta(days=30))
    assert trial.status == "paused"
    core.trials.resolve(str(trial.item_id), "approve")
    await bench.rest(trial)
    assert (trial.status, (trial.result or {})["word"]) == ("finished", "helped")


async def test_going_on_by_itself_that_leads_nowhere_ends_with_a_question(
    make_bench: Callable[..., Bench],
) -> None:
    bench = make_bench(Apart(["!providerfail unavailable"] * 20))
    await bench.did()
    trial = await bench.begin(go=True)
    later = datetime.now(UTC)
    for _ in range(trials.MAX_GOES):
        assert (trial.status, bool(trial.until)) == ("paused", True)
        later += timedelta(hours=1)
        bench.core.trials.look(later)
        await bench.rest(trial)
    assert (trial.status, trial.until, trial.goes) == ("paused", None, trials.MAX_GOES)


async def test_the_rest_of_the_plan_is_left_to_the_person(
    make_bench: Callable[..., Bench], monkeypatch: pytest.MonkeyPatch
) -> None:
    resets = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=3)
    window = {"name": "5-hour", "used": 0.83, "resets_at": resets.isoformat(), "minutes": 300}
    reading = {"harness": "mock", "read_at": None, "windows": [window]}
    monkeypatch.setattr(usage, "readings", lambda _limits: [reading])
    bench = make_bench()
    await bench.did()
    trial = await bench.begin(go=True)
    assert (trial.status, trial.runs) == ("paused", [])
    assert trial.why == "83% of your mock plan's 5-hour window is used"
    assert trial.until and datetime.fromisoformat(trial.until) == resets + trials.RESET_MARGIN

    await bench.go(trial)  # the person wants it now all the same
    assert (trial.status, len(trial.runs)) == ("finished", 8)


async def test_the_budget_of_the_folder_holds_for_its_runs(
    make_bench: Callable[..., Bench],
) -> None:
    """They work in copies elsewhere, and what they spend counts towards the project's."""
    bench = make_bench()
    a_dollar = '!usage {"model": "claude-haiku-4-5", "input_tokens": 1000000, "output_tokens": 0}'
    await bench.did(f"!keysource ANTHROPIC_API_KEY\n{a_dollar}\n{ASK}")
    budget = bench.core.sessions.set_budget(bench.repo, 3.5)
    trial = await bench.begin(go=True)
    assert (trial.status, trial.until) == ("paused", None)
    assert "the folder's budget is used up" in bench.said(trial)
    spent = budget.spent_usd
    assert 4 <= spent <= 5, "no more than the call that uses it up, and one beside it"
    assert [item.kind for item in bench.core.state.open_inbox()] == ["trial"]

    await bench.go(trial)  # a yes to going on is none to more money
    assert (trial.status, budget.spent_usd) == ("paused", spent)
    assert "raise it with: elam budget set" in bench.said(trial)
    bench.core.sessions.set_budget(bench.repo, 50)
    await bench.go(trial)
    assert (trial.status, (trial.result or {})["word"]) == ("finished", "helped")


async def test_a_yes_does_not_cover_runs_that_cost_far_more_than_was_said(
    make_bench: Callable[..., Bench],
) -> None:
    dear = '!finish {"cost_usd": 9}\n' + ASK
    bench = make_bench(Apart([dear] * 20))
    await bench.did('!finish {"cost_usd": 1}\n' + ASK)
    trial = await bench.begin()
    assert "About $8.00 at API prices" in bench.said(trial)
    assert "Once the runs have cost twice that, it asks before the next one." in bench.said(trial)
    asked = []
    await bench.go(trial)
    while trial.status == "paused":
        spent = 9 * len(trial.runs)
        assert trial.until is None and trial.over_usd == spent
        why = f"its runs have cost ${spent}.00 so far, and about $8.00 was expected for all of them"
        assert why in bench.said(trial)
        asked.append(spent)
        assert len(asked) < 9
        await bench.go(trial)  # the person knows by now, and says yes to as much again
    assert (trial.status, (trial.result or {})["word"]) == ("finished", "helped")
    assert len(trial.runs) == 8, "each run was made once"
    assert asked[0] in (18, 27) and all(b >= 2 * a for a, b in itertools.pairwise(asked)), asked


async def test_a_run_that_is_stopped_by_hand_says_nothing(make_bench: Callable[..., Bench]) -> None:
    bench = make_bench(Apart(["!sleep 30"]))
    await bench.did()
    trial_id = await bench.core.trials.create(cwd=bench.repo, skill=bench.skill(), go=True)
    trial = bench.core.state.trials[trial_id]
    await until(lambda: trial.runs)
    first = trial.runs[0]["session_id"]
    await until(lambda: bench.core.state.sessions[first].status == "running")
    bench.core.sessions.cancel(first)
    await bench.rest(trial)
    assert (trial.status, trial.until) == ("paused", None)
    assert trial.why == "one of its runs was stopped by hand"


async def test_a_run_that_takes_far_too_long_has_failed(
    make_bench: Callable[..., Bench], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trials, "RUN_MINUTES", 0.02)
    bench = make_bench(Apart(["!sleep 60"]))
    await bench.did()
    [task] = (await bench.core.trials.candidates(bench.repo))["tasks"]
    assert task["seconds"] < 10, "or the limit would be longer than this test waits"
    trial = await bench.begin(go=True)
    assert trial.status == "finished"
    assert "it ran out of time" in [run["why"] for run in trial.runs]
    assert bench.outcomes(trial, "with").count("failed") == 1
    # 3 of 4 against none does not count. Whether it ends early for that depends on how many of
    # the others were over by then.
    assert (trial.result or {})["word"] == "no_difference"


# ----------------------------------------------------------------- stopping it


async def test_no_run_starts_for_a_trial_that_was_stopped_as_it_was_ready(
    make_bench: Callable[..., Bench], monkeypatch: pytest.MonkeyPatch
) -> None:
    bench = make_bench()
    await bench.did()
    trial = await bench.begin()
    manager = bench.core.trials
    room, remove = manager._room, system.remove_tree

    def stopped_meanwhile(itself: int = 0) -> bool:
        if itself and trial.open:
            manager.cancel(trial.id)
        return room(itself)

    def slowly(path: Path) -> None:
        time.sleep(0.2)
        remove(path)

    monkeypatch.setattr(manager, "_room", stopped_meanwhile)
    monkeypatch.setattr(system, "remove_tree", slowly)
    await bench.go(trial)
    assert (trial.status, trial.runs) == ("cancelled", [])
    assert not bench.core.state.active_sessions()
    assert not list(bench.core.paths.workspaces.glob("cp_*"))
    assert not list(bench.core.paths.trials.iterdir())


@pytest.mark.parametrize("times", [1, 4])
async def test_a_copy_that_was_being_written_when_the_trial_was_stopped_is_deleted(
    make_bench: Callable[..., Bench], monkeypatch: pytest.MonkeyPatch, times: int
) -> None:
    """However often it is called off: the daemon may end right after."""
    bench, copies_held = make_bench(), Held(monkeypatch)
    await bench.did()
    manager, copies_held.quick = bench.core.trials, 0
    trial_id = await manager.create(cwd=bench.repo, skill=bench.skill())
    await until(lambda: copies_held.writing)
    driver = manager._drivers[trial_id]
    manager.cancel(trial_id)
    for _ in range(1, times):
        await asyncio.sleep(0.05)
        driver.cancel()
    await asyncio.sleep(0.05)
    copies_held.go_on.set()
    await bench.rest(bench.core.state.trials[trial_id])
    assert (copies_held.written, copies_held.too_soon) == (1, []), "it is waited for"
    assert not list(bench.core.paths.workspaces.glob("cp_*"))
    assert not list(bench.core.paths.trials.iterdir())


async def test_a_copy_that_is_being_written_as_the_trial_pauses_is_waited_for(
    make_bench: Callable[..., Bench], monkeypatch: pytest.MonkeyPatch
) -> None:
    """All that happens wakes the trial, and each time it finds that it wants no more runs."""
    bench, copies_held = make_bench(Apart(["!sleep 30"])), Held(monkeypatch)
    await bench.did()
    core = bench.core
    trial = await bench.begin()
    copies_held.quick = 1
    core.trials.start(trial.id)
    await until(lambda: copies_held.writing)
    [run] = trial.runs
    core.sessions.cancel(run["session_id"])
    await until(lambda: run["outcome"])
    await asyncio.sleep(0.05)
    assert trial.status == "running"
    copies_held.go_on.set()
    await bench.rest(trial)
    assert (trial.status, trial.runs) == ("paused", [run])
    assert (copies_held.written, copies_held.too_soon) == (1, [])
    [left] = core.paths.workspaces.glob("cp_*")
    assert left.name in core.trials._places_of_runs()


async def test_the_command_that_gets_a_copy_ready_may_end_in_order_as_the_trial_pauses(
    make_bench: Callable[..., Bench], monkeypatch: pytest.MonkeyPatch
) -> None:
    bench = make_bench(Apart(["!sleep 30"]))
    await bench.did()
    core, going, ended = bench.core, asyncio.Event(), asyncio.Event()
    trial = await bench.begin(setup="true")
    run_command, times = core.sessions.run_command, itertools.count()

    async def the_second_takes_long(setup: Any, folder: Path, scratch: Any = None) -> Any:
        if setup["command"] != "true" or not next(times):
            return await run_command(setup, folder, scratch)
        going.set()
        try:
            await asyncio.sleep(30)
        finally:
            await asyncio.sleep(0.2)  # what the command started is ended first
            ended.set()

    monkeypatch.setattr(core.sessions, "run_command", the_second_takes_long)
    core.trials.start(trial.id)
    await until(going.is_set)
    core.sessions.cancel(trial.runs[0]["session_id"])
    await bench.rest(trial)
    assert (trial.status, len(trial.runs), ended.is_set()) == ("paused", 1, True)


async def test_a_trial_that_is_stopped_says_what_there_is_and_no_verdict(
    make_bench: Callable[..., Bench],
) -> None:
    bench = make_bench(Apart([None, None, "!sleep 30", "!sleep 30"]))
    await bench.did()
    core = bench.core
    trial_id = await core.trials.create(cwd=bench.repo, skill=bench.skill(), go=True)
    trial = core.state.trials[trial_id]
    await until(lambda: sum(run["outcome"] is not None for run in trial.runs) == 2)
    core.trials.cancel(trial_id)
    assert (trial.status, trial.result) == ("cancelled", None)
    await bench.rest(trial)
    assert not core.state.active_sessions()
    stopped = [core.state.sessions[run["session_id"]] for run in trial.runs[2:]]
    assert {one.cancelled_by for one in stopped} <= {"trial"}
    assert not [item for item in core.state.open_inbox() if item.kind == "trial"]
    assert "no verdict" in core.trials.view(trial_id)["lines"][0]
    assert not list(core.paths.trials.iterdir())
    with pytest.raises(Conflict, match="has already ended"):
        core.trials.start(trial_id)


async def test_a_trial_that_is_dismissed_before_it_runs_is_over(
    make_bench: Callable[..., Bench],
) -> None:
    bench = make_bench()
    await bench.did()
    trial = await bench.begin()
    with pytest.raises(ElamError, match="takes approve"):
        bench.core.trials.resolve(str(trial.item_id), "send_back")
    bench.core.trials.resolve(str(trial.item_id), "dismiss")
    assert (trial.status, trial.runs) == ("cancelled", [])
    with pytest.raises(Conflict, match="already resolved"):
        bench.core.trials.resolve(str(trial.item_id), "dismiss")


# ------------------------------------------------------------ beside other work


async def test_two_runs_go_at_once_and_one_place_is_left_for_the_person(
    make_bench: Callable[..., Bench],
) -> None:
    bench = make_bench(Apart(["!sleep 0.4\n" + ASK] * 8))
    await bench.did()
    core = bench.core
    most, seen = [0], set()

    def watch(_event: ev.Event) -> None:
        going = core.state.active_sessions()
        most[0] = max(most[0], sum(1 for one in going if one.trial_id))
        seen.update(one.id for one in going)

    core.store.subscribe(watch)
    trial = await bench.begin(go=True)
    assert (trial.status, most[0]) == ("finished", trials.AT_ONCE)

    others = [
        core.sessions.start(harness="mock", prompt=f"!waitfor go{n}.txt 60", cwd=bench.repo)
        for n in range(3)
    ]
    waiting = await core.trials.create(cwd=bench.repo, skill=bench.skill(), go=True)
    trial = core.state.trials[waiting]
    await until(lambda: trial.status == "running")
    await until(lambda: core.trials._using == set())
    assert not trial.runs, "the fourth place is the person's"
    core.sessions.start(harness="mock", prompt="the person's own", cwd=bench.repo)
    for one in others:
        core.sessions.cancel(one)
    await bench.rest(trial)
    assert trial.status == "finished"


async def test_a_run_is_at_work_until_its_check_is_done(make_bench: Callable[..., Bench]) -> None:
    """Else a slow check lets the agents run on ahead: with a copy on disk for each, and with
    runs that an early end would have saved."""
    bench = make_bench()
    await bench.did(check="sleep 0.4; " + FAIL_ONCE)
    state, most = bench.core.state, [0]

    def watch(_event: ev.Event) -> None:
        runs = [run for one in state.trials.values() for run in one.runs]
        ends = [trials.answer_of(state, state.sessions[run["session_id"]]) for run in runs]
        most[0] = max(most[0], ends.count(None))

    bench.core.store.subscribe(watch)
    trial = await bench.begin(go=True)
    assert (trial.status, len(trial.runs), most[0]) == ("finished", 8, trials.AT_ONCE)


async def test_a_check_of_the_persons_own_does_not_wait_for_those_of_a_trial(
    make_bench: Callable[..., Bench], tmp_path: Path
) -> None:
    bench = make_bench()
    core, state, gate = bench.core, bench.core.state, tmp_path / "gate"
    gate.touch()
    waits = f"until test -f {shlex.quote(gate.as_posix())}; do sleep 0.02; done; "
    await bench.did(check=waits + FAIL_ONCE)
    trial = await bench.begin()
    gate.unlink()
    core.trials.start(trial.id)
    await until(lambda: len(state.running_checks()) == trials.AT_ONCE)

    own = core.sessions.start(
        harness="mock", prompt="!write done.txt ok", cwd=bench.repo, check=plain("test -f done.txt")
    )
    await until(lambda: any(one.get("result") for one in state.checks.get(own, [])))
    assert [run["outcome"] for run in trial.runs] == [None, None]
    gate.touch()
    await bench.rest(trial)
    assert trial.status == "finished"


async def test_with_room_for_two_sessions_its_runs_go_one_at_a_time(
    make_bench: Callable[..., Bench],
) -> None:
    bench = make_bench(max_active=2)
    await bench.did()
    core, most = bench.core, [0]
    core.store.subscribe(lambda _: most.append(len(core.state.active_sessions())))
    trial = await bench.begin(go=True)
    assert (trial.status, max(most)) == ("finished", 1)


async def test_its_runs_count_as_one_trial_and_not_as_the_persons_work(
    make_bench: Callable[..., Bench], repo: Path
) -> None:
    bench = make_bench(Apart(["!sleep 30"] * 2))
    await bench.did()
    core = bench.core
    before = scorecard.scorecard(core.state)
    trial_id = await core.trials.create(cwd=repo, skill=bench.skill(), go=True)
    trial = core.state.trials[trial_id]
    await until(lambda: len(trial.runs) == 2)
    working = core.at_work()
    assert working == {"runs": 0, "checks": 0, "landings": 0, "trials": 1}
    assert words.counted(working) == "1 trial"
    assert not core.state.newest_sessions(50)[-1].trial_id
    core.trials.cancel(trial_id)
    await bench.rest(trial)
    after = scorecard.scorecard(core.state)
    for card in (before, after):
        card.pop("made_at", None)
    assert after == before
    found = insights.insights(core.state, str(repo))
    assert sorted(row["role"] for row in found["spend"]) == ["trial", "worker"]


# ------------------------------------------------------- restarts, and what is left


async def test_after_a_restart_it_goes_on_where_it_was(make_bench: Callable[..., Bench]) -> None:
    bench = make_bench(Apart([None, None, None, "!sleep 30", "!sleep 30"]))
    await bench.did()
    core = bench.core
    trial_id = await core.trials.create(cwd=bench.repo, skill=bench.skill(), go=True)
    trial = core.state.trials[trial_id]
    await until(lambda: len(trial.runs) == 5)
    await until(lambda: sum(run["outcome"] is not None for run in trial.runs) == 3)
    await until(lambda: len(core.state.active_sessions()) == 2)
    counted = [run["session_id"] for run in trial.runs if run["outcome"]]
    await stop(core)

    again = make_bench()
    trial = again.core.state.trials[trial_id]
    assert trial.status == "running", "the log says so, though nothing of it runs"
    again.core.trials.look()
    await again.rest(trial)
    assert (trial.status, (trial.result or {})["word"]) == ("finished", "helped")
    assert [run["session_id"] for run in trial.runs[:3]] == counted, "none is made twice"
    assert sum(run["outcome"] == "no_answer" for run in trial.runs) == 2
    assert len(trial.runs) == 10
    replayed = State.replay(again.core.store.read_all())
    assert replayed.trials[trial_id] == trial


async def test_a_restart_while_it_is_being_prepared(make_bench: Callable[..., Bench]) -> None:
    bench = make_bench()
    await bench.did()
    core = bench.core
    trial_id = await core.trials.create(cwd=bench.repo, skill=bench.skill())
    await until(lambda: core.trials._using)
    await stop(core)
    again = make_bench()
    trial = again.core.state.trials[trial_id]
    assert trial.status == "preparing"
    again.core.trials.look()
    await again.rest(trial)
    assert trial.status == "ready"
    assert again.said(trial).startswith("try the skill tidy: 8 runs")


async def test_a_daemon_that_stops_again_and_again_does_not_spend_without_end(
    make_bench: Callable[..., Bench],
) -> None:
    bench = make_bench()
    await bench.did()
    trial = await bench.begin()
    trial.status, trial.goes = "running", trials.MAX_GOES
    bench.core.trials.look()
    assert (trial.status, trial.why, trial.until) == ("paused", trials.STOPPED_OFTEN, None)


@pytest.mark.parametrize("waits", [True, False])
async def test_a_full_disk_stops_it_and_it_goes_on_when_there_is_room(
    make_bench: Callable[..., Bench], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, waits: bool
) -> None:
    """Whether it only waited for its two runs then, or had one to count while the copy for the
    other was being written. Then it is still at that copy when the daemon first looks again."""
    bench, copies_held, gate = make_bench(), Held(monkeypatch), tmp_path / "gate"
    gate.touch()
    opens = f"until test -f {shlex.quote(gate.as_posix())}; do sleep 0.02; done; "
    await bench.did(check=opens + FAIL_ONCE)
    core = bench.core
    trial, filled = await bench.begin(), []
    gate.unlink()
    runs, moment = (2, ev.SESSION_STARTED) if waits else (1, ev.CHECK_FINISHED)

    def fill(event: Event) -> None:
        if event.type == moment and len(trial.runs) == runs and not filled:
            filled.append(event)
            full(core.store)

    core.store.subscribe(fill)
    copies_held.quick = runs
    core.trials.start(trial.id)
    await until(lambda: filled if waits else copies_held.writing)
    gate.touch()
    await until(lambda: filled and not core.sessions._runs and not core.sessions._checks)
    await asyncio.sleep(0.05)
    assert (trial.status, trial.id in core.trials._drivers) == ("running", True)
    room(core.store)
    core.settle_unwritten()
    core.trials.look()
    copies_held.go_on.set()
    await until(lambda: core.trials.look() or trial.status != "running", timeout=60)
    await bench.rest(trial)
    assert (trial.status, (trial.result or {}).get("word")) == ("finished", "helped")
    assert copies_held.too_soon == []


@pytest.mark.parametrize("turns", range(5))
async def test_a_wait_that_is_called_off_as_it_ends_is_called_off(
    make_bench: Callable[..., Bench], turns: int
) -> None:
    """Else a trial goes on while the daemon stops, and starts a run that is then interrupted."""
    manager = make_bench().core.trials
    waiting = asyncio.create_task(manager._next(30))
    await asyncio.sleep(0.01)
    manager._wake()
    for _ in range(turns):
        await asyncio.sleep(0)
    if waiting.cancel():
        with pytest.raises(asyncio.CancelledError):
            await waiting


async def test_what_an_earlier_daemon_left_is_tidied_up(make_bench: Callable[..., Bench]) -> None:
    bench = make_bench()
    await bench.did()
    core = bench.core
    trial = await bench.begin()
    spaces, own = core.paths.workspaces, core.paths.trials
    for left in (spaces / "cp_left", spaces / "cp_used", spaces / "ws_mine", own / "trl_gone"):
        (left / "deep").mkdir(parents=True)
    core.trials._using.add("cp_used")
    await core.trials.tidy()
    assert sorted(path.name for path in spaces.iterdir()) == ["cp_used", "ws_mine"]
    assert [path.name for path in own.iterdir()] == [trial.id], "one that is open keeps its skill"
    core.trials._using.clear()


async def test_what_a_trial_repeats_is_kept_while_it_lasts(
    make_bench: Callable[..., Bench], repo: Path
) -> None:
    bench = make_bench()
    past = await bench.did()
    core = bench.core
    trial = await bench.begin()
    assert copies.why_kept(core.state, past) == copies.TRIED
    await bench.go(trial)
    run = trial.runs[0]["session_id"]
    assert {copies.why_kept(core.state, one) for one in (past, run)} == {None}
    ended = trial.finished_at
    assert {copies.settled_at(core.state, one) for one in (past, run)} == {ended}
    [row] = (await core.copies.listing())["folders"]
    assert (row["folder"], row["conversations"]) == (str(repo), 9)
    assert row["bytes"] > 0

    diff = await core.sessions.diff(run)
    assert "done.txt" in str(diff), "a run's work can be read though its files are gone"
