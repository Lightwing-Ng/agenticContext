"""Corroborate scoped iPad app messages directly against a finished Finder backup.

Code version: v1.3.1-codex.0
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import ExitStack, closing
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import plistlib
import re

from PIL import Image

from app.core.wechat_archive import _identifier
from app.core.wechat_identity import parse_login_info
from app.core.wechat_wcdb import MissingDictionaryError, decode_wcdb_text
from scripts.inspect_wechat_backup_increment import DOMAIN, digest, identity, readonly
from scripts.stage_wechat_ipad_observations import OWNER_PREFIX, SHARD, body_hash, md5


VERSION = "v1.3.1-codex.0"


def _file_state(path):
    return (*identity(path), path.stat().st_ctime_ns)


class _Inputs:
    def __init__(self, backup, stack):
        self.backup = backup
        self.stack = stack
        self.states = {}
        self.remember(backup / "Manifest.db")
        self.manifest = stack.enter_context(closing(readonly(backup / "Manifest.db")))
        self.files = {}
        self.databases = {}

    def remember(self, path):
        self.states.setdefault(path, _file_state(path))

    def entry(self, relative, *, optional=False):
        if relative in self.files:
            return self.files[relative]
        fid = hashlib.sha1((DOMAIN + "-" + relative).encode(), usedforsecurity=False).hexdigest()
        rows = self.manifest.execute(
            "SELECT fileID,flags FROM Files WHERE domain=? AND relativePath=?", (DOMAIN, relative),
        ).fetchall()
        if not rows and optional:
            return None
        if rows != [(fid, 1)]:
            raise ValueError("A required manifest entry is missing or ambiguous.")
        path = self.backup / fid[:2] / fid
        self.remember(path)
        entry = {"path": relative, "file_id": fid, "sha256": digest(path)}
        self.files[relative] = path, entry
        return path, entry

    def database(self, relative, *, optional=False):
        if relative not in self.databases:
            entry = self.entry(relative, optional=optional)
            if entry is None:
                return None
            sidecars = (relative + "-wal", relative + "-shm", relative + "-journal")
            if self.manifest.execute(
                "SELECT 1 FROM Files WHERE domain=? AND relativePath IN (?,?,?) LIMIT 1", (DOMAIN, *sidecars),
            ).fetchone():
                raise ValueError("A selected native database has a manifest-listed sidecar.")
            path, proof = entry
            self.databases[relative] = self.stack.enter_context(closing(readonly(path))), proof
        return self.databases[relative]

    def verify(self):
        if any(_file_state(p) != state for p, state in self.states.items()):
            raise ValueError("A Finder backup input changed during card verification.")


def _card_index(db, peer, local, epoch):
    """Read the card's literal search display without assigning native field roles."""
    owners = db.execute("SELECT usernameid,validfalg FROM fts_username_id WHERE UsrName=?", (peer,)).fetchall()
    if not owners:
        return None
    if len(owners) != 1 or owners[0][1] != 1:
        raise ValueError("An FTS peer binding is ambiguous or invalid.")
    uid = owners[0][0]
    if db.execute("SELECT 1 FROM fts_msg_delete_table WHERE userNameId=? AND localId=?", (uid, local)).fetchone():
        return None
    coords = db.execute(
        "SELECT indexRowid,tableId FROM fts5_rowid_index_table WHERE userNameId=? AND msgLocalId=?",
        (uid, local),
    ).fetchall()
    if not coords:
        return None
    if len(coords) != 1:
        raise ValueError("A local event has ambiguous FTS coordinates.")
    rowid, table_id = coords[0]
    # Native table IDs include a generation. Select the actual shadow by its own
    # clock, peer and local ID instead of assuming a table-ID suffix convention.
    matches = []
    tables = db.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name GLOB 'fts5_message_table_*_content'"
    ).fetchall()
    if len(tables) > 64:
        raise ValueError("The native FTS table count exceeds the reader budget.")
    for table, in tables:
        if not re.fullmatch(r"fts5_message_table_[0-9]+_content", table):
            continue
        row = db.execute(
            f'SELECT c0 FROM "{table}" WHERE id=? AND c1=? AND c2=? AND c5=?',
            (rowid, epoch, local, uid),
        ).fetchone()
        if row:
            matches.append((table, row[0]))
    if len(matches) != 1 or not isinstance(matches[0][1], str):
        raise ValueError("FTS content does not uniquely corroborate the event coordinates.")
    table, text = matches[0]
    if not text.strip() or len(text.encode()) > 64 * 1024:
        raise ValueError("FTS display text is empty or exceeds its read budget.")
    return text, {"table": table, "row_id": rowid, "mapping_table_id": table_id, "username_id": uid,
                  "text_sha256": body_hash(text)}


