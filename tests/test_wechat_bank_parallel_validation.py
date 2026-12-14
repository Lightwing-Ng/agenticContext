"""Recovery bank proofs use bounded processes without changing sealed evidence.

Code version: v1.4.2-codex.0
"""

from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import closing, contextmanager
import hashlib
from multiprocessing import get_context
import sqlite3
from threading import Event

import pytest

from app.core import wechat_macos_recovery_bank as bank
from app.core.owner_only_files import ensure_owner_only, ensure_owner_only_directory
from tests import test_wechat_macos_bank_v4_reader as revisions
from tests import test_wechat_macos_recovery_bank as fixtures
from tests import test_wechat_macos_recovery_bank_upgrades as upgrades
from tests import test_wechat_macos_retained_clock_reader as clocks
from tests import test_wechat_macos_reparse as reparse_fixtures


mac_archive = fixtures.mac_archive
bank_archive = fixtures.bank_archive
app_stubs = upgrades.app_stubs
retained_clock = clocks.retained_clock
retained_v4 = revisions.retained_v4


def _read_only(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


def _enable_parallel(monkeypatch):
    monkeypatch.setattr(bank, "_MIN_PARALLEL_BANK_BYTES", 0)
    monkeypatch.setattr(bank, "resolve_cpu_process_workers", lambda **kwargs: 3)


def _publish_reparsed(fixture):
    old, new = reparse_fixtures._packets(fixture, "reply")
    fixtures._publish(fixture, packets=[old], name="before-reparse")
    fixtures._publish(fixture, packets=[new], name="after-reparse")


def test_payload_digest_retains_canonical_rows_and_order():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(bank._SCHEMA_V4)
        rows = [
            ("z", "room", 1, None, "姓名", "received", "Emoji 🤍\nQuoted \"text\"", 1.25,
             "2026-11-19T09:00:00+08:00", "19 Nov 2026", "UTC+08:00", "{}", "[]", "搜索"),
            ("a", "room", 2, "sender", "Name", "sent", "Final line", -0.25,
             "2026-11-19T09:00:00+08:00", "19 Nov 2026", "UTC+08:00", "{}", "[]", "Final"),
        ]
        connection.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        # SQLite rowid tables permit more than one NULL text primary key.
        connection.executemany("INSERT INTO gaps VALUES(?,?,?,1,'1','gap','proof')", [
            (None, "z", "last"), (None, "a", "first"),
        ])
        connection.executemany("INSERT INTO conversation_proofs VALUES(?,?,?)", [
            ("room", "z", "second"), ("room", "a", "first"),
        ])
        connection.row_factory = sqlite3.Row
        canonical = hashlib.sha256()
        for table in (
            "sources", "conversation_proofs", "event_keys", "occurrences", "gaps",
            "messages", "conversations", "shadow_replacements", "projection_revisions",
        ):
            canonical.update(table.encode())
            for row in connection.execute(f"SELECT * FROM {table} ORDER BY 1,2"):
                canonical.update(bank._json(tuple(row)).encode())
                canonical.update(b"\n")
        assert bank._rows_digest(connection) == canonical.hexdigest()


def _frozen_refresh(fixture, monkeypatch):
    fixtures._publish(fixture)
    monkeypatch.setattr(bank, "_LARGE_REFRESH_BYTES", 1)
    frozen = bank.FrozenMacBankInputs(fixture.history)
    candidate = fixture.history.with_name("frozen-update.sqlite3")
    receipt = bank.stage_mac_recovery_bank(
        fixture.root, [fixture.group], candidate, account_ids=(fixtures.OWNER,),
        conversation_id=fixture.group_session, scope_comparison=True,
        clone_baseline=True, frozen_inputs=frozen,
    )
    return candidate, receipt, frozen


@pytest.mark.parametrize("workers", [1, 3])
def test_frozen_refresh_checks_integrity_before_replacement(bank_archive, monkeypatch, workers):
    candidate, receipt, frozen = _frozen_refresh(bank_archive, monkeypatch)
    original = bank_archive.bank_path.read_bytes()
    assert receipt.pop("integrity_pending") is True
    _enable_parallel(monkeypatch)
    monkeypatch.setattr(bank, "resolve_cpu_process_workers", lambda **kwargs: workers)
    checked = []

    def failed_integrity(connection):
        checked.append(connection.execute("PRAGMA database_list").fetchone()[2])
        raise ValueError("Synthetic integrity failure.")

    monkeypatch.setattr(bank, "_check_integrity", failed_integrity)
    if workers > 1:
        # Share the injected failure with workers. The real spawn case below
        # checks that clean candidates can also pass the process boundary.
        monkeypatch.setattr(bank, "ProcessPoolExecutor", lambda **kwargs: ThreadPoolExecutor(workers))
    with pytest.raises(ValueError, match="Synthetic integrity failure"):
        bank.publish_mac_recovery_bank(
            bank_archive.root, candidate, receipt, frozen_inputs=frozen if workers > 1 else None,
        )
    assert checked == [str(candidate.resolve())]
    assert bank_archive.bank_path.read_bytes() == original
    assert bank._file_sha(candidate) == receipt["candidate_sha256"]


def test_frozen_refresh_runs_closed_candidate_checks_and_keeps_recall(bank_archive, monkeypatch):
    candidate, receipt, frozen = _frozen_refresh(bank_archive, monkeypatch)
    _enable_parallel(monkeypatch)
    result = bank.publish_mac_recovery_bank(
        bank_archive.root, candidate, receipt, frozen_inputs=frozen, reuse_validation=True,
    )
    assert "integrity_pending" not in result
    assert bank._file_sha(bank_archive.bank_path) == receipt["candidate_sha256"]
    with closing(_read_only(bank_archive.bank_path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM event_keys WHERE server_id='552'").fetchone()[0] == 1


def test_refresh_rejects_a_clone_replaced_with_identical_bytes_before_writing(
    bank_archive, tmp_path, monkeypatch,
):
    fixtures._publish(bank_archive)
    original = bank_archive.bank_path.read_bytes()
    frozen = bank.FrozenMacBankInputs(bank_archive.history)
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    ensure_owner_only_directory(workspace)
    private = workspace / "private"
    private.mkdir(mode=0o700)
    ensure_owner_only_directory(private)
    candidate = private / "working.sqlite3"
    monkeypatch.setattr(bank, "_LARGE_REFRESH_BYTES", 1)
    stable_sha = bank._stable_candidate_sha

    def clone(_history, _target, path, _inputs, _cancel):
        path.write_bytes(original)
        ensure_owner_only(path)
        return True

    def replace_after_proof(path, *args, **kwargs):
        proof = stable_sha(path, *args, **kwargs)
        other = path.with_name("replacement.sqlite3")
        other.write_bytes(original)
        ensure_owner_only(other)
        other.replace(path)
        return proof

    monkeypatch.setattr(bank, "_clone_verified_bank", clone)
    monkeypatch.setattr(bank, "_stable_candidate_sha", replace_after_proof)
    with pytest.raises(ValueError, match="changed before staging"):
        bank.stage_mac_recovery_bank(
            bank_archive.root, [bank_archive.group], candidate, account_ids=(fixtures.OWNER,),
            scope_comparison=True, clone_baseline=True, frozen_inputs=frozen,
        )
    assert candidate.read_bytes() == bank_archive.bank_path.read_bytes() == original


@pytest.mark.parametrize("reparsed", [False, True])
def test_real_spawn_preserves_the_sealed_payload_and_all_proofs(
    bank_archive, monkeypatch, reparsed
):
    fixture = bank_archive
    if reparsed:
        _publish_reparsed(fixture)
    else:
        fixtures._publish(fixture)
    before = fixture.bank_path.read_bytes()
    _enable_parallel(monkeypatch)
    with closing(_read_only(fixture.bank_path)) as connection:
        sequential = bank._validate_bank(connection, fixture.history)
        parallel = bank._validate_bank(connection, fixture.history, allow_parallel=True)
        assert parallel == sequential
        assert bank._rows_digest(connection) == sequential["payload_sha256"]
    assert fixture.bank_path.read_bytes() == before


def test_worker_provenance_failure_is_not_retried_as_transport_failure(
    bank_archive, monkeypatch
):
    fixture = bank_archive
    _publish_reparsed(fixture)
    with sqlite3.connect(fixture.bank_path) as connection:
        connection.execute("UPDATE projection_revisions SET digest=?", ("0" * 64,))
        connection.execute(
            "UPDATE archive_info SET value=? WHERE key='payload_sha256'",
            (bank._rows_digest(connection),),
        )
    _enable_parallel(monkeypatch)

    def unexpected_sequential_digest(connection):
        raise AssertionError("A worker proof failure must propagate without local fallback.")

    monkeypatch.setattr(bank, "_rows_digest", unexpected_sequential_digest)
    with closing(_read_only(fixture.bank_path)) as connection:
        with pytest.raises(ValueError, match="revision chain is inconsistent"):
            bank._validate_bank(connection, fixture.history, allow_parallel=True)


def test_staged_writer_keeps_validation_in_its_own_connection(bank_archive, monkeypatch):
    fixture = bank_archive
    candidate, _receipt = fixtures._stage(fixture)
    _enable_parallel(monkeypatch)

    def unexpected_pool(**kwargs):
        raise AssertionError("A staging connection must not create a process pool.")

    monkeypatch.setattr(bank, "ProcessPoolExecutor", unexpected_pool)
    with closing(sqlite3.connect(candidate)) as connection:
        bank._validate_bank(connection, fixture.history, allow_parallel=True)


def test_publication_uses_real_processes_for_a_closed_candidate(bank_archive, monkeypatch):
    fixture = bank_archive
    candidate, receipt = fixtures._stage(fixture)
    candidate_bytes = candidate.read_bytes()
    original_history = fixture.history.read_bytes()
    _enable_parallel(monkeypatch)

    def unexpected_sequential_digest(*args, **kwargs):
        pytest.fail("A closed candidate must reach the spawned validation jobs.")

    monkeypatch.setattr(bank, "_rows_digest", unexpected_sequential_digest)
    bank.publish_mac_recovery_bank(fixture.root, candidate, receipt)

    assert fixture.bank_path.read_bytes() == candidate_bytes
    assert fixture.history.read_bytes() == original_history
    assert not candidate.exists()


def test_cancelled_parallel_validation_leaves_the_published_bank_intact(bank_archive, monkeypatch):
    fixture = bank_archive
    fixtures._publish(fixture)
    candidate, receipt = fixtures._stage(fixture, name="cancelled")
    old_bank = fixture.bank_path.read_bytes()
    submitted, stopped = [], []
    _enable_parallel(monkeypatch)

    class PendingPool:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def submit(self, _operation, job, *_args):
            submitted.append(job)
            return Future()

        def terminate_workers(self):
            stopped.append(True)

    def check_cancel():
        if submitted:
            raise ValueError("Cancelled while validating the candidate.")

    monkeypatch.setattr(bank, "ProcessPoolExecutor", PendingPool)
    with pytest.raises(ValueError, match="Cancelled while validating"):
        bank.publish_mac_recovery_bank(fixture.root, candidate, receipt, check_cancel=check_cancel)

    assert submitted == ["payload", "clocks"]
    assert stopped == [True]
    assert fixture.bank_path.read_bytes() == old_bank
    assert bank._file_sha(candidate) == receipt["candidate_sha256"]


def test_broken_process_transport_rechecks_all_proofs_locally(bank_archive, monkeypatch):
    fixture = bank_archive
    fixtures._publish(fixture)
    _enable_parallel(monkeypatch)

    class BrokenPool:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def submit(self, *args):
            future = Future()
            future.set_exception(BrokenProcessPool("Synthetic worker transport failure."))
            return future

    monkeypatch.setattr(bank, "ProcessPoolExecutor", BrokenPool)
    with closing(_read_only(fixture.bank_path)) as connection:
        expected = bank._validate_bank(connection, fixture.history)
        assert bank._validate_bank(connection, fixture.history, allow_parallel=True) == expected


def test_changed_worker_inputs_are_rejected_before_reading_the_bank(bank_archive):
    fixture = bank_archive
    fixtures._publish(fixture)
    inputs = bank._inputs(fixture.history)
    identity = bank._identity(fixture.bank_path)
    fixture.history.with_name("media_events.sqlite3").touch()
    with pytest.raises(ValueError, match="changed before worker validation"):
        bank._validate_bank_job("payload", str(fixture.bank_path), str(fixture.history), identity, inputs)


def test_concurrent_cold_readers_share_one_validation(bank_archive, monkeypatch):
    fixture = bank_archive
    fixtures._publish(fixture)
    entered, release, follower_waiting = Event(), Event(), Event()
    calls = []
    original = bank._validate_bank

    class ObservedFuture(Future):
        def result(self, *args, **kwargs):
            follower_waiting.set()
            return super().result(*args, **kwargs)

    def validate(*args, **kwargs):
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    def attach():
        with closing(_read_only(fixture.history)) as connection:
            return bank._attach(connection, fixture.history)

    monkeypatch.setattr(bank, "Future", ObservedFuture)
    monkeypatch.setattr(bank, "_validate_bank", validate)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(attach)
        try:
            assert entered.wait(5)
            second = executor.submit(attach)
            assert follower_waiting.wait(5)
        finally:
            release.set()
        assert first.result() == second.result()
    assert calls == [1]
    assert not bank._VALIDATING


def test_readers_use_published_bank_while_candidate_is_checked(bank_archive, monkeypatch):
    fixture = bank_archive
    fixtures._publish(fixture, packets=[fixture.direct])
    candidate, receipt = fixtures._stage(fixture, packets=[fixture.group], name="next-bank")
    entered, release = Event(), Event()
    original = bank._validate_bank

    def read():
        with closing(_read_only(fixture.history)) as connection:
            return bank._attach(connection, fixture.history)["payload_sha256"]

    previous = read()

    def pause_candidate(*args, **kwargs):
        if kwargs.get("candidate_pin"):
            entered.set()
            assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(bank, "_validate_bank", pause_candidate)
    with ThreadPoolExecutor(max_workers=2) as executor:
        publication = executor.submit(
            bank.publish_mac_recovery_bank, fixture.root, candidate, receipt, reuse_validation=True,
        )
        try:
            assert entered.wait(5)
            assert executor.submit(read).result(timeout=2) == previous
        finally:
            release.set()
        publication.result(timeout=5)
        assert read() != previous


def test_published_readback_is_shared_without_blocking_verified_only_views(bank_archive, monkeypatch):
    fixture = bank_archive
    candidate, receipt = fixtures._stage(fixture)
    entered, release, joined = Event(), Event(), Event()
    original_sha = bank._file_sha
    original_validate = bank._validate_bank

    class ReadbackEvent(Event):
        def wait(self, timeout=None):
            joined.set()
            return super().wait(timeout)

    def delayed_sha(path, **options):
        if path == fixture.bank_path:
            entered.set()
            assert release.wait(5)
        return original_sha(path, **options)

    def validate(*args, **kwargs):
        assert kwargs.get("candidate_pin"), "The reader started a duplicate bank validation."
        return original_validate(*args, **kwargs)

    def read(verified_only):
        with closing(_read_only(fixture.history)) as connection:
            return bank._attach(connection, fixture.history, verified_only=verified_only)

    monkeypatch.setattr(bank, "Event", ReadbackEvent)
    monkeypatch.setattr(bank, "_file_sha", delayed_sha)
    monkeypatch.setattr(bank, "_validate_bank", validate)
    with ThreadPoolExecutor(max_workers=3) as executor:
        publication = executor.submit(
            bank.publish_mac_recovery_bank, fixture.root, candidate, receipt, reuse_validation=True,
        )
        try:
            assert entered.wait(5)
            reader = executor.submit(read, False)
            assert joined.wait(2)
            assert executor.submit(read, True).result(timeout=2) is None
        finally:
            release.set()
        publication.result(timeout=5)
        assert reader.result(timeout=5) == read(True)
    assert not bank._PUBLISHING


def test_old_connection_cannot_certify_new_shadow_generation(app_stubs, monkeypatch):
    fixture = app_stubs
    upgrades._publish(fixture)
    original = bank._identity(fixture.fixture.bank_path)
    monkeypatch.setattr(bank, "_SHADOW_VALIDATED", {})
    with _shadow_connection(fixture) as connection:
        different = dict(original, ino=original["ino"] + 1)
        with pytest.raises(ValueError, match="before shadow validation"):
            bank._validate_shadow_sources(connection, fixture.history, attached_identity=different)
    assert not bank._SHADOW_VALIDATED


def test_bank_payload_keeps_the_original_sequential_digest(bank_archive, monkeypatch):
    fixture = bank_archive
    writer_version = bank.VERSION
    fixtures._publish(fixture)
    before = fixture.bank_path.read_bytes()

    def unexpected_pool(**kwargs):
        raise AssertionError("The ordered checksum has no independent worker stages.")

    monkeypatch.setattr(bank, "ProcessPoolExecutor", unexpected_pool)
    with closing(_read_only(fixture.history)) as connection:
        metadata = bank._attach(connection, fixture.history)
    with closing(_read_only(fixture.bank_path)) as connection:
        assert bank._rows_digest(connection) == metadata["payload_sha256"]
    assert bank.VERSION == writer_version == metadata["code_version"]
    assert fixture.bank_path.read_bytes() == before


def test_failed_bank_proof_releases_pending_readers_without_caching(bank_archive, monkeypatch):
    fixture = bank_archive
    fixtures._publish(fixture)
    calls = []

    def invalid(*args, **kwargs):
        calls.append(1)
        raise ValueError("Synthetic invalid bank proof.")

    monkeypatch.setattr(bank, "_validate_bank", invalid)
    monkeypatch.setattr(bank, "_VALIDATED", {})
    for _attempt in range(2):
        with closing(_read_only(fixture.history)) as connection:
            with pytest.raises(ValueError, match="invalid bank proof"):
                bank._attach(connection, fixture.history)
        assert not bank._VALIDATING
        assert not bank._VALIDATED
    assert calls == [1, 1]


@contextmanager
def _shadow_connection(fixture, *, session=None):
    with closing(_read_only(fixture.history)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute(
            "ATTACH DATABASE ? AS macos_recovery_bank",
            (fixture.fixture.bank_path.resolve().as_uri() + "?mode=ro&immutable=1",),
        )
        connection.execute(
            "CREATE TEMP TABLE macos_recovery_bank_scopes(id TEXT PRIMARY KEY) WITHOUT ROWID"
        )
        if session is None:
            connection.execute(
                "INSERT INTO temp.macos_recovery_bank_scopes "
                "SELECT id FROM macos_recovery_bank.conversations"
            )
        else:
            connection.execute("INSERT INTO temp.macos_recovery_bank_scopes VALUES(?)", (session,))
        yield connection


def _enable_shadow_parallel(monkeypatch):
    monkeypatch.setattr(bank, "_MIN_PARALLEL_SHADOW_ROWS", 0)
    monkeypatch.setattr(bank, "resolve_cpu_process_workers", lambda **kwargs: 3)
    monkeypatch.setattr(bank, "_SHADOW_VALIDATED", {})
    monkeypatch.setattr(bank, "_SHADOW_VALIDATING", {})


def test_real_spawn_shadow_ranges_match_complete_sequential_proofs(app_stubs, monkeypatch):
    fixture = app_stubs
    upgrades._publish(fixture)
    bank_bytes, catalog_bytes = fixture.fixture.bank_path.read_bytes(), fixture.catalog.read_bytes()
    with _shadow_connection(fixture) as connection:
        bank._validate_shadow_scope(connection, fixture.history, bank._inputs(fixture.history))
    _enable_shadow_parallel(monkeypatch)
    with _shadow_connection(fixture) as connection:
        bank._validate_shadow_sources(connection, fixture.history)
    assert fixture.fixture.bank_path.read_bytes() == bank_bytes
    assert fixture.catalog.read_bytes() == catalog_bytes
    assert bank._SHADOW_VALIDATED


def test_retained_clock_proofs_survive_parallel_shadow_checks(retained_clock, monkeypatch):
    fixture, _connection, _row, upgrade = retained_clock
    before = fixture.fixture.bank_path.read_bytes(), fixture.catalog.read_bytes()
    _enable_shadow_parallel(monkeypatch)
    with closing(_read_only(fixture.history)) as connection:
        assert bank._attach(connection, fixture.history)["schema_version"] == "3"
    with _shadow_connection(fixture) as connection:
        bank._validate_shadow_sources(connection, fixture.history)
    assert upgrade["clock_observations"]["native_minus_catalog_seconds"] == 1
    assert (fixture.fixture.bank_path.read_bytes(), fixture.catalog.read_bytes()) == before


def test_schema4_proofs_remain_checked_once_for_shared_bank_reads(retained_v4, monkeypatch):
    fixture, _connection, _prior, _following, _source, _reason = retained_v4
    before = fixture.bank_path.read_bytes()
    original = bank.schema4_reader.validate
    calls = []

    def validate(connection):
        calls.append(1)
        return original(connection)

    monkeypatch.setattr(bank.schema4_reader, "validate", validate)
    monkeypatch.setattr(bank, "_VALIDATED", {})
    for _attempt in range(2):
        with closing(_read_only(fixture.history)) as connection:
            assert bank._attach(connection, fixture.history)["schema_version"] == "4"
    assert calls == [1]
    assert fixture.bank_path.read_bytes() == before


def test_shadow_ranges_cover_rowid_gaps_without_promoting_a_subset(app_stubs, monkeypatch):
    fixture = app_stubs
    upgrades._publish(fixture)
    with sqlite3.connect(fixture.fixture.bank_path) as connection:
        connection.execute("UPDATE shadow_replacements SET rowid=rowid*101")
    _enable_shadow_parallel(monkeypatch)
    session = fixture.fixture.group_session
    with _shadow_connection(fixture, session=session) as connection:
        expected = connection.execute(
            "SELECT COUNT(*) FROM macos_recovery_bank.shadow_replacements WHERE conversation_id=?",
            (session,),
        ).fetchone()[0]
        assert expected > 0
        count = bank._parallel_shadow_count(
            connection, fixture.history, fixture.catalog.name, expected,
            bank._identity(fixture.catalog), bank._inputs(fixture.history),
        )
        assert count == expected
        bank._validate_shadow_sources(connection, fixture.history, conversation_id=session)
    assert all(key[-1] == session for key in bank._SHADOW_VALIDATED)


@pytest.mark.parametrize("change", ["missing", "altered"])
def test_real_shadow_worker_rejects_missing_or_changed_original_rows(app_stubs, change):
    fixture = app_stubs
    upgrades._publish(fixture)
    with sqlite3.connect(fixture.fixture.bank_path) as connection:
        first, last, expected = connection.execute(
            "SELECT MIN(rowid),MAX(rowid),COUNT(*) FROM shadow_replacements"
        ).fetchone()
        scopes = tuple(row[0] for row in connection.execute("SELECT id FROM conversations"))
    with sqlite3.connect(fixture.catalog) as connection:
        if change == "missing":
            connection.execute("DELETE FROM messages WHERE id=(SELECT id FROM messages LIMIT 1)")
        else:
            connection.execute("UPDATE messages SET text='Changed original catalog row'")
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as executor:
        future = executor.submit(
            bank._validate_shadow_job, str(fixture.history), fixture.catalog.name, scopes,
            (first, last), bank._identity(fixture.fixture.bank_path), bank._identity(fixture.catalog),
            bank._inputs(fixture.history),
        )
        if change == "missing":
            assert future.result() != expected
        else:
            with pytest.raises(ValueError, match="differs from its exact shadow receipt"):
                future.result()


def test_shadow_parent_rejects_incomplete_worker_membership(app_stubs, monkeypatch):
    fixture = app_stubs
    upgrades._publish(fixture)
    monkeypatch.setattr(bank, "_parallel_shadow_count", lambda *args: 0)
    monkeypatch.setattr(bank, "_SHADOW_VALIDATED", {})
    with _shadow_connection(fixture) as connection:
        with pytest.raises(ValueError, match="membership changed during validation"):
            bank._validate_shadow_sources(connection, fixture.history)
    assert not bank._SHADOW_VALIDATED
    assert not bank._SHADOW_VALIDATING


def test_shadow_worker_rejects_catalog_identity_change(app_stubs):
    fixture = app_stubs
    upgrades._publish(fixture)
    inputs = bank._inputs(fixture.history)
    bank_identity = bank._identity(fixture.fixture.bank_path)
    catalog_identity = bank._identity(fixture.catalog)
    fixture.catalog.touch()
    with pytest.raises(ValueError, match="input changed during worker validation"):
        bank._validate_shadow_job(
            str(fixture.history), fixture.catalog.name, (), (1, 10),
            bank_identity, catalog_identity, inputs,
        )


@pytest.mark.parametrize("failure", [BrokenProcessPool, ValueError])
def test_shadow_process_transport_fallback_preserves_proof_failures(app_stubs, monkeypatch, failure):
    fixture = app_stubs
    upgrades._publish(fixture)
    _enable_shadow_parallel(monkeypatch)

    class FailedPool:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def submit(self, *args):
            future = Future()
            future.set_exception(failure("Synthetic worker failure."))
            return future

    monkeypatch.setattr(bank, "ProcessPoolExecutor", FailedPool)
    with _shadow_connection(fixture) as connection:
        if failure is BrokenProcessPool:
            bank._validate_shadow_sources(connection, fixture.history)
            assert bank._SHADOW_VALIDATED
        else:
            with pytest.raises(ValueError, match="Synthetic worker failure"):
                bank._validate_shadow_sources(connection, fixture.history)
            assert not bank._SHADOW_VALIDATED
        assert not bank._SHADOW_VALIDATING

def test_scoped_shadow_reader_reuses_pending_global_validation(app_stubs, monkeypatch):
    fixture = app_stubs
    upgrades._publish(fixture)
    entered, release, follower_waiting = Event(), Event(), Event()
    calls = []
    original = bank._validate_shadow_scope

    class ObservedFuture(Future):
        def result(self, *args, **kwargs):
            follower_waiting.set()
            return super().result(*args, **kwargs)

    def validate(*args, **kwargs):
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    def validate_scope(session=None):
        with _shadow_connection(fixture, session=session) as connection:
            bank._validate_shadow_sources(connection, fixture.history, conversation_id=session)

    monkeypatch.setattr(bank, "Future", ObservedFuture)
    monkeypatch.setattr(bank, "_validate_shadow_scope", validate)
    monkeypatch.setattr(bank, "_SHADOW_VALIDATED", {})
    monkeypatch.setattr(bank, "_SHADOW_VALIDATING", {})
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(validate_scope)
        try:
            assert entered.wait(5)
            second = executor.submit(validate_scope, fixture.fixture.direct_session)
            assert follower_waiting.wait(5)
        finally:
            release.set()
        first.result()
        second.result()
    assert calls == [1]
    assert not bank._SHADOW_VALIDATING
