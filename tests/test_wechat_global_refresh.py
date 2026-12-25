"""Global preparation preserves source isolation, sender proof, and idempotency.

Code version: v1.7.4-codex.0
"""

from concurrent.futures import ProcessPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
import hashlib
import json
from multiprocessing import get_context
import sqlite3
from types import SimpleNamespace

import pytest

from app.core import wechat_global_refresh as global_refresh
from app.core import wechat_group_roster_source as roster_source
from app.core import wechat_mac_refresh as refresh_service
from app.core import wechat_mac_refresh_projection as projection
from app.core import wechat_mac_refresh_worker as refresh_worker
from app.core import wechat_macos_recovery_bank as bank
from app.core.wechat_archive import WechatArchiveRepository, WechatTimelineProjectionError
from app.core.wechat_group_rosters import WechatGroupRosterRepository
from app.core.wechat_mac_refresh_source import (
    KeyReference, RefreshError, RefreshIssue, SourceSnapshotChanged,
)
from tests import test_wechat_mac_refresh as refresh_fixtures
from tests.test_wechat_group_rosters import LATE, snapshot


mac_archive = refresh_fixtures.mac_archive
refresh_archive = refresh_fixtures.refresh_archive
group_refresh_archive = refresh_fixtures.group_refresh_archive
OWNER = refresh_fixtures.OWNER


def test_unknown_owner_is_rejected_before_legacy_directory_lookup(refresh_archive, monkeypatch):
    root, *_ = refresh_archive

    def reject_lookup(*args, **kwargs):
        pytest.fail("An unknown account must not be hashed for a native directory lookup.")

    monkeypatch.setattr(hashlib, "md5", reject_lookup)
    assert not global_refresh.archived_account_refresh_available(root, "wxid_unknown")


@pytest.mark.parametrize("partition", ("ios-" + "0" * 32, "html-synthetic-export"))
def test_account_refresh_requires_the_exact_native_partition_coordinate(refresh_archive, partition):
    root, history, session, _records = refresh_archive
    assert global_refresh.archived_account_refresh_available(root, OWNER)

    with closing(sqlite3.connect(history)) as connection, connection:
        original = connection.execute(
            "SELECT partition_id FROM conversations WHERE id=?", (session,),
        ).fetchone()[0]
        connection.execute("UPDATE partitions SET id=? WHERE id=?", (partition, original))
        connection.execute("UPDATE conversations SET partition_id=? WHERE id=?", (partition, session))

    assert not global_refresh.archived_account_refresh_available(root, OWNER)
    assert not global_refresh._archived_scopes(root)[2]


def test_refresh_offers_native_scope_before_export_with_smaller_id(refresh_archive, tmp_path):
    root, history, native, _records = refresh_archive
    earlier = "wechat:" + "0" * 64
    export = "html-duplicate-peer"
    with closing(sqlite3.connect(history)) as db, db:
        db.row_factory = sqlite3.Row
        source = dict(db.execute("SELECT * FROM conversations WHERE id=?", (native,)).fetchone())
        part = dict(db.execute("SELECT * FROM partitions WHERE id=?", (source["partition_id"],)).fetchone())
        part.update(id=export, source_label="HTML export", identity_status="Corroborated export ID")
        db.execute("INSERT INTO partitions VALUES(?,?,?,?,?,?,?,?)", tuple(part.values()))
        source.update(id=earlier, partition_id=export)
        db.execute("INSERT INTO conversations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", tuple(source.values()))
    registry = Registry(tmp_path)
    for owner in (OWNER, None):
        scopes = global_refresh.inventory_global_refresh(root, registry, account_id=owner).scopes
        assert [s.session_id for s in scopes] == [native, earlier]
        assert projection.resolve_scope(root, earlier) == scopes[1]

    with closing(sqlite3.connect(history)) as db, db:
        db.execute("UPDATE partitions SET identity_status='Source account unconfirmed' WHERE id=?", (export,))
    for owner in (OWNER, None):
        scopes = global_refresh.inventory_global_refresh(root, registry, account_id=owner).scopes
        assert [s.session_id for s in scopes] == [native]
    with pytest.raises(projection.RefreshNotice):
        projection.resolve_scope(root, earlier)


class Registry:
    def __init__(self, tmp_path, *, count=1):
        self.calls = []
        self.values = []
        for number in range(count):
            path = tmp_path / f"message_{number}.db"
            path.write_bytes(b"Synthetic encrypted source")
            self.values.append(
                KeyReference(
                    OWNER,
                    OWNER + "_abcd",
                    f"db_storage/message/message_{number}.db",
                    path,
                )
            )

    def references(self, owner, *, load_keys=False):
        self.calls.append((owner, load_keys))
        if owner != OWNER:
            return []
        return [
            replace(value, key=b"k" * 32 if load_keys else None)
            for value in self.values
        ]

    def missing_database_count(self, _references):
        return 2

    def unconfigured_directory_database_count(self, _account_ids, _references):
        return 0


def test_account_refresh_schedules_new_group_with_its_shard_proof(
    refresh_archive, tmp_path, monkeypatch,
):
    from app.core import wechat_mac_group_discovery as discovery

    root, _, session, records = refresh_archive
    registry = Registry(tmp_path)
    known = projection.resolve_scope(root, session)
    peer = "87654@chatroom"
    partition = "ios-" + hashlib.md5(OWNER.encode(), usedforsecurity=False).hexdigest()
    expected_id = "wechat:" + global_refresh._identifier(partition, peer)
    new = projection.ConversationScope(expected_id, OWNER, peer, "group", recovery_group=True)
    candidate = SimpleNamespace(account_id=OWNER, peer_id=peer)
    proof = {"test_source": "authenticated group"}
    seen = []

    def discover(owner, supplied_registry, *, known_peers, check_cancel):
        check_cancel()
        assert owner == OWNER and supplied_registry is registry
        assert known.peer_id in known_peers and peer not in known_peers
        return {peer: candidate}

    def authenticate(found, database, *, context):
        assert found is candidate and projection._table(peer) in context.tables
        context.require_current(database, OWNER)
        return proof

    original = projection.iter_prepare_packets

    def project(path, scope, database, **options):
        if scope == new:
            assert options["new_group_proof"] is proof
            seen.append(scope)
            return
        assert "new_group_proof" not in options
        yield from original(path, scope, database, **options)

    monkeypatch.setattr(discovery, "discover_mac_groups", discover)
    monkeypatch.setattr(discovery, "authenticate_group", authenticate)
    monkeypatch.setattr(global_refresh, "iter_prepare_packets", project)
    monkeypatch.setattr(
        global_refresh, "read_database",
        lambda *_args, **_kwargs: _with_second_database(known, records, new),
    )
    inventory = global_refresh.inventory_global_refresh(root, registry, account_id=OWNER)
    list(global_refresh.iter_global_refresh_packets(root, registry=registry, inventory=inventory))
    assert not seen
    list(global_refresh.iter_global_refresh_packets(
        root, registry=registry, inventory=inventory, discover_groups=True,
    ))
    assert seen == [new]


