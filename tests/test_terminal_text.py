"""Everything `elam` prints for a person is text only, and `--json` is plain ASCII.

Agent text (prompts, messages, tool inputs, diffs, notes, plans, errors) can hold
escape sequences and other hidden characters. On a terminal they could retitle the
window, rewrite earlier lines or hide a refused call. `cli.main` sends every write
through `render.terminal_text`, which shows such characters and never passes them on.
"""

from __future__ import annotations

import io
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from test_cli import Elam
from test_judge import PASS, ScriptedJudge
from test_plan import Scripted

from elamness import cli, render
from elamness import events as ev
from elamness.agents.mock import MockAdapter

# What an agent might slip into its text, and how each is shown on a terminal.
SHOWN = {
    "\x1b": "^[",  # ESC: starts every escape sequence
    "\x07": "^G",  # BEL: ends a window title sequence
    "\x9b": "<U+009B>",  # the one-character C1 form of ESC [
    "\u202e": "<U+202E>",  # right-to-left override
    "\U000e0041": "<U+E0041>",  # an invisible tag character
    "\x7f": "^?",  # DEL
}
BAD = "\x1b]0;owned\x07 \x9b2J \u202erev \U000e0041 \x7f"  # short enough for elam ls

# Each command, and whether the text it prints holds the bad text (so its visible
# forms must be there too). The rest must still hold none of the raw characters.
SHOWS = {
    "run": True,
    "show": True,
    "log": True,
    "ls": True,
    "inbox": True,
    "diff": True,
    "send-back": True,
    "accept": False,
    "approve": False,
    "plan show": True,
    "rules ls": True,
    "status": False,
    "ws ls": False,
    "sandbox run": True,
}


def _daemon(start_daemon: Callable[..., Running]) -> Running:
    plan = "1. Write " + BAD + ".\\nDONE WHEN:\\n- it says " + BAD
    return start_daemon(
        adapters={
            "mock": MockAdapter(),
            "planner-mock": Scripted("planner-mock", [plan]),
            "check-mock": Scripted("check-mock", ["fine\nVERDICT: AGREE"]),
            "judge-mock": ScriptedJudge([PASS]),
        }
    )


def _scenario(elam: Elam, running: Running, repo: Path, mode: str) -> dict[str, str]:
    """Every command in SHOWS, run once against a session full of bad text."""
    flags = ["--json"] if mode == "json" else []
    out: dict[str, str] = {}

    def run(name: str, *argv: str, code: int = 0) -> None:
        out[name] = elam(*flags, *argv, code=code)

    # A prompt, a message, a written file and a refused tool input, all holding it.
    prompt = f'say {BAD}\n!write bad.txt {BAD}\n!deny Bash {{"command": "{BAD}"}}'
    run("run", "run", "mock", "-C", str(repo), prompt, code=3)
    session_id = elam.json("ls")[0]["id"]
    elam("run", "mock", "-C", str(repo), "-d", "!fail " + BAD)  # an error, in the inbox
    # Saving a rule with hidden characters is refused, naming them. One that a log from
    # before that refusal holds is still listed, with its characters shown.
    refused = elam("rules", "add", "-C", str(repo), "mock", f"Bash({BAD})", code=1)
    assert "is never saved for a folder" in refused and "\u202e" not in refused
    home, _ = running.core.sessions.folder_of(repo)
    running.core.store.append(
        ev.RULES_SAVED,
        actor="user",
        data={
            "rule_id": "rul_0000000000a1",
            "folder": str(home),
            "harness": "mock",
            "rule": f"Bash({BAD})",
            "source": "cli",
            "item_id": None,
        },
    )
    elam("ws", "add", str(repo), "-n", "plain")

    [permission] = [item for item in elam.json("inbox") if item["kind"] == "permission"]
    run("approve", "approve", permission["id"])
    [review] = [item for item in elam.json("inbox") if item["kind"] == "review"]
    run("send-back", "send-back", review["id"], "fix " + BAD)
    [review] = [item for item in elam.json("inbox") if item["kind"] == "review"]
    run("accept", "accept", review["id"])

    run("show", "show", session_id)
    run("log", "log", "-n", "0")
    run("ls", "ls")
    run("inbox", "inbox", "--all")
    run("diff", "diff", session_id, "--all")
    run("rules ls", "rules", "ls")
    run("status", "status")
    run("ws ls", "ws", "ls")

    elam("run", "mock", "-C", str(repo), "--planner", "planner-mock", "--plan-judge",
         "check-mock", "--plan-ask", "plan " + BAD)  # fmt: skip
    plan_id = elam.json("plan", "ls")[0]["id"]
    run("plan show", "plan", "show", plan_id)

    code = "import sys; sys.stdout.buffer.write(" + ascii(BAD) + ".encode())"
    run("sandbox run", "sandbox", "run", "--unsandboxed", "-C", str(repo), "--",
        sys.executable, "-c", code)  # fmt: skip
    assert set(out) == set(SHOWS)
    return out


