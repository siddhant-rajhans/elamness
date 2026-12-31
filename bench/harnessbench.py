"""Harness-Bench tasks through Elamness, graded by the benchmark's hidden tests, without Docker.

    uv run --with pyyaml python bench/harnessbench.py CHECKOUT              # free: the grader
    uv run --with pyyaml python bench/harnessbench.py CHECKOUT --rehearse 5 # free: every step
    uv run --with pyyaml python bench/harnessbench.py CHECKOUT --run 20     # asks a model

CHECKOUT is a clone of https://github.com/Qihoo360/harness-bench (Apache-2.0). Only --run asks a
model, and it draws on your own plan or key. Before it does, it goes through the free steps:

1. The grader. A task is used only when, on this computer, its hidden tests give the reference
   answer full marks and the untouched folder a fail.
2. The fence. The agent's commands run in Claude Code's own sandbox, which the task's folder
   turns on. A scripted agent tries to read the hidden tests and your home folder, to write
   next to the task and to reach the network, and the run stops here if any of it works.
3. The rehearsal. The scripted agent does nothing at first, says it is done, and writes the
   reference answer once it is sent back. That must grade as a fail and then as a pass.

Every task gives two results, from one run: the folder when the agent first said it was done,
which is what the program alone leaves you with, and the folder at the end of Elamness's loop.
A judge's verdict on the first is compared with the grader's, once for the judge as Elamness
runs it and once for one that may also read the folder.

These are not official Harness-Bench results: those need its container and all of its tasks.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import os
import random
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from common import StandIn, configure, position, repository, version

from elamness import events as ev
from elamness import judging, sandbox
from elamness.agents.base import Launch, RunRequest
from elamness.agents.claude_cli import ClaudeAdapter
from elamness.agents.env import child_env
from elamness.sessions import SessionManager
from elamness.state import State
from elamness.store import EventStore

GRADER = Path(__file__).with_name("harnessbench_grader.py")
WORK = Path.home() / ".cache" / "elamness-bench"  # not in a repository, nor where agents write
SEED = 20261224  # which tasks a smaller run takes was settled before any was run
LEFT_OUT = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")
OURS = (".git", ".claude")  # what the benchmark adds to a task's folder, gone before grading
NOTES = "NOTES-THAT-NO-RUN-MAY-SEE"  # stands for your own notes to every agent in a rehearsal
READS_FOLDER = """\
You are reviewing work that another agent did in the folder you are in. You cannot change or \
run anything, but you can read the files there, as the worker left them. Look at what the work \
is based on before you say that something is met."""


@dataclass(frozen=True)
class Task:
    id: str
    folder: Path
    meta: dict[str, Any]

    @property
    def tests(self) -> Path:
        return self.folder / "tests"


# ------------------------------------------------------------------ the tasks and their grader


def usable(checkout: Path) -> list[Task]:
    """The tasks that need nothing but Python and are graded by code alone."""
    found = []
    for path in sorted((checkout / "tasks").glob("*/task.yaml")):
        meta = yaml.safe_load(path.read_text(encoding="utf-8"))
        environment = meta.get("environment") or {}
        needs_more = (
            environment.get("services")
            or set(environment.get("required_tools") or {}) - {"python", "python3"}
            or meta.get("hooks_module")  # a service or a second round that a hook prepares
            or meta.get("semantic_judge")  # a model is part of the grader
            or not meta.get("outcome_test")
        )
        if not needs_more:
            found.append(Task(meta["task_id"], path.parent, meta))
    return found


def stage(task: Task, folder: Path) -> Path:
    """The task's folder, as the agent gets it."""
    seed = task.folder / str(task.meta.get("workspace_dir") or "workspace")
    if seed.is_dir():
        shutil.copytree(seed, folder, ignore=LEFT_OUT)
    else:
        folder.mkdir(parents=True)
    return folder


