"""Archived notices must page without loss and respect source publication changes.

Code version: v1.0.0-codex.0
"""

from contextlib import closing
import json
import sqlite3

import pytest

from app.core import wechat_notice_history as history
from app.core.wechat_archive import wechat_archive_path
from tests.test_wechat_group_names import _record
from tests.test_wechat_reconcile import merge, source
from tests import test_wechat_conversation_events as native_fixtures


event_store = native_fixtures.event_store


@pytest.fixture
def room(tmp_path):
    primary = source()
    rows = [
        _record(primary, 1, '"Member" left the group chat'),
        _record(primary, 2, "You recalled a message."),
        _record(primary, 3, "A plain text copy", system=False),
        _record(primary, 4, "You recalled a message.", system=False),
        _record(primary, 5, '"Admin" removed "Member" from the group chat'),
    ]
    # Same-time rows must not disappear at a page boundary.
    for row in rows:
        row["unix_timestamp"] = rows[0]["unix_timestamp"]
        row["sent_at_utc_iso"] = rows[0]["sent_at_utc_iso"]
    merge(tmp_path, [primary], rows)
    db = wechat_archive_path(tmp_path)
    with closing(sqlite3.connect(db)) as connection:
        session = connection.execute("SELECT id FROM conversations").fetchone()[0]
        ids = [r[0] for r in connection.execute(
            "SELECT id FROM messages WHERE conversation_id=? ORDER BY time_sort DESC,ordinal DESC,id DESC",
            (session,),
        )]
    return tmp_path, session, ids


def test_keyset_keeps_all_notices_across_empty_tied_windows(room, monkeypatch):
    root, session, ids = room
    monkeypatch.setattr(history, "_ROW_WINDOW", 1)
    monkeypatch.setattr(history, "_PAGE_SIZE", 1)
    before = pin = ""
    events, cursors = [], []
    while True:
        page = history.notice_history(root, session, before=before, snapshot=pin)
        events.extend(page["events"])
        before, pin = page["next_before"], page["snapshot"]
        if not before:
            break
        assert before not in cursors
        cursors.append(before)
    assert cursors == ids[:-1]
    assert sorted(e["kind"] for e in events) == ["left", "recalled", "removed"]
    assert len({e["message_id"] for e in events}) == 3
    assert all(not e["original_message_id"] for e in events)


def test_repeat_read_reuses_only_current_evidence(room, monkeypatch):
    root, session, _ = room
    reads = []
    implementation = history._page

    def counted(*args):
        reads.append(1)
        return implementation(*args)

    monkeypatch.setattr(history, "_page", counted)
    first = history.notice_history(root, session)
    initial = len(first["events"])
    first["events"].clear()
    assert len(history.notice_history(root, session)["events"]) == initial
    assert reads == [1]
    with closing(sqlite3.connect(wechat_archive_path(root))) as connection:
        connection.execute("UPDATE conversations SET title='Updated title' WHERE id=?", (session,))
        connection.commit()
    updated = history.notice_history(root, session)
    assert updated["conversation"]["title"] == "Updated title"
    assert updated["snapshot"] != first["snapshot"]
    assert reads == [1, 1]
    with pytest.raises(history.NoticeHistoryChanged):
        history.notice_history(root, session, before=updated["events"][0]["message_id"], snapshot=first["snapshot"])


def test_unverified_sources_can_become_ready_without_database_rewrite(room, monkeypatch):
    from app.core import wechat_notice_sources

    root, session, _ = room
    monkeypatch.setattr(history, "_ROW_WINDOW", 1)
    state = ["pending"]
    scans = []
    read = history._page

    def counted(*args):
        scans.append(1)
        return read(*args)

    monkeypatch.setattr(history, "_page", counted)
    monkeypatch.setattr(wechat_notice_sources, "notice_tables", lambda *a, **kw: (
        "main.conversations", "main.messages", state[0],
    ))
    partial = history.notice_history(root, session)
    assert partial["coverage"] == "partial"
    assert history.notice_history(root, session) == partial
    assert scans == [1]
    with pytest.raises(history.NoticeSourcesPending):
        history.notice_history(root, "wechat:" + "f" * 64)
    state[0] = "ready"
    with pytest.raises(history.NoticeHistoryChanged):
        history.notice_history(root, session, before=partial["next_before"], snapshot=partial["snapshot"])
    assert history.notice_history(root, session)["coverage"] == "complete"


def test_bad_cursor_fails_before_source_access(tmp_path):
    with pytest.raises(ValueError):
        history.notice_history(tmp_path, "wechat:" + "f" * 64, before="123")

@pytest.mark.parametrize("notice_source,linked", [(2, True), (1, False)])
def test_original_link_requires_source_proof_at_both_ends(event_store, notice_source, linked):
    original, notice = [pair[1] for pair in event_store.ids[:2]]
    with closing(sqlite3.connect(event_store.repository.path)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("UPDATE conversations SET partition_id=?", (native_fixtures.NATIVE,))
        current = dict(connection.execute(
            "SELECT c.*,p.account_id,p.identity_status FROM conversations c "
            "JOIN partitions p ON p.id=c.partition_id"
        ).fetchone())
        raws = {row[0]: json.loads(row[1]) for row in connection.execute(
            "SELECT id,provenance FROM messages WHERE id IN (?,?)", (original, notice),
        )}
        proof = dict(raws[notice], source_snapshot=notice_source, message_type=10000,
                     text_extraction_kind="system_text", system_message_subtype="revokemsg",
                     system_source_ids={"newmsgid": raws[original]["server_id"]})
        connection.execute("UPDATE messages SET text=?,provenance=?,quality_flags=? WHERE id=?", (
            "A message was recalled.", json.dumps(proof), '["system_notice"]', notice,
        ))
        events, _ = history._page(connection, "main.messages", current, "")
    assert len(events) == 1
    assert events[0]["message_id"] == notice
    assert events[0]["original_message_id"] == (original if linked else "")
