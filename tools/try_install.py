"""Use an installed Elamness the way a person would, from outside the source tree.

    python tools/try_install.py dist/elamness-*.whl

It installs the wheel into a fresh environment, starts the real `elam daemon` as a program
of its own, and walks one piece of work through with the mock agent: a refused call and its
approval, a workspace, a run, the review, accepting, landing, the web screen, a daemon that
is killed in the middle of a run, and what the next one makes of it. Nothing is spent. Every
step that does not do what it should ends the script with the output that shows it.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import venv
from pathlib import Path

WINDOWS = os.name == "nt"


class Failed(Exception):
    pass


def run(*argv: object, code: int = 0, env: dict[str, str] | None = None, cwd: object = None) -> str:
    words = [str(word) for word in argv]
    done = subprocess.run(
        words,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=cwd,
        timeout=180,
    )
    if done.returncode != code:
        raise Failed(
            f"{' '.join(words)}\nexit {done.returncode}, not {code}\n{done.stdout}{done.stderr}"
        )
    return done.stdout


class Person:
    """Someone with `elam` installed, one repository, and a state directory."""

    def __init__(self, elam: Path, top: Path) -> None:
        self.elam_path, self.top = elam, top
        self.code = top / "code with spaces"
        self.repo = self.code / "demo"
        self.env = {**os.environ, "ELAMNESS_HOME": str(top / "state"), "PYTHONUTF8": "0"}
        self.daemon: subprocess.Popen[bytes] | None = None
        self.log = top / "daemon.log"

    def elam(self, *words: object, code: int = 0) -> str:
        return run(self.elam_path, *words, code=code, env=self.env, cwd=self.code)

    def json(self, *words: object) -> object:
        return json.loads(self.elam("--json", *words))

    def git(self, *words: object) -> str:
        return run("git", "-C", self.repo, *words)

    def start(self) -> None:
        with open(self.log, "ab") as log:
            self.daemon = subprocess.Popen(
                [str(self.elam_path), "--port", "0", "daemon", "--allow-root", str(self.code)],
                env=self.env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0,
            )
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.daemon.poll() is not None:
                break
            try:
                self.elam("status")
                return
            except Failed:
                time.sleep(0.3)
        raise Failed("the daemon did not start\n" + self.log.read_text("utf-8", "replace"))

    def stop(self) -> None:
        """The way a person stops it: Ctrl-C, or Ctrl-Break where that is what reaches it."""
        assert self.daemon is not None
        self.daemon.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGINT)
        code = self.daemon.wait(timeout=30)
        if code != 0:
            raise Failed(
                f"the daemon stopped with {code}\n" + self.log.read_text("utf-8", "replace")
            )

    def kill(self) -> None:
        """As a crash or a power cut would: `elam` on Windows is a small program around the
        Python that is the daemon, so the recorded process is the one ended."""
        assert self.daemon is not None
        info = json.loads((self.top / "state" / "daemon.json").read_text("utf-8"))
        os.kill(info["pid"], signal.SIGTERM if WINDOWS else signal.SIGKILL)
        self.daemon.wait(timeout=30)

    def waiting(self, kind: str) -> dict:
        found = [item for item in self.json("inbox") if item["kind"] == kind]  # type: ignore[index]
        if len(found) != 1:
            raise Failed(f"expected one {kind} item, found {found}")
        return found[0]


def need(true: object, what: str) -> None:
    if not true:
        raise Failed(what)


def walk(person: Person) -> None:
    def step(name: str) -> None:
        print(f"  {name}", flush=True)

    step("a repository")
    person.repo.mkdir(parents=True)
    run("git", "init", "-q", "-b", "main", person.repo)
    person.git("config", "user.name", "Person")
    person.git("config", "user.email", "person@example.invalid")
    (person.repo / "README.md").write_text("demo\n", encoding="utf-8")
    person.git("add", "-A")
    person.git("commit", "-q", "-m", "first")

    step("the daemon and its status")
    person.start()
    status = person.elam("status")
    need("running on 127.0.0.1" in status and "mock" in status, status)

    step("a refused call, approved")
    person.elam("run", "mock", "-C", person.repo, '!deny Deploy {"to": "prod"}\ndone', code=3)
    person.elam("approve", person.waiting("permission")["id"])

    step("a workspace, a run, its diff, accepted and landed")
    before = person.git("rev-parse", "main").strip()
    workspace = person.json("ws", "add", person.repo, "-n", "try")
    name = workspace.get("workspace", workspace)["id"]  # type: ignore[attr-defined]
    person.elam("run", "mock", "-w", name, "Add notes\n!write notes.txt h\u00e9llo\ndone")
    review = person.waiting("review")
    need("notes.txt" in person.elam("diff", review["session_id"]), "the diff lacks the file")
    person.elam("accept", review["id"])
    person.elam("land", review["session_id"])
    need(person.git("rev-parse", "main").strip() != before, "main did not move")
    need(person.git("status", "--porcelain") == "", "the checkout is not clean after landing")
    text = (person.repo / "notes.txt").read_text("utf-8")
    need(text.strip() == "h\u00e9llo", f"the landed file reads {text!r}")

    step("the web screen")
    address = person.elam("open", "--print").split()[-1]
    with urllib.request.urlopen(address.partition("#")[0], timeout=20) as answer:
        need(b"<title>Elamness" in answer.read(), "the page is not the web screen")

    step("a daemon killed in the middle of a run")
    late = "!sleep 8\n!write late.txt nobody was watching\ndone"
    person.elam("run", "mock", "-C", person.repo, "-d", late)
    time.sleep(2)
    person.kill()
    person.elam("status", code=1)
    time.sleep(9)
    need(not (person.repo / "late.txt").exists(), "the agent went on without its daemon")
    person.start()
    need(person.waiting("interrupted"), "the interrupted run is not in the inbox")
    need(len(person.json("landings")) == 1, "the log lost the landing")  # type: ignore[arg-type]

    step("a clean stop")
    person.stop()


def main() -> int:
    [wheel] = sys.argv[1:]
    with tempfile.TemporaryDirectory(prefix="elam-try-", ignore_cleanup_errors=True) as folder:
        top = Path(folder).resolve()
        print("installing", flush=True)
        venv.create(top / "env", with_pip=True)
        place = top / "env" / ("Scripts" if WINDOWS else "bin")
        python = place / ("python.exe" if WINDOWS else "python")
        run(python, "-m", "pip", "install", "-q", Path(wheel).resolve())
        person = Person(place / ("elam.exe" if WINDOWS else "elam"), top)
        try:
            walk(person)
        except Failed as failed:
            print(f"FAILED: {failed}", file=sys.stderr)
            if person.log.exists():
                print(person.log.read_text("utf-8", "replace"), file=sys.stderr)
            return 1
        finally:
            if person.daemon is not None and person.daemon.poll() is None:
                person.daemon.kill()
    print("everything worked")
    return 0


if __name__ == "__main__":
    sys.exit(main())
