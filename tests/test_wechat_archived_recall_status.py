"""Archived recall status follows verified source notices across message pages.

Code version: v1.1.0-codex.0
"""

from contextlib import closing
from datetime import UTC, datetime
import hashlib
import json
import sqlite3

import pytest

from app.core import wechat_recall_originals
from app.core.wechat_archived_recall_status import archived_recall_pairs
from app.core.wechat_history_browser import query_wechat_history
from app.core.wechat_live_store import LiveStore, session_read_pin
from app.core.wechat_notice_history import notice_history
from tests import test_wechat_live_store as live
from tests import test_wechat_recall_originals as fixture
from tests.test_wechat_conversation_events import NATIVE, OWNER, SESSION


archive = fixture.archive
event_store = fixture.event_store


@pytest.fixture
def generation(archive, tmp_path):
    return {
        "status": "ready", "session": archive[1]["id"], "display_count": 6,
        "fingerprint": str(tmp_path),
    }


def _notice(connection, notice, target):
    fixture._change(
        connection, notice, message_type=10000, text_extraction_kind="system_text",
        system_message_subtype="revokemsg", system_source_ids={"revokemsg/newmsgid": target},
    )
    connection.execute("UPDATE messages SET text=? WHERE id=?", ('"Someone" recalled a message', notice))


def test_archived_explicit_target_cached_across_pages(archive, generation):
    db, conversation, (original, notice, ordinary) = archive
    _notice(db, notice, fixture._proof(db, original)["server_id"])
    _notice(db, ordinary, "")
    queries = []
    db.set_trace_callback(queries.append)
    assert archived_recall_pairs(db, "messages", conversation, generation) == {notice: original}
    assert any("FROM main.messages WHERE conversation_id=" in sql for sql in queries)
    queries.clear()
    assert archived_recall_pairs(db, "messages", conversation, generation) == {notice: original}
    assert all("messages WHERE" not in sql for sql in queries)
    db.execute("CREATE TEMP VIEW history_subset AS SELECT * FROM messages WHERE ordinal!=102")
    assert archived_recall_pairs(db, "history_subset", conversation, generation) == {}
    assert not archived_recall_pairs(db, "messages", {**conversation, "peer_id": "other-peer"}, generation)


def test_archive_pin_changes_recheck_unique_original_and_notice_source(archive, generation):
    db, conversation, (original, notice, other) = archive
    target = fixture._proof(db, original)["server_id"]
    _notice(db, notice, target)
    assert archived_recall_pairs(db, "messages", conversation, generation) == {notice: original}
    fixture._change(db, other, server_id=target)
    assert not archived_recall_pairs(db, "messages", conversation, {**generation, "fingerprint": "ambiguous"})
    fixture._change(db, other, server_id="12345")
    fixture._change(db, notice, source_snapshot=1)
    assert not archived_recall_pairs(db, "messages", conversation, {**generation, "fingerprint": "unverified"})


def test_legacy_xml_and_unpinned_scope(archive, generation):
    db, conversation, (original, notice, _) = archive
    target = fixture._proof(db, original)["server_id"]
    fixture._change(db, notice, message_type=10002, text_extraction_kind="system_text")
    xml = f'<sysmsg type="revokemsg"><revokemsg><newmsgid>{target}</newmsgid></revokemsg></sysmsg>'
    db.execute("UPDATE messages SET text=? WHERE id=?", (xml, notice))
    assert archived_recall_pairs(db, "messages", conversation, generation) == {notice: original}
    statements = []
    db.set_trace_callback(statements.append)
    for unavailable in (None, {**generation, "status": "bounded"}, {**generation, "session": "different"}):
        assert not archived_recall_pairs(db, "messages", conversation, unavailable)
    assert not statements


def _save_notice(event_store, target, *, verified=True):
    notice = event_store.ids[1][1]
    with closing(sqlite3.connect(event_store.repository.path)) as db, db:
        db.execute("UPDATE conversations SET partition_id=? WHERE id=?", (NATIVE, SESSION))
        _notice(db, notice, target)
        if not verified:
            fixture._change(db, notice, source_snapshot=1)
    return notice