def _add_scope(history, session, peer="wxid_synthetic_second"):
    with sqlite3.connect(history) as connection:
        connection.row_factory = sqlite3.Row
        current = dict(
            connection.execute("SELECT * FROM conversations WHERE id=?", (session,)).fetchone()
        )
        second = "wechat:" + hashlib.sha256(peer.encode()).hexdigest()
        current.update(id=second, peer_id=peer)
        connection.execute(
            "INSERT INTO conversations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            tuple(current.values()),
        )
        for row in connection.execute(
            "SELECT * FROM messages WHERE conversation_id=?", (session,)
        ).fetchall():
            value = dict(row)
            value.update(
                id=hashlib.sha256((second + row["id"]).encode()).hexdigest(),
                conversation_id=second,
                sender_id=peer,
                sender_label=peer,
            )
            connection.execute(
                "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                tuple(value.values()),
            )
    return projection.ConversationScope(second, OWNER, peer, "direct")


def _add_other_account(history, session):
    owner = "wxid_separate_account"
    with sqlite3.connect(history) as connection:
        connection.row_factory = sqlite3.Row
        scope = dict(connection.execute(
            "SELECT * FROM conversations WHERE id=?", (session,)
        ).fetchone())
        original_session = scope["id"]
        partition = dict(connection.execute(
            "SELECT * FROM partitions WHERE id=?", (scope["partition_id"],)
        ).fetchone())
        source_id = "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
        account = "account:" + owner
        partition.update(id=source_id, account_id=owner, account_key=account)
        scope.update(
            id="wechat:" + hashlib.sha256(owner.encode()).hexdigest(),
            partition_id=source_id, account_key=account,
        )
        for table, value in (("partitions", partition), ("conversations", scope)):
            marks = ",".join("?" for _ in value)
            connection.execute(f"INSERT INTO {table} VALUES({marks})", tuple(value.values()))
        for row in connection.execute(
            "SELECT * FROM messages WHERE conversation_id=?", (original_session,)
        ).fetchall():
            message = dict(row)
            message.update(
                id=hashlib.sha256((owner + message["id"]).encode()).hexdigest(),
                conversation_id=scope["id"],
            )
            marks = ",".join("?" for _ in message)
            connection.execute(f"INSERT INTO messages VALUES({marks})", tuple(message.values()))
    return projection.ConversationScope(scope["id"], owner, scope["peer_id"], scope["kind"])


def _with_second_database(scope, records, second, *, bad_second=False):
    database = refresh_fixtures._database(scope, records)
    connection = database.connection
    connection.execute(
        "INSERT INTO Name2Id(rowid,user_name,is_session) VALUES(4,?,1)",
        (second.peer_id,),
    )
    table = projection._table(second.peer_id)
    connection.execute(
        'CREATE TABLE "' + table + '"('
        "local_id INTEGER PRIMARY KEY,server_id INTEGER,local_type INTEGER,"
        "create_time INTEGER,real_sender_id INTEGER,message_content BLOB,"
        "WCDB_CT_message_content INTEGER)"
    )
    for row in records:
        value = dict(row)
        if value["real_sender_id"] == 3:
            value["real_sender_id"] = 4
        if bad_second and value["local_id"] <= 2:
            value["message_content"] = "Different source observation"
        connection.execute(
            'INSERT INTO "' + table + '" VALUES(?,?,?,?,?,?,?)', tuple(value.values())
        )
    return database


def test_account_refresh_reads_one_owner_once_and_publishes_all_eligible_chats(
    refresh_archive, tmp_path, monkeypatch,
):
    root, history, session, records = refresh_archive
    original_scope = projection.resolve_scope(root, session)
    other = _add_other_account(history, session)
    second = _add_scope(history, session)
    other_database = refresh_fixtures._database(other, records, owner=other.account_id)
    other_database.account_directory = other.account_id + "_abcd"
    other_database.source.update(
        source_id="macos-refresh-separate-account",
        snapshot_id="synthetic-separate-committed-snapshot",
    )
    with closing(other_database.connection):
        previous, _counts = projection.prepare_packet(root, other, other_database)
    candidate = tmp_path / "other-account-baseline.sqlite3"
    baseline = bank.stage_mac_recovery_bank(root, [previous], candidate, account_ids=[other.account_id])
    bank.publish_mac_recovery_bank(root, candidate, baseline)

    def other_rows(connection):
        return connection.execute(
            "SELECT * FROM messages WHERE conversation_id=? ORDER BY id", (other.session_id,)
        ).fetchall()

    with closing(sqlite3.connect(bank.mac_recovery_bank_path(root))) as original_bank:
        other_before = other_rows(original_bank)
    assert len(other_before) == 2
    registry = Registry(tmp_path)
    service = refresh_service.WechatMacRefreshService(root, key_registry=registry, platform="darwin")
    monkeypatch.setattr(refresh_service, "sys", SimpleNamespace(version_info=(3, 14)))
    opened = []
    source_rows = []
    update = service._update

    def record_update(token, **values):
        update(token, **values)
        if "part_rows_total" in values:
            snapshot = service.status(token)
            source_rows.append((snapshot["part_rows_processed"], snapshot["part_rows_total"]))

    monkeypatch.setattr(service, "_update", record_update)

    def read(reference, **_kwargs):
        opened.append(reference.account_id)
        return _with_second_database(original_scope, records, second)

    monkeypatch.setattr(global_refresh, "read_database", read)
    attached_scopes = []
    timeline = refresh_service.WechatArchiveRepository._timeline_tables

    def attach(repository, connection, history_identity, *, conversation_id=None, **options):
        assert conversation_id in {session, second.session_id}
        attached_scopes.append(conversation_id)
        return timeline(
            repository, connection, history_identity, conversation_id=conversation_id, **options,
        )

    monkeypatch.setattr(refresh_service.WechatArchiveRepository, "_timeline_tables", attach)
    assert service.account_available(OWNER)
    assert not service.account_available("account:" + OWNER)
    assert not service.account_available("wxid_not_in_archive")
    assert registry.calls == [(OWNER, False)] and not opened
    before = history.read_bytes()
    try:
        state = refresh_fixtures._wait(service, service.start_account(OWNER)["task_id"])
        assert state["state"] == "succeeded", state
        assert (state["added"], state["total"], state["checked"], state["partial"]) == (4, 0, 8, True)
        assert state["member_snapshot"] == "unavailable"
        assert list(dict.fromkeys(source_rows)) == [(0, 0), (0, 8), (4, 8), (8, 8)]
        assert (state["part_rows_processed"], state["part_rows_total"]) == (0, 0)
        assert attached_scopes.count(session) == attached_scopes.count(second.session_id) == 2
        assert opened == [OWNER]
        assert set(registry.calls) == {(OWNER, False), (OWNER, True)}
        assert other.account_id not in {owner for owner, _ in registry.calls}
        assert history.read_bytes() == before
        with closing(sqlite3.connect(bank.mac_recovery_bank_path(root))) as published:
            assert {row[0] for row in published.execute("SELECT account_id FROM sources")} == {
                OWNER, other.account_id,
            }
            assert {row[0] for row in published.execute("SELECT conversation_id FROM messages")} == {
                session, second.session_id, other.session_id,
            }
            assert other_rows(published) == other_before
    finally:
        service.shutdown()


