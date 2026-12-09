"""A repeat compares unresolved native coordinates and preserves their dispositions.

Code version: v1.2.0-codex.0
"""

from contextlib import closing
from dataclasses import replace
import sqlite3
from types import SimpleNamespace

import pytest

from app.core import wechat_account_checkpoints as checkpoints
from app.core import wechat_global_refresh as preparation
from app.core import wechat_mac_refresh as service
from app.core import wechat_mac_refresh_projection as projection
from app.core import wechat_macos_recovery_bank as bank
from tests import test_wechat_account_checkpoints as fixtures
from tests import test_wechat_global_refresh as global_fixtures
from tests import test_wechat_mac_refresh as native_fixtures


mac_archive = fixtures.mac_archive
refresh_archive = fixtures.refresh_archive


def _row_denominators(monkeypatch):
    planned = []
    update = service.WechatMacRefreshService._update

    def observe(instance, token, **changes):
        if denominator := changes.get("part_rows_total", 0):
            assert changes.get("part_rows_processed", 0) <= denominator
            if not planned or denominator != planned[-1]:
                planned.append(denominator)
        return update(instance, token, **changes)

    monkeypatch.setattr(service.WechatMacRefreshService, "_update", observe)
    return planned


@pytest.mark.parametrize("repeat_mode", ("sparse", "preflight_failed", "binding_deferred", "changed_source"))
def test_repeat_retries_every_candidate_and_exclusion_from_the_same_snapshot(
    refresh_archive, tmp_path, monkeypatch, repeat_mode,
):
    root, _, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = global_fixtures.Registry(tmp_path)
    records.extend([
        {**records[2], "local_id": 5, "message_content": "Conflicting native observation"},
        {**records[3], "local_id": 6, "real_sender_id": 999},
    ])
    records.extend({**records[0], "local_id": number} for number in range(7, 75))
    sha = "a" * 64

    def read(reference, **_options):
        db = native_fixtures._database(scope, records)
        db.source.update(main_sha256=sha, database_relative_path=reference.relative_path)
        return db

    monkeypatch.setattr(service, "sys", SimpleNamespace(version_info=(3, 14)))
    monkeypatch.setattr(preparation, "read_database", read)
    first = fixtures._launch(root, registry)
    assert (first["state"], first["checked"], first["added"], first["conflicts"], first["excluded"]) == (
        "succeeded", len(records), 2, 1, 1,
    )

    original = preparation.iter_prepare_packets
    reads = []

    def compare(*args, **kwargs):
        selected = kwargs.get("_selected_local_ids")
        reads.append(selected)
        if selected and repeat_mode == "preflight_failed":
            raise projection.SparseComparisonUnavailable("Synthetic stale coordinates.")
        for packet in original(*args, **kwargs):
            if selected and repeat_mode == "binding_deferred":
                raise projection.SourceAccountBindingUnavailable("Synthetic missing witness.")
            yield packet

    if repeat_mode == "changed_source":
        sha = "f" * 64
        # A newly observed message occupies a previously matching old ID.
        records[6] = {**records[6], "server_id": 707, "message_content": "New event in an old slot"}

    planned = set()
    update = service.WechatMacRefreshService._update

    def observe(service_instance, token, **changes):
        denominator = changes.get("part_rows_total", 0)
        if denominator:
            assert changes.get("part_rows_processed", 0) <= denominator
            planned.add(denominator)
        return update(service_instance, token, **changes)

    monkeypatch.setattr(service.WechatMacRefreshService, "_update", observe)
    monkeypatch.setattr(preparation, "iter_prepare_packets", compare)
    repeat = fixtures._launch(root, registry)
    assert repeat["state"] == "succeeded", repeat
    assert repeat["conflicts"] == repeat["excluded"] == 1
    assert repeat["excluded_reasons"] == {"row_missing_authenticated_sender": 1}
    assert repeat["partial"]
    if repeat_mode == "sparse":
        assert reads == [(3, 4, 5, 6)]
        assert repeat["checked"] == 4
        assert planned == {4}
        assert repeat["reused_rows"] == len(records) - 4
        assert repeat["reused_scope_sources"] == 0
        assert repeat["added"] == 0
        reads.clear()
        planned.clear()
        again = fixtures._launch(root, registry)
        assert reads == [(5, 6)]
        assert planned == {2}
        assert (again["checked"], again["excluded"], again["conflicts"]) == (2, 1, 1)
    else:
        sparse_attempts = {"binding_deferred": 2, "preflight_failed": 1, "changed_source": 0}[repeat_mode]
        assert repeat["checked"] == len(records) + (8 if repeat_mode == "binding_deferred" else 0)
        assert planned == ({4, len(records)} if sparse_attempts else {len(records)})
        assert reads == [(3, 4, 5, 6)] * sparse_attempts + [None]
        assert repeat["reused_rows"] == 0
        assert repeat["added"] == int(repeat_mode == "changed_source")


