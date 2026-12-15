"""Check the same verified private chat through its independently archived export.

Code version: v1.0.1-codex.0
"""

from contextlib import closing
import hashlib
import json
import sqlite3
import sys

import pytest

from app.core.wechat_archive import _identifier
from app.core.wechat_contacts import canonical_contact_id
from app.core.wechat_history_browser import query_wechat_history
from app.core.wechat_live_store import LiveStore, mark_direct_senders, session_read_pin
from app.core.wechat_macos_recovery import mark_mac_recovery_rows
from app.core.wechat_notice_history import notice_history
from tests import test_wechat_conversation_events as fixture
from tests.test_wechat_contacts import bind, observe
from tests.test_wechat_live_store import _event
from tests.test_wechat_message_recall_status import _notice


OWNER, PEER = fixture.OWNER, fixture.PEER
HTML = "html-" + "a" * 24
EXPORT = "wechat:" + _identifier(HTML, PEER)
NATIVE = "wechat:" + _identifier(fixture.NATIVE, PEER)
SHARD = "db_storage/message/message_6.db"
event_store = fixture.event_store


@pytest.fixture
def copies(event_store):
    with closing(sqlite3.connect(event_store.repository.path)) as db, db:
        db.execute("UPDATE partitions SET id=? WHERE id=?", (HTML, fixture.HTML))
        db.execute("UPDATE partitions SET account_label=? WHERE id=?",
                   ("Owner name · " + OWNER[-6:], fixture.NATIVE))
        db.execute("UPDATE conversations SET id=?,partition_id=? WHERE id=?", (EXPORT, HTML, fixture.SESSION))
        db.execute("UPDATE messages SET conversation_id=?", (EXPORT,))
        db.execute("INSERT INTO conversations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
            NATIVE, fixture.NATIVE, "account:" + OWNER, PEER, "Different title", "direct", 0, 0, 0, "", "", "",
        ))
    with closing(sqlite3.connect(event_store.registry)) as db, db:
        for sender in (OWNER, PEER):
            contact = canonical_contact_id(sender, authority="native_message_sender")
            bind(db, contact, source=fixture.NATIVE, sender=sender)
        observe(db, contact, "nickname", "Peer name", source=fixture.NATIVE, owner=OWNER)
    return event_store


def _native(event):
    return {**event, "session_id": NATIVE}


def _publish_notice(store, repo):
    with closing(sqlite3.connect(store.path)) as capture, closing(sqlite3.connect(repo.path)) as db, db:
        capture.row_factory = sqlite3.Row
        event = dict(capture.execute("SELECT * FROM events WHERE ordinal % 2 = 1").fetchone())
        notice = hashlib.sha256(b"published notice").hexdigest()
        proof = json.loads(event["provenance"])
        del proof["live_capture"]
        event.update(id=notice, conversation_id=EXPORT, provenance=json.dumps(proof), search_text=event["text"].casefold())
        columns = [row[1] for row in db.execute("PRAGMA table_info(messages)")]
        db.execute("INSERT INTO messages VALUES(" + ",".join("?" for _ in columns) + ")",
                   [event[key] for key in columns])
        db.execute("UPDATE conversations SET message_count=message_count+1 WHERE id=?", (EXPORT,))
        return notice


@pytest.mark.parametrize("explicit", [False, True])
def test_export_shows_native_original_preserving_notice_and_read_boundary(copies, explicit):
    repo = copies.repository
    with closing(LiveStore(copies.store)) as store:
        original = _native(_event("Original private text"))
        sent = _native(_event("Sent text"))
        sent["message"].update(local_id=324, server_id="130", sender_id=OWNER, sender_label=OWNER, direction="sent")
        store.publish(OWNER, SHARD, {"frame": 1}, [original, sent])
        before = session_read_pin(repo.path, EXPORT)
        store.publish(OWNER, SHARD, {"frame": 2}, [_native(_notice(target="127", local=326, server="132")
                                                          if explicit else _notice())])
        after = session_read_pin(repo.path, EXPORT)
        assert before.rows == 2 and after.rows == 3
        assert session_read_pin(repo.path, EXPORT, through=before.sequence) == before
        older = repo.query(session=EXPORT, query="Original private text", live_read_pin=before)
        assert len(older["messages"]) == 1 and not older["messages"][0].get("is_recalled")
        notice = _publish_notice(store, repo)
        page = query_wechat_history(copies.store, session=EXPORT, page=sys.maxsize, strict_timeline=True,
                                    live_read_pin=after)
        items = {item.content_text: item for item in page.items}
        retained = items["Original private text"]
        assert retained.messaging["is_recalled"] and retained.messaging["recalled_notice_ids"] == [notice]
        assert retained.messaging["viewer_display_name"] == "Peer name"
        assert retained.author_label == PEER
        assert items["Sent text"].messaging["viewer_display_name"] == "Owner name"
        assert all(item.conversation_id == EXPORT for item in page.items)
        assert not any("recalled a message" in text for text in items)
        assert any("Private event body" in text for text in items)
        history = notice_history(copies.store, EXPORT)
        assert [(e["message_id"], e["original_message_id"]) for e in history["events"]] == [
            (notice, retained.stable_id)
        ]
        assert session_read_pin(repo.path, NATIVE).rows == 3


