"""Reuse complete native chat comparisons after their archive publication verifies.

Code version: v1.1.0-codex.0
"""

from __future__ import annotations

from collections import Counter
import hashlib
import hmac
from pathlib import Path
import re
import sqlite3
import struct
import sys

from . import wechat_browser_snapshot as cache
from . import wechat_mac_refresh_cipher as cipher
from . import wechat_mac_refresh_source as native
from . import wechat_macos_recovery_bank as bank
from .wechat_ipad_supplement import FILENAME as IPAD_FILENAME
from .wechat_mac_refresh_projection import MAX_LEARNED_WITNESSES, _comparison_overlay_inputs
from .wechat_mac_refresh_source import RefreshIssue, RefreshNotice


_VERSION = "wechat-account-comparison-v1"
_LIMIT = 100_000
_DIRTY = ("conflicts", "variants", "reparsed", "upgraded")
_BANK = "macos_recovery.sqlite3"
_SHA = re.compile(r"[a-f0-9]{64}")
_WITNESS_FIELDS = ("peer_id", "direction", "table", "local_id", "archive_message_id")


def _inputs(history):
    inputs = bank._inputs(history)
    target = inputs.pop(_BANK)
    overlays = _comparison_overlay_inputs(history)
    for name in (IPAD_FILENAME, "contacts.sqlite3"):
        inputs[name] = bank._identity(history.with_name(name), optional=True)
    if any(value.get("unavailable") for group in (inputs, *overlays) if isinstance(group, dict)
           for value in (group, *group.values()) if isinstance(value, dict)):
        raise ValueError("An archive dependency lacks an exact identity.")
    code = (
        cache._code_fingerprint(),
        bank._file_sha(Path(__file__).with_name("wechat_global_refresh.py")),
        sys.version, sqlite3.sqlite_version,
    )
    return bank._sha([str(history.resolve()), inputs, overlays, code]), target


def _committed_index_pin(reference, database):
    """Check a previously authenticated image against SQLite's stable last-commit marker."""
    source = database.source
    if (database.wal_tail_status not in {"stale_salt_tail", "zero_preallocation"}
            or source.get("authenticated_pages") is not True
            or type(source.get("page_count")) is not int or source["page_count"] < 1
            or source["page_count"] != source.get("authenticated_page_count")):
        return None
    path = reference.database_path
    wal_path, shm_path = (Path(str(path) + suffix) for suffix in ("-wal", "-shm"))
    paths = (path, wal_path, shm_path)
    try:
        identities = tuple(native.identity(p) for p in paths)
        # The duplicated native-order header can change through mmap without an mtime change.
        header_copies = native.read_stable(shm_path, native.MAX_SHM_BYTES)[:96]
        wal = native.read_stable(wal_path, cipher.MAX_WAL_BYTES)
        if (len(header_copies) != 96 or header_copies[:48] != header_copies[48:]
                or header_copies != native.read_stable(shm_path, native.MAX_SHM_BYTES)[:96]
                or identities != tuple(native.identity(p) for p in paths)
                or hashlib.sha256(wal).hexdigest() != source["wal_sha256"]):
            return None
        _, metadata = cipher.parse_wal(wal)
    except (OSError, ValueError):
        return None
    if metadata["tail_status"] != database.wal_tail_status:
        return None
    header = header_copies[:48]
    version, reserved, _changes, initialized, big_endian, page_size, frames, pages = (
        struct.unpack_from("=IIIBBHII", header)
    )
    if (version != 3007000 or reserved != 0 or initialized != 1 or page_size != cipher.PAGE_SIZE
            or big_endian != (wal[3] & 1) or header[32:40] != wal[16:24]
            or not frames or frames != metadata["committed_frame_count"]
            or pages != metadata["last_commit_database_pages"] or pages != source["page_count"]):
        return None
    endian = "<" if sys.byteorder == "little" else ">"
    if cipher._checksum(header[:40], endian) != struct.unpack_from("=II", header, 40):
        return None
    last_frame = 32 + (frames - 1) * (24 + page_size)
    if struct.unpack_from("=II", header, 24) != struct.unpack_from(">II", wal, last_frame + 16):
        return None
    return hashlib.sha256(header).hexdigest()


