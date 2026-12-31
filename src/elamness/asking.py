"""Whether an agent ended its turn by asking the person something.

An agent that runs without a terminal cannot ask and wait. It puts the question in its last
message and stops, and its program reports a run that went well. If that run changed nothing
there would be nothing to review either, and the question would wait where nobody looks.

The message is read by its form, never by its meaning: it ends with a question mark, or with
words that ask for a choice or a detail, and little but a list of options comes after. A miss
leaves things as they were, and an offer read as a question ("Want tests too?") costs one key.
"""

from __future__ import annotations

import re

# What may still follow a question that a message ends with: room for "I have changed nothing
# so far", not for the answer to a question the agent put to itself.
AFTER = 240
LIMIT = 300

# Code and addresses have question marks that ask nothing.
_CODE = re.compile(r"^(```+|~~~+).*?(?:^\1|\Z)|`[^`\n]+`|https?://\S+", re.MULTILINE | re.DOTALL)
# A question mark at the end of a sentence, and what closes emphasis or a bracket behind it.
_MARK = re.compile(r"\?[)\]*_]*(?=\s|\Z)|[\uff1f\u061f]")
_WORDS = re.compile(
    r"\b(?:(?:let me know|tell me|need to know) (?:which|what|whether|how|where|who|when)"
    r"|please (?:confirm|clarify|choose|pick|decide|specify|provide|share|send|paste|tell me)"
    r"|(?:waiting for|awaiting|need) your (?:answer|approval|choice|confirmation|decision"
    r"|go-ahead|input|permission))\b"
    r"[^\n]*?(?:[.!:](?=\s|\Z)|$)",
    re.IGNORECASE | re.MULTILINE,
)
_ITEM = r"[ \t]*(?:[-*+\u2022]|\w{1,2}[.)])[ \t]"
_LISTED = re.compile(rf"^(?:{_ITEM}.*|[ \t]*\|.*|[ \t]{{2,}}\S.*)$", re.MULTILINE)
_LEAD = re.compile(rf"^(?:{_ITEM}|[ \t]*#+[ \t])")
# Where the words around a question begin: after an empty line or a heading.
_BEGINS = re.compile(r"\n[ \t]*\n|^[ \t]*#+[ \t].*\n|\n(?=[ \t]*#+[ \t])", re.MULTILINE)
_SENTENCE = re.compile(r"(?<=[.!?])(?<!e\.g\.)(?<!i\.e\.)\s+")


def question_in(message: str) -> str | None:
    """What a message asks the person at its end, with the words just before it, on one line of
    at most `LIMIT` characters. None when it does not end by asking."""
    plain = _CODE.sub(_blank, message)
    ends = [found.end() for reads in (_MARK, _WORDS) for found in reads.finditer(plain)]
    if not ends:
        return None
    end = max(ends)
    start = max((found.end() for found in _BEGINS.finditer(plain, 0, end)), default=0)
    after = " ".join(_LISTED.sub("", plain[end:]).split())
    if len(after) > AFTER or (after and plain[start:end].lstrip().startswith("#")):
        return None  # it went on, or this is a heading with its answer below
    words = message[start:end]
    if len(re.findall(rf"^{_ITEM}", words, re.MULTILINE)) < 2:
        words = _LEAD.sub("", words)
    asked = " ".join(words.replace("**", "").split())
    if len(asked) <= LIMIT:
        return asked
    tail = asked[-LIMIT:]
    whole = _SENTENCE.search(tail)  # from here on its sentences are whole
    return tail[whole.end() :] if whole else "..." + tail[3:]


def _blank(found: re.Match[str]) -> str:
    """The same length, so that places in the message stay: a block counts as an empty space,
    code within a sentence as a word."""
    text = found[0]
    return re.sub(r"[^\n]", " ", text) if found[1] else "x" * len(text)
