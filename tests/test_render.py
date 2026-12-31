from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from elamness import events as ev
from elamness import render, words


def _event(kind: str, **data: object) -> dict[str, object]:
    return {"type": kind, "session_id": "ses_a", "data": data}


def test_peak_memory_reads_as_an_estimate_and_is_never_zero() -> None:
    assert render.memory_words(None) is None
    assert render.memory_words(0) is None
    assert render.memory_words(300 * 1024**2) == "about 300 MB"
    assert render.memory_words(1536 * 1024**2) == "about 1.5 GB"


def test_short_keeps_one_line_within_the_limit() -> None:
    assert render.short("a\n  b\tc") == "a b c"
    assert render.short({"command": "ls"}) == '{"command": "ls"}'
    cut = render.short("x" * 500, limit=20)
    assert len(cut) == 20 and cut.endswith("...")


def test_age_uses_the_largest_unit() -> None:
    now = datetime(2026, 1, 2, 12, 0, 0, tzinfo=UTC)
    assert render.age("2026-01-02T11:59:30.000Z", now) == "30s"
    assert render.age("2026-01-02T11:15:00.000Z", now) == "45m"
    assert render.age("2026-01-02T07:00:00.000Z", now) == "5h"
    assert render.age("2025-12-30T12:00:00.000Z", now) == "3d"
    assert render.age("not a time", now) == "?"


def test_table_pads_columns() -> None:
    assert render.table(["A", "LONGER"], [["xyz", "1"], ["x", "22"]]).splitlines() == [
        "A    LONGER",
        "xyz  1",
        "x    22",
    ]


def test_each_kind_of_event_reads_as_a_line() -> None:
    assert render.event_line(_event(ev.SESSION_MESSAGE, text="one\ntwo")) == "  one\n  two"
    assert render.event_line(_event(ev.SESSION_TOOL_CALL, name="Bash", input={"command": "ls"}))
    assert render.event_line(_event(ev.SESSION_TOOL_RESULT, content="ok", is_error=False)) is None
    assert "tool error" in (
        render.event_line(_event(ev.SESSION_TOOL_RESULT, content="boom", is_error=True)) or ""
    )
    assert render.event_line(_event(ev.SESSION_CANCELLED)) == "cancelled"
    assert render.event_line(_event(ev.SESSION_FAILED, error="it broke")) == "failed: it broke"
    assert render.event_line({"type": "something.new", "data": {}}) is None


def test_the_finished_line_sums_the_run_up() -> None:
    line = render.event_line(
        _event(
            ev.SESSION_FINISHED,
            ok=True,
            num_turns=4,
            changed_files=2,
            denials=1,
            cost_usd=0.1234,
        )
    )
    assert line == (
        "finished  4 turns, 2 changed files, 1 refused call, $0.1234 at API prices, as reported"
    )
    assert render.event_line(_event(ev.SESSION_FINISHED, ok=False, error="no")) == "failed: no"


def test_plan_limits_only_speak_up_for_warnings() -> None:
    assert render.limits_line({"harness": "claude", "status": "allowed"}) is None
    said = {
        "harness": "claude",
        "status": "allowed_warning",
        "window": "seven_day",
        "utilization": 0.88,
        "resets_at": "2026-01-06T23:00:00Z",
    }
    when = render.local_clock("2026-01-06T23:00:00Z")
    line = f"Claude's plan: 88% of the weekly window used, resets {when}"
    assert render.limits_line(said) == line
    spent = {**said, "status": "rejected", "window": "five_hour"}
    assert render.limits_line(spent) == (
        f"Claude's plan: the 5-hour window is used up, resets {when}"
    )
    bare = {"harness": "new", "status": "allowed_warning"}
    assert render.limits_line(bare) == "new's plan: the current window is nearly used up"
    assert render.limits_line({**bare, "status": "odd", "window": "month"}) == (
        "new's plan: odd (month window)"
    )

    # Asked about now, a report ends with its window. In a run's own history it stays.
    before = datetime(2026, 1, 6, 22, 59, tzinfo=UTC)
    assert render.limits_line(said, before) == line
    assert render.limits_line(said, before + timedelta(minutes=1)) is None
    assert render.limits_line(bare, before) is not None, "no reset time was reported"


