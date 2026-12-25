"""Read committed native WAL changes without opening WeChat's SQLite connection.

Code version: v1.1.1-codex.0
"""

from collections import Counter
from contextlib import ExitStack, contextmanager
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import struct
import time

from . import wechat_mac_refresh_cipher as cipher
from .wechat_live_btree import InvalidTree, TableIndex
from .wechat_mac_refresh_source import RefreshError, SourceSnapshotChanged, _checked_path, identity

FRAME_SIZE = 24 + cipher.PAGE_SIZE
PAGE_LIMIT = cipher.MAX_DATABASE_BYTES // cipher.PAGE_SIZE
MAX_BATCH_FRAMES = 256


@contextmanager
def _open(path):
    before = identity(_checked_path(path))
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != before[:2]:
            raise SourceSnapshotChanged("The live source moved.")
        yield fd, before
    finally:
        os.close(fd)


def _read_at(fd, size, offset):
    if hasattr(os, "pread"):
        return os.pread(fd, size, offset)
    # Each read pass owns its descriptors, so a seek cannot race another reader.
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, size)


def _digest(data):
    return hashlib.sha256(data).digest()


def _generation(salt, main, header=b"", wal=None):
    files = (main[:2], wal[:2] if header else ())
    return hashlib.sha256(salt + header + str(files).encode()).hexdigest()


def _wal_header(data):
    if len(data) != 32:
        raise SourceSnapshotChanged("The WAL header is still changing.")
    magic, version, size = struct.unpack(">III", data[:12])
    if magic not in (0x377F0682, 0x377F0683) or version != 3007000 or size != 4096:
        raise RefreshError("Unsupported live WAL format.")
    order = "<" if magic == 0x377F0682 else ">"
    seed = struct.unpack(">II", data[24:])
    if cipher._checksum(data[:24], order) != seed:
        raise SourceSnapshotChanged("The WAL header could not be verified.")
    return order, seed


