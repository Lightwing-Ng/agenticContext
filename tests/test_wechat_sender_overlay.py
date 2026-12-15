"""Verify that speaker, source metadata, and recall state never trade places.

Code version: v1.1.1-codex.0
"""

from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader
import pytest

from app.core import wechat_card_types as cards
from app.core import wechat_sender_overlay as overlay
from app.core.owner_only_files import ensure_owner_only
from app.core.wechat_archive import _identifier
from app.core.wechat_browser_read import WechatBrowserReadService
from app.core.wechat_browser_snapshot import _cache_storage
from app.core.wechat_mac_resources import _md5_identifier
from app.web.presentation import format_wechat_source_clock
from scripts import index_wechat_card_types as index
from scripts import index_wechat_group_senders as senders
from tests import test_wechat_resource_details as details


fixture = details.fixture
source_binding = details.source_binding
witness = details.witness
mac_archive = details.mac_archive
bank_archive = details.bank_archive


def test_verified_sender_is_scoped_to_the_original_row_and_never_overwrites_a_recall(fixture):
    event = details._event(fixture)
    row = fixture.row
    patch = senders._project(None, {}, fixture.conversation, row, event)
    assert patch["sender_id"] == event["sender_id"]
    assert json.loads(patch["provenance"])["resource_reference"]["safe_title"] == "A source title <b> 😀"
    for change in ({"create_time": event["create_time"] + 1}, {"account_id": "another"}, {"direction": "sent"}):
        assert senders._project(None, {}, fixture.conversation, row, {**event, **change}) is None
    directory, key, _ = _cache_storage(fixture.history.parent / "browser_cache")
    payload = json.dumps(patch).encode()
    path = directory / overlay.FILENAME
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE senders(id TEXT PRIMARY KEY, projection BLOB, proof BLOB)")
        db.execute("INSERT INTO senders VALUES(?,?,?)", (row["id"], payload, overlay.seal(key, row, payload)))
    ensure_owner_only(path)
    result = overlay.resolve_group_senders(fixture.root, [row])[0]
    assert result["sender_id"] == event["sender_id"] and result["id"] == row["id"]
    assert not row["sender_id"]
    for change in ({"is_recalled": True}, {"recalled_notice_ids": ["notice"]}, {"sender_id": "known"},
                   {"conversation_id": "different"}, {"text": "changed"}, {"time_sort": 0}):
        original = {**row, **change}
        assert overlay.resolve_group_senders(fixture.root, [original]) == [original]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE senders SET projection=?", (b'{"sender_id":"other"}',))
    assert overlay.resolve_group_senders(fixture.root, [row]) == [row]


