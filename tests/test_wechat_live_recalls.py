"""Account recall coverage, private file actions and bounded media publication.

Code version: v1.1.2-codex.0
"""

from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace

from flask import Blueprint, Flask
import pytest

from app.core import wechat_live_recalls as recalls
from app.core.wechat_history_browser import query_wechat_history
from app.core.wechat_live_media import LiveMediaRetention
from app.core.wechat_live_receipts import retained_card
from app.core.wechat_live_recalls import live_recall_summary
from app.core.wechat_live_store import LiveStore, live_timeline, media_event, session_read_pin
from app.core.wechat_mac_resources import WechatMacResourceResolver
from app.core.wechat_notice_history import notice_history
from app.core.wechat_resources import resolve_resource_for_reveal
from app.web.wechat_refresh_routes import register_wechat_refresh_routes
from tests import test_wechat_live_media as samples
from tests import test_wechat_live_store as live
from tests import test_wechat_link_projection as cards
from tests.test_wechat_conversation_events import NATIVE, OWNER, PEER, SESSION


event_store = live.event_store
ENDPOINT = "/api/browser/wechat/live/recalls"


def _client(root):
    app = Flask(__name__)
    app.extensions["local_media_catalog"] = SimpleNamespace(local_store_root=root)
    routes = Blueprint("local_resources", __name__)
    register_wechat_refresh_routes(routes)
    app.register_blueprint(routes)
    return app.test_client()


def test_summary_is_local_private_and_partitioned(tmp_path):
    client = _client(tmp_path)
    query = {"account_id": OWNER}
    assert client.get(ENDPOINT, query_string=query).json == {"summary": None}
    assert client.get(ENDPOINT, query_string={"account_id": "../x"}).status_code == 400
    assert client.get(ENDPOINT, query_string=query, environ_overrides={"REMOTE_ADDR": "10.0.0.2"}).status_code == 403
    assert not LiveStore(tmp_path).path.exists()
    with closing(LiveStore(tmp_path)) as store:
        store.publish("other-owner", "private-shard", {"frame": 2}, [samples._notice()], gap=True)
        assert live_recall_summary(tmp_path, OWNER) is None
        original = live._event("Private text")
        image = samples._original()
        image["message"].update(server_id="128", local_id=322)
        sticker = samples._original("sticker")
        sticker["message"].update(server_id="129", local_id=323)
        store.publish(OWNER, "private-shard", {"frame": 1, "started": samples.NOW}, [original, image, sticker])
        notices = [
            samples._notice(server_id=str(server), local_id=321 + server - 127)
            for server in range(127, 131)
        ]
        store.publish(OWNER, "private-shard", {"frame": 2, "started": samples.NOW}, notices)
    response = client.get(ENDPOINT, query_string=query)
    assert response.cache_control.no_store
    assert all(v not in response.text for v in (OWNER, "private-shard", "Private text", "Recalled"))
    assert response.json["summary"] == dict(
        texts=1, cards=0, image_references=1, original_files=0, native_files=0,
        placeholders=1, unmatched=1, notices=4, paired=2, started_at=samples.NOW,
        shards=1, gap_records=0, affected_shards=0, last_gap_at=None, undated_gaps=0,
    )


@pytest.mark.parametrize("notice_count", [1, 3])
def test_recall_deadline_discards_partial_counts_and_allows_retry(tmp_path, monkeypatch, notice_count):
    with closing(LiveStore(tmp_path)) as store:
        store.publish(OWNER, samples.SHARD, {"frame": 1}, [
            samples._notice(server_id=str(127 + n)) for n in range(notice_count)
        ])
    client = _client(tmp_path)
    query = {"account_id": OWNER}
    outcome = recalls._outcome
    processed = 0

    def slow_outcome(*args, owner):
        nonlocal processed
        processed += 1
        return outcome(*args, owner=owner)

    with monkeypatch.context() as patch:
        patch.setattr(recalls, "monotonic", lambda: processed * 2.0)
        patch.setattr(recalls, "_outcome", slow_outcome)
        response = client.get(ENDPOINT, query_string=query)
    assert processed == 1
    assert response.status_code == 503 and response.cache_control.no_store
    assert response.json == {"error": "Recall statistics are temporarily unavailable."}
    assert client.get(ENDPOINT, query_string=query).json["summary"]["notices"] == notice_count