def test_a_diff_summary_lists_files_and_what_the_diff_leaves_out() -> None:
    found = {
        "files": [
            {"path": "a.py", "added": 3, "deleted": 1},
            {"path": "logo.png", "added": None, "deleted": None},
        ],
        "skipped": ["big.bin"],
        "shared_with": ["ses_other"],
        "drift": [f"f{n}.txt" for n in range(12)],
        "compared": True,
        "tree": "abc",
    }
    lines = render.diff_summary(found)
    assert lines[0] == "2 files changed, +3 -1"
    assert lines[1] == "  +3    -1     a.py"
    assert lines[2] == "  binary       logo.png"
    assert lines[3] == "left out, too large: big.bin"
    assert lines[4].startswith("note: 1 other session ran in this folder during the run")
    assert lines[5].startswith("note: changed in the folder between this conversation's runs")
    assert lines[5].endswith("f9.txt and 2 more")
    assert render.diff_summary({"files": []}) == ["0 files changed"]


def test_a_diff_summary_names_changes_it_does_not_show() -> None:
    found = {
        "files": [
            {"path": "data.csv", "added": 2, "deleted": 0, "unshown": True},
            {"path": "new.bin", "added": None, "deleted": None, "unshown": True},
        ],
        "unshown": ["data.csv", "new.bin"],
        "skipped": ["new.bin", "old.bin"],
        "plain": True,
    }
    assert render.diff_summary(found) == [
        "2 files changed, +2 -0",
        "  +2    -0     data.csv  (not all of it)",
        "  not shown    new.bin",
        "changed, but not in the diff: data.csv, new.bin "
        "(too large, not readable, or a file that usually holds secrets)",
        "left out, too large: old.bin",
        render.PLAIN_FOLDER,
    ]
    assert render.review_notes({"compared": False, "plain": False}) == [render.NOT_COMPARED]
    # Without git, for a review item and for a run; a run that goes on has nothing to say yet.
    for none in ({"tree": None}, {"tree_after": None}):
        data = {**none, "compared": True, "plain": True, "unshown": ["a"]}
        assert render.review_notes(data) == [render.NO_DIFF]
    assert render.review_notes({"tree_after": None, "compared": None}) == []


def test_a_run_whose_changes_are_not_known_says_so_when_it_ends() -> None:
    def said(**data: Any) -> str:
        return render._finished_line({"ok": True, **data})

    assert said(changed_files=None) == "finished  changed files not known"
    assert said(changed_files=0) == "finished  0 changed files"
    assert said() == "finished"


def test_the_screen_and_the_command_line_say_the_same_of_a_folder() -> None:
    script = (Path(render.__file__).parent / "web" / "logic.js").read_text(encoding="utf-8")
    joined = re.sub(r'"\s*\+\s*"', "", script)
    for said in (
        render.UNSHOWN_WHY,
        render.PLAIN_FOLDER,
        render.NO_DIFF,
        render.NOT_COMPARED,
        render.DIFF_GONE,
        render.STARTS_LATE,
    ):
        assert said in joined


def test_a_diff_whose_copies_were_deleted_says_when() -> None:
    noon = "2027-01-12T12:00:00.000Z"
    gone = "note: Elamness deleted its copies of this folder on Jan 12, 2027"
    # How far to trust the diff does not matter any more, so that is all it says.
    about = {"compared": True, "plain": True, "skipped": ["big.bin"], "drift": ["a"]}
    for none in ({"tree": None}, {"tree_after": None}):
        data = {**none, **about, "shared_with": ["b"], "starts_at_run": 3}
        assert render.review_notes({**data, "copies_deleted_at": noon}) == [
            f"{gone}, so this diff can no longer be shown"
        ]
    data = {"tree": "abc", "compared": True, "starts_at_run": 3}
    [note] = render.review_notes(data)
    assert note.startswith("note: this diff starts at run 3 of the conversation: there is no copy")


def test_room_on_the_disk_and_days_are_said_the_short_way() -> None:
    sizes = [0, 4096, 99_999, 100_000, 9_940_000, 10_000_000, 999_000_000, 1_000_000_000]
    assert [words.disk(size) for size in sizes] == [
        "0 MB",
        "under 0.1 MB",
        "under 0.1 MB",
        "0.1 MB",
        "9.9 MB",
        "10 MB",
        "999 MB",
        "1.0 GB",
    ]
    assert words.day("2027-01-02T12:00:00.000Z") == "Jan 2, 2027"


