"""A skill on disk, read for a trial (trials.py), and the copy of it that a trial's runs get.

A skill is a folder with a SKILL.md: a name and a description, which the agent sees from the
start, and instructions it reads once it opens the skill. The two sides of a trial must differ in
that alone. So the copy goes without the fields of SKILL.md that give an agent more than words:
`allowed-tools` lets it use tools without asking, and `hooks` are commands its program runs by
itself. What was left out is said, and a person can let both sides do it.

Nothing here runs anything of the skill's or fetches anything. The front matter is read line by
line, for the few fields that matter here; one written in a way this cannot follow is refused,
since a field it could not see would reach the agent.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import system
from .errors import ElamError

SKILL_FILE = "SKILL.md"
MAX_FILES = 2_000
MAX_BYTES = 50 * 1024 * 1024
MAX_TEXT = 1024 * 1024
DESCRIPTION_SHOWN = 300
# Never a part of the skill: what git, Python and the Mac's Finder leave in a folder.
NOT_COPIED = frozenset({".git", "__pycache__", ".DS_Store"})
# Installed packages: too many files to copy for each run, so the skill goes without, and that
# is said.
PACKAGES = frozenset({"node_modules", ".venv", "venv"})

# The fields the copy goes without.
RULES_FIELD = "allowed-tools"
GRANTING = (RULES_FIELD, "hooks")
# With this one set, only a person starts the skill: an agent is not even told of it.
BY_HAND = "disable-model-invocation"

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_FIELD = re.compile(r"""(?P<quote>["']?)(?P<name>[A-Za-z][\w-]*)(?P=quote)\s*:(?=\s|$)""")
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])")
# What Claude Code runs when the skill is opened, putting the output in its place.
_COMMAND = re.compile(r"(?:^|(?<=\s))!`([^`\n]+)`|^```!\n(.*?)^```", re.MULTILINE | re.DOTALL)


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    source: Path
    # Of all its files as they are on disk, SKILL.md with every field: the same digest is the
    # same skill.
    digest: str
    files: tuple[str, ...]
    text: str  # SKILL.md as the copy has it
    newline: str  # how its lines end on disk, so that the copy is the same file
    left_out: tuple[str, ...]  # what the copy goes without, in words
    own_rules: tuple[str, ...]  # what `allowed-tools` would have allowed
    commands: tuple[str, ...]  # what opening it runs

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "source": str(self.source),
            "digest": self.digest,
            "files": len(self.files),
            "left_out": list(self.left_out),
            "own_rules": list(self.own_rules),
            "commands": list(self.commands),
        }


def read(given: Path | str) -> Skill:
    """The skill in a folder, or the one whose SKILL.md is given."""
    folder = Path(given).expanduser()
    if folder.name == SKILL_FILE and folder.is_file():
        folder = folder.parent
    folder = folder.resolve()
    if not folder.is_dir():
        raise ElamError(f"there is no folder {folder}")
    if not (folder / SKILL_FILE).is_file():
        below = sorted(path.parent.name for path in folder.glob(f"*/{SKILL_FILE}"))
        hint = f"; there are skills in it: {', '.join(below[:8])}" if below else ""
        raise ElamError(f"{folder} is not a skill: it has no {SKILL_FILE}{hint}")
    files, left = _files(folder)
    try:
        if (folder / SKILL_FILE).stat().st_size > MAX_TEXT:
            raise ElamError(f"{folder / SKILL_FILE} is larger than 1 MB")
        text = (folder / SKILL_FILE).read_bytes().decode("utf-8")
        digest = _digest(folder, files)
    except UnicodeDecodeError:
        raise ElamError(f"{folder / SKILL_FILE} is not text in UTF-8") from None
    except OSError as exc:
        raise ElamError(f"the skill cannot be read: {exc}") from None
    newline = "\r\n" if "\r\n" in text else "\n"
    text = text.replace("\r\n", "\n")
    fields, body = _fields(text)
    if _by_hand(fields):
        raise ElamError(
            f"only a person can start this skill ({BY_HAND} is set in its {SKILL_FILE}), so an "
            "agent never opens it and there is nothing to try"
        )
    name = _said(fields, "name") or folder.name
    if not _NAME.fullmatch(name):
        raise ElamError(
            f"{name!r} is not a name for a skill: letters, digits and dashes, 64 at most"
        )
    dropped = [name for name in GRANTING if any(_plain(key) == name for key, _ in fields)]
    return Skill(
        name=name,
        description=_described(fields, body),
        source=folder,
        digest=digest,
        files=tuple(files),
        text=_without(fields, body) if dropped else text,
        newline=newline,
        left_out=(*dropped, *left),
        own_rules=_rules(fields),
        commands=tuple(
            " ".join((one or block).split())
            for one, block in _COMMAND.findall(body)
            if one or block
        ),
    )


