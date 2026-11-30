"""A warm account refresh can revalidate cross-conversation witnesses from its signed receipt.

Code version: v1.2.1-codex.0
"""

from contextlib import closing
from dataclasses import replace
import hashlib
import hmac
import json
import sqlite3
from types import SimpleNamespace

import pytest

from app.core import wechat_account_checkpoints as checkpoints
from app.core import wechat_global_refresh as preparation
from app.core import wechat_mac_refresh as service
from app.core import wechat_mac_refresh_projection as projection
from tests import test_wechat_account_checkpoints as account_fixtures
from tests import test_wechat_global_refresh as fixtures


mac_archive = account_fixtures.mac_archive
refresh_archive = account_fixtures.refresh_archive
OWNER = account_fixtures.OWNER


@pytest.fixture
def warm_account(refresh_archive, tmp_path, monkeypatch):
    root, history, first, second, target, native = fixtures._learning_source(refresh_archive)
    path = tmp_path / "synthetic-native.sqlite3"
    with closing(native), closing(sqlite3.connect(path)) as destination:
        second_table = projection._table(second.peer_id)
        native.connection.execute(f'UPDATE "{second_table}" SET real_sender_id=4 WHERE local_id=1')
        target_table = projection._table(target.peer_id)
        conflicting_server = refresh_archive[3][0]["server_id"]
        # The two donor conversations match their own history. The third always has one
        # competing row and cannot supply either of its own account-binding anchors.
        native.connection.execute(
            f'INSERT INTO "{target_table}" SELECT 5,?,local_type,create_time,real_sender_id,'
            f'?,WCDB_CT_message_content FROM "{target_table}" WHERE local_id=3',
            (conflicting_server, "Competing native observation"),
        )
        native.connection.commit()
        native.connection.backup(destination)

    def read(reference, **_options):
        connection = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        connection.row_factory = sqlite3.Row
        return replace(native, connection=connection, source={
            **native.source, "database_relative_path": reference.relative_path,
        })

    registry = fixtures.Registry(tmp_path)
    monkeypatch.setattr(service, "sys", SimpleNamespace(version_info=(3, 14)))
    monkeypatch.setattr(preparation, "read_database", read)
    inventory = preparation.inventory_global_refresh(root, registry, account_id=OWNER)
    # Exercise warm binding immediately after both donor conversations are reused.
    inventory = replace(inventory, scopes=(first, second, target))
    monkeypatch.setattr(preparation, "inventory_global_refresh", lambda *_args, **_kwargs: inventory)
    cold = account_fixtures._launch(root, registry)
    assert cold["state"] == "succeeded", cold
    assert cold["conflicts"] == 1 and cold["added"] > 0
    receipt = checkpoints.AccountCheckpoints.open(inventory, OWNER)
    payload = checkpoints.cache._decode_snapshot(receipt.path.read_bytes(), receipt.key)
    donors, = payload["scopes"].values()
    assert set(donors) == {first.session_id, second.session_id}
    return SimpleNamespace(
        root=root, history=history, registry=registry, first=first, second=second, target=target,
        receipt=receipt, payload=payload, donors=donors,
    )


