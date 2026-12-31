"""Tripwires for rules that are about what the code must never contain."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from conftest import Running

from elamness import setup

SOURCE = Path(__file__).parent.parent / "src" / "elamness"

# Flags that switch off an agent's permission checks or sandbox.
SKIP_FLAGS = (
    "dangerously",
    "bypassPermissions",
    "danger-full-access",
    "skip-git-repo-check",
    "skip-permissions",
    "approve-for-me",
)
# Where the agent CLIs keep logins. Elamness asks their status commands instead.
CREDENTIAL_STORES = (
    "credentials.json",
    "auth.json",
    ".claude.json",
    "keychain",
    "find-generic-password",
    "oauth",
)


def _sources() -> list[Path]:
    files = sorted(SOURCE.rglob("*.py"))
    assert len(files) > 10, "the source tree was not found"
    return files


@pytest.mark.parametrize("word", SKIP_FLAGS)
def test_no_source_file_can_pass_a_flag_that_skips_checks(word: str) -> None:
    found = [str(path) for path in _sources() if word.lower() in path.read_text().lower()]
    assert found == [], f"{word!r} must not appear in the source"


@pytest.mark.parametrize("word", CREDENTIAL_STORES)
def test_no_source_file_names_a_credential_store(word: str) -> None:
    found = [str(path) for path in _sources() if word.lower() in path.read_text().lower()]
    assert found == [], f"{word!r} must not appear in the source"


def test_agents_never_get_the_daemon_environment_directly() -> None:
    # Processes are started in eight places; each must build its environment from the
    # allowlist. The sandbox takes its environment from its caller and builds its own
    # probe's. awake.py starts caffeinate, which keeps the Mac from idle sleep while
    # something runs, and procs.py reads the process table with ps and lsof.
    for name in (
        "sessions.py",
        "gitinfo.py",
        "agents/base.py",
        "sandbox.py",
        "landing.py",
        "awake.py",
        "procs.py",
        "setup.py",
    ):
        text = (SOURCE / name).read_text()
        assert "child_env(" in text, name
        assert "os.environ" not in text, name


def test_only_the_git_installer_is_ever_fetched_from_the_network() -> None:
    """ "It sends nothing anywhere": one file can open a connection to another machine, for
    one address, when the person asks for Git. The rest talk to 127.0.0.1."""
    found = [
        path.relative_to(SOURCE).as_posix()
        for path in _sources()
        if "urllib.request" in path.read_text() or "import requests" in path.read_text()
    ]
    assert found == ["setup.py"], found
    text = (SOURCE / "setup.py").read_text()
    assert text.count("urlopen(") == 1 and "urlopen(wanted.url" in text
    assert setup.GIT_RELEASES == "https://github.com/git-for-windows/git/releases/download"
    assert all(one.url.startswith(setup.GIT_RELEASES) for one in setup.GIT_INSTALLERS.values())


def test_every_file_that_starts_a_process_is_on_that_list() -> None:
    # The mock agent is a program of its own, run as an agent, not part of the daemon.
    words = (
        "subprocess.Popen",
        "subprocess.run",
        "subprocess.check_output",
        "create_subprocess_exec",
    )
    found = sorted(
        path.relative_to(SOURCE).as_posix()
        for path in _sources()
        if any(word in path.read_text() for word in words)
    )
    assert found == [
        "agents/base.py",
        "agents/mock_agent.py",
        "awake.py",
        "gitinfo.py",
        "landing.py",
        "procs.py",
        "sandbox.py",
        "sessions.py",
        "setup.py",
    ], found


@pytest.mark.parametrize(
    "word",
    ("fcntl", "killpg", "SIGKILL", "start_new_session", '/dev/null"', "import msvcrt", "ctypes"),
)
def test_calls_that_only_some_systems_have_stay_in_one_place(word: str) -> None:
    """A direct call would stop the daemon from starting, or quietly do nothing, on a
    system that lacks it. The mock agent is a program for tests, not part of the daemon.
    """
    found = [
        path.relative_to(SOURCE).as_posix()
        for path in _sources()
        if word in path.read_text()
        and path.parent.name != "system"
        and path.name not in ("mock_agent.py", "sandbox.py", "effects.py")
    ]
    assert found == [], f"{word!r} belongs in system/"


def test_the_daemon_listens_on_the_loopback_address_only(daemon: Running) -> None:
    assert daemon.daemon.address == ("127.0.0.1", daemon.port)


def test_the_sandbox_never_runs_a_command_through_a_shell() -> None:
    text = (SOURCE / "sandbox.py").read_text()
    for word in ("shell=True", "create_subprocess_shell", "os.system", "os.popen", '"sh", "-c"'):
        assert word not in text, word


def test_the_only_shell_is_the_persons_own_check_command_inside_the_sandbox() -> None:
    """A check is the person's own command line, so it goes to a shell, and only there.

    It is built in one place, from the command the person's start request stored, and
    handed to `sandbox.run`, which refuses to run it with no sandbox unless asked by name.
    """
    found = [
        path.relative_to(SOURCE).as_posix() for path in _sources() if "/bin/sh" in path.read_text()
    ]
    # The shell differs between systems, so it is named beside what else does, and used by
    # checking.argv, and by the sandbox to know that shell's line when it sees one.
    assert found == ["checking.py", "system/posix.py"], found
    text = (SOURCE / "checking.py").read_text()
    assert 'return [*system.SHELL, str(setup["command"])]' in text
    users = [
        p.relative_to(SOURCE).as_posix() for p in _sources() if "system.SHELL" in p.read_text()
    ]
    assert users == ["checking.py", "sandbox.py"], users
    probe = (SOURCE / "sandbox.py").read_text()
    assert probe.count("system.SHELL") == 1 and '[*system.SHELL, "exit 0"]' in probe
    # The session runner checks a worker's run; a landing checks the result it would land.
    for name in ("sessions.py", "landing.py"):
        runner = (SOURCE / name).read_text()
        assert runner.count("checking.argv(") == 1 and "sandbox.run(" in runner, name
        call = runner.split("sandbox.run(", 1)[1].split("max_output=", 1)[0]
        assert "checking.argv(setup)" in call and "unsandboxed=" in call, name
        for word in ("create_subprocess_shell", "shell=True", "os.system"):
            assert word not in runner and word not in text, word


def test_only_the_person_and_the_demo_leave_the_sandbox_out() -> None:
    """The demo does where there is none: its command is fixed, and every file is its own."""
    leaves_out = re.compile(r"""unsandboxed["']?\]?\s*[:=]\s*(True|not )""")
    found = [
        p.relative_to(SOURCE).as_posix() for p in _sources() if leaves_out.search(p.read_text())
    ]
    assert found == ["cli.py", "demo.py"], found
    text = (SOURCE / "demo.py").read_text()
    assert text.count("unsandboxed") == 1
    assert 'return {"command": f"{python} -B -m unittest -q", "unsandboxed": not boxed}' in text
    assert text.count("sessions.start(") == 1 and "cwd=folder, check=checked)" in text


