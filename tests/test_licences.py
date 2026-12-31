"""What the desktop apps carry from other people, and the licences that go along with it."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "desktop" / "src-tauri"
LIST = (APP / "THIRD-PARTY.txt").read_text("utf-8")


@pytest.fixture(scope="module")
def tool() -> Iterator[ModuleType]:
    tools = str(ROOT / "tools")
    sys.path.insert(0, tools)
    import gather_licences

    yield gather_licences
    sys.path.remove(tools)


def test_the_list_is_of_the_packages_that_are_built_in(tool: ModuleType) -> None:
    """When this fails, a package changed: run tools/gather_licences.py."""
    assert LIST.splitlines()[-1] == tool.state()


def test_every_package_on_the_list_has_a_text_that_is_there() -> None:
    parts, texts = LIST.split("5. The texts\n")
    there = {int(number) for number in re.findall(r"^\[(\d+)\] for ", texts, re.MULTILINE)}
    lines = [line for line in parts.splitlines() if line.startswith("  ")]
    named = [re.search(r"  \[([\d, ]+)\](?:  \w.* only)?$", line) for line in lines]
    assert len(lines) > 300 and all(named)
    assert {int(n) for one in named if one for n in one[1].split(", ")} <= there


@pytest.mark.parametrize(
    ("terms", "enough"),
    [
        ("MIT", [{"MIT"}]),
        ("MIT/Apache-2.0", [{"MIT"}, {"Apache-2.0"}]),
        (
            "(MIT OR Apache-2.0) AND Unicode-3.0",
            [{"MIT", "Unicode-3.0"}, {"Apache-2.0", "Unicode-3.0"}],
        ),
        ("Apache-2.0 WITH LLVM-exception OR MIT", [{"Apache-2.0 WITH LLVM-exception"}, {"MIT"}]),
        ("BSD-3-Clause AND MIT OR ISC", [{"BSD-3-Clause", "MIT"}, {"ISC"}]),
    ],
)
def test_what_is_enough_for_a_packages_terms(
    tool: ModuleType, terms: str, enough: list[set[str]]
) -> None:
    assert [set(way) for way in tool.ways(terms)] == enough


def test_every_app_carries_the_list_and_elamness_own_licence() -> None:
    """For the installer with a Python too: its own list of files is added to this one."""
    bundle = json.loads((APP / "tauri.conf.json").read_text("utf-8"))["bundle"]
    brought = {name: (APP / source).resolve() for source, name in bundle["resources"].items()}
    assert brought == {
        "THIRD-PARTY.txt": APP / "THIRD-PARTY.txt",
        "LICENSE.txt": ROOT / "LICENSE",
        "NOTICE.txt": ROOT / "NOTICE",
    }
    more = json.loads((APP / "with-runtime.json").read_text("utf-8"))["bundle"]["resources"]
    assert not set(more.values()) & set(brought)


def test_elamness_own_licence_is_named_alike_and_shown_before_installing() -> None:
    name = (ROOT / "LICENSE").read_text("utf-8").splitlines()[0].removeprefix("# ")
    assert name == "Elamness License 1.0"
    said_in = ("README.md", "NOTICE", "CONTRIBUTING.md", "desktop/src-tauri/THIRD-PARTY.txt")
    for file in (*said_in, "desktop/src-tauri/src/main.rs"):
        assert name in (ROOT / file).read_text("utf-8"), file
    assert "LicenseRef-Elamness-1.0" in (ROOT / "pyproject.toml").read_text("utf-8")
    shown = json.loads((APP / "with-runtime.json").read_text("utf-8"))["bundle"]["licenseFile"]
    assert (APP / shown).resolve() == ROOT / "LICENSE"


def test_the_credit_the_licence_asks_to_keep_is_there() -> None:
    credit = "Elamness by Siddhant Rajhans"
    assert credit in (ROOT / "LICENSE").read_text("utf-8")
    assert credit in (ROOT / "NOTICE").read_text("utf-8")
    page = (ROOT / "src" / "elamness" / "web" / "app.js").read_text("utf-8")
    assert "by Siddhant Rajhans" in page