@pytest.mark.parametrize("folder", [False, True])
def test_card_subtype_uses_the_local_id_only_within_each_verified_snapshot(tmp_path, folder):
    root = tmp_path / "store"
    directory = root / "messaging/wechat/browser_cache"
    directory.parent.mkdir(parents=True)
    _, key, _ = _cache_storage(directory)
    peer, owner = "123@chatroom", "wxid_local"
    table = "Chat_" + _md5_identifier(peer)
    with closing(sqlite3.connect(":memory:")) as mm, closing(sqlite3.connect(":memory:")) as db:
        mm.execute("CREATE TABLE MessageOfAppExtTable(chatUsername, msgLocalId, msgInnerType)")
        mm.executemany("INSERT INTO MessageOfAppExtTable VALUES(?,?,?)", [(peer, 60, 62), (peer, 27, 57)])
        db.execute(f"CREATE TABLE {table}(MesLocalID, MesSvrID, CreateTime, Des, Type)")
        db.executemany(f"INSERT INTO {table} VALUES(?,?,?,?,?)", [
            (60, 1234, 100, 1, 49), (27, 1235, 101, 1, 62), (61, 1236, 101, 1, 49),
        ])
        inputs = [("iPad", mm, [db])]
        evidence = list(index._room(inputs, owner, peer, key))
        assert len(evidence) == 1
        db.execute(f"INSERT INTO {table} VALUES(27, 1234, 100, 1, 49)")
        assert not list(index._room(inputs, owner, peer, key))
    path = directory / cards.FILENAME
    with closing(sqlite3.connect(path)) as cache, cache:
        cache.execute("CREATE TABLE cards(event BLOB PRIMARY KEY,subtype INTEGER,source TEXT,proof BLOB)")
        cache.executemany("INSERT INTO cards VALUES(?,?,?,?)", evidence)
    ensure_owner_only(path)
    ctx = {
        "kind": "group", "direction": "received", "sender_identifier_namespace": "native_user_name",
        "account_id": owner, "peer_id": peer, "resource": {"kind": "app", "label": "App message"},
        "provenance": {
            "record_id": "message", "message_type": 49, "text_extraction_kind": "resource_placeholder",
            "server_id": "1234", "unix_timestamp": 100, "locator": {"local_id": 27},
            "resource_reference": {"kind": "app", "account_id": owner, "peer_id": peer, "unix_timestamp": 100},
        },
    }
    message = SimpleNamespace(stable_id="message", author_label="Unknown sender", messaging=ctx)
    if folder:
        ctx["resource"].update(
            can_reveal=True, status="folder", status_label="Card content unavailable",
            action_label="Open local WeChat folder",
        )
    original = deepcopy(ctx)
    assert cards.card_type_hints(root, [message]) == {
        "message": {"label": "Tickle", "subtype": 62, "source": "iPad"}
    }
    assert ctx == original
    templates = Path(__file__).resolve().parents[1] / "app/web/templates"
    environment = Environment(loader=FileSystemLoader(templates), autoescape=True)
    environment.filters["wechat_source_clock"] = format_wechat_source_clock
    message.last_seen_at = ""
    message.content_text = "[App message]"
    current = SimpleNamespace(messaging=ctx, conversation_title="Synthetic room", stable_id="room")
    rendered = environment.get_template("_wechat_browser.html").render(
        text_page=SimpleNamespace(session_detail=True, current_session=current, items=(message,)),
        filters=SimpleNamespace(account="", chat_kind="group", sort="newest", session_page=1),
        url_for=lambda *_args, **_kwargs: "/synthetic",
        wechat_card_types=lambda items: cards.card_type_hints(root, items),
    )
    article = BeautifulSoup(rendered, "html.parser").select_one("#wechat_message_message")
    assert article.select_one("summary .wechat-speaker").get_text(strip=True) == "Tickle"
    assert "iPad app subtype 62" in article.get_text()
    assert "Participants and original text unavailable." in article.get_text()
    assert not article.select_one(".wechat-contact-link")
    assert "Card content unavailable" not in article.get_text()
    assert "App message" not in article.get_text()
    assert bool(article.select_one("[data-wechat-resource-reveal]")) == folder
    ipad = deepcopy(ctx)
    ipad["provenance"].update(
        ipad_supplement={"account_id": owner, "peer_id": peer, "manifest_sha256": "c" * 64},
        locator={
            "local_id": 60, "database_sha256": "d" * 64, "native_message_sha256": "a" * 64,
            "table": table, "recorded_native_metadata": {
                "Type": 49, "MesLocalID": 60, "MesSvrID": 1234, "CreateTime": 100, "Des": 1,
            },
        },
    )
    alternate = SimpleNamespace(
        stable_id=_identifier("native-ipad-supplement-v1", owner, peer, "1234"),
        author_label="Unknown sender", messaging=ipad,
    )
    assert cards.card_type_hints(root, [alternate])[alternate.stable_id]["subtype"] == 62
    ipad["provenance"]["locator"]["recorded_native_metadata"]["Des"] = 0
    assert not cards.card_type_hints(root, [alternate])
    for change in ({"sender_id": "known"}, {"kind": "direct"}, {"is_recalled": True},
                   {"viewer_display_name": "Known"}, {"resource": {"kind": "app", "label": "Verified title"}}):
        message.messaging = {**ctx, **change}
        assert not cards.card_type_hints(root, [message])
    message.messaging = ctx
    ctx["provenance"]["unix_timestamp"] = ctx["provenance"]["resource_reference"]["unix_timestamp"] = 200
    assert not cards.card_type_hints(root, [message])


def test_ipad_media_uses_native_coordinates_and_never_replaces_the_payload(fixture):
    event = details._event(fixture)
    event.update(local_type=43, text="[Video]")
    event["resource"] = {"kind": "video", "label": "[Video]", "native_time": event["create_time"]}
    owner, peer, server = event["account_id"], event["peer_id"], event["server_id"]
    row = dict(fixture.row, id=_identifier("native-ipad-supplement-v1", owner, peer, server), text="[Video]")
    proof = json.loads(row["provenance"])
    proof.update(message_type=43, text_extraction_kind="resource_placeholder")
    proof["ipad_supplement"] = {"account_id": owner, "peer_id": peer, "manifest_sha256": "c" * 64}
    proof["resource_reference"].update(kind="video", label="[Video]")
    proof["locator"].update(
        database_sha256="d" * 64, native_message_sha256="a" * 64,
        row_id=row["ordinal"], local_id=743, table="Chat_" + _md5_identifier(peer),
        recorded_native_metadata={
            "MesLocalID": 743, "MesSvrID": int(server), "Type": 43, "Des": 1, "CreateTime": event["create_time"],
        },
    )
    row["provenance"] = json.dumps(proof)
    result = senders._project(None, {}, fixture.conversation, row, event)
    assert result["sender_id"] == event["sender_id"]
    assert "text" not in result and "id" not in result
    assert json.loads(result["provenance"])["resource_reference"] == proof["resource_reference"]
    for change in ({"MesLocalID": 744}, {"Des": 0}, {"MesSvrID": 0}, {"Type": 3}, {"CreateTime": 55}):
        bad = deepcopy(proof)
        bad["locator"]["recorded_native_metadata"].update(change)
        original = dict(row, provenance=json.dumps(bad))
        assert senders._project(None, {}, fixture.conversation, original, event) is None


def test_signed_sender_index_changes_invalidate_saved_page(tmp_path):
    service = WechatBrowserReadService(tmp_path)
    directory = tmp_path / "messaging/wechat/browser_cache"
    directory.mkdir(parents=True)
    before = service._pin()
    path = directory / overlay.FILENAME
    path.write_bytes(b"synthetic")
    available = service._pin()
    assert available != before
    (directory / "signing.key").write_bytes(b"b" * 32)
    assert service._pin() != available
    path.unlink()
    assert service._pin() == before
