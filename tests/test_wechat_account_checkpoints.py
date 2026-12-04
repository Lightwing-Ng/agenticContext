"""An account repeat skips only completed, input-identical native chat comparisons.

Code version: v1.2.1-codex.0
"""

from contextlib import closing
import hashlib
from pathlib import Path
import struct
import sys
import sqlite3
from types import SimpleNamespace

import pytest

from app.core import wechat_account_checkpoints as checkpoints
from app.core import wechat_global_refresh as preparation
from app.core import wechat_mac_refresh as service
from app.core import wechat_mac_refresh_projection as projection
from app.core import wechat_macos_recovery_bank as bank
from app.core.wechat_mac_refresh_source import RefreshNotice
from tests import test_wechat_global_refresh as fixtures


mac_archive = fixtures.mac_archive
refresh_archive = fixtures.refresh_archive
OWNER = fixtures.OWNER


def _launch(root, registry):
    refresh = service.WechatMacRefreshService(root, key_registry=registry, platform="darwin", durable_status=True)
    try:
        token = refresh.start_account(OWNER)["task_id"]
        return fixtures.refresh_fixtures._wait(refresh, token)
    finally:
        refresh.shutdown()


@pytest.mark.parametrize("change", ("none", "main", "wal", "new_source", "replacement", "policy", "archive", "tamper"))
def test_normal_account_repeat_reopens_receipt_and_checks_every_changed_input(
    refresh_archive, tmp_path, monkeypatch, change,
):
    root, history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = fixtures.Registry(tmp_path)
    reads, comparisons = [], []
    source = {"main_sha256": "a" * 64, "wal_sha256": "b" * 64}
    monkeypatch.setattr(service, "sys", SimpleNamespace(version_info=(3, 14)))

    def read(reference, **_options):
        reads.append(reference.relative_path)
        db = fixtures.refresh_fixtures._database(scope, records)
        db.source.update(source, database_relative_path=reference.relative_path)
        return db

    original = preparation.iter_prepare_packets

    def compare(*args, **kwargs):
        comparisons.append(args[1].session_id)
        yield from original(*args, **kwargs)

    monkeypatch.setattr(preparation, "read_database", read)
    monkeypatch.setattr(preparation, "iter_prepare_packets", compare)
    first = _launch(root, registry)
    assert (first["state"], first["added"], first["checked"]) == ("succeeded", 2, 4)
    assert comparisons == [session]
    prior = bank.mac_recovery_bank_path(root)
    identity = bank._identity(prior)
    if change in {"main", "wal"}:
        source[change + "_sha256"] = "e" * 64
        # A new server event occupies an old local ID. A high-water mark misses it.
        records[-1] = {**records[-1], "server_id": 995, "message_content": "New proven event"}
    elif change == "new_source":
        directory = tmp_path / "sources"
        directory.mkdir()
        another = fixtures.Registry(directory, count=2)
        registry.values.append(another.values[1])
    elif change == "replacement":
        path = registry.values[0].database_path
        replacement = tmp_path / "replacement.db"
        replacement.write_bytes(path.read_bytes())
        replacement.replace(path)
    elif change == "policy":
        monkeypatch.setattr(checkpoints.cache, "_code_fingerprint", lambda: "changed-parser")
    elif change == "archive":
        with closing(sqlite3.connect(history)) as connection, connection:
            connection.execute("PRAGMA user_version=628")
    elif change == "tamper":
        cache, = history.parent.glob("account_refresh_checkpoints/account-comparison-*.snapshot")
        cache.write_bytes(cache.read_bytes() + b" ")
    comparisons.clear()
    second = _launch(root, registry)
    if change == "archive":
        # The base history no longer matches the bank authority. Fail closed,
        # including on a restart with a perfectly valid old checkpoint signature.
        assert second["state"] == "failed"
        assert not second.get("reused_rows")
        assert comparisons == [session]
        return
    assert second["state"] == "succeeded", second
    reused = change in {"none", "new_source"}
    assert (second["reused_scopes"], second["reused_scope_sources"], second["reused_rows"]) == (
        (1, 1, 4) if reused else (0, 0, 0)
    )
    assert second["checked"] == (0 if change == "none" else 4)
    assert comparisons == ([] if change == "none" else [session])
    expected_reason = {
        "main": "new_or_changed_source", "wal": "new_or_changed_source",
        "new_source": "new_or_changed_source", "replacement": "new_or_changed_source",
        "policy": "archive_or_projection_policy_changed", "tamper": "no_valid_previous_receipt",
    }.get(change)
    assert second["scope_recheck_reasons"] == ({expected_reason: 1} if expected_reason else {})
    assert second["added"] == int(change in {"main", "wal"})
    assert len(reads) == (3 if change == "new_source" else 2)
    if change == "none":
        assert bank._identity(prior) == identity


