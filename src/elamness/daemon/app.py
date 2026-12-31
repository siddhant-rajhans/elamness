"""The local HTTP API. Every client, including the `elam` command, goes through it.

Three checks run before any route: the request must be addressed to this
machine by a loopback name (this stops DNS rebinding), must not come from a web
page on another origin, and must carry the token from the state directory.

The one exception is the token for the web screen's own files: a GET of one of a
fixed list of paths is served without it, because those files hold no secret.
The page then sends the token with every API call it makes.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
from collections.abc import AsyncIterator, Callable, Coroutine
from datetime import UTC, datetime, timedelta
from importlib import resources
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .. import __version__, demo, insights, pricing, procs, scorecard, setup, usage
from .. import events as ev
from ..config import LOOPBACK_HOSTS, MIN_TOKEN_LENGTH
from ..core import Core
from ..errors import Conflict, ElamError, NotFound, TooLarge
from ..events import Event
from ..words import at_work, is_are, plural
from .folders import folder_page

MAX_BODY = 1_000_000
STREAM_PAGE = 500
KEEPALIVE_SECONDS = 15.0
MAX_SINCE_DAYS = 36500

BodyT = TypeVar("BodyT", bound=BaseModel)

# The web screen: each path the daemon serves without a token, the file in the
# package's `web` folder it serves, and its type. Nothing else is ever served from
# that folder, and no file path is built from a request.
STATIC_FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/dom.js": ("dom.js", "text/javascript; charset=utf-8"),
    "/logic.js": ("logic.js", "text/javascript; charset=utf-8"),
    "/mark.png": ("mark.png", "image/png"),
}
STATIC_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


# ----------------------------------------------------------------- the guard


READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _from_agent(client: object, server: object) -> JSONResponse | None:
    """The refusal for a request a run or a check is behind, or may be. Runs in a thread."""
    try:
        who = procs.request_from_agent(client, server)
    except procs.AskerGone:
        return _error(
            403,
            "asker_gone",
            "the program that asked left before it could be looked up, so nothing was "
            "changed: while an agent or a check runs, whoever asks waits for the answer",
        )
    if who is None:
        return None
    return _error(
        403,
        "forbidden_agent",
        f"a program that {who} started cannot change anything here: "
        "a person decides, from the screen or a terminal of their own",
    )


class Guard:
    """Refuses any request that is not from this machine with the right token.

    The host and origin checks hold for every request. Only a GET of one of the
    web screen's fixed paths is let through without the token. A request that would
    change anything is refused when it comes from a program an agent run or a check
    started, since such a program can read the token like any other of the account's.
    """

    def __init__(self, app: ASGIApp, token: str) -> None:
        if len(token) < MIN_TOKEN_LENGTH:
            raise ValueError("the API token is missing or too short")
        self._app = app
        self._token = token.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        refusal: JSONResponse | None = None
        origin = headers.get("origin")
        if _hostname(headers.get("host", "")) not in LOOPBACK_HOSTS:
            refusal = _error(403, "forbidden_host", "requests must be addressed to localhost")
        elif origin is not None and (urlsplit(origin).hostname or "") not in LOOPBACK_HOSTS:
            refusal = _error(403, "forbidden_origin", "requests from other sites are refused")
        elif scope.get("method") == "GET" and scope.get("path") in STATIC_FILES:
            pass  # the web screen's own files: no secret in them, so no token needed
        else:
            scheme, _, supplied = headers.get("authorization", "").partition(" ")
            given = supplied.strip().encode()
            if (
                scheme.lower() != "bearer"
                or not given
                or not hmac.compare_digest(given, self._token)
            ):
                refusal = _error(401, "unauthorized", "missing or wrong token")
                refusal.headers["WWW-Authenticate"] = "Bearer"
        if refusal is None and scope.get("method") not in READ_METHODS and procs.any_started():
            refusal = await asyncio.to_thread(_from_agent, scope.get("client"), scope.get("server"))
        if refusal is not None:
            await refusal(scope, receive, send)
            return
        await self._app(scope, receive, send)


def _hostname(host_header: str) -> str:
    """The host part of a Host header: "127.0.0.1:7421", "localhost" or "[::1]:7421"."""
    value = host_header.strip().lower()
    if value.startswith("["):
        return value[1:].partition("]")[0]
    return value.rpartition(":")[0] if ":" in value else value


# ------------------------------------------------------------------- helpers


def _ok(payload: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status)


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def _core(request: Request) -> Core:
    return request.app.state.core


def _int(value: str | None, default: int, name: str) -> int:
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except ValueError:
        raise ElamError(f"{name} must be a whole number") from None
    if number < 0:
        raise ElamError(f"{name} must not be negative")
    return number


def _types(request: Request) -> list[str] | None:
    raw = request.query_params.get("types")
    if not raw:
        return None
    return [part for part in (piece.strip() for piece in raw.split(",")) if part]


async def _body(request: Request, model: type[BodyT]) -> BodyT:
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > MAX_BODY:
            raise TooLarge("the request body is too large")
    try:
        return model.model_validate_json(bytes(raw) or b"{}")
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"]) or "body"
        raise ElamError(f"{where}: {first['msg']}") from None


# -------------------------------------------------------------- request bodies


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateSession(_Strict):
    harness: str
    prompt: str
    cwd: str | None = None
    workspace_id: str | None = None
    model: str | None = None
    allow_tools: list[str] = Field(default_factory=list)
    env: list[str] = Field(default_factory=list, max_length=32)
    default_rules: bool = True
    judge: dict[str, Any] | None = None
    # The worker's check: {"command", "timeout", "send_backs", "network", "unsandboxed",
    # "fixed", "at_least", "at_most"}. With a plan, it is the check of the worker it starts.
    check: dict[str, Any] | None = None
    # Settle a plan first: {"planner", "judge", "send_backs", "start"}.
    plan: dict[str, Any] | None = None


class TaskAttempt(_Strict):
    harness: str
    model: str | None = None


class CreateTask(_Strict):
    prompt: str
    cwd: str
    attempts: list[TaskAttempt] = Field(max_length=16)
    allow_tools: list[str] = Field(default_factory=list)
    env: list[str] = Field(default_factory=list, max_length=32)
    default_rules: bool = True
    judge: dict[str, Any] | None = None
    check: dict[str, Any] | None = None


class AcceptAttempt(_Strict):
    attempt: int


class CreateTrial(_Strict):
    cwd: str
    skill: str  # its folder, or the name of one the agent has
    sessions: list[str] = Field(default_factory=list, max_length=100)
    tasks: int | None = None
    times: int | None = None
    harness: str | None = None
    model: str | None = None
    allow_tools: list[str] = Field(default_factory=list)
    setup: str | None = None
    minutes: float | None = None
    go: bool = False  # start without asking again, once it is known what it takes


class CreateLanding(_Strict):
    session_id: str | None = None
    task_id: str | None = None
    onto: str | None = None
    check: bool = True
    message: str | None = Field(default=None, max_length=10_000)


class CreateWorkspace(_Strict):
    repo: str
    name: str | None = None
    base: str | None = None


class ContinueSession(_Strict):
    prompt: str
    allow_tools: list[str] = Field(default_factory=list)


class ResolveItem(_Strict):
    decision: str
    note: str | None = Field(default=None, max_length=20_000)
    always: bool = False


class SaveRule(_Strict):
    folder: str
    harness: str
    rule: str


class SetBudget(_Strict):
    folder: str
    usd: float


class KeepCopies(_Strict):
    days: int | None  # None is for good, and has to be said


class DeleteCopies(_Strict):
    folder: str | None = None
    all: bool = False
    older_than: float = 0
    dry_run: bool = False


class Stop(_Strict):
    interrupt: bool = False  # whatever is at work too


# -------------------------------------------------------------------- routes


async def health(request: Request) -> JSONResponse:
    core = _core(request)
    return _ok(
        {
            "ok": True,
            "version": __version__,
            "started_at": core.started_at,
            "home": str(core.paths.home),
            "allowed_roots": [str(root) for root in core.sessions.allowed_roots],
            "last_seq": core.state.last_seq,
            "active_sessions": len(core.state.active_sessions()),
            "at_work": core.at_work(),
            "open_inbox": len(core.state.open_inbox()),
            "limits": core.state.limits,
            "sandbox": (await core.sandbox()).to_dict(),
            "awake": core.awake.to_dict(),
            "log_error": core.store.trouble,
        }
    )


async def conversation(request: Request) -> JSONResponse:
    """Every session of one conversation, with the judges that read them and their verdicts."""
    core = _core(request)
    session = core.state.sessions.get(request.path_params["session_id"])
    if session is None:
        raise NotFound(f"no such session: {request.path_params['session_id']}")
    members = core.state.conversation(session.root_id)
    ids = {member.id for member in members}
    judges = core.state.judges_of(ids)
    return _ok(
        {
            "root_id": session.root_id,
            "sessions": [member.to_dict() for member in members],
            "judges": [judge.to_dict() for judge in judges],
            "verdicts": core.state.verdicts.get(session.root_id, []),
            "checks": core.state.checks.get(session.root_id, []),
            "inbox": [i.to_dict() for i in core.state.inbox.values() if i.session_id in ids],
            "landing": core.landings.latest(session.root_id),
        }
    )


async def list_folders(request: Request) -> JSONResponse:
    page = await asyncio.to_thread(folder_page, _core(request), request.query_params.get("path"))
    return _ok(page)


async def get_setup(request: Request) -> JSONResponse:
    """What a first run needs: git, an agent, and the sandbox for checks."""
    core = _core(request)
    refresh = request.query_params.get("refresh") in ("1", "true")
    box = await core.sandbox()
    agents, reaches = await asyncio.gather(
        core.harnesses(refresh=refresh), core.sandbox_reaches_here()
    )
    return _ok(
        {
            **await asyncio.to_thread(setup.found),
            "harnesses": agents,
            "sandbox": {**box.to_dict(), "reaches_here": reaches},
            "sessions": len(core.state.sessions),
        }
    )


async def install_git(request: Request) -> JSONResponse:
    """Answers when Git is installed, or says why it is not."""
    await asyncio.to_thread(setup.install_git)
    return _ok(await asyncio.to_thread(setup.found))


async def start_demo(request: Request) -> JSONResponse:
    """A first run that needs no agent and no project of the person's."""
    core = _core(request)
    session_id = await demo.start(core.sessions, core.paths.workspaces)
    return _ok({"session": core.state.sessions[session_id].to_dict()}, status=201)


