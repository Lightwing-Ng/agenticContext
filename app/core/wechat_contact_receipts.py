"""Reuse exact contact timeline selections without retaining chat text.

Code version: v1.0.2-codex.0
"""

from contextlib import closing
import hashlib
import hmac
from itertools import batched
import json
import sqlite3

from . import wechat_browser_snapshot as snapshot
from . import wechat_secondary_completions as completions
from .wechat_archive import WechatArchiveRepository, _file_identity, _tail_fingerprint
from .wechat_ipad_card_union import merge_native_cards
from .wechat_ipad_supplement import FILENAME as IPAD
from .wechat_macos_recovery_bank import _identity
from .wechat_resource_details import row_sha256


_DOMAIN = b"agenticContext:contact-selection-v1\0"
_LIMIT = 8 * 1024**2
_SCOPE = ("id", "partition_id", "account_key", "peer_id", "kind", "title")


def _digest(value):
    return hashlib.sha256(snapshot._json(value)).hexdigest()


def _scope_digest(scope):
    return _digest([scope[field] for field in _SCOPE])


def _joined_card(connection, scope, row):
    """Replay a verified two-device card only against the attached Mac bank."""
    owner = scope["account_key"].removeprefix("account:")
    peer = scope["peer_id"]
    server = str(json.loads(row["provenance"]).get("server_id", ""))
    mac = connection.execute(
        "SELECT m.* FROM macos_recovery_bank.event_keys k "
        "JOIN macos_recovery_bank.messages m ON m.id=k.message_id "
        "WHERE k.account_id=? AND k.peer_id=? AND k.server_id=? AND m.conversation_id=? LIMIT 2",
        (owner, peer, server, scope["id"]),
    ).fetchall()
    if len(mac) == 1:
        return merge_native_cards(row, mac[0], owner, peer, server)
    return None


def _coordinates(connection, history, scope, entries):
    """Reopen the immutable publications and require each exact projected row."""
    rows = {}
    for kind, filename in (("completion-", completions.FILENAME), ("ipad-", IPAD)):
        expected = {i: digest for source, i, digest in entries if source == kind}
        if not expected:
            continue
        path = history.with_name(filename)
        _identity(path)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            for batch in batched(expected, 300):
                marks = ",".join("?" for _ in batch)
                predicate = f" WHERE conversation_id=? AND id IN ({marks})"
                for table in (("messages", "repairs") if filename == IPAD else ("messages",)):
                    for raw in db.execute("SELECT * FROM " + table + predicate, (scope["id"], *batch)):
                        row = raw if filename == IPAD else completions._decoded_message(raw)
                        if row_sha256(row) == expected[row["id"]]:
                            rows[row["id"]] = row
                        elif filename == IPAD and table == "messages":
                            joined = _joined_card(connection, scope, raw)
                            if joined is not None and row_sha256(joined) == expected[raw["id"]]:
                                rows[raw["id"]] = joined
    if len(rows) == len(entries):
        return [rows[i] for _, i, _ in entries]
    return None


class ContactReceipts:
    """A signed selection covers a specific set of candidates in one archive generation."""

    def __init__(self, history, identities, candidates, ipad_ids, *, publish):
        self.history = history
        self.directory = history.parent / "browser_cache"
        self.sessions = {}
        self.publish = False
        self.changed = False
        if not candidates:
            return
        try:
            self.repository = WechatArchiveRepository(history.parents[2])
            self.path = self.directory / ("contact-selection-" + _digest(identities) + ".validation")
            snapshot._directory_identity(self.directory)
            self.key, self.key_state = snapshot._read_signing_key(self.directory / "signing.key")
            self.inputs = self._inputs()
            self.pin = _digest([self.inputs, identities, [
                (s, sorted(ids), sorted(ipad_ids.get(s, ()))) for s, ids in sorted(candidates.items())
            ]])
            self.publish = publish
            data, _ = snapshot._read_private(self.path, _LIMIT)
            signature, payload = data[:32], data[32:]
            if hmac.compare_digest(signature, hmac.digest(self.key, _DOMAIN + payload, "sha256")):
                value = json.loads(payload)
                if value["pin"] == self.pin and isinstance(value["sessions"], dict):
                    self.sessions = value["sessions"]
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            # Missing or invalid receipts leave the ordinary source resolver in charge.
            pass

    def _inputs(self):
        directory = snapshot._directory_identity(self.directory)
        stamp = _tail_fingerprint(self.repository, _file_identity(self.history))
        if not stamp or snapshot._cache_file_state(self.directory / "signing.key") != self.key_state:
            raise ValueError("Contact selection inputs are unavailable.")
        return stamp, snapshot._code_fingerprint(), directory[:3], directory[4]

    def lookup(self, connection, session):
        if session not in self.sessions:
            return None
        try:
            digest, entries = self.sessions[session]
            scope = connection.execute(
                "SELECT * FROM archive.conversations WHERE id=?", (session,)
            ).fetchone()
            if scope is None:
                scope = connection.execute(
                    "SELECT * FROM macos_recovery_bank.conversations WHERE id=?", (session,)
                ).fetchone()
            if scope is None or _scope_digest(scope) != digest:
                return None
            rows = _coordinates(connection, self.history, scope, entries)
            if rows is not None:
                return scope, rows
        except (sqlite3.Error, OSError, KeyError, ValueError, TypeError):
            pass
        return None

    def record(self, scope, entries):
        if self.publish and all(row[0] in ("ipad-", "completion-") for row in entries):
            self.sessions[scope["id"]] = (_scope_digest(scope), entries)
            self.changed = True

    def finish(self):
        if not self.sessions:
            return
        if self._inputs() != self.inputs:
            raise ValueError("A contact selection changed during the read.")
        if not self.changed:
            return
        try:
            payload = snapshot._json({"pin": self.pin, "sessions": self.sessions})
            if len(payload) + 32 <= _LIMIT:
                snapshot._write_private_cache(
                    self.path, hmac.digest(self.key, _DOMAIN + payload, "sha256") + payload,
                    lambda: self._inputs() == self.inputs, prefix=".contact-selection-",
                )
        except (OSError, ValueError):
            pass
