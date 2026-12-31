"""The web screen in a real browser.

Off by default, because it needs a browser and one more package. Run it with

    uv sync --group browser
    ELAMNESS_BROWSER_TESTS=1 uv run pytest tests/test_web_browser.py -v

It drives Google Chrome. ELAMNESS_BROWSER_CHANNEL names another installed browser
that Playwright knows, such as msedge; set it to an empty string to use a browser
that `playwright install chromium` put in place. Once the tests are asked for, a
missing package or a missing browser is a failure, not a skip.

Every agent here is the mock agent, so nothing is spent.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from helpers import full, room, wait_until

if os.environ.get("ELAMNESS_BROWSER_TESTS") != "1":
    pytest.skip("set ELAMNESS_BROWSER_TESTS=1 to drive a real browser", allow_module_level=True)

from playwright.sync_api import Browser, Locator, Page, expect, sync_playwright  # noqa: E402

from elamness import copies, setup  # noqa: E402
from elamness import events as ev  # noqa: E402
from elamness.errors import LogNotWritten  # noqa: E402

expect.set_options(timeout=15_000)

# Text that would run as script, or change the page, if any of it were ever read as HTML.
MARKUP = "<img src=x onerror=\"document.title='owned'\"><script>document.title='owned'</script>"
# The right-to-left override: the text after it is drawn backwards, "gpj.exe" as "exe.jpg".
OVERRIDE = chr(0x202E)
REVERSED = OVERRIDE + "gpj.exe"
# An address set aside for documentation (RFC 5737): nothing answers there.
OUTSIDE = "203.0.113.1"
# Chrome also prints a broken policy to the console. This keeps the events themselves,
# so a test can count them. It is added before any script of the page runs.
RECORD_VIOLATIONS = """
window.__violations = [];
document.addEventListener("securitypolicyviolation", (event) => {
  window.__violations.push(event.violatedDirective + " " + event.blockedURI);
});
"""


@dataclass
class Screen:
    page: Page
    base: str
    token: str
    problems: list[str] = field(default_factory=list)
    requests: list[tuple[str, str | None]] = field(default_factory=list)

    def open(self) -> None:
        """Open the page the way `elam open` does, with the token in the fragment."""
        self.page.goto(f"{self.base}/#token={self.token}")
        expect(self.page.locator("#tabs")).to_be_visible()

    def violations(self) -> list[str]:
        return list(self.page.evaluate("window.__violations"))

    def card(self, item_id: str) -> Locator:
        return self.page.locator("article.card").filter(has_text=item_id)

    def nothing_went_wrong(self) -> None:
        """No error in the console, no broken policy, and the page is still itself."""
        assert self.problems == []
        assert self.violations() == []
        assert self.page.title() == "Elamness"
        assert self.page.locator("main img, main script, main iframe").count() == 0


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    channel = os.environ.get("ELAMNESS_BROWSER_CHANNEL", "chrome")
    with sync_playwright() as playwright:
        found = playwright.chromium.launch(channel=channel or None, headless=True)
        yield found
        found.close()


@pytest.fixture
def screen(browser: Browser, daemon: Running) -> Iterator[Screen]:
    context = browser.new_context()
    context.add_init_script(RECORD_VIOLATIONS)
    page = context.new_page()
    shown = Screen(page, f"http://127.0.0.1:{daemon.port}", daemon.core.token)

    def on_console(message: Any) -> None:
        if message.type in ("error", "warning"):
            shown.problems.append(f"{message.type}: {message.text}")

    page.on("console", on_console)
    page.on("pageerror", lambda error: shown.problems.append(f"page error: {error}"))
    page.on(
        "request",
        lambda request: shown.requests.append((request.url, request.headers.get("authorization"))),
    )
    yield shown
    context.close()


def _start(running: Running, repo: Path, prompt: str) -> str:
    body = {"harness": "mock", "prompt": prompt, "cwd": str(repo)}
    return running.client.request("POST", "/v1/sessions", body=body)["session"]["id"]


def _open_items(running: Running) -> list[dict[str, Any]]:
    return running.client.request("GET", "/v1/inbox")["items"]


def _item(running: Running, item_id: str) -> dict[str, Any]:
    found = running.client.request("GET", "/v1/inbox", params={"status": "all"})["items"]
    return next(item for item in found if item["id"] == item_id)


def _wait_for_item(running: Running, kind: str, session_id: str) -> dict[str, Any]:
    def mine() -> list[dict[str, Any]]:
        return [
            item
            for item in _open_items(running)
            if item["kind"] == kind and item["session_id"] == session_id
        ]

    wait_until(lambda: bool(mine()))
    return mine()[0]


def test_the_token_leaves_the_address_bar_and_no_request_url_carries_it(
    screen: Screen, daemon: Running
) -> None:
    screen.open()
    page = screen.page

    assert page.url == screen.base + "/"
    expect(page.get_by_role("heading", name="Nothing needs you")).to_be_visible()
    calls = [(url, sent) for url, sent in screen.requests if "/v1/" in url]
    assert calls, "the page made no API call"
    assert all(screen.token not in url for url, _ in screen.requests)
    assert all(sent == f"Bearer {screen.token}" for _, sent in calls)

    # The token is kept for this tab: a reload still works, and another tab has none.
    page.reload()
    expect(page.locator("#tabs")).to_be_visible()
    expect(page.get_by_role("heading", name="Nothing needs you")).to_be_visible()
    other = page.context.new_page()
    other.goto(screen.base + "/")
    expect(other.get_by_role("heading", name="Open this page with elam open")).to_be_visible()
    expect(other.locator("#tabs")).to_be_hidden()
    other.close()
    screen.nothing_went_wrong()


def test_the_logo_is_a_tile_and_not_a_status_dot(screen: Screen) -> None:
    """It shares the class `mark` with the dots beside a run, which are small and round."""
    screen.open()
    logo = screen.page.locator(".brand .mark")

    expect(logo).to_have_css("width", "22px")
    expect(logo).to_have_css("border-radius", "0px")
    assert logo.evaluate("image => image.complete && image.naturalWidth > 0")


def test_a_wrong_token_is_refused_and_the_right_one_can_be_pasted(
    screen: Screen, daemon: Running
) -> None:
    page = screen.page
    page.goto(f"{screen.base}/#token={'x' * 43}")

    expect(page.get_by_text("The daemon did not accept the token")).to_be_visible()
    expect(page.locator("#tabs")).to_be_hidden()
    assert page.evaluate("window.sessionStorage.length") == 0
    assert page.url == screen.base + "/"

    page.locator("#token-box").fill(screen.token)
    page.get_by_role("button", name="Use token").click()
    expect(page.locator("#tabs")).to_be_visible()
    expect(page.get_by_role("heading", name="Nothing needs you")).to_be_visible()
    # The refused calls are in the console; nothing else is.
    assert screen.problems and all("401" in problem for problem in screen.problems)
    assert screen.violations() == []


def test_a_refused_call_is_approved_from_the_screen(
    screen: Screen, daemon: Running, repo: Path
) -> None:
    first = _start(daemon, repo, '!deny Bash {"command": "ls"}')
    item = _wait_for_item(daemon, "permission", first)
    screen.open()
    page = screen.page

    card = screen.card(item["id"])
    expect(card.locator(".badge")).to_have_text("Permission")
    expect(card).to_contain_text("approving allows: Bash")
    # The key printed on the button is not part of its name.
    card.get_by_role("button", name="Approve", exact=True).click()

    # The decision is held a few seconds, so it can be taken back, and then sent.
    expect(page.locator("#flash")).to_contain_text(re.compile("^Approved, continued as ses_"))
    resolved = _item(daemon, item["id"])
    assert (resolved["status"], resolved["decision"]) == ("resolved", "approve")
    continued = resolved["continued_session_id"]
    assert continued not in (None, first)
    # Today stays in view, and the message links the session that went on.
    expect(page.locator("#tab-inbox")).to_have_attribute("aria-current", "page")
    page.locator("#flash").get_by_role("button", name=continued, exact=True).click()
    expect(page.get_by_role("heading", level=1)).to_have_text(f"Session {continued}")
    screen.nothing_went_wrong()


def test_markup_in_a_diff_and_in_a_prompt_is_shown_as_text(
    screen: Screen, daemon: Running, repo: Path
) -> None:
    session_id = _start(daemon, repo, f"!write x.html {MARKUP} {REVERSED}")
    item = _wait_for_item(daemon, "review", session_id)
    screen.open()
    page = screen.page

    card = screen.card(item["id"])
    expect(card).to_contain_text("x.html")
    card.get_by_role("button", name="View diff").click()
    expect(card.locator(".diff")).to_contain_text(MARKUP)
    # A direction override in the diff is named, not obeyed, and never reaches the page.
    expect(card.locator(".diff")).to_contain_text("<U+202E>gpj.exe")
    assert OVERRIDE not in card.locator(".diff").inner_text()
    screen.nothing_went_wrong()

    # The same text is the session's prompt, on the session's own page.
    card.get_by_role("button", name=session_id).click()
    expect(page.get_by_role("heading", level=1)).to_have_text(f"Session {session_id}")
    expect(page.locator("main")).to_contain_text(MARKUP)
    # The page's own diff button; the review card on this page has one as well.
    page.locator("main > .buttons").get_by_role("button", name="View diff").click()
    expect(page.locator(".diff")).to_contain_text(MARKUP)
    screen.nothing_went_wrong()


def test_work_is_sent_back_and_then_accepted_from_the_screen(
    screen: Screen, daemon: Running, repo: Path
) -> None:
    first = _start(daemon, repo, "!write a.txt first")
    item = _wait_for_item(daemon, "review", first)
    screen.open()
    page = screen.page

    card = screen.card(item["id"])
    card.get_by_role("button", name="Send back").click()
    expect(card).to_contain_text("Write a note that says what to change first.")
    assert _item(daemon, item["id"])["status"] == "open"

    card.get_by_label("Note").fill("also add b\n!write b.txt second")
    card.get_by_role("button", name="Send back").click()
    expect(page.locator("#flash")).to_contain_text(re.compile("^Sent back, continued as ses_"))
    sent = _item(daemon, item["id"])
    assert (sent["status"], sent["decision"]) == ("resolved", "send_back")
    second = sent["continued_session_id"]
    again = _wait_for_item(daemon, "review", second)

    page.locator("#tab-inbox").click()
    card = screen.card(again["id"])
    expect(card).to_contain_text("a.txt")
    expect(card).to_contain_text("b.txt")
    card.get_by_role("button", name="Accept").click()
    expect(page.locator("#flash")).to_contain_text("Accepted: !write a.txt first")
    expect(page.get_by_role("heading", name="Nothing needs you")).to_be_visible()
    accepted = _item(daemon, again["id"])
    assert (accepted["status"], accepted["decision"]) == ("resolved", "approve")
    assert (repo / "b.txt").read_text() == "second\n"
    screen.nothing_went_wrong()


def test_a_question_is_answered_from_the_screen(
    screen: Screen, daemon: Running, repo: Path
) -> None:
    asked = f"!say There are two ways, {MARKUP} and {REVERSED}.\\n\\nWhich one do you want?"
    first = _start(daemon, repo, asked)
    item = _wait_for_item(daemon, "question", first)
    screen.open()
    page = screen.page

    card = screen.card(item["id"])
    expect(card.locator(".badge")).to_have_text("Question")
    expect(card.locator(".lead")).to_have_text("Which one do you want?")
    # All of the last message is there, as text: the choices are named in it.
    expect(card).to_contain_text(MARKUP)
    expect(card).to_contain_text("<U+202E>gpj.exe")
    expect(card.locator(".buttons")).not_to_contain_text("Accept")

    # A opens the note, where the answer is typed, and the answer goes out with the keyboard.
    page.keyboard.press("a")
    expect(card).to_contain_text("Write your answer first.")
    expect(card.get_by_label("Your answer")).to_be_focused()
    page.keyboard.type("the first")
    page.keyboard.press("ControlOrMeta+Enter")
    # What was asked for is said with it, as text there too.
    expect(page.locator("#flash")).to_contain_text(re.compile("^Answered, continued as ses_"))
    expect(page.locator("#flash")).to_contain_text("!say There are two ways, <")
    assert OVERRIDE not in page.locator("#flash").inner_text()
    answered = _item(daemon, item["id"])
    assert (answered["decision"], answered["note"]) == ("send_back", "the first")
    expect(page.get_by_role("heading", name="Nothing needs you")).to_be_visible()
    screen.nothing_went_wrong()


def test_a_run_is_started_from_the_screen(screen: Screen, daemon: Running, repo: Path) -> None:
    screen.open()
    page = screen.page

    page.locator("#tab-run").click()
    expect(page.get_by_role("heading", name="New run")).to_be_visible()
    page.locator("#run-harness").select_option("mock")
    expect(page.locator("#run-model")).to_be_hidden()
    expect(page.get_by_role("group", name="Codex plan usage")).to_be_visible()
    expect(page.get_by_role("group", name="Claude plan usage")).to_be_visible()
    page.get_by_role("button", name="Browse folders").click()
    page.get_by_role("button", name=repo.parent.name, exact=True).click()
    page.get_by_role("button", name=repo.name, exact=True).click()
    page.get_by_role("button", name="Use this folder").click()
    expect(page.locator("#run-cwd")).to_have_value(str(repo))
    page.locator("#run-prompt").fill("hello from the browser")
    page.get_by_role("button", name="Start run", exact=True).click()

    expect(page.get_by_role("heading", level=1)).to_contain_text("Session ses_")
    expect(page.locator(".events")).to_contain_text("hello from the browser")
    sessions = daemon.client.request("GET", "/v1/sessions")["sessions"]
    [made] = [session for session in sessions if session["prompt"] == "hello from the browser"]
    assert made["cwd"] == str(repo)

    def status() -> str:
        return daemon.client.request("GET", f"/v1/sessions/{made['id']}")["session"]["status"]

    wait_until(lambda: status() == "finished")
    screen.nothing_went_wrong()


def test_copies_of_a_folder_are_deleted_from_the_screen(
    screen: Screen, daemon: Running, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = _start(daemon, repo, "!write a.txt a line\ndone")
    item = _wait_for_item(daemon, "review", session_id)
    daemon.client.request("POST", f"/v1/inbox/{item['id']}/resolve", body={"decision": "approve"})
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    monkeypatch.setattr(copies, "_now", lambda: tomorrow)
    page = screen.page
    screen.open()

    page.locator("#tab-insights").click()
    card = page.locator("section").filter(has_text="Copies of your folders").last
    row = card.locator("li").filter(has_text=str(repo))
    row.get_by_role("button", name="Delete now").click()
    expect(row).to_contain_text("Deletes the copies of 1 conversation and frees")
    # What asks is shown and nothing is deleted yet: the buttons are to say no, or yes.
    expect(row.get_by_role("button", name="Keep them")).to_be_focused()
    assert daemon.core.state.sessions[session_id].copies_deleted_at is None

    row.get_by_role("button", name="Delete ").click()
    expect(page.locator("#flash")).to_contain_text("Deleted the copies of 1 conversation")
    expect(card).to_contain_text("No copies are kept now.")
    assert daemon.core.state.sessions[session_id].copies_deleted_at
    screen.nothing_went_wrong()


def test_the_daemon_is_stopped_from_the_screen(screen: Screen, daemon: Running, repo: Path) -> None:
    session_id = _start(daemon, repo, "working\n!sleep 120")
    wait_until(lambda: daemon.core.state.sessions[session_id].status == "running")
    page = screen.page
    screen.open()

    page.keyboard.press("ControlOrMeta+k")
    page.keyboard.type("stop")
    page.keyboard.press("Enter")
    card = page.locator("section").filter(has_text="closing the page stops neither").last
    expect(card).to_contain_text("This interrupts 1 agent.")
    expect(card.get_by_role("button", name="Keep it running")).to_be_focused()
    assert daemon.core.state.sessions[session_id].status == "running"

    card.get_by_role("button", name="Stop it").click()
    daemon.thread.join(timeout=20)
    assert not daemon.thread.is_alive()
    expect(page.locator("#status")).to_contain_text("Elamness is stopped")


def test_no_view_runs_over_the_edge_of_a_narrow_window(
    screen: Screen, daemon: Running, repo: Path
) -> None:
    session_id = _start(daemon, repo, "!write a.txt a line\ndone")
    _wait_for_item(daemon, "review", session_id)
    page = screen.page
    page.set_viewport_size({"width": 390, "height": 844})
    screen.open()

    for name, there in {
        "inbox": "article.card",
        "sessions": "main .row",
        "run": "#run-prompt",
        "score": "main table",
        "insights": ".copies-list",
    }.items():
        page.locator(f"#tab-{name}").click()
        expect(page.locator(there).first).to_be_visible()
        wide = page.evaluate("document.documentElement.scrollWidth - innerWidth")
        assert wide <= 0, f"{name} is {wide} pixels too wide"
    screen.nothing_went_wrong()


def test_what_is_wrong_with_the_daemon_can_be_read_at_any_width(
    screen: Screen, daemon: Running
) -> None:
    """It once lay over the plan limits at the top and under the pill in the middle."""
    store, page = daemon.core.store, screen.page
    soon = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    store.append(
        ev.HARNESS_LIMITS,
        data={
            "harness": "claude",
            "status": "allowed_warning",
            "window": "five_hour",
            "utilization": 0.93,
            "resets_at": soon,
        },
    )
    full(store)
    with pytest.raises(LogNotWritten):
        store.append(ev.RULES_SAVED, data={})
    screen.open()
    lines = page.locator("#status .warning")
    said, limit = lines.nth(0), lines.nth(1)
    expect(said).to_contain_text("could not write its log: database or disk is full")
    for width in (1440, 1024, 390):
        page.set_viewport_size({"width": width, "height": 844})
        expect(said).to_be_visible()
        # The rings say the limit where there is room for them, and the line where there is not.
        expect(limit).to_be_visible(visible=width == 390)
        box = said.bounding_box()
        assert box is not None
        assert box["x"] >= 0 and box["x"] + box["width"] <= width, width
        for other in (".brand", "#strip-usage", "#strip-needs", "#tabs", "main"):
            found = page.locator(other).bounding_box()
            if found is None:  # not shown at this width
                continue
            above = found["y"] + found["height"] <= box["y"]
            below = found["y"] >= box["y"] + box["height"]
            assert above or below, f"{other} is under the line at a width of {width}"
    expect(limit).to_contain_text("Claude's plan: 93% of the 5-hour window used, resets ")

    room(store)
    daemon.core.settle_unwritten()
    page.reload()
    expect(page.locator("main")).to_be_visible()
    expect(page.locator("#status")).not_to_contain_text("could not write its log")
    screen.nothing_went_wrong()


def test_the_browser_holds_the_page_to_its_content_security_policy(
    screen: Screen, daemon: Running
) -> None:
    """A script or an outside image added to the page, as an HTML sink would, does nothing."""
    screen.open()
    page = screen.page

    answered: list[str] = []
    page.on("response", lambda response: answered.append(response.url))
    # The browser notes the image's request and fails it at once, without sending it.
    with page.expect_event("requestfailed", lambda request: OUTSIDE in request.url):
        page.evaluate(
            """(outside) => {
                const script = document.createElement("script");
                script.textContent = "window.__ran = true";
                document.head.appendChild(script);
                const image = document.createElement("img");
                image.setAttribute("onerror", "window.__ran = true");
                image.src = "http://" + outside + "/x.png";
                document.body.appendChild(image);
            }""",
            OUTSIDE,
        )
    page.wait_for_function("window.__violations.length >= 2")

    assert page.evaluate("window.__ran === undefined")
    found = screen.violations()
    assert any(entry.startswith("script-src") for entry in found)
    assert any(entry.startswith("img-src") and OUTSIDE in entry for entry in found)
    assert all(OUTSIDE not in url for url in answered)


def test_a_first_run_is_led_from_what_is_missing_to_a_demo(
    screen: Screen, daemon: Running, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git is missing and is installed on a click; one more click brings a change to decide
    on, and accepting it leaves the person's own project as it was."""
    there: list[str | None] = [None]
    monkeypatch.setattr(setup.gitinfo, "version", lambda: there[0])
    monkeypatch.setattr(setup.system, "WINDOWS", True)
    monkeypatch.setattr(setup.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(setup, "install_git", lambda: there.__setitem__(0, "2.56.1"))
    screen.open()
    page = screen.page
    panel = page.locator(".setup")
    expect(panel.get_by_role("heading", name="Before your first run")).to_be_visible()
    expect(panel.get_by_role("button", name="Try a free demo run")).to_have_count(0)
    panel.get_by_role("button", name="Install Git").click()
    expect(panel).to_contain_text("Version 2.56.1")
    panel.get_by_role("button", name="Try a free demo run").click()
    expect(page.locator("#flash")).to_contain_text("Started the demo")
    card = page.locator("article.card")
    expect(card).to_contain_text("1 changed file to review")
    expect(card).to_contain_text("Make greet() say the person's name.")
    expect(card).to_contain_text("practice-project")
    card.get_by_role("button", name="View diff").click()
    expect(card).to_contain_text('return f"Hello, {name}!"')
    card.get_by_role("button", name="Accept", exact=True).click()
    wait_until(lambda: not _open_items(daemon))
    expect(page.get_by_role("heading", name="Nothing needs you")).to_be_visible()
    assert [path.name for path in repo.iterdir() if path.name != ".git"] == ["README.md"]
    # The next task is a real one, so the practice project is not offered as its folder.
    page.locator("#composer-prompt").click()
    page.keyboard.type("fix the tests")
    expect(page.locator("#composer-folder")).to_have_value("")
    # What is said of the last decision keeps clear of the box being written in.
    expect(page.locator("#flash")).to_have_text("Accepted: Make greet() say the person's name.")
    said, box = page.locator("#flash").bounding_box(), page.locator("#composer").bounding_box()
    assert said and box and said["y"] + said["height"] <= box["y"]
    screen.nothing_went_wrong()
