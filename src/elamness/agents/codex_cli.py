"""Adapter for the OpenAI Codex CLI, through `codex exec --json`.

Elamness starts the `codex` program the user installed and signed in to. It
never reads Codex's credential files. Commands run inside Codex's own sandbox,
which Elamness always names on the command line: read-only, or workspace-write
when the person allows it. The sandbox and approvals are never switched off.

On Windows that sandbox has to be set up once, by the person, in Codex itself. Without
one Codex refuses every command and every edit, so a run starts there only when Codex says
that it is set up (see `CodexAdapter.blocked`).

The event shapes follow the definitions in Codex's source
(codex-rs/exec/src/exec_events.rs).

That stream gives a failed turn only as words. Codex's typed code for it
(`codex_error_info`) is in the thread's own session log, under $CODEX_HOME/sessions,
so once the process has ended a failed turn's finish is read from there.

The stream also gives token counts only for the whole turn, with no model. The session
log has each model call with its model, so a run's calls are read from it as Codex writes
them (see `CallLog`), and the turn's finish waits until the process has ended and the
last of them is in.
"""

from __future__ import annotations

import json
import re
import shlex
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import failures, system
from ..errors import ElamError
from ..usage import codex_home, codex_windows
from .base import (
    API_KEY,
    SUBSCRIPTION,
    HarnessInfo,
    Launch,
    Norm,
    RunRequest,
    SkillPlaces,
    digest,
    probe,
    shrink,
    truncate,
    usage_item,
)

# How long each status command may take when a session starts; detection can wait longer.
CONNECTION_PROBE_SECONDS = 3.0
READ_ONLY = "read-only"
WORKSPACE_WRITE = "workspace-write"
# Settings for a run that only reads, a judge or a planner. It starts no helper agents, whose
# calls cost as much as its own and which are not told what it was told, and it does not
# search the web, as a Claude Code judge does not. `agents.enabled` is in Codex from 0.145
# on (July 2026); the older switch for helpers, where a person turned it on, outranks it.
READING = ("agents.enabled=false", "features.multi_agent_v2=false", 'web_search="disabled"')
# Which of its sandboxes Codex uses on Windows, whatever the person's settings say: its default
# one, whose commands run as accounts of their own, so they cannot read Elamness's token. In the
# one for people who are not administrators ("unelevated") a command runs as the person, and
# only programs that ask for a proxy are kept off the network. The one it is building on
# Microsoft's MXC has not been tried here, and Codex may come to pick it by itself.
WINDOWS_SANDBOX = ('windows.sandbox="elevated"', "windows.allow_mxc=false")
# How long `codex doctor` gets to answer, and how long its yes is kept.
DOCTOR_SECONDS = 30.0
SET_UP_SECONDS = 600.0
# And for a judge on a result, which has all it judges by in its prompt: no commands.
NO_COMMANDS = ("features.shell_tool=false", "features.unified_exec=false")
# A thread id as Codex writes it into its session log's file name.
THREAD_ID = re.compile(r"^[0-9A-Za-z-]{8,64}$")
# How often a running turn's session logs are read for new calls, and how often the folders
# are looked through for a log not found yet (a helper agent's, say), in seconds.
CALLS_EVERY = 0.5
FIND_EVERY = 2.0
# How much of a log one read takes, and the longest unfinished line kept between reads.
READ_BYTES = 8 * 1024 * 1024
LONGEST_LINE = 4 * 1024 * 1024
# Codex hands a command to a shell and reports the two as one line. The shell is taken off it
# when it is the system's own, started as Codex starts one: anywhere else it could be any
# program, and a person should see that. What is left is read by that shell's rules (effects.py).
_POWERSHELL = ("-Command", "-NoProfile -Command")
_SHELLS = (
    (r"(?:/usr)?/bin/(zsh|bash|sh)", ("-lc", "-c")),
    (r"c:\\windows\\system32\\windowspowershell\\v1\.0\\(powershell)\.exe", _POWERSHELL),
    (r"c:\\program files\\powershell\\7\\(pwsh)\.exe", _POWERSHELL),
    (r"c:\\windows\\system32\\(cmd)\.exe", ("/c",)),
)
# A longer line is shown as it came: it is cut to a few of its characters anyway.
_LONGEST_SPLIT = 100_000
# A log line that holds a call or the service tier names one of these.
_WANTED = (b'"token_usage_record"', b'"raw_response_completed"', b'"thread_settings_applied"')


