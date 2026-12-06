#!/usr/bin/env python3
"""Validate an owner-supplied Mac WeChat database key against local message shards.

Code version: v1.0.0-codex.0
"""

from __future__ import annotations

import argparse
from getpass import GetPassWarning, getpass
import hashlib
import json
import os
from pathlib import Path
import sys
import warnings

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import wechat_mac_refresh_cipher as cipher
from app.core import wechat_mac_refresh_source as source
from app.core.job_lock import CacheTaskLock
from app.core.owner_only_files import (
    owner_only_directory_problem,
    write_owner_only_text,
)


VERSION = "v1.0.0-codex.0"


class KeyImportError(ValueError):
    """A fixed operator-facing import error that contains no private data."""


def _read_first_page(path):
    before = source.identity(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if (opened.st_dev, opened.st_ino) != before[:2]:
            raise KeyImportError("A native database changed during verification.")
        page = handle.read(cipher.PAGE_SIZE)
    if source.identity(path) != before:
        raise KeyImportError("A native database changed during verification.")
    return page, before


def _inspect(registry, account_id, account_directory, raw_key):
    existing = {
        reference.database_path: reference.key
        for reference in registry.references(
            account_id, load_keys=True, account_directory=account_directory,
        )
    }
    matches, additions = {}, []
    databases = registry.message_databases(account_directory)
    if len(databases) > source.MAX_KEY_RECORDS:
        raise KeyImportError("The native directory exceeds the key registry row limit.")
    for database in databases:
        page, recorded_identity = _read_first_page(database)
        try:
            page_key = cipher.derive_verified_database_key(raw_key, page)
        except cipher.RecoveryError:
            continue
        matches[database] = recorded_identity
        if database in existing:
            if existing[database] != page_key:
                raise KeyImportError("A verified shard conflicts with an existing key record.")
            continue
        additions.append({
            "archive_account_id": account_id,
            "account_directory": account_directory,
            "relative_path": database.relative_to(
                registry.native_root / account_directory,
            ).as_posix(),
            "database_path": str(database),
            "enc_key": page_key.hex(),
            "verification": "sqlcipher4-main-page-one-hmac-sha512",
        })
    return matches, additions, len(databases)


def _publish(registry, account_directory, matches, additions):
    directory_id = hashlib.sha256(account_directory.encode()).hexdigest()[:32]
    directory = registry.key_root / ("macos-import-" + directory_id)
    vault = directory / "verified-db-keys-imported.jsonl"
    files = tuple(registry.key_root.glob("macos-*/verified-db-keys*.jsonl"))
    if len(files) + (vault not in files) > source.MAX_KEY_FILES:
        raise KeyImportError("The import exceeds the key registry file limit.")
    previous = b""
    total_rows = len(additions)
    for path in files:
        content = source.read_stable(path, source.MAX_VAULT_BYTES, private=True)
        total_rows += sum(bool(line.strip()) for line in content.splitlines())
        if path == vault:
            previous = content
    payload = previous.rstrip(b"\r\n") + (b"\n" if previous else b"")
    payload += "".join(json.dumps(row, sort_keys=True) + "\n" for row in additions).encode()
    if total_rows > source.MAX_KEY_RECORDS or len(payload) > source.MAX_VAULT_BYTES:
        raise KeyImportError("The import exceeds the key registry size limit.")
    if any(source.identity(path) != recorded for path, recorded in matches.items()):
        raise KeyImportError("A native database changed before the import was published.")
    directory.mkdir(mode=0o700, exist_ok=True)
    if owner_only_directory_problem(directory):
        raise KeyImportError("The destination directory must be owner-only.")
    write_owner_only_text(vault, payload.decode())


def import_key(registry, account_id, account_directory, raw_key, *, apply=False):
    """Verify only sources in the selected directory and publish derived keys atomically."""
    if not source.matches_native_account_directory(account_id, account_directory):
        raise KeyImportError("Select the exact native directory for the archived account.")
    if not isinstance(raw_key, bytes) or len(raw_key) != 32:
        raise KeyImportError("Provide a 32-byte raw database key.")

    def inspect_and_report():
        matches, additions, total = _inspect(
            registry, account_id, account_directory, raw_key,
        )
        if apply and additions:
            _publish(registry, account_directory, matches, additions)
        return {
            "message_shards": total,
            "verified_shards": len(matches),
            "unverified_shards": total - len(matches),
            "already_configured_shards": len(matches) - len(additions),
            "importable_shards": len(additions),
            "imported_shards": len(additions) if apply else 0,
        }

    if not apply:
        return inspect_and_report()
    registry.key_root.parent.mkdir(parents=True, exist_ok=True)
    source._checked_path(registry.key_root.parent)
    registry.key_root.mkdir(mode=0o700, exist_ok=True)
    if owner_only_directory_problem(registry.key_root):
        raise KeyImportError("The local key registry directory must be owner-only.")
    lock_path = registry.key_root / ".database-key-import.lock"
    if lock_path.exists() or lock_path.is_symlink():
        source.identity(lock_path)
    lock = CacheTaskLock(lock_path)
    if not lock.acquire("wechat_database_key_import"):
        raise KeyImportError("Another database key import is running.")
    try:
        return inspect_and_report()
    finally:
        lock.release()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--account", required=True, help="Archived account username")
    parser.add_argument("--directory", required=True, help="Exact native account directory name")
    parser.add_argument(
        "--key-file", type=Path, help="Owner-only file containing 64 hexadecimal digits",
    )
    parser.add_argument(
        "--apply", action="store_true", help="Save newly verified keys in the local registry",
    )
    args = parser.parse_args(argv)
    if sys.platform != "darwin":
        parser.exit(1, "The local Mac WeChat key registry requires macOS.\n")
    try:
        if args.key_file is None:
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                key_text = getpass("Raw database key: ").strip()
        else:
            key_text = source.read_stable(
                args.key_file.expanduser().absolute(), 128, private=True,
            ).decode("ascii").strip()
        if source._HEX_KEY.fullmatch(key_text) is None:
            raise KeyImportError("Provide exactly 64 hexadecimal digits.")
        result = import_key(
            source.KeyRegistry(), args.account, args.directory, bytes.fromhex(key_text),
            apply=args.apply,
        )
    except KeyImportError as error:
        parser.exit(1, str(error) + "\n")
    except (EOFError, GetPassWarning, OSError, ValueError):
        parser.exit(1, "The supplied key, native sources, or local registry could not be safely read.\n")
    print(json.dumps(result, sort_keys=True))
    return 0 if result["verified_shards"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
