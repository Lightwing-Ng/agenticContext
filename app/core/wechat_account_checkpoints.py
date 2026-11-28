"""Reuse verified native row comparisons after their archive publication verifies.

Code version: v1.4.0-codex.0
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import hashlib
import hmac
import os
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
from .wechat_mac_refresh_projection import (
    MAX_ARCHIVE_ANCHOR_ROWS, MAX_LEARNED_WITNESSES, MAX_SPARSE_RETRY_IDS, _comparison_overlay_inputs, _table,
)
from .wechat_mac_refresh_source import RefreshIssue, RefreshNotice
from .wechat_macos_recovery import has_authenticated_content_pages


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
            or not has_authenticated_content_pages(source)):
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


def _same_main_digest(path, identity, expected):
    """Bind the observed source to the same resident main file with bounded memory."""
    size = identity[2]
    if not 0 < size <= native.MAX_DATABASE_BYTES or size % cipher.PAGE_SIZE:
        return False
    descriptor = os.open(
        path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0),
    )
    with os.fdopen(descriptor, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (opened.st_dev, opened.st_ino, opened.st_size) != identity[:3]:
            return False
        digest = hashlib.sha256()
        remaining = size
        while remaining:
            block = stream.read(min(4 * 1024**2, remaining))
            if not block:
                return False
            digest.update(block)
            remaining -= len(block)
    return digest.hexdigest() == expected


def _reset_index_pin(reference, database):
    """Identify an observed committed prefix; a reset WAL index proves no coverage."""
    path = reference.database_path
    wal_path, shm_path, journal_path = (Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal"))

    def identities():
        return (native.identity(path), native.identity(wal_path), native.identity(shm_path),
                native.identity(journal_path, optional=True))

    try:
        native._checked_path(path)
        before = identities()
        if before[3] and before[3][2]:
            return None
        copies = native.read_stable(shm_path, native.MAX_SHM_BYTES)[:96]
        if len(copies) != 96 or copies[:48] != copies[48:]:
            return None
        header = copies[:48]
        version, reserved, change, initialized, big_endian, page_size, frames, pages = (
            struct.unpack_from("=IIIBBHII", header)
        )
        endian = "<" if sys.byteorder == "little" else ">"
        if ((version, reserved, initialized, page_size, frames, pages) != (3007000, 0, 1, 0, 0, 0)
                or cipher._checksum(header[:40], endian) != struct.unpack_from("=II", header, 40)):
            return None
        wal = native.read_stable(wal_path, cipher.MAX_WAL_BYTES)
        if hashlib.sha256(wal).hexdigest() != database.source["wal_sha256"]:
            return None
        _, metadata = cipher.parse_wal(wal)
        if metadata["tail_status"] != database.wal_tail_status:
            return None
        fresh_index = change == 0 and big_endian == 0 and header[24:40] == bytes(16)
        if not fresh_index:
            # A WAL generation reset can retain iChange and the previous aFrameCksum.
            # Neither field authenticates a current frame. Require the first frame to
            # belong to an older salt and the current WAL generation to contain no frames.
            if (metadata["tail_status"] != "stale_salt_tail" or metadata["tail_offset"] != 32
                    or metadata["valid_frame_count"] != 0 or metadata["committed_frame_count"] != 0
                    or metadata["commit_count"] != 0 or metadata["last_commit_database_pages"] is not None
                    or big_endian != (wal[3] & 1) or header[32:40] != wal[16:24]
                    or header[24:32] == bytes(8)):
                return None
        output_pages = metadata["last_commit_database_pages"] or before[0][2] // cipher.PAGE_SIZE
        if (output_pages != database.source["page_count"]
                or not _same_main_digest(path, before[0], database.source["main_sha256"])
                or native.read_stable(shm_path, native.MAX_SHM_BYTES)[:96] != copies
                or identities() != before):
            return None
    except (OSError, ValueError):
        return None
    return [item[:2] if item else None for item in before], hashlib.sha256(header).hexdigest()


def _only_bank_ctime_changed(previous, current):
    fields = {"dev", "ino", "size", "mtime_ns", "ctime_ns"}
    return (
        isinstance(previous, dict) and isinstance(current, dict)
        and set(previous) == set(current) == fields
        and all(type(value) is int for value in (*previous.values(), *current.values()))
        and previous["ctime_ns"] != current["ctime_ns"]
        and all(previous[key] == current[key] for key in fields if key != "ctime_ns")
    )


@dataclass(frozen=True)
class SavedScopeComparison:
    witnesses: list
    retry_ids: tuple = ()
    anchor_ids: tuple = ()


class AccountCheckpoints:
    """Reuse positive matches and retain bounded retry coordinates for unfinished rows."""

    MAX_RETRY_IDS = MAX_SPARSE_RETRY_IDS
    MAX_STORED_RETRY_IDS = 524_288
    # Small scopes are cheaper to traverse than to validate a separate indexed retry plan.
    MIN_SPARSE_SAVINGS = 32

    def __init__(self, inventory, owner, *, frozen_inputs=None):
        self.history = inventory.history_path
        self.owner = owner
        self.directory, self.key, self.key_identity = cache._cache_storage(
            self.history.parent / "account_refresh_checkpoints"
        )
        self.path = self.directory / ("account-comparison-" + bank._sha(owner) + ".snapshot")
        self.dependencies, self.bank = _inputs(self.history)
        self.bank_sha256 = None
        self._frozen = None
        self._rebindings_checked = 0
        if (isinstance(frozen_inputs, bank.FrozenMacBankInputs)
                and frozen_inputs.history == self.history.absolute()
                and self.bank is not None and frozen_inputs.inputs.get(_BANK) == self.bank
                and isinstance(frozen_inputs.digest, str) and _SHA.fullmatch(frozen_inputs.digest)):
            self.bank_sha256 = frozen_inputs.digest
            self._frozen = frozen_inputs
            self._rebindings_checked = len(frozen_inputs.rebindings)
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
        self.stored_retry_ids = 0
        self.repaired_or_conflicted = set()
        self.dirty_counts = (0,) * len(_DIRTY)
        try:
            encoded, _identity = cache._read_private(self.path, cache.MAX_SNAPSHOT_BYTES)
            payload = cache._decode_snapshot(encoded, self.key)
            if (isinstance(payload, dict)
                    and self._receipt_matches(payload)
                    and isinstance(payload.get("scopes"), dict)
                    and sum(len(items) for items in payload["scopes"].values()) <= _LIMIT):
                self.previous = payload["scopes"]
                self.miss = "new_or_changed_source"
            elif isinstance(payload, dict) and isinstance(payload.get("pin"), list):
                self.miss = "archive_or_projection_policy_changed"
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            pass

    @classmethod
    def open(cls, inventory, owner, *, frozen_inputs=None):
        try:
            return cls(inventory, owner, frozen_inputs=frozen_inputs)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            return None

    def _pin(self, identity):
        return [_VERSION, self.owner, self.dependencies, identity]

    def _receipt_matches(self, payload):
        pin = payload.get("pin")
        expected = self._pin(self.bank)
        digest = payload.get("bank_sha256")
        if digest is not None and (
            not isinstance(digest, str) or not _SHA.fullmatch(digest)
            or self.bank_sha256 is not None and digest != self.bank_sha256
        ):
            return False
        if pin == expected:
            return True
        # Only a full, stable byte proof from both runs can bridge a storage timestamp change.
        if (self.bank_sha256 is None or digest != self.bank_sha256
                or not isinstance(pin, list) or len(pin) != len(expected) or pin[:-1] != expected[:-1]):
            return False
        return _only_bank_ctime_changed(pin[-1], self.bank)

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

    def observed_source_key(self, reference, database):
        """Name identical, reauthenticated observed rows without certifying the source tail."""
        source = database.source
        if (database.partial is not True
                or database.wal_tail_status not in {"stale_salt_tail", "zero_preallocation"}
                or reference.account_id != self.owner or database.account_directory != reference.account_directory
                or not native.matches_native_account_directory(self.owner, reference.account_directory)
                or not isinstance(reference.relative_path, str) or not native._DATABASE.fullmatch(reference.relative_path)
                or ".." in reference.database_path.parts
                or reference.database_path.parts[-4:] != (
                    reference.account_directory, *Path(reference.relative_path).parts,
                )
                or source.get("database_relative_path") != reference.relative_path
                or source.get("integrity_check") != "ok" or not has_authenticated_content_pages(source)
                or any(not isinstance(source.get(field), str) or not _SHA.fullmatch(source[field])
                       for field in ("main_sha256", "wal_sha256"))):
            return None
        binding = (self.owner + "\0" + reference.relative_path).encode()
        digests = (source["main_sha256"] + source["wal_sha256"]).encode("ascii")
        if (source.get("source_id") != "macos-refresh-" + hashlib.sha256(binding).hexdigest()[:32]
                or source.get("snapshot_id") != "committed-" + hashlib.sha256(digests).hexdigest()):
            return None
        index_pin = _reset_index_pin(reference, database)
        if index_pin is None:
            return None
        return "observed-prefix-v1:" + bank._sha([
            self.owner, reference.account_directory, str(reference.database_path),
            source, database.wal_tail_status, index_pin,
        ])

    @staticmethod
    def _valid_ids(values, limit):
        return isinstance(values, (list, tuple)) and len(values) <= limit and all(
            type(value) is int and 0 < value < 2**63 for value in values
        ) and len(set(values)) == len(values)

    @staticmethod
    def _valid_witnesses(witnesses, scope):
        if not isinstance(witnesses, list) or len(witnesses) > MAX_LEARNED_WITNESSES:
            return False
        table = _table(scope.peer_id)
        return all(
            isinstance(item, dict) and item.keys() == set(_WITNESS_FIELDS)
            and item["peer_id"] == scope.peer_id and item["table"] == table
            and item["direction"] in ("sent", "received")
            and type(item["local_id"]) is int and 0 < item["local_id"] < 2**63
            and isinstance(item["archive_message_id"], str) and _SHA.fullmatch(item["archive_message_id"])
            for item in witnesses
        )

    def _sparse_plan(self, count, retry_ids, anchor_ids):
        return (
            self._valid_ids(retry_ids, self.MAX_RETRY_IDS)
            and 0 < len(retry_ids) <= count - self.MIN_SPARSE_SAVINGS
            and self._valid_ids(anchor_ids, 2)
        )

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
            if (isinstance(row, list) and len(row) in {2, 4} and type(count) is int
                    and 0 <= count <= MAX_ARCHIVE_ANCHOR_ROWS and type(row[0]) is int
                    and row[0] == count and self._valid_witnesses(row[1], scope)):
                if len(row) == 2:
                    self.used = True
                    return SavedScopeComparison(row[1])
                if self._sparse_plan(count, row[2], row[3]) and row[2] == sorted(row[2]):
                    self.used = True
                    return SavedScopeComparison(row[1], tuple(row[2]), tuple(row[3]))
        self.rechecks[self.miss if records is None else "scope_not_previously_complete"] += 1
        return None

    def reused(self, scope, rows, *, complete):
        self.reused_rows += rows
        if complete:
            self.reused_sessions.add(scope.session_id)
            self.reused_pairs += 1

    def remember(
        self, source_key, scope, count, witnesses, *, retry_ids=(), anchor_ids=(), excluded=False,
        has_candidates=False,
    ):
        if not source_key or scope.session_id in self.ineligible:
            return
        fields = [{key: item[key] for key in _WITNESS_FIELDS} for item in witnesses]
        clean = None if excluded else [count, fields]
        sparse = None
        if self._sparse_plan(count, retry_ids, anchor_ids):
            size = len(retry_ids) + len(anchor_ids)
            if self.stored_retry_ids + size <= self.MAX_STORED_RETRY_IDS:
                sparse = [count, fields, sorted(retry_ids), list(anchor_ids)]
                self.stored_retry_ids += size
        # An unresolved competing source does not invalidate rows that all positively
        # matched. When staging considered any candidates, keep their coordinates.
        on_conflict = sparse if has_candidates or excluded else clean
        self.completed.setdefault(source_key, {})[scope.session_id] = (clean or sparse, on_conflict)

    def staged(self, report):
        counts = tuple(report[key] for key in _DIRTY)
        if counts != self.dirty_counts:
            self.repaired_or_conflicted.add(report["scope"])
            if counts[2:] != self.dirty_counts[2:]:
                # A richer replacement can invalidate a row that matched the old archive.
                self.ineligible.add(report["scope"])
            self.dirty_counts = counts

    def _rebind_frozen_bank(self, actual):
        frozen = self._frozen
        if (frozen is None or frozen.digest != self.bank_sha256
                or not _only_bank_ctime_changed(self.bank, actual)):
            return False
        observed = frozen.current(self.history, "account_checkpoint_before_publication")
        # Earlier staging can already have verified these bytes on the same frozen object.
        # Consume the uninterrupted chain of full, owner-only file proofs from our last pin.
        verified = self.bank
        for proof in frozen.rebindings[self._rebindings_checked:]:
            if not isinstance(proof, dict):
                return False
            after = proof.get("after_identity")
            if (proof.get("basis") != "canonical_bank_ctime_only_exact_file_sha256_v1"
                    or proof.get("before_identity") != verified or proof.get("file_sha256") != self.bank_sha256
                    or not _only_bank_ctime_changed(verified, after)):
                return False
            verified = after
        if (verified != actual or observed.get(_BANK) != actual
                or bank._publication_candidate_file(frozen.bank) != actual or frozen.bank.lstat().st_nlink != 1
                or _inputs(self.history) != (self.dependencies, actual)):
            return False
        self.bank = actual
        self._rebindings_checked = len(frozen.rebindings)
        return True

    def require_current(self, published_identity=None):
        if not self.used:
            return
        try:
            dependencies, actual = _inputs(self.history)
            if dependencies == self.dependencies:
                expected = self.bank if published_identity is None else published_identity
                if actual == expected:
                    return
                if published_identity is None and self._rebind_frozen_bank(actual):
                    return
        except RefreshNotice:
            raise
        except (OSError, TypeError, ValueError, sqlite3.Error):
            pass
        raise RefreshNotice(RefreshIssue.ARCHIVE_CHANGED)

    def commit(self, published_identity, check_cancel, *, published_sha256=None):
        """CAS the optional cache after normal publication and its owner readback."""
        check_cancel()
        try:
            dependencies, actual = _inputs(self.history)
            if dependencies != self.dependencies:
                return
            if actual != (self.bank if published_identity is None else published_identity):
                return
            scopes = {}
            for key, rows in self.completed.items():
                selected = {}
                for session, (normal, on_conflict) in rows.items():
                    if session in self.ineligible:
                        continue
                    row = on_conflict if session in self.repaired_or_conflicted else normal
                    if row is not None:
                        selected[session] = row
                scopes[key] = selected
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
            saved = {"pin": self._pin(actual), "scopes": scopes, "run": audit}
            # A published replacement carries the digest from its own verified publication.
            digest = self.bank_sha256 if published_identity is None else published_sha256
            if actual is not None and isinstance(digest, str) and _SHA.fullmatch(digest):
                saved["bank_sha256"] = digest
            payload = cache._json(saved)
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
