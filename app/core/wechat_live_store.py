"""Store authenticated local changes and reader checkpoints in one transaction.

Code version: v1.8.0-codex.0
"""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from threading import RLock
from time import monotonic

from .owner_only_files import (
    ensure_owner_only,
    ensure_owner_only_directory,
    owner_only_directory_problem,
    owner_only_problem,
)
from .wechat_archive import _identifier, _time_fields, wechat_archive_path
from .wechat_group_names import RENAME_FILTER


_ROUTED_RENAME = "conversation_id<>'' AND " + RENAME_FILTER
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS checkpoints(
 account TEXT NOT NULL, shard TEXT NOT NULL, cursor TEXT NOT NULL,
 PRIMARY KEY(account,shard)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS last_gaps(
 account TEXT NOT NULL, shard TEXT NOT NULL, cursor TEXT NOT NULL,
 PRIMARY KEY(account,shard)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS gap_history(
 account TEXT NOT NULL, shard TEXT NOT NULL, cursor TEXT NOT NULL, observed_at INTEGER,
 PRIMARY KEY(account,shard,cursor)) WITHOUT ROWID;
INSERT OR IGNORE INTO gap_history(account,shard,cursor)
 SELECT account,shard,cursor FROM last_gaps;
CREATE TABLE IF NOT EXISTS retained_media(
 event_id TEXT PRIMARY KEY, account TEXT NOT NULL, peer TEXT NOT NULL, kind TEXT NOT NULL,
 sha256 TEXT NOT NULL, suffix TEXT NOT NULL, byte_size INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS live_retained_owner ON retained_media(account,peer);
CREATE TABLE IF NOT EXISTS pending_media(
 event_id TEXT PRIMARY KEY, account TEXT NOT NULL, peer TEXT NOT NULL, kind TEXT NOT NULL,
 sha256 TEXT NOT NULL, suffix TEXT NOT NULL, byte_size INTEGER NOT NULL, staged_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS live_pending_owner ON pending_media(account,staged_at);
CREATE TABLE IF NOT EXISTS media_locators(
 event_id TEXT NOT NULL, checksum_md5 TEXT NOT NULL, PRIMARY KEY(event_id,checksum_md5));
CREATE TABLE IF NOT EXISTS events(
 sequence INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,
 account TEXT NOT NULL, peer TEXT NOT NULL, conversation_id TEXT NOT NULL,
 server TEXT NOT NULL, ordinal INTEGER NOT NULL, sender_id TEXT NOT NULL,
 sender_label TEXT NOT NULL, direction TEXT NOT NULL, text TEXT NOT NULL,
 time_sort REAL NOT NULL, timestamp_value TEXT NOT NULL, timestamp_label TEXT NOT NULL,
 time_basis TEXT NOT NULL, provenance TEXT NOT NULL, quality_flags TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS live_session_sequence ON events(conversation_id,sequence);
CREATE INDEX IF NOT EXISTS live_session_time ON events(conversation_id,time_sort,ordinal,id);
CREATE INDEX IF NOT EXISTS live_account_routes ON events(account,conversation_id,peer)
 WHERE conversation_id<>'';
CREATE INDEX IF NOT EXISTS live_server ON events(account,peer,server);
CREATE INDEX IF NOT EXISTS live_sender ON events(sender_id,sequence);
CREATE INDEX IF NOT EXISTS live_embedded ON events(sequence)
 WHERE instr(provenance,'"text_components"')>0;
CREATE INDEX IF NOT EXISTS live_recall_notices ON events(conversation_id,sequence)
 WHERE ordinal % 2 = 1;
CREATE INDEX IF NOT EXISTS live_group_renames ON events(conversation_id,account,peer,sequence)
 WHERE {_ROUTED_RENAME};
"""
_SESSION = re.compile(r"wechat:[0-9a-f]{64}")
_TABLE = re.compile(r"(?:(?:main|temp)\.)?[a-zA-Z_][a-zA-Z0-9_]*")
_UNSET = object()
_MATCH = (
    "a.conversation_id=m.conversation_id AND a.time_sort=m.time_sort AND a.text=m.text "
    "AND CASE WHEN json_valid(a.provenance) THEN "
    "CAST(json_extract(a.provenance,'$.server_id') AS TEXT)=m.server "
    "AND json_extract(a.provenance,'$.message_type')=json_extract(m.provenance,'$.message_type') "
    "AND (NULLIF(json_extract(a.provenance,'$.resource_reference.checksum_md5'),'') IS NULL "
    "OR {digest} IN ('', lower(json_extract(a.provenance,'$.resource_reference.checksum_md5')))) END"
)


def live_checksum_sql(connection):
    """Use the same pinned file identity for transcript overlap and recall aliases."""
    original = "lower(coalesce(json_extract(m.provenance,'$.resource_reference.checksum_md5'),''))"
    if not connection.execute("SELECT locator_revision FROM temp.live_scope").fetchone()[0]:
        return original
    # Ambiguous late evidence must never act like an absent file identifier.
    return (
        f"coalesce((SELECT CASE WHEN count(*)=1 AND {original} IN ('', min(l.checksum_md5)) "
        "THEN min(l.checksum_md5) WHEN count(*)>0 THEN 'conflicting checksums' END "
        "FROM live_capture.media_locators l WHERE l.event_id=m.id "
        f"AND l.rowid<=(SELECT locator_revision FROM temp.live_scope)),{original})"
    )


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def media_event(db, row, *, schema="main"):
    """Resolve a late locator without altering the original observation."""
    if schema not in ("main", "live_capture"):
        raise ValueError("Unknown media source.")
    if not db.execute(
        f"SELECT 1 FROM {schema}.sqlite_master WHERE type='table' AND name='media_locators'"
    ).fetchone():
        return row
    limit = " AND rowid<=(SELECT locator_revision FROM temp.live_scope)" if schema == "live_capture" else ""
    hashes = db.execute(
        f"SELECT checksum_md5 FROM {schema}.media_locators WHERE event_id=?{limit} LIMIT 2", (row["id"],),
    ).fetchall()
    if not hashes:
        return row
    proof = json.loads(row["provenance"])
    ref = proof.get("resource_reference")
    if (len(hashes) != 1 or not isinstance(ref, dict)
            or str(ref.get("checksum_md5") or "").lower() not in ("", hashes[0][0])):
        return None
    proof["resource_reference"] = dict(ref, checksum_md5=hashes[0][0])
    return dict(row, provenance=_json(proof))


def _path(history):
    return Path(history).parent.parent / "wechat_live" / "capture.sqlite3"


def _private_directory(path):
    if os.name == "nt":
        return not owner_only_directory_problem(path)
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and not info.st_mode & 0o077 and info.st_uid == os.geteuid()


def _private_database(path):
    attributes = getattr(path.lstat(), "st_file_attributes", 0)
    return not attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT and not owner_only_problem(path)


def _private(path, *, directory=False):
    """Use the same owner-only checks for retained copies and the Live store."""
    return _private_directory(path) if directory else _private_database(path)


def _reader_uri(path):
    if not path.exists():
        return None
    if not _private_directory(path.parent) or not _private_database(path):
        raise PermissionError("Live capture requires private local storage.")
    return path.absolute().as_uri() + "?mode=ro"


def _native_group_session(owner, peer):
    """Return the discovery coordinate; timeline readers still verify the room."""
    from .wechat_contacts import classify_wechat_identifier

    if not isinstance(peer, str) or len(peer) > 1024 or classify_wechat_identifier(peer)["kind"] != "group":
        return ""
    partition = "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
    return "wechat:" + _identifier(partition, peer)


def direct_session(owner, peer):
    """Address a newly captured private chat without rewriting its saved route."""
    from .wechat_contacts import classify_wechat_identifier

    if not owner or classify_wechat_identifier(peer)["kind"] not in {"wechat_account", "wechat_identity"}:
        return ""
    partition = "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
    return "wechat:" + _identifier(partition, peer)


def _event_id(owner, peer, server, message_type, recall, text):
    key = [owner, peer, server, message_type, "recall" if recall else "message", text]
    return hashlib.sha256(("wechat-live-v1\0" + _json(key)).encode()).hexdigest()


def matches_live_message(identifier, text, proof, owner, peer, message_type):
    """Check a non-recall Live event against the same identity used by the writer."""
    from .wechat_mac_refresh_projection import is_native_server_id

    capture = proof.get("live_capture")
    server = proof.get("server_id")
    epoch = proof.get("unix_timestamp")
    return (
        isinstance(owner, str) and bool(owner) and isinstance(peer, str) and bool(peer)
        and is_native_server_id(server) and proof.get("message_type") == message_type
        and type(epoch) is int and epoch > 0
        and isinstance(capture, dict) and type(capture.get("local_id")) is int
        and capture["local_id"] > 0 and bool(capture.get("shard")) and bool(capture.get("commit_id"))
        and identifier == _event_id(owner, peer, server, message_type, False, text)
    )


def live_resource_reference(row, proof, owner, peer):
    """Bind unscoped metadata to its authenticated event without changing saved evidence."""
    from .wechat_resource_index import _KINDS

    resource = proof.get("resource_reference")
    typ = proof.get("message_type")
    if (
        type(typ) is not int or typ not in (3, 34, 43, 47, 49, 62)
        or proof.get("text_extraction_kind") != "resource_placeholder"
        or not isinstance(resource, dict) or resource.get("kind") != _KINDS[typ]
        or resource.get("availability") != "metadata_only"
        or resource.get("account_id", owner) != owner or resource.get("peer_id", peer) != peer
        or resource.get("native_time") != proof.get("unix_timestamp")
        or not matches_live_message(row["id"], row["text"], proof, owner, peer, typ)
    ):
        return None
    return {**resource, "account_id": owner, "peer_id": peer}


def _event(owner, shard, commit_id, event):
    from .wechat_mac_refresh_projection import is_native_server_id
    from .wechat_recall_notices import recall_notice

    peer, session, msg = event["peer_id"], event["session_id"], event["message"]
    if (not owner or not peer or (session and not _SESSION.fullmatch(session))
            or not is_native_server_id(msg["server_id"])):
        raise ValueError("Invalid live message identity.")
    if not session:
        session = _native_group_session(owner, peer)
    native = msg.get("native_text", {})
    server = msg["server_id"]
    message_type = msg["local_type"] & 0xffffffff
    stamp = datetime.fromtimestamp(msg["create_time"], UTC).isoformat()
    proof = {
        **{k: v for k, v in native.items() if k not in {"text", "flags"}},
        "message_type": message_type, "source_time": stamp, "unix_timestamp": msg["create_time"],
        "server_id": server, "text_extraction_kind": native.get("text_extraction_kind", "resource_placeholder"),
        "live_capture": {
            "shard": shard, "local_id": msg["local_id"], "content_sha256": msg["content_sha256"],
            "commit_id": commit_id,
        },
    }
    if "resource" in msg:
        proof["resource_reference"] = {**msg["resource"], "availability": "metadata_only"}
    recall = recall_notice(msg["text"], proof, peer_id=peer)
    # A recall can replace the very same native row and server ID as its original.
    message_id = _event_id(owner, peer, server, message_type, recall, msg["text"])
    ordering, value, label, basis = _time_fields({"sent_at_utc_iso": stamp})
    return (
        message_id, owner, peer, session, server, msg["local_id"] * 2 + bool(recall), msg["sender_id"],
        msg.get("sender_label", msg["sender_id"]), msg["direction"], msg["text"],
        ordering, value, label, basis, _json(proof), _json(native.get("flags", [])),
    )


def _committed_events(owner, shard, previous, cursor, events):
    """Keep the verified pre-image and its replacement in one durable write."""
    commit_id = hashlib.sha256(cursor.encode()).hexdigest()
    for event in events:
        current = _event(owner, shard, commit_id, event)
        message = event["message"]
        prior = message.get("_previous_committed")
        if (isinstance(prior, dict) and isinstance(previous, dict) and current[5] % 2
                and all(prior.get(k) == message[k] for k in ("server_id", "local_id", "create_time"))
                and prior["local_type"] & 0xffffffff not in (10000, 10002)):
            previous_id = hashlib.sha256(_json(previous).encode()).hexdigest()
            if previous_id != commit_id:
                yield _event(owner, shard, previous_id, {**event, "message": prior})
        yield current


def _record_locator(conn, record):
    """Only accept additional file evidence from a replay of this same native row."""
    from .wechat_live_media import _reference

    if '"checksum_md5"' not in record[14] or record[5] % 2:
        return
    incoming = dict(id=record[0], account=record[1], peer=record[2], text=record[9], provenance=record[14])
    ref = _reference(incoming)
    if not ref:
        return
    current = conn.execute(
        "SELECT provenance FROM events WHERE id=? AND account=? AND peer=? AND conversation_id=? "
        "AND server=? AND ordinal=? AND sender_id=? AND direction=? AND text=? AND time_sort=?",
        record[:7] + record[8:11],
    ).fetchone()
    if not current or current[0] == record[14]:
        return
    proof = json.loads(current[0])
    saved = proof.get("resource_reference")
    capture = json.loads(record[14])["live_capture"]
    checksum = ref["checksum_md5"]
    if (not isinstance(saved, dict) or saved.get("checksum_md5") == checksum
            or proof.get("unix_timestamp") != ref["unix_timestamp"]
            or any(proof["live_capture"].get(k) != capture[k] for k in ("shard", "local_id"))):
        return
    # Record contradictory observations too. Consumers must then refuse both.
    proof["resource_reference"] = dict(saved, checksum_md5=checksum)
    if _reference(dict(incoming, provenance=_json(proof))):
        conn.execute("INSERT OR IGNORE INTO media_locators VALUES(?,?)", (record[0], checksum))


class LiveStore:
    def __init__(self, local_store_root):
        self.path = _path(wechat_archive_path(local_store_root))
        self._writer = None
        self._lock = RLock()

    def _connection(self):
        if self._writer is not None:
            return self._writer
        path = self.path
        try:
            path.parent.mkdir(mode=0o700, parents=True)
        except FileExistsError:
            pass
        else:
            if os.name == "nt":
                ensure_owner_only_directory(path.parent)
        if not _private_directory(path.parent):
            raise PermissionError("Live capture requires an owner-private directory.")
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            pass
        else:
            try:
                ensure_owner_only(path)
            finally:
                os.close(fd)
        if not _private_database(path):
            raise PermissionError("Live capture requires an owner-private database.")
        conn = sqlite3.connect(path, timeout=5, check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.executescript(_SCHEMA)
        except BaseException:
            conn.close()
            raise
        self._writer = conn
        return conn

    def checkpoint(self, account_id, shard):
        with self._lock:
            row = self._connection().execute(
                "SELECT cursor FROM checkpoints WHERE account=? AND shard=?", (account_id, shard)
            ).fetchone()
            return json.loads(row[0]) if row else None

    def route_saved_groups(self, account_id):
        """Backfill only the routing field on this verified account's unfiled group events."""
        with self._lock:
            conn = self._connection()
            with conn:
                peers = conn.execute(
                    "SELECT DISTINCT peer FROM events WHERE conversation_id='' AND account=?",
                    (account_id,),
                ).fetchall()
                routes = [(session, account_id, peer) for peer, in peers
                          if (session := _native_group_session(account_id, peer))]
                before = conn.total_changes
                conn.executemany(
                    "UPDATE events SET conversation_id=? WHERE conversation_id='' AND account=? AND peer=?",
                    routes,
                )
                return conn.total_changes - before

    def last_gap(self, account_id, shard):
        with self._lock:
            row = self._connection().execute(
                "SELECT cursor FROM last_gaps WHERE account=? AND shard=?", (account_id, shard)
            ).fetchone()
            return json.loads(row[0]) if row else None

    def publish(self, account_id, shard, checkpoint, events, *, expected=_UNSET, gap=False):
        with self._lock:
            conn = self._connection()
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if expected is not _UNSET and self.checkpoint(account_id, shard) != expected:
                    raise ValueError("Live capture checkpoint changed.")
                cursor = _json(checkpoint)
                added = 0
                for record in _committed_events(account_id, shard, expected, cursor, events):
                    written = conn.execute(
                        "INSERT INTO events VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(id) DO NOTHING", record,
                    ).rowcount
                    if not written:
                        _record_locator(conn, record)
                    added += written
                conn.execute(
                    "INSERT INTO checkpoints VALUES(?,?,?) ON CONFLICT(account,shard) "
                    "DO UPDATE SET cursor=excluded.cursor WHERE cursor!=excluded.cursor",
                    (account_id, shard, cursor),
                )
                if gap:
                    conn.execute(
                        "INSERT OR IGNORE INTO gap_history VALUES(?,?,?,unixepoch())",
                        (account_id, shard, cursor),
                    )
                    conn.execute(
                        "INSERT INTO last_gaps VALUES(?,?,?) ON CONFLICT(account,shard) "
                        "DO UPDATE SET cursor=excluded.cursor WHERE cursor!=excluded.cursor",
                        (account_id, shard, cursor),
                    )
                return added

    def close(self):
        with self._lock:
            if self._writer is not None:
                self._writer.close()
                self._writer = None


def _lookup(history, sql, argument):
    uri = _reader_uri(_path(history))
    if not uri:
        return None
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        row = conn.execute(sql, (argument,)).fetchone()
        return row[0] if row else None


def session_revision(history, session):
    return _lookup(history, "SELECT MAX(sequence) FROM events WHERE conversation_id=?", session)


def live_group_rename_revision(history, account):
    """Ordinary arrivals and other accounts leave the list's rename revision intact."""
    return _read_live_renames(history, account=account)


def live_group_renames(history, *, groups):
    """Read candidate system notices only for rooms in the requested list."""
    return _read_live_renames(history, groups=groups) if groups else ()


def _read_live_renames(history, *, account="", groups=None):
    path = _path(history)
    try:
        uri = _reader_uri(path)
        if not uri:
            return ()
        generation = _database_generation(path)
        deadline = monotonic() + 0.25
        with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as db:
            # Older readers may have left a store without the partial index.
            db.set_progress_handler(lambda: monotonic() >= deadline, 1_000)
            db.row_factory = sqlite3.Row
            if groups is None:
                count, latest = db.execute(
                    "SELECT count(*),max(sequence) FROM events WHERE " + _ROUTED_RENAME +
                    (" AND account=?" if account else ""),
                    (account.removeprefix("account:"),) if account else (),
                ).fetchone()
                result = (generation, count, latest) if count else ()
            else:
                result = db.execute(
                    "SELECT conversation_id,account,peer,id,text,timestamp_value,timestamp_label,provenance "
                    "FROM events WHERE " + _ROUTED_RENAME +
                    " AND conversation_id IN (SELECT value FROM json_each(?))",
                    (_json(list(groups)),),
                ).fetchall()
            if generation != _database_generation(path):
                raise LiveReadSourceChanged("The live database changed while checking group names.")
            return result
    except (OSError, sqlite3.Error) as error:
        if groups is not None:
            raise LiveReadSourceChanged("Live group names could not be checked.") from error
        return ()


@dataclass(frozen=True)
class LiveSessionPin:
    database: tuple | None
    sequence: int = 0
    rows: int = 0
    native_session: str = ""
    unfiled: tuple = ()
    media_revision: int = 0
    locator_revision: int = 0


class LiveReadSourceChanged(ValueError):
    """The live database was replaced during a bounded read."""


def _database_generation(path):
    try:
        value = path.lstat()
    except FileNotFoundError:
        return None
    # WAL writes and checkpoints leave the identity of the published file intact.
    return value.st_dev, value.st_ino, getattr(value, "st_birthtime_ns", 0)


@contextmanager
def _live_account_reader(history):
    """Read route metadata at one WAL boundary, including on older stores."""
    path = _path(history)
    generation = _database_generation(path)
    if generation is None:
        yield None, None
        return
    try:
        uri = _reader_uri(path)
        if not uri:
            raise LiveReadSourceChanged("The live database disappeared during the account read.")
        with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as live:
            live.execute("BEGIN")
            yield live, generation
            if generation != _database_generation(path):
                raise LiveReadSourceChanged("The live database changed during the account read.")
    except (OSError, sqlite3.Error) as error:
        raise LiveReadSourceChanged("Live account routes could not be checked.") from error


def live_account_revision(history, account):
    """Pin routed events and late file evidence without reading message bodies."""
    with _live_account_reader(history) as (live, generation):
        if live is None:
            return ()
        predicate = "e.conversation_id<>''" + (" AND e.account=?" if account else "")
        args = (account.removeprefix("account:"),) if account else ()
        count, latest = live.execute(
            "SELECT count(*),max(sequence) FROM events e WHERE " + predicate, args,
        ).fetchone()
        if not count:
            return ()
        locator = media = 0
        if live.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_locators'").fetchone():
            locator = live.execute(
                "SELECT COALESCE(MAX(l.rowid),0) FROM media_locators l "
                "CROSS JOIN events e ON e.id=l.event_id WHERE " + predicate, args,
            ).fetchone()[0]
        if live.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='retained_media'").fetchone():
            media = live.execute(
                "SELECT COALESCE(MAX(r.rowid),0) FROM retained_media r "
                "CROSS JOIN events e ON e.id=r.event_id AND e.account=r.account AND e.peer=r.peer WHERE "
                + predicate, args,
            ).fetchone()[0]
        return generation, count, latest, locator, media


def live_account_sessions(history, account, *, peers=None):
    """Pin all routed sessions and late file evidence at one account read boundary."""
    owner = account.removeprefix("account:")
    if not owner or owner == account:
        return {}
    with _live_account_reader(history) as (live, generation):
        if live is None:
            return {}
        scope = " WHERE e.account=? AND e.conversation_id<>'' GROUP BY e.conversation_id,e.peer"

        def revisions(table, binding=""):
            if not live.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                return {}
            return {
                (session, peer): revision
                for session, peer, revision in live.execute(
                    f"SELECT e.conversation_id,e.peer,max(r.rowid) FROM {table} r "
                    "CROSS JOIN events e ON e.id=r.event_id" + binding + scope, (owner,),
                )
            }

        routes = {}
        for session, peer, count, latest in live.execute(
            "SELECT e.conversation_id,e.peer,count(*),max(e.sequence) FROM events e" + scope, (owner,),
        ):
            if _SESSION.fullmatch(session):
                routes.setdefault(session, {})[peer] = count, latest
        if not routes:
            return {}
        media = revisions("retained_media", " AND r.account=e.account AND r.peer=e.peer")
        locators = revisions("media_locators")
        pins = {}
        for session, candidates in routes.items():
            if peers is not None and session in peers:
                peer = peers[session]
            elif peers is None and len(candidates) == 1:
                peer = next(iter(candidates))
            else:
                # A new room has no archive row yet. Require its exact native route.
                peer = next((p for p in candidates if _native_group_session(owner, p) == session), None)
            if peer not in candidates:
                continue
            count, latest = candidates[peer]
            pins[session] = LiveSessionPin(
                generation, latest, count, media_revision=media.get((session, peer), 0),
                locator_revision=locators.get((session, peer), 0),
            )
        return pins


def live_group_rows(connection, history, account, *, existing=()):
    """Expose only new native groups that resolve through the explicit detail route."""
    from .wechat_global_refresh import _has_verified_native_partition

    owner = account.removeprefix("account:")
    if not _has_verified_native_partition(connection, account, owner):
        return []
    partition = "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
    known = set(existing)
    rows = []
    with _live_account_reader(history) as (live, _):
        if live is None:
            return rows
        routes = live.execute(
            "SELECT DISTINCT conversation_id,peer FROM events WHERE account=? AND conversation_id<>''",
            (owner,),
        )
        for session, peer in routes:
            if session in known or session != _native_group_session(owner, peer):
                continue
            if connection.execute("SELECT 1 FROM main.conversations WHERE id=?", (session,)).fetchone():
                continue
            # Live timestamps use one fixed offset. Retain the source values at both ends.
            stats = live.execute(
                "SELECT count(*),min(time_sort),max(time_sort),min(timestamp_value),max(timestamp_value) "
                "FROM events WHERE account=? AND conversation_id=? AND peer=?",
                (owner, session, peer),
            ).fetchone()
            rows.append([session, partition, account, peer, peer, "group", *stats, ""])
    return rows


@dataclass(frozen=True)
class _DirectRoute:
    session: str
    partition: str
    owner: str
    peer: str


def _native_direct_route(connection, session):
    """Return the unique verified native route of a corroborated direct export."""
    from .wechat_contacts import classify_wechat_identifier

    row = connection.execute(
        "SELECT c.partition_id,p.account_id,c.peer_id FROM main.conversations c "
        "JOIN main.partitions p ON p.id=c.partition_id AND p.account_key=c.account_key "
        "WHERE c.id=? AND c.kind='direct' AND p.source_label='HTML export' "
        "AND p.identity_status='Corroborated export ID' AND c.account_key='account:'||p.account_id",
        (session,),
    ).fetchone()
    if not row:
        return None
    export, owner, peer = row
    if (
        not owner or not peer or not re.fullmatch(r"html-[0-9a-f]{24}(?:-text-completion-v1)?", export)
        or session != "wechat:" + _identifier(export, peer)
        or classify_wechat_identifier(peer)["kind"] not in {"wechat_account", "wechat_identity"}
    ):
        return None
    # Match the legacy WeChat partition name. The digest is only a path
    # convention. The database must verify both identities independently.
    partition = "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
    native = "wechat:" + _identifier(partition, peer)
    candidates = connection.execute(
        "SELECT c.id FROM main.conversations c JOIN main.partitions p "
        "ON p.id=c.partition_id AND p.account_key=c.account_key "
        "WHERE c.account_key=? AND c.peer_id=? AND c.kind='direct' AND p.id=? "
        "AND p.account_id=? AND p.identity_status='Verified archive ID' LIMIT 2",
        ("account:" + owner, peer, partition, owner),
    ).fetchall()
    if len(candidates) != 1 or candidates[0][0] != native:
        return None
    return _DirectRoute(native, partition, owner, peer)


def session_read_pin(history, session, *, through=None):
    """Identify a live database and the rows routed into a bounded session prefix."""
    path = _path(history)
    database = _database_generation(path)
    if database is None:
        return LiveSessionPin(None)
    uri = _reader_uri(path)
    if uri is None:
        raise LiveReadSourceChanged("The live database changed while checking the conversation.")
    native = ""
    if Path(history).is_file():
        archive = Path(history).resolve().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(archive, uri=True)) as db:
            route = _native_direct_route(db, session)
            native = route.session if route else ""
    predicate = "e.conversation_id IN (?,?)" if native else "e.conversation_id=?"
    args = (session, native) if native else (session,)
    unfiled = ()
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.execute("BEGIN")
        if not native and session:
            for owner, peer in connection.execute(
                "SELECT DISTINCT account,peer FROM events WHERE conversation_id=''"
            ):
                if direct_session(owner, peer) == session:
                    unfiled = (owner, peer)
                    predicate = "(e.conversation_id=? OR (e.conversation_id='' AND e.account=? AND e.peer=?))"
                    args = (session, owner, peer)
                    break
        if through is not None:
            predicate += " AND e.sequence<=?"
            args += (through,)
        sequence, rows = connection.execute(
            "SELECT COALESCE(MAX(sequence),0),COUNT(*) FROM events e WHERE " + predicate, args,
        ).fetchone()
        media_revision = locator_revision = 0
        if rows and connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='retained_media'"
        ).fetchone():
            # A late file can complete an older recall without advancing the WAL.
            # Only receipts for this exact routed event prefix affect its reader.
            media_revision = connection.execute(
                "SELECT COALESCE(MAX(r.rowid),0) FROM retained_media r "
                "CROSS JOIN events e ON e.id=r.event_id AND e.account=r.account AND e.peer=r.peer "
                "WHERE " + predicate, args,
            ).fetchone()[0]
        if rows and connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_locators'"
        ).fetchone():
            locator_revision = connection.execute(
                "SELECT COALESCE(MAX(r.rowid),0) FROM media_locators r "
                "CROSS JOIN events e ON e.id=r.event_id WHERE " + predicate, args,
            ).fetchone()[0]
    if _database_generation(path) != database:
        raise LiveReadSourceChanged("The live database changed while checking the conversation.")
    return LiveSessionPin(database, sequence, rows, native, unfiled, media_revision, locator_revision)


def live_message_conversation(history, identifier):
    uri = _reader_uri(_path(history))
    if not uri:
        return None
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        row = connection.execute(
            "SELECT conversation_id,account,peer FROM events WHERE id=?", (identifier,)
        ).fetchone()
        return (row[0] or direct_session(row[1], row[2]) or None) if row else None


def live_conversation(connection, history, conversations, session):
    """Expose one verified new chat only for an explicit source lookup."""
    if not session or not _SESSION.fullmatch(session) or not _TABLE.fullmatch(conversations):
        return conversations
    if connection.execute(f"SELECT 1 FROM {conversations} WHERE id=?", (session,)).fetchone():
        return conversations
    uri = _reader_uri(_path(history))
    if not uri:
        return conversations
    from .wechat_global_refresh import _has_verified_native_partition

    with closing(sqlite3.connect(uri, uri=True)) as live:
        for owner, peer, route in live.execute(
            "SELECT DISTINCT account,peer,conversation_id FROM events WHERE conversation_id IN (?,'')",
            (session,),
        ):
            group = bool(route and session == _native_group_session(owner, peer))
            if not group and direct_session(owner, peer) != session:
                continue
            key = "account:" + owner
            if not _has_verified_native_partition(connection, key, owner):
                continue
            partition = "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
            connection.execute(f"CREATE TEMP TABLE live_chat AS SELECT * FROM {conversations} LIMIT 0")
            connection.execute(
                "INSERT INTO live_chat VALUES(?,?,?,?,?,?,0,0,0,'','','')",
                (session, partition, key, peer, peer, "group" if group else "direct"),
            )
            connection.execute(
                f"CREATE TEMP VIEW live_chats AS SELECT * FROM {conversations} UNION ALL SELECT * FROM live_chat"
            )
            return "temp.live_chats"
    return conversations


def mark_direct_senders(connection, conversation, rows):
    """Use the native contact registry only for verified Mac or Live rows in this export."""
    from .wechat_macos_recovery import validated_recovery_receipt

    if conversation.get("kind") != "direct" or conversation.get("identity_status") != "Corroborated export ID":
        return
    session = conversation["id"]
    route = _native_direct_route(connection, session)
    if not route or (conversation["account_id"], conversation["peer_id"]) != (route.owner, route.peer):
        return
    owner, peer = route.owner, route.peer
    projected = has_direct_projection(connection)
    for row in rows:
        if (
            row["conversation_id"] != session
            or (row["direction"], row["sender_id"]) not in {("sent", owner), ("received", peer)}
        ):
            continue
        receipt = validated_recovery_receipt(row)
        if receipt:
            if (
                receipt.get("account_id") != owner or receipt.get("peer_id") != peer
                or receipt.get("session_id") != session or receipt.get("authenticated_pages") is not True
                or receipt.get("integrity_check") != "ok"
            ):
                continue
        elif not projected or not connection.execute(
            "SELECT 1 FROM live_capture.events m JOIN temp.live_visible v ON v.sequence=m.sequence "
            "WHERE m.id=? AND m.sender_id=? AND m.direction=? AND m.provenance=? AND m.text=?",
            (row["id"], row["sender_id"], row["direction"], row["provenance"], row["text"]),
        ).fetchone():
            continue
        row["_direct_sender_partition"] = route.partition


def has_direct_projection(connection):
    return connection.execute(
        "SELECT 1 FROM temp.sqlite_master WHERE type='view' AND name='live_direct_events'"
    ).fetchone() is not None


def live_event_source(connection):
    return "temp.live_direct_events" if has_direct_projection(connection) else "live_capture.events"


def live_timeline(connection, history, upstream, conversation, *, verified_events=None, read_pin=None):
    """Overlay authenticated changes only after resolving the archived session."""
    if not _TABLE.fullmatch(upstream):
        raise ValueError("Invalid live timeline source.")
    from .wechat_peer_history import peer_history_timeline

    upstream = peer_history_timeline(connection, upstream, conversation, verified_events=verified_events)
    session = conversation["id"]
    path = _path(history)
    owner = conversation["account_id"]
    peer = conversation["peer_id"]
    if not owner or conversation["account_key"] != "account:" + owner or not peer:
        return upstream
    if read_pin is None:
        read_pin = session_read_pin(history, session)
    if _database_generation(path) != read_pin.database:
        raise LiveReadSourceChanged("The live database changed before reading the conversation.")
    revision = read_pin.sequence
    if not revision:
        return upstream
    native = read_pin.native_session
    if read_pin.unfiled and (
        read_pin.unfiled != (owner, peer) or direct_session(owner, peer) != session
    ):
        raise LiveReadSourceChanged("The new private chat changed during the read.")
    if native:
        route = _native_direct_route(connection, session)
        if not route or (route.session, route.owner, route.peer) != (native, owner, peer):
            raise LiveReadSourceChanged("The native private chat changed during the read.")
    if not any(row[1] == "live_capture" for row in connection.execute("PRAGMA database_list")):
        uri = _reader_uri(path)
        if uri is None:
            raise LiveReadSourceChanged("The live database disappeared before reading the conversation.")
        connection.execute("ATTACH DATABASE ? AS live_capture", (uri,))
        if _database_generation(path) != read_pin.database:
            raise LiveReadSourceChanged("The live database changed while opening the conversation.")
    # A list reader rolls back each room's temporary projection. The read-only
    # attachment survives the savepoint, but no other room may reuse its scope.
    if not connection.execute(
        "SELECT 1 FROM temp.sqlite_master WHERE type='table' AND name='live_scope'"
    ).fetchone():
        connection.execute(
            "CREATE TEMP TABLE live_scope(session TEXT,owner TEXT,peer TEXT,revision INTEGER,"
            "native TEXT,media_revision INTEGER,locator_revision INTEGER)"
        )
        connection.execute("CREATE TEMP TABLE live_visible(sequence INTEGER PRIMARY KEY)")
        connection.execute("INSERT INTO temp.live_scope VALUES(?,?,?,?,?,?,?)",
                           (session, owner, peer, revision, native, read_pin.media_revision, read_pin.locator_revision))
        connection.create_function("live_casefold", 1, str.casefold, deterministic=True)
        if native or read_pin.unfiled:
            # The selected export keeps its own archive. Only authenticated Live
            # rows share this read-time route. Their IDs and payloads stay intact.
            connection.execute(
                "CREATE TEMP VIEW live_direct_events AS SELECT m.sequence,m.id,m.account,m.peer,"
                "s.session AS conversation_id,m.server,m.ordinal,m.sender_id,m.sender_label,m.direction,"
                "m.text,m.time_sort,m.timestamp_value,m.timestamp_label,m.time_basis,m.provenance,m.quality_flags "
                "FROM temp.live_scope s CROSS JOIN live_capture.events m "
                "WHERE m.conversation_id IN (s.session,s.native) AND m.account=s.owner AND m.peer=s.peer "
                "AND m.sequence<=s.revision"
            )
    scope = connection.execute("SELECT * FROM temp.live_scope").fetchone()
    if tuple(scope) != (session, owner, peer, revision, native, read_pin.media_revision, read_pin.locator_revision):
        raise LiveReadSourceChanged("The attached live timeline belongs to a different read boundary.")
    connection.execute("DROP VIEW IF EXISTS temp.live_timeline")
    # Resolve archive overlap once for this exact upstream projection. Names,
    # membership, totals and page reads all use the same bounded set of rows.
    # Push a bounded set of times through each archive layer once. A timestamp
    # only narrows the lookup. Remove a sequence only on a full typed match,
    # even when the original and its recall share a server ID and timestamp.
    connection.execute("DELETE FROM temp.live_visible")
    source = live_event_source(connection)
    indexed = "" if native or read_pin.unfiled else " INDEXED BY live_session_time"
    match = _MATCH.format(digest=live_checksum_sql(connection))
    connection.execute(
        f"INSERT INTO temp.live_visible SELECT m.sequence FROM {source} m "
        "WHERE m.conversation_id=?1 AND m.account=?2 AND m.peer=?3 AND m.sequence<=?4 "
        f"EXCEPT SELECT m.sequence FROM {upstream} a "
        f"CROSS JOIN {source} m{indexed} ON {match} "
        "WHERE a.conversation_id=?1 AND m.conversation_id=?1 AND m.account=?2 AND m.peer=?3 "
        "AND m.sequence<=?4 AND a.time_sort IN ("
        f"SELECT time_sort FROM {source} WHERE conversation_id=?1 AND sequence<=?4)",
        tuple(scope[:4]),
    )
    connection.execute(
        "CREATE TEMP VIEW live_timeline AS SELECT * FROM " + upstream +
        " UNION ALL SELECT m.id,m.conversation_id,m.ordinal,m.sender_id,m.sender_label,m.direction,"
        "m.text,m.time_sort,m.timestamp_value,m.timestamp_label,m.time_basis,m.provenance,"
        "m.quality_flags,live_casefold(m.text) AS search_text FROM temp.live_visible v "
        f"CROSS JOIN {source} m ON m.sequence=v.sequence"
    )
    return "temp.live_timeline"


def archived_live_id(connection, upstream, conversation, identifier):
    """Resolve a previously linked live event after a matching archive publication."""
    if not _TABLE.fullmatch(upstream):
        raise ValueError("Invalid live timeline source.")
    if not any(row[1] == "live_capture" for row in connection.execute("PRAGMA database_list")):
        return None
    if connection.execute(
        "SELECT 1 FROM temp.sqlite_master WHERE type='view' AND name='peer_history_timeline'"
    ).fetchone():
        upstream = "temp.peer_history_timeline"
    match = _MATCH.format(digest=live_checksum_sql(connection))
    matches = connection.execute(
        f"SELECT a.id FROM {live_event_source(connection)} m JOIN {upstream} a ON " + match
        + " WHERE m.id=? AND m.conversation_id=? AND m.peer=? AND m.account=? LIMIT 2",
        (identifier, conversation["id"], conversation["peer_id"], conversation["account_id"]),
    ).fetchall()
    return matches[0][0] if len(matches) == 1 else None