def test_account_refresh_receipt_preserves_safe_exclusion_reasons(
    refresh_archive, tmp_path, monkeypatch,
):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    rows = [*records[:-1], {**records[-1], "real_sender_id": 999}]
    registry = Registry(tmp_path)
    service = refresh_service.WechatMacRefreshService(
        root, key_registry=registry, platform="darwin", durable_status=True,
    )
    monkeypatch.setattr(refresh_service, "sys", SimpleNamespace(version_info=(3, 14)))
    monkeypatch.setattr(global_refresh, "read_database", lambda *_a, **_kw: refresh_fixtures._database(scope, rows))
    try:
        token = service.start_account(OWNER)["task_id"]
        result = refresh_fixtures._wait(service, token)
        assert result["state"] == "succeeded", result
        assert result["checked"] == 4 and result["excluded"] == 1
        assert result["excluded_reasons"] == {"row_missing_authenticated_sender": 1}
    finally:
        service.shutdown()

    reopened = refresh_service.WechatMacRefreshService(
        root, key_registry=registry, platform="darwin", durable_status=True,
    )
    try:
        assert reopened.status(token)["excluded_reasons"] == result["excluded_reasons"]
    finally:
        reopened.shutdown()


@pytest.mark.parametrize("outcome,new_messages", [
    ("saved", False), ("saved", True), ("unavailable", False), ("failed", False), ("inactive", False),
])
def test_account_refresh_captures_complete_member_lists_independently_of_new_messages(
    group_refresh_archive, tmp_path, monkeypatch, outcome, new_messages,
):
    root, history, session, records = group_refresh_archive
    scope = projection.resolve_scope(root, session)
    repository = WechatGroupRosterRepository(root)
    repository.save(snapshot(
        ("wxid_absent_member", "Earlier member"), account=OWNER, peer=scope.peer_id,
    ))
    other_owner = "wxid_unselected_owner"
    repository.save(snapshot(account=other_owner, peer=scope.peer_id))
    registry = Registry(tmp_path)
    service = refresh_service.WechatMacRefreshService(
        root, key_registry=registry, platform="darwin", durable_status=True,
    )
    monkeypatch.setattr(refresh_service, "sys", SimpleNamespace(version_info=(3, 14)))
    monkeypatch.setattr(
        global_refresh, "read_database",
        lambda *_args, **_kwargs: refresh_fixtures._database(scope, records if new_messages else records[:2]),
    )
    monkeypatch.setattr(
        roster_source, "roster_source_available",
        lambda owner, **_kwargs: owner == OWNER and outcome != "unavailable",
    )
    captures = []

    def capture(owner, peers, *, registry, check_cancel):
        check_cancel()
        captures.append((owner, set(peers), registry))
        if outcome == "failed":
            raise RefreshError("Private contact source could not be authenticated.")
        if outcome != "inactive":
            yield scope.peer_id, snapshot(
                (refresh_fixtures.MEMBER, "Current member"),
                account=owner, peer=scope.peer_id, observed_at=LATE,
            )

    monkeypatch.setattr(roster_source, "iter_account_group_rosters", capture)
    before = history.read_bytes()
    try:
        token = service.start_account(OWNER)["task_id"]
        result = refresh_fixtures._wait(service, token)
        assert result["state"] == "succeeded", result
        assert result["added"] == (2 if new_messages else 0)
        assert result["member_snapshot"] == ("unavailable" if outcome == "inactive" else outcome)
        assert captures == ([] if outcome == "unavailable" else [(OWNER, {scope.peer_id}, registry)])
    finally:
        service.shutdown()
    current = repository.project(OWNER, scope.peer_id)
    assert current["snapshot_count"] == (2 if outcome == "saved" else 1)
    if outcome == "saved":
        assert current["current"]["observed_at"] == LATE
        absent, = [change for change in current["changes"] if change["kind"] == "no_longer_listed"]
        assert absent["username"] == "wxid_absent_member" and absent["reason"] == "unknown"
    assert repository.project(other_owner, scope.peer_id)["snapshot_count"] == 1
    assert history.read_bytes() == before
    reopened = refresh_service.WechatMacRefreshService(
        root, key_registry=registry, platform="darwin", durable_status=True,
    )
    try:
        assert reopened.status(token)["member_snapshot"] == result["member_snapshot"]
    finally:
        reopened.shutdown()


@pytest.mark.parametrize("fault", ("incomplete", "other_account", "other_group", "archive_changed"))
def test_account_member_capture_keeps_saved_groups_and_rejects_unverified_following_rosters(
    group_refresh_archive, tmp_path, monkeypatch, fault,
):
    root, history, session, _records = group_refresh_archive
    first = projection.resolve_scope(root, session)
    second_peer = "223456789@chatroom"
    second = replace(first, peer_id=second_peer)
    inventory = SimpleNamespace(
        scopes=(first, second), history_path=history, history_identity=bank._identity(history),
    )
    service = refresh_service.WechatMacRefreshService(root, key_registry=Registry(tmp_path), platform="darwin")
    updates = []
    monkeypatch.setattr(service, "_update", lambda _token, **values: updates.append(values))
    monkeypatch.setattr(roster_source, "roster_source_available", lambda *_args, **_kwargs: True)
    closed = []

    def capture(_owner, _peers, **_kwargs):
        try:
            yield first.peer_id, snapshot(account=OWNER, peer=first.peer_id)
            value = snapshot(account=OWNER, peer=second_peer)
            if fault == "incomplete":
                value["complete"] = False
            elif fault == "other_account":
                value["account_id"] = "wxid_other_account"
            elif fault == "other_group":
                value["peer_id"] = "323456789@chatroom"
            elif fault == "archive_changed":
                inventory.history_identity = {}
            yield second_peer, value
        finally:
            closed.append(True)

    monkeypatch.setattr(roster_source, "iter_account_group_rosters", capture)
    try:
        service._capture_account_member_snapshots("synthetic-token", OWNER, inventory)
    finally:
        service.shutdown()
    assert updates[-1] == {"member_snapshot": "partial"}
    assert closed == [True]
    repository = WechatGroupRosterRepository(root)
    assert repository.project(OWNER, first.peer_id)["snapshot_count"] == 1
    assert repository.project(OWNER, second_peer)["snapshot_count"] == 0
    assert repository.project("wxid_other_account", second_peer)["snapshot_count"] == 0


