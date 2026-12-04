"""Forwarded names require an intact packet of same-account original messages.

Code version: v1.0.2-codex.0
"""

from contextlib import closing
from datetime import UTC, datetime
import hashlib
import json
import sqlite3

import pytest

from app.core.wechat_archive import _identifier, _time_fields
from app.core.wechat_contact_embedded import _readonly
from app.core.wechat_contacts import contact_registry_path, initialize_contact_registry
from app.core.wechat_forwarded_clocks import _ProjectionContext
from app.core.wechat_forwarded_original_authors import _sequence
from app.core import wechat_history_browser as browser
from app.core.wechat_history_browser import query_wechat_history
from tests import test_wechat_macos_recovery_bank as bank
from tests.test_wechat_contacts import bind, insert_contact, observe


mac_archive = bank.mac_archive
bank_archive = bank.bank_archive
ORIGINAL_ROOM = "234567890@chatroom"
AUTHORS = ("wxid_first_original", "wxid_second_original")
BODIES = ("First original line", "Still the first speaker", "Another speaker replies", "Final line")


def _packet(fixture, case):
    epoch = 1_700_000_000
    owner_hash = hashlib.md5(bank.OWNER.encode(), usedforsecurity=False).hexdigest()
    partition = "ios-" + owner_hash
    session = "wechat:" + _identifier(partition, ORIGINAL_ROOM)
    database = f"Documents/{owner_hash}/DB/message.sqlite"
    snapshot = {
        "source_id": partition,
        "source_account_id": "wxid_other_owner" if case == "wrong-account" else bank.OWNER,
        "account_hash_verified": True,
        "account_hash": owner_hash,
        "input_databases": [{"path": database, "sha256": "c" * 64, "bytes": 4096, "file_id": "d" * 40}],
    }
    legacy_locator = case in {"legacy-basename", "other-account-manifest", "ambiguous-manifest"}
    if case == "other-account-manifest":
        snapshot["input_databases"][0]["path"] = "Documents/" + "a" * 32 + "/DB/message.sqlite"
    elif case == "ambiguous-manifest":
        entry = snapshot["input_databases"][0]
        snapshot["input_databases"].append({**entry, "sha256": "e" * 64})
    parts = []
    rows = []
    for index, body in enumerate(BODIES, 1):
        sender = AUTHORS[(index - 1) // 2]
        if case == "one-speaker":
            sender = AUTHORS[0]
        clock = datetime.fromtimestamp(epoch + index, UTC).isoformat()
        order, stamp, label, basis = _time_fields({"sent_at_utc_iso": clock})
        record = f"original-{index}"
        raw = {
            "record_id": record, "source_snapshot": 1, "message_type": 1, "server_id": str(9000 + index),
            "unix_timestamp": epoch + index, "text_extraction_kind": "plain_text",
            "locator": {
                "database": "message.sqlite", "database_relative_path": database,
                "table": "Chat_" + hashlib.md5(ORIGINAL_ROOM.encode(), usedforsecurity=False).hexdigest(),
                "local_id": index, "text_origin": "native_wcdb_message_cell",
            },
        }
        if legacy_locator:
            del raw["locator"]["database_relative_path"]
        rows.append((
            _identifier(partition, record), session, index, sender, "Original account label",
            "received", body, order, stamp, label, basis, json.dumps(raw), "[]", body.casefold(),
        ))
        server = "<srcMsgSvrId>10004</srcMsgSvrId>" if case == "conflicting-id" and index == 4 else ""
        source_name = f"Historical alias {1 + (index - 1) // 2}"
        if case == "conflicting-name" and index == 3:
            source_name = "Canonical speaker 1"
        source_epoch = "0" if case == "zero-clock" and index == 3 else str(epoch + index)
        parts.append(
            f'<dataitem datatype="1" dataid="{index:032x}">'
            f"<sourcename>{source_name}</sourcename>{server}<sourcetime>{stamp}</sourcetime>"
            f"<srcMsgCreateTime>{source_epoch}</srcMsgCreateTime>"
            f"<datadesc>{body}</datadesc></dataitem>"
        )
    raw = "<msg><appmsg><type>19</type><title>Shared history</title><recorditem><recordinfo><datalist>"
    raw += "".join(parts) + "</datalist></recordinfo></recorditem></appmsg></msg>"
    with sqlite3.connect(fixture.history) as db:
        db.execute("CREATE TABLE source_snapshots(id INTEGER PRIMARY KEY,snapshot_id TEXT,source_id TEXT,metadata TEXT)")
        db.execute("INSERT INTO source_snapshots VALUES(1,?,?,?)", ("original-room-source", partition, json.dumps(snapshot)))
        db.execute("INSERT INTO conversations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
            session, partition, "account:" + bank.OWNER, ORIGINAL_ROOM, "Original room", "group",
            len(rows), rows[0][7], rows[-1][7], rows[0][8], rows[-1][8], BODIES[-1],
        ))
        db.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        if case == "missing":
            db.execute("DELETE FROM messages WHERE id=?", (rows[0][0],))
        elif case == "ambiguous":
            duplicate = list(rows[2])
            proof = json.loads(duplicate[11])
            proof.update(record_id="other-event", server_id="10003")
            proof["locator"]["local_id"] = 500
            duplicate[0], duplicate[2], duplicate[3] = _identifier(partition, "other-event"), 500, AUTHORS[0]
            duplicate[11] = json.dumps(proof)
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", duplicate)
    with sqlite3.connect(contact_registry_path(fixture.root)) as db:
        initialize_contact_registry(db)
        for index, sender in enumerate(AUTHORS, 1):
            contact = insert_contact(db, sender)
            bind(db, contact, source=partition, sender=sender)
            observe(db, contact, "nickname", f"Canonical speaker {index}", source=partition, owner=bank.OWNER)
    group = fixture.group
    group["messages"] = [bank._message(70, 49, raw=raw)]
    bank._publish(fixture, packets=[group])


