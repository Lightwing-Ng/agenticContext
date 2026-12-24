"""Adapt indexed human conversations to the shared Local resources page model."""

# Code version: v1.54.0-codex.0

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import hashlib
from html import unescape
from html.parser import HTMLParser
import json
import re
import sqlite3

from .wechat_archive import WechatArchiveRepository, wechat_archive_path
from .wechat_contacts import (
    WechatContactRepository,
    canonical_contact_id,
    classify_wechat_identifier,
)
from .wechat_contact_embedded import _recovered_forwarded_author
from .wechat_context_evidence import WechatContextEvidence
from .wechat_context_links import WechatContextLinks
from .wechat_display_names import WechatDisplayNames, verified_contact_profile_name
from .wechat_forwarded import (
    apply_forwarded_clock_evidence,
    project_forwarded_references,
    project_html_forwarded,
    project_native_forwarded,
)
from .wechat_forwarded_clocks import WechatForwardedClocks
from .wechat_forwarded_authors import WechatForwardedAuthors
from .wechat_forwarded_original_authors import project_forwarded_original_authors
from .wechat_forwarded_previews import WechatForwardedPreviews
from .wechat_html_forwarded_resources import WechatHtmlForwardedResources
from .wechat_live_store import live_resource_reference
from .wechat_mac_resources import WechatMacResourceResolver
from .wechat_payment_copy import localize_payment_presentation
from .wechat_payments import payment_presentation
from .wechat_quoted_contacts import (
    _exact_original_quoted_author,
    _literal_group_quoted_author,
    _literal_quote_remark,
    _native_quote,
    _quoted_author,
    _verified_literal_quote_contact,
    project_native_quoted_contacts,
)
from .wechat_quoted_resources import (
    MACOS_NESTED_IMAGE_BASIS,
    MACOS_NESTED_INLINE_APP_BASIS,
    _inline_app_resource,
    _merge_app_resources,
    _project_nested_resources,
    project_native_quoted_resources,
)
from .wechat_quote_padding import project_native_quote_padding
from .wechat_record_presentation import compact_record_fields
from .wechat_reconcile import native_text_metadata
from .wechat_text import (
    native_components_text,
    project_news_digest_text,
    project_system_notice_text,
)
from .wechat_text_observations import WechatTextObservations
from .wechat_resources import present_resource, resource_reference


_LEGACY_QUOTE_SEPARATOR = re.compile(r"[ \t]*-(?:[ \t]+-){14}[ \t]*")
_SYSTEM_STATUS_ICONS = re.compile(
    r"(?P<space> ?)(?:\$\{wxid_[A-Za-z0-9_]+@textstatusicon\})+"
)
_SYSTEM_NOTICE_ANCHOR = re.compile(
    r"<a\b[^<>]*>(?P<label>[^<>]*)</a\s*>", re.IGNORECASE
)
_MACOS_RECOVERY_PRESENTATION = object()
_MACOS_RESOURCE_KINDS = {
    3: "image", 34: "audio", 43: "video", 47: "sticker", 49: "app", 62: "video",
}
_MACOS_ROOM = re.compile(r"[1-9][0-9]*@(?:im\.)?chatroom")
_MACOS_QUOTE_SOURCE_FIELDS = (
    "source_id", "snapshot_id", "account_id", "peer_id", "main_sha256",
    "wal_sha256", "database_relative_path", "table",
)


def _scoped_native_profile_name(
    repository, display_names, contact, sender, context, scoped_cache, *, allow_remark=False,
):
    """Read one account-wide label from exact native contact observations."""
    if contact.get("identity_status") != "verified":
        return ""
    account = context["account_id"]
    partition = context["partition_id"]
    scoped = None
    if contact.get("observations_truncated"):
        if (
            not display_names.account_owner(context)
            or classify_wechat_identifier(sender)["kind"] not in {"wechat_account", "wechat_identity"}
        ):
            return ""
        try:
            contact_id = canonical_contact_id(sender, authority="native_message_sender")
        except ValueError:
            return ""
        if contact.get("id") != contact_id:
            return ""
        key = contact_id, partition, account
        if key not in scoped_cache:
            observed = repository.query_observations(
                contact_id, page_size=256, source_id=partition, owner_account_id=account, room_id="",
            )
            rows = observed["items"]
            scoped_cache[key] = rows if len(rows) == observed["total_count"] else ()
        scoped = scoped_cache[key]
    kinds = ("remark", "nickname") if allow_remark else ("nickname",)
    for kind in kinds:
        observations = scoped if scoped is not None else contact.get(
            "remarks" if kind == "remark" else "names", (),
        )
        labels = {
            observation["value"]
            for observation in observations
            if observation["kind"] == kind
            and observation["source_id"] == partition
            and observation["owner_account_id"] == account
            and observation["room_id"] == ""
            and observation["value"] not in ("", sender, "Unknown sender")
        }
        if labels:
            return next(iter(labels)) if len(labels) == 1 else ""
    return ""


def _is_exact_direct_peer(display_names, context, contact, sender):
    return (
        context.get("kind") == "direct"
        and context.get("peer_id") == sender
        and classify_wechat_identifier(sender)["kind"] in {"wechat_account", "wechat_identity"}
        and display_names.account_owner(context)
        and contact.get("id") == canonical_contact_id(sender, authority="native_message_sender")
    )


def _macos_recovery_source_context(row):
    """Separate a sealed Mac observation from its receiving conversation's source."""
    from .wechat_macos_recovery import validated_recovery_receipt

    receipt = validated_recovery_receipt(row)
    if receipt is None:
        return {}
    return {
        "_macos_recovery_validated": _MACOS_RECOVERY_PRESENTATION,
        "_macos_recovery_receipt": receipt,
        "source_label": "WeChat for Mac local database",
        "source_file": "WeChat for Mac local database: "
        + receipt["database_relative_path"],
        "source_snapshot_id": receipt["snapshot_id"],
        "backup_id": "",
    }


def _macos_recovery_receipt(item):
    """Require the runtime validation boundary, never a stored JSON assertion."""
    context = item.messaging
    receipt = context.get("_macos_recovery_receipt")
    proof = context.get("provenance")
    if (
        context.get("_macos_recovery_validated") is not _MACOS_RECOVERY_PRESENTATION
        or not isinstance(receipt, dict)
        or not isinstance(proof, dict)
        or proof.get("macos_recovery") != receipt
        or receipt.get("account_id") != context.get("account_id")
        or receipt.get("peer_id") != context.get("peer_id")
        or receipt.get("session_id") != item.conversation_id
    ):
        return None
    return receipt


def _macos_quote_originals(items, originals):
    by_server = {}
    for original in [*items, *originals]:
        receipt = _macos_recovery_receipt(original)
        if receipt is not None:
            key = original.conversation_id, receipt["server_id"]
            by_server.setdefault(key, []).append(original)
    return by_server


def _macos_exact_quote_original(
    item, reference, matches, *, require_reference_time=False, inverted_text=None,
):
    """Reuse one original only inside its unchanged authenticated native source."""
    if len(matches) != 1:
        return None
    original = matches[0]
    current, previous = _macos_recovery_receipt(item), _macos_recovery_receipt(original)
    epoch = reference.get("source_timestamp", "")
    if (
        current is None
        or previous is None
        or original is item
        or not isinstance(original.stable_id, str)
        or re.fullmatch(r"[0-9a-f]{64}", original.stable_id) is None
        or original.conversation_id != item.conversation_id
        or str(reference.get("source_ids", {}).get("svrid")) != previous["server_id"]
        or any(
            key not in previous or key not in current or previous[key] != current[key]
            for key in _MACOS_QUOTE_SOURCE_FIELDS
        )
        or previous["local_id"] >= current["local_id"]
        or previous["create_time"] > current["create_time"]
        or original.messaging["provenance"].get("message_type")
        != reference.get("original_message_type")
        or require_reference_time and not epoch
    ):
        return None
    original_time = previous["create_time"]
    if inverted_text is not None:
        # A direct reply can record the owner in fromusr and copy the clock one second early.
        if (
            epoch not in {str(original_time), str(original_time - 1)}
            or (original.role, original.messaging.get("sender_id")) not in {
                ("received", current["peer_id"]), ("sent", current["account_id"]),
            }
            or original.messaging["provenance"].get("text_extraction_kind") != "plain_text"
            or original.content_text != inverted_text
        ):
            return None
    elif (epoch and epoch != str(original_time)) or not _exact_original_quoted_author(
        reference, current["peer_id"], original.messaging.get("sender_id"),
        item.messaging.get("sender_id"),
    ):
        return None
    return original


