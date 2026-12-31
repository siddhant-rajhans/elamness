"""Turns events and API payloads into lines for a terminal."""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from typing import Any, TextIO

from . import budgets, checking, failures, judging, planning, system
from . import events as ev
from .words import copies_deleted, day, disk, is_are, mend, plural, protected_words

TERMINAL_TYPES = frozenset(
    {ev.SESSION_FINISHED, ev.SESSION_FAILED, ev.SESSION_CANCELLED, ev.SESSION_INTERRUPTED}
)
# Control characters, format characters such as the ones that reverse text direction
# or hide text as "tag" characters, the line and paragraph separators some terminals
# act on, and lone surrogates, which cannot be encoded at all.
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Cs"})
# Format characters that ordinary text needs: the zero width non-joiner and joiner,
# used in emoji sequences and in several scripts. They stay as they are.
_KEPT_FORMAT = frozenset({"\u200c", "\u200d"})
# Everything that is not printable ASCII, a new line or a tab. Only these are looked at.
_LOOK_AT = re.compile(r"[^\x20-\x7e\n\t]+")
AGENT_NAMES = {"codex": "Codex", "claude": "Claude"}
# A plan's windows as Claude Code names them, in the words of a sentence.
PLAN_WINDOWS = {
    "five_hour": "5-hour window",
    "seven_day": "weekly window",
    "seven_day_opus": "weekly window for Opus",
    "seven_day_sonnet": "weekly window for Sonnet",
}
REASON_WORDS = {
    ev.REASON_SENT_BACK: "sent back",
    ev.REASON_APPROVED: "approved",
    ev.REASON_RESUMED: "resumed",
}


