"""Verify export notice placement across archive, Live, search, and source links.

Code version: v1.0.0-codex.0
"""

from contextlib import closing
import hashlib
import json
import sqlite3
import sys

import pytest

from app.core.wechat_archive import WechatArchiveRepository
from app.core.wechat_contact_analysis import message_source_location
from app.core.wechat_history_browser import query_wechat_history
from app.core.wechat_live_store import LiveStore, session_read_pin
from tests import test_wechat_conversation_events as fixture
from tests.test_wechat_live_store import _event


event_store = fixture.event_store
SESSION = fixture.SESSION
GREETING = "Greeting shown above"
ADDED = "You have added Example as your WeChat contact. Start chatting!"


def _id(key):
    return hashlib.sha256(key.encode()).hexdigest()


@pytest.fixture
def transcript(event_store):
    with closing(sqlite3.connect(event_store.repository.path)) as db, db:
        db.execute("DELETE FROM messages")
        for ordinal, (text, stamp, kind) in enumerate((
            ("First", 10, "plain_text"),
            (GREETING, 0, "system_text"),
            (ADDED, 0, "system_text"),
            ("Next", 30, "plain_text"),
            ("Later", 40, "plain_text"),
            ("Untimed", 0, "plain_text"),
        ), 1):
            proof = {
                "source_snapshot": 1, "source_order": ordinal, "locator": {"message_ordinal": ordinal},
                "text_extraction_kind": kind, "source_time": str(stamp) if stamp else "",
            }
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                _id(text), SESSION, ordinal, None, "", "unknown" if kind == "system_text" else "received",
                text, stamp, str(stamp) if stamp else "", "", "", json.dumps(proof), "[]", text.casefold(),
            ))
    return event_store


def _texts(result):
    return [message["text"] for message in result["messages"]]


def test_undated_export_notices_retain_source_order_without_inventing_timestamps(transcript):
    repo = transcript.repository
    before = repo.path.read_bytes()
    first = repo.query(session=SESSION, page_size=3)
    assert _texts(first) == ["First", GREETING, ADDED]
    for row in first["messages"][1:]:
        assert row["time_sort"] == 0 and row["timestamp_value"] == ""
    assert _texts(repo.query(session=SESSION, page_size=3, page=sys.maxsize)) == ["Next", "Later", "Untimed"]
    assert _texts(repo.query(session=SESSION, query="e")) == [GREETING, ADDED, "Next", "Later", "Untimed"]
    for text, page in [(ADDED, 1), ("Next", 2), ("Untimed", 2)]:
        assert message_source_location(transcript.store, _id(text), page_size=3)["page"] == page
    assert repo.path.read_bytes() == before


def _mac_rows(monkeypatch, *, mismatch=False, duplicate=False, notice=ADDED):
    original = WechatArchiveRepository._timeline_tables

    def timeline(self, db, *args, **kwargs):
        conversations, table, status = original(self, db, *args, **kwargs)
        db.execute("CREATE TEMP TABLE macos_recovery_validated(ready INTEGER)")
        db.execute("CREATE TEMP TABLE macos_recovery_messages AS SELECT * FROM main.messages WHERE 0")
        for index, (body, clock) in enumerate([("First", 10), (notice, 20), ("Next", 30)]
                                               + ([(notice, 21)] if duplicate else []), 1):
            system = body == notice
            proof = {
                "message_type": 10000 if system else 1,
                "text_extraction_kind": "system_text" if system else "plain_text",
                "macos_recovery": {
                    "authenticated_pages": True, "integrity_check": "ok", "account_id": fixture.OWNER,
                    "peer_id": "other" if mismatch and system else fixture.PEER, "session_id": SESSION,
                    "database_relative_path": "message_0.db", "local_id": index,
                    "snapshot_id": "synthetic", "server_id": str(200 + index),
                },
            }
            db.execute("INSERT INTO temp.macos_recovery_messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                _id(f"mac-{index}"), SESSION, index, None, "", "unknown" if system else "received",
                body, clock, "2022-01-01T00:00:00", "Native time", "", json.dumps(proof), "[]", body.casefold(),
            ))
        db.execute(f"CREATE TEMP VIEW macos_recovery_timeline_messages AS SELECT * FROM {table} "
                   "UNION ALL SELECT * FROM temp.macos_recovery_messages")
        return conversations, "temp.macos_recovery_timeline_messages", status

    monkeypatch.setattr(WechatArchiveRepository, "_timeline_tables", timeline)
    monkeypatch.setattr(WechatArchiveRepository, "_timeline_conversation_id", lambda self, db, key: SESSION)


def test_undated_notice_after_a_matched_notice_stays_after_it(transcript, monkeypatch):
    _mac_rows(monkeypatch, notice=GREETING)
    rows = transcript.repository.query(session=SESSION)
    assert [text for text in _texts(rows) if text in (GREETING, ADDED)] == [GREETING, ADDED]
    assert next(row for row in rows["messages"] if row["text"] == ADDED)["timestamp_value"] == ""


def test_dated_mac_notice_is_shown_once_with_original_export_anchor(transcript, monkeypatch):
    _mac_rows(monkeypatch)
    repo = transcript.repository
    with closing(LiveStore(transcript.store)) as live:
        live.publish(fixture.OWNER, "message/message_0.db", {"frame": 1}, [_event("Recent text")])
        params = dict(session=SESSION, strict_timeline=True, live_read_pin=session_read_pin(repo.path, SESSION))
        result = repo.query(**params)
        assert _texts(result) == ["First", "First", GREETING, ADDED, "Next", "Next", "Later", "Recent text", "Untimed"]
        assert result["count"] == result["current"]["message_count"] == 9
        assert _texts(repo.query(**params, page=sys.maxsize, page_size=4)) == ["Untimed"]
        assert _texts(repo.query(**params, page=2, page_size=3)) == [ADDED, "Next", "Next"]
        filtered = repo.query(**params, query="added")
        assert _texts(filtered) == [ADDED] and filtered["messages"][0]["id"] == _id("mac-2")
        for key in ("mac-2", ADDED):
            target = message_source_location(transcript.store, _id(key), page_size=3)
            assert target["page"] == 2 and target["anchor_id"] == "wechat_message_" + _id("mac-2")
        page = query_wechat_history(transcript.store, **params)
        notice = next(item for item in page.items if item.content_text == ADDED)
        assert notice.messaging["notice_aliases"] == [_id(ADDED)]
        assert notice.last_seen_at == "2022-01-01T00:00:00"


@pytest.mark.parametrize("change", ["other_peer", "repeated", "conflicting_neighbor", "other_snapshot"])
def test_ambiguous_or_unrelated_notices_are_never_suppressed(transcript, monkeypatch, change):
    _mac_rows(monkeypatch, mismatch=change == "other_peer", duplicate=change == "repeated")
    with closing(sqlite3.connect(transcript.repository.path)) as db, db:
        if change == "conflicting_neighbor":
            db.execute("UPDATE messages SET text='Different' WHERE id=?", (_id("First"),))
        if change == "other_snapshot":
            db.execute("UPDATE messages SET provenance=json_set(provenance,'$.source_snapshot',2) WHERE id=?",
                       (_id(ADDED),))
    rows = transcript.repository.query(session=SESSION)["messages"]
    assert {row["id"] for row in rows if row["text"] == ADDED} >= {_id(ADDED), _id("mac-2")}
