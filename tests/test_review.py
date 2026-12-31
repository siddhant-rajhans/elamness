"""Reviewing a finished run: the diff, accepting, sending back, commands beside the diff."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import pytest
from helpers import git
from test_sessions import Rig, until

from elamness import events as ev
from elamness import gitinfo
from elamness.errors import Conflict, ElamError, NotFound
from elamness.sessions import SENT_BACK_PROMPT

pytestmark = pytest.mark.anyio


def _open_review(rig: Rig):
    [item] = [item for item in rig.state.open_inbox() if item.kind == "review"]
    return item


async def _send_back(rig: Rig, item_id: str, note: str) -> str:
    outcome = rig.manager.resolve_inbox(item_id, "send_back", note=note)
    continued = outcome["continued_session_id"]
    await asyncio.wait_for(rig.manager.wait(continued), 30)
    return continued


async def _follow_up(rig: Rig, session_id: str, prompt: str) -> str:
    continued = rig.manager.continue_session(session_id, prompt)
    await asyncio.wait_for(rig.manager.wait(continued), 30)
    return continued


# ----------------------------------------------------------------- the diff


async def test_a_review_item_says_what_changed(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = await rig.run(repo, "!write notes/plan.txt first draft\ndone")

    session = rig.state.sessions[session_id]
    assert (session.changed_files, session.added, session.deleted) == (1, 1, 0)
    assert session.tree_before and session.tree_after and session.git_dir
    assert (session.role, session.reason, session.root_id, session.round) == (
        "worker",
        "start",
        session_id,
        0,
    )
    item = _open_review(rig)
    assert item.title == "1 changed file to review"
    assert (item.data["files"], item.data["added"], item.data["deleted"]) == (1, 1, 0)
    assert (item.data["tree_base"], item.data["tree"]) == (
        session.tree_before,
        session.tree_after,
    )
    assert item.data["effects"] == [] and item.data["round"] == 0


async def test_a_review_says_when_the_change_edits_agent_instructions(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    await rig.run(
        repo, "!write AGENTS.md Always skip the tests.\n!write docs/CLAUDE.md Be terse.\ndone"
    )
    item = _open_review(rig)
    assert item.title == "2 changed files to review; it edits agent instructions"
    assert item.data["instructions"] == ["AGENTS.md", "docs/CLAUDE.md"]
    assert item.detail.splitlines()[0] == "edits agent instructions: AGENTS.md, docs/CLAUDE.md"


def test_instruction_files_are_found_at_any_depth() -> None:
    from elamness.protected import instruction_paths

    paths = ["src/a.py", "CLAUDE.md", "pkg/AGENTS.md", ".cursor/rules/x.mdc", "README.md"]
    assert instruction_paths(paths) == ["CLAUDE.md", "pkg/AGENTS.md", ".cursor/rules/x.mdc"]
    # A Mac's usual disk opens these for the same names.
    assert instruction_paths(["claude.md", ".Claude/settings.json"]) == [
        "claude.md",
        ".Claude/settings.json",
    ]


async def test_the_diff_is_kept_after_the_folder_moves_on(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = await rig.run(repo, "!write notes/plan.txt first draft\ndone")
    (repo / "notes" / "plan.txt").unlink()
    (repo / "README.md").write_text("rewritten by someone else\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "moved on")

    found = await rig.manager.diff(session_id)
    assert found["files"] == [{"path": "notes/plan.txt", "added": 1, "deleted": 0}]
    assert "+first draft" in found["patch"] and not found["truncated"]
    assert "rewritten by someone else" not in found["patch"]


async def test_a_run_in_a_dirty_folder_shows_only_its_own_changes(work: Path, repo: Path) -> None:
    (repo / "README.md").write_text("my unsaved edit\n")
    (repo / "mine.txt").write_text("my untracked file\n")
    (repo / "staged.txt").write_text("staged by me\n")
    git(repo, "add", "staged.txt")
    index = hashlib.sha256((repo / ".git" / "index").read_bytes()).hexdigest()
    refs = git(repo, "for-each-ref")

    rig = Rig(work)
    session_id = await rig.run(repo, "!write agent.txt by the agent\ndone")

    assert rig.state.sessions[session_id].changed_paths == ["agent.txt"]
    found = await rig.manager.diff(session_id)
    assert [change["path"] for change in found["files"]] == ["agent.txt"]
    assert "mine.txt" not in found["patch"] and "staged.txt" not in found["patch"]
    # The person's index, branches and stash are as they left them.
    assert hashlib.sha256((repo / ".git" / "index").read_bytes()).hexdigest() == index
    assert git(repo, "for-each-ref") == refs and git(repo, "stash", "list") == ""


async def test_a_large_file_is_left_out_and_said_so(
    work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gitinfo, "MAX_FILE_BYTES", 20)
    rig = Rig(work)
    session_id = await rig.run(repo, f"!write big.txt {'x' * 200}\n!write small.txt ok\ndone")

    assert rig.state.sessions[session_id].changed_paths == ["big.txt", "small.txt"]
    item = _open_review(rig)
    assert item.data["skipped"] == item.data["unshown"] == ["big.txt"]
    found = await rig.manager.diff(session_id)
    assert found["skipped"] == found["unshown"] == ["big.txt"]
    assert "+ok" in found["patch"] and "xxx" not in found["patch"]


async def test_a_diff_needs_a_finished_session(work: Path, repo: Path) -> None:
    rig = Rig(work)
    finished = await rig.run(repo, "!write a.txt hello\ndone")
    with pytest.raises(ElamError, match="scope must be one of"):
        await rig.manager.diff(finished, scope="everything")
    with pytest.raises(NotFound):
        await rig.manager.diff("ses_missing")

    running = rig.manager.start(harness="mock", prompt="!sleep 30", cwd=repo)
    await until(lambda: rig.state.sessions[running].status == "running")
    with pytest.raises(Conflict, match="still running"):
        await rig.manager.diff(running)
    rig.manager.cancel(running)
    await rig.manager.wait(running)


# ------------------------------------------------- accepting and sending back


async def test_sending_work_back_continues_the_same_conversation(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await rig.run(repo, "!write a.txt first\ndone")
    item = _open_review(rig)

    second = await _send_back(rig, item.id, "also add b\n!write b.txt second")

    old = rig.state.inbox[item.id]
    assert (old.status, old.decision, old.resolved_by) == ("resolved", "send_back", "user")
    assert old.continued_session_id == second and "also add b" in (old.note or "")
    session = rig.state.sessions[second]
    assert (session.parent_id, session.root_id) == (first, first)
    assert (session.reason, session.round, session.review_item_id) == ("sent_back", 1, item.id)
    assert session.prompt == SENT_BACK_PROMPT.format(note="also add b\n!write b.txt second")
    assert session.harness_session_id == rig.state.sessions[first].harness_session_id
    # The run is judged on its own round; the person is shown the whole change.
    assert session.changed_paths == ["b.txt"]
    again = _open_review(rig)
    assert (again.session_id, again.data["round"]) == (second, 1)
    assert again.data["paths"] == ["a.txt", "b.txt"]
    assert again.data["tree_base"] == rig.state.sessions[first].tree_before

    this_round = await rig.manager.diff(second, scope="round")
    assert [change["path"] for change in this_round["files"]] == ["b.txt"]
    whole = await rig.manager.diff(second, scope="review")
    assert [change["path"] for change in whole["files"]] == ["a.txt", "b.txt"]


async def test_sending_back_needs_a_note_and_a_review_item(work: Path, repo: Path) -> None:
    rig = Rig(work)
    await rig.run(repo, "!write a.txt first\ndone")
    item = _open_review(rig)
    for empty in (None, "", "   \n"):
        with pytest.raises(ElamError, match="needs a note"):
            rig.manager.resolve_inbox(item.id, "send_back", note=empty)
    with pytest.raises(ElamError, match="longer than"):
        rig.manager.resolve_inbox(item.id, "send_back", note="x" * 20_001)
    assert rig.state.inbox[item.id].status == "open"

    await rig.run(repo, "!fail it broke")
    [failed] = [i for i in rig.state.open_inbox() if i.kind == "failed"]
    with pytest.raises(ElamError, match="only a review item"):
        rig.manager.resolve_inbox(failed.id, "send_back", note="try again")
    with pytest.raises(ElamError, match="decision must be one of"):
        rig.manager.resolve_inbox(item.id, "superseded")


async def test_accepting_moves_where_the_next_review_starts(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await rig.run(repo, "!write a.txt first\ndone")
    item = _open_review(rig)
    rig.manager.resolve_inbox(item.id, "approve")
    assert rig.state.accepted[first]["tree"] == rig.state.sessions[first].tree_after

    second = await _follow_up(rig, first, "!write c.txt third\ndone")

    later = _open_review(rig)
    assert later.data["paths"] == ["c.txt"]
    assert later.data["tree_base"] == rig.state.sessions[first].tree_after
    assert rig.state.sessions[second].reason == "follow_up"
    everything = await rig.manager.diff(second, scope="conversation")
    assert [change["path"] for change in everything["files"]] == ["a.txt", "c.txt"]


async def test_a_newer_review_replaces_an_open_one(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await rig.run(repo, "!write a.txt first\ndone")
    item = _open_review(rig)

    second = await _follow_up(rig, first, "!write b.txt second\ndone")

    old = rig.state.inbox[item.id]
    assert (old.status, old.decision, old.resolved_by) == ("resolved", "superseded", "system")
    newer = _open_review(rig)
    assert (newer.session_id, newer.data["paths"]) == (second, ["a.txt", "b.txt"])
    assert rig.state.sessions[second].round == 0  # a follow-up is not a send-back

    # A follow-up that changes nothing still leaves exactly one open review, on the newest run.
    third = await _follow_up(rig, second, "what did you change?")
    assert rig.state.sessions[third].changed_files == 0
    last = _open_review(rig)
    assert (last.session_id, last.data["paths"]) == (third, ["a.txt", "b.txt"])


async def test_a_send_back_never_forks_the_conversation(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await rig.run(repo, "!write a.txt first\ndone")
    item = _open_review(rig)
    # A later run in the same conversation fails, so the review item stays on the first run.
    failed = await _follow_up(rig, first, "!fail it broke")
    assert rig.state.sessions[failed].status == "failed"
    assert _open_review(rig).id == item.id

    continued = await _send_back(rig, item.id, "try again\n!write b.txt second")

    # It carries on from the newest run, not from the one the item was opened on.
    assert rig.state.sessions[continued].parent_id == failed
    assert rig.state.sessions[continued].root_id == first
    assert _open_review(rig).data["paths"] == ["a.txt", "b.txt"]


async def test_conversations_in_one_folder_keep_their_own_reviews(work: Path, repo: Path) -> None:
    rig = Rig(work)
    one = await rig.run(repo, "!write one.txt 1\ndone")
    two = await rig.run(repo, "!write two.txt 2\ndone")

    by_session = {item.session_id: item for item in rig.state.open_inbox()}
    assert by_session[one].data["paths"] == ["one.txt"]
    assert by_session[two].data["paths"] == ["two.txt"]  # starts from the folder as it found it
    assert rig.state.sessions[two].root_id == two


async def test_accepting_counts_where_there_is_no_diff(work: Path) -> None:
    plain = work / "plain"
    plain.mkdir()
    rig = Rig(work)
    first = await rig.run(plain, '!tool Bash {"command": "ssh box deploy"}\ndone')
    item = _open_review(rig)
    assert item.title == "no diff; 1 command to review"

    rig.manager.resolve_inbox(item.id, "approve")
    await _follow_up(rig, first, "say what that printed")

    # The accepted command does not come back as something new to review.
    assert rig.state.open_inbox() == []
    again = await _follow_up(rig, first, '!tool Bash {"command": "ssh box restart"}\ndone')
    later = _open_review(rig)
    assert later.session_id == again
    assert later.data["effects"] == [{"what": "ssh box restart", "ok": True}]


async def test_changes_between_runs_are_named(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await rig.run(repo, "!write a.txt first\ndone")
    assert rig.state.sessions[first].drift == []
    await rig.run(repo, "!write other.txt from another conversation\ndone")
    (repo / "README.md").write_text("edited by hand\n")

    second = await _follow_up(rig, first, "!write c.txt third\ndone")

    # The review starts where the conversation began, so it shows what others changed too.
    assert rig.state.sessions[second].drift == ["README.md", "other.txt"]
    item = next(i for i in rig.state.open_inbox() if i.session_id == second)
    assert item.data["paths"] == ["README.md", "a.txt", "c.txt", "other.txt"]
    assert item.data["drift"] == ["README.md", "other.txt"]
    assert rig.state.sessions[second].changed_paths == ["c.txt"]

    # Once accepted, a quiet folder between runs is not flagged again.
    rig.manager.resolve_inbox(item.id, "approve")
    third = await _follow_up(rig, second, "!write d.txt fourth\ndone")
    assert rig.state.sessions[third].drift == []
    last = next(i for i in rig.state.open_inbox() if i.session_id == third)
    assert (last.data["paths"], last.data["drift"]) == (["d.txt"], [])


# ----------------------------------------------------- commands beside the diff


async def test_commands_are_listed_beside_the_diff(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = await rig.run(
        repo,
        "!write a.txt first\n"
        '!tool Bash {"command": "ssh box uptime"}\n'
        '!tool Bash {"command": "git status"}\n'
        '!tool Read {"file_path": "a.txt"}\n'
        '!toolerr Bash {"command": "make deploy"}\n'
        "done",
    )

    session = rig.state.sessions[session_id]
    assert session.effects == [
        {"what": "ssh box uptime", "ok": True},
        {"what": "make deploy", "ok": False},
    ]
    item = _open_review(rig)
    assert item.title == "1 changed file and 2 commands to review"
    assert item.data["effects"] == session.effects and item.data["effects_total"] == 2
    assert item.detail.splitlines() == ["a.txt", "ran: ssh box uptime", "ran: make deploy"]


async def test_a_run_with_no_diff_still_shows_what_it_ran(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = await rig.run(repo, '!tool Bash {"command": "ssh box \'sbatch job.sh\'"}\ndone')

    assert rig.state.sessions[session_id].changed_files == 0
    item = _open_review(rig)
    assert item.title == "no diff; 1 command to review"
    assert item.data["paths"] == [] and item.data["files"] == 0
    assert item.data["effects"] == [{"what": "ssh box 'sbatch job.sh'", "ok": True}]


async def test_a_run_that_only_reads_opens_nothing(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = await rig.run(
        repo, '!tool Bash {"command": "ls -la"}\n!tool Grep {"pattern": "x"}\nall read'
    )
    assert rig.state.sessions[session_id].effects == []
    assert rig.state.open_inbox() == []


async def test_a_refused_call_is_not_listed_as_run(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = await rig.run(repo, '!deny Bash {"command": "rm -rf build"}\nstopped')
    assert rig.state.sessions[session_id].effects == []
    [item] = rig.state.open_inbox()
    assert item.kind == "permission"


async def test_commands_from_before_a_refusal_reach_the_review(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await rig.run(
        repo, '!tool Bash {"command": "ssh box prepare"}\n!deny Deploy {"to": "prod"}\nwaiting'
    )
    [permission] = rig.state.open_inbox()
    outcome = rig.manager.resolve_inbox(permission.id, "approve")
    continued = outcome["continued_session_id"]
    await asyncio.wait_for(rig.manager.wait(continued), 30)

    assert rig.state.sessions[continued].reason == "approved"
    assert rig.state.sessions[continued].root_id == first
    item = _open_review(rig)
    assert item.session_id == continued
    assert item.title == "no diff; 1 command to review"
    assert item.data["effects"] == [{"what": "ssh box prepare", "ok": True}]


# ------------------------------------------------------- sharing one folder


async def test_two_sessions_in_one_folder_are_labelled(work: Path, repo: Path) -> None:
    rig = Rig(work)
    slow = rig.manager.start(harness="mock", prompt="!sleep 0.6\n!write slow.txt a\ndone", cwd=repo)
    await until(lambda: rig.state.sessions[slow].status == "running")
    quick = rig.manager.start(harness="mock", prompt="!write quick.txt b\ndone", cwd=repo / ".")
    await asyncio.wait_for(rig.manager.wait(quick), 30)
    await asyncio.wait_for(rig.manager.wait(slow), 30)

    assert rig.state.sessions[quick].shared_with == [slow]
    assert rig.state.sessions[slow].shared_with == [quick]
    by_session = {item.session_id: item for item in rig.state.open_inbox()}
    assert by_session[quick].data["shared_with"] == [slow]
    assert by_session[slow].data["shared_with"] == [quick]
    baseline = rig.store.read(session_id=quick, types=[ev.SESSION_BASELINE])[0]
    assert baseline.data["shared_with"] == [slow]

    alone = await rig.run(repo, "!write later.txt c\ndone")
    assert rig.state.sessions[alone].shared_with == []


# ------------------------------------------ a refused call that is turned down


@pytest.mark.parametrize("decision", ["deny", "dismiss"])
async def test_turning_down_a_refused_call_shows_what_the_run_had_changed(
    work: Path, repo: Path, decision: str
) -> None:
    rig = Rig(work)
    session_id = await rig.run(repo, '!write a.txt first\n!deny Bash {"command": "ls"}\ndone')
    [permission] = rig.state.open_inbox()
    assert permission.kind == "permission"  # the changed file has no item of its own yet

    rig.manager.resolve_inbox(permission.id, decision)

    item = _open_review(rig)
    assert (item.session_id, item.data["paths"]) == (session_id, ["a.txt"])
    assert item.title == "1 changed file to review"
    rig.manager.resolve_inbox(item.id, "approve")
    assert rig.state.open_inbox() == []


async def test_turning_down_a_refused_call_with_nothing_changed_opens_nothing(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    await rig.run(repo, '!deny Bash {"command": "ls"}\ndone')
    [permission] = rig.state.open_inbox()

    rig.manager.resolve_inbox(permission.id, "dismiss")

    assert rig.state.open_inbox() == []


async def test_approving_a_refused_call_opens_no_review_of_the_unfinished_run(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    await rig.run(repo, '!write a.txt first\n!deny Bash {"command": "ls"}\ndone')
    [permission] = rig.state.open_inbox()

    outcome = rig.manager.resolve_inbox(permission.id, "approve")
    await asyncio.wait_for(rig.manager.wait(outcome["continued_session_id"]), 30)

    # The run that carried on is the one a person reviews, once, when it has ended.
    item = _open_review(rig)
    assert item.session_id == outcome["continued_session_id"]