@pytest.mark.parametrize("change", ("none", "main", "wal", "invalid_cursor"))
def test_interrupted_account_refresh_replays_pending_prefix_rows_and_continues(
    refresh_archive, tmp_path, monkeypatch, change,
):
    root, _, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = global_fixtures.Registry(tmp_path)
    records[3] = {**records[3], "real_sender_id": 999}
    records.extend([
        {**records[2], "local_id": 5, "server_id": 105, "message_content": "New tail event"},
        {**records[0], "local_id": 7},
    ])
    hashes = {"main_sha256": "a" * 64, "wal_sha256": "b" * 64}

    def read(reference, **_options):
        database = native_fixtures._database(scope, records)
        database.source.update(hashes, database_relative_path=reference.relative_path)
        return database

    monkeypatch.setattr(service, "sys", SimpleNamespace(version_info=(3, 14)))
    monkeypatch.setattr(bank, "MAX_PACKET_MESSAGES", 4)
    monkeypatch.setattr(preparation, "read_database", read)
    original = preparation.iter_prepare_packets

    def compare(*args, **kwargs):
        save_window = kwargs["on_window_complete"]

        def interrupt_after_saving(covered_rows, after_local_id, anchor_ids, candidate_ids):
            save_window(covered_rows, after_local_id, anchor_ids, candidate_ids)
            assert (covered_rows, after_local_id, anchor_ids, candidate_ids) == (4, 4, (1, 2), (3,))
            raise preparation.GlobalRefreshCancelled("Synthetic process interruption.")

        kwargs["on_window_complete"] = interrupt_after_saving
        yield from original(*args, **kwargs)

    with monkeypatch.context() as interrupted_run:
        interrupted_run.setattr(preparation, "iter_prepare_packets", compare)
        interrupted = fixtures._launch(root, registry)
    assert interrupted["state"] == "failed"
    assert (interrupted["checked"], interrupted["candidates"], interrupted["excluded"]) == (4, 0, 1)
    target = bank.mac_recovery_bank_path(root)
    assert not target.exists()

    if change in {"main", "wal"}:
        hashes[change + "_sha256"] = "e" * 64
    elif change == "invalid_cursor":
        lookup = checkpoints.AccountCheckpoints.lookup_progress

        def invalid_cursor(self, *args):
            saved = lookup(self, *args)
            assert saved is not None and saved.after_local_id == 4
            return replace(saved, after_local_id=6)

        monkeypatch.setattr(checkpoints.AccountCheckpoints, "lookup_progress", invalid_cursor)
    resumed = fixtures._launch(root, registry)
    reused = 2 if change == "none" else 0
    assert resumed["state"] == "succeeded", resumed
    assert (resumed["checked"], resumed["reused_rows"]) == (len(records) - reused, reused)
    if change == "none":
        assert resumed["scope_recheck_reasons"] == {}
    elif change == "invalid_cursor":
        assert resumed["scope_recheck_reasons"] == {"scope_not_previously_complete": 1}
    assert (resumed["added"], resumed["candidates"], resumed["excluded"], resumed["conflicts"]) == (2, 2, 1, 0)
    assert resumed["excluded_reasons"] == {"row_missing_authenticated_sender": 1}
    with closing(sqlite3.connect(target)) as published:
        assert published.execute(
            "SELECT local_id, server_id FROM occurrences ORDER BY local_id"
        ).fetchall() == [(3, "103"), (5, "105")]


