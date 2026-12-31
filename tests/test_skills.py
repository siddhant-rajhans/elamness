"""Reading a skill for a trial, and the copy of it that the runs get."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from helpers import link_to_folder

from elamness import skills, system
from elamness.errors import ElamError


def skill(folder: Path, top: str = "", body: str = "Tidy the code.\n", name: str = "tidy") -> Path:
    """A skill's folder, with the given fields at the top of its SKILL.md."""
    made = folder / name
    made.mkdir(parents=True, exist_ok=True)
    text = f"---\nname: {name}\ndescription: Tidies code\n{top}---\n\n{body}"
    (made / "SKILL.md").write_text(text, encoding="utf-8")
    return made


def test_what_a_skill_says(tmp_path: Path) -> None:
    made = skill(tmp_path)
    (made / "scripts").mkdir()
    (made / "scripts" / "run.sh").write_text("#!/bin/sh\necho hi\n")
    found = skills.read(made)
    assert (found.name, found.description) == ("tidy", "Tidies code")
    assert found.files == ("SKILL.md", "scripts/run.sh")
    assert found.source == made.resolve()
    assert not found.left_out and not found.own_rules and not found.commands
    assert skills.read(made / "SKILL.md") == found


@pytest.mark.parametrize(
    ("top", "name", "description"),
    [
        ('name: "neat"\ndescription: \'Says "hi"\'\n', "neat", 'Says "hi"'),
        ("description: >\n  Over two\n  lines\nname: neat\n", "neat", "Over two lines"),
        ("description: Tidies # as it was\n", "folder", "Tidies"),
        ("# a comment\n\nname: neat\n", "neat", "The first line."),
        ("metadata:\n  allowed-tools: Bash\nname: neat\n", "neat", "The first line."),
    ],
)
def test_ways_to_write_the_fields(tmp_path: Path, top: str, name: str, description: str) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "SKILL.md").write_text(f"---\n{top}---\n\nThe first line.\n")
    found = skills.read(folder)
    assert (found.name, found.description) == (name, description)
    assert found.text == (folder / "SKILL.md").read_text()


def test_without_fields_the_folder_names_it(tmp_path: Path) -> None:
    folder = tmp_path / "plain"
    folder.mkdir()
    (folder / "SKILL.md").write_text("\n# Do it well\n")
    assert skills.read(folder).name == "plain"
    assert skills.read(folder).description == "# Do it well"


@pytest.mark.parametrize(
    ("top", "rules"),
    [
        ("allowed-tools: Read Grep\n", ("Read", "Grep")),
        ("allowed-tools: Bash(git add *), Read\n", ("Bash(git add *)", "Read")),
        ("allowed-tools:\n  - Bash(npm test)\n  - 'Edit'\n", ("Bash(npm test)", "Edit")),
        ("allowed-tools:\n- Read\n- Write\n", ("Read", "Write")),
        ("allowed-tools: [Read, Bash(ls *)]\n", ("Read", "Bash(ls *)")),
        ('"allowed-tools" : Read\n', ("Read",)),
        ("allowedTools: Read\n", ("Read",)),
        ("allowed_tools: Read\n", ("Read",)),
    ],
)
def test_the_copy_goes_without_what_lets_an_agent_do_more(
    tmp_path: Path, top: str, rules: tuple[str, ...]
) -> None:
    found = skills.read(skill(tmp_path, top=top + "license: MIT\n"))
    assert found.left_out == ("allowed-tools",)
    assert found.own_rules == rules
    placed = skills.place(found, tmp_path / "beside" / ".claude" / "skills")
    text = (placed / "SKILL.md").read_text()
    assert (
        text == "---\nname: tidy\ndescription: Tidies code\nlicense: MIT\n---\n\nTidy the code.\n"
    )


def test_hooks_are_left_out_too(tmp_path: Path) -> None:
    hooks = "hooks:\n  PreToolUse:\n    - matcher: Bash\n      hooks:\n        - command: ./x.sh\n"
    found = skills.read(skill(tmp_path, top=hooks))
    assert found.left_out == ("hooks",) and "x.sh" not in found.text
    flow = skills.read(skill(tmp_path, top='hooks: {"Stop": [{"command": "x.sh"}]}\n'))
    assert flow.left_out == ("hooks",) and "x.sh" not in flow.text


@pytest.mark.parametrize(
    "top",
    [
        "{allowed-tools: Read}\n",
        "? allowed-tools\n: Read\n",
        "<<: *defaults\n",
        '"allowed\\u002dtools": Read\n',
        "hooks: {Stop: [\n{command: x}\n]}\n",
        "allowed-tools: [Read,\n",
        "a line that is no field\n",
    ],
)
def test_fields_it_cannot_follow_are_refused(tmp_path: Path, top: str) -> None:
    with pytest.raises(ElamError, match="in a way Elamness does not read"):
        skills.read(skill(tmp_path, top=top))


def test_a_skill_only_a_person_starts(tmp_path: Path) -> None:
    for word in ("true", "True", '"true"', "true # by hand"):
        with pytest.raises(ElamError, match="only a person can start this skill"):
            skills.read(skill(tmp_path, top=f"disable-model-invocation: {word}\n"))
    assert skills.read(skill(tmp_path, top="disable-model-invocation: false\n"))