def place(skill: Skill, folder: Path) -> Path:
    """Write the trial's copy of the skill into `folder`, under its name. Returns where."""
    made = folder / skill.name
    for name in skill.files:
        target = made / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if name == SKILL_FILE:
            target.write_text(skill.text, encoding="utf-8", newline=skill.newline)
        else:
            shutil.copy(skill.source / name, target)  # with its mode, for a script
    return made


def installed(name: str, folders: Iterable[Path]) -> Path | None:
    """The skill of this name in one of the folders where an agent looks for skills. It goes by
    the name its SKILL.md gives, or else by its folder's."""
    for folder in folders:
        for found in sorted(folder.glob(f"*/{SKILL_FILE}")):
            try:
                fields, _ = _fields(found.read_text(encoding="utf-8", errors="replace"))
                named = _said(fields, "name")
            except (OSError, ElamError):
                named = ""
            if name in (named, found.parent.name):
                return found.parent
    return None


def listed(folders: Iterable[Path]) -> Iterator[tuple[str, str]]:
    """The name and description of each skill in the folders where an agent looks for skills,
    of those it may open by itself. One that cannot be read is left out, and where two have one
    name, the first is the one `installed` finds."""
    seen: set[str] = set()
    for folder in folders:
        for found in sorted(folder.glob(f"*/{SKILL_FILE}")):
            try:
                if found.stat().st_size > MAX_TEXT:
                    continue
                fields, body = _fields(found.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ElamError):
                continue
            name = _said(fields, "name") or found.parent.name
            if name not in seen and _NAME.fullmatch(name) and not _by_hand(fields):
                seen.add(name)
                yield name, _described(fields, body)


def digest_of(folder: Path) -> str | None:
    """The digest of a skill that is installed somewhere, or None when it cannot be read."""
    try:
        return _digest(folder, _files(folder)[0])
    except (OSError, ElamError):
        return None


def opens(name: str, call: Mapping[str, Any]) -> bool:
    """Whether a tool call opens the skill: with the agent's own tool for it, or by reading its
    SKILL.md, which is all that an agent without such a tool does."""
    said = call.get("input")
    if call.get("name") == "Skill" and isinstance(said, Mapping):
        asked = str(said.get("skill") or said.get("command") or "")
        # One from a folder that was added may carry that folder's name in front.
        return asked.lstrip("/").rsplit(":", 1)[-1] == name
    wanted = f"{name}/{SKILL_FILE}".lower()
    return any(wanted in text.replace("\\", "/").lower() for text in _strings(said))


# ---------------------------------------------------------------- its files


def _files(folder: Path) -> tuple[list[str], list[str]]:
    """The files of a skill by their paths in it, and what is there and not copied: links, which
    could lead out of it, and installed packages."""
    found: list[str] = []
    left: list[str] = []
    size = 0
    for here, below, names in os.walk(folder):
        for name in sorted([*below, *names]):
            path = Path(here, name)
            inside = path.relative_to(folder).as_posix()
            if name in NOT_COPIED:
                continue
            if system.is_link(path):
                left.append(f"the link {inside}")
            elif name in PACKAGES and path.is_dir():
                left.append(f"the packages in {inside}")
            elif path.is_file():
                found.append(inside)
                size += path.stat().st_size
            if len(found) > MAX_FILES or size > MAX_BYTES:
                raise ElamError(f"{folder} holds more than a skill does: is it the right folder?")
        below[:] = sorted(
            name
            for name in below
            if name not in NOT_COPIED | PACKAGES and not system.is_link(Path(here, name))
        )
    return sorted(found), sorted(left)


