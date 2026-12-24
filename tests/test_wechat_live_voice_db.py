"""Check voice binding against isolated, authenticated-snapshot test doubles.

Code version: v1.0.0-codex.0
"""

from dataclasses import replace
import sqlite3
from threading import Event
from types import SimpleNamespace

import pytest

from app.core import wechat_live_voice_db as voice
from app.core.wechat_mac_refresh_source import AuthenticatedDatabase, KeyReference, _source_receipt
from tests.test_wechat_live_voice import AMR, NOW, OWNER, PEER, SILK, _md5


SERVER = 8_200_000_000_000_000_001
FIRST = (1, NOW, 7, SERVER, SILK, 0)
SECOND = (2, NOW + 1, 8, SERVER + 1, AMR, None)
REQUEST = dict(peer_id=PEER, server_id=str(SERVER), local_id=7, unix_timestamp=NOW)
OTHER = dict(
    peer_id="other", server_id=str(SERVER + 1), local_id=8, unix_timestamp=NOW + 1,
    checksum_md5=_md5(AMR).upper(), byte_size=len(AMR),
)


@pytest.fixture
def batch(tmp_path, monkeypatch):
    native = tmp_path / (OWNER + "_abcd")
    state = SimpleNamespace(
        stop=Event(), native=native, shards=[], refs=[], reads=[], queries=[], requests={"a": REQUEST},
    )

    def add(*rows):
        relative = f"db_storage/message/media_{len(state.refs)}.db"
        ref = KeyReference(OWNER, native.name, relative, native / relative)
        state.refs.append(ref)
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE Name2Id(user_name TEXT COLLATE NOCASE)")
        db.executemany("INSERT INTO Name2Id VALUES (?)", [(PEER,), ("other",)])
        db.execute("CREATE TABLE VoiceInfo(chat_name_id,create_time,local_id,svr_id,voice_data,data_index)")
        db.executemany("INSERT INTO VoiceInfo VALUES (?,?,?,?,?,?)", rows)
        db.commit()
        source = _source_receipt(ref, "1" * 64, "2" * 64, dict(
            encrypted_pages_authenticated=True, output_page_count=3, authenticated_output_page_count=3,
            lock_byte_page_count=0,
        ))
        snapshot = AuthenticatedDatabase(db, source, native.name, False, "none")
        state.shards.append(snapshot)
        return snapshot

    def references(owner, *, account_directory, load_keys, media):
        assert owner == OWNER and account_directory == native.name and load_keys and media
        return state.refs

    def read(ref, *, check_cancel):
        check_cancel()
        state.reads.append(ref)
        snapshot = state.shards[state.refs.index(ref)]
        if isinstance(snapshot, Exception):
            raise snapshot
        snapshot.connection.execute("PRAGMA query_only=ON")
        snapshot.connection.set_trace_callback(state.queries.append)
        return snapshot

    registry = SimpleNamespace(native_root=tmp_path, references=references)
    monkeypatch.setattr(voice, "KeyRegistry", lambda: registry)
    monkeypatch.setattr(voice, "read_database_with_retry", read)
    state.add = add
    state.load = lambda: voice.load_voice_batch(OWNER, state.native, state.requests, state.stop)
    yield state
    for snapshot in state.shards:
        if isinstance(snapshot, AuthenticatedDatabase):
            snapshot.close()


def test_batch_resolves_without_digest_and_checks_optional_evidence_once_per_shard(batch):
    batch.add(FIRST)
    batch.add(SECOND)
    batch.requests = {"a": REQUEST, "b": OTHER}
    assert batch.load() == {"a": SILK, "b": AMR}
    assert batch.reads == batch.refs
    assert len([q for q in batch.queries if "FROM main.VoiceInfo" in q]) == 2
    for snapshot in batch.shards:
        with pytest.raises(sqlite3.ProgrammingError):
            snapshot.connection.execute("SELECT 1")


@pytest.mark.parametrize("index", [0, "0", None])
def test_single_complete_voice_record_can_have_an_empty_or_zero_index(batch, index):
    batch.add((*FIRST[:-1], index))
    assert batch.load() == {"a": SILK}


@pytest.mark.parametrize("change", [
    {"peer_id": PEER.upper()}, {"local_id": 8}, {"unix_timestamp": NOW + 1},
    {"server_id": str(SERVER + 1)}, {"byte_size": len(SILK) + 1}, {"checksum_md5": _md5(AMR)},
])
def test_disagreement_only_blocks_the_affected_voice(batch, change):
    batch.add(FIRST, SECOND)
    batch.requests = {"a": {**REQUEST, **change}}
    if "server_id" not in change:
        batch.requests["b"] = OTHER
    assert batch.load() == ({"b": AMR} if "b" in batch.requests else {})


@pytest.mark.parametrize("change", [
    {"account_id": OWNER + "x"}, {"peer_id": ""}, {"local_id": True}, {"unix_timestamp": 0},
    {"kind": "image"}, {"variant": "thumbnail"}, {"voice_lookup_blocked": True},
    {"server_id": 123}, {"server_id": "0"}, {"server_id": str(2**63)}, {"server_id": "+1"},
    {"byte_size": 0}, {"byte_size": True}, {"checksum_md5": "invalid"},
])
def test_invalid_request_does_not_open_sources(batch, change):
    batch.add(FIRST)
    batch.requests = {"a": {**REQUEST, **change}}
    assert batch.load() == {} and not batch.reads


