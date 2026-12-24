"""Extract known WeChat textual envelopes without opening attachments or rendering HTML.

Code version: v1.11.3-codex.0
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any
from xml.etree import ElementTree

from .wechat_payments import extract_payment_card


MAX_XML_BYTES = 2 * 1024 * 1024
MAX_XML_DEPTH = 32
MAX_XML_NODES = 20_000
MAX_FORWARD_DEPTH = 8
PARSER_VERSION = "v1.11.3-codex.0"
_XML_DECLARATION = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_WRAPPED_XML = re.compile(r"(?:<!\[CDATA\[|&(?:lt|#0*60|#x0*3[cC]);)")
_NATIVE_ENVELOPE = re.compile(
    r"(?:<|&lt;)(?:\?xml\b|/?(?:msg|appmsg|sysmsg|revokemsg|recordinfo|recordxml|refermsg|appattach|"
    r"recorditem|aeskey|cdnthumburl|cdnattachurl)(?=[\s/>]|&gt;|$))"
)
_CODE = re.compile(r"[0-9]{1,10}")
_SYSTEM_ROOM_PREFIX = re.compile(r"(?P<room>[0-9]{1,32}@chatroom):[ \t]*(?:\r\n|\n|\r)")
_SYSTEM_PLACEHOLDER = re.compile(r"\$(?P<name>[A-Za-z_][A-Za-z0-9_]*)\$")
_SYSTEM_LINK_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PAT_IDENTIFIER = re.compile(r"[A-Za-z0-9_.@-]{1,256}")
_PAT_USER = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{1,127}")
_PAT_PLACEHOLDER = re.compile(r"\$\{([A-Za-z0-9_.@-]{1,256})\}")
_INVITATION_HEADINGS = ("Group Chat Invitation", "邀请你加入群聊", "邀请你加入群组")
_INVITATION_LABEL = r'(?:"[^\r\n]+"|“[^\r\n]+”|「[^\r\n]+」)'
_INVITATION_GROUP_LABEL = r'(?:"[^\r\n]*"|“[^\r\n]*”|「[^\r\n]*」)'
_CHINESE_INVITATION_GROUP = r"(?:" + _INVITATION_GROUP_LABEL + r'|[^"“”「」\r\n]+)'
_ENGLISH_INVITATION = re.compile(
    r"Group Chat Invitation[ \t\r\n]+"
    + _INVITATION_LABEL
    + r" invited you to join the group chat "
    + _INVITATION_GROUP_LABEL
    + r"\. Enter to view details\."
)
_CHINESE_INVITATION = re.compile(
    r"邀请你加入群聊[ \t\r\n]+"
    + _INVITATION_LABEL
    + r"邀请你加入群聊"
    + _CHINESE_INVITATION_GROUP
    + r"[，,]进入可查看详情[。.]"
)
_LEGACY_CHINESE_INVITATION = re.compile(
    r"邀请你加入群组[ \t\r\n]+"
    + _INVITATION_LABEL
    + r"邀请你加入群组"
    + _INVITATION_LABEL
    + r"[，,]进入查看详情[。.]"
)

_FORWARDED_RESOURCES = {
    2: "image",
    3: "audio",
    4: "video",
    5: "app",
    6: "app",
    8: "file",
}


@dataclass
class _Budget:
    """Bound cumulative work when an envelope contains another XML document."""

    xml_bytes: int = 0
    xml_nodes: int = 0
    forward_depth: int = 0


def _parse_xml(raw: str, budget: _Budget) -> ElementTree.Element | None:
    if len(raw) > MAX_XML_BYTES or _XML_DECLARATION.search(raw):
        return None
    try:
        budget.xml_bytes += len(raw.encode("utf-8"))
    except UnicodeEncodeError:
        return None
    if budget.xml_bytes > MAX_XML_BYTES:
        return None
    parser = ElementTree.XMLPullParser(events=("start", "end"))
    root = None
    depth = 0
    try:
        value = raw.lstrip("\ufeff \t\r\n")
        for offset in range(0, len(value), 4096):
            parser.feed(value[offset : offset + 4096])
            for event, element in parser.read_events():
                if event == "start":
                    depth += 1
                    budget.xml_nodes += 1
                    if depth > MAX_XML_DEPTH or budget.xml_nodes > MAX_XML_NODES:
                        return None
                    if root is None:
                        root = element
                else:
                    depth -= 1
        parser.close()
    except (ElementTree.ParseError, ValueError):
        return None
    return root if depth == 0 else None


def _document_text(raw: str, budget: _Budget) -> str | None:
    """Unwrap a single serialized document only in a typed XML slot."""
    if len(raw) > MAX_XML_BYTES:
        return None
    value = raw.lstrip("\ufeff \t\r\n")
    if _WRAPPED_XML.match(value):
        # XML decoding preserves literal ampersands inside CDATA. Do not
        # repeatedly unescape text fields or accept mixed markup as a wrapper.
        wrapper = _parse_xml("<document>" + value + "</document>", budget)
        if wrapper is None or len(wrapper):
            return None
        return (wrapper.text or "").lstrip("\ufeff \t\r\n")
    return raw


def _parse_document(raw: str, budget: _Budget) -> ElementTree.Element | None:
    document = _document_text(raw, budget)
    return _parse_xml(document, budget) if document else None


def _display_value(node: ElementTree.Element | None) -> str:
    """Join literal display fragments separated only by explicit line breaks."""
    if node is None or any(
        child.tag != "br" or child.attrib or len(child) or child.text for child in node
    ):
        return ""
    return (node.text or "") + "".join("\n" + (child.tail or "") for child in node)


def _card_label(node: ElementTree.Element | None) -> str:
    value = _display_value(node)
    return "" if _NATIVE_ENVELOPE.match(value.lstrip("\ufeff \t\r\n")) else value


def _child(parent: ElementTree.Element | None, tag: str) -> ElementTree.Element | None:
    if parent is None:
        return None
    matches = parent.findall(tag)
    return matches[0] if len(matches) == 1 else None


def _leaf(parent: ElementTree.Element | None, path: str) -> str:
    node = parent
    for part in path.split("/"):
        node = _child(node, part)
    # Do not interpret a nested configuration or HTML fragment as a text field.
    return (node.text or "") if node is not None and len(node) == 0 else ""


def _code(value: str) -> int | None:
    value = value.strip()
    return int(value) if _CODE.fullmatch(value) else None


def _usable(value: str) -> bool:
    return bool(value.strip())


def is_group_invitation_text(text: str) -> bool:
    """Recognize complete standard card copy without rewriting it or naming people.

    This is a text-template check, not an identity or native-subtype assertion.
    Callers still need an independently proven message type and source event.
    """
    if not isinstance(text, str) or len(text) > 8192 or "\x00" in text:
        return False
    if text.count("Group Chat Invitation") == 1 and _ENGLISH_INVITATION.fullmatch(text):
        return True
    return bool(
        text.count("邀请你加入群聊") == 2
        and _CHINESE_INVITATION.fullmatch(text)
        or text.count("邀请你加入群组") == 2
        and _LEGACY_CHINESE_INVITATION.fullmatch(text)
    )


def _invitation(appmsg: ElementTree.Element) -> dict[str, Any] | None:
    fields = {}
    for tag, key in (("title", "title"), ("des", "description"), ("url", "url")):
        nodes = appmsg.findall(tag)
        if len(nodes) > 1 or (nodes and len(nodes[0]) != 0):
            return None
        if nodes:
            fields[key] = nodes[0].text or ""
    title, description = fields.get("title", ""), fields.get("description", "")
    if title not in _INVITATION_HEADINGS or not is_group_invitation_text(
        title + "\n" + description
    ):
        return None
    values = [title, description]
    url = fields.get("url", "")
    if _usable(url) and url not in values:
        values.append(url)
    return _result(
        49,
        "\n".join(values),
        "app_text",
        subtype=5,
        flags=["invitation_card_metadata"],
        invitation_card_fields=fields,
    )


def native_components_text(components: list[dict[str, Any]]) -> str:
    """Join source text once; metadata-only items never introduce separators."""
    return "\n\n".join(item["text"] for item in components if _usable(item["text"]))


def _result(
    message_type: int,
    text: str,
    kind: str,
    *,
    subtype: int | None = None,
    flags: list[str] | None = None,
    allow_empty: bool = False,
    **metadata: Any,
) -> dict[str, Any] | None:
    if not _usable(text) and not allow_empty:
        return None
    return {
        "text": text,
        "text_extraction_kind": kind,
        "original_message_type": message_type,
        "appmsg_subtype": subtype,
        "flags": list(dict.fromkeys(flags or [])),
        **metadata,
    }


def _source_fields(item: ElementTree.Element) -> dict[str, Any]:
    """Retain asserted forwarding metadata without assigning its original conversation."""
    source_ids = {}
    for path in (
        "srcMsgSvrId",
        "srcMsgLocalId",
        "dataitemsource/msgid",
        "dataitemsource/svrid",
        "svrid",
    ):
        value = _leaf(item, path)
        if value:
            source_ids[path] = value
    return {
        "source_sender_id": _leaf(item, "dataitemsource/realchatname")
        or _leaf(item, "dataitemsource/fromusr"),
        "source_sender_label": _leaf(item, "sourcename"),
        "source_timestamp": _leaf(item, "sourcetime"),
        "source_create_time": _leaf(item, "srcMsgCreateTime"),
        "source_data_id": item.get("dataid", ""),
        "source_ids": source_ids,
    }


def _record_root(
    node: ElementTree.Element | None, budget: _Budget
) -> ElementTree.Element | None:
    # The only supported chain is recorditem -> [recordxml] -> recordinfo.
    # A second envelope or trailing literal cannot be silently discarded.
    for tag in ("recorditem", "recordxml"):
        if node is None or node.tag != tag:
            continue
        if tag == "recordxml" and node.attrib:
            return None
        if not len(node):
            node = _parse_document(node.text or "", budget)
        elif len(node) == 1 and not (node.text or "").strip() and not (node[0].tail or "").strip():
            node = node[0]
        else:
            return None
    if node is not None and node.tag == "recordinfo" and not len(node):
        node = _parse_document(node.text or "", budget)
    if node is None or node.tag != "recordinfo" or _child(node, "datalist") is None:
        return None
    return node


def _forwarded_quote_component(quoted, metadata):
    return {
        "kind": "forwarded_quote",
        "text": quoted["text"],
        "text_components": quoted["text_components"],
        "quoted_reference": quoted["quoted_reference"],
        "appmsg_subtype": 57,
        "flags": quoted["flags"],
        **metadata,
    }


def _forwarded_item_quote(item, reply, budget):
    """Read the quote carried directly by a native forwarded text item."""
    reference = _child(item, "refermsgitem")
    if (
        reference is None
        or reference.attrib
        or (reference.text or "").strip()
        or any(node.tag in {"appmsg", "msg"} for node in item)
    ):
        return None
    fields = {field.tag for field in reference}
    required = {"type", "content", "svrid"}
    if (
        len(fields) != len(reference)
        or not required <= fields <= required | {"displayname", "referdesc"}
        or any(
            field.attrib or len(field) or (field.tail or "").strip()
            for field in reference
        )
        or _leaf(reference, "type") not in {"1", "3"}
        or not _usable(_leaf(reference, "content"))
        or re.fullmatch(r"[1-9][0-9]{0,19}", _leaf(reference, "svrid")) is None
    ):
        return None
    quoted = _quoted_reply(reply, reference, budget)
    if quoted is not None:
        quoted["flags"].append("forwarded_refermsgitem")
    return quoted


def _forward_components(
    root: ElementTree.Element,
    budget: _Budget,
    *,
    depth: int = 0,
    prefix: tuple[int, ...] = (),
) -> tuple[list[dict[str, Any]], int, bool]:
    components = []
    omitted = 0
    incomplete = False
    datalist = _child(root, "datalist")
    if datalist is None:
        return [], 0, True
    for ordinal, item in enumerate(datalist, start=1):
        path = (*prefix, ordinal)
        if item.tag != "dataitem":
            omitted += 1
            incomplete = True
            continue
        kind = _code(item.get("datatype", ""))
        metadata = {"forwarded_item_path": list(path), **_source_fields(item)}
        # Only explicit app envelopes establish payment or quote roles.
        envelopes = [child for child in item if child.tag in {"appmsg", "msg"}]
        appmsg = envelopes[0] if len(envelopes) == 1 else None
        if appmsg is not None and appmsg.tag == "msg":
            appmsg = _child(appmsg, "appmsg")
        subtype = _code(_leaf(appmsg, "type")) if appmsg is not None else None
        if kind in {1, 49} and subtype in {2000, 2001}:
            payment = extract_payment_card(appmsg, subtype)
            literal = _display_value(_child(item, "datadesc")) if kind == 1 else ""
            if _usable(literal) and (payment is None or literal != payment["text"]):
                components.append(
                    {"kind": "forwarded_text", "text": literal, **metadata}
                )
                incomplete = True
            elif payment is not None:
                components.append(
                    {
                        "kind": "forwarded_text",
                        "text": payment["text"],
                        "original_message_type": 49,
                        "appmsg_subtype": subtype,
                        "text_extraction_kind": "app_text",
                        "payment_card_fields": payment["payment_card_fields"],
                        "flags": payment["flags"],
                        **metadata,
                    }
                )
            else:
                omitted += 1
                incomplete = True
        elif kind in {1, 49} and appmsg is not None and subtype == 57:
            budget.forward_depth += depth
            try:
                quoted = _quoted(appmsg, budget)
            finally:
                budget.forward_depth -= depth
            literal = _display_value(_child(item, "datadesc")) if kind == 1 else ""
            if _usable(literal) and (quoted is None or literal != quoted["text"]):
                # Preserve the previously extracted body when two explicit fields disagree.
                components.append(
                    {"kind": "forwarded_text", "text": literal, **metadata}
                )
                incomplete = True
            elif quoted is not None:
                components.append(_forwarded_quote_component(quoted, metadata))
            else:
                omitted += 1
                incomplete = True
        elif kind == 1:
            text = _display_value(_child(item, "datadesc"))
            if _usable(text):
                quoted = _forwarded_item_quote(item, text, budget)
                components.append(
                    _forwarded_quote_component(quoted, metadata)
                    if quoted is not None
                    else {"kind": "forwarded_text", "text": text, **metadata}
                )
            else:
                omitted += 1
                incomplete = True
        elif kind == 17:
            if depth + budget.forward_depth > MAX_FORWARD_DEPTH:
                incomplete = True
                omitted += 1
                continue
            holders = item.findall("recordinfo") + item.findall("recordxml")
            nested = _record_root(holders[0], budget) if len(holders) == 1 else None
            if nested is None:
                incomplete = True
                omitted += 1
                continue
            values, skipped, partial = _forward_components(
                nested, budget, depth=depth + 1, prefix=path
            )
            if values:
                components.append(
                    {
                        "kind": "forwarded_group",
                        "text": native_components_text(values),
                        "text_components": values,
                        "forwarded_record_title": _leaf(item, "datadesc"),
                        **metadata,
                    }
                )
            omitted += skipped
            incomplete = incomplete or partial
        else:
            # Preserve the occurrence and clock without reading a payload or its title.
            components.append(
                {
                    "kind": "forwarded_resource",
                    "text": "",
                    "resource_kind": _FORWARDED_RESOURCES.get(kind, "unknown"),
                    **({"forwarded_data_type": kind} if kind is not None else {}),
                    **metadata,
                }
            )
    return components, omitted, incomplete


def _forwarded(
    appmsg: ElementTree.Element, budget: _Budget, *, allow_metadata: bool = False
) -> dict[str, Any] | None:
    if budget.forward_depth > MAX_FORWARD_DEPTH:
        return None
    budget.forward_depth += 1
    try:
        root = _record_root(_child(appmsg, "recorditem"), budget)
        if root is None:
            return None
        components, omitted, incomplete = _forward_components(root, budget)
        flags = ["forwarded_text_only"]
        pending = list(components)
        while pending:
            component = pending.pop()
            if component["kind"] == "forwarded_resource":
                flags.append("forwarded_resource_metadata_only")
                break
            pending.extend(component.get("text_components", []))
        if omitted:
            flags.append("forwarded_non_text_or_unreadable_items_omitted")
        if incomplete:
            flags.append("forwarded_record_partially_unreadable")
        return _result(
            49,
            native_components_text(components),
            "forwarded_text",
            subtype=19,
            flags=flags,
            allow_empty=allow_metadata and bool(components),
            text_components=components,
            forwarded_record_title=_card_label(_child(appmsg, "title")),
            omitted_forwarded_items=omitted,
        )
    finally:
        budget.forward_depth -= 1


def _quoted_app_document(
    reference: ElementTree.Element, budget: _Budget
) -> ElementTree.Element | None:
    """Read one bounded explicit app envelope from a native quoted content field."""
    content = _child(reference, "content")
    if content is None:
        return None
    if len(content) == 0:
        root = _parse_document(content.text or "", budget)
    elif (
        len(content) == 1
        and not (content.text or "").strip()
        and not (content[0].tail or "").strip()
    ):
        # Inline XML was already counted by the outer parser's shared budget.
        root = content[0]
    else:
        return None
    if root is None or root.tag not in {"msg", "appmsg"}:
        return None
    return root


def _quoted_app_card(document, appmsg, subtype, reference):
    """Retain only unambiguous literal labels from this bounded quoted envelope."""
    if (
        document is None
        or appmsg is None
        or subtype is None
        or not 0 < subtype <= 2**31 - 1
        or len(appmsg.findall("type")) != 1
        or subtype in {2, 3, 4, 19, 57, 2000, 2001}
        or any(
            len(reference.findall(tag)) > 1
            for tag in (
                "type", "fromusr", "displayname", "chatusr", "createtime",
                "svrid", "msgid", "localid", "content",
            )
        )
        or len(appmsg.findall("appinfo")) > 1
        or document is not appmsg and len(document.findall("appinfo")) > 1
    ):
        return None
    paths = [appmsg.findall("title"), appmsg.findall("sourcedisplayname")]
    names = appmsg.findall("appinfo/appname")
    if document is not appmsg:
        names += document.findall("appinfo/appname")
    paths.append(names)
    if any(len(nodes) > 1 or any(len(node) and not _card_label(node) for node in nodes) for nodes in paths):
        return None
    # Import lazily: the resource catalog also imports the archive module.
    from .wechat_resource_index import CHANNELS_APP_SUBTYPE, _app_label_values

    labels = _app_label_values(document, appmsg, str(subtype))
    if not labels and subtype != CHANNELS_APP_SUBTYPE:
        return None
    return {"schema_version": 1, "appmsg_subtype": subtype, **labels}


def _quoted(appmsg: ElementTree.Element, budget: _Budget) -> dict[str, Any] | None:
    return _quoted_reply(_card_label(_child(appmsg, "title")), _child(appmsg, "refermsg"), budget)


def _quoted_reply(
    reply: str, reference: ElementTree.Element | None, budget: _Budget
) -> dict[str, Any] | None:
    components = []
    if _usable(reply):
        components.append({"kind": "reply_text", "text": reply})
    reference_type = _code(_leaf(reference, "type"))
    flags = ["quoted_reply_envelope"]
    metadata = {
        "original_message_type": reference_type,
        "source_sender_id": _leaf(reference, "fromusr"),
        "source_sender_label": _leaf(reference, "displayname"),
        "source_chat_id": _leaf(reference, "chatusr"),
        "source_timestamp": _leaf(reference, "createtime"),
        "source_ids": {
            key: value
            for key in ("svrid", "msgid", "localid")
            if (value := _leaf(reference, key))
        },
    }
    content = _display_value(_child(reference, "content")) if reference_type == 1 else ""
    quoted_document = (
        _quoted_app_document(reference, budget) if reference_type == 49 else None
    )
    quoted_app = (
        quoted_document
        if quoted_document is not None and quoted_document.tag == "appmsg"
        else _child(quoted_document, "appmsg")
    )
    quoted_subtype = (
        _code(_leaf(quoted_app, "type")) if quoted_app is not None else None
    )
    quoted_reply_body = _card_label(_child(quoted_app, "title")) if quoted_subtype == 57 else ""
    forwarded = (
        _forwarded(quoted_app, budget, allow_metadata=True)
        if quoted_subtype == 19
        else None
    )
    payment = (
        extract_payment_card(quoted_app, quoted_subtype)
        if quoted_subtype in {2000, 2001}
        else None
    )
    if _usable(content):
        components.append({"kind": "quoted_text", "text": content, **metadata})
    elif _usable(quoted_reply_body):
        # A quoted reply's explicit title is its own body, not its quoted speaker.
        # Keep the outer reference identity and do not flatten another quote into it.
        components.append(
            {
                "kind": "quoted_text",
                "text": quoted_reply_body,
                **metadata,
                "appmsg_subtype": 57,
                "text_extraction_kind": "quoted_reply",
                "flags": ["quoted_native_reply_body"],
            }
        )
        flags.append("quoted_native_reply_body")
    elif payment is not None:
        components.append(
            {
                "kind": "quoted_text",
                "text": payment["text"],
                **metadata,
                "appmsg_subtype": quoted_subtype,
                "text_extraction_kind": "app_text",
                "payment_card_fields": payment["payment_card_fields"],
                "flags": payment["flags"],
            }
        )
        flags.extend("quoted_" + flag for flag in payment["flags"])
    elif forwarded is not None:
        # The quote's forwarder and its embedded original authors are different roles.
        components.append(
            {
                "kind": "quoted_forwarded_text",
                "text": forwarded["text"],
                **metadata,
                "appmsg_subtype": 19,
                "forwarded_record_title": forwarded["forwarded_record_title"],
                "text_components": forwarded["text_components"],
                "omitted_forwarded_items": forwarded["omitted_forwarded_items"],
                "flags": forwarded["flags"],
            }
        )
        flags.extend("quoted_" + flag for flag in forwarded["flags"])
    elif reference_type is not None and reference_type != 1:
        card = _quoted_app_card(
            quoted_document, quoted_app, quoted_subtype, reference
        )
        if card is not None:
            metadata["app_card_metadata"] = card
        flags.append("quoted_non_text_content_omitted")
    else:
        flags.append("quoted_text_unavailable")
    if not _usable(reply):
        flags.append("reply_text_unavailable")
    return _result(
        49,
        native_components_text(components),
        "quoted_reply",
        subtype=57,
        flags=flags,
        text_components=components,
        quoted_reference=metadata,
    )


def _system_xml_payload(raw: str, peer_id: str = "", *, budget: _Budget | None = None) -> str | None:
    stripped = raw.lstrip("\ufeff \t\r\n")
    prefix = _SYSTEM_ROOM_PREFIX.match(stripped)
    if prefix:
        if peer_id and prefix["room"] != peer_id:
            return None
        stripped = stripped[prefix.end() :].lstrip("\ufeff \t\r\n")
    if _WRAPPED_XML.match(stripped):
        stripped = _document_text(stripped, budget or _Budget()) or ""
    return stripped if stripped.startswith("<") else None


def _system_container(node: ElementTree.Element | None, allowed: set[str]) -> bool:
    return bool(
        node is not None
        and not (node.text or "").strip()
        and all(
            child.tag in allowed and not (child.tail or "").strip() for child in node
        )
    )


def _system_leaf(node: ElementTree.Element | None, tag: str) -> str | None:
    child = _child(node, tag)
    if child is None or child.attrib or len(child):
        return None
    return child.text or ""


def _system_profile_text(link: ElementTree.Element) -> str | None:
    if not _system_container(link, {"memberlist", "separator"}):
        return None
    members = _child(link, "memberlist")
    separators = link.findall("separator")
    if (
        members is None
        or members.attrib
        or not len(members)
        or not _system_container(members, {"member"})
        or len(separators) > 1
        or len(link) != 1 + len(separators)
    ):
        return None
    separator = _system_leaf(link, "separator") if separators else ""
    if separator is None or (len(members) > 1 and not separators):
        return None
    names, usernames = [], set()
    for member in members:
        username = _system_leaf(member, "username")
        nickname = _system_leaf(member, "nickname")
        if (
            member.attrib
            or len(member) != 2
            or not _system_container(member, {"username", "nickname"})
            or username is None
            or (username and not _usable(username))
            or not _usable(nickname or "")
            or (username and username in usernames)
        ):
            return None
        # Some native links retain a literal display label without an identity.
        if username:
            usernames.add(username)
        names.append(nickname)
    # An observed separator is literal source copy, not a locale-dependent join.
    try:
        expanded_bytes = sum(len(name.encode("utf-8")) for name in names)
        expanded_bytes += len(separator.encode("utf-8")) * (len(names) - 1)
    except UnicodeEncodeError:
        return None
    if expanded_bytes > MAX_XML_BYTES:
        return None
    return separator.join(names)


def _system_hidden_action(link: ElementTree.Element, template_type: str) -> bool:
    if link.attrib.get("name") != "revoke" or link.attrib.get("hidden") != "1":
        return False
    if set(link.attrib) != {"name", "type", "hidden"}:
        return False
    if not _usable(_system_leaf(link, "title") or ""):
        return False
    if (
        template_type == "tmpl_type_profilewithrevoke"
        and link.get("type") == "link_revoke"
        and len(link) == 2
        and _system_container(link, {"title", "usernamelist"})
    ):
        usernames = _child(link, "usernamelist")
        return bool(
            usernames is not None
            and not usernames.attrib
            and len(usernames)
            and _system_container(usernames, {"username"})
            and all(
                not child.attrib and not len(child) and _usable(child.text or "")
                for child in usernames
            )
        )
    if (
        template_type == "tmpl_type_profilewithrevokeqrcode"
        and link.get("type") == "link_revoke_qrcode"
        and len(link) == 3
        and _system_container(link, {"title", "username", "qrcodeURL", "qrcode"})
        and _usable(_system_leaf(link, "username") or "")
    ):
        # These observed aliases are mutually exclusive and remain hidden metadata.
        qrcodes = link.findall("qrcodeURL") + link.findall("qrcode")
        return len(qrcodes) == 1 and not qrcodes[0].attrib and not len(qrcodes[0])
    return False


def _system_link_text(link: ElementTree.Element, template_type: str) -> str | None:
    if _system_hidden_action(link, template_type):
        return ""
    if set(link.attrib) != {"name", "type"}:
        return None
    if link.get("type") == "link_plain":
        if len(link) != 1 or not _system_container(link, {"plain"}):
            return None
        # An explicitly empty literal is evidence, unlike a missing text leaf.
        return _system_leaf(link, "plain")
    elif link.get("type") == "link_profile":
        value = _system_profile_text(link)
    elif (
        template_type == "tmpl_type_admin_explain"
        and link.get("name") == "adminexplain"
        and link.get("type") == "link_admin_explain"
        and len(link) == 1
        and _system_container(link, {"title"})
    ):
        # The archived title is inert source copy, never an executable action.
        value = _system_leaf(link, "title")
    else:
        return None
    return value if value is not None and _usable(value) else None


def _system_template_text(content: ElementTree.Element | None) -> str | None:
    if (
        content is None
        or set(content.attrib) != {"type"}
        or content.get("type")
        not in {
            "tmpl_type_profile",
            "tmpl_type_profilewithrevoke",
            "tmpl_type_profilewithrevokeqrcode",
            "tmpl_type_admin_explain",
        }
        or not _system_container(content, {"plain", "template", "link_list"})
        or len(content.findall("plain")) > 1
        or (content.findall("plain") and _system_leaf(content, "plain") is None)
    ):
        return None
    template = _system_leaf(content, "template")
    links = _child(content, "link_list")
    if (
        not template
        or links is None
        or links.attrib
        or not len(links)
        or not _system_container(links, {"link"})
    ):
        return None
    values = {}
    for link in links:
        name = link.get("name", "")
        if content.get("type") == "tmpl_type_admin_explain" and link.get("type") != {
            "ownername": "link_profile",
            "adminexplain": "link_admin_explain",
        }.get(name):
            return None
        value = _system_link_text(link, content.get("type", ""))
        if _SYSTEM_LINK_NAME.fullmatch(name) is None or name in values or value is None:
            return None
        values[name] = value
    if content.get("type") == "tmpl_type_admin_explain" and set(values) != {
        "ownername",
        "adminexplain",
    }:
        return None
    matches = tuple(_SYSTEM_PLACEHOLDER.finditer(template))
    if not matches or {match["name"] for match in matches} != set(values):
        return None
    parts, offset, expanded_bytes = [], 0, 0
    for match in matches:
        literal = template[offset : match.start()]
        if "$" in literal:
            return None
        value = values[match["name"]]
        for part in (literal, value):
            try:
                expanded_bytes += len(part.encode("utf-8"))
            except UnicodeEncodeError:
                return None
            if expanded_bytes > MAX_XML_BYTES:
                return None
            parts.append(part)
        offset = match.end()
    suffix = template[offset:]
    if "$" in suffix:
        return None
    try:
        expanded_bytes += len(suffix.encode("utf-8"))
    except UnicodeEncodeError:
        return None
    if expanded_bytes > MAX_XML_BYTES:
        return None
    parts.append(suffix)
    return "".join(parts)


def _system_decimal_leaf(node: ElementTree.Element, tag: str) -> bool:
    value = _system_leaf(node, tag)
    return value is not None and re.fullmatch(r"[0-9]{1,20}", value) is not None


def is_native_pat_projection(
    native: Any, local_type: int, *, peer_id: str | None = None
) -> bool:
    """Recognize only the closed pat projection, preserving neutral system roles.

    This validates representation and optional room agreement. It does not assert
    participant identity from a label or replace authenticated source validation.
    """
    fields = {
        "text",
        "text_extraction_kind",
        "original_message_type",
        "appmsg_subtype",
        "flags",
        "system_message_subtype",
        "system_source_ids",
    }
    if (
        type(local_type) is not int
        or local_type & 0xFFFFFFFF != 49
        or local_type >> 32 not in {0, 62}
        or not isinstance(native, dict)
        or set(native) != fields
        or native.get("text_extraction_kind") != "system_text"
        or type(native.get("original_message_type")) is not int
        or native["original_message_type"] != 49
        or type(native.get("appmsg_subtype")) is not int
        or native["appmsg_subtype"] != 62
        or native.get("flags") != ["system_notice"]
        or native.get("system_message_subtype") != "pat"
        or not isinstance(native.get("text"), str)
        or not _usable(native["text"])
        or "\x00" in native["text"]
    ):
        return False
    identifiers = native.get("system_source_ids")
    source_keys = {
        "patinfo/fromusername",
        "patinfo/chatusername",
        "patinfo/pattedusername",
    }
    if (
        not isinstance(identifiers, dict)
        or set(identifiers) != source_keys
        or any(not isinstance(value, str) for value in identifiers.values())
        or any(
            _PAT_USER.fullmatch(identifiers[field]) is None
            for field in ("patinfo/fromusername", "patinfo/pattedusername")
        )
        or _PAT_IDENTIFIER.fullmatch(identifiers["patinfo/chatusername"]) is None
        or peer_id is not None
        and (
            not isinstance(peer_id, str)
            or identifiers["patinfo/chatusername"] != peer_id
        )
    ):
        return False
    try:
        return len(native["text"].encode("utf-8")) <= MAX_XML_BYTES
    except UnicodeEncodeError:
        return False


def _pat(appmsg: ElementTree.Element) -> dict[str, Any] | None:
    """Read the observed version-2 pat envelope as literal system display copy.

    Participant fields remain source assertions. Source producers must separately
    bind the actor, room and event identity to their authenticated native row.
    """
    pat = _child(appmsg, "patinfo")
    fields = {
        "fromusername",
        "chatusername",
        "pattedusername",
        "patsuffixversion",
        "template",
    }
    if (
        pat is None
        or pat.attrib
        or not _system_container(pat, fields | {"patsuffix"})
        or any(_system_leaf(pat, field) is None for field in fields)
        or _system_leaf(pat, "patsuffixversion") != "2"
    ):
        return None
    actor = _system_leaf(pat, "fromusername")
    target = _system_leaf(pat, "pattedusername")
    chat = _system_leaf(pat, "chatusername")
    title = _system_leaf(appmsg, "title")
    template = _system_leaf(pat, "template")
    suffix = _system_leaf(pat, "patsuffix") if pat.find("patsuffix") is not None else ""
    if (
        any(
            _PAT_IDENTIFIER.fullmatch(value or "") is None
            for value in (actor, target, chat)
        )
        or title is None
        or not _usable(title)
        or "\x00" in title
        or template is None
        or suffix is None
        or _PAT_PLACEHOLDER.findall(template) != [actor, target]
        or not template.endswith(suffix)
    ):
        return None
    result = _result(
        49,
        title,
        "system_text",
        subtype=62,
        flags=["system_notice"],
        system_message_subtype="pat",
        system_source_ids={
            "patinfo/fromusername": actor,
            "patinfo/chatusername": chat,
            "patinfo/pattedusername": target,
        },
    )
    return result if is_native_pat_projection(result, 49) else None


def _system_revoke_metadata(node: ElementTree.Element) -> bool:
    """Validate the observed auxiliary shape without exposing its opaque values."""
    if (
        node.attrib
        or len(node) != 2
        or not _system_container(node, {"groupinfo", "media_expire_at"})
        or not _system_decimal_leaf(node, "media_expire_at")
    ):
        return False
    group = _child(node, "groupinfo")
    return bool(
        group is not None
        and not group.attrib
        and len(group) == 3
        and _system_container(group, {"type", "id", "count"})
        and _system_decimal_leaf(group, "type")
        and _system_decimal_leaf(group, "count")
        and _usable(_system_leaf(group, "id") or "")
    )


def _system_revoke_content_text(root: ElementTree.Element) -> str | None:
    """Project the source display leaf only when every legacy alternative is absent."""
    if (
        root.attrib != {"type": "revokemsg"}
        or not _system_container(root, {"revokemsg", "extcommoninfo"})
        or len(root.findall("extcommoninfo")) > 1
        or root.findall("replacemsg")
    ):
        return None
    revoke = _child(root, "revokemsg")
    if (
        revoke is None
        or revoke.attrib
        or len(revoke) != 2
        or not _system_container(revoke, {"content", "revoketime"})
        or revoke.findall("replacemsg")
        or not _system_decimal_leaf(revoke, "revoketime")
    ):
        return None
    metadata = _child(root, "extcommoninfo")
    if metadata is not None and not _system_revoke_metadata(metadata):
        return None
    text = _system_leaf(revoke, "content")
    return text if text is not None and _usable(text) else None


def _system_deleted_member_text(root: ElementTree.Element) -> str | None:
    """Keep duplicated explicit display copy while omitting the separate action."""
    if (
        root.attrib != {"type": "delchatroommember"}
        or len(root) != 1
        or not _system_container(root, {"delchatroommember"})
    ):
        return None
    notice = _child(root, "delchatroommember")
    if (
        notice is None
        or notice.attrib
        or len(notice) != 3
        or not _system_container(notice, {"plain", "text", "link"})
    ):
        return None
    plain, text = _system_leaf(notice, "plain"), _system_leaf(notice, "text")
    link = _child(notice, "link")
    if (
        plain is None
        or not _usable(plain)
        or text != plain
        or link is None
        or link.attrib
        or len(link) not in {3, 4}
        or not _system_container(link, {"scene", "text", "memberlist", "qrcode"})
        or not _usable(_system_leaf(link, "scene") or "")
        or not _usable(_system_leaf(link, "text") or "")
        or len(link.findall("qrcode")) > 1
        or link.findall("qrcode")
        and _system_leaf(link, "qrcode") is None
    ):
        return None
    members = _child(link, "memberlist")
    if (
        members is None
        or members.attrib
        or len(members) != 1
        or not _system_container(members, {"username"})
        or not _usable(_system_leaf(members, "username") or "")
    ):
        return None
    return plain


def _system_recall_ids(root: ElementTree.Element) -> dict[str, str] | None:
    """Keep the same scope and target evidence for XML and projected notices."""
    containers = [("", root)]
    if root.tag == "sysmsg" and root.attrib == {"type": "revokemsg"}:
        nested = root.findall("revokemsg")
        if len(nested) > 1 or (nested and nested[0].attrib):
            return None
        if nested:
            containers.append(("revokemsg/", nested[0]))
    elif root.tag != "revokemsg" or root.attrib:
        return None
    if not any(
        _system_leaf(node, name)
        for _, node in containers
        for name in ("replacemsg", "content", "newmsgid")
    ):
        return None

    # An empty ID records a declared but unusable field. Dropping its key
    # would allow a malformed explicit target to become a same-row match.
    ids = {}
    for prefix, node in containers:
        for tag in ("session", "newmsgid"):
            if node.find(tag) is not None:
                ids[prefix + tag] = _system_leaf(node, tag) or ""
        if legacy := _system_leaf(node, "msgid"):
            ids[prefix + "msgid"] = legacy
    for tag in ("session", "newmsgid"):
        declarations = sum(node.tag.rsplit("}", 1)[-1] == tag for node in root.iter())
        if declarations > len({tag, "revokemsg/" + tag}.intersection(ids)):
            ids[tag] = ""
    return ids


def _system_xml_fields(raw: str, budget: _Budget) -> dict[str, Any] | None:
    root = _parse_xml(raw, budget)
    if root is None:
        return None
    subtype = root.get("type", "")
    text = ""
    if root.tag == "sysmsg":
        paths = {
            "revokemsg": ("revokemsg/replacemsg", "replacemsg"),
            "sysmsgtemplate": ("sysmsgtemplate/content_template/plain",),
            "editrevokecontent": ("editrevokecontent/text",),
        }.get(subtype, ())
        for path in paths:
            candidate = _leaf(root, path)
            if _usable(candidate):
                text = candidate
                break
        if subtype == "revokemsg" and not _usable(text):
            text = _system_revoke_content_text(root) or ""
        elif subtype == "delchatroommember":
            text = _system_deleted_member_text(root) or ""
        if subtype == "sysmsgtemplate" and not _usable(text):
            template = _child(root, "sysmsgtemplate")
            if (
                root.attrib != {"type": "sysmsgtemplate"}
                or len(root) != 1
                or not _system_container(root, {"sysmsgtemplate"})
                or template is None
                or template.attrib
                or len(template) != 1
                or not _system_container(template, {"content_template"})
            ):
                return None
            text = _system_template_text(_child(template, "content_template")) or ""
    elif root.tag == "revokemsg":
        subtype = "revokemsg"
        text = _leaf(root, "replacemsg")
    if not _usable(text):
        return None
    if subtype == "revokemsg":
        ids = _system_recall_ids(root)
        if ids is None:
            return None
    else:
        ids = {
            path: value
            for path in ("revokemsg/newmsgid", "revokemsg/msgid", "newmsgid", "msgid")
            if (value := _leaf(root, path))
        }
    return {"text": text, "system_message_subtype": subtype, "system_source_ids": ids}


def project_system_notice_text(raw: str, *, peer_id: str = "") -> str | None:
    """Project a known XML system envelope as inert display text, or return None.

    This helper does not classify ordinary messages. Callers must already know the
    record is a system notice and retain its raw text when projection is unavailable.
    A supplied peer validates an observed numeric-room prefix without inferring an
    identity from any template member or turning a profile into an active link.
    """
    if (
        not isinstance(raw, str)
        or not isinstance(peer_id, str)
        or len(raw) > MAX_XML_BYTES
        or "\x00" in raw
    ):
        return None
    budget = _Budget()
    payload = _system_xml_payload(raw, peer_id, budget=budget)
    if payload is None:
        return None
    fields = _system_xml_fields(payload, budget)
    return fields["text"] if fields is not None else None


def project_news_digest_text(raw: str) -> str | None:
    """Display the text fields of a legacy newsapp digest recognized by its caller."""
    if len(raw) > MAX_XML_BYTES or not raw.lstrip("\ufeff \t\r\n").startswith("<mmreader"):
        return None
    root = _parse_xml(raw, _Budget())
    if root is None or root.tag != "mmreader":
        return None
    category = _child(root, "category")
    if category is None:
        return None
    publisher = _leaf(category, "name").strip()
    entries = [
        (
            entry.tag,
            _leaf(entry, "title").strip(),
            _leaf(entry, "digest").strip(),
            _leaf(entry, "url").strip(),
        )
        for entry in category
        if entry.tag in {"item", "newitem"}
    ]
    if not publisher or not entries:
        return None

    # The legacy item slot can repeat the lead article from the newitem list.
    listed_articles = {
        (title, digest, url) for tag, title, digest, url in entries if tag == "newitem"
    }
    sections = [publisher]
    for tag, title, digest, url in entries:
        if not title:
            return None
        if tag == "item" and (title, digest, url) in listed_articles:
            continue
        sections.append(title + "\n" + digest if digest and digest != title else title)
    return "\n\n".join(sections)


def _system_text(message_type: int, raw: str, budget: _Budget, peer_id: str) -> dict[str, Any] | None:
    stripped = raw.lstrip("\ufeff \t\r\n")
    payload = _system_xml_payload(raw, peer_id, budget=budget)
    if payload is None:
        if (
            _SYSTEM_ROOM_PREFIX.match(stripped)
            or _WRAPPED_XML.match(stripped)
            or stripped.startswith(("{", "["))
            or "\x00" in raw
            or not any(character.isalpha() for character in raw)
        ):
            return None
        return _result(message_type, raw, "system_text", flags=["system_notice"])
    if len(raw) > MAX_XML_BYTES or "\x00" in raw:
        return None
    fields = _system_xml_fields(payload, budget)
    if fields is None:
        return None
    text = fields.pop("text")
    if fields["system_message_subtype"] == "revokemsg":
        # An encoded second envelope in the display copy is not source evidence.
        display = text.lstrip("\ufeff \t\r\n").removeprefix("System Message:").strip()
        if "revokemsg" in display and _system_xml_payload(display) is not None:
            return None
        # A verified matching peer is already bound by the native source. Keep
        # the stored projection signature stable when replaying that same row.
        ids = fields["system_source_ids"]
        sessions = [path for path in ("session", "revokemsg/session") if path in ids]
        if peer_id and len(sessions) == 1 and ids[sessions[0]] == peer_id:
            del ids[sessions[0]]
    return _result(message_type, text, "system_text", flags=["system_notice"], **fields)


def extract_wechat_text(message_type: int, raw: str, *, peer_id: str = "") -> dict[str, Any] | None:
    """Return known text plus provenance, or None for unsupported or unsafe content.

    The caller removes a verified received-group sender prefix first. A known
    peer also binds the numeric room prefix of a system envelope. Forwarded and
    quoted content remains embedded source evidence, not independent conversations.
    XML work is bounded across nested documents; no external resources are opened.
    """
    if (
        isinstance(message_type, bool)
        or not isinstance(message_type, int)
        or not isinstance(raw, str)
        or not _usable(raw)
    ):
        return None
    if message_type == 1:
        return _result(1, raw, "plain_text")
    if message_type not in {49, 10000, 10002}:
        return None
    budget = _Budget()
    if message_type in {10000, 10002}:
        return _system_text(message_type, raw, budget, peer_id)
    root = _parse_document(raw, budget)
    if root is None:
        return None
    appmsg = root if root.tag == "appmsg" else _child(root, "appmsg")
    if appmsg is None or root.tag not in {"msg", "appmsg"}:
        return None
    subtype = _code(_leaf(appmsg, "type"))
    if subtype == 1:
        values = []
        for path in ("title", "des"):
            text = _card_label(_child(appmsg, path))
            if _usable(text) and text not in values:
                values.append(text)
        return _result(49, "\n".join(values), "app_text", subtype=1)
    if subtype == 5:
        return _invitation(appmsg)
    if subtype == 19:
        return _forwarded(appmsg, budget)
    if subtype == 57:
        return _quoted(appmsg, budget)
    if subtype == 62:
        return _pat(appmsg)
    if subtype in {2000, 2001}:
        payment = extract_payment_card(appmsg, subtype)
        if payment is not None:
            return _result(
                49,
                payment["text"],
                "app_text",
                subtype=subtype,
                flags=payment["flags"],
                payment_card_fields=payment["payment_card_fields"],
            )
    return None
