"""`elam`, the terminal client. It only talks to the daemon's HTTP API."""

from __future__ import annotations

import argparse
import asyncio
import http.client
import json
import shlex
import sys
import tempfile
import threading
import time
import webbrowser
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from . import __version__, budgets, checking, render, sandbox, system
from . import events as ev
from .agents.env import GRANTS, child_env
from .config import DEFAULT_PORT, Paths, default_home
from .core import in_use
from .daemon import main as daemon_main
from .errors import ElamError
from .repetition import FAILED_AT, WORKED_AT, Repeats
from .state import COPIES_DAYS
from .words import at_work, counted, noun, plural

HEALTH = "/v1/health"
REQUEST_TIMEOUT = 60.0
# For what reads or deletes whole folders of copies, which may be large.
COPIES_TIMEOUT = 1800.0
# How long `elam stop` waits for the daemon to be gone. Agents get a few seconds to end, and
# a landing the time to remove its checkout.
STOP_TIMEOUT = 60.0
# How long `elam demo` waits for its own daemon to answer.
DEMO_TIMEOUT = 30.0
EXIT_NEEDS_PERSON = 3
EXIT_TIMED_OUT = 124
DEFAULT_SANDBOX_TIMEOUT = 600.0


class CliError(Exception):
    """Something to tell the person, without a traceback."""


class NotRunning(CliError):
    def __init__(self) -> None:
        super().__init__("the Elamness daemon is not running; start it with: elam daemon")


class NoSuchRoute(CliError):
    """The daemon does not know what it was asked for."""


class Client:
    """A small HTTP client for the daemon. Loopback only, so the standard library is enough."""

    def __init__(self, home: Path, port: int | None = None) -> None:
        paths = Paths(home)
        self._home = home
        try:
            self._token = paths.token.read_text(encoding="utf-8").strip()
        except OSError:
            raise NotRunning() from None
        # A daemon records its port while it runs. Without that, whatever listens on the usual
        # port is another program, which must not get the token.
        port = port or _recorded_port(paths)
        if port is None:
            raise NotRunning()
        self.port = port

    def page_url(self) -> str:
        """The web screen's address, with the token in the fragment.

        A browser never sends the fragment to a server, so the token stays out of
        request lines and logs. The page reads it from there and then removes it.
        """
        return f"http://127.0.0.1:{self.port}/#token={quote(self._token, safe='')}"

    def _open(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None,
        body: Any,
        accept: str,
        timeout: float | None = None,
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        headers = {"Authorization": f"Bearer {self._token}", "Accept": accept}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        query = {key: value for key, value in (params or {}).items() if value is not None}
        url = path + ("?" + urlencode(query) if query else "")
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.port, timeout=timeout or REQUEST_TIMEOUT
        )
        try:
            connection.request(method, url, body=data, headers=headers)
            response = connection.getresponse()
        except ConnectionRefusedError:
            connection.close()
            raise NotRunning() from None
        except (OSError, http.client.HTTPException) as exc:
            connection.close()
            raise CliError(f"could not reach the daemon: {exc}") from None
        if response.status == 401:
            connection.close()
            raise CliError(f"what answers on port {self.port} is not the daemon of {self._home}")
        return connection, response

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        connection, response = self._open(method, path, params, body, "application/json", timeout)
        try:
            raw = response.read()
        except (OSError, http.client.HTTPException) as exc:
            raise CliError(f"could not reach the daemon: {exc}") from None
        finally:
            connection.close()
        try:
            return _payload(response.status, raw)
        except NoSuchRoute:
            if path == HEALTH:
                raise
            version = self.request("GET", HEALTH).get("version")
            if version == __version__:
                raise
            raise NoSuchRoute(
                f"the daemon still runs Elamness {version}, which cannot do this, and this elam "
                f"is {__version__}. Stop it with: elam stop, and start it again as it says"
            ) from None

    def events(self, *, after: int = 0, session_id: str | None = None) -> Iterator[dict[str, Any]]:
        """Follow the event stream. Ends when the daemon closes it or goes quiet."""
        params = {"after": after, "session_id": session_id}
        connection, response = self._open(
            "GET", "/v1/events/stream", params, None, "text/event-stream"
        )
        try:
            if response.status != 200:
                _payload(response.status, response.read())
            while True:
                # The daemon sends a keepalive line every few seconds, so a read
                # that times out means it is gone.
                line = response.readline()
                if not line:
                    return
                if line.startswith(b"data: "):
                    yield json.loads(line[6:])
        except (OSError, http.client.HTTPException):
            return
        finally:
            connection.close()


