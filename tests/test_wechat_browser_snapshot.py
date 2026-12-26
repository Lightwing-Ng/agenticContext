"""Authenticated raw overviews survive reloads without reusing changed evidence.

Code version: v1.2.7-codex.0
"""

from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import stat
from threading import Event
from types import SimpleNamespace

import pytest

from app.core import owner_only_files
from app.core import wechat_browser_snapshot as snapshots
from app.core import wechat_archive_relocation as relocation
from app.core import wechat_macos_recovery_bank as bank
from app.core import wechat_resource_details as details
from app.core.wechat_archive import WechatTimelineProjectionError, _file_identity
from app.core.wechat_secondary_completions import FILENAME
from tests import test_wechat_conversation_events as fixtures


event_store = fixtures.event_store


@pytest.fixture
def snapshot_store(event_store, monkeypatch):
    fixture = event_store
    fixture.snapshot_calls = []
    timeline = fixture.repository._timeline_tables

    def tracked_timeline(*args, **kwargs):
        assert kwargs.get("strict") is True
        fixture.snapshot_calls.append(True)
        return timeline(*args, **kwargs)

    monkeypatch.setattr(fixture.repository, "_timeline_tables", tracked_timeline)
    monkeypatch.setattr(snapshots, "_SNAPSHOTS", OrderedDict())
    monkeypatch.setattr(snapshots, "_PENDING", {})
    monkeypatch.setattr(snapshots, "_code_fingerprint", lambda: "reader-code-v1")
    return fixture


def _load(fixture):
    path = fixture.repository.path
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
        result = snapshots.load_conversation_snapshot(
            fixture.repository, connection, _file_identity(path)
        )
        rows = (
            connection.execute("SELECT * FROM " + result[0]).fetchall()
            if result is not None else []
        )
    return result, rows


def _directory(fixture):
    return fixture.repository.path.parent / "browser_cache"


def _expose_fixture(path, *, directory=False):
    if os.name == "nt":
        security = owner_only_files._windows_security()
        owner = security.current_user_sid()
        inherit = "OICI" if directory else ""
        security.set_protected_dacl(str(path), f"D:P(A;{inherit};FA;;;{owner})(A;;FR;;;WD)")
    else:
        path.chmod(0o755 if directory else 0o644)


def test_process_reload_reads_signed_snapshot_without_rebuilding(snapshot_store):
    fixture = snapshot_store
    first, rows = _load(fixture)
    assert first == ("browser_snapshot_conversations", "absent", None)
    assert len(rows) == 1 and rows[0][6] == 6
    snapshots._SNAPSHOTS.clear()
    assert _load(fixture) == (first, rows)
    assert len(fixture.snapshot_calls) == 1
    directory = _directory(fixture)
    assert owner_only_files.owner_only_directory_problem(directory) == ""
    for name in ("signing.key", "conversations.snapshot"):
        path = directory / name
        assert owner_only_files.owner_only_problem(path) == ""
        if os.name != "nt":
            assert path.stat().st_mode & 0o777 == 0o600


def test_windows_cache_pin_compares_the_same_native_change_clock(monkeypatch):
    fields = dict(
        st_dev=1, st_ino=2, st_mode=stat.S_IFREG | 0o666, st_nlink=1,
        st_size=32, st_mtime_ns=20, st_birthtime_ns=10,
    )
    named = SimpleNamespace(st_ctime_ns=30, **fields)
    opened = SimpleNamespace(st_ctime_ns=10, **fields)
    path = SimpleNamespace(lstat=lambda: named)
    native_clock = {None: 30, 7: 30}
    monkeypatch.setattr(snapshots, "os", SimpleNamespace(name="nt", fstat=lambda _fd: opened))
    monkeypatch.setattr(snapshots, "owner_only_problem", lambda _path: "")
    monkeypatch.setattr(
        snapshots, "file_change_time", lambda _path, *, descriptor=None: native_clock[descriptor]
    )

    pin = snapshots._cache_file_state(path)
    assert snapshots._cache_file_state(path, descriptor=7) == pin
    native_clock[7] += 1
    assert snapshots._cache_file_state(path, descriptor=7) != pin
    monkeypatch.setattr(snapshots, "owner_only_problem", lambda _path: "shared access")
    with pytest.raises(ValueError, match="owner-private"):
        snapshots._cache_file_state(path, descriptor=7)


