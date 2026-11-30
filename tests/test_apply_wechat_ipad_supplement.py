"""Exercise additive iPad staging against conflicting native observations.

Code version: v1.0.0-codex.0
"""

from collections import Counter
import sqlite3

from scripts.apply_wechat_ipad_supplement import preselect, verify_changes


def test_preselection_keeps_conflicting_source_occurrences_for_held_repairs():
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            ATTACH ':memory:' AS idx;
            ATTACH ':memory:' AS obs;
            CREATE TABLE idx.existing_events(account_id,peer_id,server_id,quality,native_type);
            CREATE TABLE obs.shards(shard_id,owner);
            CREATE TABLE obs.observations(shard_id,peer,server_id,epoch,type,direction,native_rowid,raw_sha256);
            INSERT INTO obs.shards VALUES(1,'owner'),(2,'owner');
            INSERT INTO idx.existing_events VALUES('owner','peer','1','placeholder',49),
                 ('owner','peer','2','readable',1), ('owner','peer','4','unknown',1);
            INSERT INTO obs.observations VALUES(1,'peer','1',100,49,'received',1,'abc'),
                 (2,'peer','1',100,1,'unknown',1,'def'), (1,'peer','2',100,1,'received',2,'abc'),
                 (1,'peer','3',100,1,'received',3,'abc'), (1,'peer','4',100,1,'received',4,'abc'),
                 (1,'peer','0',100,1,'received',5,'abc');
        """)
        counts = Counter()
        preselect(db, counts)
        assert db.execute(
            "SELECT server_id,type FROM candidates ORDER BY server_id,type"
        ).fetchall() == [
            ("1", 1),
            ("1", 49),
            ("3", 1),
        ]
        assert counts == {"observations": 6, "candidate_observations": 3}


def test_readback_prevents_promoting_duplicate_or_cross_account_event():
    import pytest

    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            ATTACH ':memory:' AS idx;
            CREATE TABLE idx.existing_events(account_id,peer_id,server_id,message_id,quality,row_sha256);
            CREATE TABLE messages(id,conversation_id,provenance);
            CREATE TABLE repairs(id,conversation_id,provenance);
            CREATE TABLE conversations(id,account_key,peer_id);
            CREATE TABLE repair_targets(id,original_sha256);
            CREATE TEMP TABLE staged_ids(id,operation,owner,peer,server,epoch);
            INSERT INTO conversations VALUES('chat','account:owner','peer');
            INSERT INTO staged_ids VALUES('msg','messages','owner','peer','3',100);
            INSERT INTO messages VALUES('msg','chat','{"server_id":"3","unix_timestamp":100}');
        """)
        verify_changes(db)
        db.execute(
            "INSERT INTO idx.existing_events VALUES('owner','','3','previous','unknown',null)"
        )
        with pytest.raises(ValueError, match="retained native server event"):
            verify_changes(db)
        db.execute("UPDATE conversations SET account_key='another owner'")
        with pytest.raises(ValueError, match="verified scope"):
            verify_changes(db)
