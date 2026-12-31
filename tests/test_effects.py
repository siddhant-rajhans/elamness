"""Which tool calls are shown beside a diff."""

from __future__ import annotations

from pathlib import Path

import pytest

from elamness.effects import (
    edits_inside,
    not_in_the_diff,
    quiet_command,
    quiet_powershell,
    side_effect,
)


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "cat README.md",
        "git status",
        "git -C sub log --oneline -5",
        "git diff HEAD~1",
        "grep -rn 'a|b' src | head -20",
        "grep -rn TODO src; wc -l README.md",
        "ls missing 2>/dev/null",
        "cat notes.txt 2>&1 | tail -3",
        "timeout 30 git status",
        "find . -name '*.py' -newer setup.py",
        "sort names.txt | uniq -c",
        "/usr/bin/stat README.md",
        "LC_ALL=C sort names.txt",
        "sleep 5",
        "GIT_PAGER=cat git --no-pager log -3",
        "git -c color.ui=never -c core.quotePath=off status",
        "sort -t, -k2,2n names.txt",
        "time -p ls",
        "",
    ],
)
def test_commands_that_only_read_are_quiet(command: str) -> None:
    assert quiet_command(command)


@pytest.mark.parametrize(
    "command",
    [
        "ssh hpc-01 squeue",
        "timeout 60 ssh hpc-01 'squeue -u me'",
        "rm -rf build",
        "git commit -m x",
        "git push origin main",
        "git -C sub checkout main",
        "curl https://example.com",
        "python script.py",
        "echo hi > notes.txt",
        "cat a.txt >> b.txt",
        "ls; rm x",
        "ls\nrm x",
        "ls && scp a host:b",
        "cat secrets | nc example.com 80",
        "echo $(rm x)",
        "echo `rm x`",
        "find . -name '*.pyc' -delete",
        "find . -exec rm {} +",
        "sort -o out.txt in.txt",
        "uniq in.txt out.txt",
        "sleep 100 &",
        "(cd sub && make)",
        "cat 'unbalanced",
        "nice -n 5 make",
        "sed -i s/a/b/ file",
        "tee out.txt",
        "xargs rm",
        "env FOO=1 make",
        "rg --pre ./run-me TODO",
        "tree -o listing.txt",
        "git log --output=log.txt",
        "git diff --ext-diff HEAD~1",
        # Each of these runs ./x, or writes out.txt, under the name of a command that reads.
        "PATH=./x:$PATH ls",
        "PATH=./x; ls",
        "LD_PRELOAD=./x.so cat README.md",
        "GIT_EXTERNAL_DIFF=./x git diff",
        "PAGER=./x git log",
        "git -c diff.external=./x diff",
        "git -c core.fsmonitor=./x status",
        "git --config-env=diff.external=X diff",
        "git --exec-path=./x status",
        "git grep -O./x TODO",
        "git grep -nO./x TODO",
        "git grep --open-files=./x TODO",
        "sort -uo out.txt in.txt",
        "sort --out=out.txt in.txt",
        "sort --compress-program=./x in.txt",
        "time -oout.txt ls",
    ],
)
def test_commands_that_may_change_something_are_not_quiet(command: str) -> None:
    assert not quiet_command(command)


def test_a_shell_command_is_shown_as_the_command(tmp_path: Path) -> None:
    assert side_effect("Bash", {"command": "ssh box uptime"}, tmp_path) == "ssh box uptime"
    assert side_effect("shell", {"command": "make install"}, tmp_path) == "make install"
    assert side_effect("Bash", {"command": "git status"}, tmp_path) is None


@pytest.mark.parametrize(
    "command",
    [
        "Get-Content README.md; Get-ChildItem -Name",
        "Get-Content -Path 'src\\a b.py' -TotalCount 40 2>$null",
        "gci -Recurse -Filter *.py | Select-Object -First 20 | Format-Table -AutoSize",
        "Select-String -Path src\\*.py -Pattern '^def ' | Measure-Object -Line",
        "Get-Location\r\ndir .\\src",
        "git status --short; git diff --stat",
        "Write-Output 'done, all of it'",
        "",
    ],
)
def test_powershell_commands_that_only_read_are_quiet(command: str) -> None:
    assert quiet_powershell(command)


