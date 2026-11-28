"""Account checkpoints can bridge a prior ctime change using the published bank's exact bytes.

Code version: v1.2.2-codex.0
"""

from copy import deepcopy
import hashlib
import hmac
import os
import stat
from types import SimpleNamespace

import pytest

from app.core import wechat_account_checkpoints as checkpoints
from app.core import wechat_global_refresh as preparation
from app.core import wechat_mac_refresh as service
from app.core import wechat_mac_refresh_projection as projection
from app.core import wechat_macos_recovery_bank as bank
from app.core.wechat_mac_refresh_source import RefreshIssue, RefreshNotice
from tests import test_wechat_account_checkpoints as account_fixtures
from tests import test_wechat_candidate_storage_rebind as storage_fixtures
from tests import test_wechat_global_refresh as global_fixtures


mac_archive = account_fixtures.mac_archive
refresh_archive = account_fixtures.refresh_archive
OWNER = account_fixtures.OWNER


@pytest.fixture
def published_account(refresh_archive, tmp_path, monkeypatch):
    root, history, session, rows = refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = global_fixtures.Registry(tmp_path)
    monkeypatch.setattr(service, "sys", SimpleNamespace(version_info=(3, 14)))

    def read(reference, **_options):
        database = global_fixtures.refresh_fixtures._database(scope, rows)
        database.source["database_relative_path"] = reference.relative_path
        return database

    monkeypatch.setattr(preparation, "read_database", read)
    first = account_fixtures._launch(root, registry)
    assert (first["state"], first["added"], first["checked"]) == ("succeeded", 2, len(rows))
    path = bank.mac_recovery_bank_path(root)
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    inventory = preparation.inventory_global_refresh(root, registry, account_id=OWNER)
    receipt = checkpoints.AccountCheckpoints.open(inventory, OWNER)
    encoded = receipt.path.read_bytes()
    payload = checkpoints.cache._decode_snapshot(encoded, receipt.key)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert payload["bank_sha256"] == digest
    source, = payload["scopes"]
    return SimpleNamespace(
        root=root, history=history, scope=scope, rows=rows, registry=registry, inventory=inventory,
        bank=path, digest=digest, receipt=receipt, payload=payload, source=source, row_count=len(rows),
    )


def _write_signed_fixture(receipt, payload):
    encoded = checkpoints.cache._json(payload)
    signature = hmac.new(receipt.key, encoded, hashlib.sha256).hexdigest().encode("ascii")
    receipt.path.write_bytes(checkpoints.cache._MAGIC + signature + b"\n" + encoded)


@pytest.mark.parametrize("change_ctime", (False, True))
def test_legacy_receipt_can_only_be_used_with_its_exact_bank_identity(published_account, change_ctime):
    case = published_account
    payload = dict(case.payload)
    del payload["bank_sha256"]
    _write_signed_fixture(case.receipt, payload)
    if change_ctime:
        storage_fixtures._ctime_only(case.bank)
    second = account_fixtures._launch(case.root, case.registry)
    assert second["state"] == "succeeded", second
    assert second["added"] == 0
    assert second["reused_rows"] == (0 if change_ctime else case.row_count)
    assert second["checked"] == (case.row_count if change_ctime else 0)
    assert hashlib.sha256(case.bank.read_bytes()).hexdigest() == case.digest


def test_two_successive_metadata_changes_keep_the_published_digest_warm(published_account):
    case = published_account
    for _ in range(2):
        storage_fixtures._ctime_only(case.bank)
        repeat = account_fixtures._launch(case.root, case.registry)
        assert repeat["state"] == "succeeded", repeat
        assert (repeat["checked"], repeat["candidates"], repeat["added"]) == (0, 0, 0)
        assert repeat["reused_rows"] == case.row_count
        renewed = checkpoints.cache._decode_snapshot(case.receipt.path.read_bytes(), case.receipt.key)
        assert renewed["bank_sha256"] == case.digest
        assert renewed["pin"][-1] == bank._identity(case.bank)


