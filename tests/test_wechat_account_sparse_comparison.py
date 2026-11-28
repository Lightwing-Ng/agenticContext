"""A repeat compares unresolved native coordinates and preserves their dispositions.

Code version: v1.0.0-codex.0
"""

from types import SimpleNamespace

import pytest

from app.core import wechat_account_checkpoints as checkpoints
from app.core import wechat_global_refresh as preparation
from app.core import wechat_mac_refresh as service
from app.core import wechat_mac_refresh_projection as projection
from tests import test_wechat_account_checkpoints as fixtures
from tests import test_wechat_global_refresh as global_fixtures
from tests import test_wechat_mac_refresh as native_fixtures


mac_archive = fixtures.mac_archive
refresh_archive = fixtures.refresh_archive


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
