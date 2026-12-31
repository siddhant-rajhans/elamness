"""The web screen: how its files are served, what they may contain, and `elam open`.

The page itself has not been run in a browser here. These tests guard what can be
checked without one: the guard and headers on a real daemon, tripwires over the
files' text, and the page's pure logic under node.
"""

from __future__ import annotations

import http.client
import json
import re
import shutil
import subprocess
import webbrowser
from importlib import resources
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from conftest import Running
from helpers import call

from elamness import cli
from elamness.agents.env import GRANTS
from elamness.daemon.app import STATIC_FILES, STATIC_HEADERS, create_app

WEB = Path(__file__).parent.parent / "src" / "elamness" / "web"
NODE_TESTS = Path(__file__).parent / "web"
# What the desktop app shows until its daemon answers.
START_PAGE = Path(__file__).parent.parent / "desktop" / "ui" / "start.js"

EXPECTED_HEADERS = {
    "content-security-policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store",
}
EXPECTED_TYPES = {
    "/": "text/html; charset=utf-8",
    "/app.css": "text/css; charset=utf-8",
    "/app.js": "text/javascript; charset=utf-8",
    "/dom.js": "text/javascript; charset=utf-8",
    "/logic.js": "text/javascript; charset=utf-8",
    "/mark.png": "image/png",
}


def _web_files() -> list[Path]:
    files = sorted(path for path in WEB.iterdir() if path.is_file())
    assert len(files) >= 4, "the web folder was not found"
    return files


def _web_sources() -> list[Path]:
    """The served files that carry text. The logo is a PNG."""
    return [path for path in _web_files() if path.name != "mark.png"]


