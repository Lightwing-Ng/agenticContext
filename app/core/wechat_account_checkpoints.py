"""Reuse verified native row comparisons across refreshes and interruptions.

Code version: v1.6.0-codex.0
"""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import os
from pathlib import Path
import re
import sqlite3
import struct
import sys
from time import monotonic

from . import wechat_browser_snapshot as cache
from . import wechat_mac_refresh_cipher as cipher
from . import wechat_mac_refresh_source as native
from . import wechat_macos_recovery_bank as bank
from .owner_only_files import ensure_owner_only
from .platform_lock import lock_file
from .wechat_account_code_identity import account_code_identity
from .wechat_ipad_supplement import FILENAME as IPAD_FILENAME
from .wechat_mac_refresh_projection import (
    MAX_ARCHIVE_ANCHOR_ROWS, MAX_LEARNED_WITNESSES, MAX_SPARSE_RETRY_IDS,
    WITNESS_FIELDS, _comparison_overlay_inputs, valid_witness_coordinate,
)
from .wechat_mac_refresh_source import RefreshError, RefreshIssue, RefreshNotice
from .wechat_macos_recovery import has_authenticated_content_pages


_VERSION = "wechat-account-comparison-v1"
_LIMIT = 100_000
_DIRTY = ("conflicts", "variants", "reparsed", "upgraded")
_BANK = "macos_recovery.sqlite3"
_SHA = re.compile(r"[a-f0-9]{64}")

def _inputs(history):
    inputs = bank._inputs(history)
    target = inputs.pop(_BANK)
    overlays = _comparison_overlay_inputs(history)
    for name in (IPAD_FILENAME, "contacts.sqlite3"):
        inputs[name] = bank._identity(history.with_name(name), optional=True)
    if any(value.get("unavailable") for group in (inputs, *overlays) if isinstance(group, dict)
           for value in (group, *group.values()) if isinstance(value, dict)):
        raise ValueError("An archive dependency lacks an exact identity.")
    code = (account_code_identity(), sys.version, sqlite3.sqlite_version)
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


@dataclass(frozen=True)
class SavedScopeProgress:
    covered_rows: int
    after_local_id: int
    retry_ids: tuple
    anchor_ids: tuple
    witnesses: list


def _progress_entry_bytes(key, value):
    # Reserve a comma even for the last member so the same bound works after merges.
    return len(cache._json(key)) + len(cache._json(value)) + 2


class _ProgressState:
    """Track receipt limits without serializing every unchanged conversation per window."""

    def __init__(self, scopes, sources, *, base_bytes, max_coordinates):
        self.scopes = scopes
        self.locators = {source: locator for locator, source in sources.items()}
        self.max_coordinates = max_coordinates
        self.entries = 0
        self.coordinates = 0
        self.size = base_bytes + sum(_progress_entry_bytes(locator, source) for locator, source in sources.items())
        for source, sessions in scopes.items():
            self.size += _progress_entry_bytes(source, {})
            for session, row in sessions.items():
                self.entries += 1
                self.coordinates += self._coordinates(row)
                self.size += _progress_entry_bytes(session, row)

    @staticmethod
    def _coordinates(row):
        return 0 if row is None else len(row[4]) + len(row[5])

    def row(self, source, session):
        return self.scopes.get(source, {}).get(session)

    def set_row(self, source, session, row):
        sessions = self.scopes.get(source)
        previous = self.row(source, session)
        if row == previous:
            return False
        size = self.size
        if previous is not None:
            size -= _progress_entry_bytes(session, previous)
        if row is not None:
            size += _progress_entry_bytes(session, row)
        if sessions is None:
            size += _progress_entry_bytes(source, {})
        elif row is None and len(sessions) == 1:
            size -= _progress_entry_bytes(source, {})
        entries = self.entries + int(row is not None) - int(previous is not None)
        coordinates = self.coordinates + self._coordinates(row) - self._coordinates(previous)
        if row is not None and (
            entries > _LIMIT or coordinates > self.max_coordinates or size > cache.MAX_SNAPSHOT_BYTES
        ):
            return False
        if sessions is None:
            self.scopes[source] = sessions = {}
        if row is None:
            del sessions[session]
            if not sessions:
                del self.scopes[source]
        else:
            sessions[session] = row
        self.entries, self.coordinates, self.size = entries, coordinates, size
        return True

    def discard_source(self, source):
        changed = False
        for session in tuple(self.scopes.get(source, ())):
            changed |= self.set_row(source, session, None)
        locator = self.locators.pop(source, None)
        if locator is not None:
            self.size -= _progress_entry_bytes(locator, source)
            changed = True
        return changed

    def add_locator(self, locator, source):
        size = self.size + _progress_entry_bytes(locator, source)
        if len(self.locators) >= _LIMIT or size > cache.MAX_SNAPSHOT_BYTES:
            return False
        self.locators[source] = locator
        self.size = size
        return True


