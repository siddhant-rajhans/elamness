"""Write down what the desktop apps carry from other people, and under which terms.

    uv run python tools/gather_licences.py [MXC]

The apps hold the work of others: the Rust packages in the app's program and, in the
installer for Windows, a Python with its packages and the sandbox program. Nearly all of
their licences ask that the text goes along with every copy. This writes the texts, for
every system at once, to desktop/src-tauri/THIRD-PARTY.txt, and each app carries that file.
Run it when Cargo.lock or the commit in build_mxc.py changes: tests/test_licences.py compares
them with the last line of the file.

It needs cargo and git, and fetches the packages that are not on this machine yet. Nothing
of them is built or run. MXC is a checkout of the sandbox's source, if there is one already.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import tempfile
import textwrap
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import build_mxc

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "desktop" / "src-tauri"
FILE = APP / "THIRD-PARTY.txt"
# Texts that no package brings: the usual words of two licences, for the packages that have
# none with them, and what else the installer for Windows holds, each with where it is from.
KEPT = ROOT / "tools" / "licences"

SYSTEMS = {
    "macOS": ("aarch64-apple-darwin", "x86_64-apple-darwin"),
    "Windows": ("x86_64-pc-windows-msvc", "aarch64-pc-windows-msvc"),
    "Linux": ("x86_64-unknown-linux-gnu", "aarch64-unknown-linux-gnu"),
}

# How a licence is told by its words, in small letters and with single spaces. Where a
# package may be used under one of several, the first of these that it allows is taken.
WORDS = {
    "MIT": ("obtaining a copy of this software", "above copyright notice and this permission"),
    "MIT-0": ("obtaining a copy of this software",),
    "0BSD": ("for any purpose with or without fee is hereby granted. ",),
    "ISC": ("is hereby granted, provided that the above copyright notice",),
    "Zlib": ("this software is provided 'as-is', without any express or implied",),
    "BSD-3-Clause": ("redistribution and use in source and binary forms", "to endorse or"),
    "Unicode-3.0": ("unicode license v3",),
    "Unlicense": ("free and unencumbered software released into the public domain",),
    "CC0-1.0": ("cc0 1.0 universal",),
    "CDLA-Permissive-2.0": ("community data license agreement", "permissive", "version 2.0"),
    "Apache-2.0": ("apache license version 2.0, january 2004",),
    "Apache-2.0 WITH LLVM-exception": ("llvm exceptions to the apache 2.0 license",),
    "MPL-2.0": ("mozilla public license version 2.0",),
}
NAMED = re.compile(r"licen[cs]e|copying|notice|copyright|third.?party", re.IGNORECASE)
# From one repository, where only the second package holds the text.
SAME_AS = {"alloc-stdlib": "alloc-no-stdlib"}

HEAD = """\
Elamness carries the work of other people. This file names what the desktop apps hold of it
and under which terms, and has the texts of those licences. A number in brackets is the text
that goes with a package. Thank you to everyone named here.

Elamness itself is under the Elamness License 1.0: see LICENSE.txt beside this file.
"""
APP_PART = """\
1. The app's program

Written in Rust. The source of each package is at https://crates.io/crates/NAME/VERSION. Where
no system is named, the package is in the app for macOS, Windows and Linux.
"""
RUST_PART = """\
The program also holds the Rust standard library, MIT OR Apache-2.0 [{rust}], with tables that
are Copyright (c) 1991-2024 Unicode, Inc., Unicode-3.0 [{unicode}], and with parts of LLVM's
compiler-rt, whose licence asks for no copy of itself with a compiled program. In the app for
Windows it holds the loader of Microsoft's WebView2 [{webview}].
"""
PYTHON_PART = """\
2. Only in the installer for Windows: Python

The folder "runtime" is a Python from https://github.com/astral-sh/python-build-standalone. Its
licence is in runtime\\LICENSE.txt, which also has that of bzip2. Python itself lists what else
it holds [{python}], OpenSSL, Expat, libffi, zlib and libmpdec among them. Beside that it has XZ
Utils [{xz}], and SQLite, which is in the public domain.

Each Python package keeps its licence beside it, in the folder of runtime\\Lib\\site-packages that
has its name and ends in ".dist-info".
"""
MXC_PART = """\
3. Only in the installer for Windows: the sandbox for checks

runtime\\wxc-exec.exe is Microsoft's MXC {version}, built from {repository}
at {commit}. Its licence is in runtime\\wxc-exec.LICENSE.md.
It holds the Rust standard library, as above, and these packages. Their source is at the same
address as that of the app's.
"""
# tools/try_desktop.py looks whether they are there, in an AppImage it is given.
APPIMAGE_PART = """\
4. Only in the AppImage for Linux: libraries of Ubuntu