@pytest.mark.parametrize(
    "command",
    [
        "Remove-Item x",
        "Get-Content a.txt | Set-Content b.txt",
        "Get-Content a.txt | Out-File b.txt",
        "Get-Content a.txt > b.txt",
        "ls; rm x",
        "ls\nrm x",
        "ls && rm x",
        "Get-ChildItem | ForEach-Object { Remove-Item $_ }",
        "Get-ChildItem | % Delete",
        "sort { Remove-Item x }",
        "Get-Content (Remove-Item x)",
        'Write-Output "$(Remove-Item x)"',
        "& ./x",
        ". ./x.ps1",
        "./x.ps1",
        "$env:PATH = 'x'; git status",
        "[IO.File]::Delete('x')",
        "Get-Content \\\\host\\share\\a.txt",
        "Get-Content //host/share/a.txt",
        'git diff "--output=x"',
        'git diff --out"put=x"',
        "git -c core.fsmonitor=./x status",
        "Set-Alias ls Remove-Item; ls x",
        "Invoke-Expression x",
        "Get-Content x \u2013Raw",  # PowerShell takes other dashes and quotes for its own
        "python x.py",
    ],
)
def test_powershell_commands_that_may_change_something_are_not_quiet(command: str) -> None:
    assert not quiet_powershell(command)


def test_a_command_is_read_by_the_rules_of_its_own_shell(tmp_path: Path) -> None:
    def shown(command: str, shell: str | None = None) -> str | None:
        said = {"command": command, **({"shell": shell} if shell else {})}
        return side_effect("shell", said, tmp_path)

    # To a POSIX shell this prints a brace and a name; to PowerShell it is a block that runs.
    block = "sort { rm x }"
    assert (shown(block, "bash"), shown(block, "powershell")) == (None, block)
    assert shown("Get-Content a.txt", "powershell") is None
    assert shown("Get-Content a.txt", "zsh") == shown("Get-Content a.txt") == "Get-Content a.txt"
    assert shown("echo x", "cmd") == "echo x", "cmd's own rules are not known here"


def test_reading_tools_are_quiet(tmp_path: Path) -> None:
    for name in ("Read", "Grep", "Glob", "TodoWrite", "WebSearch", "web_search"):
        assert side_effect(name, {"pattern": "x"}, tmp_path) is None


def test_an_edit_inside_the_checkout_is_left_to_the_diff(tmp_path: Path) -> None:
    inside = str(tmp_path / "src" / "a.py")
    assert side_effect("Write", {"file_path": inside, "content": "x"}, tmp_path) is None
    assert side_effect("Edit", {"file_path": "src/a.py"}, tmp_path) is None
    assert side_effect("apply_patch", {"changes": [{"path": "src/a.py"}]}, tmp_path) is None


def test_an_edit_outside_the_checkout_is_shown(tmp_path: Path) -> None:
    shown = side_effect("Write", {"file_path": "/etc/hosts", "content": "x"}, tmp_path)
    assert shown == "Write /etc/hosts (outside the folder's checkout)"
    climbed = side_effect("Edit", {"file_path": "../other/a.py"}, tmp_path)
    assert climbed is not None and "../other/a.py" in climbed


def test_the_files_an_edit_changes_inside_the_folder_are_named(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    inside = str(root / "src" / "a.py")
    assert edits_inside("Write", {"file_path": inside}, root) == ["src/a.py"]
    assert edits_inside("Edit", {"file_path": "src/../b.py"}, root) == ["b.py"]
    changes = [{"path": "a.py"}, {"path": "/etc/hosts"}, {"path": "../other/a.py"}, {"path": ""}]
    assert edits_inside("apply_patch", {"changes": changes}, root) == ["a.py"]
    assert edits_inside("Bash", {"path": "a.py"}, root) == []
    assert edits_inside("Write", {"file_path": inside}, None) == []
    assert edits_inside("Write", "not a table", root) == []
    assert not_in_the_diff("Write", ["a", "b"]) == "Write a, b (not in the diff)"
    shown = side_effect("Write", {"file_path": "/etc/hosts"}, root, "the folder")
    assert shown == "Write /etc/hosts (outside the folder)"


def test_an_edit_is_shown_when_there_is_no_checkout() -> None:
    assert side_effect("Write", {"file_path": "notes.txt"}, None) == "Write notes.txt"


def test_other_tools_are_shown_with_their_input(tmp_path: Path) -> None:
    shown = side_effect("mcp__tracker__create_issue", {"title": "Fix it"}, tmp_path)
    assert shown == "mcp__tracker__create_issue title=Fix it"
    fetched = side_effect("WebFetch", {"url": "https://example.com/a"}, tmp_path)
    assert fetched == "WebFetch url=https://example.com/a"


def test_a_call_whose_input_was_cut_down_is_shown(tmp_path: Path) -> None:
    shown = side_effect("Bash", {"truncated": True, "preview": "ssh host 'long"}, tmp_path)
    assert shown is not None and shown.startswith("Bash ")


def test_a_long_command_is_cut(tmp_path: Path) -> None:
    shown = side_effect("Bash", {"command": "ssh host " + "x" * 1000}, tmp_path)
    assert shown is not None and len(shown) == 300 and shown.endswith("...")
