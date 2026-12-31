"""Exercise authenticated commit-by-commit live reads on synthetic WeChat tables.

Code version: v1.2.2-codex.0
"""

from contextlib import closing
import json
import os
import sqlite3
import struct
import sys
from types import SimpleNamespace

import pytest

from app.core import wechat_mac_refresh_cipher as cipher
from app.core.wechat_live_source import LiveShard
from app.core.wechat_live_store import LiveStore
from app.core.wechat_mac_refresh_projection import _table
from app.core.wechat_mac_refresh_source import KeyReference, SourceSnapshotChanged
from tests.test_wechat_mac_refresh_cipher import KEY, encrypt_page, make_wal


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


def _tables(conn, owner, peer):
    table = _table(peer)
    conn.execute("CREATE TABLE Name2Id(user_name TEXT,is_session INTEGER)")
    conn.executemany("INSERT INTO Name2Id VALUES(?,1)", [(owner,), (peer,)])
    conn.execute(f'CREATE TABLE "{table}"(local_id INTEGER PRIMARY KEY,server_id INTEGER,'
                 'local_type INTEGER,create_time INTEGER,real_sender_id INTEGER,'
                 'message_content TEXT,WCDB_CT_message_content INTEGER)')
    return table


@pytest.fixture
def native(tmp_path, monkeypatch):
    if sys.platform != "darwin":
        monkeypatch.setattr(cipher, "_aes_cbc", lambda key, iv, data, op: data)
    owner, peer = "wxid_owner", "wxid_friend"
    db = tmp_path / "message_0.db"
    wal = tmp_path / "message_0.db-wal"
    with closing(sqlite3.connect(":memory:")) as conn:
        table = _tables(conn, owner, peer)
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
    from tests.test_wechat_mac_refresh_cipher import plain_page
    ref.database_path.write_bytes(encrypt_page(plain_page(1, count=1), 1))
    with pytest.raises(ValueError, match="Missing native identity"):
        LiveShard(ref).read_changes(publish=lambda *_: pytest.fail("incorrect ready baseline"))


def test_final_schema_failure_preserves_last_readable_checkpoint(native):
    ref, wal, _ = native
    from tests.test_wechat_mac_refresh_cipher import plain_page
    reader = LiveShard(ref)
    reader.read_changes(publish=lambda *_: None)
    cp = reader.checkpoint
    wal.write_bytes(make_wal([(1, 3, encrypt_page(plain_page(1), 1))]))
    with pytest.raises(ValueError, match="Missing native identity"):
        reader.read_changes(publish=lambda *_: pytest.fail("unsupported schema was published"))
    assert reader.checkpoint == cp


def _read(reader):
    calls = []
    assert reader.read_changes(publish=lambda rows, gap, cp: calls.append((rows, gap, cp)))
    return calls


@pytest.mark.parametrize("baseline", ["main", "wal", "resumed_wal"])
def test_acknowledged_baseline_body_survives_its_first_recall(native, tmp_path, baseline):
    ref, wal, frames = native
    if baseline == "main":
        ref.database_path.write_bytes(ref.database_path.read_bytes()[:8192] + frames[0][2])
    else:
        wal.write_bytes(make_wal(frames[:1]))
    reader = LiveShard(ref)
    with closing(LiveStore(tmp_path / "store")) as store:
        def publish(rows, gap, cp):
            events = [{"peer_id": peer, "session_id": "", "message": msg} for peer, msg in rows]
            store.publish(ref.account_id, ref.relative_path, cp, events, expected=reader.checkpoint, gap=gap)

        assert reader.read_changes(publish=publish)
        before = reader.checkpoint
        if baseline == "resumed_wal":
            reader = LiveShard(ref, before)
        with closing(sqlite3.connect(store.path)) as db:
            assert not db.execute("SELECT 1 FROM events").fetchone()
            wal.write_bytes(make_wal(frames[1:] if baseline == "main" else frames))
            assert reader.read_changes(publish=publish)
            original, notice = db.execute("SELECT text,provenance FROM events ORDER BY sequence").fetchall()
            assert original[0] == "first body" and "recalled a message" in notice[0]
            left, right = (json.loads(r[1]) for r in (original, notice))
            assert left["unix_timestamp"] == right["unix_timestamp"] == 1810000000
            assert left["live_capture"]["commit_id"] != right["live_capture"]["commit_id"]
            assert "_previous_committed" not in right
            assert store.checkpoint(ref.account_id, ref.relative_path) == reader.checkpoint != before
            assert reader.read_changes(publish=publish)
            assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 2


