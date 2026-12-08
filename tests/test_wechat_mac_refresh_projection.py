"""Native refresh projection keeps exact archive and source evidence.

Code version: v1.5.2-codex.0
"""

from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import closing, nullcontext
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from multiprocessing import get_context
from types import SimpleNamespace
import sqlite3

import pytest

from app.core.owner_only_files import ensure_owner_only

from app.core import wechat_mac_refresh_projection as projection
from app.core import wechat_macos_recovery_bank as bank
from app.core.wechat_mac_refresh_source import RefreshError, SourceAccountBindingUnavailable
from tests import test_wechat_mac_refresh as refresh_fixtures
from tests.test_wechat_identity import _blob
from tests.test_wechat_mac_refresh import _database


mac_archive = refresh_fixtures.mac_archive
refresh_archive = refresh_fixtures.refresh_archive
group_refresh_archive = refresh_fixtures.group_refresh_archive
OWNER = "wxid_synthetic_card_owner"
SENDER = "wxid_synthetic_card_sender"


def _project(raw, *, kind="direct", marker=0):
    return projection._project_message(
        {
            "local_id": 94,
            "local_type": (5 << 32) | 49,
            "server_id": 594,
            "create_time": 1700000094,
            "real_sender_id": 3,
            "message_content": raw,
            "compression_marker": marker,
        },
        OWNER,
        kind,
        {3: {"rowid": 3, "user_name": SENDER, "is_session": 1}},
    )


@pytest.mark.parametrize("kind,prefix", [("direct", ""), ("group", SENDER + ":\n")])
def test_app_card_projection_preserves_title_publisher_and_original_body_hash(kind, prefix):
    raw = (
        prefix
        + "<msg><appmsg><type>5</type><title>Literal &amp; source title</title>"
        "<sourcedisplayname>Original publisher</sourcedisplayname>"
        "<sourceusername>gh_synthetic_original</sourceusername>"
        "<url>https://example.invalid/private-article</url>"
        "<aeskey>opaque-secret-key</aeskey></appmsg>"
        "<appinfo><appname></appname></appinfo></msg>"
    )
    message = _project(raw, kind=kind)
    assert message["text"] == "[App message]"
    assert message["resource"] == {
        "kind": "app",
        "label": "[App message]",
        "native_time": 1700000094,
        "app_subtype": "5",
        "safe_title": "Literal & source title",
        "publisher_name": "Original publisher",
        "publisher_name_source": "appmsg/sourcedisplayname",
        "app_metadata_version": "1",
    }
    assert message["content_sha256"] == hashlib.sha256(raw.encode()).hexdigest()
    assert message["sender_id"] == SENDER
    assert "native_text" not in message


def test_third_party_app_keeps_app_name_without_inventing_a_publisher():
    message = _project(
        "<msg><appmsg><type>5</type><title>Literal third-party title</title>"
        "<url>https://example.invalid/unknown-publisher</url></appmsg>"
        "<appinfo><appname>Source application</appname></appinfo></msg>"
    )
    resource = message["resource"]
    assert resource["safe_title"] == "Literal third-party title"
    assert resource["app_name"] == "Source application"
    assert resource["app_name_source"] == "appinfo/appname"
    assert "publisher_name" not in resource


@pytest.mark.parametrize(
    "payload",
    [
        "<msg><appmsg><type>5</type><url>https://example.invalid/only-source</url></appmsg></msg>",
        "<msg><appmsg><type>5</type><title><b>Structured title</b></title>"
        "<sourcedisplayname><b>Nested publisher</b></sourcedisplayname></appmsg></msg>",
        "<msg><appmsg><type>5</type><title>Broken",
    ],
)
def test_unavailable_or_ambiguous_labels_keep_a_generic_card(payload):
    message = _project(payload)
    assert message["resource"] == {
        "kind": "app",
        "label": "[App message]",
        "native_time": 1700000094,
        "app_subtype": "5",
    }


