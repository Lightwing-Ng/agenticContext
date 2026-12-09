"""Exercise the signed account progress store independently from comparison.

Code version: v1.2.0-codex.0
"""

from dataclasses import replace

import pytest

from app.core import wechat_account_checkpoints as checkpoints
from app.core import wechat_global_refresh as preparation
from app.core import wechat_mac_refresh_projection as projection
from app.core.platform_lock import lock_file
from app.core.wechat_mac_refresh_source import RefreshIssue, RefreshNotice
from tests import test_wechat_global_refresh as fixtures


mac_archive = fixtures.mac_archive
refresh_archive = fixtures.refresh_archive


@pytest.fixture
def progress_store(refresh_archive, tmp_path):
    root, _history, session, _records = refresh_archive
    registry = fixtures.Registry(tmp_path)
    inventory = preparation.inventory_global_refresh(root, registry, account_id=fixtures.OWNER)
    scope = projection.resolve_scope(root, session)

    def reopen():
        return checkpoints.AccountCheckpoints(inventory, fixtures.OWNER)

    return scope, reopen


@pytest.fixture
def configured_progress_store(refresh_archive, tmp_path):
    root, _history, session, _records = refresh_archive
    registry = fixtures.Registry(tmp_path, count=3)
    scope = projection.resolve_scope(root, session)

    def reopen():
        inventory = preparation.inventory_global_refresh(root, registry, account_id=fixtures.OWNER)
        return checkpoints.AccountCheckpoints(inventory, fixtures.OWNER)

    return registry, scope, reopen


def _save(store, scope, *, source="source", **changes):
    window = {
        "covered_rows": 100,
        "after_local_id": 120,
        "retry_ids": [70, 25],
        "anchor_ids": [20],
        "witnesses": [],
        "check_cancel": lambda: None,
    }
    window.update(changes)
    store.checkpoint_progress(source, scope, 200, **window)


def test_progress_persists_verified_windows_separately_from_publication(progress_store, monkeypatch):
    scope, reopen = progress_store
    monkeypatch.setattr(checkpoints, "monotonic", lambda: 10.0)
    store = reopen()
    _save(store, scope)
    baseline = reopen()
    assert baseline.lookup("source", scope, 200) is None
    assert baseline.lookup_progress("source", scope, 200) == checkpoints.SavedScopeProgress(
        100, 120, (25, 70), (20,), [],
    )

    _save(store, scope, covered_rows=200, after_local_id=279, retry_ids=[170, 70, 25])
    assert reopen().lookup_progress("source", scope, 200).covered_rows == 100
    store.flush_progress(lambda: None)
    assert reopen().lookup_progress("source", scope, 200) == checkpoints.SavedScopeProgress(
        200, 279, (25, 70, 170), (20,), [],
    )


@pytest.mark.parametrize("changes", (
    {"retry_ids": [25, 25]},
    {"retry_ids": [121]},
    {"retry_ids": [True]},
    {"anchor_ids": [121]},
    {"anchor_ids": [20, 20]},
    {"after_local_id": 119},
    {"covered_rows": 99},
    {"covered_rows": 3, "retry_ids": [21, 25, 70]},
))
def test_invalid_or_regressed_progress_preserves_the_saved_prefix(progress_store, changes):
    scope, reopen = progress_store
    store = reopen()
    _save(store, scope)
    _save(store, scope, **changes)
    store.flush_progress(lambda: None)
    assert reopen().lookup_progress("source", scope, 200) == checkpoints.SavedScopeProgress(
        100, 120, (25, 70), (20,), [],
    )


def test_progress_rejects_different_source_scope_archive_or_signature(progress_store, monkeypatch):
    scope, reopen = progress_store
    store = reopen()
    _save(store, scope)
    reopened = reopen()
    assert reopened.lookup_progress("different-source", scope, 200) is None
    assert reopened.lookup_progress("source", scope, 201) is None
    assert reopened.lookup_progress("source", replace(scope, peer_id="different-peer"), 200) is None
    assert reopened.lookup_progress("source", replace(scope, account_id="different-account"), 200) is None

    original = checkpoints._inputs
    with monkeypatch.context() as changed:
        changed.setattr(checkpoints, "_inputs", lambda history: ("new-inputs", original(history)[1]))
        assert reopen().lookup_progress("source", scope, 200) is None
        _save(store, scope, covered_rows=120, after_local_id=140)
        store.flush_progress(lambda: None)
    assert reopen().lookup_progress("source", scope, 200).covered_rows == 100

    encoded = store._progress_path.read_bytes()
    store._progress_path.write_bytes(encoded.replace(b'"source"', b'"other"', 1))
    assert reopen().lookup_progress("other", scope, 200) is None


