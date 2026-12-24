"""Exercise media retention with disposable accounts, files and commit receipts.

Code version: v1.0.3-codex.0
"""

from contextlib import closing
import hashlib
import json
import os
import sqlite3
import sys
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from app.core import wechat_live_media as media
from app.core import wechat_live_capture as monitor
from app.core.owner_only_files import owner_only_directory_problem, owner_only_problem
from app.core.wechat_live_source import LiveShard
from app.core.wechat_live_recalls import live_recall_summary
from app.core.wechat_live_store import LiveStore, direct_session
from app.core.wechat_mac_resources import WechatMacResourceResolver
from tests import test_wechat_live_store as events
from tests.test_wechat_conversation_events import OWNER, PEER


SHARD = "db_storage/message/message_1.db"
NOW = 1_778_480_608
PNG = b"\x89PNG\r\n\x1a\n" + b"fixture" * 8
MP4 = b"\x00\x00\x00\x20ftypisom" + b"fixture" * 8


def _md5(data):
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def _original(kind="image", checksum=None, **overrides):
    event = events._event(f"[{kind}]")
    message = event["message"]
    del message["native_text"]
    typ = {"image": 3, "sticker": 47, "video": 43}[kind]
    message.update(create_time=NOW, local_type=typ, resource={
        "kind": kind, "native_time": NOW, "checksum_md5": checksum or _md5(PNG), **overrides,
    })
    return event


def _notice(*, explicit=False, target="127", **overrides):
    event = events._event("Recalled", recall=True)
    msg = event["message"]
    msg.update(create_time=NOW, **overrides)
    msg["native_text"]["system_source_ids"] = {"newmsgid": target} if explicit else {}
    return event


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    root = tmp_path / "private"
    resolver = WechatMacResourceResolver(root, home=tmp_path / "home")
    native = resolver.modern_root / (OWNER + "_abcd")
    image = native / "msg/attach" / _md5(PEER.encode()) / "2026-05/Img"
    image.mkdir(parents=True)
    clock = [NOW]
    monkeypatch.setattr(media, "time", lambda: clock[0])
    monkeypatch.setattr(media, "monotonic", lambda: clock[0])
    with closing(LiveStore(root)) as store:
        store.route_saved_groups(OWNER)
        with closing(sqlite3.connect(store.path)) as db:
            db.row_factory = sqlite3.Row
            def new_worker():
                return media.LiveMediaRetention(root, OWNER, native, resolver=resolver)
            worker = new_worker()

            def publish(*rows, shard=SHARD):
                frame = db.execute("SELECT count(*) FROM events").fetchone()[0] + 1
                store.publish(OWNER, shard, {"frame": frame}, rows)

            def tick(seconds=0):
                clock[0] += seconds
                worker._step(db)

            yield SimpleNamespace(
                root=root, db=db, resolver=resolver, native=native, image=image,
                path=image / (_md5(PNG) + ".png"), worker=worker, new_worker=new_worker,
                tick=tick, publish=publish, clock=clock,
            )
            worker.close()


def _receipt(fixture, table="retained_media"):
    return fixture.db.execute(f"SELECT * FROM {table}").fetchone()


@pytest.mark.parametrize(("typ", "tag", "kind"), [
    (3, "img", "image"), (43, "videomsg", "video"), (47, "emoji", "sticker"), (62, "videomsg", "video"),
])
def test_typed_xml_locators_never_copy_arbitrary_payload(typ, tag, kind):
    digest = _md5(PNG)
    node = f'<{tag} md5="{digest.upper()}" cdnurl="https://invalid.example" />'
    for raw, expected in [
        (f"{PEER}:\n<msg>{node}</msg>", digest),
        (f"<msg>{node}{node}</msg>", ""),
        (f"another:\n<msg>{node}</msg>", ""),
        (f"<msg><nested>{node}</nested></msg>", ""),
        ("<msg><emoji md5='../invalid'/></msg>", ""),
        (b"\xff", ""),
    ]:
        msg = {"local_type": typ, "sender_id": PEER, "resource": {"kind": kind}}
        media.add_media_locator({"message_content": raw, "compression_marker": None}, msg)
        assert msg["resource"].get("checksum_md5", "") == expected
        assert "invalid.example" not in json.dumps(msg)


