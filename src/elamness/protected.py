"""Names at the top of a folder that steer the tools run there.

A git hook, an editor's task file, a shell's start-up file or an agent's own settings
can make code run later, as the person, outside anything Elamness shows. Claude Code
takes no allow rule for these paths, so a write there is refused in a headless run
whatever the rules say. The sandbox keeps the same names read-only for commands
Elamness runs itself. This is the one list both use.
"""

from __future__ import annotations

PROTECTED_DIRS = frozenset(
    {".git", ".vscode", ".idea", ".husky", ".cargo", ".devcontainer", ".yarn", ".mvn", ".claude"}
)
PROTECTED_FILES = frozenset(
    {
        ".gitconfig",
        ".gitmodules",
        ".bashrc",
        ".bash_profile",
        ".bash_login",
        ".bash_aliases",
        ".bash_logout",
        ".zshrc",
        ".zprofile",
        ".zshenv",
        ".zlogin",
        ".zlogout",
        ".profile",
        ".envrc",
        ".npmrc",
        ".yarnrc",
        ".yarnrc.yml",
        ".mcp.json",
    }
)

# Files that tell coding agents what to do, read by later runs in the folder: an edit to
# one changes what every later agent there is told. They are not protected (editing them
# is ordinary work), but a review says so before it is accepted.
INSTRUCTION_FILES = frozenset(
    {
        "CLAUDE.md",
        "CLAUDE.local.md",
        "AGENTS.md",
        "AGENTS.override.md",
        "AGENT.md",
        "GEMINI.md",
        ".cursorrules",
        ".windsurfrules",
        "copilot-instructions.md",
    }
)
INSTRUCTION_DIRS = frozenset({".claude", ".codex", ".cursor", ".agents", ".gemini"})


def instruction_paths(paths: list[str]) -> list[str]:
    """The paths that are agent instructions, at any depth, in the order given. Case is
    not looked at: on a Mac's usual disk an agent told to read CLAUDE.md opens claude.md."""
    files = {name.casefold() for name in INSTRUCTION_FILES}
    found = []
    for path in paths:
        parts = path.casefold().split("/")
        if parts[-1] in files or any(part in INSTRUCTION_DIRS for part in parts[:-1]):
            found.append(path)
    return found


# Every protected name, directories first.
PROTECTED_NAMES: tuple[str, ...] = (*sorted(PROTECTED_DIRS), *sorted(PROTECTED_FILES))
