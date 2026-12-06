"""Explicit native text selection preserves legacy projections and source evidence.

Code version: v1.0.0-codex.0
"""

from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime
import hashlib
import json
import sqlite3
import unicodedata

import pytest

from app.core import wechat_resource_detail_index as index
from app.core import wechat_resource_detail_repair as repair
from app.core import wechat_resource_details as details
from app.core import wechat_mac_refresh_projection as projection
from app.core import wechat_macos_recovery_bank as bank
from app.core.wechat_archive import WechatArchiveRepository, _time_fields
from tests import test_wechat_resource_detail_repair as fixtures


mac_archive = fixtures.mac_archive
bank_archive = fixtures.bank_archive
source_binding = fixtures.source_binding
witness = fixtures.witness
fixture = fixtures.fixture
repair_fixture = fixtures.repair_fixture
POLICY = details.NATIVE_LITERAL_POLICY


def _target(fixture, source_binding, *, kind="group", known_sender=False, native_text="Ａ① ﬁ\u00a0！"):
    packet = deepcopy(fixture.packet if kind == "group" else source_binding.packet)
    sender = fixtures.evidence.native.MEMBER if kind == "group" else packet["peer_id"]
    message = fixtures.evidence.native._message(81, 1, raw=native_text, sender=sender)
    if kind == "direct":
        message.update(real_sender_id=5, sender_proof=fixtures.evidence.native._proof(5, sender))
    packet["messages"] = [message]
    with closing(sqlite3.connect(fixture.history)) as connection:
        connection.row_factory = sqlite3.Row
        scope = dict(connection.execute(
            "SELECT * FROM conversations WHERE id=?", (packet["session_id"],),
        ).fetchone())
    row = deepcopy(fixture.row)
    stamp = datetime.fromtimestamp(message["create_time"], UTC).isoformat()
    order, value, label, basis = _time_fields({"sent_at_utc_iso": stamp})
    row.update(
        id=hashlib.sha256(("fts literal " + kind).encode()).hexdigest(),
        conversation_id=scope["id"], ordinal=147,
        sender_id=sender if known_sender else None,
        sender_label="Known label" if known_sender else "Unknown sender", direction="received",
        text=unicodedata.normalize("NFKC", native_text),
        search_text=unicodedata.normalize("NFKC", native_text).casefold(),
        time_sort=order, timestamp_value=value, timestamp_label=label, time_basis=basis,
        quality_flags='["sender_unavailable_in_search_index"]',
    )
    proof = json.loads(row["provenance"])
    proof.pop("resource_reference")
    proof.update(
        record_id=row["id"], message_type=1, text_extraction_kind="plain_text",
        server_id=message["server_id"], unix_timestamp=message["create_time"],
    )
    proof["locator"] = {
        "table": "Chat_" + hashlib.md5(packet["peer_id"].encode(), usedforsecurity=False).hexdigest(),
        "local_id": row["ordinal"], "text_origin": "corroborated_recovery_index",
        "corroboration": [{"database": "fts/fts_message.db", "table": "fts5_message_table_1_content", "row_id": 4}],
    }
    row["provenance"] = json.dumps(proof)
    fixtures._insert(fixture, row)
    return row, scope, packet


def _stage(fixture, row, packet, path, **options):
    return repair.stage_resource_detail_repair(
        fixture.root, path, [packet], indexed=True, policy=POLICY,
        expected_rows={row["id"]: details.row_sha256(row)},
        target_sessions={row["id"]: row["conversation_id"]}, **options,
    )