def test_one_failed_chat_does_not_force_other_chats_to_replay(refresh_archive, tmp_path, monkeypatch):
    root, history, session, records = refresh_archive
    first = projection.resolve_scope(root, session)
    second = fixtures._add_scope(history, session)
    registry = fixtures.Registry(tmp_path)
    monkeypatch.setattr(service, "sys", SimpleNamespace(version_info=(3, 14)))

    def read(*args, **kwargs):
        db = fixtures._with_second_database(first, records, second)
        table = projection._table(second.peer_id)
        db.connection.execute(f'UPDATE "{table}" SET real_sender_id=999 WHERE local_id=4')
        return db

    monkeypatch.setattr(preparation, "read_database", read)
    original = _launch(root, registry)
    assert (original["state"], original["checked"], original["excluded"]) == ("succeeded", 8, 1)
    repeat = _launch(root, registry)
    assert (repeat["state"], repeat["checked"], repeat["excluded"]) == ("succeeded", 4, 1)
    assert (repeat["reused_scopes"], repeat["reused_rows"], repeat["added"]) == (1, 4, 0)
    assert repeat["scope_recheck_reasons"] == {"scope_not_previously_complete": 1}
    assert repeat["excluded_reasons"] == {"row_missing_authenticated_sender": 1}


def test_cancelled_or_changed_archive_never_certifies_a_partial_pass(refresh_archive, tmp_path):
    root, history, session, _records = refresh_archive
    registry = fixtures.Registry(tmp_path)
    inventory = preparation.inventory_global_refresh(root, registry, account_id=OWNER)
    checkpoint = checkpoints.AccountCheckpoints.open(inventory, OWNER)
    scope = projection.resolve_scope(root, session)
    checkpoint.remember("synthetic", scope, 3, [])

    def cancel():
        raise RuntimeError("cancelled")

    with pytest.raises(RuntimeError, match="cancelled"):
        checkpoint.commit(None, cancel)
    assert not checkpoint.path.exists()
    checkpoint.commit(None, lambda: None)
    original = checkpoint.path.read_bytes()
    checkpoint = checkpoints.AccountCheckpoints.open(inventory, OWNER)
    assert checkpoint.lookup("synthetic", scope, 3)
    with closing(sqlite3.connect(history)) as connection, connection:
        connection.execute("PRAGMA user_version=628")
    with pytest.raises(RefreshNotice):
        checkpoint.require_current()
    checkpoint.commit(None, lambda: None)
    assert checkpoint.path.read_bytes() == original
    assert checkpoints.AccountCheckpoints.open(inventory, OWNER).lookup("synthetic", scope, 3) is None


