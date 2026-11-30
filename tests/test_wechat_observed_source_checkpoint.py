"""Keep observed-prefix comparison separate from proven SQLite commit coverage.

Code version: v1.1.0-codex.0
"""

from contextlib import closing
from dataclasses import replace
import hashlib
from pathlib import Path
import sqlite3
import struct
import sys
from types import SimpleNamespace

import pytest

from app.core import wechat_account_checkpoints as checkpoints
from app.core import wechat_mac_refresh_source as native
from tests.test_wechat_mac_refresh_cipher import checksum_reference, make_wal


def _headers(*, page_size=0, frames=0, pages=0, change=0, big_endian=0, last=(0, 0), salt=bytes(8)):
    header = struct.pack("=IIIBBHII", 3007000, 0, change, 1, big_endian, page_size, frames, pages)
    header += struct.pack("=II", *last) + salt
    header += struct.pack("=II", *checksum_reference(header, sys.byteorder))
    return header * 2


@pytest.fixture
def observed(tmp_path):
    # A reopened reader of a fully checkpointed WAL database initializes this real zero-frame index.
    producer = tmp_path / "producer.db"
    with closing(sqlite3.connect(producer)) as writer:
        writer.execute("PRAGMA page_size=4096")
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("CREATE TABLE records(value INTEGER)")
        writer.commit()
    with closing(sqlite3.connect(producer)) as reader:
        assert reader.execute("SELECT value FROM records").fetchall() == []
        zero_index = Path(str(producer) + "-shm").read_bytes()
    account = "wxid_synthetic"
    directory = account + "_abcd"
    relative = "db_storage/message/message_0.db"
    path = tmp_path.resolve() / directory / relative
    path.parent.mkdir(parents=True)
    page = bytes(4096)
    path.write_bytes(page * 2)
    reference = native.KeyReference(account, directory, relative, path)
    wal = make_wal([(1, 2, page)]) + bytes(24)
    Path(str(path) + "-wal").write_bytes(wal)
    Path(str(path) + "-shm").write_bytes(zero_index)
    source = native._source_receipt(
        reference, hashlib.sha256(page * 2).hexdigest(), hashlib.sha256(wal).hexdigest(), {
            "encrypted_pages_authenticated": True, "authenticated_output_page_count": 2,
            "output_page_count": 2, "lock_byte_page_count": 0,
        },
    )
    database = SimpleNamespace(partial=True, account_directory=directory, source=source,
                               wal_tail_status="zero_preallocation")
    cache = checkpoints.AccountCheckpoints.__new__(checkpoints.AccountCheckpoints)
    cache.owner = account
    return cache, reference, database


def test_reset_index_reuses_only_identical_observed_prefix(observed):
    cache, reference, database = observed
    key = cache.observed_source_key(reference, database)
    assert key.startswith("observed-prefix-v1:")
    assert cache.observed_source_key(reference, database) == key
    assert cache.source_key(reference, database) is None
    replacement = reference.database_path.with_name("replacement")
    replacement.write_bytes(reference.database_path.read_bytes())
    replacement.replace(reference.database_path)
    assert cache.observed_source_key(reference, database) not in {key, None}
    assert database.partial


def test_stale_wal_salt_after_an_observed_commit_changes_only_the_prefix_key(observed):
    cache, reference, database = observed
    previous = cache.observed_source_key(reference, database)
    wal_path = Path(str(reference.database_path) + "-wal")
    committed = wal_path.read_bytes()[:-24]
    stale = bytearray(committed[32:])
    stale[8] ^= 1
    wal = committed + stale
    wal_path.write_bytes(wal)
    database.wal_tail_status = "stale_salt_tail"
    database.source = native._source_receipt(
        reference, database.source["main_sha256"], hashlib.sha256(wal).hexdigest(),
        {"encrypted_pages_authenticated": True, "authenticated_output_page_count": 2,
         "output_page_count": 2, "lock_byte_page_count": 0},
    )
    assert cache.observed_source_key(reference, database) not in {None, previous}
    assert cache.source_key(reference, database) is None


