"""What a first run needs, and the one download: Git for Windows, checked before it is run."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path

import pytest
from conftest import Running

from elamness import setup, system
from elamness.errors import ElamError

BODY = b"an installer"
WANTED = setup.Download("Git.exe", len(BODY), hashlib.sha256(BODY).hexdigest())


def _answer(monkeypatch: pytest.MonkeyPatch, body: bytes) -> list[str]:
    asked: list[str] = []

    def urlopen(url: str, timeout: float) -> io.BytesIO:
        asked.append(url)
        return io.BytesIO(body)

    monkeypatch.setattr(setup.urllib.request, "urlopen", urlopen)
    return asked


def test_the_download_is_kept_only_when_it_is_the_one_known(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "Git.exe"
    asked = _answer(monkeypatch, BODY)
    setup.fetch(WANTED, target)
    assert target.read_bytes() == BODY and asked == [WANTED.url]
    target.unlink()
    for other in (b"an Installer", BODY + b"!", BODY[:-1], b""):
        _answer(monkeypatch, other)
        with pytest.raises(ElamError, match="was not run"):
            setup.fetch(WANTED, target)
        assert not target.exists()


def test_no_network_is_said_plainly(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def urlopen(url: str, timeout: float) -> None:
        raise OSError("no route")

    monkeypatch.setattr(setup.urllib.request, "urlopen", urlopen)
    with pytest.raises(ElamError, match="could not be downloaded: no route"):
        setup.fetch(WANTED, tmp_path / "x")


def _on_windows(monkeypatch: pytest.MonkeyPatch, versions: list[str | None]) -> list[list[str]]:
    monkeypatch.setattr(setup.system, "WINDOWS", True)
    monkeypatch.setattr(setup.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(setup.gitinfo, "version", lambda: versions.pop(0))
    monkeypatch.setitem(setup.GIT_INSTALLERS, "AMD64", WANTED)
    ran: list[list[str]] = []
    monkeypatch.setattr(setup, "_run", ran.append)
    return ran


def test_git_is_installed_without_questions_and_looked_for_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran = _on_windows(monkeypatch, [None, "2.56.1"])
    _answer(monkeypatch, BODY)
    setup.install_git()
    [argv] = ran
    assert argv[0].endswith("Git.exe") and argv[1:] == list(setup.GIT_OPTIONS)
    assert "/SILENT" in argv and "/SUPPRESSMSGBOXES" in argv
    assert not Path(argv[0]).exists(), "the download is not left behind"


def test_nothing_is_fetched_when_git_is_there(monkeypatch: pytest.MonkeyPatch) -> None:
    ran = _on_windows(monkeypatch, ["2.40.0"])
    asked = _answer(monkeypatch, BODY)
    setup.install_git()
    assert ran == [] and asked == []


def test_an_install_that_left_no_git_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _on_windows(monkeypatch, [None, None])
    _answer(monkeypatch, BODY)
    with pytest.raises(ElamError, match="no git was found"):
        setup.install_git()
    assert not setup._installing.locked()


def test_the_pinned_installers_are_whole() -> None:
    for one in setup.GIT_INSTALLERS.values():
        assert len(one.sha256) == 64 and one.size > 50_000_000
        assert one.name.split("-")[1].rsplit(".", 1)[0] in setup.GIT_TAG


def test_the_api_says_what_is_there(daemon: Running) -> None:
    found = daemon.client.request("GET", "/v1/setup")
    assert found["git"]["version"] and not found["git"]["can_install"]
    assert "mock" in [one["name"] for one in found["harnesses"]]
    assert found["sessions"] == 0 and {"usable", "hint", "reaches_here"} <= set(found["sandbox"])


@pytest.mark.skipif(system.WINDOWS, reason="Git can be installed there")
def test_git_is_not_installed_on_other_systems(daemon: Running) -> None:
    with pytest.raises(Exception, match="on Windows only"):
        daemon.client.request("POST", "/v1/setup/git", body={})
