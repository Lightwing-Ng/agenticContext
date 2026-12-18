"""Exercise the relocation publisher with isolated signed archive fixtures.

Code version: v1.2.0-codex.0
"""

from contextlib import closing
import hashlib
import hmac
import json
import os
import sqlite3
import time
from types import SimpleNamespace

import pytest

from app.core import wechat_archive_relocation as relocation
from app.core import wechat_archive_remount as remount
from app.core import wechat_browser_snapshot as snapshot
from app.core import wechat_macos_bank_validation_cache as validation
from app.core import wechat_macos_recovery_bank as bank
from app.core import wechat_secondary_completions as completions
from app.core.owner_only_files import ensure_owner_only
from app.core.storage import wechat_summary_read as summary
from app.core.storage.wechat_summary_worker import WechatSummaryWorker
from scripts import refresh_wechat_archive_relocation as refresh
from tests import test_wechat_archive_relocation as fixtures
from tests import test_wechat_browser_snapshot as snapshots
from tests import test_wechat_macos_recovery_bank as bank_fixtures


placeholder_store = fixtures.placeholder_store
global_media_store = fixtures.global_media_store
mac_archive = bank_fixtures.mac_archive
bank_archive = bank_fixtures.bank_archive
event_store = snapshots.event_store
snapshot_store = snapshots.snapshot_store


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _write_prior(case):
    case.prior.write_text(json.dumps(case.evidence), encoding="utf-8")
    ensure_owner_only(case.prior)


def _previous_mount(pin):
    return {**pin, "dev": pin["dev"] + 10, "ctime_ns": pin["ctime_ns"] - 100}


def _case(store, paths, tmp_path, monkeypatch, *, key_override=None, duplicate_alias=False, stable_source=None):
    identity = bank._identity
    actual = {path: identity(path) for path in paths}
    origins = dict(actual)
    retired = {path: _previous_mount(pin) for path, pin in actual.items()}
    if stable_source is not None:
        origins[stable_source], retired[stable_source] = retired[stable_source], actual[stable_source]
    history = paths[0]
    oldest = {**actual[history], "dev": actual[history]["dev"] + 20}
    with monkeypatch.context() as simulated_remount:
        def earlier_identity(path, **kwargs):
            return retired[path] if path in retired else identity(path, **kwargs)

        simulated_remount.setattr(bank, "_identity", earlier_identity)
        proof = fixtures._proof(
            history, origins, version=2, key_override=key_override,
            aliases={history: [oldest, oldest] if duplicate_alias else [oldest]},
        )
    previous = proof.read_bytes()
    artifacts = {path: path.read_bytes() for path in paths}
    case = SimpleNamespace(
        store=store, history=history, proof=proof, previous=previous, artifacts=artifacts,
        actual=actual, retired=retired, oldest=oldest, prior=tmp_path / "trusted-verification.json",
        workstation=tmp_path / "verified-relocation",
        evidence={
            "candidate_receipt_sha256": _sha(previous),
            "verified_sha256": {path.name: _sha(data) for path, data in artifacts.items()},
        },
    )
    _write_prior(case)
    return case


def _media_case(fixture, tmp_path, monkeypatch, **options):
    prior_history = _previous_mount(bank._identity(fixture.history))
    prior_history["inode"] = prior_history.pop("ino")
    del prior_history["ctime_ns"]
    with closing(sqlite3.connect(fixture.index)) as db, db:
        db.execute(
            "UPDATE archive_info SET value=? WHERE key='history_file_identity'",
            (json.dumps(prior_history),),
        )
    return _case(
        fixture.store, (fixture.history, fixture.index, fixture.overlay), tmp_path, monkeypatch, **options,
    )


def _run(case, capsys, *, publish=False):
    arguments = ["--local-store", str(case.store), "--prior-verification", str(case.prior)]
    if publish:
        arguments.extend(("--publish", "--workstation", str(case.workstation)))
    code = refresh.main(arguments)
    output = capsys.readouterr()
    return code, json.loads(output.out if code == 0 else output.err)


def _unchanged(case):
    assert {path: path.read_bytes() for path in case.artifacts} == case.artifacts


