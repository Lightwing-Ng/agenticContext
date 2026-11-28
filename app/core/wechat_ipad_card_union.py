"""Compose authenticated observations of the same Type 49 event without replacing known fields.

Code version: v1.0.0-codex.0
"""

import json
import re

from .wechat_reconcile import (
    _APP_TEXT_KINDS,
    _TEXT_METADATA_FIELDS,
    native_text_metadata,
)
from .wechat_resource_details import row_sha256
from .wechat_resource_index import _APP_LABEL_FIELDS, _LABELS
from .wechat_text import native_components_text


class _Conflict(ValueError):
    pass


def _merge(left, right):
    if isinstance(left, dict) and isinstance(right, dict):
        joined = dict(left)
        for key, value in right.items():
            joined[key] = _merge(joined.get(key), value)
        return joined
    if left is None:
        return right
    if right is None or (type(left) is type(right) and left == right):
        return left
    if left == "" or left == []:
        return right
    if right == "" or right == []:
        return left
    raise _Conflict()


def _quote_roles(left, right):
    # The native subtype-57 schema assigns one author/body per role. Forwarded
    # collections can repeat roles, so never pair their entries by position.
    roles = {}
    for components in (left, right):
        seen = set()
        for item in components:
            if not isinstance(item, dict) or item.get("kind") not in {
                "reply_text",
                "quoted_text",
                "quoted_forwarded_text",
            }:
                raise _Conflict()
            role = "reply" if item["kind"] == "reply_text" else "quote"
            if role in seen:
                raise _Conflict()
            seen.add(role)
            roles[role] = _merge(roles.get(role), item)
    return [roles[key] for key in ("reply", "quote") if key in roles]


def _native_metadata(proof):
    locator = proof.get("locator", {})
    if not isinstance(locator, dict):
        raise _Conflict()
    return {
        key: _merge(proof.get(key), locator.get(key))
        for key in _TEXT_METADATA_FIELDS
        if key in proof or key in locator
    }


def _metadata_union(left, right, quoted):
    if not left:
        return right
    if not right or left == right:
        return left
    result = dict(left)
    for key, value in right.items():
        if key == "text_components" and key in left and left[key] != value and quoted:
            result[key] = _quote_roles(left[key], value)
        else:
            result[key] = _merge(left.get(key), value)
    if (
        quoted
        and any(
            item.get("kind") in {"quoted_text", "quoted_forwarded_text"}
            for item in result.get("text_components", [])
        )
        and isinstance(result.get("quoted_reference"), dict)
        and result["quoted_reference"].get("content_unavailable") is True
    ):
        result["quoted_reference"] = dict(result["quoted_reference"])
        del result["quoted_reference"]["content_unavailable"]
    # A complementary role or reference has to pass the normal native parser.
    return native_text_metadata(result, {})


def _mode(row, proof):
    kind = proof.get("text_extraction_kind")
    if (
        kind == "resource_placeholder"
        and row["text"] == _LABELS["app"]
        and proof.get("resource_reference", {}).get("kind") == "app"
    ):
        return "card"
    if (
        kind in _APP_TEXT_KINDS
        and row["text"].strip()
        and row["text"] not in _LABELS.values()
    ):
        return "body"
    return None


def _body(ipad, mac, left, right, metadata, modes):
    if modes == ("card", "card"):
        return ipad["text"], "resource_placeholder"
    if "card" in modes:
        return (
            (mac["text"], right["text_extraction_kind"])
            if modes[0] == "card"
            else (ipad["text"], left["text_extraction_kind"])
        )
    kinds = {left["text_extraction_kind"], right["text_extraction_kind"]}
    if len(kinds) > 1 and not kinds <= {"app_text", "text_appmsg", "quoted_reply"}:
        raise _Conflict()
    extraction = (
        "quoted_reply" if "quoted_reply" in kinds else left["text_extraction_kind"]
    )
    if ipad["text"] == mac["text"]:
        return ipad["text"], extraction
    if extraction == "quoted_reply":
        # Both different source bodies must be accounted for by their own
        # explicit roles. Never interpret unrelated nonempty text as a quote.
        for source, proof in ((ipad, left), (mac, right)):
            components = _native_metadata(proof).get("text_components", [])
            if source["text"] not in {
                native_components_text(components),
                *(r.get("text") for r in components),
            }:
                raise _Conflict()
        reply = next(
            (
                r["text"]
                for r in metadata.get("text_components", [])
                if r["kind"] == "reply_text"
            ),
            "",
        )
        if reply:
            return native_components_text(metadata["text_components"]), extraction
    raise _Conflict()