async def list_harnesses(request: Request) -> JSONResponse:
    refresh = request.query_params.get("refresh") in ("1", "true")
    return _ok({"harnesses": await _core(request).harnesses(refresh=refresh)})


async def list_sessions(request: Request) -> JSONResponse:
    """Every session, oldest first. With `newest=N`, the newest N and those still going, each
    with the rest of its conversation, but no runs of trials: those are listed with their trial.
    `total` is how many of these there are in the log."""
    core = _core(request)
    newest = _newest(request)
    if request.query_params.get("status") == "active":
        sessions = core.state.active_sessions()
    elif newest is not None:
        sessions = core.state.newest_sessions(newest)
    else:
        sessions = list(core.state.sessions.values())
    total = len(core.state.sessions if newest is None else core.state.own_sessions())
    return _ok({"sessions": [s.to_dict() for s in sessions], "total": total})


def _newest(request: Request) -> int | None:
    """`newest=N`: how many of the newest the caller wants. None when it wants all."""
    raw = request.query_params.get("newest")
    if raw is None:
        return None
    if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw[:9]) <= 100_000:
        raise ElamError("newest must be a number from 1 to 100000")
    return int(raw[:9])


def _agent(setup: Any) -> str | None:
    """The agent a judge's or a planner's part of a request names. What is wrong with that
    part is said where it is read."""
    name = setup.get("harness") if isinstance(setup, dict) else None
    return name if isinstance(name, str) else None


