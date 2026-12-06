"""Read-only recall matching stays scoped to visible and evidenced archive rows.

Code version: v1.0.0-codex.0
"""

from contextlib import closing
import json
import sqlite3

import pytest

from app.core.wechat_recall_originals import retained_recall_originals
from tests import test_wechat_conversation_events as fixture


event_store = fixture.event_store


@pytest.fixture
def archive(event_store):
    with closing(sqlite3.connect(event_store.repository.path)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("UPDATE conversations SET partition_id=?", (fixture.NATIVE,))
        conversation = dict(connection.execute(
            "SELECT c.*,p.account_id,p.identity_status FROM conversations c "
            "JOIN partitions p ON p.id=c.partition_id"
        ).fetchone())
        yield connection, conversation, [pair[1] for pair in event_store.ids]


def _proof(connection, message_id):
    return json.loads(connection.execute(
        "SELECT provenance FROM messages WHERE id=?", (message_id,)
    ).fetchone()[0])


def _change(connection, message_id, **fields):
    proof = {**_proof(connection, message_id), **fields}
    connection.execute("UPDATE messages SET provenance=? WHERE id=?", (json.dumps(proof), message_id))


def _event(connection, message_id):
    return {"message_id": "notice-" + message_id, "target_server_id": _proof(connection, message_id)["server_id"]}


def test_many_notices_share_one_scoped_primary_probe(archive):
    connection, conversation, ids = archive
    notices = [_event(connection, original) for original in ids]
    queries = []
    connection.set_trace_callback(queries.append)
    assert retained_recall_originals(connection, "main.messages", conversation, notices) == {
        notice["message_id"]: original for notice, original in zip(notices, ids)
    }
    assert len([q for q in queries if "FROM main.messages WHERE conversation_id=" in q and "json_extract" in q]) == 1


def test_no_sql_for_flat_notices_local_ids_and_unverified_scope(archive):
    connection, conversation, ids = archive
    valid = _event(connection, ids[0])
    queries = []
    connection.set_trace_callback(queries.append)
    for target in (None, "", "-44", "9223372036854775808", 123, "002"):
        assert not retained_recall_originals(connection, "messages", conversation, [
            {"message_id": "notice", "msgid": "45", "target_server_id": target}
        ])
    assert not retained_recall_originals(connection, "messages", {
        **conversation, "identity_status": "Unverified"
    }, [valid])
    assert queries == []


def test_conflicts_invisible_rows_and_wrong_peer_do_not_link(archive):
    connection, conversation, ids = archive
    notice = _event(connection, ids[0])
    _change(connection, ids[1], server_id=notice["target_server_id"])
    assert not retained_recall_originals(connection, "main.messages", conversation, [notice])
    connection.execute(
        "CREATE TEMP VIEW visible AS SELECT * FROM main.messages WHERE ordinal<>102"
    )
    assert retained_recall_originals(connection, "temp.visible", conversation, [notice]) == {
        notice["message_id"]: ids[0]
    }
    assert not retained_recall_originals(connection, "temp.visible", {
        **conversation, "peer_id": "other@chatroom"
    }, [notice])


def test_notice_placeholder_and_card(archive):
    connection, conversation, ids = archive
    notices = [_event(connection, original) for original in ids]
    _change(connection, ids[0], message_type=10002, text_extraction_kind="system_text")
    _change(connection, ids[1], message_type=49, text_extraction_kind="resource_placeholder",
            resource_reference={"kind": "app"})
    _change(connection, ids[2], message_type=49, text_extraction_kind="resource_placeholder",
            resource_reference={"kind": "app", "safe_title": "Synthetic video"})
    assert retained_recall_originals(connection, "messages", conversation, notices) == {
        notices[2]["message_id"]: ids[2]
    }


def test_mac_requires_scoped_index_and_matching_validated_row(archive):
    connection, conversation, ids = archive
    connection.execute("ATTACH ':memory:' AS macos_recovery_bank")
    connection.executescript("""
        CREATE TABLE macos_recovery_bank.messages AS SELECT * FROM main.messages WHERE 0;
        CREATE TABLE macos_recovery_bank.event_keys(account_id,peer_id,server_id,message_id);
        CREATE INDEX macos_recovery_bank.event_server_scope ON event_keys(account_id,peer_id,server_id);
        CREATE TEMP TABLE macos_recovery_bank_validated(ready);
        CREATE TEMP VIEW visible AS SELECT * FROM main.messages UNION ALL SELECT * FROM macos_recovery_bank.messages;
    """)
    server = "821111111111111111"
    row = dict(connection.execute("SELECT * FROM main.messages WHERE id=?", (ids[0],)).fetchone())
    row.update(id="mac-message", provenance=json.dumps({
        "server_id": server, "message_type": 1, "text_extraction_kind": "plain_text",
        "macos_recovery": {
            "account_id": fixture.OWNER, "peer_id": fixture.PEER, "session_id": fixture.SESSION,
            "server_id": server, "authenticated_pages": True, "integrity_check": "ok",
        },
    }))
    connection.execute(
        "INSERT INTO macos_recovery_bank.messages VALUES(" + ",".join("?" for _ in row) + ")",
        tuple(row.values()),
    )
    connection.execute("INSERT INTO macos_recovery_bank.event_keys VALUES(?,?,?,?)",
                       (fixture.OWNER, "other-room", server, row["id"]))
    notice = {"message_id": "recall", "target_server_id": server}
    assert not retained_recall_originals(connection, "visible", conversation, [notice])
    connection.execute("UPDATE macos_recovery_bank.event_keys SET peer_id=?", (fixture.PEER,))
    assert retained_recall_originals(connection, "visible", conversation, [notice]) == {"recall": row["id"]}
    connection.execute("DROP TABLE macos_recovery_bank_validated")
    assert not retained_recall_originals(connection, "visible", conversation, [notice])


def test_ipad_requires_an_accepted_supplement_in_the_same_peer(archive):
    connection, conversation, ids = archive
    connection.execute("ATTACH ':memory:' AS ipad_data")
    connection.executescript("""
        CREATE TABLE ipad_data.messages AS SELECT * FROM main.messages WHERE 0;
        CREATE TABLE ipad_data.repairs AS SELECT * FROM main.messages WHERE 0;
        CREATE TEMP TABLE ipad_card_aliases(id,preferred);
        CREATE TEMP TABLE ipad_active_repairs(id);
        CREATE TEMP VIEW ipad_additions AS SELECT * FROM ipad_data.messages;
        CREATE TEMP VIEW ipad_timeline_messages AS SELECT * FROM main.messages UNION ALL SELECT * FROM ipad_additions;
    """)
    row = dict(connection.execute("SELECT * FROM main.messages WHERE id=?", (ids[0],)).fetchone())
    server = "821111111111111112"
    proof = {
        "server_id": server, "message_type": 49, "text_extraction_kind": "quoted_reply",
        "ipad_supplement": {
            "peer_id": fixture.PEER, "account_id": fixture.OWNER,
            "source_file": "Synthetic", "snapshot_id": "synthetic-snapshot",
        },
    }
    row.update(id="ipad-message", provenance=json.dumps(proof))
    connection.execute(
        "INSERT INTO ipad_data.messages VALUES(" + ",".join("?" for _ in row) + ")",
        tuple(row.values()),
    )
    notice = {"message_id": "notice", "target_server_id": server}
    assert retained_recall_originals(connection, "ipad_timeline_messages", conversation, [notice]) == {
        "notice": row["id"]
    }
    proof["ipad_supplement"]["account_id"] = "wxid_someone_else"
    connection.execute("UPDATE ipad_data.messages SET provenance=?", (json.dumps(proof),))
    assert not retained_recall_originals(connection, "ipad_timeline_messages", conversation, [notice])


def test_conflicting_targets_for_a_single_notice_fail_closed(archive):
    connection, conversation, ids = archive
    events = [{**_event(connection, item), "message_id": "same-notice"} for item in ids]
    assert retained_recall_originals(connection, "main.messages", conversation, events) == {}