@pytest.mark.parametrize("case", [
    None, "missing", "ambiguous", "wrong-account", "conflicting-id",
    "zero-clock", "one-speaker", "conflicting-name",
    "legacy-basename", "other-account-manifest", "ambiguous-manifest",
])
def test_rendered_forward_authors_follow_the_original_packet(bank_archive, case):
    _packet(bank_archive, case)
    protected = (bank_archive.history, bank_archive.bank_path, contact_registry_path(bank_archive.root))
    before = [path.read_bytes() for path in protected]
    page = query_wechat_history(bank_archive.root, session=bank_archive.group_session, persist_event_cache=False)
    parent = next(item for item in page.items if item.messaging.get("forwarded_record"))
    assert parent.messaging["sender_id"] == bank.MEMBER
    children = parent.messaging["forwarded_record"]["items"]
    assert [child.content_text for child in children] == list(BODIES)
    labels = ["Historical alias 1"] * 2 + ["Historical alias 2"] * 2
    if case == "conflicting-name":
        labels[2] = "Canonical speaker 1"
    assert [child.author_label for child in children] == labels
    if case not in (None, "legacy-basename"):
        assert all(not child.messaging["viewer_display_name"] for child in children)
        assert all(not child.messaging["sender_id"] for child in children)
    else:
        assert [child.messaging["viewer_display_name"] for child in children] == (
            ["Canonical speaker 1"] * 2 + ["Canonical speaker 2"] * 2
        )
        assert [child.messaging["sender_id"] for child in children] == [AUTHORS[0]] * 2 + [AUTHORS[1]] * 2
        assert all(child.messaging["contact"]["identity_status"] == "verified" for child in children)
        evidence = [child.messaging["provenance"]["native_forwarded_author_recovery"] for child in children]
        assert [row["original_server_id"] for row in evidence] == ["9001", "9002", "9003", "9004"]
    for child in children:
        assert child.messaging["provenance"]["embedded_forwarded_component"]["source_sender_id"] == ""
    assert before == [path.read_bytes() for path in protected]


@pytest.mark.parametrize("case", ["other-owner", None, 7, "html-" + "a" * 32, "ios-invalid"])
def test_original_packet_requires_the_exact_parent_account(bank_archive, monkeypatch, case):
    _packet(bank_archive, None)
    monkeypatch.setattr(browser, "project_forwarded_original_authors", lambda *a, **k: None)
    page = query_wechat_history(bank_archive.root, session=bank_archive.group_session, persist_event_cache=False)
    parent = next(item for item in page.items if item.messaging.get("forwarded_record"))
    record = parent.messaging["forwarded_record"]
    receipt = browser._macos_recovery_receipt(parent)
    assert receipt is not None
    with closing(_readonly(bank_archive.history)) as connection:
        context = _ProjectionContext(connection)
        assert len(_sequence(context, parent, record, lambda item: receipt)) == len(BODIES)
        if case == "other-owner":
            # A separately authenticated envelope must not borrow another
            # account's valid native partition, even when every message matches.
            parent.messaging.update(account_id="wxid_other_owner", account_key="account:wxid_other_owner")
            receipt = {**receipt, "account_id": "wxid_other_owner"}
        else:
            parent.messaging["partition_id"] = case
        assert _sequence(context, parent, record, lambda item: receipt) == []
