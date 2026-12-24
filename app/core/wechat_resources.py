"""Present persistent WeChat resource references without exposing host paths.

Code version: v1.10.0-codex.0
"""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
import re

from .wechat_archive import WechatArchiveRepository
from .wechat_live_attachments import _safe_name
from .wechat_mac_resources import WechatMacResourceResolver
from .wechat_resource_index import CHANNELS_APP_SUBTYPE


RESOURCE_LABELS = {
    "image": "Image",
    "video": "Video",
    "file": "File",
    "audio": "Voice message",
    "sticker": "Sticker",
    "app": "App message",
    "unknown": "Message attachment",
}
_STATUS_LABELS = {
    "file": "Available locally",
    "candidate": "Local file candidate",
    "folder": "Local folder only",
    "missing": "Not found locally",
}
_DIGEST = re.compile(r"[0-9a-f]{64}")
_CHANNELS_NAME = "WeChat Channels"
_CHANNELS_FALLBACK_TITLE = "当前微信版本不支持展示该内容，请升级至最新版本。"
_LEGACY_UNRESOLVED_TYPE = 64


def _card_label(value):
    """Accept a bounded source label as inert text, never as markup or a URL."""
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 1024
        or any(ord(char) < 32 and char not in "\t\r\n" for char in value)
    ):
        return ""
    return value


def _app_card_text(reference):
    """Keep source attribution independent of the local attachment's availability."""
    if reference.get("app_subtype") == "19":
        return "Chat history", ""
    if reference.get("app_subtype") == "6":
        name = _safe_name(reference.get("filename")) or _safe_name(reference.get("safe_title"))
        return name or RESOURCE_LABELS["app"], ""
    title = _card_label(reference.get("safe_title"))
    if reference.get("app_subtype") == str(CHANNELS_APP_SUBTYPE):
        if title.strip() == _CHANNELS_FALLBACK_TITLE:
            title = ""
        return (
            _card_label(reference.get("channels_description")) or title or _CHANNELS_NAME,
            _card_label(reference.get("channels_nickname")),
        )
    return (
        title or RESOURCE_LABELS["app"],
        _card_label(reference.get("publisher_name"))
        or _card_label(reference.get("app_name")),
    )


def _html_resource_reference(provenance, account_id, peer_id):
    """Adapt an audited HTML frame without guessing a corresponding Mac file."""
    from .wechat_media_placeholders import _KINDS, _frame, media_placeholder_id

    reference = provenance.get("media_reference")
    node, locator = provenance.get("original_node"), provenance.get("locator")
    if (
        not isinstance(reference, dict)
        or not isinstance(node, dict)
        or not isinstance(locator, dict)
        or provenance.get("text_extraction_kind") != "resource_placeholder"
        or provenance.get("audit_receipt_basis")
        != "preserved_source_artifact_digest; no_payload_read"
        or reference.get("availability") != "metadata_only"
        or not account_id
        or reference.get("account_id") != account_id
        or reference.get("peer_id") != peer_id
        or type(reference.get("source_snapshot_id")) is not int
        or reference["source_snapshot_id"] <= 0
        or type(provenance.get("source_snapshot")) is not int
        or provenance.get("source_snapshot") != reference["source_snapshot_id"]
        or node.get("role") != "top_level"
        or node.get("status") != "deferred_top_level"
        or any(
            not isinstance(reference.get(key), str)
            or _DIGEST.fullmatch(reference[key]) is None
            for key in ("archive_sha256", "member_sha256", "audit_sha256")
        )
    ):
        return None
    source_type = node.get("type")
    kind = _KINDS.get(source_type) if isinstance(source_type, str) else None
    if source_type == "49":
        kind = ("app", "[App message]")
        if node.get("text_kind") == "rendered_app_text" and (
            type(node.get("text_length")) is not int
            or node["text_length"] != 0
            or node.get("text_sha256") != hashlib.sha256(b"").hexdigest()
        ):
            return None
    if node.get("text_kind") != "deferred" and not (
        source_type == "49" and node.get("text_kind") == "rendered_app_text"
    ):
        return None
    if kind is None or reference.get("kind") != kind[0]:
        return None
    try:
        entry = {
            "source_id": reference.get("source_id"),
            "archive_sha256": reference["archive_sha256"],
            "node": node,
        }
        frame = _frame(entry)
        identifier = media_placeholder_id(entry)
        member = locator.get("member")
        if (
            reference.get("frame") != frame
            or reference.get("id") != identifier
            or provenance.get("record_id") != identifier
            or any(locator.get(key) != value for key, value in frame.items())
            or locator.get("archive_sha256") != reference["archive_sha256"]
            or not isinstance(member, dict)
            or member.get("member_path") != frame["member_path"]
            or member.get("sha256") != reference["member_sha256"]
            or reference.get("export_msgid_namespace") != "MesLocalID"
            or locator.get("export_msgid_namespace") != "MesLocalID"
            or provenance.get("export_msgid_namespace") != "MesLocalID"
            or not isinstance(node.get("export_msgid"), str)
            or reference.get("export_msgid") != node["export_msgid"]
            or locator.get("export_msgid") != node["export_msgid"]
            or locator.get("export_msgtype") != source_type
        ):
            return None
    except (TypeError, ValueError):
        return None
    return {
        "kind": kind[0],
        "account_id": account_id,
        "peer_id": peer_id,
        "availability": "metadata_only",
    }