async def create_session(request: Request) -> JSONResponse:
    core = _core(request)
    body = await _body(request, CreateSession)
    cwd = body.cwd
    if body.workspace_id is not None:
        cwd = core.workspaces.get(body.workspace_id).path
    if cwd is None:
        raise ElamError("give either cwd or workspace_id")
    if isinstance(body.check, dict) and not body.check.get("unsandboxed"):
        await core.sandbox()  # found off the event loop once, before a start asks for it
    plan = body.plan or {}
    await core.check_ready(
        body.harness, *(_agent(one) for one in (body.judge, plan.get("planner"), plan.get("judge")))
    )
    if body.plan is not None:
        # No worker starts yet: a planner and a judge settle a plan first.
        plan_id = core.sessions.start_plan(
            task=body.prompt,
            cwd=cwd,
            plan=body.plan,
            harness=body.harness,
            model=body.model,
            allow_tools=body.allow_tools,
            workspace_id=body.workspace_id,
            env_names=body.env,
            default_rules=body.default_rules,
            judge=body.judge,
            check=body.check,
        )
        return _ok({"plan": core.state.plans[plan_id].to_dict()}, status=201)
    session_id = core.sessions.start(
        harness=body.harness,
        prompt=body.prompt,
        cwd=cwd,
        model=body.model,
        allow_tools=body.allow_tools,
        workspace_id=body.workspace_id,
        env_names=body.env,
        default_rules=body.default_rules,
        judge=body.judge,
        check=body.check,
    )
    return _ok({"session": core.state.sessions[session_id].to_dict()}, status=201)


async def list_plans(request: Request) -> JSONResponse:
    plans = list(_core(request).state.plans.values())
    return _ok({"plans": [plan.to_dict() for plan in plans]})