def test_account_member_capture_cancellation_stops_before_saving_the_next_group(
    group_refresh_archive, tmp_path, monkeypatch,
):
    root, history, session, _records = group_refresh_archive
    first = projection.resolve_scope(root, session)
    second = replace(first, peer_id="223456789@chatroom")
    inventory = SimpleNamespace(
        scopes=(first, second), history_path=history, history_identity=bank._identity(history),
    )
    service = refresh_service.WechatMacRefreshService(root, key_registry=Registry(tmp_path), platform="darwin")
    updates, closed = [], []
    monkeypatch.setattr(service, "_update", lambda _token, **values: updates.append(values))
    monkeypatch.setattr(roster_source, "roster_source_available", lambda *_args, **_kwargs: True)

    def capture(_owner, _peers, **_kwargs):
        try:
            yield first.peer_id, snapshot(account=OWNER, peer=first.peer_id)
            service._shutdown.set()
            yield second.peer_id, snapshot(account=OWNER, peer=second.peer_id)
        finally:
            closed.append(True)

    monkeypatch.setattr(roster_source, "iter_account_group_rosters", capture)
    try:
        with pytest.raises(refresh_service.RefreshNotice) as stopped:
            service._capture_account_member_snapshots("synthetic-token", OWNER, inventory)
        assert stopped.value.issue is RefreshIssue.INTERRUPTED
    finally:
        service.shutdown()
    assert closed == [True] and not any("member_snapshot" in update for update in updates)
    repository = WechatGroupRosterRepository(root)
    assert repository.project(OWNER, first.peer_id)["snapshot_count"] == 1
    assert repository.project(OWNER, second.peer_id)["snapshot_count"] == 0


@pytest.mark.parametrize(
    ("error", "attempts", "issue"),
    (
        (RefreshError, 1, RefreshIssue.ACCOUNT_SOURCES_SKIPPED),
        (SourceSnapshotChanged, 3, RefreshIssue.ACCOUNT_SOURCE_CHANGED),
    ),
)
def test_account_refresh_fails_when_every_configured_source_is_skipped(
    refresh_archive, tmp_path, monkeypatch, error, attempts, issue,
):
    root, history, _session, _records = refresh_archive
    service = refresh_service.WechatMacRefreshService(
        root, key_registry=Registry(tmp_path), platform="darwin", durable_status=True,
    )
    monkeypatch.setattr(refresh_service, "sys", SimpleNamespace(version_info=(3, 14)))

    reads = 0

    def refuse_source(_reference, **_kwargs):
        nonlocal reads
        reads += 1
        raise error("Synthetic private source failure")

    monkeypatch.setattr(global_refresh, "sleep", lambda _delay: None)
    monkeypatch.setattr(global_refresh, "read_database", refuse_source)
    before = history.read_bytes()
    try:
        task = service.start_account(OWNER)
        state = refresh_fixtures._wait(service, task["task_id"])
        service.shutdown()
        assert (state["state"], state["checked"], state["added"]) == ("failed", 0, 0)
        assert (state["parts_total"], state["parts_completed"], state["skipped_parts"]) == (1, 0, 1)
        assert reads == attempts
        assert state["message"] == issue.value
        assert refresh_worker._safe_result(json.dumps(state))["message"] == state["message"]
        restarted = refresh_service.WechatMacRefreshService(
            root, platform="darwin", durable_status=True,
        )
        assert restarted.status(task["task_id"])["state"] == "failed"
        assert history.read_bytes() == before
        assert not bank.mac_recovery_bank_path(root).exists()
    finally:
        service.shutdown()


def test_account_refresh_retries_changed_encrypted_snapshot(
    refresh_archive, tmp_path, monkeypatch,
):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    reads = 0

    def read_source(_reference, **_kwargs):
        nonlocal reads
        reads += 1
        if reads == 1:
            raise SourceSnapshotChanged("The live source changed.")
        return refresh_fixtures._database(scope, records)

    monkeypatch.setattr(global_refresh, "sleep", lambda _delay: None)
    monkeypatch.setattr(global_refresh, "read_database", read_source)
    progress = []
    packets = list(global_refresh.iter_global_refresh_packets(
        root, registry=Registry(tmp_path), on_progress=progress.append,
    ))
    assert reads == 2
    assert packets
    assert progress[-1]["completed_sources"] == 1
    assert progress[-1]["skipped_sources"] == 0
    assert progress[-1]["reason_codes"] == {}


def test_account_scope_delegates_from_python_313_without_loading_keys(
    refresh_archive, tmp_path, monkeypatch,
):
    root, _history, _session, _records = refresh_archive
    registry = Registry(tmp_path)
    service = refresh_service.WechatMacRefreshService(root, key_registry=registry, platform="darwin")
    monkeypatch.setattr(refresh_service, "sys", SimpleNamespace(version_info=(3, 13)))
    requests = []

    def delegate(store, owner, cancelled, *, account, on_progress):
        requests.append((store, owner, account, cancelled.is_set()))
        on_progress({"phase": "reading", "parts_total": 2, "part_current": 1})
        return {
            "state": "succeeded", "phase": "complete", "message": "Chat history refreshed.",
            "added": 0, "total": 2, "partial": False, "checked": 2,
        }

    monkeypatch.setattr(refresh_worker, "run_compatible_worker", delegate)
    try:
        state = refresh_fixtures._wait(service, service.start_account(OWNER)["task_id"])
        assert state["state"] == "succeeded"
        assert requests == [(root, OWNER, True, False)]
        assert registry.calls == [(OWNER, False)]
    finally:
        service.shutdown()


def test_matching_account_string_without_verified_archive_partition_is_unavailable(
    refresh_archive, tmp_path,
):
    root, history, _session, _records = refresh_archive
    registry = Registry(tmp_path)
    service = refresh_service.WechatMacRefreshService(root, key_registry=registry, platform="darwin")
    with sqlite3.connect(history) as connection:
        connection.execute("UPDATE partitions SET identity_status='Corroborated export ID'")
    inventory = global_refresh.inventory_global_refresh(root, registry)
    assert inventory.scopes == inventory.account_ids == ()
    assert inventory.summary["total_archived_accounts"] == 1
    assert inventory.summary["eligible_scopes"] == 0
    assert not service.account_available(OWNER)
    with pytest.raises(RefreshError, match="This account cannot be refreshed"):
        service.start_account(OWNER)
    assert registry.calls == []
    service.shutdown()


def test_inventory_reads_metadata_only_and_excludes_ineligible_scopes(
    refresh_archive, tmp_path, monkeypatch
):
    root, history, session, _records = refresh_archive
    official = _add_scope(history, session, "gh_synthetic_official")
    registry = Registry(tmp_path)
    monkeypatch.setattr(
        global_refresh,
        "read_database",
        lambda *_args, **_kwargs: pytest.fail("Inventory must not decrypt"),
    )

    inventory = global_refresh.inventory_global_refresh(root, registry)

    assert inventory.account_ids == (OWNER,)
    assert {scope.session_id for scope in inventory.scopes} == {session}
    assert official.session_id not in {scope.session_id for scope in inventory.scopes}
    assert inventory.summary["configured_sources"] == 1
    assert inventory.summary["configured_source_bytes"] == registry.values[0].database_path.stat().st_size
    assert inventory.summary["unavailable_sources"] == 2
    assert inventory.summary["total_archived_accounts"] == 1
    assert registry.calls == [(OWNER, False)]
    assert all(reference.key is None for reference in inventory.references)