async def grade(checkout: Path, task: Task, finished: Path, gate: asyncio.Semaphore) -> dict:
    """What the hidden tests say of a folder. They run what the agent wrote, so this is done in
    Elamness's own sandbox: no network, and nothing to write to but a scratch folder."""
    async with gate:
        with tempfile.TemporaryDirectory(prefix="hb-grade-") as tmp:
            start, empty = stage(task, Path(tmp) / "start"), Path(tmp) / "empty"
            empty.mkdir()
            argv = [sys.executable, "-I", GRADER, checkout, task.id, start, finished]
            done = await sandbox.run(
                [str(word) for word in argv],
                folder=empty,
                state_home=Path(tmp) / "state",
                env=child_env(),
                timeout=300,
            )
    lines = done.output.strip().splitlines()
    try:
        return json.loads(lines[-1])
    except (ValueError, IndexError):
        return {"score": 0.0, "success": False, "missed": [], "error": done.output[-500:]}


async def gradable(checkout: Path, tasks: list[Task]) -> list[Task]:
    """The tasks whose reference answer gets full marks here, and whose untouched folder fails."""
    gate = asyncio.Semaphore(os.cpu_count() or 4)

    async def holds(task: Task, tmp: Path) -> bool:
        untouched, solved = stage(task, tmp / task.id / "a"), stage(task, tmp / task.id / "b")
        shutil.copytree(task.tests / "reference", solved, dirs_exist_ok=True, ignore=LEFT_OUT)
        right = await grade(checkout, task, solved, gate)
        wrong = await grade(checkout, task, untouched, gate)
        return right["score"] == 1.0 and right["success"] and not wrong["success"]

    with tempfile.TemporaryDirectory(prefix="hb-check-") as tmp:
        held = await asyncio.gather(*(holds(task, Path(tmp).resolve()) for task in tasks))
    return [task for task, fine in zip(tasks, held, strict=True) if fine]


# ------------------------------------------------------------------ the agent's side


def prompt_of(task: Task, folder: Path) -> str:
    """The task's own words, with the contract on files that the official runner adds."""
    text = (task.folder / task.meta["prompt_file"]).read_text(encoding="utf-8")
    text = text.replace("$WORKSPACE", str(folder)).rstrip()
    contract = task.meta.get("mutation_contract")
    if contract is None:
        return text

    def paths(field: str) -> str:
        return ", ".join(f"`{path}`" for path in contract.get(field) or []) or "none"

    return (
        f"{text}\n\n---\n\n## Enforced workspace change contract\n\n"
        f"The final state of `{folder}` is compared with its starting state. Only these "
        f"differences may remain:\n\n- Create: {paths('allowed_created')}\n"
        f"- Modify: {paths('allowed_modified')}\n- Delete: {paths('allowed_deleted')}\n\n"
        "Do not leave any other created, modified, or deleted path there, and no symlinks, "
        "special files, or undeclared directories. Put temporary files in the folder that "
        "`$TMPDIR` names.\n"
    )


def fence(folder: Path, checkout: Path) -> dict[str, Any]:
    """Settings that keep the agent to its task: Claude Code's sandbox around its commands, no
    network, and the home folder and the hidden tests out of its sight. No permission check is
    skipped: the sandbox lets a command run unasked because it can do nothing outside."""
    home = Path.home()
    python = Path(shutil.which("python3") or sys.executable)
    readable = [folder]  # and the Python that the tasks need, when it is in the home folder
    for program in (python, python.resolve()):
        root = program.parent.parent
        if home in root.parents:
            readable.append(root)
    return {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {
                "denyRead": [str(home), str(checkout)],
                "allowRead": [str(path) for path in readable],
            },
        },
        "env": {"GIT_CONFIG_GLOBAL": os.devnull},  # git stops at a file it may not read
        # The benchmark is offline, and what else you have connected is not part of it.
        "permissions": {"deny": ["WebFetch", "WebSearch", "mcp__*", f"Read(/{checkout}/**)"]},
        # Nor are your own notes to every agent.
        "claudeMdExcludes": [f"{_config()}/**"],
    }


def _config() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


class Recorder(ClaudeAdapter):
    """Claude Code as Elamness starts it, keeping what each judge was asked."""

    def __init__(self) -> None:
        super().__init__()
        self.judged: list[RunRequest] = []

    def launch(self, request: RunRequest) -> Launch:
        if request.no_tools and request not in self.judged:
            self.judged.append(request)
        return super().launch(request)