def _present_macos_recovery_quotes(items, *, originals=()):
    """Resolve body-free native references inside authenticated Mac scopes."""
    if len(items) > 1_000 or len(originals) > 1_000:
        return
    by_server = _macos_quote_originals(items, originals)
    for item in items:
        quote = item.messaging.get("quoted_reply")
        if isinstance(quote, dict) and quote.get("forwarded_record_basis") == (
            "exact_authenticated_macos_forwarded_original_v1"
        ):
            quote.pop("forwarded_record", None)
            quote.pop("forwarded_record_basis", None)
        if isinstance(quote, dict) and quote.get("resource_basis") in {
            "authenticated_macos_nontext_quote_type_v1",
            "authenticated_macos_inline_quoted_app_card_v1",
            "exact_authenticated_macos_resource_original_v1",
        }:
            for field in ("resource", "resource_basis", "resource_original"):
                quote.pop(field, None)
        receipt = _macos_recovery_receipt(item)
        candidate = _native_quote(item.messaging)
        if receipt is None or candidate is None:
            continue
        quote, reference = candidate
        kind = _MACOS_RESOURCE_KINDS.get(reference.get("original_message_type"))
        if kind is None or quote.get("forwarded_record") or quote.get("payment"):
            continue
        proof = item.messaging["provenance"]
        try:
            metadata = native_text_metadata(proof, proof.get("locator", {}))
            components = metadata.get("text_components", [])
            if (
                metadata.get("appmsg_subtype") != 57
                or len(components) != 1
                or components[0].get("kind") != "reply_text"
                or native_components_text(components) != item.content_text
            ):
                continue
        except (ValueError, TypeError, KeyError, RecursionError):
            continue
        server = reference.get("source_ids", {}).get("svrid")
        matches = by_server.get((item.conversation_id, server), ())
        original = _macos_exact_quote_original(item, reference, matches)
        if (
            original is not None and kind == "app"
            and reference.get("source_timestamp")
            and not reference.get("app_card_metadata")
        ):
            original_proof = original.messaging["provenance"]
            if original_proof.get("appmsg_subtype") == 19:
                record = project_native_forwarded(
                    original_proof, parent_id=original.stable_id,
                    account_id=receipt["account_id"],
                )
                if record is not None and native_components_text(
                    original_proof["text_components"]
                ) == original.content_text:
                    quote["forwarded_record"] = record
                    quote["forwarded_record_basis"] = (
                        "exact_authenticated_macos_forwarded_original_v1"
                    )
                    continue
        resource = {
            "kind": kind,
            "availability": "metadata_only",
            "account_id": receipt["account_id"],
            "peer_id": receipt["peer_id"],
        }
        quote["resource_basis"] = "authenticated_macos_nontext_quote_type_v1"
        quote.pop("resource_original", None)
        inline = _inline_app_resource(reference)
        if inline is not None:
            resource.update(inline)
            quote["resource_basis"] = "authenticated_macos_inline_quoted_app_card_v1"
        if original is not None:
            previous = _macos_recovery_receipt(original)
            original_proof = original.messaging["provenance"]
            original_resource = resource_reference(
                original_proof, receipt["account_id"], receipt["peer_id"]
            )
            allowed_kinds = {"app", "file"} if kind == "app" else {kind}
            if (
                previous is not None
                and original_proof.get("text_extraction_kind")
                == "resource_placeholder"
                and original_resource is not None
                and original_resource.get("availability") == "metadata_only"
                and original_resource.get("kind") in allowed_kinds
                and original_resource.get("native_time") == previous["create_time"]
            ):
                merged = _merge_app_resources(inline, original_resource)
                if merged is None:
                    resource = {"kind": kind, "availability": "metadata_only"}
                    quote["resource_basis"] = "authenticated_macos_nontext_quote_type_v1"
                else:
                    resource = merged
                    quote["resource_basis"] = "exact_authenticated_macos_resource_original_v1"
                    quote["resource_original"] = {
                        "message_id": original.stable_id,
                        "server_id": previous["server_id"],
                        "source_snapshot_id": previous["snapshot_id"],
                    }
        quote["resource"] = present_resource(resource, None)
    _project_nested_resources(
        items, {}, {}, {}, authenticate_parent=_macos_recovery_receipt, inline_only=True,
        inline_basis=MACOS_NESTED_INLINE_APP_BASIS, image_reference_basis=MACOS_NESTED_IMAGE_BASIS,
    )


def _resolve_macos_recovery_quoted_contacts(items, repository, display_names, *, originals=()):
    """Reuse canonical native sender bindings inside authenticated Mac conversations."""
    if len(items) > 1_000 or len(originals) > 1_000:
        return
    requests, quotes, expected_contacts = [], {}, {}
    literal_requests, remarks = {}, {}
    scoped_profiles = {}
    by_server = _macos_quote_originals(items, originals)
    for item in items:
        receipt = _macos_recovery_receipt(item)
        candidate = _native_quote(item.messaging)
        if receipt is None or candidate is None:
            continue
        quote, reference = candidate
        sender = _quoted_author(reference, receipt["peer_id"])
        context = item.messaging
        kind = "direct"
        literal_sender = ""
        if context.get("kind") == "group":
            if _MACOS_ROOM.fullmatch(receipt["peer_id"]) is None:
                continue
            kind = "group"
            literal_sender = _literal_group_quoted_author(
                reference, receipt["peer_id"], context.get("sender_id")
            )
            if (
                not sender
                and receipt["peer_id"].endswith("@im.chatroom")
                and reference.get("source_sender_id") == receipt["peer_id"]
            ):
                sender = _quoted_author(
                    {
                        **reference,
                        "source_sender_id": reference.get("source_chat_id", ""),
                        "source_chat_id": receipt["peer_id"],
                    },
                    receipt["peer_id"],
                )
        inverted_direct_text = (
            context.get("kind") == "direct"
            and item.role == "received"
            and context.get("sender_id") == receipt["peer_id"]
            and sender == receipt["account_id"]
            and reference.get("source_chat_id") == receipt["peer_id"]
            and reference.get("original_message_type") == 1
        )
        quoted_text = quote.get("text") if inverted_direct_text else None
        if inverted_direct_text and not isinstance(quoted_text, str):
            continue
        original = _macos_exact_quote_original(
            item, reference,
            by_server.get((item.conversation_id, reference.get("source_ids", {}).get("svrid")), ()),
            require_reference_time=True, inverted_text=quoted_text,
        )
        if original is not None:
            sender = original.messaging["sender_id"]
        elif inverted_direct_text:
            continue
        elif not sender:
            sender = literal_sender
        if not sender or kind == "direct" and sender not in {
            receipt["account_id"], receipt["peer_id"]
        }:
            continue
        identifier = item.stable_id + ":macos-quote"
        request = {
            "id": identifier,
            "conversation_id": item.conversation_id,
            "source_id": context["partition_id"],
            "source_snapshot_id": receipt["snapshot_id"],
            "account_id": receipt["account_id"],
            "peer_id": receipt["peer_id"],
            "sender_id": sender,
            "sender_label": reference.get("source_sender_label", ""),
            "conversation_kind": kind,
            "is_system": False,
        }
        if literal_sender and sender == literal_sender:
            owner = receipt["account_id"]
            partition = "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
            if context.get("account_key") != f"account:{owner}" or request["source_id"] != partition:
                continue
            literal_requests[identifier] = request
        requests.append(request)
        quotes[identifier] = quote, context, sender
        if original is not None:
            expected_contacts[identifier] = canonical_contact_id(
                sender, authority="native_message_sender"
            )
    for offset in range(0, len(requests), 400):
        for identifier, contact in repository.resolve_messages(
            requests[offset : offset + 400]
        ).items():
            if contact.get("identity_status") != "verified":
                continue
            quote, context, sender = quotes[identifier]
            if identifier in expected_contacts and contact.get("id") != expected_contacts[identifier]:
                continue
            literal = literal_requests.get(identifier)
            if literal is not None and not _verified_literal_quote_contact(contact, literal):
                continue
            name = display_names.contact_name(contact)
            profile_name = ""
            if not name and _is_exact_direct_peer(display_names, context, contact, sender):
                profile_name = _scoped_native_profile_name(
                    repository, display_names, contact, sender, context, scoped_profiles,
                    allow_remark=True,
                )
            remark = ""
            if literal is not None and not name:
                key = contact["id"], literal["source_id"], literal["account_id"], literal["peer_id"]
                if key not in remarks:
                    remarks[key] = _literal_quote_remark(repository, contact["id"], literal)
                remark = remarks[key]
            viewer = (
                name or remark or profile_name
                or contact.get("preferred_name") or contact.get("display_name")
            )
            if not isinstance(viewer, str) or not viewer:
                continue
            quote["viewer_display_name"] = viewer
            if name:
                name_source = "local_user_preference"
            elif remark:
                name_source = "same_account_contact_remark"
            elif profile_name:
                name_source = "verified_native_contact_profile"
            else:
                name_source = "canonical_contact"
            quote["contact"] = {
                **contact,
                "viewer_display_name": viewer,
                "viewer_display_name_source": name_source,
            }