def _digest(folder: Path, files: list[str]) -> str:
    found = hashlib.sha256()
    for name in files:
        content = (folder / name).read_bytes()
        found.update(f"{name}\0{len(content)}\0".encode("utf-8", "surrogateescape"))
        found.update(content)
    return found.hexdigest()


# --------------------------------------------------------- its front matter

Fields = list[tuple[str, list[str]]]


def _fields(text: str) -> tuple[Fields, str]:
    """The fields at the top of SKILL.md, each with its lines, and the text below them. Like
    Claude Code, this takes them for fields only when the first line is the marker."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].lstrip("\ufeff").rstrip() != "---":
        return [], text
    end = next((i for i, line in enumerate(lines[1:], 1) if line.rstrip() == "---"), None)
    if end is None:
        raise ElamError(f"the fields at the top of its {SKILL_FILE} have no end: a line with ---")
    fields: Fields = []
    for line in lines[1:end]:
        match = _FIELD.match(line)
        if match:
            fields.append((match["name"], [line]))
        elif not line.strip() or line[0] in "#-" or (line[0].isspace() and fields):
            # A comment, an item of the list above it, or a line that goes on with its field.
            if fields:
                fields[-1][1].append(line)
        else:
            raise _unread(line)
    for name, block in fields:
        joined = "".join(block)
        if _plain(name) in GRANTING and joined.count("{") + joined.count("[") != joined.count(
            "}"
        ) + joined.count("]"):
            raise _unread(block[0])
    return fields, "".join(lines[end + 1 :])


def _unread(line: str) -> ElamError:
    return ElamError(
        f"the top of its {SKILL_FILE} is written in a way Elamness does not read, at the line: "
        f"{line.strip()[:80]}"
    )


def _plain(name: str) -> str:
    """A field's name with dashes, however it was written."""
    return _CAMEL.sub("-", name).replace("_", "-").lower()


def _said(fields: Fields, name: str) -> str:
    """What a field says, as one line of text: enough to show it, not a reading of all YAML."""
    for key, block in fields:
        if _plain(key) == name:
            first = _FIELD.sub("", block[0], count=1).strip()
            rest = [line.strip() for line in block[1:] if not line.lstrip().startswith("#")]
            if first[:1] in ("|", ">"):
                first = ""
            words = " ".join(" ".join([first, *rest]).split())
            if len(words) > 1 and words[0] == words[-1] and words[0] in "\"'":
                return words[1:-1]
            return words if words[:1] in ("'", '"') else words.partition(" #")[0]
    return ""


def _by_hand(fields: Fields) -> bool:
    return _said(fields, BY_HAND).lower() in ("true", "yes", "on")


def _described(fields: Fields, body: str) -> str:
    """What it says it is for, or else its first line."""
    said = _said(fields, "description") or next(
        (line.strip() for line in body.splitlines() if line.strip()), ""
    )
    return said if len(said) <= DESCRIPTION_SHOWN else said[: DESCRIPTION_SHOWN - 3] + "..."


def _without(fields: Fields, body: str) -> str:
    kept = [line for name, block in fields if _plain(name) not in GRANTING for line in block]
    return "".join(["---\n", *kept, "---\n", body])


def _rules(fields: Fields) -> tuple[str, ...]:
    """What `allowed-tools` lists: words apart by spaces or commas, or a YAML list. A space or
    comma inside a rule's parentheses is a part of it."""
    said = _said(fields, RULES_FIELD).strip("[]")
    found: list[str] = []
    word, depth = "", 0
    for char in said + " ":
        if depth == 0 and (char.isspace() or char == ","):
            word = word.strip("\"'")
            if word and word != "-":
                found.append(word)
            word = ""
            continue
        depth += (char == "(") - (char == ")" and depth > 0)
        word += char
    return tuple(dict.fromkeys(found))


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _strings(item)
