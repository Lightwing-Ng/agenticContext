"""Resource repairs rebind only fully proved canonical-bank ctime changes.

Code version: v1.0.1-codex.0
"""

from copy import deepcopy
import hashlib
import os
from pathlib import Path

import pytest

from app.core import wechat_macos_recovery_bank as bank
from app.core import wechat_resource_detail_index as index
from app.core import wechat_resource_detail_repair as repair
from app.core import wechat_resource_details as details
from app.core.wechat_archive import WechatArchiveRepository
from tests import test_wechat_resource_detail_repair as fixtures
from tests.test_wechat_candidate_storage_rebind import _change_bytes_keep_size_and_mtime, _ctime_only


mac_archive = fixtures.mac_archive
bank_archive = fixtures.bank_archive
source_binding = fixtures.source_binding
witness = fixtures.witness
fixture = fixtures.fixture
repair_fixture = fixtures.repair_fixture


@pytest.fixture
def published_bank(repair_fixture, source_binding):
    fixtures.evidence.native._publish(source_binding.fixture)
    return repair_fixture


def _path(fixture):
    return fixture.history.with_name("macos_recovery.sqlite3")


@pytest.mark.parametrize("indexed", (False, True))
def test_stage_and_publish_rehash_each_ctime_change_without_changing_reviewed_report(
    published_bank, tmp_path, indexed,
):
    f = published_bank
    path = _path(f)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    def packets():
        yield f.packet
        _ctime_only(path)

    report = repair.stage_resource_detail_repair(f.root, tmp_path / "candidate", packets(), indexed=indexed)
    saved = deepcopy(report)
    assert report["canonical_bank_proof"]["file_sha256"] == digest
    audit, = report["canonical_bank_storage_rebindings"]
    assert audit["phase"] == "detail_stage_complete"
    assert audit["file_sha256"] == digest
    _ctime_only(path)
    result = repair.publish_resource_detail_repair(f.root, report, rollback_path=tmp_path / "rollback")
    assert report == saved
    assert result["published"]
    audit = result["canonical_bank_storage_rebindings"]
    assert len(audit) == 2 and audit[1]["phase"] == "detail_publication_initial"
    assert audit[0]["after_identity"] == audit[1]["before_identity"]
    assert all(item["file_sha256"] == digest for item in audit)
    key = str(path.absolute())
    if os.name != "nt":
        assert result["input_identities"][key] != result["publication_input_identities"][key]
    assert result["canonical_bank_proof"]["input_identities"][path.name] == audit[-1]["after_identity"]
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    page = WechatArchiveRepository(f.root).query(session=f.conversation["id"], persist_event_cache=False)
    assert page["resource_index_status"] == "ready"


@pytest.mark.parametrize("change", ("bytes", "mtime", "size", "inode", "other_input", "sidecar"))
@pytest.mark.parametrize("phase", ("stage", "publish"))
def test_full_byte_proof_never_accepts_other_mutations(published_bank, tmp_path, change, phase):
    f = published_bank
    path = _path(f)
    repository = WechatArchiveRepository(f.root)
    proof = repair._RepairInputProof(repository)
    report = {"input_identities": deepcopy(proof.pins), **proof.evidence()}
    state = path.stat()
    if change == "bytes":
        _change_bytes_keep_size_and_mtime(path)
    elif change == "mtime":
        os.utime(path, ns=(state.st_atime_ns, state.st_mtime_ns + 1_000_000_000))
    elif change == "size":
        with path.open("ab") as stream:
            stream.write(b"changed size")
    elif change == "inode":
        replacement = tmp_path / "replacement.sqlite3"
        replacement.write_bytes(path.read_bytes())
        replacement.chmod(0o600)
        os.utime(replacement, ns=(state.st_atime_ns, state.st_mtime_ns))
        replacement.replace(path)
    elif change == "other_input":
        _ctime_only(path)
        with f.history.with_name("contacts.sqlite3").open("ab") as stream:
            stream.write(b"different contact evidence")
    else:
        Path(str(path) + "-wal").touch()
    with pytest.raises(ValueError):
        if phase == "stage":
            proof.current("synthetic_stage_complete")
        else:
            repair._RepairInputProof(repository, report=report)


def test_late_change_during_full_rehash_cannot_create_a_rebind(published_bank, monkeypatch):
    f = published_bank
    path = _path(f)
    proof = repair._RepairInputProof(WechatArchiveRepository(f.root))
    _ctime_only(path)
    original = bank.FrozenMacBankInputs._file_digest

    def changed_after_hash(frozen, expected):
        result = original(frozen, expected)
        _ctime_only(path)
        return result

    monkeypatch.setattr(bank.FrozenMacBankInputs, "_file_digest", changed_after_hash)
    with pytest.raises(ValueError):
        proof.current("synthetic_stage_complete")
    assert proof.audit == []