@pytest.mark.parametrize("cancel_at", ["entry", "timeline", "anchors", "exit"])
def test_archive_comparison_cancels_at_boundaries_and_within_each_scan(
    tmp_path, monkeypatch, cancel_at,
):
    scope = SimpleNamespace(session_id="synthetic")
    path = tmp_path / "history.sqlite3"
    batch = projection._ARCHIVE_CANCEL_ROWS
    rows = batch * 2 + 1
    read = {"timeline": 0, "anchors": 0}
    statements = []

    def observe_row(cursor, values):
        phase = "timeline" if cursor.description[0][0] == "conversation_id" else "anchors"
        read[phase] += 1
        return sqlite3.Row(cursor, values)

    def check_cancel():
        if cancel_at == "entry":
            assert not statements
        elif cancel_at == "exit":
            if read["anchors"] != rows:
                return
        elif not read[cancel_at]:
            return
        raise InterruptedError

    monkeypatch.setattr(
        projection.WechatArchiveRepository, "_timeline_tables",
        lambda *args, **kwargs: (None, "main.messages", "ready"),
    )
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE messages (conversation_id, id, sender_id, direction, text,"
            " timestamp_value, provenance)"
        )
        db.executemany(
            "INSERT INTO messages VALUES ('synthetic', ?, 'sender', 'sent', 'body', '', ?)",
            ((i, json.dumps({"message_type": 1, "server_id": i, "unix_timestamp": i}))
             for i in range(rows)),
        )
        db.row_factory = observe_row
        db.set_trace_callback(statements.append)
        with pytest.raises(InterruptedError):
            projection._archive_comparison_indexes(tmp_path, path, db, scope, check_cancel)
    if cancel_at in {"timeline", "anchors"}:
        assert read[cancel_at] == batch
    if cancel_at == "timeline":
        assert read["anchors"] == 0


def test_conversation_comparison_reuses_indexes_across_authenticated_shards(
    refresh_archive, monkeypatch,
):
    root, history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    comparison = projection.ConversationComparison(history, scope, bank._inputs(history))
    scans = []
    timeline = projection.WechatArchiveRepository._timeline_tables

    def counted_timeline(*args, **kwargs):
        scans.append(kwargs.get("conversation_id"))
        return timeline(*args, **kwargs)

    monkeypatch.setattr(projection.WechatArchiveRepository, "_timeline_tables", counted_timeline)
    empty = _database(scope, records, include_target=False)
    try:
        assert projection.count_native_scope_rows(scope, empty) == 0
        assert projection.prepare_packet(root, scope, empty, comparison=comparison) == (
            None, {"total": 0, "existing": 0, "excluded": 0},
        )
        assert not scans
    finally:
        empty.close()

    results = []
    for _ in range(2):
        database = _database(scope, records)
        try:
            results.append(projection.prepare_packet(root, scope, database, comparison=comparison))
        finally:
            database.close()
    assert scans == [session]
    assert results[0] == results[1]
    assert results[0][1] == {"total": 4, "existing": 2, "excluded": 0}
    with pytest.raises(RefreshError, match="another conversation"):
        comparison.require_current(history, replace(scope, account_id="wxid_other"))


def test_conversation_comparison_rejects_an_overlay_published_during_reuse(refresh_archive):
    root, history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    baseline = bank._inputs(history)
    comparison = projection.ConversationComparison(history, scope, baseline)
    details = history.with_name("resource_details.json")

    def publish_detail_registry(_):
        details.write_text("{}", encoding="utf-8")
        ensure_owner_only(details)

    database = _database(scope, records)
    try:
        projection.prepare_packet(root, scope, database, comparison=comparison)
        with pytest.raises(RefreshError, match="archive changed during refresh"):
            projection.prepare_packet(
                root, scope, database, comparison=comparison, on_counts=publish_detail_registry,
            )
        assert bank._inputs(history) == baseline
    finally:
        database.close()


