"""Why a provider stopped a run, read from the agents' own typed fields and never their words.

A run can end because its provider stopped serving it: the sign-in is no longer accepted,
the plan's allowance is used up until its reset, the account has no credits left, or the
service did not answer. None of that says anything about the agent's work. So Evals and
Insights count such a run apart, a task attempt is not used up by one, and the run can be
retried in its own conversation (`sessions.SessionManager.retry_due`).

Each adapter collects the typed fields its harness gives and asks this module what they
mean: a `failure` of {"class", "code", "status", "resets_at"}. What those fields do not
say is None, and the run is an ordinary failure, counted as the agent's as before. A
sentence is never read: providers reword them, and a wrong reading would quietly take a
real failure out of an agent's record.

The idea and the signals' meanings come from Infinitary (MIT): its notes on Claude Code's
typed failure fields and Codex's error codes. Rebuilt here without its code.
"""

from __future__ import annotations

from typing import Any

SIGNED_OUT = "signed_out"  # the provider no longer accepts the sign-in: its HTTP 401
NO_LOGIN = "no_login"  # no sign-in was found, so no request went out
REFUSED = "refused"  # the provider declines to serve this sign-in here
NO_CREDITS = "no_credits"  # the account's credit balance is too low for the request
LIMIT = "limit"  # the plan's allowance is used up until its reset
UNAVAILABLE = "unavailable"  # overloaded, a server error, a passing 429 or 403, no connection
NO_MODEL = "no_model"  # the model asked for is not served to this sign-in
CONTEXT_FULL = "context_full"  # the conversation no longer fits the model

# Left out of the agent's record: the provider stopped the run, not the agent.
PROVIDER = frozenset({SIGNED_OUT, NO_LOGIN, REFUSED, NO_CREDITS, LIMIT, UNAVAILABLE, NO_MODEL})
# Labelled, and still the agent's: the run itself grew past what the model takes.
RUN_OWN = frozenset({CONTEXT_FULL})
CLASSES = PROVIDER | RUN_OWN
# Retrying in the same conversation can help with every provider failure but a model
# that is not served: only another model fixes that.
RETRYABLE = PROVIDER - {NO_MODEL}

LABELS = {
    SIGNED_OUT: "signed out",
    NO_LOGIN: "not signed in",
    REFUSED: "sign-in refused",
    NO_CREDITS: "out of credits",
    LIMIT: "plan limit reached",
    UNAVAILABLE: "provider unavailable",
    NO_MODEL: "model not served",
    CONTEXT_FULL: "context full",
}

# How a person signs each harness in again.
SIGN_IN = {"claude": "run `claude` and type /login", "codex": "run `codex login`"}

# A Claude Code result that an API error ended. Any other `error_*` subtype is the loop
# stopping on its own bound (turns, budget): its requests were answered, so a failure it
# met on the way is not why it stopped.
CLAUDE_API_STOPS = frozenset({"success", "error_during_execution"})
# Claude Code's word for its own sign-in lookup finding nothing: no status, no request.
CLAUDE_NO_LOGIN = "authentication_failed"
# Its code for an organisation that does not allow this kind of sign-in. Matched by its
# ending, so the source never names a login store (tests/test_rules.py).
CLAUDE_REFUSED_ENDING = "_org_not_allowed"
CLAUDE_NO_CREDITS = "billing_error"
CLAUDE_BUSY = frozenset({"server_error", "rate_limit"})
# A rate-limit reading that still lets the account go on, on extra usage.
CLAUDE_OVERAGE_ALLOWED = frozenset({"allowed", "allowed_warning"})

CODEX_UNAVAILABLE = frozenset(
    {"server_overloaded", "internal_server_error", "rate_limit_exceeded", "flex_unavailable"}
)
# Codex codes that carry the HTTP status of a request that did not go through.
CODEX_CONNECTION = frozenset(
    {
        "http_connection_failed",
        "response_stream_connection_failed",
        "response_stream_disconnected",
        "response_too_many_failed_attempts",
    }
)


def _status(value: Any) -> int | None:
    return value if type(value) is int and 100 <= value <= 599 else None


def _passing(status: int | None) -> bool:
    """An HTTP status a later try can get past: a 403 is also a firewall's page, which no
    sign-in changes, so it is never a sign-in failure on its own."""
    return status is not None and (status in (403, 408, 429) or status >= 500)


def failure(kind: str, code: Any = None, status: Any = None, resets_at: Any = None) -> dict:
    found: dict[str, Any] = {"class": kind, "code": code if isinstance(code, str) else None}
    found["status"] = _status(status)
    found["resets_at"] = resets_at if isinstance(resets_at, str) and resets_at else None
    return found


