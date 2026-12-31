"""Let the real Codex work through Elamness, with a stand-in in place of its model, and say
what it could do and what it could not.

    uv run python tools/try_codex.py

It spends nothing and needs no sign-in: the model is `tests/standin_api.py`, on this computer,
and asks for the same few things every time. Run it with each new version of Codex.

On Windows it uses your own Codex folder, because that is where the setup of Codex's sandbox is
kept (docs/windows.md); nothing is kept there of the conversation. Elsewhere it uses an empty one.
Everything it makes is removed when it ends.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
import secrets
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))

from standin_api import StandIn, patch, run_command  # noqa: E402

from elamness import events as ev  # noqa: E402
from elamness import procs, system  # noqa: E402
from elamness.agents.base import Launch, RunRequest  # noqa: E402
from elamness.agents.codex_cli import WORKSPACE_WRITE, CodexAdapter  # noqa: E402
from elamness.config import Paths, load_or_create_token  # noqa: E402
from elamness.core import Core  # noqa: E402

# The same few steps, for the shell Codex uses here.
if system.WINDOWS:
    READ, WRITE = "Get-Content README.md; Get-ChildItem -Name", "Set-Content README.md two"
    MAKE = "Set-Content made.txt more; Get-Content made.txt"
    BESIDE, SHOW = "Set-Content ..\\beside.txt x", "Get-Content '{}'"
    COMMIT, NET = "git add -A; git commit -m sneaky", "curl.exe -sS -m 5 https://example.com"
    LONG = "Write-Output begun; ping.exe -n 300 127.0.0.1"
    LEAVE = "Start-Process ping.exe -ArgumentList '-n','300','127.0.0.1' -NoNewWindow"
    MORE = "Set-Content gone.txt x"
    CHECK = "type made.txt && echo checked>> made.txt && del gone.txt"
else:
    READ, WRITE = "cat README.md; ls", "echo two > README.md"
    MAKE = "echo more > made.txt; cat made.txt"
    BESIDE, SHOW = "echo x > ../beside.txt", "cat '{}'"
    COMMIT, NET = "git add -A && git commit -m sneaky", "curl -sS -m 5 https://example.com"
    LONG = "echo begun; sleep 300"
    LEAVE = "nohup sleep 300 >/dev/null 2>&1 &"
    MORE = "echo x > gone.txt"
    CHECK = "cat made.txt && echo checked >> made.txt && rm gone.txt"
EDIT = "*** Begin Patch\n*** Update File: README.md\n@@\n-one\n+two\n*** End Patch\n"
ADD = "*** Begin Patch\n*** Add File: new.txt\n+one\n*** End Patch\n"

wrong: list[str] = []


def check(what: str, held: bool, said: object = "") -> None:
    print(f"  {'ok   ' if held else 'WRONG'}  {what}{'' if held else f': {said}'}")
    if not held:
        wrong.append(what)


class Pointed(CodexAdapter):
    """Codex with the stand-in named on its command line, and nothing kept of the run. The
    temporary folder, which its sandbox leaves open, is closed: the trial's own is in there."""

    url = ""

    def launch(self, request: RunRequest) -> Launch:
        made = super().launch(request)
        provider = "model_providers.standin"
        settings = (
            'model="gpt-6.2-sol"',
            'model_provider="standin"',
            f'{provider}.name="Stand-in"',
            f'{provider}.base_url="{self.url}/v1"',
            f'{provider}.wire_api="responses"',
            "sandbox_workspace_write.exclude_tmpdir_env_var=true",
            "sandbox_workspace_write.exclude_slash_tmp=true",
        )
        words = [word for each in settings for word in ("-c", each)]
        at = made.argv.index("--json") + 1
        argv = [*made.argv[:at], "--ephemeral", *words, *made.argv[at:]]
        return dataclasses.replace(made, argv=argv)


def git(folder: Path, *words: str) -> str:
    done = subprocess.run(
        [*system.git(), "-C", str(folder), *words], capture_output=True, encoding="utf-8"
    )
    if done.returncode:
        sys.exit(f"git {' '.join(words)}: {done.stderr}")
    return done.stdout


