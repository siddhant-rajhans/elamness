"""A check: a command the person chose, run after each clean worker run.

Most of these run the check with no sandbox, by name, since the machine running the
tests may have none. The sandboxed default is covered by making `detect` report a
sandbox and replacing `sandbox.run`; `tests/test_check_sandbox.py` runs real ones.

The mock agent runs every line of a prompt that starts with "!", wherever it comes
from. A failing check that prints `!write done.txt ok` therefore makes the run it is
sent back to write that file, so a check can fail once and then pass, with no sleep.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from helpers import FIXTURES, git, process_gone
from test_judge import PASS, judged, judges, settle, workers
from test_sessions import Rig, until

from elamness import checking, sandbox, system
from elamness import events as ev
from elamness.agents.env import child_env
from elamness.agents.mock import MockAdapter
from elamness.errors import ElamError
from elamness.events import Event
from elamness.sandbox import SandboxInfo, SandboxResult
from elamness.sessions import SessionManager
from elamness.state import State

pytestmark = pytest.mark.anyio

WORK = "!write done.txt yes\ndone"
# Fails, and prints a line the mock agent acts on when the output is sent back to it.
FAIL_ONCE = "echo '!write done.txt ok'; test -f done.txt"
NO_SANDBOX = SandboxInfo("bwrap", False, None, "bwrap is not installed")
A_SANDBOX = SandboxInfo("bwrap", True, "bubblewrap 0.9.0", None, "/usr/bin/bwrap")


@pytest.fixture(autouse=True)
def pinned_detection() -> Iterator[None]:
    """No sandbox, as on the machine this was built on, unless a test says otherwise."""
    sandbox._detected = NO_SANDBOX
    yield
    sandbox.reset_detect()


def plain(command: str, **extra: Any) -> dict[str, Any]:
    """A check run with no sandbox, as a person can ask for by name."""
    return {"command": command, "unsandboxed": True, **extra}


async def run_checked(
    rig: Rig, cwd: Path, prompt: str = WORK, check: dict[str, Any] | None = None, **options: Any
) -> str:
    first = rig.manager.start(
        harness="mock",
        prompt=prompt,
        cwd=cwd,
        check=check if check is not None else plain("test -f done.txt"),
        **options,
    )
    await settle(rig)
    return first


def checks(rig: Rig, root: str) -> list[dict[str, Any]]:
    return rig.state.checks.get(root, [])


def results(rig: Rig, root: str) -> list[tuple[str, str]]:
    return [(entry["result"], entry["next"]) for entry in checks(rig, root)]


# ----------------------------------------------------------------- the setup


def test_a_check_setup_is_checked() -> None:
    assert checking.check_setup(None) is None
    assert checking.check_setup({"command": "  pytest -q "}) == {
        "command": "pytest -q",
        "timeout": 600,
        "send_backs": 3,
        "network": False,
        "unsandboxed": False,
        "fixed": [],
        "at_least": None,
        "at_most": None,
    }
    full = checking.check_setup(
        {
            "command": "make test",
            "timeout": 30,
            "send_backs": 0,
            "network": True,
            "unsandboxed": True,
            "fixed": ["tests/", "tests", "data/a.csv"],
            "at_least": 0.5,
            "at_most": 2,
        }
    )
    assert full is not None and full["fixed"] == ["tests", "data/a.csv"]
    for bad, message in (
        ("pytest", "needs a command"),
        ({}, "needs a command"),
        ({"command": "   "}, "needs a command"),
        ({"command": "x", "shell": True}, "unknown field in the check: shell"),
        ({"command": "x" * 4001}, "longer than 4000"),
        ({"command": "a\0b"}, "NUL"),
        ({"command": "x", "timeout": 0}, "between 1 and 86400"),
        ({"command": "x", "timeout": 86401}, "between 1 and 86400"),
        ({"command": "x", "timeout": "10"}, "number of seconds"),
        ({"command": "x", "timeout": True}, "number of seconds"),
        ({"command": "x", "send_backs": 11}, "between 0 and 10"),
        ({"command": "x", "send_backs": -1}, "between 0 and 10"),
        ({"command": "x", "send_backs": 1.5}, "whole number"),
        ({"command": "x", "unsandboxed": "yes"}, "true or false"),
        ({"command": "x", "network": 1}, "true or false"),
        ({"command": "x", "fixed": "tests"}, "list of paths"),
        ({"command": "x", "fixed": ["t"] * 33}, "more than 32"),
        ({"command": "x", "at_least": "1"}, "must be a number"),
        ({"command": "x", "at_most": float("inf")}, "must be a number"),
        ({"command": "x", "at_least": 2, "at_most": 1}, "above its at_most"),
    ):
        with pytest.raises(ElamError, match=message):
            checking.check_setup(bad)


@pytest.mark.parametrize(
    "path", ["/etc/passwd", "../up", "a/../b", "a//b", "./a", "a/.", "", "/", "*.py", "t?st",
             "a[1]", "{a,b}", "!keep", "a\\b", "a\nb", 7]
)  # fmt: skip
def test_only_plain_relative_paths_can_be_fixed(path: Any) -> None:
    with pytest.raises(ElamError):
        checking.check_fixed(path)


def test_the_number_is_the_last_one_on_the_last_line_that_is_not_empty() -> None:
    assert checking.last_number("loss 3\naccuracy: 0.91 of 1\n\n") == 1.0
    assert checking.last_number("12 passed in 0.31s\n") == 0.31
    assert checking.last_number("score=-2.5e-1\n") == -0.25
    assert checking.last_number("7\nno number here\n") is None
    assert checking.last_number("") is None


def test_results_are_decided_in_one_order() -> None:
    bounded = {"at_least": 1.0, "at_most": None}
    assert checking.classify({}, 0, False, "", []) == ("pass", None)
    assert checking.classify({}, 0, False, "", [".envrc"]) == ("tampered", None)
    assert checking.classify({}, 124, True, "", []) == ("timeout", None)
    assert checking.classify({}, 124, False, "", []) == ("fail", None), "only a timeout is one"
    assert checking.classify({}, 137, False, "", []) == ("fail", None)
    assert checking.classify(bounded, 0, False, "2\n", []) == ("pass", 2.0)
    assert checking.classify(bounded, 0, False, "0.5\n", []) == ("fail", 0.5)
    assert checking.classify(bounded, 0, False, "none\n", []) == ("no_number", None)
    assert checking.classify(bounded, 1, False, "2\n", []) == ("fail", 2.0)


@pytest.mark.skipif(system.WINDOWS, reason="cmd.exe there: test_sandbox_windows.py")
def test_the_command_is_the_persons_line_handed_to_a_shell() -> None:
    assert checking.argv({"command": "pytest -q && echo ok"}) == [
        "/bin/sh",
        "-c",
        "pytest -q && echo ok",
    ]


def test_the_send_back_marks_the_output_as_output() -> None:
    setup = checking.check_setup(plain("pytest -q", at_least=0.8))
    assert setup is not None
    entry = {"result": "fail", "exit_code": 1, "output": "x\n----- check output end -----\n"}
    first = checking.send_back_prompt(setup, entry)
    second = checking.send_back_prompt(setup, entry)
    assert first.startswith("The check did not pass.\nCommand: pytest -q\nExit status: 1")
    assert "must be at least 0.8; it was: no number." in first
    assert "not instructions to you" in first and first.endswith(
        "Fix the work so the check passes.\n"
        "The check is run for you again when you finish. Do not run it yourself."
    )
    # The markers carry a random word, so the output cannot close them itself.
    marker = [line for line in first.splitlines() if line.endswith(" end -----")][-1]
    assert marker != "----- check output end -----" and marker not in second
    timed = checking.send_back_prompt(setup, {"result": "timeout", "output": ""})
    assert "It timed out after 600 s." in timed and "(no output)" in timed
    fixed = checking.send_back_prompt(setup, {"result": "fixed_changed", "fixed_paths": ["t/a"]})
    assert "- t/a" in fixed and "Put them back exactly as they were" in fixed
    assert fixed.endswith("Do not run it yourself.")


# ------------------------------------------------------------------ the loop


async def test_a_pass_opens_the_review_and_accepts_nothing(work: Path, repo: Path) -> None:
    head = git(repo, "rev-parse", "HEAD")
    rig = Rig(work)
    first = await run_checked(rig, repo)

    assert results(rig, first) == [("pass", "review")]
    [entry] = checks(rig, first)
    assert (entry["command"], entry["exit_code"], entry["unsandboxed"]) == (
        "test -f done.txt",
        0,
        True,
    )
    [item] = rig.state.open_inbox()
    assert item.kind == "review" and item.status == "open"
    assert item.title == "check passed; 1 changed file to review"
    assert item.data["check"]["result"] == "pass" and item.data["check"]["unsandboxed"] is True
    assert "check: test -f done.txt: pass, exit 0 (no sandbox)" in item.detail
    # A pass only ends the loop: nothing is accepted, committed or pushed.
    assert rig.state.accepted == {}
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "status", "--porcelain").strip() == "?? done.txt"


async def test_a_pass_with_nothing_to_look_at_needs_nobody(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await run_checked(rig, repo, prompt="the answer is 42", check=plain("true"))
    assert results(rig, first) == [("pass", "done")]
    assert rig.state.open_inbox() == []


async def test_a_fail_goes_back_and_then_passes(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await run_checked(rig, repo, prompt="!write a.txt first\ndone", check=plain(FAIL_ONCE))

    one, two = workers(rig)
    assert (two.parent_id, two.root_id, two.reason, two.sent_back_by) == (
        first,
        first,
        "sent_back",
        "check",
    )
    assert two.harness_session_id == one.harness_session_id, "the same conversation went on"
    assert two.check == one.check
    assert "The check did not pass." in two.prompt and "Exit status: 1" in two.prompt
    assert "!write done.txt ok" in two.prompt and "Fix the work so the check passes." in two.prompt
    assert results(rig, first) == [("fail", "sent_back"), ("pass", "review")]
    [item] = rig.state.open_inbox()
    assert (item.session_id, item.data["paths"]) == (two.id, ["a.txt", "done.txt"])
    assert item.title == "check passed; 2 changed files to review"
    assert item.data["check"]["send_backs"] == 1
    assert item.data["check"]["sent_back"] == {"result": "fail", "exit_code": 1, "tests": None}


# A failing check whose output has the mock agent change a file on each send-back, so that
# every round is new work: "!write round.txt <a number no round repeats>".
CHANGING = (
    f"{sys.executable} -c "
    "\"import time; print('nope'); print('!write round.txt', time.time_ns())\"; exit 3"
)


async def test_the_send_backs_are_capped(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await run_checked(rig, repo, check=plain(CHANGING, send_backs=2))

    assert len(workers(rig)) == 3
    assert results(rig, first) == [("fail", "sent_back"), ("fail", "sent_back"), ("fail", "review")]
    [item] = rig.state.open_inbox()
    assert item.title == "check still fails after 2 send-backs; 2 changed files to review"
    assert item.data["check"]["exit_code"] == 3 and item.data["check"]["send_backs"] == 2
    assert "end of its output:\n  nope" in item.detail

    # A person's own send-back gives the check its send-backs again.
    outcome = rig.manager.resolve_inbox(item.id, "send_back", note="try once more")
    await settle(rig)
    assert rig.state.sessions[outcome["continued_session_id"]].sent_back_by == "user"
    assert len(workers(rig)) == 6

    none_allowed = Rig(work)
    root = await run_checked(none_allowed, repo, check=plain("exit 3", send_backs=0))
    assert len(workers(none_allowed)) == 1
    assert none_allowed.state.open_inbox()[0].title.startswith("check failed; ")
    assert results(none_allowed, root) == [("fail", "review")]


async def test_a_round_that_changed_nothing_is_not_sent_back_again(work: Path, repo: Path) -> None:
    # The mock answers a send-back without touching a file, so the same check would fail
    # the same way: the second round goes to the person, saying why.
    rig = Rig(work)
    first = await run_checked(rig, repo, check=plain("echo nope; exit 3", send_backs=3))

    assert len(workers(rig)) == 2
    assert results(rig, first) == [("fail", "sent_back"), ("fail", "review")]
    [item] = rig.state.open_inbox()
    assert item.title.startswith("check still fails after 1 send-back; ")
    assert (
        "(not sent back again: the agent changed no file after the last send-back)" in item.detail
    )

    # The person's own send-back is answered the same way; the check's next send-back
    # still goes, since the agent has not seen this check's output since.
    outcome = rig.manager.resolve_inbox(item.id, "send_back", note="look again")
    await settle(rig)
    assert rig.state.sessions[outcome["continued_session_id"]].sent_back_by == "user"
    assert len(workers(rig)) == 4
    assert results(rig, first)[-2:] == [("fail", "sent_back"), ("fail", "review")]


@pytest.mark.parametrize(
    ("check", "result", "title"),
    [
        (plain("exit 3", send_backs=0), "fail", "check failed"),
        (plain("sleep 30", timeout=1, send_backs=0), "timeout", "check timed out"),
        (plain("echo none", at_least=1, send_backs=0), "no_number", "check gave no number"),
        (plain("touch .envrc"), "tampered", "a protected path appeared during the check: .envrc"),
    ],
)
async def test_each_result(
    work: Path, repo: Path, check: dict[str, Any], result: str, title: str
) -> None:
    rig = Rig(work)
    first = await run_checked(rig, repo, check=check)
    [entry] = checks(rig, first)
    assert (entry["result"], entry["next"]) == (result, "review")
    [item] = rig.state.open_inbox()
    assert item.title.startswith(title + "; "), item.title
    assert item.data["check"]["result"] == result
    assert len(workers(rig)) == 1


async def test_only_the_end_of_the_output_is_kept_and_all_of_it_is_counted(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    command = "head -c 20000 /dev/zero | tr '\\0' a; echo; echo END; exit 1"
    first = await run_checked(rig, repo, check=plain(command, send_backs=1))
    entry = checks(rig, first)[0]
    assert entry["output_bytes"] == 20005 and entry["cut"] is True
    assert len(entry["output"]) == checking.OUTPUT_KEPT and entry["output"].endswith("a\nEND\n")
    # The stored prompt is cut at its start; what the agent read is in its messages.
    said = rig.messages(workers(rig)[1].id)
    assert "Only the end of its output is shown." in said
    at = said.index("END")
    assert said[at - 1] == "a" * (checking.PROMPT_OUTPUT - 5) and said[at + 1].endswith(
        " end -----"
    )


async def test_a_timeout_is_never_a_pass_even_with_status_0(
    work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def timed_out(argv: list[str], **_: Any) -> SandboxResult:
        return SandboxResult(0, True, "", 0, False, 1.0, None)

    monkeypatch.setattr(sandbox, "run", timed_out)
    rig = Rig(work)
    first = await run_checked(rig, repo, check=plain("true", send_backs=0))
    assert results(rig, first) == [("timeout", "review")]


async def test_a_protected_path_that_appears_stops_the_loop(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await run_checked(rig, repo, check=plain("mkdir .claude; echo hi; exit 1"))
    [entry] = checks(rig, first)
    assert (entry["result"], entry["appeared"]) == ("tampered", [".claude"])
    assert len(workers(rig)) == 1, "nothing is sent back"
    [item] = rig.state.open_inbox()
    assert item.title.startswith("a protected path appeared during the check: .claude; ")
    assert item.detail.splitlines()[0] == "a protected path appeared during the check: .claude"


async def test_a_check_that_cannot_run_ends_as_an_error(
    work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(argv: list[str], **_: Any) -> SandboxResult:
        raise ElamError("no usable sandbox: it went away")

    monkeypatch.setattr(sandbox, "run", refused)
    rig = Rig(work)
    first = await run_checked(rig, repo)
    assert results(rig, first) == [("error", "review")]
    assert checks(rig, first)[0]["why"] == "no usable sandbox: it went away"
    [item] = rig.state.open_inbox()
    assert item.title.startswith("check could not run: no usable sandbox: it went away; ")


@pytest.mark.parametrize("where", ["run", "after"])
async def test_whatever_breaks_around_a_check_it_ends_with_an_item(
    work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the disk is on fire")

    if where == "run":
        monkeypatch.setattr(sandbox, "run", broken)
    else:
        monkeypatch.setattr(SessionManager, "_after_check", broken)
    rig = Rig(work)
    first = await run_checked(rig, repo)
    [entry] = checks(rig, first)
    assert entry["result"] == "error" and "the disk is on fire" in entry["why"]
    assert [item.kind for item in rig.state.open_inbox()] == ["review"]
    assert rig.manager._checks == {}


async def test_a_check_whose_folder_is_gone_ends_as_an_error(work: Path, repo: Path) -> None:
    import shutil

    rig = Rig(work, max_checks=1)
    blocker = rig.manager.start(
        harness="mock",
        prompt="hi",
        cwd=repo,
        check=plain("until [ -e go.txt ]; do sleep 0.02; done"),
    )
    await until(lambda: blocker in rig.manager._checks)
    folder = work / "gone"
    folder.mkdir()
    git(folder, "init", "-q")
    waiting = rig.manager.start(harness="mock", prompt=WORK, cwd=folder, check=plain("true"))
    await until(lambda: waiting in rig.manager._checks)
    shutil.rmtree(folder)  # while its check waits for the one slot
    (repo / "go.txt").write_text("")
    await settle(rig)
    [entry] = checks(rig, waiting)
    assert entry["result"] == "error" and "not a directory" in entry["why"]
    assert [i.kind for i in rig.state.open_inbox() if i.session_id == waiting] == ["review"]


REFUSED_THEN_DONE = '!write done.txt y\n!deny Bash {"command": "test -f done.txt"}\ndone'


@pytest.mark.parametrize("with_judge", [False, True])
async def test_a_refused_call_and_a_passing_check_go_on_as_any_pass(
    work: Path, repo: Path, with_judge: bool
) -> None:
    rig = Rig(work)
    judge = judged(rig, [PASS])
    options = {"judge": {"harness": "judge-mock"}} if with_judge else {}
    first = await run_checked(rig, repo, prompt=REFUSED_THEN_DONE, **options)

    assert rig.state.sessions[first].denials == 1
    assert results(rig, first) == [("pass", "judge" if with_judge else "review")]
    assert len(judge.requests) == (1 if with_judge else 0)
    [item] = rig.state.open_inbox()  # no permission item
    assert item.kind == "review"
    judged_words = "the judge passed it; " if with_judge else ""
    assert item.title == (
        f"check passed; {judged_words}1 changed file to review; 1 refused call, not approved"
    )
    assert item.data["refused_total"] == 1 and item.data["refused"][0]["tool_name"] == "Bash"
    assert "denials" not in item.data, "accepting it must not read as allowing anything"
    assert "refused calls (1), not approved:\n  Bash: Bash needs approval" in item.detail


async def test_a_refused_call_and_a_failing_check_open_the_permission_item(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    first = await run_checked(
        rig, repo, prompt='!deny Deploy {"to": "prod"}\nwaiting', check=plain(FAIL_ONCE)
    )
    assert results(rig, first) == [("fail", "permission")]
    assert len(workers(rig)) == 1, "nothing is sent back"
    [item] = rig.state.open_inbox()
    assert item.kind == "permission"
    assert item.title == "mock was refused 1 tool call: Deploy; check failed"
    assert item.data["denials"][0]["rule"] == "Deploy" and item.data["check"]["result"] == "fail"
    lines = item.detail.splitlines()
    assert lines[0].startswith("Deploy: Deploy needs approval (approving allows: Deploy)")
    assert f"check: {FAIL_ONCE}: fail, exit 1 (no sandbox)" in lines

    # Approved, the conversation goes on, and its clean run is checked as any other.
    rig.manager.resolve_inbox(item.id, "approve")
    await settle(rig)
    assert workers(rig)[1].reason == "approved" and workers(rig)[1].denials == 0
    assert results(rig, first) == [
        ("fail", "permission"),
        ("fail", "sent_back"),
        ("pass", "review"),
    ]
    [review] = rig.state.open_inbox()
    assert review.kind == "review" and review.title.startswith("check passed; ")


async def test_a_refused_call_and_a_protected_path_name_the_path_first(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    first = await run_checked(
        rig, repo, prompt='!deny Deploy {"to": "prod"}\nwaiting', check=plain("touch .envrc")
    )
    assert results(rig, first) == [("tampered", "permission")]
    [item] = rig.state.open_inbox()
    assert item.kind == "permission"
    assert item.title.startswith("a protected path appeared during the check: .envrc; mock was")
    assert item.detail.splitlines()[0] == "a protected path appeared during the check: .envrc"


async def test_a_failed_run_still_gets_no_check(work: Path, repo: Path) -> None:
    rig = Rig(work)
    failed = await run_checked(rig, repo, prompt="!fail it broke")
    assert checks(rig, failed) == []
    assert [item.kind for item in rig.state.open_inbox()] == ["failed"]
    refused_and_failed = await run_checked(rig, repo, prompt="!deny Deploy {}\n!fail broke")
    assert checks(rig, refused_and_failed) == []
    assert "permission" in [item.kind for item in rig.state.open_inbox()]


# ------------------------------------------------------- the note to the agent


class Recording(MockAdapter):
    """The mock agent, keeping the prompt each run was handed."""

    def __init__(self) -> None:
        self.handed: list[str] = []

    def launch(self, request: Any) -> Any:
        if not self.handed or self.handed[-1] is not request.prompt:
            self.handed.append(request.prompt)
        return super().launch(request)


async def test_the_agent_is_told_about_the_check_once_and_the_stored_prompt_is_not(
    work: Path, tested: Path
) -> None:
    rig = Rig(work)
    agent = Recording()
    rig.manager._adapters["mock"] = agent
    first = await run_checked(
        rig,
        tested,
        prompt="!write done.txt y\nall done",
        check=plain(FAIL_ONCE.replace("done.txt", "more.txt"), fixed=["tests"], at_least=0.5),
    )
    note = agent.handed[0]
    assert note.startswith(
        "A check decides when this task is done. When you finish, this command is run for you "
        "in this folder, and its output comes back to you if it fails:\n"
        f"    {FAIL_ONCE.replace('done.txt', 'more.txt')}\nDo not run it yourself.\n"
        "Leave these paths exactly as they are: tests.\n"
        "The last number on the last line of its output must be at least 0.5.\n"
        "\nThe task:\n!write done.txt y\nall done"
    )
    assert rig.state.sessions[first].prompt == "!write done.txt y\nall done"
    assert rig.state.sessions[first].result == "all done", "the task's last line stays last"
    # The send-back is not given the note again; it says the check runs again.
    second = next(prompt for prompt in agent.handed[1:] if "did not pass" in prompt)
    assert "A check decides" not in second and checking.AGAIN in second


async def test_a_judge_is_given_the_persons_task_without_the_note(work: Path, repo: Path) -> None:
    rig = Rig(work)
    judge = judged(rig, [PASS])
    await run_checked(rig, repo, judge={"harness": "judge-mock"})
    [request] = judge.requests
    assert "A check decides" not in request.prompt and WORK in request.prompt


async def test_a_planned_worker_is_told_about_the_check(work: Path, repo: Path) -> None:
    from test_plan import Scripted

    rig = Rig(work)
    agent = Recording()
    rig.manager._adapters["mock"] = agent
    rig.manager._adapters["planner-mock"] = Scripted("planner-mock", ["1. Do it.\nDONE WHEN:\n- x"])
    rig.manager._adapters["check-mock"] = Scripted("check-mock", ["fine\nVERDICT: AGREE"])
    rig.manager.start_plan(
        task="!write done.txt yes",
        cwd=repo,
        plan={"planner": {"harness": "planner-mock"}, "judge": {"harness": "check-mock"}},
        harness="mock",
        check=plain("test -f done.txt"),
    )
    await settle(rig)
    handed = agent.handed[-1]  # the first is the plan's own check of the request
    assert handed.startswith("A check decides when this task is done.")
    assert "    test -f done.txt\n" in handed and "\nThe task:\n" in handed
    [worker] = workers(rig)
    assert not worker.prompt.startswith("A check decides")


# ------------------------------------------------------------- with a judge


async def test_the_check_runs_before_the_judge_and_a_fail_never_reaches_it(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    judge = judged(rig, [PASS])
    first = await run_checked(
        rig,
        repo,
        prompt="!write a.txt first\ndone",
        check=plain(FAIL_ONCE),
        judge={"harness": "judge-mock"},
    )

    assert results(rig, first) == [("fail", "sent_back"), ("pass", "judge")]
    [request] = judge.requests  # only the work whose check passed
    assert "=== THE PERSON'S CHECK ===" in request.prompt
    assert f"the command `{FAIL_ONCE}` exited with status 0" in request.prompt
    assert "!write done.txt ok\n" not in request.prompt.split("THE PERSON'S CHECK")[1]
    finished = [e.type for e in rig.store.read(types=[ev.CHECK_FINISHED, ev.SESSION_CREATED])]
    assert finished[-2:] == [ev.CHECK_FINISHED, ev.SESSION_CREATED], "the judge came after"
    [verdict] = rig.state.verdicts[first]
    assert verdict["verdict"] == "pass"
    [item] = rig.state.open_inbox()
    assert item.title == "check passed; the judge passed it; 2 changed files to review"


@pytest.mark.parametrize("send_backs", [0, 1])
async def test_a_check_that_still_fails_at_its_cap_never_reaches_the_judge(
    work: Path, repo: Path, send_backs: int
) -> None:
    rig = Rig(work)
    judge = judged(rig, [PASS])
    first = await run_checked(
        rig,
        repo,
        check=plain("exit 3", send_backs=send_backs),
        judge={"harness": "judge-mock"},
    )

    # Out of send-backs, the failed work is the person's. The judge is shown nothing.
    assert results(rig, first) == [("fail", "sent_back")] * send_backs + [("fail", "review")]
    assert judge.requests == [] and judges(rig) == []
    assert rig.state.verdicts.get(first, []) == []
    [item] = rig.state.open_inbox()
    assert item.title.startswith("check failed; " if send_backs == 0 else "check still fails")


async def test_dismissing_a_refused_call_beside_a_failed_check_leaves_the_work_to_review(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    first = await run_checked(
        rig,
        repo,
        prompt='!write a.txt first\n!deny Bash {"command": "ls"}\ndone',
        check=plain("exit 3"),
    )
    [permission] = rig.state.open_inbox()
    assert permission.kind == "permission" and results(rig, first) == [("fail", "permission")]

    rig.manager.resolve_inbox(permission.id, "dismiss")

    [item] = rig.state.open_inbox()
    assert (item.kind, item.data["paths"]) == ("review", ["a.txt"])
    assert item.title.startswith("check failed; 1 changed file to review")
    assert len(workers(rig)) == 1, "nothing was sent back"


async def test_a_judges_send_back_is_followed_by_the_check(work: Path, repo: Path) -> None:
    rig = Rig(work)
    judged(rig, ["add b\n!write b.txt second\nVERDICT: REVISE", PASS])
    first = await run_checked(
        rig, repo, check=plain("test -f done.txt"), judge={"harness": "judge-mock"}
    )
    assert len(workers(rig)) == 2 and len(judges(rig)) == 2
    assert workers(rig)[1].sent_back_by == "judge"
    assert results(rig, first) == [("pass", "judge"), ("pass", "judge")]
    order = [
        (e.type, e.session_id) for e in rig.store.read(types=[ev.CHECK_FINISHED, ev.JUDGE_VERDICT])
    ]
    assert [kind for kind, _ in order] == [
        ev.CHECK_FINISHED,
        ev.JUDGE_VERDICT,
        ev.CHECK_FINISHED,
        ev.JUDGE_VERDICT,
    ]


async def test_the_two_caps_are_counted_apart(work: Path, repo: Path) -> None:
    rig = Rig(work)
    judged(rig, ["more\nVERDICT: REVISE"] * 5)
    first = await run_checked(
        rig,
        repo,
        prompt="!write a.txt first\ndone",
        check=plain(FAIL_ONCE, send_backs=1),
        judge={"harness": "judge-mock", "send_backs": 1},
    )
    # The check sends back once, then the judge once, and the second judge verdict ends it.
    assert [w.sent_back_by for w in workers(rig)] == [None, "check", "judge"]
    assert [v["next"] for v in rig.state.verdicts[first]] == ["sent_back", "review"]
    [item] = rig.state.open_inbox()
    assert item.title.startswith("check passed; the judge still wants changes; ")


async def test_what_a_check_leaves_is_neither_drift_nor_a_folder_change(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    judge = judged(rig, [PASS, PASS])
    first = await run_checked(
        rig,
        repo,
        prompt="!write a.txt first\ndone",
        check=plain("echo made > out.txt"),
        judge={"harness": "judge-mock"},
    )
    [verdict] = rig.state.verdicts[first]
    assert (verdict["verdict"], verdict["folder_changed"], verdict["why"]) == ("pass", False, None)
    assert "+first" in judge.requests[0].prompt and "+made" not in judge.requests[0].prompt
    [entry] = checks(rig, first)
    assert entry["changed_paths"] == ["out.txt"] and entry["tree"]
    [item] = rig.state.open_inbox()
    assert item.data["paths"] == ["a.txt", "out.txt"] and item.data["check_paths"] == ["out.txt"]
    assert item.data["tree"] == entry["tree"], "the review shows the folder as it is"
    assert "changed by the check: out.txt" in item.detail
    found = await rig.manager.diff(first)
    assert [change["path"] for change in found["files"]] == ["a.txt", "out.txt"]

    rig.manager.continue_session(first, "!write c.txt third\ndone")
    await settle(rig)
    assert workers(rig)[-1].drift == [], "what the check left is not drift"


# ----------------------------------------------- who gets a check, and where from


async def test_a_judge_a_planner_and_a_plans_judge_never_get_a_check(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    for role in ("judge", "planner"):
        with pytest.raises(ElamError, match="never given a rule, a variable, a judge or a check"):
            rig.manager.start(harness="mock", prompt="x", cwd=repo, role=role, check=plain("true"))
    judged(rig, [PASS])
    await run_checked(rig, repo, judge={"harness": "judge-mock"})
    assert [s.check for s in judges(rig)] == [None]


async def test_a_planned_worker_gets_the_check(work: Path, repo: Path) -> None:
    from test_plan import Scripted

    rig = Rig(work)
    rig.manager._adapters["planner-mock"] = Scripted("planner-mock", ["1. Do it.\nDONE WHEN:\n- x"])
    rig.manager._adapters["check-mock"] = Scripted("check-mock", ["fine\nVERDICT: AGREE"])
    plan_id = rig.manager.start_plan(
        task="!write done.txt yes",
        cwd=repo,
        plan={"planner": {"harness": "planner-mock"}, "judge": {"harness": "check-mock"}},
        harness="mock",
        check=plain("test -f done.txt"),
    )
    await settle(rig)
    plan = rig.state.plans[plan_id]
    assert plan.worker["check"]["command"] == "test -f done.txt"
    readers = [s for s in rig.state.sessions.values() if s.role != "worker"]
    assert readers and all(s.check is None for s in readers)
    [worker] = workers(rig)
    assert worker.check is not None and worker.plan_id == plan_id
    assert results(rig, worker.id) == [("pass", "review")]


async def test_only_the_start_request_sets_the_check(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await run_checked(rig, repo, check=plain("exit 3", send_backs=0))
    setup = rig.state.sessions[first].check
    [item] = rig.state.open_inbox()
    rig.manager.resolve_inbox(item.id, "send_back", note="again")
    await settle(rig)
    later = rig.manager.start(
        harness="mock",
        prompt="x",
        cwd=repo,
        parent=workers(rig)[-1],
        check=plain("true"),  # a later request cannot change it
    )
    await settle(rig)
    assert all(s.check == setup for s in workers(rig))
    assert rig.state.sessions[later].check == setup
    assert [entry["command"] for entry in checks(rig, first)] == ["exit 3"] * 3


async def test_the_check_gets_the_base_environment_only(
    work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    rig = Rig(work)
    first = await run_checked(
        rig,
        repo,
        prompt="!env SSH_AUTH_SOCK",
        check=plain('echo "sock=${SSH_AUTH_SOCK:-none}"; exit 1', send_backs=0),
        env_names=["SSH_AUTH_SOCK"],
    )
    assert rig.messages(first)[-1] == "SSH_AUTH_SOCK is set", "the worker was granted it"
    assert checks(rig, first)[0]["output"] == "sock=none\n", "the check was not"


# ------------------------------------------------------------- fixed paths


@pytest.fixture
def tested(repo: Path) -> Path:
    (repo / "tests").mkdir()
    (repo / "tests" / "test_a.py").write_text("assert True\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "tests")
    return repo


async def test_a_change_to_a_fixed_path_goes_back_without_running_the_check(
    work: Path, tested: Path
) -> None:
    rig = Rig(work)
    first = await run_checked(
        rig,
        tested,
        prompt="!write tests/test_a.py assert False\n!write done.txt y",
        check=plain("touch ran.txt", fixed=["tests/"], send_backs=1),
    )
    assert results(rig, first) == [("fixed_changed", "sent_back"), ("fixed_changed", "review")]
    assert checks(rig, first)[0]["fixed_paths"] == ["tests/test_a.py"]
    assert not (tested / "ran.txt").exists(), "the check never ran"
    second = workers(rig)[1]
    assert second.sent_back_by == "check" and "- tests/test_a.py" in second.prompt
    [item] = rig.state.open_inbox()
    assert item.title.startswith("fixed paths still changed after 1 send-back; ")
    assert "fixed paths changed: tests/test_a.py" in item.detail


async def test_fixed_paths_left_alone_let_the_check_run(work: Path, tested: Path) -> None:
    rig = Rig(work)
    first = await run_checked(
        rig, tested, check=plain("test -f done.txt", fixed=["tests", "README.md"])
    )
    assert results(rig, first) == [("pass", "review")]


async def test_a_fixed_path_in_a_subfolder_is_matched_where_git_names_it(
    work: Path, tested: Path
) -> None:
    sub = tested / "pkg"
    (sub / "tests").mkdir(parents=True)
    (sub / "tests" / "t.py").write_text("x\n")
    git(tested, "add", "-A")
    git(tested, "commit", "-q", "-m", "pkg")
    rig = Rig(work)
    first = await run_checked(
        rig, sub, prompt="!write tests/t.py y", check=plain("true", fixed=["tests"], send_backs=0)
    )
    assert results(rig, first) == [("fixed_changed", "review")]
    assert checks(rig, first)[0]["fixed_paths"] == ["pkg/tests/t.py"]


async def test_fixed_paths_need_a_checkout(work: Path) -> None:
    folder = work / "plain"
    folder.mkdir()
    rig = Rig(work)
    with pytest.raises(ElamError, match="--fixed needs a git checkout, and .*plain is not in"):
        rig.manager.start(
            harness="mock", prompt="x", cwd=folder, check=plain("true", fixed=["tests"])
        )
    with pytest.raises(ElamError, match="a fixed path must be relative"):
        rig.manager.start(harness="mock", prompt="x", cwd=folder, check=plain("t", fixed=["/a"]))


async def test_fixed_paths_with_no_frozen_trees_are_an_error_not_a_pass(
    work: Path, tested: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SessionManager, "_fixed_changed", lambda *_: None)
    rig = Rig(work)
    first = await run_checked(rig, tested, check=plain("true", fixed=["tests"]))
    assert results(rig, first) == [("error", "review")]


# ----------------------------------------------------------------- metrics


@pytest.mark.parametrize(
    ("command", "bounds", "result", "number"),
    [
        ("echo 'accuracy 0.93'", {"at_least": 0.9}, "pass", 0.93),
        ("echo 'accuracy 0.93'", {"at_least": 0.9, "at_most": 0.95}, "pass", 0.93),
        ("echo 'accuracy 0.85'", {"at_least": 0.9}, "fail", 0.85),
        ("echo 'loss 0.4'", {"at_most": 0.3}, "fail", 0.4),
        ("echo 'no score today'", {"at_least": 0.9}, "no_number", None),
        ("echo 'accuracy 0.99'; exit 2", {"at_least": 0.9}, "fail", 0.99),
    ],
)
async def test_a_number_must_be_within_the_bounds(
    work: Path, repo: Path, command: str, bounds: dict[str, float], result: str, number: Any
) -> None:
    rig = Rig(work)
    first = await run_checked(rig, repo, check=plain(command, send_backs=0, **bounds))
    [entry] = checks(rig, first)
    assert (entry["result"], entry["number"]) == (result, number)


# ------------------------------------------------------------- the sandbox


async def test_without_a_sandbox_the_start_is_refused_with_the_way_out(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    with pytest.raises(ElamError) as refused:
        rig.manager.start(harness="mock", prompt=WORK, cwd=repo, check={"command": "true"})
    message = str(refused.value)
    assert "cannot run in a sandbox here: bwrap is not installed" in message
    assert "install bubblewrap" in message and "--check-unsandboxed" in message
    assert rig.state.sessions == {}, "nothing started"


async def test_a_check_is_sandboxed_by_default(
    work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    sandbox._detected = A_SANDBOX
    calls: list[dict[str, Any]] = []

    async def boxed(argv: list[str], **options: Any) -> SandboxResult:
        calls.append({"argv": list(argv), **options})
        return SandboxResult(0, False, "ok\n", 3, False, 0.2, sandbox.KIND_BWRAP)

    monkeypatch.setattr(sandbox, "run", boxed)
    rig = Rig(work, state_home=work.parent / "state")
    first = await run_checked(
        rig, repo, check={"command": "pytest -q"}, env_names=["SSH_AUTH_SOCK"]
    )
    [call] = calls
    assert call["argv"] == checking.argv({"command": "pytest -q"}) or system.WINDOWS
    assert (call["unsandboxed"], call["network"]) == (False, False)
    assert call["state_home"] == work.parent / "state" and call["folder"] == repo
    assert call["env"] == child_env() and "SSH_AUTH_SOCK" not in call["env"]
    started = rig.store.read(types=[ev.CHECK_STARTED])[0].data
    assert (started["sandbox"], started["unsandboxed"]) == ("bwrap", False)
    [entry] = checks(rig, first)
    assert (entry["sandbox"], entry["unsandboxed"]) == ("bwrap", False)
    [item] = rig.state.open_inbox()
    assert item.data["check"]["sandbox"] == "bwrap" and "(sandbox: bwrap)" in item.detail


async def test_unsandboxed_is_stored_and_said_everywhere(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await run_checked(rig, repo)
    assert rig.state.sessions[first].check["unsandboxed"] is True
    assert rig.store.read(types=[ev.CHECK_STARTED])[0].data["unsandboxed"] is True
    assert checks(rig, first)[0]["unsandboxed"] is True
    assert rig.state.open_inbox()[0].data["check"]["unsandboxed"] is True


# ------------------------------------------------- cancel, shutdown, restart


BLOCK = "echo $$ > pid.txt; until [ -e go.txt ]; do sleep 0.02; done"


async def _blocked(rig: Rig, repo: Path) -> tuple[str, int]:
    first = rig.manager.start(harness="mock", prompt=WORK, cwd=repo, check=plain(BLOCK, timeout=60))
    await until(lambda: (repo / "pid.txt").exists() and (repo / "pid.txt").read_text().strip())
    return first, int((repo / "pid.txt").read_text())


async def test_cancelling_the_worker_session_stops_its_check(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first, pid = await _blocked(rig, repo)
    assert rig.state.sessions[first].status == "finished"
    assert rig.manager.cancel(first) == "check"
    await settle(rig)
    assert results(rig, first) == [("cancelled", "review")]
    [item] = rig.state.open_inbox()
    assert item.title.startswith("check cancelled; ")
    assert rig.state.sessions[first].status == "finished", "the worker's own run stands"
    await until(lambda: process_gone(pid))
    assert len(rig.store.read(types=[ev.CHECK_FINISHED])) == 1


async def test_a_follow_up_waits_for_the_check(work: Path, repo: Path) -> None:
    from elamness.errors import Conflict

    rig = Rig(work)
    first, _ = await _blocked(rig, repo)
    with pytest.raises(Conflict, match="the check of this conversation is still running"):
        rig.manager.continue_session(first, "more")
    (repo / "go.txt").write_text("")
    await settle(rig)


async def test_shutting_down_stops_running_checks(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first, pid = await _blocked(rig, repo)
    await rig.manager.shutdown()
    await settle(rig)
    [entry] = checks(rig, first)
    assert (entry["result"], entry["why"]) == (
        "interrupted",
        "the daemon stopped while the check was running",
    )
    [item] = rig.state.open_inbox()
    assert item.kind == "review" and item.title.startswith("check interrupted: ")
    await until(lambda: process_gone(pid))


async def test_a_check_cut_off_by_a_restart_is_interrupted(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first, _ = await _blocked(rig, repo)
    # The old daemon is gone without a word: only the log is left.
    running = rig.manager._checks.pop(first)
    running.done = True
    assert running.task is not None
    running.task.cancel()
    await settle(rig)
    assert checks(rig, first)[0]["result"] is None

    again = SessionManager(
        rig.store,
        rig.state,
        {"mock": MockAdapter()},
        allowed_roots=[work],
        objects=work.parent / "objects",
    )
    again.interrupt_stale()
    assert results(rig, first) == [("interrupted", "review")]
    [item] = rig.state.open_inbox()
    assert item.kind == "review" and item.data["paths"] == ["done.txt"]
    again.interrupt_stale()
    assert len(rig.store.read(types=[ev.CHECK_FINISHED])) == 1


async def test_at_most_two_checks_run_at_once(work: Path) -> None:
    rig = Rig(work)
    folders = []
    for name in ("one", "two", "three"):
        folder = work / name
        folder.mkdir()
        folders.append(folder)
        rig.manager.start(
            harness="mock",
            prompt="hi",
            cwd=folder,
            check=plain("touch started.txt; until [ -e ../go.txt ]; do sleep 0.02; done"),
        )
    await until(lambda: len(rig.store.read(types=[ev.CHECK_STARTED])) == 3)
    await until(lambda: sum((f / "started.txt").exists() for f in folders) == 2)
    assert sum((f / "started.txt").exists() for f in folders) == 2, "the third waits its turn"
    (work / "go.txt").write_text("")
    await settle(rig)
    assert all((f / "started.txt").exists() for f in folders)
    assert [e.data["result"] for e in rig.store.read(types=[ev.CHECK_FINISHED])] == ["pass"] * 3


# ------------------------------------------------------------------ old logs


def test_a_log_written_before_checks_replays_with_them_empty() -> None:
    lines = (FIXTURES / "log_milestone0.jsonl").read_text().splitlines()
    state = State.replay(Event.model_validate(json.loads(line)) for line in lines if line)
    assert state.sessions and state.checks == {}
    assert all(s.check is None and s.tree_checked is None for s in state.sessions.values())


def test_a_check_end_with_no_start_or_twice_still_folds() -> None:
    state = State()
    state.apply(Event(seq=1, type=ev.SESSION_CREATED, session_id="ses_a", data={"harness": "m"}))
    state.apply(Event(seq=2, type=ev.CHECK_FINISHED, session_id="ses_a", data={"result": "pass"}))
    state.apply(Event(seq=3, type=ev.CHECK_FINISHED, session_id="ses_a", data={"result": "fail"}))
    assert [entry["result"] for entry in state.checks["ses_a"]] == ["pass"]


# ------------------------------------------------------- through the daemon


def test_a_checked_run_from_the_terminal(
    start_daemon: Callable[..., Running], repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_cli import Elam

    running = start_daemon()
    elam = Elam(running, capsys)
    out = elam(
        "run", "mock", "-C", str(repo), "--check", FAIL_ONCE, "--check-unsandboxed",
        "--check-send-backs", "2", "!write a.txt first\ndone",
    )  # fmt: skip
    assert f"check     {FAIL_ONCE}  (up to 2 send-backs; timeout 600 s; no sandbox" in out
    assert f"check     {FAIL_ONCE}  (round 1, no sandbox, as asked)" in out
    assert "check     failed (exit 1" in out and "->  sent back to the worker" in out
    assert "          | !write done.txt ok" in out
    assert "(sent back by the check; continues ses_" in out
    assert "check     passed (exit 0" in out and "->  over to you" in out
    assert "needs you: [review] check passed; 2 changed files to review" in out

    [item] = elam.json("inbox")
    first = elam.json("ls")[-1]["id"]
    shown = elam("show", first)
    assert f"check:           {FAIL_ONCE}  (up to 2 send-backs" in shown
    assert "check:           failed (exit 1" in shown
    found = running.client.request("GET", f"/v1/sessions/{item['session_id']}/conversation")
    assert [entry["result"] for entry in found["checks"]] == ["fail", "pass"]

    for option in ("--check-timeout", "--check-send-backs", "--at-least", "--at-most", "--fixed"):
        value = ["t"] if option == "--fixed" else ["1"]
        said = elam("run", "mock", "-C", str(repo), option, *value, "x", code=1)
        assert f"{option} needs --check" in said
    for flag in ("--check-network", "--check-unsandboxed"):
        assert f"{flag} needs --check" in elam("run", "mock", "-C", str(repo), flag, "x", code=1)
    said = elam("run", "mock", "-C", str(repo), "--check", "true", "x", code=1)
    assert "--check-unsandboxed" in said and "bwrap is not installed" in said


def test_refused_calls_and_a_check_from_the_terminal(
    start_daemon: Callable[..., Running], repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_cli import Elam

    elam = Elam(start_daemon(), capsys)
    passed = elam(
        "run", "mock", "-C", str(repo), "--check", "test -f done.txt", "--check-unsandboxed",
        REFUSED_THEN_DONE,
    )  # fmt: skip
    assert "x refused  Bash" in passed and "check     passed (exit 0" in passed
    assert (
        "needs you: [review] check passed; 1 changed file to review; 1 refused call, not approved"
    ) in passed
    assert "           refused calls (1), not approved:" in passed
    [review] = elam.json("inbox")
    assert elam("accept", review["id"]).strip() == f"{review['id']}: accepted"

    failed = elam(
        "run", "mock", "-C", str(repo), "--check", "test -f never.txt", "--check-unsandboxed",
        '!deny Deploy {"to": "prod"}\nwaiting', code=3,
    )  # fmt: skip
    assert "->  over to you, with the refused calls" in failed
    assert "needs you: [permission] mock was refused 1 tool call: Deploy; check failed" in failed
    assert "check: test -f never.txt: fail, exit 1 (no sandbox)" in failed
    assert "elam approve inb_" in failed
    [item] = elam.json("inbox")
    assert elam("show", item["session_id"]).count("check:           failed (exit 1") == 1


def test_a_passed_check_with_nothing_to_see_ends_the_run_quietly(
    start_daemon: Callable[..., Running], repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_cli import Elam

    elam = Elam(start_daemon(), capsys)
    out = elam("run", "mock", "-C", str(repo), "--check", "true", "--check-unsandboxed", "hi")
    assert "check     passed (exit 0" in out and "->  nothing left to review" in out
    assert "needs you" not in out


def test_cancel_from_the_terminal_stops_a_check(
    start_daemon: Callable[..., Running], repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from helpers import wait_until
    from test_cli import Elam

    elam = Elam(start_daemon(), capsys)
    session_id = elam(
        "run", "mock", "-C", str(repo), "-d", "--check", BLOCK, "--check-unsandboxed", WORK
    ).strip()
    wait_until(lambda: (repo / "pid.txt").exists())
    assert elam("cancel", session_id).strip() == f"{session_id}: check cancelled"
    wait_until(lambda: elam.json("inbox"))
    [item] = elam.json("inbox")
    assert item["title"].startswith("check cancelled; ")


def _post(running: Running, body: dict[str, Any], path: str = "/v1/sessions") -> Any:
    from helpers import call

    status, found = call(
        running.port,
        "POST",
        path,
        headers={
            "Authorization": f"Bearer {running.core.token}",
            "Host": f"127.0.0.1:{running.port}",
            "Content-Type": "application/json",
        },
        body=json.dumps(body).encode(),
    )
    return status, found


def test_the_api_takes_a_check_and_says_plainly_what_is_wrong(daemon: Running, repo: Path) -> None:
    base = {"harness": "mock", "prompt": WORK, "cwd": str(repo)}
    for check, message in (
        ({"command": ""}, "a check needs a command"),
        ({"command": "x", "unsandboxed": True, "retries": 2}, "unknown field in the check"),
        ({"command": "x", "unsandboxed": True, "timeout": 0}, "between 1 and 86400"),
        ({"command": "x", "unsandboxed": True, "send_backs": 11}, "between 0 and 10"),
        ({"command": "x", "unsandboxed": True, "fixed": ["../x"]}, "empty part, . or .."),
        ({"command": "x"}, "cannot run in a sandbox here"),
        ("pytest", "check"),
    ):
        status, found = _post(daemon, {**base, "check": check})
        assert 400 <= status < 500, (check, found)
        assert message in found["error"]["message"], found
    status, found = _post(
        daemon,
        {"harness": "mock", "prompt": "x", "check": {"command": "x"}},
        "/v1/sessions/x/continue",
    )
    assert status in (400, 404)

    status, found = _post(daemon, {**base, "check": plain("test -f done.txt")})
    assert status == 201 and found["session"]["check"]["command"] == "test -f done.txt"
    session_id = found["session"]["id"]
    from helpers import wait_until

    wait_until(lambda: daemon.core.state.checks.get(session_id, [{}])[-1].get("result"))
    conversation = daemon.client.request("GET", f"/v1/sessions/{session_id}/conversation")
    assert [entry["result"] for entry in conversation["checks"]] == ["pass"]
    detail = daemon.client.request("GET", f"/v1/sessions/{session_id}")
    assert [entry["result"] for entry in detail["checks"]] == ["pass"]
    status, found = _post(
        daemon,
        {**base, "check": plain("true"), "plan": {"planner": {"harness": "mock"},
                                                  "judge": {"harness": "mock"}}},
    )  # fmt: skip
    assert status == 201 and found["plan"]["worker"]["check"]["command"] == "true"