def test_prestart_message_recall_survives_checkpoint_and_wal_rotation(native, monkeypatch):
    monkeypatch.setattr("app.core.wechat_live_source.time", SimpleNamespace(time=lambda: 1810000001))
    ref, wal, frames = native
    wal.write_bytes(make_wal(frames[:1]))
    reader = LiveShard(ref)
    (baseline, gap, cursor), = _read(reader)
    assert baseline == [] and not gap

    # Checkpoint the send. An unrelated commit in the new WAL consumes the
    # rotation gap before the recall changes the unobserved message page.
    main = ref.database_path.read_bytes()[:8192] + frames[0][2]
    ref.database_path.write_bytes(main)
    modified = cursor["main_mtime"] + 2_000_000_000
    os.utime(ref.database_path, ns=(modified, modified))
    wal.write_bytes(make_wal([(2, 3, main[4096:8192]), frames[1]], salts=b"rotating"))
    (_, rotation_gap, _), (rows, _, _) = _read(reader)
    assert rotation_gap
    (peer, notice), = rows
    assert peer == "wxid_friend" and notice["server_id"] == "60011"
    assert notice["create_time"] == 1810000000 < cursor["started"]
    assert notice["native_text"]["system_message_subtype"] == "revokemsg"
    assert "_previous_committed" not in notice


@pytest.mark.parametrize("case", ["one_transaction", "rotated", "changed_main", "uncertain"])
def test_unacknowledged_or_discontinuous_body_is_never_inferred(native, case, monkeypatch):
    monkeypatch.setattr("app.core.wechat_live_source.time", SimpleNamespace(time=lambda: 1809999999))
    ref, wal, frames = native
    reader = LiveShard(ref)
    if case == "one_transaction":
        _read(reader)
        wal.write_bytes(make_wal([(3, 0, frames[0][2]), frames[1]]))
    elif case == "rotated":
        ref.database_path.write_bytes(ref.database_path.read_bytes()[:8192] + frames[0][2])
        wal.write_bytes(make_wal(frames[:1]))
        _read(reader)
        wal.write_bytes(make_wal(frames[1:], salts=b"rotating"))
    else:
        ref.database_path.write_bytes(ref.database_path.read_bytes()[:8192] + frames[0][2])
        _read(reader)
        if case == "uncertain":
            reader = LiveShard(ref, dict(reader.checkpoint, uncertain_main=True))
        else:
            modified = ref.database_path.stat().st_mtime_ns + 2_000_000_000
            os.utime(ref.database_path, ns=(modified, modified))
        wal.write_bytes(make_wal(frames[1:]))
    (rows, _, _), = _read(reader)
    assert len(rows) == 1 and rows[0][1]["local_type"] == 10000
    assert "_previous_committed" not in rows[0][1]


def _message_image(*, peer="wxid_friend", local=1, server=60011, kind=1, stamp=1810000000,
                   sender=2, text="Synthetic body"):
    with closing(sqlite3.connect(":memory:")) as conn:
        table = _tables(conn, "wxid_owner", peer)
        conn.execute(f'INSERT INTO "{table}" VALUES(?,?,?,?,?,?,NULL)', (local, server, kind, stamp, sender, text))
        return _reserved_image(conn)


@pytest.mark.parametrize("change", [
    {"local": 2}, {"server": 60012}, {"stamp": 1810000001}, {"sender": 404},
    {"peer": "wxid_other"}, {"kind": 10000, "text": "System notice"},
])
def test_reused_page_or_changed_row_cannot_supply_a_preimage(native, change):
    ref, wal, frames = native
    current = ref.database_path.read_bytes()
    ref.database_path.write_bytes(b"".join(_message_image(**change)))
    reader = LiveShard(ref)
    _read(reader)
    wal.write_bytes(make_wal([(1, 0, current[:4096]), (2, 0, current[4096:8192]), frames[1]]))
    (rows, _, _), = _read(reader)
    assert rows[0][0] == "wxid_friend" and rows[0][1]["local_type"] == 10000
    assert "_previous_committed" not in rows[0][1]


@pytest.mark.parametrize("fields,allowed", [
    ("", True),
    ("<newmsgid>60011</newmsgid>", True),
    ("<newmsgid>60099</newmsgid>", False),
    ("<newmsgid>60011</newmsgid><newmsgid>60011</newmsgid>", False),
    ("<session>wxid_other</session>", False),
])
def test_displaced_media_locator_requires_a_matching_recall(native, fields, allowed):
    ref, wal, _ = native
    reader = LiveShard(ref)
    _read(reader)
    locator = "a" * 32
    photo = _message_image(kind=3, text=f'<msg><img md5="{locator}"/></msg>')
    xml = f'<sysmsg type="revokemsg"><revokemsg>{fields}<replacemsg>Recall</replacemsg></revokemsg></sysmsg>'
    notice = _message_image(kind=10000, text=xml)
    wal.write_bytes(make_wal([(3, 3, photo[2]), (3, 3, notice[2])]))
    (send, _, _), (recall, _, _) = _read(reader)
    assert send[0][1]["resource"]["checksum_md5"] == locator
    previous = recall[0][1].get("_previous_committed")
    if allowed:
        assert previous == send[0][1]
    else:
        assert previous is None
