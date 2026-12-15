"""Refresh the private browser fallback for older group messages from registered Mac sources.

Code version: v1.2.0-codex.0
"""

import argparse
from collections import Counter
from contextlib import closing, ExitStack
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unicodedata

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import wechat_mac_refresh_projection as projection
from app.core import wechat_mac_refresh_source as native
from app.core import wechat_macos_recovery_bank as bank
from app.core import wechat_secondary_completions as completions
from app.core import wechat_sender_overlay as overlay
from app.core.owner_only_files import ensure_owner_only
from app.core.wechat_archive import WechatArchiveRepository, _identifier, wechat_archive_path
from app.core.wechat_browser_snapshot import _cache_storage
from app.core.wechat_mac_resources import _md5_identifier
from app.core.wechat_resource_details import NATIVE_LITERAL_POLICY, project_resource_details
from app.core.wechat_resource_index import _identity, _readonly
from app.core.wechat_resource_sender_evidence import validate_secondary_native_event


def _targets(history, session):
    result = {}
    for row in history.execute(
        "SELECT * FROM temp.sender_candidates WHERE conversation_id=?", (session,)
    ):
        proof = json.loads(row["provenance"])
        key = proof.get("server_id")
        if projection.is_native_server_id(key):
            result[key] = None if key in result else dict(row)
    return result


