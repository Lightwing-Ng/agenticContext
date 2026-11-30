"""Stage and publish additive, account-scoped iPad observations against a verified archive.

Code version: v1.1.0-codex.0
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import wechat_ipad_supplement as supplement
from app.core.job_lock import CACHE_TASK_LOCK_NAME, CacheMaintenanceLock, CacheTaskLock
from app.core.wechat_archive import (
    _identifier,
    _source_exclusions,
    _time_fields,
    wechat_history_partition_fingerprint,
)
from app.core.wechat_completion_json_codec import decode_json_cell
from app.core.wechat_conversation_events import _identity as event_identity, _inputs
from app.core.wechat_export_merge import _clonefile
from app.core.wechat_global_guard import global_refresh_guard
from app.core.wechat_reconcile import _normalize_record
from app.core.wechat_resource_index import _KINDS, _LABELS
from scripts.inspect_wechat_backup_increment import (
    digest,
    encoded,
    identity,
    readonly,
    write_new,
)


VERSION = "v1.1.0-codex.0"
KNOWN_STORES = frozenset(
    {
        "history",
        "resource_references",
        "macos_recovery",
        "secondary_message_completions",
        "media_events",
        "resource_revalidated",
    }
)


def upstream_inputs(history):
    paths = _inputs(SimpleNamespace(path=history))
    paths.pop(str(history.with_name(supplement.FILENAME).resolve()), None)
    return paths


def input_proof(db, history):
    info = dict(db.execute("SELECT key,value FROM idx.index_info"))
    pin = json.loads(info["input_pin"])
    expected = dict(pin["inputs"])
    expected.pop(str(history.with_name(supplement.FILENAME).resolve()), None)
    current = upstream_inputs(history)
    if info["state"] != "ready" or current != expected:
        raise ValueError(
            "The baseline index no longer describes the current input files."
        )
    return current


def scope_id(history, owner, peer, scopes):
    key = owner, peer
    if key in scopes:
        return scopes[key]
    partition = "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
    bound = history.execute(
        "SELECT 1 FROM partitions WHERE id=? AND account_id=? AND account_key=? "
        "AND identity_status='Verified archive ID'",
        (partition, owner, "account:" + owner),
    ).fetchone()
    if not bound:
        raise ValueError("The native owner has no verified archive partition.")
    kind = "group" if peer.endswith(("@chatroom", "@im.chatroom")) else "direct"
    expected = "wechat:" + _identifier(partition, peer)
    rows = history.execute(
        "SELECT id,title,kind FROM conversations WHERE partition_id=? AND peer_id=?",
        (partition, peer),
    ).fetchall()
    if len(rows) > 1 or rows and rows[0][2] != kind:
        scopes[key] = None
    else:
        session, title = (rows[0][0], rows[0][1]) if rows else (expected, peer)
        scopes[key] = (
            session,
            partition,
            "account:" + owner,
            peer,
            title,
            kind,
            0,
            0,
            0,
            "",
            "",
            "",
        )
    return scopes[key]


def build_row(raw, source, scope):
    owner, peer = source["source_account_id"], scope[3]
    epoch, typ = raw["unix_timestamp"], raw["message_type"]
    locator = raw["source_locator"]
    if (
        raw["source_account_id"] != owner
        or raw["conversation_id"] != peer
        or raw["source_id"] != scope[1]
        or type(epoch) is not int
        or epoch <= 1
        or raw["direction"] not in {"received", "sent"}
        or not re.fullmatch(r"[1-9][0-9]{0,19}", str(raw["server_id"]))
        or not re.fullmatch("[0-9a-f]{64}", locator["database_sha256"])
        or not re.fullmatch("[0-9a-f]{64}", locator["native_message_sha256"])
        or locator["table"]
        != "Chat_" + hashlib.md5(peer.encode(), usedforsecurity=False).hexdigest()
    ):
        raise ValueError(
            "A proposed iPad event lost its native scope or exact locator."
        )
    snapshot = source["snapshot_id"]
    if raw["text_extraction_kind"] == "native_resource_metadata":
        reference = raw["resource_reference"]
        if (
            typ not in _KINDS
            or reference["account_id"] != owner
            or reference["peer_id"] != peer
            or reference["kind"] not in _LABELS
        ):
            raise ValueError(
                "The native resource does not belong to its proposed scope."
            )
        proof = {
            "locator": locator,
            "record_id": raw["extraction_record_id"],
            "text_extraction_kind": "resource_placeholder",
            "resource_reference": reference,
        }
    else:
        normalized = _normalize_record(
            raw, {"verified": True, "owner": owner, "metadata": source}, snapshot
        )
        proof = normalized["provenance"]
        proof.pop("source_snapshot", None)
    server = str(raw["server_id"])
    proof.update(
        server_id=server,
        message_type=typ,
        unix_timestamp=epoch,
        ipad_supplement={
            "snapshot_id": snapshot,
            "source_file": source["source_file"],
            "manifest_sha256": source["backup_manifest_sha256"],
            "account_id": owner,
            "peer_id": peer,
        },
    )
    sort, stamp, label, basis = _time_fields(raw)
    if not stamp or not raw["text"].strip():
        raise ValueError("The native projection has no readable body or source clock.")
    sender = raw.get("sender_display_name") or raw.get("sender_id") or "Unknown sender"
    return dict(
        zip(
            supplement.COLUMNS,
            (
                _identifier("native-ipad-supplement-v1", owner, peer, server),
                scope[0],
                locator["row_id"],
                raw.get("sender_id") or None,
                sender,
                raw["direction"],
                raw["text"],
                sort,
                stamp,
                label,
                basis,
                encoded(proof),
                encoded(raw["flags"]),
                "\n".join((raw["text"], sender, scope[4], peer)).casefold(),
            ),
            strict=True,
        )
    )


def make_repair(original, projected, expected):
    if original is None or original["direction"] != projected["direction"]:
        return None
    proof = json.loads(original["provenance"])
    incoming = json.loads(projected["provenance"])
    if (
        str(proof.get("server_id")) != incoming["server_id"]
        or proof.get("unix_timestamp") != incoming["unix_timestamp"]
        or proof.get("message_type") != incoming["message_type"]
        or original["sender_id"]
        and projected["sender_id"]
        and original["sender_id"] != projected["sender_id"]
    ):
        return None
    repaired = dict(projected)
    for key in (
        "id",
        "ordinal",
        "time_sort",
        "timestamp_value",
        "timestamp_label",
        "time_basis",
    ):
        repaired[key] = original[key]
    if original["sender_id"]:
        repaired.update(
            sender_id=original["sender_id"], sender_label=original["sender_label"]
        )
    repaired["search_text"] = original["search_text"] + "\n" + repaired["search_text"]
    incoming["ipad_supplement"]["original_row_sha256"] = expected
    repaired["provenance"] = encoded(incoming)
    return repaired if supplement.can_repair(original, repaired, expected) else None


def retained_row(directory, handles, stack, target):
    store = target["store"]
    if store not in KNOWN_STORES or not target["row_sha256"]:
        return None
    if store not in handles:
        db = stack.enter_context(closing(readonly(directory / (store + ".sqlite3"))))
        db.row_factory = sqlite3.Row
        handles[store] = db
    row = (
        handles[store]
        .execute(
            "SELECT * FROM messages WHERE id=? AND conversation_id=?",
            (target["message_id"], target["conversation_id"]),
        )
        .fetchone()
    )
    if row is None:
        return None
    result = dict(row)
    if store == "secondary_message_completions":
        result["provenance"] = decode_json_cell(result["provenance"])
    return result


def preselect(db, counters):
    # Classified candidates use all source rows, across all shards, for variant detection.
    db.execute(
        "CREATE TEMP TABLE candidates(shard_id,owner,peer,server_id,epoch,type,direction,native_rowid,raw_sha256)"
    )
    for shard_id, owner in db.execute(
        "SELECT shard_id,owner FROM obs.shards ORDER BY shard_id"
    ).fetchall():
        db.execute(
            "INSERT INTO candidates SELECT shard_id,?,peer,server_id,epoch,type,direction,native_rowid,raw_sha256 "
            "FROM obs.observations o WHERE shard_id=? AND peer<>'' "
            "AND server_id GLOB '[1-9]*' AND server_id NOT GLOB '*[^0-9]*' "
            "AND NOT EXISTS(SELECT 1 FROM idx.existing_events b WHERE b.account_id=? AND b.peer_id=o.peer "
            "AND b.server_id=o.server_id AND b.quality='readable') "
            "AND (NOT EXISTS(SELECT 1 FROM idx.existing_events b "
            "WHERE b.account_id=? AND b.peer_id=o.peer AND b.server_id=o.server_id) "
            "OR EXISTS(SELECT 1 FROM idx.existing_events b WHERE b.account_id=? AND b.peer_id=o.peer "
            "AND b.server_id=o.server_id AND b.quality='placeholder' AND b.native_type=49))",
            (owner, shard_id, owner, owner, owner),
        )
        print(
            encoded(
                {
                    "phase": "classified_shard",
                    "shard": shard_id,
                    "candidates": db.execute("SELECT changes()").fetchone()[0],
                }
            ),
            flush=True,
        )
    db.execute("CREATE INDEX temp.candidates_event ON candidates(owner,peer,server_id)")
    db.execute(
        "CREATE TEMP TABLE event_scopes(owner,server,peer,PRIMARY KEY(owner,server,peer)) WITHOUT ROWID"
    )
    db.execute(
        "INSERT OR IGNORE INTO event_scopes SELECT owner,server_id,peer FROM candidates"
    )
    db.execute(
        "CREATE TEMP TABLE held_scopes(owner,server,PRIMARY KEY(owner,server)) WITHOUT ROWID"
    )
    db.execute(
        "INSERT INTO held_scopes SELECT owner,server FROM event_scopes GROUP BY owner,server HAVING COUNT(*)>1"
    )
    db.execute(
        "INSERT OR IGNORE INTO held_scopes SELECT k.owner,k.server FROM idx.existing_events b "
        "CROSS JOIN event_scopes k WHERE k.owner=b.account_id AND k.server=b.server_id AND k.peer<>b.peer_id"
    )
    # A single SQLite grouping avoids retaining millions of source bodies in memory.
    counters["observations"] = db.execute(
        "SELECT COUNT(*) FROM obs.observations"
    ).fetchone()[0]
    counters["candidate_observations"] = db.execute(
        "SELECT COUNT(*) FROM candidates"
    ).fetchone()[0]


def verify_changes(db):
    """Independently read back every new event and every original repair target."""
    if db.execute(
        "SELECT 1 FROM staged_ids x LEFT JOIN messages m ON x.operation='messages' AND m.id=x.id "
        "LEFT JOIN repairs r ON x.operation='repairs' AND r.id=x.id "
        "LEFT JOIN conversations c ON c.id=coalesce(m.conversation_id,r.conversation_id) "
        "WHERE c.id IS NULL OR c.account_key<>'account:'||x.owner OR c.peer_id<>x.peer "
        "OR json_extract(coalesce(m.provenance,r.provenance),'$.server_id') IS NOT x.server "
        "OR json_extract(coalesce(m.provenance,r.provenance),'$.unix_timestamp') IS NOT x.epoch LIMIT 1"
    ).fetchone():
        raise ValueError(
            "Staged message readback lost a verified scope or native coordinate."
        )
    if db.execute(
        "SELECT 1 FROM staged_ids x WHERE x.operation='messages' AND EXISTS("
        "SELECT 1 FROM idx.existing_events b WHERE b.account_id=x.owner "
        "AND b.peer_id IN ('',x.peer) AND b.server_id=x.server) LIMIT 1"
    ).fetchone():
        raise ValueError("An addition has a retained native server event.")
    if db.execute(
        "SELECT 1 FROM staged_ids x JOIN repair_targets t ON x.id=t.id WHERE x.operation='repairs' "
        "AND NOT EXISTS(SELECT 1 FROM idx.existing_events b WHERE b.account_id=x.owner "
        "AND b.peer_id=x.peer AND b.server_id=x.server AND b.message_id=x.id "
        "AND b.quality='placeholder' AND b.row_sha256=t.original_sha256) LIMIT 1"
    ).fetchone():
        raise ValueError("A repair lacks an exact original placeholder.")


def stage(
    work,
    history,
    output,
    observation_root=None,
    baseline_root=None,
    previous_stage=None,
):
    from scripts.stage_wechat_ipad_observations import ObservationReader, ProjectionGap

    if output.exists() or output.is_symlink():
        raise ValueError("Select a new staging directory.")
    output.mkdir(mode=0o700)
    observation_root = observation_root or work
    index = (baseline_root or work) / "existing-events.sqlite3"
    observations = observation_root / "observations.sqlite3"
    target = history.with_name(supplement.FILENAME)
    candidate = output / supplement.FILENAME
    old = identity(target, database=True) if target.exists() else None
    parent_report = None
    if previous_stage:
        parent_report = json.loads((previous_stage / "staged.json").read_bytes())
        parent = previous_stage / supplement.FILENAME
        if (
            digest(parent) != parent_report["candidate_sha256"]
            or parent_report["prior_target"] != old
            or parent_report["upstream_inputs"] != upstream_inputs(history)
            or parent_report["baseline_sha256"] != supplement.baseline_sha256(history)
        ):
            raise ValueError(
                "The frozen previous stage does not match the active archive."
            )
        _clonefile(parent, candidate)
    elif old:
        _clonefile(target, candidate)
    else:
        candidate.touch(mode=0o600, exist_ok=False)
    before = {str(p): identity(p, database=True) for p in (index, observations)}
    counters = Counter()
    accounts = {}
    with ExitStack() as stack:
        db = stack.enter_context(closing(sqlite3.connect(candidate, uri=True)))
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA temp_store=FILE")
        db.execute("PRAGMA cache_size=-98304")
        for name, file in (("idx", index), ("obs", observations)):
            db.execute(
                f"ATTACH DATABASE ? AS {name}",
                (file.as_uri() + "?mode=ro&immutable=1",),
            )
        if not old and not parent_report:
            db.executescript(supplement.SCHEMA)
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN")
        pinned = input_proof(db, history)
        live = stack.enter_context(closing(readonly(history)))
        prior_pin = dict(db.execute("SELECT key,value FROM archive_info"))
        exclusions = _source_exclusions(history.with_name("exclusions.json"))
        pin = supplement.baseline_sha256(history)
        catalog = stack.enter_context(ObservationReader(observation_root))
        sources = {
            r[0]: json.loads(r[1])
            for r in db.execute("SELECT shard_id,source_json FROM obs.shards")
        }
        owners = set(
            json.loads(
                db.execute(
                    "SELECT value FROM idx.index_info WHERE key='accounts'"
                ).fetchone()[0]
            )
        )
        if any(
            source["source_account_id"] not in owners
            and db.execute(
                "SELECT 1 FROM obs.observations WHERE shard_id=? LIMIT 1", (shard,)
            ).fetchone()
            for shard, source in sources.items()
        ):
            raise ValueError(
                "An incoming owner was not covered by the existing-event index."
            )
        preselect(db, counters)
        db.execute(
            "CREATE TEMP TABLE staged_ids(id TEXT PRIMARY KEY,operation,owner,peer,server,epoch,"
            "UNIQUE(owner,peer,server))"
        )
        db.execute(
            "CREATE TEMP TABLE carried_events(owner,server,peer,PRIMARY KEY(owner,server,peer)) WITHOUT ROWID"
        )
        for table in ("messages", "repairs"):
            db.execute(
                "INSERT OR IGNORE INTO carried_events SELECT substr(c.account_key,9),"
                "json_extract(m.provenance,'$.server_id'),c.peer_id FROM "
                + table
                + " m JOIN conversations c ON c.id=m.conversation_id"
            )
        scopes, handles = {}, {}
        rows = db.execute(
            "SELECT owner,peer,server_id,min(shard_id),min(epoch),min(type),min(direction),COUNT(*),"
            "COUNT(DISTINCT quote(epoch)),COUNT(DISTINCT quote(type)),COUNT(DISTINCT quote(direction)),"
            "COUNT(DISTINCT raw_sha256) "
            "FROM candidates GROUP BY owner,peer,server_id"
        )
        for owner, peer, server, shard, epoch, typ, direction, n, *variants in rows:
            count = accounts.setdefault(owner, Counter())
            if (
                any(v != 1 for v in variants)
                or type(epoch) is not int
                or epoch <= 1
                or direction not in {"sent", "received"}
            ):
                count["source_variant_held"] += 1
                continue
            if db.execute(
                "SELECT 1 FROM held_scopes WHERE owner=? AND server=?", (owner, server)
            ).fetchone():
                count["unresolved_or_conflicting_peer"] += 1
                continue
            if db.execute(
                "SELECT 1 FROM carried_events WHERE owner=? AND server=? AND peer<>?",
                (owner, server, peer),
            ).fetchone():
                count["prior_stage_conflicting_peer"] += 1
                continue
            source = sources[shard]
            if source["source_id"] in exclusions:
                count["excluded_source"] += 1
                continue
            known = db.execute(
                "SELECT * FROM idx.existing_events WHERE account_id=? AND peer_id IN (?, '') AND server_id=?",
                (owner, peer, server),
            ).fetchall()
            targets = [
                r
                for r in known
                if r["quality"] == "placeholder"
                and r["clock"] == epoch
                and r["native_type"] == typ
                and r["direction"] == direction
                and r["peer_id"] == peer
            ]
            if known and (
                not targets
                or len({r["message_id"] for r in known}) != 1
                or any(
                    r["quality"] == "readable"
                    or r["peer_id"] != peer
                    or r["clock"] is not None
                    and r["clock"] != epoch
                    or r["native_type"] is not None
                    and r["native_type"] != typ
                    or r["direction"] not in (direction, "unknown")
                    for r in known
                )
            ):
                count["existing_or_ambiguous"] += 1
                continue
            if (
                not known
                and db.execute(
                    "SELECT 1 FROM idx.existing_events WHERE account_id=? AND peer_id IN (?, '') AND clock=? "
                    "AND server_id='' LIMIT 1",
                    (owner, peer, epoch),
                ).fetchone()
            ):
                count["unidentified_same_clock_held"] += 1
                continue
            scope = scope_id(live, owner, peer, scopes)
            if scope is None:
                count["ambiguous_conversation"] += 1
                continue
            record = db.execute(
                "SELECT native_rowid,raw_sha256 FROM candidates WHERE owner=? AND peer=? AND server_id=? "
                "AND shard_id=? ORDER BY native_rowid LIMIT 1",
                (owner, peer, server, shard),
            ).fetchone()
            try:
                raw = catalog.project(shard, peer, record[0], record[1])
            except ProjectionGap as gap:
                count[
                    "projection_gap:"
                    + str(getattr(gap, "reason", type(gap).__name__))[:80]
                ] += 1
                continue
            if (
                str(raw["server_id"]),
                raw["unix_timestamp"],
                raw["message_type"],
                raw["direction"],
            ) != (
                server,
                epoch,
                typ,
                direction,
            ):
                raise ValueError(
                    "The projected body differs from the classified source coordinates."
                )
            message = build_row(raw, source, scope)
            table = "messages"
            if targets:
                table = "repairs"
                for target_row in targets:
                    original = retained_row(history.parent, handles, stack, target_row)
                    repaired = make_repair(original, message, target_row["row_sha256"])
                    if repaired:
                        message = repaired
                        break
                else:
                    count["retained_original"] += 1
                    continue
                if db.execute(
                    "SELECT 1 FROM repairs WHERE id=?", (message["id"],)
                ).fetchone():
                    count["previously_repaired"] += 1
                    continue
                db.execute(
                    "INSERT INTO repair_targets VALUES(?,?)",
                    (message["id"], target_row["row_sha256"]),
                )
            elif db.execute(
                "SELECT 1 FROM messages WHERE id=?", (message["id"],)
            ).fetchone():
                count["previously_added"] += 1
                continue
            db.execute(
                "INSERT OR IGNORE INTO conversations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                scope,
            )
            db.execute(
                f"INSERT INTO {table} VALUES("
                + ",".join("?" for _ in supplement.COLUMNS)
                + ")",
                tuple(message[k] for k in supplement.COLUMNS),
            )
            db.execute(
                "INSERT INTO staged_ids VALUES(?,?,?,?,?,?)",
                (message["id"], table, owner, peer, server, epoch),
            )
            count["repairs" if targets else "added"] += 1
        verify_changes(db)
        if (
            input_proof(db, history) != pinned
            or supplement.baseline_sha256(history) != pin
        ):
            raise ValueError("Upstream data or projection code changed during staging.")
        info = {
            "format": "1",
            "history_partitions_sha256": wechat_history_partition_fingerprint(live),
            "preview_parent": encoded(event_identity(target) if old else None),
            "baseline_sha256": prior_pin.get("baseline_sha256", pin),
        }
        db.executemany("INSERT OR REPLACE INTO archive_info VALUES(?,?)", info.items())
        db.commit()
        if db.execute("PRAGMA main.integrity_check").fetchone()[0] != "ok":
            raise ValueError("The staged supplement failed its integrity check.")
    if any(identity(Path(d), database=True) != state for d, state in before.items()):
        raise ValueError("Input indexes changed during staging.")
    if parent_report:
        for owner, counts in parent_report["accounts"].items():
            accounts.setdefault(owner, Counter()).update(counts)
        counters.update(parent_report["counts"])
    report = {
        "version": VERSION,
        "candidate_sha256": digest(candidate),
        "baseline_sha256": pin,
        "upstream_inputs": pinned,
        "prior_target": old,
        "workstation_inputs": before,
        "previous_candidate_sha256": parent_report["candidate_sha256"]
        if parent_report
        else None,
        "accounts": accounts,
        "counts": counters,
    }
    write_new(output / "staged.json", report)
    print(encoded({"accounts": accounts, "counts": counters}), flush=True)


def publish(work, history, output):
    return _publish_with_guard(history, output, global_refresh_guard)


def _publish_with_guard(history, output, publication_guard):
    report = json.loads((output / "staged.json").read_bytes())
    candidate, target = (r / supplement.FILENAME for r in (output, history.parent))
    store = history.parents[2]
    if not any(
        c.get("repairs", 0) + c.get("added", 0) for c in report["accounts"].values()
    ):
        raise ValueError("There is no verified addition or repair to publish.")
    gate = CacheMaintenanceLock(CacheTaskLock(store / CACHE_TASK_LOCK_NAME))
    with publication_guard(store):
        if not gate.acquire("wechat-ipad-supplement-publication"):
            raise ValueError("Another task owns the archive maintenance boundary.")
        try:
            if (
                digest(candidate) != report["candidate_sha256"]
                or upstream_inputs(history) != report["upstream_inputs"]
            ):
                raise ValueError("Publication inputs differ from the audited stage.")
            if supplement.baseline_sha256(history) != report["baseline_sha256"]:
                raise ValueError("The upstream reader changed after staging.")

            def previous():
                return (
                    identity(target, database=True)
                    if target.exists() or target.is_symlink()
                    else None
                )

            if previous() != report["prior_target"]:
                raise ValueError("The published generation changed after staging.")
            if report["prior_target"]:
                _clonefile(target, output / "prior-ipad-supplement.sqlite3")
            with tempfile.TemporaryDirectory(
                prefix=".ipad-publication-", dir=target.parent
            ) as temporary:
                local = Path(temporary) / supplement.FILENAME
                _clonefile(candidate, local)
                local.chmod(0o600)
                if (
                    digest(local) != report["candidate_sha256"]
                    or previous() != report["prior_target"]
                ):
                    raise ValueError(
                        "The prepared replacement failed its last readback."
                    )
                with local.open("rb") as stream:
                    os.fsync(stream.fileno())
                if upstream_inputs(history) != report["upstream_inputs"]:
                    raise ValueError(
                        "Upstream inputs changed immediately before publication."
                    )
                write_new(
                    output / "publication-intent.json",
                    {"target": str(target), "sha256": report["candidate_sha256"]},
                )
                os.replace(local, target)
                descriptor = os.open(target.parent, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            if digest(target) != report["candidate_sha256"]:
                raise RuntimeError(
                    "Published supplement did not match its frozen candidate."
                )
            write_new(
                output / "published.json",
                {"version": VERSION, "sha256": report["candidate_sha256"]},
            )
        finally:
            gate.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("stage", "publish"))
    parser.add_argument("--workstation", type=Path, required=True)
    parser.add_argument("--local-store", type=Path, required=True)
    parser.add_argument("--operation", default="supplement-v1.0.0")
    parser.add_argument("--observation-directory", type=Path)
    parser.add_argument("--baseline-directory", type=Path)
    parser.add_argument("--previous-stage", type=Path)
    args = parser.parse_args()
    if Path(args.operation).name != args.operation or args.operation in {"", ".", ".."}:
        raise ValueError("Select one operation directly inside the workstation.")
    work = args.workstation.absolute()
    history = args.local_store.absolute() / "messaging/wechat/history.sqlite3"
    if args.command == "stage":
        stage(
            work,
            history,
            work / args.operation,
            args.observation_directory,
            args.baseline_directory,
            args.previous_stage,
        )
    else:
        publish(work, history, work / args.operation)


if __name__ == "__main__":
    main()
