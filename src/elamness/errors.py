"""Errors whose message is safe to show to the person using Elamness."""

from __future__ import annotations


class ElamError(Exception):
    """A request that cannot be carried out."""

    status = 400
    code = "bad_request"


def what_failed(exc: Exception) -> str:
    """An error in words for the person: one made for them as it is, any other named."""
    return (
        str(exc) if isinstance(exc, ElamError) else f"internal error: {type(exc).__name__}: {exc}"
    )


class NotFound(ElamError):
    status = 404
    code = "not_found"


class Conflict(ElamError):
    status = 409
    code = "conflict"


class TooLarge(ElamError):
    status = 413
    code = "too_large"


class LogNotWritten(ElamError):
    """An event could not be added to the log, so what it says has not happened."""

    status = 507
    code = "log_not_written"


class AlreadyRunning(ElamError):
    status = 409
    code = "already_running"
