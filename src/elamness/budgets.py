"""A budget for a folder: how much its runs may spend, in US dollars, from when it is set.

The daemon keeps it (state.BudgetView): it refuses to start a run in a folder whose
budget is used up, and stops a run whose model call used it up. What it counts is
Elamness's own estimate of each call at list prices, for runs not on a sign-in. These
are the words and the limits both the daemon and `elam` use.
"""

from __future__ import annotations

import math
from typing import Any

from .errors import ElamError

# The most a budget may be: a typo of a few zeros should be refused, not kept.
MAX_USD = 100_000.0

COUNTS = (
    "it counts Elamness's own estimate of each model call at list prices, for runs not on "
    "a sign-in; a call with no estimate is counted apart"
)


def check_usd(value: Any) -> float:
    """A budget's amount, or an error that says what an amount must be."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ElamError("a budget is a number of US dollars, for example 5 or 2.50")
    amount = float(value)
    if not math.isfinite(amount) or amount <= 0:
        raise ElamError("a budget must be more than $0")
    if amount > MAX_USD:
        raise ElamError(f"a budget is at most {usd_words(MAX_USD)}")
    return round(amount, 6)


def usd_words(value: float) -> str:
    """Dollars as a budget is read: cents, or four places below a dollar."""
    if value == 0 or abs(value) >= 1:
        return f"${value:,.2f}"
    return f"${value:.4f}"


def spent_words(budget: dict[str, Any]) -> str:
    """'$1.20 of $5.00 spent ($3.80 left)', with the calls it could not count."""
    spent, usd = float(budget.get("spent_usd") or 0), float(budget.get("usd") or 0)
    left = max(usd - spent, 0.0)
    words = f"{usd_words(spent)} of {usd_words(usd)} spent"
    words += " (used up)" if spent >= usd else f" ({usd_words(left)} left)"
    unpriced = int(budget.get("unpriced") or 0)
    if unpriced:
        calls = "call" if unpriced == 1 else "calls"
        words += f"; {unpriced} {calls} with no estimate not counted"
    return words


def used_up_words(budget: dict[str, Any]) -> str:
    """Why a run cannot start or was stopped, and what the person can do about it."""
    folder = budget.get("folder") or "this folder"
    return (
        f"the budget for {folder} is used up: {spent_words(budget)} since it was set; "
        f"raise it with: elam budget set USD -C {folder}, or remove it with: "
        f"elam budget rm -C {folder}"
    )