@pytest.mark.parametrize("invalid", ("cursor", "binding", "count"))
def test_full_fallback_replaces_an_invalid_signed_checkpoint_before_another_interruption(
    refresh_archive, tmp_path, monkeypatch, invalid,
):
    root, _, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    records.extend(({**records[0], "local_id": 21}, {**records[1], "local_id": 78}))
    registry = global_fixtures.Registry(tmp_path)
    inventory = preparation.inventory_global_refresh(root, registry, account_id=fixtures.OWNER)
    reference, = inventory.references

    def reopen():
        return checkpoints.AccountCheckpoints(inventory, fixtures.OWNER)

    def read(_reference, **_options):
        return native_fixtures._database(scope, records)

    store = reopen()
    with closing(read(reference)) as database:
        source = store.source_key(reference, database)
    assert source is not None
    stored_scope = replace(scope, recovery_group=True) if invalid == "binding" else scope
    stored_count = len(records) + int(invalid == "count")
    stored_cursor = 999 if invalid == "cursor" else 78
    store.select_progress_source(reference, source)
    store.checkpoint_progress(
        source, stored_scope, stored_count, covered_rows=6, after_local_id=stored_cursor,
        retry_ids=[3, 4], anchor_ids=[1, 2], witnesses=[], check_cancel=lambda: None,
    )
    assert reopen().lookup_progress(source, stored_scope, stored_count).after_local_id == stored_cursor

    monkeypatch.setattr(service, "sys", SimpleNamespace(version_info=(3, 14)))
    monkeypatch.setattr(bank, "MAX_PACKET_MESSAGES", 4)
    monkeypatch.setattr(preparation, "read_database", read)
    planned = _row_denominators(monkeypatch)
    original = preparation.iter_prepare_packets

    def compare(*args, **kwargs):
        save = kwargs["on_window_complete"]

        def interrupt(covered, cursor, anchors, candidates):
            save(covered, cursor, anchors, candidates)
            assert (covered, cursor, anchors, candidates) == (4, 4, (1, 2), (3, 4))
            raise preparation.GlobalRefreshCancelled("Synthetic process interruption during full fallback.")

        kwargs["on_window_complete"] = interrupt
        yield from original(*args, **kwargs)

    with monkeypatch.context() as interrupted_run:
        interrupted_run.setattr(preparation, "iter_prepare_packets", compare)
        interrupted = fixtures._launch(root, registry)
    assert (interrupted["state"], interrupted["checked"], interrupted["reused_rows"]) == ("failed", 4, 0)
    assert planned == ([2, 6] if invalid == "cursor" else [6])
    replacement = reopen().lookup_progress(source, scope, len(records))
    assert replacement is not None
    assert (replacement.covered_rows, replacement.after_local_id, replacement.retry_ids) == (4, 4, (3, 4))

    planned.clear()
    resumed = fixtures._launch(root, registry)
    assert resumed["state"] == "succeeded", resumed
    assert planned == [4]
    assert (resumed["checked"], resumed["reused_rows"], resumed["added"]) == (4, 2, 2)
    with closing(sqlite3.connect(bank.mac_recovery_bank_path(root))) as published:
        assert published.execute("SELECT local_id FROM occurrences ORDER BY local_id").fetchall() == [(3,), (4,)]