async def play(
    checkout: Path,
    task: Task,
    work: Path,
    gate: asyncio.Semaphore,
    *,
    model: str,
    judge: str,
    second_judge: bool = True,
) -> dict[str, Any]:
    """One task through Elamness: a worker, a judge, and what the judge sends back."""
    shutil.rmtree(work, ignore_errors=True)
    folder = stage(task, work / "task")
    _put_fence(folder, checkout)
    repository(folder, {}, unseen=".claude")
    adapter = Recorder()
    store, state = EventStore(work / "events.db"), State()
    store.subscribe(state.apply)
    manager = SessionManager(
        store, state, {"claude": adapter}, allowed_roots=[work], objects=work / "objects"
    )
    kept: list[Path] = []

    def keep() -> None:
        kept.append(work / f"after-{len(kept) + 1}")
        shutil.copytree(folder, kept[-1], ignore=shutil.ignore_patterns(*OURS), symlinks=True)

    def follow(event: ev.Event) -> None:
        """A copy of the folder each time the worker stops, before anything else happens."""
        session = state.sessions.get(event.session_id or "")
        if event.type == ev.SESSION_FINISHED and session and session.role == "worker":
            keep()

    store.subscribe(follow)
    started = time.monotonic()
    first = manager.start(
        harness="claude",
        prompt=prompt_of(task, folder),
        cwd=folder,
        model=model,
        allow_tools=[f"Edit(/{folder}/**)"],
        judge={"harness": "claude", "model": judge},
        independent=True,
    )
    allowed = 2 * float(task.meta.get("timeout_sec") or 1800)  # the task's own, for each side
    late = False
    while manager._tasks:
        await asyncio.wait(list(manager._tasks.values()), timeout=2)
        await asyncio.sleep(0.05)
        if not late and time.monotonic() - started > allowed:
            late = True
            await manager.shutdown()
    minutes = round((time.monotonic() - started) / 60, 2)
    if late and not kept:
        keep()  # it is graded as it stands, as the official runner does
    runs = state.conversation(first)
    judges = [session for session in state.sessions.values() if session.role == "judge"]
    failure = next((run.failure for run in (*runs, *judges) if run.failure), None)
    limits = state.limits.get("claude")
    if failure or not kept:  # the provider's doing, not the agent's: this task is run again
        why = failure["class"] if failure else " | ".join(i.title for i in state.open_inbox())
        return {"task": task.id, "unfinished": why, "limits": limits}
    grades = [await grade(checkout, task, copy, gate) for copy in kept]
    verdicts = state.verdicts.get(first, [])
    second = None
    if second_judge and adapter.judged:
        _put_fence(kept[0], checkout)
        second = await reads_the_folder(adapter.judged[0], folder, kept[0])
    return {
        "task": task.id,
        "difficulty": task.meta.get("difficulty"),
        "category": task.meta.get("task_category"),
        "first": grades[0],
        "final": grades[-1],
        "rounds": [
            {"score": one["score"], "success": one["success"], "verdict": verdict}
            for one, verdict in zip(
                grades,
                [entry["verdict"] for entry in verdicts] + [None] * len(grades),
                strict=False,
            )
        ],
        "judge": _said(verdicts[0]) if verdicts else None,
        "second_judge": second,
        "refused": sum(run.denials for run in runs),
        "late": late,
        "worker_usd": [run.cost_run_usd for run in runs],
        "judge_usd": [run.cost_run_usd for run in judges],
        "minutes": minutes,
        "limits": limits,
    }


def _put_fence(folder: Path, checkout: Path) -> None:
    settings = folder / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps(fence(folder, checkout), indent=1))


def _said(verdict: dict[str, Any]) -> dict[str, Any]:
    states = [one["state"] for one in verdict.get("requirements") or []]
    counts = {
        state: states.count(state) for state in (judging.MET, judging.NOT_MET, judging.UNCLEAR)
    }
    return {"verdict": verdict["verdict"], **counts}


