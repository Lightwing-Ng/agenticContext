"""Watch configured local WeChat shards and publish committed changes.

Code version: v1.1.0-codex.0
"""

from __future__ import annotations

from contextlib import ExitStack, closing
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
from .wechat_mac_refresh_source import KeyRegistry, read_stable

_LOG = logging.getLogger(__name__)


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
        return {path for path, (fd, _) in self.handles.items() if fd in changed}


class LiveCapture:
    def __init__(self, root):
        self.root = Path(root)
        self.config = wechat_archive_path(root).with_name('live_accounts.json')
        self.lock = Lock()
        self.stopping = Event()
        self.workers = {}
        self.health = {}

    def status(self, account_id):
        with self.lock:
            return dict(self.health.get(account_id, {'state': 'unavailable'}))

    def _state(self, owner, state, **metrics):
        with self.lock:
            self.health.setdefault(owner, {}).update(state=state, **metrics)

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
        from .wechat_live_source import LiveShard

        registry = KeyRegistry()
        routes = _SessionRoutes(self.root, owner)
        routes.current()
        refs = registry.references(owner, load_keys=True)
        if not refs or len({r.account_directory for r in refs}) != 1:
            raise ValueError("A unique verified local account source is required.")
        store.route_saved_groups(owner)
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
        failed = {}
        with ExitStack() as stack:
            queue = stack.enter_context(closing(select.kqueue()))
            watches = _Vnodes(queue, reader)
            stack.callback(watches.close)
            watches.bind(all_paths)
            while not self.stopping.is_set():
                for key in list(due):
                    if self.stopping.is_set() or due[key] > monotonic():
                        continue

                    def publish(rows, gap, checkpoint):
                        if self.stopping.is_set():
                            raise InterruptedError("Live capture is stopping.")
                        current = routes.current() if rows else {}
                        events = [{'peer_id': peer, 'session_id': current.get(peer, ''), 'message': msg}
                                  for peer, msg in rows]
                        store.publish(owner, key, checkpoint, events, expected=cursors[key], gap=gap)
                        cursors[key] = checkpoint
                        if gap:
                            self._state(owner, 'catching_up', observed_gap=True)

                    try:
                        caught_up = shards[key].read_changes(publish=publish)
                    except Exception as exc:
                        if key not in failed:
                            _LOG.warning("Chat shard %s is waiting to retry (%s).",
                                         Path(key).name, type(exc).__name__)
                        failed[key] = min(30, failed.get(key, 0.25) * 2)
                        due[key] = monotonic() + failed[key]
                        # Rebuild volatile cursors from the last durable commit.
                        cursors[key] = store.checkpoint(owner, key)
                        shards[key] = LiveShard(inputs[key], checkpoint=cursors[key])
                    else:
                        failed.pop(key, None)
                        if caught_up:
                            del due[key]
                        else:
                            due[key] = monotonic() + 0.02
                state = 'unavailable' if failed or missing else 'catching_up' if due else 'live'
                self._state(owner, state, shards=len(shards), pending=len(due))
                timeout = max(0, min(due.values()) - monotonic()) if due else None
                paths = watches.wait(timeout)
                if paths & parents:
                    # Discover replaced sidecars and additional numbered shards by metadata.
                    bound = watches.bind(all_paths)
                    paths = (paths - parents) | bound
                    if registry.missing_database_count(refs) != missing:
                        return
                for path in paths:
                    if path in targets:
                        due.setdefault(targets[path], 0)
                if due:
                    self._state(owner, 'unavailable' if failed or missing else 'catching_up')