@pytest.mark.parametrize("third_launch", (False, True), ids=("resume", "full-fallback"))
def test_interrupted_byte_windows_retry_sparse_coordinates_and_continue_past_the_cursor(
    refresh_archive, tmp_path, monkeypatch, third_launch,
):
    root, _, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    rows = list(records[:2])
    rows.extend(
        {
            **records[2], "local_id": local_id, "server_id": 100 + local_id,
            "message_content": f"Synthetic event {local_id}: " + "z" * 3000,
            "real_sender_id": 999 if local_id in (9, 40) else 3,
        }
        for local_id in (3, 9, 12, 21, 34, 40, 56)
    )
    rows.append({**records[0], "local_id": 100})
    registry = global_fixtures.Registry(tmp_path)
    inventory = preparation.inventory_global_refresh(root, registry, account_id=fixtures.OWNER)
    reference, = inventory.references

    def read(_reference, **_options):
        return native_fixtures._database(scope, rows)

    def reopen():
        return checkpoints.AccountCheckpoints(inventory, fixtures.OWNER)

    monkeypatch.setattr(service, "sys", SimpleNamespace(version_info=(3, 14)))
    monkeypatch.setattr(bank, "MAX_PACKET_BYTES", 12_000)
    monkeypatch.setattr(checkpoints.AccountCheckpoints, "_PROGRESS_WRITE_SECONDS", 0)
    monkeypatch.setattr(preparation, "read_database", read)
    planned = _row_denominators(monkeypatch)
    original = preparation.iter_prepare_packets
    original_packet = projection.prepare_packet
    windows = []
    truncated_prefixes = []

    def observe_packet(*args, **kwargs):
        result = original_packet(*args, **kwargs)
        window = kwargs.get("_window")
        if window is not None and window.byte_limited and window.prefix_retry_ids:
            truncated_prefixes.append((window.prefix_retry_ids, window.last_local_id))
        return result

    def compare(*args, **kwargs):
        save = kwargs["on_window_complete"]
        stop_at = 8 if kwargs.get("_resume") is not None else 6

        def interrupt(covered, cursor, anchors, candidates):
            save(covered, cursor, anchors, candidates)
            windows.append((covered, cursor, anchors, candidates))
            if covered == stop_at:
                raise preparation.GlobalRefreshCancelled("Synthetic interruption before candidate staging.")

        kwargs["on_window_complete"] = interrupt
        yield from original(*args, **kwargs)

    monkeypatch.setattr(projection, "prepare_packet", observe_packet)
    with monkeypatch.context() as interrupted_run:
        interrupted_run.setattr(preparation, "iter_prepare_packets", compare)
        interrupted = fixtures._launch(root, registry)
    assert interrupted["state"] == "failed"
    assert (interrupted["checked"], interrupted["candidates"], interrupted["excluded"]) == (6, 2, 1)
    assert planned == [10]
    assert windows == [(4, 9, (1, 2), (3,)), (5, 12, (1, 2), (12,)), (6, 21, (1, 2), (21,))]
    target = bank.mac_recovery_bank_path(root)
    assert not target.exists()

    store = reopen()
    with closing(read(reference)) as database:
        source = store.source_key(reference, database)
    saved = store.lookup_progress(source, scope, len(rows))
    assert saved is not None
    assert (saved.covered_rows, saved.after_local_id, saved.retry_ids) == (6, 21, (3, 9, 12, 21))

    planned.clear()
    if third_launch:
        windows.clear()
        with monkeypatch.context() as interrupted_run:
            interrupted_run.setattr(preparation, "iter_prepare_packets", compare)
            interrupted = fixtures._launch(root, registry)
        assert interrupted["state"] == "failed"
        assert (interrupted["checked"], interrupted["candidates"], interrupted["excluded"]) == (6, 3, 2)
        assert planned == [8]
        assert windows == [(8, 40, (1, 2), (34,))]
        assert not target.exists()

        store = reopen()
        saved = store.lookup_progress(source, scope, len(rows))
        assert saved is not None
        assert (saved.covered_rows, saved.after_local_id, saved.retry_ids) == (8, 40, (3, 9, 12, 21, 34, 40))
        # A valid signature can carry a cursor that the native table cannot reproduce.
        store.checkpoint_progress(
            source, scope, len(rows), covered_rows=9, after_local_id=55,
            retry_ids=saved.retry_ids, anchor_ids=saved.anchor_ids,
            witnesses=saved.witnesses, check_cancel=lambda: None,
        )
        assert reopen().lookup_progress(source, scope, len(rows)).after_local_id == 55
        planned.clear()

    resumed = fixtures._launch(root, registry)
    assert resumed["state"] == "succeeded", resumed
    # Local ID 12 crosses the byte boundary while it is still in the replayed prefix.
    assert truncated_prefixes[0] == ((3, 9, 12, 21), 9)
    assert planned == ([7, 10] if third_launch else [8])
    assert (resumed["checked"], resumed["reused_rows"]) == ((10, 0) if third_launch else (8, 2))
    assert (resumed["added"], resumed["candidates"], resumed["excluded"], resumed["conflicts"]) == (5, 5, 2, 0)
    assert resumed["excluded_reasons"] == {"row_missing_authenticated_sender": 2}
    with closing(sqlite3.connect(target)) as published:
        assert published.execute("SELECT local_id FROM occurrences ORDER BY local_id").fetchall() == [
            (3,), (12,), (21,), (34,), (56,),
        ]


