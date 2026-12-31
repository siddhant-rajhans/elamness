"""Directory names for the project picker, within the daemon's allowed roots."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import system
from ..core import Core
from ..errors import ElamError

PAGE_SIZE = 100


def _identity(path: Path) -> tuple[int, int]:
    st = path.stat()
    return st.st_dev, st.st_ino


def folder_page(core: Core, raw: str | None) -> dict[str, Any]:
    home = Path.home().resolve()
    state_dir = core.paths.home.resolve()
    managed = core.paths.workspaces.resolve()
    workspace_paths = {
        Path(ws.path): ws.name or Path(ws.path).name
        for ws in tuple(core.state.workspaces.values())
        if ws.status == "active" and Path(ws.path).parent == managed
    }
    roots = [root for root in core.sessions.allowed_roots if root != managed]

    def allowed(path: Path) -> bool:
        workspace = next((w for w in workspace_paths if path.is_relative_to(w)), None)
        if workspace is not None:
            return all(not part.startswith(".") for part in path.relative_to(workspace).parts)
        return (
            any(path.is_relative_to(root) for root in roots)
            and not path.is_relative_to(state_dir)
            and all(not part.startswith(".") for part in path.parts)
        )

    if raw is None:
        starts = dict.fromkeys([home, *roots, *workspace_paths])
        places = [
            {"name": workspace_paths.get(p) or _name(p, home), "path": str(p)}
            for p in starts
            if allowed(p) and p.is_dir()
        ]
        return {
            "path": None,
            "parent": None,
            "selectable": False,
            "folders": places[:PAGE_SIZE],
            "truncated": len(places) > PAGE_SIZE,
        }

    path = Path(raw)
    if not path.is_absolute() or not allowed(path) or ".." in path.parts or "\x00" in raw:
        raise ElamError("Choose a project folder from the available locations.")
    legitimate_workspace = any(path.is_relative_to(w) for w in workspace_paths)
    look = _look_by_path if system.WINDOWS else _look_by_descriptor
    try:
        protected = _identity(state_dir)
        selected, names = look(path, protected, legitimate_workspace, allowed)
        selectable = path != Path(path.anchor) and not (
            home.is_dir() and os.path.samestat(selected, home.stat())
        )
    except (ValueError, OSError):
        raise ElamError("This folder is unavailable. Choose another project folder.") from None
    folders = [
        {"name": name, "path": str(path / name)}
        for name in sorted(names[:PAGE_SIZE], key=str.casefold)
    ]
    return {
        "path": str(path),
        "selectable": selectable,
        "parent": str(path.parent) if path != path.parent and allowed(path.parent) else None,
        "folders": folders,
        "truncated": len(names) > PAGE_SIZE,
    }


def _look_by_descriptor(
    path: Path, protected: tuple[int, int], in_workspace: bool, allowed: Callable[[Path], bool]
) -> tuple[os.stat_result, list[str]]:
    """The folder's identity and the folders in it. Each component is opened without
    following a link, and scandir receives the descriptor for that directory, so replacing
    a pathname with a symlink cannot redirect the listing."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) == protected and not in_workspace:
                raise ElamError("Choose a project folder from the available locations.")
        names = []
        with os.scandir(fd) as entries:
            for entry in entries:
                if (
                    not entry.name.startswith(".")
                    and allowed(path / entry.name)
                    and entry.is_dir(follow_symlinks=False)
                    and (
                        entry.inode() != protected[1]
                        or entry.stat(follow_symlinks=False).st_dev != protected[0]
                    )
                ):
                    names.append(entry.name)
                    if len(names) > PAGE_SIZE:
                        break
        return os.fstat(fd), names
    finally:
        os.close(fd)


def _look_by_path(
    path: Path, protected: tuple[int, int], in_workspace: bool, allowed: Callable[[Path], bool]
) -> tuple[os.stat_result, list[str]]:
    """The same on Windows, where a folder cannot be opened like that. Links and junctions
    are refused, and looked for again once the listing is read."""

    def check() -> os.stat_result:
        for each in (*reversed(path.parents), path):
            if system.is_link(each):
                raise OSError("a link")
            if _identity(each) == protected and not in_workspace:
                raise ElamError("Choose a project folder from the available locations.")
        return path.stat()

    before = check()
    names = []
    for name in os.listdir(path):
        child = path / name
        if (
            not name.startswith(".")
            and allowed(child)
            and not system.is_link(child)
            and child.is_dir()
            and _identity(child) != protected
        ):
            names.append(name)
            if len(names) > PAGE_SIZE:
                break
    if not os.path.samestat(before, check()):
        raise OSError("the folder changed")
    return before, names


def _name(path: Path, home: Path) -> str:
    if path == home:
        return "Home"
    return path.name or "Computer"