def test_the_list_of_copies_says_each_folder_and_when_the_next_go() -> None:
    asked = "2027-02-01T12:00:00.000Z"
    found = {
        "days": 30,
        "bytes": 1_340_000_000,
        "other_bytes": 40_000_000,
        "folders": [
            {
                "folder": "/work/big",
                "bytes": 1_200_000_000,
                "conversations": 12,
                "needed": [{"why": "waiting for you"}, {"why": "still running"}] * 2
                + [{"why": "waiting for you"}],
                "next_deletion": asked,
            },
            {
                "folder": "/work/small",
                "bytes": 100_000_000,
                "conversations": 1,
                "needed": [{"why": "accepted but not landed"}],
                "next_deletion": None,
            },
        ],
    }
    lines = "\n".join(render.copies_lines(found)).splitlines()
    assert [line.split() for line in lines[1:3]] == [
        ["1.2", "GB", "12", "5", "Feb", "1,", "2027", "/work/big"],
        ["100", "MB", "1", "1", "-", "/work/small"],
    ]
    assert lines[3:] == [
        "1.3 GB in all; still needed: 3 waiting for you, 2 still running, "
        "1 accepted but not landed",
        "40 MB of it is of no conversation any more",
        "copies of folders are deleted 30 days after nothing needs them any more; "
        "change it: elam copies keep DAYS",
    ]
    nothing = {"days": None, "bytes": 0, "other_bytes": 0, "folders": []}
    assert render.copies_lines(nothing) == [
        "no copies of folders are kept",
        "copies of folders are kept until you delete them; change it: elam copies keep DAYS",
    ]


def test_a_deletion_of_copies_says_what_went_and_what_stays() -> None:
    def said(deleted: int, freed: int, *kept: str, dry_run: bool = False, **more: Any) -> str:
        found = {
            "deleted": [{}] * deleted,
            "kept": [{"why": why} for why in kept],
            "dry_run": dry_run,
            "freed_bytes": freed,
            "unfinished": [],
            **more,
        }
        return "\n".join(render.copies_deleted_lines(found))

    assert said(0, 0) == "no copies are kept there"
    assert said(0, 0, "too recent") == "nothing to delete\nkept: 1 too recent"
    assert said(1, 5_000_000, dry_run=True) == (
        "would delete the copies of 1 conversation and free 5.0 MB; "
        "their diffs could no longer be shown"
    )
    assert said(2, 96_000_000, "waiting for you") == (
        "deleted the copies of 2 conversations, which freed 96 MB; "
        "their diffs can no longer be shown\nkept: 1 waiting for you"
    )
    assert said(0, 40_000_000) == "deleted 40 MB of no conversation any more"
    assert said(0, 40_000_000, dry_run=True) == "would delete 40 MB of no conversation any more"
    assert said(1, 0, unfinished=["/work/a", "/work/b"]).endswith(
        "\nnot finished in /work/a, /work/b; Elamness goes on with it by itself"
    )


def test_the_log_says_what_happened_to_the_copies() -> None:
    def line(kind: str, **data: Any) -> str | None:
        return render.event_line({"type": kind, "data": data})

    assert line(ev.COPIES_KEPT_FOR, days=1) == (
        "copies of folders are deleted 1 day after nothing needs them any more"
    )
    assert line(ev.COPIES_KEPT_FOR, days=None) == "copies of folders are kept until you delete them"
    old = {"conversations": ["ses_a", "ses_b"], "why": "age", "days": 30}
    assert line(ev.COPIES_DELETED, **old) == (
        "copies of folders deleted, of 2 conversations (30 days old)"
    )
    asked = {"conversations": ["ses_a"], "why": "asked", "days": None}
    assert line(ev.COPIES_DELETED, **asked) == (
        "copies of folders deleted, of 1 conversation (asked for)"
    )


def test_commands_outside_the_diff_are_marked_by_how_they_ended() -> None:
    effects = [
        {"what": "ssh box uptime", "ok": True},
        {"what": "make deploy", "ok": False},
        {"what": "curl example.com", "ok": None},
    ]
    assert render.effect_lines(effects, total=5) == [
        "  ok      ssh box uptime",
        "  failed  make deploy",
        "  ?       curl example.com",
        "  and 2 more; see: elam log",
    ]


