from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from elamness import system
from elamness.agents.base import check_allow_rule, check_harness_session, check_model, compact
from elamness.agents.env import ALLOWED_VARS, child_env
from elamness.config import load_or_create_token, write_private
from elamness.daemon.app import Guard
from elamness.errors import ElamError


def test_only_listed_variables_reach_an_agent() -> None:
    source = {
        "HOME": "/home/someone",
        "PATH": "/usr/bin",
        "LANG": "en_US.UTF-8",
        "ANTHROPIC_API_KEY": "secret",
        "OPENAI_API_KEY": "secret",
        "GITHUB_TOKEN": "secret",
        "AWS_SECRET_ACCESS_KEY": "secret",
        "SSH_AUTH_SOCK": "/tmp/agent.sock",
        "ELAMNESS_HOME": "/somewhere",
    }
    env = child_env(source=source, windows=False)
    assert env == {
        "HOME": "/home/someone",
        "PATH": "/usr/bin",
        "LANG": "en_US.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
    }
    assert set(env) - {"TERM", "NO_COLOR"} <= set(ALLOWED_VARS)


def test_an_adapter_can_add_its_own_variables() -> None:
    env = child_env({"CODEX_HOME": "/elsewhere"}, source={"PATH": "/usr/bin"})
    assert env["CODEX_HOME"] == "/elsewhere"


@pytest.mark.parametrize("model", ["claude-opus-4-6", "gpt-5.2-codex", "openai/o3", "sonnet[1m]"])
def test_ordinary_model_names_pass(model: str) -> None:
    assert check_model(model) == model


@pytest.mark.parametrize(
    "model", ["--dangerously-skip-permissions", "-m", "", "a b", "x\ny", "m" * 200]
)
def test_model_names_that_could_be_flags_are_refused(model: str) -> None:
    with pytest.raises(ElamError, match="not a valid model"):
        check_model(model)


@pytest.mark.parametrize("rule", ["Bash", "Bash(git status)", "Edit(src/**)", "mcp__files__read"])
def test_ordinary_allow_rules_pass(rule: str) -> None:
    assert check_allow_rule(rule) == rule


@pytest.mark.parametrize("rule", ["--add-dir=/", "-p", "", "Bash(ls)\n--flag", "(x)"])
def test_allow_rules_that_could_be_flags_are_refused(rule: str) -> None:
    with pytest.raises(ElamError, match="not a valid allow rule"):
        check_allow_rule(rule)


def test_session_ids_from_an_agent_are_checked_before_reuse() -> None:
    assert check_harness_session("0d5f2c1e-8a44-4b0e-9f65-1c2d3e4f5a6b") is not None
    assert check_harness_session(None) is None
    with pytest.raises(ElamError):
        check_harness_session("--resume-everything")


def test_large_payloads_are_cut_down_and_small_ones_kept() -> None:
    assert compact({"command": "ls"}) == {"command": "ls"}
    cut = compact({"content": "x" * 10_000})
    assert cut["truncated"] is True
    assert len(cut["preview"]) == 4_000


def test_network_settings_reach_an_agent_but_the_ssh_agent_does_not() -> None:
    source = {
        "HTTPS_PROXY": "http://proxy.example:3128",
        "no_proxy": "localhost",
        "NODE_EXTRA_CA_CERTS": "/etc/ssl/corp.pem",
        "SSH_AUTH_SOCK": "/tmp/agent.sock",
    }
    env = child_env(source=source, windows=False)
    assert env["HTTPS_PROXY"] == "http://proxy.example:3128"
    assert env["no_proxy"] == "localhost"
    assert env["NODE_EXTRA_CA_CERTS"] == "/etc/ssl/corp.pem"
    assert "SSH_AUTH_SOCK" not in env


def test_a_private_file_appears_whole_or_not_at_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another program may look for the token or the daemon's port at any moment."""
    path, replace = tmp_path / "daemon.json", os.replace
    seen: list[tuple[bool, str]] = []

    def watched(fresh: Path, to: Path) -> None:
        seen.append((path.exists(), fresh.read_text()))
        replace(fresh, to)

    monkeypatch.setattr(os, "replace", watched)
    write_private(path, "{}")
    assert seen == [(False, "{}\n")]
    assert path.read_text() == "{}\n"
    assert system.WINDOWS or path.stat().st_mode & 0o777 == 0o600


def test_the_token_is_made_once_and_kept(tmp_path: Path) -> None:
    path = tmp_path / "token"
    token = load_or_create_token(path)
    assert len(token) >= 32
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 or system.WINDOWS
    assert load_or_create_token(path) == token
    assert not (tmp_path / "token.new").exists()


@pytest.mark.parametrize("damaged", ["", "\n", "short"])
def test_an_empty_or_cut_short_token_file_is_replaced(tmp_path: Path, damaged: str) -> None:
    path = tmp_path / "token"
    path.write_text(damaged)
    path.chmod(0o644)
    token = load_or_create_token(path)
    assert len(token) >= 32 and token != damaged.strip()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 or system.WINDOWS
    assert path.read_text().strip() == token


def test_the_api_cannot_be_guarded_by_an_empty_token() -> None:
    with pytest.raises(ValueError, match="token"):
        Guard(lambda scope, receive, send: None, token="")
