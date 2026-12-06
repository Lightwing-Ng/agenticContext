"""Verify the native file notification, commit reader, and durable sink together.

Code version: v1.0.0-codex.0
"""

from contextlib import closing
import hashlib
import json
import sqlite3
import sys
from time import monotonic, sleep

import pytest

from app.core.wechat_archive import wechat_archive_path
from app.core.wechat_live_capture import LiveCapture
from app.core.wechat_live_store import LiveStore
from tests import test_wechat_live_source as source_fixture
from test_wechat_mac_refresh_cipher import make_wal


native = source_fixture.native

def _wait(predicate):
    deadline = monotonic() + 8
    while monotonic() < deadline:
        if predicate():
            return
        sleep(0.02)
    pytest.fail("Timed out waiting for live capture")


@pytest.mark.skipif(sys.platform != 'darwin', reason="macOS kernel vnode notifications")
def test_native_watch_preserves_recalled_body_when_wal_is_created(native, tmp_path, monkeypatch):
    ref, wal, frames = native
    root = tmp_path / 'archive'
    history = wechat_archive_path(root)
    history.parent.mkdir(parents=True)
    owner, peer = ref.account_id, 'wxid_friend'
    partition = 'ios-' + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
    session = 'wechat:' + '1' * 64
    key = 'account:' + owner
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("CREATE TABLE partitions(id,account_id,account_key,identity_status)")
        db.execute("CREATE TABLE conversations(id,peer_id,kind,partition_id,account_key)")
        db.execute("INSERT INTO partitions VALUES(?,?,?,'Verified archive ID')", (partition, owner, key))
        db.execute("INSERT INTO conversations VALUES(?,?,'direct',?,?)", (session, peer, partition, key))
    class Registry:
        def references(self, account, *, load_keys):
            assert account == owner and load_keys
            return [ref]

        def missing_database_count(self, refs):
            return 0

    monkeypatch.setattr("app.core.wechat_live_capture.KeyRegistry", Registry)
    capture = LiveCapture(root)
    capture.config.write_text(json.dumps([owner]))
    capture.config.chmod(0o600)
    with closing(LiveStore(root)) as store:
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
        finally:
            capture.shutdown()
        assert capture.status(owner)['state'] == 'paused'
