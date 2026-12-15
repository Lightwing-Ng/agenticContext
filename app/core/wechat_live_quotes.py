"""Find exact authors for unnamed Live group quotes within the pinned read.

Code version: v1.0.0-codex.0
"""

from collections import defaultdict
import json

from .wechat_live_store import matches_live_message
from .wechat_mac_refresh_projection import is_native_server_id
from .wechat_macos_recovery import validated_recovery_receipt
from .wechat_quoted_contacts import _exact_original_quoted_author
from .wechat_text import native_components_text


def _target(message, owner, peer):
    proof = json.loads(message["provenance"])
    if not isinstance(proof, dict) or not isinstance(proof.get("quoted_reference"), dict):
        return None
    reference = proof["quoted_reference"]
    ids = reference.get("source_ids")
    server = ids.get("svrid") if isinstance(ids, dict) else None
    if (
        reference.get("source_sender_label") or reference.get("original_message_type") not in (1, 3)
        or reference.get("authority") or "embedded_forwarded_component" in proof
        or not is_native_server_id(server) or server == proof.get("server_id")
        or proof.get("appmsg_subtype") != 57 or proof.get("text_extraction_kind") != "quoted_reply"
        or not matches_live_message(message["id"], message["text"], proof, owner, peer, 49)
    ):
        return None
    return server, proof


def _match(reply, proof, original, owner, peer):
    ref = proof["quoted_reference"]
    kind = ref["original_message_type"]
    source = json.loads(original["provenance"])
    sender = original["sender_id"]
    clock = source.get("unix_timestamp")
    components = proof.get("text_components")
    if (
        source.get("message_type") != kind or type(clock) is not int
        or clock > proof["unix_timestamp"] or ref.get("source_timestamp") != str(clock)
        or original["direction"] != ("sent" if sender == owner else "received")
        or not _exact_original_quoted_author(ref, peer, sender, reply["sender_id"])
        or not isinstance(components, list) or not all(
            isinstance(c, dict) and isinstance(c.get("text"), str) for c in components
        )
        or native_components_text(components) != reply["text"]
    ):
        return False
    if kind == 3:
        return source.get("text_extraction_kind") == "resource_placeholder"
    return (
        source.get("text_extraction_kind") == "plain_text"
        and [c["text"] for c in components if c.get("kind") == "quoted_text"] == [original["text"]]
    )


def live_quote_authors(connection, current, messages, archived):
    """Use the Live server index and already loaded Mac candidates, even across pages."""
    if current.get("kind") != "group" or len(messages) > 1_000 or not connection.execute(
        "SELECT 1 FROM temp.sqlite_master WHERE type='table' AND name='live_visible'"
    ).fetchone():
        return {}
    owner, peer, session = current["account_id"], current["peer_id"], current["id"]
    pending = []
    servers = set()
    for reply in messages:
        target = _target(reply, owner, peer)
        if target is not None:
            server, proof = target
            pending.append((reply, proof, server))
            servers.update((server, proof["server_id"]))
    if not pending:
        return {}
    by_server = defaultdict(list)
    remaining = 8 * 1024**2
    for index, row in enumerate(connection.execute(
        "SELECT m.id,m.server,m.sender_id,m.direction,m.provenance,m.text "
        "FROM live_capture.events m INDEXED BY live_server JOIN temp.live_visible v ON v.sequence=m.sequence "
        "WHERE m.account=? AND m.peer=? AND m.conversation_id=? "
        "AND m.server IN (SELECT value FROM json_each(?)) LIMIT 2001",
        (owner, peer, session, json.dumps(sorted(servers))),
    )):
        remaining -= len(row["text"].encode()) + len(row["provenance"].encode())
        if index >= 2_000 or remaining < 0:
            return {}
        proof = json.loads(row["provenance"])
        if (
            isinstance(proof, dict) and proof.get("server_id") == row["server"]
            and proof.get("message_type") in (1, 3, 49)
            and matches_live_message(row["id"], row["text"], proof, owner, peer, proof["message_type"])
        ):
            by_server[row["server"]].append(row)
    for row in archived:
        receipt = validated_recovery_receipt(row)
        if (
            receipt and receipt.get("account_id") == owner and receipt.get("peer_id") == peer
            and receipt.get("session_id") == session and receipt.get("authenticated_pages") is True
            and receipt.get("integrity_check") == "ok"
        ):
            by_server[receipt.get("server_id")].append(row)
    authors = {}
    for reply, proof, server in pending:
        replies, originals = by_server[proof["server_id"]], by_server[server]
        if (
            len(replies) == len(originals) == 1
            and all(replies[0][key] == reply[key] for key in ("id", "provenance", "sender_id", "direction", "text"))
            and _match(reply, proof, originals[0], owner, peer)
        ):
            authors[reply["id"]] = originals[0]["sender_id"]
    return authors