@pytest.mark.parametrize("change", ("recorded_ctime", "file_mtime"))
def test_old_report_without_a_full_bank_proof_keeps_strict_identity(published_bank, monkeypatch, change):
    f = published_bank
    repository = WechatArchiveRepository(f.root)
    report = {"input_identities": repair._inputs(repository)}
    repair._RepairInputProof(repository, report=report)
    path = _path(f)
    if change == "recorded_ctime":
        # Legacy reports use stat ctime, which is creation time on Windows.
        # Exercise a changed recorded pin independently of native ChangeTime.
        observed = deepcopy(report["input_identities"])
        observed[str(path.absolute())]["ctime_ns"] += 1
        monkeypatch.setattr(repair, "_inputs", lambda _repository: deepcopy(observed))
    else:
        state = path.stat()
        os.utime(path, ns=(state.st_atime_ns, state.st_mtime_ns + 1_000_000_000))
    assert repair._inputs(repository) != report["input_identities"]
    with pytest.raises(ValueError, match="input changed before its full-file verification"):
        repair._RepairInputProof(repository, report=report)


@pytest.mark.parametrize("indexed", (False, True))
def test_bank_change_after_install_rolls_back_the_detail_candidate(published_bank, tmp_path, monkeypatch, indexed):
    f = published_bank
    report = repair.stage_resource_detail_repair(f.root, tmp_path / "candidate", [f.packet], indexed=indexed)
    target = f.history.with_name(index.FILENAME if indexed else details.FILENAME)
    original = repair.os.replace
    fired = False

    def replace_then_drift(source, destination):
        nonlocal fired
        original(source, destination)
        if Path(destination) == target and not fired:
            fired = True
            _ctime_only(_path(f))

    monkeypatch.setattr(repair.os, "replace", replace_then_drift)
    with pytest.raises(ValueError):
        repair.publish_resource_detail_repair(f.root, report, rollback_path=tmp_path / "rollback")
    assert fired and not target.exists()


@pytest.mark.parametrize("indexed", (False, True))
def test_preinstall_ctime_drift_requires_another_complete_proof(published_bank, tmp_path, monkeypatch, indexed):
    f = published_bank
    report = repair.stage_resource_detail_repair(f.root, tmp_path / "candidate", [f.packet], indexed=indexed)
    if indexed:
        original = repair._copy_private_index

        def copy_then_drift(source, target):
            original(source, target)
            if Path(source) == Path(report["candidate"]):
                _ctime_only(_path(f))

        monkeypatch.setattr(repair, "_copy_private_index", copy_then_drift)
    else:
        original = repair._write_private_bytes

        def write_then_drift(path, raw, **options):
            original(path, raw, **options)
            if Path(path).name.startswith(".resource-details-"):
                _ctime_only(_path(f))

        monkeypatch.setattr(repair, "_write_private_bytes", write_then_drift)
    result = repair.publish_resource_detail_repair(f.root, report, rollback_path=tmp_path / "rollback")
    audit, = result["canonical_bank_storage_rebindings"]
    assert audit["phase"] == ("detail_index_before_replace" if indexed else "detail_publication_before_replace")
    assert audit["file_sha256"] == hashlib.sha256(_path(f).read_bytes()).hexdigest()


@pytest.mark.parametrize("field", ("digest", "bank_identity", "other_source", "missing_digest", "audit"))
def test_publication_proof_must_match_its_captured_inputs(published_bank, field):
    f = published_bank
    repository = WechatArchiveRepository(f.root)
    captured = repair._RepairInputProof(repository)
    report = {"input_identities": deepcopy(captured.pins), **captured.evidence()}
    proof = report["canonical_bank_proof"]
    if field == "digest":
        proof["file_sha256"] = "0" * 64
    elif field == "bank_identity":
        proof["input_identities"]["macos_recovery.sqlite3"]["ino"] += 1
    elif field == "other_source":
        proof["input_identities"]["history.sqlite3"]["ctime_ns"] += 1
    elif field == "missing_digest":
        proof.pop("file_sha256")
    else:
        report["canonical_bank_storage_rebindings"] = [{"basis": "claimed_same_bytes"}]
    _ctime_only(_path(f))
    with pytest.raises(ValueError):
        repair._RepairInputProof(repository, report=report)