def test_rolling_copy_survives_recall_restart_and_replay(fixture):
    item = fixture
    item.path.write_bytes(PNG)
    item.publish(_original())
    item.tick()
    pending = _receipt(item, "pending_media")
    staged = media._destination(item.root, pending, pending=True)
    assert not owner_only_directory_problem(staged.parent)
    assert not owner_only_problem(staged)
    assert staged.read_bytes() == PNG
    assert not _receipt(item)
    assert media.retained_destination(item.root, pending["event_id"]) is None
    item.path.unlink()
    item.publish(_notice())
    item.clock[0] += media._WINDOW + 1
    # On restart replay matching notices before dropping stale staging files.
    item.new_worker()._step(item.db)
    receipt = _receipt(item)
    assert receipt["event_id"] == pending["event_id"]
    assert not staged.exists() and not _receipt(item, "pending_media")
    assert receipt["sha256"] == hashlib.sha256(PNG).hexdigest()
    assert media.retained_file_exists(item.root, receipt)
    dest = media.retained_destination(item.root, receipt["event_id"])
    assert dest["evidence"] == "retained_verified_original"
    assert dest["path"].read_bytes() == PNG
    assert not owner_only_problem(dest["path"])
    if sys.platform != "win32":
        assert dest["path"].stat().st_mode & 0o077 == 0
    item.new_worker()._step(item.db)
    assert item.db.execute("SELECT count(*) FROM retained_media").fetchone()[0] == 1
    dest["path"].write_bytes(PNG[:-1] + b"!")
    assert media.retained_destination(item.root, receipt["event_id"]) is None


def test_startup_does_not_stage_old_images_from_the_display_time_zone(fixture):
    item = fixture
    item.path.write_bytes(PNG)
    item.publish(_original())
    item.tick(media._WINDOW + 1)
    assert not _receipt(item, "pending_media")
    item.publish(_notice())
    item.tick()
    assert _receipt(item)


def test_wal_catchup_gates_expiry_even_after_the_rolling_window(fixture):
    item = fixture
    item.path.write_bytes(PNG)
    item.publish(_original())
    item.tick()
    item.path.unlink()
    item.clock[0] += media._WINDOW + 1
    worker = item.new_worker()
    worker.allow_expiry(False)
    worker._step(item.db)
    assert _receipt(item, "pending_media")
    item.publish(_notice())
    worker.allow_expiry(True)
    worker.wake.clear()
    worker._step(item.db)
    assert _receipt(item) and not _receipt(item, "pending_media")


def test_missing_promoted_copy_can_be_restored_from_protected_staging(fixture):
    item = fixture
    item.path.write_bytes(PNG)
    item.publish(_original())
    item.tick()
    item.path.unlink()
    item.worker.allow_expiry(False)
    item.publish(_notice())
    item.tick()
    retained = _receipt(item)
    path = media._destination(item.root, retained)
    path.unlink()
    item.worker.allow_expiry(True)
    item.worker.wake.clear()
    item.worker._expire(item.db)
    assert _receipt(item, "pending_media")
    item.new_worker()._step(item.db)
    assert path.read_bytes() == PNG and not _receipt(item, "pending_media")


def test_explicit_cross_shard_video_retries_until_complete(fixture):
    item = fixture
    checksum = _md5(MP4)
    path = item.native / "msg/video/2026-05" / (checksum + ".mp4")
    path.parent.mkdir(parents=True)
    item.publish(_original("video", checksum))
    item.publish(_notice(explicit=True, server_id="222", local_id=50), shard="db_storage/message/message_2.db")
    item.tick()
    path.write_bytes(MP4[:-1])
    item.tick(1)
    assert not _receipt(item)
    path.write_bytes(MP4)
    item.tick(2)
    row = _receipt(item)
    assert row["suffix"] == ".mp4" and row["kind"] == "video"
    assert media.retained_destination(item.root, row["event_id"])["path"].read_bytes() == MP4


def test_notice_first_retries_when_original_arrives_on_another_shard(fixture):
    item = fixture
    item.publish(_notice(explicit=True, local_id=777, server_id="456"))
    item.tick()
    item.path.write_bytes(PNG)
    item.publish(_original(), shard="db_storage/message/message_2.db")
    item.tick()
    assert _receipt(item) and not _receipt(item, "pending_media")


