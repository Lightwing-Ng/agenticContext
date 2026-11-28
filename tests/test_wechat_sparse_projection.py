"""Sparse retries verify every native coordinate before exposing a partial result.

Code version: v1.1.0-codex.0
"""

from collections import Counter
from contextlib import closing
import sqlite3

import pytest

from app.core import wechat_mac_refresh_projection as projection
from app.core import wechat_macos_recovery_bank as bank
from app.core.wechat_mac_refresh_source import RefreshError
from tests import test_wechat_mac_refresh as fixtures


mac_archive = fixtures.mac_archive
refresh_archive = fixtures.refresh_archive


def test_sparse_windows_only_project_requested_rows_and_their_original_anchors(
    refresh_archive, monkeypatch,
):
    root, _, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    rows = [*records, *(
        {**records[2], "local_id": local, "server_id": 200 + local}
        for local in (7, 13, 15, 37, 51)
    )]
    rows[5]["real_sender_id"] = 999
    selected = (3, 13, 37)
    projected = []
    project_row = projection._project_native_row

    def track_row(row, *args, **kwargs):
        projected.append(row["local_id"])
        return project_row(row, *args, **kwargs)

    monkeypatch.setattr(projection, "_project_native_row", track_row)
    monkeypatch.setattr(bank, "MAX_PACKET_MESSAGES", 2)
    counts, excluded, anchors = [], [], []
    with closing(fixtures._database(scope, rows)) as database:
        packets = list(projection.iter_prepare_packets(
            root, scope, database, _selected_local_ids=selected, _anchor_local_ids=(1, 2),
            on_counts=counts.append, on_excluded=excluded.append, on_scope_anchors=anchors.append,
        ))
    assert Counter(projected) == Counter((1, 2, *selected))
    assert [count["total"] for count in counts] == [2, 1]
    assert [row["local_id"] for row in excluded] == [13]
    assert [[row["local_id"] for row in packet["messages"]] for packet in packets] == [[3], [37]]
    assert anchors == [(1, 2)]
    assert len(packets[0]["anchors"]) == 2
    assert packets[0]["anchors"] == packets[1]["anchors"]
    for packet in packets:
        bank._validate_packet(packet, (scope.account_id,))


@pytest.mark.parametrize(("selection", "anchors", "stale_anchor"), [
    ((3, 1000), (1, 2), False),
    ((3, 3), (1, 2), False),
    ((4, 3), (1, 2), False),
    ((3,), (1, 1000), False),
    ((3,), (1, 1), False),
    ((3,), (1, 2, 4), False),
    ((3,), (1, 2), True),
])
def test_sparse_preflight_rejects_the_whole_plan_before_reporting(
    refresh_archive, selection, anchors, stale_anchor,
):
    root, _, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    rows = [dict(row) for row in records]
    if stale_anchor:
        rows[1]["message_content"] = "This native text no longer matches the archive."
    rows[2]["real_sender_id"] = 999
    counts, excluded, observed_anchors, scans, packets = [], [], [], [], []
    with closing(fixtures._database(scope, rows)) as database:
        with pytest.raises(projection.SparseComparisonUnavailable):
            for packet in projection.iter_prepare_packets(
                root, scope, database, _selected_local_ids=selection, _anchor_local_ids=anchors,
                on_counts=counts.append, on_excluded=excluded.append, on_scope_anchors=observed_anchors.append,
                on_rows_scanned=scans.append,
            ):
                packets.append(packet)
    assert not any((counts, excluded, observed_anchors, scans, packets))


def test_sparse_selector_cannot_bypass_the_physical_table_row_limit(refresh_archive, monkeypatch):
    root, _, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    monkeypatch.setattr(projection, "MAX_ARCHIVE_ANCHOR_ROWS", 3)
    with closing(fixtures._database(scope, records)) as database:
        counts = []
        with pytest.raises(RefreshError, match="bounded global row budget"):
            list(projection.iter_prepare_packets(
                root, scope, database, _selected_local_ids=(3,), _anchor_local_ids=(1, 2),
                on_counts=counts.append,
            ))
        assert counts == []


def test_sparse_byte_window_retries_the_overflow_row_without_losing_or_duplicating_it(
    refresh_archive, monkeypatch,
):
    root, _, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    rows = list(records[:2])
    selection = (5, 43, 55)
    for local in (3, 5, 7, 43, 49, 55):
        rows.append({
            **records[2], "local_id": local, "server_id": 200 + local,
            "message_content": f"Large synthetic event {local} " + "x" * 3000,
        })
    monkeypatch.setattr(bank, "MAX_PACKET_BYTES", 12_000)
    counts = []
    with closing(fixtures._database(scope, rows)) as database:
        packets = list(projection.iter_prepare_packets(
            root, scope, database, _selected_local_ids=selection, _anchor_local_ids=(1, 2),
            on_counts=counts.append,
        ))
    assert len(packets) > 1
    assert sum(count["total"] for count in counts) == len(selection)
    assert [row["local_id"] for packet in packets for row in packet["messages"]] == list(selection)
    assert all(len(bank._json(packet).encode()) <= bank.MAX_PACKET_BYTES for packet in packets)


def test_sparse_batches_reserve_the_packed_media_parameter_under_sqlites_bind_limit(refresh_archive):
    root, _, session, records = refresh_archive
    scope = projection.resolve_scope(root, session)
    rows = list(records[:2])
    for local_id in range(3, 16):
        rows.append({**records[2], "local_id": local_id, "server_id": 200 + local_id})
    selected = (3, 5, 7, 9, 11, 15)
    statements, counts = [], []
    with closing(fixtures._database(scope, rows)) as database:
        connection = database.connection
        table = projection._table(scope.peer_id)
        connection.execute(f'ALTER TABLE "{table}" ADD COLUMN packed_info_data BLOB')
        connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 3)
        connection.set_trace_callback(statements.append)
        packets = list(projection.iter_prepare_packets(
            root, scope, database, _selected_local_ids=selected, _anchor_local_ids=(1, 2),
            on_counts=counts.append,
        ))
    media_queries = [
        sql for sql in statements if "packed_info_data" in sql and "WHERE local_id IN (" in sql
    ]
    # One of three bindings bounds packed media, so each payload query can read at most two IDs.
    assert len(media_queries) >= 3
    assert [row["local_id"] for packet in packets for row in packet["messages"]] == list(selected)
    assert sum(count["total"] for count in counts) == len(selected)
