"""Stage a finished Finder iPad snapshot for identity-scoped, read-only comparison.

Code version: v1.2.0-codex.0

Private native clones remain available for exact deferred projection. This command
only writes source evidence and observations to an independent workstation.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack, closing
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.wechat_archive import _source_exclusions
from app.core.wechat_export_merge import _clonefile
from app.core.wechat_identity import parse_login_info
from app.core.wechat_native_delta import project_native_text, table_layout
from app.core.wechat_resource_index import _app_metadata, _group_sender_prefix, _KINDS, _LABELS
from app.core.wechat_wcdb import decode_wcdb_text, MissingDictionaryError, WCDBDecodeError
from scripts.inspect_wechat_backup_increment import (
    CHAT, DOMAIN, digest, encoded, identity, readonly, reject_manifest_sidecars, write_new,
)


VERSION = "v1.2.0-codex.0"
OWNER_PREFIX = "Documents/MMappedKV/mmkv_name_edge_computing_run_record__"
SHARD = re.compile(r"Documents/([a-f0-9]{32})/DB/message_[0-9]+\.sqlite")
REQUIRED = {"Des", "Type", "CreateTime", "MesLocalID", "MesSvrID", "Message"}


class ProjectionGap(ValueError):
    """A preserved native observation has no supportable display projection."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def md5(value):
    return hashlib.md5(value.encode(), usedforsecurity=False).hexdigest()


def body_hash(raw):
    return hashlib.sha256(raw.encode() if isinstance(raw, str) else raw or b"").hexdigest()


def _reserve(work):
    state = os.statvfs(work)
    if state.f_bavail * state.f_frsize < 4 * 1024**3:
        raise ValueError("The source workstation reached its free-space reserve.")


def _preserve(original, target, expected=None):
    before = identity(original)
    proof = expected or digest(original)
    _clonefile(original, target)
    target.chmod(0o600)
    if digest(target) != proof or identity(original) != before:
        raise ValueError("A native clone failed its complete source hash or original identity.")
    return proof


def _native_peers(history, sid, copies):
    peers = defaultdict(set)

    def add(peer):
        if isinstance(peer, str) and peer and "\0" not in peer:
            peers["Chat_" + md5(peer)].add(peer)

    for (peer,) in history.execute("SELECT peer_id FROM conversations WHERE partition_id=?", (sid,)):
        add(peer)
    for path in copies:
        with closing(readonly(path)) as db:
            for table, column in (
                ("Friend", "userName"), ("Friend", "UsrName"), ("OpenIMContact", "userName"),
                ("MessageOfAppExtTable", "chatUsername"),
            ):
                names = {row[1].casefold() for row in db.execute(f'PRAGMA table_info("{table}")')}
                if column.casefold() in names:
                    for (peer,) in db.execute(f'SELECT DISTINCT "{column}" FROM "{table}"'):
                        add(peer)
    return peers


