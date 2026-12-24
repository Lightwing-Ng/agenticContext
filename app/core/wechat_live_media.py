"""Keep exact, owner-scoped native media copies outside the message reader.

Code version: v1.1.2-codex.0
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
from tempfile import NamedTemporaryFile
from threading import Event, Thread
from time import monotonic, time

from .owner_only_files import ensure_owner_only, ensure_owner_only_directory
from .wechat_archive import wechat_archive_path
from .wechat_live_attachments import (
    attachment_metadata, attachment_source, attachment_suffix, valid_attachment_suffix,
)
from .wechat_live_store import (
    _database_generation,
    _path,
    _private,
    _reader_uri,
    direct_session,
    matches_live_message,
    media_event,
)
from .wechat_live_voice import voice_metadata, voice_source, voice_suffix
from .wechat_live_voice_queue import VoiceQueue, voice_request
from .wechat_mac_refresh_source import _checked_path, identity, matches_native_account_directory
from .wechat_mac_resources import WechatMacResourceResolver, _month


_LOG = logging.getLogger(__name__)
_KINDS = {3: "image", 34: "audio", 43: "video", 47: "sticker", 49: "app", 62: "video"}
_TAGS = {3: "img", 34: "voicemsg", 43: "videomsg", 47: "emoji", 49: "appmsg", 62: "videomsg"}
_IMAGES = {".jpg", ".png", ".gif", ".webp", ".heic", ".avif", ".dat"}
_SUFFIXES = {
    "image": _IMAGES, "sticker": _IMAGES, "video": {".mp4", ".mov", ".webm"}, "audio": {".silk", ".amr"},
}
_V2 = b"\x07\x08V2\x08\x07"
_MD5 = re.compile(r"[0-9a-f]{32}")
_SHA = re.compile(r"[0-9a-f]{64}")
_MAX_FILE = 512 * 1024**2
_MAX_PENDING = 1024**3
_RESERVE = 512 * 1024**2
_WINDOW = 600
_RETRIES = (0.3, 1, 3, 10, 30, 60, 120, 300)


def add_media_locator(row, message):
    """Retain only the native media locator, never the envelope or its URLs."""
    from .wechat_text import _Budget, _parse_document
    from .wechat_wcdb import WCDBBackendUnavailableError, decode_wcdb_text, infer_wcdb_compression_marker

    typ = message["local_type"] & 0xffffffff
    if typ not in _TAGS or message.get("resource", {}).get("kind") != _KINDS[typ]:
        return
    resource = message["resource"]
    if typ == 34:
        # Legacy events lack the XML. New invalid envelopes cannot fall back
        # to an independent lookup using only their row coordinates.
        resource["voice_lookup_blocked"] = True
    if typ == 49 and (message["local_type"] >> 32 != 6 or resource.get("app_subtype") != "6"):
        return
    if resource.get("checksum_md5"):
        return
    try:
        raw = row["message_content"]
        marker = row["compression_marker"]
        if marker is None:
            marker = infer_wcdb_compression_marker(raw)
        text = decode_wcdb_text(raw, marker, limit=256 * 1024)
    except (WCDBBackendUnavailableError, ValueError, TypeError):
        return
    sender = message["sender_id"]
    if sender:
        for ending in (":\r\n", ":\n"):
            if text.startswith(sender + ending):
                text = text[len(sender + ending):]
                break
    if typ == 49:
        metadata = attachment_metadata(text)
        if not resource.get("safe_title") or metadata.get("filename", resource["safe_title"]) == resource["safe_title"]:
            resource.update(metadata)
        return
    root = _parse_document(text, _Budget())
    if root is None or root.tag != "msg":
        return
    nodes = [node for node in root if node.tag in _TAGS.values()]
    if len(nodes) != 1 or nodes[0].tag != _TAGS[typ]:
        return
    if typ == 34:
        node = nodes[0]
        if node.get("fromusername") and node.get("fromusername") != sender:
            return
        fields = voice_metadata(root)
        resource.update(fields)
        if ("checksum_md5" in fields or
                "byte_size" in fields and not node.get("md5") and not node.get("voicemd5")):
            resource.pop("voice_lookup_blocked")
        return
    value = nodes[0].get("md5", "").lower()
    if _MD5.fullmatch(value):
        resource["checksum_md5"] = value


def _reference(row):
    proof = json.loads(row["provenance"])
    if not isinstance(proof, dict):
        return None
    owner, peer = row["account"], row["peer"]
    typ = proof.get("message_type")
    ref = proof.get("resource_reference")
    if (
        type(typ) is not int or typ not in _KINDS or not isinstance(ref, dict)
        or proof.get("text_extraction_kind") != "resource_placeholder"
        or ref.get("kind") != _KINDS[typ] or ref.get("availability") != "metadata_only"
        or ref.get("variant", "original") != "original"
        or typ == 49 and ref.get("app_subtype") != "6"
        or typ == 34 and ref.get("voice_lookup_blocked")
        or ref.get("native_time") != proof.get("unix_timestamp")
        or ref.get("account_id", owner) != owner or ref.get("peer_id", peer) != peer
        or not isinstance(ref.get("checksum_md5"), str) or not _MD5.fullmatch(ref["checksum_md5"])
        or not matches_live_message(row["id"], row["text"], proof, owner, peer, typ)
    ):
        return None
    kind = "file" if typ == 49 else _KINDS[typ]
    return dict(ref, kind=kind, account_id=owner, peer_id=peer, unix_timestamp=proof["unix_timestamp"])


def _directory(root, owner, *, create=False):
    if not isinstance(owner, str) or not owner:
        raise ValueError("Missing media owner.")
    parent = _checked_path(_path(wechat_archive_path(root)).absolute().parent)
    if not _private(parent, directory=True):
        raise PermissionError("Live storage is not private.")
    for name in ("originals", hashlib.sha256(owner.encode()).hexdigest()):
        parent /= name
        if create:
            try:
                parent.mkdir(mode=0o700)
            except FileExistsError:
                pass
            else:
                ensure_owner_only_directory(parent)
        if not _private(parent, directory=True):
            raise PermissionError("The retained media directory is not private.")
    return _checked_path(parent)


def _destination(root, receipt, *, pending=False):
    sha, suffix, kind = receipt["sha256"], receipt["suffix"], receipt["kind"]
    size = receipt["byte_size"]
    valid = valid_attachment_suffix(suffix) if kind == "file" else suffix in _SUFFIXES.get(kind, ())
    if type(size) is not int or not 0 < size <= _MAX_FILE or not _SHA.fullmatch(sha) or not valid:
        raise ValueError("Invalid retained media receipt.")
    name = sha + suffix
    if pending:
        if not _SHA.fullmatch(receipt["event_id"]):
            raise ValueError("Invalid pending media event.")
        name = "." + receipt["event_id"] + "-" + sha + ".pending"
    return _directory(root, receipt["account"]) / name


def retained_file_exists(local_store_root, receipt):
    """Check a scoped receipt for page display without reading the attachment."""
    try:
        path = _destination(local_store_root, receipt)
        return _private(path) and identity(path)[2] == receipt["byte_size"]
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        return False


def _stream(path, output=None, stop=None):
    """Stream bounded bytes between stable identities, refusing links and placeholders."""
    before = identity(_checked_path(path))
    if not 0 < before[2] <= _MAX_FILE:
        raise ValueError("Unsupported live media size.")
    digest = hashlib.sha256()
    locator = hashlib.md5(usedforsecurity=False)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        state = os.fstat(source.fileno())
        if (state.st_dev, state.st_ino) != before[:2]:
            raise ValueError("The live media source changed before reading.")
        header = source.peek(32)[:32]
        remaining = before[2]
        while remaining:
            if stop is not None and stop.is_set():
                raise InterruptedError("Media retention stopped.")
            data = source.read(min(remaining, 1024**2))
            if not data:
                raise ValueError("Incomplete media file.")
            digest.update(data)
            locator.update(data)
            if output is not None:
                output.write(data)
            remaining -= len(data)
    if identity(_checked_path(path)) != before:
        raise ValueError("The live media source changed while reading.")
    return digest.hexdigest(), locator.hexdigest(), header, before[2]


def _suffix(kind, header, verified):
    if kind in {"image", "sticker"}:
        for magic, extension in ((b"\xff\xd8\xff", ".jpg"), (b"\x89PNG\r\n\x1a\n", ".png"),
                                 (b"GIF87a", ".gif"), (b"GIF89a", ".gif")):
            if header.startswith(magic):
                return extension if verified else ""
        if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
            return ".webp" if verified else ""
        if header[4:8] == b"ftyp":
            if verified and header[8:12] in {b"heic", b"heix", b"mif1"}:
                return ".heic"
            if verified and header[8:12] in {b"avif", b"avis"}:
                return ".avif"
            return ""
        if len(header) >= 16 and (header.startswith(_V2) or kind == "sticker"):
            return ".dat"
    if kind == "video" and verified:
        if header.startswith(b"\x1a\x45\xdf\xa3"):
            return ".webm"
        if header[4:8] == b"ftyp":
            return ".mov" if header[8:12] == b"qt  " else ".mp4"
    return ""


def _verified_suffix(ref, header, checksum, size):
    kind = ref["kind"]
    verified = checksum == ref["checksum_md5"]
    if kind in {"audio", "file"}:
        expected = ref.get("byte_size", size)
        if not verified or type(expected) is not int or size != expected:
            return ""
        return voice_suffix(header, size) if kind == "audio" else attachment_suffix(ref)
    return _suffix(kind, header, verified)


def retained_destination(local_store_root, message_id):
    """Revalidate the Live event, account, peer and bytes before revealing a file."""
    if not isinstance(message_id, str) or not _SHA.fullmatch(message_id):
        return None
    try:
        uri = _reader_uri(_path(wechat_archive_path(local_store_root)))
        if not uri:
            return None
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT r.*,e.id,e.text,e.provenance,e.sequence FROM retained_media r "
                "JOIN events e ON e.id=r.event_id AND e.account=r.account AND e.peer=r.peer "
                "WHERE r.event_id=? AND e.ordinal % 2=0", (message_id,),
            ).fetchone()
            if row:
                row = media_event(db, row)
        if not row or not retained_file_exists(local_store_root, row):
            return None
        ref = _reference(row)
        if not ref or ref["kind"] != row["kind"]:
            return None
        path = _destination(local_store_root, row)
        sha, checksum, header, size = _stream(path)
        if (sha != row["sha256"] or size != row["byte_size"] or not _private(path)
                or _verified_suffix(ref, header, checksum, size) != row["suffix"]):
            return None
        opaque = row["suffix"] == ".dat"
        return {
            "status": "file", "path": path,
            "label": "Show preserved native file in Finder" if opaque else "Show preserved original in Finder",
            "evidence": "retained_native_container" if opaque else "retained_verified_original",
        }
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, IndexError):
        return None


def _recalled_candidate(db, notice, *, owner):
    """Look up the exact capture before the readable-original check can succeed."""
    from .wechat_message_recall_status import _row_coordinate, can_match_replacement
    from .wechat_recall_notices import recall_notice

    if not owner or notice["account"] != owner:
        return None
    proof = json.loads(notice["provenance"])
    evidence = recall_notice(notice["text"], proof, peer_id=notice["peer"])
    if not evidence:
        return None
    target = evidence["target_server_id"]
    if not target and not can_match_replacement(evidence, proof, notice["text"]):
        return None
    rows = db.execute(
        "SELECT * FROM events INDEXED BY live_server WHERE account=? AND peer=? AND server=? "
        "AND ordinal % 2=0 LIMIT 16", (owner, notice["peer"], target or notice["server"]),
    ).fetchall()
    if len(rows) >= 16:
        return None
    candidates = []
    for row in rows:
        if row["conversation_id"] != notice["conversation_id"]:
            # Only the bound account can supply the legacy archive route.
            native = direct_session(owner, notice["peer"])
            if not native or {row["conversation_id"], notice["conversation_id"]} != {"", native}:
                continue
        original = json.loads(row["provenance"])
        if original.get("message_type") in (10000, 10002) or original.get("text_extraction_kind") == "system_text":
            continue
        if not target and (
            row["sequence"] >= notice["sequence"]
            or _row_coordinate(row, original) != _row_coordinate(notice, proof)
            or original["live_capture"]["commit_id"] == proof["live_capture"]["commit_id"]
        ):
            continue
        candidates.append(row)
    return candidates[0] if len(candidates) == 1 else None


class LiveMediaRetention:
    """One best-effort worker per verified account, independent of WAL progress."""

    def __init__(self, root, owner, native, *, resolver=None):
        self.root = root
        self.owner = owner
        self.native = native
        self.resolver = resolver or WechatMacResourceResolver(root)
        self.path = _path(wechat_archive_path(root))
        self.generation = _database_generation(self.path)
        self.stop = Event()
        self.wake = Event()
        self.caught_up = Event()
        self.caught_up.set()
        self.thread = None
        self.cursor = None
        self.locator_cursor = None
        self.replay = None
        self.next_sweep = 0
        self.pending = {}
        self.probes = {}
        self.waiting = {}
        self.voices = VoiceQueue(owner, native, self.stop, self.wake)

    def allow_expiry(self, allowed):
        """A pending recall can still be in the unread WAL when a Mac wakes up."""
        if not allowed:
            self.caught_up.clear()
        elif not self.caught_up.is_set():
            self.caught_up.set()
            self.wake.set()

    def start(self):
        if (self.native is None or self.native.parent != self.resolver.modern_root
                or not matches_native_account_directory(self.owner, self.native.name)):
            return
        self.thread = Thread(target=self._run, name="wechat-live-media", daemon=True)
        try:
            self.thread.start()
        except RuntimeError:
            self.thread = None
            _LOG.warning("The local media retention worker is unavailable.")

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread is not None:
            self.thread.join(timeout=3)

    def _source(self, ref):
        checksum, kind = ref["checksum_md5"], ref["kind"]
        if kind == "audio":
            return voice_source(self.resolver, self.native, ref)
        if kind == "file":
            return attachment_source(self.resolver, self.native, ref)
        month = _month(ref["unix_timestamp"])
        if not month:
            return None
        if kind == "sticker":
            roots = (self.native / "business/emoticon/Persist", self.native / "cache" / month / "Emoticon")
            matches = self.resolver._files(root / checksum[:2] / checksum for root in roots)
            if not matches:
                # Reused stickers can still be present in an earlier monthly cache.
                cache = self.native / "cache"
                matches = self.resolver._files(
                    cache / entry.name / "Emoticon" / checksum[:2] / checksum
                    for entry in self.resolver._entries(cache, 128) or ()
                    if re.fullmatch(r"20\d\d-(?:0[1-9]|1[0-2])", entry.name) and entry.name != month
                )
                if 1 < len(matches) <= 12 and sum(state.st_size for _, state in matches) <= 32 * 1024**2:
                    if len({_stream(path, stop=self.stop)[0] for path, _ in matches}) == 1:
                        return min(path for path, _ in matches)
        else:
            scopes, _ = self.resolver._scopes(
                [(self.native, "modern", "verified_account")], kind, ref["peer_id"], month,
            )
            suffixes = _SUFFIXES[kind] | ({".jpeg"} if kind == "image" else {".m4v"})
            # Check each scope once before probing the exact candidate names.
            # A missing month must not require a full ancestry walk per suffix.
            paths = (scope / (checksum + suffix) for scope in scopes if self.resolver._directory(scope)
                     for suffix in suffixes)
            matches = self.resolver._files(path for path in paths if path.exists(follow_symlinks=False))
        return matches[0][0] if len(matches) == 1 else None

    def _publish(self, db, event_id, ref, path, recalled, receipt):
        directory = _directory(self.root, self.owner, create=True)
        voice = isinstance(path, bytes)
        before = None if voice else identity(_checked_path(path))
        size = len(path) if voice else before[2]
        if not receipt and event_id in self.probes and self.probes[event_id][:2] != (path, before):
            return False
        if not 0 < size <= _MAX_FILE or shutil.disk_usage(directory).free < _RESERVE + size:
            return False
        if not recalled:
            current = db.execute(
                "SELECT coalesce(sum(byte_size),0) FROM pending_media WHERE account=?", (self.owner,),
            ).fetchone()[0]
            if current + size > _MAX_PENDING:
                return False
        with NamedTemporaryFile(dir=directory, prefix=".retaining-", delete_on_close=False) as staging:
            ensure_owner_only(Path(staging.name))
            kind = ref["kind"]
            if voice:
                if kind != "audio" or receipt:
                    return False
                sha = hashlib.sha256(path).hexdigest()
                checksum = hashlib.md5(path, usedforsecurity=False).hexdigest()
                header, byte_size = path[:32], staging.write(path)
                if not ref.get("checksum_md5"):
                    ref = dict(ref, checksum_md5=checksum)
            else:
                sha, checksum, header, byte_size = _stream(path, staging, self.stop)
            suffix = _verified_suffix(ref, header, checksum, byte_size)
            if not suffix or byte_size != size or not voice and identity(path) != before:
                return False
            if receipt:
                if (sha, suffix, byte_size) != (receipt["sha256"], receipt["suffix"], receipt["byte_size"]):
                    return False
            elif suffix == ".dat" and kind == "image" and path.suffix != ".dat":
                return False
            if self.stop.is_set() or _database_generation(self.path) != self.generation:
                return False
            record = dict(event_id=event_id, account=self.owner, peer=ref["peer_id"],
                          kind=kind, sha256=sha, suffix=suffix, byte_size=size)
            dest = _destination(self.root, record, pending=not recalled)
            staging.flush()
            os.fsync(staging.fileno())
            existing = identity(dest, optional=True)
            if existing and (not _private(dest) or _stream(dest, stop=self.stop)[0] != sha):
                return False
            linked = False
            # All substantial I/O occurs before this short write transaction.
            # A failed or conflicting receipt must not leave untracked copies.
            try:
                with db:
                    if voice:
                        db.execute("BEGIN IMMEDIATE")
                        current = db.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
                        request = voice_request(db, current) if current else None
                        if not request or (dict(request, checksum_md5=checksum) != ref
                                           or request.get("checksum_md5") not in (None, "", checksum)):
                            raise ValueError("Voice evidence changed during retention.")
                        if not request.get("checksum_md5"):
                            db.execute("INSERT INTO media_locators VALUES(?,?)", (event_id, checksum))
                    if recalled:
                        # Repair a missing file only if every field of the
                        # existing immutable receipt agrees with its new bytes.
                        db.execute(
                            "INSERT INTO retained_media VALUES(:event_id,:account,:peer,:kind,:sha256,:suffix,:byte_size) "
                            "ON CONFLICT(event_id) DO NOTHING", record,
                        )
                        saved = db.execute("SELECT * FROM retained_media WHERE event_id=?", (event_id,)).fetchone()
                        if not saved or dict(saved) != record:
                            raise ValueError("The preserved media receipt conflicts with this file.")
                        db.execute("UPDATE pending_media SET staged_at=0 WHERE event_id=?", (event_id,))
                    else:
                        db.execute(
                            "INSERT INTO pending_media VALUES(:event_id,:account,:peer,:kind,:sha256,:suffix,:byte_size,"
                            ":staged_at)", dict(record, staged_at=int(time())),
                        )
                    if not existing:
                        os.link(staging.name, dest)
                        linked = True
                    elif identity(dest) != existing:
                        raise ValueError("The existing preserved file changed.")
            except BaseException:
                if linked and os.path.samestat(os.fstat(staging.fileno()), dest.lstat()):
                    dest.unlink()
                raise
        return True

    def _capture(self, db, event_id, recalled, *, voice=None):
        row = db.execute(
            "SELECT * FROM events WHERE id=? AND account=? AND ordinal%2=0", (event_id, self.owner),
        ).fetchone()
        existing = db.execute("SELECT * FROM retained_media WHERE event_id=?", (event_id,)).fetchone()
        if not row or existing and retained_file_exists(self.root, existing):
            return True
        if recalled:
            notice = db.execute("SELECT * FROM events WHERE id=? AND account=? AND ordinal%2=1",
                                (recalled, self.owner)).fetchone()
            candidate = _recalled_candidate(db, notice, owner=self.owner) if notice else None
            if not candidate or candidate["id"] != event_id:
                return True
        if voice:
            request, data = voice
            if (voice_request(db, row) != request
                    or db.execute("SELECT 1 FROM pending_media WHERE event_id=?", (event_id,)).fetchone()):
                return True
            return self._publish(db, event_id, request, data, recalled, None)
        event = media_event(db, row)
        ref = _reference(event) if event else None
        if not ref:
            return True
        receipt = db.execute("SELECT * FROM pending_media WHERE event_id=?", (event_id,)).fetchone()
        if receipt:
            if not recalled:
                return True
            if (receipt["account"], receipt["peer"], receipt["kind"]) != (self.owner, row["peer"], ref["kind"]):
                return False
            # Protect the sole pre-recall copy durably across disk pressure,
            # retries and process restarts. Only successful promotion releases it.
            if receipt["staged_at"] >= 0:
                with db:
                    db.execute("UPDATE pending_media SET staged_at=-1 WHERE event_id=?", (event_id,))
            path = _destination(self.root, receipt, pending=True)
            if path.exists(follow_symlinks=False) and _private(path):
                return self._publish(db, event_id, ref, path, True, receipt)
        path = self._source(ref)
        if path is None:
            # Recheck historical misses on the next sweep. Reserve rapid
            # retries for currently arriving messages and their attachments.
            return row["sequence"] <= self.initial and ref["unix_timestamp"] < time() - _WINDOW
        if path.suffix == ".dat" or ref["kind"] == "sticker":
            # A native container may not match its locator digest. Require a
            # second stable observation, and label it as opaque on publication.
            state = identity(_checked_path(path))
            previous = self.probes.get(event_id)
            if previous is None or previous[:2] != (path, state):
                self.probes[event_id] = path, state, monotonic()
                return False
            if monotonic() - previous[2] < 0.2:
                return False
        return self._publish(db, event_id, ref, path, recalled, None)

    def _remember_target(self, key, notice_id):
        self.waiting[key] = notice_id
        if len(self.waiting) > 2048:
            self.waiting.pop(next(iter(self.waiting)))

    def _enqueue(self, db, row):
        from .wechat_recall_notices import recall_notice

        recalled = ""
        if row["account"] != self.owner:
            return
        if row["ordinal"] % 2:
            candidate = _recalled_candidate(db, row, owner=self.owner)
            if not candidate:
                # A different shard can publish an explicitly targeted body later.
                evidence = recall_notice(row["text"], json.loads(row["provenance"]), peer_id=row["peer"])
                if evidence and evidence["target_server_id"]:
                    key = (row["peer"], evidence["target_server_id"])
                    self._remember_target(key, row["id"])
                return
            recalled = row["id"]
            row = candidate
        elif (row["peer"], row["server"]) in self.waiting:
            recalled = self.waiting.pop((row["peer"], row["server"]))
        if '"resource_reference"' not in row["provenance"]:
            return
        key = row["id"]
        if not recalled:
            recalled = self.waiting.pop(key, "")
        if '"kind":"audio"' in row["provenance"]:
            self.voices.offer(key, recalled)
        if '"checksum_md5"' not in row["provenance"]:
            proof = json.loads(row["provenance"])
            if proof.get("message_type") not in _KINDS or (
                proof["message_type"] == 49 and proof["resource_reference"].get("app_subtype") != "6"
            ):
                return
            event = media_event(db, row)
            if event is None or '"checksum_md5"' not in event["provenance"]:
                if recalled:
                    self._remember_target(key, recalled)
                return
        if key not in self.pending or recalled and not self.pending[key][0]:
            self.pending[key] = (recalled, 0, 0)

    def _updated_locators(self, db):
        """A late locator has its own revision even when the event ID is unchanged."""
        if self.locator_cursor is None:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_locators'").fetchone():
                return False
            # Initial events and the recall sweep already see this revision.
            self.locator_cursor = db.execute("SELECT coalesce(max(rowid),0) FROM media_locators").fetchone()[0]
        updates = db.execute(
            "SELECT e.*,l.rowid AS locator_revision FROM media_locators l CROSS JOIN events e "
            "ON e.id=l.event_id WHERE l.rowid>? ORDER BY l.rowid LIMIT 128", (self.locator_cursor,),
        ).fetchall()
        for row in updates:
            if row["account"] == self.owner:
                self._enqueue(db, row)
            self.locator_cursor = row["locator_revision"]
        return len(updates) == 128

    def _expire(self, db):
        expired = db.execute(
            "SELECT * FROM pending_media WHERE account=? AND staged_at BETWEEN 0 AND ? ORDER BY staged_at LIMIT 64",
            (self.owner, int(time()) - _WINDOW),
        ).fetchall()
        for row in expired:
            if self.stop.is_set() or not self.caught_up.is_set():
                return
            if row["event_id"] in self.pending:
                continue
            try:
                path = _destination(self.root, row, pending=True)
                before = identity(path, optional=True)
                if before and (not _private(path) or _stream(path, stop=self.stop)[0] != row["sha256"]):
                    continue
                if row["staged_at"] == 0:
                    retained = _destination(self.root, row)
                    if not _private(retained) or _stream(retained, stop=self.stop)[0] != row["sha256"]:
                        continue
            except (OSError, ValueError, TypeError):
                continue
            with db:
                db.execute("BEGIN IMMEDIATE")
                if (self.wake.is_set() or not self.caught_up.is_set() or _database_generation(self.path) != self.generation
                        or db.execute("SELECT 1 FROM events WHERE account=? AND sequence>? LIMIT 1",
                                      (self.owner, self.cursor)).fetchone()):
                    return
                if identity(path, optional=True) != before:
                    continue
                removed = db.execute(
                    "DELETE FROM pending_media WHERE account=? AND event_id=? AND sha256=? AND staged_at=?",
                    (self.owner, row["event_id"], row["sha256"], row["staged_at"]),
                )
                if removed.rowcount and before:
                    path.unlink()

    def _step(self, db):
        more_locators = self._updated_locators(db)
        ceiling = db.execute("SELECT coalesce(max(sequence),0) FROM events").fetchone()[0]
        if self.cursor is None:
            self.cursor = max(0, ceiling - 4096)
            self.initial = ceiling
        # Read in small, finite batches. Never hold a read cursor while copying.
        latest = db.execute(
            "SELECT * FROM events WHERE sequence>? AND sequence<=? AND account=? "
            """AND (ordinal % 2 = 1 OR instr(provenance,'"resource_reference"')>0) ORDER BY sequence LIMIT 128""",
            (self.cursor, ceiling, self.owner),
        ).fetchall()
        for row in latest:
            if row["sequence"] > self.initial or json.loads(row["provenance"])["unix_timestamp"] >= time() - _WINDOW:
                self._enqueue(db, row)
            self.cursor = row["sequence"]
        if len(latest) < 128:
            self.cursor = ceiling
        if self.replay is None and monotonic() >= self.next_sweep:
            self.replay = ("", 0)
        if self.replay is not None:
            notices = db.execute(
                "SELECT * FROM events INDEXED BY live_recall_notices WHERE ordinal % 2 = 1 AND account=? "
                "AND (conversation_id,sequence)>(?,?) ORDER BY conversation_id,sequence LIMIT 64",
                (self.owner, *self.replay),
            ).fetchall()
            for row in notices:
                self._enqueue(db, row)
                self.replay = (row["conversation_id"], row["sequence"])
            if len(notices) < 64:
                self.replay = None
                self.next_sweep = monotonic() + _WINDOW
        processed = 0
        for key, (recalled, attempt, due) in list(self.pending.items()):
            if self.stop.is_set() or processed and self.wake.is_set():
                break
            if due > monotonic():
                continue
            processed += 1
            try:
                done = self._capture(db, key, recalled)
            except (OSError, ValueError, sqlite3.Error):
                done = False
            if not done and attempt < len(_RETRIES):
                self.pending[key] = (recalled, attempt + 1, monotonic() + _RETRIES[attempt])
            elif not done and recalled and db.execute(
                "SELECT 1 FROM pending_media WHERE account=? AND event_id=? AND staged_at>=0", (self.owner, key),
            ).fetchone():
                # The protection marker itself may fail to commit. Keep this
                # copy out of expiry until a slower retry can protect it.
                self.pending[key] = (recalled, attempt, monotonic() + _WINDOW)
            else:
                del self.pending[key]
                self.probes.pop(key, None)
        if more_locators or len(latest) == 128 or self.replay is not None:
            return 0
        voice_due = self.voices.step(
            db, monotonic(), time() - _WINDOW,
            lambda key, notice, request, data: self._capture(db, key, notice, voice=(request, data)),
        )
        if not self.wake.is_set():
            self._expire(db)
        deadline = min(self.next_sweep, min((work[2] for work in self.pending.values()), default=self.next_sweep))
        if voice_due is not None:
            deadline = min(deadline, voice_due)
        return max(0, min(60, deadline - monotonic()))

    def _run(self):
        while not self.stop.is_set() and _database_generation(self.path) == self.generation:
            try:
                if not _reader_uri(self.path):
                    return
                with closing(sqlite3.connect(self.path.absolute().as_uri() + "?mode=rw", uri=True, timeout=0.25)) as db:
                    db.row_factory = sqlite3.Row
                    while not self.stop.is_set() and _database_generation(self.path) == self.generation:
                        self.wake.clear()
                        self.wake.wait(self._step(db))
            except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                if not self.stop.is_set():
                    _LOG.warning("Local media retention will retry (%s).", type(exc).__name__)
                    self.stop.wait(2)
