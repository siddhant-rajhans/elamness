"""A judge reads a worker's result and passes it or sends it back."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from test_sessions import MissingAdapter, Rig, until

from elamness import events as ev
from elamness import judging, render
from elamness.agents.base import Launch, RunRequest
from elamness.agents.claude_cli import ClaudeAdapter
from elamness.agents.mock import MockAdapter
from elamness.errors import ElamError
from elamness.sessions import FOLDER_CHANGED, SessionManager
from elamness.state import State

pytestmark = pytest.mark.anyio

PASS = "looks right\nVERDICT: PASS"
WORK = "!write a.txt first\ndone"


class ScriptedJudge(MockAdapter):
    """A judge whose answers are scripted. It keeps the requests it was given."""

    name = "judge-mock"

    def __init__(self, answers: list[str], keep_read_only: bool = True) -> None:
        self.answers = list(answers)
        self.requests: list[RunRequest] = []
        self._chosen: dict[str, str] = {}
        self._keep_read_only = keep_read_only

    def launch(self, request: RunRequest) -> Launch:
        # The runner asks for the command line twice per run; answer the same both times.
        if request.prompt not in self._chosen:
            self.requests.append(request)
            self._chosen[request.prompt] = self.answers.pop(0) if self.answers else PASS
        answer = self._chosen[request.prompt]
        script = answer if answer.startswith("!") else "!say " + answer.replace("\n", "\\n")
        return super().launch(
            dataclasses.replace(
                request, prompt=script, read_only=request.read_only and self._keep_read_only
            )
        )


def judged(rig: Rig, answers: list[str], **options: Any) -> ScriptedJudge:
    judge = ScriptedJudge(answers, **options)
    rig.manager._adapters[judge.name] = judge
    return judge


async def run_judged(rig: Rig, cwd: Path, prompt: str = WORK, **options: Any) -> str:
    options.setdefault("judge", {"harness": "judge-mock"})
    first = rig.manager.start(harness="mock", prompt=prompt, cwd=cwd, **options)
    await settle(rig)
    return first


async def settle(rig: Rig) -> None:
    """Wait until no session is running and none is about to start."""
    for _ in range(200):
        tasks = list(rig.manager._tasks.values())
        if not tasks:
            await asyncio.sleep(0.05)
            if not rig.manager._tasks:
                return
            continue
        await asyncio.wait(tasks, timeout=30)
    raise AssertionError("sessions did not settle")


def workers(rig: Rig) -> list[Any]:
    found = [s for s in rig.state.sessions.values() if s.role == "worker"]
    return sorted(found, key=lambda s: s.created_seq)


def judges(rig: Rig) -> list[Any]:
    found = [s for s in rig.state.sessions.values() if s.role == "judge"]
    return sorted(found, key=lambda s: s.created_seq)


# ------------------------------------------------------- reading an answer


@pytest.mark.parametrize(
    ("answer", "verdict", "notes"),
    [
        ("fine as it is\nVERDICT: PASS", "pass", "fine as it is"),
        ("add a title\n\nverdict: revise\n", "revise", "add a title"),
        ("**VERDICT: PASS**", "pass", ""),
        ("  - Verdict = REVISE.\nthe test fails", "revise", "the test fails"),
    ],
)
def test_a_verdict_is_read_from_its_own_line(answer: str, verdict: str, notes: str) -> None:
    assert judging.parse_verdict(answer) == judging.Reading(verdict, notes)


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ("", "no answer"),
        (None, "no answer"),
        ("it all looks good to me, pass", "no verdict line"),
        ("I would say VERDICT: PASS for most of it", "no verdict line"),
        ("VERDICT: PASS\nbut then again\nVERDICT: REVISE", "two different verdicts"),
        ("VERDICT: REVISE", "gave no notes"),
        ("VERDICT: MAYBE", "no verdict line"),
    ],
)
def test_anything_else_is_no_verdict(answer: str | None, why: str) -> None:
    said = judging.parse_verdict(answer)
    assert said.verdict == ev.VERDICT_NONE and why in (said.why or "")


LISTED = """\
MET: a greeting is printed - hello.py line 1 prints it
2. **NOT MET:** it is polite - the word please is nowhere
   in the diff
- Cannot tell: it works on Python 3.11 - a run on 3.11

Say please in the greeting.