def test_binding_fallback_replaces_a_prefix_that_cannot_prove_candidates(
    refresh_archive, tmp_path, monkeypatch,
):
    root, _, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    records[3] = {**records[3], "real_sender_id": 999}
    records.extend((
        {**records[3], "local_id": 9, "server_id": 109},
        {**records[2], "local_id": 12, "server_id": 112},
    ))
    registry = global_fixtures.Registry(tmp_path)
    inventory = preparation.inventory_global_refresh(root, registry, account_id=fixtures.OWNER)
    reference, = inventory.references

    def read(_reference, **_options):
        return native_fixtures._database(scope, records)

    def reopen():
        return checkpoints.AccountCheckpoints(inventory, fixtures.OWNER)

    store = reopen()
    with closing(read(reference)) as database:
        source = store.source_key(reference, database)
    store.select_progress_source(reference, source)
    store.checkpoint_progress(
        source, scope, len(records), covered_rows=4, after_local_id=4,
        retry_ids=[3, 4], anchor_ids=[], witnesses=[], check_cancel=lambda: None,
    )
    assert reopen().lookup_progress(source, scope, len(records)).after_local_id == 4

    monkeypatch.setattr(service, "sys", SimpleNamespace(version_info=(3, 14)))
    monkeypatch.setattr(bank, "MAX_PACKET_MESSAGES", 3)
    monkeypatch.setattr(preparation, "read_database", read)
    planned = _row_denominators(monkeypatch)
    original = preparation.iter_prepare_packets
    attempts = []

    def compare(*args, **kwargs):
        resume = kwargs.get("_resume")
        attempts.append(resume.after_local_id if resume is not None else None)
        if resume is None:
            save = kwargs["on_window_complete"]

            def interrupt(covered, cursor, anchors, candidates):
                save(covered, cursor, anchors, candidates)
                assert (covered, cursor, anchors, candidates) == (3, 3, (1, 2), (3,))
                raise preparation.GlobalRefreshCancelled("Synthetic interruption after binding fallback.")

            kwargs["on_window_complete"] = interrupt
        yield from original(*args, **kwargs)

    with monkeypatch.context() as interrupted_run:
        interrupted_run.setattr(preparation, "iter_prepare_packets", compare)
        interrupted = fixtures._launch(root, registry)
    assert interrupted["state"] == "failed"
    assert attempts == [4, 4, None]
    assert planned == [4, 6]
    assert (interrupted["checked"], interrupted["reused_rows"], interrupted["excluded"]) == (9, 0, 2)
    target = bank.mac_recovery_bank_path(root)
    assert not target.exists()
    saved = reopen().lookup_progress(source, scope, len(records))
    assert saved is not None
    assert (saved.covered_rows, saved.after_local_id, saved.anchor_ids) == (3, 3, (1, 2))

    planned.clear()
    resumed = fixtures._launch(root, registry)
    assert resumed["state"] == "succeeded", resumed
    assert planned == [4]
    assert (resumed["checked"], resumed["reused_rows"], resumed["added"], resumed["excluded"]) == (4, 2, 2, 2)
    with closing(sqlite3.connect(target)) as published:
        assert published.execute("SELECT local_id FROM occurrences ORDER BY local_id").fetchall() == [(3,), (12,)]


@pytest.mark.parametrize("dirty", ("reparsed", "upgraded", "conflicts", "variants"))
def test_only_non_destructive_dispositions_retain_a_sparse_certificate(
    refresh_archive, tmp_path, dirty,
):
    root, _, session, _records = refresh_archive
    registry = global_fixtures.Registry(tmp_path)
    inventory = preparation.inventory_global_refresh(root, registry, account_id=fixtures.OWNER)
    proof = checkpoints.AccountCheckpoints(inventory, fixtures.OWNER)
    scope = projection.resolve_scope(root, session)
    proof.remember("source", scope, 100, [], retry_ids=[42], excluded=True)
    proof.remember("positive", scope, 100, [])
    report = dict.fromkeys(("reparsed", "upgraded", "conflicts", "variants"), 0)
    report.update(scope=session)
    report[dirty] = 1
    proof.staged(report)
    proof.commit(None, lambda: None)
    receipt = checkpoints.AccountCheckpoints(inventory, fixtures.OWNER)
    stored = receipt.lookup("source", scope, 100)
    positive = receipt.lookup("positive", scope, 100)
    if dirty in {"reparsed", "upgraded"}:
        assert stored is None
        assert positive is None
    else:
        assert stored.retry_ids == (42,)
        assert positive.retry_ids == ()