def test_recall_budget_interrupts_sqlite_before_the_first_notice(tmp_path, monkeypatch):
    with closing(LiveStore(tmp_path)) as store:
        store.publish(OWNER, samples.SHARD, {"frame": 1}, [])
        with closing(sqlite3.connect(store.path)) as db, db:
            db.executemany(
                "INSERT INTO gap_history VALUES(?, ?, ?, NULL)",
                ((OWNER, samples.SHARD, str(n)) for n in range(2_000)),
            )
    clock = iter([0.0])
    monkeypatch.setattr(recalls, "monotonic", lambda: next(clock, 2.0))
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        live_recall_summary(tmp_path, OWNER)


def test_legacy_gaps_have_no_invented_time_and_replay_is_atomic(tmp_path):
    scope = OWNER, "source"
    with closing(LiveStore(tmp_path)) as store:
        store.publish(*scope, {"frame": 1}, [], gap=True)
        path = store.path
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE gap_history")
        db.execute("DROP TABLE retained_media")
        db.execute("DROP INDEX live_recall_notices")
    previous = live_recall_summary(tmp_path, OWNER)
    assert previous["last_gap_at"] is None and previous["undated_gaps"] == 1
    with closing(LiveStore(tmp_path)) as store:
        for frame in (2, 2, 3):
            store.publish(*scope, {"frame": frame}, [], gap=True)
        with pytest.raises(ValueError):
            store.publish(*scope, {"frame": 4}, [], expected={"frame": 1}, gap=True)
        store.publish(*scope, {"frame": 5}, [])
    with closing(LiveStore(tmp_path)) as store:
        assert store.last_gap(*scope) == {"frame": 3}
    summary = live_recall_summary(tmp_path, OWNER)
    assert summary["gap_records"] == 3 and summary["affected_shards"] == 1
    assert summary["undated_gaps"] == 1 and summary["last_gap_at"] > 0


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("late_locator", [False, True])
def test_late_video_updates_one_session_and_preserves_original_evidence(
    event_store, tmp_path, explicit, late_locator,
):
    root = event_store.store
    history = event_store.repository.path
    resolver = WechatMacResourceResolver(root, home=tmp_path / "home")
    native = resolver.modern_root / (OWNER + "_abcd")
    checksum = samples._md5(samples.MP4)
    path = native / "msg/video/2026-05" / (checksum + ".mp4")
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("UPDATE conversations SET partition_id=?", (NATIVE,))
    other = "wechat:" + "f" * 64
    with closing(LiveStore(root)) as store:
        original = samples._original("video", checksum)
        if late_locator:
            del original["message"]["resource"]["checksum_md5"]
        store.publish(OWNER, samples.SHARD, {"frame": 1}, [
            original, {**live._event("Unrelated"), "session_id": other, "peer_id": "other"},
        ])
        store.publish(OWNER, samples.SHARD, {"frame": 2}, [samples._notice(explicit=explicit)])
        with closing(sqlite3.connect(store.path)) as db:
            db.row_factory = sqlite3.Row
            def evidence():
                return [tuple(r) for r in db.execute("SELECT * FROM events ORDER BY sequence")]
            before = evidence()
            pin = session_read_pin(history, SESSION)
            unrelated = session_read_pin(history, other)
            options = dict(session=SESSION, strict_timeline=True, recalled_only=True)
            assert query_wechat_history(root, **options).total_count == 0
            assert not notice_history(root, SESSION)["events"][0]["original_message_id"]
            assert live_recall_summary(root, OWNER)["placeholders"] == 1
            path.write_bytes(samples.MP4)
            with closing(LiveMediaRetention(root, OWNER, native, resolver=resolver)) as worker:
                worker._step(db)
                if late_locator:
                    assert live_recall_summary(root, OWNER)["placeholders"] == 1
                    replay = samples._original("video", checksum)
                    assert store.publish(OWNER, samples.SHARD, {"frame": 3}, [replay]) == 0
                    worker._step(db)
            assert evidence() == before
            assert session_read_pin(history, SESSION).media_revision > pin.media_revision
            assert session_read_pin(history, other) == unrelated
            assert event_store.repository.query(**options, live_read_pin=pin)["count"] == 0
            page = query_wechat_history(root, **options)
            assert page.total_count == 1
            item = page.items[0]
            assert item.messaging["resource"]["status"] == "preserved"
            assert item.messaging["resource"]["can_reveal"]
            assert str(tmp_path) not in json.dumps(item.messaging["resource"])
            assert notice_history(root, SESSION)["events"][0]["original_message_id"] == item.stable_id
            summary = live_recall_summary(root, OWNER)
            assert summary["original_files"] == summary["paired"] == 1
            path.unlink()
            saved = resolve_resource_for_reveal(root, item.stable_id)["path"]
            assert saved.read_bytes() == samples.MP4
            saved.write_bytes(b"!" * len(samples.MP4))
            with pytest.raises(LookupError):
                resolve_resource_for_reveal(root, item.stable_id)


