"""Test account-bound source-session projection and recall/original identity.

Code version: v1.0.0-codex.0
"""

from contextlib import closing
import hashlib
import json
import sqlite3
from unittest.mock import patch

import pytest

from app.core.wechat_archive import _SCHEMA
from app.core.wechat_peer_history import peer_history_timeline


@pytest.mark.parametrize("kind,peer", [("direct", "wxid_peer"), ("group", "room@chatroom")])
def test_distinct_peer_events_retain_original_ids_and_proofs(kind, peer):
    owner = "wxid_owner"
    native = "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
    key = "account:" + owner
    scope = {"account_id": owner, "id": "selected", "peer_id": peer, "account_key": key}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(_SCHEMA)
        db.execute("ATTACH DATABASE ':memory:' AS macos_recovery_bank")
        for name in ("messages", "conversations"):
            db.execute(f"CREATE TABLE macos_recovery_bank.{name} AS SELECT * FROM main.{name} WHERE 0")
        db.execute("CREATE TABLE macos_recovery_bank.event_keys(message_id,account_id,peer_id,server_id)")
        for source, status, account in (
            (native, "Verified archive ID", owner), ("export", "Corroborated export ID", owner),
            ("other", "Corroborated export ID", "wxid_other"),
        ):
            db.execute("INSERT INTO partitions VALUES(?,?,?,?,?,?,?,?)",
                       (source, "account:" + account, account, "Owner", status, "Archive", "", ""))
        for session, partition, account in (("selected", native, owner), ("sibling", "export", owner),
                                            ("foreign", "other", "wxid_other")):
            row = (session, partition, "account:" + account, peer, "Same display name", kind,
                   1, 1, 1, "2026-01-01", "2026-01-01", "")
            db.execute("INSERT INTO conversations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", row)
            db.execute("INSERT INTO macos_recovery_bank.conversations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", row)
        for mid, session, server, phase, account in (
            ("original", "selected", "81", 1, owner),
            ("duplicate", "sibling", "81", 1, owner),
            ("recall", "sibling", "81", 10000, owner),
            ("older", "sibling", "82", 1, owner),
            ("different", "foreign", "85", 1, "wxid_other"),
        ):
            text = '"Friend" recalled a message' if phase == 10000 else mid
            proof = dict(message_type=phase, server_id=server,
                         text_extraction_kind="system_text" if phase == 10000 else "plain_text",
                         source_session=session)
            mid = hashlib.sha256(mid.encode()).hexdigest()
            row = (mid, session, 1, "sender", "Sender", "received", text, 1.0,
                   "2026-01-01", "Date", "UTC", json.dumps(proof), "[]", text)
            table = "main.messages" if session == "selected" else "macos_recovery_bank.messages"
            db.execute(f"INSERT INTO {table} VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
            if session != "selected":
                db.execute("INSERT INTO macos_recovery_bank.event_keys VALUES(?,?,?,?)",
                           (mid, account, peer, server))
        assert peer_history_timeline(db, "main.messages", scope) == "main.messages"
        db.execute("CREATE TEMP TABLE macos_recovery_bank_validated(ready INTEGER)")
        certification = {"fingerprint": kind + "-fixture", "display_count": 1, "status": "ready"}
        table = peer_history_timeline(db, "main.messages", scope, verified_events=certification)
        rows = db.execute(f"SELECT id,conversation_id,provenance FROM {table} WHERE conversation_id=? "
                          "ORDER BY id", ("selected",)).fetchall()
        ids = {label: hashlib.sha256(label.encode()).hexdigest() for label in ("older", "original", "recall")}
        assert {r[0] for r in rows} == set(ids.values())
        assert all(r[1] == "selected" for r in rows)
        provenance = {r[0]: json.loads(r[2])["source_session"] for r in rows}
        assert provenance == {ids["older"]: "sibling", ids["original"]: "selected", ids["recall"]: "sibling"}
        with patch("app.core.wechat_peer_history._collect_missing", side_effect=AssertionError):
            again = peer_history_timeline(db, "main.messages", scope, verified_events=certification)
            assert db.execute(f"SELECT count(*) FROM {again} WHERE conversation_id='selected'").fetchone()[0] == 3
        assert peer_history_timeline(db, "main.messages", dict(scope, id="sibling")) == "main.messages"
