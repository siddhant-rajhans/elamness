"""Project picker listings: only folders the person can browse."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlencode

import pytest
from conftest import Running
from helpers import call, link_to_folder, set_home

from elamness.config import Paths
from elamness.core import Core
from elamness.daemon.folders import PAGE_SIZE, folder_page
from elamness.errors import ElamError
from elamness.state import WorkspaceView


def test_folder_picker_lists_visible_directories_under_allowed_roots(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    project = root / "sample"
    project.mkdir(parents=True)
    (project / "input.txt").touch()
    (project / "data").mkdir()
    (project / ".git").mkdir()
    link_to_folder(project / "alias", tmp_path)
    state = root / "daemon-state"
    core = Core(Paths(state), allowed_roots=[root])
    try:
        assert folder_page(core, None)["folders"] == [{"name": "projects", "path": str(root)}]
        page = folder_page(core, str(root))
        assert page["parent"] is None and page["selectable"]
        assert page["folders"] == [{"name": "sample", "path": str(project)}]
        page = folder_page(core, str(project))
        assert page["parent"] == str(root)
        assert page["folders"] == [{"name": "data", "path": str(project / "data")}]
        for refused in (
            ".",
            tmp_path,
            project / ".git",
            project / "alias",
            state,
            state / "objects",
        ):
            with pytest.raises(ElamError):
                folder_page(core, str(refused))
        for n in range(PAGE_SIZE + 5):
            (project / f"folder-{n}").mkdir()
        page = folder_page(core, str(project))
        assert len(page["folders"]) == PAGE_SIZE and page["truncated"]
    finally:
        core.close()


def test_home_and_root_are_browse_only_when_permitted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "person"
    home.mkdir()
    set_home(monkeypatch, home)
    core = Core(Paths(tmp_path / "daemon"), allowed_roots=["/"])
    try:
        starts = folder_page(core, None)
        assert {"name": "Home", "path": str(home)} in starts["folders"]
        assert folder_page(core, str(home))["selectable"] is False
        assert folder_page(core, str(Path("/").resolve()))["selectable"] is False
    finally:
        core.close()


def test_folders_route_uses_the_daemon_guard_and_returns_names(
    daemon: Running, work: Path, repo: Path
) -> None:
    route = "/v1/folders?" + urlencode({"path": str(work)})
    assert call(daemon.port, "GET", route)[0] == 401
    page = daemon.client.request("GET", route)
    assert page["folders"] == [{"name": repo.name, "path": str(repo)}]


def test_registered_workspace_is_available_without_browsing_state(tmp_path: Path) -> None:
    core = Core(Paths(tmp_path / ".state"))
    try:
        managed = core.paths.workspaces
        workspace = managed / "ws_example"
        project = workspace / "src"
        project.mkdir(parents=True)
        core.state.workspaces["ws_example"] = WorkspaceView(
            id="ws_example",
            repo=str(tmp_path),
            path=str(workspace),
            branch="work",
            base="main",
            name="My project",
        )
        assert folder_page(core, None)["folders"] == [
            {"name": "My project", "path": str(workspace)}
        ]
        page = folder_page(core, str(workspace))
        assert page["selectable"] and page["parent"] is None
        assert page["folders"] == [{"name": "src", "path": str(project)}]
        with pytest.raises(ElamError):
            folder_page(core, str(managed))
        core.state.workspaces["ws_example"].status = "removed"
        with pytest.raises(ElamError):
            folder_page(core, str(workspace))
    finally:
        core.close()