class _SystemNoticeAnchor(HTMLParser):
    """Inspect an internal-link wrapper without rendering its markup or URL."""

    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.hrefs.extend(value for key, value in attrs if key == "href")

    def handle_startendtag(self, tag, attrs):
        self.hrefs.append(None)


def _plain_system_notice_link(match):
    parser = _SystemNoticeAnchor()
    parser.feed(match.group())
    parser.close()
    if parser.hrefs == ["weixin://findfriend/verifycontact"]:
        return unescape(match["label"])
    return match.group()


def _system_notice_display_text(text, *, peer_id=""):
    """Project known system decorations and internal-link wrappers as plain text."""
    prefix = "System Message:"
    if text.startswith(prefix):
        notice = text[len(prefix) :].lstrip(" \t")
        if notice.strip():
            text = notice

    projected = project_system_notice_text(text, peer_id=peer_id)
    if projected is not None:
        text = projected

    def without_icons(match):
        # Remove one redundant separator, but never join words or normalize whitespace.
        return "" if text.startswith(" ", match.end()) else match.group("space")

    text = _SYSTEM_STATUS_ICONS.sub(without_icons, text)
    return _SYSTEM_NOTICE_ANCHOR.sub(_plain_system_notice_link, text)


def _quoted_envelope_fields(envelope):
    """Read exporter-rendered labels without promoting them to contact identities."""
    if not envelope.startswith("「") or not envelope.endswith("」"):
        return None
    depth = 0
    for position, character in enumerate(envelope):
        if character == "「":
            depth += 1
        elif character == "」":
            depth -= 1
            if depth < 0 or (depth == 0 and position != len(envelope) - 1):
                return None
    if depth:
        return None
    speaker, colon, quoted_text = envelope[1:-1].partition("：")
    if (
        not colon
        or not speaker
        or speaker != speaker.strip()
        or any(character in speaker for character in "\r\n:「」")
        or not quoted_text.strip()
    ):
        return None
    return {"speaker": speaker, "text": quoted_text}


def _rendered_html_quote_fields(envelope):
    """Preserve explicit rendered quotes when a display label cannot be separated."""
    return _quoted_envelope_fields(envelope) or {
        "speaker": "Quoted message",
        "text": envelope,
    }


def _legacy_text_quoted_reply(text):
    """Recognize the complete legacy quote envelope without inferring identities."""
    offset = 0
    for line in text.splitlines(keepends=True):
        separator = line.rstrip("\r\n")
        if _LEGACY_QUOTE_SEPARATOR.fullmatch(separator) is None:
            offset += len(line)
            continue
        quote_end = offset
        if text[:quote_end].endswith("\r\n"):
            quote_end -= 2
        elif text[:quote_end].endswith(("\n", "\r")):
            quote_end -= 1
        envelope = text[:quote_end]
        fields = _quoted_envelope_fields(envelope)
        if fields is None:
            return None
        reply_start = offset + len(line)
        reply = text[reply_start:]
        if not reply.strip():
            return None
        return {
            **fields,
            "source_start": 0,
            "source_end": quote_end,
            "reply_source_start": reply_start,
            "reply_source_end": len(text),
        }
    return None


def _pdf_message_presentation(text, quality_flags):
    """Present legacy PDF quotes and notices without rewriting source records."""
    notices = []
    body_end = len(text)
    if "pdf_text_layer" in quality_flags:
        prefix = "System Message:"
        for line in reversed(text.splitlines(keepends=True)):
            content = line.rstrip("\r\n")
            if not content.startswith(prefix):
                break
            notice = content[len(prefix) :].lstrip(" \t")
            if not notice.strip():
                break
            start = body_end - len(line)
            notices.append(
                {
                    "text": _system_notice_display_text(content),
                    "source_start": start,
                    "source_end": body_end,
                }
            )
            body_end = start
    body = text[:body_end]
    if notices:
        # Remove only the separator before the suffix, preserving body whitespace.
        if body.endswith("\r\n"):
            body = body[:-2]
        elif body.endswith(("\n", "\r")):
            body = body[:-1]
    result = {"display_text": body, "system_notices": tuple(reversed(notices))}
    if "pdf_text_layer" in quality_flags:
        quote = _legacy_text_quoted_reply(body)
        if quote is not None:
            result["quoted_reply"] = quote
            result["display_text"] = body[quote["reply_source_start"] :]
    return result


def _legacy_html_quoted_reply_presentation(text, provenance):
    """Present the complete legacy text convention without claiming native quote metadata."""
    if (
        not isinstance(text, str)
        or not isinstance(provenance, dict)
        or "message_type" in provenance
        or provenance.get("text_extraction_kind") != "plain_text"
        or provenance.get("export_msgid_namespace") != "MesLocalID"
        or provenance.get("forwarded_components", []) != []
        or provenance.get("quoted_components", []) != []
    ):
        return {}
    locator = provenance.get("locator")
    native_fields = {
        "message_type",
        "appmsg_subtype",
        "quoted_reference",
        "text_components",
        "forwarded_references",
    }
    if (
        not isinstance(locator, dict)
        or locator.get("export_msgtype") != "1"
        or locator.get("export_msgid_namespace") != "MesLocalID"
        or native_fields.intersection(provenance)
        or native_fields.intersection(locator)
        or provenance.get("primary_text_sha256")
        != hashlib.sha256(text.encode("utf-8")).hexdigest()
    ):
        return {}
    quote = _legacy_text_quoted_reply(text)
    if quote is None:
        return {}
    return {
        "display_text": text[quote["reply_source_start"] :],
        "quoted_reply": quote,
    }


def _html_quoted_reply_presentation(text, provenance, *, forwarded_record=None):
    """Present explicit rendered HTML quotes only when their reply hash agrees."""
    if (
        not isinstance(provenance, dict)
        or "message_type" in provenance
        or provenance.get("text_extraction_kind") != "quoted_reply"
        or provenance.get("export_msgid_namespace") != "MesLocalID"
        or (
            provenance.get("forwarded_components", []) != []
            and forwarded_record is None
        )
    ):
        return {}
    locator = provenance.get("locator")
    components = provenance.get("quoted_components")
    if (
        not isinstance(locator, dict)
        or locator.get("export_msgtype") != "49"
        or locator.get("export_msgid_namespace") != "MesLocalID"
        or not isinstance(components, list)
        or len(components) != 1
        or not isinstance(components[0], dict)
        or components[0].get("kind") != "rendered_quote"
        or not isinstance(components[0].get("text"), str)
    ):
        return {}
    if forwarded_record is not None:
        if (
            not isinstance(forwarded_record, dict)
            or forwarded_record.get("authority") != "source_verified_html_export_tree"
            or not isinstance(forwarded_record.get("title"), str)
        ):
            return {}
        text = forwarded_record["title"]
    envelope = components[0]["text"]
    fields = _rendered_html_quote_fields(envelope)
    prefix = envelope + "\n\n"
    if not envelope.strip() or not text.startswith(prefix):
        return {}
    reply = text[len(prefix) :]
    if (
        not reply.strip()
        or provenance.get("primary_text_sha256")
        != hashlib.sha256(reply.encode("utf-8")).hexdigest()
    ):
        return {}
    return {
        "display_text": reply,
        "quoted_reply": {
            **fields,
            "source_start": 0,
            "source_end": len(envelope),
            "reply_source_start": len(prefix),
            "reply_source_end": len(text),
        },
    }


def _native_quoted_reply_presentation(provenance):
    """Project explicit native quote roles without changing message or contact evidence."""
    if (
        not isinstance(provenance, dict)
        or type(provenance.get("message_type")) is not int
        or provenance.get("message_type") != 49
        or provenance.get("text_extraction_kind") != "quoted_reply"
    ):
        return {}
    locator = provenance.get("locator", {})
    if not isinstance(locator, dict):
        return {}
    try:
        metadata = native_text_metadata(provenance, locator)
    except ValueError:
        # Existing malformed evidence stays literal rather than acquiring inferred roles.
        return {}
    if metadata.get("appmsg_subtype") not in {None, 57}:
        return {}
    components = metadata.get("text_components", [])
    replies = [item for item in components if item["kind"] == "reply_text"]
    quotes = [
        item
        for item in components
        if item["kind"] in {"quoted_text", "quoted_forwarded_text"}
    ]
    if len(replies) > 1 or len(quotes) > 1:
        return {}
    reply_text = replies[0]["text"] if replies else ""
    if not reply_text.strip() and (len(quotes) != 1 or not quotes[0]["text"].strip()):
        return {}
    reference = metadata.get("quoted_reference")
    quoted = quotes[0] if quotes else None
    if reference is None and quoted is not None:
        reference = {
            key: value
            for key, value in quoted.items()
            if key
            not in {
                "kind",
                "text",
                "text_components",
                "flags",
                "omitted_forwarded_items",
            }
        }
    if reference is None:
        return {}
    forwarded = (
        quoted is not None and quoted["kind"] == "quoted_forwarded_text"
    ) or reference.get("relationship") == "forwarded_conversation"
    generic_speaker = "Quoted forwarded conversation" if forwarded else "Quoted message"
    speaker = reference.get("source_sender_label") or generic_speaker
    if reference.get("authority") == "user_confirmation":
        speaker += " (user-confirmed)"
    quoted_text = (
        quoted["text"]
        if quoted is not None
        else "Original quoted content is unavailable."
    )
    if quoted is not None and quoted["kind"] == "quoted_forwarded_text":
        originals = quoted.get("text_components", [])
        if originals:
            quoted_text = "\n\n".join(
                (
                    item.get("source_sender_label")
                    or item.get("source_sender_id")
                    or "Unknown original speaker"
                )
                + ":\n"
                + item["text"]
                for item in originals
                if item["text"].strip()
            )
    return {
        "display_text": reply_text,
        "quoted_reply": {
            "speaker": speaker,
            "text": quoted_text,
            "reference": reference,
            "text_components": components,
        },
    }


