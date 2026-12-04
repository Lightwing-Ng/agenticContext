"""Exercise scoped Mac video evidence without personal data or native keys.

Code version: v1.1.0-codex.0
"""

from contextlib import contextmanager
from dataclasses import replace
import sqlite3
from types import SimpleNamespace

import pytest

from app.core import wechat_video_media_evidence as video_evidence
from app.core.wechat_mac_refresh_projection import ConversationScope, _table, prepare_source_context
from app.core.wechat_mac_refresh_source import AuthenticatedDatabase, _source_receipt
from app.core.wechat_video_media_evidence import UNRESOLVED_NATIVE_SENDER, iter_video_media_evidence


OWNER = "wxid_synthetic_owner"
PERSON = "wxid_synthetic_member"
OTHER = "wxid_synthetic_other"
ROOM = "100010001@chatroom"
SCOPE = ConversationScope("synthetic-group", OWNER, ROOM, "group")


@contextmanager
def video_shard(owner=OWNER):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE Name2Id(user_name TEXT,is_session INTEGER)")
    db.executemany("INSERT INTO Name2Id VALUES (?,?)", (
        (owner, 1), (ROOM, 1), (PERSON, 0), (OTHER, 0), ("", 0)
    ))
    db.execute(f'''CREATE TABLE "{_table(ROOM)}" (
        local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER,
        create_time INTEGER, real_sender_id INTEGER, message_content,
        WCDB_CT_message_content INTEGER
    )''')
    reference = SimpleNamespace(account_id=owner, relative_path="db_storage/message/message_0.db")
    source = _source_receipt(reference, "a" * 64, "b" * 64, {
        "encrypted_pages_authenticated": True, "output_page_count": 3,
        "authenticated_output_page_count": 3, "lock_byte_page_count": 0,
    })
    database = AuthenticatedDatabase(db, source, owner + "_abcd", False)
    try:
        yield database
    finally:
        database.close()


@pytest.fixture
def shard():
    with video_shard() as database:
        yield database


def _video(account):
    return f'<msg><videomsg fromusername="{account}"/></msg>'


def _row(shard, local, kind, epoch, sender, body, *, server=None, marker=0):
    shard.connection.execute(
        f'INSERT INTO "{_table(ROOM)}" VALUES (?,?,?,?,?,?,?)',
        (local, server if server is not None else local + 1000, kind, epoch, sender, body, marker),
    )


def test_yields_missing_matching_and_conflicting_native_authors(shard):
    _row(shard, 1, 1, 90, 3, PERSON + ":\nA plain text witness.")
    _row(shard, 2, 43, 96, 5, _video(PERSON))
    _row(shard, 3, 43, 98, 3, _video(PERSON))
    _row(shard, 4, 43, 100, 4, _video(PERSON))
    _row(shard, 5, 43, 102, 5, _video(OTHER), server=1002)
    records = list(iter_video_media_evidence(shard, SCOPE))
    assert [(r["media_account_id"], r["native_sender_id"], r["nearby_sender_agrees"])
            for r in records] == [
        (PERSON, "", True), (PERSON, PERSON, False), (PERSON, OTHER, False), (OTHER, "", False)
    ]
    assert records[0] == {
        "account_id": OWNER, "peer_id": ROOM, "server_id": "1002", "message_type": 43,
        "unix_timestamp": 96, "media_account_id": PERSON, "native_sender_id": "",
        "nearby_sender_agrees": True,
        "source": {
            **{field: shard.source[field] for field in (
                "source_id", "snapshot_id", "database_relative_path", "main_sha256", "wal_sha256"
            )},
            "local_id": 2,
        },
    }


@pytest.mark.parametrize("extra", [
    (3, 43, 90, 4, "<msg/>"),       # Another row at the predecessor timestamp.
    (3, 1, 96, 3, "simultaneous"),  # Another row at the video's timestamp.
    (3, 47, 94, 3, "sticker"),      # An intervening event.
    (3, 1, 94, 4, "other member"),
])
def test_ties_and_intervening_events_do_not_support_attribution(shard, extra):
    _row(shard, 11, 1, 90, 3, "Witness with a later local ID.")
    _row(shard, 2, 43, 96, 5, _video(PERSON))
    _row(shard, *extra)
    record, = (r for r in iter_video_media_evidence(shard, SCOPE) if r["server_id"] == "1002")
    assert not record["nearby_sender_agrees"]


@pytest.mark.parametrize("epoch,body,server", [
    (65, "too early", 101), (95, "  ", 101), (95, "same event", 1002),
    (95, b"\xff", 101), (95, "missing ID", 0),
])
def test_limited_verified_plain_text_witness(shard, epoch, body, server):
    _row(shard, 1, 1, epoch, 3, body, server=server)
    _row(shard, 2, 43, 96, 5, _video(PERSON))
    record, = iter_video_media_evidence(shard, SCOPE)
    assert not record["nearby_sender_agrees"]