@pytest.mark.parametrize("kind", ("group", "direct"))
@pytest.mark.parametrize("known_sender", (False, True))
def test_explicit_policy_selects_native_literal_with_exact_sender_and_preserves_archive(
    repair_fixture, source_binding, tmp_path, kind, known_sender,
):
    f = repair_fixture
    row, _scope, packet = _target(f, source_binding, kind=kind, known_sender=known_sender)
    before = fixtures._source_bytes(f)
    report = _stage(f, row, packet, tmp_path / "literal.sqlite3")
    assert report["version"] == repair.INDEX_POLICY_REPORT_VERSION != repair.VERSION
    assert report["rejected"] == {}
    assert report["counts"]["native_texts_selected"] == 1
    assert report["counts"]["fully_equivalent"] == report["counts"]["comparison_equivalent"] == 1
    assert report["counts"]["retained_signature_divergence"] == 0
    assert report["counts"]["authors_filled"] == int(not known_sender)
    with closing(sqlite3.connect(report["candidate"])) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (2,)
    repair.publish_resource_detail_repair(f.root, report, rollback_path=tmp_path / "prior.sqlite3")
    page = WechatArchiveRepository(f.root).query(session=row["conversation_id"], persist_event_cache=False)
    result, = (item for item in page["messages"] if item["id"] == row["id"])
    native = packet["messages"][0]
    assert result["text"] == native["text"] != row["text"]
    assert result["sender_id"] == native["sender_id"]
    assert all(result[key] == row[key] for key in (
        "id", "conversation_id", "ordinal", "direction", "time_sort", "timestamp_value", "time_basis",
    ))
    proof = json.loads(result["provenance"])
    selected = proof.pop("native_fts_literal_details")
    for key in ("original_message_type", *details._TEXT_METADATA_FIELDS):
        proof.pop(key, None)
    proof.update(selected["original_text_metadata"])
    assert proof == json.loads(row["provenance"])
    assert selected["policy"] == POLICY
    assert selected["original_row_sha256"] == details.row_sha256(row)
    assert selected["original_text_sha256"] == hashlib.sha256(row["text"].encode()).hexdigest()
    assert selected["source"] == packet["source"]
    assert selected["sender_proof"] == native["sender_proof"]
    assert result["search_text"].startswith(native["text"].casefold())
    assert row["search_text"] in result["search_text"]
    native_row = dict(zip(details.COLUMNS, bank._row(packet, native)))
    assert bank._event_signature(result) == bank._event_signature(native_row)
    assert projection._comparison_signature(result) == projection._native_comparison_signature(packet, native)
    assert fixtures._source_bytes(f) == before


@pytest.mark.parametrize("change", (
    "text", "script", "sender", "direction", "server", "clock", "timestamp", "type",
    "origin", "fts_table", "fts_row", "source_table", "owner", "session", "sender_proof",
))
def test_native_literal_policy_rejects_missing_or_conflicting_exact_evidence(
    repair_fixture, source_binding, change,
):
    f = repair_fixture
    row, scope, packet = _target(f, source_binding)
    proof = json.loads(row["provenance"])
    if change == "text":
        row["text"] += " changed"
    elif change == "script":
        row["text"] = "时"
        packet["messages"] = [fixtures.evidence.native._message(81, 1, raw="時")]
    elif change == "sender":
        row["sender_id"] = "wxid_conflicting_author"
    elif change == "direction":
        row["direction"] = "sent"
    elif change == "server":
        proof["server_id"] = "999"
    elif change == "clock":
        proof["unix_timestamp"] += 1
    elif change == "timestamp":
        row["timestamp_value"] = "2020-01-01T00:00:00+00:00"
    elif change == "type":
        proof["message_type"] = 49
    elif change == "origin":
        proof["locator"]["text_origin"] = "unverified_index"
    elif change == "fts_table":
        proof["locator"]["corroboration"][0]["table"] = "unverified_table"
    elif change == "fts_row":
        proof["locator"]["corroboration"][0]["row_id"] = True
    elif change == "source_table":
        proof["locator"]["table"] = "Chat_other"
    elif change == "owner":
        scope["account_key"] = "account:wxid_other_viewer"
        scope["partition_id"] = "ios-" + hashlib.md5(b"wxid_other_viewer", usedforsecurity=False).hexdigest()
    elif change == "session":
        packet["session_id"] = "wechat:" + "0" * 64
    elif change == "sender_proof":
        packet["messages"][0]["sender_proof"]["row_sha256"] = "0" * 64
    row["provenance"] = json.dumps(proof)
    with closing(repair._readonly(f.history)) as connection, pytest.raises(ValueError):
        event, = fixtures.evidence.secondary_native_events(packet)
        details.project_resource_details(row, scope, event, connection=connection, policy=POLICY)


