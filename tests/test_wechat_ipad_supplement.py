"""Keep published iPad additions and exact placeholder repairs monotonic.

Code version: v1.0.1-codex.0
"""

from contextlib import closing
import hashlib
import json
import sqlite3

from app.core import wechat_archive as archive
from app.core import wechat_ipad_supplement as ipad


def message(identifier, scope, server, text, *, placeholder=False, time=1):
    provenance = {
        "server_id": str(server), "message_type": 49, "unix_timestamp": time,
        "text_extraction_kind": "resource_placeholder" if placeholder else "quoted_reply",
    }
    if placeholder:
        provenance["resource_reference"] = {"kind": "app", "account_id": "wxid_fixture", "peer_id": "peer"}
    else:
        provenance["ipad_supplement"] = {"snapshot_id": "ipad-1", "source_file": "iPad backup", "account_id": "wxid_fixture", "peer_id": "peer"}
    return dict(zip(ipad.COLUMNS, (
        archive._identifier(identifier), scope, 0, "peer", "Peer", "received", text, float(time),
        str(time), str(time), "UTC", json.dumps(provenance), "[]", text.casefold(),
    ), strict=True))


def insert(connection, table, row):
    args = tuple(row.values())
    connection.execute(f"INSERT INTO {table} VALUES(" + ",".join("?" for _ in args) + ")", args)


def fixture(tmp_path):
    history = archive.wechat_archive_path(tmp_path)
    history.parent.mkdir(parents=True)
    history.with_name("contacts.sqlite3").touch()
    owner = "wxid_fixture"
    partition = "ios-" + hashlib.md5(owner.encode()).hexdigest()
    def conversation(peer):
        return dict(zip(ipad.CONVERSATION_COLUMNS, (
            "wechat:" + archive._identifier(partition, peer), partition, "account:" + owner, peer,
            "Verified title", "direct", 2, 1., 2., "1", "2", "Existing readable record",
        ), strict=True))
    scope, fresh = conversation("peer"), conversation("new_peer")
    old = message("old", scope["id"], 1, "[App message]", placeholder=True)
    readable = message("existing", scope["id"], 2, "Existing readable record", time=2)
    with closing(sqlite3.connect(history)) as base:
        base.executescript(archive._SCHEMA)
        base.execute("INSERT INTO partitions VALUES(?,?,?,?,?,?,?,?)", (
            partition, scope["account_key"], owner, owner, "Verified archive ID", "iPhone archive", "iPhone", "",
        ))
        insert(base, "conversations", scope)
        insert(base, "messages", old)
        insert(base, "messages", readable)
        base.commit()
        fingerprint = archive.wechat_history_partition_fingerprint(base)
    repaired = message("old", scope["id"], 1, "Recovered quote")
    added = message("added", scope["id"], 3, "New from iPad", time=3)
    separate = message("separate", fresh["id"], 4, "A new conversation", time=4)
    with closing(sqlite3.connect(history.with_name(ipad.FILENAME))) as derived:
        derived.executescript(ipad.SCHEMA)
        derived.executemany("INSERT INTO archive_info VALUES(?,?)", (
            ("format", "1"), ("history_partitions_sha256", fingerprint),
            ("baseline_sha256", ipad.baseline_sha256(history)),
        ))
        for row in scope, fresh:
            insert(derived, "conversations", row)
        for row in separate, added:
            insert(derived, "messages", row)
        insert(derived, "repairs", repaired)
        derived.execute("INSERT INTO repair_targets VALUES(?,?)", (old["id"], ipad.row_sha256(old)))
        derived.commit()
    return history, scope, fresh, old, added, readable


def test_ipad_append_repair_scopes_and_verified_labels(tmp_path):
    history, scope, fresh, old, added, readable = fixture(tmp_path)
    repo = archive.WechatArchiveRepository(tmp_path)
    with closing(sqlite3.connect(history.as_uri(), uri=True)) as db:
        db.row_factory = sqlite3.Row
        conversations, messages, _ = repo._timeline_tables(db, archive._file_identity(history))
        assert messages == ipad.MESSAGE_TABLE
        rows = {row["id"]: dict(row) for row in db.execute(f"SELECT * FROM {messages}")}
        assert len(rows) == 4
        assert rows[old["id"]]["text"] == "Recovered quote"
        assert rows[readable["id"]]["text"] == readable["text"]
        result = {r["id"]: r for r in db.execute(f"SELECT * FROM {conversations}")}
        assert result[scope["id"]]["message_count"] == 3
        assert result[scope["id"]]["latest_text"] == added["text"]
        assert result[fresh["id"]]["message_count"] == 1
        ipad.mark_source_context(db, list(rows.values()))
        assert rows[added["id"]]["source_label"] == "iPad archive"
        assert "source_label" not in rows[readable["id"]]
        assert repo._timeline_conversation_id(db, added["id"]) == scope["id"]