def _scan_shard(out, path, shard, peers):
    counts = Counter()
    with closing(readonly(path)) as db:
        tables = [t for (t,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
                  if CHAT.fullmatch(t)]
        out.execute("ATTACH DATABASE ? AS src", (path.as_uri() + "?mode=ro&immutable=1",))
        try:
            for table in sorted(tables):
                count = db.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                counts["rows_examined"] += count
                matches = peers.get(table, set())
                reason = ""
                if len(matches) != 1:
                    reason = "unresolved_native_peer"
                else:
                    columns, _ = table_layout(db, table)
                    if not REQUIRED.issubset(columns):
                        reason = "unsupported_native_columns"
                if reason:
                    out.execute("INSERT INTO gaps VALUES(?,?,?,?)", (shard, table, reason, count))
                    counts[reason] += count
                    continue
                out.execute(f"""
                    INSERT INTO observations
                    SELECT ?,?,CAST(MesSvrID AS TEXT),CreateTime,Type,
                           CASE Des WHEN 0 THEN 'sent' WHEN 1 THEN 'received' ELSE 'unknown' END,
                           rowid,body_hash(CAST(Message AS BLOB))
                    FROM src."{table}"
                """, (shard, next(iter(matches))))
                counts["rows_staged"] += count
            out.commit()
        finally:
            out.execute("DETACH DATABASE src")
    return counts


def stage(backup, work, history_path, *, include_brand=False, replay_unchanged_brand=False):
    selected_db = SHARD
    if replay_unchanged_brand:
        selected_db = re.compile(r"Documents/([a-f0-9]{32})/Brand/BrandMsg\.db")
    elif include_brand:
        selected_db = re.compile(r"Documents/([a-f0-9]{32})/(?:DB/message_[0-9]+\.sqlite|Brand/BrandMsg\.db)")
    backup, work, history_path = (p.absolute() for p in (backup, work, history_path))
    if work.is_relative_to(backup) or work.is_relative_to(history_path.parent):
        raise ValueError("Select a workstation separate from the backup and active store.")
    work.mkdir(exist_ok=True, mode=0o700, parents=True)
    raw = work / "ipad-native"
    raw.mkdir(mode=0o700)
    report = {"version": VERSION, "state": "staging", "shards": [],
              "accounts": {}, "observations": 0}
    receipt_path = work / "observation-receipt.json"
    manifest = backup / "Manifest.db"
    original_state = {}
    for name in ("Info.plist", "Status.plist", "Manifest.plist", "Manifest.db"):
        file = backup / name
        original_state[name] = identity(file, database=name.endswith(".db"))
        _preserve(file, raw / name)
    info, status, settings = (
        plistlib.loads((raw / name).read_bytes()) for name in ("Info.plist", "Status.plist", "Manifest.plist")
    )
    if (not str(info.get("Product Type")).startswith("iPad")
            or status.get("SnapshotState") != "finished" or settings.get("IsEncrypted") is not False):
        raise ValueError("A finished, unencrypted iPad backup is required.")
    manifest_sha = digest(raw / manifest.name)
    stamp = info["Last Backup Date"].replace(tzinfo=UTC)
    snapshot = f"ipad-{backup.name}-{stamp:%Y%m%dT%H%M%SZ}-{manifest_sha[:16]}"
    report.update(snapshot_id=snapshot, manifest_sha256=manifest_sha)
    history_identity = identity(history_path, database=True)
    policy_path = history_path.with_name("exclusions.json")
    exclusions = _source_exclusions(policy_path)
    target = work / "observations.sqlite3"
    target.touch(mode=0o600, exist_ok=False)
    with (closing(readonly(raw / manifest.name)) as manifest_db,
          closing(readonly(history_path)) as history,
          closing(sqlite3.connect(target.as_uri(), uri=True)) as out):
        out.executescript("""
            PRAGMA synchronous=FULL;
            PRAGMA cache_size=-32768;
            PRAGMA temp_store=FILE;
            CREATE TABLE shards(shard_id INTEGER PRIMARY KEY,owner TEXT NOT NULL,
                                source_json TEXT NOT NULL,entry_json TEXT NOT NULL);
            CREATE TABLE observations(shard_id INTEGER NOT NULL, peer TEXT NOT NULL,server_id TEXT,
                         epoch INTEGER,type INTEGER,direction TEXT NOT NULL,native_rowid INTEGER NOT NULL,
                         raw_sha256 TEXT NOT NULL);
            CREATE TABLE gaps(shard_id INTEGER,native_table TEXT,reason TEXT,rows INTEGER);
        """)
        out.create_function("body_hash", 1, body_hash, deterministic=True)
        entries = {}
        owners = {}
        for relative, fid in manifest_db.execute("""
            SELECT relativePath,fileID FROM Files WHERE domain=? AND flags=1 AND
             (relativePath GLOB 'Documents/*/DB/*.sqlite' OR relativePath GLOB 'Documents/*/Brand/BrandMsg.db'
              OR relativePath GLOB ? OR relativePath=?)
        """, (DOMAIN, OWNER_PREFIX + "*", "Documents/LoginInfo2.dat")):
            if relative.startswith(OWNER_PREFIX):
                owner = relative.removeprefix(OWNER_PREFIX)
                if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,256}", owner) or owner.endswith(".crc"):
                    continue
                if md5(owner) in owners:
                    raise ValueError("Native owner evidence is ambiguous.")
                owners[md5(owner)] = owner
            elif not (selected_db.fullmatch(relative) or relative.endswith(("/DB/MM.sqlite", "/DB/WCDB_Contact.sqlite"))
                      or relative == "Documents/LoginInfo2.dat"):
                continue
            expected = hashlib.sha1((DOMAIN + "-" + relative).encode(), usedforsecurity=False).hexdigest()
            if fid != expected or relative in entries:
                raise ValueError("Native manifest preimage or uniqueness check failed.")
            entries[relative] = {"domain": DOMAIN, "path": relative, "file_id": fid}
        reject_manifest_sidecars(manifest_db, entries)

        def preserve(entry):
            fid = entry["file_id"]
            original, copy = backup / fid[:2] / fid, raw / fid
            entry["sha256"] = _preserve(original, copy, entry.get("sha256"))
            entry["bytes"] = identity(copy)[2]
            return copy

        login = preserve(entries["Documents/LoginInfo2.dat"])
        fresh = {r["source_account_id"] for r in parse_login_info(login.read_bytes())}
        source_list = []
        for account in sorted({m[1] for r in entries if (m := selected_db.fullmatch(r))}):
            sid = "ios-" + account
            if account not in owners or sid in exclusions:
                report["accounts"][account] = {"state": "owner_unproved_or_excluded"}
                continue
            owner = owners[account]
            previous = None
            prior = {}
            for (stored,) in history.execute("""
                SELECT metadata FROM source_snapshots WHERE source_id=? ORDER BY id DESC
            """, (sid,)):
                proof = json.loads(stored)
                if (proof.get("source_backup_identifier") == backup.name
                        and proof.get("source_account_id") == owner and proof.get("account_hash_verified") is True
                        and proof.get("account_hash") == account and proof.get("source_id") == sid
                        and proof.get("checkpointed_only") is True):
                    previous = previous or proof
                    for item in proof.get("input_databases", []):
                        prior.setdefault(item["path"], item)
            shards = [entry for r, entry in entries.items() if selected_db.fullmatch(r) and r.split("/")[1] == account]
            changed = []
            for entry in shards:
                fid = entry["file_id"]
                native = backup / fid[:2] / fid
                entry.update(sha256=digest(native), bytes=identity(native)[2])
                inherited = prior.get(entry["path"], {})
                same_bytes = all(inherited.get(key) == value for key, value in entry.items())
                if same_bytes == replay_unchanged_brand:
                    changed.append(entry)
            report["accounts"][account] = {"shards": len(shards), "changed": len(changed),
                                           "prior_snapshot": (previous or {}).get("snapshot_id")}
            if replay_unchanged_brand:
                report["accounts"][account]["unchanged_replayed"] = len(changed)
                report["accounts"][account]["changed"] = len(shards) - len(changed)
            if not changed:
                continue
            mmkv = entries[OWNER_PREFIX + owner]
            preserve(mmkv)
            contacts = [entries[r] for r in sorted(entries)
                        if r.startswith("Documents/" + account + "/DB/")
                        and r.endswith(("/MM.sqlite", "/WCDB_Contact.sqlite"))]
            peers = _native_peers(history, sid, [preserve(e) for e in contacts])
            source = {
                "source_id": sid, "source_account_id": owner, "account_hash": account, "account_hash_verified": True,
                "snapshot_id": snapshot, "backup_id": snapshot, "source_label": "iPad archive",
                "source_file": f"iPad backup · {stamp.day} {stamp:%b %Y}", "source_backup": str(backup),
                "source_backup_identifier": backup.name, "backup_manifest_sha256": manifest_sha,
                "backup_info_last_backup_date_utc": stamp.isoformat(), "backup_snapshot_state": "finished",
                "backup_is_encrypted": False, "backup_is_full": status.get("IsFullBackup"), "checkpointed_only": True,
                "profile_kind": "native_cached_profile", "message_history_completeness": "not_proven",
                "fresh_login_info_contains_owner": owner in fresh, "input_databases": shards,
                "identity_evidence": {"kind": "native_mmkv_filename_with_directory_md5",
                    "native_filename_username": owner, "directory_hash": account, "fresh_manifest_path_verified": True,
                    "mmkv_domain": DOMAIN, "mmkv_filename": mmkv["path"], "mmkv_file_id": mmkv["file_id"],
                    "mmkv_sha256": mmkv["sha256"], "nickname_inference": False},
                "native_peer_evidence": [{"database_relative_path": e["path"], "file_id": e["file_id"],
                                         "sha256": e["sha256"], "bytes": e["bytes"]} for e in contacts],
            }
            source_list.append(source)
            for entry in sorted(changed, key=lambda e: e["path"]):
                _reserve(work)
                shard = out.execute("INSERT INTO shards(owner,source_json,entry_json) VALUES(?,?,?)",
                                    (owner, encoded(source), encoded(entry))).lastrowid
                stats = _scan_shard(out, preserve(entry), shard, peers)
                report["observations"] += stats["rows_staged"]
                report["shards"].append({"shard_id": shard, **entry, **stats})
                print(encoded({"shard_id": shard, **stats}), flush=True)
        _reserve(work)
        out.execute("CREATE INDEX observation_events ON observations(shard_id,peer,server_id)")
        out.commit()
        if out.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("The compact observation database failed its integrity check.")
    if (any(identity(backup / name, database=name.endswith(".db")) != proof for name, proof in original_state.items())
            or digest(manifest) != manifest_sha or identity(history_path, database=True) != history_identity
            or _source_exclusions(policy_path) != exclusions):
        raise ValueError("Backup, archive baseline or exclusion policy changed while staging.")
    write_new(work / "sources.json", source_list)
    report.update(state="verified", observations_sha256=digest(target))
    write_new(receipt_path, report)