def test_policy_supersedes_only_verified_author_only_entry_and_keeps_legacy_hashes(
    repair_fixture, source_binding, tmp_path,
):
    f = repair_fixture
    row, _scope, packet = _target(f, source_binding, native_text="保留，文字？")
    manifest = {
        "expected_rows": {item["id"]: details.row_sha256(item) for item in (f.row, row)},
        "target_sessions": {item["id"]: item["conversation_id"] for item in (f.row, row)},
    }
    old = repair.stage_resource_detail_repair(
        f.root, tmp_path / "v1.sqlite3", [f.packet, packet], indexed=True, **manifest,
    )
    repair.publish_resource_detail_repair(f.root, old, rollback_path=tmp_path / "absent.sqlite3")
    path = f.history.with_name(index.FILENAME)
    original_index = path.read_bytes()
    before = {entry["message_id"]: (entry, digest) for entry, digest, _ in index.indexed_entries(path, index.index_identity(path))}
    assert all("policy" not in entry for entry, _digest in before.values())
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)
    report = _stage(f, row, packet, tmp_path / "v2.sqlite3")
    assert report["changed"] and report["counts"]["superseded"] == 1
    assert report["counts"].get("added", 0) == report["counts"]["authors_filled"] == 0
    rollback = tmp_path / "prior-v1.sqlite3"
    repair.publish_resource_detail_repair(f.root, report, rollback_path=rollback)
    assert rollback.read_bytes() == original_index
    after = {entry["message_id"]: (entry, digest) for entry, digest, _ in index.indexed_entries(path, index.index_identity(path))}
    assert len(after) == len(before) == 2
    assert after[f.row["id"]] == before[f.row["id"]]
    assert after[row["id"]][0]["policy"] == POLICY
    repeated = _stage(f, row, packet, tmp_path / "repeat.sqlite3")
    assert repeated["changed"] is False and repeated["counts"]["existing"] == 1
    assert repair.publish_resource_detail_repair(
        f.root, repeated, rollback_path=tmp_path / "no-repeat-rollback.sqlite3",
    )["unchanged"]
    rollback.replace(path)
    page = WechatArchiveRepository(f.root).query(session=row["conversation_id"], persist_event_cache=False)
    restored, = (item for item in page["messages"] if item["id"] == row["id"])
    assert restored["text"] == row["text"]
    assert details.row_sha256(restored) == before[row["id"]][1]


def test_native_literal_policy_requires_indexed_manifest_and_rejects_json_transport(
    repair_fixture, source_binding, tmp_path,
):
    f = repair_fixture
    row, scope, packet = _target(f, source_binding)
    for options in ({}, {"indexed": True}, {"indexed": True, "expected_rows": {row["id"]: details.row_sha256(row)}}):
        with pytest.raises(ValueError, match="indexed exact-row capture manifest"):
            repair.stage_resource_detail_repair(f.root, tmp_path / "unused.sqlite3", [packet], policy=POLICY, **options)
    with closing(repair._readonly(f.history)) as connection:
        entry = details.make_entry(row, scope, packet, connection=connection, policy=POLICY)
    with pytest.raises(ValueError, match="indexed detail format"):
        details.encode_registry([entry])


@pytest.mark.parametrize("extra_signature", (False, True))
def test_native_metadata_and_direction_are_selected_without_hiding_unrelated_divergence(
    repair_fixture, source_binding, tmp_path, extra_signature,
):
    f = repair_fixture
    row, _scope, packet = _target(f, source_binding)
    proof = json.loads(row["provenance"])
    old_components = [{"kind": "reply_text", "text": row["text"]}]
    proof["text_components"] = old_components
    if extra_signature:
        proof["system_source_ids"] = {"retained_unknown_source": "123"}
    row.update(direction="unknown", search_text=row["search_text"] + "\nRetained search annotation")
    row["provenance"] = json.dumps(proof)
    with closing(sqlite3.connect(f.history)) as connection, connection:
        connection.execute(
            "UPDATE messages SET direction=?,search_text=?,provenance=? WHERE id=?",
            (row["direction"], row["search_text"], row["provenance"], row["id"]),
        )
    report = _stage(f, row, packet, tmp_path / "metadata.sqlite3")
    assert report["counts"]["fully_equivalent"] == int(not extra_signature)
    assert report["counts"]["retained_signature_divergence"] == int(extra_signature)
    repair.publish_resource_detail_repair(f.root, report, rollback_path=tmp_path / "prior.sqlite3")
    page = WechatArchiveRepository(f.root).query(session=row["conversation_id"], persist_event_cache=False)
    result, = (item for item in page["messages"] if item["id"] == row["id"])
    assert result["direction"] == "received"
    assert row["search_text"] in result["search_text"]
    selected = json.loads(result["provenance"])
    assert "text_components" not in selected
    assert selected["native_fts_literal_details"]["original_text_metadata"]["text_components"] == old_components
    assert ("system_source_ids" in selected) is extra_signature