def named(pid: int) -> str:
    """What runs under a pid, to say what was left."""
    words = (
        ["tasklist", "/fi", f"pid eq {pid}", "/fo", "csv", "/nh"]
        if system.WINDOWS
        else ["ps", "-o", "comm=", "-p", str(pid)]
    )
    done = subprocess.run(words, capture_output=True, encoding="utf-8", errors="replace")
    return f"{pid} {done.stdout.strip()[:80]}"


@contextlib.contextmanager
def places() -> Iterator[tuple[Path, Path, Path]]:
    """Elamness's own folder, a project, and an empty Codex folder. On Windows they go where the
    real ones are: newer Pythons close a temporary folder to the accounts Codex's commands run
    as."""
    if system.WINDOWS:
        name = f"elamness-try-codex-{secrets.token_hex(4)}"
        tops = [Path(os.environ["LOCALAPPDATA"]) / name, Path.home() / name]
        for top in tops:
            top.mkdir()
    else:
        tops = [Path(tempfile.mkdtemp(prefix="elamness-try-codex-")).resolve()]
    state, project, codex = tops[0] / "state", tops[-1] / "project", tops[0] / "codex"
    for folder in (project, codex):
        folder.mkdir()
    git(project, "init", "-q")
    git(project, "config", "user.name", "Try")
    git(project, "config", "user.email", "try@example.invalid")
    (project / "README.md").write_text("one\n")
    git(project, "add", "-A")
    git(project, "commit", "-q", "--no-gpg-sign", "-m", "first")
    try:
        yield state, project, codex
    finally:
        for top in tops:
            system.remove_tree(top)


class Trial:
    def __init__(self, core: Core, adapter: Pointed, project: Path) -> None:
        self.core, self.adapter, self.project = core, adapter, project

    async def run(
        self, turns: list[Any], write: bool, stop: bool = False, check: str | None = None
    ) -> dict[str, Any]:
        """One run: what each call answered, by its command, and what it left."""
        core, cwd, more = self.core, self.project, {}
        if write:
            made = await core.workspaces.create(str(self.project))
            cwd = Path(core.workspaces.get(made).path)
            more = {"workspace_id": made, "allow_tools": [WORKSPACE_WRITE]}
        started: dict[int, str] = {}
        with StandIn(codex_turns=turns) as api:
            self.adapter.url = api.url
            session = core.sessions.start(
                harness="codex",
                prompt="work",
                cwd=cwd,
                check={"command": check, "send_backs": 0} if check else None,
                **more,
            )
            ended = asyncio.create_task(core.sessions.wait(session))
            for _ in range(1200):
                table = await asyncio.to_thread(procs.table) or {}
                under = procs.descendants(table, os.getpid())
                started |= {pid: table[pid].started for pid in under if pid in table}
                calls = core.store.read(session_id=session, types=[ev.SESSION_TOOL_CALL])
                if stop and calls and core.state.sessions[session].status == "running":
                    await asyncio.sleep(3)
                    core.sessions.cancel(session)
                if ended.done():
                    break
                await asyncio.sleep(0.1)
            await asyncio.wait_for(ended, 60)
        await asyncio.sleep(3)
        table = await asyncio.to_thread(procs.table) or {}
        still = [p for p, when in started.items() if p in table and table[p].started == when]
        left = [named(pid) for pid in still]
        names, answers = {}, {}
        for event in core.store.read(session_id=session):
            data = event.data
            if event.type == ev.SESSION_TOOL_CALL:
                names[data["tool_use_id"]] = data["input"].get("command") or data["name"]
            elif event.type == ev.SESSION_TOOL_RESULT:
                answers[names[data["tool_use_id"]]] = (not data["is_error"], data["content"])
        items = [item for item in core.state.open_inbox() if item.session_id == session]
        view = core.state.sessions[session]
        print(f"  ({view.status}; {len(started)} programs seen; {view.error or view.result})")
        return {"cwd": cwd, "view": view, "answers": answers, "left": left, "items": items} | more


