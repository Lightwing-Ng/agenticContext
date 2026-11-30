"""Verify native scoped Finder card witnesses and conflicting input rejection.

Code version: v1.3.1-codex.0
"""

from contextlib import closing
from datetime import UTC, datetime
import hashlib
import json
import plistlib
import sqlite3

from PIL import Image
import pytest

from scripts import wechat_ipad_card_witness as cards
from scripts.inspect_wechat_backup_increment import DOMAIN, digest


VIDEO_INDEX_TEXT = "Shared card wording\nPlay count and attribution"


@pytest.fixture
def backup(tmp_path):
    root = tmp_path.resolve() / "ipad"
    root.mkdir()
    date = datetime(2026, 11, 28, 0)
    for name, value in (("Info", {"Product Type": "iPad9,1", "Last Backup Date": date}),
                        ("Status", {"SnapshotState": "finished"}), ("Manifest", {"IsEncrypted": False})):
        (root / (name + ".plist")).write_bytes(plistlib.dumps(value))
    owner, peer = "wxid_test", "test@chatroom"
    prefix = "Documents/" + cards.md5(owner) + "/"
    table = "Chat_" + cards.md5(peer)
    manifest = sqlite3.connect(root / "Manifest.db")
    manifest.execute("CREATE TABLE Files(domain,relativePath,fileID,flags)")

    def add(name):
        fid = hashlib.sha1((DOMAIN + "-" + name).encode(), usedforsecurity=False).hexdigest()
        manifest.execute("INSERT INTO Files VALUES (?,?,?,1)", (DOMAIN, name, fid))
        directory = root / fid[:2]
        directory.mkdir(exist_ok=True)
        return directory / fid

    add("Documents/LoginInfo2.dat").write_bytes(b"")
    add(cards.OWNER_PREFIX + owner).write_bytes(b"")
    relative = prefix + "DB/message_1.sqlite"
    native = add(relative)
    with closing(sqlite3.connect(native)) as db:
        db.execute(f"CREATE TABLE {table}(MesLocalID INTEGER PRIMARY KEY,MesSvrID,CreateTime,Type,Des,"
                   "Message,WCDB_CT_Message)")
        db.executemany(f"INSERT INTO {table} VALUES (?,?,?,?,?,?,?)",
                       ((i, 100+i, 1000+i, 49, 1, "original native body", 0) for i in range(1, 5)))
        for direct in ("first_contact", "different_contact"):
            direct_table = "Chat_" + cards.md5(direct)
            db.execute(f'CREATE TABLE {direct_table} AS SELECT * FROM {table} WHERE 0')
            db.execute(f"INSERT INTO {direct_table} VALUES(1,101,1001,49,0,'original native body',0)")
        db.commit()
    second = add(prefix + "DB/message_2.sqlite")
    with closing(sqlite3.connect(second)) as db:
        db.execute(f"CREATE TABLE {table}(MesLocalID INTEGER PRIMARY KEY,MesSvrID,CreateTime,Type,Des,Message)")
        # A duplicate server ID with a different clock and local ID must still count.
        db.execute(f"INSERT INTO {table} VALUES(91,'0102',7000,1,0,'unrelated variant')")
        db.commit()
    with closing(sqlite3.connect(add(prefix + "DB/message_3.sqlite"))) as db:
        db.execute("CREATE TABLE unrelated(value)")
        db.commit()
    with closing(sqlite3.connect(add(prefix + "DB/MM.sqlite"))) as db:
        db.execute("CREATE TABLE MessageOfAppExtTable(chatUsername,msgLocalId,msgInnerType)")
        db.executemany("INSERT INTO MessageOfAppExtTable VALUES (?,?,?)",
                       [(peer, 1, 57), (peer, 2, 4), (peer, 3, 5),
                        ("first_contact", 1, 57), ("different_contact", 1, 57)])
        db.commit()
    fts = add(prefix + "fts/fts_message.db")
    with closing(sqlite3.connect(fts)) as db:
        db.executescript("""
            CREATE TABLE fts_username_id(UsrName,usernameid,validfalg);
            CREATE TABLE fts_msg_delete_table(userNameId,localId);
            CREATE TABLE fts5_rowid_index_table(userNameId,msgLocalId,indexRowid,tableId);
            CREATE TABLE fts5_message_table_2_content(id INTEGER PRIMARY KEY,c0,c1,c2,c3,c4,c5);
        """)
        db.execute("INSERT INTO fts_username_id VALUES (?,7,1)", (peer,))
        db.execute("INSERT INTO fts5_rowid_index_table VALUES (7,1,81,12)")
        db.execute("INSERT INTO fts5_message_table_2_content VALUES (81,'Indexed reply',1001,1,0,NULL,7)")
        db.execute("INSERT INTO fts5_rowid_index_table VALUES (7,2,83,12)")
        db.execute("INSERT INTO fts5_message_table_2_content VALUES (83,?,1002,2,0,NULL,7)", (VIDEO_INDEX_TEXT,))
        db.commit()
    Image.new("RGB", (2, 3), "white").save(add(prefix + f"OpenData/{cards.md5(peer)}/2.pic_thum"), format="JPEG")
    manifest.commit()
    manifest.close()
    sha = digest(root / "Manifest.db")
    snapshot = f"ipad-ipad-20261128T000000Z-{sha[:16]}"
    rows = {}
    for i in range(1, 5):
        server = str(100+i)
        key = cards._identifier("native-ipad-supplement-v1", owner, peer, server)
        proof = {"unix_timestamp": 1000+i, "server_id": server, "message_type": 49,
                 "ipad_supplement": {"account_id": owner, "peer_id": peer, "manifest_sha256": sha, "snapshot_id": snapshot},
                 "locator": {"local_id": i, "row_id": i, "table": table, "file_id": native.name,
                             "database_relative_path": relative, "database_sha256": digest(native),
                             "native_message_sha256": cards.body_hash("original native body")}}
        rows[key] = {"id": key, "conversation_id": "wechat:" + cards._identifier("ios-" + cards.md5(owner), peer),
                     "timestamp_value": datetime.fromtimestamp(1000+i, UTC).isoformat(),
                     "direction": "received", "provenance": json.dumps(proof)}
    return root, rows, sha, native, fts