def test_duplicate_native_name_is_not_a_unique_mapping(shard):
    _row(shard, 1, 1, 90, 3, "text")
    _row(shard, 2, 43, 96, 3, _video(PERSON))
    shard.connection.execute("INSERT INTO Name2Id VALUES (?,1)", (PERSON,))
    record, = iter_video_media_evidence(shard, SCOPE)
    assert (record["native_sender_id"], record["nearby_sender_agrees"]) == (
        UNRESOLVED_NATIVE_SENDER, False
    )


def test_native_only_and_broken_references_can_veto_other_observations(shard):
    shard.connection.execute("INSERT INTO Name2Id VALUES (?,1)", ("outside@openim",))
    _row(shard, 1, 43, 90, 6, "<msg/>")
    _row(shard, 2, 1, 94, 3, "a possible neighbor")
    _row(shard, 3, 43, 95, 9999, _video(PERSON))
    known, broken = iter_video_media_evidence(shard, SCOPE)
    assert (known["native_sender_id"], known["media_account_id"]) == ("outside@openim", "")
    assert (broken["native_sender_id"], broken["nearby_sender_agrees"]) == (
        UNRESOLVED_NATIVE_SENDER, False
    )


def test_rejects_untyped_nested_and_nonpersonal_media_fields(shard):
    bad = (
        (1, _video(PERSON)),
        (43, "<app>" + _video(PERSON) + "</app>"),
        (43, f'<msg><nested><videomsg fromusername="{PERSON}"/></nested></msg>'),
        (43, "<msg>" + _video(PERSON)[5:-6] * 2 + "</msg>"),
        (43, "<!DOCTYPE msg>" + _video(PERSON)),
        (43, _video("wxid_unknwn_1")),
        (43, _video(ROOM)),
        (43, _video("gh_official")),
        (43, b"\xff"),
        (43, _video(PERSON) + " " * (256 * 1024)),
    )
    for i, (kind, body) in enumerate(bad, 1):
        _row(shard, i, kind, i, 5, body)
    assert list(iter_video_media_evidence(shard, SCOPE)) == []


def test_strict_compressed_video_and_no_new_identity_from_unknown_markers(shard):
    zstd = pytest.importorskip("compression.zstd")
    _row(shard, 1, 43, 90, 5, zstd.compress(_video(PERSON).encode()), marker=4)
    _row(shard, 2, 43, 95, 5, _video(OTHER), marker=99)
    record, = iter_video_media_evidence(shard, SCOPE)
    assert record["media_account_id"] == PERSON


def test_markerless_frame_can_use_compatible_decoder(shard, monkeypatch):
    zstd = pytest.importorskip("compression.zstd")
    table = _table(ROOM)
    shard.connection.execute(f'ALTER TABLE "{table}" DROP COLUMN WCDB_CT_message_content')
    shard.connection.execute(
        f'INSERT INTO "{table}" VALUES (1,1001,43,90,5,?)', (zstd.compress(_video(PERSON).encode()),)
    )

    def missing_backend(_value):
        raise video_evidence.WCDBBackendUnavailableError()

    monkeypatch.setattr(video_evidence, "infer_wcdb_compression_marker", missing_backend)
    record, = iter_video_media_evidence(shard, SCOPE)
    assert record["media_account_id"] == PERSON


def test_conflicting_same_event_observations_survive_collection(shard):
    _row(shard, 1, 1, 89, 3, "preceding text")
    _row(shard, 2, 43, 90, 5, _video(PERSON))
    _row(shard, 3, 43, 90, 5, _video(OTHER), server=1002)
    rows = list(iter_video_media_evidence(shard, SCOPE))
    assert [(r["server_id"], r["nearby_sender_agrees"], r["media_account_id"]) for r in rows] == [
        ("1002", False, PERSON), ("1002", False, OTHER)
    ]


def test_rejects_cross_scope_and_changed_snapshots(shard):
    _row(shard, 1, 43, 90, 5, _video(PERSON))
    assert list(iter_video_media_evidence(shard, replace(SCOPE, kind="direct"))) == []
    assert list(iter_video_media_evidence(shard, replace(SCOPE, peer_id="absent@chatroom"))) == []
    with pytest.raises(ValueError):
        list(iter_video_media_evidence(shard, replace(SCOPE, account_id=OTHER)))
    context = prepare_source_context(OWNER, shard)
    _row(shard, 2, 1, 95, 4, "late change")
    with pytest.raises(ValueError, match="context changed"):
        list(iter_video_media_evidence(shard, SCOPE, context=context))
    for key, value in (("snapshot_id", "bogus"), ("authenticated_pages", False)):
        with pytest.raises(ValueError):
            list(iter_video_media_evidence(replace(shard, source={**shard.source, key: value}), SCOPE))