@pytest.mark.parametrize("field", ("version", "owner", "dependencies", "dev", "ino", "size", "mtime_ns"))
def test_a_matching_signed_digest_cannot_bridge_other_identity_changes(published_account, field):
    case = published_account
    payload = deepcopy(case.payload)
    pin = payload["pin"]
    header_fields = {"version": (0, "unknown-version"), "owner": (1, "wxid_synthetic_other"),
                     "dependencies": (2, hashlib.sha256(b"other synthetic inputs").hexdigest())}
    if field in header_fields:
        index, value = header_fields[field]
        pin[index] = value
    else:
        pin[-1][field] += 1
    _write_signed_fixture(case.receipt, payload)
    storage_fixtures._ctime_only(case.bank)
    current = bank.FrozenMacBankInputs(case.history)
    assert current.digest == payload["bank_sha256"]
    assert current.inputs[case.bank.name]["ctime_ns"] != pin[-1]["ctime_ns"]
    receipt = checkpoints.AccountCheckpoints.open(case.inventory, OWNER, frozen_inputs=current)
    assert receipt.lookup(case.source, case.scope, case.row_count) is None
    assert not receipt.used


def test_same_size_inode_and_mtime_cannot_authenticate_changed_bytes(published_account):
    case = published_account
    before = bank._identity(case.bank)
    storage_fixtures._change_bytes_keep_size_and_mtime(case.bank)
    after = bank._identity(case.bank)
    assert storage_fixtures._nonctime(before) == storage_fixtures._nonctime(after)
    assert before["ctime_ns"] != after["ctime_ns"]
    current = bank.FrozenMacBankInputs(case.history)
    assert current.digest != case.digest
    receipt = checkpoints.AccountCheckpoints(case.inventory, OWNER, frozen_inputs=current)
    assert receipt.lookup(case.source, case.scope, case.row_count) is None
    assert not receipt.used


def test_bank_ctime_change_without_a_frozen_baseline_prevents_a_new_receipt(published_account):
    case = published_account
    receipt = checkpoints.AccountCheckpoints.open(case.inventory, OWNER)
    assert receipt.lookup(case.source, case.scope, case.row_count)
    receipt.remember(case.source, case.scope, case.row_count, [])
    encoded = receipt.path.read_bytes()
    storage_fixtures._ctime_only(case.bank)
    with pytest.raises(RefreshNotice) as failure:
        receipt.require_current()
    assert failure.value.issue == RefreshIssue.ARCHIVE_CHANGED
    receipt.commit(None, lambda: None, published_sha256=case.digest)
    assert receipt.path.read_bytes() == encoded


@pytest.mark.parametrize("previously_checked", (False, True))
def test_prepublication_gate_accepts_a_proved_ctime_change(published_account, previously_checked):
    case = published_account
    frozen = bank.FrozenMacBankInputs(case.history)
    receipt = checkpoints.AccountCheckpoints.open(case.inventory, OWNER, frozen_inputs=frozen)
    assert receipt.lookup(case.source, case.scope, case.row_count)
    receipt.remember(case.source, case.scope, case.row_count, [])
    before, after = storage_fixtures._ctime_only(case.bank)
    if previously_checked:
        frozen.current(case.history, "synthetic_stage_validation")
    receipt.require_current()
    assert any(
        item["before_identity"] == before and item["after_identity"] == after
        and item["file_sha256"] == case.digest for item in frozen.rebindings
    )
    receipt.commit(None, lambda: None)
    renewed = checkpoints.cache._decode_snapshot(receipt.path.read_bytes(), receipt.key)
    assert renewed["pin"][-1] == after
    assert renewed["bank_sha256"] == case.digest


