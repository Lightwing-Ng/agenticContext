"""Verify video evidence runs with the live scope and remains optional for publication.

Code version: v1.1.1-codex.0
"""

from contextlib import closing
from datetime import datetime
import json
import sqlite3
from types import SimpleNamespace

from bs4 import BeautifulSoup
import pytest

from app.core import wechat_global_refresh as preparation
from app.core import wechat_mac_refresh as refresh
from app.core import wechat_mac_refresh_projection as projection
from app.core import wechat_macos_recovery_bank as bank
from app.core import wechat_video_sender_cache
from app.core.wechat_archive import _identifier, wechat_archive_path
from app.core.wechat_contacts import contact_registry_path, initialize_contact_registry
from app.core.wechat_mac_refresh_source import _source_receipt
from tests import test_wechat_global_refresh as account
from tests import test_wechat_mac_refresh as conversation
from tests import test_wechat_resource_timeline as timeline
from tests import test_wechat_session_csv
from tests import test_wechat_video_media_evidence as media
from tests.test_wechat_contacts import insert_contact, observe
from tests.wechat_browser_markup import get_verified_browser_page


mac_archive = conversation.mac_archive
refresh_archive = conversation.refresh_archive
group_refresh_archive = conversation.group_refresh_archive
session_app = test_wechat_session_csv.session_app


@pytest.mark.parametrize("account_refresh", (False, True), ids=("conversation", "account"))
@pytest.mark.parametrize("cancel", (False, True), ids=("cache_failure_and_retry", "cancel"))
def test_live_group_video_evidence_survives_checkpoint_reuse_and_respects_cancellation(
    group_refresh_archive, tmp_path, monkeypatch, account_refresh, cancel,
):
    root, history, session, records = group_refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = account.Registry(tmp_path)
    service = refresh.WechatMacRefreshService(
        root, key_registry=registry, platform="darwin", durable_status=True,
    )
    monkeypatch.setattr(refresh, "sys", SimpleNamespace(version_info=(3, 14)))
    monkeypatch.setattr(conversation.roster_source, "roster_source_available", lambda *a, **k: False)
    calls = []

    def read(*_args, **_kwargs):
        return conversation._database(scope, records)

    def observe(path, database, selected, *, context, check_cancel):
        context.require_current(database, selected.account_id)
        calls.append((path, selected))
        if cancel:
            service.shutdown(wait=False)
        check_cancel()
        if len(calls) == 1:
            raise OSError("Synthetic optional cache write failure")

    def run():
        job = service.start_account(scope.account_id) if account_refresh else service.start(session)
        return conversation._wait(service, job["task_id"])

    monkeypatch.setattr(refresh, "read_database", read)
    monkeypatch.setattr(preparation, "read_database", read)
    monkeypatch.setattr(wechat_video_sender_cache, "observe_video_source", observe)
    try:
        assert list(preparation.iter_global_refresh_packets(root, registry=registry))
        assert calls == []
        first = run()
        assert calls == [(history, scope)]
        if cancel:
            assert first["state"] in {"interrupted", "failed"}
            assert not bank.mac_recovery_bank_path(root).exists()
            return
        assert (first["state"], first["added"]) == ("succeeded", 2)
        second = run()
        assert (second["state"], second["added"]) == ("succeeded", 0)
        assert calls == [(history, scope), (history, scope)]
        if account_refresh:
            assert (second["reused_rows"], second["checked"]) == (len(records), 0)
    finally:
        service.shutdown()