def test_replaced_source_recovers_capacity_without_evicting_other_sources(
    configured_progress_store, monkeypatch,
):
    registry, scope, reopen = configured_progress_store
    monkeypatch.setattr(checkpoints.AccountCheckpoints, "MAX_STORED_RETRY_IDS", 6)
    first, second, _ = registry.values
    store = reopen()
    store.select_progress_source(first, "old-first")
    _save(store, scope, source="old-first")
    store.select_progress_source(second, "unchanged-second")
    _save(store, scope, source="unchanged-second")
    store.flush_progress(lambda: None)

    resumed = reopen()
    resumed.select_progress_source(first, None)
    assert resumed.lookup_progress("old-first", scope, 200) is not None
    resumed.select_progress_source(first, "replacement-first")
    assert resumed.lookup_progress("old-first", scope, 200) is None
    assert reopen().lookup_progress("old-first", scope, 200) is not None
    _save(resumed, scope, source="replacement-first")

    durable = reopen()
    assert durable.lookup_progress("old-first", scope, 200) is None
    assert durable.lookup_progress("replacement-first", scope, 200) is not None
    assert durable.lookup_progress("unchanged-second", scope, 200) is not None


def test_removed_source_frees_capacity_for_the_new_configured_path(configured_progress_store, monkeypatch):
    registry, scope, reopen = configured_progress_store
    removed, retained, added = registry.values
    registry.values = [removed, retained]
    monkeypatch.setattr(checkpoints.AccountCheckpoints, "MAX_STORED_RETRY_IDS", 6)
    before = reopen()
    before.select_progress_source(removed, "removed")
    _save(before, scope, source="removed")
    before.select_progress_source(retained, "retained")
    _save(before, scope, source="retained")
    before.flush_progress(lambda: None)
    assert reopen().lookup_progress("removed", scope, 200) is not None

    registry.values = [retained, added]
    after = reopen()
    after.select_progress_source(added, "added")
    _save(after, scope, source="added")
    after.flush_progress(lambda: None)

    durable = reopen()
    assert durable.lookup_progress("removed", scope, 200) is None
    assert durable.lookup_progress("retained", scope, 200) is not None
    assert durable.lookup_progress("added", scope, 200) is not None


@pytest.mark.parametrize("update_existing", (False, True))
def test_oversized_window_leaves_room_for_a_later_small_write(
    configured_progress_store, monkeypatch, update_existing,
):
    registry, scope, reopen = configured_progress_store
    first, oversized, later = registry.values
    before = reopen()
    before.select_progress_source(first, "first")
    _save(before, scope, source="first")
    monkeypatch.setattr(
        checkpoints.cache, "MAX_SNAPSHOT_BYTES", before._progress_path.stat().st_size + 512,
    )

    writer = reopen()
    source = "first" if update_existing else "oversized"
    if not update_existing:
        writer.select_progress_source(oversized, source)
    large_local_id = 2**62
    _save(
        writer, scope, source=source, covered_rows=101,
        after_local_id=large_local_id + 100, retry_ids=list(range(large_local_id, large_local_id + 100)),
    )
    writer.flush_progress(lambda: None)
    assert reopen().lookup_progress("oversized", scope, 200) is None

    writer.select_progress_source(later, "later")
    _save(writer, scope, source="later")
    writer.flush_progress(lambda: None)
    durable = reopen()
    assert durable.lookup_progress("first", scope, 200).covered_rows == 100
    assert durable.lookup_progress("oversized", scope, 200) is None
    assert durable.lookup_progress("later", scope, 200) is not None


def test_overlapping_writers_merge_sources_without_regressing_a_prefix(configured_progress_store):
    registry, scope, reopen = configured_progress_store
    shared, faster_only, slower_only = registry.values
    initial = reopen()
    initial.select_progress_source(shared, "shared")
    _save(initial, scope, source="shared")

    slower, faster = reopen(), reopen()
    _save(faster, scope, source="shared", covered_rows=150, after_local_id=180)
    faster.select_progress_source(faster_only, "from-faster")
    _save(faster, scope, source="from-faster")
    faster.flush_progress(lambda: None)

    _save(slower, scope, source="shared", covered_rows=130, after_local_id=160)
    slower.select_progress_source(slower_only, "from-slower")
    _save(slower, scope, source="from-slower")
    slower.flush_progress(lambda: None)

    durable = reopen()
    assert durable.lookup_progress("shared", scope, 200).covered_rows == 150
    assert durable.lookup_progress("from-faster", scope, 200) is not None
    assert durable.lookup_progress("from-slower", scope, 200) is not None


def test_slower_writer_cannot_resurrect_a_replaced_snapshot(configured_progress_store, monkeypatch):
    registry, scope, reopen = configured_progress_store
    reference = registry.values[0]
    monkeypatch.setattr(checkpoints, "monotonic", lambda: 10.0)
    slower = reopen()
    slower.select_progress_source(reference, "old")
    _save(slower, scope, source="old")
    _save(slower, scope, source="old", covered_rows=150, after_local_id=180)
    assert reopen().lookup_progress("old", scope, 200).covered_rows == 100

    faster = reopen()
    faster.select_progress_source(reference, "replacement")
    _save(faster, scope, source="replacement")
    assert reopen().lookup_progress("replacement", scope, 200) is not None

    slower.flush_progress(lambda: None)
    durable = reopen()
    assert durable.lookup_progress("old", scope, 200) is None
    assert durable.lookup_progress("replacement", scope, 200).covered_rows == 100


