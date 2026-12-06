"""Identify new archive groups from authenticated native Mac WeChat databases.

Code version: v1.0.1-codex.0
"""

from __future__ import annotations

from collections import Counter
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import re

from . import wechat_mac_refresh_source as native
from . import wechat_macos_recovery as legacy
from . import wechat_macos_recovery_bank as bank
from .wechat_contacts import classify_wechat_identifier
from .wechat_group_roster_source import _SAFE_TAILS, _read_members
from .wechat_mac_refresh_projection import _name_proof, _owner_row, _table


_SESSION_PATH = "db_storage/session/session.db"
_CONTACT_PATH = "db_storage/contact/contact.db"
_MAX_GROUPS = 10_000
_MAX_TITLE_BYTES = 64 * 1024
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class NativeGroupCandidate:
    """A current group observed in the owner's native session and contact stores."""

    account_id: str
    peer_id: str
    title: str
    account_directory: str = field(repr=False)
    session: dict = field(repr=False)
    contact: dict = field(repr=False)


def _object(value, fields):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ValueError("The native group discovery evidence has an invalid shape.")
    return value


def _positive_integer(value):
    return type(value) is int and value > 0


def _group_peer(value):
    return isinstance(value, str) and len(value) <= 1024 and (
        classify_wechat_identifier(value)["kind"] == "group"
    )


def _ordinary_table(connection, table):
    sql = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,),
    ).fetchone()
    return bool(sql and sql[0] and "VIRTUAL TABLE" not in sql[0].upper())


def _checked_source(source, owner, relative_path, table):
    try:
        legacy._validate_source(source)
    except TypeError:
        raise ValueError("The native group discovery source has an invalid shape.") from None
    expected_source_id = "macos-refresh-" + hashlib.sha256(
        f"{owner}\0{relative_path}".encode()
    ).hexdigest()[:32]
    expected_snapshot_id = "committed-" + hashlib.sha256(
        (source["main_sha256"] + source["wal_sha256"]).encode()
    ).hexdigest()
    if (
        source["database_relative_path"] != relative_path or source["table"] != table
        or source["source_id"] != expected_source_id
        or source["snapshot_id"] != expected_snapshot_id
    ):
        raise ValueError("The native group discovery source does not match its account or table.")
    return source


def _database_source(database, owner, directory, relative_path, table):
    if database.account_directory != directory or database.wal_tail_status not in _SAFE_TAILS:
        raise native.RefreshError("The group discovery snapshot has an unverified source boundary.")
    return _checked_source(dict(database.source, table=table), owner, relative_path, table)


def _group_sessions(connection, known_peers):
    if not all(_ordinary_table(connection, name) for name in ("SessionTable", "Name2Id")):
        raise native.RefreshError("The native session schema is unsupported.")
    rows = connection.execute(
        "SELECT s.rowid AS session_rowid,s.username AS peer_id,s.last_timestamp,"
        "n.rowid AS name_rowid,n.user_name AS name_peer_id FROM SessionTable s "
        "LEFT JOIN Name2Id n ON n.user_name COLLATE BINARY=s.username "
        "WHERE s.username LIKE '%@chatroom' OR s.username LIKE '%@im.chatroom' "
        "ORDER BY s.username,s.rowid,n.rowid LIMIT ?",
        (_MAX_GROUPS + 1,),
    ).fetchall()
    if len(rows) > _MAX_GROUPS:
        raise native.RefreshError("The native session group inventory exceeds its row budget.")
    counts = Counter(row["peer_id"] for row in rows)
    return {
        row["peer_id"]: dict(row)
        for row in rows
        if (
            counts[row["peer_id"]] == 1 and row["peer_id"] not in known_peers
            and _group_peer(row["peer_id"])
            and row["name_peer_id"] == row["peer_id"]
            and _positive_integer(row["session_rowid"])
            and _positive_integer(row["name_rowid"])
            and _positive_integer(row["last_timestamp"])
        )
    }


def _contact_group(database, account_id, peer_id):
    # The roster reader compares the normalized membership table and native room metadata.
    _, membership = _read_members(database, account_id, peer_id)
    rows = database.connection.execute(
        "SELECT c.id AS room_id,c.username AS peer_id,c.nick_name AS title,"
        "c.is_in_chat_room,c.delete_flag,n.rowid AS name_rowid,n.username AS name_peer_id "
        "FROM contact c JOIN name2id n ON n.username COLLATE BINARY=c.username "
        "WHERE c.username COLLATE BINARY=?",
        (peer_id,),
    ).fetchall()
    if len(rows) != 1:
        raise native.RefreshError("The native group contact is unavailable or ambiguous.")
    row = dict(rows[0])
    row["title"] = row["title"] or ""
    return dict(
        row, roster_owner=membership["owner_id"],
        membership_sha256=membership["membership_sha256"],
    )