def test_exact_bytes_refresh_the_signed_proof_and_keep_its_older_pins(
    global_media_store, tmp_path, monkeypatch, capsys,
):
    fixture = global_media_store
    expected_timeline = fixtures._timeline(fixture)
    assert expected_timeline is not None
    case = _media_case(fixture, tmp_path, monkeypatch)
    primary = case.history
    actual = {relocation.HISTORY: case.actual[primary]}
    retired = {relocation.HISTORY: case.retired[primary]}
    assert not relocation.matches(primary, fixture.index.name, retired, actual)
    assert fixtures._timeline(fixture) is None

    code, result = _run(case, capsys)
    assert code == 0, result
    assert result["state"] == "verified"
    assert case.proof.read_bytes() == case.previous
    assert not case.workstation.exists()
    _unchanged(case)

    code, result = _run(case, capsys, publish=True)
    assert code == 0, result
    assert result["state"] == "published"
    assert case.proof.read_bytes() != case.previous
    assert (case.workstation / "previous-archive-relocation.proof").read_bytes() == case.previous
    assert (case.workstation / "verified-remount-candidate.proof").read_bytes() == case.proof.read_bytes()
    recorded = json.loads((case.workstation / "verification.json").read_text(encoding="utf-8"))
    assert recorded["candidate_receipt_sha256"] == _sha(case.proof.read_bytes())
    assert recorded["previous_receipt_sha256"] == _sha(case.previous)
    assert recorded["verified_sha256"] == case.evidence["verified_sha256"]
    assert relocation.matches(primary, fixture.index.name, retired, actual)
    assert relocation.matches_history(primary, case.oldest, actual[relocation.HISTORY])
    assert relocation.matches_history(primary, case.actual[primary], actual[relocation.HISTORY])
    assert fixtures._timeline(fixture) == expected_timeline
    _unchanged(case)