def test_archived_notice_finds_only_the_scoped_live_original_and_honors_read_pins(event_store):
    notice = _save_notice(event_store, "127")
    repo = event_store.repository
    options = dict(session=SESSION, strict_timeline=True, recalled_only=True)
    with closing(LiveStore(event_store.store)) as store:
        wrong_peer = live._event("Other room")
        wrong_peer["peer_id"] = "wxid_other"
        store.publish(OWNER, "a", {"frame": 1}, [wrong_peer])
        store.publish("wxid_other", "b", {"frame": 1}, [live._event("Other account")])
        before = session_read_pin(repo.path, SESSION)
        assert not repo.query(**options)["messages"]

        store.publish(OWNER, "a", {"frame": 2}, [live._event("Retained body")])
        valid = session_read_pin(repo.path, SESSION)
        page = query_wechat_history(event_store.store, query="retained", **options)
        assert page.total_count == 1
        original, = page.items
        assert original.content_text == "Retained body"
        assert original.messaging["is_recalled"]
        assert original.messaging["recalled_notice_ids"] == [notice]
        notices = notice_history(event_store.store, SESSION)["events"]
        assert [(n["message_id"], n["original_message_id"]) for n in notices] == [(notice, original.stable_id)]
        assert not repo.query(**options, live_read_pin=before)["messages"]
        assert notice not in {r["id"] for r in repo.query(session=SESSION)["messages"]}

        store.publish(OWNER, "a", {"frame": 3}, [live._event("Conflicting body")])
        assert not repo.query(**options)["messages"]
        assert notice in {r["id"] for r in repo.query(session=SESSION)["messages"]}
        assert not notice_history(event_store.store, SESSION)["events"][0]["original_message_id"]
        assert [r["id"] for r in repo.query(**options, live_read_pin=valid)["messages"]] == [original.stable_id]


def test_unverified_archived_notice_cannot_recall_live_text(event_store):
    _save_notice(event_store, "127", verified=False)
    with closing(LiveStore(event_store.store)) as store:
        store.publish(OWNER, "a", {"frame": 1}, [live._event("Original text")])
        assert not event_store.repository.query(session=SESSION, recalled_only=True)["messages"]


@pytest.mark.parametrize("conflict", ["different_body", "different_type"])
def test_live_duplicate_keeps_archived_pair_but_conflicting_live_original_invalidates_it(
    event_store, monkeypatch, conflict,
):
    repo = event_store.repository
    original = event_store.ids[0][1]
    with closing(sqlite3.connect(repo.path)) as db, db:
        proof = fixture._proof(db, original)
        target = proof["server_id"]
        text, clock = db.execute("SELECT text,timestamp_value FROM messages WHERE id=?", (original,)).fetchone()
        # This fixture normally uses ordinal sort keys. Give the published
        # copy a native wall-clock sort key so it overlaps the Live row.
        db.execute("UPDATE messages SET time_sort=? WHERE id=?",
                   (datetime.fromisoformat(clock).replace(tzinfo=UTC).timestamp(), original))
    notice = _save_notice(event_store, target)
    options = dict(session=SESSION, recalled_only=True, strict_timeline=True)
    with closing(LiveStore(event_store.store)) as store:
        duplicate = live._event(text)
        duplicate["message"].update(server_id=target, create_time=proof["unix_timestamp"])
        store.publish(OWNER, "a", {"frame": 1}, [duplicate])
        # A hidden duplicate must not consume the budget for a visible original.
        with monkeypatch.context() as bounded:
            bounded.setattr(wechat_recall_originals, "_MAX_CANDIDATES", 1)
            retained, = repo.query(**options)["messages"]
        assert retained["id"] == original
        assert retained["recalled_notice_ids"] == [notice]

        different = live._event(text if conflict == "different_type" else "Conflicting live version")
        different["message"].update(server_id=target, create_time=proof["unix_timestamp"])
        if conflict == "different_type":
            different["message"]["local_type"] = 49
            different["message"]["native_text"]["text_extraction_kind"] = "quoted_reply"
        store.publish(OWNER, "a", {"frame": 2}, [different])
        assert not repo.query(**options)["messages"]
        assert not notice_history(event_store.store, SESSION)["events"][0]["original_message_id"]