def read_failure(home: Path, thread_id: str | None) -> dict[str, Any] | None:
    """The typed failure of a thread's last turn, from Codex's own session log, or None.

    Only the last turn counts: each turn opens with `task_started` and closes with
    `task_complete`, whose `error.codex_error_info` names what stopped it. The log's last
    plan reading says when a used-up allowance resets.
    """
    if not thread_id or not THREAD_ID.match(thread_id):
        return None
    logs = sorted((home / "sessions").glob(f"*/*/*/rollout-*-{thread_id}.jsonl"))
    if not logs:
        return None
    info: Any = None
    limits: dict[str, Any] | None = None
    with logs[-1].open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not any(word in line for word in ('"task_', '"rate_limits"')):
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            payload = entry.get("payload") if isinstance(entry, dict) else None
            if not isinstance(payload, dict):
                continue
            if payload.get("type") == "task_started":
                info = None  # a new turn: only the last one says why the run stopped
            elif payload.get("type") == "task_complete":
                error = payload.get("error")
                info = error.get("codex_error_info") if isinstance(error, dict) else None
            if isinstance(payload.get("rate_limits"), dict):
                limits = payload["rate_limits"]
    return failures.codex_failure(info, codex_windows(limits) if limits else [])


def _when(entry: dict[str, Any]) -> float | None:
    """When Codex wrote a log line, in seconds since the epoch, or None."""
    stamp = entry.get("timestamp")
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _settings(payload: dict[str, Any]) -> tuple[str, str | None] | None:
    """The service tier ("default" when it names none) and the model a thread's settings
    line sets, or None for any other line."""
    if payload.get("type") != "thread_settings_applied":
        return None
    settings = payload.get("thread_settings")
    settings = settings if isinstance(settings, dict) else {}
    tier, model = settings.get("service_tier"), settings.get("model")
    return (
        truncate(tier, 100) if isinstance(tier, str) else "default",
        truncate(model, 200) if isinstance(model, str) else None,
    )


def _payload(line: bytes) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """A log line and its payload, or None when it is not one."""
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    payload = entry.get("payload") if isinstance(entry, dict) else None
    return (entry, payload) if isinstance(payload, dict) else None


def _call(response_id: Any, model: Any, counts: Any, tier: str | None) -> Norm | None:
    """One "usage" item from Codex's counts for one model response.

    Codex's input count holds its cached and written tokens too, and its output count holds
    the reasoning; the item takes the API names Elamness keeps for every agent, so its
    `input_tokens` is the plain part alone.
    """
    if not isinstance(counts, dict):
        return None

    def count(key: str) -> int | None:
        value = counts.get(key, 0)
        return (
            value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
        )

    whole, cached, written = (
        count("input_tokens"),
        count("cached_input_tokens"),
        count("cache_write_input_tokens"),
    )
    plain = None
    if (
        whole is not None
        and cached is not None
        and written is not None
        and cached + written <= whole
    ):
        plain = whole - cached - written
    return usage_item(
        response_id,
        model,
        {
            "input_tokens": plain,
            "output_tokens": count("output_tokens"),
            "cache_read_input_tokens": cached,
            "cache_creation_input_tokens": written,
            "service_tier": tier,
        },
        final=True,
    )