def _fetch(
    port: int, method: str, path: str, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    """One raw request, with its response headers."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        body = response.read()
        found = {key.lower(): value for key, value in response.getheaders()}
        return response.status, found, body
    finally:
        connection.close()


def _auth(running: Running, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {running.core.token}", **extra}


# ------------------------------------------------- rule 1: /v1 keeps its checks


def test_every_v1_route_still_needs_the_token_a_loopback_host_and_a_same_site_origin(
    daemon: Running,
) -> None:
    routes = [route for route in create_app(daemon.core).routes if hasattr(route, "methods")]
    api = [route for route in routes if route.path.startswith("/v1/")]
    assert len(api) >= 20, "the API routes were not found"
    for route in api:
        path = re.sub(r"\{[^}]+\}", "nope", route.path)
        for method in sorted(route.methods):
            status, _ = call(daemon.port, method, path)
            assert status == 401, (method, path)
            status, body = call(
                daemon.port, method, path, headers=_auth(daemon, Host="evil.example")
            )
            assert status == 403, (method, path)
            if method != "HEAD":
                assert body["error"]["code"] == "forbidden_host", (method, path)
            headers = _auth(daemon, Origin="https://evil.example")
            status, body = call(daemon.port, method, path, headers=headers)
            assert status == 403, (method, path)
            if method != "HEAD":
                assert body["error"]["code"] == "forbidden_origin", (method, path)
    assert daemon.core.store.last_seq() == 0, "a refused request must change nothing"


def test_only_the_fixed_web_files_are_outside_v1(daemon: Running) -> None:
    routes = [route for route in create_app(daemon.core).routes if hasattr(route, "methods")]
    outside = {route.path for route in routes if not route.path.startswith("/v1/")}
    assert outside == set(STATIC_FILES)
    for route in routes:
        if route.path in STATIC_FILES:
            assert route.methods <= {"GET", "HEAD"}, route.path


def test_the_web_files_are_served_without_the_token(daemon: Running) -> None:
    for path in STATIC_FILES:
        status, _, body = _fetch(daemon.port, "GET", path)
        assert status == 200, path
        assert body, path
    # The page's own module requests carry its origin, which is a loopback one.
    origin = f"http://127.0.0.1:{daemon.port}"
    status, _, _ = _fetch(daemon.port, "GET", "/app.js", {"Origin": origin})
    assert status == 200


# ------------------------------------------- rule 2: the host check guards them


@pytest.mark.parametrize("host", ["evil.example", "evil.example:80", "127.0.0.1.evil.example"])
def test_the_web_files_need_a_loopback_host(daemon: Running, host: str) -> None:
    for path in STATIC_FILES:
        status, _, body = _fetch(daemon.port, "GET", path, {"Host": host})
        assert status == 403, path
        assert json.loads(body)["error"]["code"] == "forbidden_host"


def test_the_web_files_refuse_another_origin_and_accept_loopback_names(daemon: Running) -> None:
    status, _, _ = _fetch(daemon.port, "GET", "/", {"Origin": "https://evil.example"})
    assert status == 403
    for host in ("localhost", f"localhost:{daemon.port}", "[::1]:1", "127.0.0.1"):
        status, _, _ = _fetch(daemon.port, "GET", "/", {"Host": host})
        assert status == 200, host


# ------------------------------------------ rule 3: only the fixed files, only GET

ESCAPES = [
    "/..%2f",
    "/..%2fpyproject.toml",
    "/..%2f..%2fpyproject.toml",
    "/%2e%2e/cli.py",
    "/app.js/../../x",
    "/app.js/../cli.py",
    "/app.js/",
    "//app.js",
    "/APP.JS",
    "/app.js%00",
    "/index.html",
    "/web/app.js",
    "/web/",
    "/cli.py",
    "/__init__.py",
    "/daemon/app.py",
    "/token",
    "/package.json",
    "/favicon.ico",
]


@pytest.mark.parametrize("path", ESCAPES)
def test_no_other_path_is_served(daemon: Running, path: str) -> None:
    status, _, body = _fetch(daemon.port, "GET", path)
    assert status == 401, "without the token, anything but the fixed files is refused"
    status, headers, body = _fetch(daemon.port, "GET", path, _auth(daemon))
    if status == 307:
        # Starlette's trailing-slash redirect, as for /v1 routes: it points at a fixed file.
        assert urlsplit(headers["location"]).path in STATIC_FILES, path
    else:
        assert status == 404, path
    for name in ("import ", "<html", "[project]", "def "):
        assert name.encode() not in body, path


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
def test_the_web_files_answer_get_only(daemon: Running, method: str) -> None:
    for path in STATIC_FILES:
        status, _, body = _fetch(daemon.port, method, path)
        assert status in (401, 405), (method, path)
        status, _, body = _fetch(daemon.port, method, path, _auth(daemon))
        assert status == 405, (method, path)
        assert b"import " not in body and b"<html" not in body


def test_the_package_holds_exactly_the_files_that_are_served() -> None:
    folder = resources.files("elamness") / "web"
    served = {name for name, _type in STATIC_FILES.values()}
    for name in served:
        assert (folder / name).is_file(), name
    assert {path.name for path in _web_files()} == served


# ------------------------------------------------ rule 4: the headers on each one


def test_every_web_file_carries_the_security_headers(daemon: Running) -> None:
    assert {key.lower(): value for key, value in STATIC_HEADERS.items()} == EXPECTED_HEADERS
    for path, (name, _type) in STATIC_FILES.items():
        status, headers, body = _fetch(daemon.port, "GET", path)
        assert status == 200
        for key, value in EXPECTED_HEADERS.items():
            assert headers.get(key) == value, (path, key)
        assert headers["content-type"] == EXPECTED_TYPES[path], path
        assert body == (WEB / name).read_bytes()


# -------------------------------------------- rule 5: no HTML sink, nothing inline

SINKS = [
    r"innerHTML",
    r"outerHTML",
    r"insertAdjacentHTML",
    r"document\.write",
    r"\beval\b",
    r"new\s+Function",
    r"\bFunction\s*\(",
    r"srcdoc",
    r"javascript:",
    r"createContextualFragment",
    r"DOMParser",
    r"setHTMLUnsafe",
    r"parseHTMLUnsafe",
    r"setTimeout\(\s*[\"'`]",
    r"setInterval\(\s*[\"'`]",
    r"setAttribute\(\s*[\"'`](on|style|href|src)",
    r"\.on[a-z]+\s*=(?!=)",
    r"\.style\b",
    r"\.href\b",
    r"\.src\b",
    r"\bimport\s*\(",
]


@pytest.mark.parametrize("pattern", SINKS)
def test_no_web_file_has_an_html_sink(pattern: str) -> None:
    found = [path.name for path in _web_sources() if re.search(pattern, path.read_text())]
    assert found == [], f"{pattern!r} must not appear in the web files"


def test_the_page_has_no_inline_script_handler_or_style() -> None:
    html = (WEB / "index.html").read_text()
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.S | re.I)
    assert scripts, "the page must load its script from a file"
    for attributes, body in scripts:
        assert 'src="/' in attributes and body.strip() == ""
    assert html.lower().count("<script") == len(scripts)
    assert not re.search(r"\son[a-z]+\s*=", html, re.I), "no inline event handler"
    assert not re.search(r"\sstyle\s*=", html, re.I), "no inline style"
    assert "<style" not in html.lower()


def test_agent_text_only_reaches_the_page_as_text() -> None:
    builder = (WEB / "dom.js").read_text()
    assert "createTextNode" in builder
    page = (WEB / "app.js").read_text()
    assert "textContent" in page or "createTextNode" in page
    # The attribute names the page may set are a fixed list; none loads or runs anything.
    allowed = re.search(r"const ATTRIBUTES = new Set\(\[(.*?)\]\);", builder, re.S)
    assert allowed is not None
    names = set(re.findall(r'"([a-z-]+)"', allowed.group(1)))
    assert names and not names & {"href", "src", "style", "srcdoc", "action", "formaction"}
    assert not any(name.startswith("on") for name in names)


# ----------------------------------------------------- rule 6: where the token goes


def test_the_token_never_goes_in_a_url_and_comes_only_from_the_fragment() -> None:
    for path in _web_sources():
        text = path.read_text()
        for word in (
            "EventSource",
            "token=",
            "?token",
            "&token",
            "localStorage",
            "document.cookie",
        ):
            assert word not in text, f"{word!r} in {path.name}"
        for argument in re.findall(r"fetch\(([^,)]*)", text):
            assert "token" not in argument.lower(), f"a fetch URL names the token in {path.name}"
        if path.name != "app.js":
            assert "location.hash" not in text and "sessionStorage" not in text, path.name
    page = (WEB / "app.js").read_text()
    reader = re.search(r"function loadToken\(\) \{(.*?)\n\}", page, re.S)
    assert reader is not None
    # The fragment is read in one place, which also takes it out of the address bar.
    assert page.count("location.hash") == reader.group(1).count("location.hash") >= 1
    assert "history.replaceState" in reader.group(1)
    assert '"Bearer " + token' in page
    assert "getReader()" in page, "the event stream is read with fetch, so the header goes"
    # Every use of the token in code, with strings and comments taken out, is one of
    # these: it is set from the fragment, sessionStorage or the paste box, checked,
    # cleared, or put in the Authorization header. Nothing else may touch it.
    allowed = [
        r"let token = ;",
        r"token = value;",
        r"token = ;",
        r"token = token \|\| loadToken\(\);",
        r"if \(!token\).*",
        r".*Authorization:\s*\+ token, Accept:.*",
    ]
    strings = r"\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`"
    for number, line in enumerate(page.splitlines(), 1):
        code = re.sub(r"//.*$", "", re.sub(strings, "", line)).strip()
        if re.search(r"\btoken\b", code):
            assert any(re.fullmatch(p, code) for p in allowed), f"app.js:{number}: {line}"


# ----------------------------------------------------- rule 7: no outside origin


def test_no_web_file_names_an_outside_origin() -> None:
    for path in _web_sources():
        text = path.read_text()
        assert not re.search(r"https?://", text, re.I), path.name
        assert not re.search(r"""(src|href)\s*=\s*["']?//""", text, re.I), path.name
        assert "@import" not in text, path.name
        assert "createElementNS" not in text, path.name
        for target in re.findall(r"url\(\s*([^)]*)\)", text):
            assert target.strip("'\" ").startswith("data:"), path.name
    html = (WEB / "index.html").read_text()
    for target in re.findall(r"""(?:src|href)\s*=\s*"([^"]*)\"""", html):
        assert target.startswith("data:") or (target in EXPECTED_TYPES and target != "/"), target
    for path in WEB.glob("*.js"):
        for target in re.findall(r"""^import .* from "([^"]+)";""", path.read_text(), re.M):
            assert re.fullmatch(r"\./[a-z]+\.js", target), target
            assert "/" + target[2:] in STATIC_FILES, target


# ---------------------------------------------------------- rule 8: elam open


def test_elam_open_prints_a_loopback_url_with_the_token_only_in_the_fragment(
    daemon: Running, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["--home", str(daemon.home), "open", "--print"]) == 0
    url = capsys.readouterr().out.strip()
    parts = urlsplit(url)
    assert (parts.scheme, parts.hostname, parts.port) == ("http", "127.0.0.1", daemon.port)
    assert (parts.path, parts.query) == ("/", "")
    assert parts.fragment == f"token={daemon.core.token}"
    assert daemon.core.token not in url.partition("#")[0]


def test_elam_open_hands_the_url_to_the_browser_without_printing_the_token(
    daemon: Running, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: opened.append(url) or True)
    assert cli.main(["--home", str(daemon.home), "open"]) == 0
    out = capsys.readouterr()
    assert opened == [f"http://127.0.0.1:{daemon.port}/#token={daemon.core.token}"]
    assert daemon.core.token not in out.out + out.err

    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: False)
    assert cli.main(["--home", str(daemon.home), "open"]) == 1
    out = capsys.readouterr()
    assert "elam open --print" in out.err and daemon.core.token not in out.out + out.err


