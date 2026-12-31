"""docs/quickstart.md, followed as it is written.

Every step that the mock agent can do is run with the page's own command, and what `elam`
prints is compared with what the page shows. Ids, commits, times and folders are different
on every run; nothing else may be.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import Running
from helpers import git

from elamness import cli, system

PAGE = Path(__file__).parents[1] / "docs" / "quickstart.md"
ID = re.compile(r"\b(?:ses|inb|ws|tsk|lnd|rul)_[0-9a-f]+")

pytestmark = pytest.mark.skipif(system.WINDOWS, reason="the page's commands are for a POSIX shell")


class Tour:
    """The page's commands, given one after the other to one daemon."""

    def __init__(self, running: Running, work: Path, demo: Path, capsys) -> None:
        self._home, self._work, self._capsys = running.home, work, capsys
        self.demo = demo  # what the page calls ~/code/demo
        self._real: dict[str, str] = {}  # an id on the page: the one it stands for here

    def run(self, command: str, code: int = 0) -> str:
        """Run one command as the page writes it, with this run's folders and ids in it."""
        command = command.replace("~/code/demo", str(self.demo)).replace("~/code", str(self._work))
        name, *argv = shlex.split(ID.sub(lambda found: self._id(found[0]), command), comments=True)
        if name == "git":
            return git(self.demo, *argv)
        assert name == "elam"
        self._capsys.readouterr()
        got = cli.main(["--home", str(self._home), *argv])
        out = "".join(self._capsys.readouterr())
        assert got == code, f"exit {got}, not {code}, from {command}\n{out}"
        return out

    def item(self, command: str) -> str:
        """Run a command that is not on the page, and return the inbox item it ends with."""
        item = ID.findall(self.run(command))[-1]
        self._real[item] = item
        return item

    def shows(self, shown: str, out: str) -> None:
        """Compare output with the page's, where a line of three dots is a cut."""
        lines = out.splitlines()
        parts = [part.splitlines() for part in re.split(r"(?m)^\.\.\.$\n?", shown)]
        assert len(parts) <= 2, "one cut in a block"
        whole = len(parts) == 1
        pieces = [lines] if whole else [lines[: len(parts[0])], lines[-len(parts[1]) or None :]]
        if not whole and not parts[1]:
            pieces[1] = []  # the page stops before the end
        for part, piece in zip(parts, pieces, strict=True):
            assert self._plain(piece) == self._plain(part)
            on_page, here = ID.findall("\n".join(part)), ID.findall("\n".join(piece))
            for old, new in zip(on_page, here, strict=True):
                assert self._real.setdefault(old, new) == new, f"{old} is two things on the page"

    def _id(self, start: str) -> str:
        """The id here for the start of one on the page; any unique start will do."""
        [found] = {real for shown, real in self._real.items() if shown.startswith(start)}
        return found

    def _plain(self, lines: list[str]) -> list[str]:
        """Lines without what no two runs share, and tables without their padding."""
        text = "\n".join(line.rstrip() for line in lines)
        for folder, name in (
            (self.demo, "~/code/demo"),
            (self._work, "~/code"),
            (self._home, "~/.local/state/elamness"),
        ):
            text = text.replace(str(folder), name)
        text = ID.sub(lambda found: found[0].split("_")[0], text)
        text = re.sub(r"\btask-[0-9a-f]{8}\b", "task", text)
        text = re.sub(r"\b[0-9a-f]{12}\b", "commit", text)
        text = re.sub(r"\b\d+s\b|\b\d+\.\d s\b", "time", text)
        text = re.sub(r"(?<=\S) {2,}", "  ", text)
        plain = text.splitlines()
        # Two attempts end in either order.
        ends = [at for at, line in enumerate(plain) if re.match(r"attempt \d+ +ended:", line)]
        for at, line in zip(ends, sorted(plain[at] for at in ends), strict=True):
            plain[at] = line
        return plain