def _present_html_forwarded_quotes(record):
    """Keep explicit quoted roles inside an already source-verified HTML tree."""
    if not record or record.get("authority") != "source_verified_html_export_tree":
        return
    for child in record["items"]:
        context = child.messaging
        component = context["provenance"].get("embedded_html_forwarded_component", {})
        quotes = component.get("quoted_components", [])
        if (
            component.get("text_kind") == "quoted_reply"
            and isinstance(quotes, list)
            and len(quotes) == 1
            and isinstance(quotes[0], dict)
            and quotes[0].get("kind") == "rendered_quote"
            and isinstance(quotes[0].get("text"), str)
            and isinstance(component.get("text"), str)
        ):
            fields = _rendered_html_quote_fields(quotes[0]["text"])
            if quotes[0]["text"].strip():
                context["quoted_reply"] = fields
                nested = context.get("forwarded_record")
                if nested:
                    nested["title"] = component["text"] or "Forwarded conversation"
                    nested["source_title"] = component["text"]
                else:
                    context["display_text"] = component["text"]
        _present_html_forwarded_quotes(context.get("forwarded_record"))


def _present_record_fields(items):
    """Share compact locators across ordinary, forwarded, and quoted chat cards."""
    pending = list(items)
    seen = set()
    while pending:
        item = pending.pop()
        context = item.messaging
        if id(context) in seen:
            continue
        seen.add(id(context))
        context["record_fields"] = compact_record_fields(context.get("provenance"))
        quote = context.get("quoted_reply")
        for record in (
            context.get("forwarded_record"),
            quote.get("forwarded_record") if isinstance(quote, dict) else None,
        ):
            if isinstance(record, dict):
                pending.extend(record.get("items", ()))


def _present_payment_records(items):
    """Share typed payment presentation across ordinary, forwarded, and quoted records."""
    def present(evidence, text):
        payment = payment_presentation(evidence, text=text)
        if payment is None:
            return None
        return localize_payment_presentation(payment, evidence, text)

    pending = list(items)
    seen = set()
    while pending:
        item = pending.pop()
        context = item.messaging
        if id(context) in seen:
            continue
        seen.add(id(context))
        provenance = context.get("provenance", {})
        component = provenance.get("embedded_forwarded_component")
        evidence = component if isinstance(component, dict) else provenance
        payment = present(
            evidence, text=context.get("display_text", item.content_text)
        )
        if payment is not None:
            context["payment"] = payment
        quote = context.get("quoted_reply")
        if isinstance(quote, dict):
            candidates = [
                part
                for part in quote.get("text_components", ())
                if isinstance(part, dict)
                and part.get("kind") == "quoted_text"
                and "payment_card_fields" in part
            ]
            if len(candidates) == 1:
                quoted_payment = present(
                    candidates[0], text=quote.get("text", "")
                )
                if quoted_payment is not None:
                    quote["payment"] = quoted_payment
        for record in (
            context.get("forwarded_record"),
            quote.get("forwarded_record") if isinstance(quote, dict) else None,
        ):
            if isinstance(record, dict):
                pending.extend(record.get("items", ()))


def _group_roster_names(origin, display_names):
    roster = (
        origin.get("group_roster", {}).get("current")
        if origin and display_names.account_owner(origin) else None
    )
    return {
        (roster["account_id"], roster["peer_id"], member["username"]): member["display_name"].strip()
        for member in roster["members"]
    } if roster else {}


def _probable_video_labels(root, items, origin, display_names, roster_names):
    """Return optional display labels indexed by the position on this exact page."""
    if not origin or origin.get("kind") != "group":
        return {}
    owner = display_names.account_owner(origin)
    if not owner:
        return {}
    from .wechat_mac_refresh_projection import is_native_server_id
    from .wechat_video_sender_cache import video_sender_candidates

    peer = origin["peer_id"]
    pending = {}
    for index, item in enumerate(items):
        ctx = item.messaging or {}
        proof = ctx.get("provenance") or {}
        server = proof.get("server_id")
        event = (str(server) if type(server) is int else server, proof.get("unix_timestamp"))
        if (
            ctx.get("direction") == "received" and not ctx.get("sender_id")
            and ctx.get("account_id") == owner and ctx.get("peer_id") == peer
            and ctx.get("partition_id") == origin["partition_id"]
            and not ctx.get("is_system_notice") and not ctx.get("exchange_presentation_authority")
            and ctx.get("sender_identifier_namespace") == "native_user_name"
            and item.author_label in ("", "Unknown sender")
            and ctx.get("viewer_display_name") in (None, "", "Unknown sender")
            and (ctx.get("contact") or {}).get("identity_status") != "verified"
            and proof.get("message_type") == 43
            and is_native_server_id(event[0]) and type(event[1]) is int and event[1] > 0
        ):
            pending.setdefault(event, []).append(index)
    if not pending:
        return {}
    candidates = video_sender_candidates(wechat_archive_path(root), owner, peer, pending)
    contacts = WechatContactRepository(root)
    labels = {}

    def readable(value, sender):
        return (
            isinstance(value, str) and bool(value.strip()) and value != sender
            and value != "Unknown sender"
            and classify_wechat_identifier(value)["category"] not in {
                "wxid_username", "synthetic_placeholder", "opaque_hash", "room_username",
            }
        )

    for sender in set(candidates.values()):
        if classify_wechat_identifier(sender)["category"] not in {"wxid_username", "legacy_username_candidate"}:
            continue
        label = roster_names.get((owner, peer, sender))
        if readable(label, sender):
            labels[sender] = label
            continue
        try:
            observed = contacts.query_observations(
                canonical_contact_id(sender, authority="native_message_sender"), page_size=256,
                source_id=origin["partition_id"], owner_account_id=owner, room_id=peer,
            )
        except (OSError, sqlite3.DatabaseError):
            continue
        if len(observed["items"]) != observed["total_count"]:
            continue
        for kind in ("room_display_name", "source_sender_label", "nickname"):
            names = {
                row["value"] for row in observed["items"]
                if row["kind"] == kind and readable(row["value"], sender)
            }
            if names:
                if len(names) == 1:
                    labels[sender] = names.pop()
                break
    return {
        index: {"label": labels[sender]}
        for event, sender in candidates.items() if sender in labels
        for index in pending[event]
    }


def _project_probable_video_senders(root, items, origin, display_names, roster_names):
    for index, hint in _probable_video_labels(root, items, origin, display_names, roster_names).items():
        items[index].messaging["probable_video_sender"] = hint


def refresh_video_sender_hints(root, page, *, available=True):
    """Refresh optional labels on a verified page, copying only rows whose label changes."""
    hints = {}
    if available and page.items:
        origin = page.current_session.messaging
        try:
            names = WechatDisplayNames(root)
            hints = _probable_video_labels(root, page.items, origin, names, _group_roster_names(origin, names))
        except (OSError, ValueError, sqlite3.Error):
            pass
    changed = {}
    for index, item in enumerate(page.items):
        metadata = item.messaging or {}
        hint = hints.get(index)
        if hint != metadata.get("probable_video_sender"):
            metadata = dict(metadata)
            if hint is None:
                metadata.pop("probable_video_sender")
            else:
                metadata["probable_video_sender"] = hint
            changed[index] = replace(item, messaging=metadata)
    if not changed:
        return page
    return replace(page, items=tuple(changed.get(i, item) for i, item in enumerate(page.items)))