def _one(inputs, key, row, snapshot, manifest_sha, login_accounts, allow_unmatched):
    proof = row["provenance"]
    if isinstance(proof, str):
        proof = json.loads(proof)
    scope, loc = proof["ipad_supplement"], proof["locator"]
    owner, peer = scope["account_id"], scope["peer_id"]
    epoch, server, local = proof["unix_timestamp"], str(proof["server_id"]), loc["local_id"]
    stamp = datetime.fromisoformat(row["timestamp_value"])
    partition = md5(owner)
    table = "Chat_" + md5(peer)
    relative = loc["database_relative_path"]
    shard = SHARD.fullmatch(relative)
    if (not re.fullmatch(r"[A-Za-z0-9_.@-]{1,256}", owner) or not peer or "\0" in peer
            or key != row["id"] or key != _identifier("native-ipad-supplement-v1", owner, peer, server)
            or row["conversation_id"] != "wechat:" + _identifier("ios-" + partition, peer)
            or scope["manifest_sha256"] != manifest_sha or scope["snapshot_id"] != snapshot
            or not shard or shard[1] != partition or loc["table"] != table or proof["message_type"] != 49
            or type(local) is not int or local < 1 or loc["row_id"] != local
            or type(epoch) is not int or stamp.tzinfo is None or stamp.timestamp() != epoch
            or row["direction"] not in {"sent", "received"}
            or not re.fullmatch(r"[1-9][0-9]{0,18}", server)):
        raise ValueError("Target identity, owner, clock or native locator is inconsistent.")
    # A manifest-recorded owner marker binds older accounts that are absent from LoginInfo2.
    marker = OWNER_PREFIX + owner
    owner_files = inputs.manifest.execute(
        "SELECT fileID,flags FROM Files WHERE domain=? AND relativePath=?", (DOMAIN, marker),
    ).fetchall()
    marker_fid = hashlib.sha1((DOMAIN + "-" + marker).encode(), usedforsecurity=False).hexdigest()
    if owner_files != [(marker_fid, 1)] and owner not in login_accounts:
        raise ValueError("The native owner has no independent Finder evidence.")
    native, native_file = inputs.database(relative)
    if native_file["sha256"] != loc["database_sha256"] or native_file["file_id"] != loc["file_id"]:
        raise ValueError("The complete native message database differs from its original locator.")
    matches = native.execute(
        f'SELECT rowid,MesLocalID,MesSvrID,CreateTime,Type,Des,Message,WCDB_CT_Message FROM "{table}" WHERE rowid=?',
        (local,),
    ).fetchall()
    direction = 0 if row["direction"] == "sent" else 1
    if len(matches) != 1 or matches[0][:6] != (local, local, int(server), epoch, 49, direction):
        raise ValueError("The iPad event differs from its native identity or direction.")
    raw, compression = matches[0][6:]
    if not isinstance(raw, (str, bytes)) or body_hash(raw) != loc["native_message_sha256"]:
        raise ValueError("The native message digest no longer matches the target.")
    dictionary_id = None
    if compression in {2, 3}:
        try:
            decode_wcdb_text(raw, compression)
        except MissingDictionaryError as exc:
            dictionary_id = exc.dictionary_id
    claimed_gap = loc.get("native_payload_decode_gap", {})
    if claimed_gap.get("reason") == "missing_compression_dictionary" and claimed_gap.get("dictionary_id") != dictionary_id:
        raise ValueError("The archived compression dictionary ID differs from the native frame.")
    prefix = f"Documents/{partition}/"
    ext, ext_file = inputs.database(prefix + "DB/MM.sqlite")
    found = ext.execute(
        "SELECT rowid,msgInnerType FROM MessageOfAppExtTable WHERE chatUsername=? AND msgLocalId=?",
        (peer, local),
    ).fetchall()
    if allow_unmatched and not found:
        return None
    if len(found) != 1 or type(found[0][1]) is not int:
        raise ValueError("A unique native app subtype for this event is required.")
    ext_row, subtype = found[0]
    if subtype not in {4, 57}:
        if allow_unmatched:
            return None
        raise ValueError("The verified native subtype is outside this card reader.")
    sources = {"native": {**native_file, "table": table, "row_id": local},
               "subtype": {**ext_file, "table": "MessageOfAppExtTable", "row_id": ext_row}}
    indexed_text = thumbnail = None
    fts = inputs.database(prefix + "fts/fts_message.db", optional=True)
    result = _card_index(fts[0], peer, local, epoch) if fts else None
    if result is not None:
        indexed_text, witness = result
        sources["fts"] = {**fts[1], **witness}
    if subtype == 4:
        entry = inputs.entry(prefix + f"OpenData/{md5(peer)}/{local}.pic_thum", optional=True)
        if entry:
            path, metadata = entry
            size = path.stat().st_size
            if size > 16 * 1024**2:
                raise ValueError("The requested thumbnail exceeds its read budget.")
            with Image.open(path) as image:
                width, height = image.size
                if image.format != "JPEG" or not 0 < width * height <= 16_000_000:
                    raise ValueError("Unexpected thumbnail format or dimensions.")
                image.load()
            thumbnail = {**metadata, "mime_type": "image/jpeg", "byte_size": size,
                         "width": width, "height": height}
    return {"message_id": key, "account_id": owner, "peer_id": peer, "server_id": server,
            "epoch": epoch, "local_id": local, "direction": row["direction"], "message_type": 49,
            "raw_sha256": body_hash(raw), "native_dictionary_id": dictionary_id, "app_subtype": subtype,
            "indexed_display_text": indexed_text, "thumbnail": thumbnail, "sources": sources,
            "manifest_sha256": manifest_sha, "snapshot_id": snapshot}