def test_a_continued_session_says_why_and_a_shared_folder_is_noted() -> None:
    created = {
        "type": ev.SESSION_CREATED,
        "session_id": "ses_b",
        "data": {"harness": "mock", "cwd": "/w", "parent_id": "ses_a", "reason": "sent_back"},
    }
    assert render.event_line(created) == "session ses_b  mock  in /w  (sent back; continues ses_a)"
    created["data"]["reason"] = "follow_up"
    assert render.event_line(created) == "session ses_b  mock  in /w  (continues ses_a)"
    baseline = {"type": ev.SESSION_BASELINE, "data": {"shared_with": ["ses_x", "ses_y"]}}
    assert render.event_line(baseline) == "note: 2 other sessions are running in this folder"
    assert render.event_line({"type": ev.SESSION_BASELINE, "data": {}}) is None
    finished = {"type": ev.SESSION_FINISHED, "data": {"ok": True, "effects_total": 2}}
    assert render.event_line(finished) == "finished  2 commands outside the diff"


# --------------------------------------------------------- text on the terminal


def test_new_lines_and_tabs_stay_and_carriage_returns_become_new_lines() -> None:
    assert render.terminal_text("a\tb\nc") == "a\tb\nc"
    assert render.terminal_text("one\r\ntwo\rthree\r") == "one\ntwo\nthree\n"


def test_c0_controls_and_del_are_shown_in_caret_notation() -> None:
    assert render.terminal_text("\x1b[2J\x07\x7f\x00") == "^[[2J^G^?^@"
    for code in range(0x20):
        if chr(code) in "\t\n\r":
            continue
        assert render.terminal_text(chr(code)) == "^" + chr(code + 0x40), hex(code)


def test_c1_controls_and_line_separators_are_shown_by_code_point() -> None:
    for code in range(0x80, 0xA0):
        assert render.terminal_text(chr(code)) == f"<U+{code:04X}>"
    assert render.terminal_text("a\u2028b\u2029c") == "a<U+2028>b<U+2029>c"


def test_format_characters_are_shown_by_code_point() -> None:
    cases = {
        "\u202e": "<U+202E>",  # right-to-left override
        "\u202a": "<U+202A>",  # left-to-right embedding
        "\u2066": "<U+2066>",  # left-to-right isolate
        "\u2069": "<U+2069>",  # pop directional isolate
        "\u200e": "<U+200E>",  # left-to-right mark
        "\u200b": "<U+200B>",  # zero width space
        "\u2060": "<U+2060>",  # word joiner
        "\ufeff": "<U+FEFF>",  # byte order mark
        "\U000e0001": "<U+E0001>",  # language tag
        "\U000e0041": "<U+E0041>",  # tag latin capital A
        "\U000e007f": "<U+E007F>",  # cancel tag
    }
    for char, shown in cases.items():
        assert render.terminal_text("x" + char + "y") == "x" + shown + "y"
    hidden = "".join(chr(code) for code in range(0xE0020, 0xE0080))
    assert render.terminal_text("ok" + hidden) == "ok" + "".join(
        f"<U+{code:05X}>" for code in range(0xE0020, 0xE0080)
    )


def test_the_joiners_ordinary_text_needs_stay() -> None:
    for text in ("\U0001f469\u200d\U0001f4bb", "\u0915\u094d\u200c\u0937", "a\u200db"):
        assert render.terminal_text(text) == text


def test_ordinary_text_in_any_language_and_emoji_pass_unchanged() -> None:
    text = (
        "plain ASCII ~!@#$%^&*()_+{}|:<>?\n"
        "caf\u00e9 \u00fcber na\u00efve \u0141\u00f3d\u017a\n"  # Latin with accents
        "\u4e16\u754c \u3053\u3093\u306b\u3061\u306f \ud55c\uad6d\uc5b4\n"  # CJK
        "\u0645\u0631\u062d\u0628\u0627 \u05e9\u05dc\u05d5\u05dd\n"  # Arabic, Hebrew
        # Cyrillic, Hindi
        "\u041f\u0440\u0438\u0432\u0435\u0442 \u0928\u092e\u0938\u094d\u0924\u0947\n"
        "\U0001f600 \U0001f44d\U0001f3fd \U0001f1fa\U0001f1f8 1\ufe0f\u20e3 "  # emoji, tone, flag
        "\U0001f468\u200d\U0001f469\u200d\U0001f467 \U0001f3f3\ufe0f\u200d\U0001f308\n"
    )
    assert render.terminal_text(text) == text


