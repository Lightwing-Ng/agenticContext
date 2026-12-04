"""Recover forwarded child authors from a complete same-account original sequence.

Code version: v1.0.2-codex.0
"""

from collections import defaultdict
from contextlib import closing
from datetime import UTC
import hashlib
from pathlib import Path
import re
import sqlite3

from .wechat_archive import wechat_archive_path
from .wechat_contact_embedded import _readonly
from .wechat_contacts import canonical_contact_id
from .wechat_forwarded_clocks import (
    _ProjectionContext, _native_clock, _native_identity, _native_parts, _path_identity, _snapshot,
)
from .wechat_forwarded_origins import _author, _native_time, _server_constraint


_BASIS = "verified_native_forwarded_original_sequence"
_MAX_SEQUENCE = 64
_SERVER = re.compile(r"[1-9][0-9]{0,18}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _source(context, row, proof):
    # Older native records carry a basename. Bind it to the owner's published
    # input manifest before using the existing native identity verifier.
    locator = proof["locator"]
    _, metadata = _snapshot(context.connection, proof, context)
    relative = f"Documents/{metadata['account_hash']}/DB/{locator['database']}"
    if "input_databases" in metadata or "database_relative_path" not in locator:
        inputs = [
            entry for entry in metadata["input_databases"]
            if entry["path"] == relative and _DIGEST.fullmatch(entry["sha256"])
        ]
        if len(inputs) != 1:
            raise ValueError("Missing unique native database manifest entry.")
    return _native_identity(
        context.connection, row, proof, context, manifest_relative_path=relative,
    )


def _original(context, partition, conversation, part, child):
    if not re.fullmatch(r"[1-9][0-9]{0,11}", part.get("source_create_time", "")):
        raise ValueError("A forwarded original requires a positive native source second.")
    stamp = _native_clock(part, {"timestamp_value": child.last_seen_at})
    if stamp.tzinfo is None:
        raise ValueError("A forwarded original requires a genuine source second.")
    # Native archive indexes use the displayed wall clock as their sorting proxy.
    # CROSS JOIN keeps the first probe on (conversation_id,time_sort) for each group.
    where = " AND c.id=?" if conversation else ""
    params = [partition, stamp.replace(tzinfo=UTC).timestamp(), part["text"]]
    if conversation:
        params.append(conversation)
    matches = context.connection.execute(
        "SELECT m.id FROM conversations c CROSS JOIN messages m ON m.conversation_id=c.id "
        "WHERE c.partition_id=? AND c.kind='group' AND m.time_sort=? AND m.text=?"
        + where + " LIMIT 2", params,
    ).fetchall()
    if len(matches) != 1:
        raise ValueError("The forwarded original is missing or ambiguous.")
    row = context.row(matches[0]["id"])
    proof = context.proof(row)
    owner, snapshot, source = _source(context, row, proof)
    sender = row["sender_id"]
    server = str(proof.get("server_id", ""))
    constraint = _server_constraint(part)
    if (
        row["source_id"] != partition or snapshot["source_id"] != partition
        or row["direction"] != ("sent" if sender == owner else "received")
        or not _author(sender)
        or row["text"] != child.content_text or _native_time(row, proof) != int(stamp.timestamp())
        or proof.get("message_type") != 1 or proof.get("text_extraction_kind") != "plain_text"
        or not _SERVER.fullmatch(server) or int(server) >= 2**63
        or constraint is False or constraint and constraint != server
        or part.get("source_chat_id") and part["source_chat_id"] != row["peer_id"]
        or part.get("source_sender_id") and part["source_sender_id"] != sender
        or child.messaging.get("sender_id") and child.messaging["sender_id"] != sender
    ):
        raise ValueError("The native original conflicts with the forwarded item.")
    return {
        "id": row["id"], "source_id": partition, "source_snapshot_id": snapshot["snapshot_id"],
        "conversation_id": row["conversation_id"], "conversation_kind": row["kind"],
        "peer_id": row["peer_id"], "account_id": owner, "sender_id": sender,
        "sender_label": row["sender_label"], "timestamp_value": row["timestamp_value"],
        "server_id": server, "source_file": source.get("source_file", ""), "ordinal": row["ordinal"],
    }


def _sequence(context, item, record, authenticate_mac):
    proof = item.messaging["provenance"]
    children = record["items"]
    if (
        proof.get("appmsg_subtype") != 19 or proof.get("text_extraction_kind") != "forwarded_text"
        or not 2 <= len(children) <= _MAX_SEQUENCE
        or len(children) != len(proof.get("text_components", ()))
        or all(child.messaging.get("sender_id") for child in children)
    ):
        return []
    parts = _native_parts({**proof, "_expected_text": item.content_text})
    if len(parts) != len(children):
        return []
    owner = item.messaging["account_id"]
    partition = item.messaging.get("partition_id")
    if (
        item.messaging.get("account_key") != "account:" + owner
        or not isinstance(partition, str)
        or not re.fullmatch(r"ios-[0-9a-f]{32}", partition)
    ):
        return []
    receipt = authenticate_mac(item)
    if receipt is not None:
        if receipt["account_id"] != owner or receipt["session_id"] != item.conversation_id:
            return []
        parent_time = receipt["create_time"]
    else:
        row = context.row(item.stable_id)
        if (
            row["conversation_id"] != item.conversation_id or row["text"] != item.content_text
            or context.proof(row) != proof or _source(context, row, proof)[0] != owner
        ):
            return []
        parent_time = _native_time(row, proof)
    matches = []
    conversation = None
    seen_servers = set()
    previous_epoch = 0
    previous_ordinal = 0
    for position, (part, child) in enumerate(zip(parts, children, strict=True), 1):
        epoch = int(part["source_create_time"])
        if (
            epoch < previous_epoch or epoch > parent_time
            or child.messaging["provenance"].get("embedded_forwarded_component") != part
        ):
            return []
        original = _original(context, partition, conversation, part, child)
        # Native source verification checks the legacy directory digest. Bind
        # the account itself by its exact ID, not by that compatibility digest.
        if (
            original["account_id"] != owner
            or original["server_id"] in seen_servers
            or epoch == previous_epoch and original["ordinal"] <= previous_ordinal
        ):
            return []
        seen_servers.add(original["server_id"])
        conversation = original["conversation_id"]
        previous_epoch = epoch
        previous_ordinal = original["ordinal"]
        matches.append((child, original, {
            "match_basis": _BASIS, "target_message_id": item.stable_id,
            "target_component_path": [position], "sender_id": original["sender_id"],
            "source_data_id": part["source_data_id"], "original_message_id": original["id"],
            "original_server_id": original["server_id"], "original_conversation_id": conversation,
            "source_snapshot_id": original["source_snapshot_id"],
            "body_sha256": hashlib.sha256(part["text"].encode()).hexdigest(),
        }))
    return matches


def _authors_agree(packet, registered_names, resolved):
    # Nicknames cannot create a binding. They can contradict one or corroborate
    # an otherwise low-information, single-speaker packet against native rows.
    labels = defaultdict(set)
    senders = set()
    strong_id = False
    for child, original, _ in packet:
        sender = original["sender_id"]
        senders.add(sender)
        if label := original["sender_label"]:
            labels[label].add(sender)
        contact = resolved.get(original["id"], {})
        if contact.get("identity_status") == "verified":
            if contact.get("id") != canonical_contact_id(sender, authority="native_message_sender"):
                return False
            for field in ("display_name", "preferred_name"):
                if label := contact.get(field):
                    labels[label].add(sender)
        component = child.messaging["provenance"]["embedded_forwarded_component"]
        strong_id |= bool(component.get("source_sender_id") or _server_constraint(component))

    aliases = {}
    all_confirmed = True
    for child, original, _ in packet:
        sender = original["sender_id"]
        label = child.author_label
        contact_id = canonical_contact_id(sender, authority="native_message_sender")
        preferred_by = registered_names.get(label, set())
        if (
            label in aliases and aliases[label] != sender
            or label in labels and labels[label] != {sender}
            or preferred_by and preferred_by != {contact_id}
            or label.startswith("wxid_") and sender != label
        ):
            return False
        aliases[label] = sender
        all_confirmed &= (
            label not in {"", "Unknown sender"}
            and (labels.get(label) == {sender} or preferred_by == {contact_id})
        )
    return len(senders) >= 2 or strong_id or all_confirmed


def project_forwarded_original_authors(root, items, contacts, display_names, *, authenticate_mac):
    """Apply registered contact names only after the entire packet has matched."""
    packets = [
        (item, record) for item in items
        if (record := item.messaging.get("forwarded_record"))
        and record.get("authority") == "native_forwarded_envelope"
    ]
    if not packets:
        return
    root = Path(root).absolute()
    path = wechat_archive_path(root)
    try:
        before = _path_identity(path, root)
        registered_names = defaultdict(set)
        for identifier, name in display_names.names.items():
            registered_names[name].add(identifier)
        matched_packets = []
        with closing(_readonly(path)) as connection:
            for item, record in packets:
                try:
                    context = _ProjectionContext(connection)
                    packet = _sequence(context, item, record, authenticate_mac)
                    if packet:
                        matched_packets.append(packet)
                except (ValueError, KeyError, TypeError, OverflowError, sqlite3.Error):
                    continue
        if _path_identity(path, root) != before:
            return
        unique = {
            original["id"]: original for packet in matched_packets for _, original, _ in packet
        }
        originals = list(unique.values())
        resolved = {}
        for start in range(0, len(originals), 400):
            resolved.update(contacts.resolve_messages(originals[start : start + 400]))
        if _path_identity(path, root) != before:
            return
        for packet in matched_packets:
            if not _authors_agree(packet, registered_names, resolved):
                continue
            for child, original, evidence in packet:
                sender = original["sender_id"]
                contact = resolved.get(original["id"], {})
                if (
                    child.messaging.get("sender_id") or contact.get("identity_status") != "verified"
                    or contact.get("id") != canonical_contact_id(sender, authority="native_message_sender")
                ):
                    continue
                preferred = display_names.contact_name(contact)
                name = preferred or contact["display_name"]
                child.messaging.update(
                    sender_id=sender, peer_id=original["peer_id"],
                    partition_id=original["source_id"], source_snapshot_id=original["source_snapshot_id"],
                    source_file=original["source_file"],
                    direction="sent" if sender == original["account_id"] else "received",
                    identity_basis=_BASIS, sender_identifier_namespace="native_user_name",
                    viewer_display_name=name,
                    contact={
                        **contact, "viewer_display_name": name, "resolution_reason": _BASIS,
                        "viewer_display_name_source": (
                            "local_user_preference" if preferred else "canonical_contact"
                        ),
                    },
                    provenance={
                        **child.messaging["provenance"], "native_forwarded_author_recovery": evidence,
                    },
                )
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return
