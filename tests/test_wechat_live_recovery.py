"""Check additive locator recovery with isolated, authenticated snapshot fixtures.

Code version: v1.0.0-codex.0
"""

import hashlib
import sqlite3
from types import SimpleNamespace

import pytest

from app.core import wechat_live_recovery as recovery
from app.core.wechat_live_media import retained_destination
from app.core.wechat_mac_refresh_source import AuthenticatedDatabase, RefreshError, _source_receipt
from tests import test_wechat_live_media as samples


fixture = samples.fixture
OWNER, PEER = samples.OWNER, samples.PEER
RAW = f'{PEER}:\n<msg><emoji md5="{samples._md5(samples.PNG)}"/></msg>'


def _publish(item):
    original = samples._original("sticker")
    del original["message"]["resource"]["checksum_md5"]
    original["message"]["content_sha256"] = hashlib.sha256(RAW.encode()).hexdigest()
    item.publish(original)
    item.publish(samples._notice())
    item.tick()


def _configure(item, monkeypatch, problem=""):
    reference = SimpleNamespace(
        account_id=OWNER, account_directory=item.native.name, relative_path=samples.SHARD,
    )
    registry = SimpleNamespace(references=lambda owner, load_keys: [reference])
    monkeypatch.setattr(recovery, "KeyRegistry", lambda: registry)

    def snapshot(ref):
        if problem == "unavailable":
            raise RefreshError("Unavailable.")
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE Name2Id(user_name TEXT,is_session INTEGER)")
        db.executemany("INSERT INTO Name2Id VALUES (?,1)", [(OWNER,), (PEER,), ("other",)])
        table = recovery._table("other" if problem == "peer" else PEER)
        db.execute(f"CREATE TABLE {table}(local_id INTEGER, local_type INTEGER, real_sender_id INTEGER, "
                   "message_content TEXT)")
        db.execute(f"INSERT INTO {table} VALUES(1234,?,?,?)", (
            34 if problem == "type" else 47, 3 if problem == "sender" else 2, RAW + (" " if problem == "bytes" else ""),
        ))
        source = _source_receipt(ref, "1" * 64, "2" * 64, dict(
            encrypted_pages_authenticated=problem != "unauthenticated", output_page_count=1,
            authenticated_output_page_count=1, lock_byte_page_count=0,
        ))
        directory = "different" if problem == "account" else ref.account_directory
        db.execute("PRAGMA query_only=ON")
        return AuthenticatedDatabase(db, source, directory, True, "stale_salt_tail")

    monkeypatch.setattr(recovery, "read_database_with_retry", snapshot)


def test_supplement_is_additive_idempotent_and_promotes_only_a_verified_recall(fixture, monkeypatch):
    item = fixture
    _publish(item)
    _configure(item, monkeypatch)
    digest = samples._md5(samples.PNG)
    path = item.native / "cache/2026-04/Emoticon" / digest[:2] / digest
    path.parent.mkdir(parents=True)
    path.write_bytes(b"native opaque bytes" * 5)
    before = item.db.execute("SELECT * FROM events").fetchall()
    checkpoints = item.db.execute("SELECT * FROM checkpoints").fetchall()
    assert not recovery.recover_media_locators(item.root, OWNER, through_sequence=1)["eligible"]
    preview = recovery.recover_media_locators(item.root, OWNER)
    assert preview["matched"] == 1 and preview["partial_shards"] == 1 and not preview["added"]
    assert not item.db.execute("SELECT * FROM media_locators").fetchall()
    assert recovery.recover_media_locators(item.root, OWNER, apply=True)["added"] == 1
    assert recovery.recover_media_locators(item.root, OWNER, apply=True)["added"] == 0
    assert before == item.db.execute("SELECT * FROM events").fetchall()
    assert checkpoints == item.db.execute("SELECT * FROM checkpoints").fetchall()
    record = item.db.execute("SELECT * FROM media_locator_evidence").fetchone()
    assert record["event_id"] == before[0]["id"] and record["notice_id"] == before[1]["id"]
    assert record["checksum_md5"] == digest and record["snapshot_id"].startswith("committed-")
    item.tick()
    assert not samples._receipt(item)
    item.tick(1)
    assert samples._receipt(item)["suffix"] == ".dat"
    assert retained_destination(item.root, record["event_id"])["path"].read_bytes() == path.read_bytes()


@pytest.mark.parametrize("problem", ["peer", "sender", "bytes", "type", "account", "unauthenticated", "unavailable"])
def test_another_source_cannot_replace_missing_originals(fixture, monkeypatch, problem):
    _publish(fixture)
    _configure(fixture, monkeypatch, problem)
    report = recovery.recover_media_locators(fixture.root, OWNER, apply=True)
    assert report["eligible"] == 1 and not report["matched"] and not report["added"]
    assert not fixture.db.execute("SELECT 1 FROM media_locators").fetchone()


def test_cache_replicas_must_agree_when_the_message_month_is_missing(fixture):
    digest = samples._md5(samples.PNG)
    paths = []
    for month in ("2026-03", "2026-04"):
        path = fixture.native / "cache" / month / "Emoticon" / digest[:2] / digest
        path.parent.mkdir(parents=True)
        path.write_bytes(b"opaque file " * 12)
        paths.append(path)
    ref = dict(unix_timestamp=samples.NOW, kind="sticker", checksum_md5=digest)
    assert fixture.worker._source(ref) == paths[0]
    paths[1].write_bytes(b"opaque file " * 13)
    assert fixture.worker._source(ref) is None