def test_unfiltered_inventory_reports_message_shards_for_accounts_without_keys(
    refresh_archive, tmp_path, monkeypatch
):
    root, history, session, _records = refresh_archive
    other = _add_other_account(history, session)
    registry = global_refresh.KeyRegistry(
        key_root=tmp_path / "absent-keys", native_root=tmp_path / "native"
    )
    message_path = registry.native_root / (other.account_id + "_abcd") / "db_storage/message"
    message_path.mkdir(parents=True)
    (message_path / "message_0.db").write_bytes(b"Synthetic encrypted source")
    monkeypatch.setattr(
        global_refresh,
        "read_database",
        lambda *_args, **_kwargs: pytest.fail("Inventory must not decrypt"),
    )

    inventory = global_refresh.inventory_global_refresh(root, registry)
    assert inventory.summary["accounts_without_keys"] == 2
    assert inventory.summary["unavailable_sources"] == 1
    assert inventory.references == ()


def test_each_shard_is_read_once_and_metadata_is_shared_across_scopes(
    refresh_archive, tmp_path, monkeypatch
):
    root, history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    second = _add_scope(history, session)
    registry = Registry(tmp_path, count=2)
    opened, statements = [], []

    def read(reference, **_kwargs):
        opened.append(reference.relative_path)
        if reference.relative_path.endswith("message_1.db"):
            raise RefreshError("Synthetic private source failure")
        database = _with_second_database(scope, records, second)
        database.connection.set_trace_callback(statements.append)
        return database

    monkeypatch.setattr(global_refresh, "read_database", read)
    progress = []
    packets = list(
        global_refresh.iter_global_refresh_packets(
            root, registry=registry, on_progress=progress.append
        )
    )

    assert len(packets) == 2
    assert {packet["session_id"] for packet in packets} == {session, second.session_id}
    assert len(opened) == len(set(opened)) == 2
    assert sum("FROM Name2Id" in statement for statement in statements) == 1
    assert sum(statement.startswith('SELECT COUNT(*) FROM "Msg_') for statement in statements) == 2
    for packet in packets:
        bank._validate_packet(packet, (OWNER,))
    final = progress[-1]
    assert final["phase"] == "complete"
    assert (final["checked"], final["candidates"], final["processed_scopes"]) == (8, 4, 2)
    assert final["skipped_sources"] == 1
    assert final["reason_codes"] == {"source_read_or_metadata_failed": 1}
    assert "Synthetic private source failure" not in json.dumps(progress)


def test_preparation_replays_without_new_candidates_after_publication(
    refresh_archive, tmp_path, monkeypatch
):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = Registry(tmp_path)
    monkeypatch.setattr(
        global_refresh,
        "read_database",
        lambda *_args, **_kwargs: refresh_fixtures._database(scope, records),
    )
    packets = list(global_refresh.iter_global_refresh_packets(root, registry=registry))
    assert len(packets) == 1 and len(packets[0]["messages"]) == 2
    candidate = tmp_path / "global-candidate.sqlite3"
    receipt = bank.stage_mac_recovery_bank(root, packets, candidate, account_ids=[OWNER])
    bank.publish_mac_recovery_bank(root, candidate, receipt)
    monkeypatch.setattr(bank, "MAX_PACKET_MESSAGES", 2)
    progress = []

    repeated = list(
        global_refresh.iter_global_refresh_packets(
            root, registry=registry, on_progress=progress.append
        )
    )

    assert repeated == []
    source_rows = [
        frame["part_rows_processed"] for frame in progress if frame["part_rows_total"] == 4
    ]
    assert list(dict.fromkeys(source_rows)) == [0, 2, 4]
    assert all(frame["completed_sources"] == 0 for frame in progress if frame["part_rows_total"])
    assert progress[-1]["checked"] == 4
    assert progress[-1]["candidates"] == 0
    assert receipt["added"] == 2


def test_unbound_scope_is_skipped_without_affecting_an_independent_scope(
    refresh_archive, tmp_path, monkeypatch
):
    root, history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    second = _add_scope(history, session)
    monkeypatch.setattr(
        global_refresh,
        "read_database",
        lambda *_args, **_kwargs: _with_second_database(
            scope, records, second, bad_second=True
        ),
    )
    progress = []
    packets = list(
        global_refresh.iter_global_refresh_packets(
            root, registry=Registry(tmp_path), on_progress=progress.append
        )
    )

    assert [packet["session_id"] for packet in packets] == [session]
    assert progress[-1]["checked"] == 12
    assert max(frame["part_rows_processed"] for frame in progress) == 8
    assert all(frame["part_rows_processed"] <= frame["part_rows_total"] for frame in progress)
    assert progress[-1]["retried_scope_sources"] == 1
    assert progress[-1]["skipped_scopes"] == 1
    assert progress[-1]["reason_codes"] == {"scope_account_binding_unavailable": 1}


def test_unverified_archive_timeline_has_a_redacted_scope_reason(
    refresh_archive, tmp_path, monkeypatch
):
    root, history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    second = _add_scope(history, session)
    monkeypatch.setattr(
        global_refresh,
        "read_database",
        lambda *_args, **_kwargs: _with_second_database(scope, records, second),
    )
    timeline_tables = WechatArchiveRepository._timeline_tables
    status = "Private synthetic timeline status"

    def unverified_timeline(repository, connection, identity, *, conversation_id, **options):
        if conversation_id == session:
            raise WechatTimelineProjectionError(status)
        return timeline_tables(
            repository, connection, identity, conversation_id=conversation_id, **options,
        )

    monkeypatch.setattr(WechatArchiveRepository, "_timeline_tables", unverified_timeline)
    progress, excluded = [], []
    packets = list(global_refresh.iter_global_refresh_packets(
        root, registry=Registry(tmp_path), on_progress=progress.append, on_excluded=excluded.append,
    ))

    assert [packet["session_id"] for packet in packets] == [second.session_id]
    assert progress[-1]["skipped_scopes"] == 1
    assert progress[-1]["reason_codes"] == {"scope_archive_timeline_unverified": 1}
    assert len(excluded) == 1
    assert (excluded[0]["session_id"], excluded[0]["reason"]) == (
        session, "scope_archive_timeline_unverified",
    )
    assert status not in json.dumps(excluded + progress)


def test_account_refresh_fails_without_staging_when_its_archive_timeline_is_unverified(
    refresh_archive, tmp_path, monkeypatch
):
    root, history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    service = refresh_service.WechatMacRefreshService(
        root, key_registry=Registry(tmp_path), platform="darwin",
    )
    monkeypatch.setattr(refresh_service, "sys", SimpleNamespace(version_info=(3, 14)))
    monkeypatch.setattr(
        global_refresh,
        "read_database",
        lambda *_args, **_kwargs: refresh_fixtures._database(scope, records),
    )

    def unverified_timeline(*_args, **_options):
        raise WechatTimelineProjectionError("Private synthetic timeline status")

    monkeypatch.setattr(WechatArchiveRepository, "_timeline_tables", unverified_timeline)
    before = bank._inputs(history)
    try:
        token = service.start_account(OWNER)["task_id"]
        state = refresh_fixtures._wait(service, token)
        assert (state["state"], state["checked"], state["added"]) == ("failed", 0, 0)
        assert (state["parts_total"], state["parts_completed"], state["skipped_parts"]) == (1, 1, 0)
        assert state["message"] == RefreshIssue.ARCHIVE_VERIFICATION_REQUIRED.value
        assert refresh_worker._safe_result(json.dumps(state))["message"] == state["message"]
        assert bank._inputs(history) == before
    finally:
        service.shutdown()


