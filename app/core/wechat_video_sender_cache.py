"""Index independent Mac video sender evidence for bounded, read-only page lookups.

Code version: v1.0.0-codex.0
"""

from contextlib import closing
from itertools import batched
import os
from pathlib import Path
import sqlite3

from .wechat_browser_snapshot import (
    _cache_file_state, _cache_storage, _directory_identity, ensure_owner_only,
)
from .wechat_mac_refresh_projection import _table, is_native_server_id
from .wechat_video_media_evidence import iter_video_media_evidence


_RULE = 1
_SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    owner TEXT, room TEXT, source TEXT, snapshot TEXT NOT NULL, rule INTEGER NOT NULL,
    PRIMARY KEY (owner, room, source)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS videos (
    owner TEXT, room TEXT, source TEXT, local_id INTEGER, server TEXT NOT NULL,
    epoch INTEGER NOT NULL, media TEXT NOT NULL, native TEXT NOT NULL, nearby INTEGER NOT NULL,
    PRIMARY KEY (owner, room, source, local_id, server, epoch, media, native)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS video_event ON videos(owner, room, server, epoch);
CREATE INDEX IF NOT EXISTS video_cohort ON videos(owner, room, media, native, server);
"""
_SAVED = "SELECT snapshot, rule FROM sources WHERE owner=? AND room=? AND source=?"


def video_sender_cache_path(history):
    return Path(history).parent / "browser_cache" / "video_sender_evidence.sqlite3"


def _open(path, *, create):
    if create:
        _cache_storage(path.parent)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
            if os.name == "nt":
                ensure_owner_only(path)
    else:
        _directory_identity(path.parent)
    _cache_file_state(path)
    connection = sqlite3.connect(
        path.absolute().as_uri() + ("?mode=rw" if create else "?mode=ro"),
        uri=True, timeout=3 if create else 0.2,
    )
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        if create:
            connection.executescript(_SCHEMA)
        else:
            connection.execute("PRAGMA query_only=ON")
    except BaseException:
        connection.close()
        raise
    return connection


def observe_video_source(history, database, scope, *, context, check_cancel=None):
    """Replace one room/shard atomically. An identical authenticated input costs one lookup."""
    if scope.kind != "group" or _table(scope.peer_id) not in context.tables:
        return
    context.require_current(database, scope.account_id)
    source_key = (scope.account_id, scope.peer_id, database.source["source_id"])
    fingerprint = (database.source["snapshot_id"], _RULE)
    with closing(_open(video_sender_cache_path(history), create=True)) as connection:
        before = connection.execute(_SAVED, source_key).fetchone()
        if before == fingerprint:
            return
        # Scan outside the writer transaction. Readers can use the last complete observation set.
        observations = [
            (*source_key, row["source"]["local_id"], row["server_id"], row["unix_timestamp"],
             row["media_account_id"], row["native_sender_id"], int(row["nearby_sender_agrees"]))
            for row in iter_video_media_evidence(
                database, scope, context=context, check_cancel=check_cancel
            )
        ]
        if check_cancel:
            check_cancel()
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(_SAVED, source_key).fetchone()
            if current != before:
                return
            if not database.partial or (current and current[1] != _RULE):
                connection.execute(
                    "DELETE FROM videos WHERE owner=? AND room=? AND source=?", source_key,
                )
            # Partial snapshots retain contradictory native/media values, even at the same local ID.
            connection.executemany(
                "INSERT OR REPLACE INTO videos VALUES(?,?,?,?,?,?,?,?,?)", observations,
            )
            connection.execute(
                "INSERT OR REPLACE INTO sources VALUES(?,?,?,?,?)", (*source_key, *fingerprint),
            )


def video_sender_candidates(history, owner_id, peer_id, events):
    """Suggest a media account only for an exact event corroborated by independent native evidence."""
    if not owner_id or not peer_id or not peer_id.endswith(("@chatroom", "@im.chatroom")):
        return {}
    events = {
        (str(server), epoch) for server, epoch in events
        if is_native_server_id(str(server)) and type(epoch) is int and epoch > 0
    }
    if not events:
        return {}
    scope = (owner_id, peer_id)
    results = {}
    try:
        with closing(_open(video_sender_cache_path(history), create=False)) as db:
            db.execute("BEGIN")
            if db.execute(
                "SELECT 1 FROM sources WHERE owner=? AND room=? AND rule<>? LIMIT 1",
                (*scope, _RULE),
            ).fetchone():
                return {}
            for batch in batched(events, 200):
                values = ",".join("(?,?)" for _ in batch)
                params = tuple(value for pair in batch for value in pair)
                # Any direct author, conflicting timestamp or conflicting media account for the
                # same server ID vetoes the hint. Check the candidate account on a separate
                # video in this room and suppress it when that cohort has a known mismatch.
                rows = db.execute(f"""
                    WITH wanted(server,epoch) AS (VALUES {values}),
                         candidates AS (
                        SELECT w.server,w.epoch,min(v.media) AS media
                          FROM wanted w JOIN videos v ON v.server=w.server
                         WHERE v.owner=? AND v.room=?
                         GROUP BY w.server,w.epoch
                        HAVING min(v.epoch)=w.epoch AND max(v.epoch)=w.epoch
                           AND min(v.media)<>'' AND min(v.media)=max(v.media)
                           AND max(v.native)='' AND max(v.nearby)=1
                    )
                    SELECT c.server,c.epoch,c.media FROM candidates c
                     WHERE EXISTS (
                        SELECT 1 FROM videos WHERE owner=? AND room=? AND media=c.media
                           AND native=c.media AND server<>c.server
                     ) AND NOT EXISTS (
                        SELECT 1 FROM videos WHERE owner=? AND room=? AND media=c.media
                           AND native<>'' AND native<>c.media
                     )
                """, (*params, *scope, *scope, *scope))
                results.update(((server, epoch), sender) for server, epoch, sender in rows)
    except (OSError, ValueError, sqlite3.Error):
        return {}
    return results
