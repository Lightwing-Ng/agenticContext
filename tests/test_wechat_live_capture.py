"""Verify the native file notification, commit reader, and durable sink together.

Code version: v1.2.5-codex.0
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
import selectors
import sqlite3
import sys
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from app.core import wechat_live_capture as monitor
from app.core.owner_only_files import ensure_owner_only
from app.core.wechat_archive import wechat_archive_path
from app.core.wechat_live_capture import LiveCapture
from app.core.wechat_live_source import LiveShard
from app.core.wechat_live_store import LiveStore
from app.core.wechat_mac_refresh_projection import ConversationScope
from app.core.wechat_mac_refresh_source import SourceSnapshotChanged
from tests import test_wechat_live_source as source_fixture
from tests.test_wechat_mac_refresh_cipher import make_wal


native = source_fixture.native


def test_listener_drops_stale_green_when_stopped_or_worker_exits(tmp_path):
    capture = LiveCapture(tmp_path)
    capture.workers["owner"] = SimpleNamespace(is_alive=lambda: False), None
    capture._state("owner", "live")
    assert capture.status("owner")["state"] == "unavailable"
    capture.stopping.set()
    assert capture.status("owner")["state"] == "paused"
    assert capture.status("other")["state"] == "unavailable"


def test_shard_health_recovers_from_transient_writes_without_masking_failures(tmp_path, monkeypatch):
    """Drive retries with a simulated clock and the real checkpoint store."""
    owner = "wxid_owner"
    capture = LiveCapture(tmp_path)
    path = tmp_path / "message_0.db"
    ref = SimpleNamespace(account_directory=owner, database_path=path, relative_path=path.name)
    clock = 0.0
    states = []
    checkpoints = []
    missing = 0
    outcomes = iter([
        SourceSnapshotChanged, SourceSnapshotChanged, True,
        SourceSnapshotChanged, True, OSError, SourceSnapshotChanged, True,
    ])

    def read_changes(shard, *, publish):
        outcome = next(outcomes)
        if not states:
            publish([], False, {"frame": 1})
        else:
            checkpoints.append(shard.checkpoint)
        if isinstance(outcome, type):
            raise outcome("Synthetic read interruption")
        return outcome

    def wait(timeout):
        nonlocal clock, missing
        states.append(capture.status(owner)["state"])
        if len(states) == 8:
            missing = 1
            return {path.parent}
        if timeout is None:
            return {path}
        clock += timeout
        return set()

    registry = SimpleNamespace(
        references=lambda *args, **kwargs: [ref],
        missing_database_count=lambda refs: missing,
    )
    watcher = SimpleNamespace(bind=lambda paths: set(), close=lambda: None, wait=wait)
    monkeypatch.setattr(monitor, "monotonic", lambda: clock)
    monkeypatch.setattr(monitor, "KeyRegistry", lambda: registry)
    monkeypatch.setattr(monitor._SessionRoutes, "current", lambda self: {})
    monkeypatch.setattr(monitor, "select", SimpleNamespace(kqueue=selectors.DefaultSelector))
    monkeypatch.setattr(monitor, "_Vnodes", lambda *_: watcher)
    monkeypatch.setattr(LiveShard, "read_changes", read_changes)
    with closing(LiveStore(tmp_path)) as store:
        capture._watch_sources(owner, None, store)
    assert states == [
        "catching_up", "unavailable", "live", "catching_up", "live",
        "unavailable", "unavailable", "live",
    ]
    assert checkpoints == [{"frame": 1}] * (len(states) - 1)
    assert capture.status(owner)["state"] == "unavailable"


def _wait(predicate):
    deadline = monotonic() + 8
    while monotonic() < deadline:
        if predicate():
            return
        sleep(0.02)
    pytest.fail("Timed out waiting for live capture")


def _configured_capture(refs, tmp_path, monkeypatch):
    root = tmp_path / 'archive'
    history = wechat_archive_path(root)
    history.parent.mkdir(parents=True)
    owner, peer = refs[0].account_id, 'wxid_friend'
    # Use the fixed iOS archive coordinate for the synthetic native fixture.
    assert owner == "wxid_owner"
    partition = "ios-9c076b39ca3e26238195cc4f52ccae96"
    session = 'wechat:' + '1' * 64
    key = 'account:' + owner
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("CREATE TABLE partitions(id,account_id,account_key,identity_status)")
        db.execute("CREATE TABLE conversations(id,peer_id,kind,partition_id,account_key)")
        db.execute("INSERT INTO partitions VALUES(?,?,?,'Verified archive ID')", (partition, owner, key))
        db.execute("INSERT INTO conversations VALUES(?,?,'direct',?,?)", (session, peer, partition, key))
    class Registry:
        missing = 0

        def references(self, account, *, load_keys):
            assert account == owner and load_keys
            return refs

        def missing_database_count(self, refs):
            return self.missing

    registry = Registry()
    monkeypatch.setattr(monitor, "KeyRegistry", lambda: registry)
    capture = LiveCapture(root)
    capture.config.write_text(json.dumps([owner]))
    ensure_owner_only(capture.config)
    return capture, ConversationScope(session, owner, peer, "direct"), registry


@pytest.mark.skipif(sys.platform != 'darwin', reason="macOS kernel vnode notifications")
def test_native_watch_preserves_recalled_body_when_wal_is_created(native, tmp_path, monkeypatch):
    ref, wal, frames = native
    capture, scope, _ = _configured_capture([ref], tmp_path, monkeypatch)
    owner, session = scope.account_id, scope.session_id
    with closing(LiveStore(capture.root)) as store:
        capture.start()
        try:
            _wait(lambda: capture.status(owner)['state'] == 'live')
            initial = store.checkpoint(owner, ref.relative_path)
            assert initial['frame'] == 0
            wal.write_bytes(make_wal(frames))
            _wait(lambda: store.checkpoint(owner, ref.relative_path)['frame'] == 2)
            _wait(lambda: capture.status(owner)['state'] == 'live')
            with closing(sqlite3.connect(store.path)) as db:
                rows = db.execute("SELECT conversation_id,text FROM events ORDER BY sequence").fetchall()
            assert [r[0] for r in rows] == [session, session]
            assert rows[0][1] == 'first body'
            assert 'recalled a message' in rows[1][1]
            assert capture.sync_conversation(scope, check_cancel=lambda: None)
        finally:
            capture.shutdown()
        assert capture.status(owner)['state'] == 'paused'


@pytest.fixture
def listener_store(tmp_path, monkeypatch):
    store = LiveStore(tmp_path / "archive")
    monkeypatch.setattr("app.core.wechat_live_store.LiveStore", lambda root: store)
    return store


@pytest.fixture
def listener(native, tmp_path, monkeypatch, listener_store):
    """Use only socket wakeups, so file notifications cannot satisfy manual requests."""
    ref, wal, frames = native
    other = replace(ref, relative_path="db_storage/message/message_1.db",
                    database_path=tmp_path / "message_1.db")
    other.database_path.write_bytes(ref.database_path.read_bytes())
    capture, scope, registry = _configured_capture([ref, other], tmp_path, monkeypatch)

    def watcher(queue, reader):
        # The full suite can assign a socket above select()'s descriptor limit.
        # LiveCapture closes the selector with the rest of the watch resources.
        queue.register(reader, selectors.EVENT_READ)

        def wait(timeout):
            if queue.select(timeout):
                reader.recv(4096)
            return set()
        return SimpleNamespace(bind=lambda paths: set(), close=lambda: None, wait=wait)

    monkeypatch.setattr(monitor, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(monitor, "select", SimpleNamespace(kqueue=selectors.DefaultSelector))
    monkeypatch.setattr(monitor, "_Vnodes", watcher)
    capture.start()
    try:
        _wait(lambda: capture.status(scope.account_id)["state"] == "live")
        yield capture, scope, registry, ref, other, wal, frames
    finally:
        capture.shutdown()


def test_manual_sync_persists_same_row_recall_and_accepts_unchanged_shards(listener, monkeypatch):
    capture, scope, _, ref, _, wal, frames = listener
    owner = scope.account_id
    # The two commits must span separate reader batches.
    monkeypatch.setattr("app.core.wechat_live_source.MAX_BATCH_FRAMES", 1)
    with closing(LiveStore(capture.root)) as store:
        wal.write_bytes(make_wal(frames))
        assert store.checkpoint(owner, ref.relative_path)["frame"] == 0
        assert capture.sync_conversation(scope, check_cancel=lambda: None)
        assert store.checkpoint(owner, ref.relative_path)["frame"] == 2
        assert capture.sync_conversation(scope, check_cancel=lambda: None)
        with closing(sqlite3.connect(store.path)) as db:
            rows = db.execute("SELECT server,text FROM events ORDER BY sequence").fetchall()
        assert len(rows) == 2 and rows[0] == ("60011", "first body")
        assert rows[1][0] == "60011" and "recalled a message" in rows[1][1]
        wal.unlink()
        assert not capture.sync_conversation(scope, check_cancel=lambda: None)
        assert store.last_gap(owner, ref.relative_path)
        assert capture.sync_conversation(scope, check_cancel=lambda: None)


def test_manual_sync_requires_matching_route_and_complete_coverage(listener):
    capture, scope, registry, _, _, _, _ = listener
    for field in ("account_id", "peer_id", "session_id"):
        assert not capture.sync_conversation(replace(scope, **{field: "wrong"}), check_cancel=lambda: None)
    assert capture.sync_conversation(scope, check_cancel=lambda: None)
    registry.missing = 1
    assert not capture.sync_conversation(scope, check_cancel=lambda: None)
    _wait(lambda: capture.status(scope.account_id)["state"] == "unavailable")


def test_manual_sync_requires_all_durable_checkpoints(listener):
    capture, scope, _, _, other, _, _ = listener
    with closing(LiveStore(capture.root)) as store, closing(sqlite3.connect(store.path)) as db:
        with db:
            db.execute("DELETE FROM checkpoints WHERE shard=?", (other.relative_path,))
        assert not capture.sync_conversation(scope, check_cancel=lambda: None)
    assert capture.status(scope.account_id)["state"] == "unavailable"


def test_manual_sync_rejects_replaced_store_even_with_identical_checkpoints(listener, listener_store, monkeypatch):
    capture, scope, _, _, other, _, _ = listener
    path = listener_store.path
    replacement = path.with_name("replacement.sqlite3")
    with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(replacement)) as dest:
        source.backup(dest)
    ensure_owner_only(replacement)
    read = LiveShard.read_changes

    def swap(shard, *, publish):
        result = read(shard, publish=publish)
        if shard.reference == other:
            if sys.platform == "win32":
                # Windows requires the writer handle to close before a real file swap.
                listener_store.close()
            replacement.replace(path)
        return result

    monkeypatch.setattr(LiveShard, "read_changes", swap)
    assert not capture.sync_conversation(scope, check_cancel=lambda: None)
    assert capture.status(scope.account_id)["state"] == "unavailable"


def test_manual_sync_retries_transient_writes_but_fails_on_read_errors(listener, monkeypatch):
    capture, scope, _, _, _, _, _ = listener
    read = LiveShard.read_changes
    failures = [SourceSnapshotChanged]

    def interrupt(shard, *, publish):
        if failures:
            raise failures.pop()("Synthetic read error")
        return read(shard, publish=publish)

    monkeypatch.setattr(LiveShard, "read_changes", interrupt)
    assert capture.sync_conversation(scope, check_cancel=lambda: None)
    failures.append(OSError)
    assert not capture.sync_conversation(scope, check_cancel=lambda: None)
    assert capture.status(scope.account_id)["state"] == "unavailable"


def test_manual_sync_late_callers_need_a_new_read_of_each_shard(listener, monkeypatch):
    capture, scope, _, first, other, _, _ = listener
    entered, release = Event(), Event()
    read = LiveShard.read_changes
    checked = []

    def gate(shard, *, publish):
        result = read(shard, publish=publish)
        checked.append(shard.reference)
        if len(checked) == 1:
            entered.set()
            assert release.wait(4)
        return result

    monkeypatch.setattr(LiveShard, "read_changes", gate)
    with ThreadPoolExecutor(max_workers=2) as pool:
        early = pool.submit(capture.sync_conversation, scope, check_cancel=lambda: None)
        try:
            assert entered.wait(2)
            late = pool.submit(capture.sync_conversation, scope, check_cancel=lambda: None)
            _wait(lambda: len(capture._requests[scope.account_id]) == 2)
        finally:
            release.set()
        assert early.result(timeout=2) and late.result(timeout=2)
    assert checked == [first, other, first, other]


def test_manual_sync_timeout_cancel_and_shutdown_do_not_accept_stale_green(listener, monkeypatch):
    capture, scope, _, _, _, _, _ = listener
    entered, release = Event(), Event()
    read = LiveShard.read_changes

    def gate(shard, *, publish):
        entered.set()
        assert release.wait(4)
        return read(shard, publish=publish)

    def cancel():
        if entered.is_set():
            raise InterruptedError("Canceled")

    monkeypatch.setattr(LiveShard, "read_changes", gate)
    try:
        with pytest.raises(InterruptedError, match="Canceled"):
            capture.sync_conversation(scope, check_cancel=cancel)
        assert not capture.sync_conversation(scope, check_cancel=lambda: None, timeout=0.02)
        assert not capture._requests[scope.account_id]
    finally:
        release.set()
    assert capture.sync_conversation(scope, check_cancel=lambda: None)
    capture.shutdown()
    assert not capture.sync_conversation(scope, check_cancel=lambda: None)