@pytest.mark.parametrize("problem", ("partial_wal", "conflicting_event"))
def test_incomplete_wal_and_unresolved_conflicts_remain_retryable(refresh_archive, tmp_path, monkeypatch, problem):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = fixtures.Registry(tmp_path)
    monkeypatch.setattr(service, "sys", SimpleNamespace(version_info=(3, 14)))
    if problem == "conflicting_event":
        records.append({**records[-1], "local_id": 5, "message_content": "Conflicting observation"})

    def read(*args, **kwargs):
        db = fixtures.refresh_fixtures._database(scope, records)
        db.partial = problem == "partial_wal"
        return db

    monkeypatch.setattr(preparation, "read_database", read)
    first = _launch(root, registry)
    repeat = _launch(root, registry)
    assert first["state"] == repeat["state"] == "succeeded"
    assert repeat["added"] == 0 and repeat["reused_rows"] == 0
    assert repeat["checked"] == first["checked"] == len(records)
    if problem == "conflicting_event":
        assert first["conflicts"] and repeat["conflicts"]
        assert first["repair_dependent_scopes"] == repeat["repair_dependent_scopes"] == 1
    else:
        assert repeat["scope_recheck_reasons"] == {"source_not_fully_verified": 1}


def test_missing_content_proof_never_reuses_a_chat(refresh_archive, tmp_path):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = fixtures.Registry(tmp_path)
    inventory = preparation.inventory_global_refresh(root, registry, account_id=OWNER)
    checkpoint = checkpoints.AccountCheckpoints.open(inventory, OWNER)
    db = fixtures.refresh_fixtures._database(scope, records)
    try:
        for field in ("main_sha256", "wal_sha256"):
            original = db.source[field]
            for invalid in ("", None, "0" * 63, "G" * 64):
                db.source[field] = invalid
                assert checkpoint.source_key(registry.values[0], db) is None
            db.source[field] = original
    finally:
        db.close()

@pytest.mark.parametrize("case", (
    "stale_salt", "zero_preallocation", "torn_header", "newer_commit", "salt",
    "frame_checksum", "unverified_page", "truncated_frame", "changing_index", "other_wal",
    "lock_byte_in_small_image", "incomplete_coverage_claim",
))
def test_partial_source_reuse_requires_sqlite_to_confirm_the_authenticated_last_commit(tmp_path, monkeypatch, case):
    from tests.test_wechat_mac_refresh_cipher import checksum_reference

    # SQLite itself creates the real WAL and its native-endian index.
    path = tmp_path.resolve() / "producer.db"
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA page_size = 4096")
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("CREATE TABLE records (value INTEGER)")
        with writer:
            writer.execute("INSERT INTO records VALUES (12)")
        source = tmp_path.resolve() / "source.db"
        source.write_bytes(path.read_bytes())
        original_wal = Path(str(path) + "-wal").read_bytes()
        header = bytearray(Path(str(path) + "-shm").read_bytes()[:48])
    tail = bytearray(original_wal[32:32 + 24 + 4096])
    tail[8] ^= 1
    if case == "zero_preallocation":
        tail = bytes(256)
    elif case == "truncated_frame":
        tail = original_wal[32:42]
    wal = original_wal + tail
    wal_path = Path(str(source) + "-wal")
    wal_path.write_bytes(wal)
    if case == "newer_commit":
        struct.pack_into("=I", header, 16, struct.unpack_from("=I", header, 16)[0] + 1)
    elif case == "salt":
        header[32] ^= 1
    elif case == "frame_checksum":
        header[24] ^= 1
    struct.pack_into("=II", header, 40, *checksum_reference(header[:40], sys.byteorder))
    headers = header * 2
    if case == "torn_header":
        headers[48] ^= 1
    shm_path = Path(str(source) + "-shm")
    shm_path.write_bytes(headers + bytes(32768 - len(headers)))
    read = checkpoints.native.read_stable
    headers_read = 0

    def read_index(path, maximum):
        nonlocal headers_read
        data = read(path, maximum)
        if path == shm_path:
            headers_read += 1
            if case == "changing_index" and headers_read == 2:
                return bytes(96) + data[96:]
        return data

    monkeypatch.setattr(checkpoints.native, "read_stable", read_index)
    reference = SimpleNamespace(account_directory=OWNER, database_path=source, relative_path="source.db")
    page_count = struct.unpack_from("=I", header, 20)[0]
    db = SimpleNamespace(
        partial=True, account_directory=OWNER,
        wal_tail_status="zero_preallocation" if case == "zero_preallocation" else "stale_salt_tail",
        source={
            "integrity_check": "ok", "main_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "wal_sha256": hashlib.sha256(bytes(8) if case == "other_wal" else wal).hexdigest(),
            "page_count": page_count, "authenticated_page_count": page_count,
            "authenticated_pages": case != "unverified_page", "database_relative_path": "source.db",
        },
    )
    if case == "lock_byte_in_small_image":
        db.source.update(
            authenticated_pages=False, authenticated_content_pages=True,
            lock_byte_page_count=1, authenticated_page_count=page_count - 1,
        )
    elif case == "incomplete_coverage_claim":
        db.source["authenticated_content_pages"] = True
    checkpoint = checkpoints.AccountCheckpoints.__new__(checkpoints.AccountCheckpoints)
    checkpoint.owner = OWNER
    key = checkpoint.source_key(reference, db)
    if case in {"stale_salt", "zero_preallocation"}:
        assert key and checkpoint.source_key(reference, db) == key
        assert db.partial
    else:
        assert key is None