def test_collects_only_supported_native_subtypes_and_hashes_each_input_once(backup, monkeypatch):
    root, rows, sha, native, _ = backup
    calls = []

    def counted(path):
        calls.append(path)
        return digest(path)

    monkeypatch.setattr(cards, "digest", counted)
    result = cards.collect(root, rows, expected_manifest_sha256=sha, allow_unmatched=True)
    reply, video = result.values()
    assert reply["indexed_display_text"] == "Indexed reply"
    assert reply["app_subtype"] == 57
    assert reply["sources"]["fts"]["row_id"] == 81
    assert video["app_subtype"] == 4
    assert (video["thumbnail"]["width"], video["thumbnail"]["height"]) == (2, 3)
    assert video["indexed_display_text"] == VIDEO_INDEX_TEXT
    assert video["sources"]["fts"]["row_id"] == 83
    assert video["sources"]["fts"]["text_sha256"] == cards.body_hash(VIDEO_INDEX_TEXT)
    assert {"safe_title", "app_name", "publisher_name", "public_video_share"}.isdisjoint(video)
    assert calls.count(native) == 1 and len(calls) == len(set(calls))
    with pytest.raises(ValueError, match="outside this card reader"):
        cards.collect(root, rows, expected_manifest_sha256=sha)


@pytest.mark.parametrize("change", ["manifest", "native_file", "record", "digest", "scope", "fts_clock"])
def test_batch_refuses_changed_evidence_even_in_optional_mode(backup, change):
    root, rows, sha, native, fts = backup
    key, row = next(iter(rows.items()))
    proof = json.loads(row["provenance"])
    if change == "manifest":
        sha = "0" * 64
    elif change == "native_file":
        with closing(sqlite3.connect(native)) as db:
            db.execute("CREATE TABLE changed(value)")
            db.commit()
    elif change == "record":
        row["direction"] = "sent"
    elif change == "digest":
        proof["locator"]["native_message_sha256"] = "0" * 64
    elif change == "scope":
        proof["ipad_supplement"]["peer_id"] = "another@chatroom"
    else:
        with closing(sqlite3.connect(fts)) as db:
            db.execute("UPDATE fts5_message_table_2_content SET c1=1002")
            db.commit()
    row["provenance"] = proof
    with pytest.raises(ValueError):
        cards.collect(root, {key: row}, expected_manifest_sha256=sha, allow_unmatched=True)


@pytest.mark.parametrize("change", ["peer", "local", "clock", "deleted", "unindexed"])
def test_video_search_text_requires_the_same_live_fts_event(backup, change):
    root, rows, sha, _native, fts = backup
    key, row = list(rows.items())[1]
    with closing(sqlite3.connect(fts)) as db:
        if change == "deleted":
            db.execute("INSERT INTO fts_msg_delete_table VALUES (7,2)")
        elif change == "unindexed":
            db.execute("DELETE FROM fts5_rowid_index_table WHERE msgLocalId=2")
        else:
            column = {"peer": "c5", "local": "c2", "clock": "c1"}[change]
            db.execute(f"UPDATE fts5_message_table_2_content SET {column}=999 WHERE id=83")
        db.commit()
    if change in {"deleted", "unindexed"}:
        video = cards.collect(root, {key: row}, expected_manifest_sha256=sha)[key]
        assert video["indexed_display_text"] is None and "fts" not in video["sources"]
        assert video["thumbnail"]["mime_type"] == "image/jpeg"
    else:
        with pytest.raises(ValueError, match="coordinates"):
            cards.collect(root, {key: row}, expected_manifest_sha256=sha)