def test_changed_history_rebuilds_raw_summary(snapshot_store):
    fixture = snapshot_store
    assert _load(fixture)[0] is not None
    with sqlite3.connect(fixture.repository.path) as connection:
        connection.execute("UPDATE conversations SET title='New source title'")
    assert _load(fixture)[1][0][4] == "New source title"
    assert len(fixture.snapshot_calls) == 2


def test_same_size_and_mtime_source_change_still_invalidates(snapshot_store):
    fixture = snapshot_store
    assert _load(fixture)[0] is not None
    before = fixture.registry.stat()
    with closing(sqlite3.connect(fixture.registry)) as connection, connection:
        connection.execute("DELETE FROM sender_bindings")
    assert fixture.registry.stat().st_size == before.st_size
    os.utime(fixture.registry, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert _load(fixture)[0] is not None
    assert len(fixture.snapshot_calls) == 2


def test_event_proofs_do_not_change_persisted_raw_counts(snapshot_store):
    fixture = snapshot_store
    result, rows = _load(fixture)
    directory = fixture.repository.path.with_name("conversation_events")
    directory.mkdir()
    proof = directory / "synthetic.json"
    proof.write_text('{"count_delta":3}', encoding="utf-8")
    snapshots._SNAPSHOTS.clear()
    assert _load(fixture) == (result, rows)
    proof.unlink()
    assert _load(fixture) == (result, rows)
    assert rows[0][6] == 6
    assert len(fixture.snapshot_calls) == 1


def test_reader_code_change_rebuilds_disk_snapshot(snapshot_store, monkeypatch):
    fixture = snapshot_store
    assert _load(fixture)[0] is not None
    snapshots._SNAPSHOTS.clear()
    monkeypatch.setattr(snapshots, "_code_fingerprint", lambda: "reader-code-v2")
    assert _load(fixture)[0] is not None
    assert len(fixture.snapshot_calls) == 2


def test_tampered_payload_cannot_be_accepted_after_reload(snapshot_store):
    fixture = snapshot_store
    expected = _load(fixture)
    path = _directory(fixture) / "conversations.snapshot"
    original = path.read_bytes()
    path.write_bytes(original[:-1] + b" ")
    snapshots._SNAPSHOTS.clear()
    assert _load(fixture) == expected
    assert len(fixture.snapshot_calls) == 2


def test_missing_key_requires_new_verification(snapshot_store):
    fixture = snapshot_store
    expected = _load(fixture)
    key_path = _directory(fixture) / "signing.key"
    original = key_path.read_bytes()
    key_path.unlink()
    snapshots._SNAPSHOTS.clear()
    assert _load(fixture) == expected
    assert key_path.read_bytes() != original
    assert len(fixture.snapshot_calls) == 2


def test_optional_write_error_keeps_verified_memory_result(snapshot_store, monkeypatch):
    fixture = snapshot_store

    def unavailable(*args, **kwargs):
        raise OSError("Synthetic full cache filesystem")

    monkeypatch.setattr(snapshots, "_write_snapshot", unavailable)
    first = _load(fixture)
    assert first[0] is not None
    assert _load(fixture) == first
    assert len(fixture.snapshot_calls) == 1
    assert not (_directory(fixture) / "conversations.snapshot").exists()


@pytest.mark.parametrize("failure", ("write", "tamper"))
def test_worker_recovers_account_summaries_from_verified_memory(snapshot_store, monkeypatch, failure):
    from app.core.storage.wechat_summary_read import read_account_summary
    from app.core.storage.wechat_summary_worker import WechatSummaryWorker

    fixture = snapshot_store
    with monkeypatch.context() as first_read:
        if failure == "write":
            def failed_write(*args, **kwargs):
                raise OSError("Synthetic write failure")

            first_read.setattr(snapshots, "_write_snapshot", failed_write)
        expected = _load(fixture)
    assert expected[0] is not None
    path = _directory(fixture) / "conversations.snapshot"
    if failure == "tamper":
        path.write_bytes(path.read_bytes() + b"tampered")
    else:
        assert not path.exists()

    worker = WechatSummaryWorker(fixture.store)
    identity = _file_identity(worker.repository.path)
    pin = snapshots._pin(worker.repository, identity)
    monkeypatch.setattr(snapshots, "_build", lambda *_: pytest.fail("Rebuilt a current timeline"))
    assert worker._prepare(identity, pin)
    snapshots._SNAPSHOTS.clear()
    assert _load(fixture) == expected
    result = read_account_summary(fixture.store, account="account:" + fixtures.OWNER, sort="newest", page=1)
    assert result.sessions[0].message_count == expected[1][0][6]


def test_worker_cannot_republish_a_memory_snapshot_after_a_source_change(snapshot_store, monkeypatch):
    from app.core.storage.wechat_summary_worker import WechatSummaryWorker

    fixture = snapshot_store
    assert _load(fixture)[0] is not None
    path = _directory(fixture) / "conversations.snapshot"
    path.unlink()
    worker = WechatSummaryWorker(fixture.store)
    identity = _file_identity(worker.repository.path)
    pin = snapshots._pin(worker.repository, identity)
    write = snapshots._write_snapshot

    def drift(*args, **kwargs):
        with closing(sqlite3.connect(fixture.registry)) as connection, connection:
            connection.execute("CREATE TABLE replacement_registry_fixture (value TEXT)")
        return write(*args, **kwargs)

    monkeypatch.setattr(snapshots, "_write_snapshot", drift)
    assert not worker._prepare(identity, pin)
    assert snapshots._pin(worker.repository, identity) != pin
    assert not path.exists()


def test_native_coverage_metadata_survives_disk_reload(snapshot_store, monkeypatch):
    fixture = snapshot_store
    timeline = fixture.repository._timeline_tables

    def ready(*args, **kwargs):
        conversations, messages, _status = timeline(*args, **kwargs)
        return conversations, messages, "ready"

    monkeypatch.setattr(fixture.repository, "_timeline_tables", ready)
    monkeypatch.setattr(
        fixture.repository, "_resource_index_accounts", lambda _connection: (fixtures.OWNER,)
    )
    first = _load(fixture)
    assert first[0] == ("browser_snapshot_conversations", "ready", (fixtures.OWNER,))
    snapshots._SNAPSHOTS.clear()
    assert _load(fixture) == first
    assert len(fixture.snapshot_calls) == 1


@pytest.mark.parametrize("target", ["directory", "signing.key"])
def test_nonprivate_storage_is_an_optional_miss(snapshot_store, target):
    fixture = snapshot_store
    assert _load(fixture)[0] is not None
    directory = _directory(fixture)
    path = directory if target == "directory" else directory / target
    _expose_fixture(path, directory=target == "directory")
    assert _load(fixture) == (None, [])


def test_nonprivate_snapshot_is_reverified_without_trusting_its_bytes(snapshot_store):
    fixture = snapshot_store
    expected = _load(fixture)
    path = _directory(fixture) / "conversations.snapshot"
    _expose_fixture(path)
    snapshots._SNAPSHOTS.clear()
    assert _load(fixture) == expected
    assert len(fixture.snapshot_calls) == 2
    assert owner_only_files.owner_only_problem(path)
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o644


def test_symlinked_signing_key_is_not_followed(snapshot_store, tmp_path):
    fixture = snapshot_store
    assert _load(fixture)[0] is not None
    key_path = _directory(fixture) / "signing.key"
    target = tmp_path / "unrelated-key"
    target.write_bytes(key_path.read_bytes())
    owner_only_files.ensure_owner_only(target)
    key_path.unlink()
    key_path.symlink_to(target)
    assert _load(fixture) == (None, [])


@pytest.mark.parametrize("failure", ["raise", "status"])
def test_incomplete_timeline_is_not_persisted(snapshot_store, monkeypatch, failure):
    fixture = snapshot_store

    def incomplete(*args, **kwargs):
        if failure == "raise":
            raise WechatTimelineProjectionError("invalid")
        return "main.conversations", "main.messages", "stale"

    monkeypatch.setattr(fixture.repository, "_timeline_tables", incomplete)
    assert _load(fixture) == (None, [])
    assert not (_directory(fixture) / "conversations.snapshot").exists()


def test_source_change_during_build_discards_summary(snapshot_store, monkeypatch):
    fixture = snapshot_store
    timeline = fixture.repository._timeline_tables

    def changed(*args, **kwargs):
        result = timeline(*args, **kwargs)
        with sqlite3.connect(fixture.registry) as connection:
            connection.execute("DELETE FROM sender_bindings")
        return result

    monkeypatch.setattr(fixture.repository, "_timeline_tables", changed)
    assert _load(fixture) == (None, [])
    assert not (_directory(fixture) / "conversations.snapshot").exists()
    assert not snapshots._SNAPSHOTS


def test_source_change_before_atomic_publish_discards_summary(
    snapshot_store, monkeypatch
):
    fixture = snapshot_store
    write_snapshot = snapshots._write_snapshot

    def changed(*args, **kwargs):
        with sqlite3.connect(fixture.registry) as connection:
            connection.execute("DELETE FROM sender_bindings")
        return write_snapshot(*args, **kwargs)

    monkeypatch.setattr(snapshots, "_write_snapshot", changed)
    assert _load(fixture) == (None, [])
    assert not (_directory(fixture) / "conversations.snapshot").exists()


@pytest.mark.parametrize("limit", ["rows", "bytes"])
def test_oversized_summary_is_an_optional_miss(snapshot_store, monkeypatch, limit):
    if limit == "rows":
        monkeypatch.setattr(snapshots, "MAX_ROWS", 0)
    else:
        monkeypatch.setattr(snapshots, "MAX_SNAPSHOT_BYTES", 32)
    assert _load(snapshot_store) == (None, [])
    assert not (_directory(snapshot_store) / "conversations.snapshot").exists()


def test_missing_contact_publication_keeps_original_path(snapshot_store):
    fixture = snapshot_store
    fixture.registry.unlink()
    assert _load(fixture) == (None, [])
    assert not _directory(fixture).exists()


def test_unexpected_timeline_error_propagates_and_pending_can_retry(
    snapshot_store, monkeypatch
):
    fixture = snapshot_store
    timeline = fixture.repository._timeline_tables

    def broken(*args, **kwargs):
        raise RuntimeError("Synthetic unexpected verifier failure")

    monkeypatch.setattr(fixture.repository, "_timeline_tables", broken)
    with pytest.raises(RuntimeError, match="unexpected verifier"):
        _load(fixture)
    assert not snapshots._PENDING
    monkeypatch.setattr(fixture.repository, "_timeline_tables", timeline)
    assert _load(fixture)[0] is not None


def test_concurrent_readers_share_one_verified_snapshot(snapshot_store, monkeypatch):
    fixture = snapshot_store
    timeline = fixture.repository._timeline_tables
    entered, waiting, release = Event(), Event(), Event()

    class ObservedFuture(Future):
        def result(self, timeout=None):
            waiting.set()
            return super().result(timeout)

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return timeline(*args, **kwargs)

    monkeypatch.setattr(snapshots, "Future", ObservedFuture)
    monkeypatch.setattr(fixture.repository, "_timeline_tables", blocked)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(_load, fixture)
        try:
            assert entered.wait(timeout=5)
            second = executor.submit(_load, fixture)
            assert waiting.wait(timeout=5)
        finally:
            release.set()
        assert first.result(timeout=5) == second.result(timeout=5)
    assert len(fixture.snapshot_calls) == 1


def test_code_digest_detects_source_change_with_restored_mtime(tmp_path, monkeypatch):
    path = tmp_path / "wechat_synthetic.py"
    path.write_text("value = 1\n", encoding="utf-8")
    monkeypatch.setattr(snapshots, "_CODE_DIGEST", None)
    monkeypatch.setattr(snapshots, "_code_files", lambda: [path])
    before = path.stat()
    first = snapshots._code_fingerprint()
    path.write_text("value = 2\n", encoding="utf-8")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert snapshots._code_fingerprint() != first


def _load_previous(fixture):
    path = fixture.repository.path
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
        result = snapshots.load_previous_conversation_snapshot(
            fixture.repository, connection, _file_identity(path)
        )
        table = connection.execute(
            "SELECT name FROM sqlite_temp_master WHERE type='table' AND name=?",
            ("browser_snapshot_conversations",),
        ).fetchone()
        rows = connection.execute("SELECT * FROM " + table[0]).fetchall() if table else []
    return result, rows


def _add_completion_input(fixture):
    completion = fixture.repository.path.with_name(FILENAME)
    with closing(sqlite3.connect(completion)) as connection, connection:
        connection.execute("CREATE TABLE completion_fixture (value TEXT)")
    return completion


@pytest.fixture
def previous_snapshot(snapshot_store):
    fixture = snapshot_store
    repository = fixture.repository
    completion = _add_completion_input(fixture)
    directory, key, _identity = snapshots._storage(repository)
    pin = snapshots._pin(repository, _file_identity(repository.path))
    with closing(sqlite3.connect(repository.path)) as connection:
        rows = connection.execute("SELECT * FROM main.conversations").fetchall()
    assert len(rows) == 1
    payload = {
        "pin": pin,
        "rows": [list(row) for row in rows],
        "resource_status": "ready",
        "resource_index_accounts": [rows[0][2]],
    }
    assert snapshots._write_snapshot(directory, key, payload, lambda: True)
    return fixture, completion, rows


def _change_completion_input(completion):
    with closing(sqlite3.connect(completion)) as connection, connection:
        connection.execute("INSERT INTO completion_fixture VALUES ('updated')")


def test_previous_snapshot_reads_only_signed_summary(previous_snapshot, monkeypatch):
    fixture, completion, rows = previous_snapshot
    _change_completion_input(completion)
    monkeypatch.setattr(snapshots, "_code_fingerprint", lambda: "reader-code-v2")

    def unexpected_write(*_args):
        pytest.fail("The previous snapshot loader must only read existing cache files.")

    for name in ("_storage", "_build", "_write_snapshot"):
        monkeypatch.setattr(snapshots, name, unexpected_write)
    directory = _directory(fixture)
    before = {path: snapshots._state(path.lstat()) for path in directory.iterdir()}
    assert _load_previous(fixture) == (
        ("browser_snapshot_conversations", "ready", (rows[0][2],)), rows,
    )
    assert {path: snapshots._state(path.lstat()) for path in directory.iterdir()} == before
    assert fixture.snapshot_calls == []
    assert not snapshots._PENDING and not snapshots._SNAPSHOTS


def test_previous_snapshot_accepts_an_unchanged_archive_after_reader_update(
    previous_snapshot, monkeypatch
):
    fixture, _completion, rows = previous_snapshot
    monkeypatch.setattr(snapshots, "_code_fingerprint", lambda: "updated-reader-code")
    cache_state = snapshots._cache_file_state

    def native_cache_state(path, *, descriptor=None):
        # Windows adds a native metadata token beyond the plain stat tuple.
        return (*cache_state(path, descriptor=descriptor), 1)

    monkeypatch.setattr(snapshots, "_cache_file_state", native_cache_state)

    assert _load_previous(fixture) == (
        ("browser_snapshot_conversations", "ready", (rows[0][2],)), rows,
    )

def test_previous_snapshot_does_not_create_storage(snapshot_store):
    assert _load_previous(snapshot_store) == (None, [])
    assert not _directory(snapshot_store).exists()


def test_previous_snapshot_remains_available_after_resource_detail_publication(snapshot_store):
    from app.core.wechat_resource_details import FILENAME as DETAILS, encode_registry

    verified = _load(snapshot_store)
    path = snapshot_store.repository.path.with_name(DETAILS)
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        if os.name == "nt":
            owner_only_files.ensure_owner_only(path)
        output.write(encode_registry([]))
    assert _load_previous(snapshot_store) == verified


def test_previous_snapshot_allows_first_completion_publication(snapshot_store):
    verified = _load(snapshot_store)
    assert verified[0] is not None
    _add_completion_input(snapshot_store)
    assert _load_previous(snapshot_store) == verified


def _publish_details(path):
    candidate = path.with_suffix(".candidate")
    candidate.write_bytes(details.encode_registry([]))
    owner_only_files.ensure_owner_only(candidate)
    candidate.replace(path)


@pytest.mark.parametrize("prior_detail_pin", ("legacy", "legacy_metadata", "absent", "published"))
def test_previous_snapshot_allows_private_detail_publication(snapshot_store, prior_detail_pin):
    fixture = snapshot_store
    history = fixture.repository.path
    path = history.with_name(details.FILENAME)
    if prior_detail_pin in {"published", "legacy_metadata"}:
        _publish_details(path)
    verified = _load(fixture)
    assert verified[0] is not None
    if prior_detail_pin in {"legacy", "legacy_metadata"}:
        directory = _directory(fixture)
        key, _ = snapshots._read_signing_key(directory / "signing.key")
        previous = snapshots._decode_snapshot(
            (directory / "conversations.snapshot").read_bytes(), key,
        )
        inputs = previous["pin"]["inputs"]
        if prior_detail_pin == "legacy":
            del inputs[str(path.resolve())]
        else:
            inputs[str(path.resolve())].pop("sha256", None)
        assert snapshots._write_snapshot(directory, key, previous, lambda: True)
    _publish_details(path)
    assert _load_previous(fixture) == verified
    assert fixture.snapshot_calls == [True]


@pytest.mark.parametrize("change", ("removed", "public", "oversized", "symlink", "contacts"))
def test_previous_snapshot_rejects_unsafe_detail_transition(snapshot_store, change):
    fixture = snapshot_store
    path = fixture.repository.path.with_name(details.FILENAME)
    _publish_details(path)
    assert _load(fixture)[0] is not None
    if change == "removed":
        path.unlink()
    elif change == "public":
        _expose_fixture(path)
    elif change == "oversized":
        with path.open("r+b") as stream:
            stream.truncate(details.MAX_BYTES + 1)
    elif change == "symlink":
        moved = path.with_suffix(".moved")
        path.rename(moved)
        path.symlink_to(moved)
    else:
        _publish_details(path)
        before = fixture.registry.stat()
        os.utime(fixture.registry, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    assert _load_previous(fixture) == (None, [])


@pytest.mark.parametrize(
    "drift",
    ("unchanged", "missing", "unavailable", "registry", "tampered"),
)
def test_previous_snapshot_requires_only_stable_completion_input_change(previous_snapshot, drift):
    fixture, completion, _rows = previous_snapshot
    if drift == "missing":
        completion.unlink()
    elif drift == "unavailable":
        completion.with_name(completion.name + "-wal").touch()
    elif drift == "registry":
        _change_completion_input(completion)
        before = fixture.registry.stat()
        os.utime(fixture.registry, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    elif drift == "tampered":
        _change_completion_input(completion)
        snapshot = _directory(fixture) / "conversations.snapshot"
        snapshot.write_bytes(snapshot.read_bytes() + b" ")
    assert _load_previous(fixture) == (None, [])


@pytest.mark.parametrize("name", ("signing.key", "conversations.snapshot"))
def test_previous_snapshot_discards_summary_if_cache_path_changes(
    previous_snapshot, monkeypatch, name
):
    fixture, completion, _rows = previous_snapshot
    _change_completion_input(completion)
    install = snapshots._install

    def drift_after_install(connection, payload):
        result = install(connection, payload)
        path = _directory(fixture) / name
        replacement = path.with_suffix(".replacement")
        replacement.write_bytes(path.read_bytes())
        owner_only_files.ensure_owner_only(replacement)
        replacement.replace(path)
        return result

    monkeypatch.setattr(snapshots, "_install", drift_after_install)
    assert _load_previous(fixture) == (None, [])


def test_navigation_relocation_preserves_signed_rows_without_admitting_current_details(
    previous_snapshot, monkeypatch,
):
    fixture, completion, rows = previous_snapshot
    history = fixture.repository.path
    cache = _directory(fixture)
    key, _ = snapshots._read_signing_key(cache / "signing.key")
    snapshot = cache / "conversations.snapshot"
    encoded = snapshot.read_bytes()
    records = {}
    for path in (history, completion, fixture.registry):
        previous = bank._identity(path)
        copy = path.with_suffix(".moved")
        shutil.copy2(path, copy)
        copy.replace(path)
        records[path.name] = {"previous": previous, "current": bank._identity(path)}
    contacts = records.pop(fixture.registry.name)

    def save(path, domain, value):
        payload = snapshots._json(value)
        path.write_bytes(hmac.digest(key, domain + payload, "sha256") + payload)
        owner_only_files.ensure_owner_only(path)

    save(history.with_name(relocation.FILENAME), relocation.DOMAIN,
         {"version": relocation.VERSION, "files": records})
    monkeypatch.setattr(snapshots, "_code_fingerprint", lambda: "reader-code-v2")
    assert _load_previous(fixture) == (None, [])
    proof = cache / relocation.NAVIGATION_FILENAME
    value = {"snapshot_sha256": hashlib.sha256(encoded).hexdigest(), "contacts": contacts}
    save(proof, relocation.NAVIGATION_DOMAIN, value)
    assert _load_previous(fixture) == (
        ("browser_snapshot_conversations", "ready", (rows[0][2],)), rows,
    )
    assert not fixture.snapshot_calls
    changed = snapshots._decode_snapshot(encoded, key)
    changed["rows"][0][4] = "A different signed snapshot"
    assert snapshots._write_snapshot(cache, key, changed, lambda: True)
    assert _load_previous(fixture) == (None, [])
    snapshot.write_bytes(encoded)
    os.utime(fixture.registry, None)
    assert _load_previous(fixture) == (None, [])


def test_ipad_preview_requires_an_additive_successor_and_unchanged_upstream(snapshot_store):
    from app.core.wechat_conversation_events import _identity
    from app.core.wechat_ipad_supplement import FILENAME as IPAD

    repository = snapshot_store.repository
    history_identity = _file_identity(repository.path)
    target = repository.path.with_name(IPAD)
    bank_path = str(repository.path.with_name("macos_recovery.sqlite3"))
    completion_path = str(repository.path.with_name(FILENAME))
    original = snapshots._pin(repository, history_identity)
    def publish(parent):
        next_generation = target.with_suffix(".candidate")
        next_generation.touch(mode=0o600)
        with closing(sqlite3.connect(next_generation)) as db, db:
            db.execute("CREATE TABLE archive_info(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            db.executemany("INSERT INTO archive_info VALUES(?,?)", (
                ("format", "1"), ("preview_parent", json.dumps(parent)), ("baseline_sha256", "a" * 64),
                ("history_partitions_sha256", "b" * 64),
            ))
        os.replace(next_generation, target)
        if os.name == "nt":
            owner_only_files.ensure_owner_only(target)
        return snapshots._pin(repository, history_identity)

    first = publish(None)
    assert snapshots._preview_pin_matches(original, first, completion_path, bank_path)
    prior_identity = first["inputs"][str(target.resolve())]
    second = publish(prior_identity)
    assert snapshots._preview_pin_matches(first, second, completion_path, bank_path)
    assert not snapshots._preview_pin_matches(original, second, completion_path, bank_path)
    wrong_upstream = {**first, "inputs": {**first["inputs"], bank_path: _identity(target)}}
    assert not snapshots._preview_pin_matches(wrong_upstream, second, completion_path, bank_path)

    mac = repository.path.with_name("macos_recovery.sqlite3")
    def publish_mac(version):
        candidate = mac.with_suffix(".pending")
        candidate.touch(mode=0o600)
        with closing(sqlite3.connect(candidate)) as db, db:
            db.execute("CREATE TABLE revision(value INTEGER)")
            db.execute("INSERT INTO revision VALUES(?)", (version,))
        os.replace(candidate, mac)
        if os.name == "nt":
            owner_only_files.ensure_owner_only(mac)

    publish_mac(1)
    before_both = snapshots._pin(repository, history_identity)
    publish_mac(2)
    both = publish(before_both["inputs"][str(target.resolve())])
    assert snapshots._preview_pin_matches(before_both, both, completion_path, bank_path)
    contacts = str(repository.path.with_name("contacts.sqlite3"))
    changed_contacts = {**both, "inputs": {**both["inputs"], contacts: _identity(target)}}
    assert not snapshots._preview_pin_matches(before_both, changed_contacts, completion_path, bank_path)
    assert not snapshots._preview_pin_matches(second, both, completion_path, bank_path)
    if os.name != "nt":
        mac.chmod(0o644)
        assert not snapshots._preview_pin_matches(
            before_both, snapshots._pin(repository, history_identity), completion_path, bank_path,
        )
        target.chmod(0o644)
        assert not snapshots._preview_pin_matches(
            first, snapshots._pin(repository, history_identity), completion_path, bank_path,
        )

def test_long_overview_stops_on_input_change_and_the_next_build_recovers(snapshot_store, monkeypatch):
    repository = snapshot_store.repository
    original = repository._timeline_tables
    path = repository.path.with_name("ipad_supplement.sqlite3")
    seen = []
    monkeypatch.setattr(snapshots, "_BUILD_PIN_CHECK_OPCODES", 10)
    monkeypatch.setattr(snapshots, "_BUILD_PIN_CHECK_SECONDS", 0.0)

    def busy_timeline(connection, *_args, **_kwargs):
        def touch_input(value):
            seen.append(value)
            if value == 6:
                path.touch()
            return value

        connection.create_function("observe_overview_row", 1, touch_input)
        connection.execute(
            "WITH RECURSIVE numbers(x) AS (SELECT 0 UNION ALL SELECT x+1 FROM numbers WHERE x<1000) "
            "SELECT SUM(observe_overview_row(x)) FROM numbers"
        ).fetchone()
        pytest.fail("An obsolete overview query reached its last row")

    monkeypatch.setattr(repository, "_timeline_tables", busy_timeline)
    assert _load(snapshot_store) == (None, [])
    assert 6 <= seen[-1] < 30
    assert not snapshots._PENDING
    assert not (repository.path.parent / "browser_cache/conversations.snapshot").exists()
    path.unlink()
    monkeypatch.setattr(repository, "_timeline_tables", original)
    assert _load(snapshot_store)[0] is not None