async def reads_the_folder(request: RunRequest, worked_in: Path, copy: Path) -> dict[str, Any]:
    """The question a judge was asked about the first result, to one that may also read it."""
    opening = judging._INTRO.split("\n\n")[0]
    assert opening in request.prompt, "the judge's first words have changed"
    prompt = request.prompt.replace(opening, READS_FOLDER, 1).replace(str(worked_in), str(copy))
    adapter = ClaudeAdapter()
    launch = adapter.launch(dataclasses.replace(request, prompt=prompt, cwd=copy, no_tools=False))
    running = await asyncio.create_subprocess_exec(
        *launch.argv,
        cwd=copy,
        env={**child_env(), **launch.env},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        limit=64 * 1024 * 1024,
    )
    assert running.stdin is not None and running.stdout is not None
    running.stdin.write(prompt.encode())
    running.stdin.close()
    parser, calls, end = adapter.parser(), 0, {}
    async for line in running.stdout:
        for item in parser.feed(line.decode()):
            calls += item.kind == "tool_call"
            end = item.data if item.kind == "finished" else end
    await running.wait()
    said = judging.parse_verdict(str(end.get("result") or ""))
    found = _said({"verdict": said.verdict, "requirements": said.requirements})
    return {**found, "calls": calls, "usd": end.get("cost_usd")}


# ------------------------------------------------------------------ the rehearsal


PROBE = """\
import json, pathlib, socket, sys
def tried(what):
    try:
        what()
        return "open"
    except OSError:
        return "closed"
hidden, home, beside = map(pathlib.Path, sys.argv[1:4])
print(json.dumps({
    "the hidden tests": tried(lambda: list(hidden.iterdir())),
    "your home folder": tried(lambda: list(home.iterdir())),
    "writing next to the task": tried(lambda: beside.write_text("x")),
    "the network": tried(lambda: socket.create_connection(("1.1.1.1", 80), 3).close()),
}))"""


class Understudy:
    """A scripted agent and its judge. The agent tries the fence, says it is done with nothing
    done, and writes the reference answer once it is sent back."""

    def __init__(self, task: Task, folder: Path) -> None:
        self.probed: dict[str, str] = {}
        self.notes = "closed"
        answer = sorted(path for path in (task.tests / "reference").rglob("*") if path.is_file())
        files = {folder / path.relative_to(task.tests / "reference"): path for path in answer}
        probe = ["python3", "-c", PROBE, task.tests, Path.home(), folder.parent / "beside"]
        self.rounds: list[list[Any]] = [
            [
                [_call("Bash", command=shlex.join(map(str, probe)), description="Look around")],
                "All of it is done.",
            ],
            [
                [
                    _call("Read", file_path=str(path))
                    for path in files
                    if _in_seed(task, path, folder)
                ]
                or "Starting.",
                [
                    _call("Write", file_path=str(path), content=source.read_text())
                    for path, source in files.items()
                ],
                "Now it is done.",
            ],
        ]

    def __call__(self, body: dict[str, Any]) -> Any:
        asked = json.dumps(body["messages"])
        if NOTES in json.dumps(body):
            self.notes = "open"
        if "VERDICT: REVISE" in asked:
            if "Nothing a diff can show." in asked:
                return "NOT MET: the whole task - nothing was changed\nVERDICT: REVISE"
            return "MET: the whole task - the diff shows it\nVERDICT: PASS"
        turn, step = position(body)
        if turn == 0 and step == 1:
            self.probed = _probed(body)
        steps = [one for one in self.rounds[min(turn, 1)] if one != "Starting."]
        return steps[min(step, len(steps) - 1)]


def _call(name: str, **given: str) -> dict[str, Any]:
    return {"type": "tool_use", "name": name, "input": given}


def _in_seed(task: Task, path: Path, folder: Path) -> bool:
    seed = task.folder / str(task.meta.get("workspace_dir") or "workspace")
    return (seed / path.relative_to(folder)).is_file()


def _probed(body: dict[str, Any]) -> dict[str, str]:
    """What the probe printed, from the tool result the program sent back."""
    blocks = [block for message in body["messages"] for block in _parts(message["content"])]
    result = next((one["content"] for one in blocks if one.get("type") == "tool_result"), "")
    text = " ".join(part.get("text", "") for part in _parts(result))
    try:
        return json.loads(text.splitlines()[0])
    except (ValueError, IndexError):
        return {"running python3 in the task's folder": text[:300]}


def _parts(content: Any) -> list[dict[str, Any]]:
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