def test_unique_group_event_counts_all_shards_and_checks_known_hashes(backup):
    root, rows, sha, _native, _fts = backup
    witnesses = cards.collect(root, rows, expected_manifest_sha256=sha, allow_unmatched=True)
    reply, video = witnesses
    proved = cards.unique_group_events(root, witnesses, expected_manifest_sha256=sha)
    assert set(proved) == {reply}
    event = proved[reply]
    assert event["native"] == witnesses[reply]["sources"]["native"]
    assert event["occurrences"] == 1 and event["server_id"] == "101"
    files = event["ordinary_shards"]
    assert [x["table_present"] for x in files] == [True, True, False]
    assert all(len(x["sha256"]) == 64 for x in files)
    stricter = {p["path"]: p["sha256"] for p in files}
    assert cards.unique_group_events(root, witnesses, expected_manifest_sha256=sha, expected_shards=stricter) == proved
    stricter[files[-1]["path"]] = "0" * 64
    with pytest.raises(ValueError, match="shard changed"):
        cards.unique_group_events(root, witnesses, expected_manifest_sha256=sha, expected_shards=stricter)
    wrong = {reply: {**witnesses[reply], "raw_sha256": "0" * 64}, video: witnesses[video]}
    assert cards.unique_group_events(root, wrong, expected_manifest_sha256=sha) == {}


def test_only_opted_in_outgoing_direct_events_use_the_exact_owner_and_peer(backup):
    root, rows, sha, _native, _fts = backup
    base = next(iter(rows.values()))
    targets = {}
    for peer in ("first_contact", "different_contact"):
        proof = json.loads(base["provenance"])
        owner = proof["ipad_supplement"]["account_id"]
        proof["ipad_supplement"]["peer_id"] = peer
        proof["locator"]["table"] = "Chat_" + cards.md5(peer)
        key = cards._identifier("native-ipad-supplement-v1", owner, peer, proof["server_id"])
        targets[key] = {**base, "id": key, "direction": "sent", "provenance": proof,
                        "conversation_id": "wechat:" + cards._identifier("ios-" + cards.md5(owner), peer)}
    witnesses = cards.collect(root, targets, expected_manifest_sha256=sha)
    assert cards.unique_group_events(root, witnesses, expected_manifest_sha256=sha) == {}
    direct = cards.unique_group_events(root, witnesses, expected_manifest_sha256=sha, allow_own_direct=True)
    assert set(direct) == set(targets)
    assert {proof["server_id"] for proof in direct.values()} == {"101"}
    assert len({proof["native"]["table"] for proof in direct.values()}) == 2
    assert all(p["occurrences"] == 1 and p["sent_by_owner"] == owner for p in direct.values())
    incoming = {k: {**w, "direction": "received"} for k, w in witnesses.items()}
    assert not cards.unique_group_events(root, incoming, expected_manifest_sha256=sha, allow_own_direct=True)


def test_single_leading_lf_anchor_requires_exact_finder_index_and_unique_scope(backup):
    root, _rows, sha, _native, _fts = backup
    event = {"server_id": "101", "unix_timestamp": 1001, "sender_id": "member", "reply_text": "\nIndexed reply"}

    def anchors(*events, peer="test@chatroom"):
        return cards.matching_leading_lf_anchors(
            root, owner="wxid_test", peer=peer, mac_events=events, expected_manifest_sha256=sha,
        )

    proof = anchors(event)["101"]
    assert proof["indexed_text"] == "Indexed reply" and proof["native_reply_text"] == "\nIndexed reply"
    assert proof["fts"]["text_sha256"] == cards.body_hash(proof["indexed_text"])
    assert proof["occurrences"] == 1 and len(proof["ordinary_shards"]) == 3
    for patch in ({"reply_text": "Indexed reply\n"}, {"reply_text": "\n\nIndexed reply"},
                  {"sender_id": "wxid_test"}, {"unix_timestamp": 1002}, {"server_id": "102"}):
        assert not anchors({**event, **patch})
    assert not anchors(event, peer="another@chatroom")
