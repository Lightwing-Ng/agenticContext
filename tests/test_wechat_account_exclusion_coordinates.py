"""Private, generation-bound native exclusion coordinates on the normal refresh path.

Code version: v1.0.3-codex.0
"""

from hashlib import sha256
import os
from types import SimpleNamespace

import pytest

from app.core import wechat_account_checkpoints as checkpoints
from app.core import wechat_account_exclusions as exclusions
from app.core import wechat_global_refresh as preparation
from app.core import wechat_mac_refresh as service
from app.core import wechat_mac_refresh_projection as projection
from app.core import wechat_mac_refresh_worker as worker
from app.core.owner_only_files import owner_only_problem
from app.core.wechat_refresh_receipts import WechatRefreshReceipts
from tests import test_wechat_account_checkpoints as repeats
from tests import test_wechat_global_refresh as fixtures


mac_archive = fixtures.mac_archive
refresh_archive = fixtures.refresh_archive
OWNER = fixtures.OWNER
REASON = "row_missing_authenticated_sender"


def _hash(value):
    return sha256(value.encode()).hexdigest()


def test_normal_refresh_retries_are_deduplicated_without_republishing_old_coordinates(
    refresh_archive, tmp_path, monkeypatch,
):
    root, history, session, records = refresh_archive
    registry = fixtures.Registry(tmp_path)
    scope = projection.resolve_scope(root, session)
    records[2].update(real_sender_id=999, message_content="Private synthetic body")
    wal = "c" * 64
    partial = False

    def read(reference, **_options):
        db = fixtures.refresh_fixtures._database(scope, records)
        db.partial = partial
        db.source.update(
            source_id="macos-refresh-" + _hash(OWNER + "\0" + reference.relative_path)[:32],
            snapshot_id="committed-" + _hash(db.source["main_sha256"] + wal), wal_sha256=wal,
            database_relative_path=reference.relative_path,
        )
        return db

    monkeypatch.setattr(preparation, "read_database", read)
    monkeypatch.setattr(service, "sys", SimpleNamespace(version_info=(3, 14)))
    inventory = preparation.inventory_global_refresh(root, registry, account_id=OWNER)
    previous = None
    for run in range(4):
        if run == 2:
            wal = "d" * 64
        if run == 3:
            partial = True
        state = repeats._launch(root, registry)
        assert (state["state"], state["excluded"], state["excluded_reasons"]) == ("succeeded", 1, {REASON: 1})
        token = state["task_id"]
        cp = checkpoints.AccountCheckpoints.open(inventory, OWNER)
        journal = exclusions.AccountExclusionCoordinates(cp, inventory, WechatRefreshReceipts._key(token))
        loaded, _ = journal._read()
        assert loaded["run_id"] == _hash(token)
        assert loaded["generation"] == run + 1
        assert loaded["observed_by_reason"] == {REASON: 1}
        assert "Private synthetic body" not in journal.path.read_text()
        assert "real_sender_id" not in journal.path.read_text()
        assert str(tmp_path) not in journal.path.read_text()
        assert owner_only_problem(journal.path) == ""
        if os.name != "nt":
            assert journal.path.stat().st_mode & 0o777 == 0o600
        assert all(label not in state for label in ("snapshot_id", "table", "server_id", "session_id"))
        assert sum(len(g["rows"]) for g in loaded["groups"].values()) == (1 if run < 2 else 2)
        assert loaded["complete_coordinates"] is (run < 3)
        if partial:
            with pytest.raises(ValueError, match="incomplete coordinates"):
                journal.retry_scope_sources(token, reason=REASON, session_id=session)
        else:
            assert journal.retry_scope_sources(token, reason=REASON, session_id=session) == frozenset({
                (OWNER, registry.values[0].relative_path, session),
            })
        if not partial:
            group, = (group for group in loaded["groups"].values() if group["proof"][4] == wal)
            assert group["rows"]["3"] == [run + 1, REASON, "103", records[2]["create_time"], records[2]["local_type"]]
        if previous:
            with pytest.raises(ValueError, match="receipt"):
                journal.retry_scope_sources(previous, reason=REASON, session_id=session)
        previous = token

    # A cancelled run cannot overwrite its predecessor. An altered prior
    # envelope cannot be used for replay or be silently replaced.
    prior = journal.path.read_bytes()
    def cancel():
        raise RuntimeError("cancelled")
    with pytest.raises(RuntimeError, match="cancelled"):
        journal.commit(None, {"phase": "complete"}, cancel)
    assert journal.path.read_bytes() == prior
    journal.path.write_bytes(prior + b" ")
    with pytest.raises(ValueError, match="Unverified"):
        journal.retry_scope_sources(previous, reason=REASON, session_id=session)
    assert not journal.commit(None, {"phase": "complete"}, lambda: None)
    assert journal.path.read_bytes() == prior + b" "


