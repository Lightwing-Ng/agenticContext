"""Exercise checkpoint atomicity and the normal timeline using synthetic accounts.

Code version: v1.3.0-codex.0
"""

from contextlib import closing
import hashlib
import os
import sqlite3

import pytest

from app.core.owner_only_files import (
    ensure_owner_only_directory,
    owner_only_directory_problem,
    owner_only_problem,
)
from app.core.wechat_contact_analysis import message_source_location
from app.core.wechat_live_store import LiveReadSourceChanged, LiveStore, session_read_pin, session_revision
from app.core.wechat_notice_history import notice_history
from tests import test_wechat_conversation_events as fixture


event_store = fixture.event_store


def _event(body, *, recall=False):
    sender = "" if recall else fixture.PEER
    metadata = (
        {"text_extraction_kind": "system_text", "system_message_subtype": "revokemsg",
         "system_source_ids": {"newmsgid": "127"}}
        if recall else {"text_extraction_kind": "plain_text"}
    )
    return {
        "peer_id": fixture.PEER, "session_id": fixture.SESSION,
        "message": {
            "local_id": 321, "local_type": 10000 if recall else 1,
            "server_id": "127", "sender_id": sender, "sender_label": sender or "System Message",
            "create_time": 1800000010, "direction": "unknown" if recall else "received",
            "content_sha256": hashlib.sha256(body.encode()).hexdigest(),
            "native_text": {**metadata, "text": body}, "text": body,
        },
    }


def test_transaction_rolls_back_and_replay_is_unique(event_store):
    args = fixture.OWNER, "message/message_6.db"
    event = _event("before recall")
    with closing(LiveStore(event_store.store)) as store:
        assert store.publish(*args, {"frame": 1}, [event], expected=None) == 1
        assert owner_only_directory_problem(store.path.parent) == ""
        assert owner_only_problem(store.path) == ""
        assert store.publish(*args, {"frame": 1}, [event], expected={"frame": 1}) == 0
        with pytest.raises(KeyError):
            store.publish(*args, {"frame": 2}, [_event("different"), {}], gap=True)
        assert store.checkpoint(*args) == {"frame": 1}
        assert store.last_gap(*args) is None
        with pytest.raises(ValueError, match="checkpoint changed"):
            store.publish(*args, {"frame": 3}, [], expected=None)
    with closing(LiveStore(event_store.store)) as store:
        assert store.checkpoint(*args) == {"frame": 1}
        assert session_revision(event_store.repository.path, fixture.SESSION) == 1
        assert store.publish(*args, {"frame": 2}, [], gap=True) == 0
    with closing(LiveStore(event_store.store)) as store:
        assert store.last_gap(*args) == {"frame": 2}


def test_existing_nonprivate_database_is_rejected_without_changes(event_store):
    with closing(LiveStore(event_store.store)) as store:
        store.path.parent.mkdir(parents=True)
        ensure_owner_only_directory(store.path.parent)
        store.path.write_bytes(b"existing contents")
        if os.name != "nt":
            store.path.chmod(0o644)
        assert owner_only_problem(store.path)

        with pytest.raises(PermissionError, match="owner-private database"):
            store.checkpoint(fixture.OWNER, "message/message_0.db")
        with pytest.raises(PermissionError, match="private local storage"):
            session_revision(event_store.repository.path, fixture.SESSION)
        assert store.path.read_bytes() == b"existing contents"


def test_existing_nonprivate_directory_is_rejected_without_creating_a_database(event_store):
    with closing(LiveStore(event_store.store)) as store:
        store.path.parent.mkdir(parents=True)
        if os.name != "nt":
            store.path.parent.chmod(0o755)
        assert owner_only_directory_problem(store.path.parent)

        with pytest.raises(PermissionError, match="owner-private directory"):
            store.checkpoint(fixture.OWNER, "message/message_0.db")
        assert not store.path.exists()


