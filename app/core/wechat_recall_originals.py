"""Resolve explicit recall targets to readable originals on the accepted timeline.

Code version: v1.2.0-codex.0
"""

from __future__ import annotations

from collections import defaultdict
import json
import re

from .wechat_group_membership import _verified_account
from .wechat_live_store import has_direct_projection, live_event_source


_MAX_EVENTS = 1000
_MAX_CANDIDATES = 2000
_TABLE = re.compile(r"(?:(?:main|temp)\.)?[A-Za-z_][A-Za-z0-9_]*")


def _candidate_ids(connection, owner, peer, session, servers):
    """Probe the Mac index and batch each unindexed native source once per room."""
    temp_names = {
        row[0] for row in connection.execute(
            "SELECT name FROM temp.sqlite_master WHERE name IN "
            "('ipad_timeline_messages','macos_recovery_bank_validated','macos_recovery_validated','live_visible')"
        )
    }
    lookup = " IN (SELECT value FROM json_each(?))"
    targets = json.dumps(sorted(servers))
    tables = ["main.messages"]
    if "ipad_timeline_messages" in temp_names:
        tables.extend(("ipad_data.messages", "ipad_data.repairs"))
    if "macos_recovery_validated" in temp_names:
        tables.append("temp.macos_recovery_messages")
    ids = set()
    if any(r[1] == "live_capture" for r in connection.execute("PRAGMA database_list")):
        # Ignore later commits and rows already represented by typed archive
        # aliases before applying the candidate budget to a pinned transcript.
        visible = (
            " AND sequence IN (SELECT sequence FROM temp.live_visible)"
            if "live_visible" in temp_names else ""
        )
        ids.update(row[0] for row in connection.execute(
            f"SELECT id FROM {live_event_source(connection)} WHERE account=? AND peer=? AND conversation_id=? AND server"
            + lookup + visible + " LIMIT ?", (owner, peer, session, targets, _MAX_CANDIDATES + 1),
        ))
    if "macos_recovery_bank_validated" in temp_names:
        ids.update(row[0] for row in connection.execute(
            "SELECT message_id FROM macos_recovery_bank.event_keys "
            "WHERE account_id=? AND peer_id=? AND server_id" + lookup + " LIMIT ?",
            (owner, peer, targets, _MAX_CANDIDATES + 1),
        ))
    for table in tables:
        if len(ids) > _MAX_CANDIDATES:
            return set()
        ids.update(row[0] for row in connection.execute(
            f"SELECT id FROM {table} WHERE conversation_id=? "
            "AND CASE WHEN json_valid(provenance) THEN CAST(json_extract(provenance,'$.server_id') AS TEXT) END"
            + lookup + " LIMIT ?",
            (session, targets, _MAX_CANDIDATES + 1),
        ))
    return ids if len(ids) <= _MAX_CANDIDATES else set()


def _readable(row, proof, *, owner, peer, connection=None):
    from .wechat_live_receipts import retained_card
    from .wechat_live_store import live_resource_reference
    from .wechat_reconcile import _APP_TEXT_KINDS

    kind = proof.get("text_extraction_kind")
    message_type = proof.get("message_type")
    if type(message_type) is not int or not isinstance(row["text"], str) or not row["text"].strip():
        return False
    if message_type == 1 and kind == "plain_text":
        return True
    if kind == "resource_placeholder" and "live_capture" in proof:
        if live_resource_reference(row, proof, owner, peer) is None:
            return False
        if message_type == 3:
            return True
    if message_type in (3, 34, 43, 47, 62):
        return retained_card(connection, row, proof, owner, peer) is not None
    if message_type == 49 and kind in _APP_TEXT_KINDS:
        return True
    # Generic labels and missing media contain no original text. A retained
    # card may instead carry the original title or filename as structured data.
    ref = proof.get("resource_reference")
    if message_type != 49 or kind != "resource_placeholder" or not isinstance(ref, dict):
        return False
    from .wechat_resources import _CHANNELS_FALLBACK_TITLE, _card_label

    if ref.get("account_id", owner) != owner or ref.get("peer_id", peer) != peer:
        return False
    if ref.get("app_subtype") == "6":
        from .wechat_live_attachments import _safe_name

        return (any(_safe_name(ref.get(key)) for key in ("safe_title", "filename"))
                or retained_card(connection, row, proof, owner, peer) is not None)
    if ref.get("app_subtype") == "51":
        return bool(_card_label(ref.get("channels_description")) or
                    _card_label(ref.get("safe_title")).strip() not in ("", _CHANNELS_FALLBACK_TITLE))
    return any(_card_label(ref.get(key)) for key in ("safe_title", "filename"))