class CallLog:
    """Each model call of one run, read from Codex's own session logs as it writes them.

    Codex keeps a `token_usage_record` for each model response, with its model and counts,
    and a `raw_response_completed` event for each call of the reviewer that checks its
    approvals, some of which have no record. A helper agent Codex starts keeps its calls in a
    log of its own, whose first line names the thread that started it. Only this run's calls
    count: a resumed thread's log already holds the earlier runs' calls, so a line written
    before this run began is not one. Logs are read from the start (about 30 ms for a 40 MB
    one), which also gives each thread's newest settings, written at each turn's start: the
    service tier, and the model, for a record that names none (Codex leaves it out for a
    provider that is not OpenAI's).
    """

    def __init__(self, home: Path, since: float) -> None:
        self._home = home
        self._since = since
        self._threads: set[str] = set()
        # Each log being read: where the next read starts, the unfinished line read so far,
        # whether that line was too long to keep and is being passed over, and the tier and
        # the model its thread was last set to.
        self._logs: dict[Path, list[Any]] = {}
        self._checked: set[Path] = set()  # logs read far enough to know they are not this run's
        self._seen: set[str] = set()  # responses already counted
        self._read_at = 0.0
        self._find_at = 0.0

    def follow(self, thread_id: str) -> None:
        """Count a thread's calls: its log, wherever it is, or the one Codex makes for it."""
        if thread_id in self._threads or not THREAD_ID.match(thread_id):
            return
        self._threads.add(thread_id)
        self._find_at = 0.0  # a new thread's log is looked for at the next read
        try:
            logs = list((self._home / "sessions").glob(f"*/*/*/rollout-*-{thread_id}.jsonl"))
        except OSError:
            return
        for log in sorted(logs):
            self._logs.setdefault(log, [0, b"", False, None, None])

    def read(self, force: bool = False) -> list[Norm]:
        """The calls written since the last read; at most every CALLS_EVERY unless forced."""
        now = time.monotonic()
        if not force and now < self._read_at:
            return []
        self._read_at = now + CALLS_EVERY
        if self._threads and (force or now >= self._find_at):
            self._find_at = now + FIND_EVERY
            self._look()
        found: list[Norm] = []
        for log in list(self._logs):
            found += self._tail(log)
        return found

    def _look(self) -> None:
        """Start reading any new log of this run's threads, or of a helper agent of theirs."""
        try:
            folders = sorted((self._home / "sessions").glob("*/*/*"))
        except OSError:
            return
        for folder in folders:
            try:
                if folder.stat().st_mtime < self._since:
                    continue  # nothing was made in it since the run began
            except OSError:
                continue
            try:
                logs = sorted(folder.glob("rollout-*.jsonl"))  # by name: a parent's is older
            except OSError:
                continue
            for log in logs:
                if log in self._logs or log in self._checked:
                    continue
                meta = self._meta(log)
                if meta is None:
                    continue  # nothing whole in it yet
                thread, parent = meta
                if thread in self._threads or parent in self._threads:
                    if isinstance(thread, str):
                        self._threads.add(thread)
                    self._logs[log] = [0, b"", False, None, None]
                else:
                    self._checked.add(log)

    @staticmethod
    def _meta(log: Path) -> tuple[Any, Any] | None:
        """A log's own thread and the thread that started it, from its first line."""
        try:
            with log.open("rb") as handle:
                first = handle.readline(LONGEST_LINE)
        except OSError:
            return None
        if not first.endswith(b"\n"):
            # Not all written yet, or longer than any first line of Codex's: not this run's.
            return None if len(first) < LONGEST_LINE else (None, None)
        try:
            entry = json.loads(first)
        except ValueError:
            return (None, None)
        payload = entry.get("payload") if isinstance(entry, dict) else None
        if not isinstance(payload, dict):
            return (None, None)
        return (payload.get("id"), payload.get("parent_thread_id"))

    def _tail(self, log: Path) -> list[Norm]:
        """The calls in what has been written to a log since it was last read."""
        state = self._logs[log]
        found: list[Norm] = []
        try:
            with log.open("rb") as handle:
                handle.seek(state[0])
                while chunk := handle.read(READ_BYTES):
                    state[0] += len(chunk)
                    found += self._lines(state, chunk)
        except OSError:
            pass
        return found

    def _lines(self, state: list[Any], chunk: bytes) -> list[Norm]:
        """The calls in the whole lines a chunk ends; its unfinished line is kept for later."""
        lines = chunk.split(b"\n")
        lines[0] = state[1] + lines[0]
        rest = lines.pop()
        found: list[Norm] = []
        for index, line in enumerate(lines):
            if index == 0 and state[2]:
                state[2] = False  # the end of the line passed over
                continue
            norm = self._line(line, state)
            if norm is not None:
                found.append(norm)
        if state[2] or len(rest) > LONGEST_LINE:
            state[1], state[2] = b"", True
        else:
            state[1] = rest
        return found

    def _line(self, line: bytes, state: list[Any]) -> Norm | None:
        if not any(word in line for word in _WANTED):
            return None
        found = _payload(line)
        if found is None:
            return None
        entry, payload = found
        settings = _settings(payload)
        if settings is not None:
            state[3], state[4] = settings
            return None
        if entry.get("type") == "token_usage_record":
            model, counts = payload.get("model") or state[4], payload.get("usage")
        elif payload.get("type") == "raw_response_completed" and isinstance(
            payload.get("guardian"), dict
        ):
            model, counts = payload["guardian"].get("model"), payload.get("token_usage")
        else:
            return None
        when = _when(entry)
        if when is None or when < self._since:
            return None
        response = payload.get("response_id")
        if isinstance(response, str):
            if response in self._seen:
                return None
            self._seen.add(response)
        return _call(response, model, counts, state[3])


