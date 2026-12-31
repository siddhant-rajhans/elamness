"""Make the README's pictures of the web screen: docs/images/today-light.png and -dark.png.

    uv run --group browser python tools/make_pictures.py [--channel chrome]

The runs in the picture are real: the installed `claude` edits a small repository, a check
runs the tests in the sandbox, and a second `claude` judges the result. Only the model is
made up: a local stand-in answers from the script below, so nothing is spent or sent, and
the pictures hold nothing of whoever makes them.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bench"))

from common import StandIn, configure, position, repository  # noqa: E402

from elamness.cli import Client  # noqa: E402
from elamness.config import Paths  # noqa: E402
from elamness.core import Core  # noqa: E402
from elamness.daemon.main import Daemon  # noqa: E402

OUT = ROOT / "docs" / "images"
SIZE = {"width": 1280, "height": 800}
MODEL, JUDGE = "claude-sonnet-5-6", "claude-opus-5-6"

CART = """\
def total(prices, discount=0):
    first, *rest = prices
    return round((first + sum(rest)) * (1 - discount), 2)
"""
TESTS = """\
import unittest

from cart import total


class TotalTest(unittest.TestCase):
    def test_adds_the_prices(self):
        self.assertEqual(total([2, 3.5]), 5.5)


if __name__ == "__main__":
    unittest.main()
"""
FIXED = CART.replace(
    "    first, *rest = prices\n    return round((first + sum(rest)) * (1 - discount), 2)\n",
    "    return round(sum(prices) * (1 - discount), 2)\n",
)
TESTED = TESTS.replace(
    "5.5)\n",
    "5.5)\n\n    def test_an_empty_cart_is_zero(self):\n        self.assertEqual(total([]), 0)\n",
    1,
)

FIX = "The total of an empty cart fails with a ValueError. Make it 0, and add a test for it."
ASK = "Let people pay in euros as well as dollars."
WORK = "Write the release notes for 1.4 from the commits since 1.3."
VERDICT = """\
MET: the total of an empty cart is 0 - total() sums the list, and sum([]) is 0
MET: a test covers it - test_an_empty_cart_is_zero
MET: what worked still works - the check ran both tests

VERDICT: PASS"""
QUESTION = """\
Prices are stored as plain numbers, with no currency beside them. Two ways to go:

1. Store the currency with each price. Clean, and every stored price has to be migrated.
2. Keep dollars, and convert when the page is shown. Nothing to migrate, but a receipt could \
change with the rate.

I have changed nothing yet. Which one do you want?"""


def write(folder: Path, name: str, text: str) -> list[dict[str, Any]]:
    given = {"file_path": str(folder / name), "content": text}
    return [{"type": "tool_use", "name": "Write", "input": given}]


class Scripted:
    """The made-up model: what it answers to each of the prompts above."""

    def __init__(self) -> None:
        self.folder = Path()
        self.done = threading.Event()

    def __call__(self, body: dict[str, Any]) -> Any:
        asked, (_, step) = json.dumps(body.get("messages")), position(body)
        if "You are reviewing work that another agent did" in asked:
            return VERDICT
        if ASK in asked:
            return QUESTION
        if WORK in asked:
            self.done.wait(120)  # still at work when the pictures are taken
            return "The notes are written."
        read = {"file_path": str(self.folder / "cart.py")}
        return (
            [{"type": "tool_use", "name": "Read", "input": read}],
            write(self.folder, "cart.py", FIXED),
            write(self.folder, "test_cart.py", TESTED),
            "The total of an empty cart is 0 now, with a test for it.",
        )[min(step, 3)]


def until(what: Callable[[], Any]) -> Any:
    for _ in range(600):
        if found := what():
            return found
        time.sleep(0.1)
    raise SystemExit("the runs in the picture did not get there")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--channel", help="a browser that is installed, such as chrome")
    args = parser.parse_args()
    from playwright.sync_api import sync_playwright

    model = Scripted()
    with tempfile.TemporaryDirectory() as scratch, StandIn(script=model) as api:
        tmp = Path(scratch).resolve()
        os.environ.update(configure("claude", tmp / "claude", api.url))
        os.environ["CODEX_HOME"] = str(tmp / "codex")  # not the plan of whoever runs this
        repo = repository(
            tmp / "code" / "shop",
            {"cart.py": CART, "test_cart.py": TESTS, ".gitignore": "__pycache__/\n"},
        )
        core = Core(Paths(tmp / "state"), allowed_roots=[tmp / "code"])
        daemon = Daemon(core, port=0)
        thread = threading.Thread(target=daemon.run, daemon=True)
        thread.start()
        until(lambda: daemon.started)
        client = Client(tmp / "state")

        def start(prompt: str, name: str, **more: Any) -> None:
            space = client.request(
                "POST", "/v1/workspaces", body={"repo": str(repo), "name": name}
            )["workspace"]
            model.folder = Path(space["path"])
            body = {"harness": "claude", "model": MODEL, "prompt": prompt, **more}
            client.request("POST", "/v1/sessions", body={**body, "workspace_id": space["id"]})

        def waiting(count: int) -> bool:
            items = client.request("GET", "/v1/inbox")["items"]
            return len([item for item in items if item["status"] == "open"]) == count

        try:
            start(
                FIX,
                "empty-cart",
                check={"command": "python3 -m unittest -q"},
                judge={"harness": "claude", "model": JUDGE},
            )
            until(lambda: waiting(1))
            start(ASK, "euros")
            until(lambda: waiting(2))
            start(WORK, "notes")
            time.sleep(4)
            OUT.mkdir(exist_ok=True)
            with sync_playwright() as play:
                browser = play.chromium.launch(channel=args.channel)
                for scheme in ("light", "dark"):
                    context = browser.new_context(
                        viewport=SIZE, color_scheme=scheme, device_scale_factor=2
                    )
                    page = context.new_page()
                    page.goto(client.page_url())
                    page.wait_for_timeout(1500)
                    target = OUT / f"today-{scheme}.png"
                    page.screenshot(path=str(target))
                    print(f"{target.relative_to(ROOT)}  {target.stat().st_size // 1024} KB")
                    context.close()
                browser.close()
        finally:
            model.done.set()
            daemon.stop()
            thread.join(timeout=20)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