async def get_plan(request: Request) -> JSONResponse:
    """One plan, with the sessions that planned, checked and carried it out, and its items."""
    core = _core(request)
    plan = core.state.plans.get(request.path_params["plan_id"])
    if plan is None:
        raise NotFound(f"no such plan: {request.path_params['plan_id']}")
    sessions = [s.to_dict() for s in core.state.sessions.values() if s.plan_id == plan.id]
    items = [i.to_dict() for i in core.state.inbox.values() if i.data.get("plan_id") == plan.id]
    return _ok({"plan": plan.to_dict(), "sessions": sessions, "inbox": items})


async def list_tasks(request: Request) -> JSONResponse:
    return _ok({"tasks": _core(request).tasks.listed()})


async def create_task(request: Request) -> JSONResponse:
    """One prompt given to several agents at once, each in a workspace of its own."""
    core = _core(request)
    body = await _body(request, CreateTask)
    if isinstance(body.check, dict) and not body.check.get("unsandboxed"):
        await core.sandbox()  # found off the event loop once, before a start asks for it
    await core.check_ready(*(attempt.harness for attempt in body.attempts), _agent(body.judge))
    task_id = await core.tasks.create(
        cwd=body.cwd,
        attempts=[attempt.model_dump() for attempt in body.attempts],
        prompt=body.prompt,
        check=body.check,
        judge=body.judge,
        allow_tools=body.allow_tools,
        env_names=body.env,
        default_rules=body.default_rules,
    )
    return _ok({"task": core.tasks.view(task_id)}, status=201)


async def get_task(request: Request) -> JSONResponse:
    """One task, with each attempt as it stands now, and its task items."""
    core = _core(request)
    task_id = request.path_params["task_id"]
    return _ok({"task": core.tasks.view(task_id), "inbox": core.tasks.items(task_id)})


async def accept_task(request: Request) -> JSONResponse:
    core = _core(request)
    body = await _body(request, AcceptAttempt)
    return _ok({"task": core.tasks.accept(request.path_params["task_id"], body.attempt)})


async def cancel_task(request: Request) -> JSONResponse:
    return _ok({"task": _core(request).tasks.cancel(request.path_params["task_id"])})


async def list_past_tasks(request: Request) -> JSONResponse:
    """The past tasks of a folder that a trial could repeat, the most telling first."""
    cwd = request.query_params.get("cwd")
    if not cwd:
        raise ElamError("give cwd, the folder the tasks were in")
    return _ok(await _core(request).trials.candidates(cwd))


async def list_trials(request: Request) -> JSONResponse:
    """Every trial, the newest first. With `at_work=1`, those that go on without anyone."""
    at_work = request.query_params.get("at_work") == "1"
    return _ok({"trials": _core(request).trials.listed(at_work=at_work)})


async def create_trial(request: Request) -> JSONResponse:
    """Try a skill on past tasks: with it and without it. Its preparation starts at once and
    costs nothing; no agent runs before the person says so."""
    core = _core(request)
    body = await _body(request, CreateTrial)
    await core.sandbox()  # found off the event loop once, before a check asks for it
    trial_id = await core.trials.create(**body.model_dump())
    return _ok({"trial": core.trials.view(trial_id)}, status=201)


async def get_trial(request: Request) -> JSONResponse:
    """One trial with its tasks, each of its runs, and what there is to say of it."""
    core = _core(request)
    trial_id = request.path_params["trial_id"]
    return _ok({"trial": core.trials.view(trial_id), "inbox": core.trials.items(trial_id)})


async def start_trial(request: Request) -> JSONResponse:
    """The person's yes to what a trial takes, or to going on with one that waits."""
    core = _core(request)
    trial_id = request.path_params["trial_id"]
    core.trials.start(trial_id)
    return _ok({"trial": core.trials.view(trial_id)})


async def cancel_trial(request: Request) -> JSONResponse:
    core = _core(request)
    trial_id = request.path_params["trial_id"]
    core.trials.cancel(trial_id)
    return _ok({"trial": core.trials.view(trial_id)})


async def list_landings(request: Request) -> JSONResponse:
    return _ok({"landings": _core(request).landings.listed()})


async def create_landing(request: Request) -> JSONResponse:
    """Land work a person accepted onto a branch of their repository. Only a person asks."""
    core = _core(request)
    body = await _body(request, CreateLanding)
    landing_id = await core.landings.request(
        session_id=body.session_id,
        task_id=body.task_id,
        onto=body.onto,
        check=body.check,
        message=body.message,
    )
    landing = core.landings.view(landing_id)
    notes = []
    if landing["later_runs"]:
        notes.append(
            f"{plural(landing['later_runs'], 'run')} of this conversation came after the accept; "
            "their work is not part of this landing"
        )
    item = core.state.inbox.get(str(landing.get("item_id") or ""))
    left = [str(path) for path in (item.data if item else {}).get("check_paths") or []]
    if left:
        notes.append(
            f"{plural(len(left), 'path')} the check changed {is_are(len(left))} in the accepted "
            f"tree and {'lands' if len(left) == 1 else 'land'} with it: "
            f"{', '.join(left[:5])}{' ...' if len(left) > 5 else ''}"
        )
    return _ok({"landing": landing, "notes": notes}, status=201)


