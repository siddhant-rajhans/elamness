"""The environment an agent process starts with.

Agents get a short allowlist of variables, never the daemon's whole environment.
That keeps tokens, sockets and session identifiers that happen to be set around
the daemon out of every agent it starts.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping

from .. import system
from ..errors import ElamError

ALLOWED_VARS = (
    "HOME",
    "PATH",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TMPDIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
    # Where each vendor CLI keeps its own configuration, if the user moved it.
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    # How to reach the network from here. Without these an agent behind a proxy cannot
    # reach its own service.
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
)

# What a Windows program needs to find itself, its user's folders and its temporary files.
# Many do not start without SYSTEMROOT.
WINDOWS_VARS = (
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "USERPROFILE",
    "USERNAME",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMW6432",
    "TEMP",
    "TMP",
    "OS",
    "PROCESSOR_ARCHITECTURE",
    "NUMBER_OF_PROCESSORS",
    # Where Claude Code finds Git's bash when it is not in the usual place.
    "CLAUDE_CODE_GIT_BASH_PATH",
)


# Variables a person may never hand to an agent, even by name. The first group decides
# which account or service the agent itself talks to, so passing one could move a run
# from a subscription to paid API use, or to another provider, without it being chosen
# as such. The second group makes a program load code. The third is Elamness's own.
REFUSED_PREFIXES = (
    "ANTHROPIC_",
    "CLAUDE_",
    "OPENAI_",
    "CODEX_",
    "GEMINI_",
    "GOOGLE_GENAI_",
    "LD_",
    "DYLD_",
    "ELAMNESS_",
)
REFUSED_NAMES = frozenset(
    {"GOOGLE_API_KEY", "NODE_OPTIONS", "BASH_ENV", "ENV", "PYTHONSTARTUP", "PROMPT_COMMAND"}
)
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
# Short names for sets of variables that belong together.
GRANTS = {"ssh": ("SSH_AUTH_SOCK",)}


def granted_env(
    names: Iterable[str],
    source: Mapping[str, str] | None = None,
    windows: bool = system.WINDOWS,
) -> dict[str, str]:
    """The named variables, with their values taken from the daemon's own environment.

    Only names are accepted, never values: a caller cannot use this to inject a
    value, only to pass on what the person's own shell already had.
    """
    src = os.environ if source is None else source
    found: dict[str, str] = {}
    for name in dict.fromkeys(names):
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ElamError(f"not a valid variable name: {name!r}")
        if windows:  # anthropic_api_key and ANTHROPIC_API_KEY are one variable there
            name = name.upper()
        if name in REFUSED_NAMES or name.startswith(REFUSED_PREFIXES):
            raise ElamError(f"{name} is never passed to an agent")
        if name in ALLOWED_VARS or (windows and name in WINDOWS_VARS):
            continue  # it already reaches every agent
        if name not in src:
            raise ElamError(
                f"{name} is not set where the daemon runs; "
                "start the daemon from a shell that has it"
            )
        found[name] = src[name]
    return found


def child_env(
    extra: Mapping[str, str] | None = None,
    source: Mapping[str, str] | None = None,
    windows: bool = system.WINDOWS,
) -> dict[str, str]:
    """Build the environment for an agent process from the allowlist."""
    src = os.environ if source is None else source
    if windows:  # names there have no case, so http_proxy and HTTP_PROXY are one
        src = {name.upper(): value for name, value in src.items()}
        names = dict.fromkeys(name.upper() for name in (*ALLOWED_VARS, *WINDOWS_VARS))
        env = {name: src[name] for name in names if name in src}
        # Python and cmd.exe then do not look for a program in the current folder.
        env["NODEFAULTCURRENTDIRECTORYINEXEPATH"] = "1"
        if source is None:
            env["PATH"] = system.search_path()
    else:
        env = {name: src[name] for name in ALLOWED_VARS if name in src}
    env["TERM"] = "dumb"
    env["NO_COLOR"] = "1"
    if extra:
        env.update(extra)
    return env