def short(value: Any, limit: int = 160) -> str:
    """One line of at most `limit` characters."""
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False, separators=(", ", ": "))
    # Shown first, so a control character that Python counts as a space or a line
    # break (a form feed, U+0085, U+2028) is shown rather than folded away.
    text = " ".join(terminal_text(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def lines_of(text: str) -> list[str]:
    """The lines of a text, shown as `terminal_text` shows it.

    Only a new line ends a line. `str.splitlines` would also break at a form feed,
    U+0085 or U+2028, and those are shown instead.
    """
    return terminal_text(text).splitlines()


def terminal_text(text: str) -> str:
    """Text an agent or its code controls, made safe to print to a terminal.

    Hidden and control characters are shown, never acted on, so escape sequences
    cannot move the cursor, rewrite earlier lines, retitle the window or ring a bell,
    and text cannot be made to read in another order than it runs.

    - A new line and a tab stay. A carriage return before a new line is dropped;
      any other becomes a new line, so a progress bar still reads.
    - Other C0 controls and DEL are shown in caret notation: ESC is ``^[``, BEL ``^G``,
      DEL ``^?``.
    - C1 controls, the line and paragraph separators, format characters (the
      direction overrides and isolates, the invisible tag characters, the byte order
      mark and the rest) and lone surrogates are shown as ``<U+XXXX>``. The zero
      width joiner and non-joiner stay, since emoji and several scripts need them.
    - Everything else, ordinary text in any language, passes through unchanged.

    Showing a character twice changes nothing: the result holds only printable text.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _LOOK_AT.sub(_shown_run, text)


# Permission modes in which a call the run's rules do not allow is refused, and so reaches
# the inbox ("plan" runs nothing at all). Every Claude run starts in the default mode, or in
# plan or dontAsk when the person's settings name one (docs/design.md); a run that still
# reports another mode says plainly what it may not ask.
ASKING_MODES = frozenset({"default", "plan", "dontAsk"})
EDITS_UNASKED = "acceptEdits"  # a folder's own .claude/settings.json can ask for this one


def mode_words(mode: str) -> str:
    """The words for a permission mode, with what it lets through unasked if anything."""
    if mode in ASKING_MODES:
        return f"permission mode {mode}"
    if mode == EDITS_UNASKED:
        return f"permission mode {mode}: accepts edits in its folder without asking"
    return f"permission mode {mode}: may let calls through without asking, so they skip the inbox"


def hidden_characters(text: str) -> list[str]:
    """Each character in `text` that a screen does not show as it is, named once as the
    screen names it ("<U+202E>", "^["), in the order they first appear.

    Unlike `terminal_text`, the zero width joiners count too: in a command they only hide.
    """
    names: dict[str, None] = {}
    for char in text:
        if unicodedata.category(char) in _HIDDEN_CATEGORIES:
            code = ord(char)
            if code < 0x20:
                names["^" + chr(code + 0x40)] = None
            elif code == 0x7F:
                names["^?"] = None
            else:
                names[f"<U+{code:04X}>"] = None
    return list(names)


def _shown_run(found: re.Match[str]) -> str:
    return "".join(_shown(char) for char in found.group())


def _shown(char: str) -> str:
    code = ord(char)
    if code < 0x20:
        return "^" + chr(code + 0x40)
    if code == 0x7F:
        return "^?"
    if char in _KEPT_FORMAT or unicodedata.category(char) not in _HIDDEN_CATEGORIES:
        return char
    return f"<U+{code:04X}>"


class TextOnly:
    """A text stream whose writes go through `terminal_text` on their way out.

    Everything else (flush, isatty, fileno, encoding and the rest) is passed to the
    stream underneath. A carriage return at the end of one write is held until the
    next, so `print("50%\\r")`, which writes the text and the new line apart, gives
    one new line and not two.
    """

    def __init__(self, stream: TextIO) -> None:
        self.stream = stream
        self._held_return = False

    def write(self, text: str) -> int:
        given = len(text)
        if self._held_return:
            text = "\r" + text
            self._held_return = False
        if text.endswith("\r"):
            text = text[:-1]
            self._held_return = True
        if text:
            self.stream.write(terminal_text(text))
        return given

    def writelines(self, lines: Iterable[str]) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        self._release()
        self.stream.flush()

    def _release(self) -> None:
        if self._held_return:
            self._held_return = False
            self.stream.write("\n")

    def __getattr__(self, name: str) -> Any:
        return getattr(self.stream, name)


@contextlib.contextmanager
def text_only_output() -> Iterator[None]:
    """Everything printed inside is shown as text only, on standard output and error.

    One choke point for every print, so a new one is covered without anyone having
    to remember a helper. The streams are put back afterwards, also on an exception.
    """
    out, err = sys.stdout, sys.stderr
    if system.WINDOWS:  # output sent to a file is written in an old code page there
        for stream in (out, err):
            if isinstance(stream, io.TextIOWrapper):
                stream.reconfigure(errors="replace")
    proxies = (TextOnly(out), TextOnly(err))
    sys.stdout, sys.stderr = proxies
    try:
        yield
    finally:
        for proxy in proxies:
            with contextlib.suppress(Exception):
                proxy.flush()
        sys.stdout, sys.stderr = out, err


def age(timestamp: str, now: datetime | None = None) -> str:
    """How long ago an event timestamp was, in one short unit."""
    try:
        then = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return "?"
    seconds = max(0, int(((now or datetime.now(UTC)) - then).total_seconds()))
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def table(headers: list[str], rows: list[list[str]]) -> str:
    # Cells are shown first, so the columns line up with what is printed.
    rows = [[terminal_text(cell) for cell in row] for row in rows]
    columns = list(zip(headers, *rows, strict=True))
    widths = [max(len(cell) for cell in column) for column in columns]
    lines = []
    for row in [headers, *rows]:
        cells = (cell.ljust(width) for cell, width in zip(row, widths, strict=True))
        lines.append("  ".join(cells).rstrip())
    return "\n".join(lines)


def repeat_words(flag: dict[str, Any]) -> str:
    """ "Bash failed 3 times the same way", or "Read gave the same result 10 times"."""
    name = flag.get("name") or "A call"
    if flag.get("failed"):
        return f"{name} failed {flag.get('count')} times the same way"
    return f"{name} gave the same result {flag.get('count')} times"


def repeat_line(flag: dict[str, Any], session_id: str) -> str:
    """The follower's line for repeated calls. Nothing is stopped; the person decides."""
    return (
        f"repeating  {repeat_words(flag)}  {short(flag.get('input', {}))}\n"
        f"           Elamness stops nothing for this; elam cancel {session_id} if it is stuck"
    )


def event_line(event: dict[str, Any]) -> str | None:
    """A one-line description of an event, or None for events not worth a line."""
    kind = event.get("type")
    data = event.get("data") or {}
    if kind in (ev.INBOX_OPENED, ev.JUDGE_VERDICT, ev.PLAN_VERDICT, ev.LANDING_FINISHED):
        # Words an older version stored with "(s)" are said as they are now.
        data = {**data, **{key: mend(data[key]) for key in ("title", "why") if key in data}}
    if kind == ev.SESSION_CREATED and data.get("role") == "planner":
        line = f"planner {event.get('session_id')}  {who(data)}  for {data.get('plan_id')}"
        if data.get("parent_id"):
            by = " by the judge" if data.get("sent_back_by") == "judge" else ""
            line += f"  (sent back{by}; continues {data['parent_id']})"
        return line
    if kind == ev.SESSION_CREATED and data.get("role") == "judge" and data.get("plan_id"):
        return f"plan judge {event.get('session_id')}  {who(data)}  checks {data.get('plan_id')}"
    if kind == ev.SESSION_CREATED and data.get("role") == "judge":
        return f"judge {event.get('session_id')}  {data.get('harness')}  reads {data.get('judges')}"
    if kind in (ev.PLAN_REQUESTED, ev.PLAN_DRAFTED, ev.PLAN_VERDICT, ev.PLAN_SETTLED):
        return plan_event_line(kind, data)
    if kind == ev.JUDGE_VERDICT:
        return verdict_line(data)
    if kind == ev.CHECK_STARTED:
        return check_started_line(data)
    if kind == ev.CHECK_FINISHED:
        return check_finished_line(data)
    if kind == ev.SESSION_CREATED:
        line = f"session {event.get('session_id')}  {data.get('harness')}  in {data.get('cwd')}"
        if data.get("trial_id"):
            line += f"  for trial {data['trial_id']}: {trial_run_words(data.get('trial') or {})}"
        if data.get("parent_id"):
            why = REASON_WORDS.get(str(data.get("reason")))
            if why and data.get("sent_back_by") in ("judge", "check"):
                why += f" by the {data['sent_back_by']}"
            line += f"  ({why + '; ' if why else ''}continues {data['parent_id']})"
        for rule in data.get("default_rules") or []:
            line += f"\nallowing  {rule}  (it is a workspace of its own)"
        for rule in data.get("saved_rules") or []:
            line += f"\nallowing  {rule}  (saved for this folder)"
        if data.get("env_granted"):
            line += f"\npassing   {', '.join(data['env_granted'])}"
        if data.get("judge") and not data.get("parent_id"):
            line += f"\njudge     {judge_words(data['judge'])}"
        if data.get("check") and not data.get("parent_id"):
            line += f"\ncheck     {check_setup_words(data['check'])}"
        return line
    if kind == ev.SESSION_BASELINE:
        others = len(data.get("shared_with") or [])
        if others:
            sessions = plural(others, "other session")
            return f"note: {sessions} {is_are(others)} running in this folder"
        return None
    if kind == ev.SESSION_STARTED:
        bits = [f"model {data['model']}"] if data.get("model") else []
        if data.get("permission_mode"):
            bits.append(mode_words(str(data["permission_mode"])))
        return "started" + ("  " + ", ".join(bits) if bits else "")
    if kind == ev.SESSION_MESSAGE:
        return "\n".join("  " + line for line in lines_of(str(data.get("text", ""))))
    if kind == ev.SESSION_TOOL_CALL:
        return f"> {data.get('name')}  {short(data.get('input', {}))}"
    if kind == ev.SESSION_TOOL_RESULT:
        if data.get("is_error"):
            return f"! tool error  {short(data.get('content', ''))}"
        return None
    if kind == ev.SESSION_PERMISSION_DENIED:
        return f"x refused  {data.get('tool_name')}  {short(data.get('input', {}))}"
    if kind == ev.SESSION_FINISHED:
        return _finished_line(data)
    if kind == ev.SESSION_FAILED:
        return f"failed: {short(data.get('error', ''), 400)}"
    if kind == ev.SESSION_CANCELLED:
        if data.get("by") == "budget":
            spent = budgets.spent_words(data)
            return f"stopped: its model call used up the folder's budget ({spent})"
        return "cancelled"
    if kind == ev.SESSION_INTERRUPTED:
        return f"interrupted: {data.get('error', '')}"
    if kind == ev.INBOX_OPENED:
        line = f"inbox  [{data.get('kind')}] {data.get('title')}  ({data.get('item_id')})"
        return line + held_lines(data)
    if kind == ev.INBOX_RESOLVED:
        line = f"inbox  {data.get('item_id')} resolved: {data.get('decision')}"
        if data.get("continued_session_id"):
            line += f", continued as {data['continued_session_id']}"
        return line
    if kind == ev.HARNESS_LIMITS:
        return limits_line(data)
    if kind == ev.RULES_SAVED:
        return f"rule {data.get('rule_id')}  saved for {data.get('folder')}" + (
            f" ({data.get('harness')}): {data.get('rule')}"
        )
    if kind == ev.RULES_REMOVED:
        return f"rule {data.get('rule_id')} removed"
    if kind == ev.COPIES_KEPT_FOR:
        return copies_rule(data.get("days"))
    if kind == ev.COPIES_DELETED:
        count = plural(len(data.get("conversations") or []), "conversation")
        why = (
            "asked for" if data.get("why") == "asked" else f"{plural(data.get('days'), 'day')} old"
        )
        return f"copies of folders deleted, of {count} ({why})"
    if kind in (ev.TASK_CREATED, ev.TASK_ATTEMPT_STARTED, ev.TASK_SETTLED, ev.TASK_CLOSED):
        return task_event_line(event)
    if kind in (
        ev.LANDING_REQUESTED,
        ev.LANDING_STARTED,
        ev.LANDING_PREPARED,
        ev.LANDING_FINISHED,
    ):
        return landing_event_line(kind, data)
    if kind in ev.TRIAL_TYPES:
        return f"trial {data.get('trial_id')}  {trial_event_words(event)}"
    if kind == ev.WORKSPACE_CREATED:
        return f"workspace {event.get('workspace_id')}  {data.get('name')}  on {data.get('branch')}"
    if kind == ev.WORKSPACE_REMOVED:
        kept = f", its unsaved work kept on {data['kept']}" if data.get("kept") else ""
        return f"workspace {event.get('workspace_id')} removed{kept}"
    return None


def task_event_line(event: dict[str, Any]) -> str:
    """One line for a task's own events, as `elam log` prints them."""
    kind, data = event.get("type"), event.get("data") or {}
    name = f"task {event.get('task_id') or data.get('task_id')}"
    if kind == ev.TASK_CREATED:
        commit = str(data.get("commit") or "")[:12]
        line = f"{name}  {plural(len(data.get('attempts') or []), 'attempt')} from {commit}"
        return line + (" (uncommitted changes are in none)" if data.get("dirty") else "")
    if kind == ev.TASK_ATTEMPT_STARTED:
        attempt = f"{name}  attempt {data.get('attempt')}  {task_agent(data)}"
        if data.get("session_id"):
            return f"{attempt}  started as {data['session_id']}"
        return f"{attempt}  could not start: {short(data.get('error'), 300)}"
    if kind == ev.TASK_SETTLED:
        return f"{name}  settled ({data.get('item_id')})"
    if data.get("outcome") == "accepted":
        return f"{name}  closed: attempt {data.get('attempt')} accepted"
    return f"{name}  closed: {data.get('outcome')}"


TRIAL_STATUS_WORDS = {
    "preparing": "getting ready",
    "ready": "waits for your yes",
    "running": "running",
    "paused": "waits",
    "cancelled": "stopped",
    "impossible": "could not be tried",
    "helped": "helped",
    "hurt": "hurt",
    "no_difference": "no difference",
}
TRIAL_OUTCOME_WORDS = {"passed": "passed", "failed": "failed", "no_answer": "no answer"}


def trial_status(trial: dict[str, Any]) -> str:
    """Where a trial stands, or what it showed."""
    word = (trial.get("result") or {}).get("word") or trial.get("status")
    return TRIAL_STATUS_WORDS.get(str(word), str(word))


def trial_run_words(run: dict[str, Any]) -> str:
    """Which run of a trial it is: "task 2 with the skill, run 1"."""
    return f"task {run.get('task')} {run.get('side')} the skill, run {run.get('number')}"


def trial_event_words(event: dict[str, Any]) -> str:
    """What one of a trial's own events says, without naming the trial."""
    kind, data = event.get("type"), event.get("data") or {}
    why = short(data["why"], 400) if data.get("why") else ""
    if kind == ev.TRIAL_CREATED:
        name = (data.get("skill") or {}).get("name")
        return (
            f"skill {name}: looking for {plural(data.get('wanted'), 'past task')} in "
            f"{data.get('folder')} whose check can tell a good run from a bad one"
        )
    if kind == ev.TRIAL_TASK_TRIED:
        said = "can be used" if data.get("fits") else "cannot be used"
        return f"task {data.get('task')} {said}{f': {why}' if why else ''}"
    if kind == ev.TRIAL_PREPARED:
        return f"ready: {plural(data.get('times'), 'run')} of each task on each side"
    if kind == ev.TRIAL_STARTED:
        return "started" if event.get("actor") == "user" else "goes on"
    if kind == ev.TRIAL_RUN_COUNTED:
        outcome = TRIAL_OUTCOME_WORDS.get(str(data.get("outcome")), data.get("outcome"))
        return f"{trial_run_words(data)}: {outcome}{f': {why}' if why else ''}"
    if kind == ev.TRIAL_PAUSED:
        until = local_clock(data.get("until"))
        return f"waits: {why}{f'; goes on by itself at {until}' if until else ''}"
    word = (data.get("result") or {}).get("word") or data.get("outcome")
    said = TRIAL_STATUS_WORDS.get(str(word), str(word))
    return f"ended: {said}{f': {why}' if why else ''}"


TRIAL_RUN_HEADERS = ["TASK", "SKILL", "RUN", "RESULT", "TIME", "COST", "REFUSED", "SESSION"]


def trial_run_cells(run: dict[str, Any]) -> list[str]:
    """One run of a trial."""
    outcome = TRIAL_OUTCOME_WORDS.get(str(run.get("outcome"))) or str(run.get("status"))
    cost = "-" if run.get("cost_usd") is None else f"${run['cost_usd']:.4f}"
    return [
        str(run.get("task")),
        str(run.get("side")),
        str(run.get("number")),
        outcome + (f": {short(run['why'], 60)}" if run.get("why") else ""),
        "-" if run.get("seconds") is None else duration(run["seconds"], 1),
        cost if cost == "-" or run.get("cost_reported") else f"{cost} est.",
        str(run.get("denials") or 0),
        str(run.get("session_id")),
    ]


def trial_lines(trial: dict[str, Any]) -> list[str]:
    """A trial as a person reads it: what there is to say, what it is about, and its runs."""
    lines = [str(trial.get("title")), *(f"  {line}" for line in trial.get("lines") or [])]
    skill = trial.get("skill") or {}
    fields = [
        ("trial", f"{trial.get('id')}  ({trial_status(trial)})"),
        ("skill", f"{skill.get('source')}{'  (installed)' if trial.get('installed') else ''}"),
        ("folder", trial.get("folder")),
        ("agent", who(trial)),
        ("rules", ", ".join(trial.get("allow_tools") or [])),
        ("setup", trial.get("setup")),
    ]
    lines += ["", *(f"{name + ':':10}{value}" for name, value in fields if value)]
    if trial.get("runs"):
        # Side by side, task by task: in the order they ran, `elam log` has them.
        def place(run: dict[str, Any]) -> tuple[int, bool, int]:
            return run["task"], run["side"] != "with", run["number"]

        runs = sorted(trial["runs"], key=place)
        lines += ["", table(TRIAL_RUN_HEADERS, [trial_run_cells(run) for run in runs])]
    return lines


def who(setup: dict[str, Any]) -> str:
    """An agent as harness/model."""
    return "/".join(str(part) for part in (setup.get("harness"), setup.get("model")) if part)


PLAN_NEXT = {
    "revise": "back to the planner",
    "start": "the worker starts",
    "ask": "over to you",
}


def plan_event_line(kind: str, data: dict[str, Any]) -> str:
    """One step of a plan: asked for, drafted, judged, or settled."""
    if kind == ev.PLAN_REQUESTED:
        line = f"plan {data.get('plan_id')}  planner {who(data.get('planner') or {})}, "
        line += f"judge {who(data.get('judge') or {})}, "
        line += f"up to {plural(data.get('send_backs'), 'send-back')}"
        if data.get("start") == "ask":
            line += "; the worker waits for you"
        if data.get("task_cut"):
            line += "\nnote: the task is longer than a plan keeps, and was cut"
        return line
    if kind == ev.PLAN_DRAFTED:
        text = str(data.get("text") or "")
        line = f"plan      round {int(data.get('round') or 0) + 1} drafted by "
        line += f"{data.get('session_id')}: {plural(len(text.splitlines()), 'line')}"
        if not str(data.get("done_when") or "").strip():
            line += ", no DONE WHEN list"
        for said in data.get("answers") or []:
            reason = f": {short(said['reason'], 200)}" if said.get("reason") else ""
            line += f"\n          point {said.get('point')} {said.get('answer')}{reason}"
        return line
    if kind == ev.PLAN_VERDICT:
        said = {ev.VERDICT_AGREE: "agree", ev.VERDICT_REVISE: "revise"}.get(
            str(data.get("verdict")), "no verdict"
        )
        line = f"verdict   {said}" + (f" ({data['why']})" if data.get("why") else "")
        then = PLAN_NEXT.get(str(data.get("next")), "")
        line += f"  ->  {then}" if then else ""
        for point in data.get("points") or []:
            mark = "" if point.get("blocking") else " (a remark)"
            line += f"\n          point {point.get('id')}{mark}: {short(point.get('text'), 300)}"
        for answer in data.get("answers") or []:
            reason = f": {short(answer['reason'], 200)}" if answer.get("reason") else ""
            line += f"\n          point {answer.get('point')} {answer.get('answer')}{reason}"
        if data.get("verdict") != ev.VERDICT_NONE and not data.get("read_code"):
            line += "\n          (the judge did not read the code)"
        return line
    outcome = data.get("outcome")
    if outcome == "started":
        return f"plan {data.get('plan_id')} settled: the worker {data.get('session_id')} started"
    return f"plan {data.get('plan_id')} settled: {outcome}; nothing was started"


def plan_lines(plan: dict[str, Any]) -> list[str]:
    """A whole plan for `elam plan show`: the task, the plan, its points and verdicts."""
    lines = [
        f"{'plan:':17}{plan.get('id')}",
        f"{'status:':17}{plan.get('status')}",
        f"{'planner:':17}{who(plan.get('planner') or {})}",
        f"{'plan judge:':17}{who(plan.get('judge') or {})}",
        f"{'worker:':17}{who(plan.get('worker') or {})}",
        f"{'send-backs:':17}up to {plan.get('send_backs')}",
        f"{'start:':17}"
        + ("when the two agree" if plan.get("start") == "auto" else "when you approve"),
        f"{'directory:':17}{plan.get('cwd')}",
    ]
    if plan.get("worker_session_id"):
        lines.append(f"{'worker session:':17}{plan['worker_session_id']}")
    cut = "  (cut: it is longer than a plan keeps)" if plan.get("task_cut") else ""
    lines.append("task:" + cut)
    lines.extend("  " + line for line in lines_of(str(plan.get("task") or "")))
    text = str(plan.get("text") or "")
    lines.append(f"plan, round {int(plan.get('round') or 0) + 1}:" if text else "plan: none yet")
    lines.extend("  " + line for line in lines_of(text))
    done = str(plan.get("done_when") or "").strip()
    lines.append("done when:" if done else "done when: the plan has no DONE WHEN list")
    lines.extend("  " + line for line in lines_of(done))
    if plan.get("points"):
        lines.append("points:")
    for point in plan.get("points") or []:
        lines.append(f"  point {point['id']} ({point_state(point)}): {point.get('text')}")
        if point.get("planner_reason"):
            lines.append(f"    planner: {point['planner_reason']}")
        if point.get("judge_reason"):
            lines.append(f"    judge: {point['judge_reason']}")
    if plan.get("verdicts"):
        lines.append("verdicts:")
    for entry in plan.get("verdicts") or []:
        lines.append("  " + plan_verdict_words(entry))
    return lines


def plan_verdict_words(entry: dict[str, Any]) -> str:
    round_no = int(entry.get("round") or 0) + 1
    if entry.get("verdict") == ev.VERDICT_NONE:
        return f"round {round_no}: no verdict: {entry.get('why')}"
    read = "read the code" if entry.get("read_code") else "did not read the code"
    then = PLAN_NEXT.get(str(entry.get("next")), "")
    return f"round {round_no}: {entry.get('verdict')}, {read}" + (f"; {then}" if then else "")


def point_state(point: dict[str, Any]) -> str:
    return planning.point_words(point)


def judge_words(setup: dict[str, Any]) -> str:
    who = "/".join(str(part) for part in (setup.get("harness"), setup.get("model")) if part)
    return f"{who}, up to {plural(setup.get('send_backs'), 'send-back')}"


def check_setup_words(setup: dict[str, Any]) -> str:
    """A check as it was asked for: the command and what goes with it."""
    bits = [
        f"up to {plural(setup.get('send_backs'), 'send-back')}",
        f"timeout {setup.get('timeout')} s",
    ]
    if setup.get("unsandboxed"):
        bits.append("no sandbox")
    if setup.get("network"):
        bits.append("network on")
    if setup.get("fixed"):
        bits.append("fixed: " + ", ".join(str(path) for path in setup["fixed"]))
    bounds = check_bounds(setup)
    if bounds:
        bits.append(f"its last number {bounds}")
    return f"{setup.get('command')}  ({'; '.join(bits)})"


def check_bounds(setup: dict[str, Any]) -> str:
    low, high = setup.get("at_least"), setup.get("at_most")
    if low is not None and high is not None:
        return f"between {low:g} and {high:g}"
    if low is not None:
        return f"at least {low:g}"
    if high is not None:
        return f"at most {high:g}"
    return ""


CHECK_NEXT = {
    "sent_back": "sent back to the worker",
    "judge": "on to the judge",
    "review": "over to you",
    "done": "nothing left to review",
    "permission": "over to you, with the refused calls",
}


def check_started_line(data: dict[str, Any]) -> str:
    if data.get("unsandboxed"):
        where = "no sandbox"
    else:
        where = f"sandbox: {data.get('sandbox') or 'none found'}"
    round_no = int(data.get("round") or 0) + 1
    return f"check     {data.get('command')}  (round {round_no}, {where})"


def check_result_words(data: dict[str, Any]) -> str:
    """How a check ended, in a few words."""
    result = data.get("result")
    seconds = f", {data['seconds']:.1f} s" if isinstance(data.get("seconds"), int | float) else ""
    number = f", number {data['number']:g}" if data.get("number") is not None else ""
    if result == "pass":
        return f"passed (exit 0{number}{seconds})"
    if result == "fail":
        return f"failed (exit {data.get('exit_code')}{number}{seconds})"
    if result == "timeout":
        return f"timed out{seconds}"
    if result == "no_number":
        return f"exit 0 but no number on its last line{seconds}"
    if result == "empty":
        return f"exit 0 but no test passed{seconds}"
    if result == "fixed_changed":
        return "not run: fixed paths changed: " + ", ".join(data.get("fixed_paths") or [])
    if result == "tampered":
        return protected_words(data.get("appeared") or [])
    if result == "error":
        return f"could not run: {data.get('why')}"
    if result == "cancelled":
        return "cancelled"
    if result == "interrupted":
        return f"interrupted: {data.get('why')}"
    return str(result)


def check_finished_line(data: dict[str, Any]) -> str:
    """A check's end: its result, what comes next, and the end of its output unless it passed."""
    line = f"check     {check_result_words(data)}"
    tests = data.get("tests")
    if isinstance(tests, dict):
        line += f"  [{checking.count_words(tests)}]"
    if data.get("unsandboxed"):
        line += "  (no sandbox)"
    then = CHECK_NEXT.get(str(data.get("next")), "")
    line += f"  ->  {then}" if then else ""
    if data.get("changed_paths"):
        line += "\n          changed by the check: " + ", ".join(data["changed_paths"][:10])
    output = str(data.get("output") or "")
    if data.get("result") != "pass" and output.strip():
        shown = lines_of(output)[-12:]
        line += "\n" + "\n".join("          | " + part for part in shown)
    return line


def verdict_line(data: dict[str, Any]) -> str:
    """One verdict: what the judge said, and what happens with the work next."""
    said = {ev.VERDICT_PASS: "pass", ev.VERDICT_REVISE: "revise"}.get(
        str(data.get("verdict")), "no verdict"
    )
    then = {
        "sent_back": "sent back to the worker",
        "review": "over to you",
        "done": "nothing left to review",
    }.get(str(data.get("next")), "")
    line = f"verdict   {said}" + (f" ({data['why']})" if data.get("why") else "")
    counted = judging.requirement_words(data.get("requirements"))
    line += f", {counted}" if counted else ""
    line += f"  ->  {then}" if then else ""
    notes = str(data.get("notes") or "").strip()
    if notes:
        line += "\n" + "\n".join("          " + part for part in lines_of(notes)[:12])
    return line


# Why a file that changed is only named, and what a folder's comparison is. The screen says the
# same words (reviewNotes in logic.js).
UNSHOWN_WHY = "too large, not readable, or a file that usually holds secrets"
PLAIN_FOLDER = (
    "note: this folder is not in git, so Elamness compares it with a copy of its own; "
    "installed packages and caches (node_modules, .venv) are left out"
)
NO_DIFF = (
    "note: git is missing here, or took too long with this folder, so there is no diff; "
    "a changed file is known by its size and time alone"
)
NOT_COMPARED = (
    "note: Elamness did not compare this folder before and after the run (it may hold too many "
    "files), so what changed in its files is not known"
)
DIFF_GONE = ", so this diff can no longer be shown"
STARTS_LATE = (
    " of the conversation: there is no copy of the folder from before it, so what changed "
    "earlier is not shown"
)


def diff_summary(found: dict[str, Any]) -> list[str]:
    """The files of a diff with their line counts, and what the diff leaves out."""
    files = found.get("files") or []
    lines = [f"{plural(len(files), 'file')} changed" + _counts(files)]
    for change in files:
        if change.get("added") is None:
            word = "not shown" if change.get("unshown") else "binary"
            lines.append(f"  {word:<12} {change['path']}")
        else:
            more = "  (not all of it)" if change.get("unshown") else ""
            lines.append(f"  +{change['added']:<5}-{change['deleted']:<5} {change['path']}{more}")
    lines.extend(review_notes(found))
    return lines


def review_notes(data: dict[str, Any]) -> list[str]:
    """What a person should know before trusting a diff as the whole story."""
    if data.get("copies_deleted_at"):
        return [f"note: {copies_deleted(data['copies_deleted_at'])}{DIFF_GONE}"]
    notes = []
    unshown = data.get("unshown") or []
    tree = data.get("tree", data.get("tree_after"))  # an item and a diff have one, a run the other
    no_diff = data.get("compared") is True and tree is None
    if no_diff:
        notes.append(NO_DIFF)
    elif unshown:
        notes.append(f"changed, but not in the diff: {_named(unshown)} ({UNSHOWN_WHY})")
    skipped = [path for path in data.get("skipped") or [] if path not in unshown]
    if skipped:
        notes.append(f"left out, too large: {', '.join(skipped)}")
    if data.get("compared") is False:
        notes.append(NOT_COMPARED)
    elif data.get("plain") and not no_diff:
        notes.append(PLAIN_FOLDER)
    others = len(data.get("shared_with") or [])
    if others:
        notes.append(
            f"note: {plural(others, 'other session')} ran in this folder during the run; "
            "the diff may include their changes"
        )
    drift = data.get("drift") or []
    if drift:
        notes.append(
            "note: changed in the folder between this conversation's runs, not by its agent: "
            + _named(drift)
        )
    if data.get("starts_at_run"):
        notes.append(f"note: this diff starts at run {data['starts_at_run']}{STARTS_LATE}")
    return notes


def copies_rule(days: int | None) -> str:
    """When the copies of folders are deleted."""
    if days is None:
        return "copies of folders are kept until you delete them"
    return f"copies of folders are deleted {plural(days, 'day')} after nothing needs them any more"


def needed_words(rows: Iterable[dict[str, Any]]) -> str:
    """Why conversations still need their copies: "2 waiting for you, 1 still running"."""
    return ", ".join(f"{n} {why}" for why, n in Counter(row["why"] for row in rows).most_common())


def copies_lines(found: dict[str, Any]) -> list[str]:
    """What `elam copies ls` says: each folder, and when what it takes will go."""
    rows = [
        [
            disk(one["bytes"]),
            str(one["conversations"]),
            str(len(one["needed"])),
            day(one["next_deletion"]) if one["next_deletion"] else "-",
            one["folder"],
        ]
        for one in found["folders"]
    ]
    lines = ["no copies of folders are kept"]
    if rows:
        headers = ["SIZE", "CONVERSATIONS", "STILL NEEDED", "NEXT DELETION", "FOLDER"]
        lines = [table(headers, rows), f"{disk(found['bytes'])} in all"]
        needed = needed_words(row for one in found["folders"] for row in one["needed"])
        if needed:
            lines[-1] += f"; still needed: {needed}"
    if found["other_bytes"]:
        lines.append(f"{disk(found['other_bytes'])} of it is of no conversation any more")
    lines.append(f"{copies_rule(found['days'])}; change it: elam copies keep DAYS")
    return lines


def copies_deleted_lines(found: dict[str, Any]) -> list[str]:
    """What `elam copies rm` says: what went, or would go, and what stays."""
    going, freed = len(found["deleted"]), disk(found["freed_bytes"])
    if not going and not found["freed_bytes"]:
        lines = ["nothing to delete" if found["kept"] else "no copies are kept there"]
    elif not going:
        verb = "would delete" if found["dry_run"] else "deleted"
        lines = [f"{verb} {freed} of no conversation any more"]
    elif found["dry_run"]:
        lines = [
            f"would delete the copies of {plural(going, 'conversation')} and free {freed}; "
            "their diffs could no longer be shown"
        ]
    else:
        lines = [
            f"deleted the copies of {plural(going, 'conversation')}, which freed {freed}; "
            "their diffs can no longer be shown"
        ]
    if found["kept"]:
        lines.append(f"kept: {needed_words(found['kept'])}")
    if found["unfinished"]:
        lines.append(
            f"not finished in {', '.join(found['unfinished'])}; Elamness goes on with it by itself"
        )
    return lines


def _named(paths: list[str]) -> str:
    """The first of these paths, and how many more there are."""
    return ", ".join(paths[:10]) + (f" and {len(paths) - 10} more" if len(paths) > 10 else "")


def effect_lines(effects: list[dict[str, Any]], total: int | None = None) -> list[str]:
    """Commands and calls that may have changed something the diff does not show."""
    marks = {True: "ok    ", False: "failed", None: "?     "}
    lines = [
        f"  {marks.get(effect.get('ok'), '?     ')}  {effect.get('what')}" for effect in effects
    ]
    if total and total > len(effects):
        lines.append(f"  and {total - len(effects)} more; see: elam log")
    return lines


def _counts(files: list[dict[str, Any]]) -> str:
    known = [change for change in files if change.get("added") is not None]
    if not known:
        return ""
    added = sum(change["added"] for change in known)
    deleted = sum(change["deleted"] for change in known)
    return f", +{added} -{deleted}"


def _moment(stamp: Any) -> datetime | None:
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        found = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=UTC)


def until(moment: datetime, now: datetime) -> str:
    """ "2d 3h", "1h 10m" or "5m" from now to a later moment; "now" when it has come."""
    seconds = int((moment - now).total_seconds())
    if seconds < 60:
        return "now"
    days, hours, minutes = seconds // 86400, seconds % 86400 // 3600, seconds % 3600 // 60
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


def usage_lines(readings: list[dict[str, Any]], now: datetime | None = None) -> list[str]:
    """One line per agent plan for `elam status`: each window's use, its pace and its reset,
    and when a spent agent can work again (the later reset when two windows are used up)."""
    now = now or datetime.now(UTC)
    found = []
    for reading in readings:
        parts, spent = [], []
        for window in reading.get("windows") or []:
            used, name = window.get("used"), str(window.get("name") or "?")
            if not isinstance(used, int | float):
                continue
            resets, read = _moment(window.get("resets_at")), _moment(reading.get("read_at"))
            if resets is not None and resets <= now and not (read and read >= resets):
                parts.append(f"{name} reset since this reading")
                continue
            words = [f"{name} {round(used * 100)}%"]
            pace = window.get("pace") or {}
            if pace.get("verdict") == "on_pace":
                words.append("on pace")
            elif pace.get("verdict") == "ahead":
                empty = _moment(pace.get("empty_at"))
                left = until(empty, now) if empty else "now"
                words.append(
                    "ahead of pace, may be used up already"
                    if left == "now"
                    else f"ahead of pace, used up in {left}"
                )
            if resets is not None:
                words.append(f"resets in {until(resets, now)}")
            if used >= 1 and resets is not None:
                spent.append((resets, name))
            parts.append(", ".join(words))
        if not parts:
            continue
        line = (
            f"{AGENT_NAMES.get(str(reading.get('harness')), reading.get('harness'))}  "
            + "; ".join(parts)
        )
        if reading.get("read_at"):
            line += f"  (read {age(str(reading['read_at']), now)} ago)"
        found.append(line)
        if spent:
            resets, name = max(spent)
            who = AGENT_NAMES.get(str(reading.get("harness")), str(reading.get("harness")))
            later = f" ({name})" if len(spent) > 1 else ""
            found.append(f"{who}  used up for {until(resets, now)}{later}")
    return found


def limits_line(data: dict[str, Any], now: datetime | None = None) -> str | None:
    """Plan limits as the agent itself reported them. Quiet unless there is a warning and,
    given `now`, once the window has reset: what is used of the new one is not known."""
    status = data.get("status")
    if status in (None, "allowed"):
        return None
    resets = _moment(data.get("resets_at"))
    if now is not None and resets is not None and resets <= now:
        return None
    agent = AGENT_NAMES.get(str(data.get("harness")), data.get("harness") or "the agent")
    window = PLAN_WINDOWS.get(str(data.get("window")), f"{data.get('window') or 'current'} window")
    used = data.get("utilization")
    if status == "rejected":
        said = f"the {window} is used up"
    elif isinstance(used, int | float):
        said = f"{round(used * 100)}% of the {window} used"
    elif status == "allowed_warning":
        said = f"the {window} is nearly used up"
    else:
        said = f"{status} ({window})"
    when = local_clock(data.get("resets_at"))
    return f"{agent}'s plan: {said}" + (f", resets {when}" if when else "")


def held_lines(opened: dict[str, Any]) -> str:
    """Under a held run's item: what to do, and when Elamness retries it by itself."""
    held = opened.get("data") or {}
    if opened.get("kind") != "failed" or not failures.is_provider(held.get("failure")):
        return ""
    lines = str(opened.get("detail") or "").splitlines()[:1]
    when = local_clock(held.get("retry_at"))
    if when:
        lines.append(f"retries by itself at {when}")
    elif held.get("retry_when_back"):
        lines.append(f"retries by itself once a run on {held.get('harness')} works again")
    if held.get("retry"):
        lines.append(f"retry now: elam approve {opened.get('item_id')}")
    return "".join(f"\n  {line}" for line in lines)


def local_clock(stamp: Any) -> str | None:
    """An ISO time as this computer's clock says it: 4:01 PM, or Dec 17 4:01 PM."""
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    local = moment.astimezone()
    clock = local.strftime("%I:%M %p").lstrip("0")
    if local.date() != datetime.now().astimezone().date():
        clock = f"{local.strftime('%b')} {local.day} {clock}"
    return clock


def memory_words(peak: int | None) -> str | None:
    """A run's peak memory. "about", since memory its programs share is counted for each,
    and a peak between two looks is missed."""
    if not peak:
        return None
    mb = peak / 1024**2
    return f"about {mb / 1024:.1f} GB" if mb >= 1000 else f"about {max(mb, 1):.0f} MB"


def _finished_line(data: dict[str, Any]) -> str:
    if not data.get("ok"):
        said = short(data.get("error") or data.get("result") or "", 400)
        failure = failures.failure_of(data.get("failure"))
        if failure is None:
            return f"failed: {said}"
        name = failures.LABELS[failure["class"]]
        if failure["class"] in failures.PROVIDER:
            return f"stopped by the provider: {name}" + (f" ({said})" if said else "")
        return f"failed: {name}" + (f" ({said})" if said else "")
    bits = []
    if data.get("num_turns") is not None:
        bits.append(plural(data["num_turns"], "turn"))
    if data.get("changed_files") is not None:
        bits.append(plural(data["changed_files"], "changed file"))
    elif "changed_files" in data:
        bits.append("changed files not known")
    if data.get("effects_total"):
        bits.append(f"{plural(data['effects_total'], 'command')} outside the diff")
    if data.get("denials"):
        bits.append(plural(data["denials"], "refused call"))
    if data.get("cost_usd") is not None:
        bits.append(_finished_cost(data))
    return "finished" + ("  " + ", ".join(bits) if bits else "")


def _finished_cost(data: dict[str, Any]) -> str:
    """The run's cost as reported; a total for the whole conversation is said to be one."""
    total = f"${data['cost_usd']:.4f}"
    if data.get("cost_covers") != "conversation":
        return f"{total} at API prices, as reported"
    own = data.get("cost_run_usd")
    if isinstance(own, int | float) and not isinstance(own, bool):
        return (
            f"${own:.4f} this run at API prices, as reported ({total} for the conversation so far)"
        )
    return f"{total} at API prices for the conversation so far, as reported (this run not known)"


# ------------------------------------------------- connection, calls and estimates

FIRST_PARTY = "firstParty"


def money(value: float) -> str:
    """Dollars, with enough places that a small call does not read as nothing."""
    return f"${value:.4f}" if abs(value) >= 0.01 else f"${value:.6f}"


def connected_words(harness: str | None, data: dict[str, Any]) -> str:
    """How a session is connected: the agent program, its version, and how it is billed.

    Only what the agent itself said: a billing it did not report is said to be not
    reported, never taken for a subscription.
    """
    name = str(harness or "agent")
    if data.get("harness_version"):
        name += f" {data['harness_version']}"
    billing, source = data.get("billing"), data.get("billing_source")
    if billing == "subscription":
        if harness == "codex":
            return f"{name}, on a ChatGPT plan"
        return f"{name}, on your own sign-in (no API key)"
    if billing == "api_key":
        if harness == "codex" or not source:
            return f"{name}, on an API key"
        return f"{name}, on an API key ({source})"
    return f"{name}, billing not reported"


def tokens_words(tokens: dict[str, Any]) -> str:
    """Tokens in, with how many came from or went to the cache, and tokens out."""
    read = int(tokens.get("cache_read") or 0)
    write = int(tokens.get("cache_write") or 0)
    taken = int(tokens.get("input") or 0) + read + write
    return (
        f"{taken} tokens in ({read} read from cache, {write} written to cache), "
        f"{int(tokens.get('output') or 0)} tokens out"
    )


def calls_line(session: dict[str, Any]) -> str | None:
    """How many model calls a session made and what they used, or None with no call."""
    calls = int(session.get("calls") or 0)
    if not calls:
        return None
    return f"{plural(calls, 'model call')}, {tokens_words(session.get('tokens') or {})}"


def price_list(harness: Any) -> str:
    """Whose list prices a run's calls are estimated at: OpenAI's for the models Codex runs."""
    return "OpenAI's" if harness == "codex" else "Anthropic's"


def estimate_line(session: dict[str, Any]) -> str | None:
    """Elamness's own estimate for a session, always named as one, with its price date.

    When a call never reported its final count or has no price, there is no estimate and
    no comparison with what the agent reported: only how many calls are missing.
    """
    calls = int(session.get("calls") or 0)
    if not calls:
        return None
    maker = price_list(session.get("harness"))
    dated = f"{maker} list prices of {session.get('prices_as_of') or 'an unknown date'}"
    not_final = int(session.get("calls_not_final") or 0)
    unpriced = int(session.get("calls_unpriced") or 0)
    estimate = session.get("cost_estimate_usd")
    if unpriced or estimate is None:
        why = []
        if not_final:
            why.append(f"{not_final} of {plural(calls, 'call')} never reported a final count")
        others = max(unpriced - not_final, 0)
        if others:
            has = "has" if others == 1 else "have"
            why.append(f"{others} of {plural(calls, 'call')} {has} no price at {dated}")
        line = "no estimate: " + ("; ".join(why) or "not known")
    else:
        line = f"{money(estimate)} estimated at {dated}"
        # Compared with what the agent reported for this run alone, when that is known.
        reported = run_reported(session)
        if reported is not None:
            line += f"; reported by the agent for this run: {money(reported)}"
    provider = session.get("provider")
    if provider and provider != FIRST_PARTY:
        line += f"; an estimate uses {maker} own list prices, and {provider} served these calls"
    if session.get("billing") == "subscription":
        line += "; on a sign-in nothing is charged per call"
    return line


def continues(session: dict[str, Any]) -> bool:
    """True when the agent's reported total covers the whole conversation so far."""
    covers = session.get("cost_covers") or session.get("reported_covers")
    return covers == "conversation"


def run_reported(session: dict[str, Any]) -> float | None:
    """The agent's figure for this run alone: its total, or the run's part of it."""
    value = session.get("cost_run_usd") if continues(session) else session.get("cost_usd")
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def reported_words(cost: float, session: dict[str, Any]) -> str:
    """The agent's own cost figure, labelled as reported, and for what it covers."""
    if not continues(session):
        return f"{money(cost)} at API prices, as reported by the agent"
    words = f"{money(cost)} at API prices for the conversation so far, as reported by the agent"
    own = run_reported(session)
    if own is None:
        return words + "; this run's own cost is not known"
    return words + f"; this run: {money(own)}"


CALL_HEADERS = ["CALL", "MODEL", "INPUT", "CACHE READ", "CACHE WRITE", "OUTPUT"]


def _count(value: Any) -> str:
    return "-" if value is None else str(value)


def call_cells(call: dict[str, Any]) -> list[str]:
    """One model call as a row: what it used, and its estimate or "-" when there is none."""
    output = _count(call.get("output_tokens"))
    if call.get("final") is not True:
        output += " (not final)"
    cost = call.get("cost_usd")
    return [
        _count(call.get("call")),
        str(call.get("model") or "-"),
        _count(call.get("input_tokens")),
        _count(call.get("cache_read_input_tokens")),
        _count(call.get("cache_creation_input_tokens")),
        output,
        "-" if cost is None else money(cost),
    ]


def calls_lines(found: dict[str, Any]) -> list[str]:
    """`elam calls`: each model call, the totals, and what the agent reported for the run."""
    totals = found.get("totals") or {}
    lines = [f"connected: {connected_words(found.get('harness'), found)}"]
    calls = found.get("calls") or []
    if calls:
        dated = f"ESTIMATE AT {found.get('prices_as_of')} PRICES"
        lines.append(table([*CALL_HEADERS, dated], [call_cells(call) for call in calls]))
    else:
        lines.append("no model calls recorded for this session")
    summary = {**totals, "prices_as_of": found.get("prices_as_of")}
    summary.update(
        harness=found.get("harness"),
        billing=found.get("billing"),
        provider=found.get("provider"),
        reported_covers=found.get("reported_covers"),
        cost_usd=(found.get("reported") or {}).get("cost_usd"),
        cost_run_usd=(found.get("reported") or {}).get("cost_run_usd"),
    )
    reported = (found.get("reported") or {}).get("cost_usd")
    if calls:
        lines.append(f"total: {calls_line(summary)}")
        lines.append(f"estimate: {estimate_line(summary)}")
    if reported is None:
        lines.append("reported: the agent reported no cost")
    else:
        lines.append(f"reported: {reported_words(reported, summary)}")
    return lines


def usage_line(data: dict[str, Any]) -> str:
    """One model call as `elam run` shows it, on an API key."""
    tokens = {
        "input": data.get("input_tokens"),
        "output": data.get("output_tokens"),
        "cache_read": data.get("cache_read_input_tokens"),
        "cache_write": data.get("cache_creation_input_tokens"),
    }
    line = f"call {data.get('call')}  {data.get('model') or '-'}  {tokens_words(tokens)}"
    if data.get("final") is not True:
        line += " (not final)"
    cost = data.get("cost_usd")
    if cost is None:
        return line + ", no estimate"
    return line + f", {money(cost)} estimated at the list prices of {data.get('prices_as_of')}"


# ---------------------------------------------------------------- scorecard

AGENT_HEADERS = [
    "AGENT",
    "CONVERSATIONS",
    "RUNS",
    "OPEN",
    "STOPPED",
    "ACCEPTED",
    "FIRST TIME",
    "SENT BACK",
    "CHECK: FIRST",
    "LATER",
    "NOT PASSED",
    "REFUSED",
    "COST",
    "TIME",
]
JUDGE_HEADERS = ["JUDGE", "VERDICTS", "PUT TO YOU", "AGREED WITH YOU", "COST"]
SCORE_NOTES = [
    "Cost is what each agent reported, at API prices; a subscription is not billed per run.",
    "Agreement counts only the verdicts put before you that you then decided.",
    "Solved means the attempt passed the task's check, its judge, or both when it had both.",
    "Stopped means its provider stopped the newest run (signed out, plan limit, no credits);"
    " it is left out of OPEN, ACCEPTED and SOLVED.",
]


def of(count: int, total: int) -> str:
    """A count out of a total, "3 of 4", or "-" when there is nothing to count."""
    return f"{count} of {total}" if total else "-"


def cost_words(row: dict[str, Any], runs: int) -> str:
    """What the runs cost as their agents reported it, saying when some did not."""
    if row.get("cost_usd") is None:
        return "-"
    words = f"${row['cost_usd']:.4f}"
    if row.get("cost_runs", 0) < runs:
        words += f" ({row.get('cost_runs', 0)} of {runs} runs)"
    return words


def duration(seconds: float, timed: int) -> str:
    """A length of time in its two largest units, or "-" when no run has ended."""
    if not timed:
        return "-"
    whole = int(round(seconds))
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def not_passed_words(row: dict[str, Any]) -> str:
    """Conversations whose check never passed, saying how many of those are not failures
    of the work: the check gave no result, or it still runs."""
    words = of(row["check_not_passed"], row["checked"])
    apart = []
    if row.get("check_no_result"):
        apart.append(f"{row['check_no_result']} no result")
    if row.get("check_pending"):
        apart.append(f"{row['check_pending']} running")
    return f"{words} ({', '.join(apart)})" if apart else words


TASK_AGENT_HEADERS = [
    "AGENT",
    "ATTEMPTS",
    "SOLVED",
    "FIRST TRY",
    "FAILED",
    "NO RESULT",
    "STOPPED",
    "NOT STARTED",
    "RUNNING",
]
PAIR_HEADERS = ["A", "B", "TASKS", "BOTH", "A ONLY", "B ONLY", "NEITHER", "NO RESULT", "YOU KEPT"]


def task_agent_cells(row: dict[str, Any]) -> list[str]:
    """One agent over every attempt tasks scheduled for it, started or not."""
    return [
        who(row) or "-",
        str(row["scheduled"]),
        of(row["solved"], row["scheduled"] - (row.get("provider") or 0)),
        of(row["solved_first_try"], row["solved"]),
        str(row["failed"]),
        str(row["no_result"]),
        str(row.get("provider") or 0),
        str(row["not_started"]),
        str(row["pending"]),
    ]


def pair_cells(row: dict[str, Any]) -> list[str]:
    """Two agents on the tasks both were given."""
    kept = f"A {row['chose_a']}, B {row['chose_b']}" if row["both"] else "-"
    return [
        who(row["a"]) or "-",
        who(row["b"]) or "-",
        str(row["tasks"]),
        str(row["both"]),
        str(row["a_only"]),
        str(row["b_only"]),
        str(row["neither"]),
        str(row["no_result"] + row["pending"]),
        kept,
    ]


def agent_cells(row: dict[str, Any]) -> list[str]:
    """One agent's row in a folder's scorecard."""
    return [
        who(row) or "-",
        str(row["conversations"]),
        str(row["runs"]),
        str(row["open"]),
        str(row.get("provider") or 0),
        of(row["accepted"], row["closed"]),
        of(row["accepted_first_time"], row["accepted"]),
        str(row["sent_back"]),
        of(row["check_passed_first"], row["checked"]),
        of(row["check_passed_later"], row["checked"]),
        not_passed_words(row),
        str(row["refused"]),
        cost_words(row, row["runs"]),
        duration(row["seconds"], row["timed_runs"]),
    ]


def judge_cells(row: dict[str, Any]) -> list[str]:
    """One judge's row in a folder's scorecard."""
    verdicts = str(row["verdicts"])
    if row.get("unread"):
        verdicts += f" (+{row['unread']} unreadable)"
    return [
        who(row) or "-",
        verdicts,
        str(row["shown"]),
        of(row["agreed"], row["decided"]),
        cost_words(row, row["sessions"]),
    ]


def score_lines(card: dict[str, Any]) -> list[str]:
    """The scorecard as a person reads it: per folder, the agents, the judges and what
    planning cost."""
    lines: list[str] = []
    for found in card.get("folders") or []:
        if lines:
            lines.append("")
        lines.append(f"folder {found['folder']}")
        if found["agents"]:
            lines.append(table(AGENT_HEADERS, [agent_cells(row) for row in found["agents"]]))
        else:
            lines.append("no worker conversations")
        if found["judges"]:
            lines.append("")
            lines.append(table(JUDGE_HEADERS, [judge_cells(row) for row in found["judges"]]))
        graded = [
            row for row in found.get("task_agents") or [] if row["scheduled"] > row["ungraded"]
        ]
        if graded:
            lines.append("")
            lines.append("tasks with a check or a judge, every attempt scheduled:")
            lines.append(table(TASK_AGENT_HEADERS, [task_agent_cells(row) for row in graded]))
        if found.get("pairs"):
            lines.append("")
            lines.append("head to head, on the tasks both were given:")
            lines.append(table(PAIR_HEADERS, [pair_cells(row) for row in found["pairs"]]))
        planning = found.get("planning") or {}
        if planning.get("cost_usd"):
            lines.append("")
            lines.append(
                f"planners and plan judges: {cost_words(planning, planning['sessions'])} "
                f"over {plural(planning['sessions'], 'session')}"
            )
    if lines:
        lines.append("")
        lines.extend(SCORE_NOTES)
    return lines


# --------------------------------------------------------------------- tasks

TASK_HEADERS = [
    "#",
    "AGENT",
    "STATE",
    "CHECK",
    "JUDGE",
    "SEND-BACKS",
    "FILES",
    "REFUSED",
    "COST",
    "TIME",
    "ITEM",
]


def task_check_words(row: dict[str, Any]) -> str:
    """An attempt's newest check: its result, with the number it read when there is one."""
    check = row.get("check")
    if not check:
        return "-"
    words = str(check.get("result"))
    if isinstance(check.get("number"), int | float):
        words += f" ({check['number']:g})"
    return words


def task_files_words(row: dict[str, Any]) -> str:
    """Files an attempt changed since it was last accepted, with lines added and removed."""
    if row.get("files") is None:
        return "-"
    counts = ""
    if row.get("added") is not None:
        counts = f" +{row['added']} -{row['deleted']}"
    return f"{row['files']}{counts}"


def task_judge_words(row: dict[str, Any]) -> str:
    """The judge's verdict on an attempt, with how much of the task it found done."""
    found = row.get("requirements")
    counted = f" ({found['met']} of {found['total']} met)" if found else ""
    return str(row.get("judge") or "-") + counted


def task_agent(row: dict[str, Any]) -> str:
    return str(row.get("harness") or "-") + (f"/{row['model']}" if row.get("model") else "")


def task_cost_words(row: dict[str, Any]) -> str:
    """What an attempt's runs cost, each run counted once, saying when some have no cost."""
    if row.get("cost_usd") is None:
        return "-"
    words = f"${row['cost_usd']:.4f}"
    counted, runs = row.get("cost_runs"), row.get("runs_counted")
    if isinstance(counted, int) and isinstance(runs, int) and counted < runs:
        words += f" ({counted} of {runs} runs)"
    return words


def task_cells(row: dict[str, Any]) -> list[str]:
    """One attempt's row in a task's comparison."""
    item = row.get("item") or {}
    seconds = row.get("seconds")
    return [
        str(row.get("number")),
        task_agent(row),
        str(row.get("state")),
        task_check_words(row),
        task_judge_words(row),
        str(row.get("send_backs") or 0),
        task_files_words(row),
        str(row.get("refused") or 0),
        task_cost_words(row),
        duration(float(seconds or 0), 1 if seconds is not None else 0),
        f"{item['kind']} {item['id']}" if item else "-",
    ]


def task_status(task: dict[str, Any]) -> str:
    """Where a task stands: working, settled, or closed with what was chosen."""
    if task.get("status") == "closed":
        if task.get("outcome") == "accepted":
            return f"closed: attempt {task.get('chosen')} accepted"
        return f"closed: {task.get('outcome')}"
    return "settled" if task.get("settled") else "working"


def task_lines(task: dict[str, Any]) -> list[str]:
    """A task's comparison as a person reads it: the table, then where each attempt is."""
    rows = task.get("attempts") or []
    lines = [table(TASK_HEADERS, [task_cells(row) for row in rows])]
    for row in rows:
        if row.get("session_id"):
            where = f"in {row['workspace']}" if row.get("workspace") else ""
            branch = f" (branch {row['branch']})" if row.get("branch") else ""
            lines.append(
                f"attempt {row['number']}: session {row.get('latest_session_id')} {where}{branch}"
            )
        if row.get("error"):
            lines.append(f"attempt {row['number']}: {short(row['error'], 300)}")
    return lines


def comparison_lines(rows: list[dict[str, Any]]) -> list[str]:
    """The comparison as plain lines, one per attempt, for a task item's detail."""
    lines = []
    for row in rows:
        cells = task_cells(row)
        bits = [
            f"attempt {cells[0]}: {cells[1]}, {cells[2]}",
            f"check {cells[3]}",
            f"judge {cells[4]}",
            f"send-backs {cells[5]}",
            f"files {cells[6]}",
            f"refused {cells[7]}",
            f"cost {cells[8]}",
            f"time {cells[9]}",
        ]
        if row.get("item"):
            bits.append(f"item {cells[10]}")
        if row.get("error"):
            bits.append(f"error: {short(row['error'], 200)}")
        lines.append("; ".join(bits))
    return lines


# ------------------------------------------------------------------ landings

LANDING_CHECK_WORDS = {
    "none": "the conversation has no check",
    "skipped": "not run, as asked (--no-check)",
    "already_passed": "already passed on this tree",
    "pass": "passed on the result",
}
LANDING_STATE_WORDS = {
    "queued": "queued",
    "running": "running",
    "landed": "landed",
    "nothing": "nothing to land",
    "conflict": "conflict",
    "check_failed": "check failed",
    "target_moved": "target moved",
    "blocked": "git would not fast-forward the checkout",
    "error": "error",
    "interrupted": "interrupted",
    "cancelled": "cancelled",
}


def sha(value: Any) -> str:
    return str(value)[:12] if value else "-"


def landing_how(landing: dict[str, Any]) -> str:
    return "a merge" if landing.get("merged") else "a fast-forward"


def landing_event_line(kind: str, data: dict[str, Any]) -> str:
    """One line for a landing's own events, as `elam log` and `elam land` print them."""
    name = f"landing {data.get('landing_id')}"
    if kind == ev.LANDING_REQUESTED:
        return f"{name}  asked: onto {data.get('onto')} at {sha(data.get('tip'))}"
    if kind == ev.LANDING_STARTED:
        return f"{name}  started: {sha(data.get('tip'))} is the tip, building on " + sha(
            data.get("parent")
        )
    if kind == ev.LANDING_PREPARED:
        how = "a merge" if data.get("merged") else "a fast-forward"
        check = LANDING_CHECK_WORDS.get(str(data.get("check_result")), data.get("check_result"))
        return f"{name}  ready: {how} to {sha(data.get('result'))}; check: {check}"
    outcome = str(data.get("outcome"))
    line = f"{name}  {LANDING_STATE_WORDS.get(outcome, outcome)}"
    if data.get("why"):
        line += f": {short(data['why'], 400)}"
    for path in (data.get("paths") or [])[:20]:
        line += f"\n  {short(path, 300)}"
    return line


def landing_words(landing: dict[str, Any]) -> str:
    """A landing in a few words, for `elam show` and the list."""
    state = str(landing.get("status"))
    words = (
        f"{landing.get('id')} {LANDING_STATE_WORDS.get(state, state)}, onto {landing.get('onto')}"
    )
    if state == "landed":
        words += f" ({landing_how(landing)} to {sha(landing.get('tip_after'))})"
    elif state == "queued" and landing.get("position"):
        words += f" ({landing['position']} ahead of it)"
    return words


def landing_result_line(landing: dict[str, Any]) -> str:
    """The last line `elam land` prints: where the branch is now, or why it did not move."""
    state = str(landing.get("status"))
    onto, root = landing.get("onto"), landing.get("root_id")
    if state == "landed":
        return (
            f"landed: {onto} {sha(landing.get('tip'))} -> {sha(landing.get('tip_after'))}, "
            f"{landing_how(landing)}"
        )
    if state == "nothing":
        return f"nothing to land: {onto} already holds this work; it stays at " + sha(
            landing.get("tip_after") or landing.get("tip") or landing.get("tip_asked")
        )
    next_step = {
        "conflict": "merge it by hand, or land onto another branch with --onto",
        "check_failed": f"see the output with: elam landings {landing.get('id')}; or land "
        f"without the check: elam land {root} --no-check",
        "blocked": "see what git said; most often, commit or put away the changes it names, "
        f"then: elam land {root}",
        "cancelled": f"land again when you want to: elam land {root}",
    }.get(state, f"land again: elam land {root}")
    why = short(landing.get("why") or LANDING_STATE_WORDS.get(state, state), 300)
    return f"did not land ({LANDING_STATE_WORDS.get(state, state)}): {why}; next: {next_step}"


def landing_lines(landing: dict[str, Any]) -> list[str]:
    """One landing in full, for `elam landings LANDING`."""
    state = str(landing.get("status"))
    fields = [
        ("landing", landing.get("id")),
        ("status", LANDING_STATE_WORDS.get(state, state)),
        ("conversation", landing.get("root_id")),
        ("task", landing.get("task_id")),
        ("workspace", landing.get("workspace_id")),
        ("repository", landing.get("repo")),
        ("onto", landing.get("onto")),
        ("accepted", f"tree {sha(landing.get('tree'))} in {landing.get('item_id')}"),
        ("tip when asked", sha(landing.get("tip_asked"))),
        ("tip at start", sha(landing.get("tip")) if landing.get("tip") else None),
        ("builds on", sha(landing.get("parent")) if landing.get("parent") else None),
        ("commit", sha(landing.get("commit")) if landing.get("commit") else None),
        (
            "result",
            f"{sha(landing.get('result'))}, {landing_how(landing)}"
            if landing.get("result")
            else None,
        ),
        ("check", _landing_check(landing)),
        ("tip after", sha(landing.get("tip_after")) if landing.get("tip_after") else None),
        ("message", short(landing.get("message"), 200) if landing.get("message") else None),
        ("why", short(landing.get("why"), 600) if landing.get("why") else None),
        ("asked", landing.get("created_at")),
        ("ended", landing.get("finished_at")),
    ]
    lines = [f"{name + ':':16}{value}" for name, value in fields if value is not None]
    if landing.get("later_runs"):
        later = landing["later_runs"]
        lines.append(f"note: {plural(later, 'later run')} {is_are(later)} not part of it")
    if landing.get("paths"):
        lines.append(f"paths ({len(landing['paths'])}):")
        lines += [f"  {short(path, 300)}" for path in landing["paths"]]
    if landing.get("git_lines"):
        lines.append("git said:")
        lines += [f"  {short(line, 300)}" for line in landing["git_lines"]]
    if landing.get("check_output"):
        lines.append("the end of the check's output:")
        lines += ["  " + line for line in lines_of(str(landing["check_output"]))[-40:]]
    return lines


def _landing_check(landing: dict[str, Any]) -> str | None:
    found = landing.get("check_result")
    if not landing.get("check"):
        return "not run, as asked (--no-check)"
    if found is None:
        return None
    words = LANDING_CHECK_WORDS.get(str(found), str(found))
    if landing.get("check_exit_code") is not None and found != "pass":
        words += f" (exit status {landing['check_exit_code']})"
    return words