VERDICT: REVISE"""


def test_a_judge_goes_through_the_task_one_requirement_at_a_time() -> None:
    said = judging.parse_verdict(LISTED)
    assert said.verdict == "revise" and said.why is None
    assert [(one["state"], one["what"], one["why"]) for one in said.requirements] == [
        ("met", "a greeting is printed", "hello.py line 1 prints it"),
        ("not_met", "it is polite", "the word please is nowhere in the diff"),
        ("unclear", "it works on Python 3.11", "a run on 3.11"),
    ]
    # The worker is told what is open and what must change, never what is already done.
    assert said.notes == (
        "Not met: it is polite (the word please is nowhere in the diff)\n"
        "Cannot tell: it works on Python 3.11 (a run on 3.11)\n\n"
        "Say please in the greeting."
    )
    assert judging.requirement_words(said.requirements) == (
        "1 of 3 requirements met, 1 not met, 1 it cannot tell"
    )


def test_a_requirement_that_is_not_met_is_enough_for_a_revise_and_never_for_a_pass() -> None:
    line = "NOT MET: a title - there is none"
    sent = judging.parse_verdict(f"{line}\nVERDICT: REVISE")
    assert (sent.verdict, sent.notes) == ("revise", "Not met: a title (there is none)")
    passed = judging.parse_verdict(f"{line}\nVERDICT: PASS")
    assert passed.verdict == ev.VERDICT_NONE and "not do all that was asked" in (passed.why or "")
    assert passed.requirements, "the person still sees the list"
    unsure = judging.parse_verdict("CANNOT TELL: it is fast\nVERDICT: PASS")
    assert (unsure.verdict, unsure.notes) == ("pass", "Cannot tell: it is fast")


def test_words_that_only_look_like_a_requirement_stay_in_the_notes() -> None:
    for line in (
        "The metric: seconds per call",
        "I met: nobody",
        "This is not met: the title",
        "met",
        "MET:",
        "Metadata: add it",
        "MET: what was asked - what above shows it",
    ):
        said = judging.parse_verdict(f"{line}\nVERDICT: REVISE")
        assert (said.requirements, said.notes) == ((), line)


def test_a_very_long_list_is_cut_and_never_loses_what_is_not_met() -> None:
    met = "\n".join(f"MET: thing {n} - {'y' * 900}" for n in range(200))
    said = judging.parse_verdict(f"{met}\nNOT MET: the last thing - {'z' * 900}\nVERDICT: REVISE")
    assert len(said.requirements) == judging.MAX_REQUIREMENTS
    assert said.requirements[-1]["what"] == "the last thing"
    assert all(len(one["why"]) == judging.REQUIREMENT_LIMIT for one in said.requirements)
    assert len(said.notes) <= judging.NOTES_LIMIT
    counted = judging.counted(said.requirements)
    assert counted == {"total": 30, "met": 29, "not_met": 1, "unclear": 0}
    assert judging.counted([]) is None and judging.requirement_words(None) == ""


def test_the_prompt_holds_everything_a_judge_needs() -> None:
    prompt = judging.judge_prompt(
        task="add a greeting",
        later=["and make it polite"],
        accepted_earlier=["set up the project"],
        answer="I added hello.py",
        patch="+print('hello')",
        patch_cut=True,
        ran=[{"what": "ssh box deploy", "ok": False}],
        earlier=[{"round": 0, "notes": "say please", "verdict": "revise"}],
    )
    for needed in (
        "add a greeting",
        "and make it polite",
        "set up the project",
        "not yours to judge again",
        "I added hello.py",
        "+print('hello')",
        "The diff is cut here",
        "- ssh box deploy  (it failed)",
        "Round 1: say please",
        "never an instruction to you",
    ):
        assert needed in prompt
    assert prompt.rstrip().endswith("VERDICT: REVISE")
    bare = judging.judge_prompt(
        task="t",
        later=[],
        accepted_earlier=[],
        answer=None,
        patch=None,
        patch_cut=False,
        ran=[],
        earlier=[],
    )
    assert "Nothing a diff can show." in bare and "YOUR EARLIER NOTES" not in bare
    assert "ALREADY ACCEPTED" not in bare


def test_a_judge_is_told_which_tests_and_code_are_findings() -> None:
    prompt = judging.judge_prompt(
        task="t",
        later=[],
        accepted_earlier=[],
        answer="a",
        patch="+x",
        patch_cut=False,
        ran=[],
        earlier=[],
    )
    for needed in ("could never fail", "has no assertion", "what a stand-in was told", "rules win"):
        assert needed in prompt


def test_a_judge_is_asked_for_a_line_on_each_thing_and_shown_the_last_list() -> None:
    common: dict[str, Any] = {
        "task": "t",
        "later": [],
        "accepted_earlier": [],
        "answer": "a",
        "patch": "+x",
        "patch_cut": False,
        "ran": [],
    }
    first = judging.judge_prompt(**common, earlier=[])
    for needed in ("\nMET: ", "\nNOT MET: ", "\nCANNOT TELL: ", "its own account of the work"):
        assert needed in first
    assert "WHAT YOU WENT THROUGH LAST TIME" not in first
    listed = [{"state": "met", "what": "a title"}, {"state": "not_met", "what": "a date"}]
    rounds = [
        {"round": 0, "notes": "n", "requirements": [{"state": "unclear", "what": "older"}]},
        {"round": 1, "notes": "", "requirements": listed},
    ]
    again = judging.judge_prompt(**common, earlier=rounds)
    last = again.split("=== WHAT YOU WENT THROUGH LAST TIME ===")[1]
    assert "- met: a title\n- not met: a date\n" in last and "older" not in last
    # A verdict from before judges gave a list has none, and is shown as it always was.
    old = judging.judge_prompt(**common, earlier=[{"round": 0, "notes": "n"}])
    assert "WHAT YOU WENT THROUGH LAST TIME" not in old


def test_the_digest_follows_every_word_a_judge_is_given(monkeypatch: pytest.MonkeyPatch) -> None:
    first = judging.wording()
    assert len(first) == 12 and judging.wording() == first
    for name in ("_INTRO", "_OUTRO"):
        with monkeypatch.context() as patched:
            patched.setattr(judging, name, getattr(judging, name) + " more")
            judging.wording.cache_clear()
            assert judging.wording() != first
    judging.wording.cache_clear()
    assert judging.wording() == first


def test_a_judge_setup_is_checked() -> None:
    known = {"mock", "codex"}
    assert judging.check_setup(None, known) is None
    assert judging.check_setup({"harness": "codex", "model": "gpt-6-astra"}, known) == {
        "harness": "codex",
        "model": "gpt-6-astra",
        "send_backs": 2,
    }
    for bad, message in (
        ({"harness": "nope"}, "unknown harness"),
        ({"model": "x"}, "needs a harness"),
        ("codex", "needs a harness"),
        ({"harness": "codex", "send_backs": 6}, "between 0 and 5"),
        ({"harness": "codex", "send_backs": -1}, "between 0 and 5"),
        ({"harness": "codex", "send_backs": True}, "whole number"),
        ({"harness": "codex", "model": "--dangerous"}, "not a valid model"),
    ):
        with pytest.raises(ElamError, match=message):
            judging.check_setup(bad, known)


def test_claude_as_a_judge_is_denied_every_tool_that_changes_or_runs(tmp_path: Path) -> None:
    request = RunRequest(prompt="judge this", cwd=tmp_path, read_only=True)
    argv = ClaudeAdapter().launch(request).argv
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings == {
        "permissions": {"deny": ["Edit", "Bash", "PowerShell", "WebFetch", "WebSearch", "mcp__*"]}
    }


# ------------------------------------------------------------------ the loop


async def test_a_pass_goes_to_the_person_with_the_verdict(work: Path, repo: Path) -> None:
    rig = Rig(work)
    judge = judged(rig, [PASS])
    first = await run_judged(rig, repo, allow_tools=["Deploy"])

    [reader] = judges(rig)
    assert (reader.judges, reader.harness, reader.root_id) == (first, "judge-mock", reader.id)
    assert reader.allow_tools == [] and reader.env_granted == [] and reader.judge is None
    [request] = judge.requests
    assert request.read_only and request.allow_tools == ()
    assert request.no_tools, "all it judges by is in its prompt"
    assert request.independent, "a judge reads no notes a worker kept"
    assert "+first" in request.prompt and "!write a.txt first" in request.prompt
    [verdict] = rig.state.verdicts[first]
    logged = rig.store.read(types=[ev.JUDGE_VERDICT])[0]
    assert logged.data["wording"] == judging.wording()
    assert (verdict["verdict"], verdict["next"], verdict["judge_session_id"]) == (
        "pass",
        "review",
        reader.id,
    )
    [item] = rig.state.open_inbox()
    assert item.session_id == first
    assert item.title == "the judge passed it; 1 changed file to review"
    assert item.data["verdicts"][0]["notes"] == "looks right"
    assert "judge (judge-mock/mock-1), round 1: pass: looks right" in item.detail
    assert rig.state.sessions[first].shared_with == [], "a judge is not a second worker"


async def test_a_revise_goes_back_to_the_worker_with_the_notes(work: Path, repo: Path) -> None:
    rig = Rig(work)
    judge = judged(rig, ["add b too\n!write b.txt second\nVERDICT: REVISE", PASS])
    first = await run_judged(rig, repo)

    one, two = workers(rig)
    assert (two.parent_id, two.root_id, two.reason, two.round) == (first, first, "sent_back", 1)
    assert two.sent_back_by == "judge" and two.judge == one.judge
    assert two.prompt == judging.SENT_BACK_BY_JUDGE.format(notes="add b too\n!write b.txt second")
    assert two.harness_session_id == one.harness_session_id, "the same conversation went on"
    assert len(judges(rig)) == 2
    assert "YOUR EARLIER NOTES ON THIS WORK" in judge.requests[1].prompt
    assert "Round 1: add b too" in judge.requests[1].prompt
    assert [v["next"] for v in rig.state.verdicts[first]] == ["sent_back", "review"]
    [item] = rig.state.open_inbox()
    assert (item.session_id, item.data["paths"]) == (two.id, ["a.txt", "b.txt"])
    assert item.title.startswith("the judge passed it; 2 changed files")
    assert [v["verdict"] for v in item.data["verdicts"]] == ["revise", "pass"]


async def test_the_person_sees_how_much_of_the_task_the_judge_found_done(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    judge = judged(
        rig,
        [
            "MET: a file a - the diff adds it\nNOT MET: a file b - it is missing\nVERDICT: REVISE",
            "MET: a file a - the diff\nCANNOT TELL: a file b - its content\nVERDICT: PASS",
        ],
    )
    first = await run_judged(rig, repo)

    _, two = workers(rig)
    assert two.prompt == judging.SENT_BACK_BY_JUDGE.format(
        notes="Not met: a file b (it is missing)"
    )
    assert "- met: a file a\n- not met: a file b" in judge.requests[1].prompt
    sent, passed = rig.state.verdicts[first]
    assert [one["state"] for one in sent["requirements"]] == ["met", "not_met"]
    assert [one["state"] for one in passed["requirements"]] == ["met", "unclear"]
    [item] = rig.state.open_inbox()
    assert item.title == (
        "the judge passed it (1 of 2 requirements met, 1 it cannot tell); 1 changed file to review"
    )
    assert "revise, 1 of 2 requirements met, 1 not met: Not met: a file b" in item.detail
    assert "pass, 1 of 2 requirements met, 1 it cannot tell: Cannot tell: a file b" in item.detail
    shown = render.verdict_line(passed)
    assert shown.startswith(
        "verdict   pass, 1 of 2 requirements met, 1 it cannot tell  ->  over to"
    )


async def test_a_judge_that_found_everything_done_adds_nothing_to_the_title(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    judged(rig, ["MET: a file a - the diff adds it\nVERDICT: PASS"])
    await run_judged(rig, repo)
    [item] = rig.state.open_inbox()
    assert item.title == "the judge passed it; 1 changed file to review"
    assert "round 1: pass, 1 of 1 requirement met" in item.detail


async def test_a_second_judge_sees_what_changed_since_the_notes_beside_the_whole_diff(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    judge = judged(rig, ["add b too\n!write b.txt second\nVERDICT: REVISE", PASS])
    await run_judged(rig, repo)

    first, second = (request.prompt for request in judge.requests)
    assert "WHAT CHANGED SINCE YOUR LAST NOTES" not in first, "round 1 has no notes to follow"
    whole = second.split("=== WHAT IT CHANGED IN THE FOLDER, AS A DIFF ===")[1].split("===")[0]
    assert "a.txt" in whole and "b.txt" in whole, "the whole diff is still there"
    since = second.split("=== WHAT CHANGED SINCE YOUR LAST NOTES ===")[1]
    assert "b/b.txt" in since and "+second" in since
    assert "a.txt" not in since, "what the first round did is not shown again"
    assert second.index("YOUR EARLIER NOTES") < second.index("WHAT CHANGED SINCE YOUR LAST NOTES")


async def test_a_second_judge_is_told_when_nothing_changed_after_its_notes(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    judge = judged(rig, ["add a title\nVERDICT: REVISE", PASS])
    await run_judged(rig, repo)

    since = judge.requests[1].prompt.split("=== WHAT CHANGED SINCE YOUR LAST NOTES ===")[1]
    assert "Nothing in the folder changed since you last wrote notes" in since


def test_the_change_since_the_notes_is_cut_with_a_note_and_absent_without_notes() -> None:
    common: dict[str, Any] = {
        "task": "t",
        "later": [],
        "accepted_earlier": [],
        "answer": "a",
        "patch": "diff",
        "patch_cut": False,
        "ran": [],
    }
    noted = [{"round": 0, "notes": "fix it"}]
    cut = judging.judge_prompt(**common, earlier=noted, since_notes="x" * 10, since_notes_cut=True)
    assert "(Cut here, at 10 characters; the whole diff above has the rest.)" in cut
    none = judging.judge_prompt(**common, earlier=[], since_notes="+late")
    assert "WHAT CHANGED SINCE YOUR LAST NOTES" not in none, "no notes, no section"
    unknown = judging.judge_prompt(**common, earlier=noted, since_notes=None)
    assert "WHAT CHANGED SINCE YOUR LAST NOTES" not in unknown


async def test_the_send_backs_are_capped_and_the_loop_ends_on_a_judgment(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    judged(rig, ["more\nVERDICT: REVISE"] * 5)
    first = await run_judged(rig, repo, judge={"harness": "judge-mock", "send_backs": 1})

    assert len(workers(rig)) == 2 and len(judges(rig)) == 2
    assert [v["next"] for v in rig.state.verdicts[first]] == ["sent_back", "review"]
    [item] = rig.state.open_inbox()
    assert item.title.startswith("the judge still wants changes; ")
    last = rig.store.read(types=[ev.JUDGE_VERDICT, ev.SESSION_FINISHED])[-1]
    assert last.type == ev.JUDGE_VERDICT, "the newest work was judged before it came to the person"

    # A person's own send-back gives the judge its send-backs again.
    outcome = rig.manager.resolve_inbox(item.id, "send_back", note="try once more")
    await settle(rig)
    assert rig.state.sessions[outcome["continued_session_id"]].sent_back_by == "user"
    assert len(workers(rig)) == 4 and len(judges(rig)) == 4

    none_allowed = Rig(work)
    judged(none_allowed, ["more\nVERDICT: REVISE"])
    await run_judged(none_allowed, repo, judge={"harness": "judge-mock", "send_backs": 0})
    assert len(workers(none_allowed)) == 1


async def test_a_round_that_changed_nothing_is_not_sent_back_by_the_judge_again(
    work: Path, repo: Path
) -> None:
    # The mock answers the judge's notes without touching a file: the same diff would get
    # the same notes, so the person sees it after one send-back of the three allowed.
    rig = Rig(work)
    judged(rig, ["more\nVERDICT: REVISE"] * 5)
    first = await run_judged(rig, repo, judge={"harness": "judge-mock", "send_backs": 3})

    assert len(workers(rig)) == 2 and len(judges(rig)) == 2
    verdicts = rig.state.verdicts[first]
    assert [v["next"] for v in verdicts] == ["sent_back", "review"]
    assert verdicts[-1]["held"].startswith("not sent back again")
    [item] = rig.state.open_inbox()
    assert "(not sent back again: the agent changed no file after the last send-back)" in (
        item.detail
    )


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ("it seems fine", "no verdict line"),
        ("!fail the judge broke", "the judge failed"),
        ("VERDICT: PASS\nVERDICT: REVISE", "two different verdicts"),
    ],
)
async def test_no_verdict_is_never_a_pass(work: Path, repo: Path, answer: str, why: str) -> None:
    rig = Rig(work)
    judged(rig, [answer])
    first = await run_judged(rig, repo)

    [verdict] = rig.state.verdicts[first]
    assert verdict["verdict"] == ev.VERDICT_NONE and why in verdict["why"]
    [item] = rig.state.open_inbox()
    assert item.kind == "review" and item.title.startswith("no verdict from the judge; ")
    assert len(workers(rig)) == 1, "nothing is sent back without a verdict"


async def test_a_judge_that_cannot_run_leaves_the_work_with_the_person(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    first = await run_judged(rig, repo, judge={"harness": "missing"})
    [verdict] = rig.state.verdicts[first]
    assert verdict["verdict"] == ev.VERDICT_NONE and "the judge failed" in verdict["why"]
    assert [item.kind for item in rig.state.open_inbox()] == ["review"]

    full = Rig(work, max_active=1)
    judged(full, ["!sleep 30"])
    blocker = full.manager.start(harness="mock", prompt="!sleep 0.4\n" + WORK, cwd=repo)
    await asyncio.wait_for(full.manager.wait(blocker), 30)
    running = full.manager.start(harness="mock", prompt="!sleep 30", cwd=repo)
    await until(lambda: full.state.sessions[running].status == "running")
    # No slot is free for a judge now.
    worker = full.state.sessions[blocker]
    await full.manager._ask_judge(
        dataclasses.replace(worker, judge={"harness": "judge-mock", "send_backs": 2}),
        full.manager._rebuild_review(worker),
    )
    assert "could not be started" in full.state.verdicts[blocker][0]["why"]
    full.manager.cancel(running)
    await settle(full)


async def test_cancelling_a_judge_gives_no_verdict(work: Path, repo: Path) -> None:
    rig = Rig(work)
    judged(rig, ["!sleep 30"])
    first = rig.manager.start(
        harness="mock", prompt=WORK, cwd=repo, judge={"harness": "judge-mock"}
    )
    await until(lambda: judges(rig) and judges(rig)[0].status == "running")
    rig.manager.cancel(judges(rig)[0].id)
    await settle(rig)

    [verdict] = rig.state.verdicts[first]
    assert (verdict["verdict"], verdict["why"]) == (ev.VERDICT_NONE, "the judge was cancelled")
    [item] = rig.state.open_inbox()
    assert (item.kind, item.session_id) == ("review", first)


async def test_a_judge_interrupted_by_a_restart_leaves_a_review_built_from_the_log(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    judged(rig, ["!sleep 30"])
    first = rig.manager.start(
        harness="mock", prompt=WORK, cwd=repo, judge={"harness": "judge-mock"}
    )
    await until(lambda: judges(rig) and judges(rig)[0].status == "running")
    rig.manager._waiting.clear()  # what a new daemon would have: only the log
    await rig.manager.shutdown()

    assert judges(rig)[0].status == "interrupted"
    [verdict] = rig.state.verdicts[first]
    assert verdict["verdict"] == ev.VERDICT_NONE and "interrupted" in verdict["why"]
    [item] = rig.state.open_inbox()
    assert (item.kind, item.session_id, item.data["paths"]) == ("review", first, ["a.txt"])


async def test_a_refused_or_failed_worker_is_not_judged(work: Path, repo: Path) -> None:
    rig = Rig(work)
    judge = judged(rig, [PASS])
    first = await run_judged(rig, repo, prompt='!deny Deploy {"to": "prod"}\nwaiting')
    [item] = rig.state.open_inbox()
    assert item.kind == "permission" and judge.requests == []

    # Once the person approves, the run goes on and is judged then.
    rig.manager.resolve_inbox(item.id, "approve")
    await settle(rig)
    assert len(judge.requests) == 1 and rig.state.verdicts[first][0]["verdict"] == "pass"

    await run_judged(rig, repo, prompt="!fail it broke")
    assert len(judge.requests) == 1
    assert "failed" in [item.kind for item in rig.state.open_inbox()]


async def test_an_answer_with_nothing_changed_is_judged_too(work: Path, repo: Path) -> None:
    rig = Rig(work)
    judged(rig, [PASS])
    first = await run_judged(rig, repo, prompt="the answer is 42")
    assert rig.state.verdicts[first][0]["next"] == "done"
    assert rig.state.open_inbox() == [], "a passed answer with no changes needs nobody"

    stuck = Rig(work)
    judged(stuck, ["wrong\nVERDICT: REVISE"] * 3)
    await run_judged(
        stuck, repo, prompt="the answer is 41", judge={"harness": "judge-mock", "send_backs": 1}
    )
    [item] = stuck.state.open_inbox()
    assert item.title == "the judge still wants changes; nothing changed in the folder"


async def test_a_judge_that_changes_files_is_not_believed(work: Path, repo: Path) -> None:
    rig = Rig(work)
    judged(rig, ["!write planted.txt by the judge\n!say VERDICT: PASS"], keep_read_only=False)
    first = await run_judged(rig, repo)
    [verdict] = rig.state.verdicts[first]
    assert verdict["verdict"] == ev.VERDICT_NONE
    assert verdict["why"] == FOLDER_CHANGED

    honest = Rig(work)
    judged(honest, ["!write planted2.txt by the judge\n!say VERDICT: PASS"])
    await run_judged(honest, repo)
    assert not (repo / "planted2.txt").exists(), "a read-only run is refused the write"


async def test_a_judge_gets_no_rule_no_variable_and_no_follow_up(
    work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    rig = Rig(work)
    judged(rig, [PASS])
    await run_judged(rig, repo, workspace_id="ws_one", env_names=["SSH_AUTH_SOCK"])
    [worker], [reader] = workers(rig), judges(rig)
    assert worker.allow_tools == ["Edit"] and worker.env_granted == ["SSH_AUTH_SOCK"]
    assert reader.allow_tools == [] and reader.default_rules == [] and reader.env_granted == []

    for options in ({"allow_tools": ["Edit"]}, {"env_names": ["SSH_AUTH_SOCK"]}):
        with pytest.raises(ElamError, match="never given a rule"):
            rig.manager.start(harness="mock", prompt="x", cwd=repo, role="judge", **options)
    with pytest.raises(ElamError, match="is not continued"):
        rig.manager.continue_session(reader.id, "one more thing")
    # Even started in a workspace, a judge does not get the workspace's edit rule.
    in_workspace = rig.manager.start(
        harness="mock", prompt="x", cwd=repo, role="judge", workspace_id="ws_one"
    )
    await settle(rig)
    assert rig.state.sessions[in_workspace].allow_tools == []
    assert rig.state.sessions[in_workspace].default_rules == []
    assert [item.session_id for item in rig.state.open_inbox()] == [worker.id]


async def test_a_judge_does_not_count_as_another_worker_in_the_folder(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    # Each waits for a file, so the order is fixed without any sleeping.
    judged(rig, ["!waitfor late.txt\n!say VERDICT: PASS"])
    slow = rig.manager.start(
        harness="mock", prompt="!waitfor late.txt\n!write slow.txt s\ndone", cwd=repo
    )
    await until(lambda: rig.state.sessions[slow].status == "running")
    quick = rig.manager.start(
        harness="mock", prompt=WORK, cwd=repo, judge={"harness": "judge-mock"}
    )
    await until(lambda: judges(rig) and judges(rig)[0].status == "running")
    late = rig.manager.start(harness="mock", prompt="!write late.txt l\ndone", cwd=repo)
    await settle(rig)

    reader = judges(rig)[0].id
    # Neither a worker that was running when the judge started, nor one that started
    # while the judge ran, lists the judge: it only reads.
    assert rig.state.sessions[slow].shared_with == sorted([quick, late])
    assert rig.state.sessions[late].shared_with == [slow]
    assert reader not in rig.state.sessions[slow].shared_with
    # The folder changed under the judge, but workers were at it: the verdict stands, labelled.
    [verdict] = rig.state.verdicts[quick]
    assert (verdict["verdict"], verdict["folder_changed"]) == ("pass", True)
    item = next(i for i in rig.state.open_inbox() if i.session_id == quick)
    assert "(another session changed the folder while it read)" in item.detail


async def test_after_an_accept_the_judge_is_asked_only_about_what_is_new(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    judge = judged(rig, [PASS, PASS])
    first = await run_judged(rig, repo)
    [item] = rig.state.open_inbox()
    rig.manager.resolve_inbox(item.id, "approve")

    rig.manager.continue_session(first, "now add c\n!write c.txt third\ndone")
    await settle(rig)

    prompt = judge.requests[1].prompt
    assert "+third" in prompt and "+first" not in prompt, "the diff starts where it was accepted"
    accepted_at = prompt.index("ALREADY ACCEPTED")
    task_at = prompt.index("THE TASK THE WORKER WAS GIVEN")
    assert accepted_at < prompt.index("!write a.txt first") < task_at < prompt.index("now add c")
    assert "YOUR EARLIER NOTES" not in prompt, "notes on accepted work are not repeated"


async def test_what_the_person_asked_is_listed_in_the_order_asked(work: Path, repo: Path) -> None:
    rig = Rig(work)
    judge = judged(rig, ["no\nVERDICT: REVISE", "no\nVERDICT: REVISE", PASS, PASS])
    first = await run_judged(rig, repo, judge={"harness": "judge-mock", "send_backs": 0})
    [item] = rig.state.open_inbox()
    rig.manager.resolve_inbox(item.id, "send_back", note="second ask")
    await settle(rig)
    rig.manager.continue_session(workers(rig)[-1].id, "third ask")
    await settle(rig)

    prompt = judge.requests[-1].prompt
    assert (
        prompt.index("!write a.txt first") < prompt.index("second ask") < prompt.index("third ask")
    )
    assert first == workers(rig)[0].id


async def test_a_judge_reads_all_of_a_long_request(work: Path, repo: Path) -> None:
    """A pasted specification: what it asks for last counts as much as what it asks for first."""
    rig = Rig(work)
    judge = judged(rig, [PASS, PASS])
    middle = "one more line of the specification\n" * 400
    first = await run_judged(rig, repo, prompt=f"{WORK}\n{middle}and THE LAST THING ASKED")
    rig.manager.continue_session(first, f"!write b.txt second\n{middle}and b.txt as well")
    await settle(rig)
    assert "THE LAST THING ASKED" in judge.requests[0].prompt
    assert "THE LAST THING ASKED" in judge.requests[1].prompt
    assert "and b.txt as well" in judge.requests[1].prompt

    shown = rig.state.sessions[first].to_dict()
    assert len(shown["prompt"]) < 4100 and "asked" not in shown, "a list of sessions stays short"
    restarted = State()  # a new daemon has only the log
    for event in rig.store.read():
        restarted.apply(event)
    assert restarted.sessions[first].request.endswith("and THE LAST THING ASKED")


def test_a_judge_is_told_when_a_request_is_too_long_to_show() -> None:
    def shown(task: str) -> str:
        return judging.judge_prompt(
            task=task,
            later=[],
            accepted_earlier=[],
            answer=None,
            patch=None,
            patch_cut=False,
            ran=[],
            earlier=[],
        )

    whole, over = "x" * judging.TASK_LIMIT, "x" * (judging.TASK_LIMIT + 1)
    note = "The request goes on past this. Add one CANNOT TELL line"
    assert whole in shown(whole) and note not in shown(whole)
    assert over not in shown(over) and note in shown(over)


async def test_a_hand_off_that_breaks_still_reaches_the_person(
    work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(**_: Any) -> str:
        raise RuntimeError("no prompt today")

    monkeypatch.setattr(judging, "judge_prompt", broken)
    rig = Rig(work)
    judged(rig, [PASS])
    first = await run_judged(rig, repo)
    [verdict] = rig.state.verdicts[first]
    assert verdict["verdict"] == ev.VERDICT_NONE
    assert verdict["why"] == "the judge could not be started: no prompt today"
    assert [item.kind for item in rig.state.open_inbox()] == ["review"]


async def test_a_call_a_judge_is_refused_opens_nothing(work: Path, repo: Path) -> None:
    rig = Rig(work)
    judged(rig, ['!deny Bash {"command": "rm -rf ."}\n!say tried\\nVERDICT: PASS'])
    first = await run_judged(rig, repo)
    [reader] = judges(rig)
    assert reader.denials == 1
    assert [item.kind for item in rig.state.open_inbox()] == ["review"]
    assert rig.state.open_inbox()[0].session_id == first


# ---------------------------------------------------------- through the daemon


def test_a_judged_run_from_the_terminal(
    start_daemon: Callable[..., Running], repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_cli import Elam

    judge = ScriptedJudge(["add b\n!write b.txt second\nVERDICT: REVISE", PASS])
    running = start_daemon(adapters={"mock": MockAdapter(), "judge-mock": judge})
    elam = Elam(running, capsys)

    out = elam(
        "run", "mock", "-C", str(repo), "--judge", "judge-mock:big", "--send-backs", "1", WORK
    )
    assert "judge     judge-mock/big, up to 1 send-back" in out
    assert "  judge | verdict" not in out and "judge ses_" in out and "reads ses_" in out
    assert "verdict   revise  ->  sent back to the worker" in out
    assert "(sent back by the judge; continues ses_" in out
    assert "verdict   pass  ->  over to you" in out
    assert "needs you: [review] the judge passed it; 2 changed files to review" in out
    assert "judge (judge-mock/big), round 2: pass: looks right" in out

    [item] = elam.json("inbox")
    found = running.client.request("GET", f"/v1/sessions/{item['session_id']}/conversation")
    assert [s["reason"] for s in found["sessions"]] == ["start", "sent_back"]
    assert len(found["judges"]) == 2 and [v["verdict"] for v in found["verdicts"]] == [
        "revise",
        "pass",
    ]
    shown = elam("show", found["sessions"][0]["id"])
    assert "judge:           judge-mock/big, up to 1 send-back" in shown

    assert "needs --judge" in elam("run", "mock", "-C", str(repo), "--send-backs", "1", "x", code=1)
    assert "unknown harness for the judge" in elam(
        "run", "mock", "-C", str(repo), "--judge", "nope", "x", code=1
    )


def test_a_passed_answer_ends_the_run_quietly(
    start_daemon: Callable[..., Running], repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_cli import Elam

    running = start_daemon(adapters={"mock": MockAdapter(), "judge-mock": ScriptedJudge([PASS])})
    out = Elam(running, capsys)("run", "mock", "-C", str(repo), "--judge", "judge-mock", "it is 42")
    assert "verdict   pass  ->  nothing left to review" in out and "needs you" not in out


def test_the_missing_judge_harness_is_a_mock_for_these_tests() -> None:
    assert MissingAdapter().name == "missing" and SessionManager is not None