def test_compatibility_worker_uses_only_public_receipt_digest(
    refresh_archive, tmp_path, monkeypatch,
):
    root, _history, _session, _records = refresh_archive
    registry = fixtures.Registry(tmp_path)
    monkeypatch.setattr(service, "sys", SimpleNamespace(version_info=(3, 13)))
    received = []
    def delegate(_root, _scope, _cancelled, *, account, account_receipt_id, on_progress):
        received.append(account_receipt_id)
        return {"state": "succeeded", "phase": "complete", "message": "Chat history refreshed.",
                "added": 0, "total": 0, "checked": 0, "partial": False}
    monkeypatch.setattr(worker, "run_compatible_worker", delegate)
    state = repeats._launch(root, registry)
    assert state["state"] == "succeeded"
    assert received == [_hash(state["task_id"])]


def test_coordinate_limit_counts_unsupported_identifiers_and_preserves_prior_rows(
    refresh_archive, tmp_path, monkeypatch,
):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = fixtures.Registry(tmp_path)
    inventory = preparation.inventory_global_refresh(root, registry, account_id=OWNER)
    cp = checkpoints.AccountCheckpoints.open(inventory, OWNER)
    journal = exclusions.AccountExclusionCoordinates(cp, inventory, "0" * 64)
    path = registry.values[0].relative_path
    reason = "row_unsupported_server_identifier"
    main, wal = "2" * 64, "3" * 64
    row = {
        "account_id": OWNER, "database_relative_path": path, "reason": reason,
        "source_id": "macos-refresh-" + _hash(OWNER + "\0" + path)[:32],
        "snapshot_id": "committed-" + _hash(main + wal), "main_sha256": main, "wal_sha256": wal,
        "session_id": session, "table": projection._table(scope.peer_id), "local_id": 1,
        "unix_timestamp": records[0]["create_time"], "server_id": None, "native_type": 1,
        "source_complete": True,
    }
    monkeypatch.setattr(exclusions, "MAX_ROWS", 1)
    journal.record(row)
    journal.record(row)
    journal.record({**row, "local_id": 2})
    journal.record({**row, "snapshot_id": "different-native-snapshot"})
    journal.record({**row, "server_id": "untrusted-private-message"})
    coverage = {"phase": "complete", "checked": 5, "excluded": 5, "reason_codes": {reason: 5}}
    assert journal.commit(None, coverage, lambda: None)
    result, _ = journal._read()
    assert result["unlocated"] == 3 and result["complete_coordinates"] is False
    assert result["observed_by_reason"] == {reason: 5}
    group, = result["groups"].values()
    assert group["rows"] == {"1": [1, reason, None, records[0]["create_time"], 1]}
    assert "untrusted-private-message" not in journal.path.read_text()

    from app.core.wechat_mac_refresh_source import RefreshIssue, RefreshNotice

    old = journal.path.read_bytes()
    calls = iter((False, True))
    def interrupt_during_commit():
        if next(calls):
            raise RefreshNotice(RefreshIssue.INTERRUPTED)
    with pytest.raises(RefreshNotice):
        journal.commit(None, coverage, interrupt_during_commit)
    assert journal.path.read_bytes() == old