class AccountCheckpoints:
    """Signed, disposable receipts for native tables without outstanding dispositions."""

    def __init__(self, inventory, owner):
        self.history = inventory.history_path
        self.owner = owner
        self.directory, self.key, self.key_identity = cache._cache_storage(
            self.history.parent / "account_refresh_checkpoints"
        )
        self.path = self.directory / ("account-comparison-" + bank._sha(owner) + ".snapshot")
        self.dependencies, self.bank = _inputs(self.history)
        peers = Counter(scope.peer_id for scope in inventory.scopes)
        self.ineligible = {scope.session_id for scope in inventory.scopes if peers[scope.peer_id] != 1}
        self.used = False
        self.rechecks = Counter()
        self.reused_rows = 0
        self.reused_sessions = set()
        self.reused_pairs = 0
        self.miss = "no_valid_previous_receipt"
        self.previous = {}
        self.completed = {}
        self.repaired_or_conflicted = set()
        self.dirty_counts = (0,) * len(_DIRTY)
        try:
            encoded, _identity = cache._read_private(self.path, cache.MAX_SNAPSHOT_BYTES)
            payload = cache._decode_snapshot(encoded, self.key)
            if (isinstance(payload, dict)
                    and payload.get("pin") == self._pin(self.bank)
                    and isinstance(payload.get("scopes"), dict)
                    and sum(len(items) for items in payload["scopes"].values()) <= _LIMIT):
                self.previous = payload["scopes"]
                self.miss = "new_or_changed_source"
            elif isinstance(payload, dict) and isinstance(payload.get("pin"), list):
                self.miss = "archive_or_projection_policy_changed"
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            pass

    @classmethod
    def open(cls, inventory, owner):
        try:
            return cls(inventory, owner)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            return None

    def _pin(self, identity):
        return [_VERSION, self.owner, self.dependencies, identity]

    def source_key(self, reference, database):
        if database.account_directory != reference.account_directory:
            return None
        source = database.source
        if (source.get("integrity_check") != "ok"
                or source.get("database_relative_path") != reference.relative_path
                or any(not isinstance(source.get(field), str) or not _SHA.fullmatch(source[field])
                       for field in ("main_sha256", "wal_sha256"))):
            return None
        try:
            identity = reference.database_path.stat(follow_symlinks=False)
        except OSError:
            return None
        components = [self.owner, reference.account_directory, str(reference.database_path),
                      identity.st_dev, identity.st_ino, source]
        if database.partial:
            index_pin = _committed_index_pin(reference, database)
            if index_pin is None:
                return None
            components.extend([database.wal_tail_status, index_pin])
        return bank._sha(components)

    def lookup(self, source_key, scope, count):
        if source_key is None:
            self.rechecks["source_not_fully_verified"] += 1
            return None
        if scope.session_id in self.ineligible:
            self.rechecks["ambiguous_or_changed_conversation"] += 1
            return None
        records = self.previous.get(source_key)
        if isinstance(records, dict):
            row = records.get(scope.session_id)
            if (isinstance(row, list) and len(row) == 2 and type(row[0]) is int
                    and row[0] == count and isinstance(row[1], list)
                    and len(row[1]) <= MAX_LEARNED_WITNESSES
                    and all(isinstance(item, dict) and item.keys() == set(_WITNESS_FIELDS) for item in row[1])):
                self.used = True
                self.reused_rows += count
                self.reused_sessions.add(scope.session_id)
                self.reused_pairs += 1
                return row
        self.rechecks[self.miss if records is None else "scope_not_previously_complete"] += 1
        return None

    def remember(self, source_key, scope, count, witnesses):
        if source_key and scope.session_id not in self.ineligible:
            self.completed.setdefault(source_key, {})[scope.session_id] = [
                count, [{field: item[field] for field in _WITNESS_FIELDS} for item in witnesses],
            ]

    def staged(self, report):
        counts = tuple(report[key] for key in _DIRTY)
        if counts != self.dirty_counts:
            self.ineligible.add(report["scope"])
            self.repaired_or_conflicted.add(report["scope"])
            self.dirty_counts = counts

    def require_current(self, published_identity=None):
        if not self.used:
            return
        try:
            dependencies, actual = _inputs(self.history)
        except (OSError, TypeError, ValueError, sqlite3.Error):
            raise RefreshNotice(RefreshIssue.ARCHIVE_CHANGED) from None
        same_bank = actual == (self.bank if published_identity is None else published_identity)
        if not same_bank or dependencies != self.dependencies:
            raise RefreshNotice(RefreshIssue.ARCHIVE_CHANGED)

    def commit(self, published_identity, check_cancel):
        """CAS the optional cache after normal publication and its owner readback."""
        check_cancel()
        try:
            dependencies, actual = _inputs(self.history)
            if dependencies != self.dependencies:
                return
            if actual != (self.bank if published_identity is None else published_identity):
                return
            scopes = {
                key: {session: row for session, row in rows.items() if session not in self.ineligible}
                for key, rows in self.completed.items()
            }
            if sum(len(rows) for rows in scopes.values()) > _LIMIT:
                return
            audit = {
                "unit": "native_source_conversation",
                "reused_scope_sources": self.reused_pairs,
                "reused_conversations": len(self.reused_sessions),
                "reused_source_records": self.reused_rows,
                "rechecked_scope_sources_by_reason": dict(self.rechecks),
                "repair_dependent_conversations": len(self.repaired_or_conflicted),
            }
            payload = cache._json({"pin": self._pin(actual), "scopes": scopes, "run": audit})
            signature = hmac.new(self.key, payload, hashlib.sha256).hexdigest().encode("ascii")
            encoded = cache._MAGIC + signature + b"\n" + payload
            if len(encoded) > cache.MAX_SNAPSHOT_BYTES:
                return

            def unchanged():
                check_cancel()
                return (_inputs(self.history) == (dependencies, actual)
                        and cache._read_signing_key(self.directory / "signing.key")[1] == self.key_identity)

            cache._write_private_cache(self.path, encoded, unchanged, prefix=".account-comparison-")
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            return