def test_elam_open_says_when_the_daemon_is_not_running(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(webbrowser, "open", lambda *a, **k: pytest.fail("no browser here"))
    assert cli.main(["--home", str(tmp_path / "none"), "open", "--print"]) == 1
    assert "not running" in capsys.readouterr().err


# -------------------------------------------- rule 9: the pure logic, under node


def _node_folder(tmp_path: Path) -> Path:
    """The web modules, the app's start page and their tests, in a folder node reads as ES
    modules."""
    folder = tmp_path / "node"
    folder.mkdir()
    (folder / "package.json").write_text('{"type": "module"}\n')
    for path in WEB.glob("*.js"):
        shutil.copy(path, folder / path.name)
    shutil.copy(START_PAGE, folder / START_PAGE.name)
    for path in NODE_TESTS.glob("*.mjs"):  # the tests and the stand-in browser they share
        shutil.copy(path, folder / path.name)
    return folder


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_pure_logic_passes_its_node_tests(tmp_path: Path) -> None:
    folder = _node_folder(tmp_path)
    tests = sorted(path.name for path in folder.glob("*.test.mjs"))
    assert tests, "the node tests were not found"
    done = subprocess.run(
        ["node", "--test", *tests], cwd=folder, capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_every_web_module_parses(tmp_path: Path) -> None:
    folder = _node_folder(tmp_path)
    for path in sorted(folder.glob("*.js")):
        done = subprocess.run(
            ["node", "--check", path.name], cwd=folder, capture_output=True, text=True, timeout=60
        )
        assert done.returncode == 0, path.name + "\n" + done.stderr


def test_the_page_passes_the_same_variables_as_the_ssh_grant() -> None:
    text = (WEB / "logic.js").read_text()
    for name, variables in GRANTS.items():
        listed = ", ".join(json.dumps(variable) for variable in variables)
        assert f"{name}: [{listed}]" in text, name


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_only_a_get_of_a_web_file_is_let_through_without_the_token(
    daemon: Running, method: str
) -> None:
    """The exception in the guard is for reading the page, and for nothing else."""
    for path in STATIC_FILES:
        status, body = call(daemon.port, method, path)
        assert status == 401, (method, path, status)
        assert body["error"]["code"] == "unauthorized"