It brings the libraries its window needs from the Ubuntu it was made on, WebKitGTK and GTK first
among them. Many are under the LGPL. The licence of each is in the AppImage, in the folder
usr/share/doc under the name of its package; running it with --appimage-extract unpacks it. The
source is at https://packages.ubuntu.com. The .deb brings none of them: it uses the system's.

"""
TEXT_PART = """\
5. The texts

"""


@dataclass
class Part:
    """One package: its terms as it states them, the systems whose app holds it, its texts."""

    name: str
    version: str
    terms: str
    systems: set[str] = field(default_factory=set)
    texts: list[str] = field(default_factory=list)


def run(*words: object, cwd: Path) -> str:
    done = subprocess.run([str(w) for w in words], cwd=cwd, stdout=subprocess.PIPE, text=True)
    if done.returncode:
        sys.exit(f"{' '.join(map(str, words))}: exit {done.returncode}")
    return done.stdout


def ways(terms: str) -> list[frozenset[str]]:
    """Each set of licences that is enough for TERMS, an SPDX expression or its old "A/B"."""
    words = re.findall(r"[()]|[^\s()]+(?: WITH [^\s()]+)?", terms.replace("/", " OR "))

    def one() -> list[frozenset[str]]:
        word = words.pop(0)
        if word != "(":
            return [frozenset({word})]
        inside = either()
        words.pop(0)
        return inside

    def both() -> list[frozenset[str]]:
        found = one()
        while words[:1] == ["AND"]:
            words.pop(0)
            other = one()
            found = [a | b for a in found for b in other]
        return found

    def either() -> list[frozenset[str]]:
        found = both()
        while words[:1] == ["OR"]:
            words.pop(0)
            found = found + both()
        return found

    return either()


def tidy(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.expandtabs().splitlines()).strip("\n")


def flat(text: str) -> str:
    return " ".join(text.split())


def usual_text(kind: str, who: str) -> str:
    text = tidy((KEPT / f"{kind}.txt").read_text("utf-8"))
    return text if kind == "Apache-2.0" else f"Copyright (c) {who}\n\n{text}"


def texts_of(part: Part, folder: Path, authors: Iterable[str]) -> list[str]:
    """The texts that go along with a package that lies in FOLDER."""
    found: dict[str, list[str]] = {}
    more = []
    for path in sorted(folder.rglob("*")):
        inside = path.relative_to(folder)
        # A library's own source that a package brings, for builds that ask for it, is not used.
        if not (path.is_file() and NAMED.search(path.name)) or inside.parts[0] == "vendor":
            continue
        if path.name.startswith(".") or path.suffix in (".rs", ".toml", ".json", ".spdx"):
            continue
        text = tidy(path.read_text("utf-8", "replace"))
        words = flat(text).lower()
        kinds = [kind for kind, said in WORDS.items() if all(some in words for some in said)]
        for kind in kinds:
            found.setdefault(kind, []).append(text)
        if "third" in path.name.lower() or (not kinds and "copyright" in words):
            more.append(text)
    first = list(WORDS)
    allowed = ways(part.terms)
    if unknown := {kind for way in allowed for kind in way} - set(first):
        sys.exit(f"{part.name}: {', '.join(sorted(unknown))} is not in WORDS yet")
    way = min(allowed, key=lambda way: (not way <= found.keys(), sorted(map(first.index, way))))
    texts = [text for kind in sorted(way) for text in found.get(kind, [])]
    for kind in sorted(way - found.keys()):
        usual = KEPT / f"{kind}.txt"
        if not usual.is_file():
            sys.exit(f"{part.name} {part.version} has no text for {kind}, and neither has {KEPT}")
        who = ", ".join(re.sub(r"\s*<.*?>", "", name) for name in authors)
        texts.append(usual_text(kind, who or f"the authors of {part.name}"))
    return list(dict.fromkeys([*texts, *more]))


def carried(manifest: Path, systems: Iterable[str], *package: str) -> list[Part]:
    """The packages compiled into a program, by their own word and with their texts. What
    only builds it, and what runs in the compiler, is not in the program."""
    where = ("--locked", "--manifest-path", manifest)
    known = {
        (one["name"], one["version"]): one
        for one in json.loads(
            run("cargo", "metadata", "--format-version=1", *where, cwd=manifest.parent)
        )["packages"]
    }
    parts: dict[tuple[str, str], Part] = {}
    how = ("-e", "normal,no-proc-macro", "--prefix", "none", "--format", "{p}")
    for system in systems:
        for target in SYSTEMS[system]:
            tree = run(
                "cargo", "tree", *where, *package, "--target", target, *how, cwd=manifest.parent
            )
            for line in tree.splitlines():
                name, version = line.split()[:2]
                one = known[name, version.removeprefix("v")]
                if one["source"] is None:
                    continue
                part = Part(name, one["version"], one["license"] or "")
                parts.setdefault((name, one["version"]), part).systems.add(system)
    folders = {name: Path(one["manifest_path"]).parent for (name, _), one in known.items()}
    for key, part in parts.items():
        folder = Path(known[key]["manifest_path"]).parent
        folder = folders[SAME_AS[part.name]] if part.name in SAME_AS else folder
        part.texts = texts_of(part, folder, known[key]["authors"])
    return [parts[key] for key in sorted(parts)]


class Texts:
    """The licence texts, each once, numbered as they are first asked for."""

    def __init__(self) -> None:
        self.kept: dict[str, tuple[str, list[str]]] = {}

    def number(self, text: str, who: str) -> int:
        """The same text set in other lines is the same text."""
        _, names = self.kept.setdefault(flat(text), (text, []))
        if who not in names:
            names.append(who)
        return list(self.kept).index(flat(text)) + 1

    def __str__(self) -> str:
        said = []
        for number, (text, names) in enumerate(self.kept.values(), 1):
            who = textwrap.fill(f"[{number}] for {', '.join(names)}", 96, subsequent_indent="    ")
            said.append(f"{'-' * 96}\n{who}\n\n{text}\n")
        return "\n".join(said)


def table(parts: list[Part], texts: Texts, every: set[str]) -> str:
    lines = []
    for part in parts:
        numbers = sorted({texts.number(t, f"{part.name} {part.version}") for t in part.texts})
        only = "" if part.systems == every else f"  {', '.join(sorted(part.systems))} only"
        terms = part.terms.replace("/", " OR ").replace("  ", " ")
        lines.append(f"  {part.name} {part.version}  {terms}  {numbers}{only}")
    return "\n".join(lines) + "\n"


def state() -> str:
    """What the file was made from, as its last line says it."""
    lock = tomllib.loads((APP / "Cargo.lock").read_text("utf-8"))
    names = sorted(
        f"{p['name']} {p['version']} {p['checksum']}" for p in lock["package"] if "checksum" in p
    )
    digest = hashlib.sha256("\n".join(names).encode()).hexdigest()
    return f"Made from Cargo.lock {digest[:32]} and MXC {build_mxc.COMMIT[:32]}."


def written(mxc: Path) -> str:
    texts = Texts()

    def kept(name: str, who: str) -> int:
        return texts.number(tidy((KEPT / f"{name}.txt").read_text("utf-8")), who)

    app = carried(APP / "Cargo.toml", SYSTEMS)
    app_table = table(app, texts, set(SYSTEMS))
    tables = next(text for part in app if part.terms == "Unicode-3.0" for text in part.texts)
    library = "the Rust standard library"
    rust = RUST_PART.format(
        rust=texts.number(usual_text("MIT", "The Rust Project Developers"), library),
        unicode=texts.number(tables, library),
        webview=kept("webview2", "the loader of WebView2"),
    )
    python = PYTHON_PART.format(
        python=kept("python", "what Python holds"), xz=kept("xz", "XZ Utils in Python")
    )
    about = {"version": build_mxc.VERSION, "commit": build_mxc.COMMIT}
    sandbox = MXC_PART.format(repository=build_mxc.REPOSITORY, **about)
    packages = carried(mxc / "src" / "Cargo.toml", ["Windows"], "-p", "wxc")
    parts = [HEAD, APP_PART, app_table, rust, python, sandbox, table(packages, texts, {"Windows"})]
    parts.append(APPIMAGE_PART.rstrip("\n") + "\n")
    return "\n".join([*parts, TEXT_PART.rstrip("\n"), str(texts), state()]) + "\n"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="mxc-", ignore_cleanup_errors=True) as base:
        source = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(base)
        if len(sys.argv) < 2:
            run("git", "init", "-q", cwd=source)
            fetch = ("fetch", "-q", "--depth", "1", build_mxc.REPOSITORY, build_mxc.COMMIT)
            run("git", *fetch, cwd=source)
            run("git", "checkout", "-q", "FETCH_HEAD", cwd=source)
        if run("git", "rev-parse", "HEAD", cwd=source).strip() != build_mxc.COMMIT:
            sys.exit(f"{source} is not at the commit that build_mxc.py names")
        FILE.write_text(written(source), "utf-8", newline="\n")
    print(f"{FILE.relative_to(ROOT)}: {FILE.stat().st_size >> 10} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
