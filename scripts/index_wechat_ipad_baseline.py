"""Index known native event identities and signed session counts for additive iPad review.

Code version: v1.0.0-codex.0
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
import hashlib
import json
from multiprocessing import get_context
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import wechat_browser_snapshot as snapshot
from app.core.storage import wechat_summary_read as summary
from app.core.wechat_archive import WechatArchiveRepository
from app.core.wechat_completion_json_codec import decode_json_cell
from app.core.wechat_macos_recovery_bank import _SIGNATURE_FIELDS, _APP_LABEL_FIELDS
from app.core.wechat_resource_details import COLUMNS, row_sha256
from app.core.wechat_resource_index import _LABELS, _positive_id

VERSION = "v1.0.0-codex.0"
STORES = (
    "history",
    "macos_recovery",
    "resource_references",
    "resource_revalidated",
    "media_events",
    "secondary_message_completions",
)
EVENT_SCHEMA = """(account_id TEXT NOT NULL, peer_id TEXT NOT NULL, server_id TEXT NOT NULL,
clock INTEGER, native_type INTEGER, direction TEXT NOT NULL, message_id TEXT NOT NULL,
store TEXT NOT NULL, quality TEXT NOT NULL, text_sha256 TEXT, conversation_id TEXT NOT NULL,
row_sha256 TEXT)"""
INSERT = "INSERT INTO existing_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"
EVIDENCE = INSERT.replace("existing_events", "evidence")
HASH_PEER = re.compile(r"(?:Chat_)?([a-f0-9]{32})")
LABELS = frozenset(_LABELS.values())


def readonly(path):
    for suffix in ("-wal", "-shm", "-journal"):
        if path.with_name(path.name + suffix).exists():
            raise ValueError(f"An immutable input has a SQLite sidecar: {path.name}")
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


def write_db(path):
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA synchronous=OFF")
    connection.execute("PRAGMA journal_mode=OFF")
    connection.execute("PRAGMA temp_store=FILE")
    connection.execute("PRAGMA cache_size=-49152")
    return connection


def pin_inputs(root):
    return summary.account_summary_pin(root)


def signed_sessions(root, output):
    repository = WechatArchiveRepository(root)
    directory = repository.path.parent / "browser_cache"
    key, _ = snapshot._read_signing_key(directory / "signing.key")
    manifest = summary._read(directory, summary.MANIFEST, key)
    pin = manifest["pin"]
    # Preserve the exact signed pre-change reader snapshot even when the new reader is under development.
    current = pin_inputs(root)
    if (
        pin["inputs"] != current["inputs"]
        or pin["version"] != current["version"]
        or manifest["resource_status"] != "ready"
    ):
        raise ValueError("The effective summary is stale or incomplete.")
    output.execute("""CREATE TABLE baseline_sessions(account_key TEXT, conversation_id TEXT,
                   message_count INTEGER, first_sort REAL, last_sort REAL, PRIMARY KEY(account_key,conversation_id))""")
    scopes = {}
    for account in manifest["accounts"]:
        shard = summary._read(directory, summary._account_filename(account), key)
        if shard["pin"] != pin or shard["account"] != account:
            raise ValueError(
                "An account summary lost its authenticated input boundary."
            )
        rows = shard["rows"]
        if not all(snapshot._valid_row(row) and row[2] == account for row in rows):
            raise ValueError("An authenticated conversation row has an invalid scope.")
        deltas = summary._count_deltas(repository, rows)
        for row in rows:
            scopes[row[0]] = (row[2].removeprefix("account:"), row[3] or "", row[1])
        output.executemany(
            "INSERT INTO baseline_sessions VALUES(?,?,?,?,?)",
            ((account, r[0], r[6] - deltas.get(r[0], 0), r[7], r[8]) for r in rows),
        )
    return pin, scopes


def resolved_peer(account, peer, locator, hashes):
    match = HASH_PEER.fullmatch(peer or "")
    if peer and not match:
        return peer
    table_hash = match or HASH_PEER.fullmatch(locator or "")
    return hashes.get((account, table_hash[1]), "") if table_hash else ""


def row_quality(row, proof, detailed):
    if row["id"] in detailed:
        return "readable"
    if (
        row["text"] not in LABELS
        or proof.get("text_extraction_kind") != "resource_placeholder"
    ):
        return "readable" if row["text"] else "unknown"
    reference = proof.get("resource_reference")
    if (
        not isinstance(reference, dict)
        or _LABELS.get(reference.get("kind")) != row["text"]
    ):
        return "unknown"
    keys = (
        *_SIGNATURE_FIELDS,
        *_APP_LABEL_FIELDS,
        "app_subtype",
        "appmsg_subtype",
        "native_metadata",
        "app_metadata_version",
        "filename",
        "file_extension",
    )
    for container in (proof, proof.get("locator", {}), reference):
        if not isinstance(container, dict) or any(container.get(key) for key in keys):
            return "readable"
    return "placeholder"


def effective_rows(source, store, scopes, hashes, detailed):
    columns = ",".join(COLUMNS)
    for session, (account, peer, _) in scopes.items():
        for row in source.execute(
            f"SELECT {columns} FROM messages WHERE conversation_id=?", (session,)
        ):
            proof = json.loads(decode_json_cell(row["provenance"]))
            locator = proof.get("locator") or {}
            native_peer = resolved_peer(account, peer, locator.get("table"), hashes)
            quality = row_quality(row, proof, detailed)
            sha = None
            if quality == "placeholder":
                logical = dict(row)
                for key in ("provenance", "quality_flags"):
                    logical[key] = decode_json_cell(logical[key])
                sha = row_sha256(logical)
            clock = proof.get("unix_timestamp")
            if type(clock) is not int:
                clock = (
                    int(row["time_sort"])
                    if row["time_sort"] and row["time_sort"].is_integer()
                    else None
                )
            kind = proof.get("message_type")
            yield (
                account,
                native_peer,
                _positive_id(proof.get("server_id")),
                clock,
                kind if type(kind) is int else None,
                row["direction"],
                row["id"],
                store,
                quality,
                hashlib.sha256(row["text"].encode()).hexdigest(),
                session,
                sha,
            )


def evidence_rows(source, store, scopes, hashes, accounts):
    def observation(session, key, clock, kind, direction, target, suffix, locator=None):
        owner, peer, _ = scopes[session]
        return (
            owner,
            resolved_peer(owner, peer, locator, hashes),
            _positive_id(key),
            clock if type(clock) is int else None,
            kind if type(kind) is int else None,
            direction or "unknown",
            target,
            store + suffix,
            "unknown",
            None,
            session,
            None,
        )

    if store == "history":
        for session, (_, _, partition) in scopes.items():
            for target, raw in source.execute(
                """SELECT e.message_id,e.observation FROM message_storage m CROSS JOIN message_evidence e
                INDEXED BY evidence_message WHERE m.conversation_id=? AND e.message_id=m.id AND e.source_id=?""",
                (session, partition),
            ):
                data = json.loads(raw)
                yield observation(
                    session,
                    data.get("server_id"),
                    data.get("unix_timestamp"),
                    data.get("message_type"),
                    data.get("direction"),
                    target,
                    "_evidence",
                    (data.get("locator") or {}).get("table"),
                )
    if store == "macos_recovery":
        for session in scopes:
            for target, key, raw in source.execute(
                "SELECT canonical_id,server_id,proof FROM occurrences WHERE conversation_id=?",
                (session,),
            ):
                data = json.loads(raw)
                yield observation(
                    session,
                    key,
                    data.get("create_time"),
                    data.get("local_type"),
                    data.get("direction"),
                    target,
                    "_evidence",
                )
        for session, gap_id, key in source.execute(
            "SELECT conversation_id,id,server_id FROM gaps"
        ):
            if session in scopes:
                yield observation(session, key, None, None, None, gap_id, "_gap")
    if store == "resource_references":
        for row in source.execute(
            """SELECT c.account_id,c.peer_id,c.chat_table,c.conversation_id,
            o.canonical_id,o.native_metadata FROM native_resource_coverage c CROSS JOIN native_resource_occurrences o
            WHERE c.account_id IN (SELECT value FROM json_each(?))
            AND o.source_snapshot_id=c.source_snapshot_id AND o.database_relative_path=c.database_relative_path
            AND o.database_sha256=c.database_sha256 AND o.chat_table=c.chat_table""",
            (json.dumps(accounts),),
        ):
            owner, peer, table, session, target, raw = row
            data = json.loads(raw)
            yield (
                owner,
                resolved_peer(owner, peer, table, hashes),
                _positive_id(data.get("MesSvrID")),
                data.get("CreateTime"),
                data.get("Type"),
                {0: "sent", 1: "received"}.get(data.get("Des"), "unknown"),
                target,
                store + "_evidence",
                "unknown",
                None,
                session or "",
                None,
            )


def scan_store(job):
    folder, store, path, scopes, hashes, detailed, accounts = job
    with (
        closing(readonly(folder / (store + ".sqlite3"))) as source,
        closing(write_db(path)) as output,
    ):
        source.row_factory = sqlite3.Row
        output.execute("CREATE TABLE existing_events " + EVENT_SCHEMA)
        output.execute("CREATE TABLE evidence " + EVENT_SCHEMA)
        output.executemany(
            INSERT, effective_rows(source, store, scopes, hashes, detailed)
        )
        output.executemany(
            EVIDENCE, evidence_rows(source, store, scopes, hashes, accounts)
        )
        output.commit()
        counts = [
            output.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("existing_events", "evidence")
        ]
        print(
            f"{store}: {counts[0]:,} retained representations, {counts[1]:,} observations",
            flush=True,
        )
    return str(path)


def build(root, work, accounts, workers):
    root = root.resolve()
    work = work.resolve()
    folder = root / "messaging/wechat"
    if work.is_relative_to(root) or not accounts:
        raise ValueError(
            "Choose a separate workstation and at least one explicit account."
        )
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    final = work / "existing-events.sqlite3"
    if final.exists():
        raise FileExistsError(final)
    with tempfile.TemporaryDirectory(prefix=".baseline-", dir=work) as tmp:
        tmp = Path(tmp)
        db = tmp / "baseline.sqlite3"
        with closing(write_db(db)) as out:
            out.execute(
                "CREATE TABLE index_info(key TEXT PRIMARY KEY,value TEXT NOT NULL)"
            )
            pin, all_scopes = signed_sessions(root, out)
            scopes = {k: v for k, v in all_scopes.items() if v[0] in accounts}
            if {v[0] for v in scopes.values()} != set(accounts):
                raise ValueError(
                    "A selected owner has no authenticated conversation scope."
                )
            by_hash = defaultdict(set)
            for owner, peer, _ in scopes.values():
                if peer and not HASH_PEER.fullmatch(peer):
                    by_hash[
                        owner,
                        hashlib.md5(peer.encode(), usedforsecurity=False).hexdigest(),
                    ].add(peer)
            hashes = {k: next(iter(v)) for k, v in by_hash.items() if len(v) == 1}
            detailed = set()
            path = folder / "resource_details.sqlite3"
            if path.exists():
                with closing(readonly(path)) as details:
                    detailed.update(
                        row[0]
                        for row in details.execute("SELECT message_id FROM entries")
                    )
            path = folder / "resource_details.json"
            if path.exists():
                detailed.update(
                    r["message_id"] for r in json.loads(path.read_bytes())["entries"]
                )
            out.execute("CREATE TABLE existing_events " + EVENT_SCHEMA)
            out.commit()
            stores = [s for s in STORES if (folder / (s + ".sqlite3")).exists()]
            jobs = [
                (folder, s, tmp / (s + ".sqlite3"), scopes, hashes, detailed, accounts)
                for s in stores
            ]
            with ProcessPoolExecutor(
                max_workers=workers, mp_context=get_context("spawn")
            ) as pool:
                shards = list(pool.map(scan_store, jobs))
            for path in shards:
                out.execute("ATTACH DATABASE ? AS src", (path,))
                out.execute(
                    "INSERT INTO existing_events SELECT * FROM src.existing_events"
                )
                out.commit()
                out.execute("DETACH src")
            out.execute(
                "CREATE INDEX existing_server ON existing_events(account_id,peer_id,server_id)"
            )
            out.execute(
                "CREATE INDEX existing_clock ON existing_events(account_id,peer_id,clock)"
            )
            for path in shards:
                out.execute("ATTACH DATABASE ? AS src", (path,))
                out.execute("""INSERT INTO existing_events SELECT e.* FROM src.evidence e
                    WHERE (e.server_id != '' OR e.clock IS NOT NULL) AND NOT EXISTS (
                      SELECT 1 FROM existing_events b WHERE b.account_id=e.account_id AND b.peer_id=e.peer_id
                      AND b.server_id=e.server_id AND b.message_id=e.message_id
                      AND b.clock IS e.clock AND b.native_type IS e.native_type AND b.direction=e.direction)""")
                out.commit()
                out.execute("DETACH src")
            if pin_inputs(root)["inputs"] != pin["inputs"]:
                raise ValueError(
                    "The effective archive changed during the baseline scan."
                )
            for k, v in (
                ("version", VERSION),
                ("state", "ready"),
                ("input_pin", json.dumps(pin, sort_keys=True)),
                ("stores", json.dumps(stores)),
                ("accounts", json.dumps(accounts)),
            ):
                out.execute("INSERT INTO index_info VALUES(?,?)", (k, v))
            out.commit()
        with db.open("rb") as f:
            os.fsync(f.fileno())
        os.link(db, final)
    return final


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-store", type=Path, required=True)
    parser.add_argument("--workstation", type=Path, required=True)
    parser.add_argument("--account", action="append", required=True)
    parser.add_argument("--workers", type=int, choices=range(1, 7), default=3)
    args = parser.parse_args()
    os.umask(0o077)
    print(
        build(args.local_store, args.workstation, args.account, args.workers),
        flush=True,
    )