def test_paired_notice_link_opens_the_retained_original(event_store):
    repo = event_store.repository
    with closing(sqlite3.connect(repo.path)) as db, db:
        db.execute("UPDATE conversations SET partition_id=?", (fixture.NATIVE,))
    with closing(LiveStore(event_store.store)) as store:
        store.publish(fixture.OWNER, "message/message_0.db", {"frame": 2}, [
            _event("Original text"), _event('"Sender" recalled a message', recall=True),
        ])
        result = repo.query(session=fixture.SESSION, strict_timeline=True)
        rows = [r for r in result["messages"] if r["ordinal"] in (642, 643)]
        assert [r["text"] for r in rows] == ["Original text"]
        original = rows[0]
        assert original["is_recalled"]
        assert result["current"]["message_count"] == result["count"]
        notices = notice_history(event_store.store, fixture.SESSION)
        recall = next(item for item in notices["events"] if item.get("original_message_id") == original["id"])
        assert original["recalled_notice_ids"] == [recall["message_id"]]
        for identifier in (original["id"], recall["message_id"]):
            link = message_source_location(event_store.store, identifier, page_size=1)
            assert link["conversation_id"] == fixture.SESSION
            assert link["anchor_id"] == "wechat_message_" + original["id"]
            page = repo.query(session=fixture.SESSION, strict_timeline=True, page_size=1, page=link["page"])
            assert [r["id"] for r in page["messages"]] == [original["id"]]
        other = _event("wrong scope")
        store.publish("wxid_another", "message/message_0.db", {"frame": 3}, [other])
        result = repo.query(session=fixture.SESSION, strict_timeline=True)
        assert "wrong scope" not in [r["text"] for r in result["messages"]]


def test_bounded_timeline_rejects_a_temporary_live_database_replacement(event_store, tmp_path):
    repo = event_store.repository
    shard = "message/message_0.db"
    with closing(LiveStore(event_store.store)) as original, closing(LiveStore(tmp_path / "other")) as replacement:
        original.publish(fixture.OWNER, shard, {"frame": 1}, [_event("Original live event")])
        replacement.publish(fixture.OWNER, shard, {"frame": 1}, [_event("Replacement live event")])
    saved = original.path.with_name("preserved.sqlite3")
    pin = session_read_pin(repo.path, fixture.SESSION)
    os.replace(original.path, saved)
    os.replace(replacement.path, original.path)
    try:
        assert session_revision(repo.path, fixture.SESSION) == pin.sequence == 1
        with pytest.raises(LiveReadSourceChanged):
            repo.query(session=fixture.SESSION, strict_timeline=True, live_read_pin=pin)
    finally:
        os.replace(saved, original.path)
    assert session_read_pin(repo.path, fixture.SESSION) == pin
    page = repo.query(session=fixture.SESSION, strict_timeline=True, live_read_pin=pin)
    assert "Original live event" in [row["text"] for row in page["messages"]]


def test_archive_publication_deduplicates_and_preserves_live_link(event_store):
    repo = event_store.repository
    with closing(LiveStore(event_store.store)) as store:
        store.publish(fixture.OWNER, "message/message_0.db", {"frame": 2}, [_event("Preserved")])
        result = repo.query(session=fixture.SESSION)
        live = next(row for row in result["messages"] if row["text"] == "Preserved")
        account = "account:" + fixture.OWNER
        assert repo.query(account=account)["message_count"] == result["count"]
        with closing(sqlite3.connect(repo.path)) as conn, conn:
            archived = dict(live)
            archived["id"] = hashlib.sha256(b"another-publication").hexdigest()
            archived["provenance"] = '{"message_type":1,"text_extraction_kind":"plain_text","server_id":"127"}'
            names = [col[1] for col in conn.execute("PRAGMA table_info(messages)")]
            conn.execute("INSERT INTO messages VALUES(" + ",".join("?" for _ in names) + ")",
                         [archived[key] for key in names])
            conn.execute("UPDATE conversations SET message_count=message_count+1 WHERE id=?", (fixture.SESSION,))
        merged = repo.query(session=fixture.SESSION)
        assert [r["id"] for r in merged["messages"] if r["text"] == "Preserved"] == [archived["id"]]
        assert repo.query(account=account)["message_count"] == merged["count"] == result["count"]
        link = message_source_location(event_store.store, live["id"])
        assert link["anchor_id"] == "wechat_message_" + archived["id"]


