"""Reverify relocated WeChat artifacts on a new local mount.

Code version: v1.1.0-codex.0
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

from . import wechat_archive_relocation as relocation
from . import wechat_browser_snapshot as snapshot
from . import wechat_global_guard as global_guard
from . import wechat_macos_recovery_bank as bank
from . import wechat_secondary_completions as completions
from .owner_only_files import ensure_owner_only_directory, owner_only_problem
from .platform_lock import lock_file, unlock_file
from .wechat_archive import _file_identity
from .wechat_refresh_receipts import WechatRefreshReceipts


VERSION = "v1.1.0-codex.0"
_BANK = "macos_recovery.sqlite3"
_MEDIA = "media_events.sqlite3"
_MAX_REPORT_BYTES = 128 * 1024
_BANK_RECEIPT_VERSIONS = {
    "wechat-account-comparison-v1", "wechat-account-comparison-progress-v1",
    "wechat-account-comparison-progress-v2",
}


def _verify_file(path, expected_pin):
    """Read one stable resident artifact by descriptor without following a link."""
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0))
    if bank._identity(path) != expected_pin:
        raise ValueError(f"Archive input changed before hashing: {path.name}.")
    with os.fdopen(os.open(path, flags), "rb") as stream:
        def descriptor_pin():
            fd = stream.fileno()
            return bank._storage_identity(path, os.fstat(fd), descriptor=fd)

        if descriptor_pin() != expected_pin:
            raise ValueError(f"Archive input changed when opening: {path.name}.")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if descriptor_pin() != expected_pin or bank._identity(path) != expected_pin:
            raise ValueError(f"Archive input changed during hashing: {path.name}.")
    return digest


@dataclass(frozen=True)
class _BankEvidence:
    pin: dict
    path: Path
    identity: tuple
    key_path: Path
    key_identity: tuple

    def unchanged(self):
        return (snapshot._cache_file_state(self.path) == self.identity
                and snapshot._read_signing_key(self.key_path)[1] == self.key_identity)


def _on_new_device(previous, current, devices):
    if previous is None or current is None:
        return previous is current
    return (
        relocation._is_pin(previous) and relocation._is_pin(current)
        and (previous["dev"], current["dev"]) == devices
        and {**previous, "dev": current["dev"]} == current
    )


def _revalidate_published_bank(history, previous, observed):
    """Recover a later publication from its authenticated logical seal on a remount."""
    from . import wechat_macos_bank_validation_cache as validation

    directory = history.parent / "browser_cache"
    key_path = directory / "signing.key"
    key, key_identity = snapshot._read_signing_key(key_path)
    evidence = directory / validation._FILENAME
    raw, identity = snapshot._read_private(evidence, validation._MAX_PROOF_BYTES)
    signature, body = raw[:validation._SIGNATURE_BYTES], raw[validation._SIGNATURE_BYTES:]
    if not hmac.compare_digest(signature, validation._signature(key, body)):
        return None
    value = json.loads(body, object_pairs_hook=snapshot._unique)
    if not isinstance(value, dict) or set(value) != {"pin", "metadata"}:
        return None
    pin = value["pin"]
    path = history.with_name(_BANK)
    devices = previous[relocation.HISTORY]["current"]["dev"], observed[relocation.HISTORY]["dev"]
    inputs = bank._inputs(history)
    if (
        devices[0] == devices[1] or not isinstance(pin, dict)
        or pin.get("bank") != str(path.resolve()) or pin.get("history") != str(history.resolve())
        or not _on_new_device(pin.get("relocation"), relocation.receipt_identity(history), devices)
        or not isinstance(pin.get("inputs"), dict) or pin["inputs"].keys() != inputs.keys()
        or pin.get("identity") != pin["inputs"][_BANK]
        or any(inputs[name] != observed[name] or not _on_new_device(old, inputs[name], devices)
               for name, old in pin["inputs"].items())
        or any(not _on_new_device(record["current"], observed[name], devices)
               for name, record in previous.items() if name != _BANK)
    ):
        return None
    # A historical cache hit alone cannot establish current bytes. Check the exact
    # signed manifest, native dependencies, schema, integrity, rows and revisions.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        reader.execute("PRAGMA query_only=ON")
        metadata = dict(reader.execute("SELECT key,value FROM archive_info"))
        dependencies = {name: item for name, item in pin["inputs"].items() if name != _BANK}
        if (metadata != value["metadata"]
                or json.loads(metadata.get("input_identities", "null"), object_pairs_hook=snapshot._unique)
                != dependencies):
            return None
        if bank._validate_bank(reader, history, pin["inputs"], check_integrity=True) != metadata:
            return None
    return _BankEvidence(pin["identity"], evidence, identity, key_path, key_identity)


def _signed_bank_pin(history, current, actual_digest):
    """Accept a later bank only if it has a matching owner-signed physical hash."""
    directory = history.parent / "account_refresh_checkpoints"
    snapshot._directory_identity(directory)
    key_path = directory / "signing.key"
    key, identity = snapshot._read_signing_key(key_path)
    for pattern in ("account-comparison-*.snapshot", "account-progress-*.snapshot"):
        for path in sorted(directory.glob(pattern)):
            try:
                encoded, receipt_identity = snapshot._read_private(path, snapshot.MAX_SNAPSHOT_BYTES)
                body = snapshot._decode_snapshot(encoded, key)
                pin = body.get("pin") if isinstance(body, dict) else None
                if (isinstance(pin, list) and len(pin) == 4 and pin[0] in _BANK_RECEIPT_VERSIONS
                        and body.get("bank_sha256") == actual_digest and relocation._is_pin(pin[-1])
                        and all(pin[-1][name] == current[name] for name in ("ino", "size", "mtime_ns"))
                        and snapshot._read_signing_key(key_path)[1] == identity):
                    return _BankEvidence(pin[-1], path, receipt_identity, key_path, identity)
            except (OSError, ValueError, TypeError, RecursionError):
                continue
    return None


def _reader_inputs(path):
    only_history = path.name in {relocation.CATALOG, _MEDIA}
    key = "history_file_identity" if only_history else "input_identities"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        reader.execute("PRAGMA query_only=ON")
        row = reader.execute("SELECT value FROM archive_info WHERE key=?", (key,)).fetchone()
    if row is None or not isinstance(row[0], str) or len(row[0]) > relocation.MAX_BYTES:
        raise ValueError(f"Missing bounded source pins in {path.name}.")
    pins = json.loads(row[0], object_pairs_hook=snapshot._unique)
    return {relocation.HISTORY: pins} if only_history else pins


def _verify_reader_pins(history, previous, candidate, observed):
    readers = {}
    for reader, dependency_names in relocation._DEPENDENCIES.items():
        if observed[reader] is None:
            continue
        inputs = _reader_inputs(history.with_name(reader))
        if not isinstance(inputs, dict) or set(inputs) != dependency_names:
            raise ValueError(f"Unexpected source pin set in {reader}.")
        targets = {name: observed[name] for name in dependency_names}
        if reader in {relocation.CATALOG, _MEDIA}:
            targets = {relocation.HISTORY: _file_identity(history)}
        exact = completions._pins(history) if reader == completions.FILENAME else targets
        readers[reader] = inputs, exact, targets
        active = {name: pin for name, pin in inputs.items() if pin is not None or observed[name] is not None}
        for name, native_pin in active.items():
            if name not in candidate or not isinstance(native_pin, dict):
                raise ValueError(f"Missing verified source {name} for {reader}.")
        if inputs == exact:
            continue
        # A reader using relocation must attest every dependency, even one
        # whose native pin already matches the current file exactly.
        for name, native_pin in active.items():
            record = candidate[name]
            if relocation._matches_previous(record, native_pin):
                continue
            previous_current = previous[name]["current"]
            if relocation._pin_for(previous_current, native_pin) != native_pin:
                raise ValueError(f"Unproven historical pin for {name} in {reader}.")
            record["previous_aliases"] = [*record.get("previous_aliases", ()), previous_current]
    for name, record in candidate.items():
        aliases = record.get("previous_aliases", [])
        if len(aliases) > relocation.MAX_ALIASES:
            # A new bank can reference a new mount on every publication. Keep
            # every live reader, including the independently sealed clock links.
            required = [inputs[name] for inputs, _, _ in readers.values() if inputs.get(name)]
            if name == relocation.HISTORY:
                from .wechat_forwarded_clocks import _HISTORY_PIN_FIELDS, _registry

                try:
                    info = _registry(history.parents[2]).info
                except FileNotFoundError:
                    info = {}
                if "source_identity" in info:
                    required.append(dict(zip(_HISTORY_PIN_FIELDS, json.loads(info["source_identity"]), strict=True)))
            redundant = next((
                item for item in aliases
                if not any(relocation._pin_for(item, pin) == pin for pin in required)
            ), None)
            if redundant is not None:
                aliases.remove(redundant)
        if not relocation._valid_record(record, allow_aliases=True):
            raise ValueError(f"The historical pin budget is exhausted for {name}.")
    return readers


@dataclass(frozen=True)
class _VerifiedRelocation:
    history: Path
    evidence: Path | None
    key_path: Path
    old_bytes: bytes
    new_bytes: bytes
    old_identity: tuple
    signer_identity: tuple
    evidence_identity: tuple | None
    observed: dict
    readers: dict
    bank_evidence: _BankEvidence | None
    report: dict

    def _same_inputs(self):
        return (snapshot._read_signing_key(self.key_path)[1] == self.signer_identity
                and (self.evidence is None or snapshot._cache_file_state(self.evidence) == self.evidence_identity)
                and (self.bank_evidence is None or self.bank_evidence.unchanged())
                and all(bank._identity(self.history.with_name(name), optional=True) == identity
                        for name, identity in self.observed.items()))

    def unchanged(self):
        current = snapshot._read_private(self.history.with_name(relocation.FILENAME), relocation.MAX_BYTES)
        return current == (self.old_bytes, self.old_identity) and self._same_inputs()

    def readers_match(self):
        return all(prior == exact or relocation.matches(self.history, reader, prior, target)
                   for reader, (prior, exact, target) in self.readers.items())


def prepare(history, prior_verification=None, *, remount_only=False):
    """Verify physical bytes and retain only exact historical alias evidence."""
    history = Path(history).absolute()
    evidence = Path(prior_verification).absolute() if prior_verification is not None else None
    key_path = history.parent / "browser_cache" / "signing.key"
    key, signer_identity = snapshot._read_signing_key(key_path)
    proof_path = history.with_name(relocation.FILENAME)
    old_bytes, old_identity = snapshot._read_private(proof_path, relocation.MAX_BYTES)
    receipt = relocation._read_with_digests(history)
    if receipt is None:
        raise ValueError("The installed archive relocation signature is invalid.")
    _, previous, hashes = receipt
    old_digest = hashlib.sha256(old_bytes).hexdigest()
    raw, evidence_identity = old_bytes, None
    if evidence is not None:
        raw, evidence_identity = snapshot._read_private(evidence, _MAX_REPORT_BYTES)
        baseline = json.loads(raw, object_pairs_hook=snapshot._unique)
        if not isinstance(baseline, dict) or baseline.get("candidate_receipt_sha256") != old_digest:
            raise ValueError("Historical verification does not identify the installed proof.")
        if hashes is not None and hashes != baseline.get("verified_sha256"):
            raise ValueError("Historical verification differs from the signed file digests.")
        hashes = baseline.get("verified_sha256")
    if not relocation.valid_digests(hashes, previous):
        raise ValueError("Historical verification does not cover the complete installed proof.")
    checked_names = sorted(set(relocation._DEPENDENCIES) | set.union(*relocation._DEPENDENCIES.values()))
    observed = {name: bank._identity(history.with_name(name), optional=True) for name in checked_names}
    if {name for name, identity in observed.items() if identity is not None} != set(previous):
        raise ValueError("The archive has a different set of eligible artifacts from the installed proof.")
    devices = previous[relocation.HISTORY]["current"]["dev"], observed[relocation.HISTORY]["dev"]
    if remount_only and (
        evidence is not None or devices[0] == devices[1]
        or any(not _on_new_device(record["current"], observed[name], devices)
               for name, record in previous.items() if name != _BANK)
    ):
        raise ValueError("The archive change is not a device-only remount.")

    verified, candidate = {}, {}
    bank_evidence = None
    for name in sorted(previous, key=lambda item: item == _BANK):
        record = previous[name]
        verified[name] = _verify_file(history.with_name(name), observed[name])
        if verified[name] != hashes[name]:
            if name != _BANK or _on_new_device(record["current"], observed[name], devices):
                raise ValueError(f"The historical full-file digest differs for {name}.")
            try:
                bank_evidence = _signed_bank_pin(history, observed[name], verified[name])
            except FileNotFoundError:
                pass
            if bank_evidence is None:
                try:
                    bank_evidence = _revalidate_published_bank(history, previous, observed)
                except FileNotFoundError:
                    pass
            if bank_evidence is None or (
                remount_only and not _on_new_device(bank_evidence.pin, observed[name], devices)
            ):
                raise ValueError("The changed Mac bank lacks a matching signed full-file digest or verified seal.")
            record = {"previous": bank_evidence.pin}
        elif remount_only and not _on_new_device(record["current"], observed[name], devices):
            raise ValueError("The Mac bank changed beyond its device identity.")
        candidate[name] = {**record, "current": observed[name]}
    readers = _verify_reader_pins(history, previous, candidate, observed)
    body = snapshot._json({
        "version": relocation.HASHED_VERSION, "files": candidate, "verified_sha256": verified,
    })
    encoded = hmac.digest(key, relocation.DOMAIN + body, "sha256") + body
    if len(encoded) > relocation.MAX_BYTES:
        raise ValueError("The relocation proof exceeds its byte budget.")
    report = {
        "version": VERSION,
        "state": "verified",
        "previous_receipt_sha256": old_digest,
        "candidate_receipt_sha256": hashlib.sha256(encoded).hexdigest(),
        "prior_verification_sha256": hashlib.sha256(raw).hexdigest(),
        "verified_sha256": verified,
        "requires_relocation": encoded != old_bytes,
    }
    plan = _VerifiedRelocation(
        history, evidence, key_path, old_bytes, encoded, old_identity, signer_identity,
        evidence_identity, observed, readers, bank_evidence, report,
    )
    if not plan.unchanged():
        raise ValueError("The archive, signer, or evidence changed during verification.")
    return plan


@contextmanager
def _guards(local_store_root, history):
    registry = WechatRefreshReceipts(history.parent / "browser_cache" / "refresh_receipts")
    registry._owner_directory(create=True)
    try:
        lease = registry._open_active()
    except FileNotFoundError:
        lease = registry._open_active(create=True)
    global_path = global_guard._path(local_store_root)
    with lease:
        lock_file(lease, blocking=False)
        try:
            with global_guard._open(global_path, create=True) as global_lease:
                global_guard._verify(global_lease, global_path)
                lock_file(global_lease, blocking=False)
                try:
                    with bank._publication_scope(history) as publication:
                        def verify():
                            if (owner_only_problem(registry.active_path) or not os.path.samestat(
                                os.fstat(lease.fileno()), registry.active_path.lstat(),
                            )):
                                raise ValueError("The web refresh lock changed during verification.")
                            global_guard._verify(global_lease, global_path)
                            bank._require_publication_guard(publication, history)

                        verify()
                        yield verify
                finally:
                    unlock_file(global_lease)
        finally:
            unlock_file(lease)


def _sync_directory(directory):
    if os.name != "nt":
        descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def publish(history, prior_verification, workstation):
    """Publish only the verified proof while coordinating with archive writers."""
    history = Path(history).absolute()
    workstation = Path(workstation).absolute()
    local_store_root = history.parents[2]
    if workstation.resolve().is_relative_to(local_store_root.resolve()):
        raise ValueError("The rollback workstation must be outside the active local store.")
    with _guards(local_store_root, history) as verify_guards:
        return _publish_verified(prepare(history, prior_verification), workstation, verify_guards)


def _publish_verified(plan, workstation, verify_guards):
    history = plan.history
    if not plan.unchanged():
        raise ValueError("The archive changed after verification.")
    if not plan.report["requires_relocation"]:
        return {**plan.report, "state": "unchanged"}

    def unchanged():
        verify_guards()
        return plan.unchanged()

    if workstation is None:
        directory = history.parent / "browser_cache"
        snapshot._directory_identity(directory)
        workstation = Path(tempfile.mkdtemp(prefix="remount-", dir=directory))
    else:
        workstation.mkdir(mode=0o700)
    ensure_owner_only_directory(workstation)
    for name, encoded in (
        ("previous-archive-relocation.proof", plan.old_bytes),
        ("verified-remount-candidate.proof", plan.new_bytes),
        ("verification.json", snapshot._json(plan.report)),
    ):
        if not snapshot._write_private_cache(workstation / name, encoded, unchanged, prefix=".relocation-"):
            raise ValueError("The archive changed before rollback evidence was secured.")
    _sync_directory(workstation)
    _sync_directory(workstation.parent)
    proof_path = history.with_name(relocation.FILENAME)
    if not snapshot._write_private_cache(proof_path, plan.new_bytes, unchanged, prefix=".relocation-"):
        raise ValueError("The archive changed before proof publication.")
    _sync_directory(history.parent)
    effective = snapshot._read_private(proof_path, relocation.MAX_BYTES)[0]
    if (effective != plan.new_bytes or relocation._read(history) is None
            or not plan.readers_match() or not plan._same_inputs()):
        raise ValueError("The proof was replaced but readback failed. Check the workstation evidence.")
    return {**plan.report, "state": "published"}


def recover_after_remount(history):
    """Refresh a signed local baseline on macOS from the background worker only."""
    if sys.platform != "darwin":
        return False
    history = Path(history).absolute()
    receipt = relocation._read_with_digests(history)
    if receipt is None or receipt[2] is None:
        return False
    previous = receipt[1][relocation.HISTORY]["current"]
    if previous["dev"] == bank._identity(history)["dev"]:
        return False
    with _guards(history.parents[2], history) as verify_guards:
        plan = prepare(history, remount_only=True)
        return _publish_verified(plan, None, verify_guards)["state"] == "published"
