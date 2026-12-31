"""Starts the daemon: `elamnessd`, or `elam daemon`.

The daemon listens on the loopback interface only. There is no option to bind
anything else.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import socket
import sqlite3
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from types import FrameType
from typing import Any

import uvicorn

from .. import system
from ..awake import KeepAwake
from ..config import DEFAULT_PORT, Paths, default_home, write_private
from ..core import Core
from ..errors import ElamError
from ..render import text_only_output
from ..store import disk_full
from .app import create_app

HOST = "127.0.0.1"


class _Server(uvicorn.Server):
    """A uvicorn server that ends open event streams as soon as it is asked to exit."""

    def __init__(self, config: uvicorn.Config, on_exit: Callable[[], None]) -> None:
        super().__init__(config)
        self._on_exit = on_exit

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        self._on_exit()
        super().handle_exit(sig, frame)


class Daemon:
    """One `Core` served over HTTP on a loopback port."""

    def __init__(self, core: Core, port: int = DEFAULT_PORT) -> None:
        self.core = core
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        system.reserve_port(self._sock)
        try:
            self._sock.bind((HOST, port))
            # Listen now, so a client that finds the port file is never refused:
            # its connection waits until the server starts accepting.
            self._sock.listen(128)
        except OSError as exc:
            self._sock.close()
            raise ElamError(f"cannot listen on {HOST}:{port}: {exc.strerror or exc}") from None
        self.port: int = self._sock.getsockname()[1]
        config = uvicorn.Config(
            create_app(core, stop=self.stop),
            log_level="warning",
            access_log=False,
            # No colour codes in its log lines: the streams `elam daemon` and
            # `elamnessd` print through show escape sequences as text.
            use_colors=False,
            lifespan="on",
            server_header=False,
            timeout_graceful_shutdown=5,
        )
        self._server = _Server(config, on_exit=core.begin_shutdown)
        self.asked = False  # to stop, by a request and not by a signal

    @property
    def address(self) -> tuple[str, int]:
        """The address the daemon listens on. The host is always the loopback address."""
        host, port = self._sock.getsockname()[:2]
        return (host, port)

    @property
    def info_path(self) -> Path:
        return self.core.paths.home / "daemon.json"

    @property
    def started(self) -> bool:
        return bool(self._server.started)

    def run(self) -> None:
        """Serve until asked to stop, then release the state directory. Blocks."""
        write_private(self.info_path, json.dumps({"port": self.port, "pid": os.getpid()}))
        # Once it has shut down, uvicorn raises the signal that stopped it again. For
        # SIGTERM that would end the process before the cleanup below, so turn it into
        # the same exception Ctrl-C gives.
        previous: dict[int, Any] = {}
        if threading.current_thread() is threading.main_thread():
            previous = {sig: signal.signal(sig, _interrupt) for sig in system.STOP_SIGNALS}
            closed = system.WINDOW_CLOSED
            # Under nohup it is ignored, and stays so.
            if closed is not None and signal.getsignal(closed) == signal.SIG_DFL:
                previous[closed] = signal.signal(closed, _window_closed)
        try:
            self._server.run(sockets=[self._sock])
        finally:
            with contextlib.suppress(OSError):
                self.info_path.unlink()
            self.core.close()
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    def stop(self) -> None:
        """Make the daemon end. Safe from any thread."""
        self.asked = True
        self.core.begin_shutdown()
        self._server.should_exit = True


def _interrupt(_sig: int, _frame: FrameType | None) -> None:
    raise KeyboardInterrupt


def _window_closed(_sig: int, _frame: FrameType | None) -> None:
    """Stop the way the daemon does when asked to: its runs end first, and the log says so."""
    signal.raise_signal(signal.SIGTERM)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--allow-root",
        action="append",
        default=[],
        metavar="DIR",
        help="a directory tree agents may run in; repeatable (default: the current directory). "
        "Elamness's own workspaces are always allowed",
    )
    parser.add_argument(
        "--max-sessions",
        type=int,
        default=4,
        metavar="N",
        help="agents that may run at once (default 4)",
    )
    parser.add_argument(
        "--allow-sleep",
        action="store_true",
        help="let the computer idle-sleep while agents run (by default it is kept awake while "
        "anything runs; closing the lid still sleeps it)",
    )


def serve(
    home: Path,
    port: int | None,
    allow_roots: list[str],
    max_sessions: int = 4,
    allow_sleep: bool = False,
    quiet: bool = False,
) -> int:
    """Run a daemon until it is asked to stop. `quiet` leaves out where it listens and where
    agents may run; what goes wrong is said all the same."""
    roots = [Path(root).expanduser() for root in allow_roots] or [Path.cwd()]
    for root in roots:
        if not root.is_dir():
            print(f"elamness: not a directory: {root}", file=sys.stderr)
            return 1
    if port is None:
        port = int(os.environ.get("ELAMNESS_PORT") or DEFAULT_PORT)
    try:
        core = Core(
            Paths(home),
            allowed_roots=roots,
            max_active=max_sessions,
            keep_awake=KeepAwake(enabled=not allow_sleep),
            guarded=True,
        )
    except ElamError as exc:
        print(f"elamness: {exc}", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error) as exc:
        full = " (the disk is full)" if disk_full(home) else ""
        print(f"elamness: cannot use the state directory {home}: {exc}{full}", file=sys.stderr)
        return 1
    try:
        daemon = Daemon(core, port)
    except ElamError as exc:
        core.close()
        print(f"elamness: {exc}", file=sys.stderr)
        return 1
    if not quiet:
        print(f"Elamness daemon on http://{HOST}:{daemon.port}  (state: {core.paths.home})")
        for root in core.sessions.allowed_roots:
            print(f"  agents may run under {root}")
        sys.stdout.flush()
    with contextlib.suppress(KeyboardInterrupt):  # Ctrl-C or SIGTERM: a normal way to stop
        daemon.run()
    if daemon.asked:
        with contextlib.suppress(OSError):  # the terminal it was started in may be gone
            print("Elamness was asked to stop, by elam stop or its web screen, and has.")
            sys.stdout.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    """`elamnessd`. Like `elam`, what it prints is text only: paths a client chose and
    the messages of errors can reach its log lines."""
    with text_only_output():
        parser = argparse.ArgumentParser(prog="elamnessd", description="Run the Elamness daemon.")
        parser.add_argument("--home", type=Path, default=None, help="state directory")
        parser.add_argument("--port", type=int, default=None, help=f"default {DEFAULT_PORT}")
        add_arguments(parser)
        args = parser.parse_args(argv)
        return serve(
            args.home or default_home(),
            args.port,
            args.allow_root,
            args.max_sessions,
            args.allow_sleep,
        )


if __name__ == "__main__":
    raise SystemExit(main())