def test_signed_repeat_accepts_a_proven_lock_byte_page_and_rechecks_a_changed_index(
    refresh_archive, tmp_path, monkeypatch,
):
    from tests.test_wechat_mac_refresh_cipher import checksum_reference, make_wal

    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = fixtures.Registry(tmp_path)
    monkeypatch.setattr(service, "sys", SimpleNamespace(version_info=(3, 14)))
    path = registry.values[0].database_path
    page_size = checkpoints.cipher.PAGE_SIZE
    pages = checkpoints.cipher.LOCK_BYTE_PAGE_NUMBER + 1
    # Model a preauthenticated large image with a one-frame commit and preallocated tail.
    wal = make_wal([(2, pages, bytes(page_size))]) + bytes(24)
    Path(str(path) + "-wal").write_bytes(wal)
    header = struct.pack("=IIIBBHII", 3007000, 0, 1, 1, 0, page_size, 1, pages)
    header += struct.pack("=II", *struct.unpack_from(">II", wal, 48)) + wal[16:24]
    header += struct.pack("=II", *checksum_reference(header, sys.byteorder))
    shm = Path(str(path) + "-shm")
    shm.write_bytes(header * 2)

    def read(reference, **_options):
        db = fixtures.refresh_fixtures._database(scope, records)
        db.partial = True
        db.wal_tail_status = "zero_preallocation"
        db.source.update(
            database_relative_path=reference.relative_path,
            main_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            wal_sha256=hashlib.sha256(wal).hexdigest(),
            authenticated_pages=False, authenticated_content_pages=True, lock_byte_page_count=1,
            page_count=pages, authenticated_page_count=pages - 1,
        )
        return db

    monkeypatch.setattr(preparation, "read_database", read)
    monkeypatch.setattr(service, "sys", SimpleNamespace(version_info=(3, 14)))
    first = _launch(root, registry)
    assert (first["state"], first["checked"], first["added"]) == ("succeeded", len(records), 2)
    repeat = _launch(root, registry)
    assert (repeat["state"], repeat["checked"], repeat["reused_rows"], repeat["added"]) == (
        "succeeded", 0, len(records), 0,
    )
    assert repeat["partial"]
    shm.write_bytes(header + bytes(len(header)))
    changed = _launch(root, registry)
    assert (changed["state"], changed["checked"], changed["reused_rows"]) == (
        "succeeded", len(records), 0,
    )
    assert changed["scope_recheck_reasons"] == {"source_not_fully_verified": 1}