@pytest.mark.parametrize(("column", "value"), [
    (0, 2), (0, 999), (1, NOW + 1), (2, 8), (3, SERVER - 1), (4, None), (4, "text"),
    (4, SILK[:-1]), (4, b"unsupported"), (5, 1), (5, "1"), (5, 0.0),
])
def test_orphans_mismatches_fragments_and_invalid_frames_are_rejected(batch, column, value):
    row = list(FIRST)
    row[column] = value
    batch.add(row)
    assert batch.load() == {}


@pytest.mark.parametrize("other", [
    FIRST, (2, *FIRST[1:]), (*FIRST[:4], AMR, 0), (*FIRST[:-1], 1),
])
@pytest.mark.parametrize("split", [True, False])
def test_even_a_malformed_second_claim_invalidates_the_match(batch, other, split):
    if split:
        batch.add(other)
        batch.add(FIRST, SECOND)
    else:
        batch.add(FIRST, SECOND, other)
    batch.requests = {"a": REQUEST, "b": OTHER}
    assert batch.load() == {"b": AMR}


def test_duplicate_claims_in_live_batch_are_not_resolved(batch):
    batch.add(FIRST, SECOND)
    batch.requests = {"a": REQUEST, "duplicate": REQUEST, "b": OTHER}
    assert batch.load() == {"b": AMR}


@pytest.mark.parametrize("change", [
    dict(integrity_check="failed"), dict(authenticated_pages=False), dict(authenticated_page_count=2),
    dict(database_relative_path="db_storage/message/media_9.db"), dict(source_id="macos-other"),
    dict(snapshot_id="unrelated"),
])
def test_unverified_shard_cannot_be_used_to_rule_out_a_second_candidate(batch, change):
    batch.add(FIRST)
    batch.add().source.update(change)
    assert batch.load() == {}


def test_authenticated_content_can_include_a_sqlite_lock_byte_page(batch):
    snapshot = batch.add(FIRST)
    snapshot.source.update(
        authenticated_pages=False, page_count=262_145, authenticated_page_count=262_144,
        authenticated_content_pages=True, lock_byte_page_count=1,
    )
    assert batch.load() == {"a": SILK}


@pytest.mark.parametrize("tail", ["stale_salt_tail", "zero_preallocation"])
def test_authenticated_committed_prefix_can_yield_positive_voice_evidence(batch, tail):
    snapshot = batch.add(FIRST)
    snapshot.partial = True
    snapshot.wal_tail_status = tail
    batch.requests = {"a": REQUEST, "b": OTHER}
    assert batch.load() == {"a": SILK}


@pytest.mark.parametrize("case", ["wrong_account", "incomplete_frame", "schema", "view", "missing"])
def test_any_unsupported_or_unavailable_shard_cancels_the_batch(batch, case):
    batch.add(FIRST)
    if case == "missing":
        batch.add().close()
        batch.shards[-1] = OSError("unavailable")
    else:
        last = batch.add()
        if case == "wrong_account":
            last.account_directory = OWNER + "_1234"
        elif case == "incomplete_frame":
            last.partial = True
            last.wal_tail_status = case
        else:
            last.connection.execute("ALTER TABLE VoiceInfo RENAME TO old")
            if case == "view":
                last.connection.execute("CREATE VIEW VoiceInfo AS SELECT * FROM old")
    assert batch.load() == {}


@pytest.mark.parametrize("change", [
    dict(account_id="other"), dict(account_directory=OWNER + "_ffff"),
    dict(relative_path="db_storage/message/message_1.db"), dict(relative_path="../media_0.db"),
])
def test_reference_must_identify_the_exact_native_account_and_media_file(batch, change):
    batch.add(FIRST)
    batch.refs[0] = replace(batch.refs[0], **change)
    assert batch.load() == {} and not batch.reads


def test_no_registered_database_or_unbound_native_path_never_opens_a_snapshot(batch):
    assert batch.load() == {}
    batch.add(FIRST)
    batch.native = batch.native.parent / "other" / batch.native.name
    assert batch.load() == {} and not batch.reads


def test_cancelled_or_oversized_batch_is_rejected_before_loading_any_shard(batch):
    batch.add(FIRST)
    batch.requests = {str(i): dict(REQUEST, server_id=str(SERVER + i)) for i in range(voice._MAX_REQUESTS + 1)}
    assert batch.load() == {} and not batch.reads
    batch.stop.set()
    batch.requests = {"a": REQUEST}
    assert batch.load() == {} and not batch.reads


def test_oversized_blob_is_never_returned_even_without_an_expected_length(batch, monkeypatch):
    batch.add(FIRST)
    monkeypatch.setattr(voice, "_MAX_VOICE", len(SILK) - 1)
    assert batch.load() == {}


def test_cancel_mid_batch_closes_snapshot_and_discards_unverified_partial_results(batch, monkeypatch):
    batch.add(FIRST)
    batch.add(SECOND)
    batch.requests = {"a": REQUEST, "b": OTHER}
    read = voice.read_database_with_retry

    def stop_during_second(ref, *, check_cancel):
        db = read(ref, check_cancel=check_cancel)
        if ref == batch.refs[1]:
            batch.stop.set()
        return db

    monkeypatch.setattr(voice, "read_database_with_retry", stop_during_second)
    assert batch.load() == {}
    with pytest.raises(sqlite3.ProgrammingError):
        batch.shards[1].connection.execute("SELECT 1")


def test_batch_memory_budget_does_not_allow_partial_output(batch, monkeypatch):
    batch.add(FIRST, SECOND)
    batch.requests = {"a": REQUEST, "b": OTHER}
    monkeypatch.setattr(voice, "_MAX_BATCH_BYTES", len(SILK) + len(AMR) - 1)
    assert batch.load() == {}
