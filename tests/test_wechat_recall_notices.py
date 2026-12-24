"""Recognition of archived recall evidence without guessing the original message.

Test version: v1.1.0-codex.0
"""

from contextlib import closing
import hashlib
import sqlite3

import pytest

from app.core.wechat_live_store import LiveStore
from app.core.wechat_mac_refresh_projection import _project_message
from app.core.wechat_mac_refresh_source import RefreshError
from app.core.wechat_native_delta import project_native_text
from app.core.wechat_notice_history import notice_history
from app.core.wechat_recall_notices import recall_notice
from app.core.wechat_text import extract_wechat_text
from tests import test_wechat_live_store as live
from tests.test_wechat_conversation_events import NATIVE, OWNER, PEER, SESSION


event_store = live.event_store
ROOM = "1001@chatroom"
PROOF = {"message_type": 10000, "text_extraction_kind": "system_text", "server_id": "999"}
TARGET = "9223372036854775807"


def xml(fields):
    return f'<sysmsg type="revokemsg"><revokemsg>{fields}</revokemsg></sysmsg>'


def test_recall_links_the_explicit_target_and_keeps_the_notice_identity():
    text = xml(
        f"<session>{ROOM}</session><newmsgid>{TARGET}</newmsgid>"
        "<msgid>51</msgid><replacemsg>Original notice wording</replacemsg>"
    )
    proof = dict(PROOF)
    assert recall_notice(f"{ROOM}:\n{text}", proof, peer_id=ROOM) == {
        "evidence": "native_recall_xml", "target_server_id": TARGET
    }
    assert proof == PROOF
    assert recall_notice(text, proof, peer_id="other") is None
    assert recall_notice("1002@chatroom: \n " + text, proof, peer_id=ROOM) is None


@pytest.mark.parametrize("target", [
    "", "<msgid>42</msgid>", "<newmsgid>0</newmsgid>", "<newmsgid>00042</newmsgid>",
    "<newmsgid>9223372036854775808</newmsgid>", "<newmsgid>-42</newmsgid>",
    '<newmsgid untrusted="1">42</newmsgid>', "<newmsgid>4</newmsgid><newmsgid>2</newmsgid>",
])
def test_notice_remains_visible_without_a_unique_stable_target(target):
    assert recall_notice(
        xml(target + "<content>Display copy</content><revoketime>123</revoketime>"),
        PROOF, peer_id=ROOM,
    ) == {"evidence": "native_recall_xml", "target_server_id": ""}


def test_stored_and_raw_targets_must_agree():
    proof = dict(PROOF, system_message_subtype="revokemsg", system_source_ids={"newmsgid": "42"})
    assert recall_notice(xml("<newmsgid>43</newmsgid>"), proof, peer_id=ROOM) == {
        "evidence": "native_recall_xml", "target_server_id": ""
    }
    assert recall_notice('<revokemsg><newmsgid>42</newmsgid></revokemsg>', proof, peer_id=ROOM) == {
        "evidence": "native_recall_xml", "target_server_id": "42"
    }
    for key in ("newmsgid", "revokemsg/newmsgid"):
        projected = dict(proof, system_source_ids={key: TARGET, "revokemsg/msgid": "88"})
        assert recall_notice("Localized notice", projected, peer_id=ROOM) == {
            "evidence": "native_recall_projection", "target_server_id": TARGET
        }
    assert recall_notice("Localized notice", dict(proof, system_source_ids={}), peer_id=ROOM) == {
        "evidence": "native_recall_projection", "target_server_id": ""
    }


@pytest.mark.parametrize("text", [
    "System Message: You recalled a message.", '"Member" recalled a message',
    "你撤回了一条消息", "「群成员」撤回了一則訊息", "“成员” 撤回了一条消息。",
])
def test_typed_system_wording_identifies_an_event_without_a_target(text):
    proof = dict(PROOF, system_source_ids={"newmsgid": TARGET})
    assert recall_notice(text, proof, peer_id=ROOM) == {
        "evidence": "system_notice_text", "target_server_id": ""
    }
    assert recall_notice(text, dict(proof, message_type=1), peer_id=ROOM) is None


@pytest.mark.parametrize(("text", "proof"), [
    (xml("<content>A</content>"), dict(PROOF, text_extraction_kind="plain_text")),
    (xml("<content>A</content>"), dict(PROOF, system_message_subtype="sysmsgtemplate")),
    (xml("<content>A</content>"), dict(PROOF, message_type=True)),
    ("You recalled a message. Metadata follows.", PROOF),
    ('You said "Member" recalled a message', PROOF),
    ('<sysmsg type="sysmsgtemplate"><revokemsg/></sysmsg>', PROOF),
    ('<container><revokemsg><newmsgid>42</newmsgid></revokemsg></container>', PROOF),
    ('<sysmsg type="revokemsg"><revokemsg/><revokemsg/></sysmsg>', PROOF),
    ('<!DOCTYPE a [<!ENTITY x "a">]>' + xml("<content>&x;</content>"), PROOF),
    ("<revokemsg/>", PROOF),
])
def test_indirect_or_conflicting_evidence_is_not_a_recall(text, proof):
    assert recall_notice(text, proof, peer_id=ROOM) is None