def test_everything_elam_prints_goes_through_the_text_only_streams() -> None:
    """`main` installs the filter, and `--json` is ASCII, so nothing reaches a terminal raw."""
    text = (SOURCE / "cli.py").read_text()
    assert "ensure_ascii=False" not in text, "--json output must be plain ASCII"
    assert text.count("json.dumps(") == 2, "a new json.dumps must be printed through json_text"
    main = text.split("\ndef main(", 1)[1].split("\ndef ", 1)[0]
    assert "with render.text_only_output():" in main
    assert "_main(argv)" in main.split("with render.text_only_output():", 1)[1]
    daemon = (SOURCE / "daemon" / "main.py").read_text()
    entry = daemon.split("\ndef main(", 1)[1]
    assert "with text_only_output():" in entry and "use_colors=False" in daemon


# ---------------------------------------------------------------- landings


def _tree(name: str) -> ast.Module:
    return ast.parse((SOURCE / name).read_text(), filename=name)


@pytest.mark.parametrize(
    "name", ["sessions.py", "tasks.py", "judging.py", "planning.py", "checking.py"]
)
def test_only_the_api_starts_a_landing(name: str) -> None:
    """Nothing a judge, a check, a plan, a task or an agent's run sets off can reach the
    landing manager: these modules neither import it nor name it."""
    found = []
    for node in ast.walk(_tree(name)):
        if isinstance(node, ast.ImportFrom):
            modules = [node.module or "", *(alias.name for alias in node.names)]
            found += [m for m in modules if m.split(".")[-1] in ("landing", "LandingManager")]
        elif isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[-1] == "landing"]
        elif isinstance(node, ast.Attribute) and node.attr in ("landings", "landing"):
            found.append(node.attr)
        elif isinstance(node, ast.Name) and node.id in ("LandingManager", "landing"):
            found.append(node.id)
    assert found == [], f"{name} refers to the landings: {found}"


LANDING_GIT = {
    "rev-parse",
    "rev-list",
    "cat-file",
    "symbolic-ref",
    "merge-base",
    "pack-objects",
    "unpack-objects",
    "commit-tree",
    "merge-tree",
    "worktree",
    "merge",
    "update-ref",
    "version",
}


def test_every_git_command_of_a_landing_goes_through_its_allowlist() -> None:
    """One helper runs git for a landing, with a fixed list of subcommands; each call names
    its subcommand as written text from that list; merge is only ever --ff-only; nothing
    else in the module starts a process or calls the git helpers of `gitinfo`."""
    from elamness import landing

    assert set(landing.GIT_SUBCOMMANDS) == LANDING_GIT
    tree = _tree("landing.py")
    helper = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "run_git"
    )
    inside = {id(node) for node in ast.walk(helper)}
    calls = 0
    for node in ast.walk(tree):
        if id(node) in inside:
            continue
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            owner, attr = node.value.id, node.attr
            assert owner not in ("subprocess", "os"), f"{owner}.{attr} outside run_git"
            if owner == "gitinfo":
                assert attr == "_object_env", f"gitinfo.{attr} runs git outside run_git"
            if owner == "asyncio":
                assert not attr.startswith("create_subprocess"), attr
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "run_git"
        ):
            calls += 1
            sub = node.args[1] if len(node.args) > 1 else None
            assert isinstance(sub, ast.Constant) and sub.value in LANDING_GIT, ast.unparse(node)
            if sub.value == "merge":
                flag = node.args[2] if len(node.args) > 2 else None
                assert isinstance(flag, ast.Constant) and flag.value == "--ff-only"
    assert calls >= 15, "the calls to run_git were not found"
    text = (SOURCE / "landing.py").read_text()
    assert text.count("subprocess.run(") == 1
    for word in ("Popen", "os.system", "shell=True", "create_subprocess"):
        assert word not in text, word


def test_the_git_helper_refuses_anything_else(tmp_path: Path) -> None:
    from elamness import landing

    for args in (("push", "origin"), ("fetch",), ("reset", "--hard"), ("merge", "x")):
        with pytest.raises(ValueError):
            landing.run_git(tmp_path, *args)