def test_a_lone_surrogate_is_shown_and_can_be_printed() -> None:
    shown = render.terminal_text("a\ud800b\udfffc")
    assert shown == "a<U+D800>b<U+DFFF>c"
    shown.encode("utf-8")  # never raises


def test_an_escape_sequence_cut_in_two_is_still_shown() -> None:
    first, second = render.terminal_text("abc\x1b"), render.terminal_text("]0;title\x07")
    assert first + second == "abc^[]0;title^G"


def test_showing_twice_changes_nothing() -> None:
    text = "\x1b[1m\x9b\u202e\U000e0041\x7f\ud800\r\n\u4e16\u200d"
    once = render.terminal_text(text)
    assert render.terminal_text(once) == once


def test_no_code_point_is_left_hidden() -> None:
    everything = "".join(chr(code) for code in range(0x110000))
    shown = render.terminal_text(everything)
    hidden = {"Cc", "Cf", "Zl", "Zp", "Cs"}
    left = {
        char
        for char in set(shown)
        if char not in "\n\t\u200c\u200d" and unicodedata.category(char) in hidden
    }
    assert left == set()


def test_short_and_the_line_splitters_show_what_python_counts_as_space() -> None:
    # str.split and str.splitlines treat these as spaces or line breaks. They are shown.
    assert render.short("a\x0cb\x85c\u2028d") == "a^Lb<U+0085>c<U+2028>d"
    assert render.lines_of("a\x0bb\x1cc\nd") == ["a^Kb^\\c", "d"]
    message = {"type": ev.SESSION_MESSAGE, "data": {"text": "one\u2029two\nthree"}}
    assert render.event_line(message) == "  one<U+2029>two\n  three"


def test_a_table_lines_up_what_is_printed() -> None:
    lines = render.table(["A", "B"], [["\x1b", "x"], ["yy", "z"]]).splitlines()
    assert lines == ["A   B", "^[  x", "yy  z"]


def test_usage_lines_give_pace_resets_and_the_later_reset_of_a_spent_agent() -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 12, 16, 6, 0, tzinfo=UTC)
    ahead = {"verdict": "ahead", "empty_at": "2026-12-16T07:10:00Z"}
    lines = render.usage_lines(
        [
            {
                "harness": "codex",
                "read_at": "2026-12-16T05:50:00Z",
                "windows": [
                    {
                        "name": "5-hour",
                        "used": 0.5,
                        "resets_at": "2026-12-16T09:00:00Z",
                        "pace": ahead,
                    },
                    {
                        "name": "Weekly",
                        "used": 0.3,
                        "resets_at": "2026-12-19T09:00:00Z",
                        "pace": {"verdict": "on_pace"},
                    },
                ],
            },
            {
                "harness": "claude",
                "read_at": "2026-12-16T03:00:00Z",
                "windows": [
                    {"name": "5-hour", "used": 1.0, "resets_at": "2026-12-16T07:00:00Z"},
                    {"name": "Weekly", "used": 1.0, "resets_at": "2026-12-18T09:00:00Z"},
                ],
            },
            {
                "harness": "claude",
                "read_at": "2026-12-16T01:00:00Z",
                "windows": [{"name": "5-hour", "used": 0.95, "resets_at": "2026-12-16T04:00:00Z"}],
            },
        ],
        now,
    )
    assert lines == [
        "Codex  5-hour 50%, ahead of pace, used up in 1h 10m, resets in 3h 0m; "
        "Weekly 30%, on pace, resets in 3d 3h  (read 10m ago)",
        "Claude  5-hour 100%, resets in 1h 0m; Weekly 100%, resets in 2d 3h  (read 3h ago)",
        "Claude  used up for 2d 3h (Weekly)",
        "Claude  5-hour reset since this reading  (read 5h ago)",
    ]
