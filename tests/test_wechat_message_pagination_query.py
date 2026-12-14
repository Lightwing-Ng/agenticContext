"""Bound full-body reads to visible WeChat messages without changing page membership.

Code version: v1.2.0-codex.0
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from app.core import wechat_archive as archive
from app.core.wechat_live_store import LiveStore, session_read_pin
from tests import test_wechat_conversation_events as events
from tests.test_wechat_live_store import _event


event_store = events.event_store


def test_last_page_reuses_only_the_verified_archive_window(event_store, monkeypatch):
    repo = event_store.repository
    with closing(sqlite3.connect(repo.path)) as db, db:
        db.execute("UPDATE conversations SET partition_id=?", (events.NATIVE,))
    scans = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        db = connect(*args, **kwargs)

        def observe(sql):
            if "COUNT(*) OVER ()" in sql and "FROM temp.live_visible" not in sql:
                scans.append(1)

        db.set_trace_callback(observe)
        return db

    monkeypatch.setattr(sqlite3, "connect", traced)
    params = dict(session=events.SESSION, page_size=3, strict_timeline=True)

    def compare(page=sys.maxsize):
        expected = repo.query(**params, page=10_000)
        pin = session_read_pin(repo.path, events.SESSION)
        actual = repo.query(**params, page=page, live_read_pin=pin)
        for key in ("count", "page", "pages", "messages"):
            assert actual[key] == expected[key]
        return actual

    with closing(LiveStore(event_store.store)) as store:
        def publish(frame, row):
            assert store.publish(events.OWNER, "message/message_0.db", {"frame": frame}, [row]) == 1

        publish(1, _event("Original text"))
        compare()
        assert len(scans) == 1
        another = _event("A second live message")
        another["message"].update(server_id="128", local_id=322)
        publish(2, another)
        second = compare()
        compare(second["pages"])
        assert len(scans) == 1
        publish(3, _event('"Sender" recalled a message', recall=True))
        recalled = compare()
        assert recalled["count"] == second["count"]
        assert len(scans) == 2
        compare()
        assert len(scans) == 2
        with closing(sqlite3.connect(repo.path)) as db, db:
            db.execute("UPDATE messages SET ordinal=ordinal+1 WHERE conversation_id=?", (events.SESSION,))
        compare()
        assert len(scans) == 3


@pytest.fixture
def message_database():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    reads = []

    def body_read(identifier, value):
        reads.append(identifier)
        return value

    connection.create_function("body_read", 2, body_read)
    connection.executescript(archive._SCHEMA)
    connection.execute("ALTER TABLE messages RENAME TO message_storage")
    connection.execute("ATTACH DATABASE ':memory:' AS native")
    connection.execute(
        "CREATE TABLE native.message_storage AS SELECT * FROM main.message_storage WHERE 0"
    )
    connection.execute("CREATE UNIQUE INDEX native.message_id ON message_storage(id)")
    connection.execute(
        "CREATE INDEX native.message_scope ON message_storage(conversation_id,time_sort,ordinal)"
    )
    columns = (
        "id,conversation_id,ordinal,sender_id,sender_label,direction,"
        "body_read(id,text) AS text,time_sort,timestamp_value,timestamp_label,"
        "time_basis,provenance,quality_flags,search_text"
    )
    for database in ("main", "native"):
        connection.execute(
            "CREATE VIEW "
            + database
            + ".messages AS SELECT "
            + columns
            + " FROM message_storage"
        )
    batches = {"main": [], "native": []}
    suppressed = []
    for number in range(6_000):
        identifier = hashlib.sha256(f"message-{number}".encode()).hexdigest()
        conversation = "selected" if number < 3_000 else "unrelated"
        database = "main" if number % 2 else "native"
        known = number % 7 != 0
        batches[database].append(
            (
                identifier,
                conversation,
                number % 3,
                "sender",
                "Source name",
                "received",
                f"Original message {number}",
                1_000 + number // 11 if known else 0,
                "2026-01-01T00:00:00" if known else "",
                "Source timestamp",
                "Source clock",
                '{"source":"' + database + '","row":' + str(number) + "}",
                '["preserved_flag"]',
                "needle" if number % 13 == 0 else "other",
            )
        )
        if number % 19 == 0:
            suppressed.append((identifier,))
    for database, rows in batches.items():
        connection.executemany(
            "INSERT INTO "
            + database
            + ".message_storage VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
    connection.executescript(
        "CREATE TEMP TABLE suppressed(id TEXT PRIMARY KEY) WITHOUT ROWID;"
        "CREATE TEMP VIEW timeline_messages AS SELECT * FROM main.messages "
        "UNION ALL SELECT * FROM native.messages;"
        "CREATE TEMP VIEW canonical_conversation_messages AS SELECT m.* FROM timeline_messages m "
        "WHERE NOT EXISTS(SELECT 1 FROM suppressed s WHERE s.id=m.id);"
    )
    connection.executemany("INSERT INTO suppressed VALUES(?)", suppressed)
    try:
        yield SimpleNamespace(connection=connection, reads=reads)
    finally:
        connection.close()


def test_live_tail_merges_undated_ties_and_rechecks_archive_suppression(message_database, monkeypatch):
    db = message_database.connection
    monkeypatch.setattr(archive, "_ARCHIVE_TAILS", archive.OrderedDict())
    db.executescript(
        "ATTACH DATABASE ':memory:' AS live_capture;"
        "CREATE TABLE live_capture.events AS SELECT m.*,m.rowid AS sequence "
        "FROM main.message_storage m WHERE 0;"
        "CREATE TEMP TABLE live_visible(sequence INTEGER PRIMARY KEY);"
        "CREATE TEMP TABLE recall_display_pairs(notice TEXT PRIMARY KEY);"
        "CREATE TEMP VIEW live_timeline AS SELECT * FROM temp.canonical_conversation_messages "
        "UNION ALL SELECT m.id,m.conversation_id,m.ordinal,m.sender_id,m.sender_label,m.direction,"
        "m.text,m.time_sort,m.timestamp_value,m.timestamp_label,m.time_basis,m.provenance,"
        "m.quality_flags,m.search_text FROM live_visible v JOIN live_capture.events m ON m.sequence=v.sequence;"
        "CREATE TEMP VIEW retained_recall_timeline AS SELECT * FROM live_timeline m "
        "WHERE NOT EXISTS(SELECT 1 FROM recall_display_pairs p WHERE p.notice=m.id);"
    )
    base = "temp.canonical_conversation_messages"
    table = "temp.retained_recall_timeline"
    proof = {"status": "ready", "session": "selected", "fingerprint": "fixture", "preferred_by_id": {}}
    sample = list(db.execute("SELECT * FROM main.message_storage LIMIT 1").fetchone())
    sample[1] = "selected"
    recalls = {}
    for sequence, stamp in enumerate((1_010, 0, 0, 0, 1_000, 0), 1):
        sample[0], sample[2], sample[7] = f"live-{sequence}", 2, stamp
        db.execute("INSERT INTO live_capture.events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (*sample, sequence))
        db.execute("INSERT INTO live_visible VALUES(?)", (sequence,))
        if sequence == 4:
            for key in ("live-2", db.execute(
                f"SELECT id FROM {base} WHERE conversation_id='selected' AND time_sort=0 LIMIT 1"
            ).fetchone()[0]):
                db.execute("INSERT INTO recall_display_pairs VALUES(?)", (key,))
                recalls[key] = "original"
        expected = [row[0] for row in db.execute(
            f"SELECT id FROM {table} WHERE conversation_id='selected' ORDER BY (time_sort=0),time_sort,ordinal,id"
        )]
        for size in (1, 3, 41):
            window = archive._live_message_tail(db, base, "selected", size, "fixture", proof, recalls)
            assert window is not None
            message_database.reads.clear()
            total, rows = archive._last_message_page(db, table, "selected", size, window=window)
            assert total == len(expected)
            assert [row["id"] for row in rows] == expected[((total - 1) // size) * size:]
            assert set(message_database.reads) <= set(expected[-size:])
    assert archive._live_message_tail(db, base, "selected", 1, "other", proof, recalls) is None
    db.execute("CREATE TEMP VIEW peer_history_timeline AS SELECT * FROM " + base)
    assert archive._live_message_tail(db, base, "selected", 1, "fixture", proof, recalls) is None


@pytest.mark.parametrize("session", ["selected", "missing"])
@pytest.mark.parametrize("size", [1, 41, 100])
def test_last_page_counts_only_visible_identities_and_reads_only_its_bodies(message_database, session, size):
    fixture = message_database
    table = "temp.canonical_conversation_messages"
    expected = [r[0] for r in fixture.connection.execute(
        "SELECT id FROM " + table + " WHERE conversation_id=? ORDER BY (time_sort=0),time_sort,ordinal,id",
        (session,),
    )]
    fixture.reads.clear()
    count, rows = archive._last_message_page(fixture.connection, table, session, size)
    assert count == len(expected)
    assert [row["id"] for row in rows] == expected[((len(expected) - 1) // size) * size:]
    assert sorted(fixture.reads) == sorted(row["id"] for row in rows)


@pytest.mark.parametrize(
    "table", ["main.messages", "temp.canonical_conversation_messages"]
)
@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize("unknown_time", [False, True])
def test_compact_message_pages_preserve_fields_order_search_and_suppression(
    message_database, table, filtered, unknown_time
):
    fixture = message_database
    connection = fixture.connection
    if unknown_time:
        for database in ("main", "native"):
            connection.execute(
                "UPDATE " + database + ".message_storage SET time_sort=0,ordinal=0"
            )
    where = " WHERE m.conversation_id=?"
    parameters = ["selected"]
    if filtered:
        where += " AND instr(m.search_text,?)>0"
        parameters.append("needle")
    expected = [
        dict(row)
        for row in connection.execute(
            "SELECT m.* FROM "
            + table
            + " m"
            + where
            + " ORDER BY (m.time_sort=0),m.time_sort,m.ordinal,m.id",
            parameters,
        )
    ]
    assert expected
    size = 41
    for offset in (0, 1, 100, len(expected) - size, len(expected) - 3, len(expected)):
        fixture.reads.clear()
        actual = [
            dict(row)
            for row in archive._message_page_rows(
                connection,
                table,
                where,
                parameters,
                conversation_id="selected",
                page_size=size,
                offset=offset,
            )
        ]
        assert actual == expected[offset : offset + size]
        assert len(fixture.reads) == len(actual)
        assert set(fixture.reads) == {row["id"] for row in actual}


def test_large_message_page_keeps_order_across_bounded_identity_batches(
    message_database,
):
    fixture = message_database
    table = "temp.canonical_conversation_messages"
    expected = [
        dict(row)
        for row in fixture.connection.execute(
            "SELECT m.* FROM " + table + " m WHERE m.conversation_id=? "
            "ORDER BY (m.time_sort=0),m.time_sort,m.ordinal,m.id LIMIT 601 OFFSET 1000",
            ("selected",),
        )
    ]
    fixture.reads.clear()
    actual = [
        dict(row)
        for row in archive._message_page_rows(
            fixture.connection,
            table,
            " WHERE m.conversation_id=?",
            ["selected"],
            conversation_id="selected",
            page_size=601,
            offset=1000,
        )
    ]
    assert len(actual) == 601
    assert actual == expected
    assert len(fixture.reads) == len(actual)


@pytest.mark.parametrize(
    ("page_size", "status"),
    [(2, "duplicate_page_identity"), (1, "duplicate_page_source_row")],
)
def test_duplicate_source_identities_fail_closed(message_database, page_size, status):
    fixture = message_database
    row = list(
        fixture.connection.execute(
            "SELECT * FROM main.message_storage WHERE conversation_id='selected' "
            "AND id NOT IN (SELECT id FROM suppressed) LIMIT 1"
        ).fetchone()
    )
    row[6] = "A conflicting source body"
    fixture.connection.execute(
        "INSERT INTO native.message_storage VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row
    )
    fixture.reads.clear()
    with pytest.raises(archive.WechatTimelineProjectionError) as error:
        archive._message_page_rows(
            fixture.connection,
            "temp.canonical_conversation_messages",
            " WHERE m.conversation_id=? AND m.id=?",
            ["selected", row[0]],
            conversation_id="selected",
            page_size=page_size,
            offset=0,
        )
    assert error.value.status == status
    if page_size == 2:
        assert fixture.reads == []


def test_missing_selected_source_row_fails_closed(message_database):
    fixture = message_database
    identifier = fixture.connection.execute(
        "SELECT id FROM main.message_storage WHERE conversation_id='selected' LIMIT 1"
    ).fetchone()[0]

    class MissingRowConnection:
        """Simulate a broken source boundary only inside the disposable database."""

        def __init__(self):
            self.calls = 0

        def execute(self, statement, parameters):
            self.calls += 1
            if self.calls == 2:
                fixture.connection.execute(
                    "DELETE FROM main.message_storage WHERE id=?", (identifier,)
                )
            return fixture.connection.execute(statement, parameters)

    with pytest.raises(archive.WechatTimelineProjectionError) as error:
        archive._message_page_rows(
            MissingRowConnection(),
            "main.messages",
            " WHERE m.conversation_id=? AND m.id=?",
            ["selected", identifier],
            conversation_id="selected",
            page_size=1,
            offset=0,
        )
    assert error.value.status == "missing_page_source_row"