def _mark_sender_runs(items, *, filtered=False):
    """Show a native sender once at the start of each adjacent, page-local run."""

    def identity(item):
        context = item.messaging
        sender = context.get("sender_id")
        if (
            context.get("is_system_notice")
            or not context.get("display_text", item.content_text)
            or context.get("sender_identifier_namespace") != "native_user_name"
            or not isinstance(sender, str)
            or not sender.strip()
            or sender != sender.strip()
            or not context.get("account_id")
            or context.get("direction") not in {"sent", "received"}
        ):
            return None
        provenance = context.get("provenance")
        if not isinstance(provenance, dict):
            return None
        timestamp = provenance.get("unix_timestamp")
        if type(timestamp) is not int or timestamp <= 0 or not item.last_seen_at:
            return None
        try:
            displayed_time = datetime.fromisoformat(item.last_seen_at)
        except (TypeError, ValueError):
            return None
        if displayed_time.tzinfo is None:
            return None
        return (
            context["account_id"],
            item.conversation_id,
            sender,
            context["direction"],
        ), timestamp

    for item in items:
        item.messaging["show_sender_name"] = True
    if filtered:
        return
    for current, following in zip(items, items[1:]):
        left, right = identity(current), identity(following)
        if (
            left is not None
            and right is not None
            and not current.messaging.get("system_notices")
            and left[0] == right[0]
            and right[1] >= left[1]
        ):
            following.messaging["show_sender_name"] = False


def _resolve_native_forwarded_contacts(
    items, repository, display_names, account_rows, source_snapshots,
    *, author_resolutions=None,
):
    """Resolve literal or copy-proven child authors inside verified native sources."""
    partitions = {row["partition_id"]: row for row in account_rows}
    requests, children = [], {}

    def visit(record, path=()):
        if (
            not isinstance(record, dict)
            or record.get("authority") != "native_forwarded_envelope"
        ):
            return
        for number, child in enumerate(record["items"], 1):
            position = (*path, number)
            yield child, position
            yield from visit(child.messaging.get("forwarded_record"), position)
            quote = child.messaging.get("quoted_reply")
            if isinstance(quote, dict):
                yield from visit(quote.get("forwarded_record"), (*position, "quote"))

    for parent in items:
        context = parent.messaging
        owner = display_names.account_owner(context)
        partition = partitions.get(context.get("partition_id"))
        if (
            not owner
            or partition is None
            or display_names.account_owner(partition) != owner
            or partition["key"] != context.get("account_key")
        ):
            continue
        snapshot_key = context["provenance"].get("source_snapshot")
        snapshot = (
            source_snapshots.get(snapshot_key) if type(snapshot_key) is int else None
        )
        if snapshot is None or snapshot["source_id"] != context["partition_id"]:
            continue
        source = snapshot["metadata"]
        if (
            source.get("source_id") != context["partition_id"]
            or source.get("source_account_id") != owner
            or source.get("account_hash_verified") is not True
            or source.get("account_hash") != hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
        ):
            continue
        resolutions = (author_resolutions or {}).get(parent.stable_id, {})
        records = [(context.get("forwarded_record"), ())]
        quote = context.get("quoted_reply")
        if isinstance(quote, dict):
            records.append((quote.get("forwarded_record"), ("quote",)))
        for record, initial in records:
            for child, position in visit(record, initial):
                metadata = child.messaging
                component = metadata["provenance"].get(
                    "embedded_forwarded_component", {}
                )
                recovery = _recovered_forwarded_author(component, position, resolutions)
                sender = component.get("source_sender_id") or (
                    recovery["sender_id"] if recovery else ""
                )
                if (
                    not isinstance(sender, str)
                    or not sender
                    or sender != sender.strip()
                ):
                    continue
                peer = component.get("source_chat_id", "")
                peer = peer if isinstance(peer, str) and peer == peer.strip() else ""
                requests.append(
                    {
                        "id": child.stable_id,
                        # This locates the receiving source, not the original chat.
                        "conversation_id": parent.conversation_id,
                        "source_id": context["partition_id"],
                        "source_snapshot_id": snapshot["snapshot_id"],
                        "account_id": owner,
                        "sender_id": sender,
                        "sender_label": child.author_label,
                        "peer_id": peer,
                        "conversation_kind": "group"
                        if peer.endswith("@chatroom")
                        else "unclassified",
                        "timestamp_value": child.last_seen_at,
                        "is_system": False,
                    }
                )
                children[child.stable_id] = child
                metadata.update(
                    source_file=context.get("source_file", ""),
                    source_label=context.get("source_label", ""),
                    source_snapshot_id=snapshot["snapshot_id"],
                    partition_id=context["partition_id"],
                    peer_id=peer,
                    sender_identifier_namespace="native_user_name",
                )
                if recovery:
                    metadata.update(
                        sender_id=sender,
                        direction="sent" if sender == owner else "received",
                        identity_basis=recovery["identity_basis"],
                    )
                    metadata["provenance"] = {
                        **metadata["provenance"],
                        "identity_basis": recovery["identity_basis"],
                        "native_forwarded_author_recovery": recovery["evidence"],
                    }
    for offset in range(0, len(requests), 400):
        resolved = repository.resolve_messages(requests[offset : offset + 400])
        for identifier, contact in resolved.items():
            if contact.get("identity_status") != "verified":
                continue
            metadata = children[identifier].messaging
            name = display_names.contact_name(contact)
            metadata["viewer_display_name"] = name or contact["display_name"]
            metadata["contact"] = {
                **contact,
                "viewer_display_name": metadata["viewer_display_name"],
                "viewer_display_name_source": "local_user_preference"
                if name
                else "canonical_contact",
            }
            if metadata.get("identity_basis") == "verified_complete_native_transcript_copy":
                metadata["contact"]["resolution_reason"] = metadata["identity_basis"]


def _primary_conversation_page(root, result, *, filtered):
    """Render original rows with locally configured names for verified accounts."""
    from .chat_history_browser import ChatHistoryMessage, ChatHistoryPage, ChatHistorySession

    current = result["current"]
    session = current["id"]
    title = current["title"]
    origin = {key: current[key] for key in (
        "account_key", "account_id", "account_label", "identity_status", "partition_id",
        "source_label", "source_file", "kind", "peer_id",
    )}
    account = {
        "key": origin["account_key"], "name": origin["account_label"],
        "identity_status": origin["identity_status"], "account_id": origin["account_id"],
        "partition_id": origin["partition_id"],
    }
    display_names = WechatDisplayNames(root)
    projected, options = display_names.project_accounts((account,))
    origin["viewer_account_label"] = projected[0]["viewer_name"]
    items = []
    for row in result["messages"]:
        try:
            proof = json.loads(row["provenance"])
        except (ValueError, TypeError, RecursionError):
            proof = {}
        if not isinstance(proof, dict):
            proof = {}
        try:
            flags = json.loads(row["quality_flags"])
        except (ValueError, TypeError, RecursionError):
            flags = []
        direction = row["direction"] if row["direction"] in {"sent", "received"} else "unknown"
        items.append(ChatHistoryMessage(
            stable_id=row["id"], source="wechat", conversation_id=session, conversation_url="",
            conversation_title=title, message_key=row["id"], message_index=row["ordinal"],
            role=direction, author_label=row["sender_label"], content_text=row["text"],
            content_html="", source_links=(), model_label="", first_seen_at=row["timestamp_value"],
            last_seen_at=row["timestamp_value"], messaging={
                **origin,
                "direction": direction,
                "sender_id": row["sender_id"] or "",
                "sender_identifier_namespace": "native_user_name",
                "timestamp_label": row["timestamp_label"],
                "time_basis": row["time_basis"],
                "provenance": proof,
                "quality_flags": tuple(flag for flag in flags if isinstance(flag, str))
                if isinstance(flags, list) else (),
                "is_system_notice": proof.get("text_extraction_kind") == "system_text",
            },
        ))
    _project_probable_video_senders(root, items, origin, display_names, {})
    _mark_sender_runs(items, filtered=filtered)
    return ChatHistoryPage(
        items=tuple(items), total_count=result["count"], conversation_count=1,
        current_page=result["page"], total_pages=result["pages"], page_size=result["page_size"],
        session_view=True, session_id=session,
        current_session=ChatHistorySession(
            stable_id=session, source="wechat", conversation_id=session, conversation_url="",
            conversation_title=title, message_count=current["message_count"],
            first_seen_at=current["first_time"], last_seen_at=current["last_time"], latest_message="",
            latest_role="", latest_author_label="", model_label="", source_links=(),
            messaging={**origin, "archive_copies": current.get("archive_copies", [])},
        ),
        messaging={
            "accounts": projected, "account_options": options, "selected_account": account["key"],
            "chat_kind": origin["kind"], "requested_session": session,
            "message_count": current["message_count"], "resource_index_status": "absent",
            "primary_archive_only": True,
        },
    )


