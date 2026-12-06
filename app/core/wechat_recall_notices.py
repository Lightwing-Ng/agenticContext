"""Recognize a message recall from a single archived native system row.

Code version: v1.0.0-codex.0
"""

from __future__ import annotations

import re

from .wechat_text import MAX_XML_BYTES, _Budget, _parse_xml, _system_leaf, _system_xml_payload


_NAME = r'(?:"[^"\r\n]+"|“[^”\r\n]+”|「[^」\r\n]+」)'
_LITERAL = re.compile(
    rf"(?:You|{_NAME}) recalled a message\.?"
    rf"|(?:你|你自己|對方|对方|{_NAME})[ \t]*撤回了(?:一条消息|一條消息|一則訊息)[。.]?"
)
_TARGET_PATHS = ("revokemsg/newmsgid", "newmsgid")


def _server_target(values):
    if len(values) != 1:
        return ""
    from .wechat_mac_refresh_projection import is_native_server_id

    value = values[0]
    return value if is_native_server_id(value) else ""


def _xml_recall(payload, peer_id):
    root = _parse_xml(payload, _Budget())
    if root is None:
        return None
    if root.tag == "sysmsg" and root.attrib == {"type": "revokemsg"}:
        nested = root.findall("revokemsg")
        if len(nested) > 1:
            return None
        containers = [root, *nested]
    elif root.tag == "revokemsg" and not root.attrib:
        containers = [root]
    else:
        return None
    if any(node.attrib for node in containers if node.tag == "revokemsg"):
        return None
    if not any(
        _system_leaf(node, name)
        for node in containers
        for name in ("replacemsg", "content", "newmsgid")
    ):
        return None
    sessions = [element for node in containers for element in node.findall("session")]
    if sessions and (
        len(sessions) != 1 or sessions[0].attrib or len(sessions[0])
        or sessions[0].text != peer_id
    ):
        return None
    targets = [
        _system_leaf(node, "newmsgid")
        for node in containers
        if node.find("newmsgid") is not None
    ]
    return _server_target(targets)


def recall_notice(text, proof, *, peer_id):
    """Return source evidence and an optional original server ID, without changing the row.

    The caller supplies the same archived row's text and provenance and resolves
    any target within the verified account and conversation. Legacy msgid,
    notice server ID, sender name, and timestamp do not identify the original.
    """
    if (
        not isinstance(proof, dict) or type(proof.get("message_type")) is not int
        or proof["message_type"] not in (10000, 10002)
        or proof.get("text_extraction_kind") != "system_text"
        or not isinstance(text, str) or len(text) > MAX_XML_BYTES or "\0" in text
        or not isinstance(peer_id, str) or not peer_id
    ):
        return None
    subtype = proof.get("system_message_subtype")
    if subtype not in (None, "", "revokemsg"):
        return None
    text = text.lstrip("\ufeff \t\r\n").removeprefix("System Message:").strip()
    if not text:
        return None
    source_ids = proof.get("system_source_ids")
    saved_targets = [
        source_ids[path] for path in _TARGET_PATHS if path in source_ids
    ] if isinstance(source_ids, dict) else []
    payload = _system_xml_payload(text)
    if payload is not None:
        if "revokemsg" not in payload or _system_xml_payload(text, peer_id) is None:
            return None
        target = _xml_recall(payload, peer_id)
        if target is None:
            return None
        if saved_targets and target != _server_target(saved_targets):
            target = ""
        return {"evidence": "native_recall_xml", "target_server_id": target}
    if subtype == "revokemsg":
        return {
            "evidence": "native_recall_projection",
            "target_server_id": _server_target(saved_targets),
        }
    if _LITERAL.fullmatch(text):
        return {"evidence": "system_notice_text", "target_server_id": ""}
    return None