class CodexParser:
    """Reads the JSON lines `codex exec --json` prints."""

    def __init__(self, home: Path | None = None) -> None:
        self._last_message: str | None = None
        self._last_error: str | None = None
        self._finished = False
        # Where Codex keeps its session logs (None: $CODEX_HOME or ~/.codex), and this run's
        # thread, to read a failed turn's typed code from its log.
        self._home = home
        self._thread_id: str | None = None
        self._announced: set[str] = set()
        # Each model call, from the session logs. The parser is made just after the process
        # starts, and an earlier run of the thread has ended before that, so its last calls,
        # written a moment before a send-back starts this one, are not counted again.
        self._calls = CallLog(home or codex_home(), time.time())
        # A completed turn's counts, held until the process has ended and every call is in.
        self._completed: dict[str, Any] | None = None

    def feed(self, line: str) -> list[Norm]:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return []
        if not isinstance(event, dict):
            return []
        kind = event.get("type")
        if kind == "thread.started":
            thread = event.get("thread_id")
            self._thread_id = thread if isinstance(thread, str) else None
            if self._thread_id is not None:
                self._calls.follow(self._thread_id)
            return [Norm("started", {"harness_session_id": thread})]
        if kind in ("item.started", "item.completed"):
            item = event.get("item")
            found = self._item(item, kind == "item.completed") if isinstance(item, dict) else []
            return self._calls.read() + found
        if kind == "turn.completed":
            usage = event.get("usage")
            self._completed = usage if isinstance(usage, dict) else {}
            return self._calls.read(force=True)
        if kind == "turn.failed":
            error = event.get("error")
            self._last_error = str(error.get("message") if isinstance(error, dict) else error)
            return []  # finished in close(): the session log is complete once Codex exits
        if kind == "error":
            self._last_error = str(event.get("message") or "error")
        return []

    def close(self, returncode: int, stderr_tail: str) -> list[Norm]:
        calls = self._calls.read(force=True)
        if self._finished:
            return calls
        if self._completed is not None:
            return calls + self._finish(True, self._completed)
        if self._last_error is None:
            return calls
        # A failed turn, or an error reported for a turn that never closed.
        return calls + self._finish(False, None, self._session_failure())

    def _session_failure(self) -> dict[str, Any] | None:
        try:
            return read_failure(self._home or codex_home(), self._thread_id)
        except Exception:  # noqa: BLE001 - not knowing why means an ordinary failure
            return None

    def _finish(self, ok: bool, usage: Any, failure: dict[str, Any] | None = None) -> list[Norm]:
        if self._finished:
            return []
        self._finished = True
        usage = usage if isinstance(usage, dict) else {}
        return [
            Norm(
                "finished",
                {
                    "ok": ok,
                    "result": self._last_message if ok else None,
                    "error": None if ok else truncate(self._last_error or "failed", 2000),
                    **({"failure": failure} if failure else {}),
                    "usage": {
                        key: usage.get(key)
                        for key in (
                            "input_tokens",
                            "cached_input_tokens",
                            "cache_write_input_tokens",
                            "output_tokens",
                            "reasoning_output_tokens",
                        )
                        if usage.get(key) is not None
                    },
                },
            )
        ]

    def _item(self, item: dict[str, Any], completed: bool) -> list[Norm]:
        kind = item.get("type")
        item_id = str(item.get("id"))
        if kind == "agent_message":
            text = str(item.get("text") or "")
            if not completed or not text.strip():
                return []
            self._last_message = text
            return [Norm("message", {"text": truncate(text)})]
        if kind == "error":
            self._last_error = str(item.get("message") or "error")
            return []
        call = _tool_call(kind, item)
        if call is None:
            return []  # reasoning, todo lists and anything newer than this adapter
        name, tool_input, whole = call
        found: list[Norm] = []
        if item_id not in self._announced:
            self._announced.add(item_id)
            found.append(
                Norm(
                    "tool_call",
                    {
                        "tool_use_id": item_id,
                        "name": name,
                        "input": tool_input,
                        "call_digest": digest([name, whole]),
                    },
                )
            )
        if not completed:
            return found
        status = item.get("status")
        if status == "declined":
            found.append(
                Norm(
                    "denied",
                    {
                        "tool_use_id": item_id,
                        "tool_name": name,
                        "input": tool_input,
                        "message": "Codex declined this under its sandbox and approval policy",
                        "rule": None,
                    },
                )
            )
            return found
        failed = status == "failed" or item.get("exit_code") not in (None, 0)
        output = item.get("aggregated_output")
        if output is None and isinstance(item.get("error"), dict):
            output = item["error"].get("message")
        found.append(
            Norm(
                "tool_result",
                {
                    "tool_use_id": item_id,
                    "is_error": bool(failed),
                    "content": truncate(str(output or ""), 4000),
                    "result_digest": digest([bool(failed), item.get("exit_code"), output]),
                },
            )
        )
        return found