def _verified_source(connection, row, proof, conversation, partition, snapshots):
    owner, peer = conversation["account_id"], conversation["peer_id"]
    if "live_capture" in proof:
        if not any(r[1] == "live_capture" for r in connection.execute("PRAGMA database_list")):
            return False
        return connection.execute(
            f"SELECT 1 FROM {live_event_source(connection)} WHERE id=? AND account=? AND peer=? "
            "AND conversation_id=? AND server=? AND provenance=? AND text=?",
            (row["id"], owner, peer, conversation["id"], proof.get("server_id"),
             row["provenance"], row["text"]),
        ).fetchone() is not None
    if "macos_recovery" in proof:
        from .wechat_macos_recovery import mark_mac_recovery_rows, validated_recovery_receipt

        mark_mac_recovery_rows(connection, [row])
        receipt = validated_recovery_receipt(row)
        return bool(
            receipt and receipt.get("account_id") == owner and receipt.get("peer_id") == peer
            and receipt.get("session_id") == conversation["id"]
            and receipt.get("server_id") == proof.get("server_id")
            and receipt.get("authenticated_pages") is True and receipt.get("integrity_check") == "ok"
        )
    if "ipad_supplement" in proof:
        from .wechat_ipad_supplement import mark_source_context

        mark_source_context(connection, [row])
        receipt = proof["ipad_supplement"]
        return (
            row.get("source_label") == "iPad archive" and isinstance(receipt, dict)
            and receipt.get("account_id") == owner and receipt.get("peer_id") == peer
        )
    snapshot_id = proof.get("source_snapshot")
    if type(snapshot_id) is not int or partition is None:
        return False
    if snapshot_id not in snapshots:
        snapshots[snapshot_id] = connection.execute(
            "SELECT * FROM main.source_snapshots WHERE id=? AND source_id=?",
            (snapshot_id, partition["id"]),
        ).fetchone()
    snapshot = snapshots[snapshot_id]
    if snapshot is None:
        return False
    from .wechat_contact_analysis import _routed_native_source
    from .wechat_native_server_events import _validation_provenance

    row.update(
        account_id=owner, account_key=conversation["account_key"], peer_id=peer,
        container_account_key=conversation["account_key"], source_id=partition["id"],
        identity_status=conversation["identity_status"],
    )
    try:
        normalized = _validation_provenance(proof, json.loads(snapshot["metadata"]))
        _routed_native_source(row, normalized, snapshot, partition)
    except (AttributeError, TypeError, ValueError, KeyError):
        return False
    return True


def retained_recall_originals(connection, message_table, conversation, recalls):
    """Map trusted, explicitly targeted recall events to unique visible originals.

    The caller supplies classified notices from this same verified conversation.
    Legacy notices with only display text need no SQL. Multiple original rows
    for one server ID are ambiguous even if their timestamps or senders agree.
    """
    if not _TABLE.fullmatch(message_table):
        raise ValueError("Recall originals require a validated timeline table.")
    conversation = dict(conversation)
    owner = _verified_account(conversation)
    if not owner and message_table == "temp.live_timeline" and has_direct_projection(connection):
        owner = conversation.get("account_id")
    if not owner or not conversation.get("peer_id") or len(recalls) > _MAX_EVENTS:
        return {}
    from .wechat_mac_refresh_projection import is_native_server_id

    requested = defaultdict(set)
    for event in recalls:
        server = event.get("target_server_id")
        if is_native_server_id(server):
            requested[event["message_id"]].add(server)
    targets = {notice: next(iter(ids)) for notice, ids in requested.items() if len(ids) == 1}
    if not targets:
        return {}
    session = conversation["id"]
    servers = set(targets.values())
    ids = _candidate_ids(connection, owner, conversation["peer_id"], session, servers)
    if not ids:
        return {}
    partition = connection.execute(
        "SELECT * FROM main.partitions WHERE id=? AND account_id=?",
        (conversation["partition_id"], owner),
    ).fetchone()
    matches = defaultdict(list)
    snapshots = {}
    # Bind literals for pushdown through compound SQLite views. This reads
    # the canonical row, honoring shadow replacements and source exclusions.
    ordered = sorted(ids)
    for start in range(0, len(ordered), 128):
        batch = ordered[start:start + 128]
        marks = ",".join("?" for _ in batch)
        rows = connection.execute(
            f"SELECT * FROM {message_table} WHERE +conversation_id=? AND id IN ({marks})",
            (session, *batch),
        )
        for source_row in rows:
            row = dict(source_row)
            try:
                proof = json.loads(row["provenance"])
            except (TypeError, ValueError):
                continue
            if not isinstance(proof, dict):
                continue
            server = str(proof.get("server_id"))
            if (
                server not in servers or row["id"] in targets or proof.get("message_type") in (10000, 10002)
                or proof.get("text_extraction_kind") == "system_text"
                or not _verified_source(connection, row, proof, conversation, partition, snapshots)
            ):
                continue
            readable = _readable(row, proof, owner=owner, peer=conversation["peer_id"], connection=connection)
            matches[server].append(row["id"] if readable else None)
    return {
        notice: matches[server][0] for notice, server in targets.items()
        if len(matches[server]) == 1 and matches[server][0] is not None
    }