@pytest.mark.parametrize("change", [
    "UPDATE partitions SET identity_status='Unconfirmed' WHERE source_label='HTML export'",
    "UPDATE partitions SET account_id='other' WHERE source_label='HTML export'",
    "UPDATE conversations SET peer_id='wxid_other' WHERE partition_id LIKE 'ios-%'",
    "UPDATE conversations SET kind='group' WHERE partition_id LIKE 'ios-%'",
    "UPDATE conversations SET id='changed' WHERE partition_id LIKE 'ios-%'",
    "INSERT INTO conversations SELECT 'duplicate',partition_id,account_key,peer_id,title,kind,0,0,0,'','','' "
    "FROM conversations WHERE partition_id LIKE 'ios-%'",
])
def test_export_never_borrows_a_different_or_ambiguous_chat(copies, change):
    repo = copies.repository
    with closing(LiveStore(copies.store)) as store:
        store.publish(OWNER, SHARD, {"frame": 1}, [_native(_event("Other text"))])
        with closing(sqlite3.connect(repo.path)) as db, db:
            db.execute(change)
        assert not session_read_pin(repo.path, EXPORT).rows
        assert not repo.query(session=EXPORT, query="Other text")["messages"]


def test_a_verified_mac_row_in_the_export_can_use_the_native_contact_without_trusting_export_text(copies):
    with closing(sqlite3.connect(copies.repository.path)) as db:
        db.row_factory = sqlite3.Row
        current = dict(db.execute(
            "SELECT c.*,p.identity_status,p.account_id FROM conversations c "
            "JOIN partitions p ON p.id=c.partition_id WHERE c.id=?", (EXPORT,),
        ).fetchone())
        db.execute("CREATE TEMP TABLE macos_recovery_validated(ready INTEGER)")
        db.execute("CREATE TEMP TABLE macos_recovery_messages(id TEXT,provenance TEXT,text TEXT)")
        receipt = {
            "account_id": OWNER, "peer_id": PEER, "session_id": EXPORT,
            "authenticated_pages": True, "integrity_check": "ok",
        }
        rows = [
            dict(id=str(i), conversation_id=EXPORT, direction="received", sender_id=PEER, text="Same",
                 provenance=json.dumps({"macos_recovery": {**receipt, **change}}))
            for i, change in enumerate(({}, {"peer_id": "other"}, {"session_id": NATIVE}, {}))
        ]
        db.executemany("INSERT INTO macos_recovery_messages VALUES(:id,:provenance,:text)", rows[:3])
        mark_mac_recovery_rows(db, rows)
        # The caller's conversation metadata must match the independently verified route.
        for changed in ({"account_id": "other"}, {"peer_id": "other"}):
            mismatch = dict(rows[0], sender_id=changed.get("peer_id", PEER))
            mismatch["provenance"] = json.dumps({"macos_recovery": {**receipt, **changed}})
            db.execute("UPDATE macos_recovery_messages SET provenance=:provenance WHERE id=:id", mismatch)
            mark_mac_recovery_rows(db, [mismatch])
            mark_direct_senders(db, {**current, **changed}, [mismatch])
            assert "_direct_sender_partition" not in mismatch
        mark_direct_senders(db, current, rows)
        assert [row.get("_direct_sender_partition") for row in rows] == [fixture.NATIVE, None, None, None]