@pytest.mark.parametrize("format_case", (
    "current", "legacy", "incorrect_server", "legacy_incorrect_archive",
    "legacy_wrong_direction",
))
def test_repeat_binds_an_unresolved_chat_only_with_matching_receipt_coordinates(
    warm_account, monkeypatch, format_case,
):
    case = warm_account
    fields = {"peer_id", "direction", "table", "local_id", "archive_message_id", "server_id"}
    witnesses = [item for row in case.donors.values() for item in row[1]]
    assert {item["peer_id"] for item in witnesses} == {case.first.peer_id, case.second.peer_id}
    with closing(sqlite3.connect(case.history.as_uri() + "?mode=ro&immutable=1", uri=True)) as history:
        for item in witnesses:
            assert item.keys() == fields
            proof, = history.execute(
                "SELECT provenance FROM messages WHERE id=?", (item["archive_message_id"],),
            ).fetchone()
            assert item["server_id"] == str(json.loads(proof)["server_id"])
    sent, = (item for item in witnesses if item["direction"] == "sent")
    if format_case.startswith("legacy"):
        for item in witnesses:
            del item["server_id"]
    if format_case == "incorrect_server":
        sent["server_id"] = "987654321"
    elif format_case == "legacy_incorrect_archive":
        other = next(item for item in witnesses if item["peer_id"] == sent["peer_id"] and item is not sent)
        sent["archive_message_id"] = other["archive_message_id"]
    elif format_case == "legacy_wrong_direction":
        sent["direction"] = "received"
    if format_case != "current":
        encoded = checkpoints.cache._json(case.payload)
        signature = hmac.new(case.receipt.key, encoded, hashlib.sha256).hexdigest().encode("ascii")
        case.receipt.path.write_bytes(checkpoints.cache._MAGIC + signature + b"\n" + encoded)

    # Exclude the independent source of cold-run bank proofs so that a warm binding
    # can only use restored or freshly revalidated witnesses from these conversations.
    monkeypatch.setattr(projection, "_stored_witnesses", lambda *_args: [])
    bindings = []
    compared = []
    original_binding = projection._global_binding
    original_packets = preparation.iter_prepare_packets

    def bind(*args, **kwargs):
        result = original_binding(*args, **kwargs)
        if args[3] == case.target:
            bindings.append(result)
        return result

    def compare(*args, **kwargs):
        compared.append(args[1].session_id)
        yield from original_packets(*args, **kwargs)

    monkeypatch.setattr(projection, "_global_binding", bind)
    monkeypatch.setattr(preparation, "iter_prepare_packets", compare)
    warm = account_fixtures._launch(case.root, case.registry)
    assert warm["state"] == "succeeded", warm
    assert warm["added"] == 0
    if format_case in {"legacy_incorrect_archive", "legacy_wrong_direction"}:
        # Invalid stored coordinates must trigger a full comparison of the affected donor.
        # That comparison learns the correct native witness and recovers the target safely.
        assert warm["reused_scope_sources"] == 1
        assert set(compared) == {case.first.session_id, case.target.session_id}
    else:
        assert warm["reused_scope_sources"] == 2
        assert set(compared) == {case.target.session_id}
    if format_case == "incorrect_server":
        assert bindings == []
        assert warm["partial"] and warm["skipped_scope_sources"] == 1
        assert warm["scope_issue_reasons"]["scope_account_binding_unavailable"] == 1
    else:
        assert len(bindings) == 1
        anchors = bindings[0]["anchors"]
        assert {item["peer_id"] for item in anchors} == {case.first.peer_id, case.second.peer_id}
        assert any(item["direction"] == "sent" for item in anchors)
        assert warm["conflicts"] == 1 and warm["skipped_scope_sources"] == 0
        renewed = checkpoints.cache._decode_snapshot(case.receipt.path.read_bytes(), case.receipt.key)
        renewed_donors, = renewed["scopes"].values()
        assert all(
            item.keys() == fields
            for row in renewed_donors.values() for item in row[1]
        )


@pytest.mark.parametrize("include_complete_anchor", (False, True))
def test_binding_prefers_the_complete_anchor_over_a_competing_legacy_coordinate(
    warm_account, monkeypatch, include_complete_anchor,
):
    case = warm_account
    with (
        closing(preparation.read_database(case.registry.values[0])) as native,
        closing(sqlite3.connect(case.history.as_uri() + "?mode=ro&immutable=1", uri=True)) as history,
    ):
        ctx = projection.prepare_source_context(OWNER, native)
        history.row_factory = sqlite3.Row
        source = {
            **native.source, "table": projection._table(case.target.peer_id),
            "account_directory": native.account_directory,
        }
        stored = projection._stored_witnesses(
            case.root, case.target, source, native.account_directory, lambda: None,
        )
        sent = next(item for item in stored if item["direction"] == "sent")
        received = next(item for item in stored if item["peer_id"] != sent["peer_id"])
        assert received["direction"] == "received"
        legacy = {key: received[key] for key in ("table", "local_id", "archive_message_id", "peer_id")}
        legacy["direction"] = "sent"
        monkeypatch.setattr(
            projection, "_stored_witnesses", lambda *_args: [received] if include_complete_anchor else [],
        )
        args = (
            case.root, native.connection, history, case.target, source, native.account_directory,
            ctx.names, ctx.peer_rows, ctx.tables, lambda: None,
        )
        if include_complete_anchor:
            result = projection._global_binding(*args, learned_witnesses=(sent, legacy))
            assert result["anchors"] == [sent, received]
        else:
            with pytest.raises(projection.SourceAccountBindingUnavailable):
                projection._global_binding(*args, learned_witnesses=(sent, legacy))


@pytest.mark.parametrize(("extra", "valid"), [
    ({}, True),
    ({"server_id": "103"}, True),
    ({"server_id": str(2**63 - 1)}, True),
    ({"server_id": None}, False),
    ({"server_id": 103}, False),
    ({"server_id": "0103"}, False),
    ({"server_id": "0"}, False),
    ({"server_id": str(2**63)}, False),
    ({"serverId": "103"}, False),
])
def test_compact_witness_requires_an_absent_or_canonical_server_id(extra, valid):
    peer = "wxid_synthetic_witness"
    scope = projection.ConversationScope("wechat:" + "e" * 64, OWNER, peer, "direct")
    coordinate = {
        "peer_id": peer, "table": projection._table(peer), "direction": "received",
        "local_id": 3, "archive_message_id": "a" * 64, **extra,
    }
    assert projection.valid_witness_coordinate(coordinate) is valid
    assert projection.valid_witness_coordinate(coordinate, compact=True) is valid
    assert checkpoints.AccountCheckpoints._valid_witnesses([coordinate], scope) is valid