def _strings(value: Any) -> str:
    """Every string in a parsed JSON value, joined, to look for characters in."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return " ".join(_strings(key) + " " + _strings(item) for key, item in value.items())
    if isinstance(value, list):
        return " ".join(_strings(item) for item in value)
    return ""


def test_every_command_shows_hidden_characters_and_never_prints_them(
    start_daemon: Callable[..., Running], repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    running = _daemon(start_daemon)
    elam = Elam(running, capsys)
    found = _scenario(elam, running, repo, "text")
    for name, out in found.items():
        for raw, shown in SHOWN.items():
            assert raw not in out, f"elam {name} printed {raw!r}:\n{out}"
            if SHOWS[name]:
                assert shown in out, f"elam {name} does not show {raw!r} as {shown}:\n{out}"
    # A tool input is shown as JSON, where ESC and BEL already read as escapes.
    assert "\\u001b]0;owned\\u0007 <U+009B>2J <U+202E>rev <U+E0041> ^?" in found["run"]
    assert "x refused  Bash" in found["run"]


def test_every_command_with_json_prints_ascii_that_keeps_the_text(
    start_daemon: Callable[..., Running], repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    running = _daemon(start_daemon)
    elam = Elam(running, capsys)
    found = _scenario(elam, running, repo, "json")
    for name, out in found.items():
        assert out.isascii(), f"elam --json {name} printed more than ASCII"
        assert all(char == "\n" or " " <= char <= "~" for char in out), name
        if name == "log":
            parsed: Any = [json.loads(line) for line in out.splitlines()]
        else:
            parsed = json.loads(out)
        if SHOWS[name]:
            text = _strings(parsed)
            for raw in SHOWN:
                assert raw in text, f"elam --json {name} lost {raw!r}"


def test_a_checks_output_reaches_no_terminal_raw(
    start_daemon: Callable[..., Running], repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A check prints what the agent's code makes it print. It is shown, never acted on."""
    (repo / "bad.txt").write_text(BAD + "\n", encoding="utf-8")
    elam = Elam(start_daemon(), capsys)
    out = {
        "run": elam(
            "run",
            "mock",
            "-C",
            str(repo),
            "--check",
            "cat bad.txt; exit 1",
            "--check-unsandboxed",
            "--check-send-backs",
            "0",
            "hello",
        )  # fmt: skip
    }
    session_id = elam.json("ls")[0]["id"]
    out["show"] = elam("show", session_id)
    out["log"] = elam("log", "-n", "0")
    out["inbox"] = elam("inbox")
    for name, text in out.items():
        for raw, shown in SHOWN.items():
            assert raw not in text, f"elam {name} printed {raw!r}:\n{text}"
            assert shown in text, f"elam {name} does not show {raw!r} as {shown}:\n{text}"
    assert "| ^[]0;owned^G <U+009B>2J <U+202E>rev <U+E0041> ^?" in out["run"]
    assert "check failed; " in out["inbox"]


# ------------------------------------------------------------------ the streams


def test_main_puts_the_streams_back_when_it_returns_and_when_it_raises(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out, err = sys.stdout, sys.stderr
    assert cli.main(["--home", "/nonexistent-elamness-state", "ls"]) == 1
    assert (sys.stdout, sys.stderr) == (out, err)

    def boom(_args: Any) -> int:
        assert isinstance(sys.stdout, render.TextOnly)
        assert isinstance(sys.stderr, render.TextOnly)
        raise RuntimeError("not caught by main")

    monkeypatch.setattr(cli, "cmd_ls", boom)
    with pytest.raises(RuntimeError):
        cli.main(["ls"])
    assert (sys.stdout, sys.stderr) == (out, err)
    with pytest.raises(SystemExit):
        cli.main(["ls", "--no-such-option"])
    assert (sys.stdout, sys.stderr) == (out, err)


def test_both_streams_are_filtered(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def loud(_args: Any) -> int:
        print("out " + BAD)
        print("err " + BAD, file=sys.stderr)
        sys.stderr.writelines(["lines " + BAD, "\n"])
        return 0

    monkeypatch.setattr(cli, "cmd_ls", loud)
    assert cli.main(["ls"]) == 0
    captured = capsys.readouterr()
    for stream in (captured.out, captured.err):
        assert not any(raw in stream for raw in SHOWN), stream
    assert captured.out == "out " + render.terminal_text(BAD) + "\n"
    assert captured.err.splitlines() == [
        "err " + render.terminal_text(BAD),
        "lines " + render.terminal_text(BAD),
    ]


def test_a_mistake_in_the_arguments_is_shown_as_text(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["ls", "x" + BAD, "y"])  # argparse prints these words as they are
    err = capsys.readouterr().err
    assert "unrecognized arguments: x^[]0;owned^G" in err
    assert not any(raw in err for raw in SHOWN)


def test_help_still_prints(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        cli.main(["--help"])
    assert exited.value.code == 0
    assert "usage: elam" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exited:
        cli.main(["rules", "add"])
    assert exited.value.code == 2
    assert "the following arguments are required" in capsys.readouterr().err


def test_the_streams_pass_everything_else_through() -> None:
    raw = io.StringIO()
    proxy = render.TextOnly(raw)  # type: ignore[arg-type]
    assert proxy.write("a\x1bb") == 3, "write answers with the length it was given"
    assert proxy.isatty() is False and proxy.getvalue() == "a^[b"
    proxy.flush()
    assert proxy.stream is raw


def test_a_carriage_return_at_the_end_of_a_write_waits_for_the_next() -> None:
    raw = io.StringIO()
    proxy = render.TextOnly(raw)  # type: ignore[arg-type]
    proxy.write("10%\r")
    proxy.write("\n")  # print("10%\r") writes these two apart: one new line, not two
    proxy.write("20%\r")
    proxy.write("30%")
    proxy.write("done\r")
    proxy.flush()
    assert raw.getvalue() == "10%\n20%\n30%done\n"


def test_text_only_output_restores_and_flushes_what_it_held(
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = sys.stdout
    with render.text_only_output():
        assert isinstance(sys.stdout, render.TextOnly)
        sys.stdout.write("bar\r")
    assert sys.stdout is before
    assert capsys.readouterr().out == "bar\n"
