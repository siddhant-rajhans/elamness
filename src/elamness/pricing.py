"""What one model call would cost at its maker's list prices.

Elamness works this out itself so a person can see what each call of a session used,
even when the agent reports only a total, or nothing. It is always an estimate: the
prices are fixed tables with a date, Anthropic's for Claude and OpenAI's for the models
Codex runs, and any call a table cannot price exactly (another model, fast mode or a
service tier other than the standard one, a long prompt at a price that is not here, a
count that is not final) gets no estimate at all rather than a wrong one. Nothing here
fails or warns a run.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

# The day both tables below were last checked against the published list prices.
PRICES_AS_OF = "2026-12-23"

# US dollars per million tokens: (input, output, cache read).
_TABLE: dict[tuple[str, ...], tuple[float, float, float]] = {
    ("claude-fable-5-2", "claude-mythos-5-2"): (8, 40, 0.20),
    ("claude-fable-5-1", "claude-mythos-5-1"): (10, 50, 0.25),
    ("claude-fable-5", "claude-mythos-5"): (10, 50, 1.00),
    ("claude-opus-5-6", "claude-opus-5-5"): (4, 20, 0.20),
    (
        "claude-opus-5",
        "claude-opus-4-8",
        "claude-opus-4-7",
        "claude-opus-4-6",
        "claude-opus-4-5",
    ): (5, 25, 0.50),
    ("claude-sonnet-5-6", "claude-sonnet-5-5"): (2, 10, 0.10),
    ("claude-sonnet-5",): (2, 10, 0.20),
    ("claude-sonnet-4-6",): (3, 15, 0.30),
    ("claude-haiku-5-5",): (0.10, 0.50, 0.01),
    ("claude-haiku-4-5",): (1, 5, 0.10),
}
PRICES: dict[str, tuple[float, float, float]] = {
    model: prices for models, prices in _TABLE.items() for model in models
}

# OpenAI's Standard prices for the models Codex can run, US dollars per million tokens:
# (input, output, cached input, 30-minute cache write) for a request of up to
# OPENAI_LONG_PROMPT input tokens, then the same four for a longer one, or None where the
# model has one price at any length. A cached price of None: the model has no cached rate.
# A write of None: the model charges nothing extra to write, so a written token costs plain
# input. Codex sets no cache lifetime for `codex exec` (checked in its source, 0.171.0), so
# a write is always OpenAI's default 30-minute one.
_Rates = tuple[float, float, float | None, float | None]
_OPENAI_TABLE: dict[tuple[str, ...], tuple[_Rates, _Rates | None]] = {
    ("gpt-6.3-astra", "gpt-6.2-astra"): ((8, 40, 0.40, 10), (16, 60, 0.80, 20)),
    ("gpt-6-astra",): ((10, 50, 1.00, 12.50), (20, 75, 2.00, 25)),
    ("gpt-6.2-sol", "gpt-6.1-sol"): ((2, 10, 0.10, 2.50), (4, 15, 0.20, 5)),
    ("gpt-6-sol",): ((2, 10, 0.20, 2.50), (4, 15, 0.40, 5)),
    ("gpt-6.1-terra",): ((1, 5, 0.05, 1.25), (2, 7.50, 0.10, 2.50)),
    ("gpt-6-luna",): ((0.10, 0.50, 0.01, 0.125), (0.20, 0.75, 0.02, 0.25)),
    ("gpt-5.6-sol",): ((5, 30, 0.50, 6.25), (10, 45, 1.00, 12.50)),
    ("gpt-5.6-terra",): ((2, 12, 0.20, 2.50), (4, 18, 0.40, 5)),
    ("gpt-5.6-luna",): ((0.20, 1.20, 0.02, 0.25), (0.40, 1.80, 0.04, 0.50)),
    ("gpt-5.5",): ((5, 30, 0.50, None), (10, 45, 1.00, None)),
    ("gpt-5.5-pro", "gpt-5.4-pro"): ((30, 180, None, None), (60, 270, None, None)),
    ("gpt-5.4",): ((2.50, 15, 0.25, None), (5, 22.50, 0.50, None)),
    ("gpt-5.4-mini",): ((0.75, 4.50, 0.075, None), None),
    ("gpt-5.4-nano",): ((0.20, 1.25, 0.02, None), None),
    ("gpt-5.2",): ((1.75, 14, 0.175, None), None),
    ("gpt-5.2-pro",): ((21, 168, None, None), None),
    ("gpt-5.1",): ((1.25, 10, 0.125, None), None),
    ("gpt-4.1",): ((2, 8, 0.50, None), None),
    ("gpt-4.1-mini",): ((0.40, 1.60, 0.10, None), None),
    ("gpt-4o",): ((2.50, 10, 1.25, None), None),
    ("gpt-4o-mini",): ((0.15, 0.60, 0.075, None), None),
}
OPENAI_PRICES: dict[str, tuple[_Rates, _Rates | None]] = {
    model: prices for models, prices in _OPENAI_TABLE.items() for model in models
}
# Above this many input tokens (cached and written ones too) a request is priced at its
# model's long rates, all of its tokens.
OPENAI_LONG_PROMPT = 272_000

# The service tiers the tables price; any other (priority, batch, flex, fast) has its own.
STANDARD_TIERS = ("standard", "default")

# A cache write costs the input price times this, by how long the entry lives.
CACHE_WRITE_5M = 1.25
CACHE_WRITE_1H = 2.0

# Above this many prompt tokens claude-haiku-5-5 has a higher price, which is not here.
HAIKU_5_5_PROMPT_LIMIT = 100_000

_SUFFIX = re.compile(r"\[[^\]]*\]$")
_DATE = re.compile(r"-(\d{8}|\d{4}-\d{2}-\d{2})$")


def model_key(model: Any) -> str | None:
    """A table's name for a model id: a trailing `[1m]` and a date are dropped."""
    if not isinstance(model, str):
        return None
    key = _DATE.sub("", _SUFFIX.sub("", model.strip()))
    return key if key in PRICES or key in OPENAI_PRICES else None