@pytest.mark.parametrize("packet_boundary", ["rows", "bytes"])
def test_windowed_conversation_source_shares_comparison_with_single_packet_source(
    refresh_archive, monkeypatch, packet_boundary,
):
    root, history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    comparison = projection.ConversationComparison(history, scope, bank._inputs(history))
    timeline = projection.WechatArchiveRepository._timeline_tables
    scans = []

    def counted_timeline(*args, **kwargs):
        scans.append(kwargs.get("conversation_id"))
        return timeline(*args, **kwargs)

    monkeypatch.setattr(projection.WechatArchiveRepository, "_timeline_tables", counted_timeline)
    monkeypatch.setattr(projection, "_SCAN_PROGRESS_ROWS", 1)
    if packet_boundary == "rows":
        monkeypatch.setattr(bank, "MAX_PACKET_MESSAGES", 3)
    else:
        monkeypatch.setattr(bank, "MAX_PACKET_BYTES", 12_000)
        records = [dict(row) for row in records]
        records[2]["message_content"] = "Large synthetic event " + "a" * 3000
        records[3]["message_content"] = "Large owner event " + "b" * 3000
    large, small = _database(scope, records), _database(scope, records[:3])
    try:
        context = projection.prepare_source_context(scope.account_id, large)
        total = projection.count_native_scope_rows(scope, large)
        assert total == 4
        counts, progress = [], []

        def scan_started():
            assert scans == [session]
            progress.append("scan_started")

        packets = list(projection.iter_prepare_packets(
            root, scope, large, context=context, comparison=comparison,
            _native_count=total, on_counts=counts.append,
            on_scan_started=scan_started, on_rows_scanned=progress.append,
        ))
        packet, _ = projection.prepare_packet(root, scope, small, comparison=comparison)
        assert scans == [session]
        assert [window["total"] for window in counts] == [3, 1]
        assert progress == ["scan_started", 1, 2, 3, "scan_started", 4]
        assert [[row["local_id"] for row in value["messages"]] for value in packets] == [[3], [4]]
        assert packets[0]["anchors"] == packets[1]["anchors"] == packet["anchors"]
    finally:
        large.close()
        small.close()


def test_native_projection_keeps_literal_nullable_peer_and_sender_evidence(group_refresh_archive):
    root, _history, session, records = group_refresh_archive
    scope = projection.resolve_scope(root, session)
    with closing(_database(scope, records)) as database:
        database.connection.execute("UPDATE Name2Id SET is_session=NULL WHERE rowid IN (3,4)")
        packet, counts = projection.prepare_packet(root, scope, database)
    assert counts == {"total": 4, "existing": 2, "excluded": 0}
    assert packet["peer_proof"]["row"]["is_session"] is None
    assert packet["messages"][0]["sender_proof"]["row"]["is_session"] is None


@pytest.mark.parametrize("fixture_name,flag", [("group_refresh_archive", "invalid"), ("refresh_archive", 1)])
def test_native_projection_excludes_only_a_bad_or_unrelated_sender(request, fixture_name, flag):
    root, _history, session, records = request.getfixturevalue(fixture_name)
    scope = projection.resolve_scope(root, session)
    exclusions = []
    with closing(_database(scope, records)) as database:
        database.connection.execute(
            "INSERT INTO Name2Id(rowid,user_name,is_session) VALUES(8,?,?)", ("wxid_unrelated", flag),
        )
        table = projection._table(scope.peer_id)
        database.connection.execute(f'UPDATE "{table}" SET real_sender_id=8 WHERE local_id=3')
        packet, counts = projection.prepare_packet(root, scope, database, on_excluded=exclusions.append)
    assert counts == {"total": 4, "existing": 2, "excluded": 1}
    assert [message["local_id"] for message in packet["messages"]] == [4]
    assert [(entry["local_id"], entry["reason"]) for entry in exclusions] == [
        (3, "row_missing_authenticated_sender"),
    ]


def test_bad_target_peer_proof_rejects_source_before_scanning(group_refresh_archive, monkeypatch):
    root, _history, session, records = group_refresh_archive
    scope = projection.resolve_scope(root, session)
    monkeypatch.setattr(
        projection, "_archive_comparison_indexes",
        lambda *args: pytest.fail("An unproved peer opened the archive comparison."),
    )
    with closing(_database(scope, records)) as database:
        database.connection.execute("UPDATE Name2Id SET is_session='invalid' WHERE rowid=4")
        with pytest.raises(SourceAccountBindingUnavailable, match="exact authenticated peer mapping"):
            projection.prepare_packet(root, scope, database)


@pytest.mark.parametrize("compressed", [False, True])
def test_prepare_packet_projects_native_tables_without_a_compression_column(
    refresh_archive, compressed,
):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    raw = b"Markerless message"
    if compressed:
        zstd = pytest.importorskip("compression.zstd")
        raw = zstd.compress(raw)
    with closing(_database(scope, records)) as database:
        table = projection._table(scope.peer_id)
        database.connection.execute(
            f'ALTER TABLE "{table}" DROP COLUMN WCDB_CT_message_content'
        )
        database.connection.execute(
            f'UPDATE "{table}" SET message_content=? WHERE local_id=3', (raw,),
        )
        packet, counts = projection.prepare_packet(root, scope, database)
    assert counts == {"total": 4, "existing": 2, "excluded": 0}
    message = next(message for message in packet["messages"] if message["local_id"] == 3)
    assert message["text"] == "Markerless message"
    assert message["content_sha256"] == hashlib.sha256(raw).hexdigest()


