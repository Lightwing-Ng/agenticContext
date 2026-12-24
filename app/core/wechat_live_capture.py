"""Watch configured local WeChat shards and publish committed changes.

Code version: v1.3.0-codex.0
"""

from __future__ import annotations

from contextlib import ExitStack, closing
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import select
import socket
import sqlite3
import stat
import sys
from threading import Event, Lock, Thread
from time import monotonic

from .wechat_archive import wechat_archive_path
from .wechat_mac_refresh_source import KeyRegistry, SourceSnapshotChanged, read_stable

_LOG = logging.getLogger(__name__)


@dataclass(eq=False)
class _SyncRequest:
    peer: str
    session: str
    done: Event = field(default_factory=Event)
    matched: bool = False


class _SessionRoutes:
    """Prefer the unique native conversation for the verified archive account."""

    def __init__(self, root, account):
        self.path = wechat_archive_path(root)
        self.account = account
        self.identity = None
        self.routes = {}

    def current(self):
        from .wechat_global_refresh import _has_verified_native_partition

        state = self.path.stat()
        identity = (state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns)
        if identity != self.identity:
            account_key = 'account:' + self.account
            uri = self.path.resolve().as_uri() + '?mode=ro&immutable=1'
            with closing(sqlite3.connect(uri, uri=True)) as db:
                if not _has_verified_native_partition(db, account_key, self.account):
                    raise ValueError("Live capture needs a verified archive account.")
                candidates = db.execute(
                    "SELECT c.peer_id,c.id,p.identity_status FROM conversations c "
                    "JOIN partitions p ON p.id=c.partition_id WHERE c.account_key=? "
                    "AND p.account_key=c.account_key AND p.account_id=? "
                    "AND c.kind IN ('direct','group') AND p.identity_status IN "
                    "('Verified archive ID','Corroborated export ID')",
                    (account_key, self.account),
                )
                scopes = {}
                for peer, session, status in candidates:
                    by_source = scopes.setdefault(peer, {})
                    by_source.setdefault(status, []).append(session)
                routes = {}
                for peer, by_source in scopes.items():
                    preferred = by_source.get('Verified archive ID') or by_source['Corroborated export ID']
                    if len(preferred) == 1:
                        routes[peer] = preferred[0]
            self.routes, self.identity = routes, identity
        return self.routes


class _Vnodes:
    """Watch both directory entries and open inodes across WAL replacement."""

    def __init__(self, queue, stop_socket):
        self.queue = queue
        self.wakeup = stop_socket
        self.handles = {}
        queue.control([select.kevent(stop_socket, filter=select.KQ_FILTER_READ,
                                     flags=select.KQ_EV_ADD)], 0, 0)

    def close(self):
        for fd, _identity in self.handles.values():
            os.close(fd)
        self.handles.clear()

    def bind(self, paths):
        changed = set()
        for path in paths:
            try:
                info = path.lstat()
                identity = (info.st_dev, info.st_ino)
                if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                    raise ValueError("Unexpected live source file type.")
            except FileNotFoundError:
                identity = None
            existing = self.handles.get(path)
            if existing and identity == existing[1]:
                continue
            if existing:
                os.close(self.handles.pop(path)[0])
                changed.add(path)
            if identity is None:
                continue
            flags = getattr(os, 'O_EVTONLY', os.O_RDONLY) | os.O_NOFOLLOW
            fd = os.open(path, flags)
            try:
                opened = os.fstat(fd)
                if (opened.st_dev, opened.st_ino) != identity:
                    raise OSError("Live source changed while registering.")
                self.queue.control([select.kevent(
                    fd, filter=select.KQ_FILTER_VNODE,
                    flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                    fflags=(select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_RENAME
                            | select.KQ_NOTE_DELETE | select.KQ_NOTE_REVOKE),
                )], 0, 0)
            except BaseException:
                os.close(fd)
                raise
            self.handles[path] = (fd, identity)
            changed.add(path)
        return changed

    def wait(self, timeout):
        events = self.queue.control(None, len(self.handles) + 1, timeout)
        changed = {event.ident for event in events}
        if self.wakeup.fileno() in changed:
            self.wakeup.recv(4096)
        return {path for path, (fd, _) in self.handles.items() if fd in changed}


