"""Read a verified iPad checkpoint as an additive layer over the existing timeline.

Code version: v1.2.0-codex.0
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace

from .wechat_archive import _identifier, wechat_history_partition_fingerprint
from .wechat_macos_recovery_bank import _identity
from .wechat_resource_details import COLUMNS as COLUMNS, row_sha256
from .wechat_resource_index import _APP_LABEL_FIELDS, _LABELS
from .wechat_secondary_completions import CONVERSATION_COLUMNS


FILENAME = "ipad_supplement.sqlite3"
MESSAGE_TABLE = "ipad_timeline_messages"
CONVERSATION_TABLE = "ipad_timeline_conversations"
_NAME = re.compile(r"(?:(?:main|temp)\.)?[A-Za-z_][A-Za-z0-9_]*")
_HEX = re.compile(r"[0-9a-f]{64}")
_MESSAGE_FIELDS = """
 id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
 sender_id TEXT, sender_label TEXT NOT NULL, direction TEXT NOT NULL, text TEXT NOT NULL,
 time_sort REAL NOT NULL, timestamp_value TEXT NOT NULL, timestamp_label TEXT NOT NULL,
 time_basis TEXT NOT NULL, provenance TEXT NOT NULL, quality_flags TEXT NOT NULL,
 search_text TEXT NOT NULL
