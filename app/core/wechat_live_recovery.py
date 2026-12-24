"""Supplement missing Live locators from identical authenticated native payloads.

Code version: v1.0.1-codex.0
"""

from collections import defaultdict
from contextlib import closing
import hashlib
import json
import re
import sqlite3

from .wechat_archive import wechat_archive_path
from .wechat_live_media import _recalled_candidate, _reference, add_media_locator
from .wechat_live_store import _database_generation, _path, _reader_uri, live_resource_reference, media_event
from .wechat_mac_refresh_projection import _table, prepare_source_context
from .wechat_mac_refresh_source import (
    KeyRegistry, RefreshError, matches_native_account_directory, read_database_with_retry, verify_media_snapshot,
)


def _target(db, notice, *, owner):
    row = _recalled_candidate(db, notice, owner=owner)
    if not row or not row["sender_id"]:
        return None
    event = media_event(db, row)
    if not event:
        return None
    proof = json.loads(event["provenance"])
    ref = live_resource_reference(event, proof, row["account"], row["peer"])
    typ = proof["message_type"]
    if (not ref or ref.get("checksum_md5") or typ not in (34, 47, 49)
            or typ == 49 and ref.get("app_subtype") != "6" or ref.get("variant", "original") != "original"):
        return None
    digest = proof["live_capture"].get("content_sha256")
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        return None
    local_type = (6 << 32) | 49 if typ == 49 else typ
    return row, (row["peer"], row["sender_id"], local_type, digest)


def _corroborate(snapshot, reference, targets):
    source = snapshot.source
    verify_media_snapshot(snapshot, reference, "Name2Id")
    context = prepare_source_context(reference.account_id, snapshot)
    db = snapshot.connection
    found = {}
    for peer in sorted({key[0] for key in targets}):
        table = _table(peer)
        if table not in context.tables or peer not in context.peer_rows:
            continue
        columns = {row[1].lower() for row in db.execute(f"PRAGMA table_info({table})")}
        marker = "WCDB_CT_message_content" if "wcdb_ct_message_content" in columns else "NULL"
        for row in db.execute(
            f"SELECT local_id,local_type,real_sender_id,message_content,{marker} AS compression_marker "
            f"FROM {table} WHERE local_type IN (34,47,?) AND length(CAST(message_content AS BLOB)) BETWEEN 1 AND ? "
            "ORDER BY local_id", ((6 << 32) | 49, 256 * 1024),
        ):
            sender = context.names.get(row["real_sender_id"], {}).get("user_name")
            raw = row["message_content"]
            if not sender or not isinstance(raw, (bytes, str)):
                continue
            digest = hashlib.sha256(raw.encode() if isinstance(raw, str) else raw).hexdigest()
            key = (peer, sender, row["local_type"], digest)
            if key not in targets:
                continue
            for original, notice_id in targets[key]:
                proof = json.loads(original["provenance"])
                resource = proof["resource_reference"]
                add_media_locator(row, dict(local_type=row["local_type"], sender_id=sender, resource=resource))
                checksum = resource.get("checksum_md5")
                if not checksum or not _reference(dict(original, provenance=json.dumps(proof))):
                    continue
                found.setdefault(original["id"], {}).setdefault(
                    checksum, (notice_id, key, source["snapshot_id"], reference.relative_path,
                               row["local_id"], snapshot.wal_tail_status),
                )
    context.require_current(snapshot, reference.account_id)
    return found


def _apply(db, path, generation, owner, results):
    with db:
        db.execute("BEGIN IMMEDIATE")
        if _database_generation(path) != generation:
            raise ValueError("The Live database changed during media recovery.")
        db.execute(
            "CREATE TABLE IF NOT EXISTS media_locator_evidence("
            "event_id TEXT PRIMARY KEY, notice_id TEXT NOT NULL, checksum_md5 TEXT NOT NULL,"
            "content_sha256 TEXT NOT NULL, snapshot_id TEXT NOT NULL, shard TEXT NOT NULL,"
            "source_local_id INTEGER NOT NULL, wal_tail_status TEXT NOT NULL) WITHOUT ROWID"
        )
        added = 0
        for event_id, matches in results.items():
            if len(matches) != 1:
                continue
            checksum, (notice_id, key, snapshot, shard, local_id, tail) = next(iter(matches.items()))
            notice = db.execute(
                "SELECT * FROM events WHERE id=? AND account=? AND ordinal%2=1", (notice_id, owner),
            ).fetchone()
            target = _target(db, notice, owner=owner) if notice else None
            if not target or target[0]["id"] != event_id or target[1] != key:
                continue
            db.execute("INSERT INTO media_locators VALUES(?,?)", (event_id, checksum))
            db.execute(
                "INSERT INTO media_locator_evidence VALUES(?,?,?,?,?,?,?,?)",
                (event_id, notice_id, checksum, key[3], snapshot, shard, local_id, tail),
            )
            added += 1
        return added


def recover_media_locators(root, owner, *, apply=False, through_sequence=None):
    """Scan configured committed rows on demand. Use partial snapshots only for positive matches."""
    path = _path(wechat_archive_path(root))
    generation = _database_generation(path)
    uri = _reader_uri(path)
    refs = KeyRegistry().references(owner, load_keys=True)
    if (not uri or not refs or len({r.account_directory for r in refs}) != 1
            or not matches_native_account_directory(owner, refs[0].account_directory)
            or any(r.account_id != owner for r in refs)):
        raise RefreshError("Recovery requires one verified Live account.")
    if apply:
        uri = path.absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        targets = defaultdict(list)
        for notice in db.execute(
            "SELECT * FROM events INDEXED BY live_recall_notices WHERE account=? AND ordinal%2=1 "
            "AND (? IS NULL OR sequence<=?)", (owner, through_sequence, through_sequence),
        ):
            if target := _target(db, notice, owner=owner):
                original, key = target
                targets[key].append((original, notice["id"]))
        matches = defaultdict(dict)
        verified = partial = unavailable = 0
        if targets:
            for reference in refs:
                try:
                    with closing(read_database_with_retry(reference)) as snapshot:
                        found = _corroborate(snapshot, reference, targets)
                        verified += 1
                        partial += int(snapshot.partial)
                except (OSError, RefreshError, sqlite3.Error):
                    unavailable += 1
                    continue
                for event, values in found.items():
                    matches[event].update(values)
        unique = sum(len(values) == 1 for values in matches.values())
        added = _apply(db, path, generation, owner, matches) if apply and unique else 0
        return dict(verified_shards=verified, partial_shards=partial, unavailable_shards=unavailable,
                    eligible=sum(map(len, targets.values())), matched=unique, added=added)