def _without_shell(whole: str) -> tuple[str, str | None]:
    """The command line Codex gave to a shell, and that shell's name; or all of it, and None
    when there is no shell to take off."""
    if len(whole) > _LONGEST_SPLIT:
        return whole, None
    try:
        program, *flags, line = shlex.split(whole)
    except ValueError:  # one word, or a quote left open
        return whole, None
    for pattern, ways in _SHELLS:
        found = re.fullmatch(pattern, program, re.IGNORECASE)
        if found and " ".join(flags) in ways:
            return line, found[1].lower()
    return whole, None


def _tool_call(kind: Any, item: dict[str, Any]) -> tuple[str, Any, Any] | None:
    """The tool's name, its input as the log keeps it, and its whole input."""
    if kind == "command_execution":
        command = item.get("command")
        line, shell = _without_shell(str(command or ""))
        said = {"command": truncate(line, 2000), **({"shell": shell} if shell else {})}
        return ("shell", said, command)
    if kind == "file_change":
        changes = item.get("changes") or []
        return ("apply_patch", {"changes": shrink(changes)}, changes)
    if kind == "mcp_tool_call":
        name = f"mcp__{item.get('server')}__{item.get('tool')}"
        arguments = item.get("arguments") or {}
        return (name, shrink(arguments), arguments)
    if kind == "web_search":
        query = item.get("query")
        return ("web_search", {"query": truncate(str(query or ""), 500)}, query)
    return None