def _recorded_port(paths: Paths) -> int | None:
    try:
        return int(json.loads((paths.home / "daemon.json").read_text(encoding="utf-8"))["port"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _payload(status: int, raw: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw) if raw else {}
    except ValueError:
        payload = {}
    if status >= 400:
        error = payload.get("error") if isinstance(payload, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        # A thing that is not there has a code of its own; this is an address nobody knows.
        unknown = status == 404 and isinstance(error, dict) and error.get("code") == "http_error"
        kind = NoSuchRoute if unknown else CliError
        raise kind(message or f"the daemon answered {status}")
    return payload if isinstance(payload, dict) else {}


# ------------------------------------------------------------------- helpers


def _client(args: argparse.Namespace) -> Client:
    return Client(args.home or default_home(), args.port)


def _emit(args: argparse.Namespace, payload: Any) -> bool:
    """Print the raw payload when --json was given. Returns True if it did."""
    if args.json:
        print(json_text(payload, indent=2))
        return True
    return False


def json_text(payload: Any, **options: Any) -> str:
    """JSON in plain printable ASCII, for `--json`.

    With `ensure_ascii`, every character outside printable ASCII, DEL included, is
    written as an escape. The JSON loses nothing, and a terminal has nothing to act on.
    """
    return json.dumps(payload, ensure_ascii=True, **options)


def _resolve(client: Client, kind: str, ref: str) -> str:
    """Accept a full id or any unique prefix of one, with or without its type prefix."""
    if kind == "session":
        ids = [s["id"] for s in client.request("GET", "/v1/sessions")["sessions"]]
    elif kind == "rule":
        ids = [rule["id"] for rule in client.request("GET", "/v1/rules")["rules"]]
    elif kind == "budget":
        ids = [found["id"] for found in client.request("GET", "/v1/budgets")["budgets"]]
    elif kind == "plan":
        ids = [plan["id"] for plan in client.request("GET", "/v1/plans")["plans"]]
    elif kind == "task":
        ids = [task["id"] for task in client.request("GET", "/v1/tasks")["tasks"]]
    elif kind == "trial":
        ids = [trial["id"] for trial in client.request("GET", "/v1/trials")["trials"]]
    elif kind == "landing":
        ids = [found["id"] for found in client.request("GET", "/v1/landings")["landings"]]
    elif kind == "workspace":
        workspaces = client.request("GET", "/v1/workspaces")["workspaces"]
        named = [w["id"] for w in workspaces if w["name"] == ref]
        if len(named) == 1:
            return named[0]
        ids = [w["id"] for w in workspaces]
    else:
        found = client.request("GET", "/v1/inbox", params={"status": "all"})
        ids = [item["id"] for item in found["items"]]
    if ref in ids:
        return ref
    matches = [i for i in ids if i.startswith(ref) or i.partition("_")[2].startswith(ref)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise CliError(f"no {kind} matches {ref!r}")
    raise CliError(f"{ref!r} matches {len(matches)} {kind}s; give more characters")


def _prompt(words: list[str]) -> str:
    """The prompt as typed, or standard input when it is given as "-"."""
    if words == ["-"]:
        return sys.stdin.read()
    return " ".join(words)


def _env_names(args: argparse.Namespace) -> list[str]:
    """The variables to pass to the agent: each --pass-env name, and each --grant set."""
    names = list(args.pass_env)
    for grant in args.grant:
        if grant not in GRANTS:
            raise CliError(f"unknown grant {grant!r}; known: {', '.join(sorted(GRANTS))}")
        names.extend(GRANTS[grant])
    return list(dict.fromkeys(names))


def _repeat_seen(
    repeats: dict[str, Repeats], owner: str, kind: str, data: dict[str, Any], at: str
) -> dict[str, Any] | None:
    """Count a followed run's calls as the daemon does; a flag the first time it is raised."""
    counter = repeats.setdefault(owner, Repeats())
    if kind == "session.tool_call":
        counter.call(data)
    elif kind == "session.permission_denied":
        counter.refused(data.get("tool_use_id"))
    elif kind == "session.tool_result":
        flag = counter.result(data, at)
        if flag is not None and flag["count"] == (FAILED_AT if flag["failed"] else WORKED_AT):
            return flag
    return None


def _follow(client: Client, session_id: str, args: argparse.Namespace) -> int:
    """Print a session's events until it ends. The exit code says how it ended.

    With a judge, the work may go to the judge and back to the worker several times.
    All of that is followed, until something needs the person or nothing is left.
    """
    first = client.request("GET", f"/v1/sessions/{session_id}")["session"]
    # With a judge or a check, the conversation may go on by itself: follow all of it.
    judged = bool(first.get("judge")) or bool(first.get("check"))
    workers, judges = {session_id}, set()
    repeats: dict[str, Repeats] = {}
    # Each followed session's agent program, and the ones that run on an API key: only
    # those get a line per model call, since on a sign-in no call is charged.
    harnesses: dict[str, str] = {session_id: str(first.get("harness"))}
    on_key: set[str] = set()
    for event in client.events(after=max(0, int(first.get("created_seq") or 1) - 1)):
        owner, kind, data = event.get("session_id"), event["type"], event.get("data") or {}
        if kind == "session.created" and owner not in workers:
            if data.get("judges") in workers:
                judges.add(owner)
            elif data.get("parent_id") in workers and judged:
                workers.add(owner)
        if owner not in workers and owner not in judges:
            continue
        if kind == "session.created":
            harnesses[str(owner)] = str(data.get("harness"))
        if not args.json:
            line = render.event_line(event)
            if kind == "session.started":
                connected = render.connected_words(harnesses.get(str(owner)), data)
                line = f"{line}\nconnected {connected}" if line else f"connected {connected}"
                if data.get("billing") == "api_key":
                    on_key.add(str(owner))
            if kind == "session.usage" and str(owner) in on_key:
                line = render.usage_line(data)
            if line and owner in judges and kind != "session.created":
                line = "\n".join("  judge | " + part for part in render.lines_of(line))
            if line:
                print(line, flush=True)
            flagged = _repeat_seen(repeats, str(owner), kind, data, str(event.get("ts") or ""))
            if flagged:
                print(render.repeat_line(flagged, str(owner)), flush=True)
        if owner in judges:
            continue
        if not judged and kind in render.TERMINAL_TYPES:
            break
        if kind == "inbox.opened" or kind == "session.cancelled":
            break
        if kind == "judge.verdict" and data.get("next") == "done":
            break
        if kind == "check.finished" and data.get("next") == "done":
            break
    latest = max(workers, key=lambda worker: _created_seq(client, worker)) if judged else session_id
    detail = client.request("GET", f"/v1/sessions/{latest}")
    session = detail["session"]
    waiting = [item for item in detail["inbox"] if item["status"] == "open"]
    if not _emit(args, detail):
        for item in waiting:
            print(f"needs you: [{item['kind']}] {item['title']}")
            for line in [*_detail_lines(item), *_next_steps(item)]:
                print(f"           {line}")
    if session["status"] != "finished":
        return 1
    if any(item["kind"] == "permission" for item in waiting):
        return EXIT_NEEDS_PERSON
    return 0


def _follow_plan(
    client: Client, plan_id: str, args: argparse.Namespace, after: int | None = None
) -> int:
    """Print a plan being settled: the planner, each verdict, and the planner's answers.

    When the worker starts it is followed as any run is. When the plan waits on the
    person, the run ends with what they can do, and exits 0.
    """
    plan = client.request("GET", f"/v1/plans/{plan_id}")["plan"]
    start = after if after is not None else max(0, int(plan.get("created_seq") or 1) - 1)
    readers: dict[str, str] = {}
    worker: str | None = None
    for event in client.events(after=start):
        owner, kind, data = event.get("session_id"), event["type"], event.get("data") or {}
        nested = data.get("data") if isinstance(data.get("data"), dict) else {}
        ours = plan_id in (data.get("plan_id"), nested.get("plan_id")) or owner in readers
        if not ours:
            continue
        if kind == "session.created" and data.get("plan_id") == plan_id:
            if data.get("role") == "worker":
                worker = owner
                break
            readers[str(owner)] = "planner" if data.get("role") == "planner" else "plan judge"
        if not args.json:
            line = render.event_line(event)
            label = readers.get(str(owner))
            if line and label and kind.startswith("session.") and kind != "session.created":
                line = "\n".join(f"  {label} | " + part for part in render.lines_of(line))
            if line:
                print(line, flush=True)
        if kind == "inbox.opened" and nested.get("plan_id") == plan_id:
            break
        if kind == "plan.settled":
            break
    if worker is not None:
        return _follow(client, worker, args)
    detail = client.request("GET", f"/v1/plans/{plan_id}")
    waiting = [item for item in detail["inbox"] if item["status"] == "open"]
    if not _emit(args, detail):
        for item in waiting:
            print(f"needs you: [{item['kind']}] {item['title']}")
            for line in [*_detail_lines(item), *_next_steps(item)]:
                print(f"           {line}")
    return 0 if detail["plan"]["status"] != "planning" else 1


def _plan_setup(args: argparse.Namespace) -> dict[str, Any] | None:
    """--plan, --planner, --plan-judge and --plan-ask, as the API wants them.

    With only --plan, the result judge plans and the worker's own harness and model
    check the plan: with two models, one plans and judges the result while the other
    checks the plan and does the work.
    """
    if not (args.plan or args.planner or args.plan_judge or args.plan_ask):
        return None
    planner = args.planner or args.judge
    if not planner:
        raise CliError(
            "--plan needs a planner: give --planner HARNESS[:MODEL], or --judge, whose "
            "harness and model then plan as well"
        )
    harness, _, model = planner.partition(":")
    found: dict[str, Any] = {"planner": {"harness": harness, "model": model or None}}
    if args.plan_judge:
        harness, _, model = args.plan_judge.partition(":")
        found["judge"] = {"harness": harness, "model": model or None}
    else:
        found["judge"] = {"harness": args.harness, "model": args.model}
    found["start"] = "ask" if args.plan_ask else "auto"
    return found


def _created_seq(client: Client, session_id: str) -> int:
    session = client.request("GET", f"/v1/sessions/{session_id}")["session"]
    return int(session.get("created_seq") or 0)


def _check_setup(args: argparse.Namespace) -> dict[str, Any] | None:
    """--check CMD and the options that go with it, as the API wants them."""
    given = {
        "--check-timeout": args.check_timeout is not None,
        "--check-send-backs": args.check_send_backs is not None,
        "--check-network": args.check_network,
        "--check-unsandboxed": args.check_unsandboxed,
        "--fixed": bool(args.fixed),
        "--at-least": args.at_least is not None,
        "--at-most": args.at_most is not None,
    }
    if args.check is None:
        named = [name for name, present in given.items() if present]
        if named:
            raise CliError(f"{named[0]} needs --check")
        return None
    setup: dict[str, Any] = {"command": args.check}
    if args.check_timeout is not None:
        setup["timeout"] = args.check_timeout
    if args.check_send_backs is not None:
        setup["send_backs"] = args.check_send_backs
    if args.check_network:
        setup["network"] = True
    if args.check_unsandboxed:
        setup["unsandboxed"] = True
    if args.fixed:
        setup["fixed"] = list(args.fixed)
    if args.at_least is not None:
        setup["at_least"] = args.at_least
    if args.at_most is not None:
        setup["at_most"] = args.at_most
    return setup


def _judge_setup(args: argparse.Namespace) -> dict[str, Any] | None:
    """--judge HARNESS[:MODEL] and --send-backs N, as the API wants them."""
    if not args.judge:
        if args.send_backs is not None:
            raise CliError("--send-backs needs --judge")
        return None
    harness, _, model = args.judge.partition(":")
    setup: dict[str, Any] = {"harness": harness, "model": model or None}
    if args.send_backs is not None:
        setup["send_backs"] = args.send_backs
    return setup


def _detail_lines(item: dict[str, Any]) -> list[str]:
    """An inbox item's detail: for a refusal, each call and the rule approving would add."""
    lines = render.lines_of(str(item.get("detail") or ""))
    found = [render.short(line, 400) for line in lines if line.strip()]
    if item.get("kind") == "review":
        found.extend(render.review_notes(item.get("data") or {}))
    if item.get("kind") == "plan":
        data = item.get("data") or {}
        done = str(data.get("done_when") or "").strip()
        found.append("done when: " + (render.short(done, 300) if done else "(none in the plan)"))
        found.append(f"see the whole plan: elam plan show {data.get('plan_id')}")
    return found


def _next_steps(item: dict[str, Any]) -> list[str]:
    """The commands a person is most likely to want for an open inbox item."""
    if item.get("kind") == "task":
        data = item.get("data") or {}
        return _task_steps(str(data.get("task_id")), data.get("attempts") or [])
    if item.get("kind") == "trial":
        data = item.get("data") or {}
        return _trial_steps(str(data.get("trial_id")), str(data.get("status")), item["id"])
    if item.get("kind") == "plan":
        steps = [f"elam send-back {item['id']} WHAT TO CHANGE", f"elam deny {item['id']}"]
        if (item.get("data") or {}).get("can_start", True):
            steps.insert(0, f"elam approve {item['id']}   (starts the worker with this plan)")
        return steps
    if item.get("kind") == "landing":
        landing_id = (item.get("data") or {}).get("landing_id")
        return [
            f"elam landings {landing_id}",
            f"elam dismiss {item['id']}   (it can only be dismissed)",
        ]
    if item.get("kind") == "quiet":
        return [f"elam deny {item['id']}   (stops the run; or dismiss to keep waiting)"]
    if item.get("kind") == "question":
        steps = [f"elam show {item['session_id']}   (all it said)"]
        if (item.get("data") or {}).get("can_continue", True):
            return [*steps, f"elam answer {item['id']} YOUR ANSWER   (or dismiss)"]
        return [*steps, f"elam dismiss {item['id']}   (this agent cannot be resumed)"]
    if item.get("kind") == "budget":
        folder = (item.get("data") or {}).get("folder") or "FOLDER"
        return [
            f"elam budget set USD -C {folder}   (raise it first)",
            f"elam approve {item['id']}   (resumes the run; or dismiss to leave it stopped)",
        ]
    if item.get("kind") == "review":
        steps = [f"elam accept {item['id']}   (or: elam send-back {item['id']} WHAT TO CHANGE)"]
        if (item.get("data") or {}).get("tree"):
            steps.insert(0, f"elam diff {item['session_id']}")
        return steps
    denials = (item.get("data") or {}).get("denials") or []
    if item.get("kind") == "permission" and denials and not any(d.get("rule") for d in denials):
        return [f"elam dismiss {item['id']}   (it cannot be approved; the reason is above)"]
    return [f"elam approve {item['id']}   (or deny, dismiss)"]


def _task_steps(task_id: str, rows: list[dict[str, Any]]) -> list[str]:
    """The commands to look closer at a settled task, and to choose one of its attempts."""
    steps = [f"elam task show {task_id}"]
    for row in rows:
        if (row.get("item") or {}).get("kind") == "review":
            steps.append(f"elam diff {row['latest_session_id']}   (attempt {row['number']})")
    ready = [str(row["number"]) for row in rows if (row.get("item") or {}).get("kind") == "review"]
    if ready:
        steps.append(f"elam task accept {task_id} N   (N is one of: {', '.join(ready)})")
    steps.append(f"elam task cancel {task_id}   (choose none)")
    return steps


def _trial_steps(trial_id: str, status: str, item_id: str | None = None) -> list[str]:
    """What a person can do about a trial, by where it stands."""
    if status == "ready":
        return [
            f"elam trial start {trial_id}",
            f"elam trial cancel {trial_id}   (nothing has been spent)",
        ]
    if status == "paused":
        return [
            f"elam trial start {trial_id}   (goes on now)",
            f"elam trial cancel {trial_id}   (ends it with no verdict)",
        ]
    if status in ("preparing", "running"):
        return [f"elam trial cancel {trial_id}   (ends it with no verdict)"]
    steps = [f"elam trial show {trial_id}   (each of its runs)"]
    return [*steps, f"elam dismiss {item_id}"] if item_id else []


def _harness_table(harnesses: list[dict[str, Any]]) -> str:
    def mark(value: bool | None) -> str:
        return "-" if value is None else ("yes" if value else "no")

    rows = [
        [
            h["name"],
            mark(h["installed"]),
            mark(h["signed_in"]),
            h.get("version") or "-",
            h.get("note") or "",
        ]
        for h in harnesses
    ]
    return render.table(["HARNESS", "INSTALLED", "SIGNED IN", "VERSION", "NOTE"], rows)


# ------------------------------------------------------------------ commands


def cmd_daemon(args: argparse.Namespace) -> int:
    return daemon_main.serve(
        args.home or default_home(),
        args.port,
        args.allow_root,
        args.max_sessions,
        args.allow_sleep,
    )


def cmd_demo(args: argparse.Namespace) -> int:
    """The free demo with one command: a daemon with a state directory of its own, beside any
    that is running, and nothing left of either when it ends."""
    if args.home:
        raise CliError("elam demo makes a state directory of its own; leave --home out")
    made = Path(tempfile.mkdtemp(prefix="elamness-demo-")).resolve()
    try:
        projects = made / "projects"
        projects.mkdir()
        shown = threading.Thread(
            target=_show_demo, args=(made / "state", not args.print), daemon=True
        )
        shown.start()
        port = args.port or 0  # any free one, so that it never meets a daemon that runs
        return daemon_main.serve(
            made / "state", port, [str(projects)], allow_sleep=True, quiet=True
        )
    finally:
        system.remove_tree(made)


def _show_demo(home: Path, browser: bool) -> None:
    """Start the demo once the daemon of `home` answers, and show it."""
    until = time.monotonic() + DEMO_TIMEOUT
    while True:
        try:
            client = Client(home)
            client.request("GET", HEALTH)
            break
        except CliError:
            if time.monotonic() > until:
                return  # what kept it from starting is on the terminal already
            time.sleep(0.05)
    print("A script plays a coding agent here: no agent is needed and nothing is spent.")
    try:
        started = client.request("POST", "/v1/setup/demo", body={})["session"]
        print(f"  the task   {started['prompt']}", flush=True)
        _tell_demo(client, started["id"], until)
        if started["check"]["unsandboxed"]:
            print("That check had no sandbox around it: it runs only what Elamness wrote.")
            if hint := client.request("GET", "/v1/setup")["sandbox"]["hint"]:
                print(f"To have one around checks of your own: {hint}")
    except (CliError, KeyError) as exc:
        print(f"the demo could not be shown: {exc}")
    url = client.page_url()
    if browser and webbrowser.open(url):
        print("The change is in your browser now, for you to accept or send back.")
    else:
        print(f"The change waits for you here: {url}")
    print("Ctrl-C ends the demo and deletes what it made. For your own projects: elam daemon")
    sys.stdout.flush()


def _tell_demo(client: Client, session_id: str, until: float) -> None:
    """Print what the agent says and what the check finds, as it happens, until the change
    waits for a decision."""
    told = 0
    while time.monotonic() < until:
        found = client.request("GET", f"/v1/sessions/{session_id}/conversation")
        lines = []
        for run in found["sessions"]:
            if run["status"] == "finished":
                lines.append(f"  the agent  {run['result']}")
            for check in found["checks"]:
                if check["session_id"] == run["id"] and check.get("result"):
                    back = check.get("next") == checking.NEXT_SENT_BACK
                    then = "Sent back to the agent." if back else "Over to you."
                    counted = checking.count_words(check.get("tests")) or check["result"]
                    lines.append(f"  the check  {counted}. {then}")
        for line in lines[told:]:
            print(line, flush=True)
        told = len(lines)
        if any(item["status"] == "open" for item in found["inbox"]):
            return
        time.sleep(0.1)


def cmd_stop(args: argparse.Namespace) -> int:
    """Ask the daemon to end, and return once it has."""
    paths = Paths(args.home or default_home())
    answer: dict[str, Any] = {"stopping": False}
    try:
        client = _client(args)
        health = client.request("GET", HEALTH)
        working = health.get("at_work")
        if working is None:
            raise CliError(
                f"the daemon is of Elamness {health['version']}, which cannot be asked to stop: "
                "press Ctrl-C where it runs"
            )
        if at_work(working) and not args.now:
            said = at_work(working)
            raise CliError(f"not stopped: {said}. To interrupt that too: elam stop --now")
        answer = client.request("POST", "/v1/stop", body={"interrupt": args.now})
    except NotRunning:
        pass  # or it was asked before, and is ending
    until = time.monotonic() + STOP_TIMEOUT
    while in_use(paths):
        if time.monotonic() > until:
            raise CliError("the daemon was asked to stop and is still ending; see: elam status")
        time.sleep(0.05)
    if _emit(args, answer):
        return 0
    if not answer["stopping"]:
        print(f"no daemon is running for {paths.home}")
        return 0
    print("stopped")
    landings = {"landings": answer["interrupted"].pop("landings")}
    trials = {"trials": answer["interrupted"].pop("trials", 0)}
    if counted(answer["interrupted"]):
        said = counted(answer["interrupted"])
        print(f"interrupted {said}: what was done so far waits in the inbox, and can go on there")
    if counted(landings):
        print(f"interrupted {counted(landings)}: ask for it again with elam land")
    if counted(trials):
        goes = "it goes" if trials["trials"] == 1 else "they go"
        print(f"interrupted {counted(trials)}: {goes} on when the daemon runs again")
    again = _daemon_line(args, health, client.port)
    print(f"start it again the way you did before, for example: {again}")
    return 0


def _daemon_line(args: argparse.Namespace, health: dict[str, Any], port: int) -> str:
    """The command that starts a daemon like the one that answered `health` on PORT."""
    own = Paths(Path(health["home"])).workspaces.resolve()  # allowed without being named
    argv = ["elam"]
    if args.home:
        argv += ["--home", str(args.home)]
    if port != DEFAULT_PORT:
        argv += ["--port", str(port)]
    argv.append("daemon")
    for root in health["allowed_roots"]:
        if Path(root) != own:
            argv += ["--allow-root", root]
    return system.command_line(argv) if system.WINDOWS else shlex.join(argv)


def cmd_status(args: argparse.Namespace) -> int:
    client = _client(args)
    health = client.request("GET", HEALTH)
    harnesses = client.request("GET", "/v1/harnesses")["harnesses"]
    if _emit(args, {"health": health, "harnesses": harnesses}):
        return 0
    print(f"daemon     running on 127.0.0.1:{client.port}, version {health['version']}")
    print(f"state      {health['home']}")
    for root in health["allowed_roots"]:
        print(f"runs in    {root}")
    print(f"sessions   {health['active_sessions']} running")
    print(f"inbox      {health['open_inbox']} open")
    found = health.get("sandbox")  # an older daemon does not say
    if isinstance(found, dict):
        print(f"sandbox    {_sandbox_words(found)}")
    awake = health.get("awake")
    if isinstance(awake, dict):
        print(f"sleep      {_awake_words(awake)}")
    if health.get("log_error"):
        print(f"warning    {health['log_error']}")
    for data in health["limits"].values():
        line = render.limits_line(data, datetime.now(UTC))
        if line:
            print(f"warning    {line}")
    try:
        readings = client.request("GET", "/v1/limits")["limits"]
    except (CliError, KeyError, TypeError):  # an older daemon has no such route
        readings = []
    for line in render.usage_lines(readings):
        print(f"usage      {line}")
    print()
    print(_harness_table(harnesses))
    return 0


def _awake_words(awake: dict[str, Any]) -> str:
    """One line on keeping the computer awake: held now, ready, or why not."""
    if not awake.get("on"):
        return f"not kept awake: {awake.get('why_not') or 'off'}"
    if awake.get("holding"):
        return "kept awake now, while agents run (closing the lid still sleeps it)"
    return "kept awake whenever agents run (closing the lid still sleeps it)"


def _sandbox_words(found: dict[str, Any]) -> str:
    """One line on the sandbox: its kind and version, or why there is none."""
    if found.get("usable"):
        version = f" ({found['version']})" if found.get("version") else ""
        return f"{found.get('kind')}{version}, usable"
    return f"none usable: {found.get('why') or 'not found'}"


def cmd_sandbox(args: argparse.Namespace) -> int:
    info = sandbox.detect()
    reaches = sandbox.reaches_here()
    if _emit(args, {**info.to_dict(), "reaches_here": reaches}):
        return 0 if info.usable else 1
    print(f"kind       {info.kind or '-'}")
    print(f"version    {info.version or '-'}")
    print(f"usable     {'yes' if info.usable else 'no: ' + (info.why or 'not found')}")
    if reaches:
        print("but        a check can connect to programs that listen on this computer. Windows")
        print("           closes that, unless a firewall program overrules it: docs/windows.md.")
        print("           Elamness's token stays out of its reach")
    hint = sandbox.install_hint(info)
    if hint:
        print(f"to fix     {hint}")
    return 0 if info.usable else 1


def cmd_sandbox_run(args: argparse.Namespace) -> int:
    command = list(args.command)
    if not command:
        raise CliError("give the command after --, for example: elam sandbox run -- pytest -q")
    if args.timeout <= 0:
        raise CliError("--timeout must be more than 0 seconds")
    folder = Path(args.cwd or ".").expanduser().resolve()
    try:
        sandbox.refuse_folder(folder)
        result = asyncio.run(
            sandbox.run(
                command,
                folder=folder,
                state_home=(args.home or default_home()).expanduser(),
                env=child_env(),
                timeout=args.timeout,
                network=args.network,
                unsandboxed=args.unsandboxed,
            )
        )
    except ElamError as exc:
        raise CliError(str(exc)) from None
    if _emit(args, result.to_dict()):
        return result.exit_code
    # Text an agent's code controls. The streams `main` sets up show it as text only.
    text = result.output
    if text:
        print(text, end="" if text.endswith(("\n", "\r")) else "\n")
    if result.cut:
        print(f"(only the last {len(result.output.encode())} of {result.output_bytes} bytes shown)")
    print(_sandbox_result_line(result, args.timeout))
    return result.exit_code


def _sandbox_result_line(result: sandbox.SandboxResult, timeout: float) -> str:
    where = f"sandbox: {result.sandbox}" if result.sandbox else "no sandbox"
    if result.timed_out:
        return f"exit {result.exit_code}  (timed out after {timeout:g} s; {where})"
    return f"exit {result.exit_code}  ({where}, {result.seconds:.1f} s)"


def cmd_open(args: argparse.Namespace) -> int:
    client = _client(args)
    client.request("GET", HEALTH)  # says so plainly when the daemon is not running
    url = client.page_url()
    if args.print:
        print(url)
        return 0
    if not webbrowser.open(url):
        raise CliError("no web browser could be started; get the address with: elam open --print")
    print(f"opened the web screen on 127.0.0.1:{client.port} in your browser")
    return 0


def cmd_harnesses(args: argparse.Namespace) -> int:
    params = {"refresh": "1"} if args.refresh else {}
    harnesses = _client(args).request("GET", "/v1/harnesses", params=params)["harnesses"]
    if not _emit(args, harnesses):
        print(_harness_table(harnesses))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    client = _client(args)
    body: dict[str, Any] = {
        "harness": args.harness,
        "prompt": _prompt(args.prompt),
        "model": args.model,
        "allow_tools": args.allow,
        "env": _env_names(args),
        "default_rules": not args.no_default_rules,
        "judge": _judge_setup(args),
    }
    check = _check_setup(args)
    if check is not None:
        body["check"] = check
    plan = _plan_setup(args)
    if plan is not None:
        body["plan"] = plan
    if args.workspace:
        if args.cwd:
            raise CliError("give either --cwd or --workspace, not both")
        body["workspace_id"] = _resolve(client, "workspace", args.workspace)
    else:
        body["cwd"] = str(Path(args.cwd or ".").resolve())
    created = client.request("POST", "/v1/sessions", body=body)
    if "plan" in created:
        if args.detach:
            if not _emit(args, created["plan"]):
                print(created["plan"]["id"])
            return 0
        return _follow_plan(client, created["plan"]["id"], args)
    session = created["session"]
    if args.detach:
        if not _emit(args, session):
            print(session["id"])
        return 0
    return _follow(client, session["id"], args)


def cmd_continue(args: argparse.Namespace) -> int:
    client = _client(args)
    session_id = _resolve(client, "session", args.session)
    body = {"prompt": _prompt(args.prompt), "allow_tools": args.allow}
    session = client.request("POST", f"/v1/sessions/{session_id}/continue", body=body)["session"]
    if args.detach:
        if not _emit(args, session):
            print(session["id"])
        return 0
    return _follow(client, session["id"], args)


def cmd_ws_add(args: argparse.Namespace) -> int:
    body = {"repo": str(Path(args.repo).resolve()), "name": args.name, "base": args.base}
    workspace = _client(args).request("POST", "/v1/workspaces", body=body)["workspace"]
    if not _emit(args, workspace):
        print(f"{workspace['id']}  {workspace['name']}  on {workspace['branch']}")
        print(f"  {workspace['path']}")
        print(f"  run an agent in it with: elam run <harness> -w {workspace['name']} <prompt>")
    return 0


def cmd_ws_ls(args: argparse.Namespace) -> int:
    params = {"status": "all"} if args.all else {}
    workspaces = _client(args).request("GET", "/v1/workspaces", params=params)["workspaces"]
    if _emit(args, workspaces):
        return 0
    if not workspaces:
        print("no workspaces; make one from a repository with: elam ws add")
        return 0
    rows = [
        [w["id"], w["name"], w["status"], w["branch"], render.age(w["created_at"]), w["repo"]]
        for w in workspaces
    ]
    print(render.table(["WORKSPACE", "NAME", "STATUS", "BRANCH", "AGE", "FROM"], rows))
    return 0


def cmd_ws_rm(args: argparse.Namespace) -> int:
    client = _client(args)
    workspace_id = _resolve(client, "workspace", args.workspace)
    params = {"force": "1"} if args.force else {}
    workspace = client.request("DELETE", f"/v1/workspaces/{workspace_id}", params=params)[
        "workspace"
    ]
    if not _emit(args, workspace):
        print(f"{workspace_id}: removed; the branch {workspace['branch']} is kept")
        if workspace.get("kept"):
            print(f"the work it had not committed is kept too, on {workspace['kept']}")
            print(f"  see it: git -C {shlex.quote(workspace['repo'])} show {workspace['kept']}")
    return 0


def cmd_ls(args: argparse.Namespace) -> int:
    params = None if args.all else {"newest": 20}
    sessions = _client(args).request("GET", "/v1/sessions", params=params)["sessions"]
    sessions.reverse()  # newest first
    if not args.all:
        sessions = sessions[:20]
    if _emit(args, sessions):
        return 0
    tried = sum(1 for session in sessions if session.get("trial_id"))
    sessions = [session for session in sessions if not session.get("trial_id")]
    if not sessions:
        print("no sessions yet; start one with: elam run <harness> <prompt>")
        return 0
    rows = [
        [
            s["id"],
            s["status"],
            s["harness"],
            s.get("model") or s.get("requested_model") or "-",
            render.age(s["created_at"]),
            render.short(s["prompt"], 60),
        ]
        for s in sessions
    ]
    print(render.table(["SESSION", "STATUS", "HARNESS", "MODEL", "AGE", "PROMPT"], rows))
    if tried:
        print(f"and {plural(tried, 'run')} of trials, listed with each: elam trial ls")
    return 0


def _trial_run(session: dict[str, Any]) -> str | None:
    """Which run of which trial a session is: "trl_1, task 2 with the skill, run 1"."""
    if not session.get("trial_id"):
        return None
    return f"{session['trial_id']}, {render.trial_run_words(session.get('trial') or {})}"


def cmd_show(args: argparse.Namespace) -> int:
    client = _client(args)
    detail = client.request("GET", f"/v1/sessions/{_resolve(client, 'session', args.session)}")
    if _emit(args, detail):
        return 0
    session = detail["session"]
    fields = [
        ("session", session["id"]),
        ("status", session["status"]),
        ("harness", session["harness"]),
        ("model", session.get("model") or session.get("requested_model")),
        (
            "permission mode",
            render.mode_words(session["permission_mode"]).removeprefix("permission mode ")
            if session.get("permission_mode")
            else None,
        ),
        ("passes", ", ".join(session.get("env_granted") or []) or None),
        ("judge", render.judge_words(session["judge"]) if session.get("judge") else None),
        ("check", render.check_setup_words(session["check"]) if session.get("check") else None),
        ("reads", session.get("judges")),
        ("role", session.get("role") if session.get("role") != "worker" else None),
        ("plan", session.get("plan_id")),
        ("trial", _trial_run(session)),
        ("directory", session["cwd"]),
        ("continues", session.get("parent_id")),
        ("why", render.REASON_WORDS.get(session.get("reason") or "")),
        ("sent back", plural(session["round"], "time") if session.get("round") else None),
        ("started", session["created_at"]),
        ("ended", session.get("finished_at")),
        ("turns", session.get("num_turns")),
        ("peak memory", render.memory_words(session.get("peak_memory_bytes"))),
        ("refused calls", session.get("denials") or None),
        ("error", session.get("error")),
    ]
    if session.get("status") != "starting":
        fields.append(("connected", render.connected_words(session.get("harness"), session)))
    fields.append(("calls", render.calls_line(session)))
    if session.get("cost_usd") is not None:
        fields.append(("cost", render.reported_words(session["cost_usd"], session)))
    fields.append(("estimate", render.estimate_line(session)))
    for name, value in fields:
        if value is not None:
            print(f"{name + ':':17}{value}")
    print(f"{'prompt:':17}{render.short(session['prompt'], 300)}")
    if session.get("result"):
        print(f"{'result:':17}{render.short(session['result'], 600)}")
    if session.get("changed_files"):
        counts = ""
        if session.get("added") is not None:
            counts = f", +{session['added']} -{session['deleted']}"
        print(f"changed files ({session['changed_files']}){counts}:")
        for path in session.get("changed_paths", []):
            print(f"  {path}")
    if session.get("saved_rules"):
        print("started with rules saved for its folder:")
        for rule in session["saved_rules"]:
            print(f"  {rule}")
    for note in render.review_notes(session):
        print(note)
    if session.get("effects"):
        print(f"ran, outside the diff ({len(session['effects'])}):")
        for line in render.effect_lines(session["effects"]):
            print(line)
    for entry in detail.get("checks") or []:  # an older daemon does not send them
        if entry.get("result") is None:
            print(f"check running: {entry.get('command')}")
            continue
        for line in render.lines_of(render.check_finished_line(entry)):
            print(line.replace("check     ", "check:           ", 1))
    if detail.get("landing"):  # an older daemon does not send it
        print(f"{'landing:':17}{render.landing_words(detail['landing'])}")
    for item in detail["inbox"]:
        state = "open" if item["status"] == "open" else f"resolved: {item['decision']}"
        print(f"inbox {item['id']}  [{item['kind']}] {item['title']}  ({state})")
        for line in _detail_lines(item):
            print(f"  {line}")
    return 0


def cmd_calls(args: argparse.Namespace) -> int:
    client = _client(args)
    session_id = _resolve(client, "session", args.session)
    found = client.request("GET", f"/v1/sessions/{session_id}/calls")
    if _emit(args, found):
        return 0
    for line in render.calls_lines(found):
        print(line)
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    client = _client(args)
    session_id = _resolve(client, "session", args.session) if args.session else None
    params: dict[str, Any] = {"limit": 10_000}
    if session_id:
        params["session_id"] = session_id
    found: list[dict[str, Any]] = []
    after = 0
    while True:
        page = client.request("GET", "/v1/events", params={**params, "after": after})["events"]
        found.extend(page)
        if len(page) < params["limit"]:
            break
        after = page[-1]["seq"]
    if args.lines:
        found = found[-args.lines :]
    for event in found:
        _print_event(event, args)
    if args.follow:
        last = found[-1]["seq"] if found else 0
        for event in client.events(after=last, session_id=session_id):
            _print_event(event, args)
    return 0


def _print_event(event: dict[str, Any], args: argparse.Namespace) -> None:
    if args.json:
        print(json_text(event), flush=True)
        return
    line = render.event_line(event)
    if line is None:
        return
    stamp = event["ts"][11:19]
    owner = event.get("session_id") or event.get("workspace_id") or "-"
    first, _, rest = line.partition("\n")
    print(f"{event['seq']:>6}  {stamp}  {owner}  {first.strip()}", flush=True)
    if rest:
        print(rest, flush=True)


def cmd_inbox(args: argparse.Namespace) -> int:
    params = {"status": "all"} if args.all else {}
    items = _client(args).request("GET", "/v1/inbox", params=params)["items"]
    if _emit(args, items):
        return 0
    if not items:
        print("nothing needs you")
        return 0

    def of(item: dict[str, Any]) -> str:
        data = item.get("data") or {}
        return item.get("session_id") or data.get("task_id") or data.get("trial_id") or "-"

    rows = [
        [
            item["id"],
            item["kind"],
            of(item),
            item["status"] if item["status"] == "open" else str(item["decision"]),
            render.age(item["opened_at"]),
            render.short(item["title"], 70),
        ]
        for item in items
    ]
    print(render.table(["ITEM", "KIND", "SESSION", "STATE", "AGE", "WHAT"], rows))
    for item in items:
        if item["status"] != "open":
            continue
        about = item.get("about") or {}  # an older daemon does not say
        place = [about.get("folder"), about.get("workspace") and f"workspace {about['workspace']}"]
        place = render.short(", ".join(part for part in place if part), 100)
        asked = [f"asked: {render.short(about['task'], 160)}"] if about.get("task") else []
        if lines := [*asked, *_detail_lines(item)]:
            print(f"\n{item['id']}" + (f"  in {place}" if place else ""))
            for line in lines:
                print(f"  {line}")
    return 0


def allowing(denials: list[dict[str, Any]], always: bool) -> list[str]:
    """What approving lets through, a line for each refused call that can be approved: a
    call no rule names exactly goes through once, unless the approval is for the folder."""
    lines = []
    for denial in denials:
        if denial.get("rule") and denial.get("digest") and not always:
            lines.append(f"allowing once  {denial['tool_name']}, this exact call")
        elif denial.get("rule"):
            lines.append(f"allowing  {denial['rule']}")
    return lines


def cmd_resolve(args: argparse.Namespace) -> int:
    client = _client(args)
    item_id = _resolve(client, "inbox item", args.item)
    if args.decision == "approve" and not args.json:
        everything = client.request("GET", "/v1/inbox", params={"status": "all"})["items"]
        item = next(i for i in everything if i["id"] == item_id)
        for line in allowing(item["data"].get("denials", []), getattr(args, "always", False)):
            print(line)
    body: dict[str, Any] = {"decision": args.decision, "note": args.note}
    if getattr(args, "always", False):
        body["always"] = True
    seen = _last_seq(client)
    outcome = client.request("POST", f"/v1/inbox/{item_id}/resolve", body=body)
    if args.decision == "approve" and not args.json:
        _say_task_stays_open(client, item_id)
    if outcome.get("continued_trial_id") and not args.detach:
        return _follow_trial(client, outcome["continued_trial_id"], args, seen)
    continued = outcome.get("continued_session_id")
    if not args.json and outcome.get("plan_id") and args.decision != "approve":
        print(f"{item_id}: {args.decision}; the plan is settled and no worker started")
        return 0
    if not args.json:
        for rule in outcome.get("saved_rules") or []:
            print(f"saved     {rule['rule']}  for {rule['folder']}  ({rule['id']})")
    if continued and not args.detach:
        return _follow(client, continued, args)
    if not _emit(args, outcome):
        said = getattr(args, "said", args.decision)
        print(f"{item_id}: {said}" + (f", continued as {continued}" if continued else ""))
    return 0


def _say_task_stays_open(client: Client, item_id: str) -> None:
    """After an attempt's review is accepted on its own, say the task is still open."""
    everything = client.request("GET", "/v1/inbox", params={"status": "all"})["items"]
    item = next((i for i in everything if i["id"] == item_id), None)
    if item is None or item["kind"] != "review" or not item.get("session_id"):
        return
    session = client.request("GET", f"/v1/sessions/{item['session_id']}")["session"]
    task_id, number = session.get("task_id"), session.get("attempt")
    if not task_id:
        return
    print(
        f"note: this is attempt {number} of {task_id}; accepting its review does not close "
        "the task or pass the other attempts over"
    )
    print(f"      to choose it: elam task accept {task_id} {number}")


def cmd_diff(args: argparse.Namespace) -> int:
    client = _client(args)
    session_id = _resolve(client, "session", args.session)
    scope = "round" if args.round else ("conversation" if args.all else "review")
    found = client.request("GET", f"/v1/sessions/{session_id}/diff", params={"scope": scope})
    if _emit(args, found):
        return 0
    for line in render.diff_summary(found):
        print(line)
    if not args.stat and found["patch"]:
        print()
        print(found["patch"], end="" if found["patch"].endswith("\n") else "\n")
    if found["truncated"] and not args.stat:
        print("(cut here: the diff is longer than Elamness shows in one piece)")
    return 0


def cmd_send_back(args: argparse.Namespace) -> int:
    client = _client(args)
    item_id = _resolve(client, "inbox item", args.item)
    body = {"decision": "send_back", "note": _prompt(args.note)}
    outcome = client.request("POST", f"/v1/inbox/{item_id}/resolve", body=body)
    continued = outcome["continued_session_id"]
    if not args.detach and outcome.get("plan_id"):
        return _follow_plan(client, outcome["plan_id"], args, _created_seq(client, continued) - 1)
    if not args.detach:
        return _follow(client, continued, args)
    if not _emit(args, outcome):
        print(f"{item_id}: {args.said}, continued as {continued}")
    return 0


def cmd_rules_ls(args: argparse.Namespace) -> int:
    params = {"folder": str(Path(args.cwd).resolve())} if args.cwd else {}
    found = _client(args).request("GET", "/v1/rules", params=params)["rules"]
    if _emit(args, found):
        return 0
    if not found:
        print("no saved rules; save one with: elam approve ITEM --always, or elam rules add")
        return 0
    rows = [
        [r["id"], r["harness"], r["rule"], r["source"], render.age(r["created_at"]), r["folder"]]
        for r in found
    ]
    print(render.table(["RULE ID", "HARNESS", "RULE", "FROM", "AGE", "FOLDER"], rows))
    return 0


def cmd_rules_add(args: argparse.Namespace) -> int:
    body = {
        "folder": str(Path(args.cwd or ".").resolve()),
        "harness": args.harness,
        "rule": args.rule,
    }
    saved = _client(args).request("POST", "/v1/rules", body=body)["rule"]
    if not _emit(args, saved):
        print(f"{saved['id']}  saved for {saved['folder']} ({saved['harness']}): {saved['rule']}")
    return 0


def cmd_rules_rm(args: argparse.Namespace) -> int:
    client = _client(args)
    rule_id = _resolve(client, "rule", args.rule)
    saved = client.request("DELETE", f"/v1/rules/{rule_id}")["rule"]
    if not _emit(args, saved):
        print(f"{rule_id}: removed; later runs in {saved['folder']} no longer get it")
    return 0


def cmd_budget_ls(args: argparse.Namespace) -> int:
    params = {"folder": str(Path(args.cwd).resolve())} if args.cwd else {}
    found = _client(args).request("GET", "/v1/budgets", params=params)["budgets"]
    if _emit(args, found):
        return 0
    if not found:
        print("no budgets; set one with: elam budget set USD -C FOLDER")
        return 0
    rows = [
        [
            b["id"],
            budgets.usd_words(b["usd"]),
            budgets.usd_words(b["spent_usd"]),
            "used up" if b["used_up"] else budgets.usd_words(b["remaining_usd"]),
            str(b["calls"]),
            render.age(b["set_at"]),
            b["folder"],
        ]
        for b in found
    ]
    print(render.table(["BUDGET ID", "BUDGET", "SPENT", "LEFT", "CALLS", "SET", "FOLDER"], rows))
    for b in found:
        if b["unpriced"]:
            print(f"{b['id']}: {plural(b['unpriced'], 'call')} with no estimate not counted")
    return 0


def cmd_budget_set(args: argparse.Namespace) -> int:
    body = {"folder": str(Path(args.cwd or ".").resolve()), "usd": args.usd}
    budget = _client(args).request("POST", "/v1/budgets", body=body)["budget"]
    if not _emit(args, budget):
        print(f"{budget['id']}  budget for {budget['folder']}: {budgets.spent_words(budget)}")
        print(f"note: {budgets.COUNTS}")
    return 0


def cmd_budget_rm(args: argparse.Namespace) -> int:
    client = _client(args)
    if args.budget:
        budget_id = _resolve(client, "budget", args.budget)
    else:
        folder = str(Path(args.cwd or ".").resolve())
        found = client.request("GET", "/v1/budgets", params={"folder": folder})["budgets"]
        if not found:
            raise CliError(f"no budget is set for runs in {folder}")
        budget_id = found[0]["id"]
    budget = client.request("DELETE", f"/v1/budgets/{budget_id}")["budget"]
    if not _emit(args, budget):
        print(f"{budget_id}: removed; runs in {budget['folder']} are no longer held to it")
    return 0


def cmd_copies_ls(args: argparse.Namespace) -> int:
    found = _client(args).request("GET", "/v1/copies", timeout=COPIES_TIMEOUT)
    if not _emit(args, found):
        print("\n".join(render.copies_lines(found)))
    return 0


def cmd_copies_keep(args: argparse.Namespace) -> int:
    found = _client(args).request("POST", "/v1/copies/keep", body={"days": args.days})
    if not _emit(args, found):
        print(render.copies_rule(found["days"]))
    return 0


def cmd_copies_rm(args: argparse.Namespace) -> int:
    body = {
        "folder": str(Path(args.cwd).resolve()) if args.cwd else None,
        "all": args.all,
        "older_than": args.older_than,
        "dry_run": args.dry_run,
    }
    found = _client(args).request("POST", "/v1/copies/delete", body=body, timeout=COPIES_TIMEOUT)
    if not _emit(args, found):
        print("\n".join(render.copies_deleted_lines(found)))
    return 0


def _days(text: str) -> int | None:
    """A number of days, or "forever"."""
    if text == "forever":
        return None
    if not text.isdigit():
        raise argparse.ArgumentTypeError(f"not a number of days, and not forever: {text}")
    return int(text)


def cmd_score(args: argparse.Namespace) -> int:
    params: dict[str, Any] = {"since": args.since}
    if args.all:
        params["all"] = "1"
    else:
        params["cwd"] = str(Path(args.cwd or ".").resolve())
    card = _client(args).request("GET", "/v1/scorecard", params=params)
    if _emit(args, card):
        return 0
    if not card.get("folders"):
        where = "any folder" if args.all else card.get("folder") or params.get("cwd")
        within = f" in the last {plural(args.since, 'day')}" if args.since else ""
        print(f"no conversations in {where}{within}")
        return 0
    if args.since:
        print(f"conversations started in the last {plural(args.since, 'day')}")
        print()
    for line in render.score_lines(card):
        print(line)
    return 0


def cmd_plan_show(args: argparse.Namespace) -> int:
    client = _client(args)
    detail = client.request("GET", f"/v1/plans/{_resolve(client, 'plan', args.plan)}")
    if _emit(args, detail):
        return 0
    for line in render.plan_lines(detail["plan"]):
        print(line)
    for item in detail["inbox"]:
        state = "open" if item["status"] == "open" else f"resolved: {item['decision']}"
        print(f"inbox {item['id']}  [{item['kind']}] {item['title']}  ({state})")
    return 0


def cmd_plan_ls(args: argparse.Namespace) -> int:
    plans = _client(args).request("GET", "/v1/plans")["plans"]
    if _emit(args, plans):
        return 0
    if not plans:
        print("no plans; settle one first with: elam run HARNESS --plan ... PROMPT")
        return 0
    rows = [
        [p["id"], p["status"], render.age(p["created_at"]), render.short(p["task"], 60)]
        for p in reversed(plans)
    ]
    print(render.table(["PLAN", "STATUS", "AGE", "TASK"], rows))
    return 0


def _attempts(words: list[str]) -> list[dict[str, Any]]:
    found = []
    for word in words:
        harness, _, model = word.partition(":")
        found.append({"harness": harness, "model": model or None})
    return found


def cmd_task_run(args: argparse.Namespace) -> int:
    client = _client(args)
    body: dict[str, Any] = {
        "prompt": _prompt(args.prompt),
        "cwd": str(Path(args.cwd or ".").resolve()),
        "attempts": _attempts(args.attempts),
        "allow_tools": args.allow,
        "env": _env_names(args),
        "default_rules": not args.no_default_rules,
        "judge": _judge_setup(args),
    }
    check = _check_setup(args)
    if check is not None:
        body["check"] = check
    task = client.request("POST", "/v1/tasks", body=body)["task"]
    if args.detach:
        if not _emit(args, task):
            print(task["id"])
            for line in _task_header(task)[1:]:
                print(line)
        return 0
    return _follow_task(client, task, args)


def _task_header(task: dict[str, Any]) -> list[str]:
    """The first lines about a task: where its attempts start from, and what they lack."""
    commit = str(task.get("commit") or "")[:12]
    lines = [
        f"task {task['id']}  {plural(len(task.get('wanted') or []), 'attempt')} from commit "
        f"{commit} of {task.get('repo')}"
    ]
    if task.get("dirty"):
        lines.append(
            f"note: {task.get('repo')} has "
            f"{plural(task.get('dirty_paths'), 'uncommitted change')}; "
            f"no attempt has them, since every attempt starts from {commit}"
        )
    return lines


def _follow_task(client: Client, task: dict[str, Any], args: argparse.Namespace) -> int:
    """Print each attempt as it starts and ends, then the comparison, when the task settles."""
    task_id = task["id"]
    if not args.json:
        for line in _task_header(task):
            print(line, flush=True)
    numbers: dict[str, int] = {}
    agents: dict[int, str] = {}
    ended = False
    for event in client.events(after=max(0, int(task.get("created_seq") or 1) - 1)):
        owner, kind, data = event.get("session_id"), event["type"], event.get("data") or {}
        if event.get("task_id") == task_id and kind in ("task.settled", "task.closed"):
            ended = True
            break
        line: str | None = None
        if kind == "task.attempt_started" and event.get("task_id") == task_id:
            number = int(data.get("attempt") or 0)
            agents[number] = render.task_agent(data)
            if data.get("session_id"):
                numbers[str(data["session_id"])] = number
                workspace = ""
                if data.get("workspace_id"):
                    workspace = f" in workspace {data['workspace_id']}"
                line = f"started as {data['session_id']}{workspace}"
            else:
                line = f"could not start: {render.short(data.get('error'), 300)}"
            line = f"attempt {number}  {agents[number]}  {line}"
        elif kind == "session.created" and data.get("task_id") == task_id and owner:
            number = int(data.get("attempt") or 0)
            numbers[owner] = number
            if data.get("parent_id"):
                why = render.REASON_WORDS.get(str(data.get("reason"))) or "continued"
                if data.get("sent_back_by") in ("judge", "check"):
                    why += f" by the {data['sent_back_by']}"
                line = f"attempt {number}  {why}; continues as {owner}"
        elif owner in numbers:
            number = numbers[owner]
            if kind == "inbox.opened":
                line = f"attempt {number}  ended: [{data.get('kind')}] {data.get('title')}"
            elif kind in ("check.finished", "judge.verdict") and data.get("next") == "done":
                line = f"attempt {number}  ended: it passed, and there is nothing to review"
            elif kind == "session.cancelled":
                line = f"attempt {number}  cancelled"
        if line and not args.json:
            print(line, flush=True)
    detail = client.request("GET", f"/v1/tasks/{task_id}")
    if _emit(args, detail):
        return 0 if ended else 1
    if not ended:
        print("the daemon stopped before the task settled")
        return 1
    shown = detail["task"]
    print()
    items = [item for item in detail["inbox"] if item["status"] == "open"]
    if items:
        print(f"needs you: [task] {items[-1]['title']}")
    for line in render.task_lines(shown):
        print(line)
    if shown.get("status") != "closed":
        print()
        for step in _task_steps(task_id, shown.get("attempts") or []):
            print(f"  {step}")
    return 0


def cmd_task_ls(args: argparse.Namespace) -> int:
    tasks = _client(args).request("GET", "/v1/tasks")["tasks"]
    if _emit(args, tasks):
        return 0
    if not tasks:
        print("no tasks; start one with: elam task run --try HARNESS --try HARNESS PROMPT")
        return 0
    rows = [
        [
            t["id"],
            render.task_status(t),
            str(len(t.get("attempts") or [])),
            render.age(t["created_at"]),
            render.short(t["prompt"], 60),
        ]
        for t in reversed(tasks)
    ]
    print(render.table(["TASK", "STATUS", "ATTEMPTS", "AGE", "PROMPT"], rows))
    return 0


def cmd_task_show(args: argparse.Namespace) -> int:
    client = _client(args)
    detail = client.request("GET", f"/v1/tasks/{_resolve(client, 'task', args.task)}")
    if _emit(args, detail):
        return 0
    task = detail["task"]
    for line in _task_header(task):
        print(line)
    print(f"{'status:':10}{render.task_status(task)}")
    if task.get("check"):
        print(f"{'check:':10}{render.check_setup_words(task['check'])}")
    if task.get("judge"):
        print(f"{'judge:':10}{render.judge_words(task['judge'])}")
    print(f"{'prompt:':10}{render.short(task['prompt'], 300)}")
    print()
    for line in render.task_lines(task):
        print(line)
    for item in detail["inbox"]:
        state = "open" if item["status"] == "open" else f"resolved: {item['decision']}"
        print(f"inbox {item['id']}  [{item['kind']}] {item['title']}  ({state})")
    if task.get("status") != "closed":
        print()
        for step in _task_steps(task["id"], task.get("attempts") or []):
            print(f"  {step}")
    return 0


def cmd_trial_run(args: argparse.Namespace) -> int:
    client = _client(args)
    given = Path(args.skill).expanduser()
    path = given.name != args.skill or given.is_file() or (given / "SKILL.md").is_file()
    harness, _, model = (args.agent or "").partition(":")
    body = {
        "cwd": str(Path(args.cwd or ".").resolve()),
        # A path is from where the person is; a bare name is a skill the project or agent has.
        "skill": str(given.resolve()) if path else args.skill,
        "sessions": [_resolve(client, "session", ref) for ref in args.sessions],
        "tasks": args.tasks,
        "times": args.times,
        "harness": harness or None,
        "model": model or None,
        "allow_tools": args.allow,
        "setup": args.setup,
        "minutes": args.minutes,
        "go": args.yes,
    }
    trial = client.request("POST", "/v1/trials", body=body)["trial"]
    if args.detach:
        if not _emit(args, trial):
            print(trial["id"])
        return 0
    return _follow_trial(client, trial["id"], args, int(trial["created_seq"]) - 1)


def _follow_trial(client: Client, trial_id: str, args: argparse.Namespace, after: int) -> int:
    """Print how a trial goes, from the place in the log it was made or started at, until it
    needs the person or is over, and then how it stands. Exits 0 when it is ready to start or
    has a verdict."""
    for event in client.events(after=after):
        kind, data = event["type"], event.get("data") or {}
        if data.get("trial_id") != trial_id or kind not in ev.TRIAL_TYPES:
            continue
        if not args.json:
            print(render.trial_event_words(event), flush=True)
        waits = kind == ev.TRIAL_PREPARED and data.get("item_id")
        if waits or kind in (ev.TRIAL_PAUSED, ev.TRIAL_FINISHED):
            break
    detail = client.request("GET", f"/v1/trials/{trial_id}")
    if not _emit(args, detail):
        print()
        _print_trial(detail)
    return 0 if detail["trial"]["status"] in ("ready", "finished") else 1


def _last_seq(client: Client) -> int:
    """The newest place in the log, taken before asking for what is then followed."""
    return int(client.request("GET", HEALTH)["last_seq"])


def _print_trial(detail: dict[str, Any]) -> None:
    trial = detail["trial"]
    for line in render.trial_lines(trial):
        print(line)
    waiting = [item["id"] for item in detail["inbox"] if item["status"] == "open"]
    if trial["status"] in ("preparing", "ready", "running", "paused"):
        steps = _trial_steps(trial["id"], trial["status"])
    else:
        steps = [f"elam dismiss {item_id}" for item_id in waiting]
    if steps:
        print()
        for step in steps:
            print(f"  {step}")


def cmd_trial_ls(args: argparse.Namespace) -> int:
    trials = _client(args).request("GET", "/v1/trials")["trials"]
    if _emit(args, trials):
        return 0
    if not trials:
        print("no trials; start one with: elam trial run SKILL")
        return 0
    rows = [
        [
            trial["id"],
            str(trial["skill"].get("name")),
            render.trial_status(trial),
            f"{trial['counted']} of {trial['planned']}" if trial["planned"] else "-",
            render.age(trial["created_at"]),
            trial["folder"],
        ]
        for trial in trials
    ]
    print(render.table(["TRIAL", "SKILL", "RESULT", "RUNS", "AGE", "FOLDER"], rows))
    return 0


def cmd_trial_show(args: argparse.Namespace) -> int:
    client = _client(args)
    detail = client.request("GET", f"/v1/trials/{_resolve(client, 'trial', args.trial)}")
    if not _emit(args, detail):
        _print_trial(detail)
    return 0


def cmd_trial_start(args: argparse.Namespace) -> int:
    client = _client(args)
    trial_id = _resolve(client, "trial", args.trial)
    seen = _last_seq(client)
    trial = client.request("POST", f"/v1/trials/{trial_id}/start")["trial"]
    if not args.detach:
        return _follow_trial(client, trial_id, args, seen)
    if not _emit(args, trial):
        print(f"{trial_id}: started")
    return 0


def cmd_trial_cancel(args: argparse.Namespace) -> int:
    client = _client(args)
    trial_id = _resolve(client, "trial", args.trial)
    client.request("POST", f"/v1/trials/{trial_id}/cancel")
    detail = client.request("GET", f"/v1/trials/{trial_id}")
    if not _emit(args, detail):
        _print_trial(detail)
    return 0


def cmd_trial_tasks(args: argparse.Namespace) -> int:
    params = {"cwd": str(Path(args.cwd or ".").resolve())}
    found = _client(args).request("GET", "/v1/past-tasks", params=params)
    if _emit(args, found):
        return 0
    if found["tasks"]:
        rows = [
            [
                task["session_id"],
                plural(task["tries"], "try", "tries") if task["solved"] else "never passed",
                render.age(task["created_at"]),
                render.short(task["check"], 40),
                render.short(task["prompt"], 60),
            ]
            for task in found["tasks"]
        ]
        print(render.table(["SESSION", "SOLVED IN", "AGE", "CHECK", "PROMPT"], rows))
    else:
        print(f"no past task in {found['folder']} can be run again")
    for why, count in found["others"].items():
        print(f"{plural(count, 'other conversation')} cannot be: {why}")
    if found["tasks"]:
        print("\ntry a skill on them: elam trial run SKILL")
    else:
        print(
            "\nwork you start with a check can be, once it has run, for example:\n"
            '  elam run claude --check "pytest -q" "fix the parser"'
        )
    return 0


def _kept_lines(task: dict[str, Any]) -> list[str]:
    lines = ["nothing was merged, committed or pushed; every workspace stays as it is:"]
    for row in task.get("attempts") or []:
        if row.get("workspace"):
            lines.append(f"  attempt {row['number']}: {row['workspace']} (branch {row['branch']})")
    lines.append("remove one when you are done with it: elam ws rm WORKSPACE")
    return lines


def cmd_task_accept(args: argparse.Namespace) -> int:
    client = _client(args)
    task_id = _resolve(client, "task", args.task)
    task = client.request("POST", f"/v1/tasks/{task_id}/accept", body={"attempt": args.attempt})[
        "task"
    ]
    if _emit(args, task):
        return 0
    others = [row for row in task["attempts"] if row["number"] != args.attempt]
    chosen = next(row for row in task["attempts"] if row["number"] == args.attempt)
    print(f"{task_id}: attempt {args.attempt} ({render.task_agent(chosen)}) accepted")
    if others:
        numbers = ", ".join(str(row["number"]) for row in others)
        print(f"passed over: {noun(len(others), 'attempt')} {numbers}")
    for line in _kept_lines(task):
        print(line)
    print(f"to land the chosen attempt on your branch: elam land {task_id}")
    return 0


def cmd_task_cancel(args: argparse.Namespace) -> int:
    client = _client(args)
    task_id = _resolve(client, "task", args.task)
    task = client.request("POST", f"/v1/tasks/{task_id}/cancel")["task"]
    if _emit(args, task):
        return 0
    print(f"{task_id}: cancelled; no attempt was chosen")
    for line in _kept_lines(task):
        print(line)
    return 0


def _session_or_task(client: Client, ref: str) -> tuple[str, str]:
    """A task id (or start of one) when it reads as one, else a session's."""
    if ref.startswith("tsk_"):
        return "task", _resolve(client, "task", ref)
    try:
        return "session", _resolve(client, "session", ref)
    except CliError:
        try:
            return "task", _resolve(client, "task", ref)
        except CliError:
            pass
        raise


def cmd_land(args: argparse.Namespace) -> int:
    client = _client(args)
    kind, ref = _session_or_task(client, args.id)
    body = {
        f"{kind}_id": ref,
        "onto": args.onto,
        "check": not args.no_check,
        "message": args.message,
    }
    found = client.request("POST", "/v1/landings", body=body)
    landing = found["landing"]
    if not args.json:
        for line in _landing_header(landing):
            print(line, flush=True)
        for note in found.get("notes") or []:
            print(f"note: {note}", flush=True)
    if args.detach:
        if not _emit(args, found):
            print(f"queued; follow it with: elam landings {landing['id']}")
        return 0
    landing = _follow_landing(client, landing, args)
    if not _emit(args, landing):
        print(render.landing_result_line(landing))
    return 0 if landing["status"] in ("landed", "nothing") else 1


def _landing_header(landing: dict[str, Any]) -> list[str]:
    """What a landing lands and where, said before anything slow happens."""
    what = f"the tree accepted in {landing.get('item_id')}"
    if landing.get("task_id"):
        what += f" (the chosen attempt of {landing['task_id']})"
    lines = [
        f"landing {landing['id']}: {what} of {landing['root_id']}",
        f"onto {landing['onto']} at {render.sha(landing.get('tip_asked'))} in {landing['repo']}",
    ]
    if landing.get("position"):
        behind = plural(landing["position"], "other landing")
        lines.append(f"queued behind {behind} of this repository")
    if not landing.get("check"):
        lines.append("the check is not run, as asked (--no-check)")
    return lines


def _follow_landing(
    client: Client, landing: dict[str, Any], args: argparse.Namespace
) -> dict[str, Any]:
    """Print a landing's events until it ends, and return it as it ended."""
    landing_id = landing["id"]
    after = max(0, int(landing.get("created_seq") or 1) - 1)
    for event in client.events(after=after, session_id=landing["root_id"]):
        data = event.get("data") or {}
        if not event["type"].startswith("landing.") or data.get("landing_id") != landing_id:
            continue
        if event["type"] == "landing.requested":
            continue
        if event["type"] == "landing.finished":
            break
        line = render.event_line(event)
        if line and not args.json:
            print(line, flush=True)
    ended = client.request("GET", f"/v1/landings/{landing_id}")["landing"]
    if not args.json and ended["status"] not in ("landed", "nothing", "running", "queued"):
        for line in _landing_details(ended):
            print(line)
    return ended


def _landing_details(landing: dict[str, Any]) -> list[str]:
    lines = [f"  {render.short(path, 300)}" for path in landing.get("paths") or []]
    lines += [f"  git: {render.short(line, 300)}" for line in landing.get("git_lines") or []]
    output = render.lines_of(str(landing.get("check_output") or ""))
    if output:
        lines.append("the end of the check's output:")
        lines += [f"  {line}" for line in output[-20:]]
    return lines


def cmd_landings(args: argparse.Namespace) -> int:
    client = _client(args)
    if args.landing:
        landing_id = _resolve(client, "landing", args.landing)
        landing = client.request("GET", f"/v1/landings/{landing_id}")["landing"]
        if not _emit(args, landing):
            for line in render.landing_lines(landing):
                print(line)
        return 0
    found = client.request("GET", "/v1/landings")["landings"]
    waiting = [f for f in found if f["status"] in ("queued", "running")]
    ended = [f for f in found if f["status"] not in ("queued", "running")]
    shown = waiting + (ended if args.all else ended[-20:])
    if _emit(args, shown):
        return 0
    if not shown:
        print("no landings yet; land accepted work with: elam land SESSION")
        return 0
    rows = [
        [
            f["id"],
            render.LANDING_STATE_WORDS.get(f["status"], f["status"]),
            f["onto"],
            f["root_id"],
            render.age(f["created_at"]),
            render.sha(f.get("tip_after")) if f["status"] == "landed" else "-",
        ]
        for f in shown
    ]
    print(render.table(["LANDING", "STATE", "ONTO", "SESSION", "AGE", "TIP NOW"], rows))
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    client = _client(args)
    if args.session.startswith("lnd_"):
        return _cancel_landing(client, _resolve(client, "landing", args.session), args)
    try:
        session_id = _resolve(client, "session", args.session)
    except CliError:
        try:
            landing_id = _resolve(client, "landing", args.session)
        except CliError:
            pass
        else:
            return _cancel_landing(client, landing_id, args)
        raise
    found = client.request("POST", f"/v1/sessions/{session_id}/cancel")
    if not _emit(args, found["session"]):
        if found.get("stopped") == "check":
            print(f"{session_id}: check cancelled")
        else:
            print(f"{session_id}: {found['session']['status']}")
    return 0


def _cancel_landing(client: Client, landing_id: str, args: argparse.Namespace) -> int:
    landing = client.request("POST", f"/v1/landings/{landing_id}/cancel")["landing"]
    if not _emit(args, landing):
        print(f"{landing_id}: cancelled; nothing was moved")
    return 0


# -------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        **_NO_COLOR,
        prog="elam",
        description="Run coding agents on your own subscriptions, and review what they did.",
        epilog="Start with: elam daemon --allow-root DIR, then elam status in another "
        "terminal. Any unique start of an id is enough. elam run exits 0 when the agent "
        "finished, 3 when it is waiting on a permission, and 1 when it failed.",
    )
    parser.add_argument("--version", action="version", version=f"elamness {__version__}")
    parser.add_argument(
        "--home",
        type=Path,
        default=None,
        metavar="DIR",
        help="state directory (default: $ELAMNESS_HOME, else $XDG_STATE_HOME/elamness, "
        "else ~/.local/state/elamness, or %%LOCALAPPDATA%%\\elamness on Windows)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="the daemon's port (default: the one the running daemon recorded; for elam daemon "
        f"$ELAMNESS_PORT, else {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--json", action="store_true", help="print the API's raw JSON instead of text"
    )
    commands = parser.add_subparsers(metavar="COMMAND")

    def add(name: str, handler: Any, summary: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=summary, description=summary, **_NO_COLOR)
        sub.set_defaults(handler=handler)
        return sub

    daemon = add(
        "daemon",
        cmd_daemon,
        "Run the daemon in the foreground. Ctrl-C stops it, and the agents it is running. "
        "Give --home and --port before the command: elam --port N daemon.",
    )
    daemon_main.add_arguments(daemon)
    demo = add(
        "demo",
        cmd_demo,
        "Try Elamness without an agent: a scripted run in a practice project, on a web screen "
        "of its own. Ctrl-C ends it and deletes what it made.",
    )
    demo.add_argument(
        "--print",
        action="store_true",
        help="print the web screen's address instead of opening it",
    )
    stop = add(
        "stop",
        cmd_stop,
        "Stop the daemon, from any terminal. While an agent, a check or a landing is at work "
        "it is not stopped, unless you say --now.",
    )
    stop.add_argument(
        "--now",
        action="store_true",
        help="stop it whatever is at work: that is interrupted, and waits in the inbox to go on",
    )

    add("status", cmd_status, "Show the daemon, its agents and what is waiting.")
    opener = add("open", cmd_open, "Open the web screen in a browser on this machine.")
    opener.add_argument(
        "--print",
        action="store_true",
        help="print the address, with the token in its fragment, instead of opening it",
    )
    harnesses = add(
        "harnesses",
        cmd_harnesses,
        "List the agent CLIs Elamness can drive, and whether each is installed and signed in.",
    )
    harnesses.add_argument("--refresh", action="store_true", help="probe the CLIs again")

    run = add("run", cmd_run, "Start an agent on a prompt and follow it.")
    run.add_argument("harness", help="which agent to run, for example claude, codex or mock")
    run.add_argument("prompt", nargs="+", help='the task, or "-" to read it from standard input')
    run.add_argument("-m", "--model", help="model name, passed to the agent as it is")
    run.add_argument(
        "-C", "--cwd", help="directory to run in, under an allowed root (default: here)"
    )
    run.add_argument(
        "-w", "--workspace", help="run in this workspace (its name or id) instead of a directory"
    )
    _env_options(run)
    _judge_options(run)
    run.add_argument(
        "--plan",
        action="store_true",
        help="settle a plan first: a planner writes it and a judge checks it before work "
        "starts; needs --planner, or --judge, whose agent then plans",
    )
    run.add_argument(
        "--planner",
        metavar="HARNESS[:MODEL]",
        help="the agent that writes the plan (default: the --judge one); implies --plan",
    )
    run.add_argument(
        "--plan-judge",
        metavar="HARNESS[:MODEL]",
        help="the agent that checks the plan (default: the worker's own); implies --plan",
    )
    run.add_argument(
        "--plan-ask",
        action="store_true",
        help="wait for you before the worker starts, even when the two agree; implies --plan",
    )
    _check_options(run)
    run.add_argument(
        "--no-default-rules",
        action="store_true",
        help="in a workspace, do not allow edits from the start",
    )
    _session_options(run)

    ws = commands.add_parser(
        "ws",
        **_NO_COLOR,
        help="Manage workspaces: a git worktree per task.",
        description="Manage workspaces: a git worktree per task.",
    )
    ws.set_defaults(handler=lambda _args: ws.print_help() or 2)
    ws_commands = ws.add_subparsers(metavar="ACTION")
    ws_add = _action(ws_commands, "add", "Make a workspace from a repository.")
    ws_add.set_defaults(handler=cmd_ws_add)
    ws_add.add_argument("repo", nargs="?", default=".", help="the repository (default: here)")
    ws_add.add_argument("-n", "--name", help="short name; also names the branch elam/NAME")
    ws_add.add_argument("-b", "--base", help="commit, branch or tag to start from (default: HEAD)")
    ws_ls = _action(ws_commands, "ls", "List workspaces.")
    ws_ls.set_defaults(handler=cmd_ws_ls)
    ws_ls.add_argument("-a", "--all", action="store_true", help="include removed workspaces")
    ws_rm = _action(ws_commands, "rm", "Remove a workspace. Its branch is kept.")
    ws_rm.set_defaults(handler=cmd_ws_rm)
    ws_rm.add_argument("workspace", help="the workspace's name or id")
    ws_rm.add_argument(
        "--force", action="store_true", help="remove it with uncommitted changes, kept on a ref"
    )

    cont = add("continue", cmd_continue, "Send a follow-up to a session that has ended.")
    cont.add_argument("session", help=SESSION_HELP)
    cont.add_argument("prompt", nargs="+", help='the follow-up, or "-" for standard input')
    _session_options(cont)

    ls = add("ls", cmd_ls, "List sessions, newest first.")
    ls.add_argument("-a", "--all", action="store_true", help="show more than the last 20")
    show = add("show", cmd_show, "Show one session.")
    show.add_argument("session", help=SESSION_HELP)
    diff = add(
        "diff",
        cmd_diff,
        "Show what a finished session changed in its folder. By default, everything "
        "waiting for review.",
    )
    diff.add_argument("session", help=SESSION_HELP)
    diff.add_argument("--stat", action="store_true", help="only the files and their line counts")
    scope = diff.add_mutually_exclusive_group()
    scope.add_argument("--round", action="store_true", help="only what this run changed")
    scope.add_argument(
        "--all", action="store_true", help="everything since the conversation's first run"
    )
    calls = add(
        "calls",
        cmd_calls,
        "List a session's model calls: what each used, its estimated cost at list prices, "
        "and what the agent reported for the run.",
    )
    calls.add_argument("session", help=SESSION_HELP)
    log = add("log", cmd_log, "Print events, for everything or for one session.")
    log.add_argument(
        "session", nargs="?", help="only this session's events (default: every session)"
    )
    log.add_argument("-f", "--follow", action="store_true", help="keep printing new events")
    log.add_argument(
        "-n", "--lines", type=int, default=50, help="last N events (default 50; 0 for all)"
    )
    cancel = add(
        "cancel",
        cmd_cancel,
        "Stop a running session or its check, or a landing that is queued or running.",
    )
    cancel.add_argument("session", help="the session's or the landing's id, or a unique start")

    lander = add(
        "land",
        cmd_land,
        "Land the work you accepted in a workspace: one commit on a branch of your own "
        "repository, after the conversation's check passed on the result. Nothing is pushed.",
    )
    lander.add_argument(
        "id", help="the conversation's session, or a task whose attempt you accepted"
    )
    lander.add_argument(
        "--onto",
        metavar="BRANCH",
        help="the local branch to land on (default: the one checked out in the repository)",
    )
    lander.add_argument(
        "--no-check", action="store_true", help="do not run the conversation's check first"
    )
    lander.add_argument(
        "-m",
        "--message",
        help="the commit message (default: the first line of the conversation's prompt)",
    )
    lander.add_argument(
        "-d", "--detach", action="store_true", help="return once the landing is queued"
    )
    landings = add("landings", cmd_landings, "List landings, or show one in full.")
    landings.add_argument("landing", nargs="?", help="the landing's id, or a unique start of it")
    landings.add_argument("-a", "--all", action="store_true", help="every landing, not 20")

    inbox = add("inbox", cmd_inbox, "List what is waiting for you.")
    inbox.add_argument("-a", "--all", action="store_true", help="include resolved items")
    for command, decision, summary in (
        (
            "approve",
            "approve",
            "Approve an inbox item: allow the refused calls it lists and go on, resume an "
            "interrupted run or one stopped at its budget, retry a run its provider stopped, "
            "or start the worker of a plan.",
        ),
        ("accept", "accept", "Accept reviewed work. The next review starts from here."),
        ("deny", "deny", "Turn an inbox item down. On a quiet run's item, stop the run."),
        (
            "dismiss",
            "dismiss",
            "Close an inbox item without a decision. On a quiet run's item, keep waiting.",
        ),
    ):
        sub = add(command, cmd_resolve, summary)
        # Accepting is approving a review item; it is said as what it is.
        said = "accepted" if decision == "accept" else decision
        sub.set_defaults(decision="approve" if decision == "accept" else decision, said=said)
        sub.add_argument("item", help=ITEM_HELP)
        sub.add_argument("--note", help="a note to keep with the decision")
        sub.add_argument(
            "-d", "--detach", action="store_true", help="do not follow an agent this starts"
        )
        if command == "approve":
            sub.add_argument(
                "--always",
                action="store_true",
                help="also save the rules for the folder, so later runs there start with them",
            )
    back = add(
        "send-back",
        cmd_send_back,
        "Send reviewed work back to the agent with a note, and the same conversation goes "
        "on. On a plan item, the planner gets the note.",
    )
    answer = add(
        "answer",
        cmd_send_back,
        "Answer the question an agent ended on, and the same conversation goes on.",
    )
    for command, said, note in (
        (back, "sent back", "what to change"),
        (answer, "answered", "your answer"),
    ):
        command.add_argument("item", help=ITEM_HELP)
        command.add_argument(
            "note", nargs="+", help=f'{note}, or "-" to read it from standard input'
        )
        command.add_argument("-d", "--detach", action="store_true", help="do not follow the agent")
        command.set_defaults(said=said)

    score = add(
        "score",
        cmd_score,
        "Keep score per folder: which agent and model passed, at what cost, and how often "
        "each judge agreed with you. Read from the event log.",
    )
    where = score.add_mutually_exclusive_group()
    where.add_argument("-C", "--cwd", metavar="DIR", help="the folder (default: here)")
    where.add_argument("-a", "--all", action="store_true", help="every folder")
    score.add_argument(
        "--since",
        type=int,
        default=None,
        metavar="DAYS",
        help="only conversations started in the last DAYS days",
    )

    tasks = commands.add_parser(
        "task",
        **_NO_COLOR,
        help="Give one task to several agents at once, each in a workspace of its own, "
        "and choose one.",
        description="Give one task to several agents at once, each in a workspace of its "
        "own made from the repository's HEAD, and choose one. Nothing is merged, committed "
        "or pushed, and every workspace stays.",
    )
    tasks.set_defaults(handler=lambda _args: tasks.print_help() or 2)
    task_commands = tasks.add_subparsers(metavar="ACTION")
    task_run = _action(
        task_commands,
        "run",
        "Start a task: one attempt per --try, all from the same commit, and follow them "
        "until none is still working.",
    )
    task_run.set_defaults(handler=cmd_task_run)
    task_run.add_argument(
        "--try",
        dest="attempts",
        action="append",
        default=[],
        required=True,
        metavar="HARNESS[:MODEL]",
        help="one attempt with this agent; give it two or more times, the same one too",
    )
    task_run.add_argument(
        "prompt", nargs="+", help='the task, or "-" to read it from standard input'
    )
    task_run.add_argument(
        "-C", "--cwd", help="the git repository, under an allowed root (default: here)"
    )
    _env_options(task_run)
    _judge_options(task_run)
    _check_options(task_run)
    task_run.add_argument(
        "--no-default-rules",
        action="store_true",
        help="do not allow edits in each attempt's workspace from the start",
    )
    _session_options(task_run)
    task_ls = _action(task_commands, "ls", "List tasks, newest first.")
    task_ls.set_defaults(handler=cmd_task_ls)
    task_show = _action(task_commands, "show", "Show a task and compare its attempts.")
    task_show.set_defaults(handler=cmd_task_show)
    task_show.add_argument("task", help=TASK_HELP)
    task_accept = _action(
        task_commands,
        "accept",
        "Choose one attempt: its review is accepted and the other attempts are passed over. "
        "Nothing is merged, and every workspace stays.",
    )
    task_accept.set_defaults(handler=cmd_task_accept)
    task_accept.add_argument("task", help=TASK_HELP)
    task_accept.add_argument("attempt", type=int, help="the attempt's number, as the task shows it")
    task_cancel = _action(
        task_commands,
        "cancel",
        "Stop a task's running attempts and their checks, and close it with nothing chosen.",
    )
    task_cancel.set_defaults(handler=cmd_task_cancel)
    task_cancel.add_argument("task", help=TASK_HELP)

    trials = commands.add_parser(
        "trial",
        **_NO_COLOR,
        help="See whether a skill helps, on past tasks of yours.",
        description="See whether a skill helps: past tasks of a folder run again, with the "
        "skill and without it, each in a fresh copy of the folder as it was then, and each "
        "task's own check says which runs pass.",
    )
    trials.set_defaults(handler=lambda _args: trials.print_help() or 2)
    trial_commands = trials.add_subparsers(metavar="ACTION")
    trial_run = _action(
        trial_commands,
        "run",
        "Find past tasks that fit and say what the trial would take. No agent runs before "
        "elam trial start, or --yes.",
    )
    trial_run.set_defaults(handler=cmd_trial_run)
    trial_run.add_argument(
        "skill", help="the skill's folder, or the name of one the project or your agent has"
    )
    trial_run.add_argument(
        "-C",
        "--cwd",
        help="the folder the past tasks were in, under an allowed root (default: here)",
    )
    trial_run.add_argument(
        "--from",
        dest="sessions",
        action="append",
        default=[],
        metavar="SESSION",
        help="use this past task, by any session of it; repeatable (default: those that say "
        "most, see elam trial tasks)",
    )
    trial_run.add_argument(
        "--tasks", type=int, metavar="N", help="how many past tasks to use (default: 3)"
    )
    trial_run.add_argument(
        "--times",
        type=int,
        metavar="N",
        help="how often each runs with the skill, and as often without it (default: 3, and "
        "more where fewer could show nothing)",
    )
    trial_run.add_argument(
        "--agent",
        metavar="HARNESS[:MODEL]",
        help="the agent that does them (default: the one that did the newest of them)",
    )
    trial_run.add_argument(
        "--setup",
        metavar="CMD",
        help="a command that gets a fresh copy ready, such as one that installs packages; it "
        "runs in the sandbox, with the network",
    )
    trial_run.add_argument(
        "--minutes",
        type=float,
        metavar="N",
        help="how long one run may take (default: three times what the past one took, and 15 at "
        "least)",
    )
    trial_run.add_argument(
        "-y", "--yes", action="store_true", help="start without asking, once it is ready"
    )
    _session_options(trial_run)
    trial_ls = _action(trial_commands, "ls", "List trials, newest first.")
    trial_ls.set_defaults(handler=cmd_trial_ls)
    trial_show = _action(trial_commands, "show", "Show a trial: what it says, and each run.")
    trial_show.set_defaults(handler=cmd_trial_show)
    trial_show.add_argument("trial", help=TRIAL_HELP)
    trial_start = _action(
        trial_commands, "start", "Start a trial that is ready, or go on with one that waits."
    )
    trial_start.set_defaults(handler=cmd_trial_start)
    trial_start.add_argument("trial", help=TRIAL_HELP)
    trial_start.add_argument("-d", "--detach", action="store_true", help="do not follow it")
    trial_cancel = _action(trial_commands, "cancel", "Stop a trial where it is: no verdict.")
    trial_cancel.set_defaults(handler=cmd_trial_cancel)
    trial_cancel.add_argument("trial", help=TRIAL_HELP)
    trial_tasks = _action(
        trial_commands,
        "tasks",
        "List the past tasks of a folder that a trial could use, those that say most first.",
    )
    trial_tasks.set_defaults(handler=cmd_trial_tasks)
    trial_tasks.add_argument("-C", "--cwd", help="the folder (default: here)")

    plans = commands.add_parser(
        "plan",
        **_NO_COLOR,
        help="See plans settled before a worker starts.",
        description="See plans settled before a worker starts.",
    )
    plans.set_defaults(handler=lambda _args: plans.print_help() or 2)
    plan_commands = plans.add_subparsers(metavar="ACTION")
    plan_show = _action(
        plan_commands,
        "show",
        "Show a plan: its task, the plan, the done list, points and verdicts.",
    )
    plan_show.set_defaults(handler=cmd_plan_show)
    plan_show.add_argument("plan", help="the plan's id, or a unique start of it")
    plan_ls = _action(plan_commands, "ls", "List plans.")
    plan_ls.set_defaults(handler=cmd_plan_ls)

    rules = commands.add_parser(
        "rules",
        **_NO_COLOR,
        help="Manage allow rules saved for a folder.",
        description="Manage allow rules saved for a folder. Later worker runs there start "
        "with them.",
    )
    rules.set_defaults(handler=lambda _args: rules.print_help() or 2)
    rules_commands = rules.add_subparsers(metavar="ACTION")
    rules_ls = _action(rules_commands, "ls", "List saved rules.")
    rules_ls.set_defaults(handler=cmd_rules_ls)
    rules_ls.add_argument("-C", "--cwd", help="only the rules for runs in this folder")
    rules_add = _action(rules_commands, "add", "Save a rule for a folder.")
    rules_add.set_defaults(handler=cmd_rules_add)
    rules_add.add_argument("-C", "--cwd", help="the folder (default: here)")
    rules_add.add_argument("harness", help="the agent the rule is for, for example claude")
    rules_add.add_argument("rule", help="the rule, in that agent's own syntax")
    rules_rm = _action(rules_commands, "rm", "Stop a saved rule reaching later runs.")
    rules_rm.set_defaults(handler=cmd_rules_rm)
    rules_rm.add_argument("rule", help="the rule's id, or a unique start of it")

    budget = commands.add_parser(
        "budget",
        **_NO_COLOR,
        help="Set how much runs in a folder may spend.",
        description="Set how much runs in a folder may spend, in US dollars, counted from "
        "when it is set. A run does not start once the budget is used up, and a run whose "
        f"model call uses it up is stopped and put to you. Note: {budgets.COUNTS}.",
    )
    budget.set_defaults(handler=lambda _args: budget.print_help() or 2)
    budget_commands = budget.add_subparsers(metavar="ACTION")
    budget_ls = _action(budget_commands, "ls", "List budgets and what each has counted.")
    budget_ls.set_defaults(handler=cmd_budget_ls)
    budget_ls.add_argument("-C", "--cwd", help="only the budget for runs in this folder")
    budget_set = _action(
        budget_commands,
        "set",
        "Set a folder's budget, or change it; a change keeps counting from the first setting.",
    )
    budget_set.set_defaults(handler=cmd_budget_set)
    budget_set.add_argument("-C", "--cwd", help="the folder (default: here)")
    budget_set.add_argument("usd", type=float, help="the most its runs may spend, in US dollars")
    budget_rm = _action(budget_commands, "rm", "Remove a folder's budget.")
    budget_rm.set_defaults(handler=cmd_budget_rm)
    budget_rm.add_argument("-C", "--cwd", help="the folder (default: here)")
    budget_rm.add_argument("budget", nargs="?", help="the budget's id, or a unique start of it")

    copies = commands.add_parser(
        "copies",
        **_NO_COLOR,
        help="See and delete the copies of your folders that diffs are read from.",
        description="To show what a run changed, Elamness copies its folder before and after "
        "it. The copies of a conversation are deleted some days after nothing needs them any "
        "more: it has ended, you decided on it, and what you accepted in a workspace was landed "
        "or the workspace removed. Its runs, the names of the files they changed and your "
        "decisions stay; only its diffs can no longer be shown.",
    )
    copies.set_defaults(handler=lambda _args: copies.print_help() or 2)
    copies_commands = copies.add_subparsers(metavar="ACTION")
    copies_ls = _action(copies_commands, "ls", "List the folders with copies, the largest first.")
    copies_ls.set_defaults(handler=cmd_copies_ls)
    copies_keep = _action(
        copies_commands,
        "keep",
        f"Set how long copies are kept once nothing needs them any more ({COPIES_DAYS} days, "
        "unless set).",
    )
    copies_keep.set_defaults(handler=cmd_copies_keep)
    copies_keep.add_argument("days", type=_days, metavar="DAYS", help="how many days, or: forever")
    copies_rm = _action(copies_commands, "rm", "Delete now the copies that nothing needs any more.")
    copies_rm.set_defaults(handler=cmd_copies_rm)
    where = copies_rm.add_mutually_exclusive_group(required=True)
    where.add_argument("-C", "--cwd", metavar="DIR", help="those of one folder")
    where.add_argument("-a", "--all", action="store_true", help="those of every folder")
    copies_rm.add_argument(
        "--older-than",
        type=float,
        default=0,
        metavar="DAYS",
        help="only of conversations in which nothing happened for DAYS days",
    )
    copies_rm.add_argument("--dry-run", action="store_true", help="only say what would be deleted")

    boxed = commands.add_parser(
        "sandbox",
        **_NO_COLOR,
        help="Show the sandbox Elamness runs its own commands in, or try one in it.",
        description="Show the sandbox Elamness runs its own commands in: which one, its "
        "version, and whether it can start here. Needs no daemon.",
    )
    boxed.set_defaults(handler=cmd_sandbox)
    boxed_commands = boxed.add_subparsers(metavar="ACTION")
    boxed_run = _action(
        boxed_commands,
        "run",
        "Run a command in the sandbox: it can write only in the folder and a scratch "
        "directory, cannot read the state directory, and has no network unless asked. "
        "Exits with the command's status, 124 on a timeout. Needs no daemon.",
    )
    boxed_run.set_defaults(handler=cmd_sandbox_run)
    boxed_run.add_argument("-C", "--cwd", metavar="DIR", help="the folder (default: here)")
    boxed_run.add_argument(
        "--network", action="store_true", help="let the command reach the network"
    )
    boxed_run.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_SANDBOX_TIMEOUT,
        metavar="SECONDS",
        help=f"stop the command after this long (default {DEFAULT_SANDBOX_TIMEOUT:g})",
    )
    boxed_run.add_argument(
        "--unsandboxed",
        action="store_true",
        help="run it with no sandbox at all, as you; for trying a command, never the default",
    )
    boxed_run.add_argument(
        "command", nargs="*", metavar="-- CMD [ARG ...]", help="the command and its arguments"
    )
    return parser


SESSION_HELP = "the session's id, or a unique start of it"
ITEM_HELP = "the inbox item's id, or a unique start of it"
TASK_HELP = "the task's id, or a unique start of it"
TRIAL_HELP = "the trial's id, or a unique start of it"
# From Python 3.14 argparse colours its help with escape sequences, which the text
# only streams would show as text. Every parser here is made with colour off.
_NO_COLOR: dict[str, Any] = {"color": False} if sys.version_info >= (3, 14) else {}


def _action(commands: Any, name: str, summary: str) -> argparse.ArgumentParser:
    """One action under ws, plan or rules, with its summary shown in its own help too."""
    return commands.add_parser(name, help=summary, description=summary, **_NO_COLOR)


def _session_options(sub: argparse.ArgumentParser) -> None:
    sub.add_argument(
        "--allow",
        action="append",
        default=[],
        metavar="RULE",
        help="something the agent may do without asking, in its own rule syntax; repeatable",
    )
    sub.add_argument("-d", "--detach", action="store_true", help="print the id and return")


def _env_options(sub: argparse.ArgumentParser) -> None:
    """--grant and --pass-env: variables passed to the agent."""
    sub.add_argument(
        "--grant",
        action="append",
        default=[],
        metavar="NAME",
        help="pass a named set of variables to the agent; ssh passes the ssh agent's socket; "
        "repeatable",
    )
    sub.add_argument(
        "--pass-env",
        action="append",
        default=[],
        metavar="VARIABLE",
        help="pass one variable from the daemon's environment to the agent; repeatable",
    )


def _judge_options(sub: argparse.ArgumentParser) -> None:
    """--judge and --send-backs: a judge on each result."""
    sub.add_argument(
        "--judge",
        metavar="HARNESS[:MODEL]",
        help="have a second agent read each result and pass it or send it back",
    )
    sub.add_argument(
        "--send-backs",
        type=int,
        default=None,
        metavar="N",
        help="how often the judge may send the work back before it comes to you, 0 to 5 "
        "(default 2); needs --judge",
    )


def _check_options(sub: argparse.ArgumentParser) -> None:
    """--check and the options that go with it."""
    sub.add_argument(
        "--check",
        metavar="CMD",
        help="after each clean run, run this command in the folder, in the sandbox; exit "
        "status 0 passes, and a fail goes back to the agent with the end of the output",
    )
    sub.add_argument(
        "--check-timeout",
        type=int,
        default=None,
        metavar="SECONDS",
        help="stop the check after this long, 1 to 86400 (default 600); needs --check",
    )
    sub.add_argument(
        "--check-send-backs",
        type=int,
        default=None,
        metavar="N",
        help="how often a failed check sends the work back before it comes to you, 0 to 10 "
        "(default 3); needs --check",
    )
    sub.add_argument(
        "--check-network",
        action="store_true",
        help="let the check reach the network; needs --check",
    )
    sub.add_argument(
        "--check-unsandboxed",
        action="store_true",
        help="run the check with no sandbox at all, as you; it runs what the agent wrote; "
        "needs --check",
    )
    sub.add_argument(
        "--fixed",
        action="append",
        default=[],
        metavar="PATH",
        help="a file or directory, relative to the folder, that the agent must leave as it "
        "was; a change to it sends the work back without running the check; repeatable; "
        "needs --check and a git checkout",
    )
    sub.add_argument(
        "--at-least",
        type=float,
        default=None,
        metavar="X",
        help="the check passes only if the last number on its last line is at least X; "
        "needs --check",
    )
    sub.add_argument(
        "--at-most",
        type=float,
        default=None,
        metavar="X",
        help="the check passes only if that number is at most X; needs --check",
    )


def main(argv: list[str] | None = None) -> int:
    """Run one `elam` command. Everything it prints for a person is text only.

    Messages, diffs, notes, prompts and the rest are text an agent controls. Every
    write to standard output and error, argparse's help and errors included, goes
    through `render.terminal_text`, so a hidden or control character is shown and
    never acted on.
    """
    with render.text_only_output():
        return _main(argv)


def _main(argv: list[str] | None) -> int:
    parser = build_parser()
    words = list(sys.argv[1:] if argv is None else argv)
    args, extra = parser.parse_known_args(words)
    if getattr(args, "handler", None) is cmd_sandbox_run:
        # Everything after the first "--" is the command, read as it is. argparse treats
        # "--" differently across Python versions, so it is split here.
        if "--" in words:
            cut = words.index("--")
            args, extra = parser.parse_known_args(words[:cut])
            args.command = [*args.command, *words[cut + 1 :]]
        if extra:
            parser.error(f"unrecognized arguments: {' '.join(extra)}; put the command after --")
    if not hasattr(args, "handler"):
        parser.print_help()
        return 2
    if extra:
        # argparse gives up on an optional positional that follows an option
        # ("elam log -f SESSION"); accept that spelling too.
        if args.handler is cmd_log and args.session is None and len(extra) == 1:
            args.session = extra[0]
        else:
            parser.error(f"unrecognized arguments: {' '.join(extra)}")
    try:
        return int(args.handler(args))
    except CliError as exc:
        print(f"elam: {exc}", file=sys.stderr)
        return 1
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