class AccountCheckpoints:
    """Reuse positive matches and retain bounded retry coordinates for unfinished rows."""

    MAX_RETRY_IDS = MAX_SPARSE_RETRY_IDS
    MAX_STORED_RETRY_IDS = 524_288
    # Small scopes are cheaper to traverse than to validate a separate indexed retry plan.
    MIN_SPARSE_SAVINGS = 32
    _PROGRESS_VERSION = "wechat-account-comparison-progress-v2"
    _PROGRESS_WRITE_SECONDS = 10.0

    def __init__(self, inventory, owner, *, frozen_inputs=None):
        self.history = inventory.history_path
        self.owner = owner
        self.directory, self.key, self.key_identity = cache._cache_storage(
            self.history.parent / "account_refresh_checkpoints"
        )
        owner_key = bank._sha(owner)
        self.path = self.directory / ("account-comparison-" + owner_key + ".snapshot")
        self._progress_path = self.directory / ("account-progress-" + owner_key + ".snapshot")
        self._progress_lock_path = self._progress_path.with_suffix(".lock")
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
        self._progress = self._progress_state()
        self._progress_sources = {locator: source for source, locator in self._progress.locators.items()}
        self._configured_progress_sources = {
            self._progress_locator(reference) for reference in inventory.references
            if reference.account_id == self.owner
        }
        self._progress_replacements = {}
        self._progress_edits = {}
        self._next_progress_write = 0.0
        for locator in self._progress_sources.keys() - self._configured_progress_sources:
            self._select_progress_source(locator, None)

    @classmethod
    def open(cls, inventory, owner, *, frozen_inputs=None):
        try:
            return cls(inventory, owner, frozen_inputs=frozen_inputs)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            return None

    def _pin(self, identity, *, version=_VERSION):
        return [version, self.owner, self.dependencies, identity]

    def _receipt_matches(self, payload, *, version=_VERSION):
        pin = payload.get("pin")
        expected = self._pin(self.bank, version=version)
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
        if reference.account_id != self.owner or database.account_directory != reference.account_directory:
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
        return all(
            valid_witness_coordinate(item, compact=True) and item["peer_id"] == scope.peer_id
            for item in witnesses
        )

    @classmethod
    def _parse_progress(cls, row):
        if not isinstance(row, list) or len(row) != 7:
            return None
        count, binding, covered, cursor, retry_ids, anchor_ids, witnesses = row
        if (type(count) is not int or type(covered) is not int
                or not 0 < covered <= count <= MAX_ARCHIVE_ANCHOR_ROWS
                or type(cursor) is not int or not 0 < cursor < 2**63
                or not isinstance(binding, list) or len(binding) != 3
                or not all(isinstance(value, str) and value for value in binding[:2])
                or type(binding[2]) is not bool
                or not cls._valid_ids(retry_ids, cls.MAX_RETRY_IDS) or len(retry_ids) >= covered
                or any(left >= right for left, right in zip(retry_ids, retry_ids[1:]))
                or retry_ids and retry_ids[-1] > cursor
                or not cls._valid_ids(anchor_ids, 2) or any(value > cursor for value in anchor_ids)
                or not isinstance(witnesses, list) or len(witnesses) > MAX_LEARNED_WITNESSES
                or any(
                    not valid_witness_coordinate(witness, compact=True)
                    or witness.keys() != WITNESS_FIELDS or witness["peer_id"] != binding[0]
                    for witness in witnesses
                )):
            return None
        return SavedScopeProgress(covered, cursor, tuple(retry_ids), tuple(anchor_ids), witnesses)

    def _read_progress(self):
        """Load bounded, owner-authenticated work tied to the exact comparison baseline."""
        try:
            encoded, _identity = cache._read_private(self._progress_path, cache.MAX_SNAPSHOT_BYTES)
            payload = cache._decode_snapshot(encoded, self.key)
            if (not isinstance(payload, dict)
                    or not self._receipt_matches(payload, version=self._PROGRESS_VERSION)):
                return {}, {}
            scopes = payload["scopes"]
            sources = payload["sources"]
            if not isinstance(scopes, dict) or not isinstance(sources, dict) or len(sources) > _LIMIT:
                return {}, {}
            entries, coordinates = 0, 0
            validated = {}
            for source, sessions in scopes.items():
                if not source or not isinstance(sessions, dict):
                    return {}, {}
                for session, row in sessions.items():
                    progress = self._parse_progress(row)
                    if not session or progress is None:
                        continue
                    entries += 1
                    coordinates += len(progress.retry_ids) + len(progress.anchor_ids)
                    if entries > _LIMIT or coordinates > self.MAX_STORED_RETRY_IDS:
                        return {}, {}
                    validated.setdefault(source, {})[session] = row
            locators = {
                locator: source for locator, source in sources.items()
                if _SHA.fullmatch(locator) and isinstance(source, str) and source
            }
            if len(set(locators.values())) != len(locators):
                return {}, {}
            return validated, locators
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            return {}, {}

    def _progress_state(self):
        scopes, sources = self._read_progress()
        envelope = {"pin": self._pin(self.bank, version=self._PROGRESS_VERSION), "scopes": {}, "sources": {}}
        if self.bank_sha256 is not None:
            envelope["bank_sha256"] = self.bank_sha256
        base_bytes = len(cache._MAGIC) + 65 + len(cache._json(envelope))
        return _ProgressState(scopes, sources, base_bytes=base_bytes, max_coordinates=self.MAX_STORED_RETRY_IDS)

    @staticmethod
    def _progress_locator(reference):
        return bank._sha([reference.account_directory, str(reference.database_path), reference.relative_path])

    def select_progress_source(self, reference, source_key):
        """Discard progress for an older snapshot of this same configured database."""
        if source_key is not None and reference.account_id == self.owner:
            locator = self._progress_locator(reference)
            if locator in self._configured_progress_sources:
                self._select_progress_source(locator, source_key)

    def _select_progress_source(self, locator, source_key):
        previous = self._progress_sources.get(locator)
        if previous == source_key:
            return
        original = self._progress_replacements.get(locator, (previous, None))[0]
        self._progress_replacements[locator] = original, source_key
        if source_key is None:
            del self._progress_sources[locator]
        else:
            self._progress_sources[locator] = source_key
        for coordinate in tuple(self._progress_edits):
            if coordinate[0] == previous:
                del self._progress_edits[coordinate]
        self._progress.discard_source(previous)
        if source_key is not None and source_key not in self._progress.locators:
            self._progress.add_locator(locator, source_key)

    @staticmethod
    def _progress_binding(scope):
        return [scope.peer_id, scope.kind, scope.recovery_group]

    def _progress_row(self, source_key, scope, count):
        if not source_key or scope.account_id != self.owner or scope.session_id in self.ineligible:
            return None
        row = self._progress.row(source_key, scope.session_id)
        if row is None or type(count) is not int or row[:2] != [count, self._progress_binding(scope)]:
            return None
        return row

    def lookup_progress(self, source_key, scope, count):
        row = self._progress_row(source_key, scope, count)
        if row is None:
            if type(count) is int:
                self.discard_progress(source_key, scope)
            return None
        self.used = True
        return self._parse_progress(row)

    def discard_progress(self, source_key, scope):
        """Remove a rejected certificate so a full scan can establish a new prefix."""
        if not source_key or scope.account_id != self.owner or scope.session_id in self.ineligible:
            return
        if self._edit_progress(source_key, scope.session_id, None):
            self._next_progress_write = 0.0

    @staticmethod
    def _progress_advances(previous, row):
        return (previous[:2] == row[:2] and row[2] >= previous[2] and row[3] >= previous[3]
                and (row[2] > previous[2]) == (row[3] > previous[3]))

    def _edit_progress(self, source, session, row):
        previous = self._progress.row(source, session)
        if not self._progress.set_row(source, session, row):
            return False
        coordinate = source, session
        expected = self._progress_edits.get(coordinate, (previous, None))[0]
        self._progress_edits[coordinate] = expected, row
        return True

    def checkpoint_progress(
        self, source_key, scope, count, *,
        covered_rows, after_local_id, retry_ids, anchor_ids, witnesses, check_cancel,
    ):
        """Accept a verified prefix only when every unresolved coordinate can be replayed."""
        if (not source_key or scope.account_id != self.owner or scope.session_id in self.ineligible
                or not self._valid_ids(retry_ids, self.MAX_RETRY_IDS)
                or not self._valid_ids(anchor_ids, 2)):
            return
        fields = self._compact_witnesses(witnesses, scope)
        if fields is None:
            return
        row = [
            count, self._progress_binding(scope), covered_rows, after_local_id,
            sorted(retry_ids), list(anchor_ids), fields,
        ]
        if self._parse_progress(row) is None:
            return
        previous = self._progress.row(source_key, scope.session_id)
        if previous is not None and not self._progress_advances(previous, row):
            return
        if self._edit_progress(source_key, scope.session_id, row) and monotonic() >= self._next_progress_write:
            self.flush_progress(check_cancel)

    @contextmanager
    def _lock_progress(self):
        path = self._progress_lock_path
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        created = True
        try:
            descriptor = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            cache._cache_file_state(path)
            descriptor = os.open(path, flags)
            created = False
        with os.fdopen(descriptor, "r+b") as handle:
            if created and os.name == "nt":
                ensure_owner_only(path)

            def verify():
                if cache._cache_file_state(path) != cache._cache_file_state(path, descriptor=handle.fileno()):
                    raise OSError("The account progress lock was replaced.")

            verify()
            lock_file(handle, blocking=False)
            verify()
            yield verify

    def _merge_progress(self):
        latest = self._progress_state()
        sources = {locator: source for source, locator in latest.locators.items()}
        changed = False
        # Replace only the source generation observed by this writer. Preserve newer selections.
        for locator, (expected, source) in self._progress_replacements.items():
            current = sources.get(locator)
            if current == expected and current != source:
                changed |= latest.discard_source(current)
                sources.pop(locator, None)
                if source is not None and latest.add_locator(locator, source):
                    sources[locator] = source
                    changed = True
        active_locators = {source: locator for locator, source in self._progress_sources.items()}
        for (source, session), (expected, row) in self._progress_edits.items():
            locator = active_locators.get(source)
            if locator is not None and sources.get(locator) != source:
                continue
            current = latest.row(source, session)
            # Reconcile independent progress without dropping another writer's unfinished rows.
            if current != expected and not (
                current is not None and row is not None and row[2] > current[2]
                and self._progress_advances(current, row) and set(current[4]).issubset(row[4])
            ):
                continue
            changed |= latest.set_row(source, session, row)
        return latest, sources, changed

    def flush_progress(self, check_cancel):
        if not self._progress_edits and not self._progress_replacements:
            return
        check_cancel()
        self._next_progress_write = monotonic() + self._PROGRESS_WRITE_SECONDS
        try:
            dependencies, actual = _inputs(self.history)
            if dependencies != self.dependencies or actual != self.bank:
                return
            with self._lock_progress() as verify_lock:
                latest, sources, changed = self._merge_progress()
                saved = {
                    "pin": self._pin(actual, version=self._PROGRESS_VERSION),
                    "scopes": latest.scopes,
                    "sources": {locator: source for source, locator in latest.locators.items()},
                }
                if changed and not self._write_receipt(
                    self._progress_path, saved, actual, self.bank_sha256, check_cancel,
                    prefix=".account-progress-", verify_lock=verify_lock,
                ):
                    return
                self._progress = latest
                self._progress_sources = sources
                self._progress_replacements.clear()
                self._progress_edits.clear()
        except RefreshError:
            raise
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            return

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
        if self._progress_row(source_key, scope, count) is None:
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
        fields = self._compact_witnesses(witnesses, scope)
        if fields is None:
            return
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

    @classmethod
    def _compact_witnesses(cls, witnesses, scope):
        # Only newly verified six-field coordinates may be signed into a receipt.
        if any(not isinstance(item, dict) or not WITNESS_FIELDS.issubset(item) for item in witnesses):
            return None
        fields = [{key: item[key] for key in WITNESS_FIELDS} for item in witnesses]
        return fields if cls._valid_witnesses(fields, scope) else None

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
            self._write_receipt(
                self.path, saved, actual, digest, check_cancel, prefix=".account-comparison-",
            )
        except RefreshError:
            raise
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            return

    def _write_receipt(self, path, saved, actual, digest, check_cancel, *, prefix, verify_lock=None):
        if actual is not None and isinstance(digest, str) and _SHA.fullmatch(digest):
            saved["bank_sha256"] = digest
        payload = cache._json(saved)
        signature = hmac.new(self.key, payload, hashlib.sha256).hexdigest().encode("ascii")
        encoded = cache._MAGIC + signature + b"\n" + payload
        if len(encoded) > cache.MAX_SNAPSHOT_BYTES:
            return False

        def unchanged():
            check_cancel()
            if verify_lock is not None:
                verify_lock()
            return (_inputs(self.history) == (self.dependencies, actual)
                    and cache._read_signing_key(self.directory / "signing.key")[1] == self.key_identity)

        return cache._write_private_cache(path, encoded, unchanged, prefix=prefix)