class CodexAdapter:
    name = "codex"
    supports_resume = True

    def __init__(self, program: str = "codex") -> None:
        self._program = program
        self._set_up_until: float | None = None  # by time.monotonic()

    def blocked(self) -> str | None:
        """On Windows: that Codex's own sandbox is not set up there, or that Codex does not
        say. Codex itself is asked, before each run and until it says yes; that is then kept
        for a while. Were it wrong by then, Codex would ask Windows for an administrator in
        the middle of the run, and refuse its commands without one."""
        if not system.WINDOWS:
            return None
        command = system.command(self._program)
        if command is None:
            return None  # its start fails, and says so
        if self._set_up_until is not None and time.monotonic() < self._set_up_until:
            return None
        settings = [word for setting in WINDOWS_SANDBOX for word in ("-c", setting)]
        _, report = probe([*command, *settings, "doctor", "--json"], DOCTOR_SECONDS, errors=False)
        reason = _sandbox_missing(report)
        if reason is None:
            self._set_up_until = time.monotonic() + SET_UP_SECONDS
        return reason

    def detect(self) -> HarnessInfo:
        command = system.command(self._program)
        if command is None:
            return HarnessInfo(
                name=self.name,
                installed=False,
                supports_resume=True,
                note="The Codex CLI is not on PATH. Install it, then run `codex login`.",
            )
        version = _version(probe([*command, "--version"])[1])
        code, status = probe([*command, "login", "status"], timeout=20)
        signed_in, note, _ = _login(code, status)
        blocked = self.blocked()
        return HarnessInfo(
            name=self.name,
            installed=True,
            path=command[-1],
            version=version,
            signed_in=signed_in,
            supports_resume=True,
            note=f"{note.removesuffix('.')}. {blocked}" if blocked else note,
            blocked=blocked,
        )

    def launch(self, request: RunRequest) -> Launch:
        if request.once:
            raise ElamError("codex takes no call approved once; only Claude Code runs do")
        if request.beside is not None or request.skills_off:
            # Its own --add-dir would let it write there.
            raise ElamError("codex finds skills in the project; it takes none for one run")
        unknown = [rule for rule in request.allow_tools if rule != WORKSPACE_WRITE]
        if unknown:
            raise ElamError(
                f'codex takes one allow rule, "{WORKSPACE_WRITE}", which lets it edit files in '
                f"the working directory; got {unknown[0]!r}"
            )
        command = system.command(self._program) or [self._program]
        # Always stated, so the user's Codex configuration cannot make it wider.
        sandbox = WORKSPACE_WRITE if WORKSPACE_WRITE in request.allow_tools else READ_ONLY
        if request.resume_id:
            argv = [*command, "exec", "resume", "--json", "-c", f'sandbox_mode="{sandbox}"']
        else:
            argv = [*command, "exec", "--json", "--sandbox", sandbox]
        if system.WINDOWS:
            argv += [word for setting in WINDOWS_SANDBOX for word in ("-c", setting)]
        if request.read_only:
            settings = (*READING, *NO_COMMANDS) if request.no_tools else READING
            argv += [word for setting in settings for word in ("-c", setting)]
        if request.model:
            argv += ["--model", request.model]
        if request.resume_id:
            argv.append(request.resume_id)
        argv.append("-")  # the prompt is read from standard input
        return Launch(argv=argv, stdin_text=request.prompt)

    def skill_places(self) -> SkillPlaces:
        """Codex reads skills from the project and the person's own folders, and has no option
        that adds a folder or switches a skill off beside what its configuration says."""
        person = (Path.home() / ".agents" / "skills", Path("/etc/codex/skills"))
        return SkillPlaces(".agents/skills", person, needs_git=True)

    def parser(self) -> CodexParser:
        return CodexParser()

    def connection(self) -> dict[str, Any]:
        """Codex's stream does not say how it is connected; its status commands do.

        The same two commands `detect` runs, with short time limits. Anything that fails
        or says nothing clear leaves that fact out: not known, never a subscription.
        """
        try:
            command = system.command(self._program)
            if command is None:
                return {}
            facts: dict[str, Any] = {}
            code, out = probe([*command, "--version"], timeout=CONNECTION_PROBE_SECONDS)
            version = _version(out) if code == 0 else None
            if version:
                facts["harness_version"] = version
            code, status = probe([*command, "login", "status"], timeout=CONNECTION_PROBE_SECONDS)
            _, _, billing = _login(code, status)
            if billing is not None:
                facts["billing"] = billing
                # Its first line, without what may follow " - " (part of a key, masked).
                said = status.strip().splitlines()[0].split(" - ")[0].strip()
                facts["billing_source"] = truncate(said, 200)
            return facts
        except Exception:  # noqa: BLE001 - not knowing must never fail a run
            return {}

    def workspace_rules(self, workspace: Path) -> list[str]:
        # workspace-write also lets Codex run commands, and it has never been run for
        # real through Elamness. A person turns it on; it is not a default.
        return []


def _sandbox_missing(report: str) -> str | None:
    """Why Codex cannot use the sandbox Elamness names on Windows, from what `codex doctor
    --json` says of it, or None when it is set up. The shape is that of codex-cli 0.180.0."""
    try:
        said = json.loads(report)
        check = said["checks"]["sandbox.helpers"]
        kind, state = check["details"]["sandbox backend"], check["details"]
    except (ValueError, KeyError, TypeError):
        return (
            "Codex does not say whether its own Windows sandbox is set up, so no Codex run "
            "starts. Update Codex, then see what `codex doctor` says of the sandbox."
        )
    if kind != "elevated" or state.get("sandbox provisioning") != "complete":
        return (
            "Codex's own Windows sandbox is not set up, and without it Codex runs no command "
            'and edits no file. Start `codex` in a terminal and choose "Set up default '
            'sandbox", or type /setup-default-sandbox there. Windows asks for an '
            "administrator once."
        )
    if check.get("status") != "fail":
        return None
    issues = check.get("issues")
    causes = [
        str(issue["cause"])
        for issue in (issues if isinstance(issues, list) else [])
        if isinstance(issue, dict) and issue.get("severity") == "fail" and issue.get("cause")
    ]
    why = truncate(causes[0], 200) if causes else "its own check of it fails"
    return f"Codex's own Windows sandbox cannot be used: {why}. See `codex doctor` for what to do."


def _version(output: str) -> str | None:
    words = output.split()
    return truncate(words[-1], 100) if words else None


def _login(code: int, status: str) -> tuple[bool, str, str | None]:
    """Whether `codex login status` says signed in, a note for a person, and the billing."""
    if code != 0:
        return False, "Not signed in. Run `codex login`.", None
    lowered = status.lower()
    if "chatgpt" in lowered:
        return True, "signed in with a ChatGPT plan", SUBSCRIPTION
    if "api key" in lowered:
        return True, "signed in with an API key", API_KEY
    return True, "signed in", None