def _section(number: int) -> list[tuple[str, str]]:
    """The code blocks of one numbered step: each its language and its text."""
    [text] = re.findall(rf"(?ms)^## {number}\. .*?(?=^## )", PAGE.read_text(encoding="utf-8"))
    return re.findall(r"(?ms)^```(\w+)\n(.*?)^```", text)


def _commands(block: str) -> list[str]:
    """The `elam` commands of a block; a quoted argument may run over several lines."""
    return [part for part in re.split(r"\n(?=elam |cd )", block.strip()) if part[:4] == "elam"]


def _transcript(block: str) -> list[tuple[str, str]]:
    """The commands of a block that shows them after a `$`, each with its output."""
    return re.findall(r"(?ms)^\$ ([^\n]*)\n(.*?)(?=^\$ |\Z)", block)


@pytest.fixture
def tour(
    start_daemon: Callable[..., Running],
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Tour:
    for name in ("demo", "some-project"):
        (work / name).mkdir()
        git(work / name, "init", "-q", "-b", "main")
        git(work / name, "commit", "-q", "--allow-empty", "-m", "first")
        # Landing commits as the person. This machine may have no name set, as CI has none.
        git(work / name, "config", "user.name", "Person")
        git(work / name, "config", "user.email", "person@example.invalid")
    monkeypatch.chdir(work / "demo")
    return Tour(start_daemon(), work, work / "demo", capsys)


def test_the_tour_prints_what_the_page_shows(tour: Tour) -> None:
    # A first run, a workspace, and its review: each command, then what it prints.
    for number in (4, 5, 6):
        blocks = _section(number)
        assert [kind for kind, _ in blocks] == ["bash", "text"] * (len(blocks) // 2)
        for (_, command), (_, shown) in zip(blocks[::2], blocks[1::2], strict=True):
            [command] = _commands(command)
            tour.shows(shown, tour.run(command))

    # A refused call, approved for good, and a question, answered.
    (_, refused), (_, shown), (_, choices), (_, saved), (_, asks), (_, asked), (_, answer) = (
        _section(7)
    )
    tour.shows(shown, tour.run(*_commands(refused), code=3))
    [always] = [command for command in _commands(choices) if "--always" in command]
    tour.shows(saved, tour.run(always))
    tour.shows(asked, tour.run(*_commands(asks)))
    assert "  The first one\n" in tour.run(*_commands(answer))

    # A check that never passes, several attempts at one task, and landing.
    for number in (12, 15, 16):
        [(_, block)] = _section(number)
        steps = _transcript(block)
        assert steps
        for command, shown in steps:
            # The last one asks for what has landed already, and is refused.
            tour.shows(shown, tour.run(command, code=int(shown.startswith("elam: "))))


def test_the_scorecard_on_the_page_counts_what_the_page_says(tour: Tour) -> None:
    check = "--check 'test -f done.txt' --check-unsandboxed"
    # "one mock run accepted after one send-back"
    item = tour.item("elam run mock '!write notes.txt hi'")
    item = tour.item(f"elam send-back {item} '!write notes.txt bye'")
    tour.run(f"elam accept {item}")
    # "one checked run whose check never passed"
    tour.run(f"elam run mock {check} --check-send-backs 1 hello")
    # "and one that passed its first check and was accepted"
    item = tour.item(f"elam run mock {check} '!write done.txt yes'")
    tour.run(f"elam accept {item}")

    [(_, block)] = _section(14)
    [(command, shown)] = _transcript(block)
    tour.shows(shown, tour.run(command))


def test_the_page_names_every_line_of_the_status(tour: Tour) -> None:
    [(_, command), (_, shown)] = _section(3)

    def labels(text: str) -> set[str]:
        return {line[:11].strip() for line in text.split("\n\n")[0].splitlines()}

    assert labels(tour.run(command)) <= labels(shown)