@pytest.mark.parametrize("direct", [False, True])
def test_only_proven_unfiled_direct_alias_shares_the_recall(fixture, direct):
    item = fixture
    item.path.write_bytes(PNG)
    item.publish(dict(_original(), session_id=""))
    session = direct_session(OWNER, PEER) if direct else "wechat:" + "f" * 64
    item.publish(dict(_notice(), session_id=session))
    item.tick()
    assert bool(_receipt(item)) is direct


def test_foreign_notice_cannot_supply_the_account_for_a_direct_alias(fixture):
    fixture.publish(dict(_original(), session_id=""))
    fixture.publish(dict(_notice(explicit=True), session_id=direct_session(OWNER, PEER)))
    notice = fixture.db.execute("SELECT * FROM events WHERE ordinal % 2 = 1").fetchone()
    assert media._recalled_candidate(fixture.db, notice, owner=OWNER) is not None
    assert media._recalled_candidate(fixture.db, notice, owner="wxid_another") is None
    fixture.worker._enqueue(fixture.db, dict(notice, account="wxid_another"))
    assert not fixture.worker.pending and not fixture.worker.waiting


def test_staged_recalled_copy_survives_all_retries_under_disk_pressure(fixture, monkeypatch):
    item = fixture
    item.path.write_bytes(PNG)
    item.publish(_original())
    item.tick()
    item.path.unlink()
    item.publish(_notice())
    with monkeypatch.context() as patch:
        patch.setattr(media.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
        item.tick()
        for delay in media._RETRIES:
            item.tick(delay + 1)
        item.tick(media._WINDOW + 1)
        assert not _receipt(item)
        row = _receipt(item, "pending_media")
        assert row["staged_at"] == -1
        assert media._destination(item.root, row, pending=True).read_bytes() == PNG
    item.new_worker()._step(item.db)
    assert _receipt(item) and not _receipt(item, "pending_media")


def test_unwritable_protection_marker_does_not_release_a_recalled_copy(fixture):
    item = fixture
    item.path.write_bytes(PNG)
    item.publish(_original())
    item.tick()
    item.path.unlink()
    item.db.execute(
        "CREATE TRIGGER busy BEFORE UPDATE OF staged_at ON pending_media "
        "WHEN NEW.staged_at<0 BEGIN SELECT RAISE(ABORT,'fixture'); END"
    )
    item.publish(_notice())
    item.tick(100)
    for delay in media._RETRIES:
        item.tick(delay + 1)
    assert not _receipt(item) and _receipt(item, "pending_media")
    item.db.execute("DROP TRIGGER busy")
    item.tick(media._WINDOW + 1)
    assert _receipt(item) and not _receipt(item, "pending_media")


def test_receipt_failure_leaves_no_public_or_untracked_file(fixture):
    item = fixture
    item.path.write_bytes(PNG)
    item.publish(_original())
    item.publish(_notice())
    item.db.execute(
        "CREATE TRIGGER fail_receipt BEFORE INSERT ON retained_media BEGIN SELECT RAISE(ABORT,'fixture'); END"
    )
    item.tick()
    assert not _receipt(item)
    assert list(media._directory(item.root, OWNER).iterdir()) == []
    item.db.execute("DROP TRIGGER fail_receipt")
    item.tick(1)
    assert _receipt(item)


def test_cleanup_refuses_an_unread_notice_or_mutated_staging(fixture):
    item = fixture
    item.path.write_bytes(PNG)
    item.publish(_original())
    item.tick()
    item.clock[0] += media._WINDOW + 1
    staged = media._destination(item.root, _receipt(item, "pending_media"), pending=True)
    item.publish(_notice())
    item.worker._expire(item.db)
    assert staged.read_bytes() == PNG
    staged.write_bytes(PNG[:-1] + b"!")
    item.tick()
    assert not _receipt(item)
    assert staged.exists()


def test_opaque_classification_rejects_truncation_and_mismatched_plaintext():
    assert not media._suffix("image", media._V2, False)
    assert not media._suffix("sticker", PNG[:32], False)


@pytest.mark.parametrize("source", ["image", "persistent_sticker", "cached_sticker"])
def test_native_containers_need_stability_and_keep_opaque_label(fixture, source):
    item = fixture
    digest = "a" * 32
    kind = "image" if source == "image" else "sticker"
    if source == "image":
        path = item.image / (digest + ".dat")
        data = media._V2 + b"opaque" * 10
    else:
        folder = "business/emoticon/Persist" if source == "persistent_sticker" else "cache/2026-05/Emoticon"
        path = item.native / folder / digest[:2] / digest
        path.parent.mkdir(parents=True)
        data = b"native fixture" * 10
    path.write_bytes(data[:-1])
    item.publish(_original(kind, digest))
    item.publish(_notice())
    item.tick()
    assert not _receipt(item)
    path.write_bytes(data)
    item.tick(1)
    assert not _receipt(item)
    item.tick(2)
    row = _receipt(item)
    assert row["suffix"] == ".dat" and row["kind"] == kind
    summary = live_recall_summary(item.root, OWNER)
    assert summary["native_files"] == summary["paired"] == summary["notices"] == 1
    assert summary["image_references"] == summary["original_files"] == 0
    destination = media.retained_destination(item.root, row["event_id"])
    assert destination["evidence"] == "retained_native_container"
    assert destination["path"].read_bytes() == data


@pytest.mark.parametrize("failure", [
    "peer", "owner", "checksum", "multiple", "variant", "thumbnail", "hardlink",
    "symlink", "space", "wrong_type", "size", "not_native",
])
def test_unverified_content_stays_out_of_both_stores(fixture, tmp_path, monkeypatch, failure):
    item = fixture
    message = _original(**({"variant": "thumbnail"} if failure == "variant" else {}))
    path = item.path
    if failure == "peer":
        path = item.native / "msg/attach" / _md5(b"other") / "2026-05/Img" / path.name
    elif failure == "owner":
        path = (item.native.parent / (OWNER + "_abcd2")) / path.relative_to(item.native)
    elif failure == "multiple":
        path.with_suffix(".jpg").write_bytes(PNG)
    elif failure == "thumbnail":
        path = path.with_name(path.stem + "_t.dat")
    elif failure in ("hardlink", "symlink"):
        real = tmp_path / "elsewhere"
        real.write_bytes(PNG)
        if failure == "hardlink":
            os.link(real, path)
        else:
            path.symlink_to(real)
    elif failure == "space":
        monkeypatch.setattr(media.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    elif failure == "size":
        monkeypatch.setattr(media, "_MAX_FILE", len(PNG) - 1)
    elif failure == "wrong_type":
        message["message"]["local_type"] = 43
    elif failure == "not_native":
        path = path.with_suffix(".dat")
    path.parent.mkdir(parents=True, exist_ok=True)
    if failure not in ("hardlink", "symlink"):
        path.write_bytes(PNG[:-1] if failure in {"checksum", "not_native"} else PNG)
    item.publish(message)
    item.publish(_notice())
    item.tick()
    item.tick(2)
    assert not _receipt(item) and not _receipt(item, "pending_media")


@pytest.mark.parametrize("mismatch", ["target", "local", "commit", "shard", "peer", "session", "ambiguous"])
def test_mismatched_notices_cannot_promote_an_original(fixture, mismatch):
    item = fixture
    item.path.write_bytes(PNG)
    notice = _notice()
    if mismatch == "target":
        notice = _notice(explicit=True, target="128")
    elif mismatch == "local":
        notice = _notice(local_id=555)
    elif mismatch == "peer":
        notice["peer_id"] = "different"
    elif mismatch == "session":
        notice["session_id"] = "wechat:" + "a" * 64
    if mismatch == "commit":
        item.publish(_original(), notice)
    else:
        item.publish(_original())
        if mismatch == "ambiguous":
            item.publish(events._event("A second competing original"))
        item.publish(notice, shard="message_2.db" if mismatch == "shard" else SHARD)
    item.tick()
    assert not _receipt(item) and _receipt(item, "pending_media")
    item.tick(media._WINDOW + 1)
    assert not _receipt(item) and not _receipt(item, "pending_media")
    assert item.path.read_bytes() == PNG


def test_async_worker_keeps_captured_events_immutable_and_stops(fixture):
    item = fixture
    item.path.write_bytes(PNG)
    item.publish(_original())
    item.publish(_notice())
    before = list(item.db.execute("SELECT * FROM events ORDER BY sequence"))
    item.worker.start()
    try:
        deadline = monotonic() + 4
        while not _receipt(item) and monotonic() < deadline:
            sleep(0.02)
        assert _receipt(item)
        assert before == list(item.db.execute("SELECT * FROM events ORDER BY sequence"))
    finally:
        item.worker.close()
    assert not item.worker.thread.is_alive()


@pytest.mark.parametrize("first_notice", [False, True])
def test_same_id_late_locator_is_picked_up_before_next_sweep(fixture, first_notice):
    item = fixture
    item.path.write_bytes(PNG)
    incomplete = _original()
    incomplete["message"]["resource"].pop("checksum_md5")
    item.publish(incomplete)
    if first_notice:
        item.publish(_notice())
    item.tick()
    assert not _receipt(item) and not _receipt(item, "pending_media")
    item.publish(_original())
    item.tick()
    if not first_notice:
        assert _receipt(item, "pending_media") and not _receipt(item)
        item.path.unlink()
        item.publish(_notice())
        item.tick()
    row = _receipt(item)
    assert row and media.retained_destination(item.root, row["event_id"])["path"].read_bytes() == PNG
    assert item.db.execute("SELECT count(*) FROM events").fetchone()[0] == 2
    assert "checksum_md5" not in item.db.execute("SELECT provenance FROM events WHERE ordinal%2=0").fetchone()[0]


@pytest.mark.parametrize("already_retained", [False, True])
def test_conflicting_replay_blocks_promotion_and_finder_access(fixture, already_retained):
    item = fixture
    item.path.write_bytes(PNG)
    item.publish(_original())
    if already_retained:
        item.publish(_notice())
    item.tick()
    first = _receipt(item, "retained_media" if already_retained else "pending_media")
    event_id = first["event_id"]
    if already_retained:
        assert media.retained_destination(item.root, event_id)
    item.publish(_original(checksum=_md5(b"conflicting bytes")))
    if not already_retained:
        item.publish(_notice())
    item.tick()
    assert media.retained_destination(item.root, event_id) is None
    assert bool(_receipt(item)) == already_retained
    assert media._destination(item.root, first, pending=not already_retained).read_bytes() == PNG


def test_media_wake_on_replayed_locator_without_new_message(fixture, monkeypatch):
    item = fixture
    ref = SimpleNamespace(account_directory=item.native.name, database_path=item.native / SHARD, relative_path=SHARD)
    registry = SimpleNamespace(
        native_root=item.native.parent,
        references=lambda *args, **kwargs: [ref],
        missing_database_count=lambda refs: 0,
    )
    capture = monitor.LiveCapture(item.root)
    signals = []

    def read_changes(shard, *, publish):
        incomplete = _original()
        incomplete["message"]["resource"].pop("checksum_md5")
        publish([(PEER, incomplete["message"])], False, {"frame": 1})
        publish([(PEER, _original()["message"])], False, {"frame": 2})
        return True

    def wait(_):
        capture.stopping.set()
        return set()

    worker = SimpleNamespace(
        allow_expiry=lambda _: None, start=lambda: None, close=lambda: None,
        wake=SimpleNamespace(set=lambda: signals.append(True)),
    )
    watcher = SimpleNamespace(bind=lambda paths: set(), close=lambda: None, wait=wait)
    monkeypatch.setattr(monitor, "KeyRegistry", lambda: registry)
    monkeypatch.setattr(monitor._SessionRoutes, "current", lambda self: {})
    monkeypatch.setattr(monitor.select, "kqueue", lambda: SimpleNamespace(close=lambda: None), raising=False)
    monkeypatch.setattr(monitor, "_Vnodes", lambda *_: watcher)
    monkeypatch.setattr(LiveShard, "read_changes", read_changes)
    monkeypatch.setattr(media, "LiveMediaRetention", lambda *_: worker)
    with closing(LiveStore(item.root)) as store:
        capture._watch_sources(OWNER, None, store)
    assert signals == [True, True]
    assert item.db.execute("SELECT count(*) FROM events").fetchone()[0] == 1
