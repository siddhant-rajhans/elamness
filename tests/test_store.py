from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from elamness import events as ev
from elamness.errors import LogNotWritten
from elamness.events import Event
from elamness.store import EventStore


def test_events_get_increasing_sequence_numbers() -> None:
    store = EventStore(":memory:")
    first = store.append(ev.SESSION_CREATED, session_id="ses_a", data={"harness": "mock"})
    second = store.append(ev.SESSION_STARTED, actor="agent", session_id="ses_a")
    assert (first.seq, second.seq) == (1, 2)
    assert store.last_seq() == 2
    assert [e.id for e in store.read()] == [first.id, second.id]
    assert store.read()[0].data == {"harness": "mock"}


def test_read_filters_by_position_session_and_type() -> None:
    store = EventStore(":memory:")
    store.append(ev.SESSION_CREATED, session_id="ses_a")
    store.append(ev.SESSION_CREATED, session_id="ses_b")
    store.append(ev.SESSION_MESSAGE, actor="agent", session_id="ses_a", data={"text": "hi"})
    store.append(ev.SESSION_FINISHED, actor="agent", session_id="ses_a", data={"ok": True})

    assert [e.seq for e in store.read(after=2)] == [3, 4]
    assert [e.seq for e in store.read(limit=1)] == [1]
    assert [e.seq for e in store.read(session_id="ses_a")] == [1, 3, 4]
    assert [e.seq for e in store.read(types=[ev.SESSION_CREATED])] == [1, 2]
    assert [e.seq for e in store.read(session_id="ses_a", types=[ev.SESSION_MESSAGE])] == [3]


def test_unknown_types_and_actors_are_refused() -> None:
    store = EventStore(":memory:")
    with pytest.raises(ValueError, match="unknown event type"):
        store.append("session.made_up")
    with pytest.raises(ValueError, match="unknown actor"):
        store.append(ev.SESSION_CREATED, actor="root")
    assert store.last_seq() == 0


def test_the_database_itself_refuses_to_change_or_drop_events(tmp_path: Path) -> None:
    path = tmp_path / "events.sqlite3"
    store = EventStore(path)
    store.append(ev.SESSION_CREATED, session_id="ses_a")
    store.close()

    raw = sqlite3.connect(path)  # a second program, not going through EventStore
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        raw.execute("UPDATE events SET type = 'session.finished'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        raw.execute("DELETE FROM events")
    assert raw.execute("SELECT type FROM events").fetchall() == [(ev.SESSION_CREATED,)]
    raw.close()


def test_a_log_with_no_room_left_says_so_and_goes_on_once_there_is(tmp_path: Path) -> None:
    path = tmp_path / "events.sqlite3"
    store = EventStore(path)
    heard: list[Event] = []
    store.subscribe(heard.append)
    pages = store._db.execute("PRAGMA page_count").fetchone()[0]
    store._db.execute(f"PRAGMA max_page_count={pages + 2}")  # as large as the disk lets it be
    with pytest.raises(LogNotWritten) as said:
        for _ in range(50):
            store.append(ev.SESSION_CREATED, session_id="ses_a", data={"prompt": "x" * 1000})
    why = f"Elamness could not write its log: database or disk is full ({path})"
    assert (str(said.value), store.trouble) == (why, why)
    kept = store.read()
    assert kept and [e.id for e in kept] == [e.id for e in heard], "none was half written"

    store._db.execute("PRAGMA max_page_count=1000")
    assert store.append(ev.SESSION_STARTED, actor="agent", session_id="ses_a").seq == len(kept) + 1
    assert store.trouble == why, "it stays until what was missed is settled"
    store.close()


def test_events_survive_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "events.sqlite3"
    store = EventStore(path)
    store.append(ev.SESSION_CREATED, session_id="ses_a", data={"prompt": "naïve café"})
    store.close()

    reopened = EventStore(path)
    [event] = reopened.read()
    assert event.session_id == "ses_a"
    assert event.data == {"prompt": "naïve café"}
    assert reopened.append(ev.SESSION_CANCELLED, session_id="ses_a").seq == 2


def test_listeners_see_each_event_after_it_is_stored() -> None:
    store = EventStore(":memory:")
    seen: list[tuple[int, int]] = []
    store.subscribe(lambda event: seen.append((event.seq, store.last_seq())))
    store.append(ev.SESSION_CREATED, session_id="ses_a")
    store.append(ev.SESSION_CANCELLED, session_id="ses_a")
    assert seen == [(1, 1), (2, 2)]


def test_read_all_walks_the_whole_log() -> None:
    store = EventStore(":memory:")
    for index in range(25):
        store.append(ev.SESSION_MESSAGE, actor="agent", session_id="ses_a", data={"n": index})
    assert [e.data["n"] for e in store.read_all()] == list(range(25))