class LiveCapture:
    def __init__(self, root):
        self.root = Path(root)
        self.config = wechat_archive_path(root).with_name('live_accounts.json')
        self.lock = Lock()
        self.stopping = Event()
        self.workers = {}
        self.health = {}
        self._requests = {}

    def status(self, account_id):
        with self.lock:
            worker = self.workers.get(account_id)
            if worker is not None:
                if self.stopping.is_set():
                    return {'state': 'paused'}
                if not worker[0].is_alive():
                    return {'state': 'unavailable'}
            return dict(self.health.get(account_id, {'state': 'unavailable'}))

    def _state(self, owner, state, **metrics):
        with self.lock:
            self.health.setdefault(owner, {}).update(state=state, **metrics)
            # Fail every request outstanding when a gap is observed, including
            # late arrivals. The stored historical gap does not veto later reads.
            if state in {'paused', 'unavailable'} or metrics.get('observed_gap'):
                self._finish_locked(owner, tuple(self._requests.get(owner, ())), {})

    def _finish_locked(self, owner, batch, routes):
        waiting = self._requests.get(owner)
        for request in batch:
            if request in waiting:
                waiting.remove(request)
                request.matched = routes.get(request.peer) == request.session
                request.done.set()

    def sync_conversation(self, scope, *, check_cancel, timeout=8.0) -> bool:
        """Wait for a new committed read of every shard on the verified account."""
        deadline = monotonic() + timeout
        check_cancel()
        owner = getattr(scope, 'account_id', None)
        peer = getattr(scope, 'peer_id', None)
        session = getattr(scope, 'session_id', None)
        if not all(isinstance(value, str) and value for value in (owner, peer, session)):
            return False
        request = _SyncRequest(peer, session)
        with self.lock:
            worker = self.workers.get(owner)
            if (not worker or not worker[0].is_alive() or self.stopping.is_set()
                    or self.health.get(owner, {}).get('state') not in {'live', 'catching_up'}
                    or monotonic() >= deadline):
                return False
            self._requests.setdefault(owner, set()).add(request)
        try:
            try:
                worker[1].send(b'\x01')
            except BlockingIOError:
                # A full nonblocking socket already has a wakeup pending.
                pass
            except OSError:
                return False
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0 or self.stopping.is_set() or not worker[0].is_alive():
                    return False
                done = request.done.wait(min(remaining, 0.05))
                check_cancel()
                if done:
                    return request.matched and not self.stopping.is_set() and monotonic() <= deadline
        finally:
            with self.lock:
                self._requests[owner].discard(request)

    def start(self):
        if sys.platform != 'darwin' or not self.config.exists() or self.workers:
            return
        try:
            owners = json.loads(read_stable(self.config.absolute(), 8192, private=True))
            if (not isinstance(owners, list) or len(owners) > 16 or
                    any(not isinstance(a, str) or not a or len(a) > 160 for a in owners)):
                raise ValueError("Invalid live account configuration.")
        except (OSError, ValueError):
            _LOG.warning("Could not read the owner-private live account configuration.")
            return
        for owner in dict.fromkeys(owners):
            reader, writer = socket.socketpair()
            writer.setblocking(False)
            thread = Thread(target=self._run, args=(owner, reader), daemon=True,
                            name="wechat-live-capture")
            self.workers[owner] = thread, writer
            self._state(owner, 'catching_up')
            thread.start()

    def shutdown(self):
        self.stopping.set()
        for _, writer in self.workers.values():
            writer.close()
        for thread, _ in self.workers.values():
            thread.join(timeout=5)

    def _run(self, owner, reader):
        with reader:
            while not self.stopping.is_set():
                try:
                    self._watch(owner, reader)
                except Exception as exc:
                    self._state(owner, 'unavailable')
                    _LOG.warning("Local chat monitor could not attach (%s).", type(exc).__name__)
                    self.stopping.wait(15)
        self._state(owner, 'paused')

    def _watch(self, owner, reader):
        from .wechat_live_store import LiveStore

        with closing(LiveStore(self.root)) as store:
            self._watch_sources(owner, reader, store)

    def _watch_sources(self, owner, reader, store):
        from .wechat_live_media import LiveMediaRetention
        from .wechat_live_source import LiveShard
        from .wechat_live_store import _database_generation, _reader_uri

        registry = KeyRegistry()
        routes = _SessionRoutes(self.root, owner)
        routes.current()
        refs = registry.references(owner, load_keys=True)
        if not refs or len({r.account_directory for r in refs}) != 1:
            raise ValueError("A unique verified local account source is required.")
        store.route_saved_groups(owner)
        generation = _database_generation(store.path)
        if generation is None:
            raise ValueError("Live capture storage disappeared.")
        shards, targets, cursors = {}, {}, {}
        inputs = {}
        for ref in refs:
            key = ref.relative_path
            cursors[key] = store.checkpoint(owner, key)
            shards[key] = LiveShard(ref, checkpoint=cursors[key])
            targets[ref.database_path] = targets[Path(str(ref.database_path) + '-wal')] = key
            inputs[key] = ref
        parents = {ref.database_path.parent for ref in refs}
        all_paths = parents | set(targets)
        missing = registry.missing_database_count(refs)
        due = dict.fromkeys(shards, 0.0)
        retry_delays = {}
        failed = set()
        batch = ()

        def report_health(**metrics):
            state = 'unavailable' if failed or missing else 'catching_up' if due else 'live'
            media.allow_expiry(state == 'live')
            self._state(owner, state, shards=len(shards), pending=len(due), **metrics)

        def verify_checkpoints():
            # The writer connection can outlive a replaced file. Check the same
            # published path and committed snapshot visible to a fresh reader.
            uri = _reader_uri(store.path)
            if not uri or _database_generation(store.path) != generation:
                raise ValueError("Live capture storage changed.")
            with closing(sqlite3.connect(uri, uri=True)) as db:
                saved = dict(db.execute("SELECT shard,cursor FROM checkpoints WHERE account=?", (owner,)))
            if _database_generation(store.path) != generation or not all(
                cursor and not cursor.get('uncertain_main')
                and key in saved and json.loads(saved[key]) == cursor
                for key, cursor in cursors.items()
            ):
                raise ValueError("Live capture lost a durable checkpoint.")

        with ExitStack() as stack:
            queue = stack.enter_context(closing(select.kqueue()))
            watches = _Vnodes(queue, reader)
            stack.callback(watches.close)
            watches.bind(all_paths)
            native_root = getattr(registry, "native_root", None)
            native = native_root / refs[0].account_directory if native_root else None
            media = stack.enter_context(closing(LiveMediaRetention(self.root, owner, native)))
            report_health()
            media.start()
            while not self.stopping.is_set():
                if not batch:
                    # Freeze the callers before reading any shard. A later caller
                    # must get its own sweep, even when the first one is busy.
                    with self.lock:
                        batch = tuple(self._requests.get(owner, ()))
                    if batch:
                        before = routes.current()
                        had_cursors = all(cursors.values())
                        for key in shards:
                            due.setdefault(key, 0.0)
                        report_health()
                if due and _database_generation(store.path) != generation:
                    raise ValueError("Live capture storage changed.")
                for key in list(due):
                    if self.stopping.is_set() or due[key] > monotonic():
                        continue

                    def publish(rows, gap, checkpoint):
                        if self.stopping.is_set():
                            raise InterruptedError("Live capture is stopping.")
                        current = routes.current() if rows else {}
                        events = [{'peer_id': peer, 'session_id': current.get(peer, ''), 'message': msg}
                                  for peer, msg in rows]
                        added = store.publish(owner, key, checkpoint, events, expected=cursors[key], gap=gap)
                        cursors[key] = checkpoint
                        if added or any(
                            saved.get("resource", {}).get("checksum_md5")
                            for _, msg in rows for saved in (msg, msg.get("_previous_committed", {}))
                        ):
                            media.wake.set()
                        if gap:
                            report_health(observed_gap=True)

                    try:
                        caught_up = shards[key].read_changes(publish=publish)
                    except Exception as exc:
                        # A concurrent write can invalidate a single read. Keep the
                        # listener pending until a verified retry catches up.
                        if key in retry_delays or not isinstance(exc, SourceSnapshotChanged):
                            if key not in failed:
                                _LOG.warning("Chat shard %s is waiting to retry (%s).",
                                             Path(key).name, type(exc).__name__)
                            failed.add(key)
                        retry_delays[key] = min(30, retry_delays.get(key, 0.25) * 2)
                        due[key] = monotonic() + retry_delays[key]
                        report_health()
                        # Rebuild volatile cursors from the last durable commit.
                        cursors[key] = store.checkpoint(owner, key)
                        shards[key] = LiveShard(inputs[key], checkpoint=cursors[key])
                    else:
                        failed.discard(key)
                        retry_delays.pop(key, None)
                        if caught_up:
                            del due[key]
                        else:
                            due[key] = monotonic() + 0.02
                if batch and not due:
                    if (registry.missing_database_count(refs)
                            or registry.references(owner, load_keys=True) != refs):
                        self._state(owner, 'unavailable')
                        return
                    current = routes.current()
                    matched = current if had_cursors and current == before else {}
                    verify_checkpoints()
                    report_health()
                    with self.lock:
                        self._finish_locked(owner, batch, matched)
                    batch = ()
                    # Another request's wakeup may have been drained between batches.
                    continue
                report_health()
                timeout = max(0, min(due.values()) - monotonic()) if due else None
                paths = watches.wait(timeout)
                if paths & parents:
                    # Discover replaced sidecars and additional numbered shards by metadata.
                    bound = watches.bind(all_paths)
                    paths = (paths - parents) | bound
                    if registry.missing_database_count(refs) != missing:
                        self._state(owner, 'unavailable')
                        return
                for path in paths:
                    if path in targets:
                        due.setdefault(targets[path], 0)
                if due:
                    report_health()