def _commits(fd, header, start, seed, size, *, stop=None, max_batch=None):
    """Validate the incremental checksum chain, stopping only at a commit boundary."""
    order, _ = _wal_header(header)
    frames = min((size - 32) // FRAME_SIZE, (cipher.MAX_WAL_BYTES - 32) // FRAME_SIZE)
    if stop is not None:
        frames = min(frames, stop)
    pending = {}
    commits = []
    for i in range(start + 1, frames + 1):
        off = 32 + (i - 1) * FRAME_SIZE
        data = _read_at(fd, FRAME_SIZE, off)
        if len(data) != FRAME_SIZE or data[8:16] != header[16:24]:
            break
        n, size_after = struct.unpack(">II", data[:8])
        if not 0 < n <= PAGE_LIMIT or n == cipher.LOCK_BYTE_PAGE_NUMBER or size_after > PAGE_LIMIT:
            raise RefreshError("Invalid live WAL frame.")
        seed = cipher._checksum(data[24:], order, cipher._checksum(data[:8], order, seed))
        if seed != struct.unpack(">II", data[16:24]):
            raise SourceSnapshotChanged("The WAL frame could not be verified.")
        pending[n] = (off + 24, _digest(data[24:]))
        if size_after:
            commits.append((i, size_after, seed, pending))
            pending = {}
            if max_batch is not None and i - start >= max_batch and i < frames:
                return commits, False
    return commits, True


class _HistoricalPageUnavailable(InvalidTree):
    """A checkpoint may have overwritten a page needed for an older commit."""


class LiveShard:
    """Keep authenticated WAL coordinates in memory; acknowledge storage before advancing."""

    def __init__(self, reference, checkpoint=None):
        self.reference = reference
        self.checkpoint = checkpoint
        self._overlay = {}
        self._active = None
        self._page_count = 0
        self._index = None

    def _read_image(self, wfd, locator, key, salt, n):
        off, fingerprint = locator
        raw = _read_at(wfd, 4096, off)
        if _digest(raw) != fingerprint:
            raise SourceSnapshotChanged("The live WAL generation changed.")
        return cipher.decrypt_page(key, raw, n, salt)

    def read_changes(self, *, publish):
        """Publish ([(peer, message)], gap, cursor) per commit. Return whether caught up."""
        ref = self.reference
        path = Path(ref.database_path)
        wal = Path(str(path) + "-wal")
        journal = identity(Path(str(path) + "-journal"), optional=True)
        if journal and journal[2]:
            raise RefreshError("The live source has a rollback journal.")
        try:
            with ExitStack() as stack:
                mfd, main = stack.enter_context(_open(path))
                if not 0 < main[2] <= cipher.MAX_DATABASE_BYTES or main[2] % 4096:
                    raise RefreshError("Unsupported live database size.")
                first = _read_at(mfd, 4096, 0)
                salt = first[:16]
                cipher._validate_plaintext_header(cipher.decrypt_page(ref.key, first, 1, salt))
                wid = identity(wal, optional=True)
                if wid and wid[2] > cipher.MAX_WAL_BYTES:
                    raise RefreshError("Live WAL exceeds the supported bound.")
                wfd = None
                header = b""
                if wid and wid[2]:
                    wfd, wid = stack.enter_context(_open(wal))
                    header = _read_at(wfd, 32, 0)
                    _wal_header(header)

                def stable():
                    if identity(path) != main:
                        raise SourceSnapshotChanged("The live main file changed during the read.")
                    now = identity(wal, optional=True)
                    if (now or ())[:2] != (wid or ())[:2]:
                        raise SourceSnapshotChanged("The live WAL was replaced.")
                    if wfd is not None and header != _read_at(wfd, 32, 0):
                        raise SourceSnapshotChanged("The live WAL was reset.")
                    if wfd is None and now and now[2]:
                        raise SourceSnapshotChanged("The live WAL appeared.")

                return self._consume(mfd, wfd, main, wid, header, salt, publish, stable)
        except Exception:
            # Reconstruct state from the last acknowledged cursor on retry.
            self._active = None
            self._overlay.clear()
            self._index = None
            raise

    def _consume(self, mfd, wfd, main, wid, header, salt, publish, stable):
        cp = self.checkpoint
        gen = _generation(salt, main, header, wid)
        same = bool(cp and cp.get("generation") == gen)
        origin = int(time.time()) if cp is None else cp["started"]
        frame = cp["frame"] if same else 0
        seed = _wal_header(header)[1] if header else (0, 0)
        if self._active != gen:
            self._overlay.clear()
            self._index = None
            if frame:
                prefix, _ = _commits(wfd, header, 0, seed, wid[2], stop=frame)
                if not prefix or prefix[-1][0] != frame or list(prefix[-1][2]) != cp["checksum"]:
                    raise RefreshError("The live checkpoint does not match the committed WAL.")
                for _, count, _, pages in prefix:
                    self._apply(pages, count)
            self._active = gen
            if not self._overlay:
                self._page_count = 0
        if frame:
            seed = tuple(cp["checksum"])
            previous = _read_at(wfd, 24, 32 + (frame - 1) * FRAME_SIZE)
            if (len(previous) != 24 or previous[8:16] != header[16:24]
                    or struct.unpack(">II", previous[16:24]) != seed):
                raise SourceSnapshotChanged("The acknowledged live WAL frame changed.")
        batch, caught_up = _commits(
            wfd, header, frame, seed, wid[2],
            max_batch=MAX_BATCH_FRAMES if cp else None,
        ) if header else ([], True)

        def save(rows, gap, frame, checksum, *, uncertain=False):
            cursor = dict(generation=gen, frame=frame, checksum=list(checksum),
                          started=origin, main_mtime=main[3], had_wal=bool(header),
                          uncertain_main=uncertain)
            stable()
            publish(rows, gap, cursor)
            self.checkpoint = cursor

        changed_main = cp is not None and (
            cp.get("main_mtime") != main[3] or bool(cp.get("uncertain_main"))
        )
        gap = cp is not None and not same and bool(cp.get("had_wal"))
        # A checkpoint copies already observed committed frames into main. Within
        # the same WAL generation, these writes do not invalidate table routing.
        if not same:
            self._index = None

        # The first committed boundary defines the baseline. Later recalls
        # can keep a pre-start timestamp even when a checkpoint erased the pre-image.
        if cp is None or not batch:
            for _, count, _, pages in batch:
                self._apply(pages, count)
            if batch:
                frame, _, seed, _ = batch[-1]
            if self._index is None:
                @lru_cache(maxsize=384)
                def current(n):
                    if n in self._overlay:
                        return self._read_image(wfd, self._overlay[n], self.reference.key, salt, n)
                    raw = _read_at(mfd, 4096, (n - 1) * 4096)
                    return cipher.decrypt_page(self.reference.key, raw, n, salt)
                count = self._page_count or main[2] // 4096
                self._index = TableIndex(current, count, self.reference.account_id)
            if not same or changed_main:
                save([], gap or changed_main, frame, seed)
            stable()
            return True

        future = Counter(n for _, _, _, pages in batch for n in pages)
        key = self.reference.key
        for position, (frame, count, checksum, updates) in enumerate(batch):
            prior = self.checkpoint
            prior_count = self._page_count or main[2] // 4096
            # The first WAL commit may follow a verified main-only baseline.
            # A rotated WAL or a changed main file cannot prove its pre-image.
            continuous = not (changed_main or gap) and (
                (prior.get("generation") == gen and prior["frame"] < frame)
                or (prior.get("had_wal") is False and prior.get("frame") == 0
                    and prior.get("generation") == _generation(salt, main))
            )
            for n in updates:
                future[n] -= 1
            pages = {n: self._read_image(wfd, item, key, salt, n)
                     for n, item in updates.items() if n <= count}

            @lru_cache(maxsize=384)
            def base(n):
                if not 0 < n <= max(count, prior_count):
                    raise InvalidTree("Page outside committed extent")
                if n in self._overlay:
                    return self._read_image(wfd, self._overlay[n], key, salt, n)
                if changed_main and (future[n] or not caught_up):
                    raise _HistoricalPageUnavailable("Earlier main page is unavailable after checkpoint")
                raw = _read_at(mfd, 4096, (n - 1) * 4096)
                return cipher.decrypt_page(key, raw, n, salt) if len(raw) == 4096 else None

            def read(n):
                if not 0 < n <= count:
                    raise InvalidTree("Page outside current commit")
                data = pages.get(n)
                if data is None:
                    data = base(n)
                if data is None:
                    raise InvalidTree("Missing committed page")
                return data

            def previous(n):
                if n > prior_count or (changed_main and n not in self._overlay):
                    return None
                return base(n)

            before = self._index

            @lru_cache(maxsize=1)
            def prior_index():
                # After a restart the in-memory route may be missing. Rebuild
                # only for a recall that actually displaced a committed row.
                return before or TableIndex(previous, prior_count, self.reference.account_id)

            try:
                if self._index is None or self._index.metadata_pages.intersection(updates):
                    self._index = TableIndex(read, count, self.reference.account_id)
                rows, partial = self._index.changed_rows(
                    read, previous, pages, count, self.reference.account_id,
                    prior_index=prior_index if continuous else None,
                )
            except _HistoricalPageUnavailable:
                self._index = None
                rows, partial = [], True
            save(rows, gap or partial, frame, checksum,
                 uncertain=changed_main and (not caught_up or position < len(batch) - 1))
            self._apply(updates, count)
            gap = False
            base.cache_clear()
        return caught_up

    def _apply(self, updates, count):
        self._overlay.update(updates)
        if count < self._page_count or any(n > count for n in updates):
            self._overlay = {n: v for n, v in self._overlay.items() if n <= count}
        self._page_count = count
