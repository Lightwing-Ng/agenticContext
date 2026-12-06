"""Verify exact Mac session, contact, and message evidence for discovered groups.

Code version: v1.1.0-codex.0
"""

from contextlib import closing
from copy import deepcopy
import json
import sqlite3

import pytest

from app.core import wechat_mac_group_discovery as discovery
from app.core import wechat_mac_refresh_source as native
from app.core.owner_only_files import write_owner_only_text
from app.core.wechat_mac_refresh_projection import _table, prepare_source_context
from tests.test_wechat_identity import _blob


OWNER = "wxid_discovery_owner"
ADMIN = "wxid_discovery_admin"
ROOM = "123456@chatroom"
SAME_TITLE = "654321@chatroom"
DIRECTORY = OWNER + "_a1b2"
TITLE = "Two rooms share this name"
MESSAGE_PATH = "db_storage/message/message_2.db"


def _database(reference, *, tail="none"):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    receipt = native._source_receipt(
        reference, "a" * 64, "b" * 64,
        {
            "encrypted_pages_authenticated": True,
            "output_page_count": 1,
            "authenticated_output_page_count": 1,
            "lock_byte_page_count": 0,
        },
    )
    return native.AuthenticatedDatabase(
        connection, receipt, reference.account_directory, tail != "none", tail,
    )


def _session(reference):
    database = _database(reference)
    connection = database.connection
    connection.executescript(
        "CREATE TABLE SessionTable(username TEXT,last_timestamp INTEGER);"
        "CREATE TABLE Name2Id(user_name TEXT);"
    )
    connection.executemany(
        "INSERT INTO SessionTable VALUES(?,?)",
        ((ROOM, 1_796_196_628), (SAME_TITLE, 1_796_196_627)),
    )
    connection.executemany("INSERT INTO Name2Id VALUES(?)", ((ROOM,), (SAME_TITLE,)))
    return database


def _contact(reference):
    database = _database(reference)
    connection = database.connection
    connection.executescript(
        "CREATE TABLE chat_room(id INTEGER PRIMARY KEY,username TEXT,owner TEXT,ext_buffer BLOB);"
        "CREATE TABLE chatroom_member(room_id INTEGER,member_id INTEGER);"
        "CREATE TABLE name2id(username TEXT PRIMARY KEY);"
        "CREATE TABLE contact(id INTEGER PRIMARY KEY,username TEXT,nick_name TEXT,"
        "is_in_chat_room INTEGER,delete_flag INTEGER);"
    )
    for index, username in enumerate((OWNER, ADMIN), 1):
        connection.execute("INSERT INTO name2id(rowid,username) VALUES(?,?)", (index, username))
        connection.execute("INSERT INTO contact VALUES(?,?,?,0,0)", (index, username, username))
    for index, room in enumerate((ROOM, SAME_TITLE), 10):
        members = b"".join(_blob(1, _blob(1, username)) for username in (OWNER, ADMIN))
        connection.execute("INSERT INTO name2id(rowid,username) VALUES(?,?)", (index, room))
        connection.execute("INSERT INTO contact VALUES(?,?,?,1,0)", (index, room, TITLE))
        connection.execute("INSERT INTO chat_room VALUES(?,?,?,?)", (index, room, ADMIN, members))
        connection.executemany("INSERT INTO chatroom_member VALUES(?,?)", ((index, 1), (index, 2)))
    return database


def _shard(reference, *, room=ROOM, names=(ROOM,), add_row=True, tail="none"):
    database = _database(reference, tail=tail)
    connection = database.connection
    connection.execute("CREATE TABLE Name2Id(user_name TEXT,is_session INTEGER)")
    connection.executemany("INSERT INTO Name2Id VALUES(?,1)", [(OWNER,), *((name,) for name in names)])
    table = _table(room)
    connection.execute(f"CREATE TABLE {table}(local_id INTEGER PRIMARY KEY)")
    if add_row:
        connection.execute(f"INSERT INTO {table} VALUES(1)")
    return database


@pytest.fixture
def configured(tmp_path, monkeypatch):
    registry = native.KeyRegistry(key_root=tmp_path / "keys", native_root=tmp_path / "native")
    paths = (
        "db_storage/session/session.db",
        "db_storage/contact/contact.db",
        MESSAGE_PATH,
    )
    rows = []
    for relative in paths:
        path = registry.native_root / DIRECTORY / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"Encrypted source placeholder")
        rows.append({
            "archive_account_id": OWNER,
            "account_directory": DIRECTORY,
            "relative_path": relative,
            "database_path": str(path),
            "enc_key": "ab" * 32,
            "verification": "mock-authenticated-source",
        })
    vault = registry.key_root / "macos-fixture/verified-db-keys-fixture.jsonl"
    vault.parent.mkdir(parents=True)
    write_owner_only_text(vault, "".join(json.dumps(row) + "\n" for row in rows))
    constructors = {paths[0]: _session, paths[1]: _contact}
    monkeypatch.setattr(native, "read_database", lambda ref, **_: constructors[ref.relative_path](ref))
    return registry, constructors, vault, rows