def test_locator_replay_is_scoped_append_only_and_rejects_ambiguity(event_store):
    root = event_store.store
    history = event_store.repository.path
    with closing(LiveStore(root)) as store:
        original = samples._original()
        del original["message"]["resource"]["checksum_md5"]
        store.publish(OWNER, samples.SHARD, {"frame": 1}, [original])
        with closing(sqlite3.connect(store.path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM events").fetchone()
            pin = session_read_pin(history, SESSION)
            for field, value in (("local_id", 322), ("sender_id", "other"), ("create_time", samples.NOW + 1)):
                wrong = samples._original()
                wrong["message"][field] = value
                assert store.publish(OWNER, samples.SHARD, {"frame": 2}, [wrong]) == 0
            assert store.publish(OWNER, "other", {"frame": 3}, [samples._original()]) == 0
            assert session_read_pin(history, SESSION) == pin
            assert media_event(db, row) is row
            for _ in range(2):
                assert store.publish(OWNER, samples.SHARD, {"frame": 4}, [samples._original()]) == 0
            assert db.execute("SELECT count(*) FROM media_locators").fetchone()[0] == 1
            enriched = json.loads(media_event(db, row)["provenance"])
            assert enriched["resource_reference"].pop("checksum_md5") == samples._md5(samples.PNG)
            assert enriched == json.loads(row["provenance"])
            change = session_read_pin(history, SESSION)
            assert change.locator_revision > pin.locator_revision
            conflict = samples._original(checksum="0" * 32)
            assert store.publish(OWNER, samples.SHARD, {"frame": 5}, [conflict]) == 0
            assert session_read_pin(history, SESSION).locator_revision > change.locator_revision
            assert media_event(db, row) is None
            assert db.execute("SELECT * FROM events").fetchone() == row


@pytest.mark.parametrize(("subtype", "title", "publisher"), [
    (5, "Literal & source title", "Original publisher"),
    (6, "Synthetic document.pdf", ""),
    (51, "Channel description", "Creator"),
])
def test_readable_live_cards_survive_recall_and_render_without_a_file_action(
    event_store, subtype, title, publisher,
):
    root = event_store.store
    raw = cards.BODY
    with closing(sqlite3.connect(event_store.repository.path)) as db, db:
        db.execute("UPDATE conversations SET partition_id=? WHERE id=?", (NATIVE, SESSION))
    if subtype == 6:
        raw = "<appmsg><type>6</type><title>Synthetic document.pdf</title></appmsg>"
    if subtype == 51:
        raw = ("<appmsg><type>51</type><finderFeed><desc>Channel description</desc>"
               "<nickname>Creator</nickname></finderFeed></appmsg>")
    event = live._event("Card")
    message = cards._project(raw, subtype=subtype)
    message.update(local_id=321, server_id="127", sender_id=event["message"]["sender_id"])
    event["message"] = message
    with closing(LiveStore(root)) as store:
        store.publish(OWNER, samples.SHARD, {"frame": 1}, [event])
        store.publish(OWNER, samples.SHARD, {"frame": 2}, [samples._notice(explicit=True)])
    result = query_wechat_history(root, session=SESSION, strict_timeline=True, recalled_only=True)
    assert result.total_count == 1
    item = result.items[0].messaging
    assert "account_id" not in item["provenance"]["resource_reference"]
    assert item["resource"]["label"] == title
    assert item["resource"]["publisher_name"] == publisher
    assert not item["resource"]["can_reveal"]
    assert live_recall_summary(root, OWNER)["cards"] == 1


@pytest.mark.parametrize("title", ["../private", "path\\file", "A</title><title>B", "&lt;msg&gt;"])
def test_unusable_file_title_does_not_count_as_an_original(title):
    raw = f"<appmsg><type>6</type><title>{title}</title></appmsg>"
    assert "safe_title" not in cards._project(raw, subtype=6)["resource"]


def _receipt_case(event_store, tmp_path, kind, title="", *, explicit=True):
    root = event_store.store
    history = event_store.repository.path
    resolver = WechatMacResourceResolver(root, home=tmp_path / "home")
    native = resolver.modern_root / (OWNER + "_abcd")
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("UPDATE conversations SET partition_id=? WHERE id=?", (NATIVE, SESSION))
    event = live._event("[Voice message]" if kind == "audio" else "[App message]")
    if kind == "audio":
        content = b"\x02#!SILK_V3\x03\x00abc"
        path = native / "cache/2026-05/Message" / samples._md5(PEER.encode()) / "VoiceTemp/synthetic"
        resource = {"kind": "audio"}
        typ = 34
    else:
        content = b"synthetic attachment"
        path = native / "msg/file/2026-05/renamed.pdf"
        resource = {"kind": "app", "app_subtype": "6"}
        if title:
            resource["safe_title"] = title
        typ = (6 << 32) | 49
    resource.update(native_time=samples.NOW, byte_size=len(content), checksum_md5=samples._md5(content))
    message = event["message"]
    del message["native_text"]
    message.update(local_type=typ, resource=resource, create_time=samples.NOW)
    with closing(LiveStore(root)) as store:
        store.publish(OWNER, samples.SHARD, {"frame": 1}, [event])
        store.publish(OWNER, samples.SHARD, {"frame": 2}, [samples._notice(explicit=explicit)])

    def retain():
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
        with closing(sqlite3.connect(store.path)) as db:
            db.row_factory = sqlite3.Row
            with closing(LiveMediaRetention(root, OWNER, native, resolver=resolver)) as worker:
                worker._step(db)
        path.unlink()

    return retain, content


@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize(("kind", "title", "label"), [
    ("audio", "", "Voice message"),
    ("file", "", "File"),
    ("file", "Original & copy.pdf", "Original & copy.pdf"),
])
def test_receipt_upgrades_only_its_own_placeholder_or_card(event_store, tmp_path, kind, title, label, explicit):
    retain, content = _receipt_case(event_store, tmp_path, kind, title, explicit=explicit)
    root = event_store.store
    options = dict(session=SESSION, strict_timeline=True, recalled_only=True)
    before = session_read_pin(event_store.repository.path, SESSION)
    summary = live_recall_summary(root, OWNER)
    assert summary["cards"] == summary["paired"] == bool(title)
    assert summary["placeholders"] == (not title)
    assert not summary["original_files"]
    assert query_wechat_history(root, **options).total_count == bool(title)
    retain()
    pinned = event_store.repository.query(**options, live_read_pin=before)
    assert pinned["count"] == bool(title)
    assert all("retained_media" not in row for row in pinned["messages"])
    item, = query_wechat_history(root, **options).items
    card = item.messaging["resource"]
    assert (card["kind"], card["label"], card["status"]) == (kind, label, "preserved")
    assert card["can_reveal"] and card["retained_event_id"] == item.stable_id
    assert "renamed" not in str(card) and str(tmp_path) not in str(card)
    assert notice_history(root, SESSION)["events"][0]["original_message_id"] == item.stable_id
    summary = live_recall_summary(root, OWNER)
    assert summary["original_files"] == summary["notices"] == summary["paired"] == 1
    assert summary["cards"] == summary["native_files"] == summary["placeholders"] == 0
    saved = resolve_resource_for_reveal(root, item.stable_id)["path"]
    assert saved.read_bytes() == content
    saved.unlink()
    assert live_recall_summary(root, OWNER) == dict(
        summary, original_files=0, paired=int(bool(title)), cards=int(bool(title)), placeholders=int(not title),
    )


def test_archive_alias_requires_the_same_file_card_and_scope(event_store, tmp_path):
    retain, _ = _receipt_case(event_store, tmp_path, "file", "Original.pdf")
    retain()
    history = event_store.repository.path
    scope = {"id": SESSION, "account_id": OWNER, "account_key": "account:" + OWNER, "peer_id": PEER}
    # ATTACH needs URI support on the parent connection even when SQLite defaults it off.
    with closing(sqlite3.connect(history.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        timeline = live_timeline(db, history, "main.messages", scope)
        row = dict(db.execute(f"SELECT * FROM {timeline} WHERE text='[App message]'").fetchone())
        live_id, row["id"] = row["id"], "a" * 64
        proof = json.loads(row["provenance"])
        del proof["live_capture"]
        saved = proof.pop("resource_reference")
        saved.update(kind="file", filename=saved.pop("safe_title"), account_id=OWNER, peer_id=PEER)

        def archived(**changes):
            evidence = dict(proof, resource_reference={**saved, **changes})
            return retained_card(db, row, evidence, OWNER, PEER)

        assert archived()["id"] == live_id
        assert archived(kind="app")["filename"] == "Original.pdf"
        for mismatch in (
            dict(kind="app", app_subtype="5"), dict(app_subtype="51"), dict(app_subtype=6),
            dict(kind="image"), dict(peer_id="other"), dict(account_id="other"),
            dict(filename="Other.pdf"), dict(filename="../Original.pdf"), dict(byte_size=1),
            dict(variant="thumbnail"), dict(checksum_md5="0" * 32),
        ):
            assert archived(**mismatch) is None


def test_conflicting_late_locator_reverts_to_an_inert_file_card(event_store, tmp_path):
    retain, _ = _receipt_case(event_store, tmp_path, "file", "Original.pdf")
    retain()
    root = event_store.store
    assert live_recall_summary(root, OWNER)["original_files"] == 1
    with closing(sqlite3.connect(LiveStore(root).path)) as db, db:
        db.execute("INSERT INTO media_locators SELECT event_id,? FROM retained_media", ("0" * 32,))
    summary = live_recall_summary(root, OWNER)
    assert summary["cards"] == summary["paired"] == 1
    assert summary["original_files"] == summary["placeholders"] == 0
    item, = query_wechat_history(root, session=SESSION, strict_timeline=True, recalled_only=True).items
    card = item.messaging["resource"]
    assert card["label"] == "Original.pdf" and not card["can_reveal"]
    assert "retained_event_id" not in card


def test_previous_wrong_room_classification_is_not_counted(tmp_path):
    with closing(LiveStore(tmp_path)) as store:
        store.publish(OWNER, samples.SHARD, {"frame": 1}, [
            samples._notice(), samples._notice(server_id="128"), samples._notice(server_id="129"),
        ])
        with closing(sqlite3.connect(store.path)) as db, db:
            db.execute("UPDATE events SET provenance=json_set(provenance,'$.system_source_ids.session','other') "
                       "WHERE server='127'")
            db.execute("UPDATE events SET provenance='{' WHERE server='128'")
    assert live_recall_summary(tmp_path, OWNER)["notices"] == 1
