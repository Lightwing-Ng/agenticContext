"""Recognition of archived recall evidence without guessing the original message.

Test version: v1.0.0-codex.0
"""

import pytest

from app.core.wechat_recall_notices import recall_notice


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