@pytest.mark.parametrize("defect", ("omitted_link", "different_digest", "second_hard_link"))
def test_preverified_metadata_change_requires_an_unaliased_bank_and_original_proofs(published_account, defect):
    case = published_account
    frozen = bank.FrozenMacBankInputs(case.history)
    receipt = checkpoints.AccountCheckpoints.open(case.inventory, OWNER, frozen_inputs=frozen)
    assert receipt.lookup(case.source, case.scope, case.row_count)
    for _ in range(2):
        storage_fixtures._ctime_only(case.bank)
        frozen.current(case.history, "synthetic_stage_validation")
    assert len(frozen.rebindings) == 2
    if defect == "omitted_link":
        frozen.rebindings.pop(0)
    elif defect == "different_digest":
        frozen.rebindings[0]["file_sha256"] = hashlib.sha256(b"different bytes").hexdigest()
    else:
        case.bank.with_name("synthetic-bank-alias.sqlite3").hardlink_to(case.bank)
        assert case.bank.stat().st_nlink == 2
    with pytest.raises(RefreshNotice) as failure:
        receipt.require_current()
    assert failure.value.issue == RefreshIssue.ARCHIVE_CHANGED


def test_prepublication_gate_rejects_changed_bytes_after_lookup(published_account):
    case = published_account
    frozen = bank.FrozenMacBankInputs(case.history)
    receipt = checkpoints.AccountCheckpoints.open(case.inventory, OWNER, frozen_inputs=frozen)
    assert receipt.lookup(case.source, case.scope, case.row_count)
    encoded = receipt.path.read_bytes()
    storage_fixtures._change_bytes_keep_size_and_mtime(case.bank)
    with pytest.raises(RefreshNotice) as failure:
        receipt.require_current()
    assert failure.value.issue == RefreshIssue.ARCHIVE_CHANGED
    receipt.commit(None, lambda: None)
    assert receipt.path.read_bytes() == encoded


def test_postpublication_gate_requires_the_exact_published_identity(published_account):
    case = published_account
    frozen = bank.FrozenMacBankInputs(case.history)
    receipt = checkpoints.AccountCheckpoints.open(case.inventory, OWNER, frozen_inputs=frozen)
    assert receipt.lookup(case.source, case.scope, case.row_count)
    published, _ = storage_fixtures._ctime_only(case.bank)
    frozen.current(case.history, "synthetic_readback")
    encoded = receipt.path.read_bytes()
    with pytest.raises(RefreshNotice) as failure:
        receipt.require_current(published)
    assert failure.value.issue == RefreshIssue.ARCHIVE_CHANGED
    receipt.commit(published, lambda: None, published_sha256=case.digest)
    assert receipt.path.read_bytes() == encoded


def test_account_refresh_can_publish_additions_after_a_last_minute_bank_ctime_change(
    published_account, tmp_path, monkeypatch,
):
    case = published_account
    directory = tmp_path / "second-source"
    directory.mkdir()
    extra = global_fixtures.Registry(directory, count=2).values[1]
    case.registry.values.append(extra)
    previous_reader = preparation.read_database

    def read(reference, **options):
        if reference.relative_path != extra.relative_path:
            return previous_reader(reference, **options)
        rows = [*case.rows[:2], {**case.rows[2], "server_id": 303, "message_content": "New native event"}]
        database = global_fixtures.refresh_fixtures._database(case.scope, rows)
        database.source.update(main_sha256="f" * 64, database_relative_path=reference.relative_path)
        return database

    publish = bank.publish_mac_recovery_bank
    changes = []

    def change_before_atomic_publication(*args, before_replace, **kwargs):
        def change_and_verify():
            changes.append(storage_fixtures._ctime_only(case.bank))
            before_replace()

        return publish(*args, before_replace=change_and_verify, **kwargs)

    monkeypatch.setattr(preparation, "read_database", read)
    monkeypatch.setattr(bank, "publish_mac_recovery_bank", change_before_atomic_publication)
    result = account_fixtures._launch(case.root, case.registry)
    assert len(changes) == 1
    assert result["state"] == "succeeded", result
    assert result["added"] == 1 and result["reused_rows"] == case.row_count
    published = checkpoints.cache._decode_snapshot(case.receipt.path.read_bytes(), case.receipt.key)
    assert published["bank_sha256"] == hashlib.sha256(case.bank.read_bytes()).hexdigest()
    assert published["pin"][-1] == bank._identity(case.bank)
