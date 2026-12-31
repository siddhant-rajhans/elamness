"""Insights: counted from the folded state, like the scorecard, with small logs built by hand."""

from __future__ import annotations

import copy
from datetime import timedelta
from pathlib import Path

from conftest import Running
from helpers import link_to_folder, rule_path
from test_scorecard import BASE, REPO, Log, _get

from elamness import events as ev
from elamness.insights import insights


def _permission(
    log: Log, item_id: str, session_id: str, rule: str | None, tool: str = "Bash"
) -> None:
    log.add(
        ev.INBOX_OPENED,
        session_id,
        item_id=item_id,
        kind="permission",
        title="refused",
        data={"denials": [{"tool_name": tool, "rule": rule}]},
    )


def test_waiting_is_the_time_items_stayed_open_next_to_agent_time() -> None:
    log = Log()
    log.run("ses_a", took=30)
    log.add(ev.INBOX_OPENED, "ses_a", at=100, item_id="inb_1", kind="review", title="r")
    log.add(ev.INBOX_RESOLVED, None, "user", at=160, item_id="inb_1", decision="approve")
    log.run("ses_b", took=10)
    log.add(ev.INBOX_OPENED, "ses_b", at=200, item_id="inb_2", kind="review", title="r")
    log.add(ev.INBOX_RESOLVED, None, "user", at=220, item_id="inb_2", decision="send_back")
    log.add(ev.INBOX_OPENED, "ses_b", at=300, item_id="inb_3", kind="review", title="r")
    log.add(ev.INBOX_RESOLVED, None, "system", at=900, item_id="inb_3", decision="superseded")
    log.add(ev.INBOX_OPENED, "ses_b", at=1000, item_id="inb_4", kind="permission", title="p")
    found = insights(log.state, now=BASE + timedelta(seconds=1600))["waiting"]
    assert (found["decided"], found["seconds"], found["median_seconds"]) == (2, 80.0, 40.0)
    assert found["longest_seconds"] == 60.0
    assert found["kinds"] == [
        {"kind": "review", "decided": 2, "seconds": 80.0, "median_seconds": 40.0}
    ]
    assert (found["open"], found["oldest_open_seconds"]) == (1, 600.0)
    assert (found["agent_seconds"], found["agent_runs"]) == (40.0, 2)


def test_rules_you_keep_approving_are_listed_until_they_are_saved() -> None:
    log = Log()
    log.run("ses_a")
    rule = f"Edit(/{REPO}/src/**)"
    for number in (1, 2):
        _permission(log, f"inb_{number}", "ses_a", rule, tool="Edit")
        log.decide(f"inb_{number}", "approve")
    _permission(log, "inb_3", "ses_a", "Edit(/x)", tool="Edit")
    log.decide("inb_3", "deny")
    _permission(log, "inb_4", "ses_a", None, tool="WebFetch")
    found = insights(log.state)
    [row] = found["approvals"]
    # Shown, and saved, in the form a saved rule takes: the run's folder is {folder}.
    assert (row["rule"], row["approved"], row["saved"]) == ("Edit({folder}/src/**)", 2, False)
    assert (row["folder"], row["harness"]) == (REPO, "mock")
    assert found["refused"] == [
        {"tool": "Edit", "refused": 3, "approved": 2, "denied": 1},
        {"tool": "WebFetch", "refused": 1, "approved": 0, "denied": 0},
    ]
    log.add(
        ev.RULES_SAVED,
        None,
        "user",
        rule_id="rul_1",
        folder=REPO,
        harness="mock",
        rule="Edit({folder}/src/**)",
    )
    assert insights(log.state)["approvals"][0]["saved"] is True


def test_checks_that_fail_most_come_first() -> None:
    log = Log()
    log.run("ses_a", check={"command": "pytest"})
    for number, result in enumerate(["fail", "timeout", "fail", "pass"]):
        log.add(ev.CHECK_STARTED, "ses_a", check_id=f"chk_{number}", command="pytest")
        log.add(ev.CHECK_FINISHED, "ses_a", check_id=f"chk_{number}", result=result)
    log.run("ses_b")
    log.check("ses_b", "chk_9", "pass")
    log.check("ses_b", "chk_10", None)
    first, second = insights(log.state)["checks"]
    assert (first["command"], first["runs"], first["passed"]) == ("pytest", 4, 1)
    assert first["results"] == {"fail": 2, "timeout": 1}
    assert (second["command"], second["runs"], second["passed"]) == ("true", 1, 1)


def test_spend_is_apart_for_workers_judges_and_planners() -> None:
    log = Log()
    log.run("ses_a", cost=0.5, took=20)
    log.run("ses_b", cost=0.25, took=5)
    log.run("ses_j", model="judge-1", role="judge", judges="ses_a", cost=1.0, took=8)
    log.run("ses_n", harness="other", model=None, took=3)
    rows = insights(log.state)["spend"]
    assert [(r["role"], r["harness"], r["model"]) for r in rows] == [
        ("judge", "mock", "judge-1"),
        ("worker", "mock", "m-1"),
        ("worker", "other", None),
    ]
    assert (rows[1]["runs"], rows[1]["cost_usd"], rows[1]["seconds"]) == (2, 0.75, 25.0)
    assert (rows[2]["cost_usd"], rows[2]["cost_runs"]) == (None, 0)