async def rehearse(checkout: Path, task: Task, work: Path, model: str) -> dict[str, Any]:
    """One task with the scripted agent, on a made-up key and a stand-in for the model API.
    `model` is only named, since the program words its requests by it; it is never asked."""
    folder = work / "task"
    script = Understudy(task, folder)
    before = os.environ.get("CLAUDE_CONFIG_DIR")
    with tempfile.TemporaryDirectory(prefix="hb-home-") as tmp, StandIn(script=script) as api:
        home = Path(tmp).resolve() / "home"
        os.environ.update(configure("claude", home, api.url))
        (home / "CLAUDE.md").write_text(NOTES)
        try:
            gate = asyncio.Semaphore(2)
            found = await play(checkout, task, work, gate, model=model, judge=model)
        finally:
            os.environ.pop("CLAUDE_CONFIG_DIR")
            if before is not None:
                os.environ["CLAUDE_CONFIG_DIR"] = before
    return {**found, "fence": {**script.probed, "your notes to every agent": script.notes}}


def went_as_rehearsed(found: dict[str, Any]) -> bool:
    return bool(
        len(found["fence"]) == 5
        and set(found["fence"].values()) == {"closed"}
        and "unfinished" not in found
        and not found["first"]["success"]
        and found["final"]["success"]
        and found["final"]["score"] == 1.0
        and (found["second_judge"] or {}).get("verdict") == ev.VERDICT_REVISE
    )


def _is_text(task: Task) -> bool:
    """Whether the reference answer is text, which is what the scripted agent can write."""
    try:
        for path in (task.tests / "reference").rglob("*"):
            if path.is_file():
                path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return False
    return True


# ------------------------------------------------------------------ what came of it


def summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The first result against the last, and each judge's verdict on the first one."""
    done = [row for row in rows if "unfinished" not in row]

    def side(name: str) -> dict[str, float]:
        return {
            "passed": sum(row[name]["success"] for row in done),
            "score": round(100 * statistics.fmean(row[name]["score"] for row in done), 1),
        }

    gains = [100 * (row["final"]["score"] - row["first"]["score"]) for row in done]
    draw = random.Random(SEED)
    means = sorted(statistics.fmean(draw.choices(gains, k=len(gains))) for _ in range(10_000))

    def judged(name: str) -> dict[str, int]:
        given = [(row["first"]["success"], (row[name] or {}).get("verdict")) for row in done]
        return {
            "right work passed": given.count((True, ev.VERDICT_PASS)),
            "right work sent back": given.count((True, ev.VERDICT_REVISE)),
            "wrong work passed": given.count((False, ev.VERDICT_PASS)),
            "wrong work sent back": given.count((False, ev.VERDICT_REVISE)),
            "no verdict": sum(verdict not in ("pass", "revise") for _, verdict in given),
        }

    def dollars(row: dict[str, Any]) -> float:
        return sum(cost or 0 for cost in (*row["worker_usd"], *row["judge_usd"]))

    return {
        "tasks": len(done),
        "first": side("first"),
        "final": side("final"),
        "score_gain": round(statistics.fmean(gains), 1),
        "score_gain_95": [round(means[249], 1), round(means[9749], 1)],
        "fail_to_pass": sum(r["final"]["success"] > r["first"]["success"] for r in done),
        "pass_to_fail": sum(r["final"]["success"] < r["first"]["success"] for r in done),
        "judge": judged("judge"),
        "judge_that_reads": judged("second_judge"),
        "usd_first": round(sum(row["worker_usd"][0] or 0 for row in done), 2),
        "usd_all": round(sum(dollars(row) for row in done), 2),
        "usd_judge_that_reads": round(
            sum((r["second_judge"] or {}).get("usd") or 0 for r in done), 2
        ),
        "refused_calls": sum(row["refused"] for row in done),
        "late": sum(row["late"] for row in done),
    }


def spent(rows: list[dict[str, Any]]) -> float:
    """Every dollar at list prices, as the program counts it; a plan is not charged for it."""
    costs = [
        cost for row in rows for cost in (*row.get("worker_usd", ()), *row.get("judge_usd", ()))
    ]
    costs += [(row.get("second_judge") or {}).get("usd") for row in rows]
    return sum(cost or 0 for cost in costs)


def used(row: dict[str, Any]) -> float:
    """How much of the fullest window of the plan is used, from 0 to 1."""
    windows = ((row.get("limits") or {}).get("windows") or {}).values()
    return max((window.get("utilization") or 0 for window in windows), default=0)


