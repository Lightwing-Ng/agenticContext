"""Exercise authenticated commit-by-commit live reads on synthetic WeChat tables.

Code version: v1.1.0-codex.0
"""

from contextlib import closing
import os
import sqlite3
import struct
import sys

import pytest

from app.core import wechat_mac_refresh_cipher as cipher
from app.core.wechat_live_source import LiveShard
from app.core.wechat_mac_refresh_projection import _table
from app.core.wechat_mac_refresh_source import KeyReference, SourceSnapshotChanged
from test_wechat_mac_refresh_cipher import KEY, encrypt_page, make_wal


def _reserved_image(con):
    # Fixtures fit in three small, single-leaf rowid tables. Relocate cells to
    # reserve the final 80 bytes as SQLCipher does, without a native extension.
    data = con.serialize()
    pages = []
    for off in range(0, len(data), 4096):
        pg = bytearray(data[off:off+4096])
        start = 100 if off == 0 else 0
        assert pg[start] == 13
        count, first = struct.unpack_from(">HH", pg, start + 3)
        assert first > 400
        pg[first-80:4016] = pg[first:4096]
        struct.pack_into(">H", pg, start+5, first-80)
        for i in range(count):
            p = start + 8 + 2 * i
            ptr = struct.unpack_from(">H", pg, p)[0]
            struct.pack_into(">H", pg, p, ptr-80)
        if not off:
            pg[20] = 80
        pages.append(encrypt_page(bytes(pg), len(pages)+1))
    return pages


@pytest.fixture
def native(tmp_path, monkeypatch):
    if sys.platform != "darwin":
        monkeypatch.setattr(cipher, "_aes_cbc", lambda key, iv, data, op: data)
    owner, peer = "wxid_owner", "wxid_friend"
    db = tmp_path / "message_0.db"
    wal = tmp_path / "message_0.db-wal"
    table = _table(peer)
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE Name2Id(user_name TEXT,is_session INTEGER)")
        conn.executemany("INSERT INTO Name2Id VALUES(?,1)", [(owner,), (peer,)])
        conn.execute(f'CREATE TABLE "{table}"(local_id INTEGER PRIMARY KEY,server_id INTEGER,'
                     'local_type INTEGER,create_time INTEGER,real_sender_id INTEGER,'
                     'message_content TEXT,WCDB_CT_message_content INTEGER)')
        db.write_bytes(b"".join(_reserved_image(conn)))
        conn.execute(f'INSERT INTO "{table}" VALUES(1,60011,1,1810000000,2,?,NULL)', ("first body",))
        after_send = _reserved_image(conn)
        conn.execute(f'UPDATE "{table}" SET local_type=10000, message_content=?',
                     ('<sysmsg type="revokemsg"><revokemsg><newmsgid>60011</newmsgid>'
                      '<replacemsg>friend recalled a message</replacemsg></revokemsg></sysmsg>',))
        after_recall = _reserved_image(conn)
    frames = [(3, 3, after_send[2]), (3, 3, after_recall[2])]
    return KeyReference(owner, owner, "db_storage/message/message_0.db", db, KEY), wal, frames


@pytest.mark.parametrize("posix_file_apis", (True, False))
def test_two_commits_one_wakeup_replay_and_resume(native, monkeypatch, posix_file_apis):
    if not posix_file_apis:
        monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
        monkeypatch.delattr(os, "pread", raising=False)
    ref, wal, frames = native
    reader = LiveShard(ref)
    calls = []
    def collect(rows, gap, cp):
        calls.append((rows, gap, cp))
    assert reader.read_changes(publish=collect)
    assert calls[-1][0:2] == ([], False)
    wal.write_bytes(make_wal(frames))
    assert reader.read_changes(publish=collect)
    assert len(calls) == 3
    (send, gap1, cp1), (recall, gap2, cp2) = calls[1:]
    assert not gap1 and not gap2
    assert send[0][0] == "wxid_friend"
    assert send[0][1]["text"] == "first body"
    assert recall[0][1]["native_text"]["system_message_subtype"] == "revokemsg"
    assert reader.read_changes(publish=collect)
    assert len(calls) == 3
    resumed = LiveShard(ref, cp1)
    assert resumed.read_changes(publish=collect)
    assert calls[-1] == (recall, False, cp2)
    assert len(calls) == 4


def test_write_failure_retries_original_commit(native):
    ref, wal, frames = native
    reader = LiveShard(ref)
    reader.read_changes(publish=lambda *_: None)
    wal.write_bytes(make_wal(frames))
    def fail(*_):
        raise OSError("Local sink busy")
    with pytest.raises(OSError):
        reader.read_changes(publish=fail)
    delivered = []
    reader.read_changes(publish=lambda rows, gap, cp: delivered.extend(rows))
    assert [v["local_type"] for _, v in delivered] == [1, 10000]


def test_incomplete_tail_is_not_published_and_rotation_discloses_gap(native):
    ref, wal, frames = native
    reader = LiveShard(ref)
    reader.read_changes(publish=lambda *_: None)
    events = []
    def collect(rows, gap, cp):
        events.append((rows, gap))
    data = make_wal(frames)
    wal.write_bytes(data[:-3])
    reader.read_changes(publish=collect)
    assert len(events) == 1
    wal.write_bytes(data)
    reader.read_changes(publish=collect)
    assert len(events) == 2
    wal.unlink()
    reader.read_changes(publish=collect)
    assert events[-1] == ([], True)


def test_wal_corruption_never_advances_the_cursor(native):
    ref, wal, frames = native
    reader = LiveShard(ref)
    reader.read_changes(publish=lambda *_: None)
    baseline = reader.checkpoint.copy()
    broken = bytearray(make_wal(frames))
    broken[65] ^= 1
    wal.write_bytes(broken)
    with pytest.raises(SourceSnapshotChanged):
        reader.read_changes(publish=lambda *_: pytest.fail("unexpected publish"))
    assert reader.checkpoint == baseline


def test_green_readiness_requires_verified_native_schema(native):
    ref, wal, _ = native
    from test_wechat_mac_refresh_cipher import plain_page
    ref.database_path.write_bytes(encrypt_page(plain_page(1, count=1), 1))
    with pytest.raises(ValueError, match="Missing native identity"):
        LiveShard(ref).read_changes(publish=lambda *_: pytest.fail("incorrect ready baseline"))


def test_final_schema_failure_preserves_last_readable_checkpoint(native):
    ref, wal, _ = native
    from test_wechat_mac_refresh_cipher import plain_page
    reader = LiveShard(ref)
    reader.read_changes(publish=lambda *_: None)
    cp = reader.checkpoint
    wal.write_bytes(make_wal([(1, 3, encrypt_page(plain_page(1), 1))]))
    with pytest.raises(ValueError, match="Missing native identity"):
        reader.read_changes(publish=lambda *_: pytest.fail("unsupported schema was published"))
    assert reader.checkpoint == cp