def test_failed_runs_are_grouped_by_what_they_said() -> None:
    log = Log()
    for name in ("ses_a", "ses_b"):
        log.run(name, finish=False)
        log.add(ev.SESSION_FINISHED, name, "agent", ok=False, error="rate   limited\nretry later")
    log.run("ses_c")
    [row] = insights(log.state)["failures"]
    assert (row["runs"], row["error"], row["status"]) == (2, "rate limited retry later", "failed")
    assert row["last_session_id"] == "ses_b"


def test_one_folder_since_and_nothing_changed() -> None:
    log = Log()
    log.run("ses_old", took=5)
    log.at = 10 * 86400
    log.run("ses_new", cwd="/work/other", checkout="/work/other", took=7)
    before = copy.deepcopy(log.state.__dict__)
    assert insights(log.state, folder=REPO)["waiting"]["agent_seconds"] == 5.0
    recent = insights(log.state, since=BASE + timedelta(days=5))
    assert recent["waiting"]["agent_seconds"] == 7.0
    assert log.state.__dict__ == before


def test_the_insights_route(daemon: Running, repo: Path) -> None:
    before = daemon.core.store.last_seq()
    status, body = _get(daemon, "/v1/insights?all=1")
    assert status == 200
    assert set(body) >= {"waiting", "approvals", "refused", "checks", "spend", "failures"}
    status, body = _get(daemon, "/v1/insights")
    assert status == 400 and "give cwd" in body["error"]["message"]
    assert daemon.core.store.last_seq() == before, "insights writes nothing"


def test_one_rule_approved_in_two_workspaces_is_one_row_saved_for_the_repository() -> None:
    log = Log()
    for number in (1, 2):
        worktree = f"/state/workspaces/ws_{number}"
        log.add(
            ev.WORKSPACE_CREATED,
            workspace_id=f"ws_{number}",
            repo=REPO,
            path=worktree,
            branch=f"elam/{number}",
        )
        log.run(f"ses_{number}", cwd=worktree, checkout=worktree, workspace_id=f"ws_{number}")
        _permission(
            log, f"inb_{number}", f"ses_{number}", f"Edit(/{rule_path(worktree)}/src/**)", "Edit"
        )
        log.decide(f"inb_{number}", "approve")
    [row] = insights(log.state)["approvals"]
    # The form saving it stores: the next worktree gets its own path, not an old one.
    assert (row["rule"], row["approved"], row["saved"]) == ("Edit({folder}/src/**)", 2, False)
    assert row["folder"] == REPO
    log.add(
        ev.RULES_SAVED,
        None,
        "user",
        rule_id="rul_1",
        folder=REPO,
        harness="mock",
        rule="Edit({folder}/src/**)",
    )
    assert insights(log.state)["approvals"][0]["saved"] is True


def test_spend_names_a_run_that_never_said_its_model_as_the_agent_it_asked_for() -> None:
    log = Log()
    log.run("ses_a", model="mock-haiku-5", requested="haiku", cost=0.5)
    log.run("ses_b", model=None, requested="haiku", cost=0.25)
    [row] = insights(log.state)["spend"]
    assert (row["model"], row["runs"], row["cost_usd"]) == ("mock-haiku-5", 2, 0.75)


def test_a_rule_naming_the_real_path_of_a_worktree_recorded_through_a_link(
    tmp_path: Path,
) -> None:
    real = tmp_path / "real"
    (real / "ws_1").mkdir(parents=True)
    link = tmp_path / "link"
    link_to_folder(link, real)
    log = Log()
    worktree = str(link / "ws_1")  # how the log recorded it
    log.add(ev.WORKSPACE_CREATED, workspace_id="ws_1", repo=REPO, path=worktree, branch="b")
    log.run("ses_1", cwd=worktree, checkout=worktree, workspace_id="ws_1")
    # The agent names the real path, as a process started in a linked folder sees it.
    _permission(log, "inb_1", "ses_1", f"Edit(/{rule_path(real / 'ws_1')}/src/**)", "Edit")
    log.decide("inb_1", "approve")
    [row] = insights(log.state)["approvals"]
    assert row["rule"] == "Edit({folder}/src/**)"


def test_failures_a_provider_stopped_are_one_row_whatever_it_said() -> None:
    log = Log()
    for session_id, said in (("ses_1", "API Error: 401 one way"), ("ses_2", "401, worded again")):
        log.run(session_id, finish=False)
        failure = {"class": "signed_out", "code": "authentication_failed", "status": 401}
        log.add(ev.SESSION_FINISHED, session_id, "agent", ok=False, error=said, failure=failure)
    [row] = insights(log.state)["failures"]
    assert (row["error"], row["runs"], row["provider"]) == ("signed out", 2, True)