def _project(row, source, entry, peer, table):
    kind = "group" if peer.endswith(("@chatroom", "@im.chatroom")) else "direct"
    mtype = row["Type"]
    if mtype in {1, 49, 10000, 10002}:
        try:
            return project_native_text(row, source=source, database=entry, peer=peer, kind=kind, table=table)
        except (ValueError, TypeError, UnicodeError, OverflowError, OSError) as error:
            if mtype != 49:
                code = "missing_dictionary_" + str(error.dictionary_id) if isinstance(error, MissingDictionaryError) else type(error).__name__
                raise ProjectionGap(code) from error
    if mtype not in _KINDS:
        raise ProjectionGap("unsupported_native_type")
    owner = source["source_account_id"]
    epoch, raw = row["CreateTime"], row["Message"]
    direction = {0: "sent", 1: "received"}.get(row["Des"])
    if not direction or type(epoch) is not int or epoch <= 1:
        raise ProjectionGap("unverified_clock_or_direction")
    try:
        stamp = datetime.fromtimestamp(epoch, UTC).isoformat()
    except (ValueError, OverflowError, OSError) as error:
        raise ProjectionGap("invalid_clock") from error
    group_in = kind == "group" and direction == "received"
    decoded = ""
    decoder_gap = None
    if group_in or mtype == 49:
        try:
            decoded = decode_wcdb_text(raw, row.get("WCDB_CT_Message") or 0)
        except MissingDictionaryError as error:
            decoder_gap = {"reason": "missing_compression_dictionary", "dictionary_id": error.dictionary_id}
        except (WCDBDecodeError, TypeError):
            decoder_gap = {"reason": "undecoded_native_payload"}
    sender = owner if direction == "sent" else peer if kind == "direct" else _group_sender_prefix(decoded)[0]
    if group_in and sender.endswith(("@chatroom", "@im.chatroom")):
        sender = ""
    app = _app_metadata(decoded, kind == "group", direction == "received") if mtype == 49 else {}
    resource_kind = app.get("kind", _KINDS[mtype])
    ref = {"kind": resource_kind, "label": _LABELS[resource_kind], "account_id": owner,
           "peer_id": peer, "unix_timestamp": epoch, "filename": "", "file_extension": "",
           "checksum_md5": "", "byte_size": None}
    ref.update({k: v for k, v in app.items() if k not in {"kind", "sender_id", "subtype"}})
    rid = row["source_rowid"]
    locator = {"database": Path(entry["path"]).name, "database_relative_path": entry["path"],
               "database_sha256": entry["sha256"], "file_id": entry["file_id"], "table": table,
               "row_id": rid, "local_id": row["MesLocalID"], "native_direction": row["Des"],
               "native_message_sha256": body_hash(raw), "text_origin": "native_resource_metadata",
               "native_sqlite_storage_class": {str: "text", bytes: "blob", type(None): "null"}.get(type(raw)),
               "recorded_native_metadata": {k: v for k, v in row.items() if k not in {"Message", "source_rowid"}},
               "peer_identity_basis": "same_verified_native_partition_exact_peer_identifier_and_Chat_MD5"}
    if decoder_gap:
        locator["native_payload_decode_gap"] = decoder_gap
    record_id = hashlib.sha256("\0".join((source["snapshot_id"], entry["file_id"], entry["sha256"],
                                         table, str(rid))).encode()).hexdigest()
    return {"source_id": source["source_id"], "account_partition": source["source_id"], "source_account_id": owner,
            "conversation_id": peer, "conversation_hash": table[5:], "conversation_kind": kind,
            "conversation_display_name": peer, "extraction_record_id": record_id, "sender_id": sender,
            "sender_display_name": sender or "Unknown sender", "direction": direction, "unix_timestamp": epoch,
            "sent_at_raw": str(epoch), "sent_at_utc_iso": stamp, "timeline_timestamp_usable": True,
            "message_type": mtype, "server_id": str(row["MesSvrID"]) if row["MesSvrID"] is not None else None,
            "source_locator": locator, "text": ref["label"], "text_extraction_kind": "native_resource_metadata",
            "resource_reference": ref, "flags": ["native_ipad_checkpointed_main", "resource_placeholder", "media_payload_not_read"]}


