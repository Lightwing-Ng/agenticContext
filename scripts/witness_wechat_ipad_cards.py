"""Read targeted native witnesses for existing iPad cards from registered Mac sources.

Code version: v1.5.3-codex.0
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from copy import deepcopy
import hashlib
from itertools import batched
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import unicodedata

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import wechat_mac_refresh_projection as native
from app.core.wechat_archive import _identifier, wechat_archive_path
from app.core.wechat_mac_refresh_cipher import RecoveryError
from app.core.wechat_mac_refresh_source import (
    KeyRegistry, RefreshError, SourceAccountBindingUnavailable, SourceSnapshotChanged, read_database,
)
from app.core.wechat_resource_index import _group_sender_prefix, public_video_share
from app.core.wechat_text import _Budget, _child, _leaf, _parse_xml, native_components_text
from app.core.wechat_wcdb import decode_wcdb_text, infer_wcdb_compression_marker
from scripts.inspect_wechat_backup_increment import digest, encoded, identity, readonly, write_new
from scripts.wechat_ipad_card_witness import collect as read_ipad_witnesses
from scripts.wechat_ipad_index_forms import simplified_index_reply

VERSION = "v1.5.3-codex.0"


def _sha(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def _projection(message, raw, marker):
    subtype = message["local_type"] >> 32
    if subtype == 57:
        projected = message.get("native_text", {})
        components = projected.get("text_components", [])
        if (projected.get("text_extraction_kind") == "quoted_reply"
                and projected.get("appmsg_subtype") == 57
                and components and all(item.get("kind") in {"reply_text", "quoted_text", "quoted_forwarded_text"} for item in components)
                and len({item["kind"] for item in components}) == len(components)
                and sum(item["kind"] != "reply_text" for item in components) <= 1):
            return {"kind": "quoted_reply", **projected}, ""
        return None
    if subtype != 4:
        return None
    decoded = decode_wcdb_text(raw, marker if marker is not None else infer_wcdb_compression_marker(raw))
    prefix, body = _group_sender_prefix(decoded)
    if prefix and prefix != message["sender_id"]:
        raise ValueError("The native group sender prefix disagrees with its authenticated name row.")
    document = _parse_xml(body, _Budget())
    if document is None:
        return None
    app = document if document.tag == "appmsg" else _child(document, "appmsg")
    if app is None or _leaf(app, "type") != str(subtype):
        return None
    labels, destination = public_video_share(document, app)
    if not destination:
        return None
    reference = {"kind": "app", "label": "[App message]", "app_subtype": str(subtype),
                 "availability": "metadata_only", "app_metadata_version": "1", **labels}
    return {"kind": "resource", "resource_reference": reference}, destination


def _ipad_target(row):
    message_id = row["id"]
    proof = json.loads(row["provenance"])
    scope, locator = proof["ipad_supplement"], proof["locator"]
    owner, peer = scope["account_id"], scope["peer_id"]
    meta = locator["recorded_native_metadata"]
    server = str(meta["MesSvrID"])
    epoch = meta["CreateTime"]
    local = meta["MesLocalID"]
    partition = "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
    direction = {0: "sent", 1: "received"}.get(meta["Des"])
    previous = proof.get("native_card_witness")
    if previous is not None:
        source = previous["ipad"]["native"]
        if (not re.fullmatch(r"[a-f0-9]{64}", previous["original_row_sha256"])
                or any(source[k] != locator[original] for k, original in (
                    ("row_id", "row_id"), ("table", "table"), ("file_id", "file_id"),
                    ("path", "database_relative_path"), ("sha256", "database_sha256"),
                ))):
            raise ValueError("A previous card observation points at a different original iPad record.")
    if (not peer or not direction or row["direction"] != direction
            or previous is None and proof["text_extraction_kind"] != "resource_placeholder"
            or not re.fullmatch(r"[a-f0-9]{64}", locator["native_message_sha256"])
            or not re.fullmatch(r"[a-f0-9]{64}", locator["database_sha256"])
            or meta["Type"] != 49 or proof["message_type"] != 49
            or server != str(proof["server_id"]) or not re.fullmatch(r"[1-9][0-9]{0,18}", server)
            or int(server) > 2**63 - 1 or type(epoch) is not int or epoch != proof["unix_timestamp"]
            or type(local) is not int or local < 1 or local != locator["local_id"]
            or locator["row_id"] != row["ordinal"]
            or message_id != _identifier("native-ipad-supplement-v1", owner, peer, server)
            or locator["table"] != "Chat_" + hashlib.md5(peer.encode(), usedforsecurity=False).hexdigest()
            or row["conversation_id"] != "wechat:" + _identifier(partition, peer)
            or row["sender_id"] and (row["sender_id"] == owner) != (direction == "sent")):
        raise ValueError("The target and its recorded iPad event do not agree.")
    return {
        "account_id": owner, "peer_id": peer, "server_id": server, "unix_timestamp": epoch,
        "direction": direction, "message_type": 49, "local_id": local,
        "expected_sender_id": row["sender_id"] or None,
    }


def load_targets(root, message_ids, *, allow_unmatched=False):
    """Bind each selected ID to an immutable, still-generic iPad row and its native locator."""
    ids = set(message_ids)
    if len(ids) > 50_000 or any(not isinstance(mid, str) or not re.fullmatch(r"[a-f0-9]{64}", mid) for mid in ids):
        raise ValueError("Select at most 50,000 existing iPad message identifiers.")
    path = wechat_archive_path(root).with_name("ipad_supplement.sqlite3").resolve()
    targets = {}
    with closing(readonly(path)) as db:
        db.row_factory = sqlite3.Row
        for chunk in batched(sorted(ids), 256):
            parameters = ",".join("?" for _ in chunk)
            for row in db.execute(f"SELECT * FROM messages WHERE id IN ({parameters})", chunk):
                try:
                    targets[row["id"]] = _ipad_target(row)
                except (ValueError, KeyError, TypeError):
                    if not allow_unmatched:
                        raise
    if not allow_unmatched and set(targets) != ids:
        raise ValueError("A requested iPad event is unavailable.")
    return targets


def _match(target, scope, message, *, check_clock=True):
    sender = message["sender_id"]
    if (int(target["server_id"]) != int(message["server_id"])
            or check_clock and message["create_time"] != target["unix_timestamp"]
            or (message["local_type"] & 0xFFFFFFFF) != target["message_type"]
            or scope.peer_id != target["peer_id"] or not sender
            or (sender == target["account_id"]) != (target["direction"] == "sent")
            or target.get("expected_sender_id") and target["expected_sender_id"] != sender
            or (sender == scope.account_id) != (message["direction"] == "sent")):
        raise ValueError("The native event conflicts with the iPad event or expected sender.")


_OMITTED = object()
_DISPLAY_ALTERNATIVES = {
    "resource_reference.safe_title", "resource_reference.publisher_name", "resource_reference.app_name",
    "quoted_reference.source_sender_label", "text_components.quoted_text.source_sender_label",
    "text_components.reply_text.text", "text_components.quoted_text.text",
    "text_components.quoted_forwarded_text.text", "text_components.quoted_forwarded_text.source_sender_label",
    "text_components.quoted_forwarded_text.forwarded_record_title",
}
_NON_DISPLAY_PAYLOAD = re.compile(
    r"https?://[^\s<>]*\?[^\s<>]+|<\s*(?:\?xml|!doctype|/?(?:msg|appmsg|refermsg|aeskey|cdnurl)\b)"
    r"|(?:^|[\s?&])(?:enc_key|aeskey|access_token|password|authorization)[\s:=]+\S+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----|(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])",
    re.IGNORECASE,
)


def _union_fields(samples, path, conflicts, alternatives):
    """Combine independent field observations. A disputed leaf remains absent."""
    present = [(i, value) for i, value in samples if value not in (None, "", [], {})]
    if not present:
        return deepcopy(samples[0][1])
    if all(isinstance(value, dict) for _, value in present):
        keys = sorted({key for _, value in present for key in value})
        fields = {}
        for key in keys:
            subset = [(i, value[key]) for i, value in present if key in value]
            merged = _union_fields(subset, f"{path}.{key}" if path else key, conflicts, alternatives)
            if merged is not _OMITTED:
                fields[key] = merged
        return fields
    if path == "text_components.quoted_forwarded_text.text_components":
        # A nested speaker belongs to one native item path in one ordered forwarded record.
        paths = [[tuple(part.get("forwarded_item_path") or ()) for part in v] for _, v in present]
        first = paths[0]
        if first and all(first) and len(set(first)) == len(first) and all(p == first for p in paths):
            merged = [_union_fields([(i, v[n]) for i, v in present], path + "." + ".".join(map(str, ordinal)),
                                    conflicts, alternatives) for n, ordinal in enumerate(first)]
            if all(p.get("kind") and p.get("text") is not None for p in merged):
                return merged
    if path == "flags" and all(isinstance(v, list) for _, v in present):
        return list(dict.fromkeys(flag for _, flags in present for flag in flags))
    variants = defaultdict(list)
    for index, value in present:
        variants[_sha(value)].append(index)
    if len(variants) == 1:
        return deepcopy(present[0][1])
    conflicts[path] = dict(sorted(variants.items()))
    if path in _DISPLAY_ALTERNATIVES:
        values = dict(present)
        details = []
        for value_sha256, indexes in sorted(variants.items()):
            text = values[indexes[0]]
            if not isinstance(text, str) or not text or len(text.encode()) > 16_384:
                continue
            if _NON_DISPLAY_PAYLOAD.search(text) or any(ord(c) < 32 and c not in "\t\r\n" for c in text):
                continue
            details.append({"text": text, "value_sha256": value_sha256, "source_indices": indexes})
        if details:
            # Larger or sensitive alternatives remain recoverable by their source locators and hashes.
            alternatives[path] = details[:8]
    return _OMITTED


def _indexed_reply(ipad, projection):
    if not ipad or ipad["app_subtype"] != 57 or projection.get("kind") != "quoted_reply":
        return None
    index, text = ipad["sources"].get("fts"), ipad.get("indexed_display_text")
    if not index or not isinstance(text, str) or not text.strip() or index["text_sha256"] != hashlib.sha256(text.encode()).hexdigest():
        return None
    replies = [part.get("text") for part in projection.get("text_components", ()) if part.get("kind") == "reply_text"]
    if len(replies) != 1 or not isinstance(replies[0], str) or not replies[0]:
        return None
    reply = replies[0]
    if reply == text:
        representation = "exact"
    elif unicodedata.normalize("NFKC", reply) == text:
        representation = "unicode_nfkc"
    else:
        return None
    return {"representation": representation, "native_text": reply,
            "native_text_sha256": hashlib.sha256(reply.encode()).hexdigest()}


def _indexed_sender_binding(mid, target, samples, ipad):
    """Bind an incoming group sender through an independently reread reply and native sender row."""
    if (not ipad or not target["peer_id"].endswith(("@chatroom", "@im.chatroom"))
            or target["direction"] != "received" or target.get("expected_sender_id") or target["message_type"] != 49
            or ipad["message_id"] != mid or ipad["app_subtype"] != 57
            or ipad["epoch"] != target["unix_timestamp"]
            or any(ipad[key] != target[key] for key in
                   ("account_id", "peer_id", "server_id", "local_id", "direction", "message_type"))):
        return None
    matches = []
    for source_index, (message, projection, witness) in enumerate(samples):
        if (message["local_type"] != (57 << 32 | 49) or projection.get("kind") != "quoted_reply"
                or message["sender_id"] == target["account_id"] or witness["account_id"] == target["account_id"]
                or not witness.get("sender_row_sha256")):
            return None
        if any(part.get("kind") == "reply_text" for part in projection["text_components"]):
            match = _indexed_reply(ipad, projection)
            if match is None and "index_representation_binding" in witness:
                # This independently verified observation retains the transform and its two group anchors.
                match = witness["index_representation_binding"]["role"]
            if match is None:
                return None
            matches.append({"source_index": source_index, **match})
    if not matches:
        return None
    return {"basis": "ipad_fts_verified_native_reply", "matched_role": "reply_text", "matches": matches,
            "unicode_version": unicodedata.unidata_version, "indexed_text": ipad["indexed_display_text"],
            "ipad_fts": ipad["sources"]["fts"],
            "manifest_sha256": ipad["manifest_sha256"], "snapshot_id": ipad["snapshot_id"]}


def _combine(mid, target, samples, diagnostics, withheld=None, *, ipad=None):
    """Coalesce fields only after proving one sender, app type and target event."""
    sender, subtype = samples[0][0]["sender_id"], samples[0][0]["local_type"] >> 32
    if any(message["sender_id"] != sender or message["local_type"] >> 32 != subtype
           for message, _, _ in samples):
        return None, True
    witnesses = [proof for _, _, proof in samples]
    same_owner = any(w["account_id"] == target["account_id"] for w in witnesses)
    known_sender = target.get("expected_sender_id") or (target["account_id"] if target["direction"] == "sent" else "")
    sender_binding = None
    if not same_owner:
        if not target["peer_id"].endswith(("@chatroom", "@im.chatroom")):
            return None, False
        if sender != known_sender:
            sender_binding = _indexed_sender_binding(mid, target, samples, ipad)
            if not sender_binding:
                return None, False
    observations = []
    for index, (_, projection, _) in enumerate(samples):
        if subtype == 57:
            # The serialized text is derived from the ordered, individually attested components.
            projection = {k: v for k, v in projection.items() if k != "text"}
            projection["text_components"] = {item["kind"]: item for item in projection["text_components"]}
        observations.append((index, projection))
    conflicts, alternatives = {}, {}
    merged = _union_fields(observations, "", conflicts, alternatives)
    if subtype == 57:
        components = merged["text_components"]
        if "quoted_text" in components and "quoted_forwarded_text" in components:
            variants = [(i, k) for i, v in observations for k in v["text_components"] if k != "reply_text"]
            _union_fields(variants, "quoted_component_kind", conflicts, alternatives)
            components.pop("quoted_text")
            components.pop("quoted_forwarded_text")
        merged["text_components"] = [
            components[kind] for kind in ("reply_text", "quoted_text", "quoted_forwarded_text")
            if kind in components and (components[kind].get("text")
                                       or kind == "quoted_forwarded_text" and components[kind].get("text_components"))
        ]
        merged["text"] = native_components_text(merged["text_components"])
        absent_flags = {"reply_text": "reply_text_unavailable", "quoted_text": "quoted_text_unavailable",
                        "quoted_forwarded_text": "quoted_text_unavailable"}
        stale = {absent_flags[item["kind"]] for item in merged["text_components"]}
        merged["flags"] = [flag for flag in merged.get("flags", ()) if flag not in stale]
        usable = bool(merged["text"])
    else:
        reference = merged["resource_reference"]
        for field in ("app_name", "publisher_name"):
            if not reference.get(field):
                reference.pop(field + "_source", None)
        destinations = [(index, proof["public_share_target"]) for index, proof in enumerate(witnesses)
                        if proof.get("public_share_target")]
        if destinations:
            _union_fields(destinations, "public_share_target", conflicts, alternatives)
        usable = any(reference.get(field) for field in ("safe_title", "app_name", "publisher_name"))
    proof = {"ipad_target": dict(target), "source_witnesses": witnesses}
    if sender_binding:
        proof["sender_binding"] = sender_binding
    if conflicts:
        proof["field_conflicts"] = conflicts
        diagnostics[mid] = {"field_conflicts": conflicts, "sources": [
            {"account_id": w["account_id"], "snapshot_id": w["snapshot_id"]} for w in witnesses
        ]}
    if alternatives:
        proof["display_alternatives"] = alternatives
    if not usable:
        if withheld is not None and alternatives:
            withheld[mid] = proof
        return None, False
    return {"sender_id": sender, "subtype": subtype, "projection": merged, "proof": proof}, False


def _shard_matches(db, table, server_ids):
    """Find matching native locators in bounded indexed batches without loading other bodies."""
    matches = defaultdict(list)
    for chunk in batched(sorted(server_ids), 256):
        parameters = ",".join("?" for _ in chunk)
        for local, server in db.execute(
            f'SELECT local_id,server_id FROM "{table}" WHERE server_id IN ({parameters})', chunk,
        ):
            matches[server].append(local)
    return matches


def _collect_shard(root, history, owner, db, peers, results, conflicts, counts, *, allow_clock=False, disagreements=None):
    context = native.prepare_source_context(owner, db)
    binding_hash = None
    for scope, targets in peers.items():
        peer = scope.peer_id
        table = native._table(peer)
        if table not in context.tables:
            counts["scope_absent_in_shard"] += 1
            continue
        by_server = defaultdict(list)
        for mid, target in targets:
            by_server[int(target["server_id"])].append((mid, target))
        matches = _shard_matches(db.connection, table, by_server)
        if not matches:
            continue
        if allow_clock:
            for server, local_ids in matches.items():
                for mid, _ in by_server[server]:
                    counts[("mac_event_hits", owner, mid)] += len(local_ids)
        try:
            peer_row = native.bank._checked_name_row(context.peer_rows.get(peer), expected_user=peer)
        except ValueError:
            counts["unverified_peer"] += 1
            continue
        if binding_hash is None:
            try:
                binding = native._global_binding(
                    root, db.connection, history, scope, {**db.source, "table": table},
                    db.account_directory, context.names, context.peer_rows, context.tables, lambda: None,
                )
            except SourceAccountBindingUnavailable:
                counts["unverified_account_binding"] += 1
                continue
            binding_hash = _sha(binding)
        for server, local_ids in matches.items():
            selected = by_server[server]
            if len(local_ids) != 1:
                conflicts.update(mid for mid, _ in selected)
                counts["conflicting_duplicate_server_id"] += len(selected)
                continue
            row = native._native_rows(db.connection, table, local_id=local_ids[0]).fetchone()
            clock_candidates = set()
            for mid, target in selected:
                delta = row["create_time"] - target["unix_timestamp"]
                wrong_type = row["local_type"] & 0xFFFFFFFF != target["message_type"]
                if delta or wrong_type:
                    counts["conflicting_time_or_type"] += 1
                    if delta:
                        counts["conflicting_source_clock"] += 1
                        counts["source_clock_delta_" + (str(delta) if abs(delta) <= 3 else "outside_observed_range")] += 1
                    if wrong_type:
                        counts["conflicting_message_type"] += 1
                    if disagreements is not None:
                        body = row["message_content"]
                        evidence = {"account_id": owner, "peer_id": peer, "server_id": server,
                                    "table": table, "local_id": row["local_id"], "unix_timestamp": row["create_time"],
                                    "local_type": row["local_type"], "delta_seconds": delta,
                                    "peer_row_sha256": _sha(peer_row), "account_binding_sha256": binding_hash,
                                    **{k: db.source[k] for k in ("source_id", "snapshot_id", "main_sha256", "wal_sha256")}}
                        if isinstance(body, (bytes, str)):
                            evidence["content_sha256"] = hashlib.sha256(body.encode() if isinstance(body, str) else body).hexdigest()
                        disagreements.setdefault(mid, []).append(evidence)
                    own_outgoing = scope.account_id == target["account_id"] and target["direction"] == "sent"
                    if (allow_clock and not wrong_type and 0 < abs(delta) <= 3 and (scope.kind == "group" or own_outgoing)
                            and row["local_type"] == (57 << 32 | 49)):
                        clock_candidates.add(mid)
                    else:
                        conflicts.add(mid)
            message, issue = native._project_native_row(row, context.names, scope)
            if issue:
                counts[issue] += 1
                continue
            for mid, target in selected:
                try:
                    _match(target, scope, message, check_clock=mid not in clock_candidates)
                except ValueError:
                    conflicts.add(mid)
                    counts["conflicting_native_identity"] += 1
            try:
                display = _projection(message, row["message_content"], row["compression_marker"])
            except ValueError:
                conflicts.update(mid for mid, _ in selected)
                counts["conflicting_native_payload"] += len(selected)
                continue
            if display is None:
                counts["no_supported_display"] += len(selected)
                continue
            projection, share_target = display
            proof = {
                "account_id": owner, "peer_id": peer, "server_id": message["server_id"],
                "unix_timestamp": message["create_time"], "local_id": message["local_id"], "table": table,
                "direction": message["direction"], "local_type": message["local_type"], "sender_id": message["sender_id"],
                "content_sha256": message["content_sha256"], "sender_row_sha256": message["sender_proof"]["row_sha256"],
                "peer_row_sha256": _sha(peer_row), "account_binding_sha256": binding_hash,
                "projection_sha256": _sha(projection),
                **({"public_share_target": share_target} if share_target else {}),
                **{k: db.source[k] for k in ("source_id", "snapshot_id", "main_sha256", "wal_sha256", "database_relative_path")},
            }
            for mid, target in selected:
                if mid in conflicts:
                    continue
                results.setdefault(mid, []).append(({
                    "sender_id": message["sender_id"], "local_type": message["local_type"],
                }, projection, proof))
    return context



def _read_ipad_targets(ipad_path, backup, candidates):
    if not candidates:
        return {}
    manifest_sha = digest(backup / "Manifest.db")
    rows = {}
    with closing(readonly(ipad_path)) as db:
        db.row_factory = sqlite3.Row
        for chunk in batched(candidates, 256):
            placeholders = ",".join("?" for _ in chunk)
            for row in db.execute(f"SELECT * FROM messages WHERE id IN ({placeholders})", chunk):
                if json.loads(row["provenance"])["ipad_supplement"]["manifest_sha256"] == manifest_sha:
                    rows[row["id"]] = dict(row)
    return read_ipad_witnesses(backup, rows, expected_manifest_sha256=manifest_sha, allow_unmatched=True) if rows else {}


def _verified_owner_scope(target, ipad, owner, history_peers, partition_verified):
    if not ipad or not partition_verified or owner != target["account_id"] or target["peer_id"] in history_peers:
        return None
    if (ipad["epoch"] != target["unix_timestamp"]
            or any(ipad[key] != target[key] for key in
                   ("account_id", "peer_id", "server_id", "local_id", "direction", "message_type"))):
        return None
    partition = "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
    peer = target["peer_id"]
    return native.ConversationScope("wechat:" + _identifier(partition, peer), owner, peer,
                                    "group" if peer.endswith(("@chatroom", "@im.chatroom")) else "direct")


def _source_lf_examples(root, db, context, scope, witness, target_server):
    """Use the published native bank only for discovery. Reread every example in this authenticated shard."""
    bank = wechat_archive_path(root).with_name("macos_recovery.sqlite3")
    if not bank.is_file():
        return []
    with closing(readonly(bank)) as archive:
        ids = {int(server) for server, in archive.execute(
            "SELECT e.server_id FROM messages m INDEXED BY message_conversation_time "
            "CROSS JOIN event_keys e ON e.message_id=m.id WHERE m.conversation_id=? AND e.account_id=? "
            "AND e.peer_id=? AND e.server_id<>? AND substr(m.text,1,1)=char(10) "
            "AND json_extract(m.provenance,'$.macos_recovery.source_id')=? "
            "AND json_extract(m.provenance,'$.appmsg_subtype')=57 ORDER BY m.time_sort DESC LIMIT 32",
            (scope.session_id, scope.account_id, scope.peer_id, str(target_server), witness["source_id"]),
        ) if str(server).isdecimal() and 0 < int(server) < 2**63}
    events = []
    for server, local in _shard_matches(db.connection, witness["table"], ids).items():
        if len(local) != 1:
            continue
        row = native._native_rows(db.connection, witness["table"], local_id=local[0]).fetchone()
        msg, issue = native._project_native_row(row, context.names, scope)
        if issue or msg["local_type"] != (57 << 32 | 49) or str(server) != msg["server_id"]:
            continue
        parts = msg.get("native_text", {}).get("text_components", ())
        replies = [p["text"] for p in parts if p.get("kind") == "reply_text"]
        if len(replies) != 1 or not replies[0].startswith("\n") or replies[0].startswith("\n\n"):
            continue
        events.append({"server_id": str(server), "unix_timestamp": msg["create_time"], "sender_id": msg["sender_id"],
                       "reply_text": replies[0], "local_id": msg["local_id"], "content_sha256": msg["content_sha256"],
                       "sender_row_sha256": msg["sender_proof"]["row_sha256"]})
    return events


def _independent_lf_examples(root, backup, db, context, scopes, ipads, observations):
    from scripts.wechat_ipad_card_witness import matching_leading_lf_anchors

    proved = {}
    for mid, samples in observations.items():
        ipad = ipads.get(mid)
        if not ipad or ipad["direction"] != "received" or not ipad["peer_id"].endswith(("@chatroom", "@im.chatroom")):
            continue
        for _, projection, witness in samples:
            index = ipad.get("indexed_display_text")
            replies = [r["text"] for r in projection.get("text_components", ()) if r["kind"] == "reply_text"]
            if (witness["account_id"] == ipad["account_id"] or witness["unix_timestamp"] != ipad["epoch"]
                    or not index or replies != ["\n"+index] or index.startswith("\n")):
                continue
            try:
                events = _source_lf_examples(root, db, context, scopes[ipad["peer_id"]], witness, ipad["server_id"])
            except (OSError, sqlite3.DatabaseError):
                # Discovery of a separate example is optional for every other authenticated observation.
                continue
            if not events:
                continue
            try:
                verified = matching_leading_lf_anchors(backup, owner=ipad["account_id"], peer=ipad["peer_id"],
                                                      mac_events=events, expected_manifest_sha256=ipad["manifest_sha256"])
            except (OSError, sqlite3.DatabaseError) as exc:
                raise ValueError("The Finder inputs could not be revalidated for the independent example.") from exc
            for event in events:
                fid = event["server_id"]
                if fid in verified and fid != ipad["server_id"]:
                    proved[mid, witness["source_id"], witness["snapshot_id"]] = {
                        "mac": {**event, "source_id": witness["source_id"], "snapshot_id": witness["snapshot_id"],
                                "account_id": witness["account_id"], "peer_id": witness["peer_id"], "table": witness["table"],
                                "account_binding_sha256": witness["account_binding_sha256"]},
                        "ipad": verified[fid],
                    }
                    break
    return proved


def _read_shard(root, history, owner, reference, peers, results, conflicts, counts, *, allow_clock=False, disagreements=None,
                backup=None, ipads=None, lf_examples=None):
    shard_results, shard_conflicts, shard_counts, shard_disagreements = {}, set(), Counter(), {}
    try:
        with closing(read_database(reference)) as db:
            context = _collect_shard(root, history, owner, db, peers, shard_results, shard_conflicts, shard_counts,
                                     allow_clock=allow_clock, disagreements=shard_disagreements)
            if backup and ipads and lf_examples is not None:
                scopes = {scope.peer_id: scope for scope in peers}
                lf_examples.update(_independent_lf_examples(root, backup, db, context, scopes, ipads, shard_results))
    except (OSError, sqlite3.DatabaseError, RefreshError, RecoveryError) as error:
        counts["unavailable_shards"] += 1
        if allow_clock:
            counts[("partial_mac_scope", owner)] += 1
        if isinstance(error, SourceSnapshotChanged):
            counts["changed_shards"] += 1
        return
    counts.update(shard_counts)
    counts["registered_shards_read"] += 1
    conflicts.update(shard_conflicts)
    for mid, samples in shard_results.items():
        results.setdefault(mid, []).extend(samples)
    if disagreements is not None:
        for mid, proofs in shard_disagreements.items():
            disagreements.setdefault(mid, []).extend(proofs)


def _clock_anchor_key(target, witness):
    return (target["account_id"], target["peer_id"], witness["account_id"], witness["source_id"], witness["snapshot_id"])


def _same_clock_anchors(bound, ipads, observations, conflicts, hits):
    anchors = defaultdict(list)
    for mid, samples in observations.items():
        target, ipad = bound[mid], ipads.get(mid)
        if not ipad or mid in conflicts or len({m["sender_id"] for m, _, _ in samples}) != 1:
            continue
        for msg, projection, witness in samples:
            if (msg["local_type"] != (57 << 32 | 49) or witness["unix_timestamp"] != target["unix_timestamp"]
                    or not witness["sender_row_sha256"] or hits.get((witness["account_id"], mid)) != 1):
                continue
            direct = not target["peer_id"].endswith(("@chatroom", "@im.chatroom"))
            if direct and (witness["account_id"] != target["account_id"] or
                           msg["sender_id"] != (target["account_id"] if target["direction"] == "sent" else target["peer_id"])):
                continue
            role = _indexed_reply(ipad, projection)
            if role:
                anchors[_clock_anchor_key(target, witness)].append({
                    "ipad_message_id": mid, "server_id": target["server_id"], "unix_timestamp": target["unix_timestamp"],
                    "ipad_native": ipad["sources"]["native"], "ipad_fts": ipad["sources"]["fts"],
                    "mac_local_id": witness["local_id"], "mac_table": witness["table"],
                    "mac_content_sha256": witness["content_sha256"], "mac_sender_row_sha256": witness["sender_row_sha256"],
                    "native_reply_sha256": role["native_text_sha256"], "representation": role["representation"],
                })
    return anchors


def _nearby_anchors(target, witness, anchors):
    clock = target["unix_timestamp"]
    ordered = sorted((a for a in anchors.get(_clock_anchor_key(target, witness), ())
                      if a["server_id"] != target["server_id"] and abs(a["unix_timestamp"]-clock) <= 2*86400),
                     key=lambda a: (abs(a["unix_timestamp"]-clock), a["server_id"]))
    nearest = {}
    for item in ordered:
        nearest.setdefault(item["server_id"], item)
        if len(nearest) == 2:
            return list(nearest.values())
    return []


def _clock_binding(mid, target, ipad, sample, finder_unique, hits, anchors):
    message, projection, witness = sample
    direct = not target["peer_id"].endswith(("@chatroom", "@im.chatroom"))
    if direct and not (witness["account_id"] == target["account_id"] == message["sender_id"] == target.get("expected_sender_id")
                       and target["direction"] == witness["direction"] == "sent"):
        return None
    if not (finder_unique and ipad
            and message["local_type"] == (57 << 32 | 49) and message["sender_id"] and witness["sender_row_sha256"]
            and hits.get((witness["account_id"], mid)) == 1
            and (message["sender_id"] == target["account_id"]) == (target["direction"] == "sent")
            and (message["sender_id"] == witness["account_id"]) == (witness["direction"] == "sent")
            and str(witness["server_id"]) == target["server_id"] and witness["peer_id"] == target["peer_id"]):
        return None
    delta = witness["unix_timestamp"] - target["unix_timestamp"]
    role = _indexed_reply(ipad, projection)
    if not 0 < abs(delta) <= 3 or not role:
        return None
    clock = target["unix_timestamp"]
    nearest = _nearby_anchors(target, witness, anchors)
    if not nearest:
        return None
    return {"basis": ("unique_own_direct_server_id_with_independent_reply_and_anchors" if direct else
                      "unique_group_server_id_with_independent_reply_and_anchors"),
            "mac_unix_timestamp": witness["unix_timestamp"], "ipad_unix_timestamp": clock, "delta_seconds": delta,
            "sender_id": message["sender_id"],
            "matched_role": "reply_text", "unicode_version": unicodedata.unidata_version, **role,
            "indexed_text": ipad["indexed_display_text"], "ipad_fts": ipad["sources"]["fts"],
            "finder_unique": finder_unique, "mac_registered_occurrences": 1,
            ("conversation_anchors" if direct else "group_anchors"): nearest}


def _alternate_index_observation(mid, target, ipad, sample, hits, anchors, lf_examples=None):
    message, projection, witness = sample
    if not (ipad and ipad["app_subtype"] == 57 and target["direction"] == "received"
            and not target.get("expected_sender_id") and target["peer_id"].endswith(("@chatroom", "@im.chatroom"))
            and witness["account_id"] != target["account_id"] and message["sender_id"] != target["account_id"]
            and message["local_type"] == (57 << 32 | 49) and projection.get("kind") == "quoted_reply"
            and witness["peer_id"] == target["peer_id"] and str(witness["server_id"]) == target["server_id"]
            and witness["unix_timestamp"] == target["unix_timestamp"] and witness["sender_row_sha256"]
            and (message["sender_id"] == witness["account_id"]) == (witness["direction"] == "sent")
            and hits.get((witness["account_id"], mid)) == 1):
        return None
    indexed = ipad.get("indexed_display_text")
    fts = ipad["sources"].get("fts")
    if not indexed or not fts or hashlib.sha256(indexed.encode()).hexdigest() != fts["text_sha256"]:
        return None
    replies = [r["text"] for r in projection["text_components"] if r["kind"] == "reply_text"]
    if len(replies) != 1 or _indexed_reply(ipad, projection):
        return None
    nearby = _nearby_anchors(target, witness, anchors)
    if not nearby:
        return None
    role = simplified_index_reply(replies[0], indexed)
    lf = (lf_examples or {}).get((mid, witness["source_id"], witness["snapshot_id"]))
    if lf and not indexed.startswith("\n") and replies[0] == "\n" + indexed:
        role = {"representation": "omit_one_initial_lf", "matched_role": "reply_text",
                "native_text": replies[0], "native_text_sha256": hashlib.sha256(replies[0].encode()).hexdigest(),
                "indexed_text": indexed, "indexed_text_sha256": fts["text_sha256"], "independent_example": lf}
    if role:
        return {"basis": "unique_same_clock_group_event_with_independent_index_and_anchors", "role": role,
                "ipad_fts": fts, "sender_id": message["sender_id"], "mac_registered_occurrences": 1,
                "group_anchors": nearby}
    return None


def _verify_source_clocks(backup, bound, ipads, results, conflicts, counts, lf_examples):
    partial = set()
    hits = {}
    for key in list(counts):
        if not isinstance(key, tuple):
            continue
        value = counts.pop(key)
        if key[0] == "partial_mac_scope":
            partial.add(key[1])
        elif key[0] == "mac_event_hits":
            hits[key[1:]] = value
    for key in list(hits):
        if key[0] in partial:
            del hits[key]
    candidates = {mid for mid, samples in results.items() if mid not in conflicts
                  and any(w["unix_timestamp"] != bound[mid]["unix_timestamp"] for _, _, w in samples)}
    from scripts.wechat_ipad_card_witness import unique_group_events

    anchors = _same_clock_anchors(bound, ipads, results, conflicts, hits)
    alternates = {}
    for mid, samples in results.items():
        if mid in conflicts or len({m["sender_id"] for m, _, _ in samples}) != 1:
            continue
        for index, sample in enumerate(samples):
            proof = _alternate_index_observation(mid, bound[mid], ipads.get(mid), sample, hits, anchors, lf_examples)
            if proof:
                alternates[mid, index] = proof
    requested = {mid: ipads[mid] for mid in sorted(candidates | {mid for mid, _ in alternates}) if mid in ipads}
    unique = {}
    if requested:
        manifest_sha = next(iter(requested.values()))["manifest_sha256"]
        shard_pins = {p["sources"]["native"]["path"]: p["sources"]["native"]["sha256"] for p in ipads.values()}
        unique = unique_group_events(backup, requested, expected_manifest_sha256=manifest_sha, expected_shards=shard_pins,
                                     allow_own_direct=True)
    for (mid, index), proof in alternates.items():
        if mid in unique:
            m, projection, witness = results[mid][index]
            results[mid][index] = m, projection, {**witness, "index_representation_binding": {
                **proof, "finder_unique": unique[mid],
            }}
            counts["verified_alternate_index_witnesses"] += 1
    for mid in candidates:
        target, approved = bound[mid], []
        if len({m["sender_id"] for m, _, _ in results[mid]}) != 1:
            conflicts.add(mid)
            continue
        for sample in results[mid]:
            msg, projection, witness = sample
            if witness["unix_timestamp"] == target["unix_timestamp"]:
                approved.append(sample)
                continue
            proof = _clock_binding(mid, target, ipads.get(mid), sample, unique.get(mid), hits, anchors)
            if proof is None:
                counts["unconfirmed_clock_witnesses"] += 1
            else:
                approved.append((msg, projection, {**witness, "event_clock_binding": proof}))
                counts["accepted_clock_witnesses"] += 1
        if approved:
            results[mid] = approved
        else:
            conflicts.add(mid)


def collect_mac_witnesses(root, targets, *, registry=None, source_names=None, diagnostics=None, withheld=None,
                          ipad_backup=None, corroborating_accounts=()):
    """Return proven fields by iPad ID. Optional diagnostics receive content-free counts."""
    history_path = wechat_archive_path(root).absolute()
    ipad_path = history_path.with_name("ipad_supplement.sqlite3")
    baseline = {path: identity(path, database=True) for path in (history_path, ipad_path)}
    bound = load_targets(root, targets, allow_unmatched=True)
    counts = Counter(requested=len(targets), no_generic_ipad_row=len(targets)-len(bound))
    conflicts = set()
    for mid, pinned in bound.items():
        supplied = targets[mid]
        for key, actual in pinned.items():
            if key == "expected_sender_id":
                if supplied.get(key) and supplied[key] != actual:
                    conflicts.add(mid)
            elif (str(supplied.get(key)) if key == "server_id" else supplied.get(key)) != actual:
                conflicts.add(mid)
    owners = {target["account_id"] for target in bound.values()}
    corroborators = set(corroborating_accounts) | set(source_names or {})
    registry = registry if registry is not None else KeyRegistry()
    results, disagreements, lf_examples = {}, {}, {}
    ipads = _read_ipad_targets(ipad_path, Path(ipad_backup), bound.keys() - conflicts) if ipad_backup else {}
    with closing(readonly(history_path)) as history:
        history.row_factory = sqlite3.Row
        for owner in sorted(owners | corroborators):
            partition = "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
            scopes = {peer: native.ConversationScope(sid, owner, peer, kind) for sid, peer, kind in history.execute(
                "SELECT c.id,c.peer_id,c.kind FROM conversations c JOIN partitions p ON c.partition_id=p.id "
                "WHERE p.id=? AND p.account_id=? AND p.identity_status='Verified archive ID' "
                "AND c.account_key=? AND c.account_key=p.account_key", (partition, owner, "account:"+owner),
            ) if peer and sid == "wechat:"+_identifier(partition, peer)
                      and kind == ("group" if peer.endswith(("@chatroom", "@im.chatroom")) else "direct")}
            history_peers = {r[0] for r in history.execute(
                "SELECT peer_id FROM conversations WHERE partition_id=? OR account_key=?", (partition, "account:" + owner),
            )}
            partition_verified = history.execute(
                "SELECT 1 FROM partitions WHERE id=? AND account_id=? AND account_key=? AND identity_status='Verified archive ID'",
                (partition, owner, "account:" + owner),
            ).fetchone() is not None
            peers = defaultdict(list)
            for mid, target in bound.items():
                if mid in conflicts:
                    continue
                scope = scopes.get(target["peer_id"])
                if scope is None:
                    scope = _verified_owner_scope(target, ipads.get(mid), owner, history_peers, partition_verified)
                    if scope is None:
                        counts["scope_absent_in_archive"] += 1
                        continue
                    counts["verified_new_ipad_scope_targets"] += 1
                if target["account_id"] == owner or owner in corroborators and scope.kind == "group":
                    peers[scope].append((mid, target))
            if not peers:
                continue
            try:
                refs = registry.references(owner, load_keys=True)
            except (OSError, RefreshError, UnicodeDecodeError, json.JSONDecodeError):
                counts["unavailable_account_registries"] += 1
                continue
            if not refs:
                counts["accounts_without_references"] += 1
            if source_names is not None:
                wanted = set(source_names.get(owner, ()))
                if ipads and wanted != {r.database_path.name for r in refs}:
                    counts[("partial_mac_scope", owner)] += 1
                refs = [r for r in refs if r.database_path.name in wanted]
                counts["unavailable_shards"] += len(wanted - {r.database_path.name for r in refs})
            for ref in refs:
                _read_shard(root, history, owner, ref, peers, results, conflicts, counts, allow_clock=bool(ipads),
                            disagreements=disagreements, backup=ipad_backup, ipads=ipads, lf_examples=lf_examples)
    if ipads:
        for mid, samples in results.items():
            observed = ipads.get(mid)
            if observed and any(m["local_type"] >> 32 != observed["app_subtype"] for m, _, _ in samples):
                conflicts.add(mid)
                counts["conflicting_verified_ipad_subtype"] += 1
        _verify_source_clocks(Path(ipad_backup), bound, ipads, results, conflicts, counts, lf_examples)
    accepted, field_conflicts = {}, {}
    for mid, samples in results.items():
        if mid in conflicts:
            continue
        item, identity_conflict = _combine(mid, bound[mid], samples, field_conflicts, withheld, ipad=ipads.get(mid))
        if identity_conflict:
            conflicts.add(mid)
            counts["conflicting_sender_or_subtype"] += 1
        elif item is not None:
            accepted[mid] = item
            if item["proof"].get("sender_binding"):
                counts["accepted_cross_fts"] += 1
        elif mid in ipads and all(w["account_id"] != bound[mid]["account_id"] for _, _, w in samples):
            counts["unconfirmed_cross_fts"] += 1
    counts.update(accepted=len(accepted), conflicting_targets=len(conflicts), partial_field_conflicts=len(field_conflicts),
                  unmatched=len(targets)-len(conflicts)-len(accepted))
    if diagnostics is not None:
        diagnostics.update(counts)
        if field_conflicts:
            diagnostics["field_conflicts"] = field_conflicts
        if disagreements:
            diagnostics["source_clock_or_type_observations"] = {
                mid: {"ipad_event": bound[mid], "ipad_native": ipads.get(mid, {}).get("sources", {}).get("native"),
                      "ipad_content_sha256": ipads.get(mid, {}).get("raw_sha256"),
                      "observed_sources": receipts} for mid, receipts in sorted(disagreements.items())
            }
    if any(identity(path, database=True) != original for path, original in baseline.items()):
        raise ValueError("The originating iPad or primary archive changed during collection.")
    return accepted


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--target-id", action="append", required=True)
    parser.add_argument("--shard", action="append", metavar="ACCOUNT/FILENAME")
    parser.add_argument("--ipad-backup", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    root = args.store.resolve()
    if args.output.resolve().is_relative_to(root) or args.output.parent.stat().st_mode & 0o077:
        raise ValueError("Select an existing private workstation outside the live store.")
    targets = load_targets(root, args.target_id)
    sources = None
    if args.shard:
        sources = {}
        for shard in args.shard:
            owner, name = shard.split("/", 1)
            if re.fullmatch(r"message_[0-9]+\.db", name) is None:
                raise ValueError("Invalid native shard name.")
            sources.setdefault(owner, []).append(name)
    results = collect_mac_witnesses(root, targets, source_names=sources, ipad_backup=args.ipad_backup)
    write_new(args.output, {"version": VERSION, "targets": results})
    print(json.dumps({"requested": len(targets), "with_display_witness": len(results)}))


if __name__ == "__main__":
    main()