async def get_landing(request: Request) -> JSONResponse:
    return _ok({"landing": _core(request).landings.view(request.path_params["landing_id"])})


async def cancel_landing(request: Request) -> JSONResponse:
    return _ok({"landing": _core(request).landings.cancel(request.path_params["landing_id"])})


async def list_workspaces(request: Request) -> JSONResponse:
    workspaces = list(_core(request).state.workspaces.values())
    if request.query_params.get("status", "active") != "all":
        workspaces = [w for w in workspaces if w.status == "active"]
    return _ok({"workspaces": [w.to_dict() for w in workspaces]})


async def create_workspace(request: Request) -> JSONResponse:
    core = _core(request)
    body = await _body(request, CreateWorkspace)
    workspace_id = await core.workspaces.create(body.repo, name=body.name, base=body.base)
    return _ok({"workspace": core.state.workspaces[workspace_id].to_dict()}, status=201)


async def remove_workspace(request: Request) -> JSONResponse:
    core = _core(request)
    workspace_id = request.path_params["workspace_id"]
    force = request.query_params.get("force") in ("1", "true")
    await core.workspaces.remove(workspace_id, force=force)
    return _ok({"workspace": core.state.workspaces[workspace_id].to_dict()})


async def get_session(request: Request) -> JSONResponse:
    core = _core(request)
    session = core.state.sessions.get(request.path_params["session_id"])
    if session is None:
        raise NotFound(f"no such session: {request.path_params['session_id']}")
    inbox = [i.to_dict() for i in core.state.inbox.values() if i.session_id == session.id]
    found = core.state.checks.get(session.root_id, [])
    checks = [entry for entry in found if entry["session_id"] == session.id]
    landing = core.landings.latest(session.root_id)
    return _ok({"session": session.to_dict(), "inbox": inbox, "checks": checks, "landing": landing})


async def session_calls(request: Request) -> JSONResponse:
    """A session's model calls, read from the log, with their totals and the agent's own.

    Every cost here other than `reported` is Elamness's estimate at the list prices of
    `prices_as_of`. A call or total that has no estimate is null, never zero.
    """
    core = _core(request)
    session = core.state.sessions.get(request.path_params["session_id"])
    if session is None:
        raise NotFound(f"no such session: {request.path_params['session_id']}")
    calls: list[dict[str, Any]] = []
    after = 0
    while True:
        page = core.store.read(
            after=after, limit=STREAM_PAGE, session_id=session.id, types=[ev.SESSION_USAGE]
        )
        calls += [{**event.data, "seq": event.seq, "ts": event.ts} for event in page]
        if len(page) < STREAM_PAGE:
            break
        after = page[-1].seq
    return _ok(
        {
            "session_id": session.id,
            "harness": session.harness,
            "harness_version": session.harness_version,
            "billing": session.billing,
            "billing_source": session.billing_source,
            "provider": session.provider,
            "calls": calls,
            "totals": {
                "calls": session.calls,
                "calls_not_final": session.calls_not_final,
                "calls_unpriced": session.calls_unpriced,
                "tokens": session.tokens,
                "cost_estimate_usd": session.cost_estimate_usd,
            },
            "reported": {
                "cost_usd": session.cost_usd,
                "cost_run_usd": session.cost_run_usd,
                "usage": session.usage,
            },
            # A resumed agent may report the whole conversation's cost so far, while the
            # calls are this run's alone: then only this run's part is compared with them.
            "reported_covers": session.cost_covers or "run",
            # The prices its calls were estimated at, which may be older than today's table.
            "prices_as_of": session.prices_as_of or pricing.PRICES_AS_OF,
        }
    )


async def session_diff(request: Request) -> JSONResponse:
    """What a finished session changed, read from the folder as it was frozen then."""
    scope = request.query_params.get("scope") or "review"
    found = await _core(request).sessions.diff(request.path_params["session_id"], scope)
    return _ok(found)


async def cancel_session(request: Request) -> JSONResponse:
    core = _core(request)
    session_id = request.path_params["session_id"]
    stopped = core.sessions.cancel(session_id)
    return _ok({"session": core.state.sessions[session_id].to_dict(), "stopped": stopped})


async def continue_session(request: Request) -> JSONResponse:
    core = _core(request)
    body = await _body(request, ContinueSession)
    session_id = core.sessions.continue_session(
        request.path_params["session_id"], body.prompt, extra_allow=body.allow_tools
    )
    return _ok({"session": core.state.sessions[session_id].to_dict()}, status=201)