def test_what_is_no_skill(tmp_path: Path) -> None:
    with pytest.raises(ElamError, match="there is no folder"):
        skills.read(tmp_path / "nothing")
    skill(tmp_path)
    with pytest.raises(ElamError, match=r"no SKILL.md; there are skills in it: tidy"):
        skills.read(tmp_path)
    (tmp_path / "tidy" / "SKILL.md").write_text("---\nname: ../../etc\n---\n")
    with pytest.raises(ElamError, match="not a name for a skill"):
        skills.read(tmp_path / "tidy")
    (tmp_path / "tidy" / "SKILL.md").write_text("---\nname: tidy\n\nno end\n")
    with pytest.raises(ElamError, match="have no end"):
        skills.read(tmp_path / "tidy")
    (tmp_path / "tidy" / "SKILL.md").write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ElamError, match="not text in UTF-8"):
        skills.read(tmp_path / "tidy")


def test_too_much_for_a_skill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    made = skill(tmp_path)
    monkeypatch.setattr(skills, "MAX_FILES", 5)
    for number in range(6):
        (made / f"{number}.txt").write_text("x")
    with pytest.raises(ElamError, match="holds more than a skill does"):
        skills.read(made)


def test_links_and_packages_stay_behind_and_are_named(tmp_path: Path) -> None:
    made = skill(tmp_path)
    for folder in (".git", "__pycache__", "node_modules/left-pad"):
        (made / folder).mkdir(parents=True)
        (made / folder / "x").write_text("x")
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "key").write_text("a key")
    link_to_folder(made / "elsewhere", secret)
    found = skills.read(made)
    assert found.files == ("SKILL.md",)
    assert found.left_out == ("the link elsewhere", "the packages in node_modules")
    placed = skills.place(found, tmp_path / "copy")
    assert sorted(path.name for path in placed.rglob("*")) == ["SKILL.md"]


@pytest.mark.parametrize("ends", [b"\n", b"\r\n"])
def test_the_copy_is_the_skill(tmp_path: Path, ends: bytes) -> None:
    made = skill(tmp_path)
    written = (made / "SKILL.md").read_bytes().replace(b"\r\n", b"\n").replace(b"\n", ends)
    (made / "SKILL.md").write_bytes(written)
    (made / "scripts").mkdir()
    (made / "scripts" / "run.sh").write_bytes(b"#!/bin/sh\necho hi\n")
    (made / "logo.bin").write_bytes(bytes(range(256)))
    os.chmod(made / "scripts" / "run.sh", 0o755)
    found = skills.read(made)
    placed = skills.place(found, tmp_path / "copy")
    assert placed == tmp_path / "copy" / "tidy"
    assert (placed / "SKILL.md").read_bytes() == written
    assert (found.name, found.description) == ("tidy", "Tidies code")
    assert (placed / "logo.bin").read_bytes() == bytes(range(256))
    if not system.WINDOWS:
        assert (placed / "scripts" / "run.sh").stat().st_mode & stat.S_IXUSR
    # The same files are the same skill, and one byte more makes it another.
    assert skills.digest_of(placed) == found.digest
    (placed / "logo.bin").write_bytes(b"other")
    assert skills.digest_of(placed) != found.digest
    assert skills.digest_of(tmp_path / "nothing") != found.digest


def test_an_installed_skill_is_found_by_its_name(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "a-folder").mkdir(parents=True)
    (home / "a-folder" / "SKILL.md").write_text("---\nname: tidy\n---\n")
    (home / "broken").mkdir()
    (home / "broken" / "SKILL.md").write_text("---\n{x\n---\n")
    assert skills.installed("tidy", [tmp_path / "nothing", home]) == home / "a-folder"
    assert skills.installed("broken", [home]) == home / "broken"
    assert skills.installed("other", [home]) is None


def test_the_skills_an_agent_may_open_by_itself_are_listed(tmp_path: Path) -> None:
    near, far = tmp_path / "near", tmp_path / "far"
    skill(near)
    skill(far, name="plain")
    skill(far, "disable-model-invocation: true\n", name="by-hand")
    skill(far, body="x" * (skills.MAX_TEXT + 1), name="too-long")
    again = skill(far)  # the agent takes the nearer one of two with one name
    (again / "SKILL.md").write_text("---\nname: tidy\ndescription: Another\n---\n")
    (far / "broken").mkdir()
    (far / "broken" / "SKILL.md").write_text("---\n{x\n---\n")
    folders = [tmp_path / "nothing", near, far]
    assert list(skills.listed(folders)) == [("tidy", "Tidies code"), ("plain", "Tidies code")]
    assert skills.installed("tidy", folders) == near / "tidy"


def test_commands_the_skill_runs_when_it_is_opened(tmp_path: Path) -> None:
    body = "Now:\n!`git diff HEAD`\n\n```!\nnpm test\nnpm run lint\n```\nand not `this` or!`that`\n"
    found = skills.read(skill(tmp_path, body=body))
    assert found.commands == ("git diff HEAD", "npm test npm run lint")


@pytest.mark.parametrize(
    ("call", "opened"),
    [
        ({"name": "Skill", "input": {"skill": "tidy"}}, True),
        ({"name": "Skill", "input": {"skill": "/tidy"}}, True),
        ({"name": "Skill", "input": {"skill": "beside:tidy"}}, True),
        ({"name": "Skill", "input": {"skill": "tidy-up"}}, False),
        ({"name": "Read", "input": {"file_path": "/x/.claude/skills/tidy/SKILL.md"}}, True),
        ({"name": "command", "input": {"command": "cat .agents/skills/tidy/SKILL.md"}}, True),
        ({"name": "command", "input": {"command": r"type C:\x\Skills\tidy\skill.md"}}, True),
        ({"name": "Bash", "input": {"command": "ls .agents/skills"}}, False),
        ({"name": "Read", "input": None}, False),
        ({}, False),
    ],
)
def test_whether_a_call_opens_it(call: dict, opened: bool) -> None:
    assert skills.opens("tidy", call) is opened