def _evidence(row, source, wal_tail_status):
    return {
        "row": row, "row_sha256": bank._sha(row), "source": source,
        "wal_tail_status": wal_tail_status,
    }


def discover_mac_groups(
    account_id, registry, *, known_peers=(), only_peers=None, check_cancel=None,
):
    """Read candidates without modifying WeChat, the archive, or its cache."""
    check_cancel = check_cancel or (lambda: None)
    check_cancel()
    references = registry.references(account_id, load_keys=True, discovery=True)
    if (
        len(references) != 2
        or {r.relative_path for r in references} != native.DISCOVERY_DATABASE_PATHS
        or any(r.account_id != account_id for r in references)
        or len({r.account_directory for r in references}) != 1
    ):
        raise native.RefreshError("New group discovery needs one exact session and contact source.")
    sources = {r.relative_path: r for r in references}
    directory = sources[_SESSION_PATH].account_directory
    if not native.matches_native_account_directory(account_id, directory):
        raise native.RefreshError("The new group discovery sources belong to another account.")
    with closing(native.read_database_with_retry(sources[_SESSION_PATH], check_cancel=check_cancel)) as session:
        session_source = _database_source(session, account_id, directory, _SESSION_PATH, "SessionTable")
        sessions = _group_sessions(session.connection, frozenset(known_peers))
        session_tail = session.wal_tail_status
    if only_peers is not None:
        selected = frozenset(only_peers)
        sessions = {peer: row for peer, row in sessions.items() if peer in selected}
    if not sessions:
        return {}
    with closing(native.read_database_with_retry(sources[_CONTACT_PATH], check_cancel=check_cancel)) as contact:
        contact_source = _database_source(contact, account_id, directory, _CONTACT_PATH, "chat_room")
        candidates = {}
        for peer, session_row in sessions.items():
            check_cancel()
            try:
                contact_row = _contact_group(contact, account_id, peer)
                title = _contact_title(contact_row, peer)
            except ValueError:
                # Stale or internally inconsistent contact metadata is not a verified group.
                continue
            candidates[peer] = NativeGroupCandidate(
                account_id, peer, title, directory, _evidence(session_row, session_source, session_tail),
                _evidence(contact_row, contact_source, contact.wal_tail_status),
            )
    return candidates


def _name_rows(database, account_id, peer_id, context):
    if not _ordinary_table(database.connection, "Name2Id"):
        raise native.RefreshError("The native message name index is unsupported.")
    if context is None:
        native_rows = database.connection.execute(
            "SELECT rowid,user_name,is_session FROM Name2Id WHERE user_name IN (?,?) LIMIT 3",
            (account_id, peer_id),
        )
        rows = [dict(row) for row in native_rows]
    else:
        context.require_current(database, account_id)
        rows = [row for row in context.names.values() if row["user_name"] in (account_id, peer_id)]
    owner = _owner_row({row["rowid"]: row for row in rows}, account_id)
    peers = [row for row in rows if row["user_name"] == peer_id]
    return owner, peers


def authenticate_group(candidate, database, *, context=None):
    """Return the discovery packet evidence if this shard holds the exact group."""
    peer, owner = candidate.peer_id, candidate.account_id
    if not _group_peer(peer):
        raise native.RefreshError("New group discovery needs an exact native group peer.")
    table = _table(peer)
    if not _ordinary_table(database.connection, table):
        return None
    relative = database.source.get("database_relative_path")
    if not isinstance(relative, str) or native._DATABASE.fullmatch(relative) is None:
        raise native.RefreshError("New group evidence needs a numbered native message source.")
    source = _database_source(database, owner, candidate.account_directory, relative, table)
    owner_row, peers = _name_rows(database, owner, peer, context)
    if len(peers) != 1 or database.connection.execute(
        f'SELECT 1 FROM "{table}" LIMIT 1'
    ).fetchone() is None:
        return None
    peer_proof = _name_proof(bank._checked_name_row(peers[0], expected_user=peer))
    proof = {
        "schema_version": 1,
        "account_directory": candidate.account_directory,
        "session": deepcopy(candidate.session),
        "contact": deepcopy(candidate.contact),
        "message": {
            "source": source,
            "owner_proof": _name_proof(owner_row),
            "peer_proof": peer_proof,
            "wal_tail_status": database.wal_tail_status,
        },
    }
    validate_group_discovery_proof(
        proof, account_id=owner, peer_id=peer,
        source=dict(source, account_directory=candidate.account_directory), peer_proof=peer_proof,
    )
    return proof