def test_source_can_save_a_new_prefix_after_its_last_progress_is_discarded(configured_progress_store):
    registry, scope, reopen = configured_progress_store
    store = reopen()
    store.select_progress_source(registry.values[0], "source")
    _save(store, scope, covered_rows=150, after_local_id=180)
    assert reopen().lookup_progress("source", scope, 200).covered_rows == 150

    store.discard_progress("source", scope)
    store.flush_progress(lambda: None)
    assert reopen().lookup_progress("source", scope, 200) is None

    _save(store, scope)
    store.flush_progress(lambda: None)
    assert reopen().lookup_progress("source", scope, 200).covered_rows == 100


def test_progress_reopens_the_old_receipt_after_replace_failure(configured_progress_store, monkeypatch):
    registry, scope, reopen = configured_progress_store
    source = registry.values[0]
    monkeypatch.setattr(checkpoints, "monotonic", lambda: 10.0)
    store = reopen()
    store.select_progress_source(source, "source")
    _save(store, scope)
    previous = store._progress_path.read_bytes()
    replace_file = checkpoints.cache.os.replace

    def fail_progress_replace(temporary, destination):
        if destination == store._progress_path:
            raise OSError("Synthetic progress checkpoint write failure")
        return replace_file(temporary, destination)

    with monkeypatch.context() as failure:
        failure.setattr(checkpoints.cache.os, "replace", fail_progress_replace)
        _save(store, scope, covered_rows=120, after_local_id=140)
        store.flush_progress(lambda: None)
    assert store._progress_path.read_bytes() == previous
    assert not list(store.directory.glob(".account-progress-*.tmp"))
    assert reopen().lookup_progress("source", scope, 200).covered_rows == 100

    store.flush_progress(lambda: None)
    assert reopen().lookup_progress("source", scope, 200).covered_rows == 120


def test_contended_progress_lock_defers_the_write(configured_progress_store, monkeypatch):
    registry, scope, reopen = configured_progress_store
    monkeypatch.setattr(checkpoints, "monotonic", lambda: 10.0)
    store = reopen()
    store.select_progress_source(registry.values[0], "source")
    _save(store, scope)
    previous = store._progress_path.read_bytes()

    with store._progress_lock_path.open("r+b") as held_lock:
        lock_file(held_lock, blocking=False)
        _save(store, scope, covered_rows=120, after_local_id=140)
        store.flush_progress(lambda: None)
        assert store._progress_path.read_bytes() == previous

    store.flush_progress(lambda: None)
    assert reopen().lookup_progress("source", scope, 200).covered_rows == 120


@pytest.mark.parametrize("writer", ("progress", "comparison"))
@pytest.mark.parametrize(("error_type", "detail"), (
    (preparation.GlobalRefreshCancelled, "Synthetic cancellation"),
    (preparation.GlobalRefreshInputChanged, "Synthetic input change"),
    (RefreshNotice, RefreshIssue.INTERRUPTED),
))
def test_cancellation_before_receipt_replace_propagates_and_preserves_bytes(
    configured_progress_store, monkeypatch, writer, error_type, detail,
):
    registry, scope, reopen = configured_progress_store
    monkeypatch.setattr(checkpoints, "monotonic", lambda: 10.0)
    store = reopen()
    if writer == "progress":
        store.select_progress_source(registry.values[0], "source")
        _save(store, scope)
        _save(store, scope, covered_rows=120, after_local_id=140)
        path = store._progress_path
    else:
        store.remember("source", scope, 200, [])
        store.commit(None, lambda: None)
        store.remember("source", scope, 201, [])
        path = store.path
    previous = path.read_bytes()
    error = error_type(detail)
    checks = 0

    def check_cancel():
        nonlocal checks
        checks += 1
        if checks == 2:
            raise error

    with pytest.raises(error_type) as raised:
        if writer == "progress":
            store.flush_progress(check_cancel)
        else:
            store.commit(None, check_cancel)
    assert raised.value is error
    assert checks == 2
    assert path.read_bytes() == previous
    assert not list(store.directory.glob(".account-*.tmp"))


def test_invalid_signature_allows_a_fresh_verified_window(configured_progress_store):
    registry, scope, reopen = configured_progress_store
    source = registry.values[0]
    store = reopen()
    store.select_progress_source(source, "source")
    _save(store, scope, covered_rows=150, after_local_id=180)
    encoded = store._progress_path.read_bytes()
    tampered = encoded.replace(b'"source"', b'"suorce"', 1)
    assert tampered != encoded
    store._progress_path.write_bytes(tampered)

    resumed = reopen()
    assert resumed.lookup_progress("source", scope, 200) is None
    resumed.select_progress_source(source, "source")
    _save(resumed, scope)
    assert reopen().lookup_progress("source", scope, 200).covered_rows == 100
