"""The `elam` command, against a real daemon."""

from __future__ import annotations

import io
import json
import re
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from helpers import wait_until

from elamness import cli, freezing, sandbox
from elamness import events as ev
from elamness.sandbox import SandboxInfo


class Elam:
    """Runs `elam` in this process against one daemon and captures what it prints."""

    def __init__(self, running: Running, capsys: pytest.CaptureFixture[str]) -> None:
        self._home = running.home
        self._capsys = capsys

    def __call__(self, *argv: str, code: int = 0) -> str:
        self._capsys.readouterr()
        got = cli.main(["--home", str(self._home), *argv])
        captured = self._capsys.readouterr()
        assert got == code, f"exit {got}, expected {code}\n{captured.out}\n{captured.err}"
        return captured.out + captured.err

    def json(self, *argv: str, code: int = 0) -> Any:
        return json.loads(self("--json", *argv, code=code))


@pytest.fixture
def elam(daemon: Running, capsys: pytest.CaptureFixture[str]) -> Elam:
    return Elam(daemon, capsys)


def test_status_warns_about_a_plan_limit_until_its_window_resets(
    elam: Elam, daemon: Running
) -> None:
    def report(ends: datetime) -> None:
        data = {"harness": "claude", "status": "rejected", "window": "five_hour"}
        daemon.core.store.append(ev.HARNESS_LIMITS, data={**data, "resets_at": ends.isoformat()})

    now = datetime.now(UTC)
    report(now + timedelta(hours=1))
    assert "warning    Claude's plan: the 5-hour window is used up, resets " in elam("status")
    report(now - timedelta(seconds=1))
    assert "warning" not in elam("status")