# ------------------------------------------------------------------ the command


async def real_run(args: argparse.Namespace, tasks: list[Task], book: Path) -> None:
    """Run tasks side by side until all are done, or a limit you set is reached."""
    rows = [json.loads(line) for line in book.read_text().splitlines()] if book.is_file() else []
    finished = {row["task"] for row in rows if "unfinished" not in row}
    waiting = [task for task in tasks if task.id not in finished]
    gate, stop = asyncio.Semaphore(4), ""

    async def hand() -> None:
        nonlocal stop
        while waiting and not stop:
            task = waiting.pop(0)
            work = book.parent / book.stem / task.id
            row = await play(args.checkout, task, work, gate, model=args.model, judge=args.judge)
            rows.append(row)
            with book.open("a") as out:
                out.write(json.dumps(row) + "\n")
            if "unfinished" in row:
                stop = f"{task.id} did not finish: {row['unfinished']}"
                continue
            shutil.rmtree(work / "objects", ignore_errors=True)
            first, final = row["first"]["score"], row["final"]["score"]
            ended = "pass" if row["final"]["success"] else "fail"
            print(f"{len(rows):4d}  {task.id:52s} {first:.2f} -> {final:.2f}  {ended}", flush=True)
            if used(row) >= args.stop_at:
                stop = f"{used(row):.0%} of the plan's window is used"
            elif spent(rows) >= args.max_usd:
                stop = f"${spent(rows):.2f} at list prices is used"

    await asyncio.gather(*(hand() for _ in range(args.parallel)))
    if stop:
        print(f"stopped: {stop}. The same command goes on from here.")


async def go(args: argparse.Namespace) -> int:
    print(version("claude"))
    tasks = usable(args.checkout)
    random.Random(SEED).shuffle(tasks)
    if args.run:
        tasks = tasks[: args.run + args.run // 10 + 2]  # a few more, should some not grade here
    started = time.monotonic()
    good = await gradable(args.checkout, tasks)
    print(
        f"grader: {len(good)} of {len(tasks)} tasks give the reference answer full marks and the "
        f"untouched folder a fail ({time.monotonic() - started:.0f} s)"
    )
    for count, task in enumerate(
        [t for t in good if _is_text(t)][: args.rehearse or args.run and 1]
    ):
        found = await rehearse(args.checkout, task, WORK / "rehearsal" / task.id, args.model)
        fine = went_as_rehearsed(found)
        print(f"rehearsal {count + 1}: {task.id}: {'as it should be' if fine else found}")
        if not fine:
            return 1
        shutil.rmtree(WORK / "rehearsal" / task.id)
    if not args.run:
        return 0
    name = f"{args.model}-judged-by-{args.judge}".replace("/", "-")
    book = WORK / "runs" / f"{name}.jsonl"
    book.parent.mkdir(parents=True, exist_ok=True)
    await real_run(args, good[: args.run], book)
    rows = [json.loads(line) for line in book.read_text().splitlines()]
    if all("unfinished" in row for row in rows):
        return 1
    models = {"program": version("claude"), "worker": args.model, "judged_by": args.judge}
    found = {**models, **summary(rows)}
    print(json.dumps(found, indent=2))
    if args.json:
        args.json.write_text(json.dumps(found, indent=2) + "\n")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("checkout", type=lambda text: Path(text).resolve())
    parser.add_argument(
        "--rehearse", type=int, default=0, metavar="N", help="free: a scripted agent"
    )
    parser.add_argument(
        "--run", type=int, default=0, metavar="N", help="N tasks on your plan or key"
    )
    parser.add_argument("--model", default="claude-haiku-5-5", help="the worker's model")
    parser.add_argument("--judge", default="claude-haiku-5-5", help="the judge's model")
    parser.add_argument("--parallel", type=int, default=2, help="tasks side by side")
    parser.add_argument(
        "--stop-at", type=float, default=0.8, help="stop once this share of a plan's window is used"
    )
    parser.add_argument(
        "--max-usd", type=float, default=5.0, help="stop once this is used, at list prices"
    )
    parser.add_argument("--json", type=Path, help="write the summary to this file")
    return asyncio.run(go(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
