"""Archived recall status follows verified source notices across message pages.

Code version: v1.0.0-codex.0
"""

import pytest

from app.core.wechat_archived_recall_status import archived_recall_pairs
from tests import test_wechat_recall_originals as fixture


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
