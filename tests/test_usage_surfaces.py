"""Where a person sees how a session is connected, its model calls and their cost.

`elam show`, `elam calls`, `elam run` and the calls route, against the mock agent. The
mock stands in for both a sign-in and an API key: only a subscription sign-in could be
recorded from the real Claude Code, so every stream here is written by hand.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from test_cli import Elam
from test_terminal_text import BAD, SHOWN

from elamness import pricing, render

DATE = pricing.PRICES_AS_OF
# The capture's two calls, as the mock reports them, and what the agent said they cost.
CALLS = [
    {
        "model": "claude-haiku-5-5",
        "input_tokens": 2,
        "output_tokens": 115,
        "cache_read_input_tokens": 1670,
        "cache_creation_input_tokens": 3119,
        "cache_creation_5m_input_tokens": 0,
        "cache_creation_1h_input_tokens": 3119,
        "speed": "standard",
    },
    {
        "model": "claude-haiku-5-5",
        "input_tokens": 2,
        "output_tokens": 5,
        "cache_read_input_tokens": 4789,
        "cache_creation_input_tokens": 180,
        "cache_creation_5m_input_tokens": 0,
        "cache_creation_1h_input_tokens": 180,
        "speed": "standard",
    },
]
REPORTED = 0.00078479


def prompt(key_source: str, calls: list[dict[str, Any]], cost: float, **finish: Any) -> str:
    lines = [f"!keysource {key_source}"]
    lines += [f"!usage {json.dumps(found)}" for found in calls]
    lines.append(f"!finish {json.dumps({'cost_usd': cost, **finish})}")
    lines.append("read it")
    return "\n".join(lines)


@pytest.fixture
def elam(daemon: Running, capsys: pytest.CaptureFixture[str]) -> Elam:
    return Elam(daemon, capsys)


def latest(elam: Elam) -> str:
    return str(elam.json("ls")[0]["id"])


def call(daemon: Running, method: str, path: str) -> Any:
    return daemon.client.request(method, path)


def run(elam: Elam, repo: Path, text: str) -> tuple[str, str]:
    out = elam("run", "mock", "-C", str(repo), text)
    return out, latest(elam)


# ------------------------------------------------------------- what is shown


def test_a_session_on_a_sign_in(elam: Elam, repo: Path) -> None:
    out, session_id = run(elam, repo, prompt("none", CALLS, REPORTED, provider="firstParty"))
    assert "connected mock, on your own sign-in (no API key)" in out
    assert "call 1" not in out, "on a sign-in no line per call"

    shown = elam("show", session_id)
    assert "connected:       mock, on your own sign-in (no API key)" in shown
    assert "calls:           2 model calls, 9762 tokens in (6459 read from cache, " in shown
    assert f"estimated at Anthropic's list prices of {DATE}" in shown
    assert "reported by the agent for this run: $0.000785" in shown
    assert "on a sign-in nothing is charged per call" in shown

    listed = elam("calls", session_id)
    assert f"ESTIMATE AT {DATE} PRICES" in listed
    assert "$0.000698" in listed and "$0.000087" in listed
    assert "reported: $0.000785 at API prices, as reported by the agent" in listed
    assert elam.json("calls", session_id)["totals"]["calls"] == 2


def test_a_session_on_an_api_key_with_calls_not_final(elam: Elam, repo: Path) -> None:
    calls = [CALLS[0], {**CALLS[1], "final": False}]
    out, session_id = run(elam, repo, prompt("ANTHROPIC_API_KEY", calls, REPORTED))
    assert "connected mock, on an API key (ANTHROPIC_API_KEY)" in out
    assert "call 1  claude-haiku-5-5  4791 tokens in (1670 read from cache, 3119 " in out
    assert f"$0.000698 estimated at the list prices of {DATE}" in out
    assert "call 2  claude-haiku-5-5" in out and "(not final), no estimate" in out

    shown = elam("show", session_id)
    assert "estimate:        no estimate: 1 of 2 calls never reported a final count" in shown
    assert "reported by the agent for" not in shown, "no comparison while a call is missing"
    assert "nothing is charged" not in shown
    listed = elam("calls", session_id)
    assert "5 (not final)" in listed
    assert "estimate: no estimate: 1 of 2 calls never reported a final count" in listed


def test_billing_not_reported_and_another_provider(elam: Elam, repo: Path) -> None:
    out, session_id = run(elam, repo, prompt("", CALLS, REPORTED, provider="bedrock"))
    assert "connected mock, billing not reported" in out
    shown = elam("show", session_id)
    assert "connected:       mock, billing not reported" in shown
    assert "an estimate uses Anthropic's own list prices, and bedrock served these calls" in shown
    assert "subscription" not in shown and "sign-in" not in shown


def test_a_continued_session_of_an_agent_that_reports_each_run_is_shown_as_a_first_run(
    elam: Elam, repo: Path, daemon: Running
) -> None:
    _, first = run(elam, repo, prompt("none", CALLS, REPORTED))
    # The mock reports each run's own cost; tests/test_run_cost.py covers one that does not.
    again = prompt("none", CALLS[1:], 0.00008659)
    elam("continue", first, again)
    second = latest(elam)
    assert second != first

    shown = elam("show", second)
    assert "conversation so far" not in shown
    assert f"$0.000087 estimated at Anthropic's list prices of {DATE}" in shown
    assert "reported by the agent for this run: $0.000087" in shown
    found = call(daemon, "GET", f"/v1/sessions/{second}/calls")
    assert found["reported_covers"] == "run"
    assert found["reported"]["cost_usd"] == 0.00008659, "cost_usd keeps its meaning"
    assert "reported by the agent for this run: $0.000785" in elam("show", first)


def test_the_calls_route(elam: Elam, repo: Path, daemon: Running) -> None:
    _, session_id = run(elam, repo, prompt("ANTHROPIC_API_KEY", CALLS, REPORTED))
    found = call(daemon, "GET", f"/v1/sessions/{session_id}/calls")
    assert [entry["call"] for entry in found["calls"]] == [1, 2]
    assert all(entry["cost_basis"] == "estimate" for entry in found["calls"])
    assert found["totals"]["cost_estimate_usd"] == pytest.approx(REPORTED, abs=1e-12)
    assert found["totals"]["tokens"] == {
        "input": 4,
        "output": 120,
        "cache_read": 6459,
        "cache_write": 3299,
    }
    assert found["reported"]["cost_usd"] == REPORTED
    assert (found["prices_as_of"], found["billing"]) == (DATE, "api_key")
    session = call(daemon, "GET", f"/v1/sessions/{session_id}")["session"]
    assert (session["calls"], session["billing_source"]) == (2, "ANTHROPIC_API_KEY")

    for path in ("/v1/sessions/ses_nope/calls", "/v1/sessions/ses_nope"):
        with pytest.raises(Exception) as missing:  # noqa: PT011 - the helper's own error
            call(daemon, "GET", path)
        assert "no such session" in str(missing.value)

    quiet = elam("calls", run(elam, repo, "hello")[1])
    assert "no model calls recorded for this session" in quiet
    assert "$" not in quiet.replace("reported: the agent reported no cost", "")


# -------------------------------------------- rule 6: every estimate is labelled


def _money_parts(text: str) -> list[str]:
    """Each part of each line that shows a dollar figure, split where figures are joined."""
    return [part for line in text.splitlines() for part in line.split(";") if "$" in part]


def test_every_figure_is_labelled_an_estimate_with_its_date_or_as_reported(
    elam: Elam, repo: Path
) -> None:
    seen: list[str] = []
    for key_source in ("none", "ANTHROPIC_API_KEY"):
        out, session_id = run(elam, repo, prompt(key_source, CALLS, REPORTED))
        listed = elam("calls", session_id)
        header, *rows = listed.splitlines()[1:4]
        assert f"ESTIMATE AT {DATE} PRICES" in header, "the column names the estimate's date"
        table_rows = set(rows)
        texts = [out, elam("show", session_id), listed]
        for text in texts:
            for part in _money_parts(text):
                if part in table_rows:
                    continue
                labelled = ("estimate" in part and DATE in part) or "reported" in part
                assert labelled, f"a dollar figure without its label: {part!r}"
                seen.append(part)
    assert any("estimate" in part for part in seen) and any("reported" in part for part in seen)


# --------------------------------------- rule 9: agent text through the output filter


def test_a_model_name_and_key_source_from_an_agent_reach_no_terminal_raw(
    elam: Elam, repo: Path
) -> None:
    calls = [{**CALLS[0], "model": BAD}]
    out, session_id = run(elam, repo, prompt(BAD, calls, REPORTED, provider=BAD))
    texts = {
        "run": out,
        "show": elam("show", session_id),
        "calls": elam("calls", session_id),
    }
    for name, text in texts.items():
        for raw, shown in SHOWN.items():
            assert raw not in text, f"elam {name} printed {raw!r}"
            assert shown in text, f"elam {name} does not show {raw!r} as {shown}"


def test_a_codex_runs_estimate_names_openais_list_prices() -> None:
    session = {"harness": "codex", "calls": 2, "calls_unpriced": 0, "prices_as_of": DATE}
    shown = render.estimate_line({**session, "cost_estimate_usd": 0.5})
    assert shown == f"$0.5000 estimated at OpenAI's list prices of {DATE}"
    unpriced = render.estimate_line({**session, "calls_unpriced": 1, "cost_estimate_usd": None})
    assert unpriced == f"no estimate: 1 of 2 calls has no price at OpenAI's list prices of {DATE}"