def merge_native_cards(ipad, mac, owner, peer, server):
    """Return a source-pinned projection at the stable iPad row ID and ordinal."""
    if (
        not re.fullmatch(r"[0-9a-f]{64}", ipad["id"])
        or not re.fullmatch(r"[0-9a-f]{64}", mac["id"])
        or ipad["direction"] not in {"sent", "received"}
        or ipad["direction"] != mac["direction"]
        or not (ipad["sender_id"] or mac["sender_id"])
        or ipad["sender_id"]
        and mac["sender_id"]
        and ipad["sender_id"] != mac["sender_id"]
        or ipad["time_sort"] <= 0
        or ipad["time_sort"] != mac["time_sort"]
        or re.fullmatch(r"[1-9][0-9]*", server) is None
    ):
        return None
    try:
        left, right = (json.loads(row["provenance"]) for row in (ipad, mac))
        native = right["macos_recovery"]
        clock = left["unix_timestamp"]
        if (
            type(clock) is not int
            or clock <= 0
            or type(right["unix_timestamp"]) is not int
            or right["unix_timestamp"] != clock
            or native["create_time"] != clock
            or str(native["server_id"]) != server
        ):
            return None
        subtypes = set()
        for proof, source in ((left, left["ipad_supplement"]), (right, native)):
            if (
                proof["message_type"] != 49
                or str(proof["server_id"]) != server
                or (source["account_id"], source["peer_id"]) != (owner, peer)
            ):
                return None
            reference = proof.get("resource_reference", {})
            if reference and (reference["account_id"], reference["peer_id"]) != (
                owner,
                peer,
            ):
                return None
            for value in (proof.get("appmsg_subtype"), reference.get("app_subtype")):
                if value not in (None, "", 0, "0"):
                    subtypes.add(str(value))
        modes = _mode(ipad, left), _mode(mac, right)
        if None in modes or len(subtypes) > 1:
            return None
        left_fields = _native_metadata(left)
        right_fields = _native_metadata(right)
        witness = left.get("native_card_witness", {})
        index_only = witness.get("index_only_reply") is True
        if index_only and not (
            isinstance(witness.get("indexed_display_text"), str)
            and witness["indexed_display_text"].strip()
        ):
            return None
        if index_only and "text_components" in left_fields:
            # Legacy cards labeled an independent search-index string as the
            # reply. Its verbatim value remains in the source witness.
            left_fields["text_components"] = [
                part
                for part in left_fields["text_components"]
                if part["kind"] != "reply_text"
            ]
        native_reply = (
            index_only
            and right["text_extraction_kind"] == "quoted_reply"
            and any(
                part["kind"] == "reply_text" and part.get("text", "").strip()
                for part in right_fields.get("text_components", [])
            )
        )
        metadata = _metadata_union(
            left_fields,
            right_fields,
            "quoted_reply"
            in (left["text_extraction_kind"], right["text_extraction_kind"]),
        )
        native_quote = (
            index_only
            and right["text_extraction_kind"] == "quoted_reply"
            and any(
                part["kind"] in {"quoted_text", "quoted_forwarded_text"}
                and part.get("text", "").strip()
                for part in right_fields.get("text_components", [])
            )
        )
        if native_reply or native_quote:
            # A search witness has no native author or role. A decoded reply
            # can populate that role while keeping the separate indexed display.
            metadata = native_text_metadata(metadata, {})
            text, extraction = (
                native_components_text(metadata["text_components"]),
                "quoted_reply",
            )
        else:
            text, extraction = _body(ipad, mac, left, right, metadata, modes)
        reference = _merge(
            left.get("resource_reference", {}), right.get("resource_reference", {})
        )
        proof = {**left, **metadata, "text_extraction_kind": extraction}
        if native_reply:
            proof["native_card_witness"] = {**witness, "index_only_reply": False}
        for key in (
            "invitation_card_fields",
            "app_card_metadata",
            "original_message_type",
        ):
            if key in right:
                proof[key] = _merge(left.get(key), right[key])
        sources = {
            "ipad_row_sha256": row_sha256(ipad),
            "mac_row_sha256": row_sha256(mac),
            "mac_message_id": mac["id"],
            "mac_snapshot_id": native["snapshot_id"],
        }
        if modes == ("card", "card"):
            if not any(reference.get(k) for k in _APP_LABEL_FIELDS):
                return None
            proof["resource_reference"] = reference
        else:
            proof.pop("resource_reference", None)
            if any(reference.get(k) for k in _APP_LABEL_FIELDS):
                sources["additional_resource"] = reference
        # Keep the original source coordinates. Normalized metadata is stored once
        # in the projection, with independent hashes of both complete original rows.
        if isinstance(proof.get("locator"), dict):
            proof["locator"] = {
                key: value
                for key, value in proof["locator"].items()
                if key not in metadata
            }
        result = dict(ipad)
        sender = ipad["sender_id"] or mac["sender_id"]
        label = ipad["sender_label"]
        if label in ("", "Unknown sender", sender):
            label = (
                mac["sender_label"]
                if mac["sender_label"] not in ("", "Unknown sender")
                else sender
            )
        elif (
            label
            and mac["sender_label"]
            and mac["sender_label"] not in (label, sender, "Unknown sender")
        ):
            sources["mac_sender_label"] = mac["sender_label"]
        proof["ipad_mac_card_union"] = sources
        flags = list(
            dict.fromkeys(
                [*json.loads(ipad["quality_flags"]), *json.loads(mac["quality_flags"])]
            )
        )
        result.update(
            text=text,
            sender_id=sender,
            sender_label=label,
            quality_flags=json.dumps(flags),
            provenance=json.dumps(
                proof, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ),
            search_text="\n".join(
                dict.fromkeys(
                    (text.casefold(), ipad["search_text"], mac["search_text"])
                )
            ),
        )
        return result
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
        # Unsupported or contradictory evidence remains two independent rows.
        return None
