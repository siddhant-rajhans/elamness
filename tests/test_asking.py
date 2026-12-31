"""A run that ends by asking the person something: how its last message is read, and the item
that waits for the answer."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import Running
from test_cli import Elam
from test_judge import judged, run_judged, settle
from test_sessions import Rig

from elamness import events as ev
from elamness.asking import AFTER, LIMIT, question_in
from elamness.errors import ElamError
from elamness.scorecard import scorecard
from elamness.state import State

pytestmark = pytest.mark.anyio

STORE = "I can keep the settings in SQLite or in a JSON file. Which one do you want?"


@pytest.mark.parametrize(
    ("message", "asked"),
    [
        (STORE, STORE),
        (
            "Should I drop the old table? I have changed nothing yet.",
            "Should I drop the old table?",
        ),
        ("Both work. Let me know which you prefer.", "Both work. Let me know which you prefer."),
        ("I cannot find that file. Please provide its path.", None),
        ("I need your approval before I touch production.", None),
        ("The change is in. (Do you want a test as well?)", None),
        ("**Do you want me to delete them?**", "Do you want me to delete them?"),
        ("## Which one?\n\n- the first\n- the second", "Which one?"),
        ("It needs a store, e.g. SQLite. Is that fine?", None),
        ("\u4f60\u60f3\u7528\u54ea\u4e2a\u6570\u636e\u5e93\uff1f", None),
        # The choices may follow, with their own lines below, and a word on them after that.
        (
            "What should I do?\n\n1. Rename it\n\n   Every caller changes.\n\n2. Keep both\n\n"
            "I would pick the first.",
            "What should I do?",
        ),
        ("What do you prefer?\n\n| option | cost |\n|---|---|\n| one | 1 |", "What do you prefer?"),
        ("Shall I apply this?\n\n```python\n" + "x = 1\n" * 99 + "```", "Shall I apply this?"),
        # Several questions in one list are shown together.
        (
            "First I need two things:\n\n1. Which database?\n2. Which port?\n\nThen I will begin.",
            "1. Which database? 2. Which port?",
        ),
        # Lines wrapped by hand are one sentence.
        (
            "They disagree, so\nshould all times be\nin UTC?",
            "They disagree, so should all times be in UTC?",
        ),
    ],
)
def test_a_message_that_ends_by_asking(message: str, asked: str | None) -> None:
    """None stands for the whole message."""
    assert question_in(message) == (asked or message)


@pytest.mark.parametrize(
    "message",
    [
        "",
        "slug() is fixed and the tests pass.",
        "Done. Let me know if you have any questions.",
        "Everything is in place. Let me know if you'd like changes.",
        # Question marks that ask the person nothing.
        'The button now says "Delete all files?"',
        "The query is now `SELECT * FROM t WHERE id = ?`",
        "It is served at http://localhost:7421/?view=inbox and http://a.b/c?",
        "The field is optional now: name?: string",
        "```js\nconst a = b ? c : d;\nwhat?\n```\nThat is all of it.",
        # Asked and answered by the agent itself.
        "## What does it do?\n\nIt reads the log and folds it into a state.",
        "Why did it fail? " + "The path was read before the folder existed. " * 9,
    ],
)
def test_a_message_that_does_not(message: str) -> None:
    assert question_in(message) is None


def test_a_long_question_keeps_its_end() -> None:
    words = "This only fills the paragraph up. " * 400
    found = question_in(words + STORE)
    assert found is not None and len(found) <= LIMIT
    assert found.startswith("This only") and found.endswith(STORE)
    endless = question_in("so " * 400 + "which?")
    assert endless is not None and len(endless) == LIMIT
    assert endless.startswith("...") and endless.endswith("which?")
    # What comes after decides whether the message ends with the question.
    assert question_in("Which? " + "a" * AFTER) == "Which?"
    assert question_in("Which? " + "a" * (AFTER + 1)) is None


# ------------------------------------------------------------------ the item


async def test_a_question_with_nothing_changed_waits_for_its_answer(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await rig.run(repo, f"!say I looked at both.\\n\\n{STORE}")

    [item] = rig.state.open_inbox()
    assert (item.kind, item.title, item.session_id) == (
        "question",
        "mock asks you something",
        first,
    )
    assert item.detail == item.data["asks"] == rig.state.sessions[first].asks
    assert (item.data["asks"], item.data["can_continue"]) == (STORE, True)
    assert item.data["said"] == f"I looked at both.\n\n{STORE}"

    outcome = rig.manager.resolve_inbox(item.id, "send_back", note=" SQLite \n!write db.py sqlite")
    await settle(rig)
    answered = rig.state.sessions[outcome["continued_session_id"]]
    # The answer is the next message of the same conversation, in the person's own words.
    assert answered.prompt == "SQLite \n!write db.py sqlite"
    assert (answered.parent_id, answered.reason) == (first, ev.REASON_FOLLOW_UP)
    closed = [e for e in rig.store.read(types=[ev.INBOX_RESOLVED]) if e.data["item_id"] == item.id]
    assert [(e.actor, e.data["decision"]) for e in closed] == [("user", "send_back")]

    # Answering is no send-back: work accepted after it was accepted the first time.
    [review] = rig.state.open_inbox()
    assert review.kind == "review"
    rig.manager.resolve_inbox(review.id, "approve")
    [folder] = scorecard(rig.state)["folders"]
    [agent] = folder["agents"]
    assert (agent["sent_back"], agent["accepted"], agent["accepted_first_time"]) == (0, 1, 1)


async def test_a_question_is_answered_or_left_and_nothing_else(work: Path, repo: Path) -> None:
    rig = Rig(work)
    await rig.run(repo, STORE)
    [item] = rig.state.open_inbox()
    for decision in ("approve", "deny"):
        with pytest.raises(ElamError, match="elam answer ITEM"):
            rig.manager.resolve_inbox(item.id, decision)
    with pytest.raises(ElamError, match="an answer needs some text"):
        rig.manager.resolve_inbox(item.id, "send_back", note="  ")
    assert rig.state.open_inbox() == [item]

    rig.manager.resolve_inbox(item.id, "dismiss")
    assert rig.state.open_inbox() == [] and len(rig.state.sessions) == 1


async def test_a_conversation_that_goes_on_by_itself_closes_its_question(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    first = await rig.run(repo, STORE)
    [item] = rig.state.open_inbox()
    rig.manager.continue_session(first, "use SQLite")
    assert (item.status, item.decision, item.resolved_by) == ("resolved", "superseded", "system")
    await settle(rig)
    assert rig.state.open_inbox() == []


async def test_a_review_says_what_the_run_asked(work: Path, repo: Path) -> None:
    rig = Rig(work)
    await rig.run(repo, f"!write a.txt a\n{STORE}")
    [item] = rig.state.open_inbox()
    assert (item.kind, item.data["asks"]) == ("review", STORE)
    assert item.title == "1 changed file to review; it asks you something"
    assert item.detail.splitlines()[0] == f"asks you: {STORE}"


async def test_only_a_run_that_ended_well_asks(work: Path, repo: Path) -> None:
    rig = Rig(work)
    await rig.run(repo, "!fail what now?")
    [item] = rig.state.open_inbox()
    assert item.kind == "failed"
    assert "asks" not in rig.store.read(types=[ev.SESSION_FINISHED])[-1].data


async def test_an_answer_a_judge_passed_still_needs_nobody(work: Path, repo: Path) -> None:
    rig = Rig(work)
    judged(rig, ["Should it say more?\nVERDICT: PASS"])
    first = await run_judged(rig, repo, prompt="It is 42. Shall I show the sum?")
    assert rig.state.verdicts[first][0]["next"] == "done" and rig.state.open_inbox() == []
    assert [s.asks for s in rig.state.sessions.values()] == [
        "It is 42. Shall I show the sum?",
        None,
    ]


async def test_a_question_survives_a_restart(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await rig.run(repo, STORE)
    again = State()
    for event in rig.store.read():
        again.apply(event)
    assert again.sessions[first].asks == STORE
    assert [item.kind for item in again.open_inbox()] == ["question"]


def test_a_question_is_answered_from_the_terminal(
    daemon: Running, capsys: pytest.CaptureFixture[str], repo: Path
) -> None:
    elam = Elam(daemon, capsys)
    out = elam("run", "mock", "-C", str(repo), STORE)
    assert "needs you: [question] mock asks you something" in out
    [item] = elam.json("inbox")
    assert f"elam answer {item['id']} YOUR ANSWER" in out
    assert STORE in elam("inbox")

    assert "answered, continued as ses_" in elam("answer", item["id"], "in", "SQLite", "-d")
    [resolved] = elam.json("inbox", "--all")
    assert (resolved["decision"], resolved["note"]) == ("send_back", "in SQLite")