def _count(value: Any) -> int | None:
    """A token count, or None when it is not a whole number of zero or more."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _split(usage: Mapping[str, Any]) -> tuple[Any, Any]:
    """The five-minute and one-hour cache write counts, flat or in the API's own shape."""
    five = usage.get("cache_creation_5m_input_tokens")
    hour = usage.get("cache_creation_1h_input_tokens")
    nested = usage.get("cache_creation")
    if isinstance(nested, Mapping):
        five = nested.get("ephemeral_5m_input_tokens") if five is None else five
        hour = nested.get("ephemeral_1h_input_tokens") if hour is None else hour
    return five, hour


def estimate(model: Any, usage: Mapping[str, Any]) -> float | None:
    """The dollar cost of one call at list prices, or None when it cannot be known.

    `usage` holds the call's counts with the API's names (as a usage item has them) and
    `final`, which must be true: a count that may still grow is never priced.
    """
    if usage.get("final") is not True:
        return None
    key = model_key(model)
    if key is None:
        return None
    speed = usage.get("speed")
    if speed is not None and speed != "standard":
        return None  # fast mode has prices of its own
    tier = usage.get("service_tier")
    if tier is not None and tier not in STANDARD_TIERS:
        return None
    if key in OPENAI_PRICES:
        return _openai(key, usage)
    input_tokens = _count(usage.get("input_tokens"))
    output_tokens = _count(usage.get("output_tokens"))
    if input_tokens is None or output_tokens is None:
        return None
    read = usage.get("cache_read_input_tokens")
    written = usage.get("cache_creation_input_tokens")
    cache_read = 0 if read is None else _count(read)
    cache_write = 0 if written is None else _count(written)
    if cache_read is None or cache_write is None:
        return None
    five, hour = _split(usage)
    if cache_write:
        five_count, hour_count = _count(five), _count(hour)
        if five_count is None or hour_count is None or five_count + hour_count != cache_write:
            return None  # without the split the write's price is not known
    else:
        five_count = hour_count = 0
    prompt = input_tokens + cache_read + cache_write
    if key == "claude-haiku-5-5" and prompt > HAIKU_5_5_PROMPT_LIMIT:
        return None
    price_in, price_out, price_read = PRICES[key]
    dollars = (
        input_tokens * price_in
        + output_tokens * price_out
        + cache_read * price_read
        + five_count * price_in * CACHE_WRITE_5M
        + hour_count * price_in * CACHE_WRITE_1H
    ) / 1_000_000
    return round(dollars, 10)


def _openai(key: str, usage: Mapping[str, Any]) -> float | None:
    """One OpenAI call, from counts with the names a usage item has.

    `input_tokens` is the input billed at the plain rate: Codex's own input count, which
    includes cached and written tokens, less those two.
    """
    plain = _count(usage.get("input_tokens"))
    output_tokens = _count(usage.get("output_tokens"))
    read = usage.get("cache_read_input_tokens")
    written = usage.get("cache_creation_input_tokens")
    cache_read = 0 if read is None else _count(read)
    cache_write = 0 if written is None else _count(written)
    if plain is None or output_tokens is None or cache_read is None or cache_write is None:
        return None
    short, long = OPENAI_PRICES[key]
    rates = (
        long
        if long is not None and plain + cache_read + cache_write > OPENAI_LONG_PROMPT
        else short
    )
    price_in, price_out, price_read, price_write = rates
    if cache_read and price_read is None:
        return None
    dollars = (
        plain * price_in
        + output_tokens * price_out
        + cache_read * (price_read or 0)
        + cache_write * (price_in if price_write is None else price_write)
    ) / 1_000_000
    return round(dollars, 10)


def total(estimates: list[float | None]) -> float | None:
    """The sum of a session's call estimates; None with no call, or when one is missing."""
    if not estimates or any(value is None for value in estimates):
        return None
    return round(sum(value for value in estimates if value is not None), 10)