def test_live_overlap_follows_the_selected_archive_projection_and_read_boundary(event_store):
    from app.core.wechat_live_store import live_timeline

    history = event_store.repository.path
    scope = {
        "id": fixture.SESSION, "account_id": fixture.OWNER, "account_key": "account:" + fixture.OWNER,
        "peer_id": fixture.PEER,
    }
    shard = "message/message_0.db"
    with closing(LiveStore(event_store.store)) as store:
        store.publish(fixture.OWNER, shard, {"frame": 1}, [_event("First")])
        boundary = session_read_pin(history, fixture.SESSION)
        store.publish(fixture.OWNER, shard, {"frame": 2}, [_event("Later")])
    # ATTACH inherits URI support from the connection, including on Windows.
    with closing(sqlite3.connect(history.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        def visible(source):
            table = live_timeline(connection, history, source, scope, read_pin=boundary)
            return list(connection.execute(f"SELECT id,text FROM {table}"))

        connection.execute("CREATE TEMP TABLE empty_projection AS SELECT * FROM messages LIMIT 0")
        original, = visible("temp.empty_projection")
        assert original[1] == "First"
        connection.execute("CREATE TEMP TABLE merged_projection AS SELECT * FROM temp.live_timeline")
        connection.execute("UPDATE merged_projection SET id='archive'")
        assert visible("temp.merged_projection") == [("archive", "First")]
        # Same-time observations are candidates only. The full event must match.
        for change in (
            "text='Other'", "provenance='invalid'", "conversation_id='another'",
            "provenance=json_set(provenance,'$.server_id','999')",
            "provenance=json_set(provenance,'$.message_type',10000)",
        ):
            connection.execute("SAVEPOINT variant")
            connection.execute("UPDATE merged_projection SET " + change)
            assert original in visible("temp.merged_projection")
            connection.execute("ROLLBACK TO variant")
            connection.execute("RELEASE variant")
        connection.execute("CREATE TEMP VIEW duplicate_projection AS "
                           "SELECT * FROM merged_projection UNION ALL SELECT * FROM merged_projection")
        assert visible("temp.duplicate_projection") == [("archive", "First")] * 2
        assert visible("temp.empty_projection") == [original]
        current = session_read_pin(history, fixture.SESSION)
        assert current.sequence > boundary.sequence
        with pytest.raises(LiveReadSourceChanged):
            live_timeline(connection, history, "temp.empty_projection", scope, read_pin=current)
        with pytest.raises(LiveReadSourceChanged):
            live_timeline(connection, history, "temp.empty_projection", dict(scope, peer_id="another"),
                          read_pin=boundary)
        assert visible("temp.empty_projection") == [original]


def test_discovered_group_events_retain_identity_through_legacy_route_repair(event_store):
    from app.core.wechat_archive import _identifier
    from app.core.wechat_live_store import live_message_conversation

    owner = fixture.OWNER
    room = "12345@chatroom"
    session = "wechat:" + _identifier(fixture.NATIVE, room)
    history = event_store.repository.path
    def scoped(peer, body):
        return dict(_event(body), peer_id=peer, session_id="")

    with closing(LiveStore(event_store.store)) as store:
        store.publish(owner, "message/message_0.db", {"frame": 1}, [
            scoped(room, "Group row"), scoped("wxid_unmapped", "Private row"),
        ])
        store.publish("other_account", "message/message_0.db", {"frame": 2}, [scoped(room, "Other account")])
        assert session_revision(history, session) == 1
        with closing(sqlite3.connect(store.path)) as conn, conn:
            identifier = conn.execute("SELECT id FROM events WHERE conversation_id=?", (session,)).fetchone()[0]
            conn.execute("UPDATE events SET conversation_id='' WHERE peer=?", (room,))
        assert live_message_conversation(history, identifier) is None
        assert store.route_saved_groups(owner) == 1
        assert store.route_saved_groups(owner) == 0
        assert live_message_conversation(history, identifier) == session
        assert session_revision(history, session) == 1
        assert store.checkpoint(owner, "message/message_0.db") == {"frame": 1}
        with closing(sqlite3.connect(store.path)) as conn:
            assert conn.execute("SELECT count(*) FROM events WHERE conversation_id=''").fetchone()[0] == 2


def test_live_group_rows_match_the_verified_detail_route_and_scope(event_store):
    from app.core.wechat_archive import _identifier
    from app.core.wechat_live_store import live_account_sessions, live_group_rows

    owner = fixture.OWNER
    account = "account:" + owner
    peer = "12345@chatroom"
    session = "wechat:" + _identifier(fixture.NATIVE, peer)
    repo = event_store.repository
    shard = "message/message_0.db"
    first = dict(_event("First"), peer_id=peer, session_id="")
    second = dict(_event("Second"), peer_id=peer, session_id=session)
    second["message"].update(server_id="128", create_time=1800000030)
    with closing(sqlite3.connect(repo.path)) as archive, closing(LiveStore(event_store.store)) as live:
        assert live_group_rows(archive, repo.path, account) == []
        live.publish(owner, shard, {"frame": 1}, [
            second, first, dict(_event("Private"), session_id=""),
            dict(_event("Wrong peer"), peer_id="54321@chatroom", session_id=session),
            dict(_event("Wrong route"), peer_id=peer),
        ])
        live.publish("wxid_other", shard, {"frame": 1}, [
            dict(_event("Foreign"), peer_id=peer, session_id=session),
        ])
        row, = live_group_rows(archive, repo.path, account)
        assert row[:7] == [session, fixture.NATIVE, account, peer, peer, "group", 2]
        pins = live_account_sessions(repo.path, account, peers={fixture.SESSION: fixture.PEER})
        assert set(pins) == {session}
        assert (pins[session].rows, pins[session].sequence) == (2, 2)
        detail = repo.query(account=account, kind="group", session=session, strict_timeline=True)
        assert detail["current"]["id"] == session
        assert [message["text"] for message in detail["messages"]] == ["First", "Second"]
        assert row[7:9] == [message["time_sort"] for message in detail["messages"]]
        assert row[9:11] == [message["timestamp_value"] for message in detail["messages"]]
        assert live_group_rows(archive, repo.path, account, existing=[session]) == []
        assert live_group_rows(archive, repo.path, "account:wxid_other") == []
        archive.execute("INSERT INTO conversations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", row)
        assert live_group_rows(archive, repo.path, account) == []
        archive.rollback()
        archive.execute("UPDATE partitions SET identity_status='Corroborated export ID' WHERE id=?", (fixture.NATIVE,))
        assert live_group_rows(archive, repo.path, account) == []


def test_live_account_revisions_follow_only_routed_events_and_late_file_evidence(event_store):
    from dataclasses import replace

    from app.core.wechat_live_store import live_account_revision, live_account_sessions

    history = event_store.repository.path
    account = "account:" + fixture.OWNER
    shard = "message/message_0.db"
    assert live_account_revision(history, account) == ()
    assert live_account_sessions(history, account) == {}
    with closing(LiveStore(event_store.store)) as live:
        live.publish(fixture.OWNER, shard, {"frame": 1}, [
            dict(_event("Unfiled"), session_id=""), _event("Routed"),
        ])
        revision = live_account_revision(history, account)
        pin = session_read_pin(history, fixture.SESSION)
        assert (pin.rows, pin.sequence) == (1, 2)
        assert live_account_sessions(history, account) == {fixture.SESSION: pin}
        assert revision == live_account_revision(history, "")
        live.publish("wxid_other", shard, {"frame": 1}, [_event("Foreign")])
        assert revision == live_account_revision(history, account)
        assert revision != live_account_revision(history, "")
        with closing(sqlite3.connect(live.path)) as db, db:
            db.execute("INSERT INTO media_locators SELECT id,? FROM events WHERE sequence=3", ("a" * 32,))
            db.execute(
                "INSERT INTO retained_media SELECT id,account,'wrong','image',?,'.png',1 FROM events WHERE sequence=2",
                ("a" * 64,),
            )
            db.commit()
            assert revision == live_account_revision(history, account)
            assert live_account_sessions(history, account) == {fixture.SESSION: pin}
            db.execute("INSERT INTO media_locators SELECT id,? FROM events WHERE sequence=2", ("b" * 32,))
            db.commit()
            located = live_account_revision(history, account)
            assert revision != located
            assert live_account_sessions(history, account) == {fixture.SESSION: replace(pin, locator_revision=2)}
            db.execute("UPDATE retained_media SET peer=?", (fixture.PEER,))
            db.commit()
            assert live_account_revision(history, account) != located
            assert live_account_sessions(history, account) == {
                fixture.SESSION: replace(pin, locator_revision=2, media_revision=1),
            }
            db.execute("DROP TABLE retained_media")
            db.execute("DROP TABLE media_locators")
            db.execute("DROP INDEX live_account_routes")
            assert revision == live_account_revision(history, account)
            assert live_account_sessions(history, account) == {fixture.SESSION: pin}