"""
SCHEMA = f"""
CREATE TABLE messages({_MESSAGE_FIELDS});
CREATE INDEX ipad_message_time ON messages(conversation_id,time_sort,ordinal,id);
CREATE TABLE repairs({_MESSAGE_FIELDS});
CREATE INDEX ipad_repair_scope ON repairs(conversation_id,id);
CREATE TABLE repair_targets(id TEXT PRIMARY KEY,original_sha256 TEXT NOT NULL);
CREATE TABLE conversations (
 id TEXT PRIMARY KEY,partition_id TEXT NOT NULL,account_key TEXT NOT NULL,
 peer_id TEXT NOT NULL,title TEXT NOT NULL,kind TEXT NOT NULL,
 message_count INTEGER NOT NULL,first_sort REAL NOT NULL,last_sort REAL NOT NULL,
 first_time TEXT NOT NULL,last_time TEXT NOT NULL,latest_text TEXT NOT NULL
);
CREATE TABLE archive_info(key TEXT PRIMARY KEY,value TEXT NOT NULL);
"""


def baseline_sha256(history_path):
    """Pin the upstream readers and their complete input set, excluding this layer."""
    from .wechat_browser_snapshot import _code_fingerprint
    from .wechat_conversation_events import _inputs

    history = Path(history_path)
    inputs = _inputs(SimpleNamespace(path=history))
    inputs.pop(str(history.with_name(FILENAME).resolve()), None)
    return hashlib.sha256(json.dumps(
        [_code_fingerprint(), inputs], sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()


def ipad_message_conversation(history_path, message_id):
    target = Path(history_path).with_name(FILENAME)
    try:
        if _identity(target, optional=True) is None:
            return None
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro&immutable=1", uri=True)) as source:
            source.execute("PRAGMA trusted_schema=OFF")
            if source.execute("SELECT type FROM sqlite_master WHERE name='messages'").fetchone() != ("table",):
                return None
            row = source.execute("SELECT conversation_id FROM messages WHERE id=?", (message_id,)).fetchone()
            return row[0] if row else None
    except (OSError, ValueError, sqlite3.Error):
        return None


def can_repair(original, candidate, original_sha256):
    """Replace only a still-generic original with proven text at the same native event."""
    if not original or row_sha256(original) != original_sha256:
        return False
    if any(original[key] != candidate[key] for key in (
        "id", "conversation_id", "ordinal", "direction", "time_sort", "timestamp_value", "time_basis",
    )):
        return False
    if original["sender_id"] and original["sender_id"] != candidate["sender_id"]:
        return False
    old, new = (json.loads(row["provenance"]) for row in (original, candidate))
    reference = old.get("resource_reference", {})
    server = str(old.get("server_id", ""))
    from .wechat_reconcile import _APP_TEXT_KINDS, _TEXT_METADATA_FIELDS

    receipt = new.get("ipad_supplement")
    if (
        not isinstance(receipt, dict) or not receipt.get("account_id") or not receipt.get("peer_id")
        or not isinstance(reference, dict)
        or reference.get("account_id") != receipt["account_id"] or reference.get("peer_id") != receipt["peer_id"]
        or type(old.get("unix_timestamp")) is not int or new.get("unix_timestamp") != old["unix_timestamp"]
        or old.get("text_extraction_kind") != "resource_placeholder"
        or old.get("message_type") != new.get("message_type")
        or re.fullmatch(r"[1-9][0-9]*", server) is None or str(new.get("server_id", "")) != server
        or _LABELS.get(reference.get("kind")) != original["text"]
        or any(old.get(key) for key in _TEXT_METADATA_FIELDS)
    ):
        return False
    if new.get("text_extraction_kind") == "resource_placeholder":
        upgraded = new.get("resource_reference")
        # The prior generic Type 49 card may become an identified file attachment.
        # Every concrete name, resource coordinate and scope must remain intact.
        if not isinstance(upgraded, dict) or old["message_type"] != 49:
            return False
        changed_kind = reference["kind"] == "app" and upgraded.get("kind") == "file"
        if any(
            upgraded.get(key) != value for key, value in reference.items()
            if value not in (None, "") and not (changed_kind and key in {"kind", "label"})
        ):
            return False
        if candidate["text"] != _LABELS.get(upgraded.get("kind")):
            return False
        from .wechat_resources import _app_card_text, _card_label

        if upgraded.get("kind") == "file":
            return bool(_card_label(upgraded.get("filename"))) and not reference.get("filename")
        if upgraded.get("kind") != "app":
            return False
        old_label, old_publisher = _app_card_text(reference)
        label, publisher = _app_card_text(upgraded)
        return (label != old_label and old_label == "App message") or (bool(publisher) and not old_publisher)
    return (
        not any(reference.get(field) for field in (
            *_APP_LABEL_FIELDS, "filename", "checksum_md5", "file_extension", "byte_size", "app_subtype",
        ))
        and bool(candidate["text"].strip()) and candidate["text"] not in _LABELS.values()
        and new.get("text_extraction_kind") in {"plain_text", "system_text", *_APP_TEXT_KINDS}
    )


def _usable_scope(connection, scope, current):
    owner = scope["account_key"].removeprefix("account:")
    peer = scope["peer_id"]
    if (
        not owner or not peer or scope["account_key"] != "account:" + owner
        or scope["partition_id"] != "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
        or scope["kind"] != ("group" if peer.endswith(("@chatroom", "@im.chatroom")) else "direct")
    ):
        return False
    if current is not None:
        return all(current[key] == scope[key] for key in ("account_key", "partition_id", "peer_id", "kind"))
    return scope["id"] == "wechat:" + _identifier(scope["partition_id"], peer) and bool(connection.execute(
        "SELECT 1 FROM main.partitions WHERE id=? AND account_key=? AND account_id=? "
        "AND identity_status='Verified archive ID'", (scope["partition_id"], scope["account_key"], owner),
    ).fetchone())


def _covers_ipad_content(upstream_raw, ipad_raw):
    """Keep a readable iPad body when a later upstream observation is less complete."""
    from .wechat_reconcile import _TEXT_METADATA_FIELDS

    upstream, ipad = json.loads(upstream_raw), json.loads(ipad_raw)
    fields = ("message_type", "text_extraction_kind", "resource_reference", *_TEXT_METADATA_FIELDS)
    return all(upstream.get(key) == ipad[key] for key in fields if ipad.get(key) is not None)


def _exclude_new_upstream_events(connection, upstream, scope):
    """Probe one indexed conversation/time window after an upstream publication."""
    identifier = scope["id"]
    low, high = connection.execute(
        "SELECT min(time_sort),max(time_sort) FROM ipad_data.messages WHERE conversation_id=?", (identifier,),
    ).fetchone()
    if low is None:
        return
    connection.execute(
        "INSERT OR IGNORE INTO ipad_suppressed SELECT b.id FROM " + upstream
        + " b WHERE b.conversation_id=? AND b.id IN (SELECT id FROM ipad_data.messages WHERE conversation_id=?)",
        (identifier, identifier),
    )
    connection.execute(
        "INSERT OR IGNORE INTO ipad_suppressed SELECT m.id FROM " + upstream
        + " b CROSS JOIN ipad_data.messages m WHERE b.conversation_id=? AND b.time_sort BETWEEN ? AND ? "
        "AND m.conversation_id=b.conversation_id AND m.time_sort=b.time_sort "
        "AND b.text=m.text AND b.direction=m.direction AND (coalesce(m.sender_id,'')='' OR b.sender_id=m.sender_id) "
        "AND CAST(json_extract(b.provenance,'$.server_id') AS TEXT)=json_extract(m.provenance,'$.server_id') "
        "AND json_type(b.provenance,'$.macos_recovery') IS NULL AND _ipad_covers_content(b.provenance,m.provenance)",
        (identifier, low, high),
    )


def _match_published_mac_cards(connection, upstream, scope):
    # Only the validated, attached native bank owns this unique account/peer/server index.
    # Read complete rows only for server IDs actually present on both devices.
    from .wechat_ipad_card_union import merge_native_cards

    owner, peer = scope["account_key"].removeprefix("account:"), scope["peer_id"]
    pairs = connection.execute(
        "SELECT k.server_id,k.message_id,min(m.id) FROM ipad_data.messages m "
        "CROSS JOIN macos_recovery_bank.event_keys k ON k.account_id=? AND k.peer_id=? "
        "AND k.server_id=CAST(json_extract(m.provenance,'$.server_id') AS TEXT) "
        "WHERE m.conversation_id=? GROUP BY k.server_id,k.message_id HAVING count(*)=1",
        (owner, peer, scope["id"]),
    )
    for server, mac_id, ipad_id in pairs:
        visible = connection.execute(
            "SELECT * FROM " + upstream + " WHERE conversation_id=? AND id=? LIMIT 2",
            (scope["id"], mac_id),
        ).fetchall()
        mac = connection.execute(
            "SELECT * FROM macos_recovery_bank.messages WHERE id=? AND conversation_id=?",
            (mac_id, scope["id"]),
        ).fetchone()
        if mac is None or len(visible) != 1 or any(visible[0][k] != mac[k] for k in COLUMNS):
            continue
        ipad = connection.execute("SELECT * FROM ipad_data.messages WHERE id=?", (ipad_id,)).fetchone()
        joined = merge_native_cards(ipad, mac, owner, peer, server)
        if joined is None:
            continue
        if ipad_id != mac_id and connection.execute(
            "SELECT 1 FROM " + upstream + " WHERE conversation_id=? AND id=? LIMIT 1", (scope["id"], ipad_id),
        ).fetchone():
            continue
        connection.execute("DELETE FROM ipad_suppressed WHERE id=?", (ipad_id,))
        connection.execute("INSERT INTO ipad_card_aliases VALUES(?,?,?)", (mac_id, ipad_id, scope["id"]))
        connection.execute(
            "INSERT INTO ipad_card_rows VALUES(" + ",".join("?" for _ in COLUMNS) + ")",
            tuple(joined[key] for key in COLUMNS),
        )


def displayed_message_id(connection, message_id):
    if connection.execute("SELECT 1 FROM temp.sqlite_master WHERE name='ipad_card_aliases'").fetchone():
        row = connection.execute("SELECT preferred FROM ipad_card_aliases WHERE id=?", (message_id,)).fetchone()
        if row:
            return row[0]
    return message_id


def _summary(connection, original, scope):
    """Apply only visible additions to upstream statistics and preserve existing titles."""
    params = (scope["id"],)
    additions = connection.execute("SELECT COUNT(*) FROM ipad_additions WHERE conversation_id=?", params).fetchone()[0]
    if additions == 0:
        return None
    values = dict(original or scope)
    first, last = [
        connection.execute(
            "SELECT time_sort,timestamp_value,text FROM ipad_additions WHERE conversation_id=? "
            f"ORDER BY time_sort {direction},ordinal {direction},id {direction} LIMIT 1", params,
        ).fetchone() for direction in ("ASC", "DESC")
    ]
    shadows = connection.execute(
        "SELECT count(*) FROM ipad_card_aliases WHERE conversation_id=?", params,
    ).fetchone()[0]
    values["message_count"] = (original["message_count"] if original else 0) + additions - shadows
    if original is None or 0 < first[0] < values["first_sort"] or values["first_sort"] == 0:
        values.update(first_sort=first[0], first_time=first[1])
    if original is None or last[0] > values["last_sort"]:
        values.update(last_sort=last[0], last_time=last[1], latest_text=last[2][:300])
    elif shadows and last[0] == values["last_sort"]:
        endpoint = connection.execute(
            "SELECT text FROM ipad_timeline_messages WHERE conversation_id=? AND time_sort=? "
            "ORDER BY ordinal DESC,id DESC LIMIT 1", (scope["id"], values["last_sort"]),
        ).fetchone()
        if endpoint:
            values["latest_text"] = endpoint[0][:300]
    return tuple(values[key] for key in CONVERSATION_COLUMNS)


def attach_ipad_supplement(
    connection, history_path, conversations, messages, *, conversation_id=None,
    account="", kind="all",
):
    """Preserve all upstream rows unless a verified exact placeholder is still active."""
    target = Path(history_path).with_name(FILENAME)
    if not target.exists() and not target.is_symlink():
        return conversations, messages, "absent"
    if not _NAME.fullmatch(conversations) or not _NAME.fullmatch(messages):
        raise ValueError("Invalid upstream iPad timeline identifier.")
    try:
        identity = _identity(target)
        attached = {row[1]: row[2] for row in connection.execute("PRAGMA database_list")}
        if "ipad_data" in attached:
            if Path(attached["ipad_data"]) != target.absolute():
                raise ValueError("Another database owns the iPad SQL alias.")
            prior = connection.execute("SELECT identity FROM temp.ipad_catalog_identity").fetchone()
            if prior is None or json.loads(prior[0]) != identity:
                raise ValueError("The attached iPad publication changed.")
            for view in (CONVERSATION_TABLE, MESSAGE_TABLE, "ipad_additions"):
                connection.execute("DROP VIEW IF EXISTS temp." + view)
            for table in ("ipad_scopes", "ipad_suppressed", "ipad_active_repairs", "ipad_summaries", "ipad_card_aliases", "ipad_card_rows"):
                connection.execute("DROP TABLE IF EXISTS temp." + table)
        else:
            connection.execute("ATTACH DATABASE ? AS ipad_data", (target.absolute().as_uri() + "?mode=ro&immutable=1",))
            connection.execute("CREATE TEMP TABLE ipad_catalog_identity(identity TEXT NOT NULL)")
            connection.execute("INSERT INTO ipad_catalog_identity VALUES(?)", (json.dumps(identity),))
        ordinary = {row[0] for row in connection.execute(
            "SELECT name FROM ipad_data.sqlite_master WHERE type='table' AND upper(sql) NOT LIKE '%VIRTUAL%'"
        )}
        if not {"messages", "repairs", "repair_targets", "conversations", "archive_info"} <= ordinary:
            raise ValueError("The iPad supplement needs its original physical tables.")
        metadata = dict(connection.execute("SELECT key,value FROM ipad_data.archive_info"))
        if metadata["format"] != "1" or metadata["history_partitions_sha256"] != wechat_history_partition_fingerprint(connection):
            raise ValueError("The iPad supplement lost its verified archive partitions.")
        if not _HEX.fullmatch(metadata["baseline_sha256"]):
            raise ValueError("The iPad supplement has no upstream baseline.")
        fast = metadata["baseline_sha256"] == baseline_sha256(history_path)
        if not fast:
            connection.create_function("_ipad_covers_content", 2, _covers_ipad_content, deterministic=True)
        conditions = (" WHERE id=?", (conversation_id,)) if conversation_id else ("", ())
        if account and not conversation_id:
            conditions = (
                (" WHERE account_key=?", (account,)) if kind == "all"
                else (" WHERE account_key=? AND kind=?", (account, kind))
            )
        scopes = connection.execute("SELECT * FROM ipad_data.conversations" + conditions[0], conditions[1]).fetchall()
        if not scopes:
            return conversations, messages, "absent"
        connection.execute("CREATE TEMP TABLE ipad_scopes(id TEXT PRIMARY KEY)")
        connection.execute("CREATE TEMP TABLE ipad_suppressed(id TEXT PRIMARY KEY)")
        connection.execute(
            "CREATE TEMP TABLE ipad_card_aliases(id TEXT PRIMARY KEY,preferred TEXT UNIQUE NOT NULL,"
            "conversation_id TEXT NOT NULL)"
        )
        connection.execute("CREATE INDEX temp.ipad_card_alias_scope ON ipad_card_aliases(conversation_id)")
        connection.execute("CREATE TEMP TABLE ipad_card_rows AS SELECT * FROM ipad_data.messages WHERE 0")
        connection.execute("CREATE UNIQUE INDEX temp.ipad_card_row_id ON ipad_card_rows(id)")
        connection.execute("CREATE INDEX temp.ipad_card_row_scope ON ipad_card_rows(conversation_id,time_sort,ordinal,id)")
        connection.execute("CREATE TEMP TABLE ipad_active_repairs(id TEXT PRIMARY KEY)")
        connection.execute("CREATE TEMP TABLE ipad_summaries AS SELECT * FROM ipad_data.conversations WHERE 0")
        connection.execute("CREATE UNIQUE INDEX temp.ipad_summary_id ON ipad_summaries(id)")
        connection.execute(
            "CREATE TEMP VIEW ipad_additions AS SELECT m.* FROM ipad_data.messages m "
            "JOIN ipad_scopes s ON s.id=m.conversation_id "
            "WHERE NOT EXISTS(SELECT 1 FROM ipad_suppressed d WHERE d.id=m.id) "
            "AND NOT EXISTS(SELECT 1 FROM ipad_card_rows r WHERE r.id=m.id) UNION ALL SELECT * FROM ipad_card_rows"
        )
        connection.execute(
            "CREATE TEMP VIEW ipad_timeline_messages AS SELECT b.* FROM " + messages + " b WHERE NOT EXISTS("
            "SELECT 1 FROM ipad_active_repairs r WHERE r.id=b.id) AND NOT EXISTS("
            "SELECT 1 FROM ipad_card_aliases a WHERE a.id=b.id) UNION ALL SELECT * FROM ipad_additions "
            "UNION ALL SELECT m.* FROM ipad_data.repairs m JOIN ipad_active_repairs r ON r.id=m.id"
        )
        mac_bank_ready = "macos_recovery_bank" in attached and connection.execute(
            "SELECT 1 FROM temp.sqlite_master WHERE type='view' AND name='macos_recovery_bank_timeline_messages'"
        ).fetchone()
        for scope in scopes:
            session = scope["id"]
            original = connection.execute("SELECT * FROM " + conversations + " WHERE id=?", (session,)).fetchone()
            if not _usable_scope(connection, scope, original):
                continue
            connection.execute("INSERT INTO ipad_scopes VALUES(?)", (session,))
            if not fast:
                _exclude_new_upstream_events(connection, messages, scope)
            if mac_bank_ready:
                _match_published_mac_cards(connection, messages, scope)
            for repair in connection.execute(
                "SELECT m.*,t.original_sha256 FROM ipad_data.repairs m JOIN ipad_data.repair_targets t ON t.id=m.id "
                "WHERE m.conversation_id=?", (session,),
            ):
                upstream = connection.execute(
                    "SELECT * FROM " + messages + " WHERE id=? AND conversation_id=?", (repair["id"], session),
                ).fetchone()
                if can_repair(upstream, repair, repair["original_sha256"]):
                    connection.execute("INSERT INTO ipad_active_repairs VALUES(?)", (repair["id"],))
            summary = _summary(connection, original, scope)
            if summary:
                connection.execute("INSERT INTO ipad_summaries VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", summary)
        connection.execute(
            "CREATE TEMP VIEW ipad_timeline_conversations AS SELECT c.* FROM " + conversations
            + " c WHERE NOT EXISTS(SELECT 1 FROM ipad_summaries s WHERE s.id=c.id) UNION ALL SELECT * FROM ipad_summaries"
        )
        if _identity(target) != identity:
            raise ValueError("The iPad supplement changed while opening its timeline.")
        return CONVERSATION_TABLE, MESSAGE_TABLE, "ready"
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError):
        return conversations, messages, "invalid"


def mark_source_context(connection, rows):
    """Attach presentation labels only to the exact rows selected from the iPad catalog."""
    if not rows or not connection.execute(
        "SELECT 1 FROM temp.sqlite_master WHERE type='view' AND name=?", (MESSAGE_TABLE,),
    ).fetchone():
        return
    if connection.execute("SELECT 1 FROM ipad_card_aliases LIMIT 1").fetchone():
        for row in rows:
            alias = connection.execute(
                "SELECT a.id,r.provenance FROM ipad_card_aliases a JOIN ipad_card_rows r ON r.id=a.preferred "
                "WHERE a.preferred=?", (row["id"],),
            ).fetchone()
            if alias and row.get("provenance") == alias[1]:
                row["ipad_mac_card_union"] = json.loads(alias[1])["ipad_mac_card_union"]
                if alias[0] != row["id"]:
                    row["ipad_card_source_alias"] = alias[0]
    for row in rows:
        raw = row.get("provenance")
        if not isinstance(raw, str) or '"ipad_supplement"' not in raw:
            continue
        found = connection.execute(
            "SELECT provenance FROM ipad_additions WHERE id=? UNION ALL SELECT r.provenance "
            "FROM ipad_data.repairs r JOIN ipad_active_repairs a ON a.id=r.id WHERE r.id=?", (row["id"], row["id"]),
        ).fetchone()
        if found is None or found[0] != raw:
            continue
        receipt = json.loads(raw).get("ipad_supplement")
        if isinstance(receipt, dict) and all(isinstance(receipt.get(k), str) and receipt[k] for k in ("snapshot_id", "source_file")):
            row.update(source_label="iPad archive", source_file=receipt["source_file"],
                       source_snapshot_id=receipt["snapshot_id"], backup_id=receipt["snapshot_id"])
