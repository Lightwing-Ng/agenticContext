"""Project authenticated Mac messages from sibling source sessions into a native chat.

Code version: v1.0.0-codex.0
"""

from collections import OrderedDict
import hashlib
import json
from threading import RLock

from .wechat_macos_recovery import _SQL
from .wechat_recall_notices import recall_notice


# Cache only compact row IDs from a pinned, fully accepted timeline.
_CACHE = OrderedDict()
_CACHE_LOCK = RLock()
_MAX_CACHE_BYTES = 12 * 1024**2
_MAX_CACHE_SCOPES = 64


_COLUMNS = (
    "ordinal,sender_id,sender_label,direction,text,time_sort,timestamp_value,"
    "timestamp_label,time_basis,provenance,quality_flags,search_text"
)


def _siblings(connection, session, account, peer):
    partition = "ios-" + hashlib.md5(account.encode(), usedforsecurity=False).hexdigest()
    return [
        r[0] for r in connection.execute(
            "SELECT s.id FROM main.conversations n JOIN main.partitions p ON n.partition_id=p.id "
            "JOIN main.conversations s ON s.account_key=n.account_key AND s.peer_id=n.peer_id "
            "AND s.kind=n.kind AND s.id!=n.id JOIN main.partitions q ON q.id=s.partition_id "
            "JOIN macos_recovery_bank.conversations b ON b.id=s.id AND b.account_key=s.account_key "
            "AND b.peer_id=s.peer_id AND b.kind=s.kind AND b.partition_id=s.partition_id "
            "WHERE n.id=? AND n.account_key=? AND n.peer_id=? AND n.partition_id=? "
            "AND n.kind IN ('group','direct') AND p.identity_status='Verified archive ID' "
            "AND p.account_id=? AND p.account_key=n.account_key AND q.account_id=p.account_id "
            "AND q.account_key=n.account_key AND q.identity_status='Corroborated export ID' "
            "AND NOT EXISTS(SELECT 1 FROM main.conversations other WHERE other.partition_id=n.partition_id "
            "AND other.peer_id=n.peer_id AND other.kind=n.kind AND other.id!=n.id)",
            (session, "account:" + account, peer, partition, account),
        )
    ]


def peer_history_timeline(connection, upstream, conversation, *, verified_events=None):
    """Extend one native view, retaining each accepted event's source ID and proof."""
    if not _SQL.fullmatch(upstream):
        raise ValueError("Unsupported conversation timeline.")
    conversation = dict(conversation)
    owner, peer = conversation.get("account_id"), conversation.get("peer_id")
    session = conversation.get("id")
    if not owner or not peer or conversation.get("account_key") != "account:" + owner:
        return upstream
    if not connection.execute(
        "SELECT 1 FROM temp.sqlite_master WHERE type='table' AND name='macos_recovery_bank_validated'"
    ).fetchone():
        return upstream
    siblings = _siblings(connection, session, owner, peer)
    if not siblings:
        return upstream

    # Compare numeric event identity once over the selected conversation. A
    # recall can reuse its original's server ID and must keep both phases.
    connection.execute("DROP VIEW IF EXISTS temp.peer_history_timeline")
    connection.execute(
        "CREATE TEMP TABLE IF NOT EXISTS peer_history_events("
        "id TEXT PRIMARY KEY,session TEXT NOT NULL,server TEXT,recall INTEGER) WITHOUT ROWID"
    )
    connection.execute("DELETE FROM temp.peer_history_events")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS temp.peer_history_server ON peer_history_events(server,recall)"
    )
    key = None
    if verified_events and verified_events.get("fingerprint") and verified_events.get("status") in {"ready", "built"}:
        layers = tuple(row[0] for row in connection.execute(
            "SELECT sql FROM temp.sqlite_master WHERE type='view' "
            "AND name NOT IN ('live_timeline','peer_history_timeline') ORDER BY name"
        ))
        key = (session, owner, peer, tuple(sorted(siblings)), upstream, layers,
               verified_events["fingerprint"], verified_events["display_count"])
    with _CACHE_LOCK:
        saved = _CACHE.get(key)
        if saved is not None:
            _CACHE.move_to_end(key)
    if saved is None:
        _collect_missing(connection, upstream, session, owner, peer, siblings)
        if key is not None:
            count = connection.execute("SELECT COUNT(*) FROM temp.peer_history_events").fetchone()[0]
            if count * 32 <= _MAX_CACHE_BYTES:
                ids = b"".join(bytes.fromhex(row[0]) for row in connection.execute(
                    "SELECT id FROM temp.peer_history_events"
                ))
                with _CACHE_LOCK:
                    _CACHE[key] = ids
                    _CACHE.move_to_end(key)
                    while len(_CACHE) > _MAX_CACHE_SCOPES or sum(map(len, _CACHE.values())) > _MAX_CACHE_BYTES:
                        _CACHE.popitem(last=False)
    else:
        connection.executemany("INSERT INTO temp.peer_history_events(id,session) VALUES(?,?)",
                               ((saved[i:i+32].hex(), session) for i in range(0, len(saved), 32)))
    if not connection.execute("SELECT 1 FROM temp.peer_history_events LIMIT 1").fetchone():
        return upstream
    fields = ",".join("m." + name for name in _COLUMNS.split(","))
    connection.execute(
        "CREATE TEMP VIEW peer_history_timeline AS SELECT * FROM " + upstream
        + " UNION ALL SELECT m.id,k.session AS conversation_id," + fields
        + " FROM temp.peer_history_events k CROSS JOIN macos_recovery_bank.messages m WHERE m.id=k.id"
    )
    return "temp.peer_history_timeline"


def _collect_missing(connection, upstream, session, owner, peer, siblings):
    def is_recall(text, provenance):
        return int(recall_notice(text, json.loads(provenance), peer_id=peer) is not None)
    connection.create_function("peer_history_recall", 2, is_recall, deterministic=True)
    phase = ("CASE WHEN json_extract(m.provenance,'$.message_type') IN (10000,10002) "
             "THEN peer_history_recall(m.text,m.provenance) ELSE 0 END")
    # Shadow replacements require their original source stub at the same
    # coordinates. They are available only through their owning conversation.
    has_shadows = connection.execute(
        "SELECT 1 FROM macos_recovery_bank.sqlite_master WHERE type='table' AND name='shadow_replacements'"
    ).fetchone()
    shadow = (" AND NOT EXISTS(SELECT 1 FROM macos_recovery_bank.shadow_replacements s "
              "WHERE s.original_id=m.id)") if has_shadows else ""
    for source_session in siblings:
        connection.execute(
            "INSERT INTO temp.peer_history_events SELECT m.id,?,k.server_id," + phase
            + " FROM macos_recovery_bank.messages m JOIN macos_recovery_bank.event_keys k "
              "ON k.message_id=m.id WHERE m.conversation_id=? AND k.account_id=? AND k.peer_id=?"
            + shadow,
            (session, source_session, owner, peer),
        )
    connection.execute(
        "DELETE FROM temp.peer_history_events WHERE (server,recall) IN "
        "(SELECT CAST(json_extract(m.provenance,'$.server_id') AS TEXT)," + phase
        + " FROM " + upstream + " m WHERE m.conversation_id=? AND json_valid(m.provenance))",
        (session,),
    )