def test_account_keyword_search_includes_conversations_only_present_on_ipad(tmp_path):
    history, scope, fresh, *_ = fixture(tmp_path)
    repository = archive.WechatArchiveRepository(tmp_path)
    reference = repository.query(kind="direct", query="A new conversation")
    scoped = repository.query(
        account=scope["account_key"], kind="direct", query="A new conversation",
        strict_timeline=True,
    )
    assert [row["id"] for row in scoped["conversations"]] == [fresh["id"]]
    assert scoped["conversations"] == reference["conversations"]
    assert scoped["message_count"] == reference["message_count"] == 1
    across_messages = repository.query(
        account=scope["account_key"], kind="direct", query="VERIFIED recovered ipad", strict_timeline=True,
    )
    assert [row["id"] for row in across_messages["conversations"]] == [scope["id"]]
    assert across_messages["message_count"] == 3
    pages = [repository.query(
        account=scope["account_key"], kind="direct", query="Verified", page=page, page_size=1,
        strict_timeline=True,
    ) for page in (1, 2)]
    assert {page["conversations"][0]["id"] for page in pages} == {fresh["id"], scope["id"]}
    assert all(page["count"] == 2 and page["pages"] == 2 and page["message_count"] == 4 for page in pages)


def test_newer_upstream_record_wins_and_duplicate_is_suppressed(tmp_path):
    history, scope, fresh, old, added, readable = fixture(tmp_path)
    with closing(sqlite3.connect(history)) as db:
        upstream = message("upstream-new", scope["id"], 3, added["text"], time=3)
        insert(db, "messages", upstream)
        db.execute("UPDATE messages SET text='Already repaired elsewhere' WHERE id=?", (old["id"],))
        db.execute("UPDATE conversations SET message_count=3 WHERE id=?", (scope["id"],))
        db.commit()
    with closing(sqlite3.connect(history.as_uri(), uri=True)) as db:
        db.row_factory = sqlite3.Row
        conversations, messages, status = ipad.attach_ipad_supplement(
            db, history, "main.conversations", "main.messages", conversation_id=scope["id"],
        )
        assert status == "ready"
        rows = {row["id"]: row for row in db.execute(f"SELECT * FROM {messages}")}
        assert set(rows) == {upstream["id"], old["id"], readable["id"]}
        assert rows[old["id"]]["text"] == "Already repaired elsewhere"
        assert db.execute(f"SELECT message_count FROM {conversations}").fetchall()[0][0] == 3


def test_rich_card_and_stale_partition_retain_original(tmp_path):
    history, scope, fresh, old, added, readable = fixture(tmp_path)
    candidate = message("old", scope["id"], 1, "Recovered quote")
    proof = json.loads(old["provenance"])
    proof["resource_reference"]["safe_title"] = "Previously readable title"
    old["provenance"] = json.dumps(proof)
    assert not ipad.can_repair(old, candidate, ipad.row_sha256(old))
    with closing(sqlite3.connect(history.as_uri(), uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("UPDATE partitions SET account_key='different'")
        assert ipad.attach_ipad_supplement(db, history, "main.conversations", "main.messages") == (
            "main.conversations", "main.messages", "invalid",
        )


def test_future_generic_card_cannot_hide_readable_ipad_text(tmp_path):
    history, scope, _fresh, _old, added, _readable = fixture(tmp_path)
    with closing(sqlite3.connect(history)) as db:
        upstream = message("future", scope["id"], 3, "[App message]", placeholder=True, time=3)
        insert(db, "messages", upstream)
        db.commit()
    with closing(sqlite3.connect(history.as_uri(), uri=True)) as db:
        db.row_factory = sqlite3.Row
        _, messages, status = ipad.attach_ipad_supplement(db, history, "main.conversations", "main.messages")
        assert status == "ready"
        assert db.execute(f"SELECT text FROM {messages} WHERE id=?", (added["id"],)).fetchone()[0] == added["text"]


def test_known_card_metadata_and_native_clocks_survive_repair(tmp_path):
    _history, sc, _fresh, old, _added, _readable = fixture(tmp_path)
    candidate = message("old", sc["id"], 1, "[App message]")
    before, after = (json.loads(row["provenance"]) for row in (old, candidate))
    after.update(text_extraction_kind="resource_placeholder", resource_reference={
        **before["resource_reference"], "safe_title": "An original title",
    })
    candidate["provenance"] = json.dumps(after)
    assert ipad.can_repair(old, candidate, ipad.row_sha256(old))
    after["resource_reference"].update(peer_id="another_peer")
    candidate["provenance"] = json.dumps(after)
    assert not ipad.can_repair(old, candidate, ipad.row_sha256(old))
    candidate["text"] = "Recovered app body"
    del after["resource_reference"]
    after["text_extraction_kind"] = "app_text"
    candidate["provenance"] = json.dumps(after)
    assert ipad.can_repair(old, candidate, ipad.row_sha256(old))
    after["unix_timestamp"] = 123
    candidate["provenance"] = json.dumps(after)
    assert not ipad.can_repair(old, candidate, ipad.row_sha256(old))