def _ipad_media_sender(original, proof, event):
    """iPad supplements use separate extraction and timeline identifiers."""
    reference = proof.get("resource_reference")
    owner, peer = event["account_id"], event["peer_id"]
    kind = {3: "image", 34: "audio", 43: "video", 47: "sticker"}.get(proof["message_type"])
    stamp = datetime.fromisoformat(original["timestamp_value"])
    if (
        not kind or not isinstance(reference, dict) or reference.get("kind") != kind
        or reference.get("account_id") != owner or reference.get("peer_id") != peer
        or not overlay.matches_ipad_event(original["id"], owner, peer, proof)
        or original["conversation_id"] != "wechat:" + _identifier("ios-" + _md5_identifier(owner), peer)
        or stamp.tzinfo is None or stamp.timestamp() != event["create_time"]
        or proof["locator"].get("row_id") != original["ordinal"]
    ):
        return None
    header, message = validate_secondary_native_event(event)
    if "account_binding" not in header or message["sender_id"] == owner:
        return None
    proof["native_media_sender_details"] = {
        "source": header["source"], "sender_proof": message["sender_proof"],
        "local_id": message["local_id"], "content_sha256": message["content_sha256"],
    }
    return {
        "sender_id": message["sender_id"], "sender_label": message["sender_id"],
        "provenance": json.dumps(proof, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        "quality_flags": json.dumps([*json.loads(original["quality_flags"]), "authenticated_resource_details_verified"]),
    }


def _project(history, snapshots, conversation, original, event):
    proof = json.loads(original["provenance"])
    if (
        not overlay.eligible(original) or event["direction"] != "received"
        or not event["sender_id"] or event["account_id"] != conversation["account_key"][8:]
        or event["peer_id"] != conversation["peer_id"] or event["session_id"] != original["conversation_id"]
        or event["session_id"] != conversation["id"] or conversation["kind"] != "group"
        or event["server_id"] != str(proof.get("server_id")) or event["create_time"] != proof.get("unix_timestamp")
        or event["local_type"] & 0xFFFFFFFF != proof.get("message_type")
    ):
        return None
    if "ipad_supplement" in proof and proof.get("text_extraction_kind") == "resource_placeholder":
        return _ipad_media_sender(original, proof, event)
    if (proof.get("text_extraction_kind") == "resource_placeholder"
            and (event.get("native_text") or {}).get("text_extraction_kind") == "quoted_reply"):
        completed = completions._complete_resource(original, conversation, [event], snapshots)
        if not completed or completed[1]["clock_skew_seconds"] != 0:
            return None
        edited = completed[0]
    else:
        # Active replies must also agree with the retained secondary witness.
        select_literal = (
            event["local_type"] == 1 and original["text"] != event["text"]
            and (proof.get("locator") or {}).get("text_origin") == "corroborated_recovery_index"
            and unicodedata.normalize("NFKC", original["text"]) == unicodedata.normalize("NFKC", event["text"])
        )
        edited = project_resource_details(
            original, conversation, event, connection=history,
            policy=NATIVE_LITERAL_POLICY if select_literal else None,
        )
    if edited.get("sender_id") != event["sender_id"]:
        return None
    return {key: edited[key] for key in ("sender_id", "sender_label", "text", "provenance", "quality_flags")}


def _binding(root, history, scope, source, ctx):
    """Recheck saved anchor pairs against this shard, even for sparse old sources."""
    db = ctx.database
    owner = scope.account_id
    owner_row = projection._owner_row(ctx.names, owner)
    with _readonly(bank.mac_recovery_bank_path(root)) as stored:
        records = stored.execute(
            "SELECT proof FROM sources WHERE account_id=? AND length(CAST(proof AS BLOB))<=? "
            "AND json_extract(proof,'$.account_binding.account_directory')=? "
            "AND json_extract(proof,'$.source.database_relative_path')=? ORDER BY id LIMIT 32",
            (owner, projection._MAX_STORED_WITNESS_PROOF_BYTES, db.account_directory, source["database_relative_path"]),
        )
        for record, in records:
            prior = json.loads(record)
            bank._account_binding_shape(prior)
            anchors = [
                projection._verified_witness_anchor(
                    db.connection, history, owner, ctx.names, ctx.peer_rows, ctx.tables, coordinate, owner_row,
                )
                for coordinate in prior["account_binding"]["anchors"]
            ]
            if all(anchors):
                return dict(
                    schema_version=2, account_id=owner, account_directory=db.account_directory,
                    owner_proof=projection._name_proof(owner_row), anchors=anchors,
                    source={k: source[k] for k in projection._SOURCE_BINDING_FIELDS},
                )
    raise ValueError("No saved anchor pair could be independently reproduced.")


def _scan(root, sources, owner, db, output, secret, counts):
    history, snapshots = sources
    ctx = projection.prepare_source_context(owner, db)
    binding = None
    for record in history.execute(
        "SELECT * FROM conversations WHERE account_key=? AND kind='group'", ("account:" + owner,)
    ):
        conversation = dict(record)
        session, peer = record["id"], record["peer_id"]
        table = projection._table(peer)
        if table not in ctx.tables or peer not in ctx.peer_rows:
            continue
        targets = _targets(history, session)
        if not targets:
            continue
        scope = projection.ConversationScope(session, owner, peer, "group")
        source = dict(db.source, table=table, account_directory=db.account_directory)
        if binding is None:
            binding = _binding(root, history, scope, source, ctx)
        header = dict(
            schema_version=2, receipt_id="refresh-" + source["snapshot_id"], account_id=owner,
            session_id=session, peer_id=peer, conversation_kind="group", source=source,
            peer_proof=projection._name_proof(ctx.peer_rows[peer]), anchors=[], account_binding=binding,
        )
        bank._binding(history, header)
        bank._validate_account_binding(history, header)
        for raw in projection._native_rows(db.connection, table):
            target = targets.get(str(raw["server_id"]))
            if not target:
                continue
            identifier = target["id"]
            proof = json.loads(target["provenance"])
            # Multiple native observations cannot establish a unique sender here.
            if not output.execute("INSERT OR IGNORE INTO senders(id) VALUES(?)", (identifier,)).rowcount:
                output.execute("UPDATE senders SET projection=NULL,proof=NULL WHERE id=?", (identifier,))
                counts["ambiguous"] += 1
                continue
            if raw["create_time"] != proof["unix_timestamp"] or raw["local_type"] & 0xFFFFFFFF != proof["message_type"]:
                counts["conflict"] += 1
                continue
            original = target
            try:
                msg = projection._project_message(raw, owner, "group", ctx.names, peer_id=peer)
                patch = _project(history, snapshots, conversation, original, {**header, **msg})
            except ValueError as error:
                counts[projection.projection_exclusion_reason(error)] += 1
                continue
            if not patch:
                counts["unresolved"] += 1
                continue
            payload = json.dumps(patch, ensure_ascii=False, separators=(",", ":")).encode()
            if len(payload) > overlay.MAX_BYTES:
                counts["oversized"] += 1
                continue
            output.execute("UPDATE senders SET projection=?,proof=? WHERE id=?",
                           (payload, overlay.seal(secret, original, payload), identifier))
    ctx.require_current(db, owner)


def build(root):
    history_path = wechat_archive_path(root).absolute()
    directory, secret, _ = _cache_storage(history_path.parent / "browser_cache")
    target = directory / overlay.FILENAME
    counts = Counter()
    registry = native.KeyRegistry()
    fd, name = tempfile.mkstemp(dir=directory, suffix=".sqlite3")
    os.close(fd)
    path = Path(name)
    try:
        ensure_owner_only(path)
        with ExitStack() as stack:
            pins = {}

            def connect(database):
                pins[database] = _identity(database)
                return stack.enter_context(_readonly(database))

            history = connect(history_path)
            resources = connect(history_path.with_name("resource_references.sqlite3"))
            repo = WechatArchiveRepository(root)
            for filename in ("secondary_message_completions.sqlite3", "resource_details.sqlite3",
                             "resource_details.json", "macos_recovery.sqlite3", "ipad_supplement.sqlite3",
                             "media_events.sqlite3"):
                database = history_path.with_name(filename)
                if database.exists():
                    pins[database] = _identity(database)
            _, messages, status = repo._timeline_tables(history, pins[history_path], strict=True)
            if status != "ready":
                raise ValueError("A verified timeline is required to match group senders.")
            # Use the selected upstream row, including any quote already completed by the archive.
            history.execute(
                f"CREATE TEMP TABLE sender_candidates AS SELECT * FROM {messages} "
                "WHERE sender_label='Unknown sender' AND direction='received' AND coalesce(sender_id,'')=''"
            )
            history.execute("CREATE INDEX temp.sender_session ON sender_candidates(conversation_id)")
            if any(row[1] == "secondary_completions" for row in history.execute("PRAGMA database_list")):
                history.execute("DELETE FROM temp.sender_candidates WHERE id IN "
                                "(SELECT id FROM secondary_completions.ambiguities)")
            sources = history, completions._snapshot_resolver(history, resources)
            print("Verified timeline ready.", flush=True)
            output = stack.enter_context(closing(sqlite3.connect(path)))
            output.execute("CREATE TABLE senders(id TEXT PRIMARY KEY,projection BLOB,proof BLOB) WITHOUT ROWID")
            for owner, in history.execute(
                "SELECT DISTINCT account_id FROM partitions WHERE identity_status='Verified archive ID'"
            ):
                for reference in registry.references(owner, load_keys=True):
                    with closing(native.read_database_with_retry(reference)) as db:
                        _scan(root, sources, owner, db, output, secret, counts)
                    counts["shards"] += 1
                    print(json.dumps(counts), flush=True)
            output.execute("DELETE FROM senders WHERE projection IS NULL")
            output.commit()
            counts["matched"] = output.execute("SELECT count(*) FROM senders").fetchone()[0]
            if not counts["matched"] or output.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("No complete verified sender index.")
        if any(_identity(p) != pin for p, pin in pins.items()):
            raise ValueError("An input changed while matching senders.")
        os.replace(path, target)
    finally:
        path.unlink(missing_ok=True)
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-store", type=Path, required=True)
    print(json.dumps(build(parser.parse_args().local_store)))