def failure_of(value: Any) -> dict[str, Any] | None:
    """A failure as a log or an adapter recorded it, or None when it is not one."""
    if not isinstance(value, dict) or value.get("class") not in CLASSES:
        return None
    return failure(value["class"], value.get("code"), value.get("status"), value.get("resets_at"))


def is_provider(value: Any) -> bool:
    found = failure_of(value)
    return found is not None and found["class"] in PROVIDER


def label(value: Any) -> str | None:
    found = failure_of(value)
    return LABELS[found["class"]] if found else None


def what_to_do(value: Any, harness: str) -> str:
    """One line on what a person can do about the failure."""
    found = failure_of(value)
    kind = found["class"] if found else None
    sign_in = SIGN_IN.get(harness, f"sign in to {harness} again")
    if kind in (SIGNED_OUT, NO_LOGIN):
        return f"Sign in again ({sign_in}), then retry."
    if kind == REFUSED:
        return "This sign-in is not allowed here: sign in with an account that is, then retry."
    if kind == NO_CREDITS:
        return "Add credits to the account, then retry."
    if kind == LIMIT:
        return "The plan's allowance is used up: retry once it resets."
    if kind == UNAVAILABLE:
        return "The provider did not answer: retry in a few minutes."
    if kind == NO_MODEL:
        return "Start the run again with a model the provider serves."
    if kind == CONTEXT_FULL:
        return "The conversation is too long for the model: start a new run."
    return "Look at what the run said."


def claude_failure(result: dict[str, Any], signal: dict[str, Any]) -> dict[str, Any] | None:
    """What a Claude Code `result` and the run's own typed signals say stopped it.

    `signal` holds what the run said before its result: `error`, the typed error of the
    main agent's last assistant message (a subagent's may have been recovered from), and
    the last rate-limit reading's `limit_status`, `resets_at` and `overage`.
    """
    subtype = result.get("subtype")
    failed = result.get("is_error") is True or (isinstance(subtype, str) and subtype != "success")
    if not failed:
        return None
    if isinstance(subtype, str) and subtype not in CLAUDE_API_STOPS:
        return None  # its own bound stopped the loop, whatever it met on the way
    error = signal.get("error") if isinstance(signal.get("error"), str) else None
    status = _status(result.get("api_error_status"))
    reason = result.get("terminal_reason")
    if reason == "prompt_too_long":
        return failure(CONTEXT_FULL, reason, status)
    if error is None and status is None:
        return None  # no API error behind it: the run's own failure, or an interrupt's cut
    if status == 401:
        return failure(SIGNED_OUT, error, status)
    if error == CLAUDE_NO_LOGIN and status is None:
        return failure(NO_LOGIN, error)
    if error is not None and error.endswith(CLAUDE_REFUSED_ENDING):
        return failure(REFUSED, error, status)
    if error == CLAUDE_NO_CREDITS:
        return failure(NO_CREDITS, error, status)
    rejected = (
        signal.get("limit_status") == "rejected"
        and signal.get("overage") not in CLAUDE_OVERAGE_ALLOWED
    )
    if rejected and error in (None, "rate_limit"):
        return failure(LIMIT, error or "rejected", status, signal.get("resets_at"))
    if _passing(status) or error in CLAUDE_BUSY:
        return failure(UNAVAILABLE, error, status)
    return None


def codex_failure(info: Any, windows: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """What Codex's own `codex_error_info` says stopped a turn.

    It is a code (`"usage_limit_exceeded"`) or a code with details
    (`{"http_connection_failed": {"http_status_code": 401}}`). `windows` is the session
    log's last plan reading: a used-up allowance resets when its full windows have.
    """
    if isinstance(info, str):
        code, details = info, {}
    elif isinstance(info, dict) and len(info) == 1:
        code, details = next(iter(info.items()))
        details = details if isinstance(details, dict) else {}
    else:
        return None
    if not isinstance(code, str):
        return None
    status = _status(details.get("http_status_code"))
    if code == "usage_limit_exceeded":
        return failure(LIMIT, code, status, _spent_until(windows or []))
    if code == "context_window_exceeded":
        return failure(CONTEXT_FULL, code, status)
    if code == "model_not_found":
        return failure(NO_MODEL, code, status)
    if code == "unauthorized" or status == 401:
        return failure(SIGNED_OUT, code, status)
    if code in CODEX_UNAVAILABLE:
        return failure(UNAVAILABLE, code, status)
    if code in CODEX_CONNECTION and (status is None or _passing(status)):
        return failure(UNAVAILABLE, code, status)
    return None


def _spent_until(windows: list[dict[str, Any]]) -> str | None:
    """When every used-up window has reset, or None when no window reads as used up."""
    full = [
        str(window["resets_at"])
        for window in windows
        if isinstance(window, dict)
        and isinstance(window.get("used"), int | float)
        and window["used"] >= 1.0
        and window.get("resets_at")
    ]
    return max(full) if full else None
