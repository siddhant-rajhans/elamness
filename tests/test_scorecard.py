"""The scorecard: counted from the folded state, shown by `elam score`, the API and the page.

The counting tests build small logs by hand, with the times they need, and fold them. The
daemon tests run the mock agent and check that every surface gives the same numbers.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from conftest import Running
from helpers import call, fixture

from elamness import cli, render
from elamness import events as ev
from elamness.events import Event
from elamness.scorecard import scorecard
from elamness.state import State

BASE = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
REPO = "/work/repo"


def _ts(seconds: float) -> str:
    return (BASE + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


class Log:
    """Writes events with the times a test needs and folds them as it goes."""

    def __init__(self) -> None:
        self.state = State()
        self.seq = 0
        self.at = 0.0

    def add(
        self,
        type_: str,
        session_id: str | None = None,
        actor: str = "system",
        at: float | None = None,
        workspace_id: str | None = None,
        **data: Any,
    ) -> None:
        self.seq += 1
        self.at = self.at + 1 if at is None else at
        event = Event(
            seq=self.seq,
            ts=_ts(self.at),
            type=type_,
            actor=actor,
            session_id=session_id,
            workspace_id=workspace_id,
            data=data,
        )
        self.state.apply(event)

    def run(
        self,
        session_id: str,
        *,
        harness: str = "mock",
        model: str | None = "m-1",
        parent: str | None = None,
        cwd: str = REPO,
        checkout: str | None = REPO,
        cost: float | None = None,
        took: float = 10.0,
        denials: int = 0,
        finish: bool = True,
        **created: Any,
    ) -> None:
        """One worker run (or another role, given `role`), from created to finished."""
        workspace_id = created.pop("workspace_id", None)
        self.add(
            ev.SESSION_CREATED,
            session_id,
            "user",
            workspace_id=workspace_id,
            harness=harness,
            prompt="do it",
            cwd=cwd,
            model=created.pop("requested", None),
            parent_id=parent,
            checkout=checkout,
            **created,
        )
        start = self.at
        self.add(ev.SESSION_STARTED, session_id, "agent", model=model)
        for _ in range(denials):
            self.add(ev.SESSION_PERMISSION_DENIED, session_id, "agent", tool_name="Bash")
        if finish:
            self.add(
                ev.SESSION_FINISHED, session_id, "agent", at=start + took, ok=True, cost_usd=cost
            )

    def item(self, item_id: str, session_id: str, kind: str = "review") -> None:
        self.add(
            ev.INBOX_OPENED, session_id, item_id=item_id, kind=kind, title=kind, data={"tree": "t"}
        )

    def decide(self, item_id: str, decision: str, actor: str = "user") -> None:
        self.add(ev.INBOX_RESOLVED, None, actor, item_id=item_id, decision=decision)

    def verdict(self, worker: str, verdict: str, next_: str, judge: str | None = None) -> None:
        self.add(
            ev.JUDGE_VERDICT,
            worker,
            "agent",
            verdict=verdict,
            next=next_,
            judge_session_id=judge,
            harness="mock",
            model="judge-1",
        )

    def check(self, worker: str, check_id: str, result: str | None) -> None:
        self.add(ev.CHECK_STARTED, worker, check_id=check_id, command="true")
        if result is not None:
            self.add(ev.CHECK_FINISHED, worker, check_id=check_id, result=result)


def _only_folder(card: dict[str, Any]) -> dict[str, Any]:
    [found] = card["folders"]
    return found


def _agents(card: dict[str, Any]) -> dict[str, dict[str, Any]]:
    found = _only_folder(card)
    return {f"{row['harness']}/{row['model']}": row for row in found["agents"]}


# ---------------------------------------------------------------- counting


def test_two_agents_in_one_folder_are_counted_apart() -> None:
    log = Log()
    log.run("ses_a", cost=0.25, took=30)
    log.run("ses_a2", parent="ses_a", root_id="ses_a", reason="follow_up", cost=0.5, took=60)
    log.run("ses_b", cost=None, took=5)
    log.run("ses_c", harness="claude", model="opus-x", cost=1.0, took=90, denials=2)

    agents = _agents(scorecard(log.state))
    mock = agents["mock/m-1"]
    assert (mock["conversations"], mock["runs"]) == (2, 3)
    assert (mock["cost_usd"], mock["cost_runs"]) == (0.75, 2)
    assert (mock["seconds"], mock["timed_runs"]) == (95.0, 3)
    claude = agents["claude/opus-x"]
    assert (claude["conversations"], claude["runs"], claude["refused"]) == (1, 1, 2)
    cells = render.agent_cells(mock)
    assert cells[0] == "mock/m-1"
    assert cells[-2:] == ["$0.7500 (2 of 3 runs)", "1m 35s"]


def test_the_model_is_the_one_the_agent_reported_else_the_one_asked_for() -> None:
    log = Log()
    log.run("ses_a", model=None, requested="asked-1")
    log.run("ses_b", model="told-1", requested="asked-1")
    log.run("ses_c", model=None, requested="asked-2")
    # A run that never said its model counts for what another run asking the same name
    # said it was; a name no run has reported stays as it was asked.
    agents = _agents(scorecard(log.state))
    assert set(agents) == {"mock/told-1", "mock/asked-2"}
    assert agents["mock/told-1"]["conversations"] == 2


def test_a_workspace_counts_as_its_source_repository() -> None:
    log = Log()
    log.add(
        ev.WORKSPACE_CREATED,
        workspace_id="ws_1",
        repo=REPO,
        path="/state/workspaces/ws_1",
        branch="elam/one",
        base="abc",
    )
    log.run("ses_a")
    log.run("ses_b", cwd="/state/workspaces/ws_1", checkout=None, workspace_id="ws_1")
    # A run given the worktree's path, not the workspace's name.
    log.run("ses_c", cwd="/state/workspaces/ws_1/src", checkout="/state/workspaces/ws_1")
    log.run("ses_d", cwd="/work/other", checkout="/work/other")
    card = scorecard(log.state)
    counted = {found["folder"]: found["agents"][0]["conversations"] for found in card["folders"]}
    assert counted == {REPO: 3, "/work/other": 1}
    assert _only_folder(scorecard(log.state, REPO))["agents"][0]["conversations"] == 3


def test_accepted_first_time_against_accepted_after_a_send_back() -> None:
    log = Log()
    # Accepted at once.
    log.run("ses_a")
    log.item("inb_a", "ses_a")
    log.decide("inb_a", "approve")
    # Sent back twice by the person, then accepted.
    log.run("ses_b")
    log.item("inb_b1", "ses_b")
    log.decide("inb_b1", "send_back")
    log.run("ses_b2", parent="ses_b", root_id="ses_b", reason="sent_back", sent_back_by="user")
    log.item("inb_b2", "ses_b2")
    log.decide("inb_b2", "send_back")
    log.run("ses_b3", parent="ses_b2", root_id="ses_b", reason="sent_back", sent_back_by="user")
    log.item("inb_b3", "ses_b3")
    log.decide("inb_b3", "approve")
    # Sent back by a judge only, then accepted: still the first time for the person.
    log.run("ses_c")
    log.run("ses_c2", parent="ses_c", root_id="ses_c", reason="sent_back", sent_back_by="judge")
    log.item("inb_c", "ses_c2")
    log.decide("inb_c", "approve")
    # Denied: decided, not accepted.
    log.run("ses_d")
    log.item("inb_d", "ses_d")
    log.decide("inb_d", "deny")
    # A refused call approved is not an accept.
    log.run("ses_e", denials=1)
    log.item("inb_e", "ses_e", kind="permission")
    log.decide("inb_e", "approve")

    row = _agents(scorecard(log.state))["mock/m-1"]
    assert (row["conversations"], row["runs"], row["open"], row["closed"]) == (5, 8, 0, 5)
    assert (row["accepted"], row["accepted_first_time"]) == (3, 2)
    # Each send-back counted once, on its item; the session it started is not a second one.
    assert row["sent_back"] == 2
    assert render.agent_cells(row)[5:8] == ["3 of 5", "2 of 3", "2"]


def test_a_review_the_daemon_closed_itself_is_not_a_decision() -> None:
    log = Log()
    log.run("ses_a")
    log.item("inb_1", "ses_a")
    log.run("ses_a2", parent="ses_a", root_id="ses_a", reason="follow_up")
    log.decide("inb_1", "superseded", actor="system")
    log.item("inb_2", "ses_a2")
    log.decide("inb_2", "dismiss")
    # Even an "approve" the system wrote is not the person's.
    log.run("ses_b")
    log.item("inb_3", "ses_b")
    log.decide("inb_3", "approve", actor="system")
    row = _agents(scorecard(log.state))["mock/m-1"]
    assert (row["closed"], row["accepted"], row["sent_back"]) == (2, 0, 0)
    assert render.agent_cells(row)[5:7] == ["0 of 2", "-"]


def test_a_passed_over_conversation_is_not_accepted_and_never_sent_back() -> None:
    log = Log()
    # Accepted once, then continued, and its next review passed over for another attempt.
    log.run("ses_a")
    log.item("inb_a1", "ses_a")
    log.decide("inb_a1", "approve")
    log.run("ses_a2", parent="ses_a", root_id="ses_a", reason="follow_up")
    log.item("inb_a2", "ses_a2")
    log.decide("inb_a2", "passed_over")
    # Sent back once by the person, then passed over while it waited on a permission.
    log.run("ses_b")
    log.item("inb_b1", "ses_b")
    log.decide("inb_b1", "send_back")
    log.run("ses_b2", parent="ses_b", root_id="ses_b", reason="sent_back", sent_back_by="user")
    log.item("inb_b2", "ses_b2", kind="permission")
    log.decide("inb_b2", "passed_over")
    # The attempt that was chosen.
    log.run("ses_c")
    log.item("inb_c", "ses_c")
    log.decide("inb_c", "approve")
    row = _agents(scorecard(log.state))["mock/m-1"]
    assert (row["closed"], row["accepted"], row["accepted_first_time"]) == (3, 1, 1)
    assert row["sent_back"] == 1, "only the person's own send-back"


def test_checks_first_time_later_and_never() -> None:
    log = Log()
    log.run("ses_a")
    log.check("ses_a", "chk_1", "pass")
    log.run("ses_b")
    log.check("ses_b", "chk_2", "fail")
    log.run("ses_b2", parent="ses_b", root_id="ses_b", reason="sent_back", sent_back_by="check")
    log.check("ses_b2", "chk_3", "pass")
    log.run("ses_c")
    log.check("ses_c", "chk_4", "timeout")
    log.check("ses_c", "chk_5", "fail")
    log.run("ses_d")  # no check
    row = _agents(scorecard(log.state))["mock/m-1"]
    assert row["checked"] == 3
    assert (row["check_passed_first"], row["check_passed_later"], row["check_not_passed"]) == (
        1,
        1,
        1,
    )
    assert render.agent_cells(row)[8:11] == ["1 of 3", "1 of 3", "1 of 3"]
    unchecked = Log()
    unchecked.run("ses_x")
    assert render.agent_cells(_agents(scorecard(unchecked.state))["mock/m-1"])[8:11] == ["-"] * 3


def test_a_judge_that_agrees_disagrees_and_is_never_decided() -> None:
    log = Log()
    judge = {"role": "judge", "model": "judge-1"}
    # A pass, accepted: agreement.
    log.run("ses_a", judge={"harness": "mock", "model": "judge-1"})
    log.run("jdg_a", judges="ses_a", cost=0.01, **judge)
    log.verdict("ses_a", "pass", "review", "jdg_a")
    log.item("inb_a", "ses_a")
    log.decide("inb_a", "approve")
    # A revise sent back by the judge itself: a verdict, never put to the person.
    log.run("ses_b")
    log.run("jdg_b1", judges="ses_b", cost=0.02, **judge)
    log.verdict("ses_b", "revise", "sent_back", "jdg_b1")
    log.run("ses_b2", parent="ses_b", root_id="ses_b", reason="sent_back", sent_back_by="judge")
    # Then a pass the person sent back: disagreement.
    log.run("jdg_b2", judges="ses_b2", cost=0.03, **judge)
    log.verdict("ses_b2", "pass", "review", "jdg_b2")
    log.item("inb_b", "ses_b2")
    log.decide("inb_b", "send_back")
    log.run("ses_b3", parent="ses_b2", root_id="ses_b", reason="sent_back", sent_back_by="user")
    # A revise at the cap the person sent back too: agreement.
    log.run("jdg_b3", judges="ses_b3", cost=0.04, **judge)
    log.verdict("ses_b3", "revise", "review", "jdg_b3")
    log.item("inb_b3", "ses_b3")
    log.decide("inb_b3", "send_back")
    log.run("ses_b4", parent="ses_b3", root_id="ses_b", reason="sent_back", sent_back_by="user")
    # A revise the person accepted: disagreement.
    log.run("jdg_b4", judges="ses_b4", **judge)
    log.verdict("ses_b4", "revise", "review", "jdg_b4")
    log.item("inb_b4", "ses_b4")
    log.decide("inb_b4", "approve")
    # A pass whose review was replaced before anyone decided: not counted either way.
    log.run("ses_c")
    log.run("jdg_c", judges="ses_c", **judge)
    log.verdict("ses_c", "pass", "review", "jdg_c")
    log.item("inb_c", "ses_c")
    log.decide("inb_c", "superseded", actor="system")
    log.run("ses_c2", parent="ses_c", root_id="ses_c", reason="follow_up")
    # No readable verdict, and a pass with nothing to show.
    log.run("ses_d")
    log.verdict("ses_d", "none", "review", None)
    log.run("ses_e")
    log.run("jdg_e", judges="ses_e", **judge)
    log.verdict("ses_e", "pass", "done", "jdg_e")

    card = scorecard(log.state)
    [judge_row] = _only_folder(card)["judges"]
    assert (judge_row["harness"], judge_row["model"]) == ("mock", "judge-1")
    assert (judge_row["verdicts"], judge_row["unread"], judge_row["shown"]) == (7, 1, 5)
    assert (judge_row["decided"], judge_row["agreed"]) == (4, 2)
    assert (judge_row["sessions"], judge_row["cost_runs"]) == (7, 4)
    assert judge_row["cost_usd"] == pytest.approx(0.10)
    assert render.judge_cells(judge_row) == [
        "mock/judge-1",
        "7 (+1 unreadable)",
        "5",
        "2 of 4",
        "$0.1000 (4 of 7 runs)",
    ]
    # Judges are never worker runs.
    row = _agents(card)["mock/m-1"]
    assert (row["conversations"], row["runs"]) == (5, 9)


def test_an_old_verdict_without_its_judge_fields_is_named_from_the_worker() -> None:
    log = Log()
    log.run("ses_a", judge={"harness": "codex", "model": "j-2"})
    log.add(ev.JUDGE_VERDICT, "ses_a", "agent", verdict="pass")
    [judge_row] = _only_folder(scorecard(log.state))["judges"]
    assert (judge_row["harness"], judge_row["model"], judge_row["verdicts"]) == ("codex", "j-2", 1)
    assert (judge_row["shown"], judge_row["decided"]) == (0, 0)


def test_planners_and_plan_judges_are_one_cost_line_not_workers() -> None:
    log = Log()
    log.run("pln_s", role="planner", plan_id="pln_1", cost=0.2)
    log.run("pjd_s", role="judge", plan_id="pln_1", cost=0.05)
    log.run("ses_w", plan_id="pln_1", cost=0.5)
    found = _only_folder(scorecard(log.state))
    [row] = found["agents"]
    assert (row["conversations"], row["runs"], row["cost_usd"]) == (1, 1, 0.5)
    assert found["planning"]["sessions"] == 2
    assert found["planning"]["cost_usd"] == pytest.approx(0.25)
    assert found["judges"] == []
    lines = render.score_lines(scorecard(log.state))
    assert "planners and plan judges: $0.2500 over 2 sessions" in lines
    # Without a cost, no line.
    free = Log()
    free.run("pln_s", role="planner", plan_id="pln_1")
    free.run("ses_w")
    assert not any("planners" in line for line in render.score_lines(scorecard(free.state)))


def test_a_conversation_still_going_is_open_not_accepted_or_not() -> None:
    log = Log()
    log.run("ses_run", finish=False)  # still running
    log.run("ses_item")  # waiting on the person
    log.item("inb_1", "ses_item", kind="permission")
    log.run("ses_chk")  # its check still runs
    log.check("ses_chk", "chk_1", None)
    log.run("ses_jdg")  # its judge still reads
    log.run("jdg_1", role="judge", judges="ses_jdg", finish=False)
    log.run("ses_acc")  # accepted, then a follow-up waits for review
    log.item("inb_2", "ses_acc")
    log.decide("inb_2", "approve")
    log.run("ses_acc2", parent="ses_acc", root_id="ses_acc", reason="follow_up")
    log.item("inb_3", "ses_acc2")
    log.run("ses_done")  # closed and never accepted
    row = _agents(scorecard(log.state))["mock/m-1"]
    assert (row["conversations"], row["open"], row["closed"], row["accepted"]) == (6, 5, 1, 0)
    assert render.agent_cells(row)[3:6] == ["5", "0", "0 of 1"]
    # The running run has no time yet; the others do.
    assert row["timed_runs"] == row["runs"] - 1


def test_since_keeps_conversations_whose_first_run_started_within_it() -> None:
    log = Log()
    log.run("ses_old", cost=1.0)
    log.run("pln_old", role="planner", plan_id="pln_1", cost=1.0)
    log.at = 10 * 86400
    log.run("ses_new", cost=2.0)
    # A continuation of the old conversation, run late, stays with its conversation.
    log.run("ses_old2", parent="ses_old", root_id="ses_old", reason="follow_up", cost=4.0)
    cutoff = BASE + timedelta(days=5)
    row = _agents(scorecard(log.state, since=cutoff))["mock/m-1"]
    assert (row["conversations"], row["runs"], row["cost_usd"]) == (1, 1, 2.0)
    assert _only_folder(scorecard(log.state, since=cutoff))["planning"] is None
    assert scorecard(log.state, since=cutoff)["since"] == cutoff.isoformat()
    assert scorecard(log.state, since=BASE + timedelta(days=30))["folders"] == []


def test_one_folder_or_all_of_them() -> None:
    log = Log()
    log.run("ses_a")
    log.run("ses_b", cwd="/work/b", checkout=None)
    everything = scorecard(log.state)
    assert [found["folder"] for found in everything["folders"]] == ["/work/b", REPO]
    assert everything["folder"] is None
    one = scorecard(log.state, "/work/b")
    assert one["folder"] == "/work/b"
    assert [found["folder"] for found in one["folders"]] == ["/work/b"]
    assert scorecard(log.state, "/work/none")["folders"] == []


def test_the_scorecard_reads_and_changes_nothing() -> None:
    log = Log()
    log.run("ses_a", cost=0.5)
    log.item("inb_a", "ses_a")
    log.decide("inb_a", "approve")
    log.verdict("ses_a", "pass", "review")
    log.check("ses_a", "chk_1", "pass")
    log.run("ses_b")  # no item, no verdict, no check: nothing to fill in for it either
    log.run("pln_b", role="planner", plan_id="pln_1")
    before = copy.deepcopy(log.state.__dict__)
    card = scorecard(log.state)
    again = scorecard(log.state)
    assert log.state.__dict__ == before
    assert card == again
    json.dumps(card)  # plain data


def test_a_log_written_at_milestone_0_gives_a_scorecard() -> None:
    events = [Event(**json.loads(line)) for line in fixture("log_milestone0.jsonl").splitlines()]
    state = State.replay(events)
    card = scorecard(state, since=BASE - timedelta(days=3650))
    found = _only_folder(card)
    assert found["folder"] == REPO
    [row] = found["agents"]
    assert (row["harness"], row["model"]) == ("mock", "mock-1")
    # Three conversations: one accepted, one whose refused call was approved, one failed
    # with its item still open.
    assert (row["conversations"], row["runs"], row["open"], row["closed"]) == (3, 4, 1, 2)
    assert (row["accepted"], row["accepted_first_time"], row["sent_back"]) == (1, 1, 0)
    assert (row["refused"], row["cost_usd"], row["checked"]) == (1, None, 0)
    assert found["judges"] == [] and found["planning"] is None
    assert render.score_lines(card)


# ------------------------------------------------------------ the surfaces


def _elam(capsys: pytest.CaptureFixture[str], home: Path, *argv: str, code: int = 0) -> str:
    capsys.readouterr()
    got = cli.main(["--home", str(home), *argv])
    captured = capsys.readouterr()
    assert got == code, f"exit {got}\n{captured.out}\n{captured.err}"
    return captured.out + captured.err


def _get(running: Running, path: str) -> tuple[int, Any]:
    return call(
        running.port, "GET", path, headers={"Authorization": f"Bearer {running.core.token}"}
    )


def test_elam_score_through_the_daemon(
    daemon: Running, repo: Path, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = daemon.home

    def elam(*argv: str, code: int = 0) -> str:
        return _elam(capsys, home, *argv, code=code)

    assert "no conversations in" in elam("score", "-C", str(repo))
    (repo / "sub").mkdir()
    elam("run", "mock", "-C", str(repo / "sub"), "!write a.txt one\ndone")
    [item] = json.loads(elam("--json", "inbox"))
    elam("accept", item["id"])
    elam("ws", "add", str(repo), "--name", "one")
    elam("run", "mock", "-w", "one", "!write b.txt two\ndone")
    other = work / "other"
    other.mkdir()
    elam("run", "mock", "-C", str(other), "hello")

    out = elam("score", "-C", str(repo))
    assert out.splitlines()[0] == f"folder {repo}"
    row = next(line for line in out.splitlines() if line.startswith("mock/mock-1"))
    # Two conversations, one accepted at once, one still waiting for review.
    assert row.split()[1:8] == ["2", "2", "1", "0", "1", "of", "1"]
    assert "Agreement counts only the verdicts" in out
    # The worktree, and a folder inside the repository, are the same folder.
    [workspace] = json.loads(elam("--json", "ws", "ls"))
    assert elam("score", "-C", workspace["path"]) == out
    assert elam("score", "-C", str(repo / "sub")) == out

    everything = elam("score", "--all")
    assert f"folder {repo}" in everything and f"folder {other}" in everything
    assert "conversations started in the last 1 day" in elam("score", "--all", "--since", "1")

    # --json: the route's numbers, as ASCII.
    printed = elam("--json", "score", "-C", str(repo))
    assert printed.isascii()
    status, body = _get(daemon, f"/v1/scorecard?cwd={quote(str(repo))}")
    assert status == 200
    assert json.loads(printed) == body
    [found] = body["folders"]
    assert found["folder"] == str(repo)
    assert found["agents"][0]["conversations"] == 2


def test_agent_text_in_the_scorecard_is_shown_not_acted_on(
    daemon: Running, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hidden = "m\x1b]0;owned\x07\u202e\U000e0041x"
    store = daemon.core.store
    store.append(
        ev.SESSION_CREATED,
        actor="user",
        session_id="ses_text",
        data={"harness": "mock", "prompt": "p", "cwd": str(work), "model": None},
    )
    store.append(ev.SESSION_STARTED, actor="agent", session_id="ses_text", data={"model": hidden})
    store.append(ev.SESSION_FINISHED, actor="agent", session_id="ses_text", data={"ok": True})
    out = _elam(capsys, daemon.home, "score", "--all")
    assert "mock/m^[]0;owned^G<U+202E><U+E0041>x" in out
    for raw in ("\x1b", "\x07", "\u202e", "\U000e0041"):
        assert raw not in out
    printed = _elam(capsys, daemon.home, "--json", "score", "--all")
    assert printed.isascii()
    assert json.loads(printed)["folders"][0]["agents"][0]["model"] == hidden


def test_the_scorecard_route_reads_only_and_refuses_plainly(daemon: Running, repo: Path) -> None:
    before = daemon.core.store.last_seq()
    assert _get(daemon, "/v1/scorecard?all=1")[0] == 200
    assert _get(daemon, f"/v1/scorecard?cwd={quote(str(repo))}&since=30")[0] == 200
    for query, words in (
        ("", "give cwd"),
        ("?all=1&since=-1", "must not be negative"),
        ("?all=1&since=x", "whole number"),
        ("?all=1&since=999999", "at most"),
    ):
        status, body = _get(daemon, "/v1/scorecard" + query)
        assert status == 400, query
        assert words in body["error"]["message"], query
    assert daemon.core.store.last_seq() == before, "the scorecard writes nothing"


def test_the_scorecard_route_has_the_same_guard_as_every_v1_route(daemon: Running) -> None:
    assert call(daemon.port, "GET", "/v1/scorecard?all=1")[0] == 401
    auth = {"Authorization": f"Bearer {daemon.core.token}"}
    status, body = call(
        daemon.port, "GET", "/v1/scorecard?all=1", headers={**auth, "Host": "evil.example"}
    )
    assert (status, body["error"]["code"]) == (403, "forbidden_host")
    status, body = call(
        daemon.port,
        "GET",
        "/v1/scorecard?all=1",
        headers={**auth, "Origin": "https://evil.example"},
    )
    assert (status, body["error"]["code"]) == (403, "forbidden_origin")
    assert call(daemon.port, "POST", "/v1/scorecard?all=1", headers=auth)[0] == 405


def test_elam_score_is_in_the_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    listed = " ".join(capsys.readouterr().out.split())
    assert "score Keep score per folder" in listed and "how often each judge agreed" in listed
    with pytest.raises(SystemExit):
        cli.main(["score", "-C", "x", "--all"])
    assert "not allowed with argument" in capsys.readouterr().err


# ------------------------------------------------------- attempts and pairs


def _task(log: Log, task_id: str, *, check: bool = True, attempts: list[tuple[str, str]]) -> None:
    """A task with a check, and one line per attempt: (session id or "", model)."""
    log.seq += 1
    log.at += 1
    log.state.apply(
        Event(
            seq=log.seq,
            ts=_ts(log.at),
            type=ev.TASK_CREATED,
            actor="user",
            task_id=task_id,
            data={
                "prompt": "fix   the\nbug",
                "repo": REPO,
                "commit": "c0",
                "check": {"command": "true"} if check else None,
                "attempts": [{"harness": "mock", "model": model} for _sid, model in attempts],
            },
        )
    )
    for number, (session_id, model) in enumerate(attempts, 1):
        log.seq += 1
        log.state.apply(
            Event(
                seq=log.seq,
                ts=_ts(log.at),
                type=ev.TASK_ATTEMPT_STARTED,
                actor="system",
                task_id=task_id,
                data={
                    "attempt": number,
                    "harness": "mock",
                    "model": model,
                    "session_id": session_id or None,
                    "error": None if session_id else "it could not be started",
                },
            )
        )


def test_check_not_passed_says_failed_gave_no_result_or_still_runs() -> None:
    log = Log()
    log.run("ses_f")
    log.check("ses_f", "chk_1", "fail")
    log.run("ses_e")
    log.check("ses_e", "chk_2", "error")
    log.run("ses_i")
    log.check("ses_i", "chk_3", "fail")
    log.check("ses_i", "chk_4", "interrupted")
    log.run("ses_r")
    log.check("ses_r", "chk_5", None)
    log.run("ses_t")
    log.check("ses_t", "chk_6", "tampered")
    row = _agents(scorecard(log.state))["mock/m-1"]
    assert row["check_not_passed"] == 5
    assert (row["check_failed"], row["check_no_result"], row["check_pending"]) == (2, 2, 1)


def test_an_attempt_that_never_started_is_counted() -> None:
    log = Log()
    log.run("ses_a", model="a", task_id="tsk_1")
    log.check("ses_a", "chk_1", "pass")
    _task(log, "tsk_1", attempts=[("ses_a", "a"), ("", "b")])
    found = _only_folder(scorecard(log.state))
    agents = {row["model"]: row for row in found["agents"]}
    assert agents["b"]["not_started"] == 1 and agents["b"]["conversations"] == 0
    assert agents["a"]["not_started"] == 0
    by_model = {row["model"]: row for row in found["task_agents"]}
    assert (by_model["a"]["scheduled"], by_model["a"]["solved"]) == (1, 1)
    assert (by_model["b"]["scheduled"], by_model["b"]["not_started"]) == (1, 1)
    [task] = found["tasks"]
    assert task["prompt"] == "fix the bug" and task["graded"] is True
    assert [a["outcome"] for a in task["attempts"]] == ["solved", "not_started"]
    [pair] = found["pairs"]
    assert pair["tasks"] == 1 and pair["no_result"] == 1 and pair["both"] == 0


def test_pairs_count_both_one_neither_and_keep_your_choice_apart() -> None:
    log = Log()
    plan = [
        ("tsk_1", "pass", "pass"),
        ("tsk_2", "pass", "fail"),
        ("tsk_3", "fail", "pass"),
        ("tsk_4", "fail", "timeout"),
        ("tsk_5", "pass", "error"),
        ("tsk_6", "pass", None),
    ]
    for task_id, a_result, b_result in plan:
        a, b = f"ses_a{task_id}", f"ses_b{task_id}"
        log.run(a, model="a", task_id=task_id)
        log.check(a, f"chk_a{task_id}", a_result)
        log.run(b, model="b", task_id=task_id)
        log.check(b, f"chk_b{task_id}", b_result)
        _task(log, task_id, attempts=[(a, "a"), (b, "b")])
    # The person kept b's attempt of the task both solved.
    log.seq += 1
    log.state.apply(
        Event(
            seq=log.seq,
            ts=_ts(log.at),
            type=ev.TASK_CLOSED,
            actor="user",
            task_id="tsk_1",
            data={"outcome": "accepted", "attempt": 2},
        )
    )
    found = _only_folder(scorecard(log.state))
    [pair] = found["pairs"]
    assert (pair["a"]["model"], pair["b"]["model"], pair["tasks"]) == ("a", "b", 6)
    assert (pair["both"], pair["a_only"], pair["b_only"], pair["neither"]) == (1, 1, 1, 1)
    assert (pair["no_result"], pair["pending"]) == (1, 1)
    assert (pair["chose_a"], pair["chose_b"]) == (0, 1)
    by_model = {row["model"]: row for row in found["task_agents"]}
    assert (by_model["a"]["solved"], by_model["a"]["failed"]) == (4, 2)
    assert (by_model["b"]["solved"], by_model["b"]["failed"]) == (2, 2)
    assert (by_model["b"]["no_result"], by_model["b"]["pending"]) == (1, 1)


def test_solved_after_a_send_back_is_not_a_first_try() -> None:
    log = Log()
    log.run("ses_a", model="a", task_id="tsk_1")
    log.check("ses_a", "chk_1", "fail")
    log.run("ses_a2", model="a", parent="ses_a", root_id="ses_a", reason="sent_back")
    log.check("ses_a2", "chk_2", "pass")
    _task(log, "tsk_1", attempts=[("ses_a", "a")])
    found = _only_folder(scorecard(log.state))
    [row] = found["task_agents"]
    assert (row["solved"], row["solved_first_try"]) == (1, 0)
    assert found["pairs"] == []


def test_a_task_without_a_check_or_a_judge_is_not_graded() -> None:
    log = Log()
    log.run("ses_a", model="a", task_id="tsk_1")
    log.run("ses_b", model="b", task_id="tsk_1")
    _task(log, "tsk_1", check=False, attempts=[("ses_a", "a"), ("ses_b", "b")])
    found = _only_folder(scorecard(log.state))
    assert [a["outcome"] for a in found["tasks"][0]["attempts"]] == ["ungraded", "ungraded"]
    assert found["pairs"] == [] and found["tasks"][0]["graded"] is False


def test_an_attempt_that_never_started_counts_for_the_model_its_name_turned_out_to_be() -> None:
    log = Log()
    # The started attempt asked for "haiku" and the agent said which model that is.
    log.run("ses_a", model="mock-haiku-5", requested="haiku", task_id="tsk_1")
    log.check("ses_a", "chk_1", "pass")
    _task(log, "tsk_1", attempts=[("ses_a", "haiku"), ("", "haiku"), ("", "made-up")])
    found = _only_folder(scorecard(log.state))
    agents = {row["model"]: row for row in found["agents"]}
    assert set(agents) == {"mock-haiku-5", "made-up"}
    assert (agents["mock-haiku-5"]["conversations"], agents["mock-haiku-5"]["not_started"]) == (
        1,
        1,
    )
    by_model = {row["model"]: row for row in found["task_agents"]}
    assert by_model["mock-haiku-5"]["scheduled"] == 2
    assert by_model["made-up"]["not_started"] == 1
    # One agent given the task twice is one side of a pair, not two.
    [pair] = found["pairs"]
    assert {pair["a"]["model"], pair["b"]["model"]} == {"mock-haiku-5", "made-up"}


def test_a_run_that_failed_before_naming_its_model_joins_the_agent_it_asked_for() -> None:
    log = Log()
    log.run("ses_a", model="mock-opus-5", requested="opus")
    log.run("ses_b", model=None, requested="opus", finish=False)
    log.add(ev.SESSION_FAILED, "ses_b", "agent", error="it stopped")
    log.run("ses_c", model=None, requested=None, finish=False)
    log.add(ev.SESSION_FAILED, "ses_c", "agent", error="it stopped")
    agents = _agents(scorecard(log.state))
    assert agents["mock/mock-opus-5"]["conversations"] == 2
    # No run with the default model ever said which it was, so that one stays apart.
    assert agents["mock/None"]["conversations"] == 1


# ------------------------------------------------------- provider failures


def _stopped(log: Log, session_id: str, kind: str = "signed_out", **created: Any) -> None:
    """A run its provider stopped, and the item that holds it in its conversation."""
    log.run(session_id, finish=False, **created)
    failure = {"class": kind, "code": "x", "status": None, "resets_at": None}
    log.add(ev.SESSION_FINISHED, session_id, "agent", ok=False, error="stopped", failure=failure)
    log.add(
        ev.INBOX_OPENED,
        session_id,
        item_id=f"inb_{session_id}",
        kind="failed",
        title="stopped",
        data={"failure": failure, "retry": True, "retry_at": created.get("retry_at")},
    )


def test_a_conversation_its_provider_stopped_is_neither_open_nor_closed() -> None:
    log = Log()
    _stopped(log, "ses_held")
    log.run("ses_done")
    log.item("inb_r", "ses_done")
    log.decide("inb_r", "approve")
    # A run that failed by itself is the agent's: closed and not accepted.
    log.run("ses_own", finish=False)
    log.add(ev.SESSION_FINISHED, "ses_own", "agent", ok=False, error="broken")
    row = _agents(scorecard(log.state))["mock/m-1"]
    assert (row["conversations"], row["provider"], row["open"]) == (3, 1, 0)
    assert (row["closed"], row["accepted"]) == (2, 1)


def test_an_attempt_its_provider_stopped_is_left_out_of_solved() -> None:
    log = Log()
    log.run("ses_a", model="a", task_id="tsk_1")
    log.check("ses_a", "chk_1", "pass")
    _stopped(log, "ses_b", model="b", task_id="tsk_1")
    _task(log, "tsk_1", attempts=[("ses_a", "a"), ("ses_b", "b")])
    found = _only_folder(scorecard(log.state))
    [task] = found["tasks"]
    assert [a["outcome"] for a in task["attempts"]] == ["solved", "provider"]
    by_model = {row["model"]: row for row in found["task_agents"]}
    assert (by_model["b"]["scheduled"], by_model["b"]["provider"], by_model["b"]["failed"]) == (
        1,
        1,
        0,
    )
    assert render.task_agent_cells(by_model["b"])[2:7] == ["-", "-", "0", "0", "1"]
    [pair] = found["pairs"]
    assert (pair["no_result"], pair["a_only"]) == (1, 0)


def test_an_attempt_waiting_for_its_retry_is_still_running() -> None:
    log = Log()
    _stopped(log, "ses_b", kind="limit", task_id="tsk_1", retry_at="2026-12-16T21:01:00Z")
    _task(log, "tsk_1", attempts=[("ses_b", "b")])
    [task] = _only_folder(scorecard(log.state))["tasks"]
    assert [a["outcome"] for a in task["attempts"]] == ["pending"]


def test_a_full_context_is_still_the_agents_failure() -> None:
    log = Log()
    _stopped(log, "ses_b", kind="context_full", task_id="tsk_1")
    _task(log, "tsk_1", attempts=[("ses_b", "b")])
    found = _only_folder(scorecard(log.state))
    [task] = found["tasks"]
    assert [a["outcome"] for a in task["attempts"]] == ["no_result"]
    row = _agents(scorecard(log.state))["mock/m-1"]
    assert row["provider"] == 0