def _snapshot(inputs, expected_manifest_sha256):
    backup = inputs.backup
    for name in ("Manifest.db", "Status.plist", "Info.plist", "Manifest.plist"):
        inputs.remember(backup / name)
    manifest_sha = digest(backup / "Manifest.db")
    info, status, settings = (plistlib.loads((backup / name).read_bytes())
                              for name in ("Info.plist", "Status.plist", "Manifest.plist"))
    if (manifest_sha != expected_manifest_sha256 or not str(info.get("Product Type")).startswith("iPad")
            or status.get("SnapshotState") != "finished" or settings.get("IsEncrypted") is not False):
        raise ValueError("The expected finished Finder iPad backup is required.")
    stamp = info["Last Backup Date"].replace(tzinfo=UTC)
    return f"ipad-{backup.name}-{stamp:%Y%m%dT%H%M%SZ}-{manifest_sha[:16]}"


def unique_group_events(backup, ipads, *, expected_manifest_sha256, expected_shards=None, allow_own_direct=False):
    """Count exact owner-peer events in all ordinary shards, optionally including sent direct messages."""
    by_owner = defaultdict(lambda: defaultdict(dict))
    known = dict(expected_shards or {})
    results = {}
    with ExitStack() as stack:
        inputs = _Inputs(Path(backup).absolute(), stack)
        snapshot = _snapshot(inputs, expected_manifest_sha256)
        for key, w in ipads.items():
            owner, peer, server = w["account_id"], w["peer_id"], w["server_id"]
            group = peer.endswith(("@chatroom", "@im.chatroom"))
            if not group and not (allow_own_direct and w["direction"] == "sent" and owner != peer
                                  and re.fullmatch(r"[A-Za-z0-9_.@-]{1,256}", peer)):
                continue
            src = w["sources"]["native"]
            match = SHARD.fullmatch(src["path"])
            if (not isinstance(server, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", server)
                    or int(server) > 2**63-1 or w["message_id"] != key
                    or _identifier("native-ipad-supplement-v1", owner, peer, server) != key
                    or w["manifest_sha256"] != expected_manifest_sha256 or w["snapshot_id"] != snapshot
                    or not match or match[1] != md5(owner) or src["table"] != "Chat_" + md5(peer)
                    or src["row_id"] != w["local_id"] or type(w["local_id"]) is not int or w["local_id"] < 1
                    or w["message_type"] != 49 or w["direction"] not in {"sent", "received"}):
                raise ValueError("A peer witness differs from its committed native scope.")
            if known.setdefault(src["path"], src["sha256"]) != src["sha256"]:
                raise ValueError("The supplied Finder shard hashes disagree.")
            by_owner[owner][peer][int(server)] = w
        for owner, peers in by_owner.items():
            prefix = f"Documents/{md5(owner)}/DB/"
            native_files = {}
            for path, in inputs.manifest.execute(
                "SELECT relativePath FROM Files WHERE domain=? AND relativePath GLOB ? ORDER BY relativePath",
                (DOMAIN, prefix + "message_[0-9]*.sqlite"),
            ):
                if not SHARD.fullmatch(path):
                    continue
                db, entry = inputs.database(path)
                if path in known and entry["sha256"] != known[path]:
                    raise ValueError("A native Finder shard changed since its previous verification.")
                native_files[path] = db, entry
            if not {p for p in known if p.startswith(prefix)}.issubset(native_files):
                raise ValueError("A verified Finder shard is missing from the original manifest.")
            for peer, targets in peers.items():
                results.update(_unique_in_peer(peer, targets, native_files))
        inputs.verify()
    return results


def _unique_in_peer(peer, targets, native_files):
    table = "Chat_" + md5(peer)
    hits = defaultdict(int)
    proved = {}
    files = []
    server_ids = json.dumps(list(targets))
    for db, entry in native_files.values():
        present = db.execute("SELECT type FROM sqlite_schema WHERE name=? COLLATE NOCASE", (table,)).fetchall()
        files.append({**entry, "table_present": bool(present)})
        if not present:
            continue
        required = {"MesSvrID", "MesLocalID", "CreateTime", "Type", "Des", "Message"}
        columns = {r[1]: r[2].upper() for r in db.execute(f'PRAGMA table_info("{table}")')}
        if present != [("table",)] or not required.issubset(columns):
            return {}
        # Native integer affinity normalizes numeric strings and supports the
        # server-ID index. Untyped legacy tables require one conservative scan.
        server_column = "MesSvrID" if columns["MesSvrID"] == "INTEGER" else "CAST(MesSvrID AS INTEGER)"
        for row in db.execute(
            f'SELECT {server_column},MesSvrID,rowid,MesLocalID,CreateTime,Type,Des,'
            f'CASE WHEN length(CAST(Message AS BLOB)) <= 16777216 THEN Message END FROM "{table}" '
            f"WHERE {server_column} IN (SELECT value FROM json_each(?))", (server_ids,),
        ):
            server, native_server, rowid, local, epoch, typ, direction, raw = row
            w = targets[server]
            hits[server] += 1
            source = w["sources"]["native"]
            if (any(type(v) is not int for v in (native_server, rowid, local, epoch, typ, direction))
                    or native_server != server or rowid != local or local != w["local_id"] or epoch != w["epoch"]
                    or typ != w["message_type"] or direction != (0 if w["direction"] == "sent" else 1)
                    or any(source[k] != entry[k] for k in ("path", "file_id", "sha256"))
                    or not isinstance(raw, (str, bytes)) or body_hash(raw) != w["raw_sha256"]):
                continue
            proved[server] = {"snapshot_id": w["snapshot_id"], "manifest_sha256": w["manifest_sha256"],
                              "account_id": w["account_id"], "peer_id": peer, "server_id": w["server_id"],
                              "native": source, "epoch": epoch, "message_type": typ, "direction": w["direction"],
                              "raw_sha256": w["raw_sha256"], "ordinary_shards": files, "occurrences": 1}
            if not peer.endswith(("@chatroom", "@im.chatroom")):
                proved[server].update(scope_kind="direct", sent_by_owner=w["account_id"])
    return {targets[s]["message_id"]: proof for s, proof in proved.items() if hits[s] == 1}


def matching_leading_lf_anchors(backup, *, owner, peer, mac_events, expected_manifest_sha256):
    """Verify independent Finder group events with one omitted leading LF in their search display."""
    if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,256}", owner) or not peer.endswith(("@chatroom", "@im.chatroom")):
        raise ValueError("Leading-LF anchors require an explicit native group and owner.")
    by_server = {}
    for event in mac_events:
        server = event["server_id"]
        if (not isinstance(server, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", server)
                or int(server) > 2**63 - 1 or server in by_server or len(by_server) >= 128
                or not event["sender_id"] or type(event["unix_timestamp"]) is not int):
            raise ValueError("An LF anchor candidate has ambiguous native identifiers or exceeds its budget.")
        by_server[server] = event
    result = {}
    prefix = f"Documents/{md5(owner)}/"
    table = "Chat_" + md5(peer)
    with ExitStack() as stack:
        inputs = _Inputs(Path(backup).absolute(), stack)
        snapshot = _snapshot(inputs, expected_manifest_sha256)
        inputs.entry(OWNER_PREFIX + owner)
        matches = defaultdict(list)
        shards = []
        for relative, in inputs.manifest.execute(
            "SELECT relativePath FROM Files WHERE domain=? AND relativePath GLOB ? ORDER BY relativePath",
            (DOMAIN, prefix + "DB/message_[0-9]*.sqlite"),
        ):
            if not SHARD.fullmatch(relative):
                continue
            db, entry = inputs.database(relative)
            schemas = db.execute("SELECT type FROM sqlite_schema WHERE name=? COLLATE NOCASE", (table,)).fetchall()
            shards.append({**entry, "table_present": bool(schemas)})
            if not schemas:
                continue
            columns = {r[1]: r[2].upper() for r in db.execute(f'PRAGMA table_info("{table}")')}
            if schemas != [("table",)] or not {"MesSvrID", "MesLocalID", "CreateTime", "Type", "Des", "Message"} <= columns.keys():
                raise ValueError("Cannot establish complete native shard coverage for the LF anchor.")
            expr = "MesSvrID" if columns["MesSvrID"] == "INTEGER" else "CAST(MesSvrID AS INTEGER)"
            for native in db.execute(
                f'SELECT {expr},MesSvrID,rowid,MesLocalID,CreateTime,Type,Des,'
                f'CASE WHEN length(CAST(Message AS BLOB))<=16777216 THEN Message END FROM "{table}" '
                f'WHERE {expr} IN (SELECT value FROM json_each(?))',
                (json.dumps([int(k) for k in by_server]),),
            ):
                matches[str(native[0])].append((entry, native[1:]))
        for server, hits in matches.items():
            if len(hits) != 1:
                continue
            source, (native_server, rowid, local, epoch, typ, direction, raw) = hits[0]
            event = by_server[server]
            native_text = event["reply_text"]
            if (any(type(v) is not int for v in (native_server, rowid, local, epoch, typ, direction))
                    or str(native_server) != server or not isinstance(raw, (str, bytes)) or rowid != local
                    or epoch != event["unix_timestamp"] or typ != 49 or direction != int(event["sender_id"] != owner)
                    or not isinstance(native_text, str) or not native_text.startswith("\n")
                    or native_text.startswith("\n\n") or len(native_text.encode()) > 65536):
                continue
            ext, ext_file = inputs.database(prefix + "DB/MM.sqlite")
            subtype = ext.execute(
                "SELECT rowid,msgInnerType FROM MessageOfAppExtTable WHERE chatUsername=? AND msgLocalId=?",
                (peer, local),
            ).fetchall()
            if len(subtype) != 1 or subtype[0][1] != 57:
                continue
            fts_source = inputs.database(prefix + "fts/fts_message.db", optional=True)
            indexed = _card_index(fts_source[0], peer, local, epoch) if fts_source else None
            if not indexed or indexed[0] != native_text[1:]:
                continue
            result[server] = {
                "manifest_sha256": expected_manifest_sha256, "snapshot_id": snapshot, "account_id": owner,
                "peer_id": peer, "server_id": server, "epoch": epoch, "message_type": typ, "app_subtype": 57,
                "direction": "sent" if direction == 0 else "received", "local_id": local,
                "raw_sha256": body_hash(raw), "occurrences": 1, "ordinary_shards": shards,
                "native": {**source, "row_id": local, "table": table},
                "subtype": {**ext_file, "table": "MessageOfAppExtTable", "row_id": subtype[0][0]},
                "fts": {**fts_source[1], **indexed[1]}, "indexed_text": indexed[0],
                "native_reply_text": native_text, "native_reply_sha256": body_hash(native_text),
            }
        inputs.verify()
    return result


def collect(backup: Path, targets, *, expected_manifest_sha256: str, allow_unmatched=False) -> dict:
    """Read exact target rows and independently corroborate native app metadata."""
    with ExitStack() as stack:
        inputs = _Inputs(Path(backup).absolute(), stack)
        snapshot = _snapshot(inputs, expected_manifest_sha256)
        login, _proof = inputs.entry("Documents/LoginInfo2.dat")
        owners = {r["source_account_id"] for r in parse_login_info(login.read_bytes())}
        results = {}
        for key, row in targets.items():
            found = _one(inputs, key, row, snapshot, expected_manifest_sha256, owners, allow_unmatched)
            if found is not None:
                results[key] = found
        inputs.verify()
        return results