def test_exclusion_receipts_preserve_coordinates_without_body_or_exception_text(
    refresh_archive, tmp_path, monkeypatch
):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    changed = [dict(row) for row in records]
    changed[2].update(real_sender_id=999, message_content="Private synthetic content")
    monkeypatch.setattr(
        global_refresh,
        "read_database",
        lambda *_args, **_kwargs: refresh_fixtures._database(scope, changed),
    )
    progress, excluded = [], []
    packets = list(
        global_refresh.iter_global_refresh_packets(
            root,
            registry=Registry(tmp_path),
            on_progress=progress.append,
            on_excluded=excluded.append,
        )
    )

    assert [message["server_id"] for message in packets[0]["messages"]] == ["104"]
    assert excluded[0]["reason"] == "row_missing_authenticated_sender"
    assert (excluded[0]["local_id"], excluded[0]["session_id"]) == (3, session)
    assert "Private synthetic content" not in json.dumps(excluded + progress)
    assert progress[-1]["excluded"] == 1
    assert progress[-1]["reason_codes"] == {"row_missing_authenticated_sender": 1}
    assert max(frame["part_rows_processed"] for frame in progress) == 4


@pytest.mark.parametrize("parallel", [False, True])
def test_cancellation_closes_the_current_snapshot_and_is_not_a_skipped_source(
    refresh_archive, tmp_path, monkeypatch, parallel,
):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    database = refresh_fixtures._database(scope, records)
    monkeypatch.setattr(global_refresh, "read_database", lambda *_args, **_kwargs: database)
    cancelled = False
    submitted = []

    if parallel:
        monkeypatch.setattr(projection, "_PROJECTION_BATCH_ROWS", 2)
        monkeypatch.setattr(projection, "MIN_PARALLEL_PROJECTION_ROWS", 4)
        monkeypatch.setattr(global_refresh, "MIN_PARALLEL_PROJECTION_ROWS", 4)

        @contextmanager
        def execution(**_kwargs):
            with ProcessPoolExecutor(max_workers=2, mp_context=get_context("spawn")) as pool:
                def submit(*args):
                    future = pool.submit(*args)
                    submitted.append(future)
                    return future

                yield SimpleNamespace(submit=submit), 2

        monkeypatch.setattr(global_refresh, "native_projection_executor", execution)

    def check_cancel():
        if cancelled or submitted:
            raise RefreshError("Synthetic cancellation")

    iterator = global_refresh.iter_global_refresh_packets(
        root, registry=Registry(tmp_path), check_cancel=check_cancel
    )
    if not parallel:
        assert next(iterator)["session_id"] == session
        cancelled = True
    with pytest.raises(global_refresh.GlobalRefreshCancelled):
        next(iterator)
    if parallel:
        assert submitted and all(future.done() for future in submitted)
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        database.connection.execute("SELECT 1")


def test_oversized_physical_scopes_are_reported_without_partial_projection(
    refresh_archive, tmp_path, monkeypatch
):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    monkeypatch.setattr(global_refresh, "MAX_ARCHIVE_ANCHOR_ROWS", 2)
    monkeypatch.setattr(
        global_refresh,
        "read_database",
        lambda *_args, **_kwargs: refresh_fixtures._database(scope, records),
    )
    progress, excluded = [], []
    assert list(
        global_refresh.iter_global_refresh_packets(
            root,
            registry=Registry(tmp_path),
            on_progress=progress.append,
            on_excluded=excluded.append,
        )
    ) == []
    assert excluded[0]["native_rows"] == 4
    assert excluded[0]["reason"] == "scope_native_row_budget_exceeded"
    assert progress[-1]["oversized_scopes"] == 1
    assert progress[-1]["checked"] == progress[-1]["candidates"] == 0
    assert all(frame["part_rows_processed"] == frame["part_rows_total"] == 0 for frame in progress)


def test_source_context_rejects_mutation_after_metadata_preparation(refresh_archive):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    database = refresh_fixtures._database(scope, records)
    try:
        context = projection.prepare_source_context(OWNER, database)
        database.connection.execute("UPDATE Name2Id SET user_name='Changed sender' WHERE rowid=3")
        with pytest.raises(RefreshError, match="context changed"):
            projection.prepare_packet(root, scope, database, context=context)
    finally:
        database.close()


@pytest.mark.parametrize(
    "selection",
    [
        frozenset({("wxid_unrelated_owner", "db_storage/message/message_0.db", "session")}),
        frozenset({(OWNER, "db_storage/message/unknown.db", "session")}),
        frozenset({(OWNER, "db_storage/message/message_0.db", "wechat:" + "f" * 64)}),
        frozenset({(OWNER, "db_storage/message/message_0.db")}),
    ],
)
def test_invalid_retry_selections_fail_before_any_database_read(
    refresh_archive, tmp_path, monkeypatch, selection
):
    root, _history, _session, _records = refresh_archive
    registry = Registry(tmp_path)
    inventory = global_refresh.inventory_global_refresh(root, registry)
    monkeypatch.setattr(
        global_refresh,
        "read_database",
        lambda *_args, **_kwargs: pytest.fail("Invalid selection read a source"),
    )
    with pytest.raises(RefreshError, match="selected global scopes"):
        list(
            global_refresh.iter_global_refresh_packets(
                root, registry=registry, inventory=inventory, scope_sources=selection
            )
        )
    assert registry.calls == [(OWNER, False)]


def test_retry_selection_never_reads_an_unselected_source(
    refresh_archive, tmp_path, monkeypatch
):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = Registry(tmp_path, count=2)
    opened = []

    def read(reference, **_kwargs):
        opened.append(reference.relative_path)
        assert reference.relative_path.endswith("message_1.db")
        return refresh_fixtures._database(scope, records)

    monkeypatch.setattr(global_refresh, "read_database", read)
    inventory = global_refresh.inventory_global_refresh(root, registry)
    progress = []
    assert len(list(
        global_refresh.iter_global_refresh_packets(
            root,
            registry=registry,
            inventory=inventory,
            scope_sources=frozenset({(OWNER, "db_storage/message/message_1.db", session)}),
            on_progress=progress.append,
        )
    )) == 1
    assert opened == ["db_storage/message/message_1.db"]
    assert progress[-1]["selected_sources"] == progress[-1]["selected_scope_sources"] == 1


