"""Share sender lookups across contacts without copying archived text.

Code version: v1.0.3-codex.0

Positions are hints in one exact immutable publication. The normal contact
resolver, native sender receipts and embedded author checks remain mandatory.
"""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from .wechat_contact_embedded import _authors, _identity


ARCHIVE_INDEX_VERSION = "v1.0.1-codex.0"
MAC_INDEX_VERSION = "v1.0.0-codex.0"
# For small archives the direct query is cheaper than a second SQLite file.
MIN_BYTES = 16 * 1024 * 1024


def _table(db, schema):
    tables = dict(db.execute(
        f"SELECT name,type FROM {schema}.sqlite_master WHERE name IN ('messages','message_storage')"
    ))
    if tables.get("messages") == "table":
        table = "messages"
    elif tables.get("messages") == "view" and tables.get("message_storage") == "table":
        table = "message_storage"
    else:
        return None
    try:
        db.execute(f"SELECT rowid FROM {schema}.{table} LIMIT 0")
    except sqlite3.OperationalError:
        return None
    return table


def _populate(output, path, table, mac, checkpoint):
    output.execute("ATTACH DATABASE ? AS frozen", (path.resolve().as_uri() + "?mode=ro&immutable=1",))
    output.execute("PRAGMA trusted_schema=OFF")
    output.execute("PRAGMA cache_size=-98304")
    output.executescript("""
        CREATE TABLE senders(name TEXT PRIMARY KEY, code INTEGER NOT NULL) WITHOUT ROWID;
        CREATE TABLE positions(code INTEGER, pos INTEGER, PRIMARY KEY(code,pos)) WITHOUT ROWID;
        CREATE TABLE info(fingerprint TEXT NOT NULL);
    """)
    keys = {}

    def code(name):
        return keys.setdefault(name, len(keys) + 1)

    output.create_function("contact_key", 1, code)
    output.execute(
        f"INSERT INTO positions SELECT contact_key(sender_id),rowid FROM frozen.{table} "
        "WHERE sender_id IS NOT NULL AND sender_id<>''"
    )
    checkpoint()
    if mac:
        items = output.execute(
            f"SELECT rowid,provenance FROM frozen.{table} "
            """WHERE instr(provenance,'"text_components"')>0"""
        )
        for position, raw in items:
            checkpoint()
            output.executemany(
                "INSERT OR IGNORE INTO positions VALUES(?,?)",
                ((code(name), position) for name in set(_authors(json.loads(raw)))),
            )
    else:
        # Code zero is reserved for HTML envelopes. Their opaque author
        # coordinates are resolved by the existing proof-aware parser.
        output.execute(
            f"INSERT INTO positions SELECT 0,m.rowid FROM frozen.{table} m "
            "WHERE m.conversation_id IN (SELECT c.id FROM frozen.conversations c "
            "JOIN frozen.partitions p ON p.id=c.partition_id "
            "WHERE p.id GLOB 'html-*' AND p.source_label='HTML export') "
            "AND instr(m.provenance,'forwarded_components')>0 "
            "AND CASE WHEN json_valid(m.provenance) THEN "
            "json_array_length(m.provenance,'$.forwarded_components')>0 ELSE 0 END"
        )
    output.executemany("INSERT INTO senders VALUES(?,?)", keys.items())


def _valid(db, schema, fingerprint):
    record = db.execute(f"SELECT fingerprint FROM {schema}.info").fetchone()
    return record is not None and record[0] == fingerprint


def attach_candidates(source, history, *, mac=False, connect=sqlite3.connect,
                      checkpoint=lambda: None, publish=os.replace):
    """Attach an atomic, body-free lookup under the caller's contact build lock."""
    history = Path(history)
    path = history.with_name("macos_recovery.sqlite3") if mac else history
    initial = _identity(path)
    if path.stat().st_size < MIN_BYTES:
        return None
    schema = "macos_recovery_bank" if mac else "main"
    table = _table(source, schema)
    if not table or (mac and table != "messages"):
        return None
    directory = history.parent / "contact_activity"
    directory.mkdir(exist_ok=True, mode=0o700)
    alias = "mac_senders" if mac else "archive_senders"
    target = directory / (alias + ".sqlite3")
    if directory.is_symlink() or target.is_symlink():
        raise ValueError("Contact sender positions cannot use linked storage.")
    version = MAC_INDEX_VERSION if mac else ARCHIVE_INDEX_VERSION
    fingerprint = hashlib.sha256(
        json.dumps([version, str(path.resolve()), initial, table, alias]).encode()
    ).hexdigest()
    uri = target.resolve().as_uri() + "?mode=ro&immutable=1"
    ready = False
    if target.exists():
        _identity(target)
        try:
            with closing(connect(uri, uri=True)) as previous:
                ready = _valid(previous, "main", fingerprint)
        except sqlite3.DatabaseError:
            checkpoint()
    if not ready:
        descriptor, name = tempfile.mkstemp(dir=directory, prefix=".contact-senders-", suffix=".sqlite3")
        os.close(descriptor)
        temporary = Path(name)
        try:
            # ATTACH must honor mode=ro even when SQLite disables URIs by default.
            with closing(connect(temporary, uri=True)) as output:
                _populate(output, path, table, mac, checkpoint)
                output.execute("INSERT INTO info VALUES(?)", (fingerprint,))
                output.commit()
            checkpoint()
            if initial != _identity(path):
                raise ValueError("The contact sender source changed during indexing.")
            publish(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    source.execute(f"ATTACH DATABASE ? AS {alias}", (uri,))
    if not _valid(source, alias, fingerprint) or initial != _identity(path):
        raise ValueError("The contact sender lookup changed while opening.")
    return table
