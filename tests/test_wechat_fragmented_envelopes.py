"""Typed native XML fragments must keep their text, role and source boundaries.

Test version: v1.0.0-codex.0
"""

from html import escape

import pytest

from app.core import wechat_text
from app.core.wechat_recall_notices import recall_notice
from app.core.wechat_resource_index import _app_metadata
from app.core.wechat_text import extract_wechat_text, project_system_notice_text
from tests.test_wechat_link_projection import SENDER, _project


def _app(subtype, fields):
    return f"<msg><appmsg><type>{subtype}</type>{fields}</appmsg></msg>"


def _quote(content, kind=49):
    return _app(
        57,
        "<title>Reply<br/>continued</title>"
        f"<refermsg><type>{kind}</type><svrid>123</svrid><content>{content}</content></refermsg>",
    )


@pytest.mark.parametrize("wrap", [escape, lambda xml: f"<![CDATA[{xml}]]>"])
def test_wrapped_reply_keeps_each_speaker_and_decodes_only_the_document(wrap):
    nested = _app(57, "<title>Quoted &amp; literal &amp;lt;<br/>next</title>"
                      "<refermsg><type>1</type><content>Older message</content></refermsg>")
    raw = _quote(escape(wrap(nested)))
    message = _project(SENDER + ":\r\n" + raw, subtype=57)
    assert message["text"] == "Reply\ncontinued\n\nQuoted & literal &lt;\nnext"
    reply, quoted = message["native_text"]["text_components"]
    assert reply["kind"] == "reply_text" and quoted["kind"] == "quoted_text"
    assert quoted["source_ids"] == {"svrid": "123"}
    assert "Older message" not in str(message)


def test_card_metadata_matches_mac_group_projection_and_quoted_card():
    raw = _app(5, "<title><![CDATA[Title <literal>]]><br/>Part &amp; two</title>"
                  "<url>https://example.invalid/private</url>")
    wrapped = escape(raw)
    group = SENDER + ":\n" + wrapped
    indexed = _app_metadata(group.encode(), True, True)
    mac = _project(group)["resource"]
    quote = extract_wechat_text(49, _quote(escape(wrapped)))["quoted_reference"]["app_card_metadata"]
    for card in (indexed, mac, quote):
        assert card["safe_title"] == "Title <literal>\nPart & two"
        assert "private" not in str(card)


def test_forwarded_fragments_keep_original_paths_and_report_unrecoverable_items():
    record = (
        '<recordinfo><datalist><dataitem datatype="1"><datadesc>'
        'Before<br/><![CDATA[after & more]]></datadesc></dataitem>'
        '<dataitem datatype="1"><datadesc>Ambiguous<private/>field</datadesc></dataitem>'
        '<dataitem datatype="1"><datadesc>End</datadesc></dataitem></datalist></recordinfo>'
    )
    data = "<recorditem><recordxml>" + escape(escape(record)) + "</recordxml></recorditem>"
    result = extract_wechat_text(49, _app(19, data))
    assert result["text"] == "Before\nafter & more\n\nEnd"
    assert [c["forwarded_item_path"] for c in result["text_components"]] == [[1], [3]]
    assert result["omitted_forwarded_items"] == 1
    assert "forwarded_record_partially_unreadable" in result["flags"]


def test_mixed_forwarding_wrappers_do_not_select_a_convenient_fragment():
    record = '<recordinfo><datalist><dataitem datatype="1"><datadesc>x</datadesc></dataitem></datalist></recordinfo>'
    for extra in ("trailing", "<unknown/>", "<recordxml>" + record + "</recordxml>"):
        assert extract_wechat_text(49, _app(19, f"<recorditem>{record}{extra}</recorditem>")) is None


def test_competing_quote_envelopes_cannot_replace_literal_forwarded_text():
    item = ('<dataitem datatype="1"><datadesc>Keep</datadesc>'
            '<appmsg><type>57</type><title>Keep</title></appmsg>'
            + _quote("Another speaker", kind=1) + '</dataitem>')
    raw = _app(19, f"<recorditem><recordinfo><datalist>{item}</datalist></recordinfo></recorditem>")
    message = extract_wechat_text(49, raw)
    assert message["text"] == "Keep"
    assert message["text_components"][0]["kind"] == "forwarded_text"
    assert "quoted_reference" not in str(message)


def test_serialized_notice_uses_the_same_room_and_target_checks_as_native_xml():
    room = "123@chatroom"
    xml = ('<sysmsg type="revokemsg"><revokemsg><session>123@chatroom</session>'
           '<newmsgid>1234</newmsgid><replacemsg>Notice</replacemsg></revokemsg></sysmsg>')
    raw = room + ":\n" + escape(xml)
    result = extract_wechat_text(10002, raw, peer_id=room)
    assert result["text"] == project_system_notice_text(raw, peer_id=room) == "Notice"
    proof = {"message_type": 10002, "text_extraction_kind": "system_text"}
    assert recall_notice(raw, proof, peer_id=room)["target_server_id"] == "1234"
    assert recall_notice(raw, proof, peer_id="456@chatroom") is None
    assert extract_wechat_text(10002, raw, peer_id="456@chatroom") is None
    assert extract_wechat_text(1, raw)["text"] == raw
    proof.update(system_message_subtype="revokemsg", system_source_ids={"newmsgid": "1234"})
    for invalid in ("&lt;sysmsg&gt;", "<![CDATA[broken", "&lt;sysmsg &bogus;"):
        assert extract_wechat_text(10002, invalid) is None
        assert recall_notice(invalid, proof, peer_id=room) is None


@pytest.mark.parametrize("fragment", [
    '<br id="part"/>', "<br>hidden</br>", "<b>nested</b>",
    "<![CDATA[<msg><appmsg><aeskey>secret</aeskey>]]>",
    '<![CDATA[<?xml version="1.0"?><msg><aeskey>secret</aeskey></msg>]]>',
])
def test_card_labels_do_not_leak_native_markup_or_nested_configuration(fragment):
    raw = _app(5, "<title>" + fragment + "Text</title>")
    assert "safe_title" not in _app_metadata(raw, False, False)
    assert "app_card_metadata" not in extract_wechat_text(49, _quote(escape(raw)))["quoted_reference"]


def test_wrapped_xml_cannot_bypass_budgets_or_turn_plain_quoted_text_into_a_card(monkeypatch):
    xml = _app(5, "<title>Literal title</title>")
    text = escape(xml)
    assert extract_wechat_text(49, _quote(escape(text), kind=1))["text_components"][1]["text"] == text
    for bad in (escape('<!DOCTYPE msg [<!ENTITY x "hidden">]>' + xml),
                escape(xml + xml), escape(text), text + "<unknown/>"):
        assert not _app_metadata(bad, False, False)
    monkeypatch.setattr(wechat_text, "MAX_XML_BYTES", len(text.encode()) + 30)
    assert not _app_metadata(text, False, False)


def test_file_metadata_requires_a_unique_type_and_direct_attachment_fields():
    fields = "<title>File</title><appattach><md5>" + "a" * 32 + "</md5></appattach>"
    assert not _app_metadata("<config>" + _app(6, fields) + "</config>", False, False)
    duplicate = _app_metadata(_app(6, "<type>5</type>" + fields), False, False)
    assert "filename" not in duplicate and "checksum_md5" not in duplicate
    conflict = _app_metadata(_app(6, fields + fields), False, False)
    assert not conflict["filename"] and not conflict["checksum_md5"]