def test_empty_retry_selection_reads_no_key_values_or_sources(
    refresh_archive, tmp_path, monkeypatch
):
    root, _history, _session, _records = refresh_archive
    registry = Registry(tmp_path)
    inventory = global_refresh.inventory_global_refresh(root, registry)
    monkeypatch.setattr(
        global_refresh,
        "read_database",
        lambda *_args, **_kwargs: pytest.fail("Empty selection read a source"),
    )
    assert list(
        global_refresh.iter_global_refresh_packets(
            root, registry=registry, inventory=inventory, scope_sources=frozenset()
        )
    ) == []
    assert registry.calls == [(OWNER, False)]


def test_chunked_projection_retains_original_anchors_and_default_single_packet_limit(
    refresh_archive, monkeypatch
):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    database = refresh_fixtures._database(scope, records)
    monkeypatch.setattr(bank, "MAX_PACKET_MESSAGES", 3)
    try:
        with pytest.raises(RefreshError, match="bounded native refresh budget"):
            projection.prepare_packet(root, scope, database)
        counts = []
        packets = list(
            projection.iter_prepare_packets(root, scope, database, on_counts=counts.append)
        )
        assert [value["total"] for value in counts] == [3, 1]
        assert [[message["server_id"] for message in packet["messages"]] for packet in packets] == [["103"], ["104"]]
        assert packets[0]["anchors"] == packets[1]["anchors"]
        for packet in packets:
            bank._validate_packet(packet, (OWNER,))
    finally:
        database.close()


def test_chunked_projection_splits_by_serialized_bytes_without_losing_rows(
    refresh_archive, monkeypatch
):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    changed = [dict(row) for row in records]
    changed[2]["message_content"] = "Large synthetic event " + "a" * 3000
    changed[3]["message_content"] = "Large owner event " + "b" * 3000
    database = refresh_fixtures._database(scope, changed)
    monkeypatch.setattr(bank, "MAX_PACKET_BYTES", 12_000)
    try:
        counts = []
        packets = list(
            projection.iter_prepare_packets(root, scope, database, on_counts=counts.append)
        )
        assert len(packets) == 2
        assert sum(value["total"] for value in counts) == 4
        assert {message["local_id"] for packet in packets for message in packet["messages"]} == {3, 4}
        assert all(len(bank._json(packet).encode()) <= 12_000 for packet in packets)
    finally:
        database.close()


def test_global_small_scope_does_not_start_a_projection_pool(refresh_archive, tmp_path, monkeypatch):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = Registry(tmp_path)
    monkeypatch.setattr(
        global_refresh, "read_database",
        lambda *_args, **_kwargs: refresh_fixtures._database(scope, records),
    )
    monkeypatch.setattr(
        global_refresh, "native_projection_executor",
        lambda **_kwargs: pytest.fail("A small scope should use the owning process."),
    )
    packets = list(global_refresh.iter_global_refresh_packets(root, registry=registry))
    assert [message["local_id"] for packet in packets for message in packet["messages"]] == [3, 4]


def test_global_parallel_byte_windows_match_serial_and_close_prefetch(
    refresh_archive, tmp_path, monkeypatch,
):
    root, history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = Registry(tmp_path)
    inventory = global_refresh.inventory_global_refresh(root, registry)
    baseline = history.read_bytes()
    changed = records[:2] + [
        {
            **records[2],
            "local_id": local,
            "server_id": 500 + local,
            "message_content": f"Synthetic native event {local}: " + "x" * 3_000,
            "WCDB_CT_message_content": 9 if local in {5, 9} else 0,
        }
        for local in range(3, 16)
    ]
    monkeypatch.setattr(bank, "MAX_PACKET_BYTES", 12_000)
    monkeypatch.setattr(projection, "_PROJECTION_BATCH_ROWS", 2)
    monkeypatch.setattr(projection, "MIN_PARALLEL_PROJECTION_ROWS", 4)
    monkeypatch.setattr(global_refresh, "MIN_PARALLEL_PROJECTION_ROWS", 4)
    monkeypatch.setattr(
        global_refresh, "read_database",
        lambda *_args, **_kwargs: refresh_fixtures._database(scope, changed),
    )
    original_indexes = projection._archive_comparison_indexes
    original_rows = projection._native_rows
    scans, checkpoints, submitted = [], [], []

    def indexed(*args, **kwargs):
        scans.append(True)
        return original_indexes(*args, **kwargs)

    def native_rows(*args, **kwargs):
        if window := kwargs.get("window"):
            assert all(future.done() for future in submitted)
            checkpoints.append(window.after_local_id)
        return original_rows(*args, **kwargs)

    def collect(executor):
        scans.clear()
        checkpoints.clear()
        progress, exclusions = [], []

        def execution(*, reserve_for_archive_reads):
            assert reserve_for_archive_reads
            return nullcontext((executor, 3))

        monkeypatch.setattr(
            global_refresh, "native_projection_executor", execution,
        )
        packets = list(global_refresh.iter_global_refresh_packets(
            root, registry=registry, inventory=inventory,
            on_progress=progress.append, on_excluded=exclusions.append,
        ))
        assert len(scans) == 1
        return packets, progress, exclusions, checkpoints.copy()

    monkeypatch.setattr(projection, "_archive_comparison_indexes", indexed)
    monkeypatch.setattr(projection, "_native_rows", native_rows)
    serial = collect(None)
    with ProcessPoolExecutor(max_workers=2, mp_context=get_context("spawn")) as pool:
        def submit(*args):
            future = pool.submit(*args)
            submitted.append(future)
            return future

        executor = SimpleNamespace(submit=submit)
        parallel = collect(executor)
        candidate = tmp_path / "parallel-candidate.sqlite3"
        receipt = bank.stage_mac_recovery_bank(root, parallel[0], candidate, account_ids=(OWNER,))
        bank.publish_mac_recovery_bank(root, candidate, receipt)
        published = bank.mac_recovery_bank_path(root).read_bytes()
        replay = collect(executor)
        assert replay[0] == []
        assert replay[2] == parallel[2]
        assert bank.mac_recovery_bank_path(root).read_bytes() == published
    assert submitted and all(future.done() for future in submitted)
    assert bank._json(parallel[0]) == bank._json(serial[0])
    assert parallel[1:] == serial[1:]
    packets, progress, exclusions, windows = parallel
    assert len(windows) == len(packets) > 1
    assert windows == [None, 3, 5, 6, 7, 9, 10, 11, 12, 13, 14]
    assert [value["local_id"] for value in exclusions] == [5, 9]
    assert [message["local_id"] for packet in packets for message in packet["messages"]] == [
        local for local in range(3, 16) if local not in {5, 9}
    ]
    assert progress[-1]["checked"] == len(changed)
    assert progress[-1]["excluded"] == len(exclusions)
    assert history.read_bytes() == baseline