@pytest.mark.parametrize(("retry_ids", "anchors"), [
    ([1, 1], []), ([7, 3], []), ([True], []), ([0], []),
    ([2**63], []), (list(range(1, 98)), []), ([42], [2, 2]), ([42], [1, 2, 3]),
])
def test_invalid_sparse_plan_falls_back_to_the_full_scope(
    refresh_archive, tmp_path, retry_ids, anchors,
):
    root, _, session, _ = refresh_archive
    registry = global_fixtures.Registry(tmp_path)
    inventory = preparation.inventory_global_refresh(root, registry, account_id=fixtures.OWNER)
    proof = checkpoints.AccountCheckpoints(inventory, fixtures.OWNER)
    scope = projection.resolve_scope(root, session)
    proof.previous["source"] = {session: [100, [], retry_ids, anchors]}
    assert proof.lookup("source", scope, 100) is None
    assert not proof.used
    assert not proof.reused_rows


def test_reusing_an_observed_prefix_preserves_unverified_coverage(
    refresh_archive, tmp_path, monkeypatch,
):
    root, _, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = global_fixtures.Registry(tmp_path)
    monkeypatch.setattr(registry, "missing_database_count", lambda _references: 0)
    monkeypatch.setattr(service, "sys", SimpleNamespace(version_info=(3, 14)))

    def read(_reference, **_options):
        db = native_fixtures._database(scope, records)
        db.partial = True
        return db

    monkeypatch.setattr(preparation, "read_database", read)
    monkeypatch.setattr(
        checkpoints.AccountCheckpoints, "observed_source_key",
        lambda _self, _ref, db: "observed-prefix-v1:synthetic" if db.partial else None,
    )
    first = fixtures._launch(root, registry)
    assert (first["state"], first["checked"], first["partial"]) == ("succeeded", 4, True)
    second = fixtures._launch(root, registry)
    assert (second["state"], second["added"], second["checked"], second["reused_rows"]) == (
        "succeeded", 0, 0, 4,
    )
    assert not second["unavailable_parts"] and not second["excluded"] and second["partial"]


def test_receipt_budget_falls_back_without_certifying_unfinished_rows(
    refresh_archive, tmp_path, monkeypatch,
):
    root, _, session, _ = refresh_archive
    registry = global_fixtures.Registry(tmp_path)
    inventory = preparation.inventory_global_refresh(root, registry, account_id=fixtures.OWNER)
    scope = projection.resolve_scope(root, session)
    proof = checkpoints.AccountCheckpoints(inventory, fixtures.OWNER)
    monkeypatch.setattr(proof, "MAX_STORED_RETRY_IDS", 2)
    proof.remember("one", scope, 100, [], retry_ids=[42], anchor_ids=[1], excluded=True)
    proof.remember("two", scope, 100, [], retry_ids=[7], excluded=True)
    proof.commit(None, lambda: None)
    receipt = checkpoints.AccountCheckpoints(inventory, fixtures.OWNER)
    assert receipt.lookup("one", scope, 100).retry_ids == (42,)
    assert receipt.lookup("two", scope, 100) is None


def test_binding_retry_reports_each_excluded_row_only_once(refresh_archive, tmp_path, monkeypatch):
    root, history, session, records = refresh_archive
    first = projection.resolve_scope(root, session)
    second = global_fixtures._add_scope(history, session)

    def read(_ref, **_kwargs):
        database = global_fixtures._with_second_database(first, records, second, bad_second=True)
        invalid = {**records[2], "local_id": 5, "real_sender_id": 999}
        database.connection.execute(
            'INSERT INTO "' + projection._table(second.peer_id) + '" VALUES(?,?,?,?,?,?,?)',
            tuple(invalid.values()),
        )
        return database

    monkeypatch.setattr(preparation, "read_database", read)
    excluded, progress = [], []
    list(preparation.iter_global_refresh_packets(
        root, registry=global_fixtures.Registry(tmp_path),
        on_excluded=excluded.append, on_progress=progress.append,
    ))
    assert progress[-1]["retried_scope_sources"] == 1
    assert progress[-1]["checked"] == 14
    assert progress[-1]["excluded"] == 1
    assert progress[-1]["reason_codes"]["row_missing_authenticated_sender"] == 1
    assert [event["local_id"] for event in excluded if event.get("local_id")] == [5]