def test_prepare_packet_keeps_invalid_declared_compression_marker_excluded(refresh_archive):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    excluded = []
    with closing(_database(scope, records)) as database:
        table = projection._table(scope.peer_id)
        database.connection.execute(
            f'UPDATE "{table}" SET WCDB_CT_message_content=NULL WHERE local_id=3'
        )
        _packet, counts = projection.prepare_packet(root, scope, database, on_excluded=excluded.append)
    assert counts == {"total": 4, "existing": 2, "excluded": 1}
    assert [(row["local_id"], row["reason"]) for row in excluded] == [(3, "row_wcdb_decode_failure")]


@pytest.mark.parametrize("broken", [False, True])
def test_scoped_parallel_projection_preserves_packet_order_and_exclusions(refresh_archive, monkeypatch, broken):
    root, _history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    monkeypatch.setattr(projection, "_PROJECTION_BATCH_ROWS", 2)

    class UnavailablePool:
        def submit(self, *_args):
            raise BrokenProcessPool("Synthetic unavailable projection worker.")

    def packet(executor=None):
        with closing(_database(scope, records)) as database:
            table = projection._table(scope.peer_id)
            database.connection.execute(
                f'UPDATE "{table}" SET WCDB_CT_message_content=9 '
                f'WHERE local_id=(SELECT max(local_id) FROM "{table}")'
            )
            excluded = []
            result, counts = projection.prepare_packet(
                root, scope, database, projection_executor=executor, on_excluded=excluded.append,
            )
            return bank._json(result), counts, excluded

    expected = packet()
    if not broken:
        def unexpected_serial_decode(*_args):
            pytest.fail("The runnable synthetic batches must be decoded by the child processes.")

        monkeypatch.setattr(projection, "_project_native_row", unexpected_serial_decode)
    context = nullcontext(UnavailablePool()) if broken else ProcessPoolExecutor(
        max_workers=2, mp_context=get_context("spawn"),
    )
    with context as executor:
        assert packet(executor) == expected
    assert expected[1] == {"total": 4, "existing": 2, "excluded": 1}
    assert expected[2][0]["reason"] == "row_wcdb_decode_failure"


def test_projection_ipc_cost_rejects_large_or_non_scalar_native_fields(monkeypatch):
    monkeypatch.setattr(projection, "_PROJECTION_BATCH_BYTES", 2_048)
    ordinary = {
        "local_id": 1, "server_id": 2, "local_type": 1, "create_time": 3,
        "real_sender_id": 4, "compression_marker": 0, "message_content": "small",
    }
    blob_identifier = {**ordinary, "real_sender_id": b"a" * 5_000}
    names = {4: {"rowid": 4, "user_name": "a" * 5_000, "is_session": 0}}
    assert list(projection._projection_batches([ordinary], {})) == [
        ([ordinary], [projection.MAX_TEXT_BYTES]),
    ]
    assert list(projection._projection_batches([blob_identifier, ordinary], names)) == [
        ([blob_identifier], None), ([ordinary], None),
    ]
    compressed = {**ordinary, "message_content": b"Synthetic frame", "compression_marker": 4}
    inferred = {
        **ordinary,
        "message_content": projection.ZSTD_FRAME_MAGIC + b"Synthetic frame",
        "compression_marker": None,
    }
    monkeypatch.setattr(projection, "get_wcdb_frame_size", lambda _value: 64)
    assert list(projection._projection_batches([compressed], {})) == [([compressed], [64])]
    assert list(projection._projection_batches([inferred], {})) == [([inferred], [64])]
    monkeypatch.setattr(projection, "get_wcdb_frame_size", lambda _value: None)
    assert list(projection._projection_batches([compressed], {})) == [([compressed], None)]