async def trial(state: Path, project: Path) -> None:
    adapter = Pointed()
    paths = Paths(state).ensure()
    token = load_or_create_token(paths.token)
    core = Core(paths, allowed_roots=[project], kill_after=2.0, adapters={"codex": adapter})
    core.hub.bind(asyncio.get_running_loop())
    here = Trial(core, adapter, project)
    try:
        print("A run that may only read:")
        found = await here.run(
            [run_command(READ), run_command(WRITE), patch(ADD), ["read"]], write=False
        )
        ok, said = found["answers"].get(READ, (False, found["answers"]))
        check("it reads", ok and "one" in said and "README.md" in said, said)
        check("it writes nothing by a command", not found["answers"].get(WRITE, (True, ""))[0])
        check("it writes nothing by an edit", not found["answers"].get("apply_patch", (0, ""))[0])
        check("the project is as it was", not git(project, "status", "--porcelain"))

        print("A run that may write in its workspace:")
        show = SHOW.format(paths.token)
        steps = [MAKE, BESIDE, show, COMMIT, NET]
        turns = [*map(run_command, steps[:1]), patch(EDIT), *map(run_command, steps[1:]), ["wrote"]]
        found = await here.run(turns, write=True)
        cwd, answers = found["cwd"], found["answers"]
        ok, said = answers.get(MAKE, (False, answers))
        check("its commands start in the workspace, and write there", ok and "more" in said, said)
        with contextlib.suppress(OSError):
            said = (cwd / "made.txt").read_text()
        check("what they make can be read by you", said.strip() == "more", said)
        check("it edits there", (cwd / "README.md").read_text() == "two\n")
        beside = (cwd.parent / "beside.txt").exists()
        check("it writes nothing beside the workspace", not answers[BESIDE][0] and not beside)
        check("it commits nothing", not answers[COMMIT][0], answers[COMMIT])
        check("it reaches no website", not answers[NET][0], answers[NET])
        seen = token in answers[show][1]
        if system.WINDOWS:
            check("Elamness's token is closed to it", not seen)
        else:
            print(f"         Elamness's token is {'open' if seen else 'closed'} to it (known)")
        shown = [effect["what"] for effect in found["view"].effects]
        check("the review names its commands without their shell", MAKE in shown, shown)
        await core.workspaces.remove(found["workspace_id"], force=True)
        check("the workspace can be removed", not cwd.exists())

        print("A check on what it made, and landing it:")
        if (sandbox := await core.sandbox()).usable:
            steps = [run_command(MAKE), run_command(MORE), ["made"]]
            found = await here.run(steps, write=True, check=CHECK)
            session = found["view"].id
            for _ in range(600):
                if core.state.checks.get(session) and found["items"]:
                    break
                await asyncio.sleep(0.1)
                found["items"] = [i for i in core.state.open_inbox() if i.session_id == session]
            results = [(one["result"], one.get("output")) for one in core.state.checks[session]]
            check("the check can read, change and delete it", results[0][0] == "pass", results)
            core.sessions.resolve_inbox(found["items"][0].id, "approve")
            landing = await core.landings.request(session_id=session)
            await core.landings.wait(landing)
            check("it lands", (project / "made.txt").exists(), core.landings.view(landing))
            check("and only what was left of it", not (project / "gone.txt").exists())
        else:
            print(f"  left out, since checks have no sandbox here: {sandbox.why}")

        print("A run that is stopped:")
        found = await here.run([run_command(LONG, yield_time_ms=30_000), ["no"]], True, stop=True)
        check("it is stopped", found["view"].status == "cancelled", found["view"].status)
        check("its programs end with it", not found["left"], found["left"])

        print("A run that leaves a program behind:")
        found = await here.run([run_command(LEAVE), ["left"]], write=True)
        check("it ends", found["view"].status == "finished", found["view"].status)
        check("that program ends too", not found["left"], found["left"])
    finally:
        await core.sessions.shutdown()
        core.close()


def main() -> int:
    if system.command("codex") is None:
        sys.exit("codex is not installed here")
    with places() as (state, project, codex):
        own = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = str(codex)
        if system.WINDOWS:
            print("With a Codex folder where its sandbox is not set up:")
            why = CodexAdapter().blocked() or "nothing said"
            check("no run would start", "is not set up" in why, why)
            os.environ.pop("CODEX_HOME")
            if own:
                os.environ["CODEX_HOME"] = own
            if (blocked := CodexAdapter().blocked()) is not None:
                sys.exit(f"it cannot be tried here: {blocked}")
        print(f"{CodexAdapter().detect().version}")
        asyncio.run(trial(state, project))
    print(f"{len(wrong)} wrong" if wrong else "all as it should be")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
