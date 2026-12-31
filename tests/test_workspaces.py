"""Workspaces: a git worktree per task, through the API and the `elam` command."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from helpers import git, wait_until

from elamness import cli
from elamness import events as ev
from elamness.cli import CliError

SLEEPER = "working\n!sleep 120\nnever reached"


def _add(running: Running, repo: Path, **extra: Any) -> dict[str, Any]:
    body = {"repo": str(repo), **extra}
    return running.client.request("POST", "/v1/workspaces", body=body)["workspace"]


def _run(running: Running, workspace_id: str, prompt: str) -> dict[str, Any]:
    body = {"harness": "mock", "prompt": prompt, "workspace_id": workspace_id}
    session_id = running.client.request("POST", "/v1/sessions", body=body)["session"]["id"]

    def done() -> bool:
        status = running.client.request("GET", f"/v1/sessions/{session_id}")["session"]["status"]
        return status not in ("starting", "running")

    wait_until(done)
    return running.client.request("GET", f"/v1/sessions/{session_id}")["session"]


def test_a_workspace_is_a_worktree_on_its_own_branch(daemon: Running, repo: Path) -> None:
    workspace = _add(daemon, repo, name="fix-login")
    path = Path(workspace["path"])

    assert workspace["branch"] == "elam/fix-login"
    assert workspace["repo"] == str(repo)
    assert workspace["base"] == git(repo, "rev-parse", "HEAD").strip()
    assert path.parent == daemon.home / "workspaces"
    assert (path / "README.md").read_text() == "hello\n"
    assert git(path, "branch", "--show-current").strip() == "elam/fix-login"
    assert "elam/fix-login" in git(repo, "branch", "--list")
    assert git(repo, "branch", "--show-current").strip() == "main", "the source stays put"

    listed = daemon.client.request("GET", "/v1/workspaces")["workspaces"]
    assert [w["id"] for w in listed] == [workspace["id"]]


def test_an_agent_in_a_workspace_leaves_the_source_checkout_alone(
    daemon: Running, repo: Path
) -> None:
    workspace = _add(daemon, repo, name="notes")
    session = _run(daemon, workspace["id"], "!write notes.txt drafted here\ndone")

    assert session["workspace_id"] == workspace["id"]
    assert session["cwd"] == workspace["path"]
    assert session["changed_paths"] == ["notes.txt"]
    assert (Path(workspace["path"]) / "notes.txt").exists()
    assert not (repo / "notes.txt").exists()
    assert git(repo, "status", "--porcelain") == ""


def test_two_workspaces_from_one_repository_do_not_collide(daemon: Running, repo: Path) -> None:
    first = _add(daemon, repo, name="one")
    second = _add(daemon, repo, name="two")
    _run(daemon, first["id"], "!write shared.txt from one")
    _run(daemon, second["id"], "!write shared.txt from two")

    assert (Path(first["path"]) / "shared.txt").read_text() == "from one\n"
    assert (Path(second["path"]) / "shared.txt").read_text() == "from two\n"


def test_a_workspace_can_start_from_an_older_commit(daemon: Running, repo: Path) -> None:
    first = git(repo, "rev-parse", "HEAD").strip()
    (repo / "later.txt").write_text("later\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "second")

    workspace = _add(daemon, repo, name="old", base=first)
    assert workspace["base"] == first
    assert not (Path(workspace["path"]) / "later.txt").exists()


def test_removing_a_workspace_keeps_its_branch(daemon: Running, repo: Path) -> None:
    workspace = _add(daemon, repo, name="short-lived")
    path = Path(workspace["path"])
    _run(daemon, workspace["id"], "!write wip.txt not committed")

    with pytest.raises(CliError, match="changes that are not committed"):
        daemon.client.request("DELETE", f"/v1/workspaces/{workspace['id']}")
    assert path.exists()

    removed = daemon.client.request(
        "DELETE", f"/v1/workspaces/{workspace['id']}", params={"force": "1"}
    )["workspace"]
    assert removed["status"] == "removed"
    assert not path.exists()
    assert "elam/short-lived" in git(repo, "branch", "--list")
    assert daemon.client.request("GET", "/v1/workspaces")["workspaces"] == []
    everything = daemon.client.request("GET", "/v1/workspaces", params={"status": "all"})
    assert [w["status"] for w in everything["workspaces"]] == ["removed"]

    with pytest.raises(CliError, match="no such workspace"):
        daemon.client.request("DELETE", f"/v1/workspaces/{workspace['id']}")
    with pytest.raises(CliError, match="no such workspace"):
        body = {"harness": "mock", "prompt": "hi", "workspace_id": workspace["id"]}
        daemon.client.request("POST", "/v1/sessions", body=body)


def _remove(running: Running, workspace_id: str, **params: str) -> dict[str, Any]:
    route = f"/v1/workspaces/{workspace_id}"
    return running.client.request("DELETE", route, params=params)["workspace"]


def test_forcing_a_removal_keeps_the_work_no_branch_holds(
    start_daemon: Callable[..., Running], repo: Path
) -> None:
    daemon = start_daemon()
    workspace = _add(daemon, repo, name="kept")
    path = Path(workspace["path"])
    (path / "README.md").write_text("changed\n")
    (path / "new.txt").write_text("only here\n")
    before = git(repo, "rev-parse", "HEAD", "main", "elam/kept"), git(repo, "status", "--short")

    kept = _remove(daemon, workspace["id"], force="1")["kept"]
    assert not path.exists()
    assert kept == f"refs/elamness/kept/{workspace['id']}"
    assert git(repo, "show", f"{kept}:README.md") == "changed\n"
    assert git(repo, "show", f"{kept}:new.txt") == "only here\n"
    assert git(repo, "rev-parse", f"{kept}^").strip() == workspace["base"]
    after = git(repo, "rev-parse", "HEAD", "main", "elam/kept"), git(repo, "status", "--short")
    assert after == before, "the person's own branches and folder are left alone"
    daemon.stop()
    assert start_daemon().core.state.workspaces[workspace["id"]].kept == kept


def test_a_workspace_with_nothing_to_lose_leaves_no_ref(daemon: Running, repo: Path) -> None:
    clean = _add(daemon, repo, name="clean")
    assert _remove(daemon, clean["id"], force="1")["kept"] is None

    committed = _add(daemon, repo, name="committed")
    path = Path(committed["path"])
    (path / "done.txt").write_text("done\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "done")
    assert _remove(daemon, committed["id"])["kept"] is None
    assert git(repo, "for-each-ref", "refs/elamness") == ""


def test_a_commit_on_no_branch_is_kept_without_force_too(daemon: Running, repo: Path) -> None:
    workspace = _add(daemon, repo, name="detached")
    path = Path(workspace["path"])
    git(path, "checkout", "-q", "--detach")
    (path / "lost.txt").write_text("lost\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "on no branch")
    commit = git(path, "rev-parse", "HEAD").strip()

    kept = _remove(daemon, workspace["id"])["kept"]
    assert git(repo, "rev-parse", kept).strip() == commit


def test_a_folder_that_cannot_be_copied_is_not_removed(daemon: Running, repo: Path) -> None:
    workspace = _add(daemon, repo, name="nested")
    inner = Path(workspace["path"]) / "vendor"
    inner.mkdir()
    git(inner, "init", "-q")
    (inner / "a.txt").write_text("a\n")
    git(inner, "add", "-A")
    git(inner, "commit", "-q", "-m", "a")

    with pytest.raises(CliError, match="vendor in .* is a git repository of its own"):
        _remove(daemon, workspace["id"], force="1")
    assert (inner / "a.txt").exists()
    assert daemon.core.state.workspaces[workspace["id"]].status == "active"


def test_edits_in_a_submodule_are_not_deleted_silently(daemon: Running, repo: Path) -> None:
    library = repo.parent / "library"
    library.mkdir()
    git(library, "init", "-q")
    (library / "a.txt").write_text("a\n")
    git(library, "add", "-A")
    git(library, "commit", "-q", "-m", "a")
    add = ("submodule", "add", "-q", str(library), "vendor")
    git(repo, "-c", "protocol.file.allow=always", *add)
    git(repo, "commit", "-q", "-m", "with a submodule")
    workspace = _add(daemon, repo, name="sub")
    path = Path(workspace["path"])
    git(path, "-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init")
    (path / "vendor" / "a.txt").write_text("edited here only\n")

    with pytest.raises(CliError, match="vendor in .* is a git repository of its own"):
        _remove(daemon, workspace["id"], force="1")
    assert (path / "vendor" / "a.txt").read_text() == "edited here only\n"

    # With nothing changed in it, the submodule has nothing to lose.
    (path / "vendor" / "a.txt").write_text("a\n")
    assert _remove(daemon, workspace["id"], force="1")["kept"] is None
    assert not path.exists()


def test_a_workspace_in_use_cannot_be_removed(daemon: Running, repo: Path) -> None:
    workspace = _add(daemon, repo, name="busy")
    body = {"harness": "mock", "prompt": SLEEPER, "workspace_id": workspace["id"]}
    session_id = daemon.client.request("POST", "/v1/sessions", body=body)["session"]["id"]
    wait_until(lambda: daemon.core.state.sessions[session_id].status == "running")

    with pytest.raises(CliError, match="still running in that workspace"):
        daemon.client.request("DELETE", f"/v1/workspaces/{workspace['id']}", params={"force": "1"})
    daemon.client.request("POST", f"/v1/sessions/{session_id}/cancel")


def test_a_workspace_deleted_by_hand_can_still_be_removed(daemon: Running, repo: Path) -> None:
    import shutil

    workspace = _add(daemon, repo, name="gone")
    shutil.rmtree(workspace["path"])
    daemon.client.request("DELETE", f"/v1/workspaces/{workspace['id']}")
    assert workspace["path"] not in git(repo, "worktree", "list")


def test_requests_that_are_refused(daemon: Running, repo: Path, work: Path, tmp_path: Path) -> None:
    plain = work / "plain"
    plain.mkdir()
    empty = work / "empty"
    empty.mkdir()
    git(empty, "init", "-q")
    _add(daemon, repo, name="taken")
    before = daemon.core.store.last_seq()

    cases: list[tuple[dict[str, Any], str]] = [
        ({"repo": str(tmp_path)}, "outside the allowed roots"),
        ({"repo": str(plain)}, "not inside a git repository"),
        ({"repo": str(empty)}, "is not a commit"),
        ({"repo": str(repo), "name": "Not A Slug"}, "workspace name is"),
        ({"repo": str(repo), "name": "../escape"}, "workspace name is"),
        ({"repo": str(repo), "name": "-n"}, "workspace name is"),
        ({"repo": str(repo), "base": "--upload-pack=touch /tmp/x"}, "not a git revision"),
        ({"repo": str(repo), "base": "no-such-branch"}, "is not a commit"),
        ({"repo": str(repo), "name": "taken"}, "already exists"),
    ]
    for body, message in cases:
        with pytest.raises(CliError, match=message):
            daemon.client.request("POST", "/v1/workspaces", body=body)
    assert daemon.core.store.last_seq() == before, "a refused request must not leave events"
    assert len(list((daemon.home / "workspaces").iterdir())) == 1


def test_workspaces_survive_a_restart(start_daemon: Callable[..., Running], repo: Path) -> None:
    first = start_daemon()
    workspace = _add(first, repo, name="kept")
    first.stop()

    second = start_daemon()
    [listed] = second.client.request("GET", "/v1/workspaces")["workspaces"]
    assert listed == workspace
    session = _run(second, workspace["id"], "still here")
    assert session["status"] == "finished"


def test_the_ws_commands(daemon: Running, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def elam(*argv: str, code: int = 0) -> str:
        capsys.readouterr()
        got = cli.main(["--home", str(daemon.home), *argv])
        captured = capsys.readouterr()
        assert got == code, captured.out + captured.err
        return captured.out + captured.err

    assert "no workspaces" in elam("ws", "ls")
    added = elam("ws", "add", str(repo), "--name", "docs")
    assert "docs  on elam/docs" in added

    # A workspace can be named by its name or by a prefix of its id.
    out = elam("run", "mock", "-w", "docs", "!write guide.md hello\nwrote the guide")
    assert "1 changed file" in out
    listing = elam("ws", "ls")
    assert "elam/docs" in listing and str(repo) in listing
    assert "give either --cwd or --workspace" in elam(
        "run", "mock", "-w", "docs", "-C", str(repo), "hi", code=1
    )
    assert "no workspace matches" in elam("run", "mock", "-w", "nope", "hi", code=1)

    assert "not committed" in elam("ws", "rm", "docs", code=1)
    removed = elam("ws", "rm", "docs", "--force")
    assert "the branch elam/docs is kept" in removed
    assert "not committed is kept too, on refs/elamness/kept/ws_" in removed
    assert "removed" in elam("ws", "ls", "--all")
    assert "usage: elam ws" in elam("ws", code=2)

    types = [e.type for e in daemon.core.store.read(types=[ev.WORKSPACE_CREATED])]
    assert types == [ev.WORKSPACE_CREATED]
