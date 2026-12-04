"""Verify deferred native snapshot projection and retained duplicate witnesses.

Code version: v1.0.1-codex.0
"""

import json
from pathlib import Path
import sqlite3

import pytest

from scripts import stage_wechat_ipad_observations as ipad


def fixture_source(tmp_path, raws, *, mtype=1):
    owner, peer = "wxid_owner", "wxid_peer"
    table = "Chat_" + ipad.md5(peer)
    raw = tmp_path / "ipad-native"
    raw.mkdir()
    fid = "b" * 40
    db = sqlite3.connect(raw / fid)
    with db:
        db.execute(f'CREATE TABLE "{table}"(MesLocalID INTEGER PRIMARY KEY,MesSvrID INTEGER,'
                   'CreateTime INTEGER,Des INTEGER,Type INTEGER,Message TEXT)')
        db.executemany(f'INSERT INTO "{table}" VALUES(?,42,100,1,?,?)',
                       [(i, mtype, body) for i, body in enumerate(raws, 1)])
    db.close()
    entry = {"file_id": fid, "path": "Documents/" + ipad.md5(owner) + "/DB/message_1.sqlite",
             "sha256": ipad.digest(raw / fid)}
    source = {"source_id": "ios-" + ipad.md5(owner), "account_hash_verified": True,
              "source_account_id": owner, "snapshot_id": "test-snapshot", "backup_manifest_sha256": "c" * 64,
              "input_databases": [entry]}
    return owner, peer, table, raw / fid, entry, source


def test_compact_scan_retains_conflicting_occurrences_and_restores_their_exact_text(tmp_path):
    owner, peer, table, raw, entry, source = fixture_source(tmp_path, ["old detail", "richer detail"])
    hashed = tmp_path / "observations.sqlite3"
    target = sqlite3.connect(hashed.as_uri(), uri=True)
    target.create_function("body_hash", 1, ipad.body_hash)
    target.executescript("""
        CREATE TABLE observations(shard_id,peer,server_id,epoch,type,direction,native_rowid,raw_sha256);
        CREATE TABLE shards(shard_id,owner,source_json,entry_json);
        CREATE TABLE gaps(shard_id,native_table,reason,rows);
    """)
    target.execute("INSERT INTO shards VALUES(1,?,?,?)", (owner, json.dumps(source), json.dumps(entry)))
    counts = ipad._scan_shard(target, raw, 1, {table: {peer}})
    assert counts["rows_staged"] == counts["rows_examined"] == 2
    rows = target.execute("SELECT native_rowid,raw_sha256 FROM observations ORDER BY native_rowid").fetchall()
    assert target.execute("SELECT count(DISTINCT server_id) FROM observations").fetchone()[0] == 1
    skipped = ipad._scan_shard(target, raw, 2, {})
    assert skipped["unresolved_native_peer"] == 2
    target.close()
    (tmp_path / "observation-receipt.json").write_text(json.dumps({
        "state": "verified", "snapshot_id": source["snapshot_id"],
        "manifest_sha256": source["backup_manifest_sha256"], "observations_sha256": ipad.digest(hashed),
    }))
    with ipad.ObservationReader(tmp_path) as reader:
        rec = reader.project(1, peer, *rows[1])
        assert rec["text"] == "richer detail"
        assert rec["source_locator"]["native_message_sha256"] == rows[1][1]
        with pytest.raises(ValueError, match="no longer matches"):
            reader.project(1, peer, rows[0][0], rows[1][1])


def test_resource_projection_retains_native_labels_and_account_scope(tmp_path):
    raw = '<msg><appmsg><type>51</type><title>Published item</title></appmsg></msg>'
    owner, peer, table, path, entry, source = fixture_source(tmp_path, [raw], mtype=49)
    db = sqlite3.connect(Path(path))
    db.row_factory = sqlite3.Row
    row = dict(db.execute(f'SELECT rowid AS source_rowid,* FROM "{table}"').fetchone())
    db.close()
    record = ipad._project(row, source, entry, peer, table)
    ref = record["resource_reference"]
    assert (ref["kind"], ref["safe_title"], ref["account_id"], ref["peer_id"]) == ("app", "Published item", owner, peer)
    assert record["text_extraction_kind"] == "native_resource_metadata"
    assert record["source_locator"]["native_message_sha256"] == ipad.body_hash(raw)
    row["Type"] = 711
    with pytest.raises(ipad.ProjectionGap, match="unsupported_native_type"):
        ipad._project(row, source, entry, peer, table)


def test_brand_witness_requires_exact_native_scope_and_preserves_digest_sources(tmp_path):
    from scripts.wechat_ipad_brand_witness import augment

    xml = ("<msg><appmsg><type>5</type><mmreader><category><name>Publisher</name>"
           "<item><title>New article</title><digest>Source summary</digest></item>"
           "</category></mmreader></appmsg></msg>")
    owner, peer, table, path, entry, source = fixture_source(tmp_path, [b"unreadable"], mtype=49)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    row = dict(db.execute(f'SELECT rowid AS source_rowid,* FROM "{table}"').fetchone())
    rec = ipad._project(row, source, entry, peer, table)
    db.close()
    aux = sqlite3.connect(":memory:")
    aux.execute("CREATE TABLE BrandTimeline(message TEXT)")
    aux.execute("INSERT INTO BrandTimeline VALUES(?)", (xml,))
    key = peer, 42, 100, 49, 1
    proof = {"path": "Documents/verified/brandTimelineMsg/message.db", "sha256": "a" * 64,
             "file_id": "b" * 40}
    mapping = {key: 1}
    witnesses = {(owner, entry["sha256"]): (aux, proof, mapping)}
    assert augment(witnesses, entry["sha256"], rec) is rec
    rec["source_locator"]["native_payload_decode_gap"] = {"reason": "missing_compression_dictionary", "dictionary_id": 3}
    rich = augment(witnesses, entry["sha256"], rec)
    assert rich["text"] == "Publisher\n\nNew article\nSource summary"
    assert rich["source_locator"]["native_message_sha256"] == rec["source_locator"]["native_message_sha256"]
    assert rich["source_locator"]["brand_timeline_witness"]["native_message_sha256"] == ipad.body_hash(xml)
    assert augment(witnesses, entry["sha256"], dict(rec, unix_timestamp=101))["text"] == "[App message]"
    assert augment(witnesses, "0" * 64, rec) is rec
    mapping[key] = None
    assert augment(witnesses, entry["sha256"], rec) is rec
    aux.close()