async def list_events(request: Request) -> JSONResponse:
    core = _core(request)
    query = request.query_params
    found = core.store.read(
        after=_int(query.get("after"), 0, "after"),
        limit=_int(query.get("limit"), STREAM_PAGE, "limit"),
        session_id=query.get("session_id"),
        types=_types(request),
    )
    return _ok({"events": [e.model_dump() for e in found], "last_seq": core.store.last_seq()})


async def stream_events(request: Request) -> StreamingResponse:
    """Server-sent events: everything after `after`, then each new event as it lands."""
    core = _core(request)
    query = request.query_params
    after = _int(request.headers.get("last-event-id") or query.get("after"), 0, "after")
    session_id = query.get("session_id")
    types = _types(request)

    async def body() -> AsyncIterator[bytes]:
        last = after
        waiter = core.hub.subscribe()
        try:
            yield b": connected\n\n"
            while True:
                waiter.clear()  # before reading, so an event landing mid-read wakes us again
                batch = core.store.read(
                    after=last, limit=STREAM_PAGE, session_id=session_id, types=types
                )
                for event in batch:
                    last = event.seq
                    yield _sse(event)
                if len(batch) == STREAM_PAGE:
                    continue
                if core.hub.closed:
                    return
                try:
                    await asyncio.wait_for(waiter.wait(), KEEPALIVE_SECONDS)
                except TimeoutError:
                    yield b": keepalive\n\n"
        finally:
            core.hub.unsubscribe(waiter)

    return StreamingResponse(
        body(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def _sse(event: Event) -> bytes:
    payload = json.dumps(event.model_dump(), separators=(",", ":"), ensure_ascii=False)
    return f"id: {event.seq}\nevent: {event.type}\ndata: {payload}\n\n".encode()


async def list_inbox(request: Request) -> JSONResponse:
    """Open items, or with `status=all` every one, oldest first. With `newest=N` too, the
    newest N and those still open. Each says what it is `about`."""
    core = _core(request)
    newest = _newest(request)
    items = core.state.open_inbox()
    if request.query_params.get("status", "open") == "all":
        everything = list(core.state.inbox.values())
        kept = everything if newest is None else everything[-newest:]
        items = [*(item for item in items if item.opened_seq < kept[0].opened_seq), *kept]
    return _ok({"items": [{**item.to_dict(), "about": core.state.about(item)} for item in items]})


async def resolve_item(request: Request) -> JSONResponse:
    core = _core(request)
    body = await _body(request, ResolveItem)
    item = core.state.inbox.get(request.path_params["item_id"])
    if item is not None and item.kind == "task" and item.status == "open":
        task_id = item.data.get("task_id")
        raise ElamError(
            f"a task item is settled through its task: elam task accept {task_id} N, "
            f"or elam task cancel {task_id}"
        )
    if item is not None and item.kind == "trial":
        goes_on = core.trials.resolve(item.id, body.decision, body.note)
        done = {"item_id": item.id, "decision": body.decision, "continued_session_id": None}
        return _ok({**done, "continued_trial_id": goes_on})
    outcome = core.sessions.resolve_inbox(
        request.path_params["item_id"], body.decision, note=body.note, always=body.always
    )
    return _ok(outcome)


async def list_rules(request: Request) -> JSONResponse:
    """The allow rules saved for folders, or for the one folder given."""
    found = _core(request).sessions.list_rules(request.query_params.get("folder") or None)
    return _ok({"rules": [rule.to_dict() for rule in found]})


async def save_rule(request: Request) -> JSONResponse:
    core = _core(request)
    body = await _body(request, SaveRule)
    saved = core.sessions.save_rule(body.folder, body.harness, body.rule)
    return _ok({"rule": saved.to_dict()}, status=201)


async def remove_rule(request: Request) -> JSONResponse:
    saved = _core(request).sessions.remove_rule(request.path_params["rule_id"])
    return _ok({"rule": saved.to_dict()})


async def list_budgets(request: Request) -> JSONResponse:
    """The budgets set for folders, or the one for the folder given."""
    found = _core(request).sessions.list_budgets(request.query_params.get("folder") or None)
    return _ok({"budgets": [budget.to_dict() for budget in found]})


async def set_budget(request: Request) -> JSONResponse:
    """Set a folder's budget, or change the amount of the one it has."""
    core = _core(request)
    body = await _body(request, SetBudget)
    budget = core.sessions.set_budget(body.folder, body.usd)
    return _ok({"budget": budget.to_dict()}, status=201)


async def remove_budget(request: Request) -> JSONResponse:
    budget = _core(request).sessions.remove_budget(request.path_params["budget_id"])
    return _ok({"budget": budget.to_dict()})


async def list_copies(request: Request) -> JSONResponse:
    """The copies kept of each folder, which diffs are read from: how large they are, which
    conversations still need them, and when the next are deleted."""
    return _ok(await _core(request).copies.listing())


async def keep_copies(request: Request) -> JSONResponse:
    """Set how many days copies are kept once nothing needs them any more."""
    core = _core(request)
    core.copies.keep_for((await _body(request, KeepCopies)).days)
    return _ok({"days": core.state.copies_days})


async def delete_copies(request: Request) -> JSONResponse:
    """Delete the copies nothing needs any more, of one folder or of all, or say what would go."""
    core = _core(request)
    body = await _body(request, DeleteCopies)
    if (body.folder is None) != body.all:
        raise ElamError("give either folder or all")
    folder = None if body.folder is None else Path(body.folder)
    return _ok(await core.copies.delete(folder, body.older_than, body.dry_run))


async def stop_daemon(request: Request) -> JSONResponse:
    """End the daemon as soon as this answer is out. What is at work is interrupted with it,
    and only when the request says so."""
    core = _core(request)
    body = await _body(request, Stop)
    working = core.at_work()
    if at_work(working) and not body.interrupt:
        raise Conflict(f"not stopped: {at_work(working)}")
    end = BackgroundTask(request.app.state.stop)
    return JSONResponse({"stopping": True, "interrupted": working}, background=end)


# ---------------------------------------------------------------- web screen


async def get_limits(request: Request) -> JSONResponse:
    """How much of each agent plan's usage is used: the newest reading this machine has.

    Codex's comes from its own session log, Claude's from the newest Claude run
    through Elamness. Each reading says when it was taken; nothing is fetched.
    """
    core = _core(request)
    recorded = dict(core.state.limits)
    found = await asyncio.to_thread(usage.readings, recorded)
    return _ok({"limits": found})


def _folder_and_since(core: Core, request: Request) -> tuple[str | None, datetime | None]:
    """The folder key and the earliest start time a counting route was asked for."""
    query = request.query_params
    days = _int(query.get("since"), 0, "since")
    if days > MAX_SINCE_DAYS:
        raise ElamError(f"since is at most {MAX_SINCE_DAYS} days")
    since = datetime.now(UTC) - timedelta(days=days) if days else None
    folder: str | None = None
    if query.get("all") not in ("1", "true"):
        cwd = query.get("cwd")
        if not cwd:
            raise ElamError("give cwd, the folder to keep score for, or all=1")
        try:
            folder = str(core.sessions.folder_of(Path(cwd).expanduser().resolve())[0])
        except (OSError, ValueError, RuntimeError):
            raise ElamError(f"not a folder that can be read: {cwd!r}") from None
    return folder, since


async def get_scorecard(request: Request) -> JSONResponse:
    """The scorecard of one folder (`cwd`) or of every folder (`all`), read from the log.

    `since` is a number of days: only conversations whose first run started within it.
    """
    core = _core(request)
    folder, since = _folder_and_since(core, request)
    return _ok(scorecard.scorecard(core.state, folder, since))


async def get_insights(request: Request) -> JSONResponse:
    """Where time and money went in one folder (`cwd`) or every folder (`all`), read from
    the log. `since` is a number of days, as for the scorecard."""
    core = _core(request)
    folder, since = _folder_and_since(core, request)
    return _ok(insights.insights(core.state, folder, since, datetime.now(UTC)))


def _static_route(
    body: bytes, media_type: str
) -> Callable[[Request], Coroutine[Any, Any, Response]]:
    async def serve(request: Request) -> Response:
        if request.method != "GET":  # Starlette adds HEAD to a GET route; only GET is served
            return _error(405, "method_not_allowed", "only GET is served here")
        return Response(body, media_type=media_type, headers=STATIC_HEADERS)

    return serve


def _static_routes() -> list[Route]:
    """One route per fixed web file, with the file read once from the package."""
    folder = resources.files("elamness") / "web"
    routes = []
    for path, (name, media_type) in STATIC_FILES.items():
        body = (folder / name).read_bytes()
        routes.append(Route(path, _static_route(body, media_type), methods=["GET"]))
    return routes


# ----------------------------------------------------------------------- app


async def _on_elam_error(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ElamError)
    return _error(exc.status, exc.code, str(exc))


async def _on_http_error(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, HTTPException)
    return _error(exc.status_code, "http_error", str(exc.detail))


async def _on_crash(_request: Request, _exc: Exception) -> JSONResponse:
    return _error(500, "internal", "the daemon hit an internal error; see its log")


@contextlib.asynccontextmanager
async def _lifespan(app: Starlette) -> AsyncIterator[None]:
    core: Core = app.state.core
    core.hub.bind(asyncio.get_running_loop())
    left = asyncio.create_task(core.end_left())
    awake = asyncio.create_task(core.watch_awake())
    retries = asyncio.create_task(core.watch_retries())
    copies = asyncio.create_task(core.watch_copies())
    try:
        yield
    finally:
        core.copies.stop()
        core.trials.stop()
        for watcher in (left, retries, copies):
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
        core.hub.close()
        await core.sessions.shutdown()
        await core.landings.shutdown()
        await core.trials.shutdown()
        awake.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await awake


def create_app(core: Core, stop: Callable[[], None] | None = None) -> Starlette:
    """The API and the web screen. `stop` ends the server around it."""
    app = Starlette(
        routes=[
            Route("/v1/health", health),
            Route("/v1/stop", stop_daemon, methods=["POST"]),
            Route("/v1/harnesses", list_harnesses),
            Route("/v1/setup", get_setup, methods=["GET"]),
            Route("/v1/setup/git", install_git, methods=["POST"]),
            Route("/v1/setup/demo", start_demo, methods=["POST"]),
            Route("/v1/folders", list_folders),
            Route("/v1/workspaces", list_workspaces, methods=["GET"]),
            Route("/v1/workspaces", create_workspace, methods=["POST"]),
            Route("/v1/workspaces/{workspace_id}", remove_workspace, methods=["DELETE"]),
            Route("/v1/sessions", list_sessions, methods=["GET"]),
            Route("/v1/sessions", create_session, methods=["POST"]),
            Route("/v1/sessions/{session_id}", get_session),
            Route("/v1/sessions/{session_id}/diff", session_diff),
            Route("/v1/sessions/{session_id}/calls", session_calls),
            Route("/v1/sessions/{session_id}/conversation", conversation),
            Route("/v1/sessions/{session_id}/cancel", cancel_session, methods=["POST"]),
            Route("/v1/sessions/{session_id}/continue", continue_session, methods=["POST"]),
            Route("/v1/tasks", list_tasks, methods=["GET"]),
            Route("/v1/tasks", create_task, methods=["POST"]),
            Route("/v1/tasks/{task_id}", get_task, methods=["GET"]),
            Route("/v1/tasks/{task_id}/accept", accept_task, methods=["POST"]),
            Route("/v1/tasks/{task_id}/cancel", cancel_task, methods=["POST"]),
            Route("/v1/past-tasks", list_past_tasks, methods=["GET"]),
            Route("/v1/trials", list_trials, methods=["GET"]),
            Route("/v1/trials", create_trial, methods=["POST"]),
            Route("/v1/trials/{trial_id}", get_trial, methods=["GET"]),
            Route("/v1/trials/{trial_id}/start", start_trial, methods=["POST"]),
            Route("/v1/trials/{trial_id}/cancel", cancel_trial, methods=["POST"]),
            Route("/v1/landings", list_landings, methods=["GET"]),
            Route("/v1/landings", create_landing, methods=["POST"]),
            Route("/v1/landings/{landing_id}", get_landing, methods=["GET"]),
            Route("/v1/landings/{landing_id}/cancel", cancel_landing, methods=["POST"]),
            Route("/v1/plans", list_plans),
            Route("/v1/plans/{plan_id}", get_plan),
            Route("/v1/events", list_events),
            Route("/v1/events/stream", stream_events),
            Route("/v1/inbox", list_inbox),
            Route("/v1/inbox/{item_id}/resolve", resolve_item, methods=["POST"]),
            Route("/v1/rules", list_rules, methods=["GET"]),
            Route("/v1/rules", save_rule, methods=["POST"]),
            Route("/v1/rules/{rule_id}", remove_rule, methods=["DELETE"]),
            Route("/v1/budgets", list_budgets, methods=["GET"]),
            Route("/v1/budgets", set_budget, methods=["POST"]),
            Route("/v1/budgets/{budget_id}", remove_budget, methods=["DELETE"]),
            Route("/v1/copies", list_copies, methods=["GET"]),
            Route("/v1/copies/keep", keep_copies, methods=["POST"]),
            Route("/v1/copies/delete", delete_copies, methods=["POST"]),
            Route("/v1/scorecard", get_scorecard, methods=["GET"]),
            Route("/v1/insights", get_insights, methods=["GET"]),
            Route("/v1/limits", get_limits, methods=["GET"]),
            *_static_routes(),
        ],
        lifespan=_lifespan,
        middleware=[Middleware(Guard, token=core.token)],
        exception_handlers={
            ElamError: _on_elam_error,
            HTTPException: _on_http_error,
            Exception: _on_crash,
        },
    )
    app.state.core = core
    app.state.stop = stop or core.begin_shutdown
    return app