def test_corrupt_legacy_projection_cannot_be_superseded(repair_fixture, source_binding, tmp_path):
    f = repair_fixture
    row, _scope, packet = _target(f, source_binding, native_text="保留，文字？")
    report = repair.stage_resource_detail_repair(
        f.root, tmp_path / "v1.sqlite3", [packet], indexed=True,
        expected_rows={row["id"]: details.row_sha256(row)},
        target_sessions={row["id"]: row["conversation_id"]},
    )
    repair.publish_resource_detail_repair(f.root, report, rollback_path=tmp_path / "absent.sqlite3")
    path = f.history.with_name(index.FILENAME)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE entries SET projected_sha256=?", ("0" * 64,))
    candidate = tmp_path / "must-not-exist.sqlite3"
    with pytest.raises(ValueError, match="no longer yields"):
        _stage(f, row, packet, candidate)
    assert not candidate.exists()


@pytest.mark.parametrize("tamper", ("unknown_policy", "missing_policy_column", "downgraded_schema"))
def test_policy_index_rejects_unknown_or_missing_policy_proof(repair_fixture, source_binding, tmp_path, tamper):
    f = repair_fixture
    row, _scope, packet = _target(f, source_binding)
    report = _stage(f, row, packet, tmp_path / "v2.sqlite3")
    path = report["candidate"]
    with closing(sqlite3.connect(path)) as connection, connection:
        if tamper == "unknown_policy":
            connection.execute("UPDATE entries SET policy='unreviewed_policy'")
        elif tamper == "missing_policy_column":
            connection.execute("ALTER TABLE entries DROP COLUMN policy")
        else:
            connection.execute("PRAGMA user_version=1")
    with pytest.raises(ValueError):
        list(index.indexed_entries(path, index.index_identity(path)))


def test_policy_report_version_follows_retained_index_and_rejects_downgrade_before_writes(
    repair_fixture, source_binding, tmp_path,
):
    f = repair_fixture
    row, _scope, packet = _target(f, source_binding)
    report = _stage(f, row, packet, tmp_path / "v2.sqlite3")
    target = f.history.with_name(index.FILENAME)
    rollback = tmp_path / "must-not-create.sqlite3"
    with pytest.raises(ValueError, match="report version differs"):
        repair.publish_resource_detail_repair(
            f.root, {**report, "version": repair.VERSION}, rollback_path=rollback,
        )
    assert not target.exists() and not rollback.exists()
    repair.publish_resource_detail_repair(f.root, report, rollback_path=tmp_path / "absent.sqlite3")
    prior = target.read_bytes()
    retained = repair.stage_resource_detail_repair(
        f.root, tmp_path / "retained-policy.sqlite3", [f.packet], indexed=True,
    )
    assert "policy" not in retained
    assert retained["version"] == repair.INDEX_POLICY_REPORT_VERSION
    assert retained["counts"]["added"] == 1
    with pytest.raises(ValueError, match="report version differs"):
        repair.publish_resource_detail_repair(
            f.root, {**retained, "version": repair.VERSION}, rollback_path=rollback,
        )
    assert target.read_bytes() == prior and not rollback.exists()
    repair.publish_resource_detail_repair(f.root, retained, rollback_path=tmp_path / "v2-rollback.sqlite3")
    assert (tmp_path / "v2-rollback.sqlite3").read_bytes() == prior


def test_legacy_report_requires_legacy_candidate_schema(repair_fixture, tmp_path):
    f = repair_fixture
    legacy = repair.stage_resource_detail_repair(f.root, tmp_path / "v1.sqlite3", [f.packet], indexed=True)
    assert legacy["version"] == repair.VERSION
    rollback = tmp_path / "must-not-create.sqlite3"
    with pytest.raises(ValueError, match="report version differs"):
        repair.publish_resource_detail_repair(
            f.root, {**legacy, "version": repair.INDEX_POLICY_REPORT_VERSION}, rollback_path=rollback,
        )
    assert not f.history.with_name(index.FILENAME).exists() and not rollback.exists()