@pytest.mark.parametrize("case", [
    "little", "big", "changed_salt", "wrong_endian", "valid_current_frame", "committed_current_frame",
    "zero_tail", "bad_wal_checksum", "wrong_main_pages", "nonzero_page_size", "wrong_header_checksum",
])
def test_reset_wal_generation_requires_an_empty_current_generation(observed, case):
    cache, reference, database = observed
    order = "big" if case == "big" else "little"
    current_salt = struct.pack(">II", 12, 3401)
    previous_salt = struct.pack(">II", 11, 9741)
    page = bytes(4096)
    current_frames = []
    if case in {"valid_current_frame", "committed_current_frame"}:
        current_frames = [(1, 2 if case == "committed_current_frame" else 0, page)]
    wal = make_wal(current_frames, order, current_salt)
    previous = make_wal([(1, 2, page)], order, previous_salt)
    wal += bytes(256) if case == "zero_tail" else previous[32:]
    if case == "bad_wal_checksum":
        wal = wal[:24] + bytes(8) + wal[32:]
    Path(str(reference.database_path) + "-wal").write_bytes(wal)
    copies = _headers(
        change=6, big_endian=int(order == "big") ^ (case == "wrong_endian"), last=(7449, 923),
        salt=previous_salt if case == "changed_salt" else current_salt,
        page_size=4096 if case == "nonzero_page_size" else 0,
    )
    if case == "wrong_header_checksum":
        copies = (copies[:40] + bytes(8)) * 2
    Path(str(reference.database_path) + "-shm").write_bytes(copies)
    database.wal_tail_status = "zero_preallocation" if case == "zero_tail" else "stale_salt_tail"
    pages = 3 if case == "wrong_main_pages" else 2
    database.source = native._source_receipt(
        reference, database.source["main_sha256"], hashlib.sha256(wal).hexdigest(),
        {"encrypted_pages_authenticated": True, "authenticated_output_page_count": pages,
         "output_page_count": pages, "lock_byte_page_count": 0},
    )
    key = cache.observed_source_key(reference, database)
    if case in {"little", "big"}:
        assert key and key.startswith("observed-prefix-v1:")
        assert cache.observed_source_key(reference, database) == key
    else:
        assert key is None
    assert cache.source_key(reference, database) is None
    assert database.partial


@pytest.mark.parametrize("case", [
    "wrong_owner", "wrong_account_directory", "wrong_path_binding", "bad_source_id", "bad_snapshot_id",
    "missing_page_proof", "wrong_main", "wrong_wal", "unknown_tail", "wrong_tail", "journal",
    "torn_header", "bad_checksum", "nonzero_publication", "truncated_index", "missing_index",
    "changing_header", "main_changed_during_read", "wal_changed_during_read", "linked_wal",
])
def test_uncertain_observed_prefix_is_recompared(observed, monkeypatch, case):
    cache, reference, database = observed
    path = reference.database_path
    shm = Path(str(path) + "-shm")
    wal = Path(str(path) + "-wal")
    if case == "wrong_owner":
        reference = replace(reference, account_id="wxid_other")
    elif case == "wrong_account_directory":
        database.account_directory = "wxid_other"
    elif case == "wrong_path_binding":
        reference = replace(reference, database_path=path.with_name("message_1.db"))
    elif case in {"bad_source_id", "bad_snapshot_id"}:
        database.source[case.removeprefix("bad_")] = "wrong"
    elif case == "missing_page_proof":
        database.source["authenticated_page_count"] = 1
    elif case == "wrong_main":
        path.write_bytes(b"x" * path.stat().st_size)
    elif case == "wrong_wal":
        wal.write_bytes(wal.read_bytes() + bytes(24))
    elif case in {"unknown_tail", "wrong_tail"}:
        database.wal_tail_status = "unknown" if case == "unknown_tail" else "stale_salt_tail"
    elif case == "journal":
        Path(str(path) + "-journal").write_bytes(b"active")
    elif case == "torn_header":
        shm.write_bytes(_headers()[:48] + bytes(48))
    elif case == "bad_checksum":
        shm.write_bytes((_headers()[:40] + bytes(8)) * 2)
    elif case == "nonzero_publication":
        shm.write_bytes(_headers(page_size=4096, frames=1, pages=2))
    elif case == "truncated_index":
        shm.write_bytes(_headers()[:48])
    elif case == "missing_index":
        shm.unlink()
    elif case == "linked_wal":
        original = wal.with_name("original-wal")
        wal.rename(original)
        wal.hardlink_to(original)
    else:
        original = native.read_stable

        def change_during_read(target, maximum):
            data = original(target, maximum)
            if target == wal:
                if case == "changing_header":
                    shm.write_bytes(_headers(change=1))
                else:
                    changed = path if case == "main_changed_during_read" else wal
                    replacement = changed.with_name("replacement")
                    replacement.write_bytes(changed.read_bytes())
                    replacement.replace(changed)
            return data

        monkeypatch.setattr(native, "read_stable", change_during_read)
    assert cache.observed_source_key(reference, database) is None