def test_repeated_account_refresh_collects_and_reuses_video_hint(group_refresh_archive, tmp_path, monkeypatch):
    root, history, session, records = group_refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = account.Registry(tmp_path)
    monkeypatch.setattr(refresh, "sys", SimpleNamespace(version_info=(3, 14)))
    # This fixture provides message databases without a configured member source.
    monkeypatch.setattr(conversation.roster_source, "roster_source_available", lambda *a, **k: False)
    epoch = 1_700_001_000
    target = ("106", epoch + 1)
    member = conversation.MEMBER
    video = f'<msg><videomsg fromusername="{member}"/></msg>'

    def read(reference, **_kwargs):
        database = conversation._database(scope, records)
        database.source = _source_receipt(reference, "a" * 64, "b" * 64, {
            "encrypted_pages_authenticated": True, "output_page_count": 1,
            "authenticated_output_page_count": 1, "lock_byte_page_count": 0,
        })
        database.connection.execute("INSERT INTO Name2Id(rowid,user_name,is_session) VALUES(5,'',0)")
        database.connection.executemany(
            f'INSERT INTO "{projection._table(scope.peer_id)}" VALUES(?,?,?,?,?,?,?)',
            (
                (5, 105, 1, epoch, 3, member + ":\nPrevious text", 0),
                (6, 106, 43, epoch + 1, 5, video, 0),
                (7, 107, 43, epoch + 2, 3, video, 0),
            ),
        )
        return database

    monkeypatch.setattr(preparation, "read_database", read)
    index = wechat_video_sender_cache.video_sender_cache_path(history)
    service = refresh.WechatMacRefreshService(root, key_registry=registry, platform="darwin")
    try:
        assert list(preparation.iter_global_refresh_packets(root, registry=registry))
        assert not index.exists()
        scans = []
        collect = wechat_video_sender_cache.iter_video_media_evidence

        def observed(*args, **kwargs):
            scans.append(scope.session_id)
            yield from collect(*args, **kwargs)

        monkeypatch.setattr(wechat_video_sender_cache, "iter_video_media_evidence", observed)
        for _ in range(2):
            result = conversation._wait(service, service.start_account(scope.account_id)["task_id"])
            assert result["state"] == "succeeded", result
            assert result["member_snapshot"] == "unavailable"
            assert wechat_video_sender_cache.video_sender_candidates(
                history, scope.account_id, scope.peer_id, [target],
            ) == {target: member}
        assert scans == [session]
    finally:
        service.shutdown()


def test_resource_reference_video_displays_evidence_without_changing_its_author(session_app):
    app, root = session_app
    owner = "wxid_account_a"
    scope_row = timeline._session(root, owner=owner, kind="group")
    session = "wechat:" + _identifier(scope_row["partition_id"], media.ROOM)
    room = {**scope_row, "id": session, "peer_id": media.ROOM}
    history = wechat_archive_path(root)
    reference = list(timeline._reference(room, "Video", 25))
    event_time = int(datetime.fromisoformat(reference[8]).timestamp())
    reference[7] = event_time
    proof = json.loads(reference[11])
    proof.update(message_type=43, server_id="1002", unix_timestamp=event_time)
    proof["resource_reference"].update(kind="video")
    reference[11] = json.dumps(proof)
    resource_path = timeline._sidecar(root, [(room, reference)])
    with closing(sqlite3.connect(contact_registry_path(root))) as db, db:
        initialize_contact_registry(db)
        contact = insert_contact(db, media.PERSON)
        observe(
            db, contact, "source_sender_label", "Room member", owner=owner,
            source=room["partition_id"], room=media.ROOM,
        )

    client = app.test_client()
    filters = {
        "view": "text", "source": "wechat", "account": "account:" + owner,
        "chat_kind": "group", "session": session,
    }

    def card():
        response = get_verified_browser_page(client, "/browser", query_string=filters)
        message, = BeautifulSoup(response.data, "html.parser").select("article.wechat-message")
        assert message["id"] == "wechat_message_" + reference[0]
        return message

    first = card()
    assert first.select_one(".wechat-speaker").get_text(strip=True) == "Unknown sender"
    assert first.select_one('[data-wechat-resource-kind="video"]')
    scope = projection.ConversationScope(session, owner, media.ROOM, "group")
    with media.video_shard(owner) as database:
        media._row(database, 1, 1, event_time - 6, 3, media.PERSON + ":\nEarlier text")
        media._row(database, 2, 43, event_time, 5, media._video(media.PERSON))
        media._row(database, 3, 43, event_time + 2, 3, media._video(media.PERSON))
        wechat_video_sender_cache.observe_video_source(
            history, database, scope, context=projection.prepare_source_context(owner, database),
        )
    updated = card()
    speaker = updated.select_one(".wechat-speaker")
    assert speaker.name == "span" and speaker.get_text(strip=True) == "Probable sender · Room member"
    assert updated.select_one('[data-wechat-resource-kind="video"]')
    sender_field = updated.find("dt", string="Sender ID")
    assert sender_field.find_next_sibling("dd").get_text(strip=True) == "Unavailable in source"
    assert updated.find("dt", string="Sender evidence")
    with closing(sqlite3.connect(resource_path)) as db:
        assert db.execute(
            "SELECT sender_id,sender_label FROM messages WHERE id=?", (reference[0],),
        ).fetchone() == (None, "Unknown sender")
