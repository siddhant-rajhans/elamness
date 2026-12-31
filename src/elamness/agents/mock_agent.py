"""A stand-in agent for tests and demos. It spends no tokens and needs no login.

It reads a prompt on stdin and prints one JSON object per line. Plain lines are
echoed as messages. Lines starting with "!" are directives:

    !sleep SECONDS          wait
    !waitfor PATH [SECONDS] wait until a file exists, for at most SECONDS (default 30)
    !tool NAME JSON         a tool call that succeeds
    !toolerr NAME JSON      a tool call that runs and reports an error
    !deny NAME JSON         a tool call that needs approval; it is refused unless
                            the tool was allowed with --allow NAME
    !refuse NAME JSON       a tool call that is refused whatever was allowed
    !slow SECONDS NAME JSON a tool call that succeeds after SECONDS
    !cat PATH               print a file's first line, unless the path was given
                            with --protect, in which case the read is refused
    !write PATH TEXT        write a file under the working directory; refused when
                            the agent was started with --read-only
    !say TEXT               one message, with "\\n" in TEXT standing for a new line
    !skill NAME             open a skill and do what it says, line by line, when the
                            agent has one of this name; nothing when it has none
    !env NAME               say whether an environment variable reached the agent
    !spawn SECONDS          leave a background process running, and say its pid
    !hold SECONDS [MODE]    the same, but the process keeps this agent's output open.
                            MODE "stubborn" also ignores a polite request to stop;
                            MODE "detached" leaves the agent's process group
    !keysource WORD         report this API key source on the first line ("none" for a
                            sign-in); read before anything else, wherever it stands
    !usage JSON             one model call with what it used, for example
                            {"model": "claude-haiku-5-5", "input_tokens": 3,
                            "output_tokens": 2, "final": true}
    !finish JSON            extra fields for the last line, such as "cost_usd"
    !fail MESSAGE           finish with an error
    !providerfail CLASS [RESETS_AT]
                            finish as stopped by the provider: a class of failures.py
                            (signed_out, limit, ...) and, for a limit, when it resets
    !crash                  exit without finishing

The free demo's task is the one thing it does in plain words (see `_demo`).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

# The free demo's task, and the line of its practice project that it changes. demo.py makes
# the project and starts the run.
DEMO_TASK = "Make greet() say the person's name."
DEMO_FILE = "greet.py"
DEMO_OLD = 'return "Hello!"'
DEMO_NEW = 'return f"Hello, {name}!"'
# That first try breaks greet() without a name, which the project's test finds, and this is
# what it writes when the check has sent it back.
DEMO_TEST = "test_greet.py"
DEMO_BETTER = 'return f"Hello, {name}!" if name else "Hello!"'
CHECK_FAILED = "The check did not pass."
DEMO_NOTE = "# Your note: "
DEMO_NOTE_LIMIT = 200
DEMO_STEP = 0.4
# How its session's id starts, so that a run which continues the demo is known as one.
DEMO_SESSION = "demo-"
# How Elamness's own words before a person's note start; a follow-up has none.
SENT_BACK = "Your work was reviewed and sent back"


def emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def _demo(prompt: str, resumed: bool) -> str:
    """The free demo: one small task in the steps an agent takes, each slow enough to be seen.
    A script cannot carry out a note it is sent back with, so it writes the note into the
    file, where the next review shows that it arrived. Returns its last message."""
    target = Path.cwd() / DEMO_FILE
    text = target.read_text(encoding="utf-8") if target.is_file() else ""

    def call(number: int, name: str, details: dict) -> None:
        time.sleep(DEMO_STEP)
        details = {"file_path": DEMO_FILE, **details}
        emit({"type": "tool", "id": f"call-{number}", "name": name, "input": details})
        emit({"type": "tool_result", "id": f"call-{number}", "content": "ok", "is_error": False})

    def say(words: str) -> str:
        emit({"type": "message", "text": words})
        return words

    if DEMO_OLD in text:
        call(1, "Read", {})
        say("greet() is given a name and never uses it. I will put it in the greeting.")
        target.write_text(text.replace(DEMO_OLD, DEMO_NEW), encoding="utf-8", newline="\n")
        call(2, "Edit", {"old_string": DEMO_OLD, "new_string": DEMO_NEW})
        time.sleep(DEMO_STEP)
        return say('Done: greet("Ada") returns "Hello, Ada!" now.')
    if resumed and prompt.startswith(CHECK_FAILED) and DEMO_NEW in text:
        call(1, "Read", {})
        say('Without a name, greet() says "Hello, None!" now. It said "Hello!" before.')
        target.write_text(text.replace(DEMO_NEW, DEMO_BETTER), encoding="utf-8", newline="\n")
        call(2, "Edit", {"old_string": DEMO_NEW, "new_string": DEMO_BETTER})
        time.sleep(DEMO_STEP)
        return say('Fixed: greet() says "Hello!" again, and greet("Ada") says "Hello, Ada!".')
    if resumed and text:
        words, _, note = prompt.partition("\n\n")
        said = note if words.startswith(SENT_BACK) else prompt
        note = DEMO_NOTE + " ".join(said.split())[:DEMO_NOTE_LIMIT]
        say("I am a script and cannot carry out a note, so I will put yours in the file.")
        before = text.partition(f"\n\n\n{DEMO_NOTE}")[0].rstrip("\n")
        target.write_text(f"{before}\n\n\n{note}\n", encoding="utf-8", newline="\n")
        call(1, "Edit", {"old_string": "", "new_string": note})
        return say(f"Your note is at the end of {DEMO_FILE}. A real agent would carry it out.")
    return say("There is no practice project in this folder, so I changed nothing.")


def _json_arg(text: str) -> dict:
    try:
        value = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        return {"raw": text}
    return value if isinstance(value, dict) else {"value": value}


def _skills(beside: str | None, off: list[str]) -> dict[str, list[str]]:
    """The skills this run has, by name, each with the lines below its fields: those of the
    project, for either agent, and those of the folder beside it."""
    places = [Path.cwd() / ".agents", Path.cwd() / ".claude"]
    places += [Path(beside) / ".claude"] if beside else []
    found: dict[str, list[str]] = {}
    for place in places:
        for file in sorted(place.glob("skills/*/SKILL.md")):
            lines = file.read_text(encoding="utf-8").splitlines()
            end = lines.index("---", 1) + 1 if lines[:1] == ["---"] and "---" in lines[1:] else 0
            if file.parent.name not in off:
                found[file.parent.name] = lines[end:]
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mock-agent")
    parser.add_argument("--resume")
    parser.add_argument("--model", default="mock-1")
    parser.add_argument("--allow", action="append", default=[])
    parser.add_argument("--protect", action="append", default=[])
    parser.add_argument("--read-only", action="store_true")
    parser.add_argument("--beside")
    parser.add_argument("--skill-off", action="append", default=[])
    args = parser.parse_args(argv)

    for stream in (sys.stdin, sys.stdout):  # Windows would read an old code page
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8")
    prompt = sys.stdin.read()
    # What a run with a check is told of it comes before the task (checking.task_note).
    asked = prompt.rpartition("\n\nThe task:\n")[2].strip()
    demo = asked == DEMO_TASK or (args.resume or "").startswith(DEMO_SESSION)
    session = args.resume or f"{DEMO_SESSION if demo else 'mock-'}{secrets.token_hex(4)}"
    start = {"type": "start", "session": session, "model": args.model}
    for raw in prompt.splitlines():
        if raw.strip().startswith("!keysource "):
            start["key_source"] = raw.strip().partition(" ")[2]
        if raw.strip().startswith("!mode "):  # the permission mode it says it runs in
            start["permission_mode"] = raw.strip().partition(" ")[2]
    skills = _skills(args.beside, args.skill_off)
    if args.beside or args.skill_off:
        start["skills"] = sorted(skills)
    emit(start)
    finish_extra: dict = {}

    last_message = _demo(prompt, bool(args.resume)) if demo else ""
    calls = 0
    left = [] if demo else prompt.splitlines()
    while left:
        line = left.pop(0).strip()
        if not line:
            continue
        if not line.startswith("!"):
            last_message = line
            emit({"type": "message", "text": line})
            continue
        directive, _, rest = line[1:].partition(" ")
        if directive == "sleep":
            time.sleep(float(rest or 0))
        elif directive == "waitfor":
            path, _, limit = rest.partition(" ")
            deadline = time.monotonic() + float(limit or 30)
            while not (Path.cwd() / path).exists() and time.monotonic() < deadline:
                time.sleep(0.02)
        elif directive == "slow":
            seconds, _, spec = rest.partition(" ")
            name, _, payload = spec.partition(" ")
            calls += 1
            call_id = f"call-{calls}"
            emit({"type": "tool", "id": call_id, "name": name, "input": _json_arg(payload)})
            time.sleep(float(seconds or 0))
            emit({"type": "tool_result", "id": call_id, "content": "ok", "is_error": False})
        elif directive in ("tool", "toolerr", "deny", "refuse"):
            name, _, payload = rest.partition(" ")
            calls += 1
            call_id = f"call-{calls}"
            tool_input = _json_arg(payload)
            emit({"type": "tool", "id": call_id, "name": name, "input": tool_input})
            if directive == "refuse" or (directive == "deny" and name not in args.allow):
                emit(
                    {
                        "type": "denied",
                        "id": call_id,
                        "name": name,
                        "input": tool_input,
                        "message": f"{name} needs approval",
                    }
                )
            else:
                failed = directive == "toolerr"
                content = "it failed" if failed else "ok"
                emit({"type": "tool_result", "id": call_id, "content": content, "is_error": failed})
        elif directive == "cat":
            calls += 1
            call_id = f"call-{calls}"
            target = (Path.cwd() / rest).resolve()
            emit({"type": "tool", "id": call_id, "name": "Read", "input": {"file_path": rest}})
            guarded = [Path(path).resolve() for path in args.protect]
            if any(target == path or path in target.parents for path in guarded):
                emit(
                    {
                        "type": "denied",
                        "id": call_id,
                        "name": "",
                        "input": {"file_path": rest},
                        "message": "that path is protected",
                    }
                )
            else:
                first = target.read_text(encoding="utf-8").splitlines()[:1]
                emit({"type": "tool_result", "id": call_id, "content": "ok", "is_error": False})
                emit({"type": "message", "text": first[0] if first else ""})
        elif directive == "skill":
            if rest in skills:
                calls += 1
                call_id = f"call-{calls}"
                emit({"type": "tool", "id": call_id, "name": "Skill", "input": {"skill": rest}})
                emit({"type": "tool_result", "id": call_id, "content": "ok", "is_error": False})
                left = [*skills[rest], *left]
        elif directive == "say":
            last_message = rest.replace("\\n", "\n")
            emit({"type": "message", "text": last_message})
        elif directive == "write" and args.read_only:
            calls += 1
            emit({"type": "tool", "id": f"call-{calls}", "name": "Write", "input": {"file": rest}})
            emit(
                {
                    "type": "denied",
                    "id": f"call-{calls}",
                    "name": "",
                    "input": {"file": rest},
                    "message": "this run is read-only",
                }
            )
        elif directive == "write":
            path, _, text = rest.partition(" ")
            target = Path.cwd() / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text + "\n", encoding="utf-8")
            emit({"type": "message", "text": f"wrote {path}"})
        elif directive == "env":
            state = "is set" if rest in os.environ else "is not set"
            emit({"type": "message", "text": f"{rest} {state}"})
        elif directive == "spawn":
            # "detached" starts it as the leader of a session and group of its own, as
            # Claude Code starts each command's shell; "stubborn" also ignores a polite stop.
            seconds, _, mode = rest.partition(" ")
            child = subprocess.Popen(  # noqa: S603 - fixed program, used only in tests
                [
                    sys.executable,
                    "-c",
                    ("import signal; signal.signal(15, signal.SIG_IGN); " * (mode == "stubborn"))
                    + f"import time; time.sleep({float(seconds or 60)})",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=mode in ("detached", "stubborn"),
            )
            emit({"type": "message", "text": f"spawned {child.pid}"})
        elif directive == "hold":
            seconds, _, mode = rest.partition(" ")
            setup = {
                "stubborn": "signal.signal(signal.SIGTERM, signal.SIG_IGN); ",
                "detached": "os.setsid(); ",
            }.get(mode, "")
            child = subprocess.Popen(  # noqa: S603 - fixed program, used only in tests
                [
                    sys.executable,
                    "-c",
                    f"import os, signal, time; {setup}time.sleep({float(seconds or 60)})",
                ],
                stdin=subprocess.DEVNULL,  # stdout and stderr are inherited on purpose
            )
            emit({"type": "message", "text": f"spawned {child.pid}"})
        elif directive == "usage":
            emit({**_json_arg(rest), "type": "usage"})
        elif directive == "finish":
            finish_extra = _json_arg(rest)
        elif directive == "fail":
            emit({"type": "finish", "ok": False, "error": rest or "failed"})
            return 1
        elif directive == "providerfail":
            kind, _, resets_at = rest.partition(" ")
            failure = {"class": kind, "code": "mock", "resets_at": resets_at.strip() or None}
            emit({"type": "finish", "ok": False, "error": f"stopped: {kind}", "failure": failure})
            return 1
        elif directive == "crash":
            return 3

    emit(
        {
            "type": "finish",
            "ok": True,
            "result": last_message or "done",
            "usage": {"input_tokens": len(prompt.split()), "output_tokens": 1},
            **finish_extra,
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