def _membership_timeline(notices, observations, account_id):
    """Combine exact notices and local observations without losing source links."""
    checks = observations.get("join_checks", {})
    notices_by_subject = {}
    next_event = {}
    timeline = []

    def timestamp(event):
        return datetime.fromisoformat(event["timestamp_value"])

    for event in sorted(notices, key=timestamp, reverse=True):
        kind = "newly_listed" if event["kind"] == "joined" else "no_longer_listed"
        subjects = event["subject_ids"]
        for username in subjects:
            notices_by_subject.setdefault((username, kind), []).append(timestamp(event))
        if event["kind"] == "reported_left":
            # A report separates invitations but cannot establish a native departure.
            subjects = (event["subjects"][0]["username"],)
        check = checks.get(event["message_id"])
        if check:
            username, = subjects
            later = next_event.get(username)
            if (
                later and event.get("invitation_digest")
                and later.get("invitation_digest") == event["invitation_digest"]
                and later["text"] == event["text"]
                and checks.get(later["message_id"]) == check
            ):
                later.setdefault("earlier_invitations", []).append(event)
                continue
            if not check["listed"] and (
                not later or timestamp(later) > datetime.fromisoformat(check["observed_at"])
            ):
                timeline.append({
                    "timestamp_value": check["observed_at"],
                    "snapshot_change": {
                        "kind": "absent_after_join", "username": username,
                        "display_name": event["subject_label"], "account_id": account_id,
                        "interval_start": event["timestamp_value"],
                        "interval_start_label": event["timestamp_label"],
                        "interval_end": check["observed_at"], "interval_end_label": check["observed_label"],
                        "join_message_id": event["message_id"], "current_snapshot_id": check["snapshot_id"],
                    },
                })
        row = dict(event)
        timeline.append(row)
        for username in subjects:
            next_event[username] = row

    for change in observations["events"]:
        start = datetime.fromisoformat(change["interval_start"])
        end = datetime.fromisoformat(change["interval_end"])
        recorded = notices_by_subject.get((change["username"], change["kind"]), ())
        matches = sum(start < stamp <= end for stamp in recorded)
        if change["account_id"] == account_id and (
            matches == 1 or (matches > 1 and change["kind"] == "newly_listed")
        ):
            continue
        timeline.append({"timestamp_value": change["interval_end"], "snapshot_change": change})
    return tuple(sorted(timeline, key=timestamp, reverse=True))


def _project_group_membership(local_store_root, row, messaging):
    from .wechat_group_membership import _verified_account
    from .wechat_group_rosters import WechatGroupRosterRepository

    membership = row["group_membership_history"]
    repository = WechatGroupRosterRepository(local_store_root)
    roster = repository.project(
        row.get("account_id") or "", row["peer_id"],
        member_ids={
            username for event in membership["events"]
            for username in event["subject_ids"]
        },
    ) if row.get("account_id") else {
        "status": "absent", "current": None, "previous": None,
        "snapshot_count": 0, "changes": (), "source_note": "",
    }
    messaging["group_roster"] = roster
    account_id = _verified_account(row)
    observations = repository.history(
        row["peer_id"], membership_notices=membership["events"], notice_account_id=account_id,
    )
    messaging["group_membership_history"] = {
        **membership,
        "timeline": _membership_timeline(membership["events"], observations, account_id),
        "snapshot_history_status": observations["status"],
        "snapshot_change_count": observations["total"],
        "snapshot_displayed_count": len(observations["events"]),
    }


def refresh_group_roster(root, page):
    """Project fresh membership evidence only when all sender labels remain valid."""
    from .wechat_group_membership import _verified_account

    current = page.current_session
    previous = current.messaging or {}
    if not _verified_account(previous) or "group_membership_history" not in previous:
        return None

    def members(origin):
        roster = origin.get("group_roster", {})
        if roster.get("status") != "ready" or not roster.get("current"):
            return None
        return {m["username"]: m["display_name"] for m in roster["current"]["members"]}

    names = members(previous)
    if names is None:
        return None
    updated = dict(previous)
    _project_group_membership(root, previous, updated)
    if names != members(updated) or updated["group_membership_history"]["snapshot_history_status"] != "ready":
        return None
    return replace(page, current_session=replace(current, messaging=updated))