def test_relocated_reader_accepts_an_already_current_dependency_with_a_stale_one(
    mac_archive, tmp_path, monkeypatch, capsys,
):
    store, history, _, _ = mac_archive
    catalog = history.with_name(relocation.CATALOG)
    secondary = history.with_name(completions.FILENAME)
    with closing(sqlite3.connect(catalog)) as db, db:
        db.execute("CREATE TABLE archive_info(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        db.execute(
            "INSERT INTO archive_info VALUES('history_file_identity',?)",
            (json.dumps(fixtures._file_identity(history)),),
        )
    current = {path.name: bank._identity(path) for path in (history, catalog)}
    mixed = {**current, history.name: _previous_mount(current[history.name])}
    with closing(sqlite3.connect(secondary)) as db, db:
        db.execute("CREATE TABLE archive_info(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        db.executemany("INSERT INTO archive_info VALUES(?,?)", (
            ("schema_version", "1"), ("version", completions.VERSION),
            ("input_identities", json.dumps(mixed)),
        ))
    case = _case(store, (history, catalog, secondary), tmp_path, monkeypatch, stable_source=catalog)
    assert not relocation.matches(history, secondary.name, mixed, current)

    code, result = _run(case, capsys, publish=True)
    assert code == 0, result
    assert result["state"] == "published"
    assert relocation.matches(history, secondary.name, mixed, current)
    with closing(sqlite3.connect(secondary.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert completions._matches_read_pins(db, history, completions._pins(history))
    _unchanged(case)


@pytest.mark.parametrize("problem", ("bytes", "old_signature", "alias", "untrusted_receipt"))
def test_refuses_changed_bytes_or_untrusted_prior_proof_without_replacing_it(
    global_media_store, tmp_path, monkeypatch, capsys, problem,
):
    fixture = global_media_store
    case = _media_case(
        fixture, tmp_path, monkeypatch,
        key_override=b"wrong signature" if problem == "old_signature" else None,
        duplicate_alias=problem == "alias",
    )
    if problem == "bytes":
        path = fixture.index
        original = path.stat()
        data = case.artifacts[path]
        case.artifacts[path] = data[:-1] + bytes([data[-1] ^ 1])
        path.write_bytes(case.artifacts[path])
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    if problem == "untrusted_receipt":
        case.evidence["candidate_receipt_sha256"] = "a" * 64
        _write_prior(case)

    code, result = _run(case, capsys, publish=True)
    assert code == 1, result
    assert result["state"] == "failed"
    assert {
        "bytes": "historical full-file digest differs",
        "old_signature": "relocation signature is invalid",
        "alias": "relocation signature is invalid",
        "untrusted_receipt": "does not identify the installed proof",
    }[problem] in result["error"]
    assert case.proof.read_bytes() == case.previous
    _unchanged(case)


@pytest.fixture
def changed_bank(bank_archive, tmp_path, monkeypatch):
    fixture = bank_archive
    bank_fixtures._publish(fixture)
    case = _case(fixture.root, (fixture.history, fixture.bank_path), tmp_path, monkeypatch)
    with closing(sqlite3.connect(fixture.bank_path)) as db, db:
        db.execute("PRAGMA user_version=42")
    current = _previous_mount(bank._identity(fixture.bank_path))
    case.artifacts[fixture.bank_path] = fixture.bank_path.read_bytes()
    digest = _sha(case.artifacts[fixture.bank_path])
    assert digest != case.evidence["verified_sha256"][fixture.bank_path.name]
    directory, key, _ = snapshot._cache_storage(case.history.parent / "account_refresh_checkpoints")
    receipt = directory / ("account-comparison-" + _sha(bank_fixtures.OWNER.encode()) + ".snapshot")

    def sign(value):
        body = snapshot._json({
            "pin": ["wechat-account-comparison-v1", bank_fixtures.OWNER, "fixture-dependencies", current],
            "bank_sha256": value,
        })
        signature = hmac.new(key, body, hashlib.sha256).hexdigest().encode("ascii")
        receipt.write_bytes(snapshot._MAGIC + signature + b"\n" + body)
        ensure_owner_only(receipt)

    sign(digest)
    return SimpleNamespace(
        case=case, bank=fixture.bank_path, digest=digest, sign=sign, receipt=receipt, key=directory / "signing.key",
    )


def test_changed_mac_bank_requires_a_matching_signed_full_file_digest(changed_bank, capsys):
    case = changed_bank.case
    changed_bank.sign("0" * 64)
    code, result = _run(case, capsys, publish=True)
    assert code == 1, result
    assert result["state"] == "failed"
    assert "lacks a matching signed full-file digest" in result["error"]
    assert case.proof.read_bytes() == case.previous
    _unchanged(case)

    changed_bank.sign(changed_bank.digest)
    code, result = _run(case, capsys)
    assert code == 0, result
    assert result["state"] == "verified"
    assert result["verified_sha256"][changed_bank.bank.name] == changed_bank.digest
    assert case.proof.read_bytes() == case.previous
    _unchanged(case)


@pytest.mark.parametrize("changed", ("receipt", "key"))
def test_later_bank_evidence_cannot_drift_at_publication(changed_bank, monkeypatch, capsys, changed):
    case = changed_bank.case
    evidence = getattr(changed_bank, changed)
    original_bytes = evidence.read_bytes()
    write = snapshot._write_private_cache
    crossed_publication_boundary = []

    def drift(target, encoded, unchanged, **kwargs):
        if target == case.proof:
            crossed_publication_boundary.append(True)
            fixtures._replace_with_exact_copy(evidence)
            ensure_owner_only(evidence)
        return write(target, encoded, unchanged, **kwargs)

    monkeypatch.setattr(snapshot, "_write_private_cache", drift)
    code, result = _run(case, capsys, publish=True)
    assert crossed_publication_boundary
    assert code == 1, result
    assert result["state"] == "failed"
    assert "archive changed before proof publication" in result["error"]
    assert evidence.read_bytes() == original_bytes
    assert case.proof.read_bytes() == case.previous
    assert (case.workstation / "previous-archive-relocation.proof").read_bytes() == case.previous
    _unchanged(case)


def test_changed_input_immediately_before_replace_preserves_the_existing_proof(
    global_media_store, tmp_path, monkeypatch, capsys,
):
    fixture = global_media_store
    case = _media_case(fixture, tmp_path, monkeypatch)
    write = snapshot._write_private_cache
    crossed_publication_boundary = []

    def drift(target, encoded, unchanged, **kwargs):
        if target == case.proof:
            crossed_publication_boundary.append(True)
            fixtures._replace_with_exact_copy(fixture.index)
        return write(target, encoded, unchanged, **kwargs)

    monkeypatch.setattr(snapshot, "_write_private_cache", drift)
    code, result = _run(case, capsys, publish=True)
    assert crossed_publication_boundary
    assert code == 1, result
    assert result["state"] == "failed"
    assert "archive changed before proof publication" in result["error"]
    assert case.proof.read_bytes() == case.previous
    _unchanged(case)


def _simulate_mount(case, monkeypatch, offset=1, *, problem=None):
    monkeypatch.setattr(remount, "sys", SimpleNamespace(platform="darwin"))
    key = snapshot._read_signing_key(case.history.parent / "browser_cache" / "signing.key")[0]
    value = json.loads(case.proof.read_bytes()[32:])
    for record in value["files"].values():
        record["current"]["dev"] += offset
    if problem == "hash":
        value["verified_sha256"][case.history.name] = "0" * 64
    if problem == "missing":
        del value["verified_sha256"][case.history.name]
    if problem == "inode":
        value["files"][case.history.name]["current"]["ino"] += 1
    body = snapshot._json(value)
    signature = hmac.digest(key, relocation.DOMAIN + body, "sha256")
    case.proof.write_bytes((bytes(32) if problem == "signature" else signature) + body)
    return case.proof.read_bytes()


def test_remount_rechecks_every_byte_and_restores_all_readers_offline(
    global_media_store, tmp_path, monkeypatch,
):
    fixture = global_media_store
    expected = fixtures._timeline(fixture)
    case = _media_case(fixture, tmp_path, monkeypatch)
    remount.publish(case.history, case.prior, case.workstation)
    case.prior.unlink()
    cache = case.history.parent / "browser_cache"
    for offset in (1, 2):
        original = _simulate_mount(case, monkeypatch, offset)
        assert fixtures._timeline(fixture) is None
        assert remount.recover_after_remount(case.history)
        assert fixtures._timeline(fixture) == expected
        assert relocation._read_with_digests(case.history)[2] == case.evidence["verified_sha256"]
        assert any((path / "previous-archive-relocation.proof").read_bytes() == original
                   for path in cache.glob("remount-*"))
        assert not remount.recover_after_remount(case.history)
    assert len(list(cache.glob("remount-*"))) == 2
    _unchanged(case)


@pytest.mark.parametrize("problem", ["signature", "missing", "hash", "inode", "wal", "busy"])
def test_worker_refuses_unsafe_republication(global_media_store, tmp_path, monkeypatch, problem):
    case = _media_case(global_media_store, tmp_path, monkeypatch)
    remount.publish(case.history, case.prior, case.workstation)
    original = _simulate_mount(case, monkeypatch, problem=problem)
    if problem == "wal":
        case.history.with_name(case.history.name + "-wal").touch()
    if problem in {"signature", "missing"}:
        assert relocation._read(case.history) is None
        assert not remount.recover_after_remount(case.history)
    elif problem == "busy":
        with remount.global_guard.global_refresh_read_guard(case.store):
            with pytest.raises(BlockingIOError):
                remount.recover_after_remount(case.history)
    else:
        with pytest.raises(ValueError):
            remount.recover_after_remount(case.history)
    assert case.proof.read_bytes() == original
    assert not list((case.history.parent / "browser_cache").glob("remount-*"))
    _unchanged(case)


def test_worker_reobserves_new_proof_before_publishing_summary(snapshot_store, tmp_path, monkeypatch):
    fixture = snapshot_store
    history = fixture.repository.path
    case = _case(fixture.store, (history,), tmp_path, monkeypatch)
    remount.publish(history, case.prior, case.workstation)
    _simulate_mount(case, monkeypatch)
    worker = WechatSummaryWorker(fixture.store, interval_seconds=0.02)
    worker.start()
    try:
        deadline = time.monotonic() + 5
        while worker.wait_for_publication(timeout=0.05) != "ready":
            assert time.monotonic() < deadline
        page = summary.read_account_summary(
            fixture.store, account="account:wxid_event_owner", sort="newest", page=1, chat_kind="all",
        )
        assert page.conversation_count == 1
        assert page.messaging["message_count"] == 6
        assert relocation._read(history)[1][history.name]["current"] == bank._identity(history)
        _unchanged(case)
    finally:
        worker.shutdown()


@pytest.mark.parametrize("problem", [None, "seal", "rows", "identity"])
def test_later_mac_publication_needs_the_exact_signed_seal_and_full_validation(
    bank_archive, tmp_path, monkeypatch, problem,
):
    fixture = bank_archive
    bank_fixtures._publish(fixture, packets=[fixture.direct])
    case = _case(fixture.root, (fixture.history, fixture.bank_path), tmp_path, monkeypatch)
    remount.publish(case.history, case.prior, case.workstation)
    candidate, receipt = bank_fixtures._stage(fixture, packets=[fixture.group], name="next")
    bank.publish_mac_recovery_bank(fixture.root, candidate, receipt, reuse_validation=True)
    proof = case.history.parent / "browser_cache" / validation._FILENAME
    assert proof.is_file()
    current = case.proof.read_bytes()
    original = fixture.bank_path.read_bytes()
    if problem == "seal":
        proof.write_bytes(bytes(32) + proof.read_bytes()[32:])
    if problem == "identity":
        fixtures._replace_with_exact_copy(fixture.bank_path)
    if problem == "rows":
        monkeypatch.setattr(bank, "_rows_digest", lambda *_: "0" * 64)
    storage_identity = bank._storage_identity

    def remounted(path, state, **kwargs):
        pin = storage_identity(path, state, **kwargs)
        return {**pin, "dev": pin["dev"] + 1}

    monkeypatch.setattr(bank, "_storage_identity", remounted)
    monkeypatch.setattr(remount, "sys", SimpleNamespace(platform="darwin"))
    if problem:
        with pytest.raises(ValueError):
            remount.recover_after_remount(case.history)
        assert case.proof.read_bytes() == current
    else:
        assert remount.recover_after_remount(case.history)
        assert relocation._read_with_digests(case.history)[2][fixture.bank_path.name] == _sha(original)
        assert remount.prepare(case.history).readers_match()
    assert original == fixture.bank_path.read_bytes()
    assert case.artifacts[case.history] == case.history.read_bytes()


def test_old_mounts_can_rotate_without_losing_active_reader_pins(
    global_media_store, tmp_path, monkeypatch,
):
    fixture = global_media_store
    expected = fixtures._timeline(fixture)
    case = _media_case(fixture, tmp_path, monkeypatch)
    key = snapshot._read_signing_key(case.history.parent / "browser_cache" / "signing.key")[0]
    value = json.loads(case.previous[32:])
    aliases = value["files"][case.history.name]["previous_aliases"]
    aliases.extend({**case.oldest, "dev": case.oldest["dev"] + offset}
                   for offset in range(1, relocation.MAX_ALIASES))
    body = snapshot._json(value)
    encoded = hmac.digest(key, relocation.DOMAIN + body, "sha256") + body
    case.proof.write_bytes(encoded)
    case.evidence["candidate_receipt_sha256"] = _sha(encoded)
    _write_prior(case)
    remount.publish(case.history, case.prior, case.workstation)
    assert (case.workstation / "previous-archive-relocation.proof").read_bytes() == encoded
    assert relocation.matches_history(case.history, case.retired[case.history], case.actual[case.history])
    assert fixtures._timeline(fixture) == expected
    _unchanged(case)


def test_same_bank_generation_never_skips_a_failed_hash(bank_archive, tmp_path, monkeypatch):
    fixture = bank_archive
    bank_fixtures._publish(fixture)
    case = _case(fixture.root, (fixture.history, fixture.bank_path), tmp_path, monkeypatch)
    remount.publish(case.history, case.prior, case.workstation)
    _simulate_mount(case, monkeypatch)
    previous = case.proof.read_bytes()
    verify = remount._verify_file

    def failed_hash(path, pin):
        return "0" * 64 if path == fixture.bank_path else verify(path, pin)

    monkeypatch.setattr(remount, "_verify_file", failed_hash)
    with pytest.raises(ValueError, match="full-file digest differs"):
        remount.recover_after_remount(case.history)
    assert case.proof.read_bytes() == previous
    _unchanged(case)