def _mac_system_row(raw, *, peer=PEER, sender=""):
    return _project_message(
        dict(local_type=10000, server_id=127, local_id=321, real_sender_id=0,
             create_time=1800000010, compression_marker=None, message_content=raw),
        OWNER, "group" if peer == ROOM else "direct", {0: {"user_name": sender}}, peer_id=peer,
    )


@pytest.mark.parametrize(("fields", "expected"), [
    ("", "paired"),
    (f"<session>{PEER}</session><newmsgid>127</newmsgid>", "paired"),
    ("<session>other</session><newmsgid>127</newmsgid>", "rejected"),
    (f"<session>{PEER}</session><session>{PEER}</session>", "rejected"),
    ('<session extra="1">other</session>', "rejected"),
    ("<newmsgid/>", "unpaired"),
    ("<newmsgid>128</newmsgid><newmsgid>129</newmsgid>", "unpaired"),
    ('<newmsgid extra="1">127</newmsgid>', "unpaired"),
    ("<newmsgid><value>127</value></newmsgid>", "unpaired"),
    ("<extra><newmsgid>127</newmsgid></extra>", "unpaired"),
])
def test_projection_cannot_turn_bad_xml_evidence_into_a_live_match(event_store, fields, expected):
    """A matching live coordinate must not override an explicit but invalid claim."""
    raw = xml(fields + "<replacemsg>Localized recall</replacemsg>")
    projected = _mac_system_row(raw)
    assert projected["text"] == "Localized recall"
    notice = recall_notice(raw, PROOF, peer_id=PEER)
    assert (notice is None) == (expected == "rejected")
    if expected == "unpaired":
        assert not notice["target_server_id"]
    repo = event_store.repository
    with closing(sqlite3.connect(repo.path)) as db, db:
        db.execute("UPDATE conversations SET partition_id=? WHERE id=?", (NATIVE, SESSION))
    with closing(LiveStore(event_store.store)) as store:
        shard = "db_storage/message/message_6.db"
        store.publish(OWNER, shard, {"frame": 1}, [live._event("Original")])
        store.publish(OWNER, shard, {"frame": 2}, [
            {"peer_id": PEER, "session_id": SESSION, "message": projected},
        ])
    page = repo.query(session=SESSION, strict_timeline=True, recalled_only=True)
    assert [r["text"] for r in page["messages"]] == (["Original"] if expected == "paired" else [])
    events = notice_history(event_store.store, SESSION)["events"]
    links = [bool(event["original_message_id"]) for event in events if event["kind"] == "recalled"]
    assert links == {"rejected": [], "unpaired": [False], "paired": [True]}[expected]


@pytest.mark.parametrize("sender", ["", "1002@chatroom"])
def test_mac_room_prefix_survives_sender_normalization(sender):
    raw = xml("<newmsgid>127</newmsgid><replacemsg>Notice</replacemsg>")
    assert _mac_system_row(f"{ROOM}:\n{raw}", peer=ROOM, sender=sender)["text"] == "Notice"
    with pytest.raises(RefreshError, match="cannot be projected"):
        _mac_system_row("1002@chatroom:\n" + raw, peer=ROOM, sender=sender)


def test_verified_replay_preserves_old_projection_but_unbound_scope_still_needs_a_match():
    body = "<newmsgid>127</newmsgid><replacemsg>Notice</replacemsg>"
    raw = xml(f"<session>{PEER}</session>" + body)
    assert _mac_system_row(raw)["native_text"] == _mac_system_row(xml(body))["native_text"]
    unbound = extract_wechat_text(10000, raw)
    proof = {**PROOF, **unbound}
    assert recall_notice(unbound["text"], proof, peer_id=PEER)["target_server_id"] == "127"
    assert recall_notice(unbound["text"], proof, peer_id="other") is None


def test_replacement_copy_cannot_inject_a_second_target_envelope():
    raw = xml("<replacemsg><![CDATA[" + xml("<newmsgid>127</newmsgid>") + "]]></replacemsg>")
    assert recall_notice(raw, PROOF, peer_id=PEER)["target_server_id"] == ""
    with pytest.raises(RefreshError, match="cannot be projected"):
        _mac_system_row(raw)


def test_ipad_system_projection_rejects_another_room_prefix():
    row = {"Type": 10002, "Message": "1002@chatroom:\n" + xml("<replacemsg>Notice</replacemsg>"),
           "Des": 1, "source_rowid": 7, "MesLocalID": 7}
    with pytest.raises(ValueError, match="cannot classify"):
        project_native_text(
            row, peer=ROOM, kind="group", table="Chat_" + hashlib.md5(ROOM.encode()).hexdigest(),
            source={"source_account_id": OWNER, "source_id": NATIVE, "account_hash_verified": True},
            database={"path": "message.sqlite", "sha256": "a" * 64, "file_id": "b" * 40},
        )