def query_wechat_history(
    local_store_root,
    *,
    account="",
    chat_kind="all",
    query="",
    sort="newest",
    page=1,
    page_size=100,
    session="",
    persist_event_cache=True,
    previous_snapshot=False,
    include_membership_history=True,
    strict_timeline=False,
    primary_archive_only=False,
    live_read_pin=None,
    recalled_only=False,
):
    """Reuse page and session contracts while retaining human-message semantics."""
    from .chat_history_browser import (
        ChatHistoryMessage,
        ChatHistoryPage,
        ChatHistorySession,
    )

    try:
        safe_page = max(1, int(page))
        safe_size = min(1_000_000, max(1, int(page_size)))
    except (TypeError, ValueError):
        safe_page, safe_size = 1, 100
    repository = WechatArchiveRepository(local_store_root)
    if primary_archive_only:
        if recalled_only:
            # The primary-only fallback has no verified recall pairs.
            return None
        result = repository.query_primary_conversation(
            account=account, kind=chat_kind, query=query, page=safe_page,
            page_size=safe_size, session=session,
        )
        if result is None:
            return None
        return _primary_conversation_page(
            local_store_root, result, filtered=bool(str(query or "").strip()),
        )
    list_parameters = dict(
        account=account, kind=chat_kind, sort=sort, page=safe_page, page_size=safe_size,
    )
    if previous_snapshot:
        if session or str(query or "").strip():
            return None
        result = repository.query_previous_conversations(**list_parameters)
        if result is None:
            return None
    else:
        result = repository.query(
            **list_parameters,
            query=query,
            session=session,
            recalled_only=recalled_only,
            persist_event_cache=persist_event_cache,
            include_membership_history=include_membership_history,
            strict_timeline=strict_timeline,
            live_read_pin=live_read_pin,
        )

    display_names = WechatDisplayNames(local_store_root)
    text_observations = WechatTextObservations(local_store_root)
    mac_resources = WechatMacResourceResolver(local_store_root)
    account_rows = result["accounts"]
    projected_accounts, account_options = display_names.project_accounts(account_rows)

    def context(row):
        kind = row.get("kind", "unclassified")
        kind_label = {
            "direct": "Private chat",
            "group": "Group chat",
            "unclassified": "Unclassified chat",
        }.get(kind, "Unclassified chat")
        if (
            kind != "group"
            and classify_wechat_identifier(row.get("peer_id"))["kind"]
            == "official_account"
        ):
            kind_label = "Official account"
        return {
            "conversation_kind_label": kind_label,
            "viewer_account_label": display_names.account_label(
                row, verified_accounts=account_rows
            ),
            "mac_account_mapping": mac_resources.account_mapping(
                row.get("account_id") or ""
            ),
            **{
                key: row.get(key, "")
                for key in (
                    "account_key",
                    "account_id",
                    "account_label",
                    "identity_status",
                    "partition_id",
                    "source_label",
                    "source_file",
                    "kind",
                    "peer_id",
                )
            },
        }

    def conversation(row):
        messaging = context(row)
        if row.get("archive_copies"):
            messaging["archive_copies"] = row["archive_copies"]
        if group_name_history := row.get("group_name_history"):
            messaging["group_name_history"] = group_name_history
        if "group_membership_history" in row:
            _project_group_membership(local_store_root, row, messaging)
        if supplement := row.get("html_supplement"):
            messaging["html_supplement"] = supplement
        return ChatHistorySession(
            stable_id=row["id"],
            source="wechat",
            conversation_id=row["id"],
            conversation_url="",
            conversation_title=row["title"],
            message_count=row["message_count"],
            first_seen_at=row["first_time"],
            last_seen_at=row["last_time"],
            latest_message="" if previous_snapshot else row["latest_text"],
            latest_role="",
            latest_author_label="",
            model_label="",
            source_links=(),
            messaging=messaging,
        )

    current = conversation(result["current"]) if result["current"] else None
    if current and current.messaging.get("kind") == "group":
        from .wechat_sender_overlay import resolve_group_senders

        result = {**result, "messages": resolve_group_senders(local_store_root, result["messages"])}
    roster_names = _group_roster_names(current.messaging if current else None, display_names)
    source_snapshots = result.get("source_snapshots", {})
    context_evidence = WechatContextEvidence(local_store_root).project(
        result["messages"]
    )
    context_links = WechatContextLinks(local_store_root).project(result["messages"])
    forwarded_clocks = {}
    clock_projector = WechatForwardedClocks(local_store_root)
    author_projector = WechatForwardedAuthors(local_store_root)
    forwarded_authors = {}
    for offset in range(0, len(result["messages"]), 200):
        forwarded_clocks.update(
            clock_projector.project(result["messages"][offset : offset + 200])
        )
        forwarded_authors.update(
            author_projector.project(result["messages"][offset : offset + 200])
        )
    contact_requests = []
    items = []
    for row in result["messages"]:
        provenance = json.loads(row["provenance"])
        supplement = context_evidence.get(row["id"])
        effective_provenance = supplement["provenance"] if supplement else provenance
        metadata = {
            **context(result["current"]),
            "is_recalled": row.get("is_recalled") is True,
            "recalled_notice_ids": row.get("recalled_notice_ids", []),
            "direction": row["direction"],
            "sender_id": row["sender_id"] or "",
            "timestamp_label": row["timestamp_label"],
            "time_basis": row["time_basis"],
            "provenance": provenance,
            "quality_flags": tuple(json.loads(row["quality_flags"])),
            "is_system_notice": isinstance(provenance, dict)
            and provenance.get("text_extraction_kind") == "system_text",
        }
        metadata.update(
            _pdf_message_presentation(row["text"], metadata["quality_flags"])
        )
        metadata.update(_legacy_html_quoted_reply_presentation(row["text"], provenance))
        metadata.update(_html_quoted_reply_presentation(row["text"], provenance))
        metadata.update(_native_quoted_reply_presentation(effective_provenance))
        if supplement:
            metadata["context_evidence"] = {
                key: value for key, value in supplement.items() if key != "provenance"
            }
        locator = effective_provenance.get("locator", {})
        has_forwarded_references = "forwarded_references" in effective_provenance or (
            isinstance(locator, dict) and "forwarded_references" in locator
        )
        forwarded_record = (
            project_forwarded_references(
                local_store_root,
                parent_message_id=row["id"],
                provenance=effective_provenance,
            )
            if has_forwarded_references
            else project_native_forwarded(
                effective_provenance,
                parent_id=row["id"],
                account_id=metadata["account_id"],
            )
        )
        if forwarded_record is not None:
            if effective_provenance.get("text_extraction_kind") == "quoted_reply":
                if metadata.get("quoted_reply"):
                    metadata["quoted_reply"]["forwarded_record"] = forwarded_record
            else:
                metadata["forwarded_record"] = forwarded_record
                metadata["display_text"] = ""
        if metadata["is_system_notice"]:
            metadata["display_text"] = _system_notice_display_text(
                metadata["display_text"], peer_id=metadata["peer_id"]
            )
        if isinstance(provenance, dict) and "live_capture" in provenance:
            reference = live_resource_reference(row, provenance, metadata["account_id"], metadata["peer_id"])
        else:
            reference = resource_reference(provenance, metadata["account_id"], metadata["peer_id"])
        if row.get("retained_media"):
            from .wechat_resources import present_retained_media

            metadata["resource"] = present_retained_media(row["retained_media"])
        elif reference is not None:
            if fields := row.get("retained_app_card_fields"):
                reference = {**reference, **fields}
            metadata["resource"] = present_resource(reference, mac_resources)
            if (metadata["is_recalled"] and reference.get("kind") == "image"
                    and metadata["resource"]["status"] == "metadata_only"):
                metadata["resource"].update(status="reference_only", status_label="Image reference only")
        supplemental_text = text_observations.project(
            message_id=row["id"],
            account_id=metadata["account_id"],
            peer_id=metadata["peer_id"],
            text=row["text"],
            provenance=provenance,
        )
        if supplemental_text is not None:
            metadata.update(supplemental_text)
        elif (
            metadata["kind"] == "direct"
            and metadata["direction"] == "received"
            and metadata["peer_id"] == metadata["sender_id"] == "newsapp"
            and type(provenance.get("message_type")) is int
            and provenance["message_type"] == 1
            and provenance.get("text_extraction_kind") == "plain_text"
        ):
            if (news_text := project_news_digest_text(row["text"])) is not None:
                metadata["display_text"] = news_text
        source_snapshot = (
            provenance.get("source_snapshot") if isinstance(provenance, dict) else None
        )
        snapshot = (
            source_snapshots.get(source_snapshot)
            if type(source_snapshot) is int
            else None
        )
        if snapshot is not None and "routed_messages" in snapshot:
            routed = snapshot["routed_messages"].get(row["id"])
            if routed is None:
                snapshot = None
            else:
                metadata.update(routed)
        if snapshot is not None:
            source = snapshot["metadata"]
            for key in ("source_file", "source_label", "backup_id"):
                if isinstance(source.get(key), str) and source[key]:
                    metadata[key] = source[key]
            metadata["source_snapshot_id"] = snapshot["snapshot_id"]
        metadata.update(_macos_recovery_source_context(row))
        if row.get("source_label") == "iPad archive":
            metadata.update({key: row[key] for key in (
                "source_label", "source_file", "source_snapshot_id", "backup_id",
            )})
        if row.get("ipad_card_source_alias"):
            metadata["ipad_card_source_alias"] = row["ipad_card_source_alias"]
        if paired := row.get("ipad_mac_card_union"):
            metadata["ipad_mac_card_union"] = paired
            if source_card := paired.get("additional_resource"):
                metadata["ipad_complementary_resource"] = present_resource(
                    {**source_card, "availability": "metadata_only"}, mac_resources,
                )
        observations = (
            result.get("event_projection", {})
            .get("members_by_preferred", {})
            .get(row["id"], [])
        )
        if observations:
            metadata["source_observations"] = observations
        owner = metadata["account_id"]
        sender_partition = row.get("_direct_sender_partition", metadata["partition_id"])
        if sender_partition != metadata["partition_id"] and "live_capture" in provenance:
            metadata["source_label"] = metadata["source_file"] = "WeChat for Mac live capture"
        native_owner = (
            isinstance(owner, str)
            and bool(owner)
            and sender_partition
            == "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
        )
        metadata["sender_identifier_namespace"] = (
            "native_user_name" if native_owner else "unverified_export_field"
        )
        source_record_id = (
            provenance.get("record_id") if isinstance(provenance, dict) else None
        )
        source_locator = (
            provenance.get("locator") if isinstance(provenance, dict) else None
        )
        contact_requests.append(
            {
                "id": row["id"],
                "conversation_id": row["conversation_id"],
                "sender_id": metadata["sender_id"],
                "sender_label": row["sender_label"],
                "source_id": sender_partition,
                "source_snapshot_id": metadata.get("source_snapshot_id", ""),
                "account_id": metadata["account_id"],
                "peer_id": metadata["peer_id"],
                "conversation_kind": metadata["kind"],
                "text_sha256": hashlib.sha256(row["text"].encode()).hexdigest(),
                "timestamp_value": row["timestamp_value"],
                "source_record_id": source_record_id
                if isinstance(source_record_id, str)
                else "",
                "source_locator": source_locator
                if isinstance(source_locator, dict)
                else {},
                "is_system": metadata["is_system_notice"],
            }
        )
        items.append(
            ChatHistoryMessage(
                stable_id=row["id"],
                source="wechat",
                conversation_id=current.conversation_id,
                conversation_url="",
                conversation_title=current.conversation_title,
                message_key=row["id"],
                message_index=row["ordinal"],
                role=row["direction"],
                author_label=row["sender_label"],
                content_text=row["text"],
                content_html="",
                source_links=(),
                model_label="",
                first_seen_at=row["timestamp_value"],
                last_seen_at=row["timestamp_value"],
                messaging=metadata,
            )
        )
    contact_repository = WechatContactRepository(local_store_root)
    contacts = contact_repository.resolve_messages(contact_requests)
    requests_by_id = {request["id"]: request for request in contact_requests}
    observation_requests = [
        {
            **requests_by_id[item.stable_id],
            "id": observation["id"],
            "source_id": observation["source_id"],
            "source_snapshot_id": observation["source_snapshot_id"],
            "sender_id": observation["sender_id"],
            "sender_label": observation["sender_label"],
            "timestamp_value": observation["timestamp_value"],
            "source_record_id": observation["record_id"],
            "source_locator": {},
        }
        for item in items
        for observation in item.messaging.get("source_observations", [])
        if observation["id"] != item.stable_id and "timestamp_value" in observation
    ]
    observation_contacts = {}
    for offset in range(0, len(observation_requests), 400):
        observation_contacts.update(
            contact_repository.resolve_messages(
                observation_requests[offset : offset + 400]
            )
        )
    forwarded_requests = [
        {
            **requests_by_id[item.stable_id],
            "forwarded_components": item.messaging["provenance"][
                "forwarded_components"
            ],
        }
        for item in items
        if isinstance(item.messaging["provenance"].get("forwarded_components"), list)
        and item.messaging["provenance"]["forwarded_components"]
    ]
    forwarded = {}
    for offset in range(0, len(forwarded_requests), 400):
        forwarded.update(
            contact_repository.resolve_forwarded_components(
                forwarded_requests[offset : offset + 400]
            )
        )
    scoped_profiles = {}
    for item in items:
        contact = contacts[item.stable_id]
        if contact.get("identity_status") != "verified":
            for observation in item.messaging.get("source_observations", []):
                candidate = observation_contacts.get(observation["id"], {})
                if candidate.get("identity_status") == "verified" and candidate.get(
                    "id"
                ) == observation.get("contact_id"):
                    contact = {
                        **candidate,
                        "source_display_name": item.author_label,
                        "resolution_reason": "verified_conversation_event_sources",
                    }
                    break
        # Preserve the selected archive in Source details. A proven Mac row
        # can use its account's native contact scope for display names only.
        sender_context = item.messaging
        partition = requests_by_id[item.stable_id]["source_id"]
        if partition != sender_context["partition_id"]:
            sender_account = next(row for row in account_rows if row["partition_id"] == partition)
            sender_context = {
                **sender_context, "partition_id": partition, "identity_status": sender_account["identity_status"],
            }
        name = display_names.contact_name(contact)
        name_source = "local_user_preference"
        if not name:
            name = display_names.owner_message_name(
                contact, sender_context, verified_accounts=account_rows
            )
            name_source = "verified_native_account_alias"
        if (
            not name
            and item.messaging.get("source_observations")
            and contact.get("identity_status") == "verified"
        ):
            name = contact.get("preferred_name") or contact["display_name"]
            if name == item.messaging["sender_id"]:
                for observation in item.messaging["source_observations"]:
                    candidate = observation_contacts.get(observation["id"], {})
                    label = candidate.get("preferred_name", "")
                    if (
                        candidate.get("identity_status") == "verified"
                        and candidate.get("id") == contact["id"]
                        and label
                        and label != observation["sender_id"]
                    ):
                        name = label
                        break
            name_source = "verified_contact_observation"
        sender = item.messaging["sender_id"]
        unidentified = ("", sender, "Unknown sender")
        if (
            (not name or name_source == "verified_contact_observation" and name in unidentified)
            and item.messaging["sender_identifier_namespace"] == "native_user_name"
            and item.author_label in unidentified
            and not item.messaging["is_system_notice"]
        ):
            if (
                item.messaging["kind"] == "group"
                and contact.get("identity_status") == "verified"
                and any(flag in item.messaging["quality_flags"] for flag in (
                    "authenticated_text_sender_verified",
                    "authenticated_resource_details_verified",
                ))
            ):
                preferred = contact.get("preferred_name", "")
                if preferred not in unidentified:
                    name = preferred
                    name_source = "verified_contact_observation"
            if not name or name in unidentified:
                profile_name = (
                    verified_contact_profile_name(contact, sender)
                    if item.messaging.get("resource") else ""
                )
                direct_peer = item.role == "received" and _is_exact_direct_peer(
                    display_names, sender_context, contact, sender
                )
                if not profile_name and (item.messaging["kind"] == "group" or direct_peer):
                    profile_name = _scoped_native_profile_name(
                        contact_repository, display_names, contact, sender, sender_context, scoped_profiles,
                        allow_remark=direct_peer,
                    )
                if profile_name:
                    name = profile_name
                    name_source = "verified_native_contact_profile"
                elif (
                    (roster_name := roster_names.get((
                        item.messaging["account_id"], item.messaging["peer_id"], sender,
                    ), "")) not in unidentified
                    and contact.get("identity_status") == "verified"
                    and classify_wechat_identifier(sender)["kind"] in {"wechat_account", "wechat_identity"}
                    and contact["id"] == canonical_contact_id(sender, authority="native_message_sender")
                ):
                    name = roster_name
                    name_source = "verified_group_roster"
        if name:
            item.messaging["viewer_display_name"] = name
            contact = {
                **contact,
                "viewer_display_name": name,
                "viewer_display_name_source": name_source,
            }
        item.messaging["contact"] = contact
        if item.stable_id in forwarded:
            projection = forwarded[item.stable_id]
            item.messaging["forwarded_components"] = projection["components"]
            item.messaging["forwarded_contact_resolution_status"] = projection["status"]
            if not item.messaging.get("forwarded_record"):
                record = project_html_forwarded(
                    item.messaging["provenance"],
                    parent_id=item.stable_id,
                    account_id=item.messaging["account_id"],
                    text=item.content_text,
                    components=projection["components"],
                    source_proof_status=projection["status"],
                    display_names=display_names,
                )
                if record is not None:
                    _present_html_forwarded_quotes(record)
                    quote = _html_quoted_reply_presentation(
                        item.content_text,
                        item.messaging["provenance"],
                        forwarded_record=record,
                    )
                    if quote:
                        item.messaging.update(quote)
                        record["title"] = quote["display_text"]
                        record["source_title"] = quote["display_text"]
                    item.messaging["forwarded_record"] = record
                    item.messaging["display_text"] = ""
        completion = context_links.get(item.stable_id)
        if completion:
            record = completion["forwarded_record"]
            _present_html_forwarded_quotes(record)
            item.messaging["forwarded_record"] = record
            item.messaging["display_text"] = ""
            item.messaging["context_link_proof"] = completion["proof"]
            if completion.get("quoted_reply"):
                item.messaging["quoted_reply"] = completion["quoted_reply"]
    for item in items:
        apply_forwarded_clock_evidence(
            item.messaging.get("forwarded_record"),
            forwarded_clocks.get(item.stable_id, {}),
        )
    _resolve_native_forwarded_contacts(
        items, contact_repository, display_names, account_rows, source_snapshots,
        author_resolutions=forwarded_authors,
    )
    project_forwarded_original_authors(
        local_store_root, items, contact_repository, display_names,
        authenticate_mac=_macos_recovery_receipt,
    )
    project_native_quote_padding(items, display_names, account_rows, source_snapshots)
    resource_originals = []
    visible_ids = {item.stable_id for item in items}
    for row in result.get("quote_resource_originals", ()):
        if row["id"] in visible_ids:
            continue
        proof = json.loads(row["provenance"])
        resource_originals.append(
            ChatHistoryMessage(
                stable_id=row["id"],
                source="wechat",
                conversation_id=row["conversation_id"],
                conversation_url="",
                conversation_title=current.conversation_title,
                message_key=row["id"],
                message_index=row["ordinal"],
                role=row["direction"],
                author_label=row["sender_label"],
                content_text=row["text"],
                content_html="",
                source_links=(),
                model_label="",
                first_seen_at=row["timestamp_value"],
                last_seen_at=row["timestamp_value"],
                messaging={
                    **context(result["current"]),
                    "sender_id": row["sender_id"] or "",
                    "provenance": proof,
                    **_macos_recovery_source_context(row),
                },
            )
        )
    project_native_quoted_contacts(
        items, contact_repository, display_names, account_rows, source_snapshots,
        originals=resource_originals,
    )
    _resolve_macos_recovery_quoted_contacts(
        items, contact_repository, display_names, originals=resource_originals,
    )
    project_native_quoted_resources(
        items,
        display_names,
        account_rows,
        source_snapshots,
        originals=resource_originals,
    )
    _present_macos_recovery_quotes(items, originals=resource_originals)
    preview_references = WechatForwardedPreviews(local_store_root).project(
        result["messages"]
    )
    for item in items:
        for path, reference in preview_references.get(item.stable_id, {}).items():
            record = item.messaging.get("forwarded_record")
            child = None
            for number in path:
                children = record.get("items", ()) if isinstance(record, dict) else ()
                if number > len(children):
                    child = None
                    break
                child = children[number - 1]
                record = child.messaging.get("forwarded_record")
            if (
                child is None
                or child.messaging.get("forwarded_record")
                or child.messaging.get("quoted_reply")
                or child.messaging.get("resource")
                or child.content_text != reference["preview_text"]
            ):
                continue
            nested = dict(reference["record"])
            nested["presentation_label"] = (
                "Matched excerpt"
                if reference["status"] == "matched_excerpt"
                else "Preview only"
            )
            child.messaging["forwarded_record"] = nested
            child.messaging["display_text"] = ""
            child.messaging["forwarded_preview_proof"] = {
                **reference["proof"],
                "status": reference["status"],
                "preview_text": reference["preview_text"],
            }
    # Existing author/clock/preview paths refer to the original text-only ordinals.
    # Insert audited resources only after those source-bound projections finish.
    WechatHtmlForwardedResources(local_store_root).apply(items, result["messages"])
    _present_record_fields(items)
    _present_payment_records(items)
    from .wechat_exchange_presentation import apply_frozen_presentation

    for item in items:
        apply_frozen_presentation(item)
    if current:
        _project_probable_video_senders(
            local_store_root, items, current.messaging, display_names, roster_names,
        )
    _mark_sender_runs(items, filtered=recalled_only or bool(str(query or "").strip()))
    return ChatHistoryPage(
        items=tuple(items),
        total_count=result["count"],
        conversation_count=result["conversation_count"],
        current_page=result["page"],
        total_pages=result["pages"],
        page_size=result["page_size"],
        session_view=True,
        sessions=tuple(conversation(row) for row in result["conversations"]),
        session_id=session if current else "",
        current_session=current,
        _wechat_search_counts=result.get("search_count_proofs"),
        messaging={
            "accounts": projected_accounts,
            "account_options": tuple(account_options),
            "selected_account": account,
            "chat_kind": result["kind"],
            "event_projection": result.get("event_projection", {}),
            "requested_session": session,
            "message_count": result["message_count"],
            "source_snapshots": source_snapshots,
            "resource_index_status": result.get("resource_index_status", "absent"),
            "resource_index_accounts": result.get("resource_index_accounts"),
        },
    )