@pytest.mark.parametrize("archived_target,live_target,paired", [
    ("987", "", False), ("987", "127", False), ("127", "987", False), ("127", "127", True),
])
def test_notice_aliases_must_agree_on_explicit_targets(event_store, archived_target, live_target, paired):
    repo = event_store.repository
    notice = _save_notice(event_store, archived_target)
    with closing(sqlite3.connect(repo.path)) as db, db:
        fixture._change(db, notice, server_id="127")
        text, clock = db.execute("SELECT text,timestamp_value FROM messages WHERE id=?", (notice,)).fetchone()
        db.execute("UPDATE messages SET time_sort=? WHERE id=?",
                   (datetime.fromisoformat(clock).replace(tzinfo=UTC).timestamp(), notice))
        created = fixture._proof(db, notice)["unix_timestamp"]
    with closing(LiveStore(event_store.store)) as store:
        body = live._event("Unrelated same-row version")
        alias = live._event(text, recall=True)
        body["message"]["create_time"] = alias["message"]["create_time"] = created
        alias["message"]["native_text"]["system_source_ids"] = {"newmsgid": live_target} if live_target else {}
        store.publish(OWNER, "a", {"frame": 1}, [body])
        store.publish(OWNER, "a", {"frame": 2}, [alias])
        filtered = repo.query(session=SESSION, recalled_only=True)["messages"]
        assert len(filtered) == int(paired)
        assert (notice in {r["id"] for r in repo.query(session=SESSION)["messages"]}) == (not paired)
        event, = notice_history(event_store.store, SESSION)["events"]
        assert event["message_id"] == notice
        assert event["original_message_id"] == (filtered[0]["id"] if paired else "")


@pytest.mark.parametrize("checksum,overlap", [("A" * 32, True), ("b" * 32, False), ("", True), (None, True)])
@pytest.mark.parametrize("delayed", [False, True])
def test_published_media_alias_does_not_move_a_badge_to_a_different_file(event_store, checksum, overlap, delayed):
    repo = event_store.repository
    with closing(LiveStore(event_store.store)) as store:
        image = live._event("[Image]")
        message = image["message"]
        del message["native_text"]
        message.update(local_type=3, resource={
            "kind": "image", "label": "[Image]", "native_time": message["create_time"], "checksum_md5": "a" * 32,
        })
        notice = live._event('"Sender" recalled a message', recall=True)
        notice["message"]["native_text"]["system_source_ids"] = {}
        if delayed:
            del message["resource"]["checksum_md5"]
            store.publish(OWNER, "a", {"frame": 0}, [image])
            message["resource"]["checksum_md5"] = "a" * 32
        store.publish(OWNER, "a", {"frame": 1}, [image])
        store.publish(OWNER, "a", {"frame": 2}, [notice])
        with closing(sqlite3.connect(store.path)) as capture, closing(sqlite3.connect(repo.path)) as db, db:
            capture.row_factory = sqlite3.Row
            row = dict(capture.execute("SELECT * FROM events WHERE sequence=1").fetchone())
            identifier = row["id"]
            published = hashlib.sha256(b"published image").hexdigest()
            proof = json.loads(row["provenance"])
            del proof["live_capture"]
            if checksum is None:
                proof["resource_reference"].pop("checksum_md5", None)
            else:
                proof["resource_reference"]["checksum_md5"] = checksum
            row.update(id=published, provenance=json.dumps(proof), search_text="[image]")
            columns = [r[1] for r in db.execute("PRAGMA table_info(messages)")]
            db.execute("INSERT INTO messages VALUES(" + ",".join("?" for _ in columns) + ")",
                       [row[key] for key in columns])
            db.execute("UPDATE conversations SET partition_id=?,message_count=message_count+1", (NATIVE,))
        page = repo.query(session=SESSION, strict_timeline=True)
        visible = {r["id"] for r in page["messages"]}
        assert published in visible and (identifier in visible) == (not overlap)
        filtered = repo.query(session=SESSION, recalled_only=True, strict_timeline=True)
        assert [r["id"] for r in filtered["messages"]] == [published if overlap else identifier]