def resource_reference(provenance, account_id, peer_id):
    """Require the resource's original account and conversation scope."""
    if not isinstance(provenance, Mapping):
        return None
    reference = provenance.get("resource_reference")
    if reference is None:
        return _html_resource_reference(provenance, account_id, peer_id)
    if (
        not isinstance(reference, Mapping)
        or not isinstance(reference.get("kind"), str)
        or reference["kind"] not in RESOURCE_LABELS
        or not account_id
        or reference.get("account_id") != account_id
        or reference.get("peer_id") != peer_id
    ):
        return None
    reference = dict(reference)
    if (
        reference["kind"] == "unknown"
        and provenance.get("text_extraction_kind") == "resource_placeholder"
        and provenance.get("message_type") == _LEGACY_UNRESOLVED_TYPE
        and provenance.get("server_id") is None
        and not any(reference.get(key) for key in (
            "filename", "file_extension", "checksum_md5", "byte_size",
        ))
    ):
        # The catalog indexed a native row, but did not establish an attachment.
        reference["availability"] = "unresolved_legacy_event"
    return reference


def _is_app_link(reference):
    if reference.get("app_subtype") == "4":
        return (
            reference["kind"] == "app" and reference.get("public_video_share") == "bilibili"
            and reference.get("availability") == "metadata_only"
            and reference.get("app_metadata_version") == "1" and bool(_card_label(reference.get("safe_title")))
        )
    return (
        reference["kind"] == "app"
        and reference.get("app_subtype") in ("5", str(CHANNELS_APP_SUBTYPE))
        and (
            reference.get("availability") == "metadata_only"
            or not reference.get("availability")
            and reference.get("app_metadata_version") == "1"
        )
    )


def present_resource(reference, resolver):
    """Keep unavailable references visible and distinguish folders from files."""
    if reference.get("availability") == "unresolved_legacy_event":
        return {
            "kind": reference["kind"],
            "kind_label": "Unidentified WeChat event",
            "label": "Unidentified WeChat event",
            "status": "unresolved",
            "status_label": "Type 64 · Content unavailable",
            "action_label": "",
            "can_reveal": False,
        }
    channels = (
        reference["kind"] == "app"
        and reference.get("app_subtype") == str(CHANNELS_APP_SUBTYPE)
    )
    link = _is_app_link(reference)
    if reference.get("availability") == "metadata_only" or link:
        label = RESOURCE_LABELS[reference["kind"]]
        publisher = ""
        if reference["kind"] == "file":
            label = (
                _card_label(reference.get("filename"))
                or _card_label(reference.get("safe_title"))
                or label
            )
        elif reference["kind"] == "app":
            label, publisher = _app_card_text(reference)
        resource = {
            "kind": reference["kind"],
            "kind_label": RESOURCE_LABELS[reference["kind"]],
            "label": label,
            "publisher_name": publisher,
            "status": "metadata_only",
            "status_label": "Metadata only",
            "action_label": "",
            "can_reveal": False,
        }
        if link:
            resource["is_link"] = True
        if channels:
            resource.update(is_link=True, platform_label=_CHANNELS_NAME)
        return resource
    destination = resolver.resolve(reference)
    status = destination["status"]
    filename = reference.get("filename")
    label = (
        filename
        if isinstance(filename, str) and filename
        else RESOURCE_LABELS[reference["kind"]]
    )
    resource = {
        "kind": reference["kind"],
        "kind_label": RESOURCE_LABELS[reference["kind"]],
        "label": label,
        "status": status,
        "status_label": _STATUS_LABELS.get(status, _STATUS_LABELS["missing"]),
        "action_label": destination["label"],
        "can_reveal": status in {"file", "candidate", "folder"}
        and destination["path"] is not None,
    }
    if reference["kind"] == "app":
        app_label, resource["publisher_name"] = _app_card_text(reference)
        if not isinstance(filename, str) or not filename:
            resource["label"] = app_label
        if (
            status in {"folder", "missing"}
            and resource["label"] == RESOURCE_LABELS["app"]
            and not resource["publisher_name"]
            and not reference.get("app_subtype")
        ):
            resource["status_label"] = "Card content unavailable"
    elif reference["kind"] == "file":
        resource["label"] = (
            _card_label(filename)
            or _card_label(reference.get("safe_title"))
            or RESOURCE_LABELS["file"]
        )
    if channels:
        resource.update(is_link=True, platform_label=_CHANNELS_NAME)
    return resource


def present_retained_media(media):
    """Distinguish native containers from readable, checksum-verified files."""
    opaque = media["opaque"]
    name = _safe_name(media.get("filename")) if media["kind"] == "file" else ""
    return {
        "kind": media["kind"], "label": name or RESOURCE_LABELS[media["kind"]],
        "kind_label": RESOURCE_LABELS[media["kind"]],
        "status": "native_copy" if opaque else "preserved",
        "status_label": "Native file saved · May require WeChat" if opaque else "Original saved",
        "action_label": "Show saved native file in Finder" if opaque else "Show saved original in Finder",
        "can_reveal": True, "retained_event_id": media["id"],
    }


def resolve_resource_for_reveal(local_store_root, message_id):
    """Revalidate a stored reference and destination for each native action."""
    from .wechat_live_media import retained_destination

    retained = retained_destination(local_store_root, message_id)
    if retained is not None:
        return retained
    message = WechatArchiveRepository(local_store_root).resource_message(message_id)
    if message is None:
        raise LookupError("This resource reference is unavailable or needs refreshing.")
    reference = resource_reference(
        json.loads(message["provenance"]), message["account_id"], message["peer_id"]
    )
    if reference is None:
        raise LookupError("The resource account or conversation could not be verified.")
    if (
        reference.get("availability") in ("metadata_only", "unresolved_legacy_event")
        or _is_app_link(reference)
    ):
        raise LookupError("This source preserves attachment metadata only.")
    destination = WechatMacResourceResolver(local_store_root).resolve(reference)
    if destination["path"] is None or destination["status"] not in {
        "file",
        "candidate",
        "folder",
    }:
        raise LookupError("The local WeChat file or folder is no longer available.")
    return destination
