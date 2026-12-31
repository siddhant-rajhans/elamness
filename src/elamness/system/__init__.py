"""What differs between operating systems, in one place.

The rest of Elamness asks for "end this run's tree" or "lock this file" and never names a
system call that only some systems have. `posix.py` answers on macOS and Linux and
`windows.py` on Windows; both offer the same names, and tests/test_rules.py keeps the
calls themselves out of every other file.
"""

from __future__ import annotations

import sys

WINDOWS = sys.platform == "win32"

if WINDOWS:
    from .windows import (
        KILL,
        NO_HOOKS,
        SHELL,
        STOP,
        STOP_SIGNALS,
        WINDOW_CLOSED,
        absolute,
        adopt,
        command,
        command_line,
        direct,
        end_group,
        end_own_group,
        git,
        holds,
        is_link,
        lock,
        names,
        only_in_cloud,
        own_group,
        owns,
        private_directory,
        release,
        remove_tree,
        replace,
        reserve_port,
        rule_path,
        search_path,
        stay_awake,
        top_folders,
    )
else:
    from .posix import (
        KILL,
        NO_HOOKS,
        SHELL,
        STOP,
        STOP_SIGNALS,
        WINDOW_CLOSED,
        absolute,
        adopt,
        command,
        command_line,
        direct,
        end_group,
        end_own_group,
        git,
        holds,
        is_link,
        lock,
        names,
        only_in_cloud,
        own_group,
        owns,
        private_directory,
        release,
        remove_tree,
        replace,
        reserve_port,
        rule_path,
        search_path,
        stay_awake,
        top_folders,
    )

__all__ = [
    "KILL",
    "NO_HOOKS",
    "SHELL",
    "STOP",
    "STOP_SIGNALS",
    "WINDOWS",
    "WINDOW_CLOSED",
    "absolute",
    "adopt",
    "command",
    "command_line",
    "direct",
    "end_group",
    "end_own_group",
    "git",
    "holds",
    "is_link",
    "lock",
    "names",
    "only_in_cloud",
    "own_group",
    "owns",
    "private_directory",
    "release",
    "remove_tree",
    "replace",
    "reserve_port",
    "rule_path",
    "search_path",
    "stay_awake",
    "top_folders",
]