@pytest.mark.parametrize(("cores", "memory", "reserve", "expected"), [
    (18, 64 * 1024**3, False, 16),
    (10, 32 * 1024**3, False, 8),
    (18, 512 * 1024**2, False, 4),
    (2, 4 * 1024**3, False, 1),
    (18, 64 * 1024**3, True, 8),
    (10, 32 * 1024**3, True, 4),
    (18, 512 * 1024**2, True, 4),
    (2, 4 * 1024**3, True, 1),
])
def test_native_projection_pool_scales_with_cpu_and_memory(monkeypatch, cores, memory, reserve, expected):
    resources = projection.discover_compute_resources(logical_cpu_count=cores, memory_bytes=memory)
    monkeypatch.setattr(projection, "discover_compute_resources", lambda: resources)
    monkeypatch.setattr(projection, "account_code_identity", lambda: "parent-generation")

    class Executor:
        def __init__(self, *, max_workers, mp_context, initializer=None, initargs=()):
            self.workers = max_workers
            assert mp_context.get_start_method() == "spawn"
            if reserve:
                initializer(*initargs)
                with monkeypatch.context() as worker:
                    worker.setattr(projection, "account_code_identity", lambda: "changed-worker-generation")
                    with pytest.raises(ValueError, match="another comparison generation"):
                        initializer(*initargs)
            else:
                assert initializer is None and not initargs

        def shutdown(self):
            pass

        def terminate_workers(self):
            pytest.fail("A clean exit should close the worker pool normally.")

    monkeypatch.setattr(projection, "ProcessPoolExecutor", Executor)
    with projection.native_projection_executor(reserve_for_archive_reads=reserve) as (executor, in_flight):
        assert in_flight == expected
        assert (executor.workers if executor else 1) == expected


def test_media_checksum_replay_preserves_an_existing_event_and_its_original_occurrence(
    refresh_archive,
):
    root, history, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)

    def publish(packet, name):
        candidate = history.with_name(name + ".sqlite3")
        receipt = bank.stage_mac_recovery_bank(
            root, [packet], candidate, account_ids=(scope.account_id,),
        )
        bank.publish_mac_recovery_bank(root, candidate, receipt)
        return receipt

    records[2].update(local_type=3, message_content="")
    source_md5 = "d2" * 16
    original_history = history.read_bytes()
    table = projection._table(scope.peer_id)
    with closing(_database(scope, records)) as database:
        database.connection.execute(
            f'ALTER TABLE "{table}" ADD COLUMN packed_info_data BLOB'
        )
        database.connection.execute(
            f'UPDATE "{table}" SET packed_info_data=? WHERE local_id=3',
            (_blob(3, _blob(4, source_md5)),),
        )
        packet, _ = projection.prepare_packet(root, scope, database)
        packet["messages"] = [packet["messages"][0]]
        assert packet["messages"][0]["resource"]["checksum_md5"] == source_md5
        old = deepcopy(packet)
        old["messages"][0]["resource"].pop("checksum_md5")
        publish(old, "original-media-source")
        unretained, counts = projection.prepare_packet(root, scope, database)
        assert [message["local_id"] for message in unretained["messages"]] == [4]
        assert counts == {"total": 4, "existing": 3, "excluded": 0}

    def bank_state(path):
        with closing(sqlite3.connect(path)) as connection:
            connection.row_factory = sqlite3.Row
            return {
                table: [dict(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY 1")]
                for table in ("messages", "event_keys", "occurrences", "gaps", "sources")
            }

    bank_path = history.with_name("macos_recovery.sqlite3")
    before = bank_state(bank_path)
    replay = publish(packet, "same-media-source")
    assert replay["existing"] == 1
    assert replay["added"] == replay["occurrences_added"] == replay["conflicts"] == 0
    assert bank_state(bank_path) == before

    packet["source"]["snapshot_id"] = "second-synthetic-media-snapshot"
    packet["source"]["main_sha256"] = hashlib.sha256(b"second-synthetic-media-main").hexdigest()
    packet["receipt_id"] = "second-synthetic-media-receipt"
    alternate = publish(packet, "second-media-source")
    assert alternate["existing"] == alternate["occurrences_added"] == 1
    assert alternate["added"] == alternate["conflicts"] == 0
    after = bank_state(bank_path)
    assert all(after[table] == before[table] for table in ("messages", "event_keys", "gaps"))
    assert before["occurrences"][0] in after["occurrences"]
    new_occurrence, = [
        row for row in after["occurrences"] if row not in before["occurrences"]
    ]
    assert new_occurrence["canonical_id"] == before["occurrences"][0]["canonical_id"]
    assert json.loads(new_occurrence["proof"])["resource"]["checksum_md5"] == source_md5
    assert history.read_bytes() == original_history