def test_status_goes_on_without_what_an_older_daemon_cannot_say(
    elam: Elam, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = cli.Client.request

    def older(self: cli.Client, method: str, path: str, **more: Any) -> Any:
        if path == "/v1/limits":
            raise cli.CliError("Not Found")
        return request(self, method, path, **more)

    monkeypatch.setattr(cli.Client, "request", older)
    assert "mock     yes" in elam("status")


def test_an_older_daemon_that_does_not_know_a_command_is_named(
    elam: Elam, daemon: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    # After an update the new elam meets the daemon that was started before it.
    monkeypatch.setattr("elamness.daemon.app.__version__", "0.1.4")
    with pytest.raises(cli.NoSuchRoute) as said:
        daemon.client.request("GET", "/v1/not-yet")
    assert "the daemon still runs Elamness 0.1.4, which cannot do this" in str(said.value)
    assert f"this elam is {cli.__version__}" in str(said.value)
    assert "elam stop" in str(said.value)
    # What is only not there says so itself, whatever the daemon's version.
    assert "Elamness 0.1.4" not in elam("show", "ses_none", code=1)


def test_an_address_nobody_knows_is_not_blamed_on_the_version(daemon: Running) -> None:
    with pytest.raises(cli.NoSuchRoute, match="^Not Found$"):
        daemon.client.request("GET", "/v1/not-yet")


def test_status_shows_the_daemon_and_its_agents(elam: Elam, daemon: Running) -> None:
    out = elam("status")
    assert f"running on 127.0.0.1:{daemon.port}" in out
    assert "0 running" in out
    assert "mock" in out and "HARNESS" in out
    assert "mock" in elam("harnesses", "--refresh")


def test_run_follows_the_agent_to_the_end(elam: Elam, repo: Path) -> None:
    out = elam("run", "mock", "-C", str(repo), "first line\n!tool Read {}\nlast line")
    lines = out.splitlines()
    assert lines[0].startswith("session ses_") and str(repo) in lines[0]
    assert "started  model mock-1" in out
    assert "  first line" in lines and "  last line" in lines
    assert "> Read  {}" in out
    assert "finished" in lines[-1] and "0 changed files" in lines[-1]


def test_options_may_come_before_or_after_the_prompt(elam: Elam, repo: Path) -> None:
    elam("run", "mock", "hello", "there", "-C", str(repo))
    elam("run", "-C", str(repo), "-m", "mock-large", "mock", "hello")
    [newest, oldest] = elam.json("ls")
    assert (oldest["prompt"], newest["model"]) == ("hello there", "mock-large")


def test_a_prompt_can_come_from_standard_input(
    elam: Elam, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("piped in\n"))
    assert "  piped in" in elam("run", "mock", "-C", str(repo), "-")


def test_the_inbox_says_what_each_item_is_about(elam: Elam, repo: Path) -> None:
    elam("ws", "add", str(repo), "-n", "cart")
    elam("run", "mock", "-w", "cart", "Fix the total\n!write a.txt b")
    elam("run", "mock", "-C", str(repo), "Which one do you want?")
    [review, question] = elam.json("inbox")
    first, second = elam("inbox").split("\n\n")[1:]
    assert first.startswith(
        f"{review['id']}  in repo, workspace cart\n  asked: Fix the total !write a.txt b\n"
    )
    assert second.startswith(f"{question['id']}  in repo\n  asked: Which one do you want?\n")


def test_a_refused_call_is_approved_from_the_terminal(elam: Elam, repo: Path) -> None:
    out = elam("run", "mock", "-C", str(repo), '!deny Bash {"command": "make deploy"}', code=3)
    assert 'x refused  Bash  {"command": "make deploy"}' in out
    assert "needs you: [permission]" in out
    assert "approving allows: Bash" in out, "the person must see what an approval adds"

    inbox = elam("inbox")
    assert "permission" in inbox and "ITEM" in inbox
    assert "approving allows: Bash" in inbox
    [item] = elam.json("inbox")
    assert "approving allows: Bash" in elam("show", item["session_id"])

    # A prefix of the id is enough, with or without the "inb_" part.
    approved = elam("approve", item["id"][4:9])
    assert approved.splitlines()[0] == "allowing  Bash"
    assert "continues ses_" in approved
    assert "finished" in approved.splitlines()[-1]
    assert elam("inbox").strip() == "nothing needs you"
    assert "approve" in elam("inbox", "--all")


def test_approving_says_which_calls_go_through_only_once() -> None:
    denials = [
        {"tool_name": "mcp__mail__send", "rule": "mcp__mail__send", "digest": "a" * 64},
        {"tool_name": "Bash", "rule": "Bash(ls)"},
        {"tool_name": "Bash", "rule": None, "why_not": "no exact rule"},
    ]
    assert cli.allowing(denials, always=False) == [
        "allowing once  mcp__mail__send, this exact call",
        "allowing  Bash(ls)",
    ]
    # For the folder, the tool's rule is what is added and saved.
    assert cli.allowing(denials, always=True) == ["allowing  mcp__mail__send", "allowing  Bash(ls)"]


def test_deny_and_dismiss(elam: Elam, repo: Path) -> None:
    elam("run", "mock", "-C", str(repo), '!deny Bash {"command": "a"}', code=3)
    elam("run", "mock", "-C", str(repo), "!write f.txt x")
    by_kind = {item["kind"]: item["id"] for item in elam.json("inbox")}

    assert "deny" in elam("deny", by_kind["permission"], "--note", "no")
    assert "dismiss" in elam("dismiss", by_kind["review"])
    assert elam.json("inbox") == []
    assert len(elam.json("ls")) == 2, "neither decision may start another session"


def test_failed_runs_exit_non_zero(elam: Elam, repo: Path) -> None:
    out = elam("run", "mock", "-C", str(repo), "!fail the build is broken", code=1)
    assert "failed: the build is broken" in out
    assert "needs you: [failed]" in out


def test_ls_show_and_log(elam: Elam, repo: Path) -> None:
    assert "no sessions yet" in elam("ls")
    elam("run", "mock", "-C", str(repo), "!write notes.txt hi\nwrote the notes")
    [session] = elam.json("ls")
    ref = session["id"][:8]

    table = elam("ls")
    assert "SESSION" in table and session["id"] in table and "finished" in table

    shown = elam("show", ref)
    assert f"session:         {session['id']}" in shown
    assert "changed files (1), +1 -0:" in shown and "  notes.txt" in shown
    assert "[review]" in shown
    assert elam.json("show", ref)["session"]["id"] == session["id"]

    log = elam("log", ref)
    assert "wrote the notes" in log and "finished" in log and "inbox  [review]" in log
    assert len(elam("log", ref, "-n", "2").splitlines()) == 2
    assert all(
        json.loads(line)["session_id"] == session["id"]
        for line in elam("--json", "log", ref).splitlines()
    )
    assert "wrote the notes" in elam("log")


def test_detach_cancel_and_continue(elam: Elam, daemon: Running, repo: Path) -> None:
    session_id = elam(
        "run", "mock", "-C", str(repo), "--detach", "working\n!sleep 120\nnever"
    ).strip()
    assert session_id.startswith("ses_")
    wait_until(lambda: daemon.core.state.sessions[session_id].status == "running")

    assert elam("cancel", session_id).strip() == f"{session_id}: cancelled"
    assert "already cancelled" in elam("cancel", session_id, code=1)

    out = elam("continue", session_id, "pick", "it", "up")
    assert f"(continues {session_id})" in out and "  pick it up" in out


def test_mistakes_get_a_plain_message(elam: Elam, repo: Path, tmp_path: Path) -> None:
    assert "no session matches 'ses_nope'" in elam("show", "ses_nope", code=1)
    assert "unknown harness: nope" in elam("run", "nope", "-C", str(repo), "hi", code=1)
    assert "outside the allowed roots" in elam("run", "mock", "-C", str(tmp_path), "hi", code=1)
    elam("run", "mock", "-C", str(repo), "one")
    elam("run", "mock", "-C", str(repo), "two")
    assert "matches 2 sessions" in elam("show", "ses_", code=1)
    assert "usage: elam" in elam(code=2)


def test_without_a_daemon_the_command_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["--home", str(tmp_path / "never-used"), "ls"]) == 1
    assert "daemon is not running" in capsys.readouterr().err


def test_a_stopped_daemon_is_reported_too(
    daemon: Running, capsys: pytest.CaptureFixture[str]
) -> None:
    home, port = daemon.home, daemon.port
    daemon.stop()
    assert cli.main(["--home", str(home), "--port", str(port), "status"]) == 1
    assert "daemon is not running" in capsys.readouterr().err


def test_without_a_running_daemon_nothing_gets_the_token(
    daemon: Running, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """What listens on the usual port is then another program, or the daemon of another state
    directory."""
    daemon.stop()
    asked: list[object] = []
    monkeypatch.setattr(cli.http.client, "HTTPConnection", lambda *more, **_: asked.append(more))
    assert cli.main(["--home", str(daemon.home), "status"]) == 1
    assert "daemon is not running" in capsys.readouterr().err
    assert asked == []


def test_a_port_that_is_another_daemons_is_said(
    elam: Elam, daemon: Running, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    (other / "token").write_text("x" * 40)
    # What a crash leaves behind: a record whose port somebody else has by now.
    (other / "daemon.json").write_text(json.dumps({"port": daemon.port, "pid": 1}))
    for command in ("status", "log"):
        assert cli.main(["--home", str(other), command, *(["-f"] if command == "log" else [])]) == 1
        said = capsys.readouterr().err
        assert f"what answers on port {daemon.port} is not the daemon of {other}" in said


# ------------------------------------------------------------------ review


def test_a_finished_run_is_reviewed_from_the_terminal(elam: Elam, repo: Path) -> None:
    out = elam("run", "mock", "-C", str(repo), "!write notes.txt first draft\nwrote it")
    assert "needs you: [review] 1 changed file to review" in out
    [item] = elam.json("inbox")
    session_id = item["session_id"]
    assert f"elam diff {session_id}" in out
    assert f"elam accept {item['id']}" in out and f"elam send-back {item['id']}" in out

    shown = elam("diff", session_id[:9])
    assert shown.splitlines()[0] == "1 file changed, +1 -0"
    assert "  +1    -0     notes.txt" in shown
    assert "+first draft" in shown and "new file mode" in shown
    stat = elam("diff", session_id, "--stat")
    assert "notes.txt" in stat and "+first draft" not in stat
    assert elam.json("diff", session_id)["files"] == [
        {"path": "notes.txt", "added": 1, "deleted": 0}
    ]

    accepted = elam("accept", item["id"])
    assert accepted.strip() == f"{item['id']}: accepted"
    [done] = elam.json("inbox", "--all")
    assert done["decision"] == "approve", "accepting records an approval of the review"
    assert elam("inbox").strip() == "nothing needs you"


def test_work_is_sent_back_with_a_note(elam: Elam, repo: Path) -> None:
    elam("run", "mock", "-C", str(repo), "!write a.txt first\ndone")
    [item] = elam.json("inbox")

    out = elam("send-back", item["id"], "also write b", "\n!write b.txt second")
    first_line = out.splitlines()[0]
    assert "(sent back; continues " in first_line and item["session_id"] in first_line
    assert "  Your work was reviewed and sent back with the note below." in out
    assert "needs you: [review] 2 changed files to review" in out

    [again] = elam.json("inbox")
    assert again["data"]["paths"] == ["a.txt", "b.txt"] and again["data"]["round"] == 1
    shown = elam("show", again["session_id"])
    assert "why:             sent back" in shown and "sent back:       1 time" in shown
    # The run's own round against everything that is waiting for review.
    assert (
        elam("diff", again["session_id"], "--round", "--stat").splitlines()[0].startswith("1 file")
    )
    assert elam("diff", again["session_id"], "--stat").splitlines()[0].startswith("2 file")
    assert elam("diff", again["session_id"], "--all", "--stat").splitlines()[0].startswith("2 file")

    resolved = {entry["id"]: entry for entry in elam.json("inbox", "--all")}
    assert resolved[item["id"]]["decision"] == "send_back"
    assert resolved[item["id"]]["continued_session_id"] == again["session_id"]


def test_a_note_to_send_back_can_come_from_standard_input(
    elam: Elam, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elam("run", "mock", "-C", str(repo), "!write a.txt first\ndone")
    [item] = elam.json("inbox")
    monkeypatch.setattr("sys.stdin", io.StringIO("rename the file\n"))
    out = elam("send-back", item["id"], "-", "-d")
    assert "sent back, continued as ses_" in out


def test_commands_outside_the_diff_are_shown(elam: Elam, repo: Path) -> None:
    out = elam(
        "run",
        "mock",
        "-C",
        str(repo),
        '!tool Bash {"command": "ssh box uptime"}\n!toolerr Bash {"command": "make deploy"}\ndone',
    )
    assert "2 commands outside the diff" in out
    assert "needs you: [review] no diff; 2 commands to review" in out
    assert "ran: ssh box uptime" in out
    [item] = elam.json("inbox")
    assert f"elam diff {item['session_id']}" in out  # the folder was frozen, the diff is empty
    shown = elam("show", item["session_id"])
    assert "ran, outside the diff (2):" in shown
    assert "  ok      ssh box uptime" in shown and "  failed  make deploy" in shown
    assert elam("diff", item["session_id"]).splitlines()[0] == "0 files changed"


def test_the_command_line_shows_the_diff_and_what_it_is(elam: Elam, work: Path) -> None:
    folder = work / "plain"
    folder.mkdir()
    elam("run", "mock", "-C", str(folder), "!write a.txt hello\n!write .env KEY=1\ndone")
    [session] = elam.json("ls")
    out = elam("diff", session["id"])
    assert out.splitlines()[:3] == [
        "2 files changed, +1 -0",
        "  not shown    .env",
        "  +1    -0     a.txt",
    ]
    assert "changed, but not in the diff: .env (too large, not readable, or a file that" in out
    assert "note: this folder is not in git, so Elamness compares it with a copy of its own" in out
    assert "+hello" in out and "KEY=1" not in out
    for shown in (elam("inbox"), elam("show", session["id"])):
        assert "2 changed files to review" in shown
        assert "changed, but not in the diff: .env" in shown


def test_a_diff_that_does_not_exist_is_said_plainly(
    elam: Elam, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(freezing, "MAX_FILES", -1)
    plain = work / "plain"
    plain.mkdir()
    (plain / "a.txt").write_text("one file is too many here\n")
    elam("run", "mock", "-C", str(plain), "hello")
    [session] = elam.json("ls")
    shown = elam("show", session["id"])
    assert "note: Elamness did not compare this folder before and after the run" in shown
    out = elam("diff", session["id"], code=1)
    assert "no snapshot of the folder was kept" in out


# ------------------------------------------------------------------ elam sandbox


@pytest.fixture
def no_sandbox() -> Iterator[None]:
    """Detection that finds no sandbox, whatever this machine has."""
    sandbox.reset_detect()
    sandbox._detected = SandboxInfo("bwrap", False, None, "bwrap is not installed")
    yield
    sandbox.reset_detect()


def _elam(capsys: pytest.CaptureFixture[str], *argv: str, code: int = 0) -> str:
    capsys.readouterr()
    got = cli.main(list(argv))
    captured = capsys.readouterr()
    assert got == code, f"exit {got}, expected {code}\n{captured.out}\n{captured.err}"
    return captured.out + captured.err


def test_status_names_the_sandbox(elam: Elam) -> None:
    line = next(row for row in elam("status").splitlines() if row.startswith("sandbox "))
    info = sandbox.detect()
    assert line.endswith(", usable") is info.usable
    assert info.usable or (info.why or "") in line
    assert elam.json("status")["health"]["sandbox"]["kind"] == info.kind


def test_status_reads_a_daemon_that_does_not_name_a_sandbox() -> None:
    assert cli._sandbox_words({"kind": "bwrap", "usable": True, "version": "bubblewrap 9"}) == (
        "bwrap (bubblewrap 9), usable"
    )
    assert cli._sandbox_words({}) == "none usable: not found"


def test_elam_sandbox_says_what_is_missing(
    no_sandbox: None, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _elam(capsys, "sandbox", code=1)
    assert "usable     no: bwrap is not installed" in out
    assert "to fix     install bubblewrap" in out
    assert json.loads(_elam(capsys, "--json", "sandbox", code=1))["usable"] is False


@pytest.mark.parametrize("reaches", [True, False, None])
def test_elam_sandbox_says_when_a_check_reaches_this_computer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], reaches: bool | None
) -> None:
    found = SandboxInfo("mxc", True, "Windows 10.0.26300", None, "wxc-exec.exe")
    monkeypatch.setattr(sandbox, "_detected", found)
    monkeypatch.setattr(sandbox, "_reached", [reaches])
    said = _elam(capsys, "sandbox")
    assert "usable     yes" in said
    assert ("listen on this computer" in said) is bool(reaches), "only when it is known to be so"
    assert json.loads(_elam(capsys, "--json", "sandbox"))["reaches_here"] is reaches


def test_elam_sandbox_run_refuses_without_a_sandbox(
    no_sandbox: None, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = _elam(capsys, "sandbox", "run", "-C", str(tmp_path), "--", "touch", "x", code=1)
    assert "no usable sandbox: bwrap is not installed" in out
    assert not (tmp_path / "x").exists()


def test_elam_sandbox_run_unsandboxed(
    no_sandbox: None, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    script = (
        "import sys; sys.stdout.buffer.write(b'a\\x1b[2J\\x1b]0;title\\x07b\\r\\n');"
        "print(*sys.argv[1:]); sys.exit(3)"
    )
    out = _elam(
        capsys,
        "--home",
        str(tmp_path / "state"),
        "sandbox",
        "run",
        "--unsandboxed",
        "-C",
        str(tmp_path),
        "--",
        sys.executable,
        "-c",
        script,
        "-C",
        "--network",
        code=3,
    )
    lines = out.splitlines()
    assert "\x1b" not in out and "\x07" not in out and "\r" not in out
    assert lines[0] == "a^[[2J^[]0;title^Gb", "escape sequences are shown, not acted on"
    assert lines[1] == "-C --network", "words after -- belong to the command"
    assert re.fullmatch(r"exit 3  \(no sandbox, \d+\.\d s\)", lines[-1])


def test_elam_sandbox_run_times_out_with_124(
    no_sandbox: None, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = _elam(
        capsys,
        "sandbox",
        "run",
        "--unsandboxed",
        "--timeout",
        "0.3",
        "-C",
        str(tmp_path),
        "--",
        sys.executable,
        "-c",
        "import time; time.sleep(20)",
        code=124,
    )
    assert out.splitlines()[-1] == "exit 124  (timed out after 0.3 s; no sandbox)"


def test_elam_sandbox_run_refuses_bad_folders_and_no_command(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    for folder in ("/", str(Path.home())):
        out = _elam(capsys, "sandbox", "run", "--unsandboxed", "-C", folder, "--", "true", code=1)
        assert "choose a project directory" in out
    out = _elam(capsys, "sandbox", "run", "-C", str(tmp_path), code=1)
    assert "give the command after --" in out
    with pytest.raises(SystemExit):
        cli.main(["sandbox", "run", "-C", str(tmp_path), "ls", "-la"])
    assert "put the command after --" in capsys.readouterr().err


def test_every_command_in_the_docs_is_in_the_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    listed = capsys.readouterr().out
    root = Path(__file__).parent.parent
    documented: set[str] = set()
    for page in (root / "README.md", *sorted((root / "docs").glob("*.md"))):
        documented.update(re.findall(r"`elam ([a-z][a-z-]*)", page.read_text()))
    missing = sorted(name for name in documented if not re.search(rf"\b{name}\b", listed))
    assert missing == [], f"documented but not in elam --help: {missing}"
    with pytest.raises(SystemExit):
        cli.main(["sandbox", "--help"])
    assert "run" in capsys.readouterr().out