def test_exact_100520_native_rows_include_the_final_520_and_replay_idempotently(
    refresh_archive, tmp_path
):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)

    def database():
        value = refresh_fixtures._database(scope, records[:2])
        table = projection._table(scope.peer_id)
        seed = records[0]
        rows = (
            (
                local,
                seed["server_id"] if local <= 100_000 else 100_000_000 + local,
                1,
                seed["create_time"] if local <= 100_000 else 1_700_000_000 + local,
                3,
                seed["message_content"] if local <= 100_000 else "Bounded tail event",
                0,
            )
            for local in range(3, 100_521)
        )
        value.connection.executemany(
            'INSERT INTO "' + table + '" VALUES(?,?,?,?,?,?,?)', rows
        )
        return value

    native = database()
    try:
        counts = []
        packets = list(
            projection.iter_prepare_packets(root, scope, native, on_counts=counts.append)
        )
    finally:
        native.close()
    assert [value["total"] for value in counts] == [100_000, 520]
    assert len(packets) == 1 and len(packets[0]["messages"]) == 520
    assert {message["local_id"] for message in packets[0]["messages"]} == set(range(100_001, 100_521))
    candidate = tmp_path / "chunk-candidate.sqlite3"
    receipt = bank.stage_mac_recovery_bank(root, packets, candidate, account_ids=[OWNER])
    bank.publish_mac_recovery_bank(root, candidate, receipt)
    assert receipt["added"] == 520
    repeated = database()
    try:
        assert list(projection.iter_prepare_packets(root, scope, repeated)) == []
    finally:
        repeated.close()


def _learning_source(refresh_archive):
    root, history, session, original_records = refresh_archive
    scope = projection.resolve_scope(root, session)
    second = _add_scope(history, session)
    target = _add_scope(history, session, "wxid_synthetic_unanchored")
    records = [dict(row) for row in original_records]
    records[0]["real_sender_id"] = 2
    with sqlite3.connect(history) as connection:
        connection.execute(
            "UPDATE messages SET sender_id=?,sender_label=?,direction='sent' "
            "WHERE conversation_id=? AND ordinal=1",
            (OWNER, OWNER, session),
        )
    database = _with_second_database(scope, records, second)
    database.connection.execute(
        "INSERT INTO Name2Id(rowid,user_name,is_session) VALUES(5,?,1)",
        (target.peer_id,),
    )
    table = projection._table(target.peer_id)
    database.connection.execute(
        'CREATE TABLE "' + table + '"('
        "local_id INTEGER PRIMARY KEY,server_id INTEGER,local_type INTEGER,"
        "create_time INTEGER,real_sender_id INTEGER,message_content BLOB,"
        "WCDB_CT_message_content INTEGER)"
    )
    for row in records[2:]:
        value = dict(row)
        if value["real_sender_id"] == 3:
            value["real_sender_id"] = 5
        database.connection.execute(
            'INSERT INTO "' + table + '" VALUES(?,?,?,?,?,?,?)', tuple(value.values())
        )
    return root, history, scope, second, target, database


def test_later_authenticated_witnesses_recover_a_deferred_scope_without_duplicate_packets(
    refresh_archive, tmp_path, monkeypatch
):
    root, _history, scope, second, target, database = _learning_source(refresh_archive)
    registry = Registry(tmp_path)
    inventory = global_refresh.inventory_global_refresh(root, registry)
    inventory = replace(inventory, scopes=(target, scope, second))
    calls = []
    original = projection._global_binding

    def binding(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(projection, "_global_binding", binding)
    monkeypatch.setattr(global_refresh, "read_database", lambda *_args, **_kwargs: database)
    progress, excluded = [], []
    packets = list(
        global_refresh.iter_global_refresh_packets(
            root,
            registry=registry,
            inventory=inventory,
            on_progress=progress.append,
            on_excluded=excluded.append,
        )
    )

    assert [packet["session_id"] for packet in packets].count(target.session_id) == 1
    recovered = next(packet for packet in packets if packet["session_id"] == target.session_id)
    assert len(recovered["account_binding"]["anchors"]) == 2
    assert len({anchor["peer_id"] for anchor in recovered["account_binding"]["anchors"]}) == 2
    assert any(anchor["direction"] == "sent" for anchor in recovered["account_binding"]["anchors"])
    assert len(calls) == 2
    assert progress[-1]["skipped_scopes"] == 0
    assert progress[-1]["retried_scope_sources"] == progress[-1]["recovered_scope_sources"] == 1
    assert not excluded
    for packet in packets:
        bank._validate_packet(packet, (OWNER,))


def test_learned_witnesses_are_revalidated_against_exact_primary_account(
    refresh_archive
):
    root, history, scope, second, target, database = _learning_source(refresh_archive)
    try:
        context = projection.prepare_source_context(OWNER, database, _learn_witnesses=True)
        projection.prepare_packet(root, scope, database, context=context)
        projection.prepare_packet(root, second, database, context=context)
        sent = next(
            value for value in context.learned_witnesses.values()
            if value["direction"] == "sent"
        )
        received = next(
            value for value in context.learned_witnesses.values()
            if value["peer_id"] == second.peer_id
        )
        foreign_id = hashlib.sha256(b"foreign-account-message").hexdigest()
        foreign_session = "wechat:" + hashlib.sha256(b"foreign-account-scope").hexdigest()
        foreign_owner = "wxid_synthetic_foreign_owner"
        foreign_partition = "ios-" + hashlib.md5(foreign_owner.encode(), usedforsecurity=False).hexdigest()
        with sqlite3.connect(history) as connection:
            connection.row_factory = sqlite3.Row
            partition = dict(connection.execute("SELECT * FROM partitions LIMIT 1").fetchone())
            partition.update(id=foreign_partition, account_id=foreign_owner, account_key="account:" + foreign_owner)
            connection.execute("INSERT INTO partitions VALUES(?,?,?,?,?,?,?,?)", tuple(partition.values()))
            conversation = dict(connection.execute("SELECT * FROM conversations WHERE id=?", (second.session_id,)).fetchone())
            conversation.update(id=foreign_session, partition_id=foreign_partition, account_key="account:" + foreign_owner)
            connection.execute("INSERT INTO conversations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", tuple(conversation.values()))
            row = dict(connection.execute("SELECT * FROM messages WHERE id=?", (received["archive_message_id"],)).fetchone())
            row.update(id=foreign_id, conversation_id=foreign_session)
            connection.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", tuple(row.values()))
        crossed = {**received, "archive_message_id": foreign_id}
        source = {**database.source, "table": projection._table(target.peer_id), "account_directory": database.account_directory}
        with sqlite3.connect(history.as_uri() + "?mode=ro&immutable=1", uri=True) as primary:
            primary.row_factory = sqlite3.Row
            with pytest.raises(projection.SourceAccountBindingUnavailable):
                projection._global_binding(
                    root, database.connection, primary, target, source,
                    database.account_directory, context.names, context.peer_rows,
                    context.tables, lambda: None, learned_witnesses=(sent, crossed),
                )
    finally:
        database.close()


def test_full_scope_guard_remains_the_existing_anchor_row_budget(
    refresh_archive, monkeypatch
):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    database = refresh_fixtures._database(scope, records)
    statements = []
    database.connection.set_trace_callback(statements.append)
    monkeypatch.setattr(projection, "MAX_ARCHIVE_ANCHOR_ROWS", 3)
    try:
        with pytest.raises(RefreshError, match="bounded global row budget"):
            list(projection.iter_prepare_packets(root, scope, database))
        assert not any("SELECT local_id" in statement for statement in statements)
    finally:
        database.close()