def _evidence_row(evidence, owner, relative_path, table, fields):
    _object(evidence, ("row", "row_sha256", "source", "wal_tail_status"))
    row = _object(evidence["row"], fields)
    _checked_source(evidence["source"], owner, relative_path, table)
    if (
        not isinstance(evidence["wal_tail_status"], str)
        or evidence["wal_tail_status"] not in _SAFE_TAILS
        or evidence["row_sha256"] != bank._sha(row)
    ):
        raise ValueError("The native group evidence row digest does not match.")
    return row


def _contact_title(row, peer_id):
    title = row["title"]
    if (
        row["peer_id"] != peer_id or row["name_peer_id"] != peer_id
        or not _positive_integer(row["room_id"])
        or not _positive_integer(row["name_rowid"])
        or row["room_id"] != row["name_rowid"]
        or type(row["is_in_chat_room"]) is not int or row["is_in_chat_room"] != 1
        or type(row["delete_flag"]) is not int or row["delete_flag"] != 0
        or not isinstance(title, str) or "\0" in title or len(title.encode()) > _MAX_TITLE_BYTES
        or classify_wechat_identifier(row["roster_owner"])["kind"] in {"group", "unresolved"}
        or not isinstance(row["membership_sha256"], str)
        or _HEX_DIGEST.fullmatch(row["membership_sha256"]) is None
    ):
        raise ValueError("The contact proof does not establish an exact active group.")
    return title if title.strip() else peer_id


def validate_group_discovery_proof(proof, *, account_id, peer_id, source, peer_proof):
    """Verify closed discovery evidence and return the trusted contact title."""
    _object(proof, ("schema_version", "account_directory", "session", "contact", "message"))
    directory = proof["account_directory"]
    if (
        type(proof["schema_version"]) is not int or proof["schema_version"] != 1
        or not _group_peer(peer_id)
        or not native.matches_native_account_directory(account_id, directory)
        or not isinstance(source, dict) or source.get("account_directory") != directory
    ):
        raise ValueError("The new group evidence does not match its account and peer.")
    session = _evidence_row(
        proof["session"], account_id, _SESSION_PATH, "SessionTable",
        ("session_rowid", "peer_id", "name_rowid", "name_peer_id", "last_timestamp"),
    )
    if session["peer_id"] != peer_id or session["name_peer_id"] != peer_id or not all(
        _positive_integer(session[key]) for key in ("session_rowid", "name_rowid", "last_timestamp")
    ):
        raise ValueError("The session proof does not establish the exact group.")
    contact = _evidence_row(
        proof["contact"], account_id, _CONTACT_PATH, "chat_room",
        ("room_id", "peer_id", "title", "is_in_chat_room", "delete_flag", "name_rowid", "name_peer_id",
         "roster_owner", "membership_sha256"),
    )
    title = _contact_title(contact, peer_id)
    message = _object(proof["message"], ("source", "owner_proof", "peer_proof", "wal_tail_status"))
    relative = source.get("database_relative_path")
    if (
        not isinstance(relative, str) or native._DATABASE.fullmatch(relative) is None
        or not isinstance(message["wal_tail_status"], str)
        or message["wal_tail_status"] not in _SAFE_TAILS
    ):
        raise ValueError("The discovered group lacks a numbered message source.")
    checked = _checked_source(message["source"], account_id, relative, _table(peer_id))
    if checked != {key: value for key, value in source.items() if key != "account_directory"}:
        raise ValueError("The discovered group's authenticated message snapshot changed.")
    own = bank._name_proof(message["owner_proof"], expected_user=account_id)
    peer = bank._name_proof(message["peer_proof"], expected_user=peer_id)
    if message["peer_proof"] != peer_proof or own["rowid"] == peer["rowid"]:
        raise ValueError("The discovered group has a conflicting native name binding.")
    return title