def test_discovery_requires_exact_shared_peer_and_keeps_message_registry_scoped(configured):
    registry, _, _, _ = configured
    assert [reference.relative_path for reference in registry.references(OWNER)] == [MESSAGE_PATH]
    assert all(reference.key is None for reference in registry.references(OWNER, discovery=True))
    candidates = discovery.discover_mac_groups(OWNER, registry)
    assert set(candidates) == {ROOM, SAME_TITLE}
    assert all(candidate.title == TITLE for candidate in candidates.values())
    assert set(discovery.discover_mac_groups(OWNER, registry, known_peers={SAME_TITLE})) == {ROOM}
    assert set(discovery.discover_mac_groups(OWNER, registry, only_peers={ROOM})) == {ROOM}
    assert discovery.discover_mac_groups(OWNER, registry, only_peers={"999999@chatroom"}) == {}
    ref = registry.references(OWNER, load_keys=True)[0]
    with closing(_shard(ref, names=(SAME_TITLE,))) as unrelated:
        assert discovery.authenticate_group(candidates[ROOM], unrelated) is None
    with closing(_shard(ref)) as authenticated:
        context = prepare_source_context(OWNER, authenticated)
        proof = discovery.authenticate_group(candidates[ROOM], authenticated, context=context)
    message = proof["message"]
    assert discovery.validate_group_discovery_proof(
        proof, account_id=OWNER, peer_id=ROOM,
        source=dict(message["source"], account_directory=DIRECTORY),
        peer_proof=message["peer_proof"],
    ) == TITLE
    assert "enc_key" not in repr(proof) and "ab" * 32 not in repr(proof)


def test_discovery_requires_current_membership_and_unambiguous_session(configured):
    registry, sources, _, _ = configured

    def contact_missing_viewer(ref):
        database = _contact(ref)
        database.connection.execute("DELETE FROM chatroom_member WHERE room_id=10 AND member_id=1")
        return database

    def session_duplicate(ref):
        database = _session(ref)
        database.connection.execute("INSERT INTO Name2Id VALUES(?)", (SAME_TITLE,))
        return database

    sources["db_storage/contact/contact.db"] = contact_missing_viewer
    sources["db_storage/session/session.db"] = session_duplicate
    assert discovery.discover_mac_groups(OWNER, registry) == {}


@pytest.mark.parametrize("relative", [
    "db_storage/session/session.db",
    "db_storage/contact/contact.db",
])
def test_discovery_retries_live_metadata_then_recovers(configured, monkeypatch, relative):
    registry, sources, _, _ = configured
    original = sources[relative]
    attempts = 0
    delays = []

    def changing_source(reference):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise native.SourceSnapshotChanged("The synthetic source changed.")
        return original(reference)

    sources[relative] = changing_source
    monkeypatch.setattr(native, "sleep", delays.append)
    assert set(discovery.discover_mac_groups(OWNER, registry)) == {ROOM, SAME_TITLE}
    assert attempts == 3 and delays == [0.2, 0.4]


@pytest.mark.parametrize("during_wait", [False, True])
def test_discovery_checks_cancellation_before_retrying_metadata(configured, monkeypatch, during_wait):
    registry, sources, _, _ = configured
    attempts = 0
    waits = 0

    class Cancelled(Exception):
        pass

    def changing_source(_reference):
        nonlocal attempts
        attempts += 1
        raise native.SourceSnapshotChanged("The synthetic source changed.")

    def check_cancel():
        retries_started = waits if during_wait else attempts
        if retries_started:
            raise Cancelled

    def wait(_delay):
        nonlocal waits
        waits += 1

    sources["db_storage/session/session.db"] = changing_source
    monkeypatch.setattr(native, "sleep", wait)
    with pytest.raises(Cancelled):
        discovery.discover_mac_groups(OWNER, registry, check_cancel=check_cancel)
    assert attempts == 1
    assert waits == int(during_wait)


def test_discovery_rejects_conflicting_declared_owner(configured):
    registry, _, vault, rows = configured
    rows[0]["archive_account_id"] = "wxid_another_owner"
    write_owner_only_text(vault, "".join(json.dumps(row) + "\n" for row in rows))
    with pytest.raises(native.RefreshError, match="account binding"):
        discovery.discover_mac_groups(OWNER, registry)


def test_shard_group_proof_rejects_empty_ambiguous_and_unverified_tables(configured):
    registry, _, _, _ = configured
    candidate = discovery.discover_mac_groups(OWNER, registry)[ROOM]
    reference = registry.references(OWNER, load_keys=True)[0]
    with closing(_shard(reference, add_row=False)) as empty:
        assert discovery.authenticate_group(candidate, empty) is None
    with closing(_shard(reference, names=(ROOM, ROOM))) as ambiguous:
        assert discovery.authenticate_group(candidate, ambiguous) is None
    with closing(_shard(reference, tail="incomplete_frame")) as torn:
        with pytest.raises(native.RefreshError, match="unverified source boundary"):
            discovery.authenticate_group(candidate, torn)


@pytest.mark.parametrize("changed", ["peer", "title", "table", "directory", "contact_scope", "wal"])
def test_packet_readback_rejects_rediscovery_proof_substitution(configured, changed):
    registry, _, _, _ = configured
    candidate = discovery.discover_mac_groups(OWNER, registry)[ROOM]
    with closing(_shard(registry.references(OWNER, load_keys=True)[0])) as authenticated:
        proof = discovery.authenticate_group(candidate, authenticated)
    message = proof["message"]
    source = dict(deepcopy(message["source"]), account_directory=DIRECTORY)
    peer = ROOM
    if changed == "peer":
        peer = SAME_TITLE
    elif changed == "title":
        proof["contact"]["row"]["title"] = "other room"
    elif changed == "table":
        source["table"] = _table(SAME_TITLE)
    elif changed == "directory":
        source["account_directory"] = OWNER + "_ffff"
    elif changed == "contact_scope":
        proof["contact"]["source"]["database_relative_path"] = MESSAGE_PATH
    elif changed == "wal":
        message["wal_tail_status"] = "incomplete_frame"

    with pytest.raises(ValueError):
        discovery.validate_group_discovery_proof(
            proof, account_id=OWNER, peer_id=peer, source=source, peer_proof=message["peer_proof"],
        )
