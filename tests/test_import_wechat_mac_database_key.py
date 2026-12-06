"""Verify owner-provided database keys using synthetic encrypted sources.

Code version: v1.0.0-codex.0
"""

import hashlib
import sys

import pytest

from app.core.owner_only_files import owner_only_problem
from app.core.wechat_mac_refresh_source import KeyRegistry, read_database
from scripts.import_wechat_mac_database_key import KeyImportError, import_key
from tests.test_wechat_mac_refresh_cipher import encrypt_page, plain_page


pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="Uses macOS CommonCrypto")

OWNER = "wxid_key_import"
DIRECTORY = OWNER + "_1234"
RAW_KEY = bytes(range(32))


def _database(registry, directory, ordinal, raw_key):
    salt = bytes([ordinal + 1]) * 16
    page_key = hashlib.pbkdf2_hmac("sha512", raw_key, salt, 256_000, 32)
    root = registry.native_root / directory / "db_storage/message"
    root.mkdir(parents=True, exist_ok=True)
    database = root / f"message_{ordinal}.db"
    database.write_bytes(encrypt_page(plain_page(1, marker=ordinal + 10, count=1), 1, page_key, salt))
    return database, page_key


def test_import_verifies_each_shard_and_only_adds_current_account_matches(tmp_path):
    registry = KeyRegistry(key_root=tmp_path / "Keys", native_root=tmp_path / "native")
    first, first_key = _database(registry, DIRECTORY, 0, RAW_KEY)
    second, second_key = _database(registry, DIRECTORY, 1, RAW_KEY)
    _database(registry, DIRECTORY, 2, bytes(reversed(RAW_KEY)))
    _database(registry, OWNER + "_5678", 0, RAW_KEY)
    original = first.read_bytes()

    result = import_key(registry, OWNER, DIRECTORY, RAW_KEY)
    assert result == {
        "message_shards": 3,
        "verified_shards": 2,
        "unverified_shards": 1,
        "already_configured_shards": 0,
        "importable_shards": 2,
        "imported_shards": 0,
    }
    assert not registry.key_root.exists()

    result = import_key(registry, OWNER, DIRECTORY, RAW_KEY, apply=True)
    assert result["imported_shards"] == 2
    vault, = registry.key_root.glob("macos-*/verified-db-keys*.jsonl")
    assert not owner_only_problem(vault)
    contents = vault.read_bytes()
    assert RAW_KEY.hex().encode() not in contents
    assert first_key != second_key
    references = registry.references(OWNER, load_keys=True)
    assert [(value.database_path, value.key) for value in references] == [
        (first, first_key), (second, second_key),
    ]
    assert registry.references("wxid_key", load_keys=True) == []
    database = read_database(references[1])
    try:
        assert database.connection.execute("PRAGMA user_version").fetchone()[0] == 11
    finally:
        database.close()

    result = import_key(registry, OWNER, DIRECTORY, RAW_KEY, apply=True)
    assert (result["imported_shards"], result["already_configured_shards"]) == (0, 2)
    assert first.read_bytes() == original
    assert vault.read_bytes() == contents


def test_import_rejects_cross_directory_and_never_saves_a_wrong_key(tmp_path):
    registry = KeyRegistry(key_root=tmp_path / "Keys", native_root=tmp_path / "native")
    _database(registry, DIRECTORY, 0, RAW_KEY)
    with pytest.raises(KeyImportError, match="exact native directory"):
        import_key(registry, "wxid_other", DIRECTORY, RAW_KEY, apply=True)
    with pytest.raises(KeyImportError, match="exact native directory"):
        import_key(registry, "wxid_key", DIRECTORY, RAW_KEY, apply=True)
    assert not registry.key_root.exists()
    result = import_key(registry, OWNER, DIRECTORY, bytes(32), apply=True)
    assert result["verified_shards"] == 0
    assert not list(registry.key_root.glob("macos-*/verified-db-keys*.jsonl"))