class ObservationReader:
    """Project an exact staged locator on demand from independently hashed native clones."""

    def __init__(self, work):
        self.work = Path(work).absolute()
        self.stack = ExitStack()
        self.shards = {}
        self.brand_witnesses = {}

    def __enter__(self):
        try:
            receipt = json.loads((self.work / "observation-receipt.json").read_bytes())
            path = self.work / "observations.sqlite3"
            if receipt["state"] != "verified" or digest(path) != receipt["observations_sha256"]:
                raise ValueError("Observation receipt or database hash mismatch.")
            with closing(readonly(path)) as observed:
                for shard, owner, src, entry in observed.execute("SELECT * FROM shards"):
                    source, spec = json.loads(src), json.loads(entry)
                    native = self.work / "ipad-native" / spec["file_id"]
                    if (not re.fullmatch("[a-f0-9]{40}", spec["file_id"]) or digest(native) != spec["sha256"]
                            or source["source_account_id"] != owner or source["source_id"] != "ios-" + md5(owner)
                            or source["snapshot_id"] != receipt["snapshot_id"]
                            or source["backup_manifest_sha256"] != receipt["manifest_sha256"]
                            or spec not in source["input_databases"]):
                        raise ValueError("A staged native shard lost its evidence binding.")
                    db = self.stack.enter_context(closing(readonly(native)))
                    db.row_factory = sqlite3.Row
                    self.shards[shard] = (db, source, spec)
            from scripts.wechat_ipad_brand_witness import open_witnesses

            self.brand_witnesses = open_witnesses(self.work, receipt, self.stack)
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *exc):
        return self.stack.__exit__(*exc)

    def project(self, shard_id, peer, native_rowid, raw_sha256):
        db, source, spec = self.shards[shard_id]
        table = "Chat_" + md5(peer)
        row = db.execute(f'SELECT rowid AS source_rowid,* FROM "{table}" WHERE rowid=?', (native_rowid,)).fetchone()
        if row is None or body_hash(row["Message"]) != raw_sha256:
            raise ValueError("Native row no longer matches the observed body and locator.")
        projected = _project(dict(row), source, spec, peer, table)
        if self.brand_witnesses and spec["path"].endswith("/Brand/BrandMsg.db"):
            from scripts.wechat_ipad_brand_witness import augment

            return augment(self.brand_witnesses, spec["sha256"], projected)
        return projected


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--workstation", type=Path, required=True)
    parser.add_argument("--history", type=Path, required=True)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--include-brand", action="store_true")
    scope.add_argument("--replay-unchanged-brand", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    stage(args.backup, args.workstation, args.history, include_brand=args.include_brand,
          replay_unchanged_brand=args.replay_unchanged_brand)
